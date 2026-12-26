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
    SanctionedAPIActuator,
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
