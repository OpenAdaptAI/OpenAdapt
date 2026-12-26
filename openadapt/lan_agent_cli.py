"""1-Command Live Offline Local-LAN Computer-Use CLI (Playwright + LANEncryptedGrounder).

Drives a live browser page from a low-power workstation by offloading visual
grounding over an encrypted, zero-cloud-egress local LAN to an Apple Silicon /
GPU VLM server, with Stage-Only mode by default and Ed25519 receipt verification.

Usage::

    python -m openadapt.lan_agent_cli \
        --server http://127.0.0.1:8443 \
        --pair 42-anchor-pulse \
        --url http://127.0.0.1:8000/emr/encounter/ENC-SYN-1001 \
        --instruction "Click the Save & Sign Coding button" \
        --stage-only
"""

from __future__ import annotations

import argparse
import io
import json
from typing import Any

from PIL import Image

from openadapt.lan_thin_client import LANEncryptedGrounder, LANGroundingResult


def run_live_browser_grounding_step(
    *,
    grounder: LANEncryptedGrounder,
    url: str,
    instruction: str,
    stage_only: bool = True,
    headless: bool = True,
) -> dict[str, Any]:
    """Open ``url`` in Playwright, capture screenshot, ground via LAN VLM, and optionally click."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(url, wait_until="networkidle")
        png_bytes = page.screenshot(full_page=False)
        img = Image.open(io.BytesIO(png_bytes))

        result: LANGroundingResult = grounder.ground_frame(img, instruction)
        executed_click = False
        if not stage_only:
            page.mouse.click(result.x, result.y)
            executed_click = True
        browser.close()

    return {
        "url": url,
        "instruction": instruction,
        "stage_only": stage_only,
        "executed_click": executed_click,
        "x": result.x,
        "y": result.y,
        "confidence": result.confidence,
        "is_delta": result.is_delta,
        "bandwidth_savings_pct": result.bandwidth_savings_pct,
        "cloud_bytes_sent": result.cloud_bytes_sent,
        "ed25519_verified": result.ed25519_verified,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="OpenAdapt 1-Command Offline Local-LAN Computer-Use Agent")
    parser.add_argument("--server", required=True, help="Local-LAN VLM server URL (loopback / RFC 1918 / .local)")
    parser.add_argument("--pair", required=True, help="One-time pairing code displayed by lan_vlm_server")
    parser.add_argument("--url", required=True, help="Target browser URL to inspect/automate")
    parser.add_argument("--instruction", required=True, help="Visual grounding instruction")
    parser.add_argument("--stage-only", action="store_true", default=True, help="Stage coordinates without clicking (default)")
    parser.add_argument("--execute", action="store_true", help="Actually click the grounded coordinates (overrides --stage-only)")
    parser.add_argument("--allow-tailscale", action="store_true", help="Explicit opt-in for authorized Tailscale tailnet")
    parser.add_argument("--headed", action="store_true", help="Show visible Chromium window")
    args = parser.parse_args(argv)

    grounder = LANEncryptedGrounder(args.server, allow_tailscale=args.allow_tailscale)
    grounder.pair(args.pair)
    report = run_live_browser_grounding_step(
        grounder=grounder,
        url=args.url,
        instruction=args.instruction,
        stage_only=not args.execute,
        headless=not args.headed,
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
