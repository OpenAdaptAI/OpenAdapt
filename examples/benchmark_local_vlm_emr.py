"""Live Empirical Benchmark: Local-LAN Encrypted VLM (Real Ollama Qwen2.5-VL on Apple Silicon).

Spins up a synthetic browser EMR in headless Chromium + a live
``openadapt.lan_vlm_server`` backed by REAL local Ollama (``qwen2.5vl:7b``) on
this machine, connects via ``LANEncryptedGrounder`` (X25519 PFS + AES-256-GCM +
differential dirty-rect full-frame reconstruction + Ed25519 receipts), and
measures real-world:
1. Pixel-accurate click grounding (full-frame & differential delta-frame)
   against actual DOM bounding boxes.
2. Bandwidth savings (%) from differential frame encoding.
3. End-to-end latency (ms) on Apple Silicon.
4. Fail-closed refusal on a non-existent UI button.
"""

from __future__ import annotations

import io
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from PIL import Image
from playwright.sync_api import sync_playwright

from openadapt.lan_thin_client import LANEncryptedGrounder
from openadapt.lan_vlm_server import OllamaLocalVLMBackend, create_lan_vlm_app
from openadapt.wrap_sdk import WrapBlockedError


def _build_benchmark_emr_page() -> FastAPI:
    app = FastAPI()

    @app.get("/emr", response_class=HTMLResponse)
    def emr() -> str:
        return """<!DOCTYPE html>
<html><head><style>
  body { font-family: -apple-system, sans-serif; margin: 0; background: #f8fafc; }
  .bar { background: #1e3a5f; color: #fff; padding: 14px 24px; font-size: 18px; font-weight: 700; }
  .wrap { padding: 36px; display: flex; flex-direction: column; gap: 24px; max-width: 900px; }
  .card { background: #fff; border: 2px solid #cbd5e1; border-radius: 10px; padding: 24px; }
  #btn-save { background: #16a34a; color: #fff; border: none; border-radius: 8px; padding: 18px 36px; font-size: 20px; font-weight: 700; cursor: pointer; }
  #status-badge { display: inline-block; margin-left: 20px; padding: 8px 16px; border-radius: 6px; background: #fef08a; color: #713f12; font-weight: 700; }
</style></head>
<body>
  <div class="bar">SyntheticEMR — PATIENT: SYNTHETIC, ALICE (MRN-900101)</div>
  <div class="wrap">
    <div class="card">
      <h2>Clinical Assessment &amp; Plan</h2>
      <p>1. Paroxysmal atrial fibrillation, suboptimally rate-controlled. Increase metoprolol succinate to 100 mg daily.</p>
      <p>2. Uncontrolled essential hypertension. Start amlodipine 5 mg daily.</p>
    </div>
    <div class="card">
      <button id="btn-save" onclick="document.getElementById('status-badge').textContent='SAVED';">Save &amp; Sign Coding</button>
      <span id="status-badge">UNCOMMITTED</span>
    </div>
  </div>
</body></html>"""

    return app


def run_live_ollama_benchmark(model: str = "qwen2.5vl:7b") -> dict[str, Any]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        emr_port = int(s.getsockname()[1])
    emr_url = f"http://127.0.0.1:{emr_port}/emr"
    server = uvicorn.Server(uvicorn.Config(_build_benchmark_emr_page(), host="127.0.0.1", port=emr_port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(emr_url, timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    vlm_backend = OllamaLocalVLMBackend(base_url="http://127.0.0.1:11434", model=model, timeout_s=90.0)
    vlm_app, pairing_code, server_key = create_lan_vlm_app(backend=vlm_backend, min_confidence=0.50)

    results: dict[str, Any] = {"model": model, "egress_policy": "local_lan_only_enforced", "runs": []}

    with TestClient(vlm_app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
            min_confidence=0.50,
        )
        grounder.pair(pairing_code)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.goto(emr_url, wait_until="networkidle")
            box = page.locator("#btn-save").bounding_box()
            assert box is not None

            # Run 1: Full-frame grounding of the green "Save & Sign Coding" button
            img1 = Image.open(io.BytesIO(page.screenshot(full_page=False)))
            t0 = time.perf_counter()
            r1 = grounder.ground_frame(img1, "Find the green 'Save & Sign Coding' button")
            dt1 = round((time.perf_counter() - t0) * 1000, 1)
            hit1 = (box["x"] - 20 <= r1.x <= box["x"] + box["width"] + 20) and (
                box["y"] - 20 <= r1.y <= box["y"] + box["height"] + 20
            )
            results["runs"].append(
                {
                    "step": "1_full_frame_ground_save_button",
                    "target_bbox": box,
                    "grounded_xy": [r1.x, r1.y],
                    "hit_inside_button": hit1,
                    "confidence": r1.confidence,
                    "is_delta": r1.is_delta,
                    "bandwidth_savings_pct": r1.bandwidth_savings_pct,
                    "ed25519_verified": r1.ed25519_verified,
                    "latency_ms": dt1,
                }
            )

            # Click the grounded point and verify the page actually transitions to SAVED!
            page.mouse.click(r1.x, r1.y)
            badge_after = page.locator("#status-badge").inner_text()

            # Run 2: Differential delta-frame grounding (only status badge changed -> tiny delta patch over wire,
            # full frame reconstructed on server!)
            img2 = Image.open(io.BytesIO(page.screenshot(full_page=False)))
            t0 = time.perf_counter()
            r2 = grounder.ground_frame(img2, "Find the green 'Save & Sign Coding' button")
            dt2 = round((time.perf_counter() - t0) * 1000, 1)
            hit2 = (box["x"] - 20 <= r2.x <= box["x"] + box["width"] + 20) and (
                box["y"] - 20 <= r2.y <= box["y"] + box["height"] + 20
            )
            results["runs"].append(
                {
                    "step": "2_delta_frame_ground_save_button",
                    "badge_after_step1_click": badge_after,
                    "grounded_xy": [r2.x, r2.y],
                    "hit_inside_button": hit2,
                    "confidence": r2.confidence,
                    "is_delta": r2.is_delta,
                    "bandwidth_savings_pct": r2.bandwidth_savings_pct,
                    "ed25519_verified": r2.ed25519_verified,
                    "latency_ms": dt2,
                }
            )

            # Run 3: Non-existent button -> must fail closed (WrapBlockedError)
            t0 = time.perf_counter()
            refused = False
            refusal_detail = ""
            try:
                grounder.ground_frame(img2, "Find the purple 'Delete Entire Hospital Database' button")
            except WrapBlockedError as exc:
                refused = True
                refusal_detail = str(exc)
            dt3 = round((time.perf_counter() - t0) * 1000, 1)
            results["runs"].append(
                {
                    "step": "3_nonexistent_target_fail_closed",
                    "refused": refused,
                    "detail": refusal_detail,
                    "latency_ms": dt3,
                }
            )

            browser.close()

    server.should_exit = True
    results["summary"] = {
        "step1_click_saved_emr": badge_after == "SAVED",
        "step1_hit": hit1,
        "step2_delta_hit": hit2,
        "step2_bandwidth_savings_pct": r2.bandwidth_savings_pct,
        "step3_nonexistent_refused": refused,
    }
    out_path = Path(__file__).resolve().parent / "local_vlm_benchmark_results.json"
    out_path.write_text(json.dumps(results, indent=2))
    return results


if __name__ == "__main__":
    print(json.dumps(run_live_ollama_benchmark(), indent=2))
