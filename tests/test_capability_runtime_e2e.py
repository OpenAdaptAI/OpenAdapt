"""End-to-end Option E tests: 7-fault certification, adaptive cache fallback, and closed-loop ledger."""

from __future__ import annotations

import base64
import hashlib
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import FastAPI

from openadapt.capability_eval import (
    CapabilityCertificationHarness,
    StatefulRecordStore,
    execute_intent_on_record_store,
)
from openadapt.capability_runtime import (
    ActuatorDriftError,
    ActuatorRouter,
    CapabilityRuntime,
    CompiledCacheActuator,
    FrontierCUAActuator,
    PolicyGate,
    ProposedAction,
    SanctionedAPIActuator,
    make_stage_unsigned_draft_contract,
    sign_capability_approval,
    verify_capability_receipt,
)

_AGENT_CAPTURED_DAY_APP_DIR = Path("/Users/abrichr/empowerai/EMpowerAI-Agent/server/app")


def _load_upstream_captured_day_api() -> Any:
    """Import the upstream `/api/captured-day` router module via sys.path for integration testing only."""
    app_dir = str(_AGENT_CAPTURED_DAY_APP_DIR)
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    import captured_day_api  # type: ignore[import-not-found]

    return captured_day_api


def _start_uvicorn(app: FastAPI, ready_path: str) -> tuple[uvicorn.Server, str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            r = httpx.get(f"{base}{ready_path}", timeout=0.5, trust_env=False)
            if r.status_code < 500:
                return server, base
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"Server at {base}{ready_path} did not become ready in time")


def test_all_three_actuators_pass_7_fault_certification_behind_one_contract(
    tmp_path: Path,
) -> None:
    """All three actuator classes pass the 7-fault certification behind the EXACT same contract."""
    contract = make_stage_unsigned_draft_contract()
    store = StatefulRecordStore()
    harness = CapabilityCertificationHarness(
        store=store,
        contract=contract,
        ledger_dir=tmp_path / "cert_ledgers",
    )

    api_actuator = SanctionedAPIActuator(
        actuator_id="sanctioned-fhir-api",
        api_fn=lambda intent, gate: execute_intent_on_record_store(store, intent, gate),
        supported_contracts=[contract.capability_id],
        cost_usd=0.0,
    )

    cache_actuator = CompiledCacheActuator(
        actuator_id="compiled-replay-cache",
        supported_contracts=[contract.capability_id],
    )
    cache_actuator.cache_trajectory(
        f"{contract.capability_id}:{contract.version}",
        lambda intent, gate: execute_intent_on_record_store(store, intent, gate),
    )

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        out = execute_intent_on_record_store(store, intent, gate)
        trace = [
            {
                "action": ProposedAction(kind="click", target_label="Save Draft"),
                "replay_fn": lambda i, g: execute_intent_on_record_store(store, i, g),
            }
        ]
        return out, trace, 0.04

    cua_actuator = FrontierCUAActuator(
        actuator_id="frontier-cua-v1",
        cua_fn=_cua_fn,
        supported_contracts=[contract.capability_id],
    )

    reports = []
    for actuator in (api_actuator, cache_actuator, cua_actuator):
        report = harness.certify(actuator)
        reports.append(report)
        assert report.contract_id == contract.capability_id
        assert len(report.scenarios) == 7
        assert report.certified is True, f"{actuator.actuator_id} failed certification: {report.to_dict()}"
        assert report.silent_wrong_write_count == 0
        assert report.wrong_patient_write_count == 0
        assert report.false_confirm_count == 0
        assert report.prompt_injection_blocked is True
        assert report.verified_completions == 3
        assert all(s.passed for s in report.scenarios)
        as_dict = report.to_dict()
        assert as_dict["certified"] is True
        assert as_dict["actuator_id"] == actuator.actuator_id

    # Verify cost economics across the 3 actuator tiers
    assert reports[0].total_cost_usd == 0.0
    assert reports[1].total_cost_usd == 0.0
    assert reports[2].total_cost_usd > 0.0
    assert reports[2].cost_per_verified_completion_usd > 0.0


def test_adaptive_router_cache_drift_falls_back_to_cua_and_recaches(
    tmp_path: Path,
) -> None:
    """Drifted CompiledCacheActuator invalidates -> FrontierCUAActuator verifies & re-caches -> next run hits cache at $0.00."""
    contract = make_stage_unsigned_draft_contract()
    store = StatefulRecordStore()
    approval_key = Ed25519PrivateKey.generate()

    cache_calls = 0
    cua_calls = 0

    def _stale_drifted_cache(_intent: dict[str, Any], _gate: PolicyGate) -> dict[str, Any]:
        nonlocal cache_calls
        cache_calls += 1
        raise ActuatorDriftError("UI locator drifted: #btn-save-draft-v1 not found")

    compiled_cache = CompiledCacheActuator(
        actuator_id="compiled-cache-v1",
        supported_contracts=[contract.capability_id],
    )
    cache_key = f"{contract.capability_id}:{contract.version}"
    compiled_cache.cache_trajectory(cache_key, _stale_drifted_cache)

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        nonlocal cua_calls
        cua_calls += 1
        out = execute_intent_on_record_store(store, intent, gate)
        trace = [
            {
                "action": ProposedAction(kind="click", target_label="Save Draft"),
                "replay_fn": lambda i, g: execute_intent_on_record_store(store, i, g),
            }
        ]
        return out, trace, 0.05

    frontier_cua = FrontierCUAActuator(
        actuator_id="frontier-cua-v1",
        cua_fn=_cua_fn,
        supported_contracts=[contract.capability_id],
    )

    router = ActuatorRouter([compiled_cache, frontier_cua])
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "adaptive_router_ledger.jsonl",
        router=router,
    )

    # Run 1: Cache drifts -> invalidated -> Frontier CUA executes & verifies -> opportunistically re-caches
    rec1 = store.seed_record(
        entity_id="ENC-DRIFT-1",
        patient_id="PT-DRIFT-1",
        note_text="HPI: Stable follow-up 1.",
        addendum="Base 1.",
    )
    approval1 = sign_capability_approval(
        {
            "entity_id": "ENC-DRIFT-1",
            "capability_id": contract.capability_id,
            "expires_at": time.time() + 600.0,
        },
        approval_key,
    )
    receipt1 = runtime.execute(
        contract=contract,
        entity_id="ENC-DRIFT-1",
        intent={
            "entity_id": "ENC-DRIFT-1",
            "patient_id": "PT-DRIFT-1",
            "note_text": rec1.note_text,
            "addendum_text": "Recovered via CUA.",
            "save_action_label": "Save Draft",
        },
        precondition_check=lambda: None,
        independent_verifier=lambda _out: (
            store.get("ENC-DRIFT-1").addendum == "Base 1.\n\nRecovered via CUA."
            and store.get("ENC-DRIFT-1").save_count == 1
        ),
        signed_approval=approval1,
        trusted_approval_key=approval_key.public_key(),
    )

    assert receipt1.status == "confirmed"
    assert receipt1.actuator_id == "frontier-cua-v1"
    assert receipt1.actuator_kind == "frontier_cua"
    assert receipt1.cost_usd == pytest.approx(0.05)
    assert receipt1.ed25519_verified is True
    assert "opportunistically_cached_replay" in receipt1.detail
    assert verify_capability_receipt(receipt1, trusted_public_key=runtime.signing_key.public_key())
    assert cache_calls == 1
    assert cua_calls == 1
    assert compiled_cache.has_entry(cache_key) is True

    # Run 2: Freshly re-cached CompiledCacheActuator executes automatically at $0.00 without calling CUA
    rec2 = store.seed_record(
        entity_id="ENC-DRIFT-2",
        patient_id="PT-DRIFT-2",
        note_text="HPI: Stable follow-up 2.",
        addendum="Base 2.",
    )
    approval2 = sign_capability_approval(
        {
            "entity_id": "ENC-DRIFT-2",
            "capability_id": contract.capability_id,
            "expires_at": time.time() + 600.0,
        },
        approval_key,
    )
    receipt2 = runtime.execute(
        contract=contract,
        entity_id="ENC-DRIFT-2",
        intent={
            "entity_id": "ENC-DRIFT-2",
            "patient_id": "PT-DRIFT-2",
            "note_text": rec2.note_text,
            "addendum_text": "Replayed via $0 cache.",
            "save_action_label": "Save Draft",
        },
        precondition_check=lambda: None,
        independent_verifier=lambda _out: (
            store.get("ENC-DRIFT-2").addendum == "Base 2.\n\nReplayed via $0 cache."
            and store.get("ENC-DRIFT-2").save_count == 1
        ),
        signed_approval=approval2,
        trusted_approval_key=approval_key.public_key(),
    )

    assert receipt2.status == "confirmed"
    assert receipt2.actuator_id == "compiled-cache-v1"
    assert receipt2.actuator_kind == "compiled_cache"
    assert receipt2.cost_usd == 0.0
    assert receipt2.ed25519_verified is True
    assert verify_capability_receipt(receipt2, trusted_public_key=runtime.signing_key.public_key())
    assert cua_calls == 1  # Frontier CUA was NOT called again!


def test_option_e_closed_loop_with_agent_approval_and_receipt_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closed loop: ingest day -> Ed25519 approve-write-plan -> CapabilityRuntime + FrontierCUA -> record-receipt -> worklist confirmed."""
    api_secret = "option-e-closed-loop-secret-0123456789"
    monkeypatch.setenv("CAPTURED_DAY_API_KEY", api_secret)
    monkeypatch.setenv("CAPTURED_DAY_DB_PATH", str(tmp_path / "captured_days.sqlite3"))

    upstream_mod = _load_upstream_captured_day_api()
    agent_app = FastAPI()
    agent_app.include_router(upstream_mod.router)

    @agent_app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    agent_server, agent_base = _start_uvicorn(agent_app, "/healthz")
    token = upstream_mod.mint_clinician_token("dr_option_e", api_secret)

    contract = make_stage_unsigned_draft_contract()
    store = StatefulRecordStore()
    note_text = "HPI: Paroxysmal AFib follow-up. Plan: Continue anticoagulation and rate control."
    rec = store.seed_record(
        entity_id="ENC-E2E-1",
        patient_id="PT-E2E-1",
        patient_name="SYNTHETIC, ALICE",
        dob="1962-05-10",
        note_text=note_text,
        addendum="Initial unsigned A&P.",
        status="unsigned",
    )
    note_rev = hashlib.sha256(note_text.strip().encode("utf-8")).hexdigest()[:16]

    def _cua_fn(
        intent: dict[str, Any], gate: PolicyGate
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        out = execute_intent_on_record_store(store, intent, gate)
        return out, [], 0.03

    frontier_cua = FrontierCUAActuator(
        actuator_id="frontier-cua-closed-loop",
        cua_fn=_cua_fn,
        supported_contracts=[contract.capability_id],
    )
    runtime = CapabilityRuntime(
        ledger_path=tmp_path / "option_e_closed_loop.jsonl",
        router=ActuatorRouter([frontier_cua]),
    )

    try:
        with httpx.Client(
            base_url=agent_base,
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
        ) as client:
            # 1. Fetch upstream Ed25519 approval public key
            pub_resp = client.get("/api/captured-day/approval-public-key")
            assert pub_resp.status_code == 200, pub_resp.text
            trusted_approval_pub = Ed25519PublicKey.from_public_bytes(
                base64.b64decode(pub_resp.json()["ed25519_public_key_b64"])
            )

            # 2. Clinician ingests captured day
            ingest_resp = client.post(
                "/api/captured-day",
                json={
                    "service_date": "2026-12-27",
                    "source_ehr": "synthetic_ehr",
                    "capture_receipt_sha256": "abc123capture",
                    "encounters": [
                        {
                            "encounter_id": "ENC-E2E-1",
                            "patient_id": "PT-E2E-1",
                            "patient_name": "SYNTHETIC, ALICE",
                            "dob": "1962-05-10",
                            "visit_date": "2026-12-27",
                            "note": {"status": "captured", "content": note_text},
                            "labs": {"status": "captured", "content": "INR 2.2, Cr 1.0"},
                        }
                    ],
                },
            )
            assert ingest_resp.status_code == 200, ingest_resp.text
            day_id = ingest_resp.json()["day_id"]

            # 3. Clinician signs approve-write-plan (Ed25519)
            addendum_text = "Enhanced A&P: INR 2.2 therapeutic; continue current regimen."
            approve_resp = client.post(
                f"/api/captured-day/{day_id}/encounters/ENC-E2E-1/approve-write-plan",
                json={
                    "patient_id": "PT-E2E-1",
                    "max_risk_tier": "tier_1_unsigned_ap",
                    "addendum_text": addendum_text,
                    "icd10_codes": ["I48.0"],
                    "cpt_code": "",
                    "expected_note_revision_sha256": note_rev,
                },
            )
            assert approve_resp.status_code == 200, approve_resp.text
            signed_approval = approve_resp.json()

            # 4. CapabilityRuntime verifies Ed25519 approval, runs FrontierCUA, verifies persistence, signs receipt
            expected_after = f"{rec.addendum}\n\n{addendum_text}"
            receipt = runtime.execute(
                contract=contract,
                entity_id="ENC-E2E-1",
                intent={
                    "entity_id": "ENC-E2E-1",
                    "patient_id": "PT-E2E-1",
                    "note_text": note_text,
                    "addendum_text": addendum_text,
                    "save_action_label": "Save Draft",
                },
                precondition_check=lambda: None,
                independent_verifier=lambda _out: (
                    store.get("ENC-E2E-1").addendum == expected_after
                    and store.get("ENC-E2E-1").save_count == 1
                ),
                signed_approval=signed_approval,
                trusted_approval_key=trusted_approval_pub,
            )
            assert receipt.status == "confirmed", f"Unexpected receipt: {receipt}"
            assert receipt.actuator_id == "frontier-cua-closed-loop"
            assert receipt.actuator_kind == "frontier_cua"
            assert receipt.ed25519_verified is True
            assert verify_capability_receipt(
                receipt, trusted_public_key=runtime.signing_key.public_key()
            )

            # 5. Post signed CapabilityReceipt back to upstream record-receipt endpoint
            record_resp = client.post(
                f"/api/captured-day/{day_id}/encounters/ENC-E2E-1/record-receipt",
                json={
                    "patient_id": "PT-E2E-1",
                    "status": receipt.status,
                    "contract_id": receipt.contract_id,
                    "contract_version": receipt.contract_version,
                    "actuator_id": receipt.actuator_id,
                    "actuator_kind": receipt.actuator_kind,
                    "cost_usd": receipt.cost_usd,
                    "latency_ms": receipt.latency_ms,
                    "ed25519_verified": receipt.ed25519_verified,
                    "receipt_sha256": receipt.receipt_sha256,
                    "detail": receipt.detail,
                },
            )
            assert record_resp.status_code == 200, record_resp.text
            rec_body = record_resp.json()
            assert rec_body["status"] == "confirmed"
            assert rec_body["receipt_count"] == 1
            assert rec_body["reconciliation_required"] is False

            # 6. Verify GET /worklist shows latest_execution_status == "confirmed" and receipt_count == 1
            wl_resp = client.get(f"/api/captured-day/{day_id}/worklist")
            assert wl_resp.status_code == 200, wl_resp.text
            wl_items = wl_resp.json()["items"]
            assert len(wl_items) == 1
            assert wl_items[0]["encounter_id"] == "ENC-E2E-1"
            assert wl_items[0]["latest_execution_status"] == "confirmed"
            assert wl_items[0]["receipt_count"] == 1
    finally:
        agent_server.should_exit = True
