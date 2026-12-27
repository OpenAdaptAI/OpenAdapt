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
    verify_capability_receipt,
)
from openadapt.desktop_native_adapter import ActionRiskAssessment, ActionRiskClass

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
        assert len(report.scenarios) == 8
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
        assert len(report.scenarios) == 8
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
