"""Bridge between strict v1 ``WriteIntent`` wire payloads and OpenAdapt Option E ``CapabilityRuntime``.

Allows any upstream clinical review service emitting a typed v1 ``WriteIntent``
(``operation_id``, ``expires_at``, ``target``, ``note``, ``revision``, ``action``,
``payload_sha256``, ``prior_state_sha256``, ``approval_id``) to execute through
OpenAdapt's interchangeable actuators (``SanctionedAPIActuator``,
``CompiledCacheActuator``, ``FrontierCUAActuator``) under one deterministic
``PolicyGate``, single-use Ed25519 approval check, persistent reconciliation
lock, and independent read-back verification.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from openadapt.capability_runtime import (
    ActuatorOutcome,
    CapabilityContract,
    CapabilityReceipt,
    CapabilityRiskClass,
    CapabilityRuntime,
    PolicyGate,
)
from openadapt.desktop_native_adapter import ActionRiskClass
from openadapt.wrap_sdk import WrapBlockedError

_ACTION_RISK_MAP: dict[str, CapabilityRiskClass] = {
    "note.ap_replace_unsigned": CapabilityRiskClass.REVERSIBLE_DRAFT,
    "note.draft_append": CapabilityRiskClass.REVERSIBLE_DRAFT,
    "visit_diagnosis.add": CapabilityRiskClass.HIGH_RISK_WRITE,
    "visit_diagnosis.replace": CapabilityRiskClass.HIGH_RISK_WRITE,
    "em_charge.post": CapabilityRiskClass.HIGH_RISK_WRITE,
    "procedure_charge.post": CapabilityRiskClass.HIGH_RISK_WRITE,
}


def contract_for_write_intent_action(action: str, *, version: str = "1.0.0") -> CapabilityContract:
    """Return a strict Option E CapabilityContract for a v1 WriteIntent action."""
    if action not in _ACTION_RISK_MAP:
        raise WrapBlockedError(f"Unsupported or forbidden WriteIntent action: {action!r}", code="unsupported_action")
    return CapabilityContract(
        capability_id=action,
        version=version,
        risk_class=_ACTION_RISK_MAP[action],
        forbidden_action_classes=(
            ActionRiskClass.NEVER_AUTO_ATTESTATION,
            ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
            ActionRiskClass.RISKY_CONFIRM,
        ),
        require_signed_approval=True,
        require_independent_verification=True,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_expires_at(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise WrapBlockedError(f"Malformed WriteIntent expires_at: {val!r}", code="invalid_expires_at")


def execute_write_intent(
    runtime: CapabilityRuntime,
    *,
    write_intent: dict[str, Any],
    payload_text: str,
    signed_approval: dict[str, Any],
    trusted_approval_key: Ed25519PublicKey,
    read_live_state: Callable[[], dict[str, str]],
    independent_verifier: Callable[[ActuatorOutcome], bool],
    preferred_actuator_id: str | None = None,
) -> CapabilityReceipt:
    """Execute a strict v1 WriteIntent through OpenAdapt Option E CapabilityRuntime.

    ``read_live_state()`` must return a dict with:
    ``{"patient": ..., "encounter": ..., "note": ..., "revision": ..., "prior_text": ..., "note_status": ...}``.
    Enforces:
    - ``payload_sha256`` matches ``sha256(payload_text)``.
    - ``expires_at`` has not elapsed.
    - Live ``patient``, ``encounter``, ``note``, ``revision``, and ``sha256(prior_text) == prior_state_sha256``
      match BEFORE actuation (compare-before-write + identity pinning).
    - Note status is unsigned/draft for note-editing actions.
    - Single-use Ed25519 approval, ``PolicyGate`` mediation, persistent reconciliation lock,
      and independent read-back verification via ``CapabilityRuntime``.
    """
    action = str(write_intent.get("action") or "")
    contract = contract_for_write_intent_action(action)
    target = dict(write_intent.get("target") or {})
    entity_id = str(target.get("encounter") or write_intent.get("operation_id") or "")
    if not entity_id:
        raise WrapBlockedError("WriteIntent missing target.encounter / operation_id", code="missing_entity_id")

    # Verify payload digest matches exact text to be written
    expected_payload_sha = str(write_intent.get("payload_sha256") or "").lower()
    if sha256_text(payload_text) != expected_payload_sha:
        raise WrapBlockedError("WriteIntent payload_sha256 does not match payload_text", code="payload_hash_mismatch")

    # Verify WriteIntent expiry
    exp_ts = _parse_expires_at(write_intent.get("expires_at"))
    if exp_ts <= datetime.now(timezone.utc).timestamp():
        raise WrapBlockedError("WriteIntent has expired", code="write_intent_expired")

    expected_prior_sha = str(write_intent.get("prior_state_sha256") or "").lower()
    expected_patient = str(target.get("patient") or "")
    expected_encounter = str(target.get("encounter") or "")
    expected_note = str(write_intent.get("note") or "")
    expected_revision = str(write_intent.get("revision") or "")

    def _precondition() -> None:
        live = read_live_state()
        if live.get("patient") != expected_patient or live.get("encounter") != expected_encounter:
            raise WrapBlockedError(
                f"Target drift: expected ({expected_patient}, {expected_encounter}), "
                f"saw ({live.get('patient')}, {live.get('encounter')})",
                code="patient_identity_drift",
            )
        if live.get("note") != expected_note or live.get("revision") != expected_revision:
            raise WrapBlockedError(
                f"Note/revision drift: expected ({expected_note}, {expected_revision}), "
                f"saw ({live.get('note')}, {live.get('revision')})",
                code="stale_note_revision",
            )
        if action.startswith("note.") and str(live.get("note_status") or "").lower() not in {"unsigned", "draft", "preliminary"}:
            raise WrapBlockedError(
                f"Cannot execute {action} on non-unsigned note status={live.get('note_status')!r}",
                code="signed_locked_note",
            )
        live_prior_sha = sha256_text(str(live.get("prior_text") or ""))
        if live_prior_sha != expected_prior_sha:
            raise WrapBlockedError(
                f"Prior state drifted (compare-before-write): expected {expected_prior_sha}, saw {live_prior_sha}",
                code="concurrent_clinician_edit",
            )

    intent = {
        "operation_id": str(write_intent.get("operation_id") or ""),
        "entity_id": entity_id,
        "patient_id": expected_patient,
        "encounter_id": expected_encounter,
        "note": expected_note,
        "revision": expected_revision,
        "action": action,
        "destination": str(write_intent.get("destination") or ""),
        "addendum_text": payload_text,
        "payload_sha256": expected_payload_sha,
        "prior_state_sha256": expected_prior_sha,
        "approval_id": str(write_intent.get("approval_id") or ""),
    }
    return runtime.execute(
        contract=contract,
        entity_id=entity_id,
        intent=intent,
        precondition_check=_precondition,
        independent_verifier=independent_verifier,
        signed_approval=signed_approval,
        trusted_approval_key=trusted_approval_key,
        preferred_actuator_id=preferred_actuator_id,
    )
