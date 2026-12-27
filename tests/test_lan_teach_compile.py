"""Tests for Teach-Once (LAN VLM) -> Compile -> 0-VLM Replay -> Human-Gated Self-Heal on UI Drift."""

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
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from openadapt.lan_teach_compile import (
    CompiledStep,
    CompiledWorkflowStore,
    SelfHealingLANExecutor,
    SelfHealingPixelExecutor,
)
from openadapt.lan_thin_client import LANEncryptedGrounder
from openadapt.lan_vlm_server import GroundingOutput, create_lan_vlm_app
from openadapt.wrap_sdk import WrapBlockedError


class _CountingButtonBackend:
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
        return """<!DOCTYPE html><html><body style="margin:0;">
        <button id="btn-save-v2" style="position:absolute;left:450px;top:300px;width:140px;height:50px;"
          onclick="document.getElementById('status').textContent='SAVED';">Save Coding</button>
        <span id="status">UNCOMMITTED</span>
        </body></html>"""

    @app.get("/save-or-delete", response_class=HTMLResponse)
    def save_or_delete() -> str:
        # Duet's exact repro page: Save at left, Delete at right
        return """<!DOCTYPE html><html><body style="margin:0;">
        <button id="save" style="position:absolute;left:80px;top:120px;width:120px;height:50px;"
          onclick="document.getElementById('status').textContent='SAVED';">Save</button>
        <button id="del" style="position:absolute;left:420px;top:120px;width:120px;height:50px;"
          onclick="document.getElementById('status').textContent='DELETED';">Delete</button>
        <span id="status">UNCOMMITTED</span>
        </body></html>"""

    return app


def _start_emr_server() -> tuple[uvicorn.Server, str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(_build_drift_emr_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(f"{base}/emr-v1", timeout=0.5).status_code == 200:
                return server, base
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Server failed to start")


def test_teach_once_replay_zero_vlm_and_human_gated_self_heal(tmp_path: Path) -> None:
    server, base = _start_emr_server()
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

            # Run 1 (Teach with human approval)
            page.goto(f"{base}/emr-v1", wait_until="networkidle")
            r1 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
                approval_cb=lambda prop: prop["new_selector"] == "#btn-save-v1",
            )
            assert r1.mode == "teach_vlm" and r1.selector_used == "#btn-save-v1" and vlm.calls == 1

            # Run 2 (0-VLM Replay)
            page.goto(f"{base}/emr-v1", wait_until="networkidle")
            r2 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r2.mode == "deterministic_replay" and r2.vlm_called is False and vlm.calls == 1

            # Run 3 (Drift -> Self-Heal with explicit human approval)
            vlm.target_xy = (510, 325)
            page.goto(f"{base}/emr-v2", wait_until="networkidle")
            r3 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
                heal_approval_cb=lambda prop: prop["new_selector"] == "#btn-save-v2",
            )
            assert r3.mode == "self_heal_vlm" and r3.selector_used == "#btn-save-v2" and vlm.calls == 2

            # Run 4 (Post-heal 0-VLM Replay)
            page.goto(f"{base}/emr-v2", wait_until="networkidle")
            r4 = executor.click_step(
                page=page,
                workflow_name="emr_coding",
                step_name="save_coding",
                instruction="Click Save Coding button",
                post_check=post_check,
            )
            assert r4.mode == "deterministic_replay" and r4.vlm_called is False and vlm.calls == 2

            browser.close()
    server.should_exit = True


def test_duet_repro_refuted_self_heal_raises_and_never_persists_wrong_selector(tmp_path: Path) -> None:
    """Duet's exact two-button (Save at left, Delete at right) repro:
    1. Without heal_approval_cb -> refuses BEFORE clicking Delete.
    2. Even with heal_approval_cb=True -> refuted post_check raises WrapBlockedError and NEVER saves #del.
    """
    server, base = _start_emr_server()
    vlm = _CountingButtonBackend()
    # Malicious/wrong VLM points at Delete button (480, 145) instead of Save!
    vlm.target_xy = (480, 145)
    vlm_app, code, server_key = create_lan_vlm_app(backend=vlm)
    store = CompiledWorkflowStore(tmp_path / "compiled_workflows.json")
    store.save(
        CompiledStep(
            workflow_name="emr_coding",
            step_name="save_btn",
            instruction="Click Save",
            selector="#gone",
            expected_text="Save",
            last_xy=[100, 100],
        )
    )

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

            # Case 0: Run 1 Teach (no compiled step) with no approval_cb -> refuses BEFORE clicking Delete!
            page.goto(f"{base}/save-or-delete", wait_until="networkidle")
            dry = executor.click_step(
                page=page,
                workflow_name="fresh_wf",
                step_name="save_btn",
                instruction="Click Save",
                post_check=post_check,
                dry_run=True,
            )
            assert dry.mode == "dry_run_proposal" and dry.selector_used == "#del"
            assert page.locator("#status").inner_text() == "UNCOMMITTED"

            with pytest.raises(WrapBlockedError):
                executor.click_step(
                    page=page,
                    workflow_name="fresh_wf",
                    step_name="save_btn",
                    instruction="Click Save",
                    post_check=post_check,
                )
            assert page.locator("#status").inner_text() == "UNCOMMITTED"

            # Case 1: No human approval callback on heal -> refuses BEFORE clicking Delete!
            page.goto(f"{base}/save-or-delete", wait_until="networkidle")
            with pytest.raises(WrapBlockedError):
                executor.click_step(
                    page=page,
                    workflow_name="emr_coding",
                    step_name="save_btn",
                    instruction="Click Save",
                    post_check=post_check,
                )
            assert page.locator("#status").inner_text() == "UNCOMMITTED"
            assert store.get("emr_coding", "save_btn").selector == "#gone"  # type: ignore[union-attr]

            # Case 2: Even if human accidentally approves, refuted post_check raises & NEVER saves #del!
            with pytest.raises(WrapBlockedError):
                executor.click_step(
                    page=page,
                    workflow_name="emr_coding",
                    step_name="save_btn",
                    instruction="Click Save",
                    post_check=post_check,
                    heal_approval_cb=lambda _: True,
                )
            assert store.get("emr_coding", "save_btn").selector == "#gone"  # type: ignore[union-attr]

            browser.close()
    server.should_exit = True


def test_pixel_anchor_requires_identity_post_check_and_heal_approval(tmp_path: Path) -> None:
    def _draw_screen(btn_xy: tuple[int, int], color: tuple[int, int, int]) -> Image.Image:
        img = Image.new("RGB", (640, 360), color=(240, 244, 248))
        d = ImageDraw.Draw(img)
        x, y = btn_xy
        d.rectangle((x - 30, y - 16, x + 30, y + 16), fill=color, outline=(15, 23, 42), width=2)
        d.line((x - 15, y, x + 15, y), fill=(255, 255, 255), width=3)
        return img

    vlm = _CountingButtonBackend()
    vlm.target_xy = (140, 120)
    vlm_app, code, server_key = create_lan_vlm_app(backend=vlm)

    with TestClient(vlm_app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
        )
        grounder.pair(code)
        px_exec = SelfHealingPixelExecutor(grounder=grounder, store_path=tmp_path / "pixel_anchors.json")

        f1 = _draw_screen((140, 120), (22, 163, 74))

        # Identity check failure halts immediately
        with pytest.raises(WrapBlockedError):
            px_exec.locate_on_frame(
                frame=f1,
                workflow_name="citrix_epic",
                step_name="save_btn",
                instruction="Find Save",
                identity_check=lambda _: False,
                post_check=lambda x, y: True,
            )

        # Run 1 (Teach without approval -> blocked!)
        with pytest.raises(WrapBlockedError):
            px_exec.locate_on_frame(
                frame=f1,
                workflow_name="citrix_epic",
                step_name="save_btn",
                instruction="Find Save",
                identity_check=lambda _: True,
                post_check=lambda x, y: True,
            )

        # Run 1b (Teach with passing identity + post_check + human approval)
        r1 = px_exec.locate_on_frame(
            frame=f1,
            workflow_name="citrix_epic",
            step_name="save_btn",
            instruction="Find Save",
            identity_check=lambda _: True,
            post_check=lambda x, y: True,
            heal_approval_cb=lambda _: True,
        )
        assert r1["mode"] == "teach_vlm" and vlm.calls == 2

        # Run 2 (0-VLM Pixel Replay when button shifts)
        f2 = _draw_screen((260, 180), (22, 163, 74))
        r2 = px_exec.locate_on_frame(
            frame=f2,
            workflow_name="citrix_epic",
            step_name="save_btn",
            instruction="Find Save",
            identity_check=lambda _: True,
            post_check=lambda x, y: True,
        )
        assert r2["mode"] == "pixel_anchor_replay" and r2["vlm_called"] is False and vlm.calls == 2

        # Run 3 (Drift without heal_approval_cb -> blocked!)
        vlm.target_xy = (480, 240)
        f3 = Image.new("RGB", (640, 360), color=(240, 244, 248))
        ImageDraw.Draw(f3).ellipse((455, 215, 505, 265), fill=(37, 99, 235))
        with pytest.raises(WrapBlockedError):
            px_exec.locate_on_frame(
                frame=f3,
                workflow_name="citrix_epic",
                step_name="save_btn",
                instruction="Find Save",
                identity_check=lambda _: True,
                post_check=lambda x, y: True,
            )

        # Run 3b (Drift WITH heal_approval_cb -> heals & saves!)
        r3 = px_exec.locate_on_frame(
            frame=f3,
            workflow_name="citrix_epic",
            step_name="save_btn",
            instruction="Find Save",
            identity_check=lambda _: True,
            post_check=lambda x, y: True,
            heal_approval_cb=lambda _: True,
        )
        assert r3["mode"] == "self_heal_vlm" and r3["vlm_called"] is True


def test_pixel_anchor_fails_closed_on_ambiguous_lookalike_buttons() -> None:
    """When 2+ identical buttons appear on screen (e.g. sibling patient rows), _match_pixel_anchor MUST return None."""
    from openadapt.lan_teach_compile import _crop_anchor_b64, _match_pixel_anchor

    def _draw_btn(d: ImageDraw.ImageDraw, x: int, y: int) -> None:
        d.rectangle((x - 30, y - 16, x + 30, y + 16), fill=(22, 163, 74), outline=(15, 23, 42), width=2)
        d.line((x - 15, y, x + 15, y), fill=(255, 255, 255), width=3)

    single = Image.new("RGB", (640, 360), color=(240, 244, 248))
    _draw_btn(ImageDraw.Draw(single), 140, 120)
    b64, _w, _h, ox, oy = _crop_anchor_b64(single, 140, 120)

    # Unique button -> matches accurately
    assert _match_pixel_anchor(single, b64, click_offset_x=ox, click_offset_y=oy) is not None

    # Two identical buttons -> MUST fail closed (return None)
    ambiguous = Image.new("RGB", (640, 360), color=(240, 244, 248))
    d2 = ImageDraw.Draw(ambiguous)
    _draw_btn(d2, 140, 120)
    _draw_btn(d2, 140, 240)
    assert _match_pixel_anchor(ambiguous, b64, click_offset_x=ox, click_offset_y=oy) is None
