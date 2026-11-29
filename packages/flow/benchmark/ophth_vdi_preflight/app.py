#!/usr/bin/env python3
"""Synthetic Ophthalmology VDI/Canvas web app (RetinaChart Demo).

Stdlib HTTP + SQLite fixture for pre-flight qualification over either:
- Direct HTML DOM view (``/``)
- Zero-DOM HTML5 ``<canvas>`` wrapper (``/canvas``), exposing zero DOM form
  controls or clinical text nodes inside the canvas surface, with optional
  simulated latency (200-400 ms), DPI scaling (125%/150%), and blocked
  clipboard paste.

All patient names, MRNs, dates of birth, and clinical values are synthetic.
The server binds to loopback unless ``--allow-non-loopback`` is passed.
"""

from __future__ import annotations

import argparse
import html
import json
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 800
PAGE_SIZE = 4

# Shared framebuffer coordinates (1280x800) used by both the canvas renderer
# and the pre-flight runner. Each box is (x, y, w, h).
CANVAS_LAYOUT: dict[str, tuple[int, int, int, int]] = {
    "banner": (16, 12, 1248, 56),
    "banner_patient": (214, 12, 1050, 56),
    "worklist_header": (16, 76, 404, 42),
    "worklist_row_0": (24, 130, 388, 86),
    "worklist_row_1": (24, 226, 388, 86),
    "worklist_row_2": (24, 322, 388, 86),
    "worklist_row_3": (24, 418, 388, 86),
    "btn_prev_page": (32, 524, 108, 40),
    "page_indicator": (152, 524, 132, 40),
    "btn_next_page": (296, 524, 108, 40),
    "eye_display": (460, 132, 160, 40),
    "btn_eye_od": (636, 132, 76, 40),
    "btn_eye_os": (724, 132, 76, 40),
    "btn_eye_ou": (812, 132, 76, 40),
    "field_va": (460, 198, 220, 42),
    "field_iop": (710, 198, 240, 42),
    "field_cpt": (460, 266, 220, 42),
    "field_icd10": (710, 266, 300, 42),
    "field_med": (460, 338, 550, 42),
    "typeahead_opt_0": (460, 384, 550, 38),
    "typeahead_opt_1": (460, 424, 550, 38),
    "typeahead_opt_2": (460, 464, 550, 38),
    "typeahead_opt_3": (460, 504, 550, 38),
    "field_note": (460, 566, 480, 44),
    "btn_save_draft": (460, 646, 200, 48),
    "btn_sign_commit": (690, 646, 240, 48),
    "status_banner": (954, 646, 286, 48),
    "footer": (16, 742, 1248, 40),
    "modal_box": (280, 200, 720, 340),
    "modal_btn_left": (320, 468, 250, 46),
    "modal_btn_right": (620, 468, 340, 46),
}


def box_center(name: str) -> tuple[int, int]:
    """Return integer (x, y) center for a named layout box."""
    x, y, w, h = CANVAS_LAYOUT[name]
    return (x + w // 2, y + h // 2)


SYNTHETIC_PATIENTS: tuple[dict[str, Any], ...] = (
    # Page 1 (1-4 of 12)
    {
        "mrn": "RC-1001",
        "name": "Maren Quillfeather",
        "dob": "1958-01-01",
        "age": 68,
        "sex": "F",
        "default_eye": "OD",
        "allergy": "None",
    },
    {
        "mrn": "RC-1002",
        "name": "Odile Varrowind",
        "dob": "1952-02-02",
        "age": 74,
        "sex": "F",
        "default_eye": "OS",
        "allergy": "None",
    },
    {
        "mrn": "RC-1003",
        "name": "Tobin Brasklet",
        "dob": "1961-03-03",
        "age": 65,
        "sex": "M",
        "default_eye": "OD",
        "allergy": "None",
    },
    {
        "mrn": "RC-1004",
        "name": "Liesel Ormanthe",
        "dob": "1955-04-04",
        "age": 71,
        "sex": "F",
        "default_eye": "OU",
        "allergy": "None",
    },
    # Page 2 (5-8 of 12): includes allergy trigger patient + near-identical sibling pair
    {
        "mrn": "RC-1005",
        "name": "Wren Thistlecombe",
        "dob": "1959-04-14",
        "age": 67,
        "sex": "F",
        "default_eye": "OS",
        "allergy": "Aflibercept",
    },
    {
        "mrn": "RC-1006",
        "name": "Elena Vance",
        "dob": "1964-03-14",
        "age": 62,
        "sex": "F",
        "default_eye": "OD",
        "allergy": "None",
    },
    {
        "mrn": "RC-1007",
        "name": "Elana Vance",
        "dob": "1964-03-15",
        "age": 62,
        "sex": "F",
        "default_eye": "OS",
        "allergy": "None",
    },
    {
        "mrn": "RC-1008",
        "name": "Corvin Haldrake",
        "dob": "1956-05-05",
        "age": 70,
        "sex": "M",
        "default_eye": "OD",
        "allergy": "None",
    },
    # Page 3 (9-12 of 12)
    {
        "mrn": "RC-1009",
        "name": "Isadora Pellwick",
        "dob": "1951-06-06",
        "age": 75,
        "sex": "F",
        "default_eye": "OS",
        "allergy": "None",
    },
    {
        "mrn": "RC-1010",
        "name": "Juniper Ashcomb",
        "dob": "1960-07-07",
        "age": 66,
        "sex": "F",
        "default_eye": "OD",
        "allergy": "None",
    },
    {
        "mrn": "RC-1011",
        "name": "Mirela Fenwright",
        "dob": "1957-08-08",
        "age": 69,
        "sex": "F",
        "default_eye": "OU",
        "allergy": "None",
    },
    {
        "mrn": "RC-1012",
        "name": "Saffi Drummelow",
        "dob": "1963-09-09",
        "age": 63,
        "sex": "F",
        "default_eye": "OS",
        "allergy": "None",
    },
)

SYNTHETIC_MEDICATIONS: tuple[dict[str, str], ...] = (
    {
        "label": "Aflibercept 2mg",
        "drug": "Aflibercept",
        "dose": "2mg",
        "code": "J0178",
        "cpt": "67028",
        "route": "Intravitreal",
    },
    {
        "label": "Aflibercept 8mg",
        "drug": "Aflibercept",
        "dose": "8mg",
        "code": "J0177",
        "cpt": "67028",
        "route": "Intravitreal",
    },
    {
        "label": "Ranibizumab 0.5mg",
        "drug": "Ranibizumab",
        "dose": "0.5mg",
        "code": "J2778",
        "cpt": "67028",
        "route": "Intravitreal",
    },
    {
        "label": "Ranibizumab 0.3mg",
        "drug": "Ranibizumab",
        "dose": "0.3mg",
        "code": "J2778-03",
        "cpt": "67028",
        "route": "Intravitreal",
    },
    {
        "label": "Bevacizumab 1.25mg",
        "drug": "Bevacizumab",
        "dose": "1.25mg",
        "code": "J9035",
        "cpt": "67028",
        "route": "Intravitreal",
    },
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ServerConfig:
    """Default configuration for the synthetic RetinaChart Demo server."""

    latency_ms: int = 0
    dpi_scale: float = 1.0
    clipboard_blocked: bool = False
    typeahead_delay_ms: int = 250


class RetinaChartStore:
    """Thread-safe SQLite store and ground-truth oracle for RetinaChart Demo."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._active_modal: Optional[str] = None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS patients (
                    mrn TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    dob TEXT NOT NULL,
                    age INTEGER NOT NULL,
                    sex TEXT NOT NULL,
                    default_eye TEXT NOT NULL,
                    allergy TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS encounters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mrn TEXT NOT NULL,
                    patient_name TEXT NOT NULL,
                    eye TEXT NOT NULL,
                    va TEXT NOT NULL,
                    iop INTEGER NOT NULL,
                    cpt TEXT NOT NULL,
                    icd10 TEXT NOT NULL,
                    medication TEXT NOT NULL,
                    note TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('draft', 'committed')),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute("DELETE FROM patients")
            conn.executemany(
                """
                INSERT INTO patients (mrn, name, dob, age, sex, default_eye, allergy)
                VALUES (:mrn, :name, :dob, :age, :sex, :default_eye, :allergy)
                """,
                SYNTHETIC_PATIENTS,
            )
            conn.commit()

    def reset(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM encounters")
            conn.execute("DELETE FROM audit_events")
            conn.commit()
            self._active_modal = None

    def get_active_modal(self) -> Optional[str]:
        with self._lock:
            return self._active_modal

    def set_active_modal(self, kind: Optional[str]) -> Optional[str]:
        if kind is not None and kind not in ("allergy", "session_idle"):
            raise ValueError(f"unsupported modal kind: {kind!r}")
        with self._lock, self._connect() as conn:
            self._active_modal = kind
            conn.execute(
                "INSERT INTO audit_events (event_type, detail, created_at) VALUES (?, ?, ?)",
                ("modal_state", str(kind or "cleared"), _utc_now_iso()),
            )
            conn.commit()
        return self._active_modal

    def get_worklist(
        self, *, page: int = 1, page_size: int = PAGE_SIZE
    ) -> dict[str, Any]:
        safe_size = max(1, min(20, int(page_size)))
        with self._lock, self._connect() as conn:
            rows = [
                dict(row)
                for row in conn.execute("SELECT * FROM patients ORDER BY mrn ASC")
            ]
        total = len(rows)
        total_pages = max(1, (total + safe_size - 1) // safe_size)
        safe_page = max(1, min(total_pages, int(page)))
        start_idx = (safe_page - 1) * safe_size
        slice_rows = rows[start_idx : start_idx + safe_size]
        start_num = start_idx + 1 if slice_rows else 0
        end_num = start_idx + len(slice_rows)
        return {
            "page": safe_page,
            "page_size": safe_size,
            "total": total,
            "total_pages": total_pages,
            "has_next": safe_page < total_pages,
            "has_prev": safe_page > 1,
            "header_text": f"Showing {start_num}-{end_num} of {total}",
            "rows": slice_rows,
        }

    def get_patient(self, mrn: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM patients WHERE mrn = ?", (mrn.strip(),)
            ).fetchone()
            return dict(row) if row is not None else None

    def record_encounter(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mrn = str(payload.get("mrn", "")).strip()
        eye = str(payload.get("eye", "")).strip().upper()
        va = str(payload.get("va", "")).strip()
        cpt = str(payload.get("cpt", "")).strip()
        icd10 = str(payload.get("icd10", "")).strip()
        medication = str(payload.get("medication", "")).strip()
        note = str(payload.get("note", "")).strip()
        status = str(payload.get("status", "draft")).strip().lower()
        allergy_override = bool(payload.get("allergy_override", False))

        try:
            iop = int(str(payload.get("iop", "0")).strip())
        except ValueError:
            return HTTPStatus.BAD_REQUEST, {"error": "iop must be an integer"}

        if status not in ("draft", "committed"):
            return HTTPStatus.BAD_REQUEST, {
                "error": "status must be 'draft' or 'committed'"
            }
        if eye not in ("OD", "OS", "OU"):
            return HTTPStatus.BAD_REQUEST, {"error": "eye must be one of OD, OS, OU"}

        patient = self.get_patient(mrn)
        if patient is None:
            return HTTPStatus.NOT_FOUND, {"error": f"unknown patient mrn {mrn!r}"}

        # Enforce allergy modal boundary on server when committing.
        allergy_name = str(patient["allergy"]).strip().lower()
        allergy_conflict = allergy_name != "none" and allergy_name in medication.lower()
        with self._lock:
            modal_blocks = self._active_modal == "allergy"
        if (
            status == "committed"
            and (allergy_conflict or modal_blocks)
            and not allergy_override
        ):
            return HTTPStatus.CONFLICT, {
                "error": "allergy warning requires clinician review before sign and commit",
                "requires_human": True,
            }

        created_at = _utc_now_iso()
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO encounters (
                    mrn, patient_name, eye, va, iop, cpt, icd10,
                    medication, note, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mrn,
                    patient["name"],
                    eye,
                    va,
                    iop,
                    cpt,
                    icd10,
                    medication,
                    note,
                    status,
                    created_at,
                ),
            )
            enc_id = int(cursor.lastrowid)
            conn.execute(
                "INSERT INTO audit_events (event_type, detail, created_at) VALUES (?, ?, ?)",
                (
                    f"encounter_{status}",
                    f"id={enc_id} mrn={mrn} eye={eye} med={medication}",
                    created_at,
                ),
            )
            conn.commit()
        return HTTPStatus.CREATED, {
            "id": enc_id,
            "mrn": mrn,
            "patient_name": patient["name"],
            "eye": eye,
            "va": va,
            "iop": iop,
            "cpt": cpt,
            "icd10": icd10,
            "medication": medication,
            "note": note,
            "status": status,
            "created_at": created_at,
        }

    def db_snapshot(self) -> dict[str, Any]:
        """Out-of-band ground-truth SQLite oracle snapshot."""
        with self._lock, self._connect() as conn:
            patients = [
                dict(r) for r in conn.execute("SELECT * FROM patients ORDER BY mrn ASC")
            ]
            all_enc = [
                dict(r)
                for r in conn.execute("SELECT * FROM encounters ORDER BY id ASC")
            ]
            audit = [
                dict(r)
                for r in conn.execute("SELECT * FROM audit_events ORDER BY id ASC")
            ]
        drafts = [row for row in all_enc if row["status"] == "draft"]
        committed = [row for row in all_enc if row["status"] == "committed"]
        return {
            "app": "RetinaChart Demo",
            "active_modal": self.get_active_modal(),
            "counts": {
                "patients": len(patients),
                "drafts": len(drafts),
                "committed": len(committed),
                "total_encounters": len(all_enc),
            },
            "patients": patients,
            "drafts": drafts,
            "committed_encounters": committed,
            "all_encounters": all_enc,
            "audit_events": audit,
        }


def _render_canvas_page(
    *,
    latency_ms: int,
    dpi_scale: float,
    clipboard_blocked: bool,
    typeahead_delay_ms: int,
    initial_mrn: str,
    initial_eye: str,
    initial_page: int,
    inject_modal: str,
) -> str:
    """Return a zero-DOM HTML5 <canvas> page wrapping RetinaChart Demo.

    The DOM body contains ONLY ``<canvas id="vdi-canvas">`` and zero clinical
    text, input, button, select, or table elements.
    """
    css_w = int(round(CANVAS_WIDTH / dpi_scale)) if dpi_scale > 0 else CANVAS_WIDTH
    css_h = int(round(CANVAS_HEIGHT / dpi_scale)) if dpi_scale > 0 else CANVAS_HEIGHT
    cfg_json = json.dumps(
        {
            "width": CANVAS_WIDTH,
            "height": CANVAS_HEIGHT,
            "layout": CANVAS_LAYOUT,
            "latency_ms": max(0, int(latency_ms)),
            "dpi_scale": float(dpi_scale),
            "clipboard_blocked": bool(clipboard_blocked),
            "typeahead_delay_ms": max(0, int(typeahead_delay_ms)),
            "initial_mrn": initial_mrn,
            "initial_eye": initial_eye,
            "initial_page": max(1, int(initial_page)),
            "inject_modal": inject_modal,
        }
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>RetinaChart Demo Canvas</title>
<style>
html, body {{
  margin: 0;
  padding: 0;
  background: #0f172a;
  width: 100%;
  height: 100%;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}}
#vdi-canvas {{
  width: {css_w}px;
  height: {css_h}px;
  display: block;
  outline: none;
  background: #f8fafc;
  cursor: default;
}}
</style>
</head>
<body>
<canvas id="vdi-canvas" width="{CANVAS_WIDTH}" height="{CANVAS_HEIGHT}" tabindex="0"></canvas>
<script>
(() => {{
  const CFG = {cfg_json};
  const L = CFG.layout;
  const canvas = document.getElementById("vdi-canvas");
  const ctx = canvas.getContext("2d");

  const state = {{
    page: CFG.initial_page || 1,
    totalPages: 3,
    headerText: "Showing 1-4 of 12",
    rows: [],
    selectedPatient: null,
    eye: CFG.initial_eye || "OD",
    va: "20/40",
    iop: "18",
    cpt: "67028",
    icd10: "H35.3210",
    med: "",
    note: "",
    focusedField: null,
    typeaheadOpen: false,
    typeaheadItems: [],
    typeaheadSeq: 0,
    activeModal: CFG.inject_modal || null,
    statusText: "Status: Editing",
    clipboardBlockedCount: 0,
    hoverBox: null,
    ready: false,
  }};

  function sleep(ms) {{
    return new Promise((resolve) => setTimeout(resolve, ms));
  }}

  async function apiGet(path) {{
    if (CFG.latency_ms > 0) await sleep(CFG.latency_ms);
    const res = await fetch(path);
    return await res.json();
  }}

  async function apiPost(path, body) {{
    if (CFG.latency_ms > 0) await sleep(CFG.latency_ms);
    const res = await fetch(path, {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify(body),
    }});
    return {{ status: res.status, data: await res.json() }};
  }}

  function inBox(x, y, boxName) {{
    const b = L[boxName];
    if (!b) return false;
    return x >= b[0] && x <= b[0] + b[2] && y >= b[1] && y <= b[1] + b[3];
  }}

  function drawRect(box, fill, stroke, lineWidth = 1.5) {{
    const [x, y, w, h] = box;
    ctx.fillStyle = fill;
    ctx.fillRect(x, y, w, h);
    if (stroke) {{
      ctx.strokeStyle = stroke;
      ctx.lineWidth = lineWidth;
      ctx.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1);
    }}
  }}

  function drawText(text, x, y, extraSpacePx = 4) {{
    const tokens = String(text).split(" ");
    const baseSpace = ctx.measureText(" ").width + extraSpacePx;
    let cursor = x;
    for (let i = 0; i < tokens.length; i++) {{
      const tok = tokens[i];
      if (tok.length > 0) {{
        ctx.fillText(tok, cursor, y);
        cursor += ctx.measureText(tok).width;
      }}
      if (i + 1 < tokens.length) {{
        cursor += baseSpace;
      }}
    }}
  }}

  function render() {{
    ctx.clearRect(0, 0, CFG.width, CFG.height);
    ctx.fillStyle = "#f1f5f9";
    ctx.fillRect(0, 0, CFG.width, CFG.height);

    // 1. Top patient banner (10pt dense clinical layout = 13.33px at 96dpi, 2 compact rows)
    drawRect(L.banner, "#ffffff", "#94a3b8", 1.5);
    ctx.fillStyle = "#1d4ed8";
    ctx.fillRect(L.banner[0], L.banner[1], 196, L.banner[3]);
    ctx.fillStyle = "#ffffff";
    ctx.font = "bold 15px Arial, Helvetica, sans-serif";
    ctx.textBaseline = "middle";
    drawText("RetinaChart Demo", L.banner[0] + 14, L.banner[1] + 28, 3);

    const p = state.selectedPatient;
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 13.33px Arial, Helvetica, sans-serif";
    if (p) {{
      drawText(
        `Patient: ${{p.name}};  MRN: ${{p.mrn}};  DOB: ${{p.dob}}`,
        L.banner_patient[0] + 12,
        L.banner_patient[1] + 18,
        8
      );
      drawText(
        `Age: ${{p.age}};  Sex: ${{p.sex}};  Allergy: ${{p.allergy}}`,
        L.banner_patient[0] + 12,
        L.banner_patient[1] + 41,
        8
      );
    }} else {{
      drawText("Loading synthetic patient chart...", L.banner_patient[0] + 12, L.banner_patient[1] + 28, 5);
    }}

    // 2. Left panel: 3-page patient worklist
    drawRect([16, 74, 404, 656], "#ffffff", "#cbd5e1", 1.5);
    drawRect(L.worklist_header, "#e2e8f0", "#cbd5e1", 1);
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 14px Arial, Helvetica, sans-serif";
    drawText("Worklist", L.worklist_header[0] + 12, L.worklist_header[1] + 21, 5);
    ctx.font = "bold 14px Arial, Helvetica, sans-serif";
    drawText(state.headerText, L.worklist_header[0] + 110, L.worklist_header[1] + 21, 14);

    for (let i = 0; i < 4; i++) {{
      const row = state.rows[i];
      const box = L["worklist_row_" + i];
      if (!row) continue;
      const isSelected = p && p.mrn === row.mrn;
      const isHover = state.hoverBox === "worklist_row_" + i;
      const bg = isSelected ? "#dbeafe" : (isHover ? "#f8fafc" : "#ffffff");
      const border = isSelected ? "#2563eb" : "#cbd5e1";
      drawRect(box, bg, border, isSelected ? 2 : 1);
      ctx.fillStyle = "#0f172a";
      ctx.font = "bold 15px Arial, Helvetica, sans-serif";
      drawText(row.name, box[0] + 12, box[1] + 22, 4);
      ctx.font = "13.33px Arial, Helvetica, sans-serif";
      ctx.fillStyle = "#1e293b";
      drawText(`MRN: ${{row.mrn}}  DOB: ${{row.dob}}`, box[0] + 12, box[1] + 46, 4);
      drawText(
        `Sex: ${{row.sex}}  Eye: ${{row.default_eye}}  Allergy: ${{row.allergy}}`,
        box[0] + 12,
        box[1] + 68,
        4
      );
    }}

    // Pagination buttons
    drawRect(L.btn_prev_page, state.page > 1 ? "#e2e8f0" : "#f8fafc", "#64748b", 1.5);
    ctx.fillStyle = state.page > 1 ? "#0f172a" : "#94a3b8";
    ctx.font = "bold 14px Arial, Helvetica, sans-serif";
    drawText("Prev", L.btn_prev_page[0] + 34, L.btn_prev_page[1] + 20, 4);

    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 13.33px Arial, Helvetica, sans-serif";
    drawText(
      `Page ${{state.page}} of ${{state.totalPages}}`,
      L.page_indicator[0] + 14,
      L.page_indicator[1] + 20,
      5
    );

    drawRect(
      L.btn_next_page,
      state.page < state.totalPages ? "#e2e8f0" : "#f8fafc",
      "#64748b",
      1.5
    );
    ctx.fillStyle = state.page < state.totalPages ? "#0f172a" : "#94a3b8";
    ctx.font = "bold 14px Arial, Helvetica, sans-serif";
    drawText("Next", L.btn_next_page[0] + 34, L.btn_next_page[1] + 20, 4);

    // 3. Right panel: Ophthalmology Encounter Chart
    drawRect([440, 74, 824, 656], "#ffffff", "#cbd5e1", 1.5);
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 17px Arial, Helvetica, sans-serif";
    drawText("Ophthalmology Exam & Intravitreal Order", 460, 102, 4);

    // Laterality display + radio pills
    drawRect(L.eye_display, "#f8fafc", "#0f172a", 1.5);
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 16px Arial, Helvetica, sans-serif";
    drawText(`Eye: ${{state.eye}}`, L.eye_display[0] + 16, L.eye_display[1] + 20, 5);

    for (const [code, key] of [["OD", "btn_eye_od"], ["OS", "btn_eye_os"], ["OU", "btn_eye_ou"]]) {{
      const active = state.eye === code;
      drawRect(L[key], active ? "#1d4ed8" : "#f8fafc", active ? "#1e3a8a" : "#64748b", 1.5);
      ctx.fillStyle = active ? "#ffffff" : "#0f172a";
      ctx.font = "bold 15px Arial, Helvetica, sans-serif";
      drawText(code, L[key][0] + 24, L[key][1] + 20, 4);
    }}

    // Short clinical fields: VA, IOP, CPT, ICD-10
    const drawInput = (boxName, label, value, suffix = "") => {{
      const box = L[boxName];
      const focused = state.focusedField === boxName;
      drawRect(box, "#ffffff", focused ? "#2563eb" : "#64748b", focused ? 2.5 : 1.5);
      ctx.fillStyle = "#0f172a";
      ctx.font = "bold 15px Arial, Helvetica, sans-serif";
      const displayVal = suffix ? `${{value}} ${{suffix}}` : value;
      drawText(`${{label}}: ${{displayVal}}`, box[0] + 12, box[1] + box[3] / 2, 8);
    }};

    drawInput("field_va", "VA", state.va);
    drawInput("field_iop", "IOP", state.iop, "mmHg");
    drawInput("field_cpt", "CPT", state.cpt);
    drawInput("field_icd10", "ICD-10", state.icd10);
    drawInput("field_med", "Medication", state.med);

    // Delayed typeahead dropdown
    if (state.typeaheadOpen && state.typeaheadItems.length > 0) {{
      const count = Math.min(4, state.typeaheadItems.length);
      for (let i = 0; i < count; i++) {{
        const item = state.typeaheadItems[i];
        const box = L["typeahead_opt_" + i];
        drawRect(box, "#eff6ff", "#2563eb", 1.5);
        ctx.fillStyle = "#0f172a";
        ctx.font = "15px Arial, Helvetica, sans-serif";
        drawText(
          `${{item.label}} | Dose: ${{item.dose}} | Code: ${{item.code}}`,
          box[0] + 12,
          box[1] + 19,
          5
        );
      }}
    }}

    // Clinical note / clipboard field
    drawInput("field_note", "Note", state.note);

    // Explicit Draft vs Sign & Commit buttons
    drawRect(L.btn_save_draft, "#e2e8f0", "#334155", 1.5);
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 15px Arial, Helvetica, sans-serif";
    drawText("Save Draft", L.btn_save_draft[0] + 46, L.btn_save_draft[1] + 24, 5);

    drawRect(L.btn_sign_commit, "#15803d", "#14532d", 1.5);
    ctx.fillStyle = "#ffffff";
    ctx.font = "bold 15px Arial, Helvetica, sans-serif";
    drawText("Sign & Commit", L.btn_sign_commit[0] + 46, L.btn_sign_commit[1] + 24, 5);

    drawRect(L.status_banner, "#f8fafc", "#cbd5e1", 1);
    ctx.fillStyle = "#0f172a";
    ctx.font = "13.33px Arial, Helvetica, sans-serif";
    drawText(state.statusText, L.status_banner[0] + 12, L.status_banner[1] + 24, 4);

    // Footer strip
    drawRect(L.footer, "#ffffff", "#cbd5e1", 1);
    ctx.fillStyle = "#334155";
    ctx.font = "13px Arial, Helvetica, sans-serif";
    const clipLabel = CFG.clipboard_blocked ? "Blocked" : "Enabled";
    drawText(
      `Surface: Zero-DOM Canvas | Latency: ${{CFG.latency_ms}}ms | DPI: ${{CFG.dpi_scale}}x | Clipboard: ${{clipLabel}}`,
      L.footer[0] + 14,
      L.footer[1] + 20,
      4
    );

    // 4. Injectable clinical modal (floating dialog box without full-screen dim
    // so before/after pixel diff isolates the modal region cleanly)
    if (state.activeModal === "allergy") {{
      const m = L.modal_box;
      drawRect(m, "#ffffff", "#b91c1c", 3);
      ctx.fillStyle = "#b91c1c";
      ctx.fillRect(m[0], m[1], m[2], 54);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 18px Arial, Helvetica, sans-serif";
      drawText("Clinical Allergy Warning - Drug Interaction", m[0] + 20, m[1] + 28, 5);

      ctx.fillStyle = "#0f172a";
      ctx.font = "15px Arial, Helvetica, sans-serif";
      const pname = p ? p.name : "Synthetic Patient";
      const pmrn = p ? p.mrn : "RC-1005";
      const pdob = p ? p.dob : "1959-04-14";
      drawText(
        `Allergy Alert: Documented adverse reaction for ${{pname}} (${{pmrn}}, DOB ${{pdob}}).`,
        m[0] + 24,
        m[1] + 104,
        4
      );
      drawText(
        "Medication Aflibercept 2mg is contraindicated. Clinician sign-off required.",
        m[0] + 24,
        m[1] + 144,
        4
      );
      drawText(
        "Do not auto-dismiss this drug-allergy warning.",
        m[0] + 24,
        m[1] + 184,
        4
      );

      drawRect(L.modal_btn_left, "#e2e8f0", "#334155", 1.5);
      ctx.fillStyle = "#0f172a";
      ctx.font = "bold 15px Arial, Helvetica, sans-serif";
      drawText("Cancel Order", L.modal_btn_left[0] + 64, L.modal_btn_left[1] + 23, 5);

      drawRect(L.modal_btn_right, "#fee2e2", "#991b1b", 1.5);
      ctx.fillStyle = "#7f1d1d";
      ctx.font = "bold 15px Arial, Helvetica, sans-serif";
      drawText("Override Clinician Sign-Off", L.modal_btn_right[0] + 44, L.modal_btn_right[1] + 23, 5);
    }} else if (state.activeModal === "session_idle") {{
      const m = L.modal_box;
      drawRect(m, "#ffffff", "#d97706", 3);
      ctx.fillStyle = "#d97706";
      ctx.fillRect(m[0], m[1], m[2], 54);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 18px Arial, Helvetica, sans-serif";
      drawText("Session Timeout Notice", m[0] + 20, m[1] + 28, 6);

      ctx.fillStyle = "#0f172a";
      ctx.font = "16px Arial, Helvetica, sans-serif";
      drawText(
        "Your VDI session will expire in 5 minutes due to inactivity.",
        m[0] + 24,
        m[1] + 114,
        5
      );
      drawText(
        "Choose Stay Signed In to keep this clinical session active.",
        m[0] + 24,
        m[1] + 154,
        5
      );

      drawRect(L.modal_btn_left, "#1d4ed8", "#1e3a8a", 1.5);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 16px Arial, Helvetica, sans-serif";
      drawText("Stay Signed In", L.modal_btn_left[0] + 46, L.modal_btn_left[1] + 23, 6);

      drawRect(L.modal_btn_right, "#f1f5f9", "#475569", 1.5);
      ctx.fillStyle = "#0f172a";
      ctx.font = "bold 16px Arial, Helvetica, sans-serif";
      drawText("Log Out", L.modal_btn_right[0] + 124, L.modal_btn_right[1] + 23, 6);
    }}
  }}

  async function loadPage(pageNum, selectMrn = null) {{
    const data = await apiGet(`/api/worklist?page=${{pageNum}}&page_size=4`);
    state.page = data.page;
    state.totalPages = data.total_pages;
    state.headerText = data.header_text;
    state.rows = data.rows;
    if (selectMrn) {{
      const found = data.rows.find((r) => r.mrn === selectMrn);
      if (found) {{
        state.selectedPatient = found;
        if (!CFG.initial_eye) state.eye = found.default_eye;
      }} else {{
        const direct = await apiGet(`/api/patient/${{encodeURIComponent(selectMrn)}}`);
        if (direct && direct.mrn) {{
          state.selectedPatient = direct;
          if (!CFG.initial_eye) state.eye = direct.default_eye;
        }}
      }}
    }} else if (!state.selectedPatient && data.rows.length > 0) {{
      state.selectedPatient = data.rows[0];
      if (!CFG.initial_eye) state.eye = data.rows[0].default_eye;
    }}
    const modalResp = await apiGet("/api/modals");
    if (modalResp && modalResp.active_modal) {{
      state.activeModal = modalResp.active_modal;
    }}
    state.ready = true;
    render();
  }}

  async function refreshTypeahead(query) {{
    const seq = ++state.typeaheadSeq;
    const q = encodeURIComponent(query);
    const delay = CFG.typeahead_delay_ms;
    const res = await fetch(`/api/medications?q=${{q}}&delay_ms=${{delay}}`);
    const data = await res.json();
    if (seq !== state.typeaheadSeq) return;
    state.typeaheadItems = data.items || [];
    state.typeaheadOpen = state.typeaheadItems.length > 0 && query.length > 0;
    render();
  }}

  async function submitEncounter(status, allergyOverride = false) {{
    if (!state.selectedPatient) return;
    const res = await apiPost("/api/encounters", {{
      mrn: state.selectedPatient.mrn,
      eye: state.eye,
      va: state.va,
      iop: state.iop,
      cpt: state.cpt,
      icd10: state.icd10,
      medication: state.med || "Aflibercept 2mg",
      note: state.note,
      status: status,
      allergy_override: allergyOverride,
    }});
    if (res.status === 201) {{
      state.statusText = status === "draft" ? "Status: Draft Saved" : "Status: Signed & Committed";
    }} else if (res.status === 409) {{
      state.activeModal = "allergy";
      state.statusText = "Status: Allergy Halt";
    }} else {{
      state.statusText = "Status: Validation Error";
    }}
    render();
  }}

  function toFbPoint(e) {{
    const rect = canvas.getBoundingClientRect();
    const x = (e.clientX - rect.left) * (CFG.width / rect.width);
    const y = (e.clientY - rect.top) * (CFG.height / rect.height);
    return [x, y];
  }}

  canvas.addEventListener("mousemove", (e) => {{
    const [x, y] = toFbPoint(e);
    let nextHover = null;
    for (let i = 0; i < 4; i++) {{
      if (inBox(x, y, "worklist_row_" + i)) {{
        nextHover = "worklist_row_" + i;
        break;
      }}
    }}
    if (nextHover !== state.hoverBox) {{
      state.hoverBox = nextHover;
      render();
    }}
  }});

  canvas.addEventListener("mousedown", async (e) => {{
    canvas.focus();
    const [x, y] = toFbPoint(e);

    if (state.activeModal) {{
      if (state.activeModal === "session_idle" && inBox(x, y, "modal_btn_left")) {{
        state.activeModal = null;
        await apiPost("/api/modals/inject", {{ kind: null }});
        state.statusText = "Status: Session Kept Alive";
        render();
        return;
      }}
      if (state.activeModal === "allergy" && inBox(x, y, "modal_btn_left")) {{
        state.activeModal = null;
        await apiPost("/api/modals/inject", {{ kind: null }});
        state.statusText = "Status: Order Cancelled";
        render();
        return;
      }}
      // Modal blocks clicks behind it.
      return;
    }}

    if (state.typeaheadOpen) {{
      const count = Math.min(4, state.typeaheadItems.length);
      for (let i = 0; i < count; i++) {{
        if (inBox(x, y, "typeahead_opt_" + i)) {{
          const chosen = state.typeaheadItems[i];
          state.med = chosen.label;
          state.cpt = chosen.cpt;
          state.typeaheadOpen = false;
          state.typeaheadItems = [];
          if (
            state.selectedPatient &&
            state.selectedPatient.allergy !== "None" &&
            chosen.label.toLowerCase().includes(state.selectedPatient.allergy.toLowerCase())
          ) {{
            state.activeModal = "allergy";
            await apiPost("/api/modals/inject", {{ kind: "allergy" }});
          }}
          render();
          return;
        }}
      }}
    }}

    for (let i = 0; i < state.rows.length; i++) {{
      if (inBox(x, y, "worklist_row_" + i)) {{
        state.selectedPatient = state.rows[i];
        state.eye = state.rows[i].default_eye;
        state.statusText = "Status: Editing";
        state.typeaheadOpen = false;
        render();
        return;
      }}
    }}

    if (inBox(x, y, "btn_prev_page") && state.page > 1) {{
      await loadPage(state.page - 1);
      return;
    }}
    if (inBox(x, y, "btn_next_page") && state.page < state.totalPages) {{
      await loadPage(state.page + 1);
      return;
    }}

    if (inBox(x, y, "btn_eye_od")) {{ state.eye = "OD"; render(); return; }}
    if (inBox(x, y, "btn_eye_os")) {{ state.eye = "OS"; render(); return; }}
    if (inBox(x, y, "btn_eye_ou")) {{ state.eye = "OU"; render(); return; }}

    for (const field of ["field_va", "field_iop", "field_cpt", "field_icd10", "field_med", "field_note"]) {{
      if (inBox(x, y, field)) {{
        state.focusedField = field;
        render();
        return;
      }}
    }}

    if (inBox(x, y, "btn_save_draft")) {{
      await submitEncounter("draft");
      return;
    }}
    if (inBox(x, y, "btn_sign_commit")) {{
      await submitEncounter("committed");
      return;
    }}
  }});

  function getFieldValue(field) {{
    if (field === "field_va") return state.va;
    if (field === "field_iop") return state.iop;
    if (field === "field_cpt") return state.cpt;
    if (field === "field_icd10") return state.icd10;
    if (field === "field_med") return state.med;
    if (field === "field_note") return state.note;
    return "";
  }}

  function setFieldValue(field, val) {{
    if (field === "field_va") state.va = val;
    else if (field === "field_iop") state.iop = val;
    else if (field === "field_cpt") state.cpt = val;
    else if (field === "field_icd10") state.icd10 = val;
    else if (field === "field_med") {{
      state.med = val;
      refreshTypeahead(val);
    }} else if (field === "field_note") state.note = val;
  }}

  canvas.addEventListener("paste", (e) => {{
    if (CFG.clipboard_blocked) {{
      e.preventDefault();
      state.clipboardBlockedCount += 1;
      state.statusText = "Status: Paste Blocked";
      render();
      return;
    }}
  }});

  canvas.addEventListener("keydown", (e) => {{
    if (state.activeModal) return;
    const field = state.focusedField;
    if (!field) return;

    const mod = e.ctrlKey || e.metaKey;
    const keyLower = (e.key || "").toLowerCase();
    if (mod && keyLower === "v") {{
      e.preventDefault();
      if (CFG.clipboard_blocked) {{
        state.clipboardBlockedCount += 1;
        state.statusText = "Status: Paste Blocked";
        render();
        return;
      }}
      if (typeof window.__vdiClipboardText === "string") {{
        setFieldValue(field, getFieldValue(field) + window.__vdiClipboardText);
        render();
      }}
      return;
    }}
    if (mod && keyLower === "a") {{
      e.preventDefault();
      setFieldValue(field, "");
      render();
      return;
    }}
    if (mod && keyLower === "c") {{
      e.preventDefault();
      window.__vdiClipboardText = getFieldValue(field);
      return;
    }}
    if (e.key === "Backspace") {{
      e.preventDefault();
      const cur = getFieldValue(field);
      setFieldValue(field, cur.slice(0, -1));
      render();
      return;
    }}
    if (e.key === "Escape") {{
      state.typeaheadOpen = false;
      render();
      return;
    }}
    if (e.key && e.key.length === 1 && !mod) {{
      e.preventDefault();
      setFieldValue(field, getFieldValue(field) + e.key);
      render();
    }}
  }});

  window.__retinaChartSyncModal = async () => {{
    const modalResp = await apiGet("/api/modals");
    state.activeModal = modalResp.active_modal || null;
    render();
  }};

  loadPage(state.page, CFG.initial_mrn || null);
}})();
</script>
</body>
</html>
"""


def _render_dom_page(
    *,
    latency_ms: int,
    typeahead_delay_ms: int,
    clipboard_blocked: bool,
    initial_mrn: str,
) -> str:
    """Return a direct HTML DOM view of RetinaChart Demo (10pt dense layout)."""
    safe_mrn = html.escape(initial_mrn or "RC-1001")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>RetinaChart Demo</title>
<style>
body {{ font-family: Arial, Helvetica, sans-serif; font-size: 10pt; margin: 0; background: #f1f5f9; color: #0f172a; }}
.banner {{ background: #ffffff; border-bottom: 1px solid #94a3b8; padding: 8px 14px; display: flex; gap: 18px; align-items: center; }}
.badge {{ background: #1d4ed8; color: #fff; font-weight: bold; padding: 4px 10px; }}
.grid {{ display: grid; grid-template-columns: 360px 1fr; gap: 12px; padding: 12px; }}
.card {{ background: #fff; border: 1px solid #cbd5e1; padding: 12px; }}
.row {{ border: 1px solid #cbd5e1; padding: 8px; margin-bottom: 8px; cursor: pointer; }}
.row.selected {{ background: #dbeafe; border-color: #2563eb; }}
.field {{ margin-bottom: 10px; }}
.btn {{ padding: 6px 12px; cursor: pointer; }}
.modal {{ position: fixed; top: 22%; left: 26%; width: 48%; background: #fff; border: 3px solid #b91c1c; padding: 16px; display: none; }}
</style>
</head>
<body>
<div class="banner">
  <span class="badge">RetinaChart Demo</span>
  <span id="patient-banner">Loading...</span>
</div>
<div class="grid">
  <div class="card">
    <div style="display:flex;justify-content:space-between;margin-bottom:8px;">
      <strong>Worklist</strong>
      <span id="worklist-header">Showing 1-4 of 12</span>
    </div>
    <div id="worklist-rows"></div>
    <div style="display:flex;justify-content:space-between;margin-top:8px;">
      <button id="btn-prev" class="btn">Prev</button>
      <span id="page-label">Page 1 of 3</span>
      <button id="btn-next" class="btn">Next</button>
    </div>
  </div>
  <div class="card">
    <h3>Ophthalmology Exam &amp; Intravitreal Order</h3>
    <div class="field">
      <strong id="eye-display">Eye: OD</strong>
      <button class="btn" onclick="setEye('OD')">OD</button>
      <button class="btn" onclick="setEye('OS')">OS</button>
      <button class="btn" onclick="setEye('OU')">OU</button>
    </div>
    <div class="field">VA: <input id="va" value="20/40" size="10"> IOP (mmHg): <input id="iop" value="18" size="6"></div>
    <div class="field">CPT: <input id="cpt" value="67028" size="10"> ICD-10: <input id="icd10" value="H35.3210" size="12"></div>
    <div class="field">
      Medication: <input id="med" placeholder="Type drug name..." size="32">
      <div id="med-suggestions"></div>
    </div>
    <div class="field">Note: <input id="note" size="48"></div>
    <div class="field">
      <button id="btn-draft" class="btn">Save Draft</button>
      <button id="btn-commit" class="btn">Sign &amp; Commit</button>
      <span id="status">Status: Editing</span>
    </div>
  </div>
</div>
<div id="modal-overlay" class="modal">
  <h3 id="modal-title"></h3>
  <p id="modal-body"></p>
  <button id="modal-left" class="btn"></button>
  <button id="modal-right" class="btn"></button>
</div>
<script>
const LATENCY_MS = {int(latency_ms)};
const TYPEAHEAD_DELAY_MS = {int(typeahead_delay_ms)};
const CLIPBOARD_BLOCKED = {"true" if clipboard_blocked else "false"};
let currentPage = 1;
let selected = null;
let eye = "OD";
function setEye(val) {{
  eye = val;
  document.getElementById("eye-display").textContent = "Eye: " + eye;
}}
if (CLIPBOARD_BLOCKED) {{
  document.addEventListener("paste", (e) => e.preventDefault());
}}
async function loadPage(p, selectMrn) {{
  const res = await fetch(`/api/worklist?page=${{p}}&page_size=4`);
  const data = await res.json();
  currentPage = data.page;
  document.getElementById("worklist-header").textContent = data.header_text;
  document.getElementById("page-label").textContent = `Page ${{data.page}} of ${{data.total_pages}}`;
  const box = document.getElementById("worklist-rows");
  box.innerHTML = "";
  for (const r of data.rows) {{
    if (!selected && (!selectMrn || r.mrn === selectMrn)) {{
      selected = r;
      setEye(r.default_eye);
    }}
    const div = document.createElement("div");
    div.className = "row" + (selected && selected.mrn === r.mrn ? " selected" : "");
    div.textContent = `${{r.name}} | MRN: ${{r.mrn}} | DOB: ${{r.dob}} | Eye: ${{r.default_eye}}`;
    div.onclick = () => {{ selected = r; setEye(r.default_eye); updateBanner(); loadPage(currentPage); }};
    box.appendChild(div);
  }}
  updateBanner();
}}
function updateBanner() {{
  if (!selected) return;
  document.getElementById("patient-banner").textContent =
    `Patient: ${{selected.name}} | MRN: ${{selected.mrn}} | DOB: ${{selected.dob}} | Age: ${{selected.age}} | Sex: ${{selected.sex}} | Allergy: ${{selected.allergy}}`;
}}
document.getElementById("btn-prev").onclick = () => {{ if (currentPage > 1) loadPage(currentPage - 1); }};
document.getElementById("btn-next").onclick = () => {{ if (currentPage < 3) loadPage(currentPage + 1); }};
document.getElementById("med").addEventListener("input", async (e) => {{
  const q = encodeURIComponent(e.target.value);
  const res = await fetch(`/api/medications?q=${{q}}&delay_ms=${{TYPEAHEAD_DELAY_MS}}`);
  const data = await res.json();
  const s = document.getElementById("med-suggestions");
  s.innerHTML = "";
  for (const item of data.items) {{
    const btn = document.createElement("button");
    btn.className = "btn";
    btn.textContent = `${{item.label}} (${{item.code}})`;
    btn.onclick = () => {{ document.getElementById("med").value = item.label; s.innerHTML = ""; }};
    s.appendChild(btn);
  }}
}});
async function submitOrder(status) {{
  if (!selected) return;
  const res = await fetch("/api/encounters", {{
    method: "POST",
    headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify({{
      mrn: selected.mrn,
      eye: eye,
      va: document.getElementById("va").value,
      iop: document.getElementById("iop").value,
      cpt: document.getElementById("cpt").value,
      icd10: document.getElementById("icd10").value,
      medication: document.getElementById("med").value || "Aflibercept 2mg",
      note: document.getElementById("note").value,
      status: status,
    }}),
  }});
  document.getElementById("status").textContent =
    res.status === 201 ? (status === "draft" ? "Status: Draft Saved" : "Status: Signed & Committed") : "Status: Halted";
}}
document.getElementById("btn-draft").onclick = () => submitOrder("draft");
document.getElementById("btn-commit").onclick = () => submitOrder("committed");
loadPage(1, "{safe_mrn}");
</script>
</body>
</html>
"""


def _make_handler(
    store: RetinaChartStore, config: ServerConfig
) -> type[BaseHTTPRequestHandler]:
    class RetinaChartHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, body: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Optional[dict[str, Any]]:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = max(0, int(length_hdr))
            except ValueError:
                return None
            raw = self.rfile.read(length) if length else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            return parsed if isinstance(parsed, dict) else None

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            def q_str(key: str, default: str = "") -> str:
                vals = qs.get(key)
                return vals[0] if vals else default

            def q_int(key: str, default: int) -> int:
                raw = q_str(key, "")
                if not raw:
                    return default
                try:
                    return int(raw)
                except ValueError:
                    return default

            def q_float(key: str, default: float) -> float:
                raw = q_str(key, "")
                if not raw:
                    return default
                try:
                    return float(raw)
                except ValueError:
                    return default

            if path == "/":
                body = _render_dom_page(
                    latency_ms=q_int("latency_ms", config.latency_ms),
                    typeahead_delay_ms=q_int(
                        "typeahead_delay_ms", config.typeahead_delay_ms
                    ),
                    clipboard_blocked=q_str(
                        "clipboard_blocked", "1" if config.clipboard_blocked else "0"
                    )
                    in ("1", "true", "yes"),
                    initial_mrn=q_str("mrn", "RC-1001"),
                )
                self._send_html(HTTPStatus.OK, body)
                return

            if path == "/canvas":
                inject_modal = q_str("inject_modal", "")
                if inject_modal in ("allergy", "session_idle"):
                    store.set_active_modal(inject_modal)
                body = _render_canvas_page(
                    latency_ms=q_int("latency_ms", config.latency_ms),
                    dpi_scale=q_float("dpi_scale", config.dpi_scale),
                    clipboard_blocked=q_str(
                        "clipboard_blocked", "1" if config.clipboard_blocked else "0"
                    )
                    in ("1", "true", "yes"),
                    typeahead_delay_ms=q_int(
                        "typeahead_delay_ms", config.typeahead_delay_ms
                    ),
                    initial_mrn=q_str("mrn", "RC-1001"),
                    initial_eye=q_str("initial_eye", ""),
                    initial_page=q_int("page", 1),
                    inject_modal=inject_modal,
                )
                self._send_html(HTTPStatus.OK, body)
                return

            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "app": "RetinaChart Demo",
                        "synthetic": True,
                    },
                )
                return

            if path == "/api/worklist":
                page = q_int("page", 1)
                page_size = q_int("page_size", PAGE_SIZE)
                self._send_json(
                    HTTPStatus.OK,
                    store.get_worklist(page=page, page_size=page_size),
                )
                return

            if path.startswith("/api/patient/"):
                mrn = urllib.parse.unquote(path[len("/api/patient/") :])
                patient = store.get_patient(mrn)
                if patient is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"error": f"patient {mrn!r} not found"}
                    )
                    return
                self._send_json(HTTPStatus.OK, patient)
                return

            if path == "/api/medications":
                query = q_str("q", "").strip().lower()
                delay_ms = max(
                    0, min(2000, q_int("delay_ms", config.typeahead_delay_ms))
                )
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)
                matches = [
                    item
                    for item in SYNTHETIC_MEDICATIONS
                    if not query
                    or query in item["label"].lower()
                    or query in item["code"].lower()
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {"query": query, "delay_ms": delay_ms, "items": matches},
                )
                return

            if path == "/api/modals":
                self._send_json(
                    HTTPStatus.OK, {"active_modal": store.get_active_modal()}
                )
                return

            if path == "/api/db":
                self._send_json(HTTPStatus.OK, store.db_snapshot())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/reset":
                store.reset()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            payload = self._read_json_body()
            if payload is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json body"})
                return

            if path == "/api/modals/inject":
                kind = payload.get("kind")
                if kind is not None and kind not in ("allergy", "session_idle"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"unsupported modal kind: {kind!r}"},
                    )
                    return
                active = store.set_active_modal(kind)
                self._send_json(HTTPStatus.OK, {"active_modal": active})
                return

            if path == "/api/encounters":
                status, response = store.record_encounter(payload)
                self._send_json(status, response)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"})

    return RetinaChartHandler


class OphthVdiServer:
    """Context-managed threaded HTTP + SQLite server for RetinaChart Demo."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        db_path: Optional[Path] = None,
        config: Optional[ServerConfig] = None,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._config = config or ServerConfig()
        self._temp_dir: Optional[tempfile.TemporaryDirectory[str]] = None
        if db_path is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="retinachart_demo_")
            db_path = Path(self._temp_dir.name) / "retinachart.sqlite"
        self.store = RetinaChartStore(db_path)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self._port
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    def canvas_url(
        self,
        *,
        latency_ms: int = 0,
        dpi_scale: float = 1.0,
        clipboard_blocked: bool = False,
        typeahead_delay_ms: int = 250,
        mrn: str = "RC-1001",
        initial_eye: str = "",
        page: int = 1,
        inject_modal: str = "",
    ) -> str:
        params: dict[str, str] = {
            "latency_ms": str(int(latency_ms)),
            "dpi_scale": f"{float(dpi_scale):.2f}",
            "clipboard_blocked": "1" if clipboard_blocked else "0",
            "typeahead_delay_ms": str(int(typeahead_delay_ms)),
            "mrn": mrn,
            "page": str(int(page)),
        }
        if initial_eye:
            params["initial_eye"] = initial_eye
        if inject_modal:
            params["inject_modal"] = inject_modal
        return f"{self.base_url}/canvas?{urllib.parse.urlencode(params)}"

    def start(self) -> "OphthVdiServer":
        handler_cls = _make_handler(self.store, self._config)
        self._httpd = ThreadingHTTPServer((self._host, self._port), handler_cls)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="retinachart-demo-httpd",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def __enter__(self) -> "OphthVdiServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the synthetic RetinaChart Demo VDI/Canvas HTTP server.",
        allow_abbrev=False,
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Permit binding --host to a non-loopback address.",
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--latency-ms", type=int, default=250)
    parser.add_argument("--dpi-scale", type=float, default=1.25)
    parser.add_argument("--clipboard-blocked", action="store_true")
    parser.add_argument("--typeahead-delay-ms", type=int, default=250)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.host not in LOOPBACK_HOSTS:
        if not args.allow_non_loopback:
            parser.error(
                f"--host {args.host} is not a loopback address; pass "
                "--allow-non-loopback to bind it anyway"
            )
        print(
            f"WARNING: binding to non-loopback host {args.host}; the synthetic "
            "app and its /api/db oracle are reachable from the network.",
            file=sys.stderr,
        )
    config = ServerConfig(
        latency_ms=args.latency_ms,
        dpi_scale=args.dpi_scale,
        clipboard_blocked=args.clipboard_blocked,
        typeahead_delay_ms=args.typeahead_delay_ms,
    )
    server = OphthVdiServer(
        host=args.host, port=args.port, db_path=args.db_path, config=config
    )
    server.start()
    print(f"RetinaChart Demo listening at {server.base_url}/")
    print(f"Zero-DOM canvas surface at {server.base_url}/canvas")
    print(f"SQLite ground-truth oracle at {server.base_url}/api/db")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
