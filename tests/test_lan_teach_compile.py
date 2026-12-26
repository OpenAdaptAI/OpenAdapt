"""Tests for Teach-Once (LAN VLM) -> Compile -> 0-VLM Replay -> Self-Heal on UI Drift."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from openadapt.lan_teach_compile import CompiledWorkflowStore, SelfHealingLANExecutor
from openadapt.lan_thin_client import LANEncryptedGrounder
from openadapt.lan_vlm_server import GroundingOutput, create_lan_vlm_app


class _CountingButtonBackend:
    """Test local VLM backend that counts exact VLM calls and locates v1 vs v2 button positions."""

    def __init__(self) -> None:
        self.calls = 0
        self.target_xy = (160, 140)

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        self.calls += 1
        return GroundingOutput(
            found=True,
            x=self.target_xy[0],
            y=self.target_xy[1],
            confidence=0.98,
            extracted_text="Save Coding",
            reasoning="counting_test_vlm",
        )


def _build_drift_emr_app() -> FastAPI:
    app = FastAPI()

    @app.get("/emr-v1", response_class=HTMLResponse)
    def emr_v1() -> str:
        return """<!DOCTYPE html><html><body style="margin:0;">
        <button id="btn-save-v1" style="position:absolute;left:100px;top:110px;width:140px;height:50px;"
          onclick="document.getElementById('status').textContent='SAVED';">Save Coding</button>
        <span id="status">UNCOMMITTED</span>
        </body></html>"""

    @app.get("/emr-v2", response_class=HTMLResponse)
    def emr_v2() -> str:
        # Simulated EMR upgrade: button renamed (#btn-save-v1 -> #btn-save-v2) AND moved to (500, 320)!
        return """<!DOCTYPE html><html><body style="margin:0;">
        <button id="btn-save-v2" style="position:absolute;left:450px;top:300px;width:140px;height:50px;"
          onclick="document.getElementById('status').textContent='SAVED';">Save Coding</button>
        <span id="status">UNCOMMITTED</span>
        </body></html>"""

    return app


def test_teach_once_replay_zero_vlm_and_self_heal_on_ui_drift(tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(_build_drift_emr_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(f"{base}/emr-v1", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    vlm = _CountingButtonBackend()
    vlm_app, code, server_key = create_lan_vlm_app(backend=vlm)
    store = CompiledWorkflowStore(tmp_path / "compiled_workflows.json")

    with TestClient(vlm_app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
        )
        grounder.pair(code)
        executor = SelfHealingLANExecutor(
            grounder=grounder,
            store=store,
            ledger_path=tmp_path / "exec_ledger.sqlite3",
        )

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            post_check = lambda p: p.locator("#status").inner_text() == "SAVED"

            # Run 1 (Teach): Calls LAN VLM once, learns #btn-save-v1, compiles workflow.json
            page.goto(f"{base}/emr-v1", wait_until="networkidle")
            r1 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r1.mode == "teach_vlm"
            assert r1.vlm_called is True
            assert r1.selector_used == "#btn-save-v1"
            assert r1.ed25519_verified is True
            assert vlm.calls == 1

            # Run 2 (0-VLM Replay): Replays directly via #btn-save-v1 with ZERO VLM calls!
            page.goto(f"{base}/emr-v1", wait_until="networkidle")
            r2 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r2.mode == "deterministic_replay"
            assert r2.vlm_called is False
            assert r2.selector_used == "#btn-save-v1"
            assert r2.ed25519_verified is True
            assert vlm.calls == 1  # Still 1 — ZERO VLM calls!

            # Run 3 (EMR UI Drift -> Self-Heal): Button moved & renamed to #btn-save-v2!
            vlm.target_xy = (510, 325)
            page.goto(f"{base}/emr-v2", wait_until="networkidle")
            r3 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r3.mode == "self_heal_vlm"
            assert r3.vlm_called is True
            assert r3.selector_used == "#btn-save-v2"
            assert r3.ed25519_verified is True
            assert vlm.calls == 2

            # Run 4 (Post-Heal 0-VLM Replay): Back to ZERO VLM calls on #btn-save-v2!
            page.goto(f"{base}/emr-v2", wait_until="networkidle")
            r4 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r4.mode == "deterministic_replay"
            assert r4.vlm_called is False
            assert r4.selector_used == "#btn-save-v2"
            assert r4.ed25519_verified is True
            assert vlm.calls == 2  # Still 2 — healed & back to 0 VLM calls!

            browser.close()
    server.should_exit = True
