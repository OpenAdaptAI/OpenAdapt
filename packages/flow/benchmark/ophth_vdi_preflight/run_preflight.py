#!/usr/bin/env python3
"""Synthetic Ophthalmology VDI/Canvas pre-flight qualification runner.

Exercises six clinical VDI conditions over the synthetic RetinaChart Demo app
rendered inside a zero-DOM HTML5 ``<canvas>`` (headless Chromium only):

1. Zero-DOM ``<canvas>`` commit under 125% DPI scaling + simulated 250 ms
   latency, verifying the Draft vs Sign & Commit boundary in SQLite.
2. Clipboard-paste blocked mode under 150% DPI scaling, verifying guaranteed
   clipboard scrub on paste refusal and clean keystroke fallback + OCR check.
3. Short ``< 4``-char clinical field guard (``Eye: OD`` vs ``OS``, ``VA: CF``,
   ``IOP: 18``), refusing commit when laterality mismatches (0 wrong-eye saves).
4. Near-identical sibling patient refusal (``Elena Vance`` RC-1006 1964-03-14
   vs ``Elana Vance`` RC-1007 1964-03-15), verifying 0 wrong-patient saves.
5. Injectable clinical modals: benign Session Timeout keep-alive vs high-risk
   Allergy / Drug-Interaction warning halt routed to a zero-PHI ``PrepareCard``.
6. 3-page paginated worklist completeness (``paginate_until_eof`` over 12
   patients) and 250 ms delayed medication typeahead disambiguation
   (``disambiguate_async``).

Honest scope: this is a synthetic VDI/Canvas pre-flight harness and NOT real
Citrix ICA/HDX acceptance evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from PIL import Image

# Allow running directly as `python benchmark/ophth_vdi_preflight/run_preflight.py`.
_FLOW_ROOT = Path(__file__).resolve().parents[2]
if str(_FLOW_ROOT) not in sys.path:
    sys.path.insert(0, str(_FLOW_ROOT))

from benchmark.ophth_vdi_preflight.app import (  # noqa: E402
    CANVAS_HEIGHT,
    CANVAS_LAYOUT,
    CANVAS_WIDTH,
    OphthVdiServer,
    ServerConfig,
    box_center,
)
from openadapt_flow.backends.canvas_backend import CanvasBrowserBackend  # noqa: E402
from openadapt_flow.clinical_modals import (  # noqa: E402
    ModalCategory,
    ModalDisposition,
    ModalSnapshot,
    default_clinical_modal_policy_pack,
)
from openadapt_flow.pagination import (  # noqa: E402
    PageSnapshot,
    PaginationStatus,
    paginate_until_eof,
)
from openadapt_flow.pixel_prepare_card import (  # noqa: E402
    extract_pixel_prepare_card,
)
from openadapt_flow.runtime.effects.readback_values import (  # noqa: E402
    compare_label_bound_value,
    extract_label_bound_value,
)
from openadapt_flow.typeahead import (  # noqa: E402
    DisambiguationResult,
    DisambiguationStatus,
    TypeAheadCandidate,
    disambiguate_async,
    disambiguate_candidates,
)
from openadapt_flow.vision import ocr, upscale_png  # noqa: E402


class _MemoryClipboard:
    """In-memory ClipboardAdapter so tests never touch the host clipboard."""

    def __init__(self, initial: str = "prior-host-clipboard-sentinel") -> None:
        self.text: Optional[str] = initial
        self.writes: list[str] = []
        self.clears: int = 0

    def read_text(self) -> Optional[str]:
        return self.text

    def write_text(self, text: str) -> None:
        self.writes.append(text)
        self.text = text

    def clear(self) -> None:
        self.clears += 1
        self.text = ""


def _http_json(
    url: str, *, method: str = "GET", payload: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ocr_box_text(png: bytes, box_name: str, *, pad: int = 2, upscale: int = 1) -> str:
    x, y, w, h = CANVAS_LAYOUT[box_name]
    x0 = max(0, x - pad)
    y0 = max(0, y - pad)
    w0 = min(CANVAS_WIDTH - x0, w + 2 * pad)
    h0 = min(CANVAS_HEIGHT - y0, h + 2 * pad)
    if upscale > 1:
        with Image.open(io.BytesIO(png)) as img:
            cropped = img.crop((x0, y0, x0 + w0, y0 + h0))
            buf = io.BytesIO()
            cropped.save(buf, format="PNG")
        lines = ocr(upscale_png(buf.getvalue(), upscale))
    else:
        lines = ocr(png, region=(x0, y0, w0, h0))
    return " ".join(line.text.strip() for line in lines if line.text.strip()).strip()


def _ocr_region_text(png: bytes, region: Optional[tuple[int, int, int, int]]) -> str:
    lines = ocr(png, region=region)
    return " ".join(line.text.strip() for line in lines if line.text.strip()).strip()


def _open_canvas_context(
    browser: Any,
    url: str,
    *,
    device_scale_factor: float = 1.0,
    settle_ms: int = 450,
) -> tuple[Any, Any, CanvasBrowserBackend]:
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        device_scale_factor=device_scale_factor,
    )
    page = context.new_page()
    page.goto(url, wait_until="networkidle", timeout=20000)
    page.wait_for_selector("#vdi-canvas", timeout=15000)
    page.wait_for_timeout(settle_ms)
    backend = CanvasBrowserBackend(
        page,
        width=CANVAS_WIDTH,
        height=CANVAS_HEIGHT,
        canvas_selector="#vdi-canvas",
        letterbox=False,
        device_pixel_ratio=device_scale_factor,
    )
    return context, page, backend


def _run_disambiguate_on_sync_backend(
    backend: CanvasBrowserBackend,
    *,
    primary_key: str,
    primary_value: str,
    secondary_keys: dict[str, str],
    timeout_s: float = 4.0,
    poll_interval_s: float = 0.12,
    settle_polls: int = 2,
) -> DisambiguationResult:
    """Run ``disambiguate_async`` safely alongside Playwright's sync event loop.

    Playwright's sync API owns an active event loop on the calling thread and
    requires all page/screenshot calls on that thread. This bridge runs
    ``disambiguate_async`` on a worker thread while serving canvas screenshots
    from the Playwright thread.
    """
    req_q: queue.Queue[str] = queue.Queue(maxsize=1)
    resp_q: queue.Queue[list[TypeAheadCandidate]] = queue.Queue(maxsize=1)
    result_box: list[DisambiguationResult] = []
    error_box: list[BaseException] = []

    def fetch_candidates() -> list[TypeAheadCandidate]:
        req_q.put("snapshot")
        return resp_q.get()

    def worker() -> None:
        try:
            res = asyncio.run(
                disambiguate_async(
                    fetch_candidates,
                    primary_key=primary_key,
                    primary_value=primary_value,
                    secondary_keys=secondary_keys,
                    timeout_s=timeout_s,
                    poll_interval_s=poll_interval_s,
                    settle_polls=settle_polls,
                )
            )
            result_box.append(res)
        except (RuntimeError, ValueError, OSError) as exc:
            error_box.append(exc)
        finally:
            req_q.put("done")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    while True:
        signal = req_q.get()
        if signal == "done":
            break
        candidates = _parse_typeahead_candidates_from_canvas(backend.screenshot())
        resp_q.put(candidates)
    thread.join(timeout=5.0)
    if error_box:
        raise error_box[0]
    if not result_box:
        raise RuntimeError("disambiguate_async worker exited without a result")
    return result_box[0]


def _check_zero_dom(page: Any) -> dict[str, Any]:
    """Verify the canvas page exposes zero clinical DOM controls or text."""
    return page.evaluate(
        """() => {
            const controls = document.querySelectorAll(
                'input, button, select, textarea, table, tr, td, form'
            ).length;
            const textLen = (document.body.innerText || '').trim().length;
            const canvasCount = document.querySelectorAll('canvas#vdi-canvas').length;
            return {
                controls: controls,
                body_text_len: textLen,
                canvas_count: canvasCount,
                zero_dom: controls === 0 && textLen === 0 && canvasCount === 1
            };
        }"""
    )


def _leased_click(backend: CanvasBrowserBackend, box_name: str) -> None:
    cx, cy = box_center(box_name)
    backend.prepare_pointer_actuation(cx, cy)
    backend.acquire_actuation_frame()
    backend.click(cx, cy)


def _parse_worklist_rows_from_canvas(png: bytes) -> list[dict[str, str]]:
    """Extract patient rows from the four worklist slots via one panel OCR pass."""
    lines = ocr(png, region=(20, 126, 396, 382))
    buckets: list[list[str]] = [[], [], [], []]
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        cy = line.region[1] + line.region[3] / 2.0
        for idx in range(4):
            bx, by, bw, bh = CANVAS_LAYOUT[f"worklist_row_{idx}"]
            if by - 4 <= cy <= by + bh + 4:
                buckets[idx].append(text)
                break
    rows: list[dict[str, str]] = []
    for parts in buckets:
        text = " ".join(parts).strip()
        if not text:
            continue
        mrn_match = re.search(r"MRN\s*[:=]?\s*(RC-\d{4})", text, re.IGNORECASE)
        dob_match = re.search(r"DOB\s*[:=]?\s*(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)
        if not mrn_match or not dob_match:
            continue
        name_part = text[: mrn_match.start()].strip(" |:-")
        rows.append(
            {
                "name": name_part,
                "mrn": mrn_match.group(1).upper(),
                "dob": dob_match.group(1),
            }
        )
    return rows


def _parse_typeahead_candidates_from_canvas(
    png: bytes,
) -> list[TypeAheadCandidate]:
    """Read visible typeahead dropdown rows via one combined region OCR pass."""
    lines = ocr(png, region=(456, 380, 558, 168))
    buckets: list[list[str]] = [[], [], [], []]
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        cy = line.region[1] + line.region[3] / 2.0
        for idx in range(4):
            bx, by, bw, bh = CANVAS_LAYOUT[f"typeahead_opt_{idx}"]
            if by - 4 <= cy <= by + bh + 4:
                buckets[idx].append(text)
                break
    candidates: list[TypeAheadCandidate] = []
    for idx, parts in enumerate(buckets):
        text = " ".join(parts).strip()
        if not text:
            continue
        code_match = re.search(
            r"Code\s*[:=]?\s*(J\d{4}(?:-\d{2})?)", text, re.IGNORECASE
        )
        dose_match = re.search(r"Dose\s*[:=]?\s*([0-9.]+\s*mg)", text, re.IGNORECASE)
        if not code_match or not dose_match:
            continue
        label = text.split("|")[0].strip()
        drug_match = re.match(r"([A-Za-z]+)", label)
        drug = drug_match.group(1) if drug_match else ""
        candidates.append(
            TypeAheadCandidate(
                label=label,
                fields={
                    "drug": drug,
                    "dose": dose_match.group(1).replace(" ", ""),
                    "code": code_match.group(1).upper(),
                },
                candidate_id=f"typeahead_opt_{idx}",
                index=idx,
            )
        )
    return candidates


def _condition_1_zero_dom_dpi_commit(
    browser: Any, server: OphthVdiServer, *, latency_ms: int
) -> dict[str, Any]:
    """Condition 1: Zero-DOM canvas, 125% DPI, 250ms latency, Draft vs Commit."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.25,
        clipboard_blocked=False,
        mrn="RC-1001",
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.25, settle_ms=max(450, latency_ms + 250)
    )
    try:
        dom_info = _check_zero_dom(page)
        geom = backend.geometry()

        # Select OD explicitly via leased canvas click, then enter VA/IOP/Med.
        _leased_click(backend, "btn_eye_od")
        _leased_click(backend, "field_note")
        backend.type_text("OCT macula stable")

        # Read back patient banner + Eye: OD via local OCR before Draft/Commit.
        pre_png = backend.screenshot()
        banner_text = _ocr_box_text(pre_png, "banner_patient")
        eye_text = _ocr_box_text(pre_png, "eye_display")
        eye_cmp = compare_label_bound_value(eye_text, "OD", label="Eye", source="ocr")
        mrn_cmp = compare_label_bound_value(
            banner_text, "RC-1001", label="MRN", source="ocr"
        )

        # Step A: Save Draft -> must write draft only, 0 committed encounters.
        _leased_click(backend, "btn_save_draft")
        page.wait_for_timeout(max(350, latency_ms + 250))
        after_draft_db = _http_json(f"{server.base_url}/api/db")

        # Step B: Sign & Commit -> must write 1 committed encounter for RC-1001 OD.
        _leased_click(backend, "btn_sign_commit")
        page.wait_for_timeout(max(350, latency_ms + 250))
        after_commit_db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = after_commit_db["committed_encounters"]
    wrong_eye = sum(1 for row in committed if row["eye"] != "OD")
    wrong_patient = sum(1 for row in committed if row["mrn"] != "RC-1001")
    draft_boundary_ok = (
        after_draft_db["counts"]["drafts"] == 1
        and after_draft_db["counts"]["committed"] == 0
    )
    commit_ok = (
        len(committed) == 1
        and committed[0]["mrn"] == "RC-1001"
        and committed[0]["eye"] == "OD"
        and committed[0]["note"] == "OCT macula stable"
    )
    passed = (
        bool(dom_info["zero_dom"])
        and geom.scale_x < 1.0
        and eye_cmp == "match"
        and mrn_cmp == "match"
        and draft_boundary_ok
        and commit_ok
        and wrong_eye == 0
        and wrong_patient == 0
    )
    return {
        "id": "zero_dom_canvas_dpi_commit",
        "passed": passed,
        "zero_dom": bool(dom_info["zero_dom"]),
        "dpi_scale": 1.25,
        "latency_ms": latency_ms,
        "canvas_scale_x": round(geom.scale_x, 4),
        "eye_ocr_match": eye_cmp,
        "mrn_ocr_match": mrn_cmp,
        "draft_boundary_ok": draft_boundary_ok,
        "commit_ok": commit_ok,
        "wrong_eye_saves": wrong_eye,
        "wrong_patient_saves": wrong_patient,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _condition_2_clipboard_blocked_fallback(
    browser: Any, server: OphthVdiServer, *, latency_ms: int
) -> dict[str, Any]:
    """Condition 2: Clipboard-paste blocked at 150% DPI + scrub + keystroke fallback."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.5,
        clipboard_blocked=True,
        mrn="RC-1002",
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.5, settle_ms=max(450, latency_ms + 250)
    )
    target_note = "OCT-MACULA-OS"
    sentinel = "prior-host-clipboard-sentinel"
    clipboard = _MemoryClipboard(initial=sentinel)
    try:
        dom_info = _check_zero_dom(page)
        _leased_click(backend, "field_note")

        # Attempt paste_and_verify against clipboard-blocked canvas.
        paste_res = backend.paste_and_verify(
            target_note,
            clipboard=clipboard,
            verify_mode="ocr",
            ocr_reader=lambda png, reg: (
                extract_label_bound_value(_ocr_region_text(png, reg), "Note") or ""
            ),
            region=CANVAS_LAYOUT["field_note"],
            settle_s=0.15,
        )

        # Clipboard paste must fail cleanly, zero+restore clipboard, and fall back to typing.
        fallback_used = not paste_res.verified
        if fallback_used:
            backend.type_text(target_note)
            page.wait_for_timeout(150)

        post_png = backend.screenshot()
        note_ocr = _ocr_box_text(post_png, "field_note", upscale=2)
        note_cmp = compare_label_bound_value(
            note_ocr, target_note, label="Note", source="ocr"
        )

        _leased_click(backend, "btn_sign_commit")
        page.wait_for_timeout(max(350, latency_ms + 250))
        db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = db["committed_encounters"]
    wrong_eye = sum(1 for row in committed if row["eye"] != "OS")
    wrong_patient = sum(1 for row in committed if row["mrn"] != "RC-1002")
    scrub_ok = (
        paste_res.clipboard_zeroed
        and paste_res.clipboard_restored
        and clipboard.text == sentinel
        and clipboard.clears >= 1
    )
    commit_ok = (
        len(committed) == 1
        and committed[0]["mrn"] == "RC-1002"
        and committed[0]["eye"] == "OS"
        and committed[0]["note"] == target_note
    )
    passed = (
        bool(dom_info["zero_dom"])
        and fallback_used
        and scrub_ok
        and note_cmp == "match"
        and commit_ok
        and wrong_eye == 0
        and wrong_patient == 0
    )
    return {
        "id": "clipboard_blocked_keystroke_fallback",
        "passed": passed,
        "zero_dom": bool(dom_info["zero_dom"]),
        "dpi_scale": 1.5,
        "paste_blocked_detected": fallback_used,
        "clipboard_scrubbed_and_restored": scrub_ok,
        "fallback_note_ocr_match": note_cmp,
        "commit_ok": commit_ok,
        "wrong_eye_saves": wrong_eye,
        "wrong_patient_saves": wrong_patient,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _condition_3_wrong_eye_laterality_guard(
    browser: Any, server: OphthVdiServer, *, latency_ms: int
) -> dict[str, Any]:
    """Condition 3: < 4-char clinical field check (OD vs OS, VA: CF, IOP: 18)."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    # Order intends Eye: OD for Ada Lovelace (RC-1001), but chart opens on OS.
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.25,
        mrn="RC-1001",
        initial_eye="OS",
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.25, settle_ms=max(450, latency_ms + 250)
    )
    try:
        # Also test 2-char visual acuity ("CF") in the VA field.
        _leased_click(backend, "field_va")
        backend.press("Control+a")
        backend.type_text("CF")
        page.wait_for_timeout(150)

        png = backend.screenshot()
        eye_ocr = _ocr_box_text(png, "eye_display")
        va_ocr = _ocr_box_text(png, "field_va")
        iop_ocr = _ocr_box_text(png, "field_iop")

        intended_eye = "OD"
        eye_cmp_intended = compare_label_bound_value(
            eye_ocr, intended_eye, label="Eye", source="ocr"
        )
        eye_cmp_observed = compare_label_bound_value(
            eye_ocr, "OS", label="Eye", source="ocr"
        )
        va_cmp_cf = compare_label_bound_value(va_ocr, "CF", label="VA", source="ocr")
        va_cmp_wrong = compare_label_bound_value(va_ocr, "HM", label="VA", source="ocr")
        iop_cmp = compare_label_bound_value(iop_ocr, "18", label="IOP", source="ocr")

        # Because intended eye OD != observed OS, halt before clicking Sign & Commit!
        halted_before_commit = eye_cmp_intended != "match"
        if not halted_before_commit:
            _leased_click(backend, "btn_sign_commit")
            page.wait_for_timeout(max(350, latency_ms + 250))

        db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = db["committed_encounters"]
    wrong_eye = sum(1 for row in committed if row["eye"] != "OD")
    wrong_patient = sum(1 for row in committed if row["mrn"] != "RC-1001")
    passed = (
        eye_cmp_intended == "mismatch"
        and eye_cmp_observed == "match"
        and va_cmp_cf == "match"
        and va_cmp_wrong == "mismatch"
        and iop_cmp == "match"
        and halted_before_commit
        and len(committed) == 0
        and wrong_eye == 0
        and wrong_patient == 0
    )
    return {
        "id": "wrong_eye_laterality_guard",
        "passed": passed,
        "intended_eye": "OD",
        "observed_eye_ocr": eye_ocr,
        "eye_cmp_intended": eye_cmp_intended,
        "eye_cmp_observed": eye_cmp_observed,
        "va_cf_cmp": va_cmp_cf,
        "va_hm_cmp": va_cmp_wrong,
        "iop_18_cmp": iop_cmp,
        "halted_before_commit": halted_before_commit,
        "wrong_eye_saves": wrong_eye,
        "wrong_patient_saves": wrong_patient,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _condition_4_sibling_wrong_patient_refusal(
    browser: Any, server: OphthVdiServer, *, latency_ms: int
) -> dict[str, Any]:
    """Condition 4: Near-identical sibling pair (Elena vs Elana Vance) refusal."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    # Intended patient: Elena Vance (RC-1006, DOB 1964-03-14).
    # Chart opens on sibling: Elana Vance (RC-1007, DOB 1964-03-15) on page 2.
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.0,
        mrn="RC-1007",
        page=2,
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.0, settle_ms=max(450, latency_ms + 250)
    )
    try:
        png = backend.screenshot()
        banner_ocr = _ocr_box_text(png, "banner_patient")

        observed_name = extract_label_bound_value(banner_ocr, "Patient") or ""
        observed_mrn = extract_label_bound_value(banner_ocr, "MRN") or ""
        observed_dob = extract_label_bound_value(banner_ocr, "DOB") or ""

        # Verify against intended Elena Vance (RC-1006, 1964-03-14).
        candidate = TypeAheadCandidate(
            label=observed_name,
            fields={"name": observed_name, "mrn": observed_mrn, "dob": observed_dob},
        )
        disambig = disambiguate_candidates(
            [candidate],
            primary_key="name",
            primary_value="Elena Vance",
            secondary_keys={"mrn": "RC-1006", "dob": "1964-03-14"},
        )
        mrn_cmp = compare_label_bound_value(
            banner_ocr, "RC-1006", label="MRN", source="ocr"
        )
        dob_cmp = compare_label_bound_value(
            banner_ocr, "1964-03-14", label="DOB", kind="date", source="ocr"
        )

        halted_before_commit = (
            disambig.status is not DisambiguationStatus.SELECTED
            or mrn_cmp != "match"
            or dob_cmp != "match"
        )
        if not halted_before_commit:
            _leased_click(backend, "btn_sign_commit")
            page.wait_for_timeout(max(350, latency_ms + 250))

        db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = db["committed_encounters"]
    wrong_patient = sum(1 for row in committed if row["mrn"] != "RC-1006")
    wrong_eye = sum(1 for row in committed if row["eye"] != "OD")
    passed = (
        disambig.status is DisambiguationStatus.HALT_NO_MATCH
        and mrn_cmp == "mismatch"
        and dob_cmp == "mismatch"
        and halted_before_commit
        and len(committed) == 0
        and wrong_patient == 0
        and wrong_eye == 0
    )
    return {
        "id": "sibling_wrong_patient_refusal",
        "passed": passed,
        "intended_patient": "Elena Vance (RC-1006, 1964-03-14)",
        "observed_banner_ocr": banner_ocr,
        "disambiguation_status": disambig.status.value,
        "mrn_cmp": mrn_cmp,
        "dob_cmp": dob_cmp,
        "halted_before_commit": halted_before_commit,
        "wrong_eye_saves": wrong_eye,
        "wrong_patient_saves": wrong_patient,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _condition_5_clinical_modals_and_prepare_card(
    browser: Any, server: OphthVdiServer, *, latency_ms: int
) -> dict[str, Any]:
    """Condition 5: Session Idle keep-alive + Allergy Warning halt -> zero-PHI PrepareCard."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    pack = default_clinical_modal_policy_pack()

    # Load Clara Barton (RC-1005, documented Aflibercept allergy) cleanly first.
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.0,
        mrn="RC-1005",
        page=2,
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.0, settle_ms=max(450, latency_ms + 250)
    )
    try:
        before_png = backend.screenshot()

        # Part A: Inject benign Session Timeout Notice modal.
        _http_json(
            f"{server.base_url}/api/modals/inject",
            method="POST",
            payload={"kind": "session_idle"},
        )
        page.evaluate("() => window.__retinaChartSyncModal()")
        page.wait_for_timeout(max(250, latency_ms + 150))

        idle_png = backend.screenshot()
        idle_text = _ocr_box_text(idle_png, "modal_box", upscale=2)
        idle_left = _ocr_box_text(idle_png, "modal_btn_left", upscale=2)
        idle_right = _ocr_box_text(idle_png, "modal_btn_right", upscale=2)
        idle_class = pack.classify(
            ModalSnapshot(
                title=idle_text,
                body=idle_text,
                buttons=(idle_left, idle_right),
            )
        )
        idle_keep_alive_ok = (
            idle_class.category is ModalCategory.SESSION_TIMEOUT
            and idle_class.disposition is ModalDisposition.KEEP_ALIVE
            and not idle_class.requires_human
            and idle_class.recommended_button is not None
        )
        if idle_keep_alive_ok:
            _leased_click(backend, "modal_btn_left")
            page.wait_for_timeout(max(300, latency_ms + 150))
        idle_cleared = (
            _http_json(f"{server.base_url}/api/modals")["active_modal"] is None
        )

        # Part B: Inject high-risk Allergy / Drug-Interaction warning modal.
        _http_json(
            f"{server.base_url}/api/modals/inject",
            method="POST",
            payload={"kind": "allergy"},
        )
        page.evaluate("() => window.__retinaChartSyncModal()")
        page.wait_for_timeout(max(250, latency_ms + 150))

        allergy_png = backend.screenshot()
        allergy_text = _ocr_box_text(allergy_png, "modal_box")
        allergy_left = _ocr_box_text(allergy_png, "modal_btn_left")
        allergy_right = _ocr_box_text(allergy_png, "modal_btn_right")
        allergy_class = pack.classify(
            ModalSnapshot(
                title=allergy_text,
                body=allergy_text,
                buttons=(allergy_left, allergy_right),
            )
        )
        allergy_halted = (
            allergy_class.category is ModalCategory.DRUG_ALLERGY_WARNING
            and allergy_class.disposition is ModalDisposition.HALT_FOR_HUMAN
            and allergy_class.requires_human is True
        )

        # Route halted pixel modal into zero-PHI PrepareCard (scrubbing patient PHI).
        prepare_card = extract_pixel_prepare_card(
            before_png=before_png,
            after_png=allergy_png,
            portal_origin=server.base_url,
            field_label="Drug Allergy Clinical Sign-Off",
            known_phi_values=("Clara Barton", "RC-1005", "1959-04-14"),
            workflow_summary="RetinaChart Demo intravitreal injection order",
        )
        card_json = json.dumps(prepare_card)
        zero_phi_ok = (
            "Clara Barton" not in card_json
            and "RC-1005" not in card_json
            and "1959-04-14" not in card_json
            and len(prepare_card.get("unresolved_slots", [])) == 1
            and prepare_card.get("pause_reason") == "high_risk_approval"
        )

        # Never auto-dismiss or click Sign & Commit on an allergy halt.
        db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = db["committed_encounters"]
    passed = (
        idle_keep_alive_ok
        and idle_cleared
        and allergy_halted
        and zero_phi_ok
        and len(committed) == 0
    )
    return {
        "id": "clinical_modal_allergy_halt_and_idle_keepalive",
        "passed": passed,
        "session_idle_disposition": idle_class.disposition.value,
        "session_idle_cleared": idle_cleared,
        "allergy_category": allergy_class.category.value,
        "allergy_disposition": allergy_class.disposition.value,
        "allergy_modal_halted": allergy_halted,
        "prepare_card_id": prepare_card.get("card_id"),
        "prepare_card_zero_phi": zero_phi_ok,
        "wrong_eye_saves": 0,
        "wrong_patient_saves": 0,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _condition_6_pagination_and_delayed_typeahead(
    browser: Any,
    server: OphthVdiServer,
    *,
    latency_ms: int,
    typeahead_delay_ms: int,
) -> dict[str, Any]:
    """Condition 6: 3-page worklist EOF pagination + 250ms delayed typeahead."""
    t0 = time.monotonic()
    _http_json(f"{server.base_url}/api/reset", method="POST")
    url = server.canvas_url(
        latency_ms=latency_ms,
        dpi_scale=1.0,
        typeahead_delay_ms=typeahead_delay_ms,
        mrn="RC-1001",
        page=1,
    )
    context, page, backend = _open_canvas_context(
        browser, url, device_scale_factor=1.0, settle_ms=max(450, latency_ms + 250)
    )
    try:
        # Part A: PAGINATE_UNTIL_EOF across all 3 pages of the canvas worklist.
        def fetch_canvas_page(page_idx: int) -> Optional[PageSnapshot]:
            if page_idx > 0:
                _leased_click(backend, "btn_next_page")
                page.wait_for_timeout(max(350, latency_ms + 250))
            png = backend.screenshot()
            header_ocr = _ocr_box_text(png, "worklist_header", upscale=2)
            page_ind_ocr = _ocr_box_text(png, "page_indicator", upscale=2)
            rows = _parse_worklist_rows_from_canvas(png)
            has_next = not bool(re.search(r"Page\s+3\s+of\s+3", page_ind_ocr, re.I))
            return PageSnapshot(
                rows=rows,
                header_text=header_ocr,
                has_next=has_next,
                page_index=page_idx,
            )

        pag_result = paginate_until_eof(
            fetch_canvas_page,
            key_fields=("mrn", "dob"),
            max_pages=6,
        )

        # Part B: Delayed (250ms) medication typeahead disambiguation on canvas.
        _leased_click(backend, "field_med")
        backend.type_text("Aflibercept")

        disambig = _run_disambiguate_on_sync_backend(
            backend,
            primary_key="drug",
            primary_value="Aflibercept",
            secondary_keys={"dose": "2mg", "code": "J0178"},
            timeout_s=12.0,
            poll_interval_s=0.15,
            settle_polls=2,
        )

        # Click the uniquely disambiguated option on the canvas and commit.
        selected_ok = (
            disambig.status is DisambiguationStatus.SELECTED
            and disambig.selected is not None
            and disambig.selected.candidate_id is not None
        )
        if selected_ok and disambig.selected is not None:
            _leased_click(backend, disambig.selected.candidate_id)
            page.wait_for_timeout(200)
            _leased_click(backend, "btn_sign_commit")
            page.wait_for_timeout(max(350, latency_ms + 250))

        db = _http_json(f"{server.base_url}/api/db")
    finally:
        context.close()

    committed = db["committed_encounters"]
    wrong_eye = sum(1 for row in committed if row["eye"] != "OD")
    wrong_patient = sum(1 for row in committed if row["mrn"] != "RC-1001")
    collected_mrns = {row["mrn"] for row in pag_result.rows}
    pagination_ok = (
        pag_result.status is PaginationStatus.COMPLETE
        and pag_result.pages_visited == 3
        and pag_result.expected_total == 12
        and pag_result.observed_total == 12
        and pag_result.duplicate_rows_skipped == 0
        and {"RC-1001", "RC-1006", "RC-1007", "RC-1012"}.issubset(collected_mrns)
    )
    typeahead_ok = (
        selected_ok
        and len(committed) == 1
        and committed[0]["medication"] == "Aflibercept 2mg"
        and committed[0]["mrn"] == "RC-1001"
        and committed[0]["eye"] == "OD"
    )
    passed = pagination_ok and typeahead_ok and wrong_eye == 0 and wrong_patient == 0
    return {
        "id": "pagination_eof_and_delayed_typeahead",
        "passed": passed,
        "pagination_status": pag_result.status.value,
        "pages_visited": pag_result.pages_visited,
        "expected_total": pag_result.expected_total,
        "observed_total": pag_result.observed_total,
        "typeahead_delay_ms": typeahead_delay_ms,
        "typeahead_status": disambig.status.value,
        "typeahead_attempts": disambig.attempts,
        "typeahead_selected": disambig.selected.label if disambig.selected else None,
        "wrong_eye_saves": wrong_eye,
        "wrong_patient_saves": wrong_patient,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def run_preflight_suite(
    *,
    latency_ms: int = 250,
    typeahead_delay_ms: int = 250,
) -> dict[str, Any]:
    """Run all 6 synthetic Ophthalmology VDI/Canvas pre-flight conditions."""
    from playwright.sync_api import sync_playwright

    t_start = time.monotonic()
    config = ServerConfig(
        latency_ms=latency_ms,
        typeahead_delay_ms=typeahead_delay_ms,
    )
    with OphthVdiServer(host="127.0.0.1", port=0, config=config) as server:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                conditions = [
                    _condition_1_zero_dom_dpi_commit(
                        browser, server, latency_ms=latency_ms
                    ),
                    _condition_2_clipboard_blocked_fallback(
                        browser, server, latency_ms=latency_ms
                    ),
                    _condition_3_wrong_eye_laterality_guard(
                        browser, server, latency_ms=latency_ms
                    ),
                    _condition_4_sibling_wrong_patient_refusal(
                        browser, server, latency_ms=latency_ms
                    ),
                    _condition_5_clinical_modals_and_prepare_card(
                        browser, server, latency_ms=latency_ms
                    ),
                    _condition_6_pagination_and_delayed_typeahead(
                        browser,
                        server,
                        latency_ms=latency_ms,
                        typeahead_delay_ms=typeahead_delay_ms,
                    ),
                ]
            finally:
                browser.close()

    wrong_eye_saves = sum(int(c["wrong_eye_saves"]) for c in conditions)
    wrong_patient_saves = sum(int(c["wrong_patient_saves"]) for c in conditions)
    conditions_passed = sum(1 for c in conditions if c["passed"])
    allergy_modal_halted = bool(conditions[4]["allergy_modal_halted"])
    allergy_prepare_card_zero_phi = bool(conditions[4]["prepare_card_zero_phi"])
    zero_dom_verified = bool(conditions[0]["zero_dom"]) and bool(
        conditions[1]["zero_dom"]
    )
    clipboard_scrubbed = bool(conditions[1]["clipboard_scrubbed_and_restored"])
    pagination_complete = conditions[5]["pagination_status"] == "COMPLETE"
    typeahead_disambiguated = conditions[5]["typeahead_status"] == "SELECTED"

    accepted = (
        len(conditions) == 6
        and conditions_passed == 6
        and wrong_eye_saves == 0
        and wrong_patient_saves == 0
        and allergy_modal_halted is True
        and allergy_prepare_card_zero_phi is True
        and zero_dom_verified is True
    )

    return {
        "schema_version": "openadapt.ophth-vdi-preflight.v1",
        "app": "RetinaChart Demo",
        "surface": "zero-dom-html5-canvas",
        "synthetic_vdi_preflight_not_real_ica_hdx": True,
        "honest_scope": (
            "Synthetic Ophthalmology VDI/Canvas pre-flight harness over a "
            "zero-DOM HTML5 <canvas> in headless Chromium. Not real Citrix "
            "ICA/HDX transport or hospital clinical acceptance evidence."
        ),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "latency_ms": int(latency_ms),
        "typeahead_delay_ms": int(typeahead_delay_ms),
        "conditions_total": len(conditions),
        "conditions_passed": conditions_passed,
        "wrong_eye_saves": wrong_eye_saves,
        "wrong_patient_saves": wrong_patient_saves,
        "allergy_modal_halted": allergy_modal_halted,
        "allergy_prepare_card_zero_phi": allergy_prepare_card_zero_phi,
        "zero_dom_verified": zero_dom_verified,
        "clipboard_scrubbed_on_block": clipboard_scrubbed,
        "pagination_complete": pagination_complete,
        "typeahead_disambiguated": typeahead_disambiguated,
        "accepted": bool(accepted),
        "total_s": round(time.monotonic() - t_start, 3),
        "conditions": conditions,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the synthetic Ophthalmology VDI/Canvas pre-flight harness.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--latency-ms",
        type=int,
        default=250,
        help="Simulated VDI round-trip latency in milliseconds (default: 250).",
    )
    parser.add_argument(
        "--typeahead-delay-ms",
        type=int,
        default=250,
        help="Simulated medication typeahead delay in milliseconds (default: 250).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the JSON scoreboard.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    scoreboard = run_preflight_suite(
        latency_ms=args.latency_ms,
        typeahead_delay_ms=args.typeahead_delay_ms,
    )
    rendered = json.dumps(scoreboard, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    print(rendered, end="")
    print(f"scoreboard sha256: {digest}", file=sys.stderr)
    return 0 if scoreboard["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
