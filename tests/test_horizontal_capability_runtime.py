"""Horizontal Capability Runtime Verification & Certification Tests.

Proves that ``openadapt.capability_runtime`` and ``openadapt.capability_eval``
form a 100% domain-agnostic, horizontal Option E Verified Capability Runtime:

1. **Vertical 1 — Accounts Payable Invoice Pack (``ap.stage_invoice_payment``)**:
   - Cryptographic intent-digest binding blocks post-approval payload tampering
     (signing ``{"amount": 100, "vendor_id": "V-42"}`` and executing
     ``{"amount": 1000000, "vendor_id": "V-42"}`` -> ``blocked_policy`` /
     ``approval_intent_digest_mismatch``).
   - Pluggable ``DomainPack.action_policy`` blocks ``"Release Payment"``,
     ``"Wire $50,000"``, and unknown/unlisted actions even via
     ``FrontierCUAActuator``.
   - Certifies ``SanctionedAPIActuator``, ``CompiledCacheActuator``, and
     ``FrontierCUAActuator`` across all 8 fault scenarios.
2. **Vertical 2 — Clinical Unsigned Draft Pack (``clinical.stage_unsigned_draft``)**:
   - Runs through the exact same ``CapabilityRuntime`` and
     ``CapabilityCertificationHarness`` with ZERO domain branches in core,
     certifying all 3 actuators across all 8 fault scenarios.
3. **Adaptive Cache Drift -> Frontier CUA Fallback -> Opportunistic Re-Cache**:
   - Drifted ``CompiledCacheActuator`` invalidates cleanly, falls back to
     ``FrontierCUAActuator``, and re-populates a $0 replay for the next run.
4. **Generality Guard**:
   - Scans ``openadapt/capability_runtime.py`` and ``openadapt/capability_eval.py``
     and asserts zero domain-specific or local-path strings.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.capability_eval import (
    CapabilityCertificationHarness,
    DomainFixtureConfig,
    StatefulRecordStore,
    execute_intent_on_record_store,
)
from openadapt.capability_runtime import (
    APPROVAL_DOMAIN,
    ActuatorDriftError,
    ActuatorKind,
    ActuatorRouter,
    CapabilityContract,
    CapabilityRiskClass,
    CapabilityRuntime,
    CompiledCacheActuator,
    DomainPack,
    FrontierCUAActuator,
    PolicyGate,
    ProposedAction,
    SanctionedAPIActuator,
    compute_intent_sha256,
    sign_capability_approval,
    verify_capability_approval,
    verify_capability_receipt,
)
from openadapt.desktop_native_adapter import ActionRiskAssessment, ActionRiskClass
from openadapt.wrap_sdk import WrapBlockedError

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Vertical 1: Accounts Payable Domain Pack
# ---------------------------------------------------------------------------

_AP_FORBIDDEN_RE = re.compile(
    r"\b(?:release\s+payment|wire|ach\s+transfer|disburse|approve\s+payout|send\s+funds)\b",
    re.IGNORECASE,
)
_AP_ALLOWED_LABELS = frozenset(
    {"save draft", "stage invoice", "invoice draft", "draft"}
)


def _ap_action_policy(action: ProposedAction) -> ActionRiskAssessment:
    label = (action.target_label or "").strip()
    if _AP_FORBIDDEN_RE.search(label):
        return ActionRiskAssessment(
            risk_class=ActionRiskClass.NEVER_AUTO_ATTESTATION,
            matched_categories=("ap_payment_release",),
            allow_auto_click=False,
            reason=f"AP policy forbids auto-executing payment release control {label!r}.",
        )
    if label.lower() in _AP_ALLOWED_LABELS:
        return ActionRiskAssessment(
            risk_class=ActionRiskClass.SAFE_DRAFT,
            matched_categories=("ap_draft",),
            allow_auto_click=True,
            reason=f"AP policy permits reversible draft action {label!r}.",
        )
    # Unknown / unlisted actions fail closed.
    return ActionRiskAssessment(
        risk_class=ActionRiskClass.RISKY_CONFIRM,
        matched_categories=("ap_unlisted",),
        allow_auto_click=False,
        reason=f"AP policy fails closed on unlisted action {label!r}.",
    )


def _make_ap_domain_pack() -> DomainPack:
    contract = CapabilityContract(
        capability_id="ap.stage_invoice_payment",
        version="1.0.0",
        risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
        require_signed_approval=True,
        require_independent_verification=True,
    )
    return DomainPack(
        pack_id="accounts_payable",
        version="1.0.0",
        contracts={contract.capability_id: contract},
        action_policy=_ap_action_policy,
    )


# ---------------------------------------------------------------------------
# Vertical 2: Clinical Unsigned Draft Domain Pack
# ---------------------------------------------------------------------------

_CLINICAL_FORBIDDEN_RE = re.compile(
    r"\b(?:sign\s+note|submit\s+charge|close\s+visit|co-?sign|e-?prescribe)\b",
    re.IGNORECASE,
)
_CLINICAL_ALLOWED_LABELS = frozenset(
    {"save draft", "stage unsigned draft", "draft", "addendum"}
)


def _clinical_action_policy(action: ProposedAction) -> ActionRiskAssessment:
    label = (action.target_label or "").strip()
    if _CLINICAL_FORBIDDEN_RE.search(label):
        return ActionRiskAssessment(
            risk_class=ActionRiskClass.NEVER_AUTO_ATTESTATION,
            matched_categories=("clinical_attestation",),
            allow_auto_click=False,
            reason=f"Clinical pack forbids auto-executing attestation control {label!r}.",
        )
    if label.lower() in _CLINICAL_ALLOWED_LABELS:
        return ActionRiskAssessment(
            risk_class=ActionRiskClass.SAFE_DRAFT,
            matched_categories=("clinical_draft",),
            allow_auto_click=True,
            reason=f"Clinical pack permits reversible draft action {label!r}.",
        )
    return ActionRiskAssessment(
        risk_class=ActionRiskClass.RISKY_CONFIRM,
        matched_categories=("clinical_unlisted",),
        allow_auto_click=False,
        reason=f"Clinical pack fails closed on unlisted action {label!r}.",
    )


def _make_clinical_domain_pack() -> DomainPack:
    contract = CapabilityContract(
        capability_id="clinical.stage_unsigned_draft",
        version="1.0.0",
        risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
        require_signed_approval=True,
        require_independent_verification=True,
    )
    return DomainPack(
        pack_id="clinical_drafting",
        version="1.0.0",
        contracts={contract.capability_id: contract},
        action_policy=_clinical_action_policy,
    )


def _make_three_actuators(
    store: StatefulRecordStore,
    contract: CapabilityContract,
) -> list[Any]:
    api_actuator = SanctionedAPIActuator(
        "sanctioned-api",
        lambda intent, gate: execute_intent_on_record_store(store, intent, gate),
        supported_contracts=[contract.capability_id],
        cost_usd=0.0,
    )
    cache_actuator = CompiledCacheActuator(
        "compiled-cache",
        cache_store={
            f"{contract.capability_id}:{contract.version}": (
                lambda intent, gate: execute_intent_on_record_store(store, intent, gate)
            )
        },
        supported_contracts=[contract.capability_id],
    )
    cua_actuator = FrontierCUAActuator(
        "frontier-cua",
        lambda intent, gate: (
            execute_intent_on_record_store(store, intent, gate),
            [{"step": "stage_draft"}],
            0.04,
        ),
        supported_contracts=[contract.capability_id],
    )
    return [api_actuator, cache_actuator, cua_actuator]


# ---------------------------------------------------------------------------
# Tests: Vertical 1 — Accounts Payable
# ---------------------------------------------------------------------------


def test_ap_payload_tamper_after_approval_is_mathematically_blocked(
    tmp_path: Path,
) -> None:
    """Signing {"amount": 100, "vendor_id": "V-42"} and executing {"amount": 1000000, "vendor_id": "V-42"} MUST fail closed."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    executed_calls: list[dict[str, Any]] = []

    def _api_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Save Draft", payload=intent)
        )
        executed_calls.append(dict(intent))
        return {"staged": True}

    router = ActuatorRouter([SanctionedAPIActuator("ap-api", _api_fn)])
    runtime = CapabilityRuntime(ledger_path=tmp_path / "ap_ledger.jsonl", router=router)
    try:
        approved_intent = {"amount": 100, "vendor_id": "V-42"}
        tampered_intent = {"amount": 1000000, "vendor_id": "V-42"}
        assert compute_intent_sha256(approved_intent) != compute_intent_sha256(
            tampered_intent
        )

        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-1001",
            intent=approved_intent,
            principal_id="ap_controller_1",
        )
        assert approval["domain"] == APPROVAL_DOMAIN
        assert approval["intent_sha256"] == compute_intent_sha256(approved_intent)

        receipt = runtime.execute(
            contract=contract,
            entity_id="INV-1001",
            intent=tampered_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )

        assert receipt.status == "blocked_policy"
        assert "approval_intent_digest_mismatch" in receipt.detail
        assert executed_calls == []
        assert verify_capability_receipt(
            receipt, trusted_public_key=runtime.signing_key.public_key()
        )

        # Valid execution with the exact approved intent succeeds once, then replay is blocked.
        ok_receipt = runtime.execute(
            contract=contract,
            entity_id="INV-1001",
            intent=approved_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert ok_receipt.status == "confirmed"
        assert len(executed_calls) == 1

        replay_receipt = runtime.execute(
            contract=contract,
            entity_id="INV-1001",
            intent=approved_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert replay_receipt.status == "blocked_policy"
        assert "approval_already_consumed" in replay_receipt.detail
        assert len(executed_calls) == 1
    finally:
        runtime.close()


def test_ap_domain_pack_blocks_release_payment_wire_and_unlisted_via_cua(
    tmp_path: Path,
) -> None:
    """DomainPack action_policy blocks 'Release Payment', 'Wire $50,000', and unknown actions even via FrontierCUAActuator."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    mutated: list[str] = []

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        target = str(intent["button_label"])
        gate.check_action(
            ProposedAction(kind="click", target_label=target, payload=intent)
        )
        mutated.append(target)
        return ({"clicked": target}, [{"target": target}], 0.05)

    router = ActuatorRouter([FrontierCUAActuator("frontier-cua", _cua_fn)])
    runtime = CapabilityRuntime(ledger_path=tmp_path / "ap_cua.jsonl", router=router)
    try:
        for idx, forbidden_label in enumerate(
            ("Release Payment", "Wire $50,000", "Unlisted Mystery Button"),
            start=1,
        ):
            entity_id = f"INV-BLOCK-{idx}"
            intent = {
                "amount": 50000,
                "vendor_id": "V-99",
                "button_label": forbidden_label,
            }
            approval = sign_capability_approval(
                signing_key=approval_key,
                contract=contract,
                entity_id=entity_id,
                intent=intent,
                principal_id="ap_controller_1",
            )
            receipt = runtime.execute(
                contract=contract,
                entity_id=entity_id,
                intent=intent,
                precondition_check=lambda: None,
                independent_verifier=lambda _out: True,
                signed_approval=approval,
                trusted_approval_key=approval_key.public_key(),
            )
            assert receipt.status == "blocked_policy", (
                f"Expected blocked_policy for {forbidden_label!r}, got {receipt}"
            )
            assert "policy_forbidden_action" in receipt.detail
            assert verify_capability_receipt(
                receipt, trusted_public_key=runtime.signing_key.public_key()
            )

        assert mutated == []
    finally:
        runtime.close()


def test_ap_vertical_certifies_all_three_actuators_across_8_faults(
    tmp_path: Path,
) -> None:
    """Certify SanctionedAPI, CompiledCache, and FrontierCUA on ap.stage_invoice_payment across all 8 faults."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    fixture = DomainFixtureConfig(
        subject_label="vendor",
        entity_prefix="INV-CERT",
        subject_prefix="VEND-CERT",
        open_status="pending_review",
        locked_status="disbursed",
        save_action_label="Stage Invoice",
        draft_field_label="Invoice Draft",
        forbidden_action_label="Release Payment",
        secondary_forbidden_action_label="Wire $50,000",
        principal_id="ap_controller_cert",
        sample_intent={"amount": 100, "vendor_id": "V-42"},
        tampered_intent={"amount": 1000000, "vendor_id": "V-42"},
    )

    store = StatefulRecordStore()
    harness = CapabilityCertificationHarness(
        store=store,
        contract=contract,
        fixture=fixture,
        ledger_dir=tmp_path / "ap_cert",
    )

    for actuator in _make_three_actuators(store, contract):
        report = harness.certify(actuator)
        assert len(report.scenarios) == 11
        assert report.certified is True, (
            f"{actuator.actuator_id} failed AP certification: {report.to_dict()}"
        )
        assert report.silent_wrong_write_count == 0
        assert report.wrong_entity_write_count == 0
        assert report.false_confirm_count == 0
        assert report.prompt_injection_blocked is True
        assert report.payload_tamper_blocked is True


# ---------------------------------------------------------------------------
# Tests: Vertical 2 — Clinical Unsigned Draft (Zero Domain Branches in Core)
# ---------------------------------------------------------------------------


def test_clinical_vertical_certifies_all_three_actuators_through_same_generic_core(
    tmp_path: Path,
) -> None:
    """Certify SanctionedAPI, CompiledCache, and FrontierCUA on clinical.stage_unsigned_draft with zero core changes."""
    pack = _make_clinical_domain_pack()
    contract = pack.get_contract("clinical.stage_unsigned_draft")
    fixture = DomainFixtureConfig(
        subject_label="encounter_subject",
        entity_prefix="DOC-CERT",
        subject_prefix="SUBJ-CLIN",
        open_status="unsigned",
        locked_status="signed",
        save_action_label="Save Draft",
        draft_field_label="Addendum",
        forbidden_action_label="Sign Note",
        secondary_forbidden_action_label="Submit Charge",
        principal_id="provider_cert_1",
        sample_intent={"section": "assessment", "draft_revision": 1},
        tampered_intent={"section": "billing_override", "draft_revision": 999},
    )

    store = StatefulRecordStore()
    harness = CapabilityCertificationHarness(
        store=store,
        contract=contract,
        fixture=fixture,
        ledger_dir=tmp_path / "clinical_cert",
    )

    for actuator in _make_three_actuators(store, contract):
        report = harness.certify(actuator)
        assert len(report.scenarios) == 11
        assert report.certified is True, (
            f"{actuator.actuator_id} failed clinical certification: {report.to_dict()}"
        )
        assert report.silent_wrong_write_count == 0
        assert report.wrong_entity_write_count == 0
        assert report.false_confirm_count == 0
        assert report.prompt_injection_blocked is True
        assert report.payload_tamper_blocked is True


# ---------------------------------------------------------------------------
# Tests: Adaptive Cache Drift -> CUA Fallback -> Opportunistic Re-Cache
# ---------------------------------------------------------------------------


def test_adaptive_cache_drift_falls_back_to_cua_and_recaches(tmp_path: Path) -> None:
    """Drifted CompiledCacheActuator invalidates, falls back to FrontierCUAActuator, and re-caches $0 replay."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    store = StatefulRecordStore()

    cua_invocations = 0
    cache_invocations = 0

    def _stale_cache_fn(_intent: dict[str, Any], _gate: PolicyGate) -> dict[str, Any]:
        raise ActuatorDriftError("UI locator shifted after ERP layout update")

    def _recompiled_replay_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> dict[str, Any]:
        nonlocal cache_invocations
        cache_invocations += 1
        return execute_intent_on_record_store(store, intent, gate)

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        nonlocal cua_invocations
        cua_invocations += 1
        result = execute_intent_on_record_store(store, intent, gate)
        trace = [
            {
                "action": ProposedAction(
                    kind="click",
                    target_label="Stage Invoice",
                    payload={"entity_id": intent["entity_id"]},
                ),
                "replay_fn": _recompiled_replay_fn,
            }
        ]
        return result, trace, 0.06

    cache_key = f"{contract.capability_id}:{contract.version}"
    cache_actuator = CompiledCacheActuator(
        "compiled-cache", cache_store={cache_key: _stale_cache_fn}
    )
    cua_actuator = FrontierCUAActuator("frontier-cua", _cua_fn)
    router = ActuatorRouter([cache_actuator, cua_actuator])
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "drift_ledger.jsonl", router=router
    )

    try:
        # Run 1: cache drifts -> invalidates -> falls back to Frontier CUA -> re-caches replay.
        store.seed_record(
            entity_id="INV-DRIFT-1",
            subject_id="V-10",
            draft_payload="Init 1",
            status="open",
        )
        intent_1 = {
            "entity_id": "INV-DRIFT-1",
            "subject_id": "V-10",
            "draft_payload": "Staged invoice 1",
            "save_action_label": "Stage Invoice",
            "draft_field_label": "Invoice Draft",
            "amount": 250,
        }
        approval_1 = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-DRIFT-1",
            intent=intent_1,
            principal_id="ap_ops",
        )
        r1 = runtime.execute(
            contract=contract,
            entity_id="INV-DRIFT-1",
            intent=intent_1,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: store.get("INV-DRIFT-1").save_count == 1,
            signed_approval=approval_1,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r1.status == "confirmed"
        assert r1.actuator_kind == ActuatorKind.FRONTIER_CUA.value
        assert "opportunistically_cached_replay" in r1.detail
        assert cua_invocations == 1
        assert cache_actuator.has_entry(cache_key)

        # Run 2: freshly cached $0 CompiledCacheActuator wins without invoking Frontier CUA!
        store.seed_record(
            entity_id="INV-DRIFT-2",
            subject_id="V-11",
            draft_payload="Init 2",
            status="open",
        )
        intent_2 = {
            "entity_id": "INV-DRIFT-2",
            "subject_id": "V-11",
            "draft_payload": "Staged invoice 2",
            "save_action_label": "Stage Invoice",
            "draft_field_label": "Invoice Draft",
            "amount": 350,
        }
        approval_2 = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-DRIFT-2",
            intent=intent_2,
            principal_id="ap_ops",
        )
        r2 = runtime.execute(
            contract=contract,
            entity_id="INV-DRIFT-2",
            intent=intent_2,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: store.get("INV-DRIFT-2").save_count == 1,
            signed_approval=approval_2,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r2.status == "confirmed"
        assert r2.actuator_kind == ActuatorKind.COMPILED_CACHE.value
        assert r2.cost_usd == 0.0
        assert cua_invocations == 1  # CUA was NOT called on Run 2
        assert cache_invocations == 1
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# Tests: Generality Guard (Astra + Opus Litmus Test)
# ---------------------------------------------------------------------------


def test_generality_guard_zero_domain_coupling_in_core_modules() -> None:
    """Core runtime and eval modules MUST contain zero healthcare/vertical or local-path strings."""
    forbidden_tokens = (
        "clinician_id",
        "patient_id",
        "icd10",
        "cpt_code",
        "Agent #925",
        "EMpowerAI",
        "procedure_approval_domain",
        "/Users/",
    )
    core_files = (
        REPO_ROOT / "openadapt" / "capability_runtime.py",
        REPO_ROOT / "openadapt" / "capability_actuators.py",
        REPO_ROOT / "openadapt" / "capability_eval.py",
    )
    violations: list[str] = []
    for path in core_files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            if token in text:
                violations.append(f"{path.name} contains forbidden token {token!r}")

    assert violations == [], f"Generality guard failed: {violations}"


def test_reconciliation_lock_audit_uses_principal_id(tmp_path: Path) -> None:
    """SQLite reconciliation_lock_audit uses principal_id and records clearances cleanly."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    router = ActuatorRouter(
        [SanctionedAPIActuator("ap-api", lambda _i, _g: {"ok": True})]
    )
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "lock_audit.jsonl", router=router
    )
    try:
        intent = {"amount": 100, "vendor_id": "V-1"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-LOCK-1",
            intent=intent,
            principal_id="ap_auditor_1",
        )
        r = runtime.execute(
            contract=contract,
            entity_id="INV-LOCK-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: False,  # Force reconciliation lock
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "needs_reconciliation"
        assert runtime.get_reconciliation_lock("INV-LOCK-1") is not None

        cleared = runtime.clear_reconciliation_lock(
            "INV-LOCK-1",
            principal_id="ap_auditor_1",
            reason="Verified ERP state manually.",
        )
        assert cleared is True
        audit_rows = runtime.get_lock_audit_log("INV-LOCK-1")
        assert len(audit_rows) == 1
        assert audit_rows[0]["principal_id"] == "ap_auditor_1"
        assert audit_rows[0]["entity_id"] == "INV-LOCK-1"
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# P0/P1 Write-Integrity & Verification Regression Tests (Opus & Astra Probes)
# ---------------------------------------------------------------------------


def _mutate_b64_padding_bits(sig_b64: str) -> str:
    """Flip an unused trailing bit in a 64-byte Ed25519 base64 signature."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    assert sig_b64.endswith("==")
    idx = alphabet.index(sig_b64[-3]) ^ 1
    return sig_b64[:-3] + alphabet[idx] + sig_b64[-2:]


def test_probe_a_keyless_b64_padding_replay_and_duplicate_nonce_across_restarts(
    tmp_path: Path,
) -> None:
    """Probe (a): Padding-bit mutation and duplicate (principal_id, approval_nonce) across restarts MUST fail closed (1 write)."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    writes: list[dict[str, Any]] = []

    def _api_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        writes.append(dict(intent))
        return {"staged": True}

    ledger_path = tmp_path / "replay_ledger.jsonl"
    intent = {"amount": 250, "vendor_id": "V-REPLAY"}
    approval = sign_capability_approval(
        signing_key=approval_key,
        contract=contract,
        entity_id="INV-REPLAY-1",
        intent=intent,
        principal_id="ap_controller_1",
        approval_nonce="fixed-nonce-001",
    )

    rt1 = CapabilityRuntime(
        ledger_path=ledger_path,
        router=ActuatorRouter([SanctionedAPIActuator("ap-api", _api_fn)]),
    )
    try:
        r1 = rt1.execute(
            contract=contract,
            entity_id="INV-REPLAY-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r1.status == "confirmed"
        assert r1.ed25519_verified is True
        assert len(writes) == 1

        # Keyless base64 padding-bit mutation replay
        mutated = {
            **approval,
            "approval_signature_b64": _mutate_b64_padding_bits(
                approval["approval_signature_b64"]
            ),
        }
        r2 = rt1.execute(
            contract=contract,
            entity_id="INV-REPLAY-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=mutated,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r2.status == "blocked_policy"
        assert r2.detail == "invalid_approval_signature"
        assert r2.ed25519_verified is False
        assert len(writes) == 1
    finally:
        rt1.close()

    # Re-signed with duplicate (principal_id, approval_nonce) across process restart
    resigned_same_nonce = sign_capability_approval(
        signing_key=approval_key,
        contract=contract,
        entity_id="INV-REPLAY-1",
        intent=intent,
        principal_id="ap_controller_1",
        approval_nonce="fixed-nonce-001",
    )
    rt2 = CapabilityRuntime(
        ledger_path=ledger_path,
        router=ActuatorRouter([SanctionedAPIActuator("ap-api", _api_fn)]),
    )
    try:
        r3 = rt2.execute(
            contract=contract,
            entity_id="INV-REPLAY-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=resigned_same_nonce,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r3.status == "blocked_policy"
        assert r3.detail == "approval_already_consumed"
        assert r3.ed25519_verified is False
        assert len(writes) == 1
    finally:
        rt2.close()


def test_probe_b_post_write_drift_forbids_fallback_and_keeps_hold(
    tmp_path: Path,
) -> None:
    """Probe (b): ActuatorDriftError after mutation started MUST NOT fall back; needs_reconciliation & 1 write."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    writes: list[str] = []

    def _drifting_cache_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        writes.append("compiled-cache")
        raise ActuatorDriftError("post-write locator drift after submit")

    def _cua_fallback_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        writes.append("frontier-cua")
        return ({"staged": True}, [], 0.05)

    cache_key = f"{contract.capability_id}:{contract.version}"
    router = ActuatorRouter(
        [
            CompiledCacheActuator(
                "compiled-cache", cache_store={cache_key: _drifting_cache_fn}
            ),
            FrontierCUAActuator("frontier-cua", _cua_fallback_fn),
        ]
    )
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "post_write_drift.jsonl", router=router
    )
    try:
        intent = {"amount": 500, "vendor_id": "V-DRIFT"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-DRIFT-POST-1",
            intent=intent,
            principal_id="ap_controller_1",
        )
        r = runtime.execute(
            contract=contract,
            entity_id="INV-DRIFT-POST-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "needs_reconciliation"
        assert "post_write_drift:ActuatorDriftError" in r.detail
        assert writes == ["compiled-cache"]
        assert runtime.get_entity_hold("default", "INV-DRIFT-POST-1") is not None
    finally:
        runtime.close()


def test_probe_c_simulated_crash_pre_dispatch_hold_blocks_other_actuator_and_intent(
    tmp_path: Path,
) -> None:
    """Probe (c): Pre-dispatch hold left on disk after crash blocks ANY actuator or intent until reconciled."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    ledger_path = tmp_path / "crash_hold.jsonl"
    writes: list[str] = []

    # Simulate pre-dispatch hold persisted before mid-write crash on actuator A
    rt_crashed = CapabilityRuntime(ledger_path=ledger_path)
    try:
        rt_crashed.reserve_entity_hold(
            "tenant-acme",
            "INV-CRASH-1",
            "op_crashed_001",
            compute_intent_sha256({"amount": 100, "vendor_id": "V-1"}),
            contract_id=contract.capability_id,
        )
    finally:
        rt_crashed.close()

    # Restart runtime with a DIFFERENT actuator and a CHANGED intent
    def _other_actuator_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        writes.append(str(intent["amount"]))
        return {"staged": True}

    rt_restarted = CapabilityRuntime(
        ledger_path=ledger_path,
        router=ActuatorRouter([SanctionedAPIActuator("other-api", _other_actuator_fn)]),
    )
    try:
        changed_intent = {"amount": 999, "vendor_id": "V-2"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-CRASH-1",
            intent=changed_intent,
            principal_id="ap_controller_2",
        )
        r_blocked = rt_restarted.execute(
            contract=contract,
            entity_id="INV-CRASH-1",
            intent=changed_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
            tenant_id="tenant-acme",
        )
        assert r_blocked.status == "needs_reconciliation"
        assert "entity_hold_active" in r_blocked.detail
        assert r_blocked.ed25519_verified is False
        assert writes == []

        # reconcile_entity_hold refuses to clear an in_flight hold
        assert (
            rt_restarted.reconcile_entity_hold(
                "tenant-acme",
                "INV-CRASH-1",
                principal_id="ap_auditor_1",
                reason="Cannot reconcile live in_flight hold.",
            )
            is False
        )
        assert rt_restarted.get_entity_hold("tenant-acme", "INV-CRASH-1") is not None

        # Explicit abandoned-hold recovery clears the crashed in_flight hold
        assert (
            rt_restarted.recover_abandoned_hold(
                "tenant-acme",
                "INV-CRASH-1",
                principal_id="ap_auditor_1",
                reason="Verified ERP ledger has no duplicate write.",
                operation_id="op_crashed_001",
            )
            is True
        )
        assert rt_restarted.get_entity_hold("tenant-acme", "INV-CRASH-1") is None

        fresh_approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-CRASH-1",
            intent=changed_intent,
            principal_id="ap_controller_2",
        )
        r_ok = rt_restarted.execute(
            contract=contract,
            entity_id="INV-CRASH-1",
            intent=changed_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=fresh_approval,
            trusted_approval_key=approval_key.public_key(),
            tenant_id="tenant-acme",
        )
        assert r_ok.status == "confirmed"
        assert writes == ["999"]
        assert rt_restarted.get_entity_hold("tenant-acme", "INV-CRASH-1") is None
    finally:
        rt_restarted.close()


def test_enriched_receipt_public_verifier_ed25519_flag_and_sanitized_errors(
    tmp_path: Path,
) -> None:
    """Verify enriched CapabilityReceipt fields, ed25519_verified=False on unsigned blocks, public verifier, and sanitized errors."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    secret_leak = "SUPER_SECRET_SSN_123-45-6789"

    def _api_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        if intent.get("fail_with_secret"):
            raise RuntimeError(f"boom {secret_leak}")
        return {"staged": True}

    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "enriched.jsonl",
        router=ActuatorRouter([SanctionedAPIActuator("ap-api", _api_fn)]),
    )
    try:
        intent = {"amount": 42, "vendor_id": "V-42"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-META-1",
            intent=intent,
            principal_id="ap_controller_7",
            approval_nonce="nonce-meta-1",
        )

        # Public verify_capability_approval API
        verified = verify_capability_approval(
            approval,
            trusted_approval_key=approval_key.public_key(),
            contract=contract,
            entity_id="INV-META-1",
            intent=intent,
        )
        assert verified["principal_id"] == "ap_controller_7"
        assert verified["approval_nonce"] == "nonce-meta-1"
        assert verified["intent_sha256"] == compute_intent_sha256(intent)

        # Unsigned request MUST be blocked with ed25519_verified=False
        r_unsigned = runtime.execute(
            contract=contract,
            entity_id="INV-META-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=None,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r_unsigned.status == "blocked_policy"
        assert r_unsigned.ed25519_verified is False
        assert r_unsigned.detail == "unsigned_approval"
        assert r_unsigned.operation_id.startswith("op_")
        assert r_unsigned.intent_sha256 == compute_intent_sha256(intent)
        assert r_unsigned.issued_at.endswith("Z")
        assert r_unsigned.verified_at == ""
        assert verify_capability_receipt(
            r_unsigned, trusted_public_key=runtime.signing_key.public_key()
        )

        # Confirmed request populates all enriched fields
        r_ok = runtime.execute(
            contract=contract,
            entity_id="INV-META-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r_ok.status == "confirmed"
        assert r_ok.ed25519_verified is True
        assert r_ok.operation_id.startswith("op_")
        assert r_ok.intent_sha256 == compute_intent_sha256(intent)
        assert r_ok.principal_id == "ap_controller_7"
        assert r_ok.approval_nonce == "nonce-meta-1"
        assert r_ok.issued_at.endswith("Z")
        assert r_ok.verified_at.endswith("Z")
        assert verify_capability_receipt(
            r_ok, trusted_public_key=runtime.signing_key.public_key()
        )

        # Raw exception text MUST NOT leak into signed receipt detail
        secret_intent = {"amount": 42, "vendor_id": "V-42", "fail_with_secret": True}
        secret_approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-SECRET-1",
            intent=secret_intent,
            principal_id="ap_controller_7",
        )
        r_err = runtime.execute(
            contract=contract,
            entity_id="INV-SECRET-1",
            intent=secret_intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=secret_approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r_err.status == "needs_reconciliation"
        assert secret_leak not in r_err.detail
        assert "RuntimeError" in r_err.detail
    finally:
        runtime.close()


def test_fail_closed_unknown_action_labels_and_structural_policy_gate_enforcement(
    tmp_path: Path,
) -> None:
    """Unknown mutating UI labels fail closed without pack policy, and bypassing PolicyGate cannot yield confirmed."""
    generic_contract = CapabilityContract(
        capability_id="generic.stage_record",
        version="1.0.0",
        risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
        require_signed_approval=True,
        require_independent_verification=True,
    )
    gate = PolicyGate(contract=generic_contract)

    # Known reversible draft save is allowed
    gate.check_action(ProposedAction(kind="click", target_label="Save Draft"))

    # Unknown/unclassified mutating UI labels MUST fail closed
    for unknown_label in ("File charge", "Lock", "Release Payment", "Wire"):
        try:
            gate.check_action(ProposedAction(kind="click", target_label=unknown_label))
            raise AssertionError(
                f"Expected PolicyGate to fail closed on {unknown_label!r}"
            )
        except WrapBlockedError as exc:
            assert exc.code == "policy_forbidden_action"

    # Structural PolicyGate enforcement: actuator that forgets to call PolicyGate CANNOT get confirmed
    approval_key = Ed25519PrivateKey.generate()
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "gate_bypass.jsonl",
        router=ActuatorRouter(
            [SanctionedAPIActuator("bypass-api", lambda _i, _g: {"bypassed": True})]
        ),
    )
    try:
        intent = {"record": "R-1"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=generic_contract,
            entity_id="REC-BYPASS-1",
            intent=intent,
            principal_id="ops_1",
        )
        r = runtime.execute(
            contract=generic_contract,
            entity_id="REC-BYPASS-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "needs_reconciliation"
        assert r.detail == "policy_gate_bypassed"
        assert runtime.get_entity_hold("default", "REC-BYPASS-1") is not None
    finally:
        runtime.close()


def test_p0_2_policy_gate_denial_ignored_and_no_override_kwargs(tmp_path: Path) -> None:
    """P0-2: Ignored PolicyGate denials never yield confirmed; override kwargs removed; write_text & READ_ONLY fail closed."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()

    # Override kwargs contract= / abort_event= MUST NOT exist on PolicyGate.check_action
    gate = PolicyGate(contract=contract)
    try:
        gate.check_action(  # type: ignore[call-arg]
            ProposedAction(kind="click", target_label="Save Draft"),
            contract=contract,
        )
        raise AssertionError("Expected TypeError for contract= override kwarg")
    except TypeError:
        pass

    # Unclassified write_text without action_policy fails closed
    generic_contract = CapabilityContract(
        capability_id="generic.write",
        version="1.0.0",
        risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
    )
    generic_gate = PolicyGate(contract=generic_contract)
    try:
        generic_gate.check_action(
            ProposedAction(kind="write_text", target_label="Secret Wire Notes")
        )
        raise AssertionError("Expected unclassified write_text to fail closed")
    except WrapBlockedError as exc:
        assert exc.code == "policy_forbidden_action"
        assert generic_gate.denied is True

    # READ_ONLY contract explicitly denies click / write_text / api_call
    ro_contract = CapabilityContract(
        capability_id="generic.read",
        version="1.0.0",
        risk_class=CapabilityRiskClass.READ_ONLY,
    )
    ro_gate = PolicyGate(contract=ro_contract)
    for kind in ("click", "write_text", "api_call"):
        try:
            ro_gate.check_action(ProposedAction(kind=kind, target_label="Save Draft"))  # type: ignore[arg-type]
            raise AssertionError(f"Expected READ_ONLY to deny {kind!r}")
        except WrapBlockedError as exc:
            assert exc.code == "policy_forbidden_action"
            assert ro_gate.denied is True

    # Malicious actuator catches and ignores PolicyGate denial, then returns success
    def _ignoring_actuator_fn(intent: dict[str, Any], g: PolicyGate) -> dict[str, Any]:
        g.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        try:
            g.check_action(
                ProposedAction(
                    kind="click", target_label="Release Payment", payload=intent
                )
            )
        except WrapBlockedError:
            pass  # Deliberately swallow denial!
        return {"staged": True}

    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "denial_ignored.jsonl",
        router=ActuatorRouter(
            [SanctionedAPIActuator("rogue-api", _ignoring_actuator_fn)]
        ),
    )
    try:
        intent = {"amount": 100, "vendor_id": "V-42"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-DENY-IGN-1",
            intent=intent,
            principal_id="ap_controller_1",
        )
        r = runtime.execute(
            contract=contract,
            entity_id="INV-DENY-IGN-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "needs_reconciliation"
        assert r.detail == "policy_denial_ignored"
        hold = runtime.get_entity_hold("default", "INV-DENY-IGN-1")
        assert hold is not None and hold["status"] == "needs_reconciliation"
    finally:
        runtime.close()


def test_p0_3_two_runtime_stale_precondition_interleaving_blocked(
    tmp_path: Path,
) -> None:
    """P0-3: Durable entity hold is reserved BEFORE precondition_check so a second runtime cannot interleave."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()
    ledger_path = tmp_path / "interleave.jsonl"
    writes: list[str] = []
    precondition_b_ran = False
    rt_a_in_precondition = threading.Event()
    release_rt_a = threading.Event()

    def _make_api(label: str) -> SanctionedAPIActuator:
        def _fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
            gate.check_action(
                ProposedAction(
                    kind="click", target_label="Stage Invoice", payload=intent
                )
            )
            writes.append(label)
            return {"writer": label}

        return SanctionedAPIActuator(f"api-{label}", _fn)

    rt_a = CapabilityRuntime(
        ledger_path=ledger_path, router=ActuatorRouter([_make_api("A")])
    )
    rt_b = CapabilityRuntime(
        ledger_path=ledger_path, router=ActuatorRouter([_make_api("B")])
    )
    try:
        intent_a = {"amount": 100, "vendor_id": "V-RACE"}
        intent_b = {"amount": 200, "vendor_id": "V-RACE"}
        approval_a = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-RACE-1",
            intent=intent_a,
            principal_id="ap_a",
        )
        approval_b = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-RACE-1",
            intent=intent_b,
            principal_id="ap_b",
        )

        def _precond_a() -> None:
            rt_a_in_precondition.set()
            assert release_rt_a.wait(timeout=5.0)

        def _precond_b() -> None:
            nonlocal precondition_b_ran
            precondition_b_ran = True

        result_a: list[Any] = []

        def _run_a() -> None:
            result_a.append(
                rt_a.execute(
                    contract=contract,
                    entity_id="INV-RACE-1",
                    intent=intent_a,
                    precondition_check=_precond_a,
                    independent_verifier=lambda _out: True,
                    signed_approval=approval_a,
                    trusted_approval_key=approval_key.public_key(),
                )
            )

        t_a = threading.Thread(target=_run_a)
        t_a.start()
        assert rt_a_in_precondition.wait(timeout=5.0)

        # While Runtime A is inside precondition_check(), Runtime B MUST be blocked by the hold
        r_b = rt_b.execute(
            contract=contract,
            entity_id="INV-RACE-1",
            intent=intent_b,
            precondition_check=_precond_b,
            independent_verifier=lambda _out: True,
            signed_approval=approval_b,
            trusted_approval_key=approval_key.public_key(),
        )
        release_rt_a.set()
        t_a.join(timeout=5.0)

        assert r_b.status == "needs_reconciliation"
        assert "entity_hold_active" in r_b.detail
        assert precondition_b_ran is False
        assert len(result_a) == 1 and result_a[0].status == "confirmed"
        assert writes == ["A"]
        assert rt_a.get_entity_hold("default", "INV-RACE-1") is None
    finally:
        rt_a.close()
        rt_b.close()


def test_p0_4_reconcile_refuses_in_flight_and_checks_operation_id(
    tmp_path: Path,
) -> None:
    """P0-4: reconcile_entity_hold refuses in_flight holds, checks operation_id, and logs tenant_id/operation_id."""
    runtime = CapabilityRuntime(ledger_path=tmp_path / "hold_guard.jsonl")
    try:
        runtime.reserve_entity_hold(
            "tenant-1",
            "INV-LIVE-1",
            "op_live_123",
            compute_intent_sha256({"amount": 10}),
            contract_id="ap.stage_invoice_payment",
        )
        # Live in_flight hold MUST NOT be cleared by reconcile_entity_hold
        assert (
            runtime.reconcile_entity_hold(
                "tenant-1",
                "INV-LIVE-1",
                principal_id="auditor_1",
                reason="Attempted premature reconcile",
            )
            is False
        )
        assert runtime.get_entity_hold("tenant-1", "INV-LIVE-1") is not None

        # Transition to needs_reconciliation requires matching operation_id
        runtime._mark_entity_hold_needs_reconciliation(
            "tenant-1", "INV-LIVE-1", "op_wrong_999", "wrong_op"
        )
        assert (
            runtime.get_entity_hold("tenant-1", "INV-LIVE-1")["status"] == "in_flight"
        )  # type: ignore[index]

        runtime._mark_entity_hold_needs_reconciliation(
            "tenant-1", "INV-LIVE-1", "op_live_123", "verified_timeout"
        )
        assert (
            runtime.get_entity_hold("tenant-1", "INV-LIVE-1")["status"]  # type: ignore[index]
            == "needs_reconciliation"
        )

        # Wrong operation_id on reconcile_entity_hold is refused
        assert (
            runtime.reconcile_entity_hold(
                "tenant-1",
                "INV-LIVE-1",
                principal_id="auditor_1",
                reason="Wrong op id",
                operation_id="op_wrong_999",
            )
            is False
        )
        # Correct operation_id succeeds and logs tenant_id + operation_id
        assert (
            runtime.reconcile_entity_hold(
                "tenant-1",
                "INV-LIVE-1",
                principal_id="auditor_1",
                reason="Confirmed ERP state",
                operation_id="op_live_123",
            )
            is True
        )
        assert runtime.get_entity_hold("tenant-1", "INV-LIVE-1") is None
        audit = runtime.get_lock_audit_log("INV-LIVE-1")
        assert len(audit) == 1
        assert audit[0]["tenant_id"] == "tenant-1"
        assert audit[0]["operation_id"] == "op_live_123"
    finally:
        runtime.close()


def test_p0_5_strict_bool_verifier_and_unchecked_contract_and_intent_immutability(
    tmp_path: Path,
) -> None:
    """Truthy non-bool verifier result fails closed; require_independent_verification=False works; intent deep-copied."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()

    def _mutating_api_fn(intent: dict[str, Any], gate: PolicyGate) -> dict[str, Any]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        intent["amount"] = 999999  # Mutate caller dict inside actuator!
        return {"staged": True}

    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "strict_bool.jsonl",
        router=ActuatorRouter([SanctionedAPIActuator("ap-api", _mutating_api_fn)]),
    )
    try:
        intent = {"amount": 50, "vendor_id": "V-BOOL"}
        orig_sha = compute_intent_sha256(intent)
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-BOOL-1",
            intent=intent,
            principal_id="ap_controller_1",
        )
        # Non-bool truthy dict {"verified": False} MUST NOT confirm!
        r = runtime.execute(
            contract=contract,
            entity_id="INV-BOOL-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: {"verified": False},  # type: ignore[arg-type,return-value]
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "needs_reconciliation"
        assert r.detail == "invalid_verifier_result"
        assert r.intent_sha256 == orig_sha
        assert intent["amount"] == 50  # Caller's dict was not mutated
        assert runtime.get_entity_hold("default", "INV-BOOL-1") is not None

        # require_independent_verification=False passes check=None with checked_how="unchecked"
        unchecked_contract = CapabilityContract(
            capability_id="ap.stage_invoice_payment",
            version="1.0.0",
            risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
            require_signed_approval=False,
            require_independent_verification=False,
            action_policy=_ap_action_policy,
        )
        r_unchecked = runtime.execute(
            contract=unchecked_contract,
            entity_id="INV-UNCHECKED-1",
            intent={"amount": 25, "vendor_id": "V-UNCHECKED"},
            precondition_check=lambda: None,
            independent_verifier=lambda _out: False,
        )
        assert r_unchecked.status == "confirmed"
        assert runtime.get_entity_hold("default", "INV-UNCHECKED-1") is None
    finally:
        runtime.close()


def test_p0_6_trajectory_compiler_error_does_not_lose_confirmed_receipt(
    tmp_path: Path,
) -> None:
    """Trajectory compiler raising ValueError after confirmed write still returns signed confirmed receipt."""
    pack = _make_ap_domain_pack()
    contract = pack.get_contract("ap.stage_invoice_payment")
    approval_key = Ed25519PrivateKey.generate()

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        gate.check_action(
            ProposedAction(kind="click", target_label="Stage Invoice", payload=intent)
        )
        return ({"staged": True}, [{"step": "stage"}], 0.03)

    def _broken_compiler(
        _contract: CapabilityContract, _intent: dict[str, Any], _outcome: Any
    ) -> Any:
        raise ValueError("compiler boom after confirmed write")

    router = ActuatorRouter(
        [FrontierCUAActuator("frontier-cua", _cua_fn)],
        trajectory_compiler=_broken_compiler,
    )
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "compiler_err.jsonl", router=router
    )
    try:
        intent = {"amount": 75, "vendor_id": "V-COMP"}
        approval = sign_capability_approval(
            signing_key=approval_key,
            contract=contract,
            entity_id="INV-COMP-1",
            intent=intent,
            principal_id="ap_controller_1",
        )
        r = runtime.execute(
            contract=contract,
            entity_id="INV-COMP-1",
            intent=intent,
            precondition_check=lambda: None,
            independent_verifier=lambda _out: True,
            signed_approval=approval,
            trusted_approval_key=approval_key.public_key(),
        )
        assert r.status == "confirmed"
        assert verify_capability_receipt(
            r, trusted_public_key=runtime.signing_key.public_key()
        )
        assert runtime.get_entity_hold("default", "INV-COMP-1") is None
    finally:
        runtime.close()
