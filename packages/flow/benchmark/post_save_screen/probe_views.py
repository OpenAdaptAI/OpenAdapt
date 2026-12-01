"""The post-save screen check on MockMed's real pages, for each fault.

Drives MockMed in headless Chromium the way a person would (open the patient,
start a triage encounter, type the note, press Save), takes the page view the
runtime takes before and after the save, and prints the check
(:func:`openadapt_flow.runtime.post_save_screen.observe`) for each fault mode.

Usage (from packages/flow)::

    python benchmark/post_save_screen/probe_views.py [OUT.json]

Synthetic data only; needs a local Chromium for Playwright.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

NOTE = "Follow-up in two weeks"
FAULTS = ("ok", "timeout", "session", "partial", "optimistic")


def probe(base_url: str, fault: str) -> dict:
    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.runtime.post_save_screen import observe

    backend, close = PlaywrightBackend.launch(
        f"{base_url}/?fault={fault}#tasks", headless=True
    )
    try:
        page = backend.page
        page.click("#open-p1")
        page.click("#new-encounter")
        page.click("#type-triage")
        page.fill("#note", NOTE)
        before = backend.post_save_view()
        page.click("#save-encounter")
        time.sleep(2.0)  # past MockMed's 1.2 s client timeout
        after = backend.post_save_view()
    finally:
        close()
    check = observe(before, after, [("Note", NOTE)])
    return check.model_dump(mode="json") if check is not None else {}


def main() -> int:
    from openadapt_flow.mockmed.fault_server import serve

    base_url, _db, stop = serve(port=0)
    try:
        results = {fault: probe(base_url.rstrip("/"), fault) for fault in FAULTS}
    finally:
        stop()
    text = json.dumps(results, indent=2)
    print(text)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
