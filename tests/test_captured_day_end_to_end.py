"""End-to-end tests for CapturedDayPipeline + Multi-Topology GroundingRouter."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from playwright.sync_api import sync_playwright
from pydantic import BaseModel

from openadapt.captured_day import CaptureStatus
from openadapt.captured_day_pipeline import (
    ApprovedWritePlan,
    CapturedDayPipeline,
    ComputeTopology,
    GroundingRouteConfig,
    GroundingRouter,
    WriteRiskTier,
)
from openadapt.wrap_sdk import WrapBlockedError


class _MiniSaveReq(BaseModel):
    cpt_code: str = ""
    icd10_codes: list[str] = []
    addendum_text: str = ""


def _build_mini_emr_app() -> FastAPI:
    app = FastAPI()
    db = {
        "ENC-1": {
            "patient_id": "PT-1",
            "patient_name": "SYNTHETIC, ALICE",
            "dob": "1962-05-10",
            "note": "HPI: Persistent AFib. Plan: Increase metoprolol.",
            "saved": None,
        },
        "ENC-2": {
            "patient_id": "PT-2",
            "patient_name": "SYNTHETIC, BOB",
            "dob": "1955-08-22",
            "note": "HPI: Stable HTN. Plan: Continue home BP checks.",
            "saved": None,
        },
    }

    @app.post("/api/{eid}/save")
    def save(eid: str, req: _MiniSaveReq):
        db[eid]["saved"] = req.model_dump()
        return {"status": "saved"}

    @app.get("/emr/{eid}", response_class=HTMLResponse)
    def view(eid: str):
        e = db[eid]
        s = e["saved"] or {}
        st = "persisted" if e["saved"] else "uncommitted"
        return f"""<!DOCTYPE html><html><body>
        <div id="patient-banner" data-patient-id="{e['patient_id']}" data-encounter-id="{eid}"
             data-patient-name="{e['patient_name']}" data-dob="{e['dob']}">{e['patient_name']}</div>
        <pre id="clinical-note">{e['note']}</pre>
        <span id="save-status" data-status="{st}">{st}</span>
        <select id="cpt-select">
          <option value=""></option>
          <option value="99213" {"selected" if s.get("cpt_code")=="99213" else ""}>99213</option>
          <option value="99214" {"selected" if s.get("cpt_code")=="99214" else ""}>99214</option>
        </select>
        <input id="icd10-input" value="{', '.join(s.get('icd10_codes', []))}" />
        <textarea id="addendum-textarea">{s.get('addendum_text', '')}</textarea>
        <button id="btn-save-coding" onclick="doSave()">Save</button>
        <script>
        async function doSave() {{
          await fetch('/api/{eid}/save', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{
              cpt_code: document.getElementById('cpt-select').value,
              icd10_codes: document.getElementById('icd10-input').value.split(',').map(x=>x.trim()).filter(Boolean),
              addendum_text: document.getElementById('addendum-textarea').value
            }})
          }});
          const el = document.getElementById('save-status');
          el.setAttribute('data-status', 'persisted');
          el.textContent = 'persisted';
        }}
        </script></body></html>"""

    return app


def test_grounding_router_supports_all_topologies_and_enforces_baa() -> None:
    router = GroundingRouter(
        [
            GroundingRouteConfig(ComputeTopology.WORKSTATION),
            GroundingRouteConfig(ComputeTopology.LAN_APPLIANCE, endpoint_url="https://192.168.1.42:8443"),
            GroundingRouteConfig(ComputeTopology.PHONE, endpoint_url="https://iphone.local:8443"),
            GroundingRouteConfig(ComputeTopology.CLOUD_BAA, endpoint_url="https://vertex.example.com", baa_signed=True),
        ]
    )
    # Deterministic replay runs on workstation (0 VLM calls)
    assert router.select_active_route(requires_vlm=False).topology == ComputeTopology.WORKSTATION
    # VLM fallback routes to authorized LAN appliance
    assert router.select_active_route(requires_vlm=True).topology == ComputeTopology.LAN_APPLIANCE

    # Phone-only fallback works on .local
    phone_router = GroundingRouter([GroundingRouteConfig(ComputeTopology.PHONE, endpoint_url="https://iphone.local:8443")])
    assert phone_router.select_active_route(requires_vlm=True).topology == ComputeTopology.PHONE

    # Un-BAA'd cloud route is refused
    bad_cloud = GroundingRouter([GroundingRouteConfig(ComputeTopology.CLOUD_BAA, endpoint_url="https://api.example.com", baa_signed=False)])
    with pytest.raises(WrapBlockedError):
        bad_cloud.select_active_route(requires_vlm=True)


def test_captured_day_pipeline_read_ahead_risk_ordered_write_and_drift_halt(tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(_build_mini_emr_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(f"{base}/emr/ENC-1", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    pipeline = CapturedDayPipeline(ledger_path=tmp_path / "day_ledger.sqlite3")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Read-ahead day capture with explicit not_checked provenance
        day = pipeline.capture_day(page, [f"{base}/emr/ENC-1", f"{base}/emr/ENC-2"])
        assert len(day.encounters) == 2
        assert day.encounters[0].note.status == CaptureStatus.CAPTURED
        assert day.encounters[0].labs.status == CaptureStatus.NOT_CHECKED
        assert "labs" in day.encounters[0].unchecked_domains()

        # 2. Risk-ordered Tier 1 -> Tier 3 verified write-back on ENC-1
        page.goto(f"{base}/emr/ENC-1", wait_until="networkidle")
        res1 = pipeline.execute_approved_write(
            browser_context=ctx,
            page=page,
            encounter_url=f"{base}/emr/ENC-1",
            plan=ApprovedWritePlan(
                encounter_id="ENC-1",
                patient_id="PT-1",
                patient_name="SYNTHETIC, ALICE",
                dob="1962-05-10",
                max_risk_tier=WriteRiskTier.TIER_3_CHARGES,
                addendum_text="Enhanced A/P draft",
                icd10_codes=["I48.0"],
                cpt_code="99214",
                clinician_approved=True,
            ),
        )
        assert res1.status == "confirmed", f"Unexpected result: {res1}"
        assert res1.ed25519_verified is True
        assert res1.tiers_written == ["tier_1_unsigned_ap", "tier_2_diagnoses", "tier_3_charges"]
        assert res1.clinician_attestation_preserved is True

        # 3. Wrong-patient drift attack: plan is for PT-1/ENC-1, but browser is on PT-2/ENC-2 -> BLOCKED!
        page.goto(f"{base}/emr/ENC-2", wait_until="networkidle")
        res_drift = pipeline.execute_approved_write(
            browser_context=ctx,
            page=page,
            encounter_url=f"{base}/emr/ENC-1",
            plan=ApprovedWritePlan(
                encounter_id="ENC-1",
                patient_id="PT-1",
                patient_name="SYNTHETIC, ALICE",
                dob="1962-05-10",
                max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP,
                addendum_text="Should never touch PT-2",
                clinician_approved=True,
            ),
        )
        assert res_drift.status == "blocked_identity_drift"
        assert page.locator("#save-status").get_attribute("data-status") == "uncommitted"

        browser.close()
    server.should_exit = True


def test_astra_findings_service_date_corrected_write_and_dirty_tier_block(tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(_build_mini_emr_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(f"{base}/emr/ENC-1", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    pipeline = CapturedDayPipeline(ledger_path=tmp_path / "day_ledger2.sqlite3")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Service date propagates (not hardcoded 2026-12-26)
        day = pipeline.capture_day(page, [f"{base}/emr/ENC-1"], service_date="2026-12-27")
        assert day.encounters[0].visit_date == "2026-12-27"

        # 2. Corrected clinical write on same encounter executes & persists (not silently discarded!)
        page.goto(f"{base}/emr/ENC-1", wait_until="networkidle")
        p1 = ApprovedWritePlan(
            encounter_id="ENC-1", patient_id="PT-1", patient_name="SYNTHETIC, ALICE", dob="1962-05-10",
            max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP, addendum_text="Draft v1", clinician_approved=True,
        )
        r1 = pipeline.execute_approved_write(browser_context=ctx, page=page, encounter_url=f"{base}/emr/ENC-1", plan=p1)
        assert r1.status == "confirmed"

        p2 = ApprovedWritePlan(
            encounter_id="ENC-1", patient_id="PT-1", patient_name="SYNTHETIC, ALICE", dob="1962-05-10",
            max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP, addendum_text="Corrected Draft v2", clinician_approved=True,
        )
        # Default merge_mode="append" preserves existing clinician text (never silently overwrites!)
        r2_append = pipeline.execute_approved_write(browser_context=ctx, page=page, encounter_url=f"{base}/emr/ENC-1", plan=p2)
        assert r2_append.status == "confirmed"
        page.goto(f"{base}/emr/ENC-1", wait_until="networkidle")
        assert page.locator("#addendum-textarea").input_value() == "Draft v1\n\nCorrected Draft v2"

        # overwrite_if_empty refuses when clinician text is already present
        r2_blocked = pipeline.execute_approved_write(
            browser_context=ctx, page=page, encounter_url=f"{base}/emr/ENC-1", plan=p2, merge_mode="overwrite_if_empty"
        )
        assert r2_blocked.status == "blocked_existing_content"

        # Explicit merge_mode="force_overwrite" replaces when clinician explicitly requests replacement
        r2_replace = pipeline.execute_approved_write(
            browser_context=ctx, page=page, encounter_url=f"{base}/emr/ENC-1", plan=p2, merge_mode="force_overwrite"
        )
        assert r2_replace.status == "confirmed"
        page.goto(f"{base}/emr/ENC-1", wait_until="networkidle")
        assert page.locator("#addendum-textarea").input_value() == "Corrected Draft v2"

        # 3. Tier-1 write refuses shared Save if unapproved ICD-10 field is already dirty!
        page.fill("#icd10-input", "I48.0")
        p3 = ApprovedWritePlan(
            encounter_id="ENC-1", patient_id="PT-1", patient_name="SYNTHETIC, ALICE", dob="1962-05-10",
            max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP, addendum_text="Draft v3", clinician_approved=True,
        )
        r3 = pipeline.execute_approved_write(browser_context=ctx, page=page, encounter_url=f"{base}/emr/ENC-1", plan=p3)
        assert r3.status == "blocked_identity_drift" and "Unapproved ICD-10" in r3.detail

        browser.close()
    server.should_exit = True
