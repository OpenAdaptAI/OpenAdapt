"""Tests for v1 WriteIntent <-> Option E CapabilityRuntime bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.capability_runtime import (
    ActuatorRouter,
    CapabilityRuntime,
    FrontierCUAActuator,
    PolicyGate,
    ProposedAction,
    sign_capability_approval,
    verify_capability_receipt,
)
from openadapt.ehr_write_intent_bridge import (
    contract_for_write_intent_action,
    execute_write_intent,
    sha256_text,
)
from openadapt.wrap_sdk import WrapBlockedError


def _sample_write_intent(*, payload_text: str, prior_text: str, action: str = "note.draft_append") -> dict:
    return {
        "operation_id": str(uuid4()),
        "tenant": "oa-clinic-a",
        "clinician": "oa-dr",
        "device": "oa-dev-1",
        "session": str(uuid4()),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        "worklist_id": str(uuid4()),
        "transport": "openadapt",
        "profile_version": "oa-v1",
        "target": {
            "patient": "oa-pt-1",
            "encounter": "oa-enc-1",
            "clinician": "oa-dr",
            "day": "2026-12-26",
            "name": "Synthetic Patient",
            "start": "09:00",
            "status": "arrived",
            "kind": "outpatient",
        },
        "note": "oa-note-1",
        "revision": "oa-rev-1",
        "action": action,
        "destination": "oa-ap-field",
        "payload_sha256": sha256_text(payload_text),
        "prior_state_sha256": sha256_text(prior_text),
        "approval_id": str(uuid4()),
    }


def test_write_intent_executes_verified_across_api_and_cua_and_blocks_drift(tmp_path: Path) -> None:
    approval_key = Ed25519PrivateKey.generate()
    live = {
        "patient": "oa-pt-1",
        "encounter": "oa-enc-1",
        "note": "oa-note-1",
        "revision": "oa-rev-1",
        "prior_text": "Baseline A/P.",
        "note_status": "unsigned",
    }
    written_store = {"text": live["prior_text"]}

    def _cua_write(intent: dict, gate: PolicyGate):
        gate.check_action(
            ProposedAction(kind="click", target_label="Save Draft", payload={}),
            contract=contract_for_write_intent_action(intent["action"]),
        )
        written_store["text"] = f"{written_store['text']}\n\n{intent['addendum_text']}"
        return {"saved": True}, [], 0.03

    cua = FrontierCUAActuator(
        actuator_id="cua-1",
        cua_fn=_cua_write,
        supported_contracts=["note.draft_append"],
    )
    rt = CapabilityRuntime(
        ledger_path=tmp_path / "wi_ledger.jsonl",
        router=ActuatorRouter([cua]),
    )

    payload = "Reviewed Echo; continue apixaban."
    wi = _sample_write_intent(payload_text=payload, prior_text=live["prior_text"])
    now_ts = datetime.now(timezone.utc).timestamp()
    approval = sign_capability_approval(
        {
            "capability_id": "note.draft_append",
            "entity_id": "oa-enc-1",
            "patient_id": "oa-pt-1",
            "addendum_text": payload,
            "approved_by": "oa-dr",
            "clinician_approved": True,
            "approved_at": now_ts,
            "expires_at": now_ts + 600,
        },
        approval_key,
    )

    # 1. Happy path via FrontierCUAActuator -> confirmed + Ed25519 receipt
    receipt = execute_write_intent(
        rt,
        write_intent=wi,
        payload_text=payload,
        signed_approval=approval,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: written_store["text"].endswith(payload),
    )
    assert receipt.status == "confirmed"
    assert verify_capability_receipt(receipt, trusted_public_key=rt.signing_key.public_key())

    # 2. Replaying same single-use approval is blocked!
    replay_res = execute_write_intent(
        rt,
        write_intent=wi,
        payload_text=payload,
        signed_approval=approval,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: True,
    )
    assert replay_res.status == "blocked_policy"

    # 3. Concurrent edit (prior_state_sha256 mismatch) is blocked BEFORE actuation!
    live["prior_text"] = "Clinician edited this manually."
    approval2 = sign_capability_approval(
        {
            "capability_id": "note.draft_append",
            "entity_id": "oa-enc-1",
            "patient_id": "oa-pt-1",
            "addendum_text": payload,
            "approved_by": "oa-dr",
            "clinician_approved": True,
            "approved_at": now_ts + 1,
            "expires_at": now_ts + 601,
        },
        approval_key,
    )
    drift_res = execute_write_intent(
        rt,
        write_intent=wi,
        payload_text=payload,
        signed_approval=approval2,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: True,
    )
    assert drift_res.status == "blocked_precondition"

    # 4. Payload hash tampering raises WrapBlockedError immediately
    with pytest.raises(WrapBlockedError):
        execute_write_intent(
            rt,
            write_intent=wi,
            payload_text="Tampered payload!",
            signed_approval=approval2,
            trusted_approval_key=approval_key.public_key(),
            read_live_state=lambda: dict(live),
            independent_verifier=lambda _out: True,
        )


def test_epic_and_ecw_charge_actions_supported_with_expected_risk_classes() -> None:
    from openadapt.capability_runtime import CapabilityRiskClass

    fill_contract = contract_for_write_intent_action("em_charge.fill")
    file_contract = contract_for_write_intent_action("em_charge.file")
    assert fill_contract.risk_class == CapabilityRiskClass.REVERSIBLE_DRAFT
    assert file_contract.risk_class == CapabilityRiskClass.HIGH_RISK_WRITE
    assert fill_contract.require_signed_approval is True
    assert file_contract.require_signed_approval is True
    assert fill_contract.require_independent_verification is True
    assert file_contract.require_independent_verification is True


def test_converged_agent_write_order_and_guard_sha256_verification(tmp_path: Path) -> None:
    from openadapt.ehr_write_intent_bridge import approval_digest, execute_write_order

    approval_key = Ed25519PrivateKey.generate()
    prior_state = '{"los":"empty"}'
    payload = '{"cpt":"99213","diagnoses":["I48.0"],"modifiers":[],"units":1}'
    after_sha = sha256_text('{"los":"entered","cpt":"99213"}')
    guard_sha = sha256_text("panel-guard-v1")
    live = {
        "patient": "oa-pt-1",
        "encounter": "oa-enc-1",
        "note": "oa-note-1",
        "revision": "oa-rev-1",
        "prior_text": prior_state,
        "guard_sha256": guard_sha,
        "note_status": "signed",
    }

    filled: list[str] = []

    def _fill_fn(intent: dict, gate: PolicyGate):
        gate.check_action(
            ProposedAction(kind="type", target_label="Level of Service", payload={"cpt": "99213"}),
            contract=contract_for_write_intent_action(intent["action"]),
        )
        filled.append(intent["addendum_text"])
        return {"filled": True}, [], 0.0

    cua = FrontierCUAActuator(
        actuator_id="cua-epic",
        cua_fn=_fill_fn,
        supported_contracts=["em_charge.fill", "em_charge.file"],
    )
    rt = CapabilityRuntime(
        ledger_path=tmp_path / "order_ledger.jsonl",
        router=ActuatorRouter([cua]),
    )

    wi = _sample_write_intent(payload_text=payload, prior_text=prior_state, action="em_charge.fill")
    wi["guard_sha256"] = guard_sha
    now_ts = datetime.now(timezone.utc).timestamp()
    # Agent Approval carries NO raw clinical text — only intent_sha256 binding WriteIntent + after_state_sha256.
    approval = sign_capability_approval(
        {
            "approval_id": wi["approval_id"],
            "operation_id": wi["operation_id"],
            "intent_sha256": approval_digest(wi, after_sha),
            "capability_id": "em_charge.fill",
            "entity_id": "oa-enc-1",
            "patient_id": "oa-pt-1",
            "approved_by": "oa-dr",
            "clinician_approved": True,
            "approved_at": now_ts,
            "expires_at": now_ts + 300,
        },
        approval_key,
    )
    order = {
        "intent": wi,
        "payload": payload,
        "after_state_sha256": after_sha,
        "approval": approval,
    }

    # 1. Tampered after_state_sha256 fails intent_sha256 verification before runtime execution.
    with pytest.raises(WrapBlockedError, match="intent_sha256"):
        execute_write_order(
            rt,
            write_order={**order, "after_state_sha256": sha256_text("different-after-state")},
            trusted_approval_key=approval_key.public_key(),
            read_live_state=lambda: dict(live),
            independent_verifier=lambda _out: True,
        )
    assert filled == []

    # 2. Happy path executes and verifies Ed25519 receipt.
    receipt = execute_write_order(
        rt,
        write_order=order,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: len(filled) == 1,
    )
    assert receipt.status == "confirmed"
    assert verify_capability_receipt(receipt, trusted_public_key=rt.signing_key.public_key())

    # 3. Replay of the same approval is blocked.
    replay = execute_write_order(
        rt,
        write_order=order,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: True,
    )
    assert replay.status == "blocked_policy"

    # 4. Guard state drift blocks em_charge.file BEFORE actuation.
    wi_file = _sample_write_intent(payload_text=payload, prior_text=prior_state, action="em_charge.file")
    wi_file["guard_sha256"] = guard_sha
    approval_file = sign_capability_approval(
        {
            "approval_id": wi_file["approval_id"],
            "operation_id": wi_file["operation_id"],
            "intent_sha256": approval_digest(wi_file, after_sha),
            "capability_id": "em_charge.file",
            "entity_id": "oa-enc-1",
            "patient_id": "oa-pt-1",
            "approved_by": "oa-dr",
            "clinician_approved": True,
            "approved_at": now_ts + 2,
            "expires_at": now_ts + 302,
        },
        approval_key,
    )
    drifted_live = {**live, "guard_sha256": sha256_text("panel-changed")}
    drift_receipt = execute_write_order(
        rt,
        write_order={
            "intent": wi_file,
            "payload": payload,
            "after_state_sha256": after_sha,
            "approval": approval_file,
        },
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(drifted_live),
        independent_verifier=lambda _out: True,
    )
    assert drift_receipt.status == "blocked_precondition"
    assert len(filled) == 1


def test_agent_procedure_order_domain_separated_execution_and_guards(tmp_path: Path) -> None:
    import base64
    import json

    from openadapt.ehr_write_intent_bridge import (
        execute_procedure_order,
        procedure_approval_message,
    )

    approval_key = Ed25519PrivateKey.generate()
    guard_sha = sha256_text("proc-panel-before")
    expected_sha = sha256_text("proc-panel-after")
    live = {
        "patient": "oa-p-0",
        "encounter": "oa-e-0",
        "session": "oa-case-0",
        "guard_sha256": guard_sha,
    }
    filed_codes: list[str] = []

    def _file_proc(intent: dict, gate: PolicyGate):
        gate.check_action(
            ProposedAction(kind="click", target_label="File professional charge", payload=intent["line"]),
            contract=contract_for_write_intent_action(intent["action"]),
        )
        filed_codes.append(intent["line"]["code"])
        return {"filed": intent["line"]["code"]}, [], 0.0

    cua = FrontierCUAActuator(
        actuator_id="cua-proc",
        cua_fn=_file_proc,
        supported_contracts=["procedure_charge.post"],
    )
    rt = CapabilityRuntime(
        ledger_path=tmp_path / "proc_ledger.jsonl",
        router=ActuatorRouter([cua]),
    )

    def _make_intent() -> str:
        return json.dumps(
            {
                "action": "procedure_charge.post",
                "destination": "synthetic-professional-v1",
                "tenant": "oa-" + "0" * 40,
                "device": "oa-" + "1" * 40,
                "clinician": "oa-dr",
                "session": str(uuid4()),
                "operation_id": str(uuid4()),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
                "target": {
                    "site": "Clinic A",
                    "day": "2026-12-26",
                    "start": "08:00",
                    "patient": "oa-p-0",
                    "name": "Example Patient",
                    "encounter": "oa-e-0",
                    "session": "oa-case-0",
                    "unit": "EP lab",
                    "operator": "oa-dr",
                    "status": "completed",
                },
                "guard_sha256": guard_sha,
                "expected": expected_sha,
                "review": "a" * 64,
                "line": {"code": "93655", "units": 1, "modifiers": [], "diagnoses": ["I48.0"]},
                "primary": "93656",
            },
            separators=(",", ":"),
        )

    # 1. Raw-JSON signature (missing domain prefix) is rejected by CapabilityRuntime.
    raw_intent_json = _make_intent()
    raw_sig = base64.b64encode(approval_key.sign(raw_intent_json.encode("utf-8"))).decode("ascii")
    bad_domain = execute_procedure_order(
        rt,
        intent_json=raw_intent_json,
        signature=raw_sig,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: True,
    )
    assert bad_domain.status == "blocked_policy"
    assert filed_codes == []

    # 2. Properly domain-separated signature executes, verifies, and returns signed receipt.
    intent_json = _make_intent()
    good_sig = base64.b64encode(approval_key.sign(procedure_approval_message(intent_json))).decode("ascii")
    ok_receipt = execute_procedure_order(
        rt,
        intent_json=intent_json,
        signature=good_sig,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: filed_codes == ["93655"],
    )
    assert ok_receipt.status == "confirmed"
    assert verify_capability_receipt(ok_receipt, trusted_public_key=rt.signing_key.public_key())

    # 3. Replay of the same signed procedure order is blocked.
    replay = execute_procedure_order(
        rt,
        intent_json=intent_json,
        signature=good_sig,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: True,
    )
    assert replay.status == "blocked_policy"

    # 4. Session drift is blocked before actuation; failed readback locks reconciliation.
    intent_json_2 = _make_intent()
    sig_2 = base64.b64encode(approval_key.sign(procedure_approval_message(intent_json_2))).decode("ascii")
    session_drift = execute_procedure_order(
        rt,
        intent_json=intent_json_2,
        signature=sig_2,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: {**live, "session": "oa-case-1"},
        independent_verifier=lambda _out: True,
    )
    assert session_drift.status == "blocked_precondition"
    assert filed_codes == ["93655"]

    intent_json_3 = _make_intent()
    sig_3 = base64.b64encode(approval_key.sign(procedure_approval_message(intent_json_3))).decode("ascii")
    unverified = execute_procedure_order(
        rt,
        intent_json=intent_json_3,
        signature=sig_3,
        trusted_approval_key=approval_key.public_key(),
        read_live_state=lambda: dict(live),
        independent_verifier=lambda _out: False,
    )
    assert unverified.status == "needs_reconciliation"
    assert rt.get_reconciliation_lock("oa-e-0") is not None
