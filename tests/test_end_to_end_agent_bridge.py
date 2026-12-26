"""End-to-end integration tests for CapturedDayAgentBridge and P0 safety regressions."""

from __future__ import annotations

import copy
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from playwright.sync_api import sync_playwright
from pydantic import BaseModel

from openadapt.captured_day import CaptureStatus
from openadapt.captured_day_bridge import CapturedDayAgentBridge
from openadapt.captured_day_pipeline import (
    ApprovedWritePlan,
    CapturedDayPipeline,
    WriteRiskTier,
)
from openadapt.desktop_native_adapter import (
    CannotUndoError,
    DesktopControl,
    DesktopWindowInfo,
    VerifiedDesktopRecordAdapter,
)
from openadapt.wrap_sdk import WrapBlockedError

_AGENT_CAPTURED_DAY_APP_DIR = Path("/Users/abrichr/empowerai/EMpowerAI-Agent/server/app")


def _load_upstream_captured_day_api() -> Any:
    """Import the upstream `/api/captured-day` router module via sys.path for integration testing only."""
    app_dir = str(_AGENT_CAPTURED_DAY_APP_DIR)
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    import captured_day_api  # type: ignore[import-not-found]

    return captured_day_api


class _MiniSaveReq(BaseModel):
    cpt_code: str = ""
    icd10_codes: list[str] = []
    addendum_text: str = ""


def _build_synthetic_emr_app() -> FastAPI:
    app = FastAPI()
    db: dict[str, dict[str, Any]] = {
        "ENC-1": {
            "patient_id": "PT-1",
            "patient_name": "SYNTHETIC, ALICE",
            "dob": "1962-05-10",
            "note": "HPI: Persistent AFib on anticoagulation. Plan: Review INR and rate control.",
            "labs": "INR 2.3 (therapeutic), Cr 1.1 mg/dL, K 4.2 mEq/L",
            "saved": None,
        },
        "ENC-2": {
            "patient_id": "PT-2",
            "patient_name": "SYNTHETIC, BOB",
            "dob": "1955-08-22",
            "note": "HPI: Stable HTN. Plan: Continue home BP log.",
            "labs": "BMP normal, HbA1c 6.4%",
            "saved": None,
        },
    }

    @app.post("/api/{eid}/save")
    def save(eid: str, req: _MiniSaveReq) -> dict[str, str]:
        db[eid]["saved"] = req.model_dump()
        return {"status": "saved"}

    @app.get("/emr/{eid}", response_class=HTMLResponse)
    def view(eid: str) -> str:
        e = db[eid]
        s = e["saved"] or {}
        st = "persisted" if e["saved"] else "uncommitted"
        return f"""<!DOCTYPE html><html><body>
        <div id="patient-banner" data-patient-id="{e['patient_id']}" data-encounter-id="{eid}"
             data-patient-name="{e['patient_name']}" data-dob="{e['dob']}">{e['patient_name']}</div>
        <pre id="clinical-note" data-note-status="unsigned">{e['note']}</pre>
        <div id="labs-panel">{e['labs']}</div>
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


class _FakeDesktopSurface:
    """In-memory NativeDesktopSurface for deterministic desktop P0 regression tests."""

    def __init__(self) -> None:
        self.window = DesktopWindowInfo(
            window_id="hwnd_2001",
            title="Desktop Clinical Workspace — SYNTHETIC, ALICE",
            process_name="clinical_desktop.exe",
            bounds=(0, 0, 1920, 1080),
        )
        self.controls: dict[str, DesktopControl] = {
            "banner": DesktopControl(
                control_id="banner",
                control_type="Text",
                name="Patient Banner",
                automation_id="patient_banner",
                value="PT-101 | ENC-9001 | SYNTHETIC, ALICE | 1962-05-10",
                bounds=(20, 10, 600, 32),
            ),
            "addendum": DesktopControl(
                control_id="addendum",
                control_type="Edit",
                name="Addendum",
                automation_id="addendum_box",
                value="Clinician initial note.",
                bounds=(20, 380, 800, 140),
            ),
            "save_draft": DesktopControl(
                control_id="save_draft",
                control_type="Button",
                name="Save Draft",
                automation_id="btn_save_draft",
                bounds=(20, 600, 140, 40),
            ),
        }
        self.values: dict[str, str] = {k: c.value for k, c in self.controls.items()}
        self.clicked: list[str] = []

    def get_foreground_window(self) -> DesktopWindowInfo:
        return self.window

    def list_controls(self, *, max_elements: int = 200, time_budget_ms: float = 150.0) -> list[DesktopControl]:
        return [
            DesktopControl(
                control_id=c.control_id,
                control_type=c.control_type,
                name=c.name,
                automation_id=c.automation_id,
                value=self.values[cid],
                bounds=c.bounds,
                enabled=c.enabled,
                visible=c.visible,
                is_password=c.is_password,
            )
            for cid, c in self.controls.items()
        ][:max_elements]

    def read_control_text(self, control_id: str) -> str:
        return self.values[control_id]

    def write_control_text(self, control_id: str, text: str) -> None:
        self.values[control_id] = text

    def click_control(self, control_id: str) -> None:
        self.clicked.append(control_id)


def test_end_to_end_agent_bridge_capture_confirm_sign_and_verified_writeback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full OpenAdapt <-> upstream `/api/captured-day` Ed25519-signed write-back flow."""
    api_secret = "test-captured-day-signing-secret-0123456789"
    monkeypatch.setenv("CAPTURED_DAY_API_KEY", api_secret)
    monkeypatch.setenv("CAPTURED_DAY_DB_PATH", str(tmp_path / "captured_days.sqlite3"))

    upstream_mod = _load_upstream_captured_day_api()
    agent_app = FastAPI()
    agent_app.include_router(upstream_mod.router)

    @agent_app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    emr_server, emr_base = _start_uvicorn(_build_synthetic_emr_app(), "/emr/ENC-1")
    agent_server, agent_base = _start_uvicorn(agent_app, "/healthz")

    token = upstream_mod.mint_clinician_token("dr_smith", api_secret)
    pipeline = CapturedDayPipeline(ledger_path=tmp_path / "bridge_ledger.sqlite3")

    try:
        with CapturedDayAgentBridge(agent_base, bearer_token=token) as bridge, sync_playwright() as pw:
            trusted_pub = bridge.fetch_approval_public_key()

            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context()
            page = ctx.new_page()

            # 1. Capture day from synthetic EMR (with labs captured, other domains explicitly not_checked)
            bundle = pipeline.capture_day(
                page,
                [f"{emr_base}/emr/ENC-1", f"{emr_base}/emr/ENC-2"],
                service_date="2026-12-27",
                capture_labs=True,
            )
            assert len(bundle.encounters) == 2
            assert bundle.encounters[0].note.status == CaptureStatus.CAPTURED
            assert bundle.encounters[0].labs.status == CaptureStatus.CAPTURED
            assert bundle.encounters[0].imaging.status == CaptureStatus.NOT_CHECKED

            # 2. Push CapturedDayBundle to live upstream `/api/captured-day` service
            pushed = bridge.push_captured_day(bundle)
            day_id = pushed["day_id"]
            assert pushed["encounter_count"] == 2
            assert pushed["service_date"] == "2026-12-27"

            # 3. Inspect worklist & provenance-gated A/P context before clinician confirmation
            worklist = bridge.get_worklist(day_id)
            assert worklist["order"] == ["ENC-1", "ENC-2"]
            enc1_item = worklist["items"][0]
            assert "labs" in enc1_item["unconfirmed_captured_domains"]
            assert enc1_item["confirmed_domains"] == []

            ap_before = bridge.get_enhance_ap_context(day_id, "ENC-1")
            assert "labs" in ap_before["unconfirmed_captured_evidence"]
            assert "labs" not in ap_before["confirmed_evidence"]
            note_rev = ap_before["note_revision_sha256"]
            assert note_rev

            # 4. Clinician confirms `labs` reviewed and calls `approve-write-plan`
            with httpx.Client(
                base_url=agent_base,
                headers={"Authorization": f"Bearer {token}"},
                trust_env=False,
            ) as clinician_http:
                confirm_resp = clinician_http.post(
                    f"/api/captured-day/{day_id}/encounters/ENC-1/confirm-review",
                    json={"domains": ["labs"], "patient_id": "PT-1"},
                )
                assert confirm_resp.status_code == 200, confirm_resp.text
                assert confirm_resp.json()["confirmed_domains"] == ["labs"]

                ap_after = bridge.get_enhance_ap_context(day_id, "ENC-1")
                assert "labs" in ap_after["confirmed_evidence"]
                assert ap_after["confirmed_evidence"]["labs"]["confirmed_by"] == "dr_smith"

                approve_resp = clinician_http.post(
                    f"/api/captured-day/{day_id}/encounters/ENC-1/approve-write-plan",
                    json={
                        "patient_id": "PT-1",
                        "max_risk_tier": "tier_3_charges",
                        "addendum_text": "Enhanced A/P: INR 2.3 therapeutic; continue anticoagulation.",
                        "icd10_codes": ["I48.0"],
                        "cpt_code": "99214",
                        "expected_note_revision_sha256": note_rev,
                    },
                )
                assert approve_resp.status_code == 200, approve_resp.text
                signed_plan = approve_resp.json()

            # 5. Tampered or expired Ed25519 approval signatures MUST be rejected
            tampered_sig = copy.deepcopy(signed_plan)
            tampered_sig["approval_signature_b64"] = "AAAA" + tampered_sig["approval_signature_b64"][4:]
            with pytest.raises(WrapBlockedError) as exc_tampered_sig:
                bridge.verify_signed_write_plan(tampered_sig, trusted_public_key=trusted_pub)
            assert exc_tampered_sig.value.code == "invalid_approval_signature"

            tampered_body = copy.deepcopy(signed_plan)
            tampered_body["cpt_code"] = "99215"
            with pytest.raises(WrapBlockedError) as exc_tampered_body:
                ApprovedWritePlan.from_signed_approval(tampered_body, trusted_public_key=trusted_pub)
            assert exc_tampered_body.value.code == "invalid_approval_signature"

            with pytest.raises(WrapBlockedError) as exc_expired:
                bridge.verify_signed_write_plan(
                    signed_plan,
                    trusted_public_key=trusted_pub,
                    now_ts=float(signed_plan["expires_at"]) + 1.0,
                )
            assert exc_expired.value.code == "expired_approval"

            # 6. Execute verified write-back on synthetic EMR, verify reopen + Ed25519 WrapReceipt
            page.goto(f"{emr_base}/emr/ENC-1", wait_until="networkidle")
            write_res = bridge.execute_signed_write_plan(
                pipeline,
                browser_context=ctx,
                page=page,
                encounter_url=f"{emr_base}/emr/ENC-1",
                signed_plan_payload=signed_plan,
                trusted_public_key=trusted_pub,
            )
            assert write_res.status == "confirmed", f"Unexpected write result: {write_res}"
            assert write_res.ed25519_verified is True
            assert write_res.clinician_attestation_preserved is True
            assert write_res.tiers_written == ["tier_1_unsigned_ap", "tier_2_diagnoses", "tier_3_charges"]
            assert write_res.detail == "reopened:confirmed"

            # Independent reopen verification
            page.goto(f"{emr_base}/emr/ENC-1", wait_until="networkidle")
            assert page.locator("#save-status").get_attribute("data-status") == "persisted"
            assert page.locator("#addendum-textarea").input_value() == (
                "Enhanced A/P: INR 2.3 therapeutic; continue anticoagulation."
            )
            assert page.locator("#icd10-input").input_value() == "I48.0"
            assert page.locator("#cpt-select").input_value() == "99214"

            browser.close()
    finally:
        emr_server.should_exit = True
        agent_server.should_exit = True


def test_desktop_write_undo_write_again_persists_without_false_confirm_replay(tmp_path: Path) -> None:
    """P0 regression: desktop write -> undo -> write again must execute and persist cleanly."""
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(surface=surface, ledger_path=tmp_path / "desktop_undo_replay.sqlite3")
    rec_id = surface.values["banner"]

    first = adapter.write_record(
        expected_window_id="hwnd_2001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[("addendum", {"automation_id": "addendum_box"}, "Added MDM justification.")],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=lambda _: True,
    )
    assert first.status == "confirmed"
    assert first.ed25519_verified is True
    assert surface.values["addendum"] == "Clinician initial note.\n\nAdded MDM justification."
    assert surface.clicked == ["save_draft"]

    # Undo restores exact prior text
    undone = adapter.undo_stack.undo_last(surface)
    assert undone.before_text == "Clinician initial note."
    assert surface.values["addendum"] == "Clinician initial note."

    # Repeating the identical write MUST execute again and persist (not false-confirm replay!)
    second = adapter.write_record(
        expected_window_id="hwnd_2001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[("addendum", {"automation_id": "addendum_box"}, "Added MDM justification.")],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=lambda _: True,
    )
    assert second.status == "confirmed"
    assert second.ed25519_verified is True
    assert surface.values["addendum"] == "Clinician initial note.\n\nAdded MDM justification."
    assert surface.clicked == ["save_draft", "save_draft"]


def test_desktop_cross_patient_undo_in_same_window_raises_cannot_undo_error(tmp_path: Path) -> None:
    """P0 regression: switching patient inside the same desktop window blocks undo."""
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(surface=surface, ledger_path=tmp_path / "desktop_cross_pt_undo.sqlite3")
    rec_id = surface.values["banner"]

    ok = adapter.write_record(
        expected_window_id="hwnd_2001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[("addendum", {"automation_id": "addendum_box"}, "Alice addendum.")],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=lambda _: True,
    )
    assert ok.status == "confirmed"
    post_write_text = surface.values["addendum"]

    # Same window_id ("hwnd_2001"), but patient banner switched to Bob!
    surface.values["banner"] = "PT-202 | ENC-9002 | SYNTHETIC, BOB | 1955-08-22"

    with pytest.raises(CannotUndoError, match="cross-patient undo"):
        adapter.undo_stack.undo_last(surface)

    assert surface.values["addendum"] == post_write_text
    assert len(adapter.undo_stack) == 1


def test_desktop_concurrent_clinician_edit_during_approval_is_blocked(tmp_path: Path) -> None:
    """P0 regression: concurrent clinician edit during human approval blocks write."""
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(surface=surface, ledger_path=tmp_path / "desktop_concurrent.sqlite3")
    rec_id = surface.values["banner"]

    def _approve_while_clinician_edits(_proposal: dict[str, Any]) -> bool:
        surface.values["addendum"] = "Clinician initial note. [typed during approval]"
        return True

    report = adapter.write_record(
        expected_window_id="hwnd_2001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[("addendum", {"automation_id": "addendum_box"}, "Automated draft text.")],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=_approve_while_clinician_edits,
    )
    assert report.status == "blocked_existing_content"
    assert "changed during human approval" in report.detail
    assert report.ed25519_verified is False
    assert surface.values["addendum"] == "Clinician initial note. [typed during approval]"
    assert surface.clicked == []


def test_tier1_write_blocks_injected_cpt_before_save(tmp_path: Path) -> None:
    """P0 regression: CPT injected right before Save on a Tier-1 write is blocked and never persisted."""
    emr_server, emr_base = _start_uvicorn(_build_synthetic_emr_app(), "/emr/ENC-1")
    pipeline = CapturedDayPipeline(ledger_path=tmp_path / "tier1_cpt_inject.sqlite3")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto(f"{emr_base}/emr/ENC-1", wait_until="networkidle")

            plan = ApprovedWritePlan(
                encounter_id="ENC-1",
                patient_id="PT-1",
                patient_name="SYNTHETIC, ALICE",
                dob="1962-05-10",
                max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP,
                addendum_text="Tier-1 unsigned A/P draft only.",
                clinician_approved=True,
            )

            res = pipeline.execute_approved_write(
                browser_context=ctx,
                page=page,
                encounter_url=f"{emr_base}/emr/ENC-1",
                plan=plan,
                on_after_fill_before_save=lambda p: p.select_option("#cpt-select", "99214"),
            )
            assert res.status == "blocked_identity_drift"
            assert "Unapproved CPT" in res.detail
            assert res.ed25519_verified is False

            # Reload chart and verify Save was NEVER executed and unapproved CPT was NEVER persisted
            page.goto(f"{emr_base}/emr/ENC-1", wait_until="networkidle")
            assert page.locator("#save-status").get_attribute("data-status") == "uncommitted"
            assert page.locator("#cpt-select").input_value() == ""
            assert page.locator("#addendum-textarea").input_value() == ""

            browser.close()
    finally:
        emr_server.should_exit = True
