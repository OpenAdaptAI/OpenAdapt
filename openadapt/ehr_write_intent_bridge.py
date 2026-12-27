"""Bridge between strict v1 ``WriteIntent`` / ``WriteOrder`` / ``procedure.Order`` wire payloads and OpenAdapt Option E ``CapabilityRuntime``.

Allows any upstream clinical review service emitting a typed v1 ``WriteIntent``
(``operation_id``, ``expires_at``, ``target``, ``note``, ``revision``, ``action``,
``payload_sha256``, ``prior_state_sha256``, ``approval_id``), full ``WriteOrder``
(with converged ``Approval``), or Agent #925 ``procedure.Order``
(domain-separated ``openadapt.procedure_approval.v1|`` Ed25519 signature) to
execute through OpenAdapt's interchangeable actuators (``SanctionedAPIActuator``,
``CompiledCacheActuator``, ``FrontierCUAActuator``) under one deterministic
``PolicyGate``, single-use Ed25519 approval check, persistent reconciliation
lock, and independent read-back verification.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from openadapt.capability_runtime import (
    ActuatorOutcome,
    CapabilityContract,
    CapabilityReceipt,
    CapabilityRiskClass,
    CapabilityRuntime,
)
from openadapt.desktop_native_adapter import ActionRiskClass
from openadapt.wrap_sdk import WrapBlockedError

PROCEDURE_APPROVAL_DOMAIN = "openadapt.procedure_approval.v1|"

_ACTION_RISK_MAP: dict[str, CapabilityRiskClass] = {
    "note.ap_replace_unsigned": CapabilityRiskClass.REVERSIBLE_DRAFT,
    "note.draft_append": CapabilityRiskClass.REVERSIBLE_DRAFT,
    "visit_diagnosis.add": CapabilityRiskClass.HIGH_RISK_WRITE,
    "visit_diagnosis.replace": CapabilityRiskClass.HIGH_RISK_WRITE,
    "em_charge.post": CapabilityRiskClass.HIGH_RISK_WRITE,
    "em_charge.fill": CapabilityRiskClass.REVERSIBLE_DRAFT,
    "em_charge.file": CapabilityRiskClass.HIGH_RISK_WRITE,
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


def approval_digest(write_intent: dict[str, Any], after_state_sha256: str) -> str:
    """Compute the canonical ``intent_sha256`` digest matching Agent ``contract.approval_digest``."""
    body = {"intent": write_intent, "after_state_sha256": str(after_state_sha256)}
    return sha256_text(json.dumps(body, sort_keys=True, separators=(",", ":")))


def procedure_approval_message(intent_json: str | bytes) -> bytes:
    """Return the exact domain-separated bytes signed for Agent #925 ``procedure.Order``."""
    raw = intent_json.encode("utf-8") if isinstance(intent_json, str) else bytes(intent_json)
    return PROCEDURE_APPROVAL_DOMAIN.encode("utf-8") + raw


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
    after_state_sha256: str | None = None,
    preferred_actuator_id: str | None = None,
) -> CapabilityReceipt:
    """Execute a strict v1 WriteIntent through OpenAdapt Option E CapabilityRuntime.

    ``read_live_state()`` must return a dict with:
    ``{"patient": ..., "encounter": ..., "note": ..., "revision": ..., "prior_text": ..., "note_status": ...}``
    (and ``"guard_sha256"`` when ``write_intent`` carries a ``guard_sha256``).
    Enforces:
    - ``payload_sha256`` matches ``sha256(payload_text)``.
    - ``expires_at`` has not elapsed (and approval ``expires_at`` does not outlive intent).
    - When ``signed_approval`` carries Agent's converged ``intent_sha256``, verifies
      ``intent_sha256 == approval_digest(write_intent, after_state_sha256)`` as well as
      ``approval_id``, ``operation_id``, and ``approved_by`` bindings.
    - Live ``patient``, ``encounter``, ``note``, ``revision``, optional ``guard_sha256``,
      and ``sha256(prior_text) == prior_state_sha256`` match BEFORE actuation.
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

    expected_operation_id = str(write_intent.get("operation_id") or "")
    expected_approval_id = str(write_intent.get("approval_id") or "")
    expected_clinician = str(write_intent.get("clinician") or "")
    expected_prior_sha = str(write_intent.get("prior_state_sha256") or "").lower()
    expected_guard_sha = str(write_intent.get("guard_sha256") or "").lower()
    expected_patient = str(target.get("patient") or "")
    expected_encounter = str(target.get("encounter") or "")
    expected_note = str(write_intent.get("note") or "")
    expected_revision = str(write_intent.get("revision") or "")

    # Verify converged Agent Approval digest and cross-field bindings when present.
    computed_intent_sha: str | None = None
    if isinstance(signed_approval, dict) and "intent_sha256" in signed_approval:
        if not after_state_sha256:
            raise WrapBlockedError(
                "after_state_sha256 is required to verify Approval.intent_sha256",
                code="missing_after_state_sha256",
            )
        computed_intent_sha = approval_digest(write_intent, after_state_sha256)
        if str(signed_approval.get("intent_sha256") or "").lower() != computed_intent_sha:
            raise WrapBlockedError(
                "Approval intent_sha256 does not match WriteIntent + after_state_sha256",
                code="approval_intent_mismatch",
            )
        if "expires_at" in signed_approval and float(signed_approval.get("expires_at") or 0.0) > exp_ts:
            raise WrapBlockedError(
                "Approval expires_at exceeds WriteIntent expires_at",
                code="approval_expiry_exceeds_intent",
            )
        if "approval_id" in signed_approval and str(signed_approval.get("approval_id") or "") != expected_approval_id:
            raise WrapBlockedError("Approval approval_id does not match WriteIntent", code="approval_id_mismatch")
        if "operation_id" in signed_approval and str(signed_approval.get("operation_id") or "") != expected_operation_id:
            raise WrapBlockedError("Approval operation_id does not match WriteIntent", code="approval_operation_mismatch")
        if expected_clinician and "approved_by" in signed_approval and str(signed_approval.get("approved_by") or "") != expected_clinician:
            raise WrapBlockedError("Approval approved_by does not match WriteIntent clinician", code="approval_clinician_mismatch")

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
        if expected_guard_sha:
            live_guard_sha = str(live.get("guard_sha256") or "").lower()
            if live_guard_sha != expected_guard_sha:
                raise WrapBlockedError(
                    f"Guard state drifted: expected {expected_guard_sha}, saw {live_guard_sha}",
                    code="guard_state_drift",
                )

    intent: dict[str, Any] = {
        "operation_id": expected_operation_id,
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
        "approval_id": expected_approval_id,
    }
    if expected_clinician:
        intent["approved_by"] = expected_clinician
    if after_state_sha256:
        intent["after_state_sha256"] = str(after_state_sha256)
    if expected_guard_sha:
        intent["guard_sha256"] = expected_guard_sha
    if computed_intent_sha:
        intent["intent_sha256"] = computed_intent_sha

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


def execute_write_order(
    runtime: CapabilityRuntime,
    *,
    write_order: dict[str, Any],
    trusted_approval_key: Ed25519PublicKey,
    read_live_state: Callable[[], dict[str, str]],
    independent_verifier: Callable[[ActuatorOutcome], bool],
    preferred_actuator_id: str | None = None,
) -> CapabilityReceipt:
    """Execute a full Agent v1 ``WriteOrder`` (``intent``, ``payload``, ``after_state_sha256``, ``approval``)."""
    return execute_write_intent(
        runtime,
        write_intent=dict(write_order["intent"]),
        payload_text=str(write_order["payload"]),
        after_state_sha256=str(write_order["after_state_sha256"]),
        signed_approval=dict(write_order["approval"]),
        trusted_approval_key=trusted_approval_key,
        read_live_state=read_live_state,
        independent_verifier=independent_verifier,
        preferred_actuator_id=preferred_actuator_id,
    )


def execute_procedure_order(
    runtime: CapabilityRuntime,
    *,
    procedure_order: dict[str, Any] | None = None,
    intent_json: str | None = None,
    signature: str | None = None,
    trusted_approval_key: Ed25519PublicKey,
    read_live_state: Callable[[], dict[str, str]],
    independent_verifier: Callable[[ActuatorOutcome], bool],
    preferred_actuator_id: str | None = None,
) -> CapabilityReceipt:
    """Execute an Agent #925 ``procedure.Order`` through OpenAdapt Option E ``CapabilityRuntime``.

    Accepts either ``intent_json`` (exact wire JSON string signed by Agent's
    ``procedure.approval_message(intent)``) + ``signature``, or a
    ``procedure_order`` dict ``{"intent": ..., "signature": ...}`` (in which case
    ``intent`` may be a JSON string or dict).
    ``read_live_state()`` must return:
    ``{"patient": ..., "encounter": ..., "session": ..., "guard_sha256": ...}``
    (or ``"prior_text"`` whose SHA-256 equals ``intent["guard_sha256"]``).
    """
    if procedure_order is not None:
        raw_intent = procedure_order.get("intent")
        if intent_json is None:
            intent_json = (
                raw_intent
                if isinstance(raw_intent, str)
                else json.dumps(raw_intent, separators=(",", ":"))
            )
        if signature is None:
            signature = str(procedure_order.get("signature") or "")

    if not intent_json:
        raise WrapBlockedError("Procedure order missing intent", code="missing_procedure_intent")

    try:
        parsed = json.loads(intent_json)
    except Exception as exc:
        raise WrapBlockedError(f"Malformed procedure intent JSON: {exc}", code="invalid_procedure_intent") from exc
    if not isinstance(parsed, dict):
        raise WrapBlockedError("Procedure intent must be a JSON object", code="invalid_procedure_intent")

    action = str(parsed.get("action") or "")
    if action != "procedure_charge.post":
        raise WrapBlockedError(
            f"Unsupported procedure order action: {action!r}",
            code="unsupported_action",
        )
    contract = contract_for_write_intent_action(action)
    target = dict(parsed.get("target") or {})
    expected_patient = str(target.get("patient") or "")
    expected_encounter = str(target.get("encounter") or "")
    expected_session = str(target.get("session") or "")
    entity_id = expected_encounter or str(parsed.get("operation_id") or "")
    if not entity_id:
        raise WrapBlockedError("Procedure order missing target.encounter / operation_id", code="missing_entity_id")

    expected_guard_sha = str(parsed.get("guard_sha256") or "").lower()
    expected_after_sha = str(parsed.get("expected") or "").lower()
    if not expected_guard_sha or not expected_after_sha:
        raise WrapBlockedError("Procedure order missing guard_sha256 / expected digest", code="missing_procedure_digests")

    def _precondition() -> None:
        live = read_live_state()
        if (
            live.get("patient") != expected_patient
            or live.get("encounter") != expected_encounter
            or (expected_session and live.get("session") != expected_session)
        ):
            raise WrapBlockedError(
                f"Procedure target drift: expected ({expected_patient}, {expected_encounter}, {expected_session}), "
                f"saw ({live.get('patient')}, {live.get('encounter')}, {live.get('session')})",
                code="patient_identity_drift",
            )
        live_guard = str(live.get("guard_sha256") or "").lower()
        if not live_guard and "prior_text" in live:
            live_guard = sha256_text(str(live.get("prior_text") or ""))
        if live_guard != expected_guard_sha:
            raise WrapBlockedError(
                f"Procedure panel drifted before filing: expected {expected_guard_sha}, saw {live_guard}",
                code="concurrent_clinician_edit",
            )

    signed_approval = {
        "procedure_approval_domain": PROCEDURE_APPROVAL_DOMAIN,
        "intent_json": intent_json,
        "approval_signature_b64": str(signature or ""),
        "entity_id": entity_id,
        "capability_id": action,
        "patient_id": expected_patient,
        "operation_id": str(parsed.get("operation_id") or ""),
    }
    intent = {
        "operation_id": str(parsed.get("operation_id") or ""),
        "entity_id": entity_id,
        "patient_id": expected_patient,
        "encounter_id": expected_encounter,
        "session": expected_session,
        "action": action,
        "destination": str(parsed.get("destination") or ""),
        "guard_sha256": expected_guard_sha,
        "expected": expected_after_sha,
        "review": str(parsed.get("review") or ""),
        "line": dict(parsed.get("line") or {}),
        "primary": parsed.get("primary"),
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
