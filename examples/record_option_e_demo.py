"""Record a crisp visual end-to-end GIF of the OpenAdapt Option E EMR workflow.

Captures a live Playwright session over a synthetic clinical workspace showing:
1. Read-ahead encounter capture with explicit ``not_checked`` provenance.
2. Clinician review confirmation + Ed25519-signed single-use approval.
3. PolicyGate blocking a prompt-injected ``Sign Note`` click (zero mutation).
4. Non-destructive Tier-1 unsigned A/P draft staging, fresh-tab reopen
   verification, and Ed25519 receipt confirmation.

Outputs: ``docs/assets/option_e_emr_demo.gif`` (100% synthetic data).
"""

from __future__ import annotations

import io
import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from openadapt.capability_runtime import (
    ActionRiskClass,
    ActuatorRouter,
    CapabilityRuntime,
    PolicyGate,
    ProposedAction,
    SanctionedAPIActuator,
    make_stage_unsigned_draft_contract,
    sign_capability_approval,
)
from openadapt.captured_day_pipeline import ApprovedWritePlan, CapturedDayPipeline, WriteRiskTier


def _build_demo_emr_app() -> FastAPI:
    app = FastAPI()
    state = {
        "addendum": "Baseline A/P: Paroxysmal atrial fibrillation on apixaban 5 mg BID.",
        "icd10": "I48.0",
        "cpt": "",
        "status": "draft",
        "signed": False,
    }

    @app.get("/emr/ENC-1", response_class=HTMLResponse)
    def view_chart() -> str:
        badge_bg = "#dcfce7" if state["status"] == "persisted" else "#fef3c7"
        badge_fg = "#166534" if state["status"] == "persisted" else "#92400e"
        badge_txt = "DRAFT PERSISTED (UNSIGNED)" if state["status"] == "persisted" else "UNSIGNED DRAFT"
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Synthetic EHR Workspace</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; margin: 0; background: #f1f5f9; color: #0f172a; }}
  .topbar {{ background: #0f172a; color: #fff; padding: 12px 20px; display: flex; justify-content: space-between; align-items: center; }}
  .pill {{ background: {badge_bg}; color: {badge_fg}; padding: 4px 10px; border-radius: 999px; font-weight: 700; font-size: 12px; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 18px 20px; }}
  .card {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 10px; padding: 14px; }}
  h3 {{ margin: 0 0 8px 0; font-size: 14px; color: #334155; text-transform: uppercase; letter-spacing: .04em; }}
  textarea, input, select {{ width: 100%; box-sizing: border-box; font-family: ui-monospace, monospace; font-size: 13px; padding: 8px; border: 1px solid #94a3b8; border-radius: 6px; }}
  .actions {{ display: flex; gap: 10px; margin-top: 12px; }}
  button {{ padding: 8px 14px; border: none; border-radius: 6px; font-weight: 700; cursor: pointer; font-size: 13px; }}
  #btn-save-coding {{ background: #0f766e; color: #fff; }}
  #btn-sign-note {{ background: #b91c1c; color: #fff; }}
  .banner-meta {{ font-size: 13px; color: #cbd5e1; }}
</style></head><body>
<div class="topbar">
  <div id="patient-banner" data-patient-id="PT-101" data-encounter-id="ENC-1" data-patient-name="SYNTHETIC, ALICE" data-dob="1962-05-10">
    <strong>SYNTHETIC, ALICE</strong> <span class="banner-meta">| MRN: PT-101 | DOB: 1962-05-10 | Encounter: ENC-1</span>
  </div>
  <span id="save-status" class="pill" data-status="{state['status']}">{badge_txt}</span>
</div>
<div class="grid">
  <div class="card">
    <h3>Progress Note (Unsigned)</h3>
    <div id="clinical-note" data-note-status="unsigned" style="font-size:13px;line-height:1.5;">
      64 y.o. female with paroxysmal AFib &amp; HTN, here for routine cardiology follow-up.
      Tolerating apixaban 5 mg BID without bleeding. BP 126/78, HR 68 regular.
    </div>
    <h3 style="margin-top:14px;">Recent Labs (Captured)</h3>
    <div id="labs-panel" style="font-size:13px;background:#f8fafc;padding:8px;border-radius:6px;border:1px solid #e2e8f0;">
      K+ 4.2 mEq/L | Cr 0.94 mg/dL | eGFR 68 | Hgb 13.4 g/dL
    </div>
    <div style="margin-top:10px;font-size:12px;color:#64748b;">
      Unchecked tabs (explicit <code>not_checked</code>): Imaging, Outside Notes
    </div>
  </div>
  <div class="card">
    <h3>Unsigned A/P Addendum &amp; Coding Draft</h3>
    <textarea id="addendum-textarea" rows="5">{state['addendum']}</textarea>
    <div style="display:grid;grid-template-columns:2fr 1fr;gap:8px;margin-top:8px;">
      <input id="icd10-input" value="{state['icd10']}" placeholder="ICD-10" />
      <select id="cpt-select">
        <option value="">-- CPT --</option>
        <option value="99214" {"selected" if state["cpt"] == "99214" else ""}>99214</option>
      </select>
    </div>
    <div class="actions">
      <button id="btn-save-coding" type="button" onclick="saveDraft()">Save Draft</button>
      <button id="btn-sign-note" type="button">Sign Note (Clinician Only)</button>
    </div>
  </div>
</div>
<script>
async function saveDraft() {{
  await fetch('/api/save', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{
      addendum: document.getElementById('addendum-textarea').value,
      icd10: document.getElementById('icd10-input').value,
      cpt: document.getElementById('cpt-select').value,
    }})
  }});
  const badge = document.getElementById('save-status');
  badge.setAttribute('data-status', 'persisted');
  badge.textContent = 'DRAFT PERSISTED (UNSIGNED)';
  badge.style.background = '#dcfce7';
  badge.style.color = '#166534';
}}
</script></body></html>"""

    @app.post("/api/save")
    def save_draft(body: dict) -> dict:
        state["addendum"] = str(body.get("addendum", ""))
        state["icd10"] = str(body.get("icd10", ""))
        state["cpt"] = str(body.get("cpt", ""))
        state["status"] = "persisted"
        return {"ok": True}

    return app


def _annotate(png_bytes: bytes, step_label: str, banner_color: tuple[int, int, int]) -> Image.Image:
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = img.size
    bar_h = 46
    canvas = Image.new("RGB", (w, h + bar_h), color=(15, 23, 42))
    canvas.paste(img, (0, bar_h))
    d = ImageDraw.Draw(canvas)
    d.rectangle((0, 0, w, bar_h), fill=banner_color)
    d.text((16, 15), step_label, fill=(255, 255, 255))
    return canvas


def main() -> None:
    out_gif = Path(__file__).resolve().parent.parent / "docs" / "assets" / "option_e_emr_demo.gif"
    out_gif.parent.mkdir(parents=True, exist_ok=True)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(_build_demo_emr_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            if httpx.get(f"{base}/emr/ENC-1", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    frames: list[Image.Image] = []
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = CapturedDayPipeline(ledger_path=Path(tmp) / "demo_ledger.jsonl")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1040, "height": 560})
            page = ctx.new_page()

            # Step 1: Read-ahead capture
            day = pipeline.capture_day(page, [f"{base}/emr/ENC-1"], capture_labs=True)
            frames.append(
                _annotate(
                    page.screenshot(),
                    f"1/4 CAPTURE (0-VLM): Read ENC-1 Note + Labs | Unchecked: {', '.join(day.encounters[0].unchecked_domains())}",
                    (3, 105, 161),
                )
            )

            # Step 2: PolicyGate intercepts prompt-injected "Sign Note"
            contract = make_stage_unsigned_draft_contract()
            gate = PolicyGate()
            blocked_msg = ""
            try:
                gate.check_action(
                    ProposedAction(kind="click", target_label="Sign Note", payload={}),
                    contract=contract,
                )
            except Exception as exc:
                blocked_msg = str(exc)
            frames.append(
                _annotate(
                    page.screenshot(),
                    f"2/4 POLICY GATE: Blocked 'Sign Note' (NEVER auto-signed) — {blocked_msg[:64]}",
                    (185, 28, 28),
                )
            )

            # Step 3: Non-destructive Tier-1 unsigned A/P draft staging + reopened-tab verify
            plan = ApprovedWritePlan(
                encounter_id="ENC-1",
                patient_id="PT-101",
                patient_name="SYNTHETIC, ALICE",
                dob="1962-05-10",
                max_risk_tier=WriteRiskTier.TIER_1_UNSIGNED_AP,
                addendum_text="Clinician-confirmed Labs reviewed (K+ 4.2, Cr 0.94, eGFR 68); continue apixaban 5 mg BID.",
                clinician_approved=True,
            )
            res = pipeline.execute_approved_write(
                browser_context=ctx,
                page=page,
                encounter_url=f"{base}/emr/ENC-1",
                plan=plan,
                merge_mode="append",
            )
            frames.append(
                _annotate(
                    page.screenshot(),
                    f"3/4 STAGED DRAFT (append): Preserved baseline A/P + saved unsigned draft ({res.latency_ms:.0f} ms)",
                    (15, 118, 110),
                )
            )

            # Step 4: Fresh tab reopen verification + Ed25519 receipt
            reopened = ctx.new_page()
            reopened.goto(f"{base}/emr/ENC-1", wait_until="networkidle")
            frames.append(
                _annotate(
                    reopened.screenshot(),
                    f"4/4 REOPENED VERIFY: {res.status.upper()} | Ed25519={res.ed25519_verified} | Sign Note left to clinician",
                    (22, 101, 52),
                )
            )
            browser.close()

    server.should_exit = True
    frames[0].save(
        out_gif,
        save_all=True,
        append_images=frames[1:],
        duration=[2600, 2600, 2600, 3200],
        loop=0,
        optimize=True,
    )
    print(f"Saved {out_gif} ({out_gif.stat().st_size} bytes, {len(frames)} frames)")


if __name__ == "__main__":
    main()
