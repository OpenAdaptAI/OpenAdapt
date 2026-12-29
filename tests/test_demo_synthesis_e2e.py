"""Demonstration synthesis end to end, on a real app in headless Chromium.

A stdlib HTTP server runs a small chart-review app. Its state lives on the
server, like a remote desktop session: a browser that crashes and reconnects
finds the same open chart and the same open dialog. The page is real HTML
and JavaScript, rendered by Playwright's Chromium.

The app has patient search (no match, one match, three patients with the
same name and different encounter dates, and "Too many patients found"),
three kinds of pop-up dialog ("Close Chart", "Assign a Relationship" and
"Clinical Alert: Sepsis"), an Advanced Filters dialog that takes MM/DD/YYYY dates,
and a note viewer with one note per page, a Next button that is disabled on
the last page, notes marked "In Error", a slow repaint after Next, and a
Copy button that sometimes does nothing on its first click.

A scripted teacher records three demonstrations. The synthesizer sees only
shifted, zero-PHI copies of two of them plus the narration; it never sees
the teacher's code. Then five gates run:

1. Zero-PHI egress: every byte sent to the synthesizer is scanned.
2. AST firewall: the program passes, and known-bad programs are refused.
3. Leave-one-out: the program reproduces the held-out third demonstration.
4. 30-row batch: "Clinical Alert: Sepsis" never appeared in the demonstrations and
   first appears on row 4. The row halts without clicking, the teacher
   answers once, the branch table is patched and re-checked, and rows 5-30
   (six more sepsis dialogs) finish with no model calls.
5. SIGKILL: a batch subprocess is killed on row 15 with the chart and a
   dialog open, restarted, cleans up the screen, skips rows 1-14 through the
   shared lease and finishes rows 15-30.

By default a deterministic stub stands in for the model, so CI is fast. Set
``OPENADAPT_DEMO_SYNTH_LIVE_LLM=1`` to synthesize with the local ``claude``
command line instead (paid API key variables are removed before it starts).
``OPENADAPT_DEMO_SYNTH_METRICS=<path>`` writes the measured numbers as JSON.

Skips when Playwright, its Chromium build, openadapt-flow or openadapt-kernel
is not installed.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("openadapt_flow.compiler.living_program")
pytest.importorskip("openadapt_kernel.egress_guard")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from openadapt_flow.compiler.living_program import LivingBranchTable  # noqa: E402
from openadapt_kernel.egress_guard import (  # noqa: E402
    EgressBlockedError,
    LocalEgressGuard,
)

from openadapt.demo_synthesis import (  # noqa: E402
    DATE_RE,
    AnchorCatalog,
    AnchorSpec,
    BatchQueueRunner,
    CrystallizationLoop,
    DateParam,
    DemoTrace,
    Escalation,
    FormatPreservingPhiShifter,
    InterruptState,
    LocalClaudeTransport,
    NameParam,
    PlaywrightAnchorKernel,
    RecordingKernel,
    Resolution,
    TraceSynthesizer,
    assemble_output,
    canonical_json,
    compile_record_program,
    parse_record,
    read_worklist,
    record_to_json,
    recover_home_state,
    save_program,
    verify_record_program_ast,
)
from openadapt.transducer_concurrency import SharedWorkLease  # noqa: E402
from openadapt.wrap_sdk import verify_wrap_receipt  # noqa: E402

LIVE_LLM = os.environ.get("OPENADAPT_DEMO_SYNTH_LIVE_LLM") == "1"
PORTAL = "chart-review.example"
TODAY = dt.date(2026, 12, 1)
STATUSES = ("OK", "TOO_MANY", "NO_MATCH", "NO_ENCOUNTER")
INPUT_SCHEMA = {"row_id": "label", "name": "name", "service_dates": "date_list"}
OUTPUT_SCHEMA = {
    "status": "label",
    "mrn": "identifier",
    "notes": [{"date": "date", "title": "label", "text": "free_text"}],
}
SEPSIS_ALERT_ROWS = (4, 7, 11, 15, 19, 23, 27)
CRASH_ROW = 15
F = "%m/%d/%Y"

# ---------------------------------------------------------------------------
# Synthetic world
# ---------------------------------------------------------------------------


@dataclass
class Note:
    nid: str
    date: dt.date
    title: str
    status: str
    body: str
    flaky_copy: bool


@dataclass
class Patient:
    pid: str
    last: str
    first: str
    dob: dt.date
    mrn: str
    admit: dt.date
    disch: dt.date
    notes: list[Note] = field(default_factory=list)
    assign_rel: bool = False
    close_confirm: bool = False
    sepsis_alert: bool = False


@dataclass
class Row:
    row_id: str
    last: str
    first: str
    service_dates: list[dt.date]
    kind: str
    target: str | None = None

    def csv_row(self) -> dict[str, str]:
        return {
            "row_id": self.row_id,
            "name": f"{self.last}, {self.first}",
            "service_dates": ";".join(d.strftime(F) for d in self.service_dates),
        }


_LAST = (
    "OKAFOR BERGSTROM PETROVA MENDOZA HALVORSEN ADEYEMI KOWALSKI DUBOIS "
    "FITZGERALD RAMANATHAN OYELARAN VASQUEZ MORETTI ACHTERBERG SORENSEN "
    "BALOGUN IVANOVA QUINTERO HADDAD NWOSU ESPINOZA YAMAMOTO KRISTIANSEN "
    "MUELLER SANTOS NGUYEN ABARA FERREIRA ZIELINSKI CHEN-WATANABE "
    "AZIKIWE BOROWSKI CASTELLANOS DRAGOMIR EKWUEME FONTAINE"
).split()
_FIRST = (
    "ADA KOFI YUKI INGRID MILA DIEGO SOLVEIG TUNDE PIOTR AMARA LUCIA "
    "HAKON NIKHIL FATIMA OSKAR RENATA SIDDHARTH TEMPERANCE ULLA VIKTOR "
    "WANJIRU XIOMARA YEVGENY ZAINAB ANIKA BRAULIO CHIOMA DMITRI ELIF FARAH"
).split()
_TITLES = ("Progress Note", "Discharge Summary", "Consult Note", "History and Physical")
_COMPLAINTS = (
    "follow-up of hypertension",
    "shortness of breath on exertion",
    "post-operative wound check",
    "management of type 2 diabetes",
    "evaluation of chest pain",
    "community acquired pneumonia",
)


class World:
    """Every patient, the three demonstration rows and the 30-row worklist."""

    def __init__(self, seed: int = 20261206) -> None:
        self.rng = random.Random(seed)
        self.patients: dict[str, Patient] = {}
        self._note_counter = 0
        self._mrns: set[str] = set()
        self._names = [(last, first) for last in _LAST for first in _FIRST]
        self.rng.shuffle(self._names)
        self.demos = self._build_demos()
        self.batch = self._build_batch()

    # -- builders ---------------------------------------------------------
    def _mrn(self) -> str:
        while True:
            mrn = str(self.rng.randint(1000000, 9999999))
            if mrn not in self._mrns:
                self._mrns.add(mrn)
                return mrn

    def _name(self) -> tuple[str, str]:
        return self._names.pop()

    def _encounter(self, start: dt.date | None = None) -> tuple[dt.date, dt.date]:
        if start is None:
            start = dt.date(2025, 6, 1) + dt.timedelta(days=self.rng.randint(0, 480))
        return start, start + dt.timedelta(days=self.rng.randint(1, 9))

    def _note(self, date: dt.date) -> Note:
        self._note_counter += 1
        k = self._note_counter
        title = _TITLES[k % len(_TITLES)]
        complaint = _COMPLAINTS[(k * 7) % len(_COMPLAINTS)]
        body = (
            f"{title} written for {complaint}. Temperature {36 + k % 3}.{k % 10} C, "
            f"heart rate {60 + (k * 13) % 40}. Plan item {k}: continue current care "
            f"and review labs in clinic."
        )
        return Note(
            nid=f"n{k}",
            date=date,
            title=title,
            status="In Error" if k % 5 == 3 else "Signed",
            body=body,
            flaky_copy=k % 4 == 1,
        )

    def _patient(
        self, last: str, first: str, admit: dt.date, disch: dt.date, **flags: Any
    ) -> Patient:
        pid = f"p{len(self.patients) + 1}"
        dob = dt.date(1940, 1, 1) + dt.timedelta(days=self.rng.randint(0, 23000))
        p = Patient(pid, last, first, dob, self._mrn(), admit, disch, **flags)
        self.patients[pid] = p
        return p

    def _add_notes(self, p: Patient, lo: dt.date, hi: dt.date, n_in: int) -> None:
        span = (hi - lo).days + 14
        for i in range(n_in):
            if i == 0 and n_in >= 3:
                offset = 0  # exactly min - 7 days: the filter is inclusive
            else:
                offset = self.rng.randint(0, span)
            p.notes.append(self._note(lo - dt.timedelta(days=7 - offset)))
        for _ in range(self.rng.randint(0, 2)):
            if self.rng.random() < 0.5:
                d = lo - dt.timedelta(days=self.rng.randint(9, 40))
            else:
                d = hi + dt.timedelta(days=self.rng.randint(9, 40))
            p.notes.append(self._note(d))
        p.notes.sort(key=lambda n: (n.date, n.nid))

    def _service_dates(self, admit: dt.date, disch: dt.date) -> list[dt.date]:
        days = (disch - admit).days
        picks = sorted(
            {admit + dt.timedelta(days=self.rng.randint(0, days)) for _ in range(3)}
        )
        return picks[: self.rng.randint(1, len(picks))]

    def _homonyms(
        self, last: str, first: str, target_idx: int, **flags: Any
    ) -> tuple[Patient, list[dt.date]]:
        base = dt.date(2025, 3, 1) + dt.timedelta(days=self.rng.randint(0, 200))
        target = None
        sdates: list[dt.date] = []
        for i in range(3):
            admit, disch = self._encounter(base + dt.timedelta(days=90 * i))
            if i == target_idx:
                target = self._patient(last, first, admit, disch, **flags)
                sdates = self._service_dates(admit, disch)
            else:
                sib = self._patient(last, first, admit, disch)
                self._add_notes(sib, admit, disch, 2)
        assert target is not None
        return target, sdates

    def _build_demos(self) -> list[Row]:
        flags = {"assign_rel": True, "close_confirm": True}
        # Demo 1: three patients share a long hyphenated, two-word name.
        p1, s1 = self._homonyms("GARCIA-LOPEZ", "MARY ANN", 1, **flags)
        self._add_notes(p1, min(s1), max(s1), 3)
        # Demo 2: one match, two notes.
        a, d = self._encounter()
        p2 = self._patient("NAKAMURA", "KENJI", a, d, **flags)
        s2 = self._service_dates(a, d)
        self._add_notes(p2, min(s2), max(s2), 2)
        # Demo 3 (held out): one match, four notes over four pages.
        a, d = self._encounter()
        p3 = self._patient(
            "OKONKWO", "CHIDI", a, d, assign_rel=True, close_confirm=False
        )
        s3 = self._service_dates(a, d)
        self._add_notes(p3, min(s3), max(s3), 4)
        return [
            Row("D1", p1.last, p1.first, s1, "homonym", p1.pid),
            Row("D2", p2.last, p2.first, s2, "single", p2.pid),
            Row("D3", p3.last, p3.first, s3, "single", p3.pid),
        ]

    def _build_batch(self) -> list[Row]:
        kinds = {
            2: "homonym",
            9: "homonym",
            16: "homonym",
            22: "homonym",
            28: "homonym",
        }
        kinds.update(
            {6: "no_match", 20: "no_match", 13: "too_many", 25: "no_encounter"}
        )
        rows: list[Row] = []
        for i in range(1, 31):
            kind = kinds.get(i, "single")
            flags = {
                "assign_rel": self.rng.random() < 0.5,
                "close_confirm": self.rng.random() < 0.6,
                "sepsis_alert": i in SEPSIS_ALERT_ROWS,
            }
            last, first = self._name()
            rid = f"R{i:02d}"
            if kind == "single":
                a, d = self._encounter()
                p = self._patient(last, first, a, d, **flags)
                s = self._service_dates(a, d)
                self._add_notes(p, min(s), max(s), self.rng.randint(0, 4))
                rows.append(Row(rid, last, first, s, kind, p.pid))
            elif kind == "homonym":
                p, s = self._homonyms(last, first, self.rng.randint(0, 2), **flags)
                self._add_notes(p, min(s), max(s), self.rng.randint(1, 4))
                rows.append(Row(rid, last, first, s, kind, p.pid))
            elif kind == "too_many":
                for _ in range(6):
                    a, d = self._encounter()
                    self._patient(last, first, a, d)
                a, d = self._encounter()
                rows.append(Row(rid, last, first, self._service_dates(a, d), kind))
            elif kind == "no_match":
                a, d = self._encounter()
                rows.append(Row(rid, last, first, self._service_dates(a, d), kind))
            else:  # no_encounter
                a, d = self._encounter()
                p = self._patient(last, first, a, d, **flags)
                self._add_notes(p, a, d, 2)
                later = d + dt.timedelta(days=120)
                rows.append(Row(rid, last, first, [later], kind, p.pid))
        return rows

    # -- ground truth -----------------------------------------------------
    def expected(self, row: Row) -> dict[str, Any]:
        status = {
            "single": "OK",
            "homonym": "OK",
            "too_many": "TOO_MANY",
            "no_match": "NO_MATCH",
            "no_encounter": "NO_ENCOUNTER",
        }[row.kind]
        if status != "OK":
            return {"row_id": row.row_id, "status": status, "mrn": "", "notes": []}
        p = self.patients[row.target]
        lo = min(row.service_dates) - dt.timedelta(days=7)
        hi = max(row.service_dates) + dt.timedelta(days=7)
        notes = [
            {"date": n.date.strftime(F), "title": n.title, "text": n.body}
            for n in p.notes
            if lo <= n.date <= hi and n.status != "In Error"
        ]
        return {"row_id": row.row_id, "status": "OK", "mrn": p.mrn, "notes": notes}

    def expected_jsonl(self, rows: list[Row]) -> str:
        return "".join(canonical_json(self.expected(r)) + "\n" for r in rows)

    def in_error_in_window(self, rows: list[Row]) -> int:
        count = 0
        for r in rows:
            if r.target and r.kind in ("single", "homonym"):
                p = self.patients[r.target]
                lo = min(r.service_dates) - dt.timedelta(days=7)
                hi = max(r.service_dates) + dt.timedelta(days=7)
                count += sum(
                    1 for n in p.notes if lo <= n.date <= hi and n.status == "In Error"
                )
        return count


# ---------------------------------------------------------------------------
# The app: server-side session state plus an HTML/JS page
# ---------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Chart Review</title>
<style>
body { font-family: Arial, sans-serif; margin: 16px; }
.overlay { position: fixed; inset: 0; background: rgba(0,0,0,.35); }
.oa-modal { position: fixed; top: 120px; left: 120px; width: 820px; background: #fff;
  border: 2px solid #333; padding: 16px; }
.modal-title { font-weight: bold; font-size: 18px; margin-bottom: 12px; }
.modal-prompt { margin-bottom: 28px; }
.modal-option { margin-right: 60px; padding: 6px 12px; }
.banner { color: #a00; margin: 8px 0; }
table { border-collapse: collapse; margin-top: 8px; }
td, th { border: 1px solid #999; padding: 4px 8px; }
tbody tr { cursor: pointer; }
.filter-dialog { border: 1px solid #555; padding: 8px; margin: 8px 0; }
.note { border: 1px solid #ccc; padding: 8px; margin: 8px 0; }
</style></head>
<body><div id="app">Loading</div>
<script>
let S = null;
const copied = {};
function esc(t) { const d = document.createElement('div'); d.innerText = t; return d.innerHTML; }
async function call(path, body) {
  document.body.setAttribute('aria-busy', 'true');
  try {
    const r = await fetch(path, {method: body ? 'POST' : 'GET',
      headers: {'Content-Type': 'application/json'},
      body: body ? JSON.stringify(body) : undefined});
    if (r.status === 200) { S = await r.json(); }
  } finally { document.body.removeAttribute('aria-busy'); }
}
async function act(body, delayMs) {
  await call('/api/action', body);
  if (delayMs) { setTimeout(render, delayMs); } else { render(); }
}
function val(sel) { const e = document.querySelector(sel); return e ? e.value : ''; }
function copyNote() {
  const n = S.note; if (!n) return;
  if (n.flaky && !copied[n.nid]) { copied[n.nid] = true;
    fetch('/api/log', {method: 'POST', body: JSON.stringify({event: 'copy_noop'})}); return; }
  navigator.clipboard.writeText(n.body);
}
function render() {
  const a = document.getElementById('app');
  let h = '';
  if (S.screen === 'home') {
    h += '<h2>Patient Search</h2>';
    h += 'Last name <input data-anchor="search_last" value="' + esc(S.search.last) + '"> ';
    h += 'First name <input data-anchor="search_first" value="' + esc(S.search.first) + '"> ';
    h += '<button data-anchor="search_button" onclick="act({type:\'search\', last: val(\'[data-anchor=search_last]\'), first: val(\'[data-anchor=search_first]\')})">Search</button>';
    if (S.results === 'too_many') h += '<div class="banner" data-anchor="too_many_banner">Too many patients found. Refine your search.</div>';
    if (S.results === 'none') h += '<div class="banner" data-anchor="no_results_banner">No patients found.</div>';
    if (Array.isArray(S.results)) {
      h += '<table data-anchor="results_table"><thead><tr><th>Name</th><th>DOB</th><th>MRN</th><th>Admit</th><th>Disch</th></tr></thead><tbody>';
      S.results.forEach((r, i) => {
        h += '<tr onclick="act({type:\'open_row\', index:' + i + '})"><td>' + esc(r.name) + '</td><td>' + r.dob + '</td><td>' + r.mrn + '</td><td>' + r.admit + '</td><td>' + r.disch + '</td></tr>';
      });
      h += '</tbody></table>';
    }
  } else if (S.screen === 'chart') {
    h += '<div data-anchor="chart_header"><b>' + esc(S.chart.name) + '</b> | DOB: ' + S.chart.dob + ' | MRN: ' + S.chart.mrn + '</div>';
    h += '<button data-anchor="close_chart" onclick="act({type:\'close_chart\'})">Close Chart</button> ';
    h += '<button data-anchor="notes_tab" onclick="act({type:\'tab\', name:\'notes\'})">Notes</button>';
    if (S.tab === 'notes') {
      h += ' <button data-anchor="advanced_filters" onclick="act({type:\'open_filter\'})">Advanced Filters</button>';
      if (S.filter_open) {
        h += '<div class="filter-dialog" data-anchor="filter_dialog">From <input data-anchor="filter_from"> To <input data-anchor="filter_to"> ';
        h += '<button data-anchor="filter_apply" onclick="act({type:\'filter_apply\', from: val(\'[data-anchor=filter_from]\'), to: val(\'[data-anchor=filter_to]\')})">Apply</button> ';
        h += '<button data-anchor="filter_cancel" onclick="act({type:\'filter_cancel\'})">Cancel</button></div>';
      }
      if (S.filter_error) h += '<div class="banner">' + esc(S.filter_error) + '</div>';
      if (!S.note) {
        h += '<div data-anchor="no_notes">No notes found.</div>';
      } else {
        const n = S.note;
        h += '<div class="note" data-anchor="note_item"><div>Note ' + (n.index + 1) + ' of ' + n.count + '</div>';
        h += '<span data-anchor="note_date">' + n.date + '</span> | <span data-anchor="note_title">' + esc(n.title) + '</span> | <span data-anchor="note_status">' + esc(n.status) + '</span>';
        h += '<div data-anchor="note_body">' + esc(n.body) + '</div></div>';
      }
      h += '<button data-anchor="note_copy" onclick="copyNote()">Copy</button> ';
      h += '<button data-anchor="note_next" ' + (S.next_enabled ? '' : 'disabled') + ' onclick="act({type:\'next\'}, 150)">Next</button>';
    }
  } else if (S.screen === 'order_set') {
    h += '<h2>Sepsis Order Set</h2>';
  }
  if (S.modal) {
    const m = S.modal;
    h += '<div class="overlay"></div><div class="oa-modal" role="dialog">';
    h += '<div class="modal-title">' + esc(m.title) + '</div><div class="modal-prompt">' + esc(m.prompt) + '</div><div>';
    m.options.forEach(o => { h += '<button class="modal-option" onclick="act({type:\'modal_option\', option:' + JSON.stringify(o).replace(/"/g, '&quot;') + '})">' + esc(o) + '</button>'; });
    h += '</div></div>';
  }
  a.innerHTML = h;
}
call('/api/state').then(render);
</script></body></html>
"""

_DATE_INPUT = re.compile(r"^\d{2}/\d{2}/\d{4}$")


class ChartApp:
    """One remote session's state, shared by every browser that connects."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.screen = "home"
            self.search = {"last": "", "first": ""}
            self.results: Any = None
            self.chart: str | None = None
            self.tab = "summary"
            self.filter_open = False
            self.filter: tuple[dt.date, dt.date] | None = None
            self.filter_error = ""
            self.note_idx = 0
            self.modals: list[dict[str, Any]] = []
            self.chart_opens: Counter[str] = Counter()
            self.modal_shown: Counter[str] = Counter()
            self.modal_clicks: list[tuple[str, str, str]] = []
            self.blocked_actions = 0
            self.copy_noops = 0
            self.events: list[tuple[str, str]] = []
            self.sepsis_alert_enabled = True
            self.sticky_assign = 0
            self.kill_target: str | None = None
            self.kill_triggered = threading.Event()
            self.kill_release = threading.Event()

    # -- views --------------------------------------------------------------
    def _notes(self) -> list[Note]:
        p = self.world.patients[self.chart]
        if self.filter is None:
            return list(p.notes)
        lo, hi = self.filter
        return [n for n in p.notes if lo <= n.date <= hi]

    def state(self) -> dict[str, Any]:
        with self.lock:
            out: dict[str, Any] = {
                "screen": self.screen,
                "search": self.search,
                "results": self.results,
                "tab": self.tab,
                "filter_open": self.filter_open,
                "filter_error": self.filter_error,
                "modal": self.modals[0] if self.modals else None,
                "note": None,
                "next_enabled": False,
            }
            if isinstance(self.results, list):
                out["results"] = [self._row_view(pid) for pid in self.results]
            if self.chart:
                p = self.world.patients[self.chart]
                out["chart"] = {
                    "name": f"{p.last}, {p.first}",
                    "dob": p.dob.strftime(F),
                    "mrn": p.mrn,
                }
                if self.tab == "notes" and not self.filter_error:
                    notes = self._notes()
                    if notes:
                        n = notes[self.note_idx]
                        out["note"] = {
                            "nid": n.nid,
                            "index": self.note_idx,
                            "count": len(notes),
                            "date": n.date.strftime(F),
                            "title": n.title,
                            "status": n.status,
                            "body": n.body,
                            "flaky": n.flaky_copy,
                        }
                        out["next_enabled"] = self.note_idx < len(notes) - 1
            return out

    def _row_view(self, pid: str) -> dict[str, str]:
        p = self.world.patients[pid]
        return {
            "name": f"{p.last}, {p.first}",
            "dob": p.dob.strftime(F),
            "mrn": p.mrn,
            "admit": p.admit.strftime(F),
            "disch": p.disch.strftime(F),
        }

    # -- actions --------------------------------------------------------------
    def _push(self, kind: str, p: Patient) -> None:
        name = f"{p.last}, {p.first}"
        modal = {
            "close": {
                "title": "Close Chart",
                "prompt": f"Close the chart for {name}?",
                "options": ["Yes", "No"],
            },
            "assign": {
                "title": "Assign a Relationship",
                "prompt": f"Assign a relationship to {name} before opening the chart.",
                "options": ["QA/Chart Review", "Attending Physician", "Cancel"],
            },
            "sepsis_alert": {
                "title": "Clinical Alert: Sepsis",
                "prompt": "Sepsis screening criteria met. Review the sepsis bundle before continuing.",
                "options": ["Acknowledge", "Open Order Set"],
            },
        }[kind]
        self.modals.append({"kind": kind, **modal})
        self.modal_shown[kind] += 1

    def _close_chart(self) -> None:
        self.screen = "home"
        self.chart = None
        self.results = None
        self.tab = "summary"
        self.filter_open = False
        self.filter = None
        self.filter_error = ""

    def act(self, body: dict[str, Any]) -> int:
        with self.lock:
            kind = body.get("type", "")
            self.events.append((kind, self.chart or ""))
            if self.modals and kind != "modal_option":
                self.blocked_actions += 1
                return 409
            if kind == "search":
                self.search = {
                    "last": body.get("last", ""),
                    "first": body.get("first", ""),
                }
                last = self.search["last"].strip().casefold()
                first = self.search["first"].strip().casefold()
                hits = [
                    p.pid
                    for p in self.world.patients.values()
                    if p.last.casefold() == last and p.first.casefold() == first
                ]
                self.results = "too_many" if len(hits) > 5 else (hits or "none")
            elif kind == "open_row":
                pid = self.results[int(body["index"])]
                p = self.world.patients[pid]
                self.screen, self.chart, self.tab = "chart", pid, "summary"
                self.filter, self.filter_open, self.filter_error, self.note_idx = (
                    None,
                    False,
                    "",
                    0,
                )
                self.chart_opens[pid] += 1
                if p.sepsis_alert and self.sepsis_alert_enabled:
                    self._push("sepsis_alert", p)
                if p.assign_rel:
                    self._push("assign", p)
            elif kind == "tab":
                self.tab = body.get("name", "summary")
                self.note_idx = 0
            elif kind == "open_filter":
                self.filter_open = True
            elif kind == "filter_cancel":
                self.filter_open = False
            elif kind == "filter_apply":
                raw_from, raw_to = body.get("from", ""), body.get("to", "")
                self.filter_open = False
                self.note_idx = 0
                if not (_DATE_INPUT.match(raw_from) and _DATE_INPUT.match(raw_to)):
                    self.filter_error = "Invalid date. Use MM/DD/YYYY."
                else:
                    self.filter_error = ""
                    self.filter = (
                        dt.datetime.strptime(raw_from, F).date(),
                        dt.datetime.strptime(raw_to, F).date(),
                    )
            elif kind == "next":
                if self.note_idx < len(self._notes()) - 1:
                    self.note_idx += 1
            elif kind == "close_chart":
                p = self.world.patients[self.chart]
                if p.close_confirm:
                    self._push("close", p)
                else:
                    self._close_chart()
            elif kind == "modal_option":
                modal = self.modals.pop(0)
                option = body.get("option", "")
                self.modal_clicks.append((modal["kind"], option, self.chart or ""))
                if modal["kind"] == "close" and option == "Yes":
                    self._close_chart()
                elif modal["kind"] == "sepsis_alert" and option == "Open Order Set":
                    self.screen = "order_set"
                elif modal["kind"] == "assign" and self.sticky_assign > 0:
                    self.sticky_assign -= 1
                    self._push("assign", self.world.patients[self.chart])
            return 200

    def gate(self, body: dict[str, Any]) -> bool:
        """True when this request must hang until the test kills the runner."""
        with self.lock:
            if self.kill_triggered.is_set():
                return True
            if (
                self.kill_target is not None
                and self.chart == self.kill_target
                and body.get("type") == "modal_option"
                and self.modals
            ):
                self.kill_triggered.set()
                return True
            return False


def _handler(app: ChartApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self._send(200, json.dumps(app.state()).encode(), "application/json")
            else:
                self._send(404, b"", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/log":
                with app.lock:
                    app.copy_noops += 1
                self._send(200, b"{}", "application/json")
                return
            if app.gate(body):
                app.kill_release.wait(timeout=120)
                self._send(503, b"{}", "application/json")
                return
            code = app.act(body)
            self._send(code, json.dumps(app.state()).encode(), "application/json")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return Handler


def chart_catalog() -> AnchorCatalog:
    def a(anchor: str, kind: str = "control", desc: str = "", **kw: Any) -> AnchorSpec:
        return AnchorSpec(anchor, f'[data-anchor="{anchor}"]', kind, desc, **kw)

    specs = [
        a("search_last", "input", "Patient search last name field"),
        a("search_first", "input", "Patient search first name field"),
        a("search_button", "button", "Runs the patient search"),
        a(
            "too_many_banner",
            "text",
            "Shown instead of results when too many patients match",
        ),
        a("no_results_banner", "text", "Shown when no patient matches"),
        a(
            "results_table",
            "table",
            "Search results, one row per patient encounter",
            columns={
                "Name": "name",
                "DOB": "date",
                "MRN": "identifier",
                "Admit": "date",
                "Disch": "date",
            },
        ),
        a(
            "chart_header",
            "text",
            "Open chart header with name, DOB and MRN",
            value_type="free_text",
        ),
        a("close_chart", "button", "Closes the open chart"),
        a("notes_tab", "button", "Opens the notes tab of the chart"),
        a("advanced_filters", "button", "Opens the note date filter dialog"),
        a("filter_from", "input", "Filter start date, MM/DD/YYYY"),
        a("filter_to", "input", "Filter end date, MM/DD/YYYY"),
        a("filter_apply", "button", "Applies the note date filter"),
        a("filter_cancel", "button", "Closes the filter dialog"),
        a("note_item", "region", "The note shown on the current page"),
        a("note_date", "text", "Date of the current note", value_type="date"),
        a("note_title", "text", "Title of the current note"),
        a("note_status", "text", "Status of the current note"),
        a("note_body", "text", "Body text of the current note", value_type="free_text"),
        a("note_copy", "button", "Copies the current note body to the clipboard"),
        a("note_next", "button", "Shows the next note; disabled on the last one"),
        a("no_notes", "text", "Shown when the filtered note list is empty"),
    ]
    return AnchorCatalog(
        portal_origin=PORTAL,
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".oa-modal",
        modal_text_selector=".modal-title, .modal-prompt",
        modal_option_selector=".modal-option",
        home_anchor="search_last",
        close_anchors=("close_chart",),
    )


# ---------------------------------------------------------------------------
# The teacher (a person in production). The synthesizer never sees this.
# ---------------------------------------------------------------------------

TEACHER_PROGRAM = """
def process_record(record, ctx):
    ctx.fill("search_last", record.name.last)
    ctx.fill("search_first", record.name.first)
    ctx.click("search_button")
    if ctx.is_visible("too_many_banner"):
        return {"status": "TOO_MANY", "mrn": "", "notes": []}
    rows = ctx.read_table("results_table")
    if len(rows) == 0:
        return {"status": "NO_MATCH", "mrn": "", "notes": []}
    first_day = min(record.service_dates)
    last_day = max(record.service_dates)
    chosen = -1
    for i in range(len(rows)):
        admit = ctx.date(rows[i]["Admit"])
        disch = ctx.date(rows[i]["Disch"])
        if chosen < 0 and admit <= first_day and last_day <= disch:
            chosen = i
    if chosen < 0:
        return {"status": "NO_ENCOUNTER", "mrn": "", "notes": []}
    mrn = rows[chosen]["MRN"]
    ctx.click_row("results_table", chosen)
    ctx.click("notes_tab")
    ctx.click("advanced_filters")
    ctx.fill("filter_from", first_day.shift_days(-7).strftime("%m/%d/%Y"))
    ctx.fill("filter_to", last_day.shift_days(7).strftime("%m/%d/%Y"))
    ctx.click("filter_apply")
    notes = ctx.collect_paginated(
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        empty_anchor="no_notes",
        fields={"date": "note_date", "title": "note_title", "status": "note_status"},
        identity={"last": record.name.last, "first": record.name.first, "mrn": mrn},
    )
    ctx.click("close_chart")
    return {"status": "OK", "mrn": mrn, "notes": notes}
"""

NARRATION = (
    "For each worklist row, type the last name and first name into patient "
    "search and click Search. If the too many patients banner shows, the row "
    "is TOO_MANY. If the results table has no rows, the row is NO_MATCH. "
    "Otherwise pick the result row whose Admit date is on or before the "
    "earliest service date and whose Disch date is on or after the latest "
    "service date; if no row fits, the row is NO_ENCOUNTER. For TOO_MANY, "
    "NO_MATCH and NO_ENCOUNTER return an empty mrn and an empty notes list. "
    "Otherwise remember that row's MRN, open the row, click Notes, open "
    "Advanced Filters, set From to the earliest service date minus 7 days "
    "and To to the latest service date plus 7 days in MM/DD/YYYY, and click "
    "Apply. Copy every note page by page, checking that the chart header "
    "shows the same last name, first name and MRN; notes marked In Error are "
    "skipped. Close the chart and return status OK with the MRN and notes."
)


def teacher_resolve(card: dict[str, Any]) -> Resolution:
    """The teacher reads the zero-PHI card and picks what a person would."""
    slot = card["unresolved_slots"][0]
    reason = slot["reason"].casefold()
    options = slot["allowed_enum_options"]
    if "sepsis" in reason:
        pick = "Acknowledge"
    elif "relationship" in reason:
        pick = "QA/Chart Review"
    elif "close the chart" in reason:
        pick = "Yes"
    else:
        raise AssertionError("teacher does not know this dialog")
    assert pick in options
    return Resolution(chosen_option=pick, operator_id="teacher")


def phi_values(record: Any) -> list[str]:
    n = record.name
    return [f"{n.last}, {n.first}", f"{n.first} {n.last}", n.last, n.first]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass
class Env:
    world: World
    app: ChartApp
    url: str
    catalog: AnchorCatalog
    browser: Any
    tmp: Path
    metrics: dict[str, Any]

    def new_kernel(self, state: InterruptState) -> PlaywrightAnchorKernel:
        context = self.browser.new_context(
            permissions=["clipboard-read", "clipboard-write"]
        )
        page = context.new_page()
        kernel = PlaywrightAnchorKernel(
            page, self.catalog, state, today=DateParam(TODAY)
        )
        kernel.goto(self.url)
        return kernel


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Any:
    world = World()
    app = ChartApp(world)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    metrics: dict[str, Any] = {"live_llm": LIVE_LLM}
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:  # noqa: BLE001 - missing browser build
                pytest.skip(f"Chromium is not installed for Playwright: {exc}")
            yield Env(
                world,
                app,
                f"http://127.0.0.1:{server.server_port}/",
                chart_catalog(),
                browser,
                tmp_path_factory.mktemp("demo_synthesis"),
                metrics,
            )
            browser.close()
    finally:
        app.kill_release.set()
        server.shutdown()
        out = os.environ.get("OPENADAPT_DEMO_SYNTH_METRICS")
        if out:
            Path(out).write_text(
                json.dumps(metrics, indent=2, sort_keys=True, default=str)
            )


def run_with_teacher(
    kernel: Any, run: Any, crystallizer: CrystallizationLoop, record: Any, url: str
) -> Any:
    """Run one record; on an unseen dialog the teacher answers and it reruns."""
    for _ in range(6):
        try:
            return run()
        except Escalation as esc:
            if esc.code != "UNSEEN_MODAL":
                raise
            esc.snapshot.screenshot_png = kernel.screenshot()
            crystallizer.crystallize(esc.snapshot, known_phi_values=phi_values(record))
    raise AssertionError("demonstration did not finish")


@dataclass
class Demos:
    traces: list[DemoTrace]
    table: LivingBranchTable
    history: list[Any]
    teacher_answers: int


@pytest.fixture(scope="module")
def demos(env: Env) -> Demos:
    env.app.reset()
    env.app.sepsis_alert_enabled = (
        False  # the sepsis dialog is withheld from demonstrations
    )
    state = InterruptState(table=LivingBranchTable(), portal_origin=PORTAL)
    answers = {"n": 0}

    def resolver(card: dict[str, Any]) -> Resolution:
        answers["n"] += 1
        return teacher_resolve(card)

    crystallizer = CrystallizationLoop(state, resolver=resolver)
    kernel = env.new_kernel(state)
    teacher = compile_record_program(
        TEACHER_PROGRAM, catalog=env.catalog, input_fields=INPUT_SCHEMA
    )
    traces = []
    for row in env.world.demos:
        record = parse_record(row.csv_row(), INPUT_SCHEMA)
        holder: dict[str, Any] = {}

        def run(record: Any = record, holder: dict[str, Any] = holder) -> Any:
            recover_home_state(kernel, home_url=env.url)
            state.reset_counts()
            rec = RecordingKernel(kernel)
            holder["rec"] = rec
            return teacher(record, rec)

        output = run_with_teacher(kernel, run, crystallizer, record, env.url)
        recover_home_state(kernel, home_url=env.url)
        traces.append(
            DemoTrace(
                record_to_json(record, INPUT_SCHEMA), holder["rec"].events, output
            )
        )
        expected = env.world.expected(row)
        assert {"row_id": row.row_id, **output} == expected
    kernel.page.context.close()
    kinds = {m[0] for m in env.app.modal_clicks}
    assert kinds == {"assign", "close"}, (
        "demonstrations must show both everyday dialogs"
    )
    assert env.app.modal_shown["sepsis_alert"] == 0
    env.metrics["demo_teacher_dialog_answers"] = answers["n"]
    env.metrics["demo_branches"] = len(state.table)
    return Demos(traces, state.table, list(state.history), answers["n"])


class StubTransport:
    """Deterministic stand-in for the model: returns scripted replies in order."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0
        self.sent: list[bytes] = []

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        self.sent.append(prompt.encode("utf-8"))
        return self.replies[min(self.calls - 1, len(self.replies) - 1)]


SHIFT_SECRET = b"demo-synthesis-test-secret-0001"


def make_replay(env: Env, demos: Demos) -> Any:
    def replay(code: str, trace: DemoTrace) -> dict[str, Any]:
        state = InterruptState(table=demos.table, portal_origin=PORTAL)
        kernel = env.new_kernel(state)
        try:
            program = compile_record_program(
                code, catalog=env.catalog, input_fields=INPUT_SCHEMA
            )
            row = {
                "row_id": trace.record["row_id"],
                "name": f"{trace.record['name']['last']}, {trace.record['name']['first']}",
                "service_dates": ";".join(trace.record["service_dates"]),
            }
            recover_home_state(kernel, home_url=env.url)
            out = program(parse_record(row, INPUT_SCHEMA), kernel)
            recover_home_state(kernel, home_url=env.url)
            return out
        finally:
            kernel.page.context.close()

    return replay


@dataclass
class Synth:
    code: str
    transport: Any
    synthesizer: TraceSynthesizer
    result: Any
    ledger: Path
    shifter: FormatPreservingPhiShifter


@pytest.fixture(scope="module")
def synth(env: Env, demos: Demos) -> Synth:
    env.app.reset()
    env.app.sepsis_alert_enabled = False
    if LIVE_LLM:
        transport: Any = LocalClaudeTransport()
        if not transport.available():
            pytest.skip("claude command line not found on PATH")
    else:
        transport = StubTransport([TEACHER_PROGRAM])
    shifter = FormatPreservingPhiShifter(SHIFT_SECRET, today_ref=TODAY)
    ledger = env.tmp / "egress-ledger.jsonl"
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=ledger,
        shifter=shifter,
        catalog=env.catalog,
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        narration=NARRATION,
    )
    started = time.monotonic()
    result = synthesizer.synthesize(
        demos.traces,
        replay=make_replay(env, demos),
        held_out_index=2,
        allowed_literals=STATUSES,
    )
    env.metrics["synthesis"] = {
        "attempts": result.attempts,
        "llm_calls": result.llm_calls,
        "lodo_passed": result.lodo_passed,
        "held_out": "D3",
        "feedback": result.feedback,
        "seconds": round(time.monotonic() - started, 1),
        "transport_responses": getattr(transport, "responses", []),
    }
    (env.tmp / "synthesized_program.py").write_text(result.code)
    env.metrics["synthesized_program"] = result.code
    return Synth(result.code, transport, synthesizer, result, ledger, shifter)


# ---------------------------------------------------------------------------
# Unit-level checks (no browser)
# ---------------------------------------------------------------------------


def test_shifter_moves_dates_by_whole_weeks_and_keeps_name_shapes() -> None:
    shifter = FormatPreservingPhiShifter(SHIFT_SECRET, today_ref=TODAY)
    assert shifter.offset_days < 0 and shifter.offset_days % 7 == 0
    d = DateParam.parse("03/15/2026")
    s = shifter.shift_date(d)
    assert (d.value - s.value).days == -shifter.offset_days
    assert s.value.weekday() == d.value.weekday()
    assert shifter.shifted_today.value == TODAY + dt.timedelta(days=shifter.offset_days)
    # OCR read zeros as the letter O; the date is still found and shifted.
    text = shifter.shift_text("Seen O3/15/2O26 in clinic")
    assert "2O26" not in text and str(s) in text

    name = NameParam("GARCIA-LOPEZ", "MARY ANN")
    fake = shifter.shift_name(name)
    assert re.fullmatch(r"[A-Z]+-[A-Z]+", fake.last)
    assert re.fullmatch(r"[A-Z]+ [A-Z]+", fake.first)
    assert fake.last != name.last and fake.first != name.first
    assert shifter.shift_name(name) == fake  # stable

    # A real first name that is also an everyday word is not replaced when it
    # stands alone, but the full name still is.
    may = NameParam("WARD", "MAY")
    shifter.register_name(may)
    out = shifter.shift_text(
        "Follow up in May. Ward round done. Patient WARD, MAY seen."
    )
    assert "Follow up in May." in out and "Ward round done." in out
    assert "WARD, MAY" not in out
    fake_may = shifter.shift_name(may)
    for token in (fake_may.last, fake_may.first, fake.last, fake.first):
        for part in re.split(r"[- ]", token):
            assert part.casefold() not in {"may", "ward", "long"}

    assert shifter.shift_identifier("1234567") != "1234567"
    assert len(shifter.shift_identifier("1234567")) == 7
    assert shifter.opaque("free text") == shifter.opaque("free text")


def _fw(
    code: str, catalog: AnchorCatalog, tainted: tuple[str, ...] = ()
) -> tuple[str, ...]:
    return verify_record_program_ast(
        code, catalog=catalog, input_fields=INPUT_SCHEMA, tainted_literals=tainted
    ).violations


def test_ast_firewall_rejects_known_bad_programs() -> None:
    cat = chart_catalog()
    assert _fw(TEACHER_PROGRAM, cat) == ()
    head = "def process_record(record, ctx):\n"
    cases = {
        "format": head + "    x = '{}'.format(record.row_id)\n    return {}\n",
        "fstring": head + "    x = f'{record.row_id}'\n    return {}\n",
        "dunder": head + "    x = record.__class__\n    return {}\n",
        "underscore_name": head + "    _x = 1\n    return {}\n",
        "while_true": head + "    while True:\n        ctx.click('search_button')\n",
        "import": "import os\n" + head + "    return {}\n",
        "unknown_anchor": head + "    ctx.click('delete_patient')\n    return {}\n",
        "dynamic_anchor": head
        + "    a = 'search_button'\n    ctx.click(a)\n    return {}\n",
        "demo_literal": head
        + "    ctx.fill('search_last', 'NAKAMURA')\n    return {}\n",
        "date_literal": head
        + "    ctx.fill('filter_from', '01/02/2026')\n    return {}\n",
        "eval": head + "    eval('1')\n    return {}\n",
        "getattr": head + "    getattr(ctx, 'page')\n    return {}\n",
        "ctx_private": head + "    ctx.page.goto('x')\n    return {}\n",
        "try": head
        + "    try:\n        pass\n    except Exception:\n        pass\n    return {}\n",
        "huge_guard": head
        + "    for i in loop_guard(max_iters=100000):\n        pass\n    return {}\n",
    }
    expect = {
        "format": "forbidden_call:format",
        "fstring": "forbidden_syntax:JoinedStr",
        "dunder": "underscore_attribute",
        "underscore_name": "underscore_identifier",
        "while_true": "unbounded_while:use_for_i_in_loop_guard(max_iters=N)",
        "import": "forbidden_syntax:Import",
        "unknown_anchor": "unknown_anchor_id:click",
        "dynamic_anchor": "dynamic_anchor_id:click",
        "demo_literal": "tainted_demo_literal",
        "date_literal": "hardcoded_date_literal",
        "eval": "forbidden_call:eval",
        "getattr": "forbidden_call:getattr",
        "ctx_private": "unknown_ctx_attribute:page",
        "try": "forbidden_syntax:Try",
        "huge_guard": "loop_guard_needs_constant_max_iters",
    }
    for name, code in cases.items():
        violations = _fw(code, cat, tainted=("NAKAMURA",))
        assert expect[name] in violations, (name, violations)
    bounded = (
        head
        + "    for i in loop_guard(max_iters=5):\n        ctx.click('note_next')\n    return {}\n"
    )
    assert _fw(bounded, cat) == ()
    with pytest.raises(Escalation, match="PROGRAM_REJECTED"):
        compile_record_program(cases["format"], catalog=cat, input_fields=INPUT_SCHEMA)


def test_egress_guard_blocks_a_real_name_in_a_payload(tmp_path: Path) -> None:
    guard = LocalEgressGuard(tmp_path / "ledger.jsonl")
    with pytest.raises(EgressBlockedError):
        guard.call_guarded(lambda p: p, {"value": "NAKAMURA KENJI 03/04/2026"})
    assert guard.read_ledger()[0]["allowed"] is False


_NAME_ONLY_PROGRAM = """
def process_record(record, ctx):
    key = record.name.last.lower() + "-" + record.name.first.lower()
    ctx.fill("search", key)
    ctx.click("go")
    items = ctx.collect_paginated(
        item_anchor="item",
        next_anchor="next",
        copy_anchor="copy",
        body_anchor="body",
        identity_anchor="header",
        fields={"status": "status"},
        identity={"last": record.name.last, "first": record.name.first},
        skip_statuses=["Draft"],
    )
    return {"status": "OK", "items": items}
"""


def test_name_known_only_from_the_worklist_is_replaced_before_egress(
    tmp_path: Path,
) -> None:
    """A name no screen table ever shows is still replaced on the wire.

    Traces hold worklist names as ``{"last", "first"}`` mappings. Typed into a
    search box (here as ``last-first``) and passed as identity, they must
    leave shifted, and a ``skip_statuses`` argument must pass the guard.
    """
    ids = ("search", "go", "item", "next", "copy", "body", "header", "status")
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={i: AnchorSpec(i, f"#{i}") for i in ids},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="search",
    )
    schema = {"row_id": "label", "name": "name"}
    out_schema = {"status": "label", "items": [{"text": "free_text"}]}
    people = [("Tanaka", "Tomas"), ("Zielinski", "Zara"), ("Haddad", "Viktor")]
    traces = []
    for i, (last, first) in enumerate(people, start=1):
        record = parse_record({"row_id": f"D{i}", "name": f"{last}, {first}"}, schema)
        body = f"Visit for {first} {last}."
        args = {
            "item_anchor": "item",
            "next_anchor": "next",
            "copy_anchor": "copy",
            "body_anchor": "body",
            "identity_anchor": "header",
            "fields": {"status": "status"},
            "identity": {"last": last, "first": first},
            "skip_statuses": ["Draft"],
        }
        events = [
            {"op": "fill", "anchor": "search", "value": f"{last}-{first}".lower()},
            {"op": "click", "anchor": "go"},
            {"op": "collect_paginated", "args": args, "result": [{"text": body}]},
        ]
        output = {"status": "OK", "items": [{"text": body}]}
        traces.append(DemoTrace(record_to_json(record, schema), events, output))
    transport = StubTransport([_NAME_ONLY_PROGRAM])
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SHIFT_SECRET, today_ref=TODAY),
        catalog=catalog,
        input_schema=schema,
        output_schema=out_schema,
        narration="Search for the person, copy every item, skip Draft items.",
    )
    result = synthesizer.synthesize(
        traces,
        replay=lambda code, trace: trace.output,
        held_out_index=2,
        allowed_literals=("OK",),
    )
    assert result.firewall.ok and result.lodo_passed
    wire = transport.sent[0].decode("utf-8")
    for last, first in people:
        assert last.casefold() not in wire.casefold()
        assert first.casefold() not in wire.casefold()
    sent = json.loads(wire)["demonstrations"]
    names = [d["record"]["name"] for d in sent]
    assert all(n["last"].isalpha() and n["first"].isalpha() for n in names)
    fills = [e["value"] for d in sent for e in d["events"] if e["op"] == "fill"]
    assert fills == [f"{n['last']}-{n['first']}".lower() for n in names]


# ---------------------------------------------------------------------------
# Gates 1-3: egress, firewall, leave-one-out
# ---------------------------------------------------------------------------


def _demo_phi(env: Env, demos: Demos) -> dict[str, set[str]]:
    names: set[str] = set()
    dates: set[str] = set()
    texts: set[str] = set()
    mrns: set[str] = set()
    for row in env.world.demos:
        for p in env.world.patients.values():
            if p.last == row.last and p.first == row.first:
                names |= {
                    f"{p.last}, {p.first}",
                    f"{p.first} {p.last}",
                    p.last,
                    p.first,
                }
                names |= set(re.split(r"[- ]", p.last)) | set(p.first.split())
                mrns.add(p.mrn)
                dates |= {p.dob.strftime(F), p.admit.strftime(F), p.disch.strftime(F)}
                for n in p.notes:
                    dates.add(n.date.strftime(F))
                    texts.add(n.body)
                    texts |= {
                        s.strip() for s in n.body.split(".") if len(s.strip()) > 12
                    }
        dates |= {d.strftime(F) for d in row.service_dates}
    dates.add(TODAY.strftime(F))
    return {"names": names, "dates": dates, "texts": texts, "mrns": mrns}


def test_gate1_zero_phi_egress(env: Env, demos: Demos, synth: Synth) -> None:
    phi = _demo_phi(env, demos)
    wire = [b.decode("utf-8") for b in synth.transport.sent]
    ledger = LocalEgressGuard(synth.ledger).read_ledger()
    assert ledger and all(e["allowed"] for e in ledger)
    assert LocalEgressGuard(synth.ledger).verify_ledger_integrity()
    # The ledger holds exactly what went over the wire.
    assert [e["payload_verbatim"] for e in ledger] == wire

    # Dates the teacher derived (service date minus 7 days, and so on) are
    # real too: take every date string in the real traces.
    for trace in demos.traces:
        phi["dates"] |= {
            m.group(0) for m in DATE_RE.finditer(json.dumps(trace.to_json()))
        }
    leaks = {"names": 0, "dates": 0, "texts": 0, "mrns": 0}
    leaked_bytes = 0
    shifted_dates = {
        str(synth.shifter.shift_date(DateParam.parse(d))) for d in phi["dates"]
    }
    for text in wire:
        for name in phi["names"]:
            if len(name) >= 3 and re.search(
                rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", text, re.I
            ):
                leaks["names"] += 1
                leaked_bytes += len(name)
        for t in phi["texts"]:
            if t in text:
                leaks["texts"] += 1
                leaked_bytes += len(t)
        for mrn in phi["mrns"]:
            if mrn in text:
                leaks["mrns"] += 1
                leaked_bytes += len(mrn)
        # Every date on the wire must be the shifted image of a real date.
        for m in DATE_RE.finditer(text):
            if m.group(0) not in shifted_dates:
                leaks["dates"] += 1
                leaked_bytes += len(m.group(0))
        for d in phi["dates"]:
            if d in text and d not in shifted_dates:
                leaks["dates"] += 1
                leaked_bytes += len(d)
    # The held-out demonstration's record never left the machine at all.
    d3 = env.world.demos[2]
    assert all(d3.last not in t for t in wire)
    env.metrics["gate1"] = {
        "payloads": len(wire),
        "bytes_sent": sum(len(b) for b in synth.transport.sent),
        "leaks": leaks,
        "phi_bytes_leaked": leaked_bytes,
        "dates_on_wire": sum(len(DATE_RE.findall(t)) for t in wire),
    }
    assert leaks == {"names": 0, "dates": 0, "texts": 0, "mrns": 0}
    assert leaked_bytes == 0


def test_gate2_program_passes_firewall(env: Env, demos: Demos, synth: Synth) -> None:
    assert synth.result.firewall.ok, synth.result.firewall.violations
    used: set[str] = set()
    for t in demos.traces:
        used |= t.anchors_used()
    # Checked again here against only the anchors the demonstrations used.
    result = verify_record_program_ast(
        synth.code, catalog=env.catalog.restricted_to(used), input_fields=INPUT_SCHEMA
    )
    assert result.ok
    env.metrics["gate2"] = {"violations": list(result.violations)}


def test_gate3_leave_one_out(env: Env, synth: Synth) -> None:
    assert synth.result.lodo_passed, synth.result.feedback
    assert synth.result.held_out_index == 2
    env.metrics["gate3"] = {"lodo_passed": True, "attempts": synth.result.attempts}


def test_synthesizer_retries_after_firewall_feedback(
    env: Env, demos: Demos, tmp_path: Path
) -> None:
    bad = "```python\ndef process_record(record, ctx):\n    x = '{}'.format(1)\n    return {}\n```"
    transport = StubTransport([bad, f"```python\n{TEACHER_PROGRAM}```"])
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SHIFT_SECRET, today_ref=TODAY),
        catalog=env.catalog,
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        narration=NARRATION,
    )
    env.app.reset()
    env.app.sepsis_alert_enabled = False
    result = synthesizer.synthesize(
        demos.traces,
        replay=make_replay(env, demos),
        held_out_index=2,
        allowed_literals=STATUSES,
    )
    assert result.lodo_passed and result.attempts == 2 and transport.calls == 2
    second = json.loads(transport.sent[1])
    assert second["checker_feedback"] == ["firewall:forbidden_call"]


def test_interrupt_loop_cap_escalates(env: Env, demos: Demos) -> None:
    env.app.reset()
    env.app.sepsis_alert_enabled = False
    env.app.sticky_assign = 5
    state = InterruptState(table=demos.table, portal_origin=PORTAL)
    kernel = env.new_kernel(state)
    try:
        program = compile_record_program(
            TEACHER_PROGRAM, catalog=env.catalog, input_fields=INPUT_SCHEMA
        )
        row = env.world.demos[1]
        with pytest.raises(Escalation) as info:
            program(parse_record(row.csv_row(), INPUT_SCHEMA), kernel)
        assert info.value.code == "INTERRUPT_LOOP"
        assert sum(1 for m in env.app.modal_clicks if m[0] == "assign") == 2
    finally:
        kernel.page.context.close()
        env.app.reset()


_PAGED_NOTES = ("First visit note.", "Second visit note.")


class _PagedSiteHandler(BaseHTTPRequestHandler):
    """A server-rendered list: every click on a link loads a new page."""

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        if self.path == "/":
            html = '<a id="open" href="/notes?page=1">Open notes</a>'
        else:
            time.sleep(0.3)  # a slow server: the click returns before the new page
            n = int(self.path.rsplit("=", 1)[1])
            if n < len(_PAGED_NOTES):
                nxt = f'<a id="next" href="/notes?page={n + 1}">Next</a>'
            else:
                nxt = '<button id="next" disabled>Next</button>'
            # The copy button shows only while the pointer is over the note.
            html = (
                "<style>#copy{visibility:hidden}.wrap:hover #copy{visibility:visible}"
                '</style><h1 id="header">Rivera, Ana</h1><div id="item">'
                f'<span id="status">Final</span><div class="wrap"><pre id="body">'
                f'{_PAGED_NOTES[n - 1]}</pre><button id="copy" onclick="'
                "navigator.clipboard.writeText(document.getElementById('body')"
                f'.innerText)">Copy</button></div></div>{nxt}'
            )
        data = f"<!doctype html><html><body>{html}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_kernel_reads_a_server_rendered_list_with_hover_only_copy(env: Env) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PagedSiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ids = ("open", "item", "next", "copy", "body", "header", "status")
    catalog = AnchorCatalog(
        portal_origin="paged.example",
        anchors={i: AnchorSpec(i, f"#{i}") for i in ids},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="open",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        state = InterruptState(table=LivingBranchTable(), portal_origin="paged.example")
        kernel = PlaywrightAnchorKernel(
            context.new_page(), catalog, state, today=DateParam(TODAY)
        )
        kernel.goto(f"http://127.0.0.1:{server.server_port}/")
        kernel.click("open")  # a link: the click starts a full page load
        notes = kernel.collect_paginated(
            item_anchor="item",
            next_anchor="next",
            copy_anchor="copy",
            body_anchor="body",
            identity_anchor="header",
            fields={"status": "status"},
            identity={"last": "Rivera", "first": "Ana"},
        )
        assert notes == [{"text": t} for t in _PAGED_NOTES]
    finally:
        context.close()
        server.shutdown()


#: Two notes of one record. ``show(n)`` puts note ``n`` on screen at once.
#: Note 1 is the only one (Next disabled) unless ``copyFirst`` is set: then
#: Copy copies note 1's body and shows note 2, whose Next is disabled.
_SNAPSHOT_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item"><span id="title"></span><div class="wrap">'
    '<pre id="body"></pre><button id="copy">Copy</button></div></div>'
    '<button id="next">Next</button><script>'
    "const notes = {1: ['Title A', 'Body A'], 2: ['Title B', 'Body B']};"
    "window.show = n => {"
    " document.getElementById('title').innerText = notes[n][0];"
    " document.getElementById('body').innerText = notes[n][1];"
    " document.getElementById('next').disabled = n === 2 || !window.copyFirst; };"
    "document.getElementById('copy').onclick = () => {"
    " navigator.clipboard.writeText(document.getElementById('body').innerText);"
    " if (window.copyFirst) show(2); };"
    "show(1);</script></body></html>"
)


def _snapshot_kernel(env: Env, context: Any) -> PlaywrightAnchorKernel:
    ids = ("item", "next", "copy", "body", "header", "title")
    catalog = AnchorCatalog(
        portal_origin="review.example",
        anchors={i: AnchorSpec(i, f"#{i}") for i in ids},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="header",
    )
    context.route(
        "https://review.example/",
        lambda route: route.fulfill(content_type="text/html", body=_SNAPSHOT_SITE),
    )
    state = InterruptState(table=LivingBranchTable(), portal_origin="review.example")
    kernel = PlaywrightAnchorKernel(
        context.new_page(), catalog, state, today=DateParam(TODAY)
    )
    kernel.goto("https://review.example/")
    return kernel


def _collect_notes(kernel: PlaywrightAnchorKernel) -> list[dict[str, str]]:
    return kernel.collect_paginated(
        item_anchor="item",
        next_anchor="next",
        copy_anchor="copy",
        body_anchor="body",
        identity_anchor="header",
        fields={"title": "title"},
        identity={"last": "Rivera", "first": "Ana"},
    )


def test_a_paged_item_never_mixes_one_notes_title_with_anothers_body(
    env: Env,
) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _snapshot_kernel(env, context)
        # Note 2 takes the screen as the title is looked up, and note 1 is
        # back as the body is looked up: both header and digest checks, before
        # and after, see note 1.
        look_up = kernel._handle

        def switching(anchor_id: str, *, wait: bool = True) -> Any:
            if anchor_id == "title":
                kernel.page.evaluate("show(2)")
            elif anchor_id == "body":
                kernel.page.evaluate("show(1)")
            return look_up(anchor_id, wait=wait)

        kernel._handle = switching  # type: ignore[method-assign]
        notes = _collect_notes(kernel)
        assert notes == [{"title": "Title A", "text": "Body A"}]
    finally:
        context.close()


def test_a_copy_that_brings_up_the_next_note_never_ends_the_list(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _snapshot_kernel(env, context)
        kernel.page.evaluate("window.copyFirst = true")
        # Note 1's body reaches the clipboard, then note 2 shows with Next
        # disabled: ending the list there would never read note 2.
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#title") == "Title B"
    finally:
        context.close()


def _site_kernel(
    context: Any, site: str, ids: tuple[str, ...], selectors: dict[str, str]
) -> PlaywrightAnchorKernel:
    """A kernel on ``site`` served at review.example; ``selectors`` override."""
    catalog = AnchorCatalog(
        portal_origin="review.example",
        anchors={i: AnchorSpec(i, selectors.get(i, f"#{i}")) for i in ids},
        modal_selector=".modal",
        modal_text_selector=".modal-title",
        modal_option_selector=".option",
        home_anchor="header",
    )
    context.route(
        "https://review.example/",
        lambda route: route.fulfill(content_type="text/html", body=site),
    )
    state = InterruptState(table=LivingBranchTable(), portal_origin="review.example")
    kernel = PlaywrightAnchorKernel(
        context.new_page(), catalog, state, today=DateParam(TODAY)
    )
    kernel.goto("https://review.example/")
    return kernel


#: Two notes, each its own cached pane: ``show(n)`` hides the other pane,
#: which stays attached. Next is disabled: one note on this record.
_CACHED_PANES_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item">'
    '<div class="note" data-n="1"><span class="title">Title A</span>'
    '<pre class="body">Body A</pre></div>'
    '<div class="note" data-n="2" hidden><span class="title">Title B</span>'
    '<pre class="body">Body B</pre></div>'
    '<button id="copy">Copy</button></div>'
    '<button id="next" disabled>Next</button><script>'
    "window.show = n => document.querySelectorAll('.note').forEach("
    " el => { el.hidden = el.dataset.n !== String(n); });"
    "document.getElementById('copy').onclick = () => navigator.clipboard"
    ".writeText(document.querySelector('.note:not([hidden]) .body').innerText);"
    "</script></body></html>"
)


def test_a_snapshot_reads_only_what_is_shown_at_one_moment(env: Env) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _CACHED_PANES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {
                "title": ".note:not([hidden]) .title",
                "body": ".note:not([hidden]) .body",
            },
        )
        # Note 2 takes the screen as the title is looked up and note 1 is
        # back as the body is: an element found then, kept attached but
        # hidden later, must never be read beside the other note's.
        page = kernel.page
        look_up, query_all = kernel._handle, page.query_selector_all

        def switch(anchor_id_or_selector: str) -> None:
            if "title" in anchor_id_or_selector:
                page.evaluate("show(2)")
            elif "body" in anchor_id_or_selector:
                page.evaluate("show(1)")

        def switching(anchor_id: str, *, wait: bool = True) -> Any:
            switch(anchor_id)
            return look_up(anchor_id, wait=wait)

        def switching_all(selector: str) -> Any:
            switch(selector)
            return query_all(selector)

        kernel._handle = switching  # type: ignore[method-assign]
        page.query_selector_all = switching_all  # type: ignore[method-assign]
        pager = _PlaywrightPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            copy_anchor="copy",
            body_anchor="body",
            identity_anchor="header",
            empty_anchor=None,
            fields={"title": "title"},
        )
        _identity, fields, body, *_digest = pager.read_page_snapshot()
        assert (fields["title"], body) in {("Title A", "Body A"), ("Title B", "Body B")}
        notes = _collect_notes(kernel)
        assert notes in (
            [{"title": "Title A", "text": "Body A"}],
            [{"title": "Title B", "text": "Body B"}],
        )
        # With note 2 shown, note 1's hidden pane is never what is read.
        kernel._handle = look_up  # type: ignore[method-assign]
        page.query_selector_all = query_all  # type: ignore[method-assign]
        page.evaluate("show(2)")
        _identity, fields, body, *_digest = pager.read_page_snapshot()
        assert (fields["title"], body) == ("Title B", "Body B")
    finally:
        context.close()


def test_a_snapshot_skips_a_cached_element_kept_attached_but_hidden(
    env: Env,
) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        # Each selector matches both panes: note 1's comes first in the page
        # and stays attached, hidden, once note 2 shows.
        kernel = _site_kernel(
            context,
            _CACHED_PANES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {"title": ".title", "body": ".body"},
        )
        pager = _PlaywrightPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            copy_anchor="copy",
            body_anchor="body",
            identity_anchor="header",
            empty_anchor=None,
            fields={"title": "title"},
        )
        _identity, fields, body, *_digest = pager.read_page_snapshot()
        assert (fields["title"], body) == ("Title A", "Body A")
        kernel.page.evaluate("show(2)")
        _identity, fields, body, *_digest = pager.read_page_snapshot()
        assert (fields["title"], body) == ("Title B", "Body B")
    finally:
        context.close()


#: Two notes alike in title and body; only the item's position label tells
#: them apart. Copy (shown on hover only) copies note 1 and shows note 2,
#: whose Next is disabled.
_TWIN_NOTES_SITE = (
    "<!doctype html><html><head><style>#copy{visibility:hidden}"
    ".wrap:hover #copy{visibility:visible}</style></head><body>"
    '<h1 id="header">Rivera, Ana</h1><div id="item"><span id="pos"></span>'
    '<span id="title">Follow-up</span><div class="wrap"><pre id="body">'
    'Stable.</pre><button id="copy">Copy</button></div></div>'
    '<button id="next">Next</button><script>'
    "window.show = n => {"
    " document.getElementById('pos').innerText = `Item ${n} of 2`;"
    " document.getElementById('next').disabled = n === 2; };"
    "document.getElementById('copy').onclick = () => {"
    " navigator.clipboard.writeText(document.getElementById('body').innerText);"
    " show(2); };"
    "show(1);</script></body></html>"
)


def test_a_copy_that_brings_up_a_twin_note_never_ends_the_list(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _TWIN_NOTES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {},
        )
        # Same title and body: only "Item 1 of 2" -> "Item 2 of 2" shows the
        # copy brought up another note. Ending there returns one note of two.
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#pos") == "Item 2 of 2"
    finally:
        context.close()


#: Three notes; Next shows the next one, and is disabled on note 3.
_THREE_NOTES_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item"><span id="title"></span><div class="wrap">'
    '<pre id="body"></pre><button id="copy">Copy</button></div></div>'
    '<button id="next">Next</button><script>'
    "let at = 1;"
    "window.show = n => { at = n;"
    " document.getElementById('title').innerText = `Title ${n}`;"
    " document.getElementById('body').innerText = `Body ${n}`;"
    " document.getElementById('next').disabled = n === 3; };"
    "document.getElementById('copy').onclick = () => navigator.clipboard"
    ".writeText(document.getElementById('body').innerText);"
    "document.getElementById('next').onclick = () => show(at + 1);"
    "show(1);</script></body></html>"
)


def test_next_is_never_clicked_for_an_item_other_than_the_one_read(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _THREE_NOTES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {},
        )
        # Note 2 takes the screen as Next is first looked at; its Next is
        # enabled too. Clicking it would skip note 2 and return notes 1, 3.
        look_up = _PlaywrightPager._visible
        switched: list[str] = []

        def switching(pager: Any, anchor_id: str) -> list[tuple[str, bool]]:
            if anchor_id == "next" and not switched:
                switched.append(anchor_id)
                kernel.page.evaluate("show(2)")
            return look_up(pager, anchor_id)

        monkeypatch.setattr(_PlaywrightPager, "_visible", switching)
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert switched
        assert kernel.page.inner_text("#title") == "Title 2"
    finally:
        context.close()


# --- what is read is what is shown, found in one look ------------------------------


def _list_detail_site(list_headers: str, detail_headers: str) -> str:
    """One note in a master-detail list; Back hides the detail again."""
    return (
        f"<!doctype html><html><body>{list_headers}"
        '<div id="list"><a class="item" href="#" onclick="'
        "document.getElementById('detail').hidden = false; return false"
        '">Note 1</a></div><div id="detail" hidden>'
        f'{detail_headers}<span id="title">Detail of Unit B34</span>'
        '<button id="back" onclick="'
        "document.getElementById('detail').hidden = true\">Back</button></div>"
        '<button id="next" disabled>Next</button></body></html>'
    )


_HIDDEN_THEN_SHOWN = (
    '<h1 class="{0}" hidden>Rivera, Ana Unit A12</h1>'
    '<h1 class="{0}">Rivera, Ana Unit B34</h1>'
)


@pytest.mark.parametrize("where", ["list", "detail"])
def test_an_identity_header_kept_attached_but_hidden_is_never_read(
    env: Env, where: str
) -> None:
    # A12's header, hidden, comes before B34's, shown: reading the hidden
    # one files B34's detail under A12.
    shown_a12 = '<h1 class="{0}">Rivera, Ana Unit A12</h1>'
    list_headers = (_HIDDEN_THEN_SHOWN if where == "list" else shown_a12).format("hdr")
    detail_headers = (_HIDDEN_THEN_SHOWN if where == "detail" else shown_a12).format(
        "dhdr"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _list_detail_site(list_headers, detail_headers),
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        with pytest.raises(Escalation) as exc:
            kernel.collect_list_and_detail(
                item_anchor="item",
                next_anchor="next",
                next_disabled_anchor="next_off",
                identity_anchor="header",
                detail_identity_anchor="dheader",
                detail_ready_anchor="title",
                back_anchor="back",
                fields={"title": "title"},
                identity={"last": "Rivera", "unit": "A12"},
            )
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


#: Two notes, both panes shown; ``show(n)`` moves ``active`` to note ``n``.
_ACTIVE_PANES_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item">'
    '<div class="note active" data-n="1"><span class="title">Title A</span>'
    '<pre class="body">Body A</pre></div>'
    '<div class="note" data-n="2"><span class="title">Title B</span>'
    '<pre class="body">Body B</pre></div>'
    '<button id="copy">Copy</button></div>'
    '<button id="next" disabled>Next</button><script>'
    "window.show = n => document.querySelectorAll('.note').forEach("
    " el => el.classList.toggle('active', el.dataset.n === String(n)));"
    "document.getElementById('copy').onclick = () => navigator.clipboard"
    ".writeText(document.querySelector('.note.active .body').innerText);"
    "</script></body></html>"
)


def test_a_css_prefixed_selector_is_matched_in_the_one_look(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _ACTIVE_PANES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {
                "title": "css=.note.active .title",
                "body": "css=.note.active .body",
            },
        )
        # Note 2 becomes the active pane as the title is looked up, note 1
        # as the body is: both stay shown, so only matching each selector in
        # the same look keeps Title B from Body A.
        page = kernel.page
        query_all = page.query_selector_all

        def switching_all(selector: str) -> Any:
            if "title" in selector:
                page.evaluate("show(2)")
            elif "body" in selector:
                page.evaluate("show(1)")
            return query_all(selector)

        page.query_selector_all = switching_all  # type: ignore[method-assign]
        notes = _collect_notes(kernel)
        assert notes in (
            [{"title": "Title A", "text": "Body A"}],
            [{"title": "Title B", "text": "Body B"}],
        )
    finally:
        context.close()


#: The note's title lives in the item's open shadow root; the body is slotted.
_SHADOW_TITLE_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item"><div class="wrap"><pre id="body">Body A</pre>'
    '<button id="copy">Copy</button></div></div>'
    '<button id="next" disabled>Next</button><script>'
    "document.getElementById('item').attachShadow({mode: 'open'}).innerHTML ="
    " '<span id=\"title\">Title A</span><slot></slot>';"
    "document.getElementById('copy').onclick = () => navigator.clipboard"
    ".writeText(document.getElementById('body').innerText);"
    "</script></body></html>"
)


def test_a_selector_reaches_across_an_open_shadow_boundary(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _SHADOW_TITLE_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {"title": "#item #title"},
        )
        assert _collect_notes(kernel) == [{"title": "Title A", "text": "Body A"}]
    finally:
        context.close()


def _twin_notes_site(position: str, set_position: str) -> str:
    """:data:`_TWIN_NOTES_SITE` with the position label in another element."""
    return _TWIN_NOTES_SITE.replace('<span id="pos"></span>', position).replace(
        "document.getElementById('pos').innerText = `Item ${n} of 2`;", set_position
    )


@pytest.mark.parametrize(
    ("position", "set_position"),
    [
        (
            '<span id="pos"></span>',
            "document.getElementById('pos').shadowRoot.innerHTML ="
            " `<span>Item ${n} of 2</span>`;",
        ),
        (
            '<span id="pos" style="display:contents"></span>',
            "document.getElementById('pos').textContent = `Item ${n} of 2`;",
        ),
    ],
    ids=["open-shadow-root", "display-contents"],
)
def test_a_twin_notes_position_label_is_read_wherever_it_renders(
    env: Env, position: str, set_position: str
) -> None:
    site = _twin_notes_site(position, set_position)
    if "shadowRoot" in set_position:
        site = site.replace(
            "window.show = n",
            "document.getElementById('pos').attachShadow({mode: 'open'});"
            "window.show = n",
        )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        # Only "Item 1 of 2" -> "Item 2 of 2" shows the copy brought up the
        # other note: ending the list there returns one note of two.
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_hidden_disabled_next_never_ends_the_list(env: Env) -> None:
    site = _THREE_NOTES_SITE.replace(
        '<button id="next">Next</button>',
        '<button class="next" disabled hidden>Next</button>'
        '<button class="next" id="next">Next</button>',
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "title"),
            {"next": ".next"},
        )
        assert _collect_notes(kernel) == [
            {"title": f"Title {n}", "text": f"Body {n}"} for n in (1, 2, 3)
        ]
    finally:
        context.close()


def test_a_note_that_changes_as_the_pointer_reaches_next_is_never_skipped(
    env: Env,
) -> None:
    # Note 2 takes the screen on Next's first pointerenter, before the
    # button is pressed: clicking on would turn note 2 into note 3 unread.
    site = _THREE_NOTES_SITE.replace(
        "show(1);</script>",
        "let entered = false;"
        "document.getElementById('next').onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };"
        "show(1);</script>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#title") == "Title 2"
    finally:
        context.close()


# --- Codex R10: rendered text, shadow selectors, aria-disabled overrides -----------

#: A12's unit is in B34's header, but at opacity 0: no one sees it.
_FADED_A12 = (
    '<h1 class="{0}">Rivera, Ana Unit B34 '
    '<span style="opacity:0"><b>Unit A12</b></span></h1>'
)


@pytest.mark.parametrize("where", ["list", "detail"])
def test_identity_text_at_opacity_zero_is_never_read(env: Env, where: str) -> None:
    shown_a12 = '<h1 class="{0}">Rivera, Ana Unit A12</h1>'
    list_headers = (_FADED_A12 if where == "list" else shown_a12).format("hdr")
    detail_headers = (_FADED_A12 if where == "detail" else shown_a12).format("dhdr")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _list_detail_site(list_headers, detail_headers),
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        # innerText keeps the faded "Unit A12": B34's detail would be filed
        # under A12.
        with pytest.raises(Escalation) as exc:
            kernel.collect_list_and_detail(
                item_anchor="item",
                next_anchor="next",
                next_disabled_anchor="next_off",
                identity_anchor="header",
                detail_identity_anchor="dheader",
                detail_ready_anchor="title",
                back_anchor="back",
                fields={"title": "title"},
                identity={"last": "Rivera", "unit": "A12"},
            )
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


def _collect_with_status(kernel: PlaywrightAnchorKernel) -> list[dict[str, str]]:
    return kernel.collect_paginated(
        item_anchor="item",
        next_anchor="next",
        copy_anchor="copy",
        body_anchor="body",
        identity_anchor="header",
        fields={"status": "status"},
        identity={"last": "Rivera", "first": "Ana"},
    )


_SHADOW_STATUS_SITE = _SHADOW_TITLE_SITE.replace("Title A", "In Error")


def test_an_is_selector_reaches_a_status_in_an_open_shadow_root(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _SHADOW_STATUS_SITE,
            ("item", "next", "copy", "body", "header", "status"),
            {"status": ":is(#item #title)"},
        )
        # Playwright finds "In Error" for this selector: the note is skipped,
        # never copied as a note with no status.
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_a_has_selector_reaches_into_a_shadow_root_as_playwright_s_does(
    env: Env,
) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _SHADOW_STATUS_SITE,
            ("item", "next", "copy", "body", "header", "status"),
            {"status": "#title:is(#item:has(#title) *)"},
        )
        # :has() looks into descendants the browser's own match never takes
        # across a shadow root, where Playwright's does: read with the
        # browser's, the status would read empty and Body A be copied as a
        # note with no status. Playwright's own engine (Codex R50) reads
        # "In Error", and the note is skipped.
        assert kernel.page.inner_text("#title:is(#item:has(#title) *)") == "In Error"
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("site", "set_position"),
    [
        (
            _TWIN_NOTES_SITE.replace(
                '<span id="pos"></span>', '<input id="pos" readonly>'
            ),
            "document.getElementById('pos').value = `Item ${n} of 2`;",
        ),
        (
            _TWIN_NOTES_SITE.replace(
                "<style>", "<style>#pos::before{content:attr(data-position)}"
            ),
            "document.getElementById('pos').dataset.position = `Item ${n} of 2`;",
        ),
    ],
    ids=["readonly-input", "before-content"],
)
def test_a_twin_notes_position_label_in_an_input_or_pseudo_element_is_read(
    env: Env, site: str, set_position: str
) -> None:
    site = site.replace(
        "document.getElementById('pos').innerText = `Item ${n} of 2`;", set_position
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        # Only the rendered "Item 1 of 2" -> "Item 2 of 2" shows the copy
        # brought up the other note.
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_next_enabled_inside_an_aria_disabled_parent_is_pressed(env: Env) -> None:
    site = _THREE_NOTES_SITE.replace(
        '<button id="next">Next</button>',
        '<div aria-disabled="true"><button id="next" aria-disabled="false">'
        "Next</button></div>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        assert _collect_notes(kernel) == [
            {"title": f"Title {n}", "text": f"Body {n}"} for n in (1, 2, 3)
        ]
    finally:
        context.close()


#: Two notes whose only difference is the title in the item's shadow root.
_SHADOW_PAGES_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item"><div class="wrap"><pre id="body">Body A</pre>'
    '<button id="copy">Copy</button></div></div>'
    '<button id="next">Next</button><script>'
    "const root = document.getElementById('item').attachShadow({mode: 'open'});"
    "root.innerHTML = '<span id=\"title\">Title A</span><slot></slot>';"
    "document.getElementById('copy').onclick = () => navigator.clipboard"
    ".writeText(document.getElementById('body').innerText);"
    "document.getElementById('next').onclick = () => {"
    " root.getElementById('title').textContent = 'Title B';"
    " document.getElementById('next').disabled = true; };"
    "</script></body></html>"
)


def test_a_page_change_inside_an_open_shadow_root_turns_the_page(env: Env) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _SHADOW_PAGES_SITE,
            ("item", "next", "copy", "body", "header", "title"),
            {"title": "#item #title"},
        )
        assert _collect_notes(kernel) == [
            {"title": "Title A", "text": "Body A"},
            {"title": "Title B", "text": "Body A"},
        ]
    finally:
        context.close()


# --- Codex R11: flat-tree walk, CSS escapes, labels, alt text, hidden rows --------


def _status_site(status: str, script: str = "", body: str = "Body A") -> str:
    """One note whose status is ``status``; Next is disabled."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<div id="item">{status}<div class="wrap"><pre id="body">{body}</pre>'
        '<button id="copy">Copy</button></div></div>'
        '<button id="next" disabled>Next</button><script>'
        "window.copies = 0; document.getElementById('copy').onclick = () => {"
        " window.copies++; navigator.clipboard"
        f".writeText(document.getElementById('body').innerText); }};{script}"
        "</script></body></html>"
    )


def _status_kernel(env: Env, site: str, status: str) -> tuple[Any, Any]:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    kernel = _site_kernel(
        context,
        site,
        ("item", "next", "copy", "body", "header", "status"),
        {"status": status},
    )
    return context, kernel


@pytest.mark.parametrize(
    "site",
    [
        _status_site(
            '<select id="status"><option>Final</option>'
            '<option selected label="In Error">Final</option></select>'
        ),
        _status_site(
            '<span id="status">Error</span>',
            "document.getElementById('status').attachShadow({mode: 'open'})"
            ".innerHTML = 'In <slot></slot>';",
        ),
        _status_site(
            '<style>#status::before{content:"In Error" / "Error status"}</style>'
            '<span id="status"></span>'
        ),
    ],
    ids=["option-label", "slotted-text", "pseudo-alt-text"],
)
def test_a_status_is_read_as_it_renders(env: Env, site: str) -> None:
    # A selected option shows its label, a host shows its shadow root with
    # its text where the slot is, and the text after "/" is alternative
    # text no one sees: each status reads "In Error", and the note is
    # skipped, never copied under another status.
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_a_css_escape_ending_in_a_space_is_one_selector(env: Env) -> None:
    site = _status_site(
        '<span id="1status">In Error</span><span class="status">Final</span>'
    )
    context, kernel = _status_kernel(env, site, r"#\31 status")
    try:
        # The space ends the escape: it is no descendant combinator.
        assert kernel.page.inner_text(r"#\31 status") == "In Error"
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_a_scope_selector_is_read_as_playwright_reads_it_never_another_element(
    env: Env,
) -> None:
    sel = ":is(:scope > .status, #actual)"
    site = _status_site(
        '<span class="status">Final</span><span id="actual">In Error</span>'
    )
    context, kernel = _status_kernel(env, site, sel)
    try:
        # Playwright reads "In Error" here, where :scope as each element
        # itself would read "Final" and copy the note: matched by
        # Playwright's own engine (Codex R50), the note is skipped.
        assert kernel.page.inner_text(sel) == "In Error"
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_a_copy_holding_text_at_opacity_zero_never_matches(env: Env) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        body='Current<span style="opacity:0"> obsolete</span>',
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        # The copy holds "Current obsolete"; the screen shows "Current".
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_CLIPBOARD"
    finally:
        context.close()


def _slotted_next_site(host: str, group: str) -> str:
    """Three notes; Next is slotted into a group in its host's shadow root."""
    return _THREE_NOTES_SITE.replace(
        '<button id="next">Next</button>',
        f'<div id="nhost" aria-disabled="{host}"><button id="next">Next</button></div>',
    ).replace(
        "show(1);</script>",
        "document.getElementById('nhost').attachShadow({mode: 'open'}).innerHTML"
        f" = '<div aria-disabled=\"{group}\"><slot></slot></div>';"
        "show(1);</script>",
    )


@pytest.mark.parametrize(
    ("host", "group", "enabled"),
    [("true", "false", True), ("false", "true", False)],
    ids=["group-enables", "group-disables"],
)
def test_a_slotted_next_takes_aria_disabled_from_the_group_it_renders_in(
    env: Env, host: str, group: str, enabled: bool
) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _slotted_next_site(host, group),
            ("item", "next", "copy", "body", "header", "title"),
            {},
        )
        # The slot's group is nearer Next than the host, as the browser's
        # accessibility tree has it.
        pager = _PlaywrightPager(kernel, next_anchor="next")
        assert pager.next_state() is enabled
        if enabled:
            # Playwright takes the host's "true" and will not press it: the
            # list halts rather than end on one note of three.
            with pytest.raises(Escalation) as exc:
                _collect_notes(kernel)
            assert exc.value.code == "NEXT_UNKNOWN"
            assert kernel.page.inner_text("#title") == "Title 1"
        else:
            assert _collect_notes(kernel) == [{"title": "Title 1", "text": "Body 1"}]
    finally:
        context.close()


#: One shown row and, at opacity 0, a stale row that opens another note.
_FADED_ROW_SITE = (
    '<!doctype html><html><body><h1 class="hdr">Rivera, Ana Unit A12</h1>'
    '<div id="list"><a class="item" href="#" onclick="show(1); return false">'
    'Note 1</a><a class="item" style="opacity:0" href="#" onclick="show(2);'
    ' return false">Note 1</a></div><div id="detail" hidden>'
    '<h1 class="dhdr">Rivera, Ana Unit A12</h1><span id="title"></span>'
    '<button id="back" onclick="'
    "document.getElementById('detail').hidden = true\">Back</button></div>"
    '<button id="next" disabled>Next</button><script>'
    "window.show = n => { document.getElementById('title').textContent ="
    " n === 1 ? 'Current note' : 'Stale note';"
    " document.getElementById('detail').hidden = false; };"
    "</script></body></html>"
)


def test_a_list_row_at_opacity_zero_is_never_counted_or_opened(env: Env) -> None:
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _FADED_ROW_SITE,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        items = kernel.collect_list_and_detail(
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="next_off",
            identity_anchor="header",
            detail_identity_anchor="dheader",
            detail_ready_anchor="title",
            back_anchor="back",
            fields={"title": "title"},
            identity={"last": "Rivera", "unit": "A12"},
        )
        assert items == [{"title": "Current note"}]
    finally:
        context.close()


# --- Codex R12: slotted visibility, traversal order, content, transforms ----------


@pytest.mark.parametrize("hide", ["visibility:hidden", "visibility:collapse"])
def test_slotted_identity_text_in_a_hidden_span_is_never_read(
    env: Env, hide: str
) -> None:
    # The light-DOM header says "Rivera, Ana", but it renders through a slot
    # inside a hidden span: the screen shows "Other Record" only.
    site = _status_site(
        '<span id="status">Final</span>',
        "document.getElementById('header').attachShadow({mode: 'open'})"
        f".innerHTML = 'Other Record <span style=\"{hide}\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


@pytest.mark.parametrize(
    "site",
    [
        _status_site(
            '<span id="shost">In Error</span>',
            "document.getElementById('shost').attachShadow({mode: 'open'})"
            '.innerHTML = \'<div id="status" style="display:contents">'
            "<slot></slot></div>';",
        ),
        _status_site(
            '<style>#status::before{content: url("data:image/gif;base64,'
            'R0lGODlhAQABAAAAACw=") / ""}</style><span id="status">In Error</span>'
        ),
    ],
    ids=["display-contents-slot", "url-content"],
)
def test_a_status_renders_through_slots_and_url_content(env: Env, site: str) -> None:
    # A display:contents wrapper shows its slotted text, and an image in
    # ::before shows no text: each status reads "In Error", and the note is
    # skipped.
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_playwright_matches_light_dom_before_a_shadow_root(env: Env) -> None:
    # The shadow host comes first in the page, but Playwright matches the
    # light DOM first: the status reads "In Error", never "Final".
    site = _status_site(
        '<span id="shost"></span><span class="status">In Error</span>',
        "document.getElementById('shost').attachShadow({mode: 'open'})"
        ".innerHTML = '<span class=\"status\">Final</span>';",
    )
    context, kernel = _status_kernel(env, site, ".status")
    try:
        assert kernel.page.locator(".status").all_inner_texts() == [
            "In Error",
            "Final",
        ]
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_an_escaped_scope_selector_is_read_as_playwright_reads_it(env: Env) -> None:
    sel = r":is(:\73 cope > .status, #actual)"
    site = _status_site(
        '<span class="status">Final</span><span id="actual">In Error</span>'
    )
    context, kernel = _status_kernel(env, site, sel)
    try:
        assert kernel.page.inner_text(sel) == "In Error"
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("copy", "expected"),
    [("innerText", [{"text": "DOSE 10 ML"}]), ("textContent", None)],
)
def test_a_body_is_read_with_its_text_transform(
    env: Env, copy: str, expected: list[dict[str, str]] | None
) -> None:
    # The screen shows "DOSE 10 ML": a copy of that matches, while a copy of
    # the unrendered "dose 10 mL" does not.
    site = _status_site(
        '<span id="status">Final</span>',
        "document.getElementById('copy').onclick = () => navigator.clipboard"
        f".writeText(document.getElementById('body').{copy});",
        body='<span style="text-transform:uppercase">dose 10 mL</span>',
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        if expected is not None:
            assert _collect_with_status(kernel) == expected
        else:
            with pytest.raises(Escalation) as exc:
                _collect_with_status(kernel)
            assert exc.value.code == "STALE_CLIPBOARD"
    finally:
        context.close()


#: Notes alike in title and body; only the Copy label ("Copy note 1") tells
#: them apart. ``HIDE`` is replaced with a style that shows Copy on hover only.
_COPY_LABEL_NOTES = (
    "<!doctype html><html><head><style>HIDE</style></head><body>"
    '<h1 id="header">Rivera, Ana</h1><div id="item"><span id="title">Follow-up'
    '</span><div class="wrap"><pre id="body">Stable.</pre>'
    '<button id="copy"></button></div></div><button id="next">Next</button>'
    "<script>let at = 1; const last = LAST;"
    "window.show = n => { at = n;"
    " document.getElementById('copy').innerText = `Copy note ${n}`;"
    " document.getElementById('next').disabled = n === last; };"
    "document.getElementById('copy').onclick = () => { navigator.clipboard"
    ".writeText(document.getElementById('body').innerText); ON_COPY };"
    "document.getElementById('next').onclick = () => show(at + 1);"
    "let entered = false;"
    "document.getElementById('next').onpointerenter = () => { ON_ENTER };"
    "show(1);</script></body></html>"
)

_HOVER_ONLY_COPY = "#copy{visibility:hidden}.wrap:hover #copy{visibility:visible}"


@pytest.mark.parametrize("hide", ["", _HOVER_ONLY_COPY], ids=["shown", "hover-only"])
@pytest.mark.parametrize("when", ["copy", "pointer"])
def test_a_note_told_apart_only_by_its_copy_label_is_never_skipped(
    env: Env, hide: str, when: str
) -> None:
    # "copy": Copy shows note 2, whose Next is disabled; ending there returns
    # one note of two. "pointer": note 2 shows as the pointer reaches Next;
    # pressing it would skip note 2.
    on_copy, on_enter, last = (
        ("show(2);", "", "2")
        if when == "copy"
        else ("", "if (!entered) { entered = true; show(2); }", "3")
    )
    site = (
        _COPY_LABEL_NOTES.replace("HIDE", hide)
        .replace("LAST", last)
        .replace("ON_COPY", on_copy)
        .replace("ON_ENTER", on_enter)
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        # Halted before Next was pressed on note 2.
        assert kernel.page.text_content("#copy") == "Copy note 2"
    finally:
        context.close()


def test_copy_labels_that_never_change_read_every_note(env: Env) -> None:
    # Control: a hover-only Copy that keeps note 1's label throughout still
    # reads both notes, though the pointer shows and hides it.
    site = (
        _COPY_LABEL_NOTES.replace("HIDE", _HOVER_ONLY_COPY)
        .replace("LAST", "2")
        .replace("ON_COPY", "")
        .replace("ON_ENTER", "")
        .replace("`Copy note ${n}`", "'Copy note'")
        .replace("Stable.</pre>", "Stable.</pre><i id='pos'></i>")
        .replace(
            "window.show = n => { at = n;",
            "window.show = n => { at = n;"
            " document.getElementById('pos').innerText = `${n} of 2`;",
        )
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        assert _collect_notes(kernel) == [
            {"title": "Follow-up", "text": "Stable."},
            {"title": "Follow-up", "text": "Stable."},
        ]
    finally:
        context.close()


@pytest.mark.parametrize(("overflow", "count"), [("visible", 2), ("hidden", 1)])
def test_a_zero_height_row_counts_only_when_its_label_overflows_into_view(
    env: Env, overflow: str, count: int
) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><a class="item" href="#" style="display:block">Note 1</a>'
        '<a class="item" href="#" style="display:block;height:0;'
        f'overflow:{overflow};position:relative"><span style="position:absolute;'
        'top:0">Note 2</span></a></div></body></html>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context, site, ("item", "header"), {"item": "#list .item"}
        )
        pager = _PlaywrightListDetailPager(kernel, item_anchor="item")
        assert pager.item_count() == count
    finally:
        context.close()


# --- Codex R13: per-axis clipping, slot visibility, copy labels, CSS text --------


def test_identity_text_clipped_away_by_a_zero_size_ancestor_is_never_read(
    env: Env,
) -> None:
    # The header's light text renders through a slot inside a box of no
    # size that clips it: the screen shows "Other Record" only.
    site = _status_site(
        '<span id="status">Final</span>',
        "document.getElementById('header').attachShadow({mode: 'open'})"
        ".innerHTML = 'Other Record <span style=\"display:inline-block;width:0;"
        "height:0;overflow:hidden\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


_NOTE_2_LABEL = '<span style="display:block">Note 2</span>'


def _zero_height_rows_site(row_style: str, label: str = _NOTE_2_LABEL) -> str:
    """Two notes as list rows; the second row is ``row_style`` (no height),
    its ``label`` shown below it, clear of the controls after the list.
    Opening a row shows its note."""
    return (
        '<!doctype html><html><body><h1 class="hdr">Rivera, Ana Unit A12</h1>'
        '<div id="list" style="padding-bottom:40px"><a class="item" href="#"'
        ' style="display:block" onclick="show(1); return false">Note 1</a>'
        f'<a class="item" href="#" style="display:block;{row_style}"'
        f' onclick="show(2); return false">{label}</a></div><div id="detail" hidden>'
        '<h1 class="dhdr">Rivera, Ana Unit A12</h1><span id="title"></span>'
        '<button id="back" onclick="'
        "document.getElementById('detail').hidden = true\">Back</button></div>"
        '<button id="next" disabled>Next</button><script>'
        "window.show = n => { document.getElementById('title').textContent ="
        " `Body ${n}`; document.getElementById('detail').hidden = false; };"
        "</script></body></html>"
    )


def _zero_height_rows_kernel(
    context: Any, row_style: str, label: str = _NOTE_2_LABEL
) -> PlaywrightAnchorKernel:
    kernel = _site_kernel(
        context,
        _zero_height_rows_site(row_style, label),
        ("item", "next", "next_off", "header", "dheader", "title", "back"),
        {
            "item": "#list .item",
            "next": "#next:not([disabled])",
            "next_off": "#next[disabled]",
            "dheader": ".dhdr",
            "header": ".hdr",
        },
    )
    kernel.timeout_ms = 2000
    return kernel


@pytest.mark.parametrize(
    ("row_style", "label"),
    [
        ("width:200px;height:0;overflow-x:clip;overflow-y:visible", _NOTE_2_LABEL),
        ("height:0", _NOTE_2_LABEL),
        # A control in the row is not the row: pressing Preview opens nothing.
        (
            "height:0",
            '<button onclick="event.stopPropagation(); return false">Preview'
            "</button>" + _NOTE_2_LABEL,
        ),
        # The label is the row's own text, with no element of its own.
        ("height:0", "Note 2"),
        # A plain span around Preview is no label: its middle is Preview.
        (
            "height:0",
            '<span><button onclick="event.stopPropagation(); return false">'
            "Preview</button></span>" + _NOTE_2_LABEL,
        ),
        # Below the viewport: the row is brought into view to be clicked.
        ("height:0;position:relative;top:200vh", "Note 2"),
        # Preview and the label's text in one span: its middle is Preview,
        # its text is not.
        (
            "height:0",
            '<span><button style="width:180px" onclick="event.stopPropagation();'
            ' return false">Preview</button> Note 2</span>',
        ),
        # A row of its own height whose middle is Preview: its text is
        # clicked, not Preview.
        (
            "width:210px;height:40px",
            '<span><button style="width:180px;height:40px" onclick="'
            'event.stopPropagation(); return false">Preview</button> Note 2</span>',
        ),
    ],
    ids=[
        "clip-x-only",
        "overflow-visible",
        "preview-button",
        "bare-text",
        "preview-in-a-span",
        "bare-text-below-the-viewport",
        "preview-and-text-in-a-span",
        "ordinary-height-row-preview-and-text",
    ],
)
def test_a_zero_height_row_showing_its_label_is_counted_and_opened(
    env: Env, row_style: str, label: str
) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _zero_height_rows_kernel(context, row_style, label)
        # Clipping only across, the row still shows "Note 2" below it.
        pager = _PlaywrightListDetailPager(kernel, item_anchor="item")
        assert pager.item_count() == 2
        # The row has no box to click: its label is what a person clicks.
        items = kernel.collect_list_and_detail(
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="next_off",
            identity_anchor="header",
            detail_identity_anchor="dheader",
            detail_ready_anchor="title",
            back_anchor="back",
            fields={"title": "title"},
            identity={"last": "Rivera", "unit": "A12"},
        )
        assert items == [{"title": "Body 1"}, {"title": "Body 2"}]
    finally:
        context.close()


def test_a_slot_set_back_to_visible_inside_a_hidden_wrapper_shows_its_status(
    env: Env,
) -> None:
    # The wrapper is hidden but the slot sets visibility back: the screen
    # shows "In Error", so the note is skipped, never copied.
    site = _status_site(
        '<span id="status">In Error</span>',
        "document.getElementById('status').attachShadow({mode: 'open'})"
        '.innerHTML = \'<span style="visibility:hidden">'
        '<slot style="visibility:visible"></slot></span>\';',
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


#: Two notes alike in title and body, each with a copy control that copies
#: and shows note 2, whose Next is disabled. ``COPY`` is the copy control(s),
#: ``SHOW`` the script that brings note 2's copy control up.
_COPY_CONTROL_NOTES = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="item"><span id="title">Follow-up</span><div class="wrap">'
    '<pre id="body">Stable.</pre>COPY</div></div>'
    '<button id="next">Next</button><script>'
    "for (const c of document.querySelectorAll('.copy')) c.onclick = () => {"
    " navigator.clipboard.writeText(document.getElementById('body').innerText);"
    " SHOW; document.getElementById('next').disabled = true; };"
    "</script></body></html>"
)


@pytest.mark.parametrize(
    ("copy", "show"),
    [
        (
            '<input type="button" class="copy" value="Copy note 1">',
            "document.querySelector('.copy').value = 'Copy note 2'",
        ),
        (
            '<button class="copy">Copy note 1</button>'
            '<button class="copy" hidden>Copy note 2</button>',
            "for (const b of document.querySelectorAll('.copy')) b.hidden = !b.hidden",
        ),
        (
            '<button class="copy" aria-label="Copy note 1">Copy</button>',
            "document.querySelector('.copy').setAttribute('aria-label', 'Copy note 2')",
        ),
        (
            '<button class="copy"><span>Copy note 1</span>'
            '<span style="display:none">Copy note 2</span></button>',
            "for (const s of document.querySelectorAll('.copy span'))"
            " s.style.display = s.style.display ? '' : 'none'",
        ),
        (
            "<style>.copy{visibility:hidden}.wrap:hover .copy.on{visibility:visible}"
            '</style><button class="copy on">Copy note 1</button>'
            '<button class="copy">Copy note 2</button>',
            "for (const b of document.querySelectorAll('.copy')) b.classList.toggle('on')",
        ),
    ],
    ids=[
        "input-value",
        "swapped-buttons",
        "aria-label",
        "swapped-labels-in-one-button",
        "hover-only-pair",
    ],
)
def test_a_copy_control_that_changes_to_another_notes_halts(
    env: Env, copy: str, show: str
) -> None:
    site = _COPY_CONTROL_NOTES.replace("COPY", copy).replace("SHOW", show)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "title"),
            {"copy": ".copy"},
        )
        # Only the copy control tells note 2 from note 1: ending on its
        # disabled Next would return one note of two.
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def _shadow_and_light_status_site(shadow: str, light: str) -> str:
    """A shadow host first, holding ``shadow``; ``light`` after it."""
    return _status_site(
        f'<span id="shost"></span>{light}',
        "document.getElementById('shost').attachShadow({mode: 'open'})"
        f".innerHTML = '{shadow}';",
    )


@pytest.mark.parametrize(
    ("selector", "playwright_reads", "outcome"),
    [
        (".shadow, .light", ["Final", "In Error"], "STALE_PAGE"),
        (":is(.shadow, .light)", ["Final", "In Error"], "STALE_PAGE"),
        (".status", ["In Error", "Final"], "skipped"),
    ],
)
def test_a_selector_list_across_shadow_roots_never_reads_another_order(
    env: Env, selector: str, playwright_reads: list[str], outcome: str
) -> None:
    site = _shadow_and_light_status_site(
        '<span class="shadow status">Final</span>',
        '<span class="light status">In Error</span>',
    )
    context, kernel = _status_kernel(env, site, selector)
    try:
        # A selector list Playwright sorts in its own document order, the
        # shadow root in place; a single selector it reads light DOM first.
        assert kernel.page.locator(selector).all_inner_texts() == playwright_reads
        if outcome == "skipped":
            assert _collect_with_status(kernel) == []
        else:
            with pytest.raises(Escalation) as exc:
                _collect_with_status(kernel)
            assert exc.value.code == outcome
    finally:
        context.close()


def test_a_scope_after_an_escaped_colon_is_read_as_playwright_reads_it(
    env: Env,
) -> None:
    sel = r":is(.with\::scope > .status, #actual)"
    site = _status_site(
        '<div class="with:"><span class="status">Final</span></div>'
        '<span id="actual">In Error</span>'
    )
    context, kernel = _status_kernel(env, site, sel)
    try:
        # Playwright reads "In Error"; :scope as each element itself would
        # read "Final" and copy the note.
        assert kernel.page.inner_text(sel) == "In Error"
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


def test_a_body_with_a_css_counter_is_never_verified_without_it(env: Env) -> None:
    # The screen shows "10 mg"; the copy holds "mg". Leaving the counter
    # out would verify "mg".
    site = _status_site(
        '<span id="status">Final</span>',
        body="<style>.dose{counter-reset:dose 10}.dose::before{content:counter(dose)"
        ' " "}</style><span class="dose">mg</span>',
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert (
            kernel.page.evaluate(
                "navigator.clipboard.writeText(document.getElementById('body')"
                ".innerText).then(() => navigator.clipboard.readText())"
            ).strip()
            == "mg"
        )
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    ("body", "shown"),
    [
        ('<span lang="tr" style="text-transform:uppercase">iki</span>', "İKİ"),
        (
            '<span style="text-transform:capitalize">micro<span>gram</span></span>',
            "Microgram",
        ),
        (
            '<span style="text-transform:capitalize">micro-gram foo/bar a_b'
            " don't x.y rock'n'roll</span>",
            "Micro-Gram Foo/Bar A_b Don't X.Y Rock'n'roll",
        ),
        (
            '<span style="text-transform:capitalize">\'alpha &#8217;beta'
            " o'brien x'y '<span>gamma</span></span>",
            "'Alpha \u2019Beta O'brien X'y 'Gamma",
        ),
        # An apostrophe goes on with a word only after a letter.
        (
            "<span style=\"text-transform:capitalize\">123'ab12 a1'b a''b"
            " don't micro-gram a_b 123'<span>ab</span> ab'<span>cd</span></span>",
            "123'Ab12 A1'B A''B Don't Micro-Gram A_b 123'Ab Ab'Cd",
        ),
        # An atomic inline's text starts a word; a plain inline's goes on.
        (
            '<span style="text-transform:capitalize">a<span style="display:'
            'inline-block">\'bc12</span> ab<span style="display:inline-block">'
            "</span>cd a<span>'bc12</span></span>",
            "A'Bc12 AbCd A'bc12",
        ),
    ],
    ids=[
        "turkish-uppercase",
        "capitalize-across-span",
        "capitalize-word-breaks",
        "capitalize-leading-apostrophe",
        "capitalize-apostrophe-after-a-digit",
        "capitalize-atomic-inline",
    ],
)
def test_a_body_is_read_in_its_language_and_across_inline_boxes(
    env: Env, body: str, shown: str
) -> None:
    site = _status_site('<span id="status">Final</span>', body=body)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert kernel.page.inner_text("#body") == shown
        assert _collect_with_status(kernel) == [{"text": shown}]
    finally:
        context.close()


# --- Codex R14: clipped text, scaled clips, generated content, markers --------


@pytest.mark.parametrize(
    "header",
    [
        # One text node, its tail past the clip edge.
        '<span style="display:inline-block;width:12ch;overflow:hidden;'
        'white-space:nowrap;vertical-align:top">Other Record | Rivera, Ana</span>',
        # A clip box drawn at half size: the surname lies past its edge.
        '<span style="display:inline-block;width:100px;overflow:hidden;'
        "white-space:nowrap;transform:scale(.5);transform-origin:0 0;"
        'vertical-align:top"><span style="display:inline-block;width:100px">'
        "Other</span> <span>Rivera, Ana</span></span>",
        # Generated text with no box, inside a clip of no size.
        '<style>.g::before{content:" Rivera, Ana"}</style>Other Record'
        ' <span style="display:inline-block;width:0;height:0;overflow:hidden">'
        '<span class="g" style="display:contents"></span></span>',
        # Reflected: the clip box shows past the right border, not at the
        # left edge, so the end of the text shows on the left, clipped.
        '<span style="display:inline-block;font-family:monospace;width:12ch;'
        "border-right:14ch solid transparent;overflow:hidden;white-space:nowrap;"
        'transform:scaleX(-1);vertical-align:top">Other Record | Rivera, Ana</span>',
        # A standalone scale holds a positioned box like a transform does.
        '<span style="display:inline-block;width:100px;height:40px;'
        "overflow:hidden;white-space:nowrap;scale:.5;transform-origin:0 0;"
        'vertical-align:top">Other<span style="position:absolute;left:120px;'
        'top:0">Rivera, Ana</span></span>',
        # An ellipsis drawn over the last "a" of "Ana".
        '<span style="display:inline-block;font-family:monospace;width:10ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Rivera,AnaLong</span>',
        # Reflected by a wrapper around the clip box.
        '<span style="display:inline-block;transform:scaleX(-1);vertical-align:'
        'top"><span style="display:inline-block;font-family:monospace;width:12ch;'
        "border-right:14ch solid transparent;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other Record | Rivera, Ana</span></span>',
        # The ellipsis is drawn at the content edge, before the padding.
        '<span style="display:inline-block;font-family:monospace;width:8ch;'
        "padding-right:7ch;overflow:hidden;white-space:nowrap;"
        'text-overflow:ellipsis;vertical-align:top">Rivera, Ana | LongSuffix</span>',
        # An image marker shows in place of the string.
        '<ul style="margin:0"><li style="list-style-type:\\\'Rivera, Ana \\\';'
        'list-style-image:linear-gradient(red, red)">Other Record</li></ul>',
        # A plain inline box takes no transform: the clip is not reflected.
        '<span style="transform:scaleX(-1)"><span style="display:inline-block;'
        "font-family:monospace;width:12ch;border-right:14ch solid transparent;"
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other Record | '
        "Rivera, Ana</span></span>",
    ],
    ids=[
        "partly-clipped-text",
        "scaled-clip",
        "clipped-generated-text",
        "reflected-clip",
        "standalone-scale",
        "ellipsis",
        "reflected-wrapper",
        "ellipsis-before-padding",
        "image-marker",
        "transform-on-a-plain-inline",
    ],
)
def test_identity_text_past_a_clip_edge_is_never_read(env: Env, header: str) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


def test_a_status_shown_only_as_generated_content_is_read(env: Env) -> None:
    # No box and no children: the screen still shows "In Error".
    site = _status_site(
        '<style>#status::before{content:"In Error"}</style>'
        '<span id="status" style="display:contents"></span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            '<style>ol{counter-reset:dose 10}li::marker{content:counter(dose) " "}'
            "</style><ol><li>mg</li></ol>",
            "STALE_PAGE",
        ),
        (
            '<style>li{list-style-type:"10 "}</style><ul><li>mg</li></ul>',
            "STALE_CLIPBOARD",
        ),
        ('<ol start="10"><li>mg</li></ol>', "STALE_PAGE"),
        # An image that fails to load leaves the number shown.
        (
            '<ol start="10" style="list-style-image:url(data:image/png;base64,AAAA)">'
            "<li>mg</li></ol>",
            "STALE_PAGE",
        ),
    ],
    ids=[
        "counter-marker",
        "string-list-style-type",
        "numbered-list",
        "numbered-list-with-a-broken-image",
    ],
)
def test_a_body_with_a_counter_in_its_list_marker_is_never_verified(
    env: Env, body: str, code: str
) -> None:
    # The screen shows "10 mg"; the copy holds "mg".
    site = _status_site('<span id="status">Final</span>', body=body)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert kernel.page.inner_text("#body").strip() == "mg"
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == code
    finally:
        context.close()


# --- Codex R15: hover rechecks, ellipsis, copy labels, leading apostrophes ------


def test_a_hover_that_changes_only_the_header_never_presses_copy(env: Env) -> None:
    import dataclasses

    site = _status_site(
        '<span id="status">Final</span>',
        "window.copies = 0;"
        "document.getElementById('copy').addEventListener('click',"
        " () => { window.copies++; });"
        "document.getElementById('body').onpointerenter = () => {"
        " document.getElementById('header').innerText = 'Other Record'; };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_identity_text_left_whole_by_an_ellipsis_is_read(env: Env) -> None:
    # Control: two characters wider, "Rivera,Ana" shows whole before the
    # ellipsis. (At 11ch Chromium paints "Rivera,An…": the ellipsis is a
    # hair wider than 1ch, on Linux and macOS alike.)
    header = (
        '<span style="display:inline-block;font-family:monospace;width:12ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Rivera,AnaLong</span>'
    )
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


def test_a_copy_label_drawn_by_a_css_counter_halts(env: Env) -> None:
    # Copy, outside the item, shows its note number only as a counter.
    site = _status_site(
        '<style>body{counter-reset:note 1}#copy::after{content:" note " counter(note)}'
        '</style><span id="status">Final</span>',
        "document.body.appendChild(document.getElementById('copy'));",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_copy_label_a_hover_shows_tells_the_next_note_apart(env: Env) -> None:
    # Copy is hidden until the pointer first reaches the body; its label,
    # only generated content, then reads "Copy note 1", and "Copy note 2"
    # once Next is pressed. The notes are alike in all else.
    site = (
        "<!doctype html><html><head><style>#copy{visibility:hidden}"
        "#copy::after{content:attr(data-label)}</style></head><body>"
        '<h1 id="header">Rivera, Ana</h1><div id="item"><span id="title">'
        'Follow-up</span><div class="wrap"><pre id="body">Stable.</pre>'
        '<button id="copy"></button></div></div><button id="next">Next</button>'
        "<script>let at = 1; const copy = document.getElementById('copy');"
        "window.show = n => { at = n; copy.dataset.label = `Copy note ${n}`;"
        " document.getElementById('next').disabled = n === 2; };"
        "copy.onclick = () => navigator.clipboard"
        ".writeText(document.getElementById('body').innerText);"
        "document.getElementById('next').onclick = () => show(at + 1);"
        "document.getElementById('body').onpointerenter = () => {"
        " copy.style.visibility = 'visible'; };"
        "show(1);</script></body></html>"
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        assert _collect_notes(kernel) == [
            {"title": "Follow-up", "text": "Stable."},
            {"title": "Follow-up", "text": "Stable."},
        ]
    finally:
        context.close()


# --- Codex R16: hover onto Copy, clipped generated text, hover-only labels ----


def test_a_header_change_as_the_pointer_reaches_copy_never_presses_it(
    env: Env,
) -> None:
    import dataclasses

    site = _status_site(
        '<span id="status">Final</span>',
        "window.copies = 0;"
        "document.getElementById('copy').addEventListener('click',"
        " () => { window.copies++; });"
        "document.getElementById('copy').onpointerenter = () => {"
        " document.getElementById('header').innerText = 'Other Record'; };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_header_change_as_the_pointer_reaches_copy_again_never_presses_it(
    env: Env,
) -> None:
    # The first copy leaves the clipboard alone; the pointer reaching Copy
    # for the retry brings up another record.
    site = _status_site(
        '<span id="status">Final</span>',
        "let enters = 0; window.copies = 0; const copy ="
        " document.getElementById('copy'); copy.onclick = () => {"
        " window.copies++; };"
        "copy.onpointerenter = () => { if (++enters === 2)"
        " document.getElementById('header').innerText = 'Other Record'; };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.page.evaluate("window.copies") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    "header",
    [
        # Reflected twice: shown as it is laid out.
        '<span style="display:inline-block;transform:scaleX(-1);vertical-align:'
        'top"><span style="display:inline-block;font-family:monospace;width:12ch;'
        "border-right:14ch solid transparent;overflow:hidden;white-space:nowrap;"
        'transform:scaleX(-1);vertical-align:top">Rivera, Ana | Other</span></span>',
        # Padding wide, but the content box shows "Rivera, Ana…" whole.
        '<span style="display:inline-block;font-family:monospace;width:13ch;'
        "padding-right:7ch;overflow:hidden;white-space:nowrap;"
        'text-overflow:ellipsis;vertical-align:top">Rivera, Ana | LongSuffix</span>',
        # Only the second line overflows: the ellipsis ends it, not the
        # first, which fits with half a character to spare.
        '<span style="display:inline-block;font-family:monospace;width:11.5ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Rivera, Ana<br>Other record line</span>',
    ],
    ids=["reflected-twice", "ellipsis-past-padding", "ellipsis-on-another-line"],
)
def test_identity_text_inside_its_clip_is_read(env: Env, header: str) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


def _hover_label_site(next_page: str) -> str:
    """Notes alike but for their Copy label, "Copy note n", which shows
    only while the pointer is over the note. Next shows ``next_page``."""
    return (
        "<!doctype html><html><head><style>#copy{visibility:hidden}"
        ".wrap:hover #copy{visibility:visible}"
        "#copy::after{content:attr(data-label)}</style></head><body>"
        '<h1 id="header">Rivera, Ana</h1><div id="item"><span id="title">'
        'Follow-up</span><div class="wrap"><pre id="body">Stable.</pre>'
        '<button id="copy"></button></div></div><button id="next">Next</button>'
        "<script>let at = 1, pages = 0; const copy = document.getElementById('copy');"
        "window.show = n => { at = n; pages++; copy.dataset.label = `Copy note ${n}`;"
        f" document.getElementById('next').disabled = pages === 3; }};"
        "copy.onclick = () => navigator.clipboard"
        ".writeText(document.getElementById('body').innerText);"
        f"document.getElementById('next').onclick = () => show({next_page});"
        "show(1);</script></body></html>"
    )


def test_a_copy_label_shown_only_on_hover_tells_the_next_note_apart(
    env: Env,
) -> None:
    # Three notes, told apart only by the label a hover shows.
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _hover_label_site("at + 1"),
            ("item", "next", "copy", "body", "header", "title"),
            {},
        )
        assert _collect_notes(kernel) == [{"title": "Follow-up", "text": "Stable."}] * 3
    finally:
        context.close()


def test_a_note_shown_again_with_a_hover_only_label_halts(env: Env) -> None:
    # Note 1, note 2, then note 1 again: never read twice.
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            _hover_label_site("3 - at"),
            ("item", "next", "copy", "body", "header", "title"),
            {},
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R17: pressed in place, hover-only pages, hidden cached body -------


def test_a_copy_that_moves_from_under_the_pointer_is_never_pressed(
    env: Env,
) -> None:
    import dataclasses

    # The pointer reaching Copy moves it aside; reaching it again brings up
    # another record. Copy is pressed only where the pointer rests on it.
    site = _status_site(
        '<span id="status">Final</span>',
        "let enters = 0; window.copies = 0; const copy ="
        " document.getElementById('copy');"
        "copy.addEventListener('click', () => { window.copies++; });"
        "copy.onpointerenter = () => { if (++enters === 1)"
        " copy.style.marginLeft = '300px'; else"
        " document.getElementById('header').innerText = 'Other Record'; };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
        assert kernel.page.inner_text("#header") == "Rivera, Ana"
    finally:
        context.close()


def test_a_next_that_moves_from_under_the_pointer_is_never_pressed(
    env: Env,
) -> None:
    # The pointer reaching Next moves it aside; reaching it again shows
    # note 2, whose Next a press there would land on: note 2 skipped.
    site = _THREE_NOTES_SITE.replace(
        "show(1);</script>",
        "let nexts = 0; const nx = document.getElementById('next');"
        "nx.onpointerenter = () => { if (++nexts === 1)"
        " nx.style.marginLeft = '300px'; else if (nexts === 2) show(at + 1); };"
        "show(1);</script>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#title") == "Title 1"
    finally:
        context.close()


def test_a_copy_label_that_changes_as_the_pointer_reaches_copy_never_presses_it(
    env: Env,
) -> None:
    # The pointer on the body shows "Copy note 1"; on Copy itself, the label
    # turns to "Copy note 2", the note alike in all else.
    site = (
        "<!doctype html><html><head><style>#copy{visibility:hidden}"
        "#copy::after{content:attr(data-label)}</style></head><body>"
        '<h1 id="header">Rivera, Ana</h1><div id="item"><span id="title">'
        'Follow-up</span><div class="wrap"><pre id="body">Stable.</pre>'
        '<button id="copy"></button></div></div>'
        '<button id="next" disabled>Next</button>'
        "<script>window.copies = 0; const copy = document.getElementById('copy');"
        "copy.dataset.label = 'Copy note 1';"
        "copy.onclick = () => { window.copies++; navigator.clipboard"
        ".writeText(document.getElementById('body').innerText); };"
        "document.getElementById('body').onpointerenter = () => {"
        " copy.style.visibility = 'visible'; };"
        "copy.onpointerenter = () => { copy.dataset.label = 'Copy note 2'; };"
        "</script></body></html>"
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_the_body_pointed_at_is_the_one_shown_not_a_hidden_cached_pane(
    env: Env,
) -> None:
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        # Pane 1 stays attached but hidden, before pane 2, which shows.
        kernel = _site_kernel(
            context,
            _CACHED_PANES_SITE.replace("</script>", "show(2);</script>"),
            ("item", "next", "copy", "body", "header", "title"),
            {"title": ".note .title", "body": ".note .body"},
        )
        kernel.timeout_ms = 2000
        assert _collect_notes(kernel) == [{"title": "Title B", "text": "Body B"}]
    finally:
        context.close()


def _status_hover_site(statuses: list[str], next_page: str, *, scroll: bool) -> str:
    """Notes alike but for their status and their Copy label, "Copy note n",
    hidden until the pointer reaches the body. Next shows ``next_page``;
    with ``scroll``, Next never shows and a scroll turns the page."""
    count = len(statuses)
    turn = (
        "document.getElementById('next').style.display = 'none';"
        f"window.addEventListener('wheel', () => {{ if (at < {count}) show(at + 1); }});"
        if scroll
        else f"document.getElementById('next').onclick = () => show({next_page});"
    )
    return (
        "<!doctype html><html><head><style>#copy::after{content:attr(data-label)}"
        '</style></head><body><h1 id="header">Rivera, Ana</h1><div id="item">'
        '<span id="status"></span><div class="wrap"><pre id="body">Stable.</pre>'
        '<button id="copy"></button></div></div><button id="next">Next</button>'
        f"<script>const statuses = {json.dumps(statuses)}; let at = 1;"
        "const copy = document.getElementById('copy');"
        "window.show = n => { at = n; copy.dataset.label = `Copy note ${n}`;"
        " copy.style.visibility = 'hidden';"
        " document.getElementById('status').innerText = statuses[n - 1];"
        f" document.getElementById('next').disabled = n === {count}; }};"
        "document.getElementById('body').onpointerenter = () => {"
        " copy.style.visibility = 'visible'; };"
        "copy.onclick = () => navigator.clipboard"
        ".writeText(document.getElementById('body').innerText);"
        f"{turn}show(1);</script></body></html>"
    )


def test_a_scrolled_page_told_apart_only_by_a_hover_label_is_read(env: Env) -> None:
    # The scroll brings up note 2, its label hidden: the page looks as if it
    # stopped moving until the pointer reaches the body again.
    site = _status_hover_site(["Final", "Final"], "", scroll=True)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Stable."}] * 2
    finally:
        context.close()


@pytest.mark.parametrize(
    ("next_page", "expected"),
    [("at + 1", [{"text": "Stable."}]), ("Math.min(at + 1, 2)", None)],
    ids=["three-notes", "stuck-on-note-2"],
)
def test_skipped_notes_told_apart_only_by_a_hover_label_are_passed(
    env: Env, next_page: str, expected: list[dict[str, str]] | None
) -> None:
    # Two notes in error, alike but for the label a hover shows, then a
    # final one. A Next that shows note 2 again halts.
    site = _status_hover_site(
        ["In Error", "In Error", "Final"], next_page, scroll=False
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        if expected is not None:
            assert _collect_with_status(kernel) == expected
        else:
            with pytest.raises(Escalation) as exc:
                _collect_with_status(kernel)
            assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R18: pointer reset, disabled Copy, vanishing Next, clipped text ------


class _AnyDialog:
    """A branch table that approves every dialog, answered "OK"."""

    def match(self, **_kw: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(branch_id="ok", chosen_option="OK")


def test_a_dialog_answered_after_copy_is_pointed_at_never_presses_elsewhere(
    env: Env,
) -> None:
    import dataclasses

    # Copy's first pointerenter opens a known dialog; its OK sits over
    # another button, where the pointer rests once OK is pressed.
    site = _status_site(
        '<span id="status">Final</span>',
        "document.body.insertAdjacentHTML('beforeend', `"
        '<button id="other" style="position:fixed;left:400px;top:300px;'
        'width:80px;height:30px">Other</button><div class="modal" hidden'
        ' style="position:fixed;left:380px;top:280px;width:200px;height:80px;'
        'background:#fff;z-index:9"><span class="modal-title">Session note'
        '</span><button class="option" style="position:absolute;left:20px;'
        'top:20px;width:80px;height:30px">OK</button></div>'
        "`);"
        "let shown = false; window.copies = 0; window.others = 0;"
        "const copy = document.getElementById('copy');"
        "const modal = document.querySelector('.modal');"
        "copy.addEventListener('click', () => { window.copies++; });"
        "document.getElementById('other').onclick = () => { window.others++; };"
        "modal.querySelector('.option').onclick = () => { modal.hidden = true; };"
        "copy.onpointerenter = () => { if (!shown) { shown = true;"
        " modal.hidden = false; } };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        kernel.interrupts = InterruptState(
            table=_AnyDialog(), portal_origin="review.example"
        )
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("[window.copies, window.others]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    "attribute", ["aria-disabled", "disabled"], ids=["aria", "native"]
)
def test_a_disabled_copy_is_never_pressed(env: Env, attribute: str) -> None:
    import dataclasses

    site = _status_site(
        '<span id="status">Final</span>',
        "window.copies = 0; const copy = document.getElementById('copy');"
        "copy.addEventListener('click', () => { window.copies++; });"
        f"copy.setAttribute('{attribute}', 'true');",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_next_that_vanishes_as_the_pointer_reaches_it_never_turns_to_scrolling(
    env: Env,
) -> None:
    # Next hides on the pointer's arrival; a scroll would turn the page,
    # unasked for, to a note the pointer was never brought to Next for.
    site = _THREE_NOTES_SITE.replace(
        "show(1);</script>",
        "let hid = false; const nx = document.getElementById('next');"
        "nx.onpointerenter = () => { if (!hid) { hid = true;"
        " nx.style.display = 'none'; } };"
        "window.addEventListener('wheel', () => { if (at < 3) show(at + 1); });"
        "show(1);</script>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#title") == "Title 1"
    finally:
        context.close()


#: A 1x1 PNG that loads.
_PNG_1X1 = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    "2mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@pytest.mark.parametrize(
    "header",
    [
        # A fifth of a pixel too narrow: the ellipsis covers the last "a",
        # though the whole-pixel scroll and client widths are equal.
        '<span style="display:inline-block;font-family:monospace;'
        "width:calc(10ch - .2px);overflow:hidden;white-space:nowrap;"
        'text-overflow:ellipsis;vertical-align:top">Rivera,Ana</span>',
    ],
    ids=["fractional-ellipsis"],
)
def test_identity_text_the_screen_does_not_paint_is_never_read(
    env: Env, header: str
) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


def test_skipped_scrolled_notes_told_apart_only_by_a_hover_label_are_passed(
    env: Env,
) -> None:
    # The pointer rests on the body across the scroll: note 2's label shows
    # only once the pointer leaves the body and comes back.
    site = _status_hover_site(["In Error", "In Error", "Final"], "", scroll=True)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Stable."}]
    finally:
        context.close()


# --- Codex R19: Next shown late, spaced and transformed text, markers, -------
# --- a disabled Copy before the count, a body filling the viewport -----------


def test_a_next_shown_only_after_it_was_looked_for_is_never_pressed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    # Next shows only once next_state has found none; its first pointerenter
    # brings up note 2, which a press would turn to note 3 unread.
    site = _THREE_NOTES_SITE.replace(
        "show(1);</script>",
        "const nx = document.getElementById('next'); nx.style.display = 'none';"
        "let entered = false; nx.onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };"
        "show(1);</script>",
    )
    real = _PlaywrightPager.next_state

    def late(self: Any) -> Any:
        state = real(self)
        self.k.page.evaluate("document.getElementById('next').style.display = ''")
        return state

    monkeypatch.setattr(_PlaywrightPager, "next_state", late)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context, site, ("item", "next", "copy", "body", "header", "title"), {}
        )
        with pytest.raises(Escalation) as exc:
            _collect_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.inner_text("#title") == "Title 1"
    finally:
        context.close()


def test_a_copy_disabled_before_the_commit_is_counted_halts_with_none_sent(
    env: Env,
) -> None:
    import dataclasses

    site = _status_site(
        '<span id="status">Final</span>',
        "window.downs = 0; document.getElementById('copy')"
        ".addEventListener('pointerdown', () => { window.downs++; });",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        # The write intent is recorded; Copy is disabled meanwhile.
        kernel.before_commit = lambda: kernel.page.evaluate(
            "document.getElementById('copy').disabled = true"
        )
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
    finally:
        context.close()


def test_a_copy_disabled_between_its_press_checks_halts_with_none_sent(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from openadapt.demo_synthesis import _PlaywrightPager

    site = _status_site(
        '<span id="status">Final</span>',
        "window.downs = 0; document.getElementById('copy')"
        ".addEventListener('pointerdown', () => { window.downs++; });",
    )
    real = _PlaywrightPager._press_in_place

    def disabled_first(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Copy passed the step's check; it is disabled before the press.
        self.k.page.evaluate("document.getElementById('copy').disabled = true")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(_PlaywrightPager, "_press_in_place", disabled_first)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
    finally:
        context.close()


def test_a_committing_control_disabled_as_the_pointer_comes_halts_with_none_sent(
    env: Env,
) -> None:
    import dataclasses

    # Copy, clicked through kernel.click, disables itself on pointerenter.
    site = _status_site(
        '<span id="status">Final</span>',
        "window.downs = 0; const copy = document.getElementById('copy');"
        "copy.addEventListener('pointerdown', () => { window.downs++; });"
        "copy.onpointerenter = () => { copy.disabled = true; };",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            kernel.click("copy")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize("spaces", [" ", "  "], ids=["one-space", "two-spaces"])
def test_a_generated_status_whose_spaces_collapse_is_read_as_shown(
    env: Env, spaces: str
) -> None:
    # Layout collapses the two spaces to one, word-spaced once, in a box
    # that cuts nothing: both show "In Error" whole, and the note is
    # skipped either way.
    site = _status_site(
        f'<style>#status::after{{content:"In{spaces}Error";word-spacing:4ch}}'
        '</style><span id="status" style="font-family:monospace"></span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "header",
    [
        # Generated text with no box, wholly past the edge of a clip of a
        # size.
        '<style>.g::before{content:"Rivera, Ana"}</style><span style="display:'
        "inline-block;font-family:monospace;width:12ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top">Other Record | <span class="g"'
        ' style="display:contents"></span></span>',
        # ::before fills the clip and pushes ::after, with no box, past it.
        '<style>.g::before{content:"Other Record |"}.g::after{content:'
        '"Rivera, Ana"}</style><span style="display:inline-block;font-family:'
        "monospace;width:12ch;overflow:hidden;white-space:nowrap;vertical-align:"
        'top"><span class="g" style="display:contents"></span></span>',
        # A boxed element's ::after past its own clip.
        '<style>.h::after{content:" | Rivera, Ana"}</style><span class="h" style="'
        "display:inline-block;font-family:monospace;width:12ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top">Other Record</span>',
        # Generated text with no box, inside its clip.
        '<style>.g::before{content:"Rivera, Ana"}</style><span style="display:'
        "inline-block;font-family:monospace;width:30ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top">Other Record | <span class="g"'
        ' style="display:contents"></span></span>',
        # Generated text of a boxed element, inside its own clip.
        '<style>.h::after{content:"Rivera, Ana"}</style><span class="h" style="'
        "display:inline-block;font-family:monospace;width:30ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top">Other | </span>',
        # ::after pushes the line past the edge: the ellipsis covers the
        # last "a", which fits on its own.
        '<style>.h::after{content:"|"}</style><span class="h" style="'
        "display:inline-block;font-family:monospace;width:10ch;overflow:hidden;"
        'white-space:nowrap;text-overflow:ellipsis;vertical-align:top">'
        "Rivera,Ana</span>",
        # Generated text moved past its own clip by a relative offset.
        '<style>.h::after{content:"Rivera, Ana";position:relative;left:30ch}'
        '</style><span class="h" style="display:inline-block;font-family:'
        "monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | </span>',
        # ... below it.
        '<style>.h::after{content:"Rivera, Ana";position:relative;top:3em}'
        '</style><span class="h" style="display:inline-block;font-family:'
        "monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | </span>',
        # ... back before it, from the right.
        '<style>.h::before{content:"Rivera, Ana ";position:relative;right:40ch}'
        '</style><span class="h" style="display:inline-block;font-family:'
        "monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | </span>',
        # Generated text with no box, moved past the clip around it.
        '<style>.g::after{content:"Rivera, Ana";position:relative;left:30ch}'
        '</style><span style="display:inline-block;font-family:monospace;'
        'width:30ch;overflow:hidden;white-space:nowrap;vertical-align:top">'
        'Other | <span class="g" style="display:contents"></span></span>',
        # ... set past it absolutely.
        '<style>.g::after{content:"Rivera, Ana";position:absolute;left:30ch;'
        'top:0}</style><span style="display:inline-block;position:relative;'
        "font-family:monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # A boxed element's generated text set past its clip absolutely.
        '<style>.h::after{content:"Rivera, Ana";position:absolute;left:30ch;'
        'top:0}</style><span class="h" style="display:inline-block;position:'
        "relative;font-family:monospace;width:30ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top">Other | </span>',
        # Moved by a relative offset, still inside its clip.
        '<style>.h::after{content:"Rivera, Ana";position:relative;left:2ch}'
        '</style><span class="h" style="display:inline-block;font-family:'
        "monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | </span>',
        # Set absolutely inside the clip around it.
        '<style>.g::after{content:"Rivera, Ana";position:absolute;left:12ch;'
        'top:0}</style><span style="display:inline-block;position:relative;'
        "font-family:monospace;width:30ch;overflow:hidden;white-space:nowrap;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # Letter-spaced ::after text runs into the ellipsis, which covers its
        # last "a"; unspaced, it would fit.
        '<style>.g::after{content:"Rivera, Ana";letter-spacing:.5ch}</style>'
        '<span style="display:inline-block;font-family:monospace;width:24ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # Word-spaced ::after text does the same.
        '<style>.g::after{content:"Rivera, Ana";word-spacing:6ch}</style>'
        '<span style="display:inline-block;font-family:monospace;width:24ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # A narrow letter-spaced ::after after the name pushes its line into
        # the ellipsis, which covers the last "a"; unspaced, it would fit.
        '<style>.h::after{content:"|";font-family:serif;letter-spacing:2ch}'
        '</style><span class="h" style="display:inline-block;'
        "font-family:monospace;width:19.75ch;"
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Other | Rivera, Ana</span>',
        # An inline-block ::after moved past its clip by a transform.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'position:relative;transform:translateX(40ch)}</style><span class="h"'
        ' style="display:inline-block;font-family:monospace;width:30ch;'
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other | </span>',
        # A block ::after moved down past its clip by a transform.
        '<style>.h::after{content:"Rivera, Ana";display:block;'
        'transform:translateY(5em)}</style><span class="h"'
        ' style="display:inline-block;font-family:monospace;width:30ch;'
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other | </span>',
        # Set absolutely, with no box around it, and scaled to nothing.
        '<style>.g::after{content:"Rivera, Ana";position:absolute;left:12ch;'
        'top:0;transform:scale(0)}</style><span style="display:inline-block;'
        "position:relative;font-family:monospace;width:30ch;white-space:nowrap;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # An inline-block ::after flattened to no height.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'transform:scaleY(0)}</style><span class="h">Other | </span>',
        # A float of a boxed el moved past its clip by a transform.
        '<style>.h::after{content:"Rivera, Ana";float:right;'
        'transform:translateX(500px)}</style><span class="h"'
        ' style="display:inline-block;font-family:monospace;width:30ch;'
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other | </span>',
        # A box far wider than its text moved by 100% of its own width:
        # by its text's width, the name would still be inside.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'width:100ch;translate:100% 0}</style><span class="h"'
        ' style="display:inline-block;font-family:monospace;width:40ch;'
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other | </span>',
        # A singular matrix maps the box to a line: nothing is painted.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'transform:matrix(1,1,1,1,0,0)}</style><span class="h">Other | </span>',
        # A flex item set after a sibling wider than the row's clip (a
        # second line, where a block would go, is inside it).
        '<style>.h::after{content:"Rivera, Ana"}</style><div class="h"'
        ' style="display:flex;align-items:flex-start;width:180px;height:3em;'
        'overflow:hidden;white-space:nowrap"><span style="flex:none;'
        'width:200px">Other</span>'
        "</div>",
        # An inline-block that clips its own overflow, with no width.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'width:0;overflow:hidden}</style><span class="h">Other | </span>',
        # Letter-spaced ::after text that still fits.
        '<style>.g::after{content:"Rivera, Ana";letter-spacing:.5ch}</style>'
        '<span style="display:inline-block;font-family:monospace;width:30ch;'
        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
        'vertical-align:top">Other | <span class="g" style="display:contents">'
        "</span></span>",
        # An inline-block ::after moved by a transform, still inside its clip.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'transform:translateX(2ch)}</style><span class="h"'
        ' style="display:inline-block;font-family:monospace;width:30ch;'
        'overflow:hidden;white-space:nowrap;vertical-align:top">Other | </span>',
        # A block ::after inside its clip.
        '<style>.h::after{content:"Rivera, Ana";display:block}</style>'
        '<span class="h" style="display:inline-block;font-family:monospace;'
        'width:30ch;overflow:hidden;white-space:nowrap;vertical-align:top">'
        "Other | </span>",
        # Scaled up, not to nothing.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'transform:scale(1.2)}</style><span class="h">Other | </span>',
        # A float of a boxed el inside its clip.
        '<style>.h::after{content:"Rivera, Ana";float:right}</style>'
        '<span class="h" style="display:inline-block;font-family:monospace;'
        'width:30ch;overflow:hidden;white-space:nowrap;vertical-align:top">'
        "Other | </span>",
        # A flex item set after a narrow sibling, inside the row's clip.
        '<style>.h::after{content:"Rivera, Ana"}</style><div class="h"'
        ' style="display:flex;width:300px;overflow:hidden;white-space:nowrap">'
        '<span style="flex:none;width:60px">Other</span></div>',
        # An inline-block that clips its own overflow, wide enough.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        "width:20ch;overflow:hidden;font-family:monospace}</style>"
        '<span class="h">Other | </span>',
    ],
    ids=[
        "generated-text-past-the-clip-edge",
        "generated-after-pushed-past-the-clip",
        "boxed-generated-text-past-its-clip",
        "generated-text-inside-its-clip",
        "boxed-generated-text-inside-its-clip",
        "ellipsis-pushed-by-generated-text",
        "relative-left-past-the-clip",
        "relative-top-below-the-clip",
        "relative-right-before-the-clip",
        "relative-past-the-clip-no-box",
        "absolute-past-the-clip-no-box",
        "absolute-past-its-own-clip",
        "relative-inside-the-clip",
        "absolute-inside-the-clip-no-box",
        "letter-spaced-generated-text",
        "word-spaced-generated-text",
        "letter-spaced-generated-text-after-the-name",
        "inline-block-translated-past-its-clip",
        "block-translated-past-its-clip",
        "absolute-scaled-to-nothing-no-box",
        "inline-block-flattened",
        "float-translated-past-its-clip",
        "box-percent-translate-past-its-clip",
        "singular-matrix",
        "flex-item-after-a-wide-sibling",
        "own-overflow-no-width",
        "letter-spaced-inside",
        "inline-block-translated-inside",
        "block-inside",
        "scaled-up",
        "float-inside",
        "flex-item-after-a-narrow-sibling",
        "own-overflow-wide-enough",
    ],
)
def test_identity_text_generated_where_no_range_measures_it_halts(
    env: Env, header: str
) -> None:
    # ::before/::after text moved, cut or transformed (clipped, positioned,
    # floated, a flex item, spaced or scaled under a clip, past an ellipsis)
    # is never placed by hand: the read halts, whether the screen shows the
    # name or not, and nothing is copied.
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


_CLIP = (
    "display:inline-block;font-family:monospace;overflow:hidden;"
    "white-space:nowrap;vertical-align:top"
)


@pytest.mark.parametrize(
    ("style", "status"),
    [
        # A leading space word-spaced 4ch pushes "Error" past a 13ch clip.
        (
            '#status::after{content:" In Error";word-spacing:4ch}',
            f'<span id="status" style="{_CLIP};width:13ch"></span>',
        ),
        # A float with no room beside "Final" drops below a 20px clip.
        (
            '#status::after{content:"In Error";float:left}',
            f'<span id="status" style="{_CLIP};width:20px;height:1lh">Final</span>',
        ),
        # An inline-block margin sets it past its host's clip.
        (
            '#status::after{content:"In Error";display:inline-block;'
            "margin-inline-start:30ch}",
            f'<span id="status" style="{_CLIP};width:20ch"></span>',
        ),
        # Translated by its content box's width, past its padding: gone.
        (
            '#status::after{content:"In Error";display:inline-block;width:100px;'
            "padding-right:100px;transform-box:content-box;translate:-100%}",
            f'<span id="status" style="{_CLIP};width:200px"></span>',
        ),
        # scaleZ(0) flattens nothing on screen: "In Error" still shows.
        (
            '#status::after{content:"In Error";display:inline-block;'
            "transform:scaleZ(0)}",
            '<span id="status"></span>',
        ),
        # A flex row, a 50% gap after a 200px ::before item.
        (
            "#status{display:flex;gap:50%;width:300px;overflow:hidden}"
            '#status::before{content:"";width:200px;flex:none}'
            '#status::after{content:"In Error"}',
            '<div id="status"></div>',
        ),
        (
            "#status{display:flex;flex-direction:row-reverse;gap:50%;width:300px;"
            'overflow:hidden}#status::before{content:"";width:200px;flex:none}'
            '#status::after{content:"In Error"}',
            '<div id="status"></div>',
        ),
        # "Error" wraps to a second line a one-line clip cuts.
        (
            '#status::after{content:"In Error";display:inline-block;width:5ch}',
            f'<span id="status" style="{_CLIP};height:1lh;white-space:normal"></span>',
        ),
        # Its own ellipsis covers "Error".
        (
            '#status::after{content:"In Error";display:inline-block;width:5ch;'
            "overflow:hidden;white-space:nowrap;text-overflow:ellipsis}",
            '<span id="status"></span>',
        ),
    ],
    ids=[
        "word-spaced-past-the-clip",
        "float-below-the-clip",
        "margin-past-the-clip",
        "content-box-translate",
        "scale-z-zero",
        "flex-row-gap",
        "flex-row-reverse-gap",
        "wrapped-under-a-one-line-clip",
        "own-ellipsis",
    ],
)
def test_a_generated_status_layout_may_move_or_cut_halts(
    env: Env, style: str, status: str
) -> None:
    # Whether the screen shows "In Error" is never worked out by hand: the
    # read halts, and the note is never copied as a status it may not show.
    site = _status_site(f"<style>{style}</style>{status}")
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_skipped_scrolled_notes_whose_body_fills_the_viewport_are_passed(
    env: Env,
) -> None:
    # The pointer rests on the body across the scroll, and every point in
    # the viewport is on it: it leaves only by leaving the viewport, for
    # note 2's label to show as it comes back.
    site = _status_hover_site(["In Error", "In Error", "Final"], "", scroll=True)
    site = site.replace(
        "<style>",
        "<style>#body{position:fixed;inset:0;margin:0}"
        "#copy{position:relative;z-index:1}",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Stable."}]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("where", "html"),
    [
        # The name, as a marker string that a loaded image hides.
        (
            "header",
            '<ul style="margin:0"><li style="list-style-type:\\\'Rivera, Ana'
            f" \\';list-style-image:url({_PNG_1X1})\">Other Record</li></ul>",
        ),
        # "10 ", as a marker string a broken image leaves shown: "10 mg".
        (
            "body",
            "<ul><li style=\"list-style-type:'10 ';list-style-image:"
            'url(data:image/png;base64,AAAA)">mg</li></ul>',
        ),
        # "10.", a number a broken image leaves shown.
        (
            "body",
            '<ol start="10" style="list-style-image:url(data:image/png;base64,'
            'AAAA)"><li>mg</li></ol>',
        ),
    ],
    ids=["loaded-image-string", "broken-image-string", "broken-image-number"],
)
def test_a_marker_string_or_number_with_an_image_url_is_never_verified(
    env: Env, where: str, html: str
) -> None:
    if where == "header":
        site = _status_site(
            '<span id="status">Final</span>',
            f"document.getElementById('header').innerHTML = '{html}';",
        )
    else:
        site = _status_site('<span id="status">Final</span>', body=html)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R22: unpainted generated text, a host of no size, spaces, hidden --
# --- generated text by an ellipsis, a control that fades, disables or moves --


@pytest.mark.parametrize(
    "header",
    [
        # A ::after of no width that contains its paint: nothing shows.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;width:0;'
        'contain:paint}</style><span class="h">Other | </span>',
        # A ::after at font size 0.
        '<style>.h::after{content:"Rivera, Ana";font-size:0}</style>'
        '<span class="h">Other | </span>',
        # A ::after whose content is skipped.
        '<style>.h::after{content:"Rivera, Ana";display:inline-block;'
        'content-visibility:hidden}</style><span class="h">Other | </span>',
        # A host whose content is skipped, its box of a size.
        '<style>.h::after{content:"Rivera, Ana"}</style>Other | <span class="h"'
        ' style="display:inline-block;width:20ch;height:1em;'
        'content-visibility:hidden"></span>',
        # A ::after masked out.
        '<style>.h::after{content:"Rivera, Ana";mask-image:linear-gradient('
        "transparent,transparent);-webkit-mask-image:linear-gradient("
        'transparent,transparent)}</style><span class="h">Other | </span>',
        # The body cut down to its first 8ch: the name past them never shows.
        "<style>body{clip-path:inset(0 calc(100% - 8ch) 0 0)}.h::after{content:"
        '"Rivera, Ana"}</style><span class="h" style="font-family:monospace">'
        "Other | </span>",
        # A space set out of flow between "Other" and "Rivera", which show
        # joined: "OtherRivera, Ana".
        '<style>.h::before{content:" ";position:absolute}</style>Other<span'
        ' class="h">Rivera,</span> Ana',
    ],
    ids=[
        "contain-paint-no-width",
        "font-size-zero",
        "content-visibility-on-the-pseudo",
        "content-visibility-on-the-host",
        "masked",
        "clip-path-on-body",
        "out-of-flow-space",
    ],
)
def test_identity_text_generated_where_nothing_paints_it_halts(
    env: Env, header: str
) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_status_after_a_host_of_no_height_is_read_as_shown(env: Env) -> None:
    # "In Error" overflows a status box of no height: the note is skipped.
    site = _status_site(
        '<style>#status::after{content:"In Error"}</style>'
        '<div id="status" style="height:0"></div>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_status_moved_off_a_host_of_no_height_halts(env: Env) -> None:
    # Moved by a relative offset, "In Error" still shows: never read by hand.
    site = _status_site(
        '<style>#status::after{content:"In Error";position:relative;top:2px}'
        '</style><div id="status" style="height:0"></div>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_hidden_out_of_flow_pseudo_element_leaves_an_ellipsis_status_read(
    env: Env,
) -> None:
    # "Final" fits its ellipsis box whole; the hidden ::after, set
    # absolutely, takes no room on its line.
    site = _status_site(
        '<style>#status::after{content:"In Error";position:absolute;'
        'visibility:hidden}</style><span id="status" style="display:inline-block;'
        "position:relative;width:30ch;overflow:hidden;white-space:nowrap;"
        'text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


@pytest.mark.parametrize(
    "hover",
    [
        "copy.style.opacity = '0';",
        "copy.style.position = 'relative'; copy.style.left = '150px';",
    ],
    ids=["fades-to-nothing", "moves-away"],
)
def test_a_committing_control_that_fades_or_moves_as_the_pointer_comes_is_not_pressed(
    env: Env, hover: str
) -> None:
    import dataclasses

    site = _status_site(
        '<span id="status">Final</span>',
        "window.downs = 0; const copy = document.getElementById('copy');"
        "copy.addEventListener('pointerdown', () => { window.downs++; });"
        f"copy.onpointerenter = () => {{ {hover} }};",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        anchors = kernel.catalog.anchors
        anchors["copy"] = dataclasses.replace(anchors["copy"], commits=True)
        with pytest.raises(Escalation) as exc:
            kernel.click("copy")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_committing_row_clicked_by_its_label_disabled_as_the_pointer_comes(
    env: Env,
) -> None:
    import dataclasses

    # Row 2, of no height, is opened by its label; it sets aria-disabled
    # as the pointer reaches it.
    site = _zero_height_rows_site("height:0").replace(
        "</script>",
        "const row = document.querySelectorAll('#list .item')[1];"
        " window.opens = 0; row.addEventListener('pointerdown',"
        " () => { window.opens++; }); row.addEventListener('pointerenter',"
        " () => row.setAttribute('aria-disabled', 'true'));</script>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        kernel.timeout_ms = 2000
        anchors = kernel.catalog.anchors
        anchors["item"] = dataclasses.replace(anchors["item"], commits=True)
        with pytest.raises(Escalation) as exc:
            kernel.collect_list_and_detail(
                item_anchor="item",
                next_anchor="next",
                next_disabled_anchor="next_off",
                identity_anchor="header",
                detail_identity_anchor="dheader",
                detail_ready_anchor="title",
                back_anchor="back",
                fields={"title": "title"},
                identity={"last": "Rivera", "unit": "A12"},
            )
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
        assert kernel.commits_sent == 1
    finally:
        context.close()


# --- Codex R23: spaces on a host of no size, fixed generated text, body and ---
# --- marker containment, mask-box images, ellipsis spaces, faded pseudo -----
# --- elements, rows changed on hover, non-committing controls ---------------


def test_a_space_after_a_host_of_no_height_never_shadows_the_status(env: Env) -> None:
    # A plain space generated in an empty box of no height paints nothing:
    # the status shown is "In Error", and the note is skipped.
    site = _status_site(
        '<style>#empty{height:0}#empty::after{content:" "}</style>'
        '<div id="empty" class="status"></div><span class="status">In Error</span>'
    )
    context, kernel = _status_kernel(env, site, ".status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_fixed_generated_text_out_of_a_clipped_host_of_no_height_halts(
    env: Env,
) -> None:
    # The host's own clip is empty, but a fixed ::after escapes it: "In
    # Error" shows, set where no Range measures it.
    site = _status_site(
        '<style>#status{height:0;overflow:hidden}#status::after{content:"In Error";'
        "position:fixed;top:300px;left:0}</style>"
        '<div id="status"></div>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "header",
    [
        '<style>body{contain:paint}.h::after{content:"Rivera, Ana"}</style>'
        '<span class="h">Other | </span>',
        '<style>html{contain:paint}.h::after{content:"Rivera, Ana"}</style>'
        '<span class="h">Other | </span>',
        '<style>.h::after{content:"Rivera, Ana"}</style><div style="contain:size">'
        '<span class="h">Other | </span></div>',
        '<style>.h::after{content:"Rivera, Ana"}</style><div style="contain:layout">'
        '<span class="h">Other | </span></div>',
        # Masked out by a mask-box image; mask-image stays none.
        '<style>.h::after{content:"Rivera, Ana";-webkit-mask-box-image:'
        "linear-gradient(transparent,transparent)}</style>"
        '<span class="h">Other | </span>',
        # The name in a list marker at font size 0.
        '<style>.m::marker{content:"Rivera, Ana ";font-size:0}</style>'
        '<span class="m" style="display:list-item;list-style-position:inside">'
        "| Other</span>",
    ],
    ids=[
        "contain-paint-on-body",
        "contain-paint-on-html",
        "contain-size",
        "contain-layout",
        "mask-box-image",
        "marker-font-size-zero",
    ],
)
def test_identity_text_generated_under_containment_masks_or_markers_halts(
    env: Env, header: str
) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        f"document.getElementById('header').innerHTML = '{header}';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_hidden_in_flow_space_on_an_ellipsis_status_halts(env: Env) -> None:
    # The hidden space takes 5ch on the line: "Final" ends in the ellipsis.
    site = _status_site(
        "<style>#status{font-family:monospace;display:inline-block;width:5ch;"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        '#status::after{content:" ";display:inline-block;width:5ch;'
        'visibility:hidden}</style><span id="status">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_an_out_of_flow_pseudo_element_faded_by_an_ancestor_leaves_ellipsis_read(
    env: Env,
) -> None:
    # The ::after is set absolutely under a box at opacity 0: it takes no
    # room on the line and shows nothing, so "Final" is read whole.
    site = _status_site(
        '<style>.x::after{content:"In Error";position:absolute}</style>'
        '<span id="status" style="display:inline-block;position:relative;'
        'width:30ch;overflow:hidden;white-space:nowrap;text-overflow:ellipsis">'
        'Final<span style="opacity:0"><i class="x"></i></span></span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


@pytest.mark.parametrize(
    "hover",
    [
        "copy.style.opacity = '0';",
        "copy.style.position = 'relative'; copy.style.left = '140px';",
    ],
    ids=["fades-to-nothing", "moves-away"],
)
def test_a_control_that_fades_or_moves_as_the_pointer_comes_is_not_pressed(
    env: Env, hover: str
) -> None:
    site = _status_site(
        '<span id="status">Final</span>',
        "window.downs = 0; const copy = document.getElementById('copy');"
        "copy.addEventListener('pointerdown', () => { window.downs++; });"
        f"copy.onpointerenter = () => {{ {hover} }};",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert not kernel.catalog.spec("copy").commits
        with pytest.raises(Escalation) as exc:
            kernel.click("copy")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "hover",
    [
        # Row 2's label is moved into row 1, where it shows just the same.
        "document.querySelectorAll('#list .item')[0].appendChild(label);",
        # A Preview button comes up over the label.
        "const b = document.createElement('button'); b.textContent = 'Preview';"
        " b.style.cssText = 'position:absolute;inset:0;width:100%';"
        " b.onclick = e => { e.stopPropagation(); e.preventDefault(); };"
        " label.style.position = 'fixed'; label.appendChild(b);",
    ],
    ids=["label-moved-to-another-row", "preview-over-the-label"],
)
@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
def test_a_row_clicked_by_its_label_changed_as_the_pointer_comes_is_not_pressed(
    env: Env, hover: str, commits: bool
) -> None:
    import dataclasses

    # Row 2, of no height, is opened by its fixed label.
    site = _zero_height_rows_site(
        "height:0",
        '<span id="label" style="display:block;position:fixed;top:160px;left:300px;'
        'width:120px">Note 2</span>',
    ).replace(
        "</script>",
        "window.opened = []; const shown = window.show;"
        " window.show = n => { window.opened.push(n); shown(n); };"
        " const label = document.getElementById('label'); let done = false;"
        " label.addEventListener('pointerenter', () => { if (done) return;"
        f" done = true; {hover} }});</script>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        kernel.timeout_ms = 2000
        anchors = kernel.catalog.anchors
        anchors["item"] = dataclasses.replace(anchors["item"], commits=commits)
        with pytest.raises(Escalation) as exc:
            kernel.collect_list_and_detail(
                item_anchor="item",
                next_anchor="next",
                next_disabled_anchor="next_off",
                identity_anchor="header",
                detail_identity_anchor="dheader",
                detail_ready_anchor="title",
                back_anchor="back",
                fields={"title": "title"},
                identity={"last": "Rivera", "unit": "A12"},
            )
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opened") == [1]
        assert kernel.commits_sent == (1 if commits else 0)
    finally:
        context.close()


# --- Codex R24: the element hit before the pointer came, visible client ------
# --- rects, hidden and zero-height markers, open shadow roots, spaces in a ---
# --- scroll container --------------------------------------------------------


def _list_detail(kernel: PlaywrightAnchorKernel) -> list[dict[str, str]]:
    return kernel.collect_list_and_detail(
        item_anchor="item",
        next_anchor="next",
        next_disabled_anchor="next_off",
        identity_anchor="header",
        detail_identity_anchor="dheader",
        detail_ready_anchor="title",
        back_anchor="back",
        fields={"title": "title"},
        identity={"last": "Rivera", "unit": "A12"},
    )


#: Brought up inside the hovered element ``target``, over all of it: a
#: ``<label>`` (no control) or a Preview button; each counts its presses.
_HOVER_UP = {
    "label": "const up = document.createElement('label'); up.textContent = 'Pick';",
    "preview": "const up = document.createElement('button');"
    " up.textContent = 'Preview';",
}


def _bring_up(kind: str, target: str) -> str:
    return (
        "window.downs = 0; window.opened = []; let done = false;"
        f" {target}.addEventListener('pointerenter', () => {{ if (done) return;"
        f" done = true; {_HOVER_UP[kind]}"
        " up.style.cssText = 'position:absolute;inset:0;background:#fff';"
        " up.addEventListener('pointerdown', () => { window.downs++; });"
        " up.onclick = e => { e.stopPropagation(); e.preventDefault(); };"
        f" {target}.style.position = 'relative'; {target}.appendChild(up); }});"
    )


@pytest.mark.parametrize("kind", ["label", "preview"])
@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
@pytest.mark.parametrize(
    "row_style", ["height:0", "height:40px"], ids=["no-height", "ordinary-height"]
)
def test_a_row_whose_hover_brings_up_another_element_is_not_pressed(
    env: Env, kind: str, commits: bool, row_style: str
) -> None:
    import dataclasses

    # Row 2's label (a row of no height) or the row itself: whatever is hit
    # there as the pointer comes is not what was hit before it came.
    target = "label" if row_style == "height:0" else "row"
    site = _zero_height_rows_site(
        row_style, '<span id="label" style="display:block">Note 2</span>'
    ).replace(
        "</script>",
        "const label = document.getElementById('label');"
        " const row = label.parentElement; const shown = window.show;"
        " window.show = n => { window.opened.push(n); shown(n); };"
        + _bring_up(kind, target)
        + "</script>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        kernel.timeout_ms = 2000
        anchors = kernel.catalog.anchors
        anchors["item"] = dataclasses.replace(anchors["item"], commits=commits)
        with pytest.raises(Escalation) as exc:
            _list_detail(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.opened") == [1]
        assert kernel.commits_sent == (1 if commits else 0)
    finally:
        context.close()


@pytest.mark.parametrize("kind", ["label", "preview"])
@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
def test_a_control_whose_hover_brings_up_another_element_in_it_is_not_pressed(
    env: Env, kind: str, commits: bool
) -> None:
    import dataclasses

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<a id="open" href="#" style="display:inline-block;padding:6px"'
        ' onclick="window.opens++; return false">Open note</a><script>'
        "window.opens = 0; const open = document.getElementById('open');"
        + _bring_up(kind, "open")
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        anchors = kernel.catalog.anchors
        anchors["open"] = dataclasses.replace(anchors["open"], commits=commits)
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def test_a_row_opened_by_a_control_wrapped_in_a_span_is_pressed(env: Env) -> None:
    # Row 2, of no height, shows only its Open button, inside a plain span
    # whose middle it is: the button is what a person presses, and the press
    # reaches the row.
    context = env.browser.new_context()
    try:
        kernel = _zero_height_rows_kernel(
            context,
            "height:0",
            '<span style="display:inline-block"><button>Open</button></span>',
        )
        assert _list_detail(kernel) == [{"title": "Body 1"}, {"title": "Body 2"}]
    finally:
        context.close()


@pytest.mark.parametrize(
    "control",
    [
        # Wrapped: the middle of its box is beside the short second line.
        '<div style="width:260px;font:16px sans-serif"><a id="open" href="#"'
        ' onclick="window.opens++; return false">This is the last small word'
        "<br>x</a></div>",
        # Wider than the viewport: its middle is off screen.
        '<button id="open" style="width:2000px" onclick="window.opens++">Open</button>',
    ],
    ids=["wrapped-link", "wide-button"],
)
def test_a_control_whose_middle_is_off_it_is_pressed_where_it_shows(
    env: Env, control: str
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f"{control}<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 500, "height": 400})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def test_a_hidden_list_items_marker_string_is_never_read_as_identity(
    env: Env,
) -> None:
    # The item is hidden, so its marker is not painted: the screen shows
    # "Other" only.
    site = _status_site(
        '<span id="status">Final</span>',
        "document.getElementById('header').innerHTML = '<li style=\""
        "visibility:hidden;list-style-position:inside;"
        'list-style-type:&quot;Rivera, Ana &quot;"><span style="'
        "visibility:visible\">Other</span></li>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert kernel.page.evaluate(
            "getComputedStyle(document.querySelector('#header li')).listStyleType"
        ).startswith('"Rivera')
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_marker_status_on_an_item_of_no_height_is_read_as_shown(env: Env) -> None:
    # "In Error" shows in the marker of a list item of no height.
    site = _status_site(
        '<style>#status::marker{content:"In Error"}</style>'
        '<li id="status" style="height:0;list-style-position:inside"></li>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_hidden_in_flow_space_in_an_open_shadow_root_on_an_ellipsis_halts(
    env: Env,
) -> None:
    # The hidden space, inside an open shadow root in the status, takes 5ch
    # on the line: "Final" ends in the ellipsis.
    site = _status_site(
        '<span id="status" style="font-family:monospace;display:inline-block;'
        'width:5ch;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">'
        'Final<span id="spacer"></span></span>',
        "document.getElementById('spacer').attachShadow({mode: 'open'})"
        '.innerHTML = \'<style>b::after{content:" ";display:inline-block;'
        "width:5ch;visibility:hidden}</style><b></b>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_space_after_a_host_of_no_height_in_a_scroll_container_is_passed(
    env: Env,
) -> None:
    # A plain space generated in an empty box of no height paints nothing,
    # in a scroll container too: the status shown is "In Error".
    site = _status_site(
        '<div style="overflow:auto"><style>#empty{height:0}'
        '#empty::after{content:" "}</style><div id="empty" class="status"></div>'
        '<span class="status">In Error</span></div>'
    )
    context, kernel = _status_kernel(env, site, ".status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


# --- Codex R25: offset same-origin frames, the chain from the element hit, ---
# --- disabled controls in a control, generated boxes of no text, clipped -----
# --- controls, rows whose middle is covered ----------------------------------


#: An Open button in a frame from review.example/frame, inset by its border
#: and padding, at 220, 180 on the page; a Parent button where the frame's
#: own coordinates would land on the page.
_FRAME_DOC = (
    '<!doctype html><html><body style="margin:0"><button id="open"'
    ' style="position:absolute;left:10px;top:10px;width:80px;height:30px"'
    ' onclick="parent.opens++">Open</button><script>{}</script></body></html>'
)
_FRAMED_SITE = (
    '<!doctype html><html><body style="margin:0">'
    '<h1 id="header" style="position:absolute;left:0;top:400px">Rivera, Ana</h1>'
    '<button id="parent" style="position:absolute;left:0;top:0;width:150px;'
    'height:120px" onclick="window.parents++">Parent</button>'
    '<iframe id="frame" src="https://review.example/frame" style="position:absolute;'
    "left:200px;top:160px;width:300px;height:200px;border:7px solid #000;"
    'padding:13px"></iframe><script>window.opens = 0; window.parents = 0;</script>'
    "</body></html>"
)


@pytest.mark.parametrize("hover", ["", "moves", "covered"])
def test_a_control_in_an_offset_same_origin_frame_is_pressed_where_it_shows(
    env: Env, hover: str
) -> None:
    script = {
        "": "",
        # The frame moves aside as the pointer comes.
        "moves": "document.getElementById('open').onpointerenter = () => {"
        " parent.document.getElementById('frame').style.left = '260px'; };",
        # The page puts a cover over the frame as the pointer comes.
        "covered": "document.getElementById('open').onpointerenter = () => {"
        " const c = parent.document.createElement('div'); c.style.cssText ="
        " 'position:absolute;left:0;top:0;width:800px;height:600px';"
        " parent.document.body.appendChild(c); };",
    }[hover]
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:
        context.route(
            "https://review.example/frame",
            lambda route: route.fulfill(
                content_type="text/html", body=_FRAME_DOC.format(script)
            ),
        )
        kernel = _site_kernel(
            context,
            _FRAMED_SITE,
            ("header", "open"),
            {"open": "#frame >> internal:control=enter-frame >> #open"},
        )
        if hover:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
        assert kernel.page.evaluate("window.parents") == 0
    finally:
        context.close()


@pytest.mark.parametrize("kind", ["button", "label", "a"])
@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
def test_a_control_whose_hover_wraps_the_element_hit_is_not_pressed(
    env: Env, kind: str, commits: bool
) -> None:
    import dataclasses

    # The hover wraps the label hit before the pointer came in a new
    # element, in place: the label is still hit there, inside Open.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<a id="open" href="#" style="display:inline-block;padding:6px"'
        ' onclick="window.opens++; return false"><span id="label">Open note</span>'
        "</a><script>window.opens = 0; window.downs = 0; let done = false;"
        "const label = document.getElementById('label');"
        "document.getElementById('open').addEventListener('pointerenter', () => {"
        " if (done) return; done = true;"
        f" const up = document.createElement('{kind}'); up.style.all = 'unset';"
        " up.addEventListener('pointerdown', () => { window.downs++; });"
        " up.onclick = e => { e.stopPropagation(); e.preventDefault(); };"
        " label.replaceWith(up); up.appendChild(label); });"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        anchors = kernel.catalog.anchors
        anchors["open"] = dataclasses.replace(anchors["open"], commits=commits)
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "button",
    [
        '<button aria-disabled="true">Open</button>',
        "<button disabled>Open</button>",
        '<fieldset disabled style="display:inline;border:0;margin:0;padding:0">'
        "<button>Open</button></fieldset>",
    ],
    ids=["aria-disabled", "disabled", "disabled-fieldset"],
)
@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
def test_a_disabled_button_inside_a_control_is_not_pressed(
    env: Env, button: str, commits: bool
) -> None:
    import dataclasses

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<span id="open" style="display:inline-block">{button}</span><script>'
        "window.downs = 0; document.getElementById('open').addEventListener("
        "'pointerdown', () => { window.downs++; });</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        anchors = kernel.catalog.anchors
        anchors["open"] = dataclasses.replace(anchors["open"], commits=commits)
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("window.downs") == 0
    finally:
        context.close()


def test_a_hidden_empty_generated_box_in_an_open_shadow_root_on_an_ellipsis_halts(
    env: Env,
) -> None:
    # Empty, hidden and in flow, the box takes 5ch on the line: "Final" ends
    # in the ellipsis ("Fina…").
    site = _status_site(
        '<span id="status" style="font-family:monospace;display:inline-block;'
        'width:5ch;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">'
        'Final<span id="spacer"></span></span>',
        "document.getElementById('spacer').attachShadow({mode: 'open'})"
        '.innerHTML = \'<style>b::after{content:"";display:inline-block;'
        "width:5ch;visibility:hidden}</style><b></b>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_control_clipped_by_a_box_around_it_is_pressed_where_it_shows(
    env: Env,
) -> None:
    # A 2,000px button shows only in its 28px container's clip.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div style="width:28px;overflow:clip"><button id="open"'
        ' style="width:2000px;height:30px" onclick="window.opens++">Open</button>'
        "</div><script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 500, "height": 400})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def test_a_row_whose_middle_is_covered_is_opened_where_it_shows(env: Env) -> None:
    # A badge outside the 300px row covers its middle and its centered
    # label: the row shows, and is pressed, beside it.
    site = _zero_height_rows_site("width:300px;text-align:center").replace(
        "</script>",
        "const row = document.querySelectorAll('#list .item')[1];"
        " const r = row.getBoundingClientRect(); const badge ="
        " document.createElement('span'); badge.style.cssText ="
        " `position:absolute;left:${r.left + 100}px;top:${r.top + scrollY}px;"
        "width:100px;height:${r.height}px;background:#fcc`;"
        " document.body.appendChild(badge);</script>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        kernel.timeout_ms = 2000
        assert _list_detail(kernel) == [{"title": "Body 1"}, {"title": "Body 2"}]
    finally:
        context.close()


# --- Codex R26: transformed, faded and moving frames, the chain taken with ---
# --- the point, disabled boxes up to the root, form labels in a row, empty ---
# --- out-of-flow generated boxes, body and scaled clips ----------------------


#: Open and Other in a frame; every click in it is counted.
_COUNTED_FRAME_DOC = (
    '<!doctype html><html><body style="margin:0"><button id="open"'
    ' style="position:absolute;left:10px;top:10px;width:80px;height:30px"'
    ' onclick="parent.opens++">Open</button><button id="other"'
    ' style="position:absolute;left:190px;top:10px;width:80px;height:30px">Other'
    "</button><script>document.addEventListener('click', () => { parent.clicks++; });"
    "{}</script></body></html>"
)


def _counted_frame_site(frame_style: str, around: str = "") -> str:
    """The counted frame at 200, 160 on the page, inside a div styled
    ``around`` when given."""
    frame = (
        '<iframe id="frame" src="https://review.example/frame" style="position:'
        f'absolute;left:200px;top:160px;width:300px;height:200px;border:0;{frame_style}"'
        "></iframe>"
    )
    if around:
        frame = f'<div style="{around}">{frame}</div>'
    return (
        '<!doctype html><html><body style="margin:0">'
        '<h1 id="header" style="position:absolute;left:0;top:400px">Rivera, Ana</h1>'
        f"{frame}<script>window.opens = 0; window.clicks = 0;</script></body></html>"
    )


def _counted_frame_kernel(
    env: Env, frame_style: str, around: str = "", script: str = ""
) -> tuple[Any, PlaywrightAnchorKernel]:
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    context.route(
        "https://review.example/frame",
        lambda route: route.fulfill(
            content_type="text/html", body=_COUNTED_FRAME_DOC.replace("{}", script)
        ),
    )
    kernel = _site_kernel(
        context,
        _counted_frame_site(frame_style, around),
        ("header", "open"),
        {"open": "#frame >> internal:control=enter-frame >> #open"},
    )
    return context, kernel


@pytest.mark.parametrize(
    ("frame_style", "around"),
    [
        ("transform:scaleX(-1)", ""),
        ("rotate:180deg", ""),
        ("scale:-1 1", ""),
        ("", "transform:scaleX(-1);width:800px;height:600px"),
        ("", "translate:0 0.5px"),
        # Turned half round on a motion path: the frame keeps its size.
        ("offset-path:path('M 150 100 L 151 100');offset-rotate:180deg", ""),
    ],
    ids=[
        "reflected",
        "rotated",
        "scale-property",
        "reflected-box",
        "translated-box",
        "motion-path",
    ],
)
def test_a_control_in_a_transformed_frame_is_never_pressed(
    env: Env, frame_style: str, around: str
) -> None:
    context, kernel = _counted_frame_kernel(env, frame_style, around)
    try:
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("frame_style", "around", "script"),
    [
        ("opacity:0", "", ""),
        ("", "opacity:0", ""),
        ("", "filter:opacity(0)", ""),
        # The frame fades as the pointer comes.
        (
            "",
            "",
            "document.getElementById('open').onpointerenter = () => {"
            " parent.document.getElementById('frame').style.opacity = '0'; };",
        ),
    ],
    ids=["frame", "box-around-frame", "filtered-box", "fades-on-hover"],
)
def test_a_control_in_a_frame_at_opacity_0_is_never_pressed(
    env: Env, frame_style: str, around: str, script: str
) -> None:
    context, kernel = _counted_frame_kernel(env, frame_style, around, script)
    try:
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


def test_a_control_in_a_plain_frame_is_pressed(env: Env) -> None:
    context, kernel = _counted_frame_kernel(env, "")
    try:
        kernel.click("open")
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [1, 1]
    finally:
        context.close()


def test_frames_moving_opposite_ways_as_the_pointer_comes_press_nothing(
    env: Env,
) -> None:
    # The outer frame moves 10px right and the inner one 10px left in it:
    # the point on the page is the same, each frame's move is not.
    inner = (
        '<!doctype html><html><body style="margin:0"><button id="open"'
        ' style="position:absolute;left:10px;top:10px;width:80px;height:30px"'
        ' onclick="parent.parent.opens++">Open</button><script>'
        "document.getElementById('open').onpointerenter = () => {"
        " const o = parent.parent.document.getElementById('outer');"
        " o.style.left = '210px';"
        " parent.document.getElementById('inner').style.left = '30px'; };"
        "</script></body></html>"
    )
    outer = (
        '<!doctype html><html><body style="margin:0"><iframe id="inner"'
        ' src="https://review.example/inner" style="position:absolute;left:40px;'
        'top:20px;width:200px;height:100px;border:0"></iframe></body></html>'
    )
    site = (
        '<!doctype html><html><body style="margin:0">'
        '<h1 id="header" style="position:absolute;left:0;top:400px">Rivera, Ana</h1>'
        '<iframe id="outer" src="https://review.example/outer" style="position:'
        'absolute;left:200px;top:160px;width:400px;height:200px;border:0"></iframe>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:

        def serve(body: str) -> Any:
            return lambda route: route.fulfill(content_type="text/html", body=body)

        context.route("https://review.example/outer", serve(outer))
        context.route("https://review.example/inner", serve(inner))
        kernel = _site_kernel(
            context,
            site,
            ("header", "open"),
            {
                "open": "#outer >> internal:control=enter-frame >> #inner"
                " >> internal:control=enter-frame >> #open"
            },
        )
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


#: Wraps the element at the middle of the page's Open label in a Preview
#: button that counts its presses and stops them there.
_WRAP_IN_PREVIEW = (
    "() => { const label = document.getElementById('label');"
    " const up = document.createElement('button'); up.style.all = 'unset';"
    " up.onclick = e => { window.previews++; e.stopPropagation();"
    " e.preventDefault(); }; label.replaceWith(up); up.appendChild(label); }"
)


def test_a_page_changed_after_the_point_is_found_is_not_pressed(env: Env) -> None:
    # The page wraps the label hit in a Preview button right after the
    # point on it is found: the elements from it up to Open, taken with the
    # point, are another chain once the pointer comes.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<a id="open" href="#" style="display:inline-block;padding:6px"'
        ' onclick="window.opens++; return false"><span id="label">Open note</span>'
        "</a><script>window.opens = 0; window.previews = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        lock_on = kernel._lock_on

        def changed_first(handle: Any, at: Any, *rest: Any) -> Any:
            kernel.page.evaluate(_WRAP_IN_PREVIEW)
            return lock_on(handle, at, *rest)

        kernel._lock_on = changed_first  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("[window.opens, window.previews]") == [0, 0]
    finally:
        context.close()


def test_a_list_changed_after_the_row_point_is_found_opens_nothing(env: Env) -> None:
    # The list wraps the second row's label in a Preview button right after
    # the point on it is found, in the same task as the elements up to the
    # row: the row is never opened, Preview never pressed.
    site = _zero_height_rows_site(
        "text-align:center", '<span id="label">Note 2</span>'
    ).replace("<script>", "<script>window.previews = 0;")
    context = env.browser.new_context()
    try:
        kernel = _zero_height_rows_kernel_for(context, site)
        lock_on = kernel._lock_on

        def changed_first(handle: Any, at: Any, *rest: Any) -> Any:
            if at[2].evaluate("e => !!e.closest('#label')"):
                kernel.page.evaluate(_WRAP_IN_PREVIEW)
            return lock_on(handle, at, *rest)

        kernel._lock_on = changed_first  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            _list_detail(kernel)
        assert kernel.page.evaluate("window.previews") == 0
        assert exc.value.code == "STALE_PAGE"
        title = kernel.page.evaluate("document.getElementById('title').textContent")
        assert title in ("", "Body 1")
    finally:
        context.close()


def _zero_height_rows_kernel_for(context: Any, site: str) -> PlaywrightAnchorKernel:
    kernel = _site_kernel(
        context,
        site,
        ("item", "next", "next_off", "header", "dheader", "title", "back"),
        {
            "item": "#list .item",
            "next": "#next:not([disabled])",
            "next_off": "#next[disabled]",
            "dheader": ".dhdr",
            "header": ".hdr",
        },
    )
    kernel.timeout_ms = 2000
    return kernel


@pytest.mark.parametrize("commits", [True, False], ids=["committing", "plain"])
def test_a_control_in_a_disabled_box_whose_hover_clears_it_is_never_hovered(
    env: Env, commits: bool
) -> None:
    import dataclasses

    # The box around Open is aria-disabled until the pointer enters it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="box" aria-disabled="true" style="display:inline-block">'
        '<span id="open" style="display:inline-block;padding:6px">Open</span></div>'
        "<script>window.downs = 0; window.enters = 0;"
        "const box = document.getElementById('box');"
        "box.addEventListener('pointerenter', () => { window.enters++;"
        " box.removeAttribute('aria-disabled'); });"
        "box.addEventListener('pointerdown', () => { window.downs++; });"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        anchors = kernel.catalog.anchors
        anchors["open"] = dataclasses.replace(anchors["open"], commits=commits)
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.commits_sent == 0
        assert kernel.page.evaluate("[window.enters, window.downs]") == [0, 0]
    finally:
        context.close()


def test_a_control_in_a_frame_in_a_disabled_box_is_never_hovered(env: Env) -> None:
    context, kernel = _counted_frame_kernel(env, "", "", "")
    try:
        kernel.page.evaluate(
            "document.getElementById('frame').parentElement"
            ".setAttribute('aria-disabled', 'true')"
        )
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


def test_a_disabled_copy_control_whose_hover_enables_it_is_never_hovered(
    env: Env,
) -> None:
    # Copy's button is aria-disabled until the pointer enters it: the pager
    # never brings the pointer onto it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item"><span id="status">Final</span><div class="wrap">'
        '<pre id="body">Body A</pre><span id="copy" style="display:inline-block">'
        '<button id="inner" aria-disabled="true">Copy</button></span></div></div>'
        '<button id="next" disabled>Next</button><script>'
        "window.copies = 0; window.enters = 0;"
        "const inner = document.getElementById('inner');"
        "inner.addEventListener('pointerenter', () => { window.enters++;"
        " inner.removeAttribute('aria-disabled'); });"
        "inner.onclick = () => { window.copies++; navigator.clipboard"
        ".writeText(document.getElementById('body').innerText); };"
        "</script></body></html>"
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


def test_a_row_shown_only_beside_a_badge_and_a_checkbox_label_is_not_toggled(
    env: Env,
) -> None:
    # A badge covers the row's left 200px, its middle included; the rest is
    # the label of a checkbox: pressing it would toggle the box, not open
    # the row.
    label = (
        '<span style="display:block"><span style="display:inline-block;'
        'width:200px">Note 2</span><label id="pick-label" style="display:'
        'inline-block;width:100px">Done <input type="checkbox" id="pick"'
        ' onclick="event.stopPropagation()"></label></span>'
    )
    site = _zero_height_rows_site("width:300px", label).replace(
        "</script>",
        "const row = document.querySelectorAll('#list .item')[1];"
        " const r = row.getBoundingClientRect(); const badge ="
        " document.createElement('span'); badge.style.cssText ="
        " `position:absolute;left:${r.left}px;top:${r.top + scrollY}px;"
        "width:200px;height:${r.height}px;background:#fcc`;"
        " document.body.appendChild(badge);</script>",
    )
    context = env.browser.new_context()
    try:
        kernel = _zero_height_rows_kernel_for(context, site)
        with pytest.raises(Escalation) as exc:
            _list_detail(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("document.getElementById('pick').checked") is False
    finally:
        context.close()


@pytest.mark.parametrize("position", ["absolute", "fixed"])
def test_an_empty_out_of_flow_generated_box_leaves_an_ellipsis_status_read(
    env: Env, position: str
) -> None:
    # "Final" fits its ellipsis box whole; the empty ::after, set out of
    # flow, takes no room on its line.
    site = _status_site(
        f'<style>#status::after{{content:"";position:{position};left:0;top:0;'
        'width:4px;height:4px}</style><span id="status" style="display:'
        "inline-block;position:relative;width:30ch;overflow:hidden;"
        'white-space:nowrap;text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


@pytest.mark.parametrize(
    "site",
    [
        # The body is the 28px clip (the root's overflow is not visible, so
        # the body's is its own).
        '<!doctype html><html style="overflow:hidden"><body style="margin:0;'
        'width:28px;overflow:clip"><h1 id="header" style="font-size:8px;'
        'white-space:nowrap">Rivera, Ana</h1><button id="open" style="width:2000px;'
        'height:30px;padding:0" onclick="window.opens++">Open</button>'
        "<script>window.opens = 0;</script></body></html>",
        '<!doctype html><html><body style="margin:0;width:28px;contain:paint">'
        '<h1 id="header" style="font-size:8px;white-space:nowrap">Rivera, Ana</h1>'
        '<button id="open" style="width:2000px;height:30px;padding:0"'
        ' onclick="window.opens++">Open</button>'
        "<script>window.opens = 0;</script></body></html>",
        # A clip scaled to half, its 40px border shown 20px wide.
        '<!doctype html><html><body style="margin:0"><h1 id="header">Rivera, Ana'
        '</h1><div style="transform:scale(0.5);transform-origin:0 0;width:60px;'
        'border:40px solid #000;overflow:clip"><button id="open" style="'
        'width:2000px;height:60px;padding:0" onclick="window.opens++">Open'
        "</button></div><script>window.opens = 0;</script></body></html>",
        # Layout or style containment on the body or the root keeps the
        # body's overflow its own: the body is the 28px clip.
        '<!doctype html><html><body style="margin:0;width:28px;overflow:clip;'
        'contain:layout"><h1 id="header" style="font-size:8px;white-space:nowrap">'
        'Rivera, Ana</h1><button id="open" style="width:2000px;height:30px;'
        'padding:0" onclick="window.opens++">Open</button>'
        "<script>window.opens = 0;</script></body></html>",
        '<!doctype html><html style="contain:style"><body style="margin:0;'
        'width:28px;overflow:clip"><h1 id="header" style="font-size:8px;'
        'white-space:nowrap">Rivera, Ana</h1><button id="open" style="'
        'width:2000px;height:30px;padding:0" onclick="window.opens++">Open'
        "</button><script>window.opens = 0;</script></body></html>",
        # A clip reflected and scaled to half: its 80px left border shows,
        # 40px wide, on its right.
        '<!doctype html><html><body style="margin:0"><h1 id="header">Rivera, Ana'
        '</h1><div style="transform:scale(-0.5,0.5);transform-origin:0 0;'
        "margin-left:300px;width:20px;border-left:80px solid #000;overflow:clip"
        '"><button id="open" style="width:2000px;height:60px;padding:0"'
        ' onclick="window.opens++">Open</button></div><script>window.opens = 0;'
        "</script></body></html>",
    ],
    ids=[
        "body-overflow",
        "body-contain-paint",
        "scaled-bordered-box",
        "body-contain-layout",
        "root-contain-style",
        "reflected-bordered-box",
    ],
)
def test_a_control_clipped_by_the_body_or_a_scaled_box_is_pressed_where_it_shows(
    env: Env, site: str
) -> None:
    context = env.browser.new_context(viewport={"width": 500, "height": 400})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


# --- Codex R27: closed shadow roots, labels, painted pseudos, hidden frames -----


def _closed_shadow_frame_kernel(
    env: Env, wrapper: str
) -> tuple[Any, PlaywrightAnchorKernel]:
    """The counted frame slotted, at 200, 160 on the page, into a closed
    shadow root whose wrapper around the slot is styled, then attributed,
    by ``wrapper`` (``style;attributes``)."""
    style, attributes = wrapper.split(";", 1)
    site = (
        '<!doctype html><html><body style="margin:0">'
        '<h1 id="header" style="position:absolute;left:0;top:400px">Rivera, Ana</h1>'
        '<div id="host"><iframe id="frame" src="https://review.example/frame"'
        ' style="display:block;width:300px;height:200px;border:0"></iframe></div>'
        "<script>window.opens = 0; window.clicks = 0;"
        " document.getElementById('host').attachShadow({mode: 'closed'}).innerHTML"
        " = '<div style=\"position:absolute;left:200px;top:160px;width:300px;"
        f"height:200px;{style}\" {attributes}><slot></slot></div>';</script>"
        "</body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    context.route(
        "https://review.example/frame",
        lambda route: route.fulfill(
            content_type="text/html", body=_COUNTED_FRAME_DOC.replace("{}", "")
        ),
    )
    kernel = _site_kernel(
        context,
        site,
        ("header", "open"),
        {"open": "#frame >> internal:control=enter-frame >> #open"},
    )
    return context, kernel


@pytest.mark.parametrize(
    ("wrapper", "pressed"),
    [
        (";", True),
        ("transform:scaleX(-1);", False),
        ("opacity:0;", False),
        ("filter:opacity(0);", False),
        (';aria-disabled="true"', False),
        (";inert", False),
    ],
    ids=["plain", "reflected", "faded", "filtered", "aria-disabled", "inert"],
)
def test_a_control_in_a_frame_slotted_into_a_closed_shadow_root(
    env: Env, wrapper: str, pressed: bool
) -> None:
    # The wrapper is out of reach of the page's own scripts: Chromium's
    # layout and DOM tree see it.
    context, kernel = _closed_shadow_frame_kernel(env, wrapper)
    try:
        if pressed:
            kernel.click("open")
            assert kernel.page.evaluate("[window.opens, window.clicks]") == [1, 1]
            return
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


def test_a_control_in_a_frame_not_displayed_halts_at_once(env: Env) -> None:
    context, kernel = _counted_frame_kernel(env, "display:none")
    try:
        kernel.timeout_ms = 2000
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


def test_a_disabled_copy_at_the_bodys_middle_is_never_hovered(env: Env) -> None:
    # Copy sits on the middle of the body, aria-disabled until the pointer
    # enters it: bringing the pointer onto the body would bring it there.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item"><span id="status">Final</span><div id="body"'
        ' style="position:relative;width:200px;height:60px">Body A'
        '<span id="copy" style="position:absolute;left:70px;top:15px">'
        '<button id="inner" aria-disabled="true">Copy</button></span></div></div>'
        '<button id="next" disabled>Next</button><script>'
        "window.copies = 0; window.enters = 0;"
        "const inner = document.getElementById('inner');"
        "inner.addEventListener('pointerenter', () => { window.enters++;"
        " inner.removeAttribute('aria-disabled'); });"
        "inner.onclick = () => { window.copies++; navigator.clipboard"
        ".writeText('Body A'); };</script></body></html>"
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


_NOTE_1_ROW = (
    '<a class="item" href="#" style="display:block"'
    ' onclick="show(1); return false">Note 1</a>'
)


@pytest.mark.parametrize(
    "row",
    [
        '<label class="item" for="pick" style="display:block" onclick="show(1)">'
        "Note 1</label>",
        '<label for="pick" style="display:block"><span class="item"'
        ' style="display:block" onclick="show(1)">Note 1</span></label>',
        # The label takes its checkbox only as the pointer comes.
        '<label class="item" style="display:block" onclick="show(1)"'
        " onpointerenter=\"this.htmlFor = 'pick'\">Note 1</label>",
    ],
    ids=["row-is-label", "row-in-label", "label-on-hover"],
)
def test_a_row_that_is_a_checkbox_label_is_not_toggled(env: Env, row: str) -> None:
    site = (
        _zero_height_rows_site("")
        .replace(_NOTE_1_ROW, row)
        .replace(
            '<div id="detail"', '<input type="checkbox" id="pick"><div id="detail"'
        )
    )
    context = env.browser.new_context()
    try:
        kernel = _zero_height_rows_kernel_for(context, site)
        with pytest.raises(Escalation) as exc:
            _list_detail(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("document.getElementById('pick').checked") is False
    finally:
        context.close()


@pytest.mark.parametrize(
    ("cells", "opened"),
    [
        ('<td><label for="pick">Rivera, Ana</label></td>', False),
        (
            '<td style="width:300px">Rivera, Ana</td><td style="width:60px">'
            '<label for="pick">Pick</label></td>',
            True,
        ),
    ],
    ids=["label-fills-row", "label-in-a-side-cell"],
)
def test_a_table_row_is_clicked_never_through_a_checkbox_label(
    env: Env, cells: str, opened: bool
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results" style="border-collapse:collapse"><tbody>'
        f'<tr onclick="window.opens++">{cells}</tr></tbody></table>'
        '<input type="checkbox" id="pick"><script>window.opens = 0;</script>'
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        if opened:
            kernel.click_row("results", 0)
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click_row("results", 0)
            assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == int(opened)
        assert kernel.page.evaluate("document.getElementById('pick').checked") is False
    finally:
        context.close()


def test_a_control_in_its_own_label_is_pressed(env: Env) -> None:
    # Pressing a checkbox through the label it sits in presses that checkbox.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<label>Done <input type="checkbox" id="open"></label></body></html>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("document.getElementById('open').checked") is True
    finally:
        context.close()


def test_an_opaque_empty_out_of_flow_box_over_an_ellipsis_status_halts(
    env: Env,
) -> None:
    # The empty ::after, set out of flow, paints white over all of "Final".
    site = _status_site(
        '<style>#status::after{content:"";position:absolute;inset:0;'
        'background:#fff}</style><span id="status" style="display:inline-block;'
        "position:relative;width:30ch;overflow:hidden;white-space:nowrap;"
        'text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_button_in_a_disabled_fieldsets_first_legend_is_pressed(env: Env) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<fieldset disabled><legend><button id="open" onclick="window.opens++">'
        "Open</button></legend><button>Other</button></fieldset>"
        "<script>window.opens = 0;</script></body></html>"
    )
    # The browser lets it take a press; the click waits for it as the
    # Playwright installed reads it: enabled from 1.52, disabled before
    # (1.44: any legend of a disabled fieldset), where nothing is pressed.
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.timeout_ms = 1500
        enabled = kernel.page.locator("#open").is_enabled()
        assert enabled is _pw_at_installed((1, 52))
        if enabled:
            kernel.click("open")
        else:
            with pytest.raises(Exception):  # noqa: B017 - the enabled wait times out
                kernel.click("open")
        assert kernel.page.evaluate("window.opens") == (1 if enabled else 0)
    finally:
        context.close()


def _pw_at_installed(at: tuple[int, int]) -> bool:
    from openadapt import demo_synthesis as ds

    return ds._pw_at(ds._installed_playwright(), at)


# --- Codex R28: one rule per check for every caller -------------------------


@pytest.mark.parametrize(
    ("label", "opened"),
    [
        (
            '<label for="pick" style="display:inline-block;width:300px">'
            "Open record</label>",
            True,
        ),
        # The label takes the checkbox beside it only as the pointer comes.
        (
            '<label style="display:inline-block;width:300px"'
            " onpointerenter=\"this.htmlFor = 'pick'\">Open record</label>",
            False,
        ),
    ],
    ids=["label-for", "label-for-on-hover"],
)
def test_a_row_is_never_clicked_through_a_label_for_a_checkbox_in_it(
    env: Env, label: str, opened: bool
) -> None:
    # The checkbox sits in the row clicked, beside its label: pressing the
    # label toggles it and runs the row's handler twice. The row is pressed
    # off the label, or, the label taking the box only on hover, not at all.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results" style="border-collapse:collapse"><tbody>'
        f'<tr onclick="window.opens++"><td style="width:400px">{label}'
        '<input type="checkbox" id="pick"></td></tr></tbody></table>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        if opened:
            kernel.click_row("results", 0)
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click_row("results", 0)
            assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == int(opened)
        assert kernel.page.evaluate("document.getElementById('pick').checked") is False
    finally:
        context.close()


def test_status_text_past_a_contained_body_clip_is_not_read(env: Env) -> None:
    # The body clips as its own box (contain keeps its overflow from the
    # viewport): only "In Error" shows, and the note is skipped.
    site = _status_site(
        "<style>body{position:relative;width:220px;overflow:clip;contain:layout}"
        '</style><span id="status">In Error<span style="position:absolute;'
        'left:250px">Draft</span></span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_status_text_slotted_into_a_faded_closed_shadow_wrapper_is_not_read(
    env: Env,
) -> None:
    # "Draft" renders in a closed shadow root's slot, inside a wrapper at
    # opacity 0 the page's scripts cannot see: only "In Error" shows.
    site = _status_site(
        '<span id="status">In Error<span id="host"><span>Draft</span></span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'}).innerHTML"
        " = '<span style=\"opacity:0\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_an_empty_out_of_flow_box_painted_by_its_padding_halts(env: Env) -> None:
    # Of no content width, its padding paints white over all of "Final".
    site = _status_site(
        '<style>#status::after{content:"";position:absolute;left:0;top:0;width:0;'
        'height:100%;padding-right:40ch;background:white}</style><span id="status"'
        ' style="display:inline-block;position:relative;width:30ch;overflow:hidden;'
        'white-space:nowrap;text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_an_empty_out_of_flow_box_with_a_transparent_border_is_read(
    env: Env,
) -> None:
    # Its border paints nothing: "Final" shows, and the note is copied.
    site = _status_site(
        '<style>#status::after{content:"";position:absolute;inset:0;'
        'border:1px solid transparent}</style><span id="status"'
        ' style="display:inline-block;position:relative;width:30ch;overflow:hidden;'
        'white-space:nowrap;text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


def _body_copy_site(status: str, above: str = "") -> str:
    """One note whose Copy sits on the middle of its body, aria-disabled
    until the pointer enters it; ``above`` comes before the note."""
    return (
        f'<!doctype html><html><body>{above}<h1 id="header">Rivera, Ana</h1>'
        f'<div id="item"><span id="status">{status}</span><div id="body"'
        ' style="position:relative;width:200px;height:60px">Body A'
        '<span id="copy" style="position:absolute;left:70px;top:15px">'
        '<button id="inner" aria-disabled="true">Copy</button></span></div></div>'
        '<button id="next" disabled>Next</button><script>'
        "window.copies = 0; window.enters = 0;"
        "const inner = document.getElementById('inner');"
        "inner.addEventListener('pointerenter', () => { window.enters++;"
        " inner.removeAttribute('aria-disabled'); });"
        "inner.onclick = () => { window.copies++; navigator.clipboard"
        ".writeText('Body A'); };</script></body></html>"
    )


def test_a_disabled_copy_below_the_viewport_is_never_hovered(env: Env) -> None:
    # Copy has no point in view before the pointer comes: a hover over the
    # body would scroll it there and enter it.
    site = _body_copy_site("Final", '<div style="height:1000px"></div>')
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


def test_a_skipped_note_never_hovers_its_disabled_copy(env: Env) -> None:
    # In error, the note is skipped: its body is not hovered onto a Copy
    # that is disabled until the pointer enters it.
    context, kernel = _status_kernel(env, _body_copy_site("In Error"), "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("attributes", "pressed"),
    [("", True), ('aria-disabled="true"', False), ("inert", False)],
    ids=["plain", "aria-disabled", "inert"],
)
def test_a_page_control_slotted_into_a_closed_shadow_root(
    env: Env, attributes: str, pressed: bool
) -> None:
    # The section around the slot is out of reach of the page's scripts.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="host"><button id="open" onclick="window.opens++">Open</button>'
        "</div><script>window.opens = 0; document.getElementById('host')"
        ".attachShadow({mode: 'closed'}).innerHTML ="
        f" '<section {attributes}><slot></slot></section>';</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if pressed:
            kernel.click("open")
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == int(pressed)
    finally:
        context.close()


def test_a_frame_removed_as_the_pointer_comes_halts_stale(env: Env) -> None:
    context, kernel = _counted_frame_kernel(
        env,
        "",
        script="document.getElementById('open').addEventListener('pointerenter',"
        " () => window.frameElement.remove());",
    )
    try:
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.clicks]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("style", "pressed"),
    [
        ("filter:opacity(0)", False),
        ("filter:opacity(0%) blur(1px)", False),
        ("filter:grayscale(1)", True),
    ],
    ids=["opacity-0", "opacity-0-percent", "grayscale"],
)
def test_a_page_control_filtered_to_nothing_is_never_pressed(
    env: Env, style: str, pressed: bool
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<button id="open" style="{style}" onclick="window.opens++">Open</button>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if pressed:
            kernel.click("open")
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == int(pressed)
    finally:
        context.close()


def test_a_control_in_a_turned_clip_is_pressed_in_its_padding_box(env: Env) -> None:
    # The clip, turned a quarter round, shows the control only in its
    # 14x42 padding box, 98..140 by 490..504 on the page; its 400px border
    # covers the rest of its box.
    site = (
        '<!doctype html><html><body style="margin:0"><h1 id="header"'
        ' style="position:absolute;left:300px;top:0">Rivera, Ana</h1>'
        '<div style="position:absolute;left:140px;top:90px;width:14px;height:42px;'
        "border-left:400px solid #345;overflow:clip;transform:rotate(90deg);"
        'transform-origin:0 0"><button id="open" style="position:relative;'
        'left:-600px;width:2000px;height:42px" onclick="window.opens++;'
        ' window.at = [event.clientX, event.clientY]">Open</button></div>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
        x, y = kernel.page.evaluate("window.at")
        assert 98 <= x <= 140 and 490 <= y <= 504
    finally:
        context.close()


# --- Codex R29: the same check before and after the pointer, for every caller


def test_a_row_whose_text_changes_case_as_the_pointer_comes_is_not_clicked(
    env: Env,
) -> None:
    # "aB12" turns "Ab12" in place as the pointer enters: another record,
    # though every element under the pointer is the one there before.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td id="cell" style="width:300px">aB12</td></tr></tbody></table><script>'
        "window.opens = 0; const cell = document.getElementById('cell');"
        "cell.parentElement.addEventListener('pointerenter', () => {"
        " cell.firstChild.data = 'Ab12'; });</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click_row("results", 0)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def test_a_list_item_whose_text_changes_case_as_the_pointer_comes_is_not_opened(
    env: Env,
) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item" style="width:300px" onclick="window.opens++">Note aB12</div>'
        "<script>window.opens = 0; const item = document.getElementById('item');"
        "item.addEventListener('pointerenter', () => {"
        " item.firstChild.data = 'Note Ab12'; });</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "item"), {})
        pager = _PlaywrightListDetailPager(kernel, item_anchor="item")
        with pytest.raises(Escalation) as exc:
            pager.open_item(0)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def _closed_button_site(script: str, button: str = "<button>Open</button>") -> str:
    """An inline-block host ``#open`` whose closed shadow root holds
    ``button``; ``script`` runs with ``host``, ``root`` and the counters."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0; window.previews = 0; window.enters = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        f"root.innerHTML = '{button}';"
        "root.firstChild.onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => window.enters++);"
        f"{script}</script></body></html>"
    )


def test_a_button_replaced_inside_a_closed_shadow_root_on_hover_is_not_pressed(
    env: Env,
) -> None:
    # Preview takes Open's place as the pointer enters: the page's scripts
    # hit the host either way; DevTools hits another button.
    site = _closed_button_site(
        "host.addEventListener('pointerenter', () => {"
        " const b = document.createElement('button'); b.textContent = 'Preview';"
        " b.onclick = () => window.previews++;"
        " root.replaceChild(b, root.firstChild); }, {once: true});"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.previews]") == [0, 0]
    finally:
        context.close()


def test_a_disabled_button_in_a_closed_shadow_root_is_never_hovered(
    env: Env,
) -> None:
    # Disabled until the pointer enters: never brought near, never pressed.
    site = _closed_button_site(
        "host.addEventListener('pointerenter', () =>"
        " root.firstChild.removeAttribute('disabled'));",
        "<button disabled>Open</button>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.opens]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("status", "script"),
    [
        (
            '<span id="status">In Error<span style="filter:opacity(0)">Draft</span></span>',
            "",
        ),
        (
            '<span id="status">In Error<span id="host">Draft</span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            ".innerHTML = '<span style=\"opacity:0\"><slot></slot></span>';",
        ),
        (
            "<style>body{position:relative;width:250px;contain:paint}</style>"
            '<span id="status">In Error<span style="position:absolute;left:270px">'
            "Draft</span></span>",
            "",
        ),
    ],
    ids=["filter-opacity-0", "bare-text-in-faded-closed-slot", "contain-paint-body"],
)
def test_hidden_status_suffix_is_not_read(env: Env, status: str, script: str) -> None:
    # Only "In Error" shows: the note is skipped, never copied.
    context, kernel = _status_kernel(env, _status_site(status, script), "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_generated_status_text_past_a_clipping_body_halts(env: Env) -> None:
    # "Draft" is ::after text of a box set past the body, which clips as its
    # own box (the root's overflow is not the viewport's): never read.
    site = _status_site(
        "<style>html{overflow:auto}body{overflow:clip;width:250px;position:relative}"
        '#sfx::after{content:"Draft"}</style><span id="status">In Error<span'
        ' id="sfx" style="position:absolute;left:270px"></span></span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def _wide_copy_site(status: str) -> str:
    # Copy's box is 125px wide, its button 50px: Copy's own middle is off
    # the button, the body's middle on it.
    return (
        _body_copy_site(status)
        .replace('left:70px;top:15px">', 'left:70px;top:15px;width:125px">')
        .replace('aria-disabled="true">', 'aria-disabled="true" style="width:50px">')
    )


def _closed_copy_site(status: str) -> str:
    # Copy's button slots into a closed shadow root's aria-disabled box,
    # cleared as the pointer enters the button.
    return (
        _body_copy_site(status)
        .replace(' aria-disabled="true">', ">")
        .replace(
            "inner.removeAttribute('aria-disabled');",
            "copyRoot.firstChild.removeAttribute('aria-disabled');",
        )
        .replace(
            "window.copies = 0; window.enters = 0;",
            "window.copies = 0; window.enters = 0;"
            " const copyRoot = document.getElementById('copy')"
            ".attachShadow({mode: 'closed'});"
            " copyRoot.innerHTML = '<span aria-disabled=\"true\"><slot></slot></span>';",
        )
    )


@pytest.mark.parametrize(
    ("site", "skipped"),
    [
        (_wide_copy_site("In Error"), True),
        (_closed_copy_site("In Error"), True),
        (_closed_copy_site("Final"), False),
    ],
    ids=["wide-copy-skipped", "closed-copy-skipped", "closed-copy-final"],
)
def test_a_disabled_copy_is_never_entered_by_the_body_hover(
    env: Env, site: str, skipped: bool
) -> None:
    context, kernel = _status_kernel(env, site, "#status")
    try:
        if skipped:
            assert _collect_with_status(kernel) == []
        else:
            with pytest.raises(Escalation) as exc:
                _collect_with_status(kernel)
            assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


def test_a_row_is_clicked_beside_a_checkbox_in_its_middle(env: Env) -> None:
    # The checkbox, in its label, sits in the middle of a 300px cell: the
    # row is pressed in the free space beside it, the box left unchecked.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;text-align:center"><label for="pick">'
        '<input type="checkbox" id="pick"></label></td></tr></tbody></table>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
        assert kernel.page.evaluate("document.getElementById('pick').checked") is False
    finally:
        context.close()


@pytest.mark.parametrize(
    "paint",
    [
        "width:0;height:0;box-shadow:0 0 0 200px white",
        "border:20px solid transparent;"
        "border-image:linear-gradient(white,white) 1 fill",
        # Codex R30: no size, no border, painted only by its outset.
        "width:0;height:0;border-image:linear-gradient(white,white) 0 fill / 0 / 60px",
    ],
    ids=["spread-shadow", "border-image-fill", "border-image-outset"],
)
def test_an_empty_out_of_flow_box_painting_past_its_size_halts(
    env: Env, paint: str
) -> None:
    # Of no size, or with a transparent border, it still paints white over
    # "Final": where the text shows cannot be told.
    site = _status_site(
        f'<style>#status::after{{content:"";position:absolute;left:0;top:0;{paint}}}'
        '</style><span id="status" style="display:inline-block;position:relative;'
        'width:30ch;overflow:hidden;white-space:nowrap;text-overflow:ellipsis">'
        "Final</span>"
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_control_filtered_to_nothing_until_hovered_is_never_hovered(
    env: Env,
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<button id="open" style="filter:opacity(0)" onclick="window.opens++"'
        " onpointerenter=\"window.enters++; this.style.filter = 'none'\">Open"
        "</button><script>window.opens = 0; window.enters = 0;</script>"
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.opens]") == [0, 0]
    finally:
        context.close()


def test_a_list_item_in_a_turned_clip_is_opened_in_its_padding_box(
    env: Env,
) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    # The turned-clip control of the click test, opened as a list item: the
    # same padding box, 98..140 by 490..504 on the page.
    site = (
        '<!doctype html><html><body style="margin:0"><h1 id="header"'
        ' style="position:absolute;left:300px;top:0">Rivera, Ana</h1>'
        '<div style="position:absolute;left:140px;top:90px;width:14px;height:42px;'
        "border-left:400px solid #345;overflow:clip;transform:rotate(90deg);"
        'transform-origin:0 0"><button id="open" style="position:relative;'
        'left:-600px;width:2000px;height:42px" onclick="window.opens++;'
        ' window.at = [event.clientX, event.clientY]">Open</button></div>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _PlaywrightListDetailPager(kernel, item_anchor="open").open_item(0)
        assert kernel.page.evaluate("window.opens") == 1
        x, y = kernel.page.evaluate("window.at")
        assert 98 <= x <= 140 and 490 <= y <= 504
    finally:
        context.close()


# --- Codex R30: text kept in place, closed controls in rows, unknown filters -


def test_a_closed_shadow_button_whose_text_changes_on_hover_is_not_pressed(
    env: Env,
) -> None:
    # "Open" turns "Preview" in place as the pointer enters: the same
    # button node, another control.
    site = _closed_button_site(
        "host.addEventListener('pointerenter', () => {"
        " root.firstChild.textContent = 'Preview'; }, {once: true});"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def test_a_row_is_clicked_beside_a_checkbox_in_a_closed_shadow_root(env: Env) -> None:
    # The page's scripts hit only the host in the middle of the cell;
    # DevTools hits the checkbox inside it: the row is pressed beside it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;height:40px;text-align:center">'
        '<span id="host" style="display:inline-block"></span></td></tr></tbody>'
        "</table><script>window.opens = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        "root.innerHTML = '<input type=\"checkbox\">';"
        "window.box = root.firstChild;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
        assert kernel.page.evaluate("window.box.checked") is False
    finally:
        context.close()


_PASS_FILTER = (
    '<svg width="0" height="0" style="position:absolute"><filter id="pass">'
    "<feComponentTransfer/></filter></svg>"
)


@pytest.mark.parametrize(
    ("status", "script"),
    [
        (
            _PASS_FILTER
            + '<span id="status" style="filter:url(#pass)">In Error</span>',
            "",
        ),
        (
            _PASS_FILTER
            + '<span id="status">In Error<span id="host">Draft</span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            '.innerHTML = \'<span style="display:inline-block;filter:url(#pass)">'
            "<slot></slot></span>';",
        ),
    ],
    ids=["status-url-filter", "closed-slot-url-filter"],
)
def test_status_under_a_url_filter_halts(env: Env, status: str, script: str) -> None:
    # A url() filter may hide or show the status: neither read nor left out.
    context, kernel = _status_kernel(env, _status_site(status, script), "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    ("status", "script"),
    [
        (
            '<style>#status::after{content:"Draft";display:inline-block;'
            'filter:opacity(0)}</style><span id="status">In Error</span>',
            "",
        ),
        (
            '<span id="status">In Error<span id="host"><span>Draft</span></span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            '.innerHTML = \'<span style="display:inline-block;filter:opacity(0)">'
            "<slot></slot></span>';",
        ),
        (
            '<span id="status">In Error<span id="host">Draft</span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            ".innerHTML = '<span style=\"display:inline-block;contain:paint;"
            "width:0\"><slot></slot></span>';",
        ),
        (
            "<style>html{position:relative;width:250px;contain:paint}</style>"
            '<span id="status">In Error<span style="position:absolute;left:270px">'
            "Draft</span></span>",
            "",
        ),
        (
            '<span id="status">In Error <span style="display:inline-block;'
            "position:relative;width:120px;height:30px;overflow:clip;"
            'transform:rotate(45deg)"><span style="position:absolute;left:121px;'
            'top:4px;white-space:nowrap">Draft</span></span></span>',
            "",
        ),
    ],
    ids=[
        "generated-filter-opacity-0",
        "element-in-filtered-closed-slot",
        "text-in-zero-width-closed-clip",
        "contain-paint-root",
        "past-a-turned-clip",
    ],
)
def test_hidden_status_suffix_is_not_read_r30(
    env: Env, status: str, script: str
) -> None:
    # Only "In Error" shows: the note is skipped, never copied.
    context, kernel = _status_kernel(env, _status_site(status, script), "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_the_body_point_is_checked_after_the_pointer_leaves(env: Env) -> None:
    # Leaving to the corner brings up a button over the note, disabled
    # until the pointer enters it: the body is never entered through it.
    site = _status_site(
        '<span id="status">In Error</span><button id="cover" aria-disabled="true"'
        ' style="display:none;position:absolute;left:0;top:0;width:100%;'
        'height:100%"></button>',
        "document.getElementById('item').style.position = 'relative';"
        "window.enters = 0; const cover = document.getElementById('cover');"
        "document.addEventListener('mousemove', e => {"
        " if (e.clientX < 2 && e.clientY < 2) cover.style.display = 'block'; });"
        "cover.addEventListener('pointerenter', () => { window.enters++;"
        " cover.removeAttribute('aria-disabled'); });",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("[window.enters, window.copies]") == [0, 0]
    finally:
        context.close()


def test_a_row_is_clicked_beside_a_control_with_several_role_tokens(
    env: Env,
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;height:40px;text-align:center">'
        '<span role="checkbox switch" style="display:inline-block;width:20px;'
        'height:20px;background:#345" onclick="event.stopPropagation();'
        ' window.toggles++"></span></td></tr></tbody></table>'
        "<script>window.opens = 0; window.toggles = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("[window.opens, window.toggles]") == [1, 0]
    finally:
        context.close()


def test_a_list_item_is_opened_beside_a_switch_in_its_middle(env: Env) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item" style="position:relative;width:300px;height:40px"'
        ' onclick="window.opens++">Note 1<span role="switch"'
        ' style="position:absolute;left:140px;top:10px;width:20px;height:20px;'
        'background:#345" onclick="event.stopPropagation(); window.toggles++">'
        "</span></div><script>window.opens = 0; window.toggles = 0;</script>"
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "item"), {})
        _PlaywrightListDetailPager(kernel, item_anchor="item").open_item(0)
        assert kernel.page.evaluate("[window.opens, window.toggles]") == [1, 0]
    finally:
        context.close()


def test_a_control_wrapping_its_own_button_is_pressed(env: Env) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<span id="open" style="display:inline-block"><button'
        ' onclick="window.opens++">Open</button></span>'
        "<script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


# --- Codex R31: closed clips, closed controls in rows, hover checks ----------


@pytest.mark.parametrize(
    ("status", "script", "expected"),
    [
        # Of no width inside its 4px borders: the slotted "Draft" paints
        # nothing, so only "In Error" shows and the note is skipped.
        (
            '<span id="status">In Error<span id="host">Draft</span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            ".innerHTML = '<span style=\"display:inline-block;contain:paint;"
            "width:0;border:4px solid black\"><slot></slot></span>';",
            [],
        ),
        # Of no height but clipped only across: " Error" overflows it
        # downward and shows, so the status reads "In Error".
        (
            '<span id="status">In<span id="host"> Error</span></span>',
            "document.getElementById('host').attachShadow({mode: 'closed'})"
            ".innerHTML = '<span style=\"display:inline-block;height:0;"
            "overflow-x:clip\"><slot></slot></span>';",
            [],
        ),
    ],
    ids=["zero-padding-box-inside-borders", "clipped-on-the-other-axis"],
)
def test_a_closed_clip_hides_only_on_an_axis_it_clips_to_nothing(
    env: Env, status: str, script: str, expected: list[dict[str, str]]
) -> None:
    context, kernel = _status_kernel(env, _status_site(status, script), "#status")
    try:
        assert _collect_with_status(kernel) == expected
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_closed_button_renamed_while_the_pointer_is_on_its_icon_is_not_pressed(
    env: Env,
) -> None:
    # The pointer comes to rest on the "+" icon in the middle; "Open" beside
    # it turns "Preview": the control under the pointer is another.
    site = _closed_button_site(
        "host.addEventListener('pointerenter', () => {"
        " root.firstChild.firstChild.textContent = 'Preview'; }, {once: true});",
        button='<button style="position:relative;width:120px;height:40px;padding:0">'
        '<span>Open</span><span style="position:absolute;left:40px;top:0;'
        'width:40px;height:40px">+</span></button>',
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.opens]") == [1, 0]
    finally:
        context.close()


def test_a_list_item_is_opened_beside_a_closed_switch_in_its_middle(env: Env) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item" style="position:relative;width:300px;height:40px"'
        ' onclick="window.opens++">Note 1<span id="host" style="position:absolute;'
        'left:140px;top:10px;width:20px;height:20px"></span></div><script>'
        "window.opens = 0; window.toggles = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        'root.innerHTML = \'<span role="switch" style="display:block;width:20px;'
        "height:20px;background:#345\"></span>';"
        "root.firstChild.onclick = e => { e.stopPropagation(); window.toggles++; };"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "item"), {})
        _PlaywrightListDetailPager(kernel, item_anchor="item").open_item(0)
        assert kernel.page.evaluate("[window.opens, window.toggles]") == [1, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    "inner",
    [
        '<label for="cb">Box</label><input id="cb" type="checkbox" hidden>',
        '<input type="checkbox" disabled>',
    ],
    ids=["label-for-a-checkbox", "disabled-checkbox"],
)
def test_a_row_is_clicked_beside_a_closed_label_or_disabled_checkbox(
    env: Env, inner: str
) -> None:
    # DevTools hits a label that toggles the box, or a disabled box, in
    # the middle of the cell: the row is pressed beside it, once.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;height:40px;text-align:center">'
        '<span id="host" style="display:inline-block"></span></td></tr></tbody>'
        "</table><script>window.opens = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        f"root.innerHTML = '{inner}';"
        "window.box = root.querySelector('input');</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
        assert kernel.page.evaluate("window.box.checked") is False
    finally:
        context.close()


def test_a_dialog_option_renamed_as_the_pointer_comes_is_not_pressed(
    env: Env,
) -> None:
    # "Continue" turns "Dismiss" on pointerenter: the press would answer
    # Dismiss.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div class="modal"><span class="modal-title">Save the changes?</span>'
        '<button class="option" style="width:120px;height:40px">Continue</button>'
        "</div><script>window.presses = [];"
        "const b = document.querySelector('.option');"
        "b.addEventListener('pointerenter', () => { b.textContent = 'Dismiss'; });"
        "b.onclick = () => window.presses.push(b.textContent);"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_copy_is_checked_after_the_pointer_leaves_the_body(env: Env) -> None:
    # Leaving to the corner disables Copy; entering the body enables it
    # again: Copy is checked as leaving left it, never pressed.
    site = _status_site(
        '<span id="status">Final</span>',
        "const copy = document.getElementById('copy');"
        "document.addEventListener('mousemove', e => {"
        " if (e.clientX < 2 && e.clientY < 2) copy.disabled = true; });"
        "document.getElementById('body').addEventListener('pointerenter',"
        " () => { copy.disabled = false; });",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        with pytest.raises(Escalation) as exc:
            _collect_with_status(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_glyph_under_a_narrow_turned_clip_is_read(env: Env) -> None:
    from openadapt.demo_synthesis import _RENDERED_JS

    # An 8px strip turned 45deg crosses the middle of the 60px glyph: no
    # point of a 3x3 grid on the glyph is in it, yet it paints.
    site = (
        '<!doctype html><html><head><meta charset="utf-8"></head>'
        '<body style="margin:40px"><h1 id="header">Rivera,'
        ' Ana</h1><span id="status">X<span style="display:inline-block;'
        "position:relative;width:8px;height:70px;overflow:clip;"
        'transform:rotate(45deg)"><span style="position:absolute;left:-10px;'
        'top:0;font:60px monospace;color:red">█</span></span></span>'
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "status"), {})
        text = kernel.page.locator("#status").evaluate(_RENDERED_JS)
        assert "█" in text
    finally:
        context.close()


@pytest.mark.parametrize(
    "script",
    [
        # An empty host elsewhere whose closed wrapper is url()-filtered.
        "const h = document.createElement('span'); document.body.append(h);"
        "h.attachShadow({mode: 'closed'}).innerHTML ="
        " '<div style=\"filter:url(#pass)\"><slot></slot></div>';",
        # One with text, outside everything read.
        "const h = document.createElement('span'); h.textContent = 'Other';"
        " document.body.append(h); h.attachShadow({mode: 'closed'}).innerHTML ="
        " '<div style=\"filter:url(#pass)\"><slot></slot></div>';",
    ],
    ids=["empty-slot", "unread-slot"],
)
def test_a_url_filter_in_an_unrelated_closed_root_leaves_the_status_read(
    env: Env, script: str
) -> None:
    site = _status_site(_PASS_FILTER + '<span id="status">Ready</span>', script)
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
        assert kernel.page.evaluate("window.copies") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    "after",
    [
        'content:"In Error";position:absolute;filter:opacity(0)',
        'content:"";position:absolute;inset:0;background:white;filter:opacity(0)',
        'content:"";position:absolute;left:0;top:0;width:0;height:0;'
        "border-image:linear-gradient(white,white) 0 fill / 0 / 0",
    ],
    ids=["text-filtered-to-nothing", "box-filtered-to-nothing", "zero-outset"],
)
def test_an_out_of_flow_pseudo_element_that_paints_nothing_leaves_status_read(
    env: Env, after: str
) -> None:
    # "Final" fits its ellipsis box whole; the ::after, set absolutely,
    # paints nothing (filtered to opacity 0, or a border image set past no
    # side of a box of no size).
    site = _status_site(
        f'<style>#status::after{{{after}}}</style><span id="status" style="'
        "display:inline-block;position:relative;width:30ch;overflow:hidden;"
        'white-space:nowrap;text-overflow:ellipsis">Final</span>'
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
    finally:
        context.close()


# --- Codex R32: dialog prompt, slotted switch, shown text, clips, rows -------


def test_a_dialog_retitled_as_the_pointer_comes_is_not_answered(env: Env) -> None:
    # "Continue" was approved for "Save changes?"; on pointerenter the
    # dialog turns "Discard changes?", its button unchanged.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div class="modal"><span class="modal-title">Save changes?</span>'
        '<button class="option" style="width:120px;height:40px">Continue</button>'
        "</div><script>window.presses = [];"
        "const b = document.querySelector('.option');"
        "b.addEventListener('pointerenter', () => {"
        " document.querySelector('.modal-title').textContent = 'Discard changes?';"
        " });"
        "b.onclick = () => window.presses.push("
        "document.querySelector('.modal-title').textContent);"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_list_item_is_opened_beside_a_closed_switch_around_a_slotted_icon(
    env: Env,
) -> None:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    # The "+" is light DOM, slotted into a closed root's switch: a press on
    # it toggles the switch, so the row is opened beside it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="item" style="position:relative;width:300px;height:40px"'
        ' onclick="window.opens++">Note 1<span id="host" style="position:absolute;'
        'left:140px;top:10px;width:20px;height:20px"><b style="display:block;'
        'width:20px;height:20px">+</b></span></div><script>'
        "window.opens = 0; window.toggles = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        'root.innerHTML = \'<span role="switch" style="display:block;width:20px;'
        "height:20px\"><slot></slot></span>';"
        "root.firstChild.onclick = e => { e.stopPropagation(); window.toggles++; };"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "item"), {})
        _PlaywrightListDetailPager(kernel, item_anchor="item").open_item(0)
        assert kernel.page.evaluate("[window.opens, window.toggles]") == [1, 0]
    finally:
        context.close()


def test_a_closed_button_showing_a_hidden_label_on_hover_is_not_pressed(
    env: Env,
) -> None:
    # "Open" and a hidden "Preview" trade places as the pointer comes to
    # rest on the "+" icon: both are in the button all along, laid out in
    # the same place; only the one shown changes.
    site = _closed_button_site(
        "host.addEventListener('pointerenter', () => {"
        " const [o, p] = root.firstChild.children;"
        " o.hidden = true; p.hidden = false; }, {once: true});",
        button='<button style="position:relative;width:120px;height:40px;padding:0">'
        '<span style="position:absolute;left:0;top:0">Open</span>'
        '<span hidden style="position:absolute;left:0;top:0">Preview</span>'
        '<span style="position:absolute;left:40px;top:0;width:40px;height:40px">'
        "+</span></button>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.opens]") == [1, 0]
    finally:
        context.close()


def test_slotted_text_set_wholly_outside_a_closed_clip_is_not_read(env: Env) -> None:
    # "Draft" is set 80px right of a 12px clip: it paints nothing, so only
    # "In Error" shows and the note is skipped.
    site = _status_site(
        '<span id="status">In Error<span id="host"><span style="position:relative;'
        'left:80px">Draft</span></span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'})"
        ".innerHTML = '<span style=\"display:inline-block;width:12px;"
        "overflow:clip\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_text_outside_a_turned_one_axis_clip_is_not_read(env: Env) -> None:
    # The box clips across only, and is turned 90deg: its clipped axis runs
    # down the screen, and "Draft", set 40px along it, paints nothing.
    site = _status_site(
        '<span id="status">In Error<span style="display:inline-block;width:20px;'
        "height:28px;overflow-x:clip;overflow-y:visible;transform:rotate(90deg);"
        'white-space:nowrap"><span style="position:relative;left:40px">Draft'
        "</span></span></span>"
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "inner",
    [
        '<span role="switch" aria-disabled="true">Box</span>',
        "<fieldset disabled><button>Box</button></fieldset>",
    ],
    ids=["aria-disabled-switch", "button-in-disabled-fieldset"],
)
def test_a_row_is_clicked_beside_a_disabled_closed_control(
    env: Env, inner: str
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;height:40px;text-align:center">'
        '<span id="host" style="display:inline-block"></span></td></tr></tbody>'
        "</table><script>window.opens = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        f"root.innerHTML = '{inner}';</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


# --- Codex R33: probed dialog, shown dialog text, closed clips, scroll digest --


_DIALOG_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div class="modal">{titles}'
    '<button class="option" style="width:120px;height:40px">Continue</button>'
    "</div><script>window.presses = [];"
    "const b = document.querySelector('.option');"
    "b.onclick = () => window.presses.push([...document.querySelectorAll("
    "'.modal-title')].filter(t => !t.hidden).map(t => t.textContent).join());"
    "{script}</script></body></html>"
)


def test_a_dialog_retitled_after_its_probe_is_not_answered(env: Env) -> None:
    # "Continue" was approved for "Save changes?", as probed; the dialog
    # then turns "Discard changes?" before the answer.
    site = _DIALOG_SITE.format(
        titles='<span class="modal-title">Save changes?</span>', script=""
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        kernel.page.evaluate(
            "document.querySelector('.modal-title').textContent = 'Discard changes?'"
        )
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "DIALOG_CHANGED"
        # The approval went with that answer: none is left to press.
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "OPTION_MISSING"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_dialog_trading_hidden_titles_on_hover_is_not_answered(env: Env) -> None:
    # Both titles are in the dialog all along; the pointer's arrival hides
    # "Save changes?" and shows "Discard changes?".
    site = _DIALOG_SITE.format(
        titles='<span class="modal-title">Save changes?</span>'
        '<span class="modal-title" hidden>Discard changes?</span>',
        script="b.addEventListener('pointerenter', () => {"
        " const [s, d] = document.querySelectorAll('.modal-title');"
        " s.hidden = true; d.hidden = false; });",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.text() == "Save changes? Continue"
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_closed_button_whose_generated_label_changes_on_hover_is_not_pressed(
    env: Env,
) -> None:
    # The button's only label is its ::before text: "Open" turns "Preview"
    # as the pointer comes, every node and box in place.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0; window.enters = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{width:120px;height:40px;padding:0}"
        'button::before{content:"Open"}button.on::before{content:"Preview"}'
        "</style><button></button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => { window.enters++;"
        " b.className = 'on'; }, {once: true});</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.enters, window.opens]") == [1, 0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("slotted", "clip"),
    [
        # A 5px wrapper inside the 12px clip holds "Draft", set 80px right.
        (
            '<span style="display:inline-block;width:5px"><span style="'
            'position:relative;left:80px">Draft</span></span>',
            "display:inline-block;width:12px;overflow:clip",
        ),
        # The clip is turned a quarter round and clips across only: its
        # clipped axis runs down the screen, and "Draft" is set 80px along it.
        (
            '<span style="position:relative;left:80px">Draft</span>',
            "display:inline-block;width:12px;height:28px;overflow-x:clip;"
            "overflow-y:visible;transform:rotate(90deg);white-space:nowrap",
        ),
        # Codex R34: "Draft" set absolutely 80px right in a relative 5px
        # wrapper inside the clip: its containing block is in the clip.
        (
            '<span style="position:relative;display:inline-block;width:5px;'
            'height:10px"><span style="position:absolute;left:80px">Draft</span>'
            "</span>",
            "display:inline-block;width:12px;overflow:clip",
        ),
        # Codex R34: turned 35 degrees, the clip keeps a strip "Draft" lies
        # past, 14px along the clipped axis; its bounds on screen cross it.
        (
            '<span style="position:relative;left:14px">Draft</span>',
            "display:inline-block;width:12px;height:28px;overflow-x:clip;"
            "overflow-y:visible;transform:rotate(35deg);white-space:nowrap",
        ),
        # Codex R35: a wrapper that holds absolute boxes by another CSS
        # trigger than its position (will-change, a backdrop filter) keeps
        # "Draft" inside the clip alike.
        *(
            (
                f'<span style="{holder};display:inline-block;width:5px;'
                'height:10px"><span style="position:absolute;left:80px">Draft'
                "</span></span>",
                "display:inline-block;width:12px;overflow:clip",
            )
            for holder in (
                "will-change:transform",
                "will-change:position",
                "backdrop-filter:blur(1px)",
            )
        ),
    ],
    ids=[
        "slotted-wrapper",
        "turned-one-axis",
        "positioned-in-wrapper",
        "turned-35-degrees",
        "will-change-wrapper",
        "will-change-position-wrapper",
        "backdrop-filter-wrapper",
    ],
)
def test_slotted_text_a_closed_clip_cuts_away_is_not_read(
    env: Env, slotted: str, clip: str
) -> None:
    site = _status_site(
        f'<span id="status">In Error<span id="host">{slotted}</span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'})"
        f".innerHTML = '<span style=\"{clip}\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    ("swap", "width"),
    [(True, 120), (False, 120), (True, 400)],
    ids=["swapped", "held", "both-shown-swapped"],
)
def test_a_closed_button_whose_clipped_generated_labels_swap_is_not_pressed(
    env: Env, swap: bool, width: int
) -> None:
    # Codex R34: "Open" in ::before shows; "Preview" in ::after is set
    # outside the 120px button, which clips it. The pointer's arrival swaps
    # them: both strings are in the button throughout. In a 400px button
    # both show, and swapped they read "Preview Open".
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        f"root.innerHTML = '<style>button{{position:relative;width:{width}px;"
        "height:40px;padding:0;overflow:hidden}button::before,button::after"
        "{position:absolute;top:10px}"
        'button::before{content:"Open";left:10px}'
        'button::after{content:"Preview";left:200px}'
        "button.on::before{left:200px}button.on::after{left:10px}"
        "</style><button></button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => { b.className = 'on'; },"
            " {once: true});"
            if swap
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if swap:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def test_a_slotted_text_node_a_closed_clip_cuts_short_reads_what_shows(
    env: Env,
) -> None:
    # Codex R34: one text node, "In Error Draft", cut to its first 8
    # monospace characters: the status shown is "In Error".
    site = _status_site(
        '<span id="status"><span id="host">In Error Draft</span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'})"
        ".innerHTML = '<span style=\"display:inline-block;width:8ch;overflow:clip;"
        "white-space:nowrap;font-family:monospace\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_a_scroll_that_turns_only_a_status_beside_the_item_reads_the_next(
    env: Env,
) -> None:
    # The status sits outside the item; Next never shows. The scroll turns
    # "In Error" to "Final", the body and Copy alike: another note.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<span id="status">In Error</span><div id="item"><div class="wrap">'
        '<pre id="body">Body A</pre><button id="copy">Copy</button></div></div>'
        '<button id="next" style="display:none">Next</button><script>'
        "window.copies = 0; document.getElementById('copy').onclick = () => {"
        " window.copies++; navigator.clipboard"
        ".writeText(document.getElementById('body').innerText); };"
        "window.addEventListener('wheel', () => {"
        " document.getElementById('status').textContent = 'Final'; });"
        "</script></body></html>"
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        assert _collect_with_status(kernel) == [{"text": "Body A"}]
        assert kernel.page.evaluate("window.copies") == 1
    finally:
        context.close()


def test_a_control_in_a_turned_one_axis_clip_is_pressed_in_its_strip(
    env: Env,
) -> None:
    # The clip, turned a quarter round, clips across only: the control
    # shows in the strip 490..504 down the page, all 42px of it across.
    site = (
        '<!doctype html><html><body style="margin:0"><h1 id="header"'
        ' style="position:absolute;left:300px;top:0">Rivera, Ana</h1>'
        '<div style="position:absolute;left:140px;top:90px;width:14px;height:42px;'
        "border-left:400px solid #345;overflow-x:clip;overflow-y:visible;"
        'transform:rotate(90deg);transform-origin:0 0"><button id="open"'
        ' style="position:relative;left:-600px;width:2000px;height:42px"'
        ' onclick="window.opens++; window.at = [event.clientX, event.clientY]">'
        "Open</button></div><script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
        x, y = kernel.page.evaluate("window.at")
        assert 98 <= x <= 140 and 490 <= y <= 504
    finally:
        context.close()


def test_a_row_is_clicked_beside_a_transformed_disabled_closed_switch(
    env: Env,
) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="results"><tbody><tr onclick="window.opens++">'
        '<td style="width:300px;height:40px;text-align:center">'
        '<span id="host" style="display:inline-block"></span></td></tr></tbody>'
        "</table><script>window.opens = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'closed'});"
        'root.innerHTML = \'<span role="switch" aria-disabled="true" style="'
        "display:inline-block;transform:translateZ(0)\">Box</span>';"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


# --- Codex R34: dialogs read as drawn, closed clips, scroll ends, Flow 4.2 ----


def _modal_site(modal: str, script: str = "") -> str:
    """A dialog ``modal``; each press records the pressed button's id."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<div class="modal">{modal}</div><script>window.presses = [];'
        "for (const b of document.querySelectorAll('button')) b.onclick ="
        f" () => window.presses.push(b.id);{script}</script></body></html>"
    )


def test_the_option_pressed_is_the_one_that_renders_the_answer(env: Env) -> None:
    # Both buttons hold "Continue"; the first renders "Do not Continue".
    site = _modal_site(
        '<style>.no::before{content:"Do not "}</style>'
        '<span class="modal-title">Save changes?</span>'
        '<button id="no" class="option no">Continue</button> '
        '<button id="yes" class="option">Continue</button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Do not Continue", "Continue"]
        kernel.choose_modal_option("Continue")
        assert kernel.page.evaluate("window.presses") == ["yes"]
    finally:
        context.close()


#: "Copy Final to Draft" in the DOM, drawn "Copy Draft to Final" by flex
#: ``order``; the pointer's arrival on Continue drops the order.
_REORDERED_DIALOG = _modal_site(
    '<span class="modal-title" style="display:inline-flex;gap:6px">'
    '<span style="order:1">Copy</span><span class="w" style="order:4">Final</span>'
    '<span style="order:3">to</span><span class="w" style="order:2">Draft</span>'
    '</span> <button id="go" class="option">Continue</button>',
    "document.getElementById('go').addEventListener('pointerenter', () => {"
    " for (const w of document.querySelectorAll('.w')) w.style.order = 0; });",
)


def test_a_dialog_whose_words_trade_places_on_hover_is_not_answered(
    env: Env,
) -> None:
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, _REORDERED_DIALOG, ("header",), {})
        snap = kernel.probe_modal()
        # Read as drawn, not in the DOM's order.
        assert snap is not None and snap.text() == "Copy Draft to Final Continue"
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_dialog_whose_option_turns_prompt_text_on_hover_is_not_answered(
    env: Env,
) -> None:
    # "Cancel" stops being an option as the pointer comes: its words stay.
    site = _modal_site(
        '<span class="modal-title">Save changes?</span>'
        '<button id="cancel" class="option">Cancel</button> '
        '<button id="go" class="option">Continue</button>',
        "document.getElementById('go').addEventListener('pointerenter', () => {"
        " document.getElementById('cancel').className = 'modal-title'; });",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        with pytest.raises(Escalation) as exc:
            kernel.choose_modal_option("Continue")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_display_contents_dialog_warning_is_read(env: Env) -> None:
    site = _modal_site(
        '<span class="modal-title">Save changes?</span> '
        '<span class="modal-title" style="display:contents">Also discard changes?'
        '</span> <button id="go" class="option">Continue</button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None
        assert snap.text() == "Save changes? Also discard changes? Continue"
        assert all(w.width > 1 and w.height > 1 for w in snap.words)
    finally:
        context.close()


def test_a_dialog_is_probed_and_answered_with_flow_4_2_ocr_words(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # openadapt-flow 4.2.0, which the launcher locks, has a six-field
    # OcrWord with no ``interactive``.
    import dataclasses

    import openadapt_flow.pixel_prepare_card as card

    @dataclasses.dataclass(frozen=True)
    class OcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0

    monkeypatch.setattr(card, "OcrWord", OcrWord)
    site = _modal_site(
        '<span class="modal-title">Save changes?</span> '
        '<button id="go" class="option">Continue</button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and all(isinstance(w, OcrWord) for w in snap.words)
        assert [(w.text, w.interactive) for w in snap.words] == [
            ("Save changes?", False),
            ("Continue", True),
        ]
        kernel.choose_modal_option("Continue")
        assert kernel.page.evaluate("window.presses") == ["go"]
    finally:
        context.close()


def _scroll_site(script: str, extra: str = "") -> str:
    """One note in scroll mode (Next never shows); ``script`` runs on each
    wheel turn."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'{extra}<div id="item"><pre id="body">Body A</pre>'
        '<button id="copy">Copy</button></div>'
        '<button id="next" style="display:none">Next</button><script>'
        "window.copies = 0; document.getElementById('copy').onclick = () => {"
        " window.copies++; navigator.clipboard"
        ".writeText(document.getElementById('body').innerText); };"
        f"window.addEventListener('wheel', () => {{ {script} }});"
        "</script></body></html>"
    )


def _scroll_pager(env: Env, site: str, **extra: str) -> tuple[Any, Any]:
    from openadapt.demo_synthesis import _PlaywrightPager

    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    ids = ("item", "next", "copy", "body", "header", *extra.values())
    kernel = _site_kernel(context, site, ids, {})
    pager = _PlaywrightPager(
        kernel,
        item_anchor="item",
        next_anchor="next",
        copy_anchor="copy",
        body_anchor="body",
        identity_anchor="header",
        fields={},
        **extra,
    )
    return context, pager


def _paged(pager: Any, max_pages: int) -> list[dict[str, str]]:
    from openadapt.demo_synthesis import collect_paginated

    return collect_paginated(
        pager,
        identity={"last": "Rivera", "first": "Ana"},
        max_pages=max_pages,
        settle_polls=10,
    )


def test_an_item_beside_the_empty_marker_past_the_bound_halts(env: Env) -> None:
    # The probe scroll past the one page allowed brings up "Body B" with
    # the empty marker beside it: page 2 is there, never read.
    site = _scroll_site(
        "document.getElementById('body').textContent = 'Body B';"
        " document.getElementById('empty').hidden = false;",
        '<p id="empty" hidden>No notes</p>',
    )
    context, pager = _scroll_pager(env, site, empty_anchor="empty")
    try:
        with pytest.raises(Escalation) as exc:
            _paged(pager, 1)
        assert exc.value.code == "LOOP_GUARD_EXCEEDED"
    finally:
        context.close()


def test_a_scroll_that_turns_only_the_header_is_another_record(env: Env) -> None:
    site = _scroll_site("document.getElementById('header').textContent = 'Lopez, Ben';")
    context, pager = _scroll_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            _paged(pager, 5)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


_COUNTED_ROW_STYLE = (
    "<style>body{counter-reset:id}.item{counter-increment:id}"
    ".item::before{content:counter(id)}</style>"
)


def test_no_page_allowed_halts_on_a_counted_item_unread(env: Env) -> None:
    site = _scroll_site("").replace("<body>", "<body>" + _COUNTED_ROW_STYLE)
    site = site.replace('<div id="item">', '<div id="item" class="item">')
    context, pager = _scroll_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            _paged(pager, 0)
        assert exc.value.code == "LOOP_GUARD_EXCEEDED"
        assert pager.k.page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_no_page_allowed_opens_no_counted_list_row(env: Env) -> None:
    from openadapt.demo_synthesis import (
        _PlaywrightListDetailPager,
        collect_list_and_detail,
    )

    site = _FADED_ROW_SITE.replace("<body>", "<body>" + _COUNTED_ROW_STYLE)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "next_off", "header", "dheader", "title", "back"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "next_off": "#next[disabled]",
                "dheader": ".dhdr",
                "header": ".hdr",
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="next_off",
            identity_anchor="header",
            detail_identity_anchor="dheader",
            detail_ready_anchor="title",
            back_anchor="back",
            fields={"title": "title"},
        )
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager, identity={"last": "Rivera", "unit": "A12"}, max_pages=0
            )
        assert exc.value.code == "LOOP_GUARD_EXCEEDED"
        assert kernel.page.evaluate("document.getElementById('detail').hidden")
    finally:
        context.close()


def test_a_control_in_a_diagonal_one_axis_clip_is_pressed_in_its_strip(
    env: Env,
) -> None:
    # Turned 35 degrees and clipped across only, the 16x100 clip leaves a
    # narrow diagonal strip of the 1400px button: points spread over the
    # button's bounds all miss it.
    site = (
        '<!doctype html><html><body style="margin:0"><h1 id="header"'
        ' style="position:absolute;left:420px;top:0">Rivera, Ana</h1>'
        '<div style="position:absolute;left:170px;top:40px;width:16px;'
        "height:100px;overflow-x:clip;overflow-y:visible;"
        'transform:rotate(35deg)"><button id="open" style="position:relative;'
        'left:-500px;width:1400px;height:100px;padding:0;border:0"'
        ' onclick="window.opens++; window.at = [event.clientX, event.clientY]">'
        "Open</button></div><script>window.opens = 0;</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 600})
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
        # The press landed in the strip: the button is what shows there.
        assert (
            kernel.page.evaluate("document.elementFromPoint(...window.at).id") == "open"
        )
    finally:
        context.close()


# --- Codex R35: options as drawn, sliding labels, slotted ellipses ---------


def test_the_option_pressed_is_the_one_drawn_with_the_answer(env: Env) -> None:
    # Each button's words are drawn reversed (row-reverse): "#ft" reads
    # "From To", "#tf" "To From", their DOM order the other way about.
    flex = (
        'class="option" style="display:inline-flex;flex-direction:row-reverse;gap:4px"'
    )
    site = _modal_site(
        '<span class="modal-title">Copy which way?</span>'
        f'<button id="ft" {flex}><span>To</span><span>From</span></button> '
        f'<button id="tf" {flex}><span>From</span><span>To</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["From To", "To From"]
        kernel.choose_modal_option("To From")
        assert kernel.page.evaluate("window.presses") == ["tf"]
    finally:
        context.close()


@pytest.mark.parametrize("slide", [True, False], ids=["slides", "held"])
def test_a_closed_button_whose_clipped_generated_label_slides_is_not_pressed(
    env: Env, slide: bool
) -> None:
    # Codex R35: "SaveDrop" in the ::before of a 4ch button that clips it
    # shows "Save"; the pointer's arrival slides it 4ch left: "Drop".
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{width:4ch;height:30px;padding:0;"
        "border:0;overflow:hidden;white-space:nowrap;font:16px monospace}"
        'button::before{content:"SaveDrop";position:relative;left:0}'
        "button.on::before{left:-4ch}</style><button></button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => { b.className = 'on'; },"
            " {once: true});"
            if slide
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if slide:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


#: "Rivera,AnaLong" in a 10ch box that ends an overflowing line in an
#: ellipsis: plain, slotted into an open shadow root's box, or a closed one's.
_ELLIPSIS_BOX = (
    "display:block;width:10ch;overflow:hidden;white-space:nowrap;"
    "text-overflow:ellipsis;font:16px monospace"
)


def test_an_ellipsized_identity_reads_alike_slotted_or_not(env: Env) -> None:
    # The same header plain, slotted into an open shadow root's box, and
    # into a closed one's: each reads what shows before the ellipsis, the
    # three alike, however wide the font draws it.
    from openadapt.demo_synthesis import _PlaywrightPager

    def slotted(anchor: str, mode: str) -> str:
        return (
            f"document.getElementById('{anchor}').attachShadow({{mode: '{mode}'}})"
            f".innerHTML = '<div style=\"{_ELLIPSIS_BOX}\"><slot></slot></div>';"
        )

    site = (
        f'<!doctype html><html><body><h1 id="header" style="{_ELLIPSIS_BOX}">'
        'Rivera,AnaLong</h1><h1 id="hopen">Rivera,AnaLong</h1>'
        '<h1 id="hclosed">Rivera,AnaLong</h1><div id="item">x</div>'
        f"<script>{slotted('hopen', 'open')}{slotted('hclosed', 'closed')}"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "hopen", "hclosed", "item"), {})
        reads = [
            _PlaywrightPager(
                kernel, identity_anchor=a, item_anchor="item"
            ).identity_text()
            for a in ("header", "hopen", "hclosed")
        ]
        assert reads[0] == reads[1] == reads[2]
        assert reads[0].startswith("Rivera,A") and len(reads[0]) < len("Rivera,Ana")
    finally:
        context.close()


def test_a_tall_dialog_scrolled_to_its_option_is_answered(env: Env) -> None:
    # Codex R35: Continue sits below a 600px spacer in a 300px viewport; the
    # press's own scroll to it leaves the dialog as probed.
    site = _modal_site(
        '<span class="modal-title">Save changes?</span>'
        '<div style="height:600px"></div>'
        '<button id="go" class="option">Continue</button>'
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 300})
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        kernel.choose_modal_option("Continue")
        assert kernel.page.evaluate("window.presses") == ["go"]
        assert kernel.page.evaluate("window.scrollY") > 0
    finally:
        context.close()


def test_no_page_allowed_halts_on_counted_rows_in_two_trees(env: Env) -> None:
    # Codex R35: "#item, .entry" matches a counted row in the document and
    # one in an open shadow root: whether a row shows is all max_pages=0
    # asks, no row's text read or ordered.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<div id="shadow"></div>',
    ).replace("<body>", "<body>" + _COUNTED_ROW_STYLE)
    site = site.replace('<div id="item">', '<div id="item" class="item">')
    site = site.replace(
        "window.copies = 0;",
        "window.copies = 0; document.getElementById('shadow')"
        ".attachShadow({mode: 'open'}).innerHTML ="
        " '<div class=\"entry\">Body Z</div>';",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header"),
            {"item": "#item, .entry"},
        )
        pager = _PlaywrightPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            copy_anchor="copy",
            body_anchor="body",
            identity_anchor="header",
            fields={},
        )
        with pytest.raises(Escalation) as exc:
            _paged(pager, 0)
        assert exc.value.code == "LOOP_GUARD_EXCEEDED"
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


# --- Codex R36: generated words as drawn, sliding spans, empty looks ------


def test_the_option_pressed_is_drawn_with_the_answer_generated_words_included(
    env: Env,
) -> None:
    # Codex R36: "From" is a span's ::before, "To" a text node; each button
    # draws its two children reversed (row-reverse), in opposite DOM orders.
    flex = (
        'class="option" style="display:inline-flex;flex-direction:row-reverse;gap:4px"'
    )
    site = _modal_site(
        '<style>.f::before{content:"From"}</style>'
        '<span class="modal-title">Copy which way?</span>'
        f'<button id="tf" {flex}><span class="f"></span>To</button> '
        f'<button id="ft" {flex}>To<span class="f"></span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("From To")
        assert kernel.page.evaluate("window.presses") == ["ft"]
    finally:
        context.close()


@pytest.mark.parametrize("slide", [True, False], ids=["slides", "held"])
def test_a_closed_button_whose_span_slides_its_generated_label_is_not_pressed(
    env: Env, slide: bool
) -> None:
    # Codex R36: "SaveDrop" is the ::before of a span in a 4ch button that
    # clips it; the pointer's arrival slides the span, not the ::before,
    # 4ch left: "Save" turns "Drop".
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{width:4ch;height:30px;padding:0;"
        "border:0;overflow:hidden;white-space:nowrap;font:16px monospace}"
        "span{position:relative;left:0}span.on{left:-4ch}"
        'span::before{content:"SaveDrop"}</style><button><span></span></button>\';'
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => {"
            " root.querySelector('span').className = 'on'; }, {once: true});"
            if slide
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if slide:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    ("holder", "shows"),
    [("will-change:position", False), ("container-type:inline-size", True)],
    ids=["will-change-position-holds", "size-container-does-not"],
)
def test_a_closed_clip_keeps_absolute_text_as_chromium_lays_it_out(
    env: Env, holder: str, shows: bool
) -> None:
    # Codex R36: "Draft" set absolutely 80px right in a 5px wrapper inside a
    # 12px closed clip. Chromium holds it in a will-change: position wrapper
    # (clipped away: "In Error", skipped), but not in a size container,
    # which contains no layout ("In Error Draft" shows, and is copied).
    site = _status_site(
        f'<span id="status">In Error<span id="host"><span style="{holder};'
        'display:inline-block;width:5px;height:10px"><span id="draft" style="'
        'position:absolute;left:80px">Draft</span></span></span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'})"
        ".innerHTML = '<span style=\"display:inline-block;width:12px;"
        "overflow:clip\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        draft = kernel.page.evaluate(
            "() => { const d = document.getElementById('draft');"
            " const r = d.getBoundingClientRect();"
            " return document.elementFromPoint(r.left + r.width / 2,"
            " r.top + r.height / 2) === d; }"
        )
        assert draft is shows
        got = _collect_with_status(kernel)
        assert len(got) == (1 if shows else 0)
        assert kernel.page.evaluate("window.copies") == (1 if shows else 0)
    finally:
        context.close()


#: "Alpha Beta" in a 10ch box that ends an overflowing line in an ellipsis,
#: whose own ::after adds "XXX": the line overflows, so "Alpha Bet" shows.
_ELLIPSIS_AFTER = (
    "<style>.ell{display:block;width:10ch;overflow:hidden;white-space:nowrap;"
    'text-overflow:ellipsis;font:16px monospace}.ell::after{content:"XXX"}</style>'
)


@pytest.mark.parametrize("last", ["Beta", "Betx"])
def test_an_ellipsized_identity_whose_box_adds_generated_text_halts_alike(
    env: Env, last: str
) -> None:
    # Codex R36: plain, slotted into an open shadow root's box, or a closed
    # one's: the box's own ::after takes room on the line, so where it ends,
    # and what the ellipsis hides ("a" or "x"), is never read as shown.
    from openadapt.demo_synthesis import _PlaywrightPager

    def slotted(anchor: str, mode: str) -> str:
        return (
            f"document.getElementById('{anchor}').attachShadow({{mode: '{mode}'}})"
            f".innerHTML = '{_ELLIPSIS_AFTER}<div class=\"ell\"><slot></slot></div>';"
        )

    site = (
        f'<!doctype html><html><body>{_ELLIPSIS_AFTER}<h1 id="header" class="ell">'
        f'Alpha {last}</h1><h1 id="hopen">Alpha {last}</h1>'
        f'<h1 id="hclosed">Alpha {last}</h1><div id="item">x</div>'
        f"<script>{slotted('hopen', 'open')}{slotted('hclosed', 'closed')}"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "hopen", "hclosed", "item"), {})
        codes = []
        for anchor in ("header", "hopen", "hclosed"):
            pager = _PlaywrightPager(kernel, identity_anchor=anchor, item_anchor="item")
            with pytest.raises(Escalation) as exc:
                pager.identity_text()
            codes.append(exc.value.code)
        assert codes == ["STALE_PAGE"] * 3
    finally:
        context.close()


def test_an_empty_marker_whose_text_changes_between_queries_is_no_end(
    env: Env,
) -> None:
    # Codex R36: 'text="No rows"' only Playwright parses. Between its query
    # and the rows', the marker turns "Loading" and the row goes: the
    # marker found first still shows, but no longer says the list is empty.
    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        from openadapt.demo_synthesis import _PlaywrightPager

        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            # Led by XPath, it is no text query or CSS chain: Playwright
            # finds it (a CSS chain is matched in one task, never raced).
            {"empty": 'xpath=//p >> text="No rows"'},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: an xpath= marker could vouch for text no one sees: it is
        # refused outright, never queried apart from the read.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


def test_a_tall_dialog_with_no_box_scrolled_to_its_option_is_answered(
    env: Env,
) -> None:
    # Codex R36: the dialog is display: contents, its box 0x0 at the
    # viewport's corner however far the page scrolls: the press's own
    # scroll to Continue leaves the dialog as probed.
    site = _modal_site(
        "<style>.modal{display:contents}</style>"
        '<span class="modal-title">Save changes?</span>'
        '<div style="height:600px"></div>'
        '<button id="go" class="option">Continue</button>'
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 300})
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        kernel.choose_modal_option("Continue")
        assert kernel.page.evaluate("window.presses") == ["go"]
        assert kernel.page.evaluate("window.scrollY") > 0
    finally:
        context.close()


def test_the_option_pressed_is_drawn_with_the_answer_a_child_moved_aside(
    env: Env,
) -> None:
    # Codex R37: each button's ::before ("From ", "To ") is laid out before a
    # span drawn 68px left of its place (position: relative): "#a" draws
    # "To From", "#b" "From To", the generated text where layout put it.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0 0 0 90px;text-align:left}"
        '#a::before{content:"From "}#b::before{content:"To "}'
        ".m{position:relative;left:-68px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("From To")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


@pytest.mark.parametrize("widen", [True, False], ids=["widens", "held"])
def test_a_closed_button_whose_clip_widens_over_its_generated_label_is_not_pressed(
    env: Env, widen: bool
) -> None:
    # Codex R37: "Share all" is the ::before of a 5ch span that clips it,
    # in a closed shadow root's button: the pointer's arrival widens the
    # span to 9ch, "Share" to "Share all", the text where it was.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{height:30px;padding:0;border:0;"
        "font:16px monospace}span{display:inline-block;width:5ch;"
        "overflow:hidden;white-space:nowrap;vertical-align:top}span.on{width:9ch}"
        'span::before{content:"Share all"}</style><button><span></span></button>\';'
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => {"
            " root.querySelector('span').className = 'on'; }, {once: true});"
            if widen
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if widen:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    "holder",
    ["transform-style:preserve-3d", "will-change:transform-style"],
    ids=["preserve-3d", "will-change-transform-style"],
)
def test_a_closed_clip_keeps_absolute_text_in_a_3d_wrapper(
    env: Env, holder: str
) -> None:
    # Codex R37: "Draft" set absolutely 80px right in a 5px wrapper inside a
    # 12px closed clip: a wrapper that preserves 3D (or says it will) holds
    # it as Chromium lays it out, so it is clipped away: "In Error" alone,
    # skipped.
    site = _status_site(
        f'<span id="status">In Error<span id="host"><span style="{holder};'
        'display:inline-block;width:5px;height:10px"><span id="draft" style="'
        'position:absolute;left:80px">Draft</span></span></span></span>',
        "document.getElementById('host').attachShadow({mode: 'closed'})"
        ".innerHTML = '<span style=\"display:inline-block;width:12px;"
        "overflow:clip\"><slot></slot></span>';",
    )
    context, kernel = _status_kernel(env, site, "#status")
    try:
        draft = kernel.page.evaluate(
            "() => { const d = document.getElementById('draft');"
            " const r = d.getBoundingClientRect();"
            " return document.elementFromPoint(r.left + r.width / 2,"
            " r.top + r.height / 2) === d; }"
        )
        assert draft is False
        assert _collect_with_status(kernel) == []
        assert kernel.page.evaluate("window.copies") == 0
    finally:
        context.close()


#: "Sample A42" in a 20ch box that would end an overflowing line in an
#: ellipsis, under the box's own ::after: content "", set over the whole
#: box, white: nothing of the text shows.
_ELLIPSIS_COVER = (
    "<style>.ell{display:block;position:relative;width:20ch;overflow:hidden;"
    "white-space:nowrap;text-overflow:ellipsis;font:16px monospace}"
    '.ell::after{content:"";position:absolute;inset:0;background:white}</style>'
)


def test_an_identity_under_its_ellipsis_box_s_own_cover_halts_alike(
    env: Env,
) -> None:
    # Codex R37: plain, slotted into an open shadow root's box, or a closed
    # one's: the box's own white ::after covers the identity, never read.
    from openadapt.demo_synthesis import _PlaywrightPager

    def slotted(anchor: str, mode: str) -> str:
        return (
            f"document.getElementById('{anchor}').attachShadow({{mode: '{mode}'}})"
            f".innerHTML = '{_ELLIPSIS_COVER}<div class=\"ell\"><slot></slot></div>';"
        )

    site = (
        f'<!doctype html><html><body>{_ELLIPSIS_COVER}<h1 id="header" class="ell">'
        'Sample A42</h1><h1 id="hopen">Sample A42</h1>'
        '<h1 id="hclosed">Sample A42</h1><div id="item">x</div>'
        f"<script>{slotted('hopen', 'open')}{slotted('hclosed', 'closed')}"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "hopen", "hclosed", "item"), {})
        codes = []
        for anchor in ("header", "hopen", "hclosed"):
            pager = _PlaywrightPager(kernel, identity_anchor=anchor, item_anchor="item")
            with pytest.raises(Escalation) as exc:
                pager.identity_text()
            codes.append(exc.value.code)
        assert codes == ["STALE_PAGE"] * 3
    finally:
        context.close()


@pytest.mark.parametrize(
    "sel", ['xpath=//p >> text="No rows"', "xpath=//p >> text=No rows"]
)
def test_an_empty_marker_trading_states_with_each_query_is_no_end(
    env: Env, sel: str
) -> None:
    # Codex R37: each query of the marker finds "No rows" beside a row,
    # each query of the rows "Loading" and none: neither state is an empty
    # list, however the two looks line up. Without the race it is one.
    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        from openadapt.demo_synthesis import _PlaywrightPager

        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": sel},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        page = kernel.page
        page.evaluate(
            "() => { document.getElementById('item').style.display = 'none'; }"
        )
        # Codex R50: an xpath= marker is refused outright, never queried, so
        # no two queries of it and the rows can line up.
        _refused_unqueried(page, pager.empty_without_items)
    finally:
        context.close()


@pytest.mark.parametrize("which", ["before", "after"])
def test_the_option_pressed_is_drawn_with_the_answer_generated_box_and_all(
    env: Env, which: str
) -> None:
    # Codex R38: a ::before/::after's own margin keeps it apart from the
    # span beside it, moved aside (position: relative) as it is. "#a"
    # draws "From To", "#b" "To From". ::before: "From" ends 24px left of
    # where the span is laid out, the span drawn 8px left of it: "From"
    # still reads first. ::after: the span drawn 40px right of its place,
    # "To" 24px past where it was laid out: still after it.
    if which == "before":
        style = (
            '#a::before{content:"From ";margin-right:24px}'
            '#b::before{content:"To ";margin-right:24px}'
            ".m{position:relative;left:-8px}"
        )
        a, b = "To", "From"
    else:
        style = (
            '#a::after{content:" To";margin-left:24px}'
            '#b::after{content:" From";margin-left:24px}'
            ".m{position:relative;left:40px}"
        )
        a, b = "From", "To"
    site = _modal_site(
        f"<style>button{{font:16px monospace;padding:0 60px;text-align:left}}{style}"
        "</style>"
        '<span class="modal-title">Copy which way?</span>'
        f'<button id="a" class="option"><span class="m">{a}</span></button> '
        f'<button id="b" class="option"><span class="m">{b}</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["From To", "To From"]
        kernel.choose_modal_option("From To")
        assert kernel.page.evaluate("window.presses") == ["a"]
    finally:
        context.close()


@pytest.mark.parametrize("grow", [True, False], ids=["second-line", "held"])
def test_a_closed_button_whose_clip_shows_a_second_generated_line_is_not_pressed(
    env: Env, grow: bool
) -> None:
    # Codex R38: "Share" and "all" are two lines of one ::before in a closed
    # shadow root's button, its 20px clip showing the first: the pointer's
    # arrival grows it to 40px, "Share" to "Share all".
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;font:16px monospace;"
        "line-height:20px}span{display:inline-block;width:6ch;height:20px;"
        "overflow:hidden;vertical-align:top}span.on{height:40px}"
        'span::before{content:"Share all"}</style><button><span></span></button>\';'
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => {"
            " root.querySelector('span').className = 'on'; }, {once: true});"
            if grow
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if grow:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    ("marker", "alone"),
    [
        ('<div id="empty">No rows <span>&#9432;</span></div>', True),
        ('<div id="empty">No rows yet</div>', False),
        ('<div id="empty"><b>No rows</b></div>', True),
    ],
    ids=["icon-beside", "longer-text", "in-a-child"],
)
def test_an_empty_marker_is_matched_by_its_text_as_playwright_matches_it(
    env: Env, marker: str, alone: bool
) -> None:
    # Codex R38: 'text="No rows"' matches a run of text right in an element,
    # as Playwright does: "No rows" beside an icon is the marker, "No rows
    # yet" is not; in one task, no Playwright query.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", marker)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": 'text="No rows"', "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_shown() is alone
        calls: list[str] = []
        query = kernel.page.query_selector_all
        kernel.page.query_selector_all = (  # type: ignore[method-assign]
            lambda sel: calls.append(sel) or query(sel)
        )
        assert pager.empty_without_items() is alone
        assert calls == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "item", ['text="Data row"', "xpath=//div[@id='row']"], ids=["text", "xpath"]
)
def test_rows_gone_only_while_they_are_queried_are_no_empty_list(
    env: Env, item: str
) -> None:
    # Codex R38: the page shows "No rows" beside a "Data row" except while
    # the rows are queried ("Loading", none). A text query is matched in the
    # one task that reads the page, never queried apart; any other selector
    # Playwright alone finds is queried while the page is watched, and a
    # page that changed meanwhile, even back, is no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", '<p id="empty">No rows</p><div id="row">Data row</div>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        page = kernel.page
        query = page.query_selector_all
        calls: list[str] = []

        def racing(sel: str) -> Any:
            calls.append(sel)
            if sel != item:
                return query(sel)
            page.evaluate(
                "() => { window.row = document.getElementById('row');"
                " window.row.remove(); }"
            )
            found = query(sel)
            page.evaluate("() => document.body.appendChild(window.row)")
            return found

        page.query_selector_all = racing  # type: ignore[method-assign]
        if item.startswith("xpath"):
            # Codex R50: a selector no one task can match is refused, never
            # queried apart from the read.
            with pytest.raises(Escalation) as exc:
                pager.empty_without_items()
            assert exc.value.code == "STALE_PAGE"
            assert calls == []
            return
        assert pager.empty_without_items() is False
        assert calls == []
        # With the row truly gone, the list is empty.
        page.query_selector_all = query  # type: ignore[method-assign]
        page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


# --- Codex R39: aligned generated text, indented labels, text= as shown ----


def test_the_option_pressed_is_drawn_with_the_answer_generated_text_set_right(
    env: Env,
) -> None:
    # Codex R39: each button's ::before is a 150px inline-block whose text
    # is set at its right end; the span after it is drawn 130px left of its
    # place. "#a" draws "To" (at 20px) then "From" (at its box's right
    # end): "To From"; "#b" "From To".
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:150px;text-align:right}"
        '#a::before{content:"From"}#b::before{content:"To"}'
        ".m{position:relative;left:-130px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("From To")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


@pytest.mark.parametrize("indent", [True, False], ids=["indents", "held"])
def test_a_closed_button_whose_generated_label_is_indented_away_is_not_pressed(
    env: Env, indent: bool
) -> None:
    # Codex R39: "SaveDrop" fills an 8ch ::before in a 4ch span that clips
    # it: "Save" shows. The pointer's arrival sets a -4ch text-indent: the
    # box and the clip held, "Drop" shows.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;font:16px monospace;"
        "height:30px}span{display:inline-block;width:4ch;overflow:hidden;"
        'white-space:nowrap;vertical-align:top}span::before{content:"SaveDrop";'
        "display:inline-block;width:8ch}span.on::before{text-indent:-4ch}"
        "</style><button><span></span></button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        + (
            "host.addEventListener('pointerenter', () => {"
            " root.querySelector('span').className = 'on'; }, {once: true});"
            if indent
            else ""
        )
        + "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if indent:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
        else:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    ("item", "rows"),
    [
        ('internal:text="Caf\\u00e9"s', '<div id="row">Caf&eacute;</div>'),
        ('text="Data row"', '<input id="row" type="reset" value="Data row">'),
        ("text=/Data row/g", '<div hidden>Data row</div><div id="row">Data row</div>'),
    ],
    ids=["json-escape", "reset-input", "global-regex"],
)
def test_a_row_its_text_query_names_is_found_in_one_task(
    env: Env, item: str, rows: str
) -> None:
    # Codex R39: an escaped "Caf\u00e9", a reset input showing "Data row",
    # and a /g regex whose first match is hidden: each row shows, so "No
    # rows" beside it is no empty list. With the row gone it is one.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", f'<p id="empty">No rows</p>{rows}')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize("marker", ["text=No rows", 'text="No rows"'])
def test_an_empty_marker_only_hidden_text_spells_is_no_end(
    env: Env, marker: str
) -> None:
    # Codex R39: "No " and "rows" are hidden spans beside a shown "Loading":
    # a person reads "Loading", no empty list. Shown, they are the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<div id="empty"><span hidden>No </span><span hidden>rows</span>'
        "<strong>Loading</strong></div>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('empty').innerHTML = 'No rows'; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize("checks", [True, False], ids=["checked-meanwhile", "never"])
def test_a_row_shown_by_a_state_no_node_records_is_no_empty_list(
    env: Env, checks: bool
) -> None:
    # Codex R39: the rows are role=checkbox[checked=true]. The box is
    # checked by script (no attribute, no mutation) right after the rows
    # are queried: a row shows beside "No rows", no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", '<p id="empty">No rows</p><input id="row" type="checkbox">')
    item = "role=checkbox[checked=true]"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        page = kernel.page
        if checks:
            page.evaluate("() => { document.getElementById('row').checked = true; }")
        # Codex R50: role= is never matched in one task: refused, never
        # queried apart from the read, whatever the box's state.
        _refused_unqueried(page, pager.empty_without_items)
    finally:
        context.close()


# --- Codex R40: indented aligned text, any style on hover, text= unquoting --


@pytest.mark.parametrize(
    "align",
    ["text-align:right", "text-align:left;text-align-last:right"],
    ids=["right", "last-right"],
)
def test_generated_text_set_right_past_its_indent_reads_where_it_is_drawn(
    env: Env, align: str
) -> None:
    # Codex R40: each button's ::before is a 150px inline-block, its text
    # set right with a 90px text-indent: the indent only narrows the line,
    # so "From" still ends at the box's right edge (from 112px), left of
    # the span after it, drawn 30px right of its place (180px): "From",
    # then "To", in the order laid out.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:150px;text-indent:90px;"
        f'{align}}}#a::before{{content:"From"}}#b::before{{content:"To"}}'
        ".m{position:relative;left:30px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["FromTo", "ToFrom"]
        kernel.choose_modal_option("ToFrom")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-align-last:right", False),
        ("writing-mode:vertical-lr", False),
        ("color:red;background-color:#eef;cursor:pointer;outline:1px solid", True),
        ("text-decoration:underline;opacity:0.8", True),
        ("color:transparent", False),
        ("opacity:0", False),
        ("", True),
    ],
    ids=[
        "text-align-last",
        "writing-mode",
        "highlight-only",
        "underline-dim",
        "clear-ink",
        "faded",
        "held",
    ],
)
def test_a_closed_button_whose_generated_label_any_style_moves_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R40: "Save" is set left in a 9ch ::before that a 4ch span clips.
    # The pointer's arrival sets another style on it: text-align-last right
    # moves "Save" out of the clip, the button blank, its box and clip held.
    # A highlight (color, background, cursor, outline, underline, a dimming)
    # moves nothing; a text color turned clear, or opacity 0, blanks it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;font:16px monospace;"
        "height:30px}span{display:inline-block;width:4ch;height:20px;"
        'overflow:hidden;white-space:nowrap;vertical-align:top}span::before{content:"Save";'
        f"display:inline-block;width:9ch;text-align-last:left}}span.on::before{{{hover}}}"
        "</style><button><span></span></button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        " root.querySelector('span').className = 'on'; }, {once: true});"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if presses:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    ("item", "rows"),
    [
        ('text="Caf\\u00e9"', '<div id="row">Cafu00e9</div>'),
        ('internal:text="Caf\\u00e9"s', '<div id="row">Caf&eacute;</div>'),
        ("text=/^Data row/y", '<p id="row">Data row summary</p>'),
    ],
    ids=["public-literal-escape", "internal-json-escape", "sticky-at-start"],
)
def test_a_row_its_text_query_names_as_playwright_reads_it_is_found(
    env: Env, item: str, rows: str
) -> None:
    # Codex R40: a public text="Café" keeps the u ("Cafu00e9", as
    # Playwright's CSS-style unquoting reads it), an internal: one is JSON
    # ("Café"); a sticky /y regex matches at the start of the text. Each
    # row shows, so "No rows" beside it is no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", f'<p id="empty">No rows</p>{rows}')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        assert len(kernel.page.query_selector_all(item)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_sticky_regex_matching_only_mid_text_finds_no_row(env: Env) -> None:
    # Codex R40: /Data row/y is anchored where matching starts: "Loading
    # Data row summary" is no row to Playwright, so "No rows" shown is an
    # empty list, never a row read past the y flag.
    from openadapt.demo_synthesis import _PlaywrightPager

    item = "text=/Data row/y"
    site = _scroll_site("", '<p id="empty">No rows</p><p>Loading Data row summary</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        assert kernel.page.query_selector_all(item) == []
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "fade",
    ["opacity:0", "filter:opacity(0)"],
    ids=["opacity", "filter"],
)
def test_an_empty_marker_only_faded_text_spells_is_no_end(env: Env, fade: str) -> None:
    # Codex R40: "No " and "rows" are spans at opacity 0 beside a shown
    # "Loading": a person reads "Loading", no empty list. Shown, they are
    # the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        f'<div id="empty"><span style="{fade}">No </span>'
        f'<span style="{fade}">rows</span><strong>Loading</strong></div>',
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": "text=No rows", "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('empty').innerHTML = 'No rows'; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize("clears", [True, False], ids=["both-cleared", "never"])
def test_a_marker_cleared_with_the_last_row_is_no_empty_list(
    env: Env, clears: bool
) -> None:
    # Codex R40: the marker is a checked box, the rows checked boxes. Right
    # after the marker is queried, both are unchecked in one task (no
    # mutation): the marker never showed without a row, so no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<input id="empty" type="checkbox" checked>'
        '<input class="row" type="checkbox" checked>',
    )
    marker = "#empty:checked >> visible=true"
    item = "input.row:checked >> visible=true"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        page = kernel.page
        if not clears:
            page.evaluate("() => { document.querySelector('.row').checked = false; }")
        query = page.query_selector_all
        queried: list[str] = []

        def clearing(sel: str) -> Any:
            found = query(sel)
            if sel == marker and not queried and clears:
                page.evaluate(
                    "() => { document.getElementById('empty').checked = false;"
                    " document.querySelector('.row').checked = false; }"
                )
            queried.append(sel)
            return found

        page.query_selector_all = clearing  # type: ignore[method-assign]
        assert pager.empty_without_items() is (not clears)
    finally:
        context.close()


def test_a_still_dialog_with_no_box_in_a_fixed_overlay_is_answered(
    env: Env,
) -> None:
    # Codex R37: the dialog is display: contents in a fixed overlay; the
    # page scrolls 300px under it between the probe and the press: the
    # dialog, still, is as probed.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div style="height:2000px"></div>'
        '<div style="position:fixed;left:40px;top:40px;background:#fff">'
        '<div class="modal" style="display:contents">'
        '<span class="modal-title">Save changes?</span> '
        '<button id="go" class="option">Continue</button></div></div>'
        "<script>window.presses = [];"
        "document.getElementById('go').onclick = () => window.presses.push('go');"
        "</script></body></html>"
    )
    context = env.browser.new_context(viewport={"width": 800, "height": 400})
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.probe_modal() is not None
        kernel.page.evaluate("window.scrollTo(0, 300)")
        assert kernel.page.evaluate("window.scrollY") == 300
        kernel.choose_modal_option("Continue")
        assert kernel.page.evaluate("window.presses") == ["go"]
    finally:
        context.close()


# --- Codex R41: percent indents, ink, closed text, visible=true, quoting ---


def test_generated_text_indented_in_percent_reads_where_it_is_drawn(
    env: Env,
) -> None:
    # Codex R41: each button's ::before is a 250px inline-block indented
    # 40%: 100px of it, so "From" starts at 100px, right of the "To" span
    # drawn 195px left of its place (55px): "To", then "From". Read as 40px
    # (40% taken as pixels), "From" would come first.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:250px;text-indent:40%}"
        '#a::before{content:"From"}#b::before{content:"To"}'
        ".m{position:relative;left:-195px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("To From")
        assert kernel.page.evaluate("window.presses") == ["a"]
    finally:
        context.close()


def _closed_label_site(style: str, label: str, hover: str) -> str:
    """A closed shadow root's button whose ``label`` markup is set by
    ``style``; the pointer's arrival adds class ``on`` to its span, which
    the rules ``hover`` set style."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;font:16px monospace;"
        f"height:30px}}{style}{hover}</style>"
        f"<button>{label}</button>';"
        "const b = root.querySelector('button'); b.onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        " root.querySelector('span').className = 'on'; }, {once: true});"
        "</script></body></html>"
    )


def _press_or_stale(
    env: Env, site: str, presses: bool, unhovered: str | None = None
) -> None:
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        if unhovered is not None:
            # The page as it is before the pointer comes, its hover unrun.
            assert kernel.page.evaluate(unhovered) is True
        if presses:
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
        else:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-shadow:none", False),
        ("text-shadow:0 0 0 transparent", False),
        ("text-shadow:0 0 0 red", True),
        ("", True),
    ],
    ids=["shadow-gone", "shadow-clear", "shadow-recolored", "held"],
)
def test_a_closed_button_whose_clear_label_loses_its_shadow_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R41: "Save" is a ::before in a clear color, shown only by its
    # black text-shadow. The pointer's arrival takes the shadow away (or
    # makes it clear): nothing of the label shows. A shadow recolored still
    # shows it.
    site = _closed_label_site(
        'span::before{content:"Save";color:transparent;text-shadow:0 0 0 black}',
        "<span></span>",
        f"span.on::before{{{hover}}}",
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-indent:-4ch", False),
        ("color:transparent", False),
        ("color:red;background-color:#eef;outline:1px solid", True),
        ("", True),
    ],
    ids=["text-indent", "clear-ink", "highlight-only", "held"],
)
def test_a_closed_button_whose_own_text_slides_in_its_clip_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R41: "SaveDrop" is ordinary text in a 4ch span that clips it:
    # "Save" shows. The pointer's arrival sets a -4ch text-indent: "Drop"
    # shows, its node, box and clip held. A clear color hides it; a
    # highlight moves nothing.
    site = _closed_label_site(
        "span{display:inline-block;width:4ch;height:20px;overflow:hidden;"
        "white-space:nowrap;vertical-align:top}",
        "<span>SaveDrop</span>",
        f"span.on{{{hover}}}",
    )
    _press_or_stale(env, site, presses)


def test_a_marker_and_row_toggled_together_past_visible_true_is_no_empty_list(
    env: Env,
) -> None:
    # Codex R41: marker and rows are checked boxes, each selector ending
    # ">> visible=true". Both are unchecked right after the marker is first
    # queried and checked again after the rows are queried a second time:
    # queried one by one (marker 1, rows 0, rows 0, marker 1), the marker
    # shows and no row does. Looked at in one task (visible=true is what
    # that look checks), both show: no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<input id="empty" type="checkbox" checked>'
        '<input class="row" type="checkbox" checked>',
    )
    marker = "#empty:checked >> visible=true"
    item = "input.row:checked >> visible=true"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        page = kernel.page
        query = page.query_selector_all
        toggle = (
            "on => { document.getElementById('empty').checked = on;"
            " document.querySelector('.row').checked = on; }"
        )

        queried: list[str] = []

        def toggling(sel: str) -> Any:
            found = query(sel)
            queried.append(sel)
            if queried == [marker]:
                page.evaluate(toggle, False)
            elif queried.count(item) == 2:
                page.evaluate(toggle, True)
            return found

        page.query_selector_all = toggling  # type: ignore[method-assign]
        assert pager.empty_without_items() is False
    finally:
        context.close()


@pytest.mark.parametrize(
    ("ink", "marker"),
    [
        ("opacity:0", "text=No rows >> visible=true"),
        ("color:transparent", "text=No rows"),
        ("color:rgba(0, 0, 0, 0)", "text=No rows >> visible=true"),
    ],
    ids=["faded-visible-true", "clear", "clear-rgba-visible-true"],
)
def test_an_empty_marker_only_unseen_text_spells_is_no_end(
    env: Env, ink: str, marker: str
) -> None:
    # Codex R41: "No " and "rows" are spans a person cannot read (faded, or
    # in a clear color) beside a shown "Loading": no empty list, the marker
    # ending ">> visible=true" or not. Shown, they are the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        f'<div id="empty"><span style="{ink}">No </span>'
        f'<span style="{ink}">rows</span><strong>Loading</strong></div>',
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('empty').innerHTML = 'No rows'; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_row_its_quoted_text_query_names_with_inner_quotes_is_found(
    env: Env,
) -> None:
    # Codex R41: text="Say "go"" is quoted whole, as Playwright unquotes it:
    # the row reading Say "go" is found, so "No rows" beside it is no empty
    # list.
    from openadapt.demo_synthesis import _PlaywrightPager

    item = 'text="Say "go""'
    site = _scroll_site("", '<p id="empty">No rows</p><div id="row">Say "go"</div>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        assert len(kernel.page.query_selector_all(item)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_an_internal_text_query_json_cannot_read_fails_as_playwright_does(
    env: Env,
) -> None:
    # Codex R41: internal:text="Another\q row"s is no JSON string: Playwright
    # refuses it, so the list is never read as empty past it.
    from playwright.sync_api import Error as PlaywrightError

    from openadapt.demo_synthesis import _PlaywrightPager

    item = 'internal:text="Another\\q row"s'
    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        with pytest.raises(PlaywrightError):
            kernel.page.query_selector_all(item)
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R42: calc indents, shadow offsets, slotted text, strict boxes ---


def test_generated_text_indented_by_a_calc_reads_where_it_is_drawn(
    env: Env,
) -> None:
    # Codex R42: as the R41 percent case, the indent calc(40% + 1px):
    # Chromium keeps it a calc of percent and pixels, 101px of the 250px
    # box, so "From" still starts right of the "To" span: "To", then
    # "From". Read as 0 (no number parsed), "From" would come first.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:250px;"
        "text-indent:calc(40% + 1px)}"
        '#a::before{content:"From"}#b::before{content:"To"}'
        ".m{position:relative;left:-195px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m"> To</span></button> '
        '<button id="b" class="option"><span class="m"> From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("To From")
        assert kernel.page.evaluate("window.presses") == ["a"]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-shadow:-4ch 0 0 black", False),
        ("text-shadow:0 0 0 red", True),
    ],
    ids=["shadow-moved", "shadow-recolored"],
)
def test_a_closed_button_whose_clear_label_s_shadow_moves_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R42: "SaveDrop" is clear text in a 4ch span that clips it, shown
    # by its black shadow: "Save". The pointer's arrival moves the shadow
    # 4ch left: "Drop" shows, its node, box and ink held. Recolored, the
    # shadow still shows "Save".
    site = _closed_label_site(
        "span{display:inline-block;width:4ch;height:20px;overflow:hidden;"
        "white-space:nowrap;vertical-align:top;color:transparent;"
        "text-shadow:0 0 0 black}",
        "<span>SaveDrop</span>",
        f"span.on{{{hover}}}",
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("hover", "presses"),
    [("text-indent:-4ch", False), ("color:red", True)],
    ids=["text-indent", "highlight-only"],
)
def test_a_closed_button_whose_slotted_text_slides_in_its_clip_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R42: the closed root's button holds only a slot; the page's own
    # span, "SaveDrop" clipped to 4ch, renders in it: "Save". The pointer's
    # arrival sets a -4ch text-indent on that span: "Drop" shows, its node,
    # box and clip held. A highlight moves nothing.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        "<style>#open span{display:inline-block;width:4ch;height:20px;"
        "overflow:hidden;white-space:nowrap;vertical-align:top;"
        f"font:16px monospace}}#open span.on{{{hover}}}</style>"
        '<div id="open" style="display:inline-block"><span>SaveDrop</span></div>'
        "<script>window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;height:30px}</style>"
        "<button><slot></slot></button>';"
        "root.querySelector('button').onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        " host.querySelector('span').className = 'on'; }, {once: true});"
        "</script></body></html>"
    )
    _press_or_stale(env, site, presses)


def test_a_marker_of_no_size_past_visible_true_is_no_end(env: Env) -> None:
    # Codex R42: "#flag >> visible=true" asks the flag's own box to have a
    # size, as Playwright's visible=true does: a 0x0 flag whose "Loading"
    # overflows it matches nothing, so it is no empty list. Without
    # visible=true, the overflowing text shows it.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "", '<div id="flag" style="width:0;height:0"><b>Loading</b></div>'
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        marker = "#flag >> visible=true"
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        assert kernel.page.query_selector_all(marker) == []
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('flag').style.cssText = ''; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_chained_text_marker_only_clear_text_spells_is_no_end(env: Env) -> None:
    # Codex R42: "main >> text=No rows" finds the clear "No rows" span
    # beside a shown "Loading": the marker is read in the one task by its
    # text as shown, as a direct text= is, so it is no empty list. Inked,
    # it is the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<main><span id="m" style="color:transparent">No rows</span>Loading</main>',
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": "main >> text=No rows", "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('m').style.color = 'black'; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "slot", ["color:transparent", "display:block;opacity:0"], ids=["clear", "faded"]
)
def test_an_empty_marker_its_slot_hides_is_no_end(env: Env, slot: str) -> None:
    # Codex R42: the host's "No rows" renders in an open shadow root's slot
    # set clear (or faded) beside a shown "Loading": the slot, not the
    # host, paints that text, so it is no empty list. The slot shown, it is
    # the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<div id="empty">No rows</div><script>'
        "document.getElementById('empty').attachShadow({mode: 'open'})"
        f".innerHTML = '<slot style=\"{slot}\"></slot><b>Loading</b>';"
        "</script>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": "text=No rows", "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('empty').shadowRoot"
            ".querySelector('slot').style.cssText = ''; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_marker_and_row_only_playwright_parses_toggled_together_is_no_end(
    env: Env,
) -> None:
    # Codex R42: marker and row are role=checkbox[checked=true], unchecked
    # together right after the marker is first queried and checked again
    # after the rows are queried a second time: queried one by one (marker
    # 1, rows 0, rows 0, marker 1), the marker shows and no row does. Both
    # queried at once, both show: no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<input id="empty" type="checkbox" aria-label="Empty" checked>'
        '<input class="row" type="checkbox" aria-label="Row" checked>',
    )
    marker = 'role=checkbox[checked=true][name="Empty"]'
    item = 'role=checkbox[checked=true][name="Row"]'
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: neither is matched in one task: refused outright, never
        # queried one by one.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


def test_a_row_its_text_query_names_across_a_bom_space_is_found(env: Env) -> None:
    # Codex R42: Playwright collapses U+FEFF as whitespace (JavaScript's
    # \s), so text="Invoice﻿row" finds the row reading "Invoice row":
    # "No rows" beside it is no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    item = 'text="Invoice﻿row"'
    site = _scroll_site("", '<p id="empty">No rows</p><div id="row">Invoice row</div>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        assert len(kernel.page.query_selector_all(item)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_an_unterminated_internal_text_query_fails_as_playwright_does(
    env: Env,
) -> None:
    # Codex R42: internal:text="i is Playwright's "..."i form around an
    # unterminated JSON string: it refuses it, so the list is never read as
    # empty past it.
    from playwright.sync_api import Error as PlaywrightError

    from openadapt.demo_synthesis import _PlaywrightPager

    item = 'internal:text="i'
    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        with pytest.raises(PlaywrightError):
            kernel.page.query_selector_all(item)
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R43: CSS math indents, shadow swaps, scrolls, flat text, parts ---


@pytest.mark.parametrize(
    "indent", ["1px", "min(40%, 1px)", "clamp(0px, 1px, 40%)", "max(1px, 0%)"]
)
def test_generated_text_indented_by_equal_css_math_reads_alike(
    env: Env, indent: str
) -> None:
    # Codex R43: min(40%, 1px) of a 250px ::before is 1px, as 1px is: the
    # two draw the same pixels, so the same option is pressed for "To
    # From". Summed as a line (40% and 1px, 101px), the other one was.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:250px;"
        f"text-indent:{indent}}}"
        '#a::before{content:"From"}#b::before{content:"To"}'
        ".m{position:relative;left:-195px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m"> To</span></button> '
        '<button id="b" class="option"><span class="m"> From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["From To", "To From"]
        kernel.choose_modal_option("To From")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


def test_generated_text_indented_past_reading_is_never_pressed(env: Env) -> None:
    # Codex R43: round(40%, 3px) is CSS math read here by no rule: where
    # "From" is drawn is not known, so the dialog is not read, never read
    # as indented 0.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left}"
        "button::before{display:inline-block;width:250px;"
        "text-indent:round(40%, 3px)}"
        '#a::before{content:"From"}#b::before{content:"To"}'
        ".m{position:relative;left:-195px}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m"> To</span></button> '
        '<button id="b" class="option"><span class="m"> From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-shadow:0 0 transparent,-4ch 0 black", False),
        ("text-shadow:0 0 blue,-4ch 0 transparent", True),
    ],
    ids=["shadows-swapped", "shadow-recolored"],
)
def test_a_closed_button_whose_clear_label_s_shadows_swap_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R43: clear "SaveDrop" in a 4ch clip shows "Save" by its first
    # shadow, the second (4ch left) clear. The pointer's arrival swaps which
    # one paints: "Drop" shows, offsets and ink alike. Recoloring the
    # painted one still shows "Save".
    site = _closed_label_site(
        "span{display:inline-block;width:4ch;height:20px;overflow:hidden;"
        "white-space:nowrap;vertical-align:top;color:transparent;"
        "text-shadow:0 0 black,-4ch 0 transparent}",
        "<span>SaveDrop</span>",
        f"span.on{{{hover}}}",
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("scroll", "presses"), [(100, False), (0, True)], ids=["scrolled", "held"]
)
def test_a_closed_button_whose_slotted_text_scrolls_in_its_clip_is_not_pressed(
    env: Env, scroll: int, presses: bool
) -> None:
    # Codex R43: the page's span, "SaveDrop" clipped to 4ch, renders in a
    # closed root's button: "Save". The pointer's arrival scrolls it: "Drop"
    # shows, every style held. Scrolled nowhere, it is pressed.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        "<style>#open span{display:inline-block;width:4ch;height:20px;"
        "overflow:hidden;white-space:nowrap;vertical-align:top;"
        "font:16px monospace}</style>"
        '<div id="open" style="display:inline-block"><span>SaveDrop</span></div>'
        "<script>window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;height:30px}</style>"
        "<button><slot></slot></button>';"
        "root.querySelector('button').onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        f" host.querySelector('span').scrollLeft = {scroll}; }}, {{once: true}});"
        "</script></body></html>"
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("page", "fix"),
    [
        (
            '<main><span id="m" style="display:inline-block;width:7ch;'
            "overflow:hidden;white-space:nowrap;vertical-align:top;"
            'font:16px monospace">LoadingNo rows</span></main>',
            "document.getElementById('m').style.width = 'auto'",
        ),
        (
            '<main><div id="h">No rows</div></main><script>'
            "document.getElementById('h').attachShadow({mode: 'open'})"
            ".innerHTML = '<b>Loading</b>';</script>",
            "document.getElementById('h').shadowRoot.innerHTML = '<slot></slot>'",
        ),
        (
            '<main><div id="h"><span id="m">Loading</span></div></main><script>'
            "document.getElementById('h').attachShadow({mode: 'open'})"
            ".innerHTML = '<slot>No rows</slot>';</script>",
            "document.getElementById('m').remove()",
        ),
    ],
    ids=["clipped", "unslotted", "slot-fallback"],
)
def test_an_empty_marker_s_text_the_screen_never_shows_is_no_end(
    env: Env, page: str, fix: str
) -> None:
    # Codex R43: "main >> text=No rows" finds "No rows" where none of it
    # shows beside a shown "Loading": clipped off a 7ch "LoadingNo rows",
    # in a host's light DOM no slot takes, or in a slot's fallback while a
    # node is assigned to it. Read along the flat tree, only what each clip
    # leaves, it is no empty list; shown, it is.
    from openadapt.demo_synthesis import _PlaywrightPager

    marker = "main >> text=No rows"
    site = _scroll_site("", page)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        assert len(kernel.page.query_selector_all(marker)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(f"() => {{ {fix}; }}")
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_row_hidden_right_after_the_visible_union_is_queried_is_no_end(
    env: Env,
) -> None:
    # Codex R43: as R42's checkboxes, an unchecked row now also hidden
    # (display: none); both are unchecked right after the one query of
    # marker or row returns both. That query takes each one's visibility
    # itself: the row in it is no end, whatever is hidden after.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        "<style>.row:not(:checked){display:none}</style>"
        '<input id="empty" type="checkbox" aria-label="Empty" checked>'
        '<input class="row" type="checkbox" aria-label="Row" checked>',
    )
    marker = 'role=checkbox[checked=true][name="Empty"]'
    item = 'role=checkbox[checked=true][name="Row"]'
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: refused outright, never queried.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


@pytest.mark.parametrize("engine", ["text", "internal:text"])
def test_a_row_its_text_query_names_with_a_space_before_quotes_is_found(
    env: Env, engine: str
) -> None:
    # Codex R43: Playwright keeps a text query's body verbatim after "=":
    # text= "Invoice row" is unquoted text, the quotes part of it, and
    # finds the row reading "Invoice row" quotes and all: "No rows"
    # beside it is no empty list.
    from openadapt.demo_synthesis import _PlaywrightPager

    item = f'{engine}= "Invoice row"'
    site = _scroll_site(
        "", '<p id="empty">No rows</p><div id="row">"Invoice row"</div>'
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        assert len(kernel.page.query_selector_all(item)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate("() => document.getElementById('row').remove()")
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_an_internal_text_query_unterminated_past_a_bom_fails_as_playwright_does(
    env: Env,
) -> None:
    # Codex R43: Playwright trims U+FEFF off a part as JavaScript's trim()
    # does: internal:text="i﻿ is internal:text="i, which it refuses, so
    # the list is never read as empty past it.
    from playwright.sync_api import Error as PlaywrightError

    from openadapt.demo_synthesis import _PlaywrightPager

    item = 'internal:text="i﻿'
    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"item": item},
        )
        with pytest.raises(PlaywrightError):
            kernel.page.query_selector_all(item)
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    ("marker", "page", "fix"),
    [
        (
            "#marker >> visible= true",
            '<p id="marker">No rows</p>',
            None,
        ),
        (
            'main >> text="A >> B"',
            '<main><span id="m" style="color:transparent">A &gt;&gt; B</span>'
            "Loading</main>",
            "document.getElementById('m').style.color = 'black'",
        ),
    ],
    ids=["visible-space-true", "quoted-chain"],
)
def test_an_empty_marker_s_parts_are_read_as_playwright_splits_them(
    env: Env, marker: str, page: str, fix: str | None
) -> None:
    # Codex R43: "visible= true" has the body " true", which Playwright's
    # visible engine takes as visible=false: the shown marker matches
    # nothing, so it is no end. And 'main >> text="A >> B"' is two parts,
    # never split inside its quotes: its clear "A >> B" beside a shown
    # "Loading" says none of it; inked, it is the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", page)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        found = len(kernel.page.query_selector_all(marker))
        assert found == (0 if fix is None else 1)
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        if fix is not None:
            kernel.page.evaluate(f"() => {{ {fix}; }}")
            assert pager.empty_without_items() is True
    finally:
        context.close()


# --- Codex R44: right-edge indents, opaque shadows, outer scrolls, masks ---


def test_generated_text_set_at_the_right_edge_indented_past_reading_is_never_pressed(
    env: Env,
) -> None:
    # Codex R44: "From" is a 250px ::after indented round(40%, 3px), with
    # no child in flow ("To" is set absolutely): placed at the right edge
    # of its button, its indent was never read. Past reading, the dialog
    # is not read, never read as "To From".
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        "button::after{display:inline-block;width:250px;"
        "text-indent:round(40%, 3px)}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:180px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("hover", "presses"),
    [
        ("text-shadow:8ch 0 transparent,4ch 0 black", False),
        ("text-shadow:8ch 0 blue,4ch 0 transparent", True),
    ],
    ids=["shadows-swapped", "shadow-recolored"],
)
def test_a_closed_button_whose_inked_label_s_shadows_swap_is_not_pressed(
    env: Env, hover: str, presses: bool
) -> None:
    # Codex R44: an inked "SaveDrop" indented -8ch out of its 4ch clip
    # shows only by its shadows: the one 8ch right paints "Save", the one
    # 4ch right is clear. The pointer's arrival swaps which one paints:
    # "Drop" shows, offsets and ink alike. Recoloring the painted one
    # still shows "Save".
    site = _closed_label_site(
        "span{display:inline-block;width:4ch;height:20px;overflow:hidden;"
        "white-space:nowrap;vertical-align:top;color:black;text-indent:-8ch;"
        "text-shadow:8ch 0 black,4ch 0 transparent}",
        "<span>SaveDrop</span>",
        f"span.on{{{hover}}}",
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("scroll", "presses"), [(100, False), (0, True)], ids=["scrolled", "held"]
)
def test_a_closed_button_scrolled_in_a_clip_around_it_is_not_pressed(
    env: Env, scroll: int, presses: bool
) -> None:
    # Codex R44: an 8ch "SaveDrop" button sits in a 4ch clipping div in
    # the same closed root: "Save" shows. The pointer's arrival scrolls
    # the div, outside the button: "Drop" shows, the button held.
    # Scrolled nowhere, it is pressed.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>div{display:inline-block;width:4ch;"
        "overflow:hidden;vertical-align:top;font:16px monospace}"
        "button{padding:0;border:0;width:8ch;height:30px;font:16px monospace;"
        "white-space:nowrap}</style><div><button>SaveDrop</button></div>';"
        "root.querySelector('button').onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        f" root.querySelector('div').scrollLeft = {scroll}; }}, {{once: true}});"
        "</script></body></html>"
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("marker", "page", "fix"),
    [
        (
            "main >> text=No rows",
            '<main><p id="m" style="mask-image:linear-gradient(transparent,'
            "transparent);-webkit-mask-image:linear-gradient(transparent,"
            'transparent)">No rows</p><span>Loading</span></main>',
            "const m = document.getElementById('m');"
            " m.style.maskImage = 'none'; m.style.webkitMaskImage = 'none'",
        ),
        (
            "text=No rows",
            '<input type="button" id="m" value="No rows"'
            ' style="clip-path:inset(100%)"><span>Loading</span>',
            "document.getElementById('m').style.clipPath = 'none'",
        ),
    ],
    ids=["masked-text", "clipped-input"],
)
def test_an_empty_marker_masked_or_clipped_away_is_no_end(
    env: Env, marker: str, page: str, fix: str
) -> None:
    # Codex R44: "No rows" masked to nothing, or an input whose value is
    # "No rows" clipped to nothing, shows none of it beside a shown
    # "Loading": no empty list. Unmasked or unclipped, it is.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", page)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        assert len(kernel.page.query_selector_all(marker)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is False
        kernel.page.evaluate(f"() => {{ {fix}; }}")
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        "*text=No rows",
        "main >> text=No rows >> nth=0",
        "role=main >> text=No rows >> nth=0",
    ],
    ids=["capture", "nth", "role-nth"],
)
def test_an_empty_marker_s_text_query_is_read_past_capture_and_nth(
    env: Env, marker: str
) -> None:
    # Codex R44: Playwright strips the capture "*" off "*text" and the
    # matched element of "main >> text=No rows >> nth=0" is its text
    # query's: a clear "No rows" beside a shown "Loading" says none of it.
    # Inked, it is the marker.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        '<main><p id="m" style="color:transparent">No rows</p>'
        "<span>Loading</span></main>",
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        assert len(kernel.page.query_selector_all(marker)) == 1
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        if not marker.startswith("main"):
            # Codex R50: a capture or role= marker is refused outright,
            # never queried apart from the read.
            _refused_unqueried(kernel.page, pager.empty_without_items)
            return
        assert pager.empty_without_items() is False
        kernel.page.evaluate(
            "() => { document.getElementById('m').style.color = 'black'; }"
        )
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_marker_that_is_its_own_item_checked_and_unchecked_is_no_end(
    env: Env,
) -> None:
    # Codex R44: one checkbox "Status" is both the marker (checked, named
    # Status) and the item (checked): checked, an item shows; unchecked,
    # no marker does. Each query of the item alone sees it unchecked, each
    # other look checked: at no one instant is the marker alone.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "", '<input id="s" type="checkbox" aria-label="Status" checked>'
    )
    marker = 'role=checkbox[checked=true][name="Status"]'
    item = "role=checkbox[checked=true]"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: refused outright, never queried for the items alone.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


@pytest.mark.parametrize(
    ("marker", "style", "ends"),
    [
        ("text=No rows", "", True),
        ("main >> text=No rows", "", True),
        ("main >> text=No rows >> visible=true", "", False),
        ("#z >> visible=true", "", False),
        ("main >> text=No rows", "opacity:0;", False),
        ("main >> text=No rows", "visibility:hidden;", False),
    ],
    ids=["text", "chain", "chain-visible", "css-visible", "faded", "hidden"],
)
def test_a_marker_of_no_size_whose_text_overflows_it_reads_alike_chained_or_not(
    env: Env, marker: str, style: str, ends: bool
) -> None:
    # Codex R44: "No rows" overflows a 0x0 div, no row shown: a person
    # reads it, by "text=No rows" or "main >> text=No rows" alike. Held
    # to Playwright's visible=true (its box of some size), faded or
    # hidden, it is no end.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        f'<main><div id="z" style="{style}width:0;height:0;overflow:visible;'
        'white-space:nowrap">No rows</div></main>',
    )
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": ".row"},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is ends
    finally:
        context.close()


def test_the_empty_check_uses_no_playwright_locator_at_all(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codex R44: Locator.filter(visible=...) came in Playwright 1.51; the
    # package asks for playwright>=1.44. Codex R50: marker and items are
    # matched in one task of the page's own, with no Locator, filter or
    # query of Playwright's: nothing newer than 1.44 can be asked.
    from playwright.sync_api import Locator

    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", '<p id="empty">No rows</p>')
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {
                "empty": "text=No rows",
                "item": 'main >> [role=checkbox][aria-label="Row"]',
            },
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )

        def never(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("no Playwright locator is asked")

        for name in ("filter", "count", "and_", "or_", "evaluate_all"):
            monkeypatch.setattr(Locator, name, never)
        assert pager.empty_without_items() is True
    finally:
        context.close()


# --- Codex R45: right-edge placement, composed scrolls, fallback, nth ---


def test_generated_text_with_no_child_in_flow_is_placed_where_its_indent_sets_it(
    env: Env,
) -> None:
    # Codex R45: "From" is a 250px ::after indented 20px, with no child in
    # flow ("To" is set absolutely at 180px): it is drawn 20px in, left of
    # "To", never at the button's right edge. "To From" presses b.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        "button::after{display:inline-block;width:250px;text-indent:20px}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:180px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["From To", "To From"]
        kernel.choose_modal_option("To From")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("scroll", "presses"), [(100, False), (0, True)], ids=["scrolled", "held"]
)
def test_a_button_slotted_into_a_closed_clip_scrolled_on_hover_is_not_pressed(
    env: Env, scroll: int, presses: bool
) -> None:
    # Codex R45: an 8ch "SaveDrop" button is slotted into a 4ch clipping
    # div around a slot of an outer closed root: "Save" shows. The
    # pointer's arrival scrolls that div, which no light-DOM walk meets:
    # "Drop" shows, the button held. Scrolled nowhere, it is pressed.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"><button style="padding:0;'
        "border:0;width:8ch;height:30px;font:16px monospace;white-space:nowrap"
        '">SaveDrop</button></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>div{display:inline-block;width:4ch;"
        "overflow:hidden;vertical-align:top;font:16px monospace}</style>"
        "<div><slot></slot></div>';"
        "host.querySelector('button').onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        f" root.querySelector('div').scrollLeft = {scroll}; }}, {{once: true}});"
        "</script></body></html>"
    )
    _press_or_stale(env, site, presses)


@pytest.mark.parametrize(
    ("scroll", "presses"), [(100, False), (0, True)], ids=["scrolled", "held"]
)
def test_a_closed_button_in_a_body_scrolled_apart_from_the_page_is_not_pressed(
    env: Env, scroll: int, presses: bool
) -> None:
    # Codex R45: the html element scrolls the page (document.scrollingElement)
    # and a 4ch body clips an 8ch closed-root "SaveDrop" button: "Save"
    # shows. The pointer's arrival scrolls the body alone: "Drop" shows.
    # Chromium 159 on Linux puts the pointer at (0, 0) as a page loads (a
    # trusted pointerenter there): the button is set below that point, its
    # hover run only by the pointer the click brings.
    site = (
        '<!doctype html><html style="overflow:hidden"><body style="margin:0;'
        "padding-top:100px;width:4ch;overflow:hidden;font:16px monospace;"
        'white-space:nowrap">'
        '<h1 id="header" style="position:fixed;left:0;top:60px;margin:0;'
        'font-size:16px">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        "const host = document.getElementById('open');"
        "const root = host.attachShadow({mode: 'closed'});"
        "root.innerHTML = '<style>button{padding:0;border:0;width:8ch;"
        "height:30px;font:16px monospace;white-space:nowrap}</style>"
        "<button>SaveDrop</button>';"
        "root.querySelector('button').onclick = () => window.opens++;"
        "host.addEventListener('pointerenter', () => {"
        f" document.body.scrollLeft = {scroll}; }}, {{once: true}});"
        "</script></body></html>"
    )
    _press_or_stale(env, site, presses, "document.body.scrollLeft === 0")


def _empty_check(
    env: Env, page: str, marker: str, item: str, before: bool, fix: str, after: bool
) -> None:
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site("", page)
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        assert pager.empty_without_items() is before
        kernel.page.evaluate(f"() => {{ {fix}; }}")
        assert pager.empty_without_items() is after
    finally:
        context.close()


def test_a_row_of_no_size_shown_beside_its_marker_is_no_end_queried_apart(
    env: Env,
) -> None:
    # Codex R45: checked, the "Status" checkbox is the marker and a 0x0
    # div after it, its "Data row" overflowing it, the item: unchecked,
    # neither shows. Each query of the item alone sees it unchecked: at no
    # one instant is the marker alone, and the 0x0 row is no less an item
    # for Playwright's visible=true missing it.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        "<style>#s:not(:checked) + div{display:none}</style>"
        '<input id="s" type="checkbox" aria-label="Status" checked>'
        '<div style="width:0;height:0;overflow:visible;white-space:nowrap">'
        "Data row</div>",
    )
    marker = 'role=checkbox[checked=true][name="Status"]'
    item = "role=checkbox[checked=true] >> xpath=following-sibling::div[1]"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: refused outright, never queried for the items alone.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


def test_a_marker_of_no_size_beside_no_row_in_the_dom_ends_by_any_selector(
    env: Env,
) -> None:
    # Codex R45: "No rows" overflows a 0x0 div and no element is a row at
    # all: Playwright's visible=true is never forced on a marker that did
    # not ask for it, so main >> [role=row] (a selector only Playwright
    # parses) ends the list as .row does. Faded, it shows nothing, and is
    # no end.
    _empty_check(
        env,
        '<main><div id="z" style="opacity:0;width:0;height:0;overflow:visible;'
        'white-space:nowrap">No rows</div></main>',
        "main >> text=No rows",
        "main >> [role=row]",
        False,
        "document.getElementById('z').style.opacity = '1'",
        True,
    )


def test_an_input_value_indented_out_of_its_own_box_is_no_end(env: Env) -> None:
    # Codex R45: a button input's "No rows" indented 500px out of its 80px
    # box shows no pixel of it beside "Loading": no empty list. Indented
    # nowhere, it shows, and is one.
    _empty_check(
        env,
        '<input type="button" id="m" value="No rows" style="width:80px;'
        'text-indent:500px;overflow:hidden;color:red"><span>Loading</span>',
        "text=No rows",
        ".row",
        False,
        "document.getElementById('m').style.textIndent = '0px'",
        True,
    )


@pytest.mark.parametrize(
    "marker",
    ['main:has-text("No rows"):visible', 'main:visible:has-text("No rows")'],
    ids=["has-text-visible", "visible-has-text"],
)
def test_an_empty_marker_s_captured_or_pseudo_class_text_must_be_painted(
    env: Env, marker: str
) -> None:
    # Codex R45: "*text=No rows >> i" matches the main its capture holds,
    # and main:has-text("No rows"):visible asks it of main too: a clear
    # "No rows" beside a painted "Loading" says none of it. Inked, it is
    # the marker.
    _empty_check(
        env,
        '<main id="m" style="color:transparent">No rows'
        '<i style="color:black">Loading</i></main>',
        marker,
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


def test_nth_takes_playwright_s_element_before_its_paint_is_checked(
    env: Env,
) -> None:
    # Codex R45: two "No rows" under main, the first clear: nth=0 is
    # Playwright's first, the clear one, never the first that paints. Its
    # paint checked after, it is no end; inked, it is.
    _empty_check(
        env,
        '<main><p id="m" style="color:transparent">No rows</p><p>No rows</p></main>',
        "main >> text=No rows >> nth=0",
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


# --- Codex R46: one list snapshot with row identities -------------------------

#: Three rows alike in text, "View detail", told apart only by their links;
#: a row opens its item's detail in place of the list, Back brings the list
#: back. ``flip()`` reverses the rows.
_VIEW_DETAIL_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1><div id="list">'
    + "".join(
        f'<a class="item" href="#{n}" style="display:block">View detail</a>'
        for n in (1, 2, 3)
    )
    + '</div><div id="detail" hidden><span id="title"></span> '
    '<span id="status">Open</span> <button id="back">Back</button></div>'
    '<button id="next" disabled>Next</button><script>'
    "window.opened = [];"
    "const list = document.getElementById('list');"
    "const detail = document.getElementById('detail');"
    "list.onclick = e => { const a = e.target.closest('a'); if (!a) return;"
    " e.preventDefault(); const n = a.getAttribute('href').slice(1);"
    " window.opened.push(n);"
    " document.getElementById('title').textContent = 'Item ' + n;"
    " list.hidden = true; detail.hidden = false; };"
    "document.getElementById('back').onclick = () => {"
    " list.hidden = false; detail.hidden = true; };"
    "window.flip = () => { for (const a of [...list.children].reverse())"
    " list.appendChild(a); };"
    "</script></body></html>"
)


def _view_detail_pager(
    env: Env, site: str = _VIEW_DETAIL_SITE, item: str = "#list .item"
) -> tuple[Any, Any]:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    kernel = _site_kernel(
        context,
        site,
        ("item", "next", "nextd", "header", "title", "status", "back"),
        {
            "item": item,
            "next": "#next:not([disabled])",
            "nextd": "#next[disabled]",
        },
    )
    pager = _PlaywrightListDetailPager(
        kernel,
        item_anchor="item",
        next_anchor="next",
        next_disabled_anchor="nextd",
        identity_anchor="header",
        detail_identity_anchor="header",
        detail_ready_anchor="title",
        back_anchor="back",
        empty_anchor=None,
        fields={"title": "title", "status": "status"},
    )
    return context, pager


def _view_details(pager: Any) -> list[str]:
    from openadapt.demo_synthesis import collect_list_and_detail

    items = collect_list_and_detail(
        pager, identity={"last": "Rivera", "first": "Ana"}, settle_s=0.02
    )
    return [i["title"] for i in items]


def test_rows_counted_apart_from_the_digest_never_shorten_the_list(
    env: Env,
) -> None:
    # Codex R46: rows 2 and 3 hidden only while the rows were counted left
    # a count of 1 beside a digest of all 3: only item 1 was read. Count
    # and digest come from one look now, the count never asked apart.
    context, pager = _view_detail_pager(env)
    try:
        assert _view_details(pager) == ["Item 1", "Item 2", "Item 3"]
        page = pager.k.page
        count = pager.item_count
        hide = "on => document.querySelectorAll('.item').forEach((a, i) => {"
        hide += " if (i) a.style.display = on ? 'none' : 'block'; })"

        def hiding() -> int:
            page.evaluate(hide, True)
            try:
                return count()
            finally:
                page.evaluate(hide, False)

        pager.item_count = hiding  # type: ignore[method-assign]
        page.evaluate("window.opened = []")
        assert _view_details(pager) == ["Item 1", "Item 2", "Item 3"]
        assert page.evaluate("window.opened") == ["1", "2", "3"]
    finally:
        context.close()


def test_rows_reordered_while_a_dialog_is_looked_for_are_never_opened(
    env: Env,
) -> None:
    # Codex R46: the rows reversed while the step looked for a dialog, after
    # the list was checked and right before the press, and turned back on
    # Back: row 1 opened item 3, and item 3 was read twice. The row is
    # taken from a look checked after the dialogs: nothing opens.
    context, pager = _view_detail_pager(env)
    try:
        kernel = pager.k
        probe = kernel.probe_modal
        opening = pager.open_item
        back = pager.back
        armed: list[bool] = []

        def open_item(*args: Any) -> None:
            armed.append(True)
            opening(*args)

        def probing(*args: Any, **kwargs: Any) -> Any:
            if armed == [True]:
                armed.append(False)
                kernel.page.evaluate("flip()")
            return probe(*args, **kwargs)

        def restoring() -> None:
            back()
            if len(armed) == 2:
                kernel.page.evaluate("flip()")

        pager.open_item = open_item  # type: ignore[method-assign]
        kernel.probe_modal = probing  # type: ignore[method-assign]
        pager.back = restoring  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            _view_details(pager)
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opened") == []
    finally:
        context.close()


def test_rows_alike_in_text_are_told_apart_by_what_they_link_to(env: Env) -> None:
    # Codex R46: three "View detail" links to items 1, 2 and 3 hashed alike
    # however ordered: reversed before the first row opened and turned back
    # on Back, the run read item 3, 2, 3. A row is what it links to too.
    context, pager = _view_detail_pager(env)
    try:
        page = pager.k.page
        before = pager.page_digest()
        page.evaluate("flip()")
        assert pager.page_digest() != before
        page.evaluate("flip()")
        assert pager.page_digest() == before
        ready = pager.detail_ready
        back = pager.back
        flips: list[int] = []

        def reordering() -> bool:
            if not flips:
                flips.append(1)
                page.evaluate("flip()")
            return ready()

        def restoring() -> None:
            back()
            if len(flips) == 1:
                flips.append(1)
                page.evaluate("flip()")

        pager.detail_ready = reordering  # type: ignore[method-assign]
        pager.back = restoring  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            _view_details(pager)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.opened") == []
    finally:
        context.close()


# --- Codex R46: empty generated boxes and wrapped generated text -------------


def test_an_empty_generated_box_takes_its_room_before_the_text_after_it(
    env: Env,
) -> None:
    # Codex R46: an empty 140px ::before (content "") comes before "From",
    # an ::after indented 20px: "From" is drawn 160px in, right of "To" set
    # at 90px. Read as 20px in, "From To" pressed a, which shows "To From".
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        'button::before{content:"";display:inline-block;width:140px}'
        "button::after{display:inline-block;text-indent:20px}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:90px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["To From", "From To"]
        kernel.choose_modal_option("From To")
        assert kernel.page.evaluate("window.presses") == ["b"]
    finally:
        context.close()


def test_generated_text_wrapped_in_its_own_box_is_never_pressed(env: Env) -> None:
    # Codex R46: "From East" in a 5ch ::after is two lines, "From" over
    # "East", in no order the dialog can be read in: it is not read.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:48px;position:relative}"
        "button::after{display:inline-block;width:5ch}"
        '#a::after{content:"From East"}#b::after{content:"To"}'
        ".m{position:absolute;left:90px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">West</span></button> '
        '<button id="b" class="option"><span class="m">Back</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


# --- Codex R46: overlapping selectors and 0x0 markers at one instant -----------


def test_a_row_both_selectors_take_is_no_end_however_the_rows_are_queried(
    env: Env,
) -> None:
    # Codex R46: checked, both divs after the "Status" checkbox are marker
    # matches and the first, 0x0 with "Data row" overflowing it, the item
    # too. Unchecked during each standalone query of the items, the run
    # read the marker alone; one query now also holds no element both
    # selectors take: no end.
    from openadapt.demo_synthesis import _PlaywrightPager

    site = _scroll_site(
        "",
        "<style>#s:not(:checked) ~ div{display:none}</style>"
        '<input id="s" type="checkbox" aria-label="Status" checked>'
        '<div style="width:0;height:0;overflow:visible;white-space:nowrap">'
        "Data row</div><div>No rows</div>",
    )
    marker = "role=checkbox[checked=true] >> xpath=following-sibling::div"
    item = "role=checkbox[checked=true] >> xpath=following-sibling::div[1]"
    context = env.browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "copy", "body", "header", "empty"),
            {"empty": marker, "item": item},
        )
        pager = _PlaywrightPager(
            kernel, item_anchor="item", identity_anchor="header", empty_anchor="empty"
        )
        # Codex R50: refused outright, never queried for the items alone.
        _refused_unqueried(kernel.page, pager.empty_without_items)
    finally:
        context.close()


def test_a_marker_of_no_size_beside_a_hidden_row_is_an_end(env: Env) -> None:
    # Codex R46: a 0x0 p with "No rows" overflowing it shows; the only row
    # is visibility: hidden. Held to visible=true it never asked for, the
    # marker was missed beside the row in the DOM: it is the end. The row
    # shown, it is not.
    _empty_check(
        env,
        '<p style="width:0;height:0;overflow:visible;white-space:nowrap">No rows</p>'
        '<div id="r" role="row" style="visibility:hidden">Row</div>',
        'p:has-text("No rows")',
        "css=[role=row] >> nth=0",
        True,
        "document.getElementById('r').style.visibility = 'visible'",
        False,
    )


@pytest.mark.parametrize(
    "mode", ["vertical-rl", "vertical-lr", "sideways-rl", "sideways-lr"]
)
def test_a_vertical_input_value_indented_out_of_its_box_is_no_end(
    env: Env, mode: str
) -> None:
    # Codex R46: set vertically, a button input's line runs down its box:
    # "No rows" indented 200px down a 120px-high box shows no pixel, though
    # its 280px width would hold it. Indented nowhere, it shows.
    _empty_check(
        env,
        f'<input type="button" id="m" value="No rows" style="writing-mode:{mode};'
        "width:280px;height:120px;font:16px monospace;text-indent:200px;"
        'overflow:hidden;color:red"><span>Loading</span>',
        "text=No rows",
        ".row",
        False,
        "document.getElementById('m').style.textIndent = '0px'",
        True,
    )


# --- Codex R46: every text ask painted, nth on the full chain ------------------


@pytest.mark.parametrize(
    "marker",
    [
        'main:has-text("Loading"):has-text("No rows")',
        'main:has-text("No rows"), .missing',
    ],
    ids=["two-has-text", "comma-branch"],
)
def test_each_text_ask_of_the_branch_a_marker_matches_must_be_painted(
    env: Env, marker: str
) -> None:
    # Codex R46: a painted "Loading" and a clear "No rows" in main: the
    # first :has-text alone was checked, and a comma dropped every ask. Each
    # ask of the branch main matches must paint: no end, until "No rows" is
    # inked.
    _empty_check(
        env,
        '<main>Loading<p id="m" style="color:transparent">No rows</p></main>',
        marker,
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


def test_text_is_holds_for_a_painted_run_right_in_the_marker(env: Env) -> None:
    # Codex R46: Playwright's :text-is("No rows") matches <main>No rows
    # <i>Help</i></main> by its own run of text, which the paint check read
    # as all of "No rowsHelp": inked, it is the marker; clear, it is not.
    _empty_check(
        env,
        '<main id="m" style="color:transparent">No rows'
        '<i style="color:black">Help</i></main>',
        'main:text-is("No rows")',
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


def test_nth_past_a_step_after_the_text_takes_playwright_s_element(
    env: Env,
) -> None:
    # Codex R46: "main >> text=No rows >> i >> nth=0" is Playwright's first
    # i, "first", in a div at opacity 0: the paint filter ran before the i
    # step and nth took "second". The chain is resolved through nth first,
    # its pick painted after: no end, until the first div shows.
    _empty_check(
        env,
        '<main><div id="m" style="opacity:0">No rows<i>first</i></div>'
        "<div>No rows<i>second</i></div></main>",
        "main >> text=No rows >> i >> nth=0",
        ".row",
        False,
        "document.getElementById('m').style.opacity = '1'",
        True,
    )


# --- Codex R47: the list as hovered, one look at rows and fields -------------


def test_a_row_that_links_elsewhere_once_hovered_is_never_pressed(env: Env) -> None:
    # Codex R47: the first "View detail" links to item 3 once the pointer
    # is on it, and to item 1 again on Back: its text alike, it opened item
    # 3, and the run read items 3, 2, 3. The whole list, every row's links
    # too, is checked again with the pointer on the row: nothing opens.
    site = _VIEW_DETAIL_SITE.replace(
        "</script>",
        "const first = list.children[0];"
        "first.addEventListener('pointerover', () => first.setAttribute('href', '#3'),"
        " {once: true});"
        "document.getElementById('back').addEventListener('click', () =>"
        " first.setAttribute('href', '#1'));</script>",
    )
    context, pager = _view_detail_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            _view_details(pager)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.evaluate("window.opened") == []
    finally:
        context.close()


@pytest.mark.parametrize("item", ["#list .item", "#list >> .item"])
def test_rows_are_found_shown_and_read_at_one_instant(env: Env, item: str) -> None:
    # Codex R47: A and B match .item, only B shown; between finding them and
    # reading them, .item moved from B to a hidden C and A showed: both
    # found counted, 2 rows where one ever showed at once. Found, shown and
    # read in one task, or watched across them: one row, or no list.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><a id="a" class="item" href="#1" style="display:none">'
        'View detail</a><a id="b" class="item" href="#2">View detail</a>'
        '<a id="c" href="#3" style="display:none">View detail</a></div>'
        '<div id="detail" hidden><span id="title"></span> '
        '<span id="status">Open</span> <button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _view_detail_pager(env, site, item)
    try:
        page = pager.k.page
        query = page.query_selector_all
        move = (
            "() => { a.style.display = 'block'; b.classList.remove('item');"
            " c.classList.add('item'); }"
        )

        def moving(sel: str) -> Any:
            found = query(sel)
            page.evaluate(move)
            return found

        page.query_selector_all = moving  # type: ignore[method-assign]
        try:
            count, _digest = pager.list_snapshot()
        except Escalation as exc:
            assert exc.code == "STALE_PAGE"
        else:
            assert count == 1
    finally:
        context.close()


def test_rows_told_apart_by_links_in_their_shadow_roots(env: Env) -> None:
    # Codex R47: each .item host shows "View detail" from its open shadow
    # root, linking to its own item: the shadow roots went unread, and the
    # two reversed hashed alike. What a row links to inside them counts.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><div class="item" data-n="1"></div>'
        '<div class="item" data-n="2"></div></div>'
        '<div id="detail" hidden><span id="title"></span> '
        '<span id="status">Open</span> <button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button><script>'
        "for (const d of document.querySelectorAll('.item')) {"
        " const n = d.dataset.n; d.removeAttribute('data-n');"
        " d.attachShadow({mode: 'open'}).innerHTML ="
        " '<a href=\"#' + n + '\">View detail</a>'; }"
        "window.flip = () => { const list = document.getElementById('list');"
        " for (const a of [...list.children].reverse()) list.appendChild(a); };"
        "</script></body></html>"
    )
    context, pager = _view_detail_pager(env, site)
    try:
        before = pager.list_snapshot()
        assert before[0] == 2
        pager.k.page.evaluate("flip()")
        assert pager.list_snapshot()[1] != before[1]
    finally:
        context.close()


def test_detail_fields_read_from_two_renders_are_never_one_item(env: Env) -> None:
    # Codex R47: the detail shows "A n / Closed" as its title is read and
    # "B n / Open" as its status is: with Closed skipped, the run took A 1,
    # A 2, A 3, title and status from two items. All fields are read in
    # one task: a title is only ever kept with its own status.
    from openadapt.demo_synthesis import _SHOWN_JS, collect_list_and_detail

    site = _VIEW_DETAIL_SITE.replace(
        "</script>",
        "window.show = s => { const n = window.opened[window.opened.length - 1];"
        " document.getElementById('title').textContent = s + ' ' + n;"
        " document.getElementById('status').textContent ="
        " s === 'A' ? 'Closed' : 'Open'; };</script>",
    )
    context, pager = _view_detail_pager(env, site)
    try:
        page = pager.k.page
        evaluate = page.evaluate

        def rendering(js: str, *args: Any) -> Any:
            if js == _SHOWN_JS and args and isinstance(args[0], list):
                which = {"#title": "A", "#status": "B"}.get(args[0][0])
                if which and not evaluate("document.getElementById('detail').hidden"):
                    evaluate("s => show(s)", which)
            return evaluate(js, *args)

        page.evaluate = rendering  # type: ignore[method-assign]
        try:
            items = collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                skip_statuses=("closed",),
                settle_s=0.02,
            )
        except Escalation as exc:
            assert exc.code in ("STALE_DETAIL", "STALE_PAGE")
        else:
            assert not any(i["title"].startswith("A ") for i in items), items
    finally:
        context.close()


# --- Codex R47: floated and wrapped generated text ----------------------------


def test_a_floated_generated_box_beside_the_text_is_never_read_past(env: Env) -> None:
    # Codex R47: an empty ::before floated left, 140px by 15px, pushes an
    # ::after's "From" (indented 126px) to x=266, right of "To" at 216: read
    # as 126px in, "From To" pressed a, which shows "To From".
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        'button::before{content:"";float:left;width:140px;height:15px}'
        "button::after{display:inline-block;text-indent:126px}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:216px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">To</span></button> '
        '<button id="b" class="option"><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("display", "content"),
    [("block", "From East"), ("inline-block", "From-East")],
    ids=["block-5ch", "hyphen"],
)
def test_generated_text_wrapped_in_a_narrow_box_is_never_pressed(
    env: Env, display: str, content: str
) -> None:
    # Codex R47: a block ::after 5ch wide was measured against its button's
    # 300px, and "From-East" breaks at its hyphen, not only at a space:
    # either is two lines, in no order the dialog can be read in.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:48px;position:relative}"
        f"button::after{{display:{display};width:5ch}}"
        f'#a::after{{content:"{content}"}}#b::after{{content:"To"}}'
        ".m{position:absolute;left:90px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="m">West</span></button> '
        '<button id="b" class="option"><span class="m">Back</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


# --- Codex R47: what shows of an empty marker ----------------------------------


@pytest.mark.parametrize(
    ("mode", "thin", "wide"),
    [
        ("vertical-rl", "width:1px;height:120px", "width:40px;height:120px"),
        ("horizontal-tb", "width:120px;height:1px", "width:120px;height:40px"),
    ],
)
def test_an_input_too_thin_across_its_line_shows_no_value(
    env: Env, mode: str, thin: str, wide: str
) -> None:
    # Codex R47: a vertical button input 1px wide holds its 18px glyphs on
    # no pixel, though its 120px height holds the line: across its line the
    # box must hold the text too. 40px across, it shows.
    _empty_check(
        env,
        f'<input type="button" id="m" value="No rows" style="writing-mode:{mode};'
        f'{thin};padding:0;font:18px monospace;overflow:hidden;color:red">'
        "<span>Loading</span>",
        "text=No rows",
        ".row",
        False,
        f"document.getElementById('m').style.cssText += ';{wide}'",
        True,
    )


def test_text_is_needs_a_painted_run_right_in_the_marker(env: Env) -> None:
    # Codex R47: main's own "Empty" is clear; its black "Em" and "pty",
    # drawn reversed ("ptyEm"), read "Empty" only in DOM order: a run right
    # in main must paint it. Inked, it does.
    _empty_check(
        env,
        '<main id="m" style="display:flex;flex-direction:row-reverse;'
        'color:transparent">Empty<i style="color:black">Em</i>'
        '<i style="color:black">pty</i></main>',
        'main:text-is("Empty")',
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


@pytest.mark.parametrize(
    ("page", "marker"),
    [
        (
            '<main><p id="m" style="color:transparent">No rows'
            '<i class="tag" style="color:black">Loading</i></p></main>',
            "main >> text=No rows >> i:is(.tag) >> nth=0",
        ),
        (
            '<main><div id="m" style="color:transparent">No rows'
            '<p style="color:black">No rows<i>Loading</i></p></div></main>',
            'main >> text="No rows" >> nth=0 >> i >> nth=0',
        ),
    ],
    ids=["unparsed-step", "two-nth"],
)
def test_every_text_step_on_the_path_nth_picks_must_paint(
    env: Env, page: str, marker: str
) -> None:
    # Codex R47: a chain step the page cannot match here (i:is(.tag)) let
    # the paint check pass unchecked, and nth= dropped let a painted inner
    # "No rows" vouch for the clear outer one nth=0 picked. Each text step's
    # element on the path to the marker must paint: no end, until inked.
    _empty_check(
        env,
        page,
        marker,
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


def test_a_marker_matching_one_comma_branch_is_a_marker(env: Env) -> None:
    # Codex R47: <main>No rows</main> matches the first branch of
    # 'main:has-text("No rows"), main:has-text("Empty")', as Playwright
    # matched it: both branches were asked of it. Cleared, it is none.
    _empty_check(
        env,
        '<main id="m">No rows</main>',
        'main:has-text("No rows"), main:has-text("Empty")',
        ".row",
        True,
        "document.getElementById('m').style.color = 'transparent'",
        False,
    )


@pytest.mark.parametrize(
    "marker",
    ['.mark:has-text("No rows")', "body >> p.mark"],
    ids=["css-text", "playwright-only"],
)
def test_a_hidden_row_that_is_also_a_marker_vetoes_no_shown_marker(
    env: Env, marker: str
) -> None:
    # Codex R47: a shown "No rows" marker, and a hidden one that is a row
    # too: the hidden overlap read as a row beside the marker. Only what
    # shows counts; shown, it is a row.
    _empty_check(
        env,
        '<p class="mark">No rows</p>'
        '<p id="m" class="mark row" style="display:none">No rows</p>',
        marker,
        ".row",
        True,
        "document.getElementById('m').style.display = 'block'",
        False,
    )


# --- Codex R48: one look, one press, one instant ------------------------------


def test_detail_identity_is_read_in_the_same_look_as_its_fields(env: Env) -> None:
    # Codex R48: the pane showed record B ("Other n") while the fields were
    # read and record A again while the header was checked: B's fields came
    # back under A, every digest passing. The identity is read in the task
    # that reads the fields: B's header is seen beside B's fields.
    from openadapt.demo_synthesis import _FIELDS_JS

    context, pager = _view_detail_pager(env)
    try:
        page = pager.k.page
        evaluate = page.evaluate
        swap = (
            "b => { const n = window.opened[window.opened.length - 1];"
            " document.getElementById('header').textContent ="
            " b ? 'Other, Bob' : 'Rivera, Ana';"
            " document.getElementById('title').textContent ="
            " (b ? 'Other ' : 'Item ') + n; }"
        )

        def switching(js: str, *args: Any) -> Any:
            if js != _FIELDS_JS or evaluate("document.getElementById('detail').hidden"):
                return evaluate(js, *args)
            evaluate(swap, True)
            try:
                return evaluate(js, *args)
            finally:
                evaluate(swap, False)

        page.evaluate = switching  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            _view_details(pager)
        assert exc.value.code == "WRONG_RECORD"
    finally:
        context.close()


def test_an_overlay_that_lands_while_the_list_is_checked_is_never_pressed(
    env: Env,
) -> None:
    # Codex R48: the target under the pointer was checked before the whole
    # list was read again; a button that came over row 0 during that read
    # took the press. The target is checked last, right before the press.
    site = _VIEW_DETAIL_SITE.replace(
        "</script>",
        "window.cover = () => { const b = document.createElement('button');"
        " const r = list.children[0].getBoundingClientRect();"
        " b.textContent = 'Delete'; b.style.cssText = 'position:fixed;left:0;"
        "z-index:9;width:100vw;top:' + r.top + 'px;height:' + r.height + 'px';"
        " b.onclick = () => window.opened.push('cover');"
        " document.body.appendChild(b); };</script>",
    )
    context, pager = _view_detail_pager(env, site)
    try:
        _count, digest = pager.list_snapshot()
        rows = pager._rows
        calls: list[int] = []

        def covering(*args: Any, **kwargs: Any) -> Any:
            got = rows(*args, **kwargs)
            calls.append(1)
            if len(calls) == 2:
                # The read once the pointer is on the row (same_list).
                pager.k.page.evaluate("cover()")
            return got

        pager._rows = covering  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.evaluate("window.opened") == []
    finally:
        context.close()


_CHECKED_ROWS_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1><div id="list">'
    '<div class="item" id="a"><input type="checkbox" checked> Row A</div>'
    '<div class="item" id="b"><input type="checkbox"> Row B</div></div>'
    '<div id="detail"><p class="opt"><input type="radio" name="o" checked>'
    '<span class="t">A</span> <span class="s">Closed</span></p>'
    '<p class="opt"><input type="radio" name="o">'
    '<span class="t">B</span> <span class="s">Open</span></p></div>'
    '<button id="next" disabled>Next</button><script>'
    "window.pick = n => { document.querySelectorAll('#list input')"
    ".forEach((c, i) => { c.checked = i === n; });"
    " document.querySelectorAll('#detail input')"
    ".forEach((c, i) => { c.checked = i === n; }); };"
    "</script></body></html>"
)


@pytest.mark.parametrize("how", ["between", "and-back"])
@pytest.mark.parametrize("what", ["rows", "fields"])
def test_a_checked_state_set_by_script_between_queries_is_no_one_instant(
    env: Env, what: str, how: str
) -> None:
    # Codex R48: a checkbox's .checked set by script between two queries of
    # a selector only Playwright parses fires no mutation and no input
    # event: rows and fields from two states were read as one (a list of
    # 2 rows where 1 ever showed, "A / Open" where only A / Closed and
    # B / Open were ever picked). Any such change, even set back, between
    # the first query and the read is no account of the page.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _CHECKED_ROWS_SITE,
            ("item", "next", "nextd", "header", "title", "status"),
            {
                "item": "#list >> .item:has(input:checked)",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "title": "#detail >> .opt:has(input:checked) .t",
                "status": "#detail >> .opt:has(input:checked) .s",
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor=None,
            fields={"title": "title", "status": "status"},
        )
        page = kernel.page
        query = page.query_selector_all
        calls: list[int] = []

        def flipping(sel: str) -> Any:
            calls.append(1)
            if how == "and-back" and len(calls) == 1:
                page.evaluate("pick(1)")
            found = query(sel)
            if len(calls) == 1:
                page.evaluate(f"pick({0 if how == 'and-back' else 1})")
            return found

        rows = pager.list_snapshot()
        page.query_selector_all = flipping  # type: ignore[method-assign]
        # Codex R50: rows and fields are matched and read in one task, no
        # Playwright query apart from it for a box to be checked between:
        # one state, the one shown.
        if what == "rows":
            assert pager.list_snapshot() == rows
            assert rows[0] == 1
        else:
            assert pager.read_detail() == {"title": "A", "status": "Closed"}
        assert calls == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "floated",
    [
        'button::before{content:"";float:left;width:140px;height:15px}',
        "i{float:left;width:140px;height:15px}",
    ],
    ids=["pseudo", "child"],
)
def test_a_float_beside_block_generated_text_is_never_read_past(
    env: Env, floated: str
) -> None:
    # Codex R48: an empty 140px ::before floated left beside a block ::after
    # drew "From" at x=143, right of "To" at 83: the block placement
    # returned before the float was looked at, and a, which shows "To
    # From", was read "From To" and pressed. A float of some size, a
    # generated box or a child, sets the text past knowing.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f"{floated}button::after{{display:block}}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:83px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><i></i><span class="m">To</span></button> '
        '<button id="b" class="option"><i></i><span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


def test_a_row_that_resolves_elsewhere_once_hovered_is_never_pressed(
    env: Env,
) -> None:
    # Codex R48: a row's href="1" resolved to /first/1 until the hover set
    # the page's <base> to /second/: the attribute unchanged, the digest
    # passed and /second/1 opened. Where each link resolves is part of
    # what a row is.
    site = (
        _VIEW_DETAIL_SITE.replace(
            "<html><body>",
            '<html><head><base id="base" href="https://review.example/first/">'
            "</head><body>",
        )
        .replace('href="#', 'href="')
        .replace("a.getAttribute('href').slice(1)", "a.href")
        .replace(
            "</script>",
            "list.children[0].addEventListener('pointerover', () =>"
            " document.getElementById('base').href ="
            " 'https://review.example/second/', {once: true});</script>",
        )
    )
    context, pager = _view_detail_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            _view_details(pager)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.evaluate("window.opened") == []
    finally:
        context.close()


def test_a_marker_asking_text_inside_has_never_ends_on_hidden_text(
    env: Env,
) -> None:
    # Codex R48: 'main:has(span:text-is("No rows"))' matched a page that
    # painted "Loading" and kept "No rows" in a hidden span: the text asked
    # inside :has() went unchecked and the list ended empty. What a nested
    # text ask paints is not read here: no end, never [].
    from openadapt.demo_synthesis import (
        _PlaywrightListDetailPager,
        collect_list_and_detail,
    )

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<main><span>Loading</span><span style="display:none">No rows</span>'
        '</main><div id="list"></div><button id="next" disabled>Next</button>'
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "nextd", "header", "title", "empty"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "empty": 'main:has(span:text-is("No rows"))',
            },
        )
        assert kernel.page.locator('main:has(span:text-is("No rows"))').count() == 1
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title"},
        )
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_text_matches_holds_only_for_the_element_playwright_matches(
    env: Env,
) -> None:
    # Codex R48: Playwright matches no <main> whose own child also matches
    # :text-matches("No rows"), but the look took that one's painted span
    # beside a clear <main> Playwright does match: selector and paint from
    # two elements. Only the clear one is matched; inked, it ends the list.
    page = (
        '<main><span>No rows</span></main><main id="m" style="color:transparent">'
        "No rows</main>"
    )
    _empty_check(
        env,
        page,
        'main:text-matches("No rows")',
        ".row",
        False,
        "document.getElementById('m').style.color = 'black'",
        True,
    )


@pytest.mark.parametrize("item", ["#list .item", "#list >> .item"])
def test_read_only_list_looks_leave_no_browser_handles(env: Env, item: str) -> None:
    # Codex R48: each list snapshot left a handle on every row and three on
    # the look (12 rows: 12 to 252 element handles over 20 snapshots). A
    # count or digest takes the rows' data alone, and every handle made
    # on the way is let go.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1><div id="list">'
        + "".join(
            f'<a class="item" href="#{n}" style="display:block">View {n}</a>'
            for n in range(12)
        )
        + '</div><div id="detail" hidden><span id="title"></span>'
        '<span id="status"></span><button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _view_detail_pager(env, site, item)
    try:
        handles = _live_handles(pager.k.page)
        first = pager.list_snapshot()
        before = handles()
        for _ in range(20):
            assert pager.list_snapshot() == first
            pager.item_count()
            pager.page_digest()
        assert handles() <= before
    finally:
        context.close()


# --- Codex R49: validity, form destinations, nested floats, cleanup ----------


def _live_handles(page: Any) -> Any:
    """A count of the JSHandles and ElementHandles Playwright holds for
    ``page``'s connection, live now."""
    # The handle class taken from a live handle: Playwright's private module
    # for it moved in 1.65.
    sample = page.evaluate_handle("1")
    handle_type = type(sample._impl_obj)
    sample.dispose()
    connection = getattr(getattr(page, "_impl_obj", None), "_connection", None)
    assert connection is not None
    objects = connection._objects
    return lambda: sum(isinstance(o, handle_type) for o in list(objects.values()))


def _refused_unqueried(page: Any, look: Any) -> None:
    """``look()`` halts STALE_PAGE without one Playwright query of the page:
    a selector no one task can match is never found apart from the read
    (Codex R50)."""
    calls: list[str] = []
    query = page.query_selector_all

    def counted(sel: str) -> Any:
        calls.append(sel)
        return query(sel)

    page.query_selector_all = counted  # type: ignore[method-assign]
    try:
        with pytest.raises(Escalation) as exc:
            look()
    finally:
        del page.query_selector_all
    assert exc.value.code == "STALE_PAGE"
    assert calls == []


def _watch_left(page: Any) -> Any:
    """Whether a fallback watch, or one of its hooked setters, is left on
    ``page``."""
    return page.evaluate(
        "() => !!document[Symbol.for('openadapt:watch')]"
        " || !String(Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"
        " 'checked').set).includes('[native code]')"
        " || !String(HTMLInputElement.prototype.setCustomValidity)"
        ".includes('[native code]')"
    )


_VALIDITY_SITE = (
    '<!doctype html><html><body><h1 id="header">Alpha</h1><div id="list"></div>'
    '<div id="detail"><p class="opt"><input class="v"><span class="h">Alpha</span>'
    '<span class="t">A</span> <span class="s">Closed</span></p>'
    '<p class="opt"><input class="v"><span class="h">Beta</span>'
    '<span class="t">B</span> <span class="s">Open</span></p></div>'
    '<button id="next" disabled>Next</button><script>'
    "window.pick = n => document.querySelectorAll('#detail input.v')"
    ".forEach((c, i) => c.setCustomValidity(i === n ? '' : 'Not this one'));"
    "pick(0);</script></body></html>"
)


def _validity_pager(env: Env) -> tuple[Any, Any]:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    kernel = _site_kernel(
        context,
        _VALIDITY_SITE,
        ("item", "next", "nextd", "header", "dhead", "title", "status"),
        {
            "item": "#list .item",
            "next": "#next:not([disabled])",
            "nextd": "#next[disabled]",
            "dhead": "#detail >> .opt:has(input:valid) .h",
            "title": "#detail >> .opt:has(input:valid) .t",
            "status": "#detail >> .opt:has(input:valid) .s",
        },
    )
    pager = _PlaywrightListDetailPager(
        kernel,
        item_anchor="item",
        next_anchor="next",
        next_disabled_anchor="nextd",
        identity_anchor="header",
        detail_identity_anchor="dhead",
        detail_ready_anchor="title",
        empty_anchor=None,
        fields={"title": "title", "status": "status"},
    )
    return context, pager


@pytest.mark.parametrize("how", ["between", "and-back"])
def test_a_validity_set_by_script_between_queries_is_no_one_instant(
    env: Env, how: str
) -> None:
    # Codex R49: setCustomValidity() made Beta :valid while the header was
    # queried and Alpha again right after: no node, input or watched setter
    # recorded it, and Beta's fields came back under Alpha. The call is
    # watched, and each control's validity is part of its state.
    context, pager = _validity_pager(env)
    try:
        assert pager.read_detail_snapshot() == (
            "Alpha",
            {"title": "A", "status": "Closed"},
        )
        page = pager.k.page
        query = page.query_selector_all
        calls: list[int] = []

        def flipping(sel: str) -> Any:
            calls.append(1)
            if how == "and-back" and len(calls) == 1:
                page.evaluate("pick(1)")
            found = query(sel)
            if len(calls) == 1:
                page.evaluate(f"pick({0 if how == 'and-back' else 1})")
            return found

        page.query_selector_all = flipping  # type: ignore[method-assign]
        # Codex R50: header and fields are matched and read in one task, no
        # Playwright query apart from it for a validity to change between.
        assert pager.read_detail_snapshot() == (
            "Alpha",
            {"title": "A", "status": "Closed"},
        )
        assert calls == []
        assert not _watch_left(page)
    finally:
        context.close()


@pytest.mark.parametrize("where", ["ancestor", "form-attribute"])
def test_a_row_whose_form_sends_elsewhere_once_hovered_is_never_pressed(
    env: Env, where: str
) -> None:
    # Codex R49: each row a submit button of <form action="/first">; the
    # row's pointerover set this.form.action to /second: nothing in the
    # row changed, the digest passed and /second? opened. Where a row's
    # form sends it (action, method, target, enctype) is part of the row.
    rows = "".join(
        f'<button class="item" name="n" value="{n}"{attr} style="display:block">'
        "View detail</button>"
        for n in (1, 2, 3)
        for attr in [' form="f"' if where == "form-attribute" else ""]
    )
    if where == "ancestor":
        lists = f'<form id="f" action="/first"><div id="list">{rows}</div></form>'
    else:
        lists = f'<form id="f" action="/first"></form><div id="list">{rows}</div>'
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'{lists}<div id="detail" hidden><span id="title"></span>'
        '<span id="status"></span><button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button><script>'
        "document.querySelector('.item').addEventListener('pointerover',"
        " function () { this.form.action = '/second'; }, {once: true});"
        "</script></body></html>"
    )
    context, pager = _view_detail_pager(env, site)
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.url == "https://review.example/"
    finally:
        context.close()


@pytest.mark.parametrize(
    "floated",
    [
        "b{display:contents}b i{float:left;width:140px;height:15px}",
        'b{display:contents}b::before{content:"";float:left;width:140px;height:15px}',
    ],
    ids=["descendant", "wrapper-pseudo"],
)
def test_a_float_nested_beside_generated_text_is_never_read_past(
    env: Env, floated: str
) -> None:
    # Codex R49: a float inside a display:contents wrapper, or a floated
    # ::before on the wrapper itself, pushed "From" right of "To": only
    # the button's own children were looked at, and a, which shows "To
    # From", was read "From To" and pressed. Every element inside it, and
    # its generated boxes, is looked at.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f"{floated}button::after{{display:block}}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:83px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><b><i></i></b><span class="m">To</span>'
        "</button> "
        '<button id="b" class="option"><b><i></i></b><span class="m">From</span>'
        "</button>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        'main:has(span:TEXT-IS("No rows"))',
        'main:HAS(span:Has-Text("No rows"))',
        'main:has(span:text\\-is("No rows"))',
        'css:light=main:has(span:text-is("No rows"))',
    ],
    ids=["upper", "mixed", "escaped", "css-light"],
)
def test_a_nested_text_ask_in_any_case_or_engine_never_ends_on_hidden_text(
    env: Env, marker: str
) -> None:
    # Codex R49: :TEXT-IS and css:light= slipped past the nested-text
    # refusal (it looked for lowercase names and the css engine alone), and
    # a page painting "Loading" beside a hidden "No rows" ended empty.
    from openadapt.demo_synthesis import (
        _PlaywrightListDetailPager,
        collect_list_and_detail,
    )

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        "<main>Loading<span hidden>No rows</span></main>"
        '<div id="list"></div><button id="next" disabled>Next</button>'
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "nextd", "header", "title", "empty"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "empty": marker,
            },
        )
        assert kernel.page.locator(marker).count() == 1
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title"},
        )
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize("pick", [False, "any", True])
def test_a_page_change_found_by_a_read_only_look_halts_stale(
    env: Env, pick: Any
) -> None:
    # Codex R49: a box checked during a fallback header query came back
    # as the "moved" marker, a string, which the look then disposed of as
    # a handle: AttributeError, not STALE_PAGE. Every look halts STALE_PAGE.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _CHECKED_ROWS_SITE,
            ("item", "next", "nextd", "header", "dhead", "title"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                # role= is matched by Playwright alone: the one look whose
                # query is still apart from its read (Codex R50).
                "dhead": "#detail >> role=radio[checked=true]",
                "title": "#detail .t",
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="dhead",
            detail_ready_anchor="title",
            empty_anchor=None,
            fields={"title": "title"},
        )
        page = kernel.page
        handles = _live_handles(page)
        before = handles()
        query = page.query_selector_all

        def flipping(sel: str) -> Any:
            found = query(sel)
            page.evaluate("pick(1)")
            return found

        page.query_selector_all = flipping  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            pager._look("dhead", pick=pick)
        assert exc.value.code == "STALE_PAGE"
        assert handles() == before
        assert not _watch_left(page)
    finally:
        context.close()


@pytest.mark.parametrize("look", ["fields", "rows", "look", "empty"])
def test_a_failing_fallback_query_ends_the_watch_and_lets_every_handle_go(
    env: Env, look: str
) -> None:
    # Codex R49: a valid field selector, then one Playwright refuses: the
    # second query threw before the try, leaving the first query's handles,
    # the document watch and the wrapped checkbox setter behind. The watch
    # is guarded from the moment it is set: whatever query fails, every
    # handle goes, the watch ends and every setter is put back.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    bad = "#detail >> .t:nope("
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _CHECKED_ROWS_SITE,
            ("item", "next", "nextd", "header", "title", "status", "empty"),
            {
                "item": "#list >> .item" if look != "rows" else bad,
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "title": "#detail >> .opt .t" if look != "look" else bad,
                "status": bad,
                "empty": bad,
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title", "status": "status"},
        )
        page = kernel.page
        handles = _live_handles(page)
        before = handles()
        with pytest.raises(Exception):  # noqa: B017 - Playwright refuses it
            if look == "fields":
                pager.read_detail()
            elif look == "rows":
                pager.list_snapshot()
            elif look == "look":
                pager._look("title", pick=False)
            else:
                pager.empty_without_items()
        assert handles() == before
        assert not _watch_left(page)
    finally:
        context.close()


def test_twenty_pointings_at_next_hold_no_more_browser_handles(env: Env) -> None:
    # Codex R49: each point_at_next() left seven handles behind (0 to 140
    # over 20). The aim's handles are let go as it is replaced: only the
    # one the pointer rests on is held.
    site = _scroll_site("").replace(' style="display:none">Next', ">Next")
    context, pager = _scroll_pager(env, site)
    try:
        handles = _live_handles(pager.k.page)
        pager.point_at_next()
        held = handles()
        for _ in range(20):
            pager.point_at_next()
        assert handles() <= held
    finally:
        context.close()


def test_open_and_back_cycles_hold_no_more_browser_handles(env: Env) -> None:
    # Codex R49: three open/back cycles left 6, 12, then 18 handles. Each
    # press lets go of every handle it took: none grows cycle to cycle.
    context, pager = _view_detail_pager(env)
    try:
        handles = _live_handles(pager.k.page)
        before = handles()
        counts = []
        for i in range(3):
            _count, digest = pager.list_snapshot()
            pager.open_item(i, digest)
            assert pager.read_detail()["title"] == f"Item {i + 1}"
            pager.back()
            counts.append(handles())
        assert counts == [before] * 3
    finally:
        context.close()


# --- Codex R50: BFC floats, one-task selectors, form controls, markers ------


@pytest.mark.parametrize(
    "floated",
    [
        "b{display:contents}b i{float:left;width:140px;height:15px}",
        'b{display:contents}b::before{content:"";float:left;width:140px;height:15px}',
    ],
    ids=["descendant", "wrapper-pseudo"],
)
def test_an_in_flow_child_beside_a_nested_float_is_never_read_past(
    env: Env, floated: str
) -> None:
    # Codex R50: a 1x1 block in flow beside the R49 nested float placed
    # "From" after itself before any float was looked for: a, which shows
    # "To From", was read "From To" and pressed. Every float inside the
    # control is looked for before the text is placed by any child.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f"{floated}u{{display:block;width:1px;height:1px}}"
        "button::after{display:block}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:83px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><b><i></i></b><u></u>'
        '<span class="m">To</span></button> '
        '<button id="b" class="option"><b><i></i></b><u></u>'
        '<span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "position:absolute",
        "position:fixed",
        "position:absolute;display:flow-root",
        "position:absolute;overflow:hidden",
    ],
)
def test_a_float_kept_inside_its_own_formatting_context_reads(
    env: Env, wrapper: str
) -> None:
    # Codex R50: a decorative icon floated inside a position:absolute
    # wrapper halted STALE_PAGE, though no float escapes a box that sets
    # up its own formatting context to push the generated text aside.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f".w{{{wrapper};left:0;top:0}}"
        ".w i{float:left;width:10px;height:10px}"
        '#go::after{content:"Continue"}#no::after{content:"Cancel"}</style>'
        '<span class="modal-title">Save changes?</span>'
        '<button id="go" class="option"><span class="w"><i></i></span></button> '
        '<button id="no" class="option"><span class="w"><i></i></span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


def test_a_floated_wrapper_is_a_float_beside_the_text_however_it_is_set(
    env: Env,
) -> None:
    # Codex R50: a box that sets up its own formatting context keeps the
    # floats inside it, but floated itself it pushes the text aside.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        ".w{float:left;display:flow-root;width:140px;height:15px}"
        "button::after{display:block}"
        '#a::after{content:"From"}#b::after{content:"To"}'
        ".m{position:absolute;left:83px;top:0}</style>"
        '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><span class="w"></span>'
        '<span class="m">To</span></button> '
        '<button id="b" class="option"><span class="w"></span>'
        '<span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


_BOUND_VALIDITY_SITE = _VALIDITY_SITE.replace(
    "<script>",
    "<script>const bound = HTMLInputElement.prototype.setCustomValidity;"
    "window.pickBound = n => document.querySelectorAll('#detail input.v')"
    ".forEach((c, i) => bound.call(c, i === n ? '' : 'Not this one'));",
)


def test_a_validity_set_through_a_bound_setter_is_read_at_one_instant(
    env: Env,
) -> None:
    # Codex R50: setCustomValidity bound before any watch began made Beta
    # :valid for the header's own query and Alpha again right after: the
    # watch saw no call, and Beta's header came back over Alpha's fields.
    # Header and fields are matched and read in one task now, Playwright
    # never asked: no query is left to fall between.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _BOUND_VALIDITY_SITE,
            ("item", "next", "nextd", "header", "dhead", "title", "status"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "dhead": "#detail >> .opt:has(input:valid) .h",
                "title": "#detail >> .opt:has(input:valid) .t",
                "status": "#detail >> .opt:has(input:valid) .s",
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="dhead",
            detail_ready_anchor="title",
            empty_anchor=None,
            fields={"title": "title", "status": "status"},
        )
        page = kernel.page
        query = page.query_selector_all
        calls: list[str] = []

        def flipping(sel: str) -> Any:
            # Beta for the header's own query alone, Alpha again at once.
            calls.append(sel)
            if ".h" not in sel:
                return query(sel)
            page.evaluate("pickBound(1)")
            try:
                return query(sel)
            finally:
                page.evaluate("pickBound(0)")

        page.query_selector_all = flipping  # type: ignore[method-assign]
        assert pager.read_detail_snapshot() == (
            "Alpha",
            {"title": "A", "status": "Closed"},
        )
        assert calls == []
    finally:
        context.close()


#: Two option rows, the second valid and checked; a shadow host; three
#: list rows, the second hidden; a hidden "No rows" marker.
_PW_SELECTORS_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="list"><div class="item">Row 1</div>'
    '<div class="item" style="display:none">Row 2</div>'
    '<div class="item">Row 3</div></div><p id="empty" hidden>No rows</p>'
    '<div id="detail"><p class="opt"><input class="v" required>'
    '<input type="checkbox" class="c"><span class="h">Alpha</span>'
    '<span class="t">A</span> <span class="s">Closed</span></p>'
    '<p class="opt"><input class="v" required value="x">'
    '<input type="checkbox" class="c" checked><span class="h">Beta</span>'
    '<span class="t">B</span> <span class="s">Open</span></p>'
    '<my-host id="host"></my-host></div>'
    '<button id="next" disabled>Next</button><script>'
    "document.getElementById('host').attachShadow({mode: 'open'}).innerHTML ="
    ' \'<p class="opt"><span class="sh">Shadow</span></p>\';'
    "</script></body></html>"
)


@pytest.mark.parametrize(
    ("title", "want"),
    [
        ("#detail >> .opt:has(input.v:valid) .t", "B"),
        ("#detail >> .opt:has(input:checked) .t", "B"),
        (".opt:has-text('Beta') .t", "B"),
        ('.opt >> text="B"', "B"),
        ('.t:text-is("B")', "B"),
        ('.t:text-matches("^B$")', "B"),
        ('.t:TEXT-IS("B")', "B"),
        ('.t:t\\65xt-is("B")', "B"),
        (".t:not(:has-text('A'))", "B"),
        (".t >> nth=1", "B"),
        ("css=.opt:nth-of-type(2) .t", "B"),
        ("css:light=#detail .t >> nth=-1", "B"),
        ("#detail .t:visible >> nth=1", "B"),
        (".opt:is(:has(.c:checked)) >> .t", "B"),
        ("#detail >> .opt >> visible=true >> nth=1 >> .t", "B"),
        ("#host >> .sh", "Shadow"),
        (".opt:has(.sh) .sh", "Shadow"),
        ("text=Shadow", "Shadow"),
        ("id=host >> .sh", "Shadow"),
    ],
)
def test_a_playwright_selector_is_read_in_one_task_as_playwright_reads_it(
    env: Env, title: str, want: str
) -> None:
    # Codex R50: a selector only Playwright parses was found by Playwright
    # queries apart from the read; every one of these is matched in the
    # read's own task now, as Playwright matches it, Playwright never asked.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _PW_SELECTORS_SITE,
            ("item", "next", "nextd", "header", "dhead", "title", "empty"),
            {
                "item": "#list >> .item:visible",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "dhead": "#detail >> .opt:has(input.v:valid) .h",
                "title": title,
                "empty": "#empty >> visible=true",
            },
        )
        page = kernel.page
        assert page.locator(title).first.inner_text() == want
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="dhead",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title"},
        )
        calls: list[str] = []
        query = page.query_selector_all

        def counted(sel: str) -> Any:
            calls.append(sel)
            return query(sel)

        page.query_selector_all = counted  # type: ignore[method-assign]
        assert pager.read_detail_snapshot() == ("Beta", {"title": want})
        assert pager.list_snapshot()[0] == 2
        assert pager.empty_without_items() is False
        assert calls == []
    finally:
        context.close()


@pytest.mark.parametrize("look", ["fields", "rows", "empty"])
def test_a_selector_no_one_task_can_match_is_refused_never_queried(
    env: Env, look: str
) -> None:
    # Codex R50: a selector no one task can match (role=, xpath=) is never
    # found by Playwright queries apart from the read: the look halts.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            _PW_SELECTORS_SITE,
            ("item", "next", "nextd", "header", "title", "empty"),
            {
                "item": {
                    "rows": "xpath=//div[@id='list']/div",
                    "empty": "role=row",
                }.get(look, ".item"),
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "title": "role=heading" if look == "fields" else ".t",
                "empty": "#empty",
            },
        )
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title"},
        )
        page = kernel.page
        calls: list[str] = []
        page.query_selector_all = calls.append  # type: ignore[method-assign,assignment]
        with pytest.raises(Escalation) as exc:
            if look == "fields":
                pager.read_detail_snapshot()
            elif look == "rows":
                pager.list_snapshot()
            else:
                pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
        assert calls == []
    finally:
        context.close()


@pytest.mark.parametrize("control", ["hidden", "select", "checkbox", "outside"])
def test_a_row_whose_form_sends_another_value_once_hovered_is_never_pressed(
    env: Env, control: str
) -> None:
    # Codex R50: a submit row of <form action="/detail"> holding a hidden
    # item_id A; pointerover set it to B: nothing in the row changed and
    # /detail?item_id=B opened. Every control the row's form submits is
    # part of the row.
    field, change = {
        "hidden": (
            '<input type="hidden" name="item_id" value="A">',
            "f.elements.item_id.value = 'B'",
        ),
        "select": (
            '<select name="item_id"><option>A</option><option>B</option></select>',
            "f.elements.item_id.selectedIndex = 1",
        ),
        "checkbox": (
            '<input type="checkbox" name="item_id" value="A">',
            "f.elements.item_id.checked = true",
        ),
        "outside": (
            '<input type="hidden" name="item_id" value="A" form="f">',
            "document.querySelector('[name=item_id]').value = 'B'",
        ),
    }[control]
    inside = "" if control == "outside" else field
    outside = field if control == "outside" else ""
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<form id="f" action="/detail">{inside}<div id="list">'
        '<button class="item" style="display:block">View detail</button>'
        f"</div></form>{outside}"
        '<div id="detail" hidden><span id="title"></span>'
        '<span id="status"></span><button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button><script>'
        "const f = document.getElementById('f');"
        "document.querySelector('.item').addEventListener('pointerover',"
        f" () => {{ {change}; }}, {{once: true}});"
        "</script></body></html>"
    )
    context, pager = _view_detail_pager(env, site)
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.url == "https://review.example/"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        'xpath=//main[span="No rows"]',
        'main >> internal:has="span:t\\\\65xt-is(\\"No rows\\")"',
        'main >> internal:has-text="No rows"i',
        "role=main",
        "*css=main >> text=No rows",
    ],
    ids=["xpath", "internal-has-escaped", "internal-has-text", "role", "capture"],
)
def test_a_marker_of_an_engine_not_read_here_never_ends_the_list(
    env: Env, marker: str
) -> None:
    # Codex R50: an xpath= marker, or internal:has with a CSS-escaped
    # :t\65xt-is, ended a page painting "Loading" beside a hidden "No rows"
    # with []: neither engine's ask of hidden text was checked for paint.
    # An empty-list marker is held to the engines read here alone.
    from openadapt.demo_synthesis import (
        _PlaywrightListDetailPager,
        collect_list_and_detail,
    )

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        "<main>Loading<span hidden>No rows</span></main>"
        '<div id="list"></div><button id="next" disabled>Next</button>'
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context,
            site,
            ("item", "next", "nextd", "header", "title", "empty"),
            {
                "item": "#list .item",
                "next": "#next:not([disabled])",
                "nextd": "#next[disabled]",
                "empty": marker,
            },
        )
        assert kernel.page.locator(marker).count() == 1
        pager = _PlaywrightListDetailPager(
            kernel,
            item_anchor="item",
            next_anchor="next",
            next_disabled_anchor="nextd",
            identity_anchor="header",
            detail_identity_anchor="header",
            detail_ready_anchor="title",
            empty_anchor="empty",
            fields={"title": "title"},
        )
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_cross_origin_visibility_checks_and_table_reads_hold_no_handles(
    env: Env,
) -> None:
    # Codex R50: is_visible() left the element's handle behind each time
    # the control was refused as cross-origin, and read_table() never let
    # go of the table's. Four of each hold no more handles than none.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<table id="t"><thead><tr><th>Name</th></tr></thead>'
        "<tbody><tr><td>Ana</td></tr></tbody></table>"
        '<iframe src="https://other.example/"></iframe></body></html>'
    )
    context = env.browser.new_context()
    try:
        context.route(
            "https://other.example/",
            lambda route: route.fulfill(
                content_type="text/html", body='<p id="far">Far</p>'
            ),
        )
        kernel = _site_kernel(context, site, ("header", "t", "far"), {})
        page = kernel.page
        page.wait_for_load_state("load")
        far = page.frames[1]
        handles = _live_handles(page)
        before = handles()
        page.query_selector = far.query_selector  # type: ignore[method-assign]
        for _ in range(4):
            with pytest.raises(Escalation) as exc:
                kernel.is_visible("far")
            assert exc.value.code == "CROSS_ORIGIN"
        assert handles() == before
        del page.query_selector
        for _ in range(4):
            assert kernel.read_table("t") == [{"Name": "Ana"}]
        assert handles() == before
    finally:
        context.close()


# --- Codex R51: whole selectors, box generation, option state, one forms table


def _r51_list_pager(env: Env, site: str, item: str, empty: str | None) -> Any:
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    context = env.browser.new_context()
    kernel = _site_kernel(
        context,
        site,
        ("item", "next", "nextd", "header", "title", "empty"),
        {
            "item": item,
            "next": "#next:not([disabled])",
            "nextd": "#next[disabled]",
            **({"empty": empty} if empty else {}),
        },
    )
    pager = _PlaywrightListDetailPager(
        kernel,
        item_anchor="item",
        next_anchor="next",
        next_disabled_anchor="nextd",
        identity_anchor="header",
        detail_identity_anchor="header",
        detail_ready_anchor="title",
        empty_anchor="empty",
        fields={"title": "title"},
    )
    return context, pager


@pytest.mark.parametrize(
    "item",
    [
        '.absent >> internal:or="#live"',
        ".absent >> #live:scope(.x)",
        '.absent >> :is(#live, b:text-matches("("))',
        ".absent >> text=/(/",
        ".absent >> nth=x",
    ],
    ids=["engine", "scope-argument", "nested-regex", "text-regex", "nth"],
)
def test_a_selector_unsupported_past_an_empty_part_is_refused(
    env: Env, item: str
) -> None:
    # Codex R51: ".absent >> internal:or=..." matched nothing in its first
    # part, so the engine after it was never asked and the visible row
    # Playwright finds was read as no row: [] beside a shown "No rows".
    # The whole selector, every part and every nested argument, is
    # checked before any part is matched.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><div id="live">Row</div></div><p id="empty">No rows</p>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, item, "#empty")
    try:
        if "internal:or" in item:
            assert pager.k.page.locator(item).count() == 1
        for look in (pager.list_snapshot, pager.empty_without_items):
            with pytest.raises(Escalation) as exc:
                look()
            assert exc.value.code == "STALE_PAGE"
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_chained_marker_unsupported_past_an_empty_part_is_refused(
    env: Env,
) -> None:
    # Codex R51: a chained marker's CSS step is checked whole too, though
    # the step before it matched nothing.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><main><p>No rows</p></main>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(
        env, site, "#list .item", "text=Absent >> p:scope(.x)"
    )
    try:
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


_R51_FLOAT_CSS = (
    "<style>button{font:16px monospace;padding:0;text-align:left;"
    "width:300px;height:24px;position:relative}"
    "b{%s}b i{float:left;width:140px;height:15px}"
    "u{display:block;width:1px;height:1px}button::after{display:block}"
    '#a::after{content:"From"}#b::after{content:"To"}'
    ".m{position:absolute;left:83px;top:0}</style>"
)


@pytest.mark.parametrize(
    "wrapper",
    [
        "display:contents;overflow:hidden",
        "display:contents;position:absolute",
        "display:contents;contain:paint",
        "display:inline;overflow:hidden",
        "display:inline;contain:layout",
    ],
)
def test_a_float_in_a_box_that_sets_up_no_context_is_never_read_past(
    env: Env, wrapper: str
) -> None:
    # Codex R51: overflow:hidden on a display:contents (no box at all) or
    # display:inline wrapper (overflow and containment set up a context
    # only on a block container) was read as keeping the float inside it:
    # a, which shows "To From", read "From To" and was pressed.
    site = _modal_site(
        _R51_FLOAT_CSS % wrapper + '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><b><i></i></b><u></u>'
        '<span class="m">To</span></button> '
        '<button id="b" class="option"><b><i></i></b><u></u>'
        '<span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "display:flow-root",
        "display:block;overflow:hidden",
        "display:inline;position:absolute",
        "display:inline-block",
    ],
)
def test_a_float_kept_by_a_block_container_s_own_context_reads(
    env: Env, wrapper: str
) -> None:
    # Codex R51: a block container with overflow:hidden, a flow-root, an
    # inline-block or an inline blockified by position:absolute keeps its
    # float inside: still read.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f".w{{{wrapper};left:0;top:0}}"
        ".w i{float:left;width:10px;height:10px}"
        '#go::after{content:"Continue"}#no::after{content:"Cancel"}</style>'
        '<span class="modal-title">Save changes?</span>'
        '<button id="go" class="option"><span class="w"><i></i></span></button> '
        '<button id="no" class="option"><span class="w"><i></i></span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


def _r51_form_site(fields: str, change: str, rows: int = 1) -> str:
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<form id="f" action="/detail">{fields}<div id="list">'
        + "".join(
            f'<button class="item" name="row" value="{i}" style="display:block">'
            f"View detail {i}</button>"
            for i in range(rows)
        )
        + "</div></form>"
        '<div id="detail" hidden><span id="title"></span>'
        '<span id="status"></span><button id="back">Back</button></div>'
        '<button id="next" disabled>Next</button><script>'
        "const f = document.getElementById('f');"
        "for (const b of document.querySelectorAll('.item'))"
        " b.addEventListener('pointerover',"
        f" () => {{ {change}; }}, {{once: true}});"
        "</script></body></html>"
    )


@pytest.mark.parametrize(
    ("fields", "change"),
    [
        (
            '<select name="category"><option>A</option><option>B</option></select>',
            "f.elements.category.options[0].disabled = true",
        ),
        (
            '<select name="category"><optgroup label="G"><option>A</option>'
            "</optgroup><option>B</option></select>",
            "f.querySelector('optgroup').disabled = true",
        ),
        (
            '<fieldset><input type="hidden" name="item_id" value="A"></fieldset>',
            "f.querySelector('fieldset').disabled = true",
        ),
        (
            '<select name="category"><option>A</option><option>B</option></select>',
            "f.elements.category.multiple = true",
        ),
        (
            '<input name="note" value="x">',
            "f.elements.note.setAttribute('dirname', 'note.dir')",
        ),
        (
            '<input name="note" value="x">',
            "f.setAttribute('accept-charset', 'iso-8859-1')",
        ),
        (
            '<input name="note" value="x" list="d"><datalist id="d"></datalist>',
            "document.getElementById('d').append(f.elements.note)",
        ),
    ],
    ids=[
        "option",
        "optgroup",
        "fieldset",
        "multiple",
        "dirname",
        "charset",
        "datalist",
    ],
)
def test_a_row_whose_form_submits_otherwise_once_hovered_is_never_pressed(
    env: Env, fields: str, change: str
) -> None:
    # Codex R51: the form sent category=A; pointerover disabled the
    # selected option (or its optgroup), so A was no longer submitted,
    # and the digest, blind to an option's disabled state, let the row
    # open with nothing sent. Whatever changes what the form submits
    # changes the row.
    context, pager = _view_detail_pager(env, _r51_form_site(fields, change))
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert pager.k.page.url == "https://review.example/"
    finally:
        context.close()


def test_rows_sharing_one_form_are_read_with_that_form_once(env: Env) -> None:
    # Codex R51: 100 submit rows of one form each carried every control of
    # it: the look grew from 12,871 to 493,061 characters. The form is
    # read once, each row naming it; a control changed on hover is still
    # another list.
    from openadapt.demo_synthesis import _ROWS_JS

    fields = "".join(
        f'<input type="hidden" name="h{i}" value="{i}">' for i in range(100)
    )
    site = _r51_form_site(fields, "f.elements.h50.value = 'B'", rows=100)
    context, pager = _view_detail_pager(env, site)
    try:
        page = pager.k.page
        assert page.evaluate(_ROWS_JS, ["#list .item", False, None])[0] == (
            "openadapt:ask-formdata"
        )
        assert pager.k._mark_formdata_heard() is True
        page.evaluate(_ROWS_JS, ["#list .item", False, True])
        started = time.perf_counter()
        got = page.evaluate(_ROWS_JS, ["#list .item", False, True])
        took = time.perf_counter() - started
        size = len(json.dumps(got))
        assert len(got[0]) == 100
        assert size < 40_000, size
        assert took < 0.5, took
        count, digest = pager.list_snapshot()
        assert count == 100
        with pytest.raises(Escalation) as exc:
            pager.open_item(50, digest)
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


_R51_SOFT_HYPHEN_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div class="r"><b class="k">In&shy;voice</b><i class="v">one</i></div>'
    '<div class="r"><b class="k">Invoice</b><i class="v">two</i></div>'
    "</body></html>"
)


@pytest.mark.parametrize(
    "selector",
    [
        '.r:has-text("Invoice") >> .v',
        '.r:has(b:text-is("Invoice")) .v',
        "b:text('Invoice')",
        'text="Invoice"',
        "text=Invoice",
        'internal:text="Invoice"s',
        "b:text-matches('^Invoice$')",
    ],
)
def test_soft_hyphens_are_matched_as_the_installed_playwright_matches_them(
    env: Env, selector: str
) -> None:
    # Codex R51: Playwright 1.44 keeps U+00AD in text (1.51 on drops it):
    # native 1.44 found only row 2 for .r:has-text("Invoice") >> .v, while
    # the port, stripping it as 1.61 does, read row 1. The port matches
    # text as the Playwright installed here does.
    from openadapt.demo_synthesis import _LOOK_JS

    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, _R51_SOFT_HYPHEN_SITE, ("header",), {})
        page = kernel.page
        native = page.evaluate(
            "els => els.map(e => e.textContent)", page.query_selector_all(selector)
        )
        port = page.evaluate(
            "raw => {" + _LOOK_JS + "return pqAll(raw).map(e => e.textContent); }",
            selector,
        )
        assert port == native
    finally:
        context.close()


def test_soft_hyphen_handling_follows_the_installed_playwright_version() -> None:
    # Codex R51: U+00AD is dropped from text from Playwright 1.51.0 on.
    from openadapt import demo_synthesis as ds

    assert ds._pw_drops_soft_hyphen("1.44.0") is False
    assert ds._pw_drops_soft_hyphen("1.50.1") is False
    assert ds._pw_drops_soft_hyphen("1.51.0") is True
    assert ds._pw_drops_soft_hyphen("1.61.0") is True
    assert ds._pw_drops_soft_hyphen(None) is True
    assert ds._pw_spaces("In­voice") == (
        "Invoice" if ds._PW_DROPS_SOFT_HYPHEN else "In­voice"
    )


@pytest.mark.parametrize(
    "marker",
    [
        "text:light=No rows",
        'text:light="No rows"',
        "css:light=#empty",
        "id:light=empty",
        "data-testid:light=e",
        "main >> text:light=No rows",
        "main >> css:light=p",
    ],
)
def test_an_empty_marker_of_every_light_engine_ends_a_list_as_shown(
    env: Env, marker: str
) -> None:
    # Codex R51: "text:light=No rows" passed the marker allow-list but was
    # never read by its text as shown: the visible marker halted
    # STALE_PAGE instead of ending the empty list, as "text=No rows" does.
    # Where the Playwright installed refuses the engine (text:light,
    # id:light, data-testid:light from 1.58 on), so is the marker, up front.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    def site(style: str) -> str:
        return (
            '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
            '<div id="list"></div><main><p id="empty" data-testid="e"'
            f' style="{style}">No rows</p></main>'
            '<button id="next" disabled>Next</button></body></html>'
        )

    refused = any(
        name in ds._PW_REFUSED_ENGINES for name, *_r in ds._selector_parts(marker)
    )
    context, pager = _r51_list_pager(env, site(""), "#list .item", marker)
    try:
        if refused:
            with pytest.raises(Escalation) as exc:
                pager.empty_without_items()
            assert exc.value.code == "STALE_PAGE"
            with pytest.raises(sync_api.Error):
                pager.k.page.locator(marker).count()
            return
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()
    context, pager = _r51_list_pager(
        env, site("visibility:hidden"), "#list .item", marker
    )
    try:
        assert pager.empty_without_items() is False
    finally:
        context.close()


def test_a_light_text_marker_never_reads_text_in_a_shadow_root(env: Env) -> None:
    # Codex R51: text:light matches no element inside a shadow root, as
    # Playwright's light engines match: "No rows" shown only there is no
    # empty list for it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><my-host id="host"></my-host>'
        '<button id="next" disabled>Next</button><script>'
        "document.getElementById('host').attachShadow({mode: 'open'})"
        ".innerHTML = '<p>No rows</p>';</script></body></html>"
    )
    from openadapt import demo_synthesis as ds

    context, pager = _r51_list_pager(env, site, "#list .item", "text:light=No rows")
    try:
        assert pager.k.page.locator("text:light=No rows").count() == 0
        assert pager.k.page.locator("text=No rows").count() == 1
        if "text:light" in ds._PW_REFUSED_ENGINES:
            with pytest.raises(Escalation) as exc:
                pager.empty_without_items()
            assert exc.value.code == "STALE_PAGE"
        else:
            assert pager.empty_without_items() is False
    finally:
        context.close()


def test_light_engines_follow_the_installed_playwright_version() -> None:
    # Codex R51: Playwright refuses text:light, id:light and the data-test*
    # :light engines from 1.58.0 on (css:light stays): refused here too.
    from openadapt import demo_synthesis as ds

    assert ds._pw_refuses_light("1.44.0") is False
    assert ds._pw_refuses_light("1.57.0") is False
    assert ds._pw_refuses_light("1.58.0") is True
    assert ds._pw_refuses_light(None) is True
    assert "css:light" in ds._MARKER_ENGINES
    assert not ds._PW_REFUSED_ENGINES & ds._MARKER_ENGINES
    assert ("text:light" in ds._TEXT_ENGINES) is not bool(ds._PW_REFUSED_ENGINES)


# --- Codex R52: header on hover, submitted payload, CSS spaces, markers ------


def test_a_list_header_changed_as_the_pointer_comes_stops_before_the_press(
    env: Env,
) -> None:
    # Codex R52: pointerover changed only the list's identity header; the
    # rows read the same, so the press went out (row 1 opened) and the run
    # halted WRONG_RECORD only after it. The header is read again with the
    # pointer on the row, before the button goes down.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _VIEW_DETAIL_SITE.replace(
        "</script>",
        "window.downs = 0;"
        "for (const t of ['pointerdown', 'mousedown', 'click'])"
        " document.addEventListener(t, () => { window.downs++; }, true);"
        "list.children[0].addEventListener('pointerover', () => {"
        " document.getElementById('header').textContent = 'Lopez, Ben'; },"
        " {once: true});</script>",
    )
    context, pager = _view_detail_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "WRONG_RECORD"
        assert pager.k.page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


_R52_FACE = (
    "class XId extends HTMLElement { static formAssociated = true;"
    " constructor() { super(); this.i = this.attachInternals();"
    " this.i.setFormValue('A'); } }"
    "customElements.define('x-id', XId);"
)


@pytest.mark.parametrize(
    ("fields", "change"),
    [
        ('<x-id name="id"></x-id>', "f.querySelector('x-id').i.setFormValue('B')"),
        (
            '<input name="note" value="x" dirname="note.dir">',
            "f.elements.note.dir = 'rtl'",
        ),
        (
            '<input name="note" value="x" dirname="note.dir">',
            "document.documentElement.dir = 'rtl'",
        ),
    ],
    ids=["set-form-value", "dirname-own-dir", "dirname-inherited-dir"],
)
def test_a_row_whose_form_payload_changes_once_hovered_is_never_pressed(
    env: Env, fields: str, change: str
) -> None:
    # Codex R52: a form-associated element sent id=A; on hover
    # ElementInternals.setFormValue("B") changed what the form submits
    # with no .value to see, and /detail?id=B opened. A dirname input
    # turned rtl on hover sent note.dir=rtl. The payload the form would
    # submit (FormData) is part of the row.
    site = _r51_form_site(fields, change)
    site = site.replace("<script>", f"<script>{_R52_FACE}", 1)
    context, pager = _view_detail_pager(env, site)
    try:
        page = pager.k.page
        before = page.evaluate("[...new FormData(f)].map(String)")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.url == "https://review.example/"
        assert page.evaluate("[...new FormData(f)].map(String)") != before
    finally:
        context.close()


@pytest.mark.parametrize(
    ("site", "item", "empty"),
    [
        (
            '<div id="list"><a class="g&nbsp;row" href="#1">One</a>'
            '<span class="g"><row>Two</row></span></div>',
            ".g\u00a0row",
            None,
        ),
        (
            '<div id="list"></div><p class="no&nbsp;rows">No rows</p>',
            "#list .item",
            'p.no\u00a0rows:has-text("No rows")',
        ),
    ],
    ids=["item", "marker"],
)
def test_a_no_break_space_in_css_is_part_of_the_name_not_a_combinator(
    env: Env, site: str, item: str, empty: str | None
) -> None:
    # Codex R52: ".g\u00a0row" is one class to CSS (U+00A0 is a name
    # character; CSS whitespace is space, tab, CR, LF and FF alone), and
    # Playwright found the element of that class; the pager read U+00A0 as
    # a descendant combinator and pressed the <row> inside .g.
    page_html = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'{site}<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, page_html, item, empty)
    try:
        page = pager.k.page
        if empty is None:
            assert page.locator(item).count() == 1
            assert [r[0] for r in pager._rows()[0]] == ["One"]
            assert pager.list_snapshot()[0] == 1
        else:
            assert page.locator(empty).count() == 1
            assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    ("item", "empty"),
    [
        (":is(#item, ::before)", None),
        (":where(.x, #item::after)", None),
        (":not(::before) >> #item", None),
        ("#item::before", None),
        ("#list .item", '#empty:has-text("No rows"), #bad:text-matches("(")'),
        ("#list .item", '#bad:text-matches("("), #empty:has-text("No rows")'),
    ],
    ids=["is", "where", "not", "top", "later-branch", "first-branch"],
)
def test_a_selector_playwright_refuses_anywhere_in_it_is_refused_whole(
    env: Env, item: str, empty: str | None
) -> None:
    # Codex R52: Playwright refuses ":is(#item, ::before)" (a pseudo-element
    # is no selector, nested or not); the pager counted #item and pressed
    # it. A marker whose second branch held a malformed regex ended the
    # list on its first branch, the second never checked.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><a id="item" class="row" href="#1">Row</a></div>'
        '<p id="empty">No rows</p><button id="next" disabled>Next</button>'
        "</body></html>"
    )
    if empty:
        site = site.replace('<a id="item" class="row" href="#1">Row</a>', "")
    context, pager = _r51_list_pager(env, site, item, empty)
    try:
        if empty:
            # Playwright never compiles a regex no element reaches.
            assert pager.k.page.locator(empty).count() == 1
        else:
            with pytest.raises(sync_api.Error):
                pager.k.page.locator(item).count()
        looks = [pager.empty_without_items] if empty else [pager.list_snapshot]
        for look in looks:
            with pytest.raises(Escalation) as exc:
                look()
            assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_light_text_marker_reads_only_light_text_as_shown(env: Env) -> None:
    # Codex R52 (Playwright 1.44): "No rows" right in an open shadow root
    # and a transparent light-DOM copy no slot takes: text:light matched
    # only the copy, which shows nothing, yet the empty check read the
    # host's painted shadow text and ended the list with []. A light text
    # marker is read by the light tree it matches in, on the element it
    # matches.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div id="host">'
        '<span style="color:transparent">No rows</span></div>'
        '<button id="next" disabled>Next</button><script>'
        "document.getElementById('host').attachShadow({mode: 'open'})"
        ".append('No rows');</script></body></html>"
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" in ds._PW_REFUSED_ENGINES:
            with pytest.raises(Escalation) as exc:
                pager.empty_without_items()
            assert exc.value.code == "STALE_PAGE"
            return
        found = pager.k.page.locator(marker)
        assert found.count() == 1 and not found.is_visible()
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker", ["text:light=No rows", "id:light=empty", "data-testid:light=e"]
)
def test_a_light_engine_this_playwright_refuses_halts_at_every_look(
    env: Env, marker: str
) -> None:
    # Codex R52 (Playwright 1.61): empty_without_items() refused
    # text:light (STALE_PAGE), but collect_list_and_detail() first asked
    # Playwright itself whether the marker shows and raised its raw Error.
    # Every look refuses an engine this Playwright refuses before asking it.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><p id="empty" data-testid="e">No rows</p>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    refused = marker.split("=")[0] in ds._PW_REFUSED_ENGINES
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        identity = {"last": "Rivera", "first": "Ana"}
        if not refused:
            assert pager.empty_shown() is True
            assert (
                collect_list_and_detail(
                    pager, identity=identity, settle_polls=2, settle_s=0.01
                )
                == []
            )
            return
        with pytest.raises(sync_api.Error):
            pager.k.page.locator(marker).count()
        for look in (
            pager.empty_shown,
            pager.empty_without_items,
            lambda: pager.k.is_visible("empty"),
            lambda: collect_list_and_detail(
                pager, identity=identity, settle_polls=2, settle_s=0.01
            ),
        ):
            with pytest.raises(Escalation) as exc:
                look()
            assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "display:block;columns:1",
        "display:block;column-width:40px",
        "display:flow-root list-item;list-style:none",
        "display:block list-item;overflow:hidden;list-style:none",
    ],
    ids=["columns-1", "column-width", "flow-root-list-item", "block-list-item"],
)
def test_a_float_kept_by_a_multicol_or_multi_keyword_context_reads(
    env: Env, wrapper: str
) -> None:
    # Codex R52: a floated 10px icon in a "display: block; columns: 1" box
    # (a multi-column container) or a "display: flow-root list-item" box
    # halted STALE_PAGE: both set up their own formatting context, which
    # keeps the float inside.
    site = _modal_site(
        "<style>button{font:16px monospace;padding:0;text-align:left;"
        "width:300px;height:24px;position:relative}"
        f".w{{{wrapper};left:0;top:0}}"
        ".w i{float:left;width:10px;height:10px}"
        '#go::after{content:"Continue"}#no::after{content:"Cancel"}</style>'
        '<span class="modal-title">Save changes?</span>'
        '<button id="go" class="option"><span class="w"><i></i></span></button> '
        '<button id="no" class="option"><span class="w"><i></i></span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


def test_a_column_spanner_outside_a_multicol_box_keeps_no_float(env: Env) -> None:
    # Codex R52: column-span: all sets up a context only on a spanner in a
    # multi-column container; elsewhere it keeps nothing, and a, which
    # shows "To From", is never read "From To".
    site = _modal_site(
        (_R51_FLOAT_CSS % "display:block;column-span:all")
        + '<span class="modal-title">Copy which way?</span>'
        '<button id="a" class="option"><b><i></i></b><u></u>'
        '<span class="m">To</span></button> '
        '<button id="b" class="option"><b><i></i></b><u></u>'
        '<span class="m">From</span></button>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        with pytest.raises(Escalation):
            kernel.probe_modal()
        assert kernel.page.evaluate("window.presses") == []
    finally:
        context.close()


# --- Codex R53: header at the press, form fingerprint, selectors, slots -----


def _r53_header_site(script: str) -> str:
    """The 3-row list; every press counted (``window.downs``)."""
    return _VIEW_DETAIL_SITE.replace(
        "</script>",
        "window.downs = 0;"
        "for (const t of ['pointerdown', 'mousedown', 'click'])"
        " document.addEventListener(t, () => { window.downs++; }, true);"
        f"{script}</script>",
    )


def test_a_list_header_turned_a_moment_after_the_hover_stops_the_press(
    env: Env,
) -> None:
    # Codex R53: a pointerover handler turned only the header 60 ms later;
    # the header was read before the row, enabled and hit checks, and the
    # press went out on "Lopez, Ben". The header is the last look before
    # the button goes down: here the turn lands while the last of the
    # other checks runs (whatever the machine's speed), and nothing is
    # pressed.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r53_header_site(
        "list.children[0].addEventListener('pointerover', () => {"
        " window.hovering = true; setTimeout(() => {"
        " document.getElementById('header').textContent = 'Lopez, Ben';"
        " window.turned = true; }, 60); }, {once: true});"
    )
    context, pager = _view_detail_pager(env, site)
    try:
        kernel = pager.k
        aimed = kernel._still_aimed

        def still_aimed(*args: Any, **kwargs: Any) -> bool:
            ok = aimed(*args, **kwargs)
            if kernel.page.evaluate("!!window.hovering"):
                kernel.page.wait_for_function("window.turned === true")
            return ok

        kernel._still_aimed = still_aimed  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "WRONG_RECORD"
        assert kernel.page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


def test_a_list_header_turned_before_the_hover_is_never_taken_as_the_record(
    env: Env,
) -> None:
    # Codex R53: the header turned to "Lopez, Ben" while the step looked
    # for a dialog, right before open_item(): it took that header as its
    # own baseline and pressed row 1, the run halting only after. The
    # pager checks the record the collector checked, before any hover.
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _view_detail_pager(env, _r53_header_site(""))
    try:
        kernel = pager.k
        probe = kernel.probe_modal
        opening = pager.open_item
        armed: list[bool] = []

        def open_item(*args: Any) -> None:
            armed.append(True)
            opening(*args)

        def probing(*args: Any, **kwargs: Any) -> Any:
            if armed == [True]:
                armed.append(False)
                kernel.page.evaluate(
                    "document.getElementById('header').textContent = 'Lopez, Ben'"
                )
            return probe(*args, **kwargs)

        pager.open_item = open_item  # type: ignore[method-assign]
        kernel.probe_modal = probing  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "WRONG_RECORD"
        assert armed == [True, False]
        assert kernel.page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


def _r53_form_pager(
    env: Env, fields: str, change: str = "0", setup: str = ""
) -> tuple[Any, Any, list[str]]:
    """Three submit rows of one form (:func:`_r51_form_site`), ``setup``
    run first; every request the form sends to /detail kept."""
    site = _r51_form_site(fields, change, rows=3)
    site = site.replace("<script>", f"<script>{setup}", 1)
    context, pager = _view_detail_pager(env, site)
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    return context, pager, sent


_R53_FORMDATA_ONCE = (
    "window.fd = 0;"
    "document.getElementById('f').addEventListener('formdata', e => {"
    " window.fd++; e.formData.set('record', 'B'); }, {once: true});"
)


def test_reading_the_list_runs_none_of_the_page_s_formdata_listeners(
    env: Env,
) -> None:
    # Codex R53: one list_snapshot() built each form's payload (FormData)
    # four times for three submit rows, each firing "formdata": a one-shot
    # listener that set record=B ran there, and a person's own click then
    # sent A. A look builds no payload: no listener runs, B is still sent.
    fields = '<input type="hidden" name="record" value="A">'
    context, pager, sent = _r53_form_pager(env, fields, setup=_R53_FORMDATA_ONCE)
    try:
        page = pager.k.page
        count, digest = pager.list_snapshot()
        assert count == 3
        assert pager.list_snapshot() == (count, digest)
        assert page.evaluate("window.fd") == 0
        # Page code makes what the row sends: never pressed.
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.fd") == 0 and sent == []
        page.click("#list .item >> nth=0")
        page.wait_for_url("**/detail**")
        assert sent and "record=B" in sent[0] and "record=A" not in sent[0]
    finally:
        context.close()


def test_a_formdata_listener_that_drops_an_entry_on_hover_is_never_pressed(
    env: Env,
) -> None:
    # Codex R53: the form sent record=A&record=B; once hovered, a formdata
    # listener kept only B when the row was the submitter. The row's share
    # was taken as what it added, so the A it removed went unseen and B was
    # sent. What page code sends at the press is past reading: never
    # pressed.
    fields = (
        '<input type="hidden" name="record" value="A">'
        '<input type="hidden" name="record" value="B">'
    )
    setup = (
        "document.getElementById('f').addEventListener('formdata', e => {"
        " if (!window.hovered || !e.formData.has('row')) return;"
        " const kept = e.formData.getAll('record').filter(v => v !== 'A');"
        " e.formData.delete('record');"
        " for (const v of kept) e.formData.append('record', v); });"
    )
    context, pager, sent = _r53_form_pager(env, fields, "window.hovered = true", setup)
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == [] and pager.k.page.url == "https://review.example/"
    finally:
        context.close()


_R53_FILE = (
    "window.put = (text, at) => { const dt = new DataTransfer();"
    " dt.items.add(new File([text], 'a.txt',"
    " {type: 'text/plain', lastModified: 1000}));"
    " (at || document.getElementById('f')).elements.up.files = dt.files; };"
)


def test_a_file_put_in_another_s_place_on_hover_is_another_row(env: Env) -> None:
    # Codex R53: a 1-byte file "A" was replaced on hover by a 1-byte "B" of
    # the same name, size, type and time, and the row opened: a file is
    # read by what it holds too.
    fields = '<input type="file" name="up">'
    context, pager, sent = _r53_form_pager(
        env, fields, "put('B', f)", _R53_FILE + "window.onload = () => put('A');"
    )
    try:
        page = pager.k.page
        page.wait_for_function("document.getElementById('f').elements.up.files.length")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == [] and page.url == "https://review.example/"
        assert page.evaluate("f.elements.up.files[0].text()") == "B"
    finally:
        context.close()


def test_an_empty_file_input_reads_the_same_at_every_look(env: Env) -> None:
    # Codex R53: with no file chosen, Chromium gives the empty file it
    # sends a fresh time at every look: an unchanged form read 40 ms apart
    # halted STALE_PAGE. An empty file is read by its name and type alone.
    context, pager, sent = _r53_form_pager(env, '<input type="file" name="up">')
    try:
        _count, digest = pager.list_snapshot()
        time.sleep(0.05)
        assert pager.list_snapshot()[1] == digest
        time.sleep(0.05)
        pager.open_item(0, digest)
        assert len(sent) == 1 and "row=0" in sent[0]
    finally:
        context.close()


def test_a_snapshot_of_many_submit_rows_sharing_many_fields_stays_fast(
    env: Env,
) -> None:
    # Codex R53: the payload is read from the controls, never built per
    # row: 800 submit rows of one 800-field form read in one quick look.
    fields = "".join(
        f'<input type="hidden" name="h{i}" value="{i}">' for i in range(800)
    )
    site = _r51_form_site(fields, "0", rows=800)
    context, pager = _view_detail_pager(env, site)
    try:
        pager.list_snapshot()
        started = time.perf_counter()
        count, _digest = pager.list_snapshot()
        took = time.perf_counter() - started
        assert count == 800
        assert took < 2.0, took
    finally:
        context.close()


@pytest.mark.parametrize(
    "selector",
    [".g ", " .g", "css=.g ", ".g row"],
    ids=["trailing", "leading", "css-prefix", "interior"],
)
def test_a_selector_part_is_trimmed_as_playwright_trims_it(
    env: Env, selector: str
) -> None:
    # Codex R53: for ".g " Playwright trims the part (JavaScript's
    # trim takes U+00A0) and finds button One (class "g"); the pager's CSS
    # read kept the no-break space and pressed Two (class "g "). Each
    # part is trimmed so before its CSS is read; inside it, U+00A0 is still
    # a name character.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"><button class="g" style="display:block">One</button>'
        '<button class="g&nbsp;" style="display:block">Two</button>'
        '<button class="g&nbsp;row" style="display:block">Three</button></div>'
        '<button id="next" disabled>Next</button><script>window.presses = [];'
        "for (const b of document.querySelectorAll('#list button'))"
        " b.onclick = () => window.presses.push(b.textContent);"
        "</script></body></html>"
    )
    context, pager = _r51_list_pager(env, site, selector, None)
    try:
        page = pager.k.page
        native = [e.text_content() for e in page.query_selector_all(selector)]
        assert native == [r[0].strip() for r in pager._rows()[0]]
        assert native and native != ["Two"]
        pager.open_item(0, pager.list_snapshot()[1])
        assert page.evaluate("window.presses") == native[:1]
    finally:
        context.close()


def test_a_light_text_marker_reads_slots_in_the_order_they_paint(env: Env) -> None:
    # Codex R53 (Playwright 1.44): "No " and "rows" in two light spans whose
    # named slots render in reverse paint "rows No"; the marker read its
    # light spans in source order, "No rows", and collection ended with [].
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div id="host"><span slot="a">No </span>'
        '<span slot="b">rows</span></div>'
        '<button id="next" disabled>Next</button><script>'
        "document.getElementById('host').attachShadow({mode: 'open'}).innerHTML"
        ' = \'<slot name="b"></slot><slot name="a"></slot>\';'
        "</script></body></html>"
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        identity = {"last": "Rivera", "first": "Ana"}
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager, identity=identity, settle_polls=2, settle_s=0.01
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        ".flag/**/.end",
        ".flag/* a */.end",
        ".flag:not(/**/.x)",
        "body/**/>/**/.flag",
        ".flag /**/ .end",
        "css=.flag/**/.end",
        '.flag:has-text(/**/"No rows")',
    ],
)
def test_a_css_comment_in_a_marker_is_read_as_playwright_reads_it(
    env: Env, marker: str
) -> None:
    # Codex R53: ".flag/**/.end" finds the empty marker to Playwright (a
    # comment is a token boundary, no whitespace); the whole-marker check
    # refused it, STALE_PAGE. A comment is read as Playwright's tokenizer
    # reads it.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag end">No rows</div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        shown = pager.k.page.locator(marker).count() == 1
        assert pager.empty_without_items() is shown
        assert shown is (marker != ".flag /**/ .end")
    finally:
        context.close()


def test_an_unclosed_css_comment_in_a_marker_is_refused(env: Env) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag end">No rows</div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", ".flag/* .end")
    try:
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        'div >> internal:has="text:light=No rows"',
        'div >> internal:has-not="text:light=No rows"',
        'div >> internal:and="text:light=No rows"',
        'div >> internal:has="p >> internal:or=\\"text:light=No rows\\""',
    ],
    ids=["has", "has-not", "and", "nested-or"],
)
def test_an_engine_this_playwright_refuses_nested_anywhere_is_refused(
    env: Env, marker: str
) -> None:
    # Codex R53 (Playwright 1.58 on): text:light inside internal:has= got
    # past the refusal, which read the outer parts alone, and reached
    # Playwright's query: its raw Error. A refused engine nested anywhere
    # halts STALE_PAGE at every look.
    from openadapt import demo_synthesis as ds

    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div><p>No rows</p></div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.query_selector_all(marker)
            assert pager.empty_shown() is any(e.is_visible() for e in found)
            return
        if marker.startswith('div >> internal:has="text'):
            # Playwright raises for these; one it matches lazily (and, or)
            # may raise on another page: refused alike.
            with pytest.raises(sync_api.Error):
                pager.k.page.locator(marker).count()
        for look in (
            pager.empty_shown,
            pager.empty_without_items,
            lambda: pager.k.is_visible("empty"),
        ):
            with pytest.raises(Escalation) as exc:
                look()
            assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def _r53_spanner_site(wrap: str) -> str:
    """Two 300px two-column options, each a column spanner holding a 10px
    float, in ``wrap`` (``{}`` the spanner)."""
    option = wrap.format("<div class='s'><i></i></div>")
    return _modal_site(
        "<style>.option{display:block;columns:2;column-gap:0;font:16px monospace;"
        "width:300px;height:48px}"
        ".s{column-span:all}.s i{float:left;width:10px;height:10px}"
        '#go::after{content:"Continue"}#no::after{content:"Cancel"}</style>'
        '<span class="modal-title">Save changes?</span>'
        f'<div id="go" class="option">{option}</div> '
        f'<div id="no" class="option">{option}</div>'
    )


@pytest.mark.parametrize(
    "wrap",
    [
        "{}",
        "<div>{}</div>",
        "<div><div style='display:contents'>{}</div></div>",
        "<div style='position:relative;opacity:.9'><p>{}</p></div>",
    ],
    ids=["direct", "wrapped", "wrapped-contents", "wrapped-twice"],
)
def test_a_column_spanner_in_a_block_wrapper_keeps_its_float(
    env: Env, wrap: str
) -> None:
    # Codex R53: a column-span: all child holding a 10px float reads as its
    # own context as a direct child of a 300px two-column option, but in an
    # ordinary block wrapper only its parent was asked, and the dialog
    # halted STALE_PAGE. It spans the nearest multi-column box above it,
    # through ordinary block wrappers.
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, _r53_spanner_site(wrap), ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert widths == [300, 300]
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "transform:translate(0)",
        "translate:0 0",
        "filter:blur(0)",
        "will-change:transform",
        "contain:size",
        "container-type:inline-size",
        "float:left",
    ],
)
def test_a_column_spanner_kept_from_spanning_keeps_no_float(
    env: Env, wrapper: str
) -> None:
    # A wrapper Chromium keeps a spanner from spanning in (transformed,
    # filtered, contained, floated) sets up no context for it: the float it
    # holds is never taken as kept.
    site = _r53_spanner_site(f"<div style='{wrapper}'>{{}}</div>")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert all(w < 300 for w in widths), widths
        with pytest.raises(Escalation):
            kernel.probe_modal()
    finally:
        context.close()


def test_a_button_with_columns_lays_out_none(env: Env) -> None:
    # A button sets out no columns, whatever its column count: a spanner in
    # it spans nothing, and the float it holds is never taken as kept.
    site = _r53_spanner_site("{}").replace(
        '<div id="go" class="option">', '<button id="go" class="option">', 1
    )
    site = site.replace("</i></div></div> ", "</i></div></button> ", 1)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        assert kernel.page.evaluate("document.querySelector('#go p, #go .s') !== null")
        with pytest.raises(Escalation):
            kernel.probe_modal()
    finally:
        context.close()


# --- Codex R54: one last look, whole header, composed form walk, ... -------


def _r54_cover(page: Any) -> None:
    """A button put over row 0, counting what reaches it (``covered``)."""
    page.evaluate(
        "() => { const r = document.querySelector('#list .item').getBoundingClientRect();"
        " const b = document.createElement('button'); b.id = 'cover';"
        " b.textContent = 'Delete';"
        " b.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;"
        "width:${r.width}px;height:${r.height}px;z-index:9`;"
        " window.covered = 0;"
        " for (const t of ['pointerdown', 'mousedown', 'click'])"
        "  b.addEventListener(t, e => { window.covered++; e.stopPropagation(); });"
        " document.body.appendChild(b); }"
    )


def test_a_button_that_covers_the_row_during_the_last_look_takes_no_press(
    env: Env,
) -> None:
    # Codex R54: a pointerover handler put a button over row 0 while the
    # pager read the identity header, after the hit test (61 ms on 1.61,
    # 95 ms on 1.44): the button took the press and open_item() returned.
    # The target and the header are read in one task, the last before the
    # press: here the button comes once every other check passed.
    context, pager = _view_detail_pager(env, _r53_header_site(""))
    try:
        kernel = pager.k
        aimed = kernel._still_aimed

        def still_aimed(*args: Any, **kwargs: Any) -> bool:
            ok = aimed(*args, **kwargs)
            if kernel.page.evaluate("!document.getElementById('cover')"):
                _r54_cover(kernel.page)
            return ok

        kernel._still_aimed = still_aimed  # type: ignore[method-assign]
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest, {"last": "Rivera", "first": "Ana"})
        assert exc.value.code == "STALE_PAGE"
        page = kernel.page
        assert page.evaluate("[window.covered, window.downs, window.opened]") == [
            0,
            0,
            [],
        ]
    finally:
        context.close()


def test_a_button_scheduled_over_the_row_on_hover_takes_no_press(env: Env) -> None:
    # Codex R54 as reported: the button is scheduled on pointerover, a
    # moment later: whenever it lands before the last look, nothing is
    # pressed; landing after the press, it was pressed nothing either.
    site = _r53_header_site(
        "list.children[0].addEventListener('pointerover', () => {"
        " setTimeout(() => window.cover(), 20); }, {once: true});"
    )
    context, pager = _view_detail_pager(env, site)
    try:
        page = pager.k.page
        page.evaluate(
            "window.cover = () => {"
            " const r = document.querySelector('#list .item').getBoundingClientRect();"
            " const b = document.createElement('button'); b.id = 'cover';"
            " b.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;"
            "width:${r.width}px;height:${r.height}px;z-index:9`;"
            " window.covered = 0;"
            " for (const t of ['pointerdown', 'mousedown', 'click'])"
            "  b.addEventListener(t, e => { window.covered++; e.stopPropagation(); });"
            " document.body.appendChild(b); }"
        )
        _count, digest = pager.list_snapshot()
        try:
            pager.open_item(0, digest, {"last": "Rivera", "first": "Ana"})
        except Escalation as exc:
            assert exc.code == "STALE_PAGE"
        page.wait_for_function("!!document.getElementById('cover')")
        assert page.evaluate("window.covered") == 0
    finally:
        context.close()


def test_a_header_whose_record_number_turns_on_hover_opens_nothing(
    env: Env,
) -> None:
    # Codex R54: the run authorized the name shown ("Stone, Mira"); a hover
    # turned only the header's record number, ID 100 to ID 200. The name
    # still matched, and all three rows opened under ID 200. The whole
    # header is held as it read before the pointer came, beside the record
    # meant.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r53_header_site(
        "list.children[0].addEventListener('pointerover', () => {"
        " document.getElementById('header').textContent = 'Stone, Mira ID 200';"
        " }, {once: true});"
    ).replace("Rivera, Ana", "Stone, Mira ID 100")
    context, pager = _view_detail_pager(env, site)
    try:
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Stone", "first": "Mira"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "WRONG_RECORD"
        page = pager.k.page
        assert page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


def _r54_slotted_form_site(face: bool) -> str:
    """Three submit rows of a form slotted into a shadow root whose slot
    hears its ``formdata`` (record=A turned B, ``window.fd`` counted),
    with a form-associated element in the form when ``face``."""
    inner = '<x-face name="face"></x-face>' if face else ""
    site = _r51_form_site(
        '<input type="hidden" name="record" value="A">' + inner, "0", rows=3
    )
    site = site.replace('<form id="f"', '<div id="host"><form id="f"', 1)
    site = site.replace("</form>", "</form></div>", 1)
    setup = (
        "customElements.define('x-face', class extends HTMLElement {"
        " static formAssociated = true;"
        " constructor() { super(); this.attachInternals().setFormValue('v'); } });"
        "window.fd = 0;"
        "const root = document.getElementById('host').attachShadow({mode: 'open'});"
        "root.innerHTML = '<div><slot></slot></div>';"
        "root.querySelector('slot').addEventListener('formdata', e => {"
        " window.fd++; e.formData.set('record', 'B'); });"
    )
    return site.replace("<script>", f"<script>{setup}", 1)


@pytest.mark.parametrize("face", [False, True], ids=["native", "form-associated"])
def test_a_formdata_listener_on_the_slot_a_form_renders_in_is_heard(
    env: Env, face: bool
) -> None:
    # Codex R54: a native form rendered through a <slot> whose formdata
    # listener turns record=A to B: the walk up from the form took
    # parentNode, never the slot, so the row read as A and was pressed,
    # Chromium sending B; with a form-associated element in the form,
    # list_snapshot() itself built its payload, running the listener.
    site = _r54_slotted_form_site(face)
    context, pager = _view_detail_pager(env, site)
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    try:
        page = pager.k.page
        count, digest = pager.list_snapshot()
        assert count == 3
        assert page.evaluate("window.fd") == 0
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.fd") == 0 and sent == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "name", ["parentNode", "parentElement", "assignedSlot", "host"]
)
def test_a_control_named_after_a_dom_property_never_hangs_a_look(
    env: Env, name: str
) -> None:
    # Codex R54: <input name="parentNode"> in a submit form: form.parentNode
    # was that input, whose parentNode was the form again, and the look
    # never ended. Every walk up the page reads the DOM's own properties.
    fields = f'<input type="hidden" name="{name}" value="x">'
    context, pager, sent = _r53_form_pager(env, fields)
    try:
        started = time.perf_counter()
        count, digest = pager.list_snapshot()
        assert count == 3 and digest
        assert time.perf_counter() - started < 2.0
        pager.open_item(0, digest)
        assert len(sent) == 1 and "row=0" in sent[0]
    finally:
        context.close()


_R54_REPLACED = (
    "customElements.define('x-face', class extends HTMLElement {"
    " static formAssociated = true;"
    " constructor() { super(); this.attachInternals().setFormValue('v'); } });"
    "window.fd = 0;"
    "window.swap = () => { const f = document.getElementById('f');"
    " const c = f.cloneNode(true);"
    " c.addEventListener('formdata', () => { window.fd++; });"
    " f.replaceWith(c); };"
    "document.getElementById('f').addEventListener('formdata', () => { window.fd++; });"
)


def _r54_replaced_site(every_frame: bool) -> str:
    """Three submit rows (``form="f"``) outside form f, which holds a
    form-associated element; ``swap()`` puts in its place a clone heard
    before it is put in (``window.fd`` counts both), on every animation
    frame with ``every_frame``."""
    loop = (
        "const again = () => { window.swap(); requestAnimationFrame(again); };"
        "requestAnimationFrame(again);"
        if every_frame
        else ""
    )
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<form id="f" action="/detail"><x-face name="face"></x-face></form>'
        '<div id="list">'
        + "".join(
            f'<button class="item" form="f" name="row" value="{i}"'
            f' style="display:block">View detail {i}</button>'
            for i in range(3)
        )
        + '</div><div id="detail" hidden><span id="title"></span>'
        '<span id="status"></span><button id="back">Back</button></div>'
        f'<button id="next" disabled>Next</button><script>{_R54_REPLACED}{loop}'
        "</script></body></html>"
    )


@pytest.mark.parametrize("every_frame", [False, True], ids=["once", "every-frame"])
def test_a_form_replaced_after_its_listeners_were_read_is_never_built(
    env: Env, every_frame: bool
) -> None:
    # Codex R54: each animation frame put in the form's place a clone
    # whose formdata listener was added before it went in. DevTools read
    # the listeners of the form it found; the look built the clone's
    # payload, and a read-only list_snapshot() ran its listener. A payload
    # is built only for the very form whose listeners were read, still
    # where it was; any other is read as heard.
    context, pager = _view_detail_pager(env, _r54_replaced_site(every_frame))
    try:
        kernel = pager.k
        page = kernel.page
        if not every_frame:
            marking = kernel._mark_formdata_heard

            def mark() -> bool:
                heard = marking()
                page.evaluate("window.swap()")
                return heard

            kernel._mark_formdata_heard = mark  # type: ignore[method-assign]
        for _ in range(3):
            try:
                pager.list_snapshot()
            except Escalation as exc:
                assert exc.code == "STALE_PAGE"
        assert page.evaluate("window.fd") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    ("fields", "change"),
    [
        (
            '<textarea name="record" cols="5" wrap="soft">ABCDEFGHIJKLMNO</textarea>',
            "f.elements.record.wrap = 'hard'",
        ),
        (
            '<textarea name="record" cols="5" wrap="hard">ABCDEFGHIJKLMNO</textarea>',
            "f.elements.record.cols = 8",
        ),
        (
            '<textarea name="record" cols="5" wrap="hard">ABCDEFGHIJKLMNO</textarea>',
            "f.elements.record.style.letterSpacing = '5px'",
        ),
        (
            '<textarea name="record" cols="5" wrap="hard">ABCDEFGHIJKLMNO</textarea>',
            "f.elements.record.style.width = '400px'",
        ),
    ],
    ids=["soft-to-hard", "hard-cols", "hard-spacing", "hard-width"],
)
def test_a_hard_wrap_that_changes_what_a_textarea_sends_is_another_row(
    env: Env, fields: str, change: str
) -> None:
    # Codex R54: a textarea turned from wrap="soft" to "hard" on hover sent
    # ABCDEFG%0D%0AHIJKLMN%0D%0AO with .value unchanged. Chromium breaks a
    # hard-wrapped value where its layout does: its wrap, its columns and
    # what sets its lines (width, font, spacing) are read too.
    context, pager, sent = _r53_form_pager(env, fields, change)
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == []
    finally:
        context.close()


def test_a_selector_body_after_its_engine_is_never_trimmed_again(env: Env) -> None:
    # Codex R54: Playwright trims a part once; after "css=" a U+00A0 is a
    # name character (" " a type selector), so it matches no .flag.
    # The marker read trimmed the body again and ended the list.
    marker = 'css= .flag:has-text("No rows")'
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag">No rows</div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        assert pager.k.page.locator(marker).count() == 0
        assert pager.empty_without_items() is False
    finally:
        context.close()


def test_a_second_branch_matching_hidden_text_never_ends_the_list(env: Env) -> None:
    # Codex R54: with a second branch matching only a box showing "Loading"
    # (its "No rows" hidden), the stripped first branch read the shown
    # .flag and collection returned [].
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = 'css= .flag:has-text("No rows"), .box:has-text("No rows")'
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag">No rows</div>'
        '<div class="box">Loading<span hidden>No rows</span></div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        native = pager.k.page.query_selector_all(marker)
        assert [e.inner_text() for e in native] == ["Loading"]
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


_R54_LIGHT_SITES = {
    # "No " and "rows" slotted into a row-reverse flex box: "rows No".
    "row-reverse": (
        "<span>No </span><span>rows</span>",
        '<div style="display:inline-flex;flex-direction:row-reverse"><slot></slot></div>',
    ),
    # Shadow text painted between the two slots: "No pending rows".
    "shadow-between": (
        '<span slot="a">No </span><span slot="b">rows</span>',
        '<slot name="a"></slot><span>pending </span><slot name="b"></slot>',
    ),
    # Shadow text between two slots, set as a text node of the root.
    "shadow-text-node": (
        '<span slot="a">No </span><span slot="b">rows</span>',
        '<slot name="a"></slot>pending <slot name="b"></slot>',
    ),
}


def _r54_light_site(light: str, shadow: str) -> str:
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<div id="list"></div><div id="host">{light}</div>'
        '<button id="next" disabled>Next</button><script>'
        "document.getElementById('host').attachShadow({mode: 'open'}).innerHTML"
        f" = {json.dumps(shadow)};"
        "</script></body></html>"
    )


@pytest.mark.parametrize("case", sorted(_R54_LIGHT_SITES))
def test_a_light_text_marker_never_reads_words_not_shown_together(
    env: Env, case: str
) -> None:
    # Codex R54 (Playwright 1.44): "No " and "rows" slotted into a
    # row-reverse flex box paint "rows No"; shadow text "pending" between
    # two slots paints "No pending rows". text:light=No rows ended the
    # list with [] for both. Light text is read in the order it paints,
    # shadow text between two runs of it keeping them apart.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    context, pager = _r51_list_pager(
        env, _r54_light_site(*_R54_LIGHT_SITES[case]), "#list .item", marker
    )
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    ("light", "shadow"),
    [
        ("<span>No </span><span>rows</span>", "Status: <slot></slot>"),
        (
            "<span>No </span><span>rows</span>",
            '<div style="display:flex"><slot></slot></div>',
        ),
        (
            '<span slot="a">No </span><span slot="b">rows</span>',
            '<slot name="a"></slot><slot name="b"></slot> (0)',
        ),
    ],
    ids=["shadow-before", "flex-in-order", "shadow-after"],
)
def test_a_light_text_marker_still_reads_words_shown_together(
    env: Env, light: str, shadow: str
) -> None:
    # Shadow text before or after the light text, or light text laid out in
    # order, keeps "No rows" shown together: the marker still ends the
    # list.
    from openadapt import demo_synthesis as ds

    marker = "text:light=No rows"
    context, pager = _r51_list_pager(
        env, _r54_light_site(light, shadow), "#list .item", marker
    )
    try:
        if "text:light" in ds._PW_REFUSED_ENGINES:
            with pytest.raises(Escalation):
                pager.empty_without_items()
            return
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    [
        "./**/flag",
        ".fl/**/ag",
        ".fl/* x */ag",
        "di/**/v.flag",
        '.fl/**/ag:has-text("No rows")',
        "css=./**/flag",
        ":is(.fl/**/ag)",
        "[class/**/~=flag]",
    ],
)
def test_a_css_comment_inside_a_name_is_read_as_playwright_reads_it(
    env: Env, marker: str
) -> None:
    # Codex R54: Playwright drops a comment and joins what is on either
    # side ("./**/flag" and ".fl/**/ag" are ".flag"); the pager refused
    # both, STALE_PAGE.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag">No rows</div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        assert pager.k.page.locator(marker).count() == 1
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    ["./*flag", '.flag:has-te/**/xt("No rows")', ".\\66/**/6", ".fl/**/1"],
    ids=["unclosed", "split-function", "escape-then-digit", "name-then-digit"],
)
def test_a_css_comment_playwright_cannot_read_is_refused(env: Env, marker: str) -> None:
    # A comment left open, or one Playwright's parser cannot read across
    # (a function name split by it, a digit after a name), is refused.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag f6">No rows</div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "will-change:opacity",
        "will-change:contents",
        "will-change:clip-path",
        "contain:style",
        "contain:inline-size",
        "overflow:clip",
        "opacity:.9",
    ],
)
def test_a_column_spanner_in_a_wrapper_chromium_spans_through_keeps_its_float(
    env: Env, wrapper: str
) -> None:
    # Codex R54: Chromium spans a column-span: all child 300px through a
    # wrapper with will-change: opacity or contain: style; the pager
    # refused the dialog, STALE_PAGE. Only what Chromium stops a spanner
    # at keeps it from spanning.
    site = _r53_spanner_site(f"<div style='{wrapper}'>{{}}</div>")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert widths == [300, 300]
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


@pytest.mark.parametrize(
    "wrapper",
    [
        "transform-style:preserve-3d",
        "offset-path:path('M0 0')",
        "will-change:offset-path",
        "will-change:opacity, filter",
        "contain:size",
    ],
)
def test_a_column_spanner_chromium_confines_keeps_no_float(
    env: Env, wrapper: str
) -> None:
    # Codex R54: with transform-style: preserve-3d on the wrapper Chromium
    # keeps the child to its 150px column; the pager took it as spanning
    # and read both options.
    site = _r53_spanner_site(f'<div style="{wrapper}">{{}}</div>')
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert all(w < 300 for w in widths), widths
        with pytest.raises(Escalation) as exc:
            kernel.probe_modal()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R55: the row's target at the press, closed-root targets, ... ----


def _r55_change_after_aim(kernel: Any, script: str) -> None:
    """Run ``script`` once :meth:`_still_aimed` has passed, right before the
    last look."""
    aimed = kernel._still_aimed

    def still_aimed(*args: Any, **kwargs: Any) -> bool:
        ok = aimed(*args, **kwargs)
        kernel.page.evaluate(script)
        return ok

    kernel._still_aimed = still_aimed  # type: ignore[method-assign]


def test_a_row_link_turned_after_the_hit_check_opens_nothing(env: Env) -> None:
    # Codex R55: row 0's href turned #1 to #2 after the hit check, before
    # the last look: node, text, place and header stayed, and open_item(0)
    # opened item 2. The last look reads the row's whole identity (its
    # links, its form and what it sends) in the task before the press.
    context, pager = _view_detail_pager(env, _r53_header_site(""))
    try:
        kernel = pager.k
        _r55_change_after_aim(
            kernel, "document.querySelector('#list .item').setAttribute('href', '#2')"
        )
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest, {"last": "Rivera", "first": "Ana"})
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


def test_a_row_form_turned_after_the_hit_check_sends_nothing(env: Env) -> None:
    # The same for a submit row: the form's hidden record turned A to B at
    # that moment is another row.
    fields = '<input type="hidden" name="record" value="A">'
    context, pager, sent = _r53_form_pager(env, fields)
    try:
        _r55_change_after_aim(
            pager.k, "document.getElementById('f').elements.record.value = 'B'"
        )
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "rerender",
    [
        "const b = document.createElement('button'); b.textContent = 'Preview';"
        " b.onclick = () => window.previews++; root.replaceChild(b, root.firstChild);",
        "root.firstChild.textContent = 'Preview';"
        " root.firstChild.onclick = () => window.previews++;",
    ],
    ids=["replaced", "in-place"],
)
def test_a_closed_root_button_rerendered_before_the_last_look_is_not_pressed(
    env: Env, rerender: str
) -> None:
    # Codex R55: Open, in a closed shadow root, rerendered as Preview after
    # the hit check: the last look's hit test stopped at the host, and
    # Preview was pressed. The element DevTools hit is held, and checked
    # in the last look itself.
    site = _closed_button_site(f"window.rerender = () => {{ {rerender} }};")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.rerender()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("[window.opens, window.previews]") == [0, 0]
    finally:
        context.close()


@pytest.mark.parametrize("face", [False, True], ids=["native", "form-associated"])
def test_a_formdata_listener_on_a_closed_slot_is_heard(env: Env, face: bool) -> None:
    # Codex R55: the form slotted through a closed shadow root, whose slot
    # hears formdata: assignedSlot is null to the page's scripts, so the
    # walk missed the slot, and list_snapshot() built the payload, running
    # the listener. The path goes through closed slots as DevTools has it.
    site = _r54_slotted_form_site(face).replace("mode: 'open'", "mode: 'closed'")
    context, pager = _view_detail_pager(env, site)
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    try:
        page = pager.k.page
        count, digest = pager.list_snapshot()
        assert count == 3
        assert page.evaluate("window.fd") == 0
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.fd") == 0 and sent == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "target", ["document.getElementById('f')", "document", "window"]
)
def test_a_formdata_listener_added_after_the_listeners_were_read_is_heard(
    env: Env, target: str
) -> None:
    # Codex R55: a listener added on the form right after DevTools read the
    # listeners: the look built the payload, and list_snapshot() ran it.
    # Listeners are read in the very task that would build it.
    site = _r54_replaced_site(False).replace(
        "document.getElementById('f').addEventListener('formdata', () => {"
        " window.fd++; });",
        "",
    )
    context, pager = _view_detail_pager(env, site)
    try:
        kernel = pager.k
        page = kernel.page
        marking = kernel._mark_formdata_heard

        def mark() -> bool:
            heard = marking()
            page.evaluate(
                f"{target}.addEventListener('formdata', () => {{ window.fd++; }})"
            )
            return heard

        kernel._mark_formdata_heard = mark  # type: ignore[method-assign]
        pager.list_snapshot()
        assert page.evaluate("window.fd") == 0
    finally:
        context.close()


def test_an_empty_aria_disabled_never_overrides_a_disabled_group(env: Env) -> None:
    # Codex R55: <a aria-disabled=""> in <div role="group"
    # aria-disabled="true">: Playwright reads "" as unset and the link as
    # disabled; the pager took "" as an override and opened it. Only
    # "true" disables and only "false" overrides.
    site = _r53_header_site("").replace(
        '<div id="list">', '<div id="list" role="group" aria-disabled="true">'
    )
    site = site.replace('class="item"', 'class="item" aria-disabled=""')
    context, pager = _view_detail_pager(env, site)
    try:
        page = pager.k.page
        assert page.locator("#list .item").first.is_enabled() is False
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.downs, window.opened]") == [0, []]
    finally:
        context.close()


def test_a_click_beside_a_control_named_parent_element_is_pressed(env: Env) -> None:
    # Codex R55: kernel.click() waited for "enabled" with Playwright's own
    # check, which walks parentElement: a hidden <input
    # name="parentElement"> beside the button overflowed its stack. The
    # click reads enabled by the DOM's own getters.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<form><input type="hidden" name="parentElement" value="x">'
        '<button id="open" type="button">Open</button></form><script>'
        "window.opens = 0;"
        "document.getElementById('open').onclick = () => window.opens++;"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def _r55_font_face() -> str:
    """A web font as a data URL (Public Sans, from the repository)."""
    import base64

    root = Path(__file__).resolve().parents[1]
    font = root / "packages/desktop/src/styles/fonts/PublicSans-Variable.woff2"
    return "data:font/woff2;base64," + base64.b64encode(font.read_bytes()).decode()


def test_a_web_font_taken_up_on_hover_by_a_hard_wrapped_textarea_is_another_row(
    env: Env,
) -> None:
    # Codex R55: a fixed-size wrap="hard" textarea of 32 "i"s; a font
    # loaded before and added on hover laid them out on 2 lines, not 4,
    # with its computed style unchanged: Chromium sent other line breaks.
    # The fonts the page has and the value's measured width are read too.
    fields = (
        '<textarea name="record" wrap="hard" style="width:120px;height:80px;'
        'font:16px Wide, monospace;padding:0;border:0">' + "i" * 32 + "</textarea>"
    )
    setup = (
        f"window.face = new FontFace('Wide', 'url({_r55_font_face()})');"
        "window.face.load();"
    )
    context, pager, sent = _r53_form_pager(
        env, fields, "document.fonts.add(window.face)", setup
    )
    try:
        page = pager.k.page
        page.wait_for_function("window.face.status === 'loaded'")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == []
    finally:
        context.close()


@pytest.mark.parametrize("wrap", ["physical", "on", "PHYSICAL", "On"])
def test_every_hard_wrap_chromium_reads_is_read_as_hard(env: Env, wrap: str) -> None:
    # Codex R55: Chromium hard-wraps wrap="physical" and wrap="on" too, any
    # case; widened on hover, the textarea sent other line breaks.
    fields = (
        f'<textarea name="record" cols="5" wrap="{wrap}">ABCDEFGHIJKLMNO</textarea>'
    )
    context, pager, sent = _r53_form_pager(
        env, fields, "f.elements.record.style.width = '400px'"
    )
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == []
    finally:
        context.close()


def test_a_branch_ending_in_a_no_break_space_keeps_it(env: Env) -> None:
    # Codex R55: css=.flag :has-text("No rows"), .box:has-text(...):
    # Playwright matches only .box ("Loading"); with :has-text taken out the
    # first branch ended in U+00A0, which a trim took off, and .flag ended
    # the list. A rewritten branch is never trimmed past CSS spaces.
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = 'css=.flag :has-text("No rows"), .box:has-text("No rows")'
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="list"></div><div class="flag">No rows</div>'
        '<div class="box">Loading<span hidden>No rows</span></div>'
        '<button id="next" disabled>Next</button></body></html>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        native = pager.k.page.query_selector_all(marker)
        assert [e.inner_text() for e in native] == ["Loading"]
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_light_text_marker_reads_shadow_text_painted_between_by_order(
    env: Env,
) -> None:
    # Codex R55 (Playwright 1.44): "No" (order 0), shadow "pending" (order
    # 1, last in the DOM) and "rows" (order 2) paint "No pending rows";
    # text:light=No rows ended the list. Light and shadow text are put in
    # the order they paint before they are read.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = _r54_light_site(
        '<span slot="a" style="order:0">No </span>'
        '<span slot="b" style="order:2">rows</span>',
        '<div style="display:flex;gap:4px"><slot name="a"></slot><slot name="b">'
        '</slot><span style="order:1">pending</span></div>',
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


_R55_FLAG_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="list"></div><div id="flag" class="flag f-1 f-x end">No rows</div>'
    '<button id="next" disabled>Next</button></body></html>'
)


@pytest.mark.parametrize("marker", ["#/**/flag", ".f/**/-1", ".flag/**/.5"])
def test_a_css_comment_playwright_rejects_is_refused(env: Env, marker: str) -> None:
    # Codex R55: Playwright rejects "#/**/flag" (a lone "#", then a name)
    # and ".f/**/-1" (a name, then a number); the pager read them as #flag
    # and .f-1, and the list ended.
    context, pager = _r51_list_pager(env, _R55_FLAG_SITE, "#list .item", marker)
    try:
        with pytest.raises(sync_api.Error):
            pager.k.page.locator(marker).count()
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker", ["./**/flag", ".fl/**/ag", ".flag/**/.end", "#fl/**/ag", ".f/**/-x"]
)
def test_a_css_comment_playwright_joins_still_matches(env: Env, marker: str) -> None:
    context, pager = _r51_list_pager(env, _R55_FLAG_SITE, "#list .item", marker)
    try:
        assert pager.k.page.locator(marker).count() == 1
        assert pager.empty_without_items() is True
    finally:
        context.close()


def test_a_scroll_state_container_lets_a_column_spanner_span(env: Env) -> None:
    # Codex R55 (Chromium 149): container-type: scroll-state on the wrapper
    # leaves both options spanning 300px; every container type but normal
    # was refused. Only a size container keeps a spanner from spanning.
    site = _r53_spanner_site("<div style='container-type:scroll-state'>{}</div>")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert widths == [300, 300]
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Continue", "Cancel"]
    finally:
        context.close()


@pytest.mark.parametrize("kind", ["size", "inline-size"])
def test_a_size_container_keeps_a_column_spanner_from_spanning(
    env: Env, kind: str
) -> None:
    site = _r53_spanner_site(f"<div style='container-type:{kind}'>{{}}</div>")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        widths = kernel.page.evaluate(
            "[...document.querySelectorAll('.s')].map(s => s.offsetWidth)"
        )
        assert all(w < 300 for w in widths), widths
        with pytest.raises(Escalation) as exc:
            kernel.probe_modal()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R56: files and labels in the last look, closed roots attached ----
# --- after the mark, both axes of a hard wrap, light text in pieces, roles, --
# --- escaped functions and joined attribute tokens, released objects, and ---
# --- forms written once per row ---------------------------------------------


def test_a_file_swapped_right_before_the_last_look_is_another_row(env: Env) -> None:
    # Codex R56: two 1-byte files, A and B, of one name, size, type and
    # time: the list's digest told them apart, but the last look compared
    # the row without what its files hold, and the row swapped A for B
    # right before it opened. Each file's key holds what it holds.
    fields = '<input type="file" name="up">'
    context, pager, sent = _r53_form_pager(
        env, fields, "0", _R53_FILE + "window.onload = () => put('A');"
    )
    try:
        page = pager.k.page
        page.wait_for_function("document.getElementById('f').elements.up.files.length")
        _r55_change_after_aim(pager.k, "put('B')")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == [] and page.url == "https://review.example/"
        assert page.evaluate("f.elements.up.files[0].text()") == "B"
    finally:
        context.close()


def test_a_closed_root_button_whose_before_text_turns_is_not_pressed(
    env: Env,
) -> None:
    # Codex R56: a button in a closed shadow root labelled by its ::before
    # ("Open") turned "Preview" after the hit check: its innerText is ""
    # both times, and the last look pressed it. The label held is the
    # whole one aimed at, generated text too.
    button = (
        '<button class="b"></button><style>.b::before { content: "Open" }'
        ' .b.p::before { content: "Preview" }</style>'
    )
    site = _closed_button_site(
        "window.rerender = () => root.firstChild.classList.add('p');", button
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.rerender()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def _r56_late_closed_root_site(face: bool = True) -> str:
    """:func:`_r54_slotted_form_site` (with a form-associated element when
    ``face``), its host's shadow root (closed) and the slot's formdata
    listener attached only by ``window.attach()``."""
    site = _r54_slotted_form_site(face)
    attach = (
        "const root = document.getElementById('host').attachShadow({mode: 'open'});"
    )
    heard = " window.fd++; e.formData.set('record', 'B'); });"
    assert site.count(attach) == 1 and site.count(heard) == 1
    site = site.replace(
        attach,
        "window.attach = () => { if (window.root) return;"
        " const root = window.root ="
        " document.getElementById('host').attachShadow({mode: 'closed'});",
    )
    return site.replace(heard, heard + " };")


@pytest.mark.parametrize(
    "when", ["after-the-mark", "before-the-last-look", "while-devtools-rests"]
)
def test_a_closed_root_attached_to_a_host_after_the_mark_is_heard(
    env: Env, when: str
) -> None:
    # Codex R56: a host already on the page took a closed shadow root, its
    # slot hearing formdata, after _mark_formdata_heard(): the check walked
    # the closed roots found at the mark and built the payload, running the
    # listener. A root DevTools pushes since the mark marks again first.
    context, pager = _view_detail_pager(env, _r56_late_closed_root_site())
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    try:
        kernel = pager.k
        page = kernel.page
        if when == "after-the-mark":
            marking = kernel._mark_formdata_heard

            def mark() -> bool:
                heard = marking()
                page.evaluate("window.attach()")
                return heard

            kernel._mark_formdata_heard = mark  # type: ignore[method-assign]
        elif when == "before-the-last-look":
            _r55_change_after_aim(kernel, "window.attach()")
        else:
            # Codex R67: attached once the list is read again and DevTools
            # stops watching the page's DOM (DOM.disable), so none is
            # pushed: the root and its slot are heard all the same.
            counting = kernel._roots_now

            def roots_now(whole: bool = False) -> int | None:
                if whole:
                    page.evaluate("window.attach()")
                return counting(whole)

            kernel._roots_now = roots_now  # type: ignore[method-assign]
        count, digest = pager.list_snapshot()
        assert count == 3
        assert page.evaluate("window.fd") == 0
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.fd, !!window.root]") == [0, True]
        assert sent == []
    finally:
        context.close()


def test_a_vertical_hard_wrapped_textarea_padded_on_hover_is_another_row(
    env: Env,
) -> None:
    # Codex R56: a 150x150 vertical-rl wrap="hard" textarea whose top
    # padding turned 0 to 50px on hover: its lines run down it, and
    # Chromium sent lines of 10 where it had sent 15, its fingerprint
    # unchanged. Both axes of its box are read.
    fields = (
        '<textarea name="record" wrap="hard" style="writing-mode:vertical-rl;'
        "width:150px;height:150px;box-sizing:border-box;padding:0;border:0;"
        'font:16px monospace">' + "x" * 58 + "</textarea>"
    )
    context, pager, sent = _r53_form_pager(
        env, fields, "f.elements.record.style.paddingTop = '50px'"
    )
    try:
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert sent == []
    finally:
        context.close()


def test_a_light_text_marker_reads_a_contents_wrapper_s_text_in_pieces(
    env: Env,
) -> None:
    # Codex R56 (Playwright 1.44): one slotted display: contents span holds
    # "No" and "rows" as two flex items, shadow "pending" painted between
    # them: the span was placed by its first box, one piece, and
    # text:light=No rows ended the list. Each text node is placed by its
    # own box.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = _r54_light_site(
        '<span style="display:contents"><span style="order:0">No </span>'
        '<span style="order:2">rows</span></span>',
        '<div style="display:flex;gap:4px"><slot></slot>'
        '<span style="order:1">pending</span></div>',
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "element",
    [
        '<fieldset id="t" aria-disabled="true"><legend>L</legend>Open</fieldset>',
        '<details id="t" aria-disabled="true"><summary>S</summary></details>',
        '<select><optgroup id="t" label="G" aria-disabled="true">'
        "<option>A</option></optgroup></select>",
        '<hr id="t" aria-disabled="true">',
        '<table><tr id="t" aria-disabled="true"><td>x</td></tr></table>',
        '<table role="grid"><tr><td id="t" aria-disabled="true">x</td></tr></table>',
        '<table><tr><td id="t" aria-disabled="true">x</td></tr></table>',
        '<table><tr><th id="t" scope="col" aria-disabled="true">x</th></tr></table>',
        '<button id="t" role="foo" aria-disabled="true">x</button>',
        '<div id="t" role="foo" aria-disabled="true">x</div>',
        '<div id="t" role="foo button" aria-disabled="true">x</div>',
        '<a id="t" aria-disabled="true">x</a>',
        '<input id="t" type="hidden" aria-disabled="true">',
        '<input id="t" type="range" aria-disabled="true">',
        '<span id="t" role="none" aria-disabled="true">x</span>',
    ],
)
def test_the_enabled_wait_reads_aria_disabled_by_playwright_s_roles(
    env: Env, element: str
) -> None:
    # Codex R56: <fieldset aria-disabled="true"> is disabled to Playwright
    # (its role is group); the enabled wait took only native controls and
    # links by tag, and returned. Roles are read as Playwright reads them.
    from openadapt.demo_synthesis import _ENABLED_JS

    site = f'<!doctype html><html><body><h1 id="header">H</h1>{element}</body></html>'
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        handle = kernel.page.query_selector("#t")
        assert handle is not None
        assert handle.evaluate(_ENABLED_JS) is kernel.page.locator("#t").is_enabled()
    finally:
        context.close()


def test_the_enabled_wait_waits_on_an_aria_disabled_fieldset(env: Env) -> None:
    site = (
        '<!doctype html><html><body><h1 id="header">H</h1><fieldset id="t"'
        ' aria-disabled="true"><legend>L</legend>Open</fieldset></body></html>'
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        kernel.timeout_ms = 300
        handle = kernel.page.query_selector("#t")
        with pytest.raises(sync_api.TimeoutError):
            kernel._wait_ready(handle)
        kernel.page.evaluate("t.removeAttribute('aria-disabled')")
        kernel._wait_ready(handle)
    finally:
        context.close()


_R56_CODE_SITE = _R55_FLAG_SITE.replace('id="flag"', 'id="flag" data-code="id12"')


def test_an_escaped_is_holding_a_comment_playwright_rejects_is_refused(
    env: Env,
) -> None:
    # Codex R56: ":\69s(#/**/flag)" is :is() spelled with an escape, a lone
    # "#" before the comment: Playwright rejects it, and the pager read it
    # as an empty marker. A function's name is read with its escapes.
    marker = r":\69s(#/**/flag)"
    context, pager = _r51_list_pager(env, _R56_CODE_SITE, "#list .item", marker)
    try:
        with pytest.raises(sync_api.Error):
            pager.k.page.locator(marker).count()
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "marker",
    ["[data-code=id/**/12]", "[data-code=i/**/d12]", "#flag[data-code=id/**/12]"],
)
def test_a_comment_inside_an_attribute_selector_joins_its_tokens(
    env: Env, marker: str
) -> None:
    # Codex R56: Playwright matches [data-code=id/**/12] against
    # data-code="id12" (tokens in [...] are joined), and the pager halted.
    from openadapt.demo_synthesis import _css_uncommented

    context, pager = _r51_list_pager(env, _R56_CODE_SITE, "#list .item", marker)
    try:
        assert pager.k.page.locator(marker).count() == 1
        assert pager.empty_without_items() is True
        assert _css_uncommented(marker) == marker.replace("/**/", "")
    finally:
        context.close()


def _r56_injected_failures(kernel: Any) -> tuple[Any, list[str]]:
    """Every ``Runtime.callFunctionOn`` through the kernel's DevTools
    session fails; the real ``send`` and each remote object id handed back
    before it."""
    devtools = kernel._devtools()
    real = devtools.send
    ids: list[str] = []

    def send(method: str, params: Any = None) -> Any:
        if method == "Runtime.callFunctionOn":
            raise sync_api.Error("injected failure")
        got = real(method, params)
        for key in ("object", "result"):
            found = got.get(key) if isinstance(got, dict) else None
            if isinstance(found, dict) and found.get("objectId"):
                ids.append(found["objectId"])
        return got

    devtools.send = send
    return real, ids


def _r56_live(real: Any, ids: list[str]) -> int:
    """How many of ``ids`` DevTools still holds."""
    live = 0
    for object_id in ids:
        try:
            real("Runtime.getProperties", {"objectId": object_id})
        except sync_api.Error:
            continue
        live += 1
    return live


@pytest.mark.parametrize("call", ["hold", "formdata", "closed-hidden"])
def test_a_failed_devtools_call_leaves_no_remote_object_held(
    env: Env, call: str
) -> None:
    # Codex R56: a Runtime.callFunctionOn failure after DevTools had handed
    # back remote objects left 3 of them held, in _hold_hit and
    # _mark_formdata_heard. Every object is let go however the call ends.
    site = _closed_button_site("", "<button>Open</button><slot></slot>")
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        devtools = kernel._devtools()
        root = devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
        stack, button = [root], None
        while stack:
            node = stack.pop()
            if node.get("localName") == "button":
                button = node["backendNodeId"]
            stack.extend(node.get("children", []) + node.get("shadowRoots", []))
        assert button is not None
        real, ids = _r56_injected_failures(kernel)
        with pytest.raises(Escalation) as exc:
            if call == "hold":
                kernel._hold_hit((button,), 10.0, 10.0)
            elif call == "formdata":
                kernel._mark_formdata_heard()
            else:
                kernel._mark_closed_hidden()
        assert exc.value.code == "STALE_PAGE"
        assert ids
        assert _r56_live(real, ids) == 0
    finally:
        context.close()


def _r56_row_identity_length(env: Env, fields: int) -> tuple[int, list[str]]:
    """The length of what the one submit row of a form of ``fields``
    hidden controls, all inside the row, is (:func:`_row_identity`), and
    what opening it sent."""
    hidden = "".join(
        f'<input type="hidden" name="h{i}" value="{i}">' for i in range(fields)
    )
    site = _r51_form_site("", "0").replace("View detail 0", "View detail 0" + hidden)
    context, pager = _view_detail_pager(env, site)
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    try:
        _rows, digest = pager._rows(pressing=0)
        length = len(pager._pressing)
        pager.open_item(0, digest)
        return length, sent
    finally:
        context.close()


def test_a_row_of_many_fields_of_one_form_writes_that_form_once(env: Env) -> None:
    # Codex R56: one row of 100, 200 and 400 hidden fields of one form read
    # as 933 KB, 3.7 MB and 15 MB: the form was written out once per field.
    # It is written once per row; the row read alone in the last look still
    # compares equal (it opens).
    lengths = []
    for fields in (100, 200, 400):
        length, sent = _r56_row_identity_length(env, fields)
        assert len(sent) == 1 and "row=0" in sent[0]
        lengths.append(length)
    assert lengths[2] < 100_000, lengths
    assert lengths[2] < 5 * lengths[0], lengths


def test_a_row_identity_names_its_forms_by_the_order_it_meets_them() -> None:
    from openadapt.demo_synthesis import _row_identity

    form_a, form_b = ["/a", "A"], ["/b", "B"]
    row = [["button", [[".form", 3], ["id", "x"]]], ["input", [[".form", 1]]]]
    alone = [["button", [[".form", 0], ["id", "x"]]], ["input", [[".form", 1]]]]
    assert _row_identity(row, [[], form_b, [], form_a]) == _row_identity(
        alone, [form_a, form_b]
    )
    assert _row_identity(row, [[], form_b, [], form_a]) != _row_identity(
        alone, [form_b, form_a]
    )


# --- Codex R57: the last look read again after its Files, closed roots ----
# --- attached as a look reads, payloads built apart, whole closed-root -----
# --- labels, painted boxes between light text, escapes after comments, -----
# --- Playwright's own enabled rules, and one walk per box -------------------


def _r57_while_read(change: str) -> str:
    """Page setup: once ``window.armed``, the first File read for what it
    holds (``arrayBuffer()``) runs ``change`` first, while the look waits
    on it, and sets ``window.changed``."""
    return (
        "const r57read = Blob.prototype.arrayBuffer;"
        "Blob.prototype.arrayBuffer = function () {"
        f" if (window.armed && !window.changed) {{ window.changed = true; {change}; }}"
        " return r57read.call(this); };"
    )


@pytest.mark.parametrize(
    "change",
    ["put('B')", "document.getElementById('f').elements.record.value = 'B'"],
    ids=["file-swapped", "hidden-field"],
)
def test_a_form_changed_while_the_last_look_reads_its_files_sends_nothing(
    env: Env, change: str
) -> None:
    # Codex R57: the last look took the row (file A, record=A), then waited
    # on reading what A holds; a timer put B in A's place (or set the
    # hidden record to B) meanwhile, and the press sent B. All of it is
    # read again in the task that ends the look, each File the same File.
    fields = (
        '<input type="file" name="up"><input type="hidden" name="record" value="A">'
    )
    setup = _R53_FILE + _r57_while_read(change) + "window.onload = () => put('A');"
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        page = pager.k.page
        page.wait_for_function("document.getElementById('f').elements.up.files.length")
        _r55_change_after_aim(pager.k, "window.armed = true")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.changed") is True
        assert sent == [] and page.url == "https://review.example/"
    finally:
        context.close()


def _r57_detail_route(context: Any) -> list[str]:
    sent: list[str] = []

    def detail(route: Any) -> None:
        sent.append(route.request.url)
        route.fulfill(content_type="text/html", body="<p>detail</p>")

    context.route("https://review.example/detail**", detail)
    return sent


def test_a_closed_root_attached_as_the_last_look_reads_sends_nothing(
    env: Env,
) -> None:
    # Codex R57: a native form slotted into a host that took a closed
    # shadow root right after the last look's flush, its slot's formdata
    # listener turning record=A to B: the look read the row as before, and
    # the press sent record=B. A root DevTools pushed as the look read
    # halts before the press.
    context, pager = _view_detail_pager(env, _r56_late_closed_root_site(False))
    sent = _r57_detail_route(context)
    try:
        kernel = pager.k
        page = kernel.page
        armed: list[bool] = []
        aimed, fresh = kernel._still_aimed, kernel._heard_fresh

        def still_aimed(*args: Any, **kwargs: Any) -> bool:
            ok = aimed(*args, **kwargs)
            armed.append(True)
            return ok

        def heard_fresh(heard: Any) -> Any:
            got = fresh(heard)
            if armed:
                page.evaluate("window.attach()")
            return got

        kernel._still_aimed = still_aimed  # type: ignore[method-assign]
        kernel._heard_fresh = heard_fresh  # type: ignore[method-assign]
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.fd, !!window.root]") == [0, True]
        assert sent == []
    finally:
        context.close()


@pytest.mark.parametrize("when", ["after-the-flush", "before-the-payload"])
def test_a_closed_root_attached_as_the_list_is_read_runs_no_formdata_listener(
    env: Env, when: str
) -> None:
    # Codex R57: a form-associated element's form, its host taking a closed
    # shadow root (its slot hearing formdata) right after the flush before
    # the look: the look built the payload, running the listener once, and
    # only then halted. No look at the list builds a payload; it is built
    # apart, right after DevTools sent every root pushed.
    context, pager = _view_detail_pager(env, _r56_late_closed_root_site(True))
    try:
        kernel = pager.k
        page = kernel.page
        if when == "after-the-flush":
            fresh = kernel._heard_fresh

            def heard_fresh(heard: Any) -> Any:
                got = fresh(heard)
                if heard is True:
                    page.evaluate("window.attach()")
                return got

            kernel._heard_fresh = heard_fresh  # type: ignore[method-assign]
        else:
            held = kernel._heard_held

            def heard_held(heard: Any) -> None:
                held(heard)
                page.evaluate("window.attach()")

            kernel._heard_held = heard_held  # type: ignore[method-assign]
        try:
            pager.list_snapshot()
        except Escalation as exc:
            assert exc.code == "STALE_PAGE"
        assert page.evaluate("[window.fd, !!window.root]") == [0, True]
    finally:
        context.close()


def test_a_form_associated_payload_built_apart_reads_as_the_last_look_reads_it(
    env: Env,
) -> None:
    # The payload built apart from the look at the list and the one the
    # last look builds read alike: the row opens, and sends the element's
    # value.
    fields = (
        '<input type="hidden" name="record" value="A"><x-face name="face"></x-face>'
    )
    setup = (
        "customElements.define('x-face', class extends HTMLElement {"
        " static formAssociated = true;"
        " constructor() { super(); this.attachInternals().setFormValue('v'); } });"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        count, digest = pager.list_snapshot()
        assert count == 3
        assert pager.list_snapshot() == (count, digest)
        pager.open_item(0, digest)
        assert len(sent) == 1 and "record=A" in sent[0] and "face=v" in sent[0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("button", "rerender"),
    [
        (
            '<button><img alt="Open" width="40" height="20" src="data:image/gif;'
            'base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="'
            ' style="display:block"></button>',
            "root.firstChild.firstChild.alt = 'Preview';",
        ),
        (
            '<button aria-labelledby="l">Go</button><span id="l" aria-label="Open">'
            "x</span>",
            "root.getElementById('l').setAttribute('aria-label', 'Preview');",
        ),
        (
            '<button aria-label="Open" style="padding:0;border:0"><span role="img"'
            ' style="display:inline-block;width:40px;height:20px">+</span></button>',
            "root.firstChild.setAttribute('aria-label', 'Preview');",
        ),
    ],
    ids=["child-img-alt", "labelledby-aria-label", "role-img-in-labelled-button"],
)
def test_a_closed_root_button_whose_whole_label_turns_is_not_pressed(
    env: Env, button: str, rerender: str
) -> None:
    # Codex R57: Open turned Preview in a closed-root button's child
    # <img alt>, in the aria-label of the element its aria-labelledby
    # names, or in its own aria-label above a <span role="img"> hit (the
    # walk up stopped at the span's role): each was pressed. The control is
    # the nearest interactive one, its label read whole.
    site = _closed_button_site(f"window.rerender = () => {{ {rerender} }};", button)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.rerender()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "between",
    [
        '<input type="button" value="pending" style="order:1">',
        '<img style="order:1;width:20px;height:16px" src="data:image/gif;base64,'
        'R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==">',
        '<b class="sep" style="order:1;display:inline-block;width:20px"></b>'
        '<style>.sep::before { content: "|" }</style>',
    ],
    ids=["input-button", "image", "before-content"],
)
def test_a_light_text_marker_reads_a_painted_box_between_its_words_as_apart(
    env: Env, between: str
) -> None:
    # Codex R57 (Playwright 1.44): in the R56 display: contents fixture,
    # <input type="button" value="pending"> painted between "No" and
    # "rows": no text node there, so text:light=No rows ended the list. A
    # box that paints anything but text between them parts them too.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = _r54_light_site(
        '<span style="display:contents"><span style="order:0">No </span>'
        '<span style="order:2">rows</span></span>',
        f'<div style="display:flex;gap:4px"><slot></slot>{between}</div>',
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_an_escape_after_a_comment_never_joins_a_function_name(env: Env) -> None:
    # Codex R57: Playwright 1.44 and 1.61 reject #flag:has-te/**/\78 t(...)
    # (a comment between two names); the uncommenter missed the space that
    # ends the escape \78, read it as :has-text("No rows"), and the list
    # ended. The name after a comment is read whole, escapes and all.
    from openadapt.demo_synthesis import _css_uncommented

    marker = '#flag:has-te/**/\\78 t("No rows")'
    context, pager = _r51_list_pager(env, _R55_FLAG_SITE, "#list .item", marker)
    try:
        with pytest.raises(sync_api.Error):
            pager.k.page.locator(marker).count()
        with pytest.raises(Escalation) as exc:
            pager.empty_without_items()
        assert exc.value.code == "STALE_PAGE"
        assert _css_uncommented(marker) is None
        for joined in ("[data-code=id/**/12]", "./**/flag", ".fl/**/ag"):
            assert _css_uncommented(joined) == joined.replace("/**/", "")
        assert _css_uncommented(":\\69s(#/**/flag)") is None
    finally:
        context.close()


@pytest.mark.parametrize(
    "element",
    [
        '<table><tr><th id="t" aria-disabled="true">x</th></tr></table>',
        '<table><tr><th id="t" aria-disabled="true">x</th></tr>'
        "<tr><td>1</td></tr></table>",
        '<table><tr><th id="t" aria-disabled="true">x</th><th>y</th></tr>'
        "<tr><td>1</td><td>2</td></tr></table>",
        '<table><tr><th id="t" aria-disabled="true">x</th><td>1</td></tr>'
        "<tr><th>y</th><td>2</td></tr></table>",
        '<table role="grid"><tr><th id="t" aria-disabled="true">x</th><th>y</th>'
        "</tr></table>",
        '<table><tr><th id="t" scope="colgroup" aria-disabled="true">x</th>'
        "</tr></table>",
        '<fieldset aria-disabled="true"><legend>L</legend><span id="t">Open</span>'
        "</fieldset>",
        '<div aria-disabled="true"><span id="t" role="button">Open</span></div>',
        '<div role="group" aria-disabled="true"><span><b id="t">Open</b></span></div>',
    ],
    ids=[
        "lone-th",
        "th-over-a-row",
        "th-beside-th",
        "th-beside-a-cell",
        "th-in-a-grid",
        "th-colgroup",
        "span-in-a-fieldset",
        "button-role-under-a-div",
        "b-in-a-group",
    ],
)
def test_the_enabled_wait_reads_aria_disabled_as_the_playwright_installed(
    env: Env, element: str
) -> None:
    # Codex R57: an unscoped <th aria-disabled="true"> in an ordinary table
    # is enabled to Playwright 1.44 (a cell) and to 1.61 where it has no
    # role, and the wait took it as disabled; a <span> in a <fieldset
    # aria-disabled="true"> is disabled to 1.44 (any element above of a
    # role it disables), and the wait took it as enabled. Each read as the
    # Playwright installed reads it.
    from openadapt.demo_synthesis import _ENABLED_JS

    site = f'<!doctype html><html><body><h1 id="header">H</h1>{element}</body></html>'
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        handle = kernel.page.query_selector("#t")
        assert handle is not None
        assert handle.evaluate(_ENABLED_JS) is kernel.page.locator("#t").is_enabled()
    finally:
        context.close()


def test_the_versions_playwright_changed_its_enabled_rules_at() -> None:
    from openadapt import demo_synthesis as ds

    assert ds._pw_reads_aria_disabled_up("1.44.0") is False
    assert ds._pw_reads_aria_disabled_up("1.52.0") is True
    assert ds._pw_places_headers("1.56.0") is False
    assert ds._pw_places_headers("1.57.0") is True
    assert ds._pw_reads_aria_disabled_up(None) and ds._pw_places_headers(None)


def _r57_wrapped_site(n: int) -> str:
    wrappers = '<span style="display:contents">Item </span>' * n
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<div id="list"></div><div id="wrap">{wrappers}</div>'
        '<p id="flag">No rows</p><button id="next" disabled>Next</button>'
        "</body></html>"
    )


def test_an_empty_marker_read_beside_many_contents_wrappers_walks_their_box_once(
    env: Env,
) -> None:
    # Codex R57: 800 sibling display: contents wrappers in one box: each
    # walked their common box again, and an ordinary text=No rows marker
    # took 10.9 s on 1.61 and 19.6 s on 1.44. The box is walked once per
    # look.
    took: dict[int, float] = {}
    for n in (100, 800):
        context, pager = _r51_list_pager(
            env, _r57_wrapped_site(n), "#list .item", "text=No rows"
        )
        try:
            assert pager.empty_without_items() is True
            start = time.perf_counter()
            assert pager.empty_without_items() is True
            took[n] = time.perf_counter() - start
        finally:
            context.close()
    assert took[800] < 1.5, took
    # Linear, not quadratic: 8 times the wrappers in far under 64 times.
    assert took[800] < 16 * max(took[100], 0.02), took


# --- Codex R58: a form-associated File read again by itself, the roots ----
# --- checked around every last look, no formdata listener run by a ---------
# --- payload built, whole closed-root labels through open roots, a ---------
# --- contents box's generated text, Playwright's label and native ----------
# --- disabled rules, and a linear read of contents wrappers ----------------

_R58_FACE_FILE = (
    "customElements.define('x-face', class extends HTMLElement {"
    " static formAssociated = true;"
    " constructor() { super(); window.faceInternals = this.attachInternals(); } });"
    "window.putFace = (name, text) => window.faceInternals.setFormValue("
    "new File([text], name, {type: 'text/plain', lastModified: 1000}));"
)


@pytest.mark.parametrize(
    "change",
    ["putFace('B.txt', 'B')", "putFace('A.txt', 'B')"],
    ids=["renamed", "same-name"],
)
def test_a_form_associated_file_swapped_while_the_last_look_reads_it_sends_nothing(
    env: Env, change: str
) -> None:
    # Codex R58: a form-associated element gave the form A.txt through
    # ElementInternals.setFormValue(); B.txt put in its place while the
    # last look read what A holds was sent: the look read again took the
    # payload built before as kept. It is built again, every entry the
    # same name, value and very File.
    fields = '<x-face name="up"></x-face><input type="hidden" name="record" value="A">'
    setup = (
        _R58_FACE_FILE
        + _r57_while_read(change)
        + "window.addEventListener('load', () => putFace('A.txt', 'A'));"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        page = pager.k.page
        page.wait_for_function("!!window.faceInternals")
        _r55_change_after_aim(pager.k, "window.armed = true")
        _count, digest = pager.list_snapshot()
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.changed") is True
        assert sent == [] and page.url == "https://review.example/"
    finally:
        context.close()


def test_a_closed_root_attached_while_a_button_row_s_files_are_read_is_not_pressed(
    env: Env,
) -> None:
    # Codex R58: a form with a file input and type="button" rows: no look
    # asked after formdata listeners, so the roots were never marked and
    # the last look skipped its check of the roots DevTools pushed; a
    # closed root (a slot in it) attached to the list's host while the
    # look read the file, and the row took a mousedown. Every last look
    # reads the roots before and after.
    fields = '<input type="file" name="up">'
    setup = (
        _R53_FILE
        + _r57_while_read(
            "window.root = document.getElementById('list')"
            ".attachShadow({mode: 'closed'}); root.innerHTML = '<slot></slot>'"
        )
        + "window.downs = 0; window.addEventListener('load', () => { put('A');"
        " for (const b of document.querySelectorAll('.item')) {"
        " b.type = 'button'; b.addEventListener('mousedown', () => window.downs++); }"
        " });"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        page = pager.k.page
        page.wait_for_function("document.getElementById('f').elements.up.files.length")
        assert page.evaluate("document.querySelector('.item').type") == "button"
        _r55_change_after_aim(pager.k, "window.armed = true")
        _count, digest = pager.list_snapshot()
        assert pager.k._roots_marked == -1
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.changed, !!window.root]") == [True, True]
        assert page.evaluate("window.downs") == 0 and sent == []
    finally:
        context.close()


@pytest.mark.parametrize("phase", ["bubble", "capture"])
@pytest.mark.parametrize("where", ["form-payloads", "last-look"])
def test_a_closed_root_attached_after_the_flush_runs_no_formdata_listener(
    env: Env, where: str, phase: str
) -> None:
    # Codex R58: a closed root (its slot hearing formdata) attached right
    # after _heard_fresh(True) returned in _form_payloads, or in the last
    # look: the payload built then ran the slot's listener once before the
    # halt. A payload is built with its formdata event stopped at the
    # window, before it can reach any root: no page listener runs.
    site = _r56_late_closed_root_site(True)
    if phase == "capture":
        bubble = "e.formData.set('record', 'B'); });"
        assert site.count(bubble) == 1
        site = site.replace(bubble, "e.formData.set('record', 'B'); }, true);")
    context, pager = _view_detail_pager(env, site)
    sent = _r57_detail_route(context)
    try:
        kernel = pager.k
        page = kernel.page
        armed: list[bool] = []
        fresh = kernel._heard_fresh

        def heard_fresh(heard: Any) -> Any:
            got = fresh(heard)
            if armed and heard is True:
                page.evaluate("window.attach()")
            return got

        kernel._heard_fresh = heard_fresh  # type: ignore[method-assign]
        if where == "form-payloads":
            payloads = kernel._form_payloads

            def form_payloads(count: int) -> Any:
                armed.append(True)
                return payloads(count)

            kernel._form_payloads = form_payloads  # type: ignore[method-assign]
            with pytest.raises(Escalation) as exc:
                pager.list_snapshot()
        else:
            aimed = kernel._still_aimed

            def still_aimed(*args: Any, **kwargs: Any) -> bool:
                ok = aimed(*args, **kwargs)
                armed.append(True)
                return ok

            kernel._still_aimed = still_aimed  # type: ignore[method-assign]
            _count, digest = pager.list_snapshot()
            with pytest.raises(Escalation) as exc:
                pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.fd, !!window.root]") == [0, True]
        assert sent == []
    finally:
        context.close()


@pytest.mark.parametrize("phase", ["capture", "bubble"])
def test_a_payload_built_in_a_shadow_root_runs_no_listener_in_that_root(
    env: Env, phase: str
) -> None:
    # A form inside an open shadow root, slotted there into a host whose
    # closed root's slot hears formdata (capture or bubble) and was never
    # read: formdata never leaves the form's own root, so it is stopped
    # there, above the closed root, and the payload holds every entry.
    from openadapt import demo_synthesis as ds

    capture = "true" if phase == "capture" else "false"
    site = (
        '<!doctype html><html><body><h1 id="header">H</h1>'
        '<div id="inner"></div><script>'
        "customElements.define('x-face', class extends HTMLElement {"
        " static formAssociated = true;"
        " constructor() { super(); this.attachInternals().setFormValue('v'); } });"
        "window.fd = 0;"
        "const open = document.getElementById('inner').attachShadow({mode: 'open'});"
        'open.innerHTML = \'<div id="nest"><form id="f"><input type="hidden"'
        ' name="record" value="A"><x-face name="face"></x-face></form></div>\';'
        "const shut = open.getElementById('nest').attachShadow({mode: 'closed'});"
        "shut.innerHTML = '<div><slot></slot></div>';"
        "shut.querySelector('slot').addEventListener('formdata', e => {"
        f" window.fd++; e.formData.set('record', 'B'); }}, {capture});"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        page = kernel.page
        page.evaluate(
            "([forms, heard]) => {"
            " document[Symbol.for(forms)] ="
            " [document.getElementById('inner').shadowRoot.getElementById('f')];"
            " document[Symbol.for(heard)] = () => false; }",
            [ds._PAYLOAD_FORMS_KEY, ds._FORMDATA_HEARD_KEY],
        )
        got = page.evaluate(ds._FORM_PAYLOADS_JS)
        assert got == [[["record", "A"], ["face", "v"]]]
        assert page.evaluate("window.fd") == 0
    finally:
        context.close()


def test_a_payload_built_stopped_at_the_window_holds_every_entry(env: Env) -> None:
    # Stopping the formdata event at the window leaves the payload whole:
    # a form-associated element's File and a hidden field are sent, and
    # the row opens.
    fields = '<x-face name="up"></x-face><input type="hidden" name="record" value="A">'
    setup = (
        _R58_FACE_FILE + "window.addEventListener('load', () => putFace('A.txt', 'A'));"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        pager.k.page.wait_for_function("!!window.faceInternals")
        count, digest = pager.list_snapshot()
        assert count == 3
        pager.open_item(0, digest)
        assert len(sent) == 1 and "record=A" in sent[0] and "up=A.txt" in sent[0]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("script", "button", "rerender"),
    [
        (
            "const icon = root.querySelector('x-icon').attachShadow({mode: 'open'});"
            'icon.innerHTML = \'<img alt="Open" width="40" height="20"'
            ' style="display:block">\';',
            '<button style="padding:0;border:0"><x-icon style="display:inline-block;'
            'pointer-events:none"></x-icon></button>',
            "icon.firstChild.alt = 'Preview';",
        ),
        (
            "",
            '<button aria-label="Open" style="padding:0;border:0"><span'
            ' role="img button" style="display:inline-block;width:40px;height:20px">'
            "+</span></button>",
            "root.firstChild.setAttribute('aria-label', 'Preview');",
        ),
    ],
    ids=["open-root-img-alt", "first-role-img"],
)
def test_a_closed_root_button_labelled_through_an_open_root_or_its_role_is_read_whole(
    env: Env, script: str, button: str, rerender: str
) -> None:
    # Codex R58: Open turned Preview in the alt of an <img> inside an open
    # shadow root of an <x-icon> in a closed-root button, or in the
    # aria-label of a button holding <span role="img button"> (the walk up
    # took the span's fallback "button" for its role): each was pressed.
    # The label reads through open roots and slots; a role is its first
    # valid token.
    site = _closed_button_site(
        script + f"window.rerender = () => {{ {rerender} }};", button
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.rerender()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


def test_a_closed_root_button_labelled_through_an_open_root_still_opens(
    env: Env,
) -> None:
    # The same button, its label unchanged: it is pressed once.
    site = _closed_button_site(
        "const icon = root.querySelector('x-icon').attachShadow({mode: 'open'});"
        'icon.innerHTML = \'<img alt="Open" width="40" height="20"'
        ' style="display:block">\';',
        '<button style="padding:0;border:0"><x-icon style="display:inline-block;'
        'pointer-events:none"></x-icon></button>',
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def test_a_light_text_marker_reads_a_contents_box_s_generated_text_as_apart(
    env: Env,
) -> None:
    # Codex R58 (Playwright 1.44): ::before { content: "Pending"; order: 1 }
    # on a display: contents shadow element, between light flex items "No "
    # and "rows": its own box is 0x0, so nothing was read between them and
    # text:light=No rows ended the list. Generated text of a box of no box
    # of its own parts what it may paint between.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    marker = "text:light=No rows"
    site = _r54_light_site(
        '<span style="display:contents"><span style="order:0">No </span>'
        '<span style="order:2">rows</span></span>',
        '<div style="display:flex;gap:4px"><slot></slot><b class="sep"'
        ' style="display:contents"></b></div>'
        '<style>.sep::before { content: "Pending"; order: 1 }</style>',
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if "text:light" not in ds._PW_REFUSED_ENGINES:
            found = pager.k.page.locator(marker)
            assert found.count() == 1 and found.is_visible()
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "element",
    [
        '<label id="t" for="b">Open</label><button id="b" disabled>B</button>',
        '<label id="t"><button disabled>B</button>Open</label>',
        '<button disabled><span id="t">x</span></button>',
        '<label><a id="t" href="#x">Open</a><input disabled></label>',
        '<label id="t">Open</label>',
        '<fieldset disabled><div><button id="t">x</button></div></fieldset>',
        '<div role="button"><span id="t">x</span></div>',
        '<div role="checkbox" aria-disabled="true"><span id="t">x</span></div>',
    ],
    ids=[
        "label-for-a-disabled-button",
        "label-around-a-disabled-button",
        "span-in-a-disabled-button",
        "link-in-a-label",
        "label-with-no-control",
        "button-in-a-disabled-fieldset",
        "span-in-a-button-role",
        "span-in-a-disabled-checkbox-role",
    ],
)
def test_the_enabled_wait_retargets_and_reads_disabled_as_the_playwright_installed(
    env: Env, element: str
) -> None:
    # Codex R58: <label for="b">Open</label> for a <button id="b" disabled>,
    # and a <span> in a <button disabled>, are disabled to Playwright (it
    # reads the label's control, the button a node is in), and the wait
    # took them as enabled. Each is retargeted as the Playwright installed
    # retargets it.
    from openadapt.demo_synthesis import _ENABLED_JS

    site = f'<!doctype html><html><body><h1 id="header">H</h1>{element}</body></html>'
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header",), {})
        handle = kernel.page.query_selector("#t")
        assert handle is not None
        assert handle.evaluate(_ENABLED_JS) is kernel.page.locator("#t").is_enabled()
    finally:
        context.close()


@pytest.mark.parametrize(
    "element",
    [
        '<fieldset disabled><legend><button id="t">Open</button></legend></fieldset>',
        '<select><optgroup disabled><option id="t">x</option></optgroup></select>',
        "<script>customElements.define('x-face', class extends HTMLElement {"
        " static formAssociated = true; });</script>"
        '<x-face id="t" disabled>x</x-face>',
        '<fieldset disabled><legend>L</legend><legend><button id="t">x</button>'
        "</legend></fieldset>",
    ],
    ids=["legend-button", "optgroup-option", "form-associated", "second-legend"],
)
def test_the_enabled_wait_reads_native_disabled_as_the_playwright_installed(
    env: Env, element: str
) -> None:
    # Codex R59: a button in a disabled fieldset's first legend is disabled
    # to Playwright 1.44 (enabled from 1.52), and a disabled form-associated
    # element enabled to every version; the wait read :disabled instead,
    # and 1.44 pressed the legend's button. The wait reads native disabled
    # as the Playwright installed does; whatever it reads, a control the
    # browser disables takes no press.
    from openadapt.demo_synthesis import _ENABLED_JS

    site = (
        f'<!doctype html><html><body><h1 id="header">H</h1>{element}'
        "<script>window.clicks = 0; document.getElementById('t')"
        ".addEventListener('click', () => window.clicks++);</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "t"), {})
        kernel.timeout_ms = 1500
        page = kernel.page
        handle = page.query_selector("#t")
        assert handle is not None
        enabled = page.locator("#t").is_enabled()
        assert handle.evaluate(_ENABLED_JS) is enabled
        if not enabled or handle.evaluate("e => e.matches(':disabled')"):
            with pytest.raises(Exception):  # noqa: B017 - a timeout or a halt
                kernel.click("t")
            assert page.evaluate("window.clicks") == 0
    finally:
        context.close()


def test_the_versions_playwright_changed_its_label_rules_at() -> None:
    from openadapt import demo_synthesis as ds

    assert ds._pw_at("1.44.0", (1, 46)) is False
    assert ds._pw_at("1.46.0", (1, 46)) is True
    assert ds._pw_at("1.61.1-beta-1782139630000", (1, 65)) is False
    assert ds._pw_at("1.65.2", (1, 65)) is True
    assert ds._pw_at(None, (1, 65)) is True


def test_an_empty_marker_beside_many_contents_wrappers_reads_in_linear_time(
    env: Env,
) -> None:
    # Codex R58: each display: contents wrapper still filtered every piece
    # of text its box shows: 100, 800 and 1,600 wrappers took 10,000,
    # 640,000 and 2,560,000 steps, 6,400 over 2 s. What shows apart from a
    # wrapper's own is looked for nearest first, never gathered: linear.
    took: dict[int, float] = {}
    for n in (100, 800, 1600, 6400):
        context, pager = _r51_list_pager(
            env, _r57_wrapped_site(n), "#list .item", "text=No rows"
        )
        try:
            assert pager.empty_without_items() is True
            start = time.perf_counter()
            assert pager.empty_without_items() is True
            took[n] = time.perf_counter() - start
        finally:
            context.close()
    # Under 1 s unloaded (0.40 s on 1.61, 0.49 s in Docker); on a machine
    # slowed by other work, no more than linear in its own 100-wrapper read.
    assert took[6400] < max(1.0, 64 * took[100]), took
    # 16 times the wrappers in far under 256 (quadratic) times the time.
    assert took[1600] < 40 * max(took[100], 0.01), took
    # 8 times the wrappers in far under 64 (quadratic) times the time (same 2.5x
    # linear headroom as above so shared-runner GC/cache jitter does not flake).
    assert took[6400] < 20 * max(took[800], 0.02), took


# --- Codex R59: roots pushed after the document is sent, a control found ---
# --- across open roots and by its role as the browser reads it, a painted --
# --- empty-content separator, an unnamed empty File, native disabled as ----
# --- the Playwright installed reads it, and two pieces per wrapper ---------

_R59_ROLE_BUTTON_SITE = (
    '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
    '<div id="open" role="button" style="display:inline-block;width:80px;'
    'height:30px">Open</div><script>'
    "window.opens = 0; window.downs = 0; window.clicks = 0;"
    "const host = document.getElementById('open');"
    "host.addEventListener('click', () => window.opens++);"
    "window.addEventListener('mousedown', () => window.downs++, true);"
    "window.addEventListener('click', () => window.clicks++, true);"
    "window.attach = () => { const r = host.attachShadow({mode: 'closed'});"
    " r.innerHTML = '<button style=\"display:block;width:80px;height:30px;"
    "margin:0;padding:0\">Preview</button>'; window.root = r; };"
    "</script></body></html>"
)


def _r59_attach_after_document(kernel: Any, which: int, script: str) -> list[int]:
    """Run ``script`` right after the ``which``-th whole read of the page's
    shadow roots (:meth:`_roots_now`) gets DOM.getDocument's answer, before
    the flush after it; the reads counted so far."""
    now = kernel._roots_now
    calls: list[int] = []

    def roots_now(whole: bool = False) -> Any:
        if whole:
            calls.append(1)
            if len(calls) == which:
                devtools = kernel._devtools()
                send = devtools.send

                def sent(method: str, params: Any = None) -> Any:
                    got = send(method, params)
                    if method == "DOM.getDocument":
                        del devtools.send
                        kernel.page.evaluate(script)
                    return got

                devtools.send = sent
        return now(whole)

    kernel._roots_now = roots_now  # type: ignore[method-assign]
    return calls


@pytest.mark.parametrize("which", [1, 2], ids=["before-the-point", "last-look"])
def test_a_closed_root_attached_right_after_the_document_is_sent_is_not_pressed(
    env: Env, which: int
) -> None:
    # Codex R59: a closed root (a Preview button filling the host) attached
    # to a div[role=button] "Open" right after DOM.getDocument answered in
    # the last look's read of the roots: the flush after took it into the
    # count, and Preview took a mousedown and a click. A root pushed once
    # the document is sent, or since the count read before the point was
    # checked, halts with nothing pressed.
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, _R59_ROLE_BUTTON_SITE, ("header", "open"), {})
        calls = _r59_attach_after_document(kernel, which, "window.attach()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert len(calls) >= which
        page = kernel.page
        assert page.evaluate("[!!window.root, window.downs, window.clicks]") == [
            True,
            0,
            0,
        ]
    finally:
        context.close()


def test_a_role_button_with_no_root_attached_still_opens(env: Env) -> None:
    # The same control, no root attached: two whole reads, one press.
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, _R59_ROLE_BUTTON_SITE, ("header", "open"), {})
        calls = _r59_attach_after_document(kernel, 99, "0")
        kernel.click("open")
        assert len(calls) == 2
        assert kernel.page.evaluate("[window.downs, window.opens]") == [1, 1]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("script", "button"),
    [
        (
            "const icon = root.querySelector('x-icon').attachShadow({mode: 'open'});"
            "icon.innerHTML = '<span style=\"display:inline-block;width:40px;"
            "height:20px\">+</span>';",
            '<button aria-label="Open" style="padding:0;border:0"><x-icon'
            ' style="display:inline-block"></x-icon></button>',
        ),
        (
            "",
            '<button aria-label="Open" style="padding:0;border:0"><span'
            ' role="img&#9;button button" style="display:inline-block;width:40px;'
            'height:20px">+</span></button>',
        ),
    ],
    ids=["icon-in-an-open-root", "tab-between-roles"],
)
def test_a_closed_root_button_hit_through_an_open_root_or_a_tabbed_role_is_read_whole(
    env: Env, script: str, button: str
) -> None:
    # Codex R59: the <span> hit in an <x-icon>'s open root in a closed-root
    # <button aria-label="Open">, or a <span role="img<TAB>button button">
    # (an img to the browser) in it: the walk up stopped at the open root,
    # or took "button" for the span's role, and the button relabelled
    # Preview was pressed. The walk crosses shadow roots, and reads a role
    # split at any whitespace.
    site = _closed_button_site(
        script + "window.rerender = () => {"
        " root.firstChild.setAttribute('aria-label', 'Preview'); };",
        button,
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.rerender()")
        with pytest.raises(Escalation) as exc:
            kernel.click("open")
        assert exc.value.code == "STALE_PAGE"
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


@pytest.mark.parametrize(
    "button",
    [
        '<button aria-label="Open" style="padding:0;border:0"><x-icon'
        ' style="display:inline-block"></x-icon></button>',
        '<button aria-label="Open" style="padding:0;border:0"><span'
        ' role="img&#9;button button" style="display:inline-block;width:40px;'
        'height:20px">+</span></button>',
    ],
    ids=["icon-in-an-open-root", "tab-between-roles"],
)
def test_a_closed_root_button_hit_through_an_open_root_or_a_tabbed_role_opens(
    env: Env, button: str
) -> None:
    # The same buttons, their labels unchanged: each is pressed once.
    site = _closed_button_site(
        "const icon = root.querySelector('x-icon');"
        "if (icon) icon.attachShadow({mode: 'open'}).innerHTML ="
        " '<span style=\"display:inline-block;width:40px;height:20px\">+</span>';",
        button,
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        kernel.click("open")
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


_R59_PENDING_SVG = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='60'"
    " height='20'%3E%3Ctext x='0' y='15' font-size='14'%3EPending%3C/text%3E%3C/svg%3E"
)


def _r59_separator_site(rule: str) -> str:
    """R58's flex box: light "No " (order 0) and "rows" (order 2) in a
    display: contents span, slotted beside a display: contents shadow
    element whose ::before is ``rule``."""
    return _r54_light_site(
        '<span style="display:contents"><span style="order:0">No </span>'
        '<span style="order:2">rows</span></span>',
        '<div style="display:flex;gap:4px"><slot></slot><b class="sep"'
        ' style="display:contents"></b></div>'
        f"<style>.sep::before {{ {rule} }}</style>",
    )


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
def test_an_empty_content_separator_that_paints_parts_the_marker(
    env: Env, marker: str
) -> None:
    # Codex R59: ::before { content: ""; order: 1 } 60x20 with an SVG
    # background showing "Pending", on a display: contents element between
    # "No " and "rows": its content "" was read as no box at all, and
    # text=No rows (text:light=No rows on 1.44) ended the list with []. Only
    # content none or normal makes no box; one that paints parts the text.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(
        'content: ""; order: 1; width: 60px; height: 20px;'
        f' background: url("{_R59_PENDING_SVG}") no-repeat'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        refused = marker.split("=")[0] in ds._PW_REFUSED_ENGINES
        if not refused:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "rule",
    [
        'content: ""; order: 1; display: block; width: 60px; height: 20px',
        'content: ""; order: 1; display: block; width: 0; height: 20px;'
        " background: red",
        "content: none; order: 1; width: 60px; height: 20px; background: red",
    ],
    ids=["paints-nothing", "no-width", "content-none"],
)
def test_an_empty_content_separator_that_paints_nothing_leaves_the_marker(
    env: Env, rule: str
) -> None:
    # A content "" box that paints nothing, or none of any width, and
    # content: none (no box at all): "No rows" still reads together.
    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


_R59_EMPTY_FACE = (
    "customElements.define('x-face', class extends HTMLElement {"
    " static formAssociated = true;"
    " constructor() { super(); window.faceInternals = this.attachInternals(); } });"
    "window.putEmpty = time => window.faceInternals.setFormValue("
    "new File([], '', {lastModified: time}));"
)


@pytest.mark.parametrize("swap", [True, False], ids=["swapped", "kept"])
def test_an_unnamed_empty_form_associated_file_swapped_while_files_are_read_sends_nothing(
    env: Env, swap: bool
) -> None:
    # Codex R59: a form-associated element held new File([], "",
    # {lastModified: 1000}); while the form's other file was read, another
    # unnamed empty File (lastModified 2000) took its place, and was sent:
    # an unnamed empty File was keyed by its name and type alone, never
    # taken as a File. Every File a form holds is the very File again.
    fields = (
        '<input type="file" name="up"><x-face name="face"></x-face>'
        '<input type="hidden" name="record" value="A">'
    )
    setup = (
        _R53_FILE
        + _R59_EMPTY_FACE
        + _r57_while_read("putEmpty(2000)" if swap else "0")
        + "window.addEventListener('load', () => { put('A'); putEmpty(1000); });"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        page = pager.k.page
        page.wait_for_function(
            "!!window.faceInternals"
            " && document.getElementById('f').elements.up.files.length"
        )
        _r55_change_after_aim(pager.k, "window.armed = true")
        _count, digest = pager.list_snapshot()
        if swap:
            with pytest.raises(Escalation) as exc:
                pager.open_item(0, digest)
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("window.changed") is True
            assert sent == [] and page.url == "https://review.example/"
        else:
            pager.open_item(0, digest)
            assert len(sent) == 1 and "face=&record=A" in sent[0]
    finally:
        context.close()


def test_a_form_associated_payload_beside_an_empty_file_input_still_opens(
    env: Env,
) -> None:
    # The empty File a payload holds for a file input with no file chosen
    # is made afresh at every build: read by its name and type alone, the
    # row opens.
    fields = (
        '<input type="file" name="up"><x-face name="face"></x-face>'
        '<input type="hidden" name="record" value="A">'
    )
    setup = (
        _R58_FACE_FILE + "window.addEventListener('load', () => putFace('A.txt', 'A'));"
    )
    context, pager, sent = _r53_form_pager(env, fields, "0", setup)
    try:
        pager.k.page.wait_for_function("!!window.faceInternals")
        _count, digest = pager.list_snapshot()
        pager.open_item(0, digest)
        assert len(sent) == 1 and "face=A.txt" in sent[0]
    finally:
        context.close()


def _r59_two_piece_site(n: int) -> str:
    wrappers = '<span style="display:contents">Item <b>X</b></span>' * n
    return _r57_wrapped_site(0).replace(
        '<div id="wrap"></div>', f'<div id="wrap">{wrappers}</div>'
    )


def test_an_empty_marker_beside_many_two_piece_wrappers_reads_in_n_log_n(
    env: Env,
) -> None:
    # Codex R59: each display: contents wrapper holding "Item <b>X</b>",
    # two pieces with nothing shown between them, looked at every piece
    # outside it for that gap: 800 and 1,600 wrappers took 1,286,394 and
    # 5,132,794 visits, 6,400 about 4 s. What shows apart is sorted once
    # per box in the order it paints; a gap is two binary searches.
    took: dict[int, float] = {}
    for n in (100, 800, 1600, 6400):
        context, pager = _r51_list_pager(
            env, _r59_two_piece_site(n), "#list .item", "text=No rows"
        )
        try:
            assert pager.empty_without_items() is True
            start = time.perf_counter()
            assert pager.empty_without_items() is True
            took[n] = time.perf_counter() - start
        finally:
            context.close()
    # Under 1 s unloaded; on a machine slowed by other work, no more than
    # n log n in its own 100-wrapper read.
    assert took[6400] < max(1.0, 100 * took[100]), took
    # 16 times the wrappers in far under 256 (quadratic) times the time.
    assert took[1600] < 40 * max(took[100], 0.01), took
    assert took[6400] < 12 * max(took[800], 0.02), took


# --- Codex R60: a control found through the slot it renders in and held ---
# --- as the very object, every role Chromium knows, quotes and filters ----
# --- on generated content, lines made of text alone, and Playwright's ------
# --- presentational tables --------------------------------------------------

_R60_COUNTERS = (
    "window.downs = 0; window.clicks = 0;"
    "window.addEventListener('mousedown', () => window.downs++, true);"
    "window.addEventListener('click', () => window.clicks++, true);"
)

_R60_ICON = (
    "customElements.define('x-icon', class extends HTMLElement { constructor() {"
    " super(); this.attachShadow({mode: 'open'}).innerHTML = '<button"
    ' aria-label="Open" style="padding:0;border:0;display:block"><slot></slot>'
    "</button>'; } });"
)


def _r60_slotted_icon_site(relabel: bool) -> str:
    """A closed root holding an <x-icon> whose light <span>+</span> its
    open root slots into <button aria-label="Open">: relabelled Preview on
    pointerenter with ``relabel``."""
    change = (
        "host.addEventListener('pointerenter', () => root.firstChild.shadowRoot"
        ".querySelector('button').setAttribute('aria-label', 'Preview'));"
        if relabel
        else ""
    )
    return _closed_button_site(
        _R60_COUNTERS + change,
        '<x-icon style="display:inline-block"><span style="display:inline-block;'
        'width:40px;height:20px">+</span></x-icon>',
    ).replace("<script>", "<script>" + _R60_ICON, 1)


@pytest.mark.parametrize("relabel", [True, False], ids=["relabelled", "kept"])
def test_a_span_slotted_into_a_relabelled_button_is_read_through_its_slot(
    env: Env, relabel: bool
) -> None:
    # Codex R60: a <span>+</span> in a closed root, slotted by its
    # <x-icon>'s open root into <button aria-label="Open"><slot>: the walk
    # up skipped the slot, never reached the button, and relabelled Preview
    # on pointerenter it took a mousedown and a click. The walk follows the
    # flat tree; kept "Open", the button opens once.
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(
            context, _r60_slotted_icon_site(relabel), ("header", "open"), {}
        )
        page = kernel.page
        if relabel:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.opens]") == [1, 1]
    finally:
        context.close()


@pytest.mark.parametrize("replace", [True, False], ids=["replaced", "kept"])
def test_a_button_replaced_by_its_clone_keeping_its_icon_is_not_pressed(
    env: Env, replace: bool
) -> None:
    # Codex R60: on pointerenter a closed-root <button aria-label="Open">
    # is replaced by its shallow clone (its own click handler), its
    # <span>+</span> moved in: the same span hit, the same label read, and
    # the clone took the click. The control is held as the very object.
    swap = (
        "host.addEventListener('pointerenter', () => {"
        " const old = root.firstChild; const twin = old.cloneNode(false);"
        " twin.onclick = () => window.previews++;"
        " twin.appendChild(old.firstChild); old.replaceWith(twin); });"
        if replace
        else ""
    )
    site = _closed_button_site(
        _R60_COUNTERS + swap,
        '<button aria-label="Open" style="padding:0;border:0"><span'
        ' style="display:inline-block;width:40px;height:20px">+</span></button>',
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if replace:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate(
                "[window.downs, window.clicks, window.opens, window.previews]"
            ) == [0, 0, 0, 0]
        else:
            kernel.click("open")
            assert page.evaluate("[window.opens, window.previews]") == [1, 0]
    finally:
        context.close()


@pytest.mark.parametrize("relabel", [True, False], ids=["relabelled", "kept"])
@pytest.mark.parametrize(
    "role", ["graphics-symbol button", "image button", "doc-noteref button"]
)
def test_a_span_of_an_aria_1_3_or_graphics_role_reads_its_button_whole(
    env: Env, role: str, relabel: bool
) -> None:
    # Codex R60: <span role="graphics-symbol button"> (or "image button")
    # in a closed-root <button aria-label="Open">: the browser reads a
    # graphics-symbol (an image), but its role was not known and the span
    # read as the button, so the button relabelled Preview on pointerenter
    # took a mousedown and a click. Every concrete role Chromium knows is
    # known; kept "Open", the button opens once.
    change = (
        "host.addEventListener('pointerenter', () =>"
        " root.firstChild.setAttribute('aria-label', 'Preview'));"
        if relabel
        else ""
    )
    site = _closed_button_site(
        _R60_COUNTERS + change,
        f'<button aria-label="Open" style="padding:0;border:0"><span role="{role}"'
        ' style="display:inline-block;width:40px;height:20px">+</span></button>',
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if relabel:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
@pytest.mark.parametrize(
    "rule",
    [
        'content: open-quote; quotes: "Pending" "End"; order: 1',
        "content: counter(n); counter-reset: n 7; order: 1",
    ],
    ids=["open-quote", "counter"],
)
def test_a_quote_or_counter_separator_parts_the_marker(
    env: Env, marker: str, rule: str
) -> None:
    # Codex R60: ::before { content: open-quote; quotes: "Pending" "End";
    # order: 1 } between "No " and "rows" draws "Pending", but only strings
    # were read as its text, and the list ended empty. Content other than
    # strings, attr() and no-open-quote / no-close-quote draws.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "rule",
    [
        'content: ""; order: 1; width: 60px; height: 20px;'
        f' background: url("{_R59_PENDING_SVG}") no-repeat; filter: opacity(0)',
        'content: "Pending"; order: 1; filter: opacity(0%)',
        "content: no-open-quote; order: 1",
        'content: "" attr(data-none); order: 1',
    ],
    ids=["filtered-svg", "filtered-text", "no-open-quote", "empty-attr"],
)
def test_a_separator_that_draws_nothing_leaves_the_list_empty(
    env: Env, rule: str
) -> None:
    # Codex R60: the R59 60x20 SVG-background separator under filter:
    # opacity(0) paints nothing, yet it parted "No rows" and the empty list
    # halted. A pseudo-element filtered to nothing, or one whose content
    # draws no text, leaves the list empty: [].
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


def _r60_grid_site(svg: str) -> str:
    """Light "No " and "rows" (rows 1 and 3 of a grid of three 30px rows),
    slotted beside shadow "Pending" (row 2, indented 5px) and ``svg`` in
    the second column."""
    return _r54_light_site(
        '<span style="display:contents"><span style="grid-row:1;grid-column:1">No'
        ' </span><span style="grid-row:3;grid-column:1">rows</span></span>',
        '<div style="display:grid;grid-template-rows:30px 30px 30px;'
        'grid-template-columns:100px 40px"><slot></slot><span style="grid-row:2;'
        f'grid-column:1;padding-left:5px">Pending</span>{svg}</div>',
    )


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
@pytest.mark.parametrize(
    "svg",
    [
        '<svg style="grid-row:1 / 4;grid-column:2" width="40" height="90"></svg>',
        "",
    ],
    ids=["tall-svg", "no-svg"],
)
def test_a_tall_svg_beside_three_text_rows_leaves_them_three_lines(
    env: Env, marker: str, svg: str
) -> None:
    # Codex R60: a 90px SVG across three 30px grid rows of "No ", shadow
    # "Pending" (indented 5px) and "rows" joined them into one line, read
    # across: "No " and "rows" (both at 0px) ran together before
    # "Pending", and the list ended empty with []. Lines are made of text
    # alone: "Pending" parts them, with or without the SVG.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(env, _r60_grid_site(svg), "#list .item", marker)
    try:
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_a_tall_svg_beside_one_text_row_still_reads_it_whole(env: Env) -> None:
    # "No " and "rows" on one grid row, the SVG across all three: one line,
    # nothing between them, the list empty.
    site = _r54_light_site(
        '<span style="display:contents"><span style="grid-row:1;grid-column:1">No'
        ' </span><span style="grid-row:1;grid-column:2">rows</span></span>',
        '<div style="display:grid;grid-template-rows:30px 30px 30px;'
        'grid-template-columns:30px 40px 40px"><slot></slot><svg style="grid-row:1 / 4;'
        'grid-column:3" width="40" height="90"></svg></div>',
    )
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "element",
    [
        '<table role="presentation"><tr id="t" aria-disabled="true"><td>Open</td>'
        "</tr></table>",
        '<table role="none"><tr id="t" aria-disabled="true"><td>Open</td></tr></table>',
        '<table role="presentation"><tr aria-disabled="true"><td id="t">Open</td>'
        "</tr></table>",
        '<table role="none"><tr aria-disabled="true"><th id="t">Open</th>'
        "<td>x</td></tr></table>",
        '<table role="presentation" aria-label="x"><tr id="t" aria-disabled="true">'
        "<td>Open</td></tr></table>",
        '<table role="presentation" tabindex="0"><tr id="t" aria-disabled="true">'
        "<td>Open</td></tr></table>",
        '<table role="presentation" aria-describedby="h"><tr id="t"'
        ' aria-disabled="true"><td>Open</td></tr></table>',
        '<table><tr id="t" aria-disabled="true"><td>Open</td></tr></table>',
        '<table><tr role="none" id="t" aria-disabled="true"><td>Open</td></tr></table>',
        '<table role="grid"><tr><td id="t" aria-disabled="true">Open</td></tr></table>',
    ],
    ids=[
        "presentation-row",
        "none-row",
        "presentation-cell",
        "none-header",
        "label-kept-presentational",
        "focusable-table",
        "global-attribute-table",
        "plain-row",
        "row-none",
        "grid-cell",
    ],
)
def test_the_enabled_wait_reads_presentational_tables_as_playwright(
    env: Env, element: str
) -> None:
    # Codex R60: <tr aria-disabled="true"> in <table role="presentation">
    # is presentational to Playwright (1.44 and 1.61): is_enabled() true,
    # click() lands; the wait read the row's own role and timed out. The
    # wait takes the none or presentation role a table holds onto its row
    # groups, rows and cells (unless it is focusable or has a global ARIA
    # attribute), and a none or presentation role on the element only
    # where it is not focusable and has none, as getAriaRole does.
    from openadapt.demo_synthesis import _ENABLED_JS

    site = (
        f'<!doctype html><html><body><h1 id="header">H</h1>{element}'
        "<script>window.clicks = 0; document.getElementById('t')"
        ".addEventListener('click', () => window.clicks++);</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "t"), {})
        kernel.timeout_ms = 1500
        page = kernel.page
        handle = page.query_selector("#t")
        assert handle is not None
        enabled = page.locator("#t").is_enabled()
        assert handle.evaluate(_ENABLED_JS) is enabled
        if enabled:
            page.locator("#t").click(timeout=3000)
            assert page.evaluate("window.clicks") == 1
        else:
            with pytest.raises(Exception):  # noqa: B017 - the enabled wait times out
                kernel.click("t")
            assert page.evaluate("window.clicks") == 0
    finally:
        context.close()


# --- Codex R61: a slot in a closed root, labels named in their own root, --
# --- the quotes generated text takes, lines a tall glyph never joins, -----
# --- boxes on every line they cross, and generated text that draws no ink -

_R61_CLOSED_ICON = (
    "customElements.define('x-icon', class extends HTMLElement { constructor() {"
    " super(); this.inner = this.attachShadow({mode: 'closed'}); this.inner.innerHTML"
    ' = \'<button aria-label="Open" style="padding:0;border:0;display:block">'
    "<slot></slot></button>'; } });"
)


@pytest.mark.parametrize("relabel", [True, False], ids=["relabelled", "kept"])
def test_a_span_slotted_through_a_closed_root_into_a_relabelled_button_is_not_pressed(
    env: Env, relabel: bool
) -> None:
    # Codex R61: R60's <span>+</span> slotted into <button aria-label="Open">,
    # the <x-icon>'s root closed: its assignedSlot is null to every script,
    # the walk up passed the button by, and relabelled Preview on
    # pointerenter it took a mousedown and a click. The walk takes the slot
    # a node renders in inside a closed root too, as DevTools finds it.
    change = (
        "host.addEventListener('pointerenter', () => root.firstChild.inner"
        ".querySelector('button').setAttribute('aria-label', 'Preview'));"
        if relabel
        else ""
    )
    site = _closed_button_site(
        _R60_COUNTERS + change,
        '<x-icon style="display:inline-block"><span style="display:inline-block;'
        'width:40px;height:20px">+</span></x-icon>',
    ).replace("<script>", "<script>" + _R61_CLOSED_ICON, 1)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if relabel:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.opens]") == [1, 1]
    finally:
        context.close()


_R61_UNLABELLED_ICON = _R60_ICON.replace(' aria-label="Open"', "")


@pytest.mark.parametrize("relabel", [True, False], ids=["relabelled", "kept"])
def test_a_slotted_icon_labelled_in_its_own_root_is_read_there(
    env: Env, relabel: bool
) -> None:
    # Codex R61: an unlabelled button in an <x-icon>'s open root takes a
    # slotted <span role="img" aria-labelledby="lbl">, and <span hidden
    # id="lbl">Open</span> sits beside the <x-icon> in the closed root: the
    # id was looked up in the button's root, never found, and "Open"
    # turned "Preview" on pointerenter took a click. An id is looked up in
    # the root of the element that names it.
    change = (
        "host.addEventListener('pointerenter', () =>"
        " root.getElementById('lbl').textContent = 'Preview');"
        if relabel
        else ""
    )
    site = _closed_button_site(
        _R60_COUNTERS + change,
        '<x-icon style="display:inline-block"><span role="img" aria-labelledby="lbl"'
        ' style="display:inline-block;width:40px;height:20px">+</span></x-icon>'
        '<span hidden id="lbl">Open</span>',
    ).replace("<script>", "<script>" + _R61_UNLABELLED_ICON, 1)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if relabel:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.opens]") == [1, 1]
    finally:
        context.close()


@pytest.mark.parametrize(
    ("rule", "change"),
    [
        (
            'content: open-quote; quotes: "Open" "End"',
            'root.firstChild.style.quotes = \'"Preview" "End"\'',
        ),
        ("content: attr(data-l)", "root.firstChild.setAttribute('data-l', 'Shut')"),
        ('content: open-quote; quotes: "Open" "End"', ""),
    ],
    ids=["quotes", "attr", "kept"],
)
def test_a_generated_label_whose_quotes_or_attr_turn_is_not_pressed(
    env: Env, rule: str, change: str
) -> None:
    # Codex R61: a closed-root button whose ::before { content: open-quote;
    # quotes: "Open" "End" } reads "Open", its quotes turned "Shut" "End"
    # after the hit check: its content stayed "open-quote", and the button
    # Chromium names Shut took a click. What generated text draws from
    # (the quotes, the attributes attr() names) is read with it; kept, the
    # button opens once.
    site = _closed_button_site(
        _R60_COUNTERS + f"window.change = () => {{ {change}; }};",
        '<button data-l="Open" style="padding:0;border:0;font:16px monospace"><span'
        ' style="display:inline-block;width:80px;height:20px"></span></button>'
        f"<style>button::after {{ {rule} }}</style>",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        _r55_change_after_aim(kernel, "window.change()")
        page = kernel.page
        if change:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.opens]") == [1, 1]
    finally:
        context.close()


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
def test_a_tall_glyph_beside_three_text_rows_leaves_them_three_lines(
    env: Env, marker: str
) -> None:
    # Codex R61: R60's 90px SVG made a text "1" in an 80px/90px font: that
    # tall text box joined the three 30px rows of "No ", "Pending" and
    # "rows" into one line, "No " and "rows" ran together, and the list
    # ended empty with []. A text box joins a line only where no shorter
    # line beside it is crossed: the glyph sits on each it crosses.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r60_grid_site(
        '<span style="grid-row:1 / 4;grid-column:2;font:80px/90px sans-serif">1</span>'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


_R61_PENDING_SVG = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100'"
    " height='60'%3E%3Ctext x='0' y='45' font-size='14'%3EPending%3C/text%3E%3C/svg%3E"
)


def _r61_spanning_site(img: bool) -> str:
    """Two 30px grid rows: shadow "Status" in row 1, light "No " and "rows"
    in row 2's outer columns, and with ``img`` a 100x60 image drawing
    "Pending" at y=45 across both rows of the middle column."""
    return _r54_light_site(
        '<span style="display:contents"><span style="grid-row:2;grid-column:1">No'
        ' </span><span style="grid-row:2;grid-column:3">rows</span></span>',
        '<div style="display:grid;grid-template-rows:30px 30px;'
        'grid-template-columns:100px 100px 100px"><slot></slot><span'
        ' style="grid-row:1;grid-column:1">Status</span>'
        + (
            f'<img style="grid-row:1 / 3;grid-column:2" width="100" height="60"'
            f' src="{_R61_PENDING_SVG}">'
            if img
            else ""
        )
        + "</div>",
    )


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
def test_an_image_across_two_rows_parts_the_marker_on_the_second(
    env: Env, marker: str
) -> None:
    # Codex R61: a 100x60 <img> drawing "Pending" across two 30px grid rows,
    # between "No " and "rows" on the second: it was set on the first line
    # alone ("Status"), "No rows" read together, and the list ended empty
    # with []. A box sits on every line it crosses.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r61_spanning_site(True), "#list .item", marker
    )
    try:
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_two_rows_with_no_image_between_read_the_marker_whole(env: Env) -> None:
    # The same rows with no image: "No rows" reads together, the list empty.
    context, pager = _r51_list_pager(
        env, _r61_spanning_site(False), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


@pytest.mark.parametrize(
    "rule",
    [
        "content: open-quote; quotes: none; order: 1",
        'content: open-quote; quotes: "" ""; order: 1',
        'content: "Pending"; color: transparent; order: 1',
        'content: "Pending"; color: rgba(0, 0, 0, 0); order: 1',
        'content: "Pending"; font-size: 0; order: 1',
        "content: counter(n); counter-reset: n 7; color: transparent; order: 1",
    ],
    ids=[
        "quotes-none",
        "empty-quotes",
        "transparent-text",
        "clear-rgba-text",
        "no-font-size",
        "transparent-counter",
    ],
)
def test_generated_text_that_draws_no_ink_leaves_the_list_empty(
    env: Env, rule: str
) -> None:
    # Codex R61: ::before { content: open-quote; quotes: none } draws no
    # quote, and content "Pending" in a transparent color (no background,
    # border, shadow or outline) draws no pixel: each parted "No rows" and
    # the empty list halted. Generated text parts the marker only where it
    # puts ink on the screen.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


@pytest.mark.parametrize(
    "rule",
    [
        'content: open-quote; quotes: "Pending" "End"; order: 1',
        'content: "Pending"; order: 1',
        'content: "Pending"; color: transparent; text-shadow: 0 0 1px red; order: 1',
        'content: "Pending"; color: transparent; background: red; order: 1',
    ],
    ids=["quote", "text", "shadowed-text", "painted-box"],
)
def test_generated_text_that_draws_ink_parts_the_marker(env: Env, rule: str) -> None:
    # The same separators drawn: a quote, text in a color, clear text with
    # a shadow, or a box that paints: "No rows" is parted and the list halts.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R62: the control held by what Chromium names it and the nodes ---
# --- around the hit, lines no staircase joins, boxes held as intervals, ----
# --- and generated text read by the ink each token draws -------------------

#: A closed root's <x-wrap> holding <span>+</span> put out of place, once,
#: by a new <x-wrap>, its closed root (attached while it is detached, so
#: DevTools pushes none) holding <button aria-label="Shut"> whose slot
#: takes the very <span>.
_R62_REPLACED_WRAP = (
    "if (window.replaced) return; window.replaced = true;"
    " const old = root.firstChild; const w = document.createElement('x-wrap');"
    " const r = w.attachShadow({mode: 'closed'});"
    ' r.innerHTML = \'<button aria-label="Shut" style="padding:0;border:0;'
    "display:block\"><slot></slot></button>';"
    " r.firstChild.onclick = () => window.previews++;"
    " w.appendChild(old.firstChild); old.replaceWith(w);"
)

_R62_SPAN = '<span style="display:inline-block;width:40px;height:20px">+</span>'
_R62_BUTTON = 'style="padding:0;border:0;width:140px;height:25px;font:16px monospace"'

#: Each case: the closed root's content, a script run with the counters,
#: the change, and whether it runs on pointerenter (else after the hit
#: check, right before the last look).
_R62_RELABELLED = {
    # Finding 1: an ancestor replaced by a new closed-root component.
    "replaced-ancestor": (
        f"<x-wrap>{_R62_SPAN}</x-wrap>",
        "",
        _R62_REPLACED_WRAP,
        False,
    ),
    # Finding 2a: the visible <label for> beside a blank button turns.
    "label-for": (
        f'<button id="act" {_R62_BUTTON}></button><label for="act">One</label>',
        "",
        "root.querySelector('label').textContent = 'Two';",
        False,
    ),
    # Finding 2b: an id holding a no-break space, one IDREF.
    "nbsp-idref": (
        f'<button aria-labelledby="x&#160;y" {_R62_BUTTON}>+</button>'
        '<span hidden id="x&#160;y">One</span>',
        "",
        "root.getElementById('x\\u00a0y').textContent = 'Two';",
        False,
    ),
    # Finding 2c: ariaLabelledByElements, the label turned on pointerenter.
    "reflected-label": (
        f"<button {_R62_BUTTON}>+</button><span hidden>One</span>",
        "root.firstChild.ariaLabelledByElements = [root.lastChild];",
        "root.lastChild.textContent = 'Two';",
        True,
    ),
    # Finding 3a: a no-open-quote before the button (set out of flow: the
    # button never moves) raises its quote depth: "Open" turns "Shut".
    "quote-depth": (
        '<section style="display:contents"><i style="position:absolute"></i>'
        f"<button {_R62_BUTTON}></button></section>"
        '<style>section { quotes: "Open" "End" "Shut" "End" }'
        " button::after { content: open-quote }"
        " i.on::before { content: no-open-quote }</style>",
        "",
        "root.querySelector('i').className = 'on';",
        False,
    ),
    # Finding 3b: the counter a labelling span draws turns 1 to 2.
    "label-counter": (
        f'<section style="counter-reset: n 1"><button aria-labelledby="label"'
        f' {_R62_BUTTON}>+</button><span id="label">Row</span></section>'
        "<style>#label::after { content: counter(n) }</style>",
        "",
        "root.firstChild.style.counterReset = 'n 2';",
        False,
    ),
    # Finding 8: the description turned on pointerenter.
    "description": (
        f'<button aria-describedby="d" {_R62_BUTTON}>Open</button>'
        '<span hidden id="d">One</span>',
        "",
        "root.getElementById('d').textContent = 'Two';",
        True,
    ),
}


@pytest.mark.parametrize("changed", [True, False], ids=["changed", "kept"])
@pytest.mark.parametrize("case", sorted(_R62_RELABELLED))
def test_a_control_chromium_names_or_places_otherwise_at_the_press_is_not_pressed(
    env: Env, case: str, changed: bool
) -> None:
    # Codex R62: a closed-root ancestor replaced by a new component (its
    # closed root attached while detached, so DevTools pushed none), a
    # <label for> beside a blank button, an IDREF holding a no-break space,
    # ariaLabelledByElements, a quote depth moved by a no-open-quote before
    # the button, a counter in a labelling span and an aria-describedby
    # each turned between the hit check and the press: the button took a
    # mousedown and a click. The press holds the nodes DevTools finds
    # around the hit and the role, name and description Chromium gives the
    # control, with the text laid out in each node they come from, and
    # checks them again right before the press; kept, it opens once.
    content, setup, change, on_enter = _R62_RELABELLED[case]
    script = setup
    if changed and on_enter:
        script += f"host.addEventListener('pointerenter', () => {{ {change} }});"
    elif changed:
        script += f"window.change = () => {{ {change} }};"
    site = _closed_button_site(_R60_COUNTERS + script, content)
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if case == "reflected-label" and not page.evaluate(
            "'ariaLabelledByElements' in Element.prototype"
        ):
            pytest.skip("this Chromium has no ariaLabelledByElements")
        if changed and not on_enter:
            _r55_change_after_aim(kernel, "window.change()")
        if changed:
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate(
                "[window.downs, window.clicks, window.opens, window.previews]"
            ) == [0, 0, 0, 0]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.clicks]") == [1, 1]
    finally:
        context.close()


def _r62_hosts_site(n: int) -> str:
    """A light-DOM Open button beside ``n`` empty hosts, each with a closed
    shadow root."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<button id="open">Open</button>' + '<div class="h"></div>' * n + "<script>"
        "window.opens = 0;"
        " document.getElementById('open').onclick = () => window.opens++;"
        " for (const h of document.querySelectorAll('.h'))"
        " h.attachShadow({mode: 'closed'});</script></body></html>"
    )


def test_a_click_beside_many_closed_roots_resolves_only_its_own(env: Env) -> None:
    # Codex R62: an ordinary light-DOM click beside 0, 128 and 512 empty
    # hosts with closed roots issued 1, 129 and 513 DOM.resolveNode calls:
    # the hold resolved every closed root in the document. Only the closed
    # roots around the hit (and in its control) are resolved.
    resolved: dict[int, int] = {}
    for n in (0, 128, 512):
        context = env.browser.new_context()
        try:
            kernel = _site_kernel(context, _r62_hosts_site(n), ("header", "open"), {})
            devtools = kernel._devtools()
            real = devtools.send
            calls: Counter[str] = Counter()

            def send(method: str, params: Any = None, real: Any = real) -> Any:
                calls[method] += 1
                return real(method, params)

            devtools.send = send
            kernel.click("open")
            assert kernel.page.evaluate("window.opens") == 1
            resolved[n] = calls["DOM.resolveNode"]
        finally:
            context.close()
    assert resolved[512] == resolved[0] <= 5, resolved
    assert resolved[128] == resolved[0], resolved


def _r62_placed_site(spans: list[tuple[str, int, int, int, bool]]) -> str:
    """Spans set absolutely, each ``(text, left, top, font size, light)``:
    light ones in a display: contents span slotted into a shadow box that
    holds the rest."""

    def span(text: str, left: int, top: int, size: int) -> str:
        return (
            f'<span style="position:absolute;left:{left}px;top:{top}px;'
            f'font:{size}px/{size}px monospace;white-space:pre">{text}</span>'
        )

    light = "".join(span(t, x, y, s) for t, x, y, s, lit in spans if lit)
    shadow = "".join(span(t, x, y, s) for t, x, y, s, lit in spans if not lit)
    return _r54_light_site(
        f'<span style="display:contents">{light}</span>',
        '<div style="position:relative;height:120px;width:400px"><slot></slot>'
        f"{shadow}</div>",
    )


#: Codex R62's staircase: "1" crosses the lines of "No " and "Pending",
#: "2" those of "Pending" and "rows", each taller than the one before.
_R62_STAIRCASE = [
    ("No ", 0, 0, 10, True),
    ("Pending", 40, 20, 18, False),
    ("rows", 0, 50, 26, True),
    ("1", 230, 6, 16, False),
    ("2", 260, 33, 22, False),
]


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
def test_successively_taller_glyphs_never_join_three_text_rows(
    env: Env, marker: str
) -> None:
    # Codex R62: "1" crossing the rows of "No " and "Pending" stretched the
    # first line over "Pending", and a taller "2" crossing "Pending" and
    # "rows" stretched it over "rows": "No " and "rows" read together, and
    # the list ended empty with []. A line keeps the band of the text that
    # started it: no box ever stretches it.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r62_placed_site(_R62_STAIRCASE)
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        # The staircase as built: each glyph crosses the two rows it bridges.
        boxes = pager.k.page.evaluate(
            "(() => { const host = document.getElementById('host');"
            " const r = document.createRange(); const out = {};"
            " const all = [...host.querySelectorAll('span span'),"
            " ...host.shadowRoot.querySelectorAll('span')];"
            " for (const s of all) { r.selectNodeContents(s);"
            " const b = r.getBoundingClientRect(); out[s.textContent.trim()] ="
            " [b.top, b.bottom]; } return out; })()"
        )
        for glyph, a, b in (("1", "No", "Pending"), ("2", "Pending", "rows")):
            assert boxes[glyph][0] < boxes[a][1] - 1, boxes
            assert boxes[glyph][1] > boxes[b][0] + 1, boxes
            assert boxes[a][1] < boxes[b][0], boxes
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_one_text_row_beside_a_taller_glyph_still_reads_whole(env: Env) -> None:
    # The same "No " and "rows" on one row, a taller "1" beside them on it:
    # "No rows" reads together and the list is empty.
    site = _r62_placed_site(
        [("No ", 0, 10, 14, True), ("rows", 40, 10, 14, True), ("1", 230, 0, 30, False)]
    )
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


def _r62_grid_site(between: str) -> str:
    """R61's two 30px grid rows, light "No " and "rows" in row 2's outer
    columns, ``between`` in the shadow grid."""
    return _r54_light_site(
        '<span style="display:contents"><span style="grid-row:2;grid-column:1">No'
        ' </span><span style="grid-row:2;grid-column:3">rows</span></span>',
        '<div style="display:grid;grid-template-rows:30px 30px;'
        f'grid-template-columns:100px 100px 100px"><slot></slot>{between}</div>',
    )


_R62_PENDING_WIDE = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='200'"
    " height='60'%3E%3Ctext x='102' y='47' font-size='14'%3EPending%3C/text%3E"
    "%3C/svg%3E"
)

_R62_SEPARATORS = {
    # Finding 5: "Status Pending" wrapped in a 70px cell across both rows.
    "wrapped-text": '<span style="grid-row:1 / 3;grid-column:2;width:70px;'
    'font:16px/30px monospace">Status Pending</span>',
    # Finding 6: a 200x60 image across columns 1 and 2, its left edge 1px
    # before "No ", drawing "Pending" between "No " and "rows".
    "wide-image": '<img width="200" height="60" style="grid-row:1 / 3;'
    f'grid-column:1 / 3;transform:translateX(-1px)" src="{_R62_PENDING_WIDE}">',
}


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
@pytest.mark.parametrize("case", sorted(_R62_SEPARATORS))
def test_a_separator_across_rows_parts_the_marker_on_each(
    env: Env, case: str, marker: str
) -> None:
    # Codex R62: "Status Pending" wrapped onto both rows was placed by its
    # first line alone, "Status"; a 200x60 SVG whose left edge sits 1px
    # before "No " sorted before it, its reach across the gap to "rows"
    # never seen: "No rows" read together and the list ended empty with
    # []. Every line of text is placed, and a box parts two pieces where
    # it reaches into the gap between them.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r62_grid_site(_R62_SEPARATORS[case]), "#list .item", marker
    )
    try:
        if case == "wrapped-text":
            assert (
                pager.k.page.evaluate(
                    "(() => { const r = document.createRange(); r.selectNodeContents("
                    "document.getElementById('host').shadowRoot.querySelector("
                    "'span').firstChild); return r.getClientRects().length; })()"
                )
                == 2
            )
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "beside",
    [
        '<svg width="6" height="60" style="grid-row:1 / 3;grid-column:1;'
        'transform:translateX(-8px)"><rect width="6" height="60"/></svg>',
        '<svg width="20" height="60" style="grid-row:1 / 3;grid-column:3;'
        'justify-self:end"><rect width="20" height="60"/></svg>',
    ],
    ids=["left-margin", "right-margin"],
)
def test_a_box_across_rows_beside_the_marker_leaves_it_whole(
    env: Env, beside: str
) -> None:
    # A box across both rows in the margin left of "No " (x 0 to 6, "No "
    # from 8) or past "rows" reaches into no gap between them: "No rows"
    # reads together, the list empty.
    context, pager = _r51_list_pager(
        env, _r62_grid_site(beside), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


#: Counts, in the page, every element any sort takes and every element a
#: splice that inserts moves.
_R62_WORK = (
    "(() => { const w = window.__work = {sorted: 0, shifted: 0};"
    " const sort = Array.prototype.sort, splice = Array.prototype.splice;"
    " Array.prototype.sort = function (...a) { w.sorted += this.length;"
    " return sort.apply(this, a); };"
    " Array.prototype.splice = function (start, del, ...items) {"
    " if (items.length) w.shifted += Math.max(0, this.length - start);"
    " return splice.call(this, start, del, ...items); }; })()"
)


def _r62_lines_site(n: int, spanning: bool) -> str:
    """ "No rows" over ``n`` text lines, each shorter than the one above
    (each inserted before every line already made, shortest first), and
    with ``spanning`` ``n / 40`` 1px SVGs across all of them, right of
    the marker."""
    lines = "".join(
        f'<div style="font:{10 + (n - i) * 0.0005:.4f}px/16px monospace">line {i}</div>'
        for i in range(n)
    )
    svgs = (
        "".join(
            f'<svg width="1" height="{16 * n}" style="position:absolute;top:0;'
            f'left:{300 + 2 * k}px"><rect width="1" height="{16 * n}"/></svg>'
            for k in range(n // 40)
        )
        if spanning
        else ""
    )
    return _r54_light_site(
        '<span style="display:contents"><span>No </span><span>rows</span></span>',
        f'<div style="position:relative"><slot></slot>{lines}{svgs}</div>',
    )


@pytest.mark.parametrize("spanning", [False, True], ids=["lines", "spanning-boxes"])
def test_lines_of_mixed_heights_and_boxes_across_them_read_in_n_log_n(
    env: Env, spanning: bool
) -> None:
    # Codex R62: lines made shortest first were spliced into place, moving
    # 160k, 640k and 2.56M entries for 800, 1,600 and 3,200 lines of
    # mixed height; and n / 40 1px SVGs across n lines were set on every
    # line, 16.8k, 65.6k and 259.2k sort entries. Lines are made with no
    # splice, and a box across many lines is held once, as an interval.
    work: dict[int, dict[str, int]] = {}
    for n in (800, 1600, 3200):
        context, pager = _r51_list_pager(
            env, _r62_lines_site(n, spanning), "#list .item", "text=No rows"
        )
        try:
            pager.k.page.evaluate(_R62_WORK)
            assert pager.empty_without_items() is True
            work[n] = pager.k.page.evaluate("window.__work")
        finally:
            context.close()
    assert all(w["shifted"] == 0 for w in work.values()), work
    # Twice the lines in far under four (quadratic) times the sorting.
    assert work[3200]["sorted"] < 2.6 * work[1600]["sorted"], work
    assert work[1600]["sorted"] < 2.6 * work[800]["sorted"], work


@pytest.mark.parametrize(
    "rule",
    [
        'content: open-quote; quotes: "" "End"; order: 1',
        'content: close-quote; quotes: "Start" "End"; order: 1',
        'content: "url(test)"; color: transparent; order: 1',
        'content: "Pending"; color: transparent; box-shadow: 0 0 1px transparent;'
        " order: 1",
    ],
    ids=["empty-open-quote", "close-quote-at-depth-0", "quoted-url", "clear-shadow"],
)
def test_generated_text_whose_tokens_draw_no_ink_leaves_the_list_empty(
    env: Env, rule: str
) -> None:
    # Codex R62: an open-quote whose quotes open with "", a close-quote at
    # quote depth 0, a quoted "url(test)" in a clear color and clear text
    # with a clear box-shadow each draw nothing, yet parted "No rows" and
    # the empty list halted. Content is read token by token (strings never
    # taken for functions), each quote at its depth, and a shadow paints
    # only in a color that is not clear.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


@pytest.mark.parametrize(
    "rule",
    [
        'content: "Pending"; color: transparent; text-emphasis: filled dot red;'
        " order: 1",
        'content: "Pending"; color: transparent; box-shadow: 0 0 1px red; order: 1',
        'content: open-quote; quotes: "Start" "End"; order: 1',
    ],
    ids=["emphasis-marks", "painted-shadow", "open-quote"],
)
def test_generated_text_whose_tokens_draw_ink_parts_the_marker(
    env: Env, rule: str
) -> None:
    # Codex R62: clear "Pending" drawing red emphasis dots painted 49
    # pixels between "No " and "rows", yet the list was taken as empty.
    # Emphasis marks in a color that is not clear are ink.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(rule)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


# --- Codex R63: the control a hit is in by the role Chromium gives it, ---
# --- wrapped text parted between its lines, and clear decorations ----------

_R63_COVER = '<span role="img button" style="position:absolute;inset:0">+</span>'
_R63_BOX = 'style="position:relative;padding:0;border:0;width:140px;height:25px"'


def _r63_light_site(content: str, change: str) -> str:
    """``content`` in the light DOM, holding ``#open``; ``window.change``
    runs ``change``."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f"{content}<script>window.opens = 0; window.previews = 0;"
        "document.getElementById('open').onclick = () => window.opens++;"
        f"{_R60_COUNTERS} window.change = () => {{ {change} }};</script>"
        "</body></html>"
    )


#: Each case: whether it is in a closed shadow root (the host ``#open``),
#: its content, and the change made right before the last look.
_R63_RELABELLED = {
    # Finding 1.1: a <span role="img button"> (an img) in a button named
    # by a span whose ::after counter turns 1 to 2.
    "img-button-counter": (
        False,
        f'<section style="counter-reset: n 1"><button id="open"'
        f' aria-labelledby="label" {_R63_BOX}>{_R63_COVER}</button>'
        '<span id="label">Row</span></section>'
        "<style>#label::after { content: counter(n) }</style>",
        "document.querySelector('section').style.counterReset = 'n 2';",
    ),
    # Finding 1.2: the button's ::after open-quote, in a closed root,
    # raised a level by a no-open-quote before it.
    "img-button-quote": (
        True,
        '<section style="display:contents"><i style="position:absolute"></i>'
        f"<button {_R63_BOX}>{_R63_COVER}</button></section>"
        '<style>section { quotes: "Open" "End" "Shut" "End" }'
        " button::after { content: open-quote }"
        " i.on::before { content: no-open-quote }</style>",
        "root.querySelector('i').className = 'on';",
    ),
    # Finding 1.3: its <label for> and its description turn One to Two.
    "img-button-label-for": (
        False,
        f'<button id="open" {_R63_BOX}>{_R63_COVER}</button>'
        '<label for="open">One</label>',
        "document.querySelector('label').textContent = 'Two';",
    ),
    "img-button-description": (
        False,
        f'<button id="open" aria-describedby="d" {_R63_BOX}>{_R63_COVER}</button>'
        '<span hidden id="d">One</span>',
        "document.getElementById('d').textContent = 'Two';",
    ),
    # Finding 1.4: a <summary> and a treeitem, both interactive.
    "summary": (
        False,
        f'<details open><summary id="open" aria-label="One" {_R63_BOX}>'
        '<span style="position:absolute;inset:0">+</span></summary></details>',
        "document.getElementById('open').setAttribute('aria-label', 'Two');",
    ),
    "treeitem": (
        True,
        '<div role="tree" style="counter-reset: n 1"><div role="treeitem"'
        f' aria-labelledby="label" {_R63_BOX}>'
        '<span style="position:absolute;inset:0">+</span></div>'
        '<span id="label">Row</span></div>'
        "<style>#label::after { content: counter(n) }</style>",
        "root.firstChild.style.counterReset = 'n 2';",
    ),
}


@pytest.mark.parametrize("changed", [True, False], ids=["changed", "kept"])
@pytest.mark.parametrize("case", sorted(_R63_RELABELLED))
def test_the_control_a_hit_is_in_is_the_one_chromium_makes_interactive(
    env: Env, case: str, changed: bool
) -> None:
    # Codex R63: a <span role="img button"> was taken for a control by any
    # of its role tokens, though Chromium gives it its first valid one, an
    # img; and a <summary> or treeitem was never one. The hold aimed at the
    # <span> and missed its button's counter, quote, <label for> and
    # description, and the summary's and treeitem's names, each turned
    # between the hit check and the press. The control is found as the hold
    # finds it: by the first valid role token, every interactive role and
    # <summary>; kept, it opens once.
    closed, content, change = _R63_RELABELLED[case]
    site = (
        _closed_button_site(
            _R60_COUNTERS + f"window.change = () => {{ {change} }};", content
        )
        if closed
        else _r63_light_site(content, change)
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if changed:
            _r55_change_after_aim(kernel, "window.change()")
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.clicks]") == [1, 1]
    finally:
        context.close()


def _r63_wrapped_site(light: str, width: int, floated: bool) -> str:
    """``light`` slotted into a ``width``px monospace box, a float "Pending"
    set right on its first line with ``floated``."""
    float_ = '<span style="float:right">Pending</span>' if floated else ""
    return _r54_light_site(
        light,
        f'<div style="width:{width}px;font:16px/24px monospace">{float_}<slot></slot></div>',
    )


_R63_WRAPPED = {
    "contents": '<span style="display:contents">No rows</span>',
    "bare": "No rows",
}


@pytest.mark.parametrize("marker", ["text=No rows", "text:light=No rows"])
@pytest.mark.parametrize("light", sorted(_R63_WRAPPED))
def test_text_wrapped_about_a_float_is_parted_between_its_lines(
    env: Env, light: str, marker: str
) -> None:
    # Codex R63: "No " on the first line beside a float "Pending", "rows"
    # on the next, read "No Pending rows"; one text node was placed from
    # its first line box to its last, never checked between them, and the
    # list ended with []. Each line of wrapped text is placed and what
    # shows between two of them parts it there.
    from openadapt import demo_synthesis as ds
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r63_wrapped_site(_R63_WRAPPED[light], 120, True)
    context, pager = _r51_list_pager(env, site, "#list .item", marker)
    try:
        if marker.split("=")[0] not in ds._PW_REFUSED_ENGINES:
            assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize("light", sorted(_R63_WRAPPED))
def test_text_wrapped_with_nothing_between_its_lines_reads_whole(
    env: Env, light: str
) -> None:
    # "No " and "rows" wrapped in a 40px box, nothing between: one marker.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r63_wrapped_site(_R63_WRAPPED[light], 40, False)
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert (
            pager.k.page.evaluate(
                "document.getElementById('host').shadowRoot.firstChild"
                ".getBoundingClientRect().height"
            )
            == 48
        )
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


@pytest.mark.parametrize(
    ("rule", "parts"),
    [
        ("text-decoration: underline", False),
        ("outline: 1px solid transparent", False),
        ("text-decoration: underline red", True),
        ("outline: 1px solid red", True),
    ],
    ids=["clear-underline", "clear-outline", "red-underline", "red-outline"],
)
def test_a_decoration_or_outline_parts_the_marker_only_in_ink(
    env: Env, rule: str, parts: bool
) -> None:
    # Codex R63: clear "Pending" underlined in its clear currentColor, or
    # outlined in transparent, painted no pixel between "No " and "rows",
    # yet the list halted. A text decoration or outline paints only in a
    # color that is not clear.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(
        f'content: "Pending"; color: transparent; {rule}; order: 1'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is not parts
        collect = lambda: collect_list_and_detail(  # noqa: E731
            pager,
            identity={"last": "Rivera", "first": "Ana"},
            settle_polls=2,
            settle_s=0.01,
        )
        if parts:
            with pytest.raises(Escalation) as exc:
                collect()
            assert exc.value.code == "STALE_PAGE"
        else:
            assert collect() == []
    finally:
        context.close()


# --- Codex R64: wrapped text parted in its formatting context, summaries ---
# --- only in details, rows by the first valid role, outlines auto ----------


def _r64_site(body: str, script: str = "") -> str:
    """``body`` between an empty ``#list`` and a disabled Next."""
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f'<div id="list"></div>{body}<button id="next" disabled>Next</button>'
        f"<script>{script}</script></body></html>"
    )


_R64_BOX = 'style="width:120px;font:16px/24px monospace"'
_R64_FLOAT = '<span style="float:right">Pending</span>'

#: "No rows" wrapped in a block that is no formatting context of its own,
#: something outside that block shown between "No " and "rows".
_R64_WRAPPED_APART = {
    "outer-float": f"<div {_R64_BOX}>{_R64_FLOAT}<div>No rows</div></div>",
    "sibling-float": f"<div {_R64_BOX}><div>{_R64_FLOAT}</div><div>No rows</div></div>",
    "nested-section": (
        f"<div {_R64_BOX}>{_R64_FLOAT}<section><div>No rows</div></section></div>"
    ),
    "paragraph": f'<div {_R64_BOX}>{_R64_FLOAT}<p style="margin:0">No rows</p></div>',
    "positioned": (
        '<div style="position:relative;width:120px;font:16px/24px monospace">'
        '<span style="position:absolute;top:0;right:0">Pending</span>'
        '<div style="width:40px">No rows</div></div>'
    ),
    # A flow-root lays out its own lines; "Pending" set over it from
    # outside paints between them all the same.
    "overlay-past-a-context": (
        '<div style="position:relative;width:120px;font:16px/24px monospace">'
        '<span style="position:absolute;top:0;left:30px">Pending</span>'
        '<div style="width:40px;display:flow-root">No rows</div></div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R64_WRAPPED_APART))
def test_text_wrapped_in_a_block_is_parted_by_what_its_context_shows(
    env: Env, case: str
) -> None:
    # Codex R64: "No rows" wrapped in a plain <div> (or <p>, or a <div>
    # in a <section>) beside a float "Pending" of the box around it, or
    # one in the block before it, or an absolute "Pending" over it, read
    # "No Pending rows" as "No rows": only the nearest block was looked
    # in, and the list ended with []. What shows between two lines is
    # looked for in the formatting context the lines are laid out in, and
    # any box from outside it painting over it.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r64_site(_R64_WRAPPED_APART[case])
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "body",
    [
        '<div style="width:40px;font:16px/24px monospace"><section><div>No rows'
        "</div></section></div>",
        '<div style="width:40px;font:16px/24px monospace"><p style="margin:0">'
        "No rows</p></div>",
        '<div style="display:flex;font:16px/24px monospace"><div style="width:40px">'
        "No rows</div><div>Pending</div></div>",
    ],
    ids=["nested", "paragraph", "flex-column-beside"],
)
def test_text_wrapped_in_nested_blocks_with_nothing_between_reads_whole(
    env: Env, body: str
) -> None:
    # Nothing shows between "No " and "rows" in their formatting context
    # (a column beside it is a context of its own): one marker.
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r64_site(body), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


_R64_SUMMARY_COVER = '<summary style="position:absolute;inset:0">+</summary>'

#: Each case: whether it is in a closed shadow root, its content (``#open``
#: in the light DOM, the root's first child in a closed one) and the
#: change made right before the last look.
_R64_SUMMARIES = {
    "div-button": (
        False,
        f'<div role="button" id="open" aria-label="One" {_R63_BOX}>'
        f"{_R64_SUMMARY_COVER}</div>",
        "document.getElementById('open').setAttribute('aria-label', 'Two');",
    ),
    "button": (
        False,
        f'<button id="open" aria-label="One" {_R63_BOX}>{_R64_SUMMARY_COVER}</button>',
        "document.getElementById('open').setAttribute('aria-label', 'Two');",
    ),
    "in-details": (
        False,
        "<details open><summary>First</summary>"
        f'<div role="button" id="open" aria-label="One" {_R63_BOX}>'
        f"{_R64_SUMMARY_COVER}</div></details>",
        "document.getElementById('open').setAttribute('aria-label', 'Two');",
    ),
    "closed-div-button": (
        True,
        f'<div role="button" aria-label="One" {_R63_BOX}>{_R64_SUMMARY_COVER}</div>',
        "root.firstChild.setAttribute('aria-label', 'Two');",
    ),
}


@pytest.mark.parametrize("changed", [True, False], ids=["changed", "kept"])
@pytest.mark.parametrize("case", sorted(_R64_SUMMARIES))
def test_a_summary_outside_details_is_no_control_of_its_own(
    env: Env, case: str, changed: bool
) -> None:
    # Codex R64: a <summary> not the first one in a <details> is no
    # disclosure, only a box: a "+" <summary> over a button named "One"
    # was held as the control, and the button's name turned "Two" between
    # the hit check and the press went unseen. Only a details' first
    # summary is a control; the hold takes the button around any other.
    closed, content, change = _R64_SUMMARIES[case]
    site = (
        _closed_button_site(
            _R60_COUNTERS + f"window.change = () => {{ {change} }};", content
        )
        if closed
        else _r63_light_site(content, change)
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        if changed:
            _r55_change_after_aim(kernel, "window.change()")
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.clicks]") == [1, 1]
    finally:
        context.close()


def _r64_row_site(cell: str, table: str = "") -> str:
    return _r64_site(
        f'<table id="results"{table}><tbody><tr onclick="window.opens++">'
        f'<td style="padding:0">{cell}</td></tr></tbody></table>',
        "window.opens = 0; window.inner = 0;",
    )


@pytest.mark.parametrize("role", ["img button", "none button", "img\vbutton button"])
def test_a_row_is_clicked_on_a_span_whose_first_valid_role_is_none_of_a_control(
    env: Env, role: str
) -> None:
    # Codex R64: a <span role="img button"> filling a row's cell was taken
    # for a control by any role token, and the row "covered"; its role is
    # its first valid token, an img.
    site = _r64_row_site(
        f'<span role="{role}" style="display:block;width:200px;height:30px">'
        "Rivera, Ana</span>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


@pytest.mark.parametrize(
    "role",
    [
        "combobox",
        "listbox",
        "slider",
        "spinbutton",
        "textbox",
        "searchbox",
        "treeitem",
        "gridcell",
        "scrollbar",
    ],
)
def test_a_row_is_clicked_beside_a_control_of_any_interactive_role(
    env: Env, role: str
) -> None:
    # Codex R64: a role="combobox" span in a row was no control to the row
    # click (only ten roles were), and the press landed on it: the row
    # never opened. Every interactive role is a control of its own.
    site = _r64_row_site(
        f'<span role="{role}" style="display:inline-block;width:120px;height:30px"'
        ' onclick="window.inner++;event.stopPropagation()">Edit</span>'
        "<span>Rivera, Ana</span>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("[window.opens, window.inner]") == [1, 0]
    finally:
        context.close()


def test_a_grid_row_of_gridcells_is_clicked(env: Env) -> None:
    # A row whose own cells are gridcells is still pressed on a cell.
    site = _r64_site(
        '<table id="results" role="grid"><tbody><tr role="row"'
        ' onclick="window.opens++"><td role="gridcell">Rivera, Ana</td>'
        '<td role="gridcell">1970-01-01</td></tr></tbody></table>',
        "window.opens = 0;",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("window.opens") == 1
    finally:
        context.close()


def _r64_long_wrap_site(lines: int) -> str:
    """One text node wrapped onto ``lines`` lines beside a display:
    contents element's ::before."""
    return _r64_site(
        '<div style="width:120px;font:16px/24px monospace">'
        '<b class="g" style="display:contents"></b>'
        + "abcdefghij " * lines
        + "</div><style>.g::before { content: 'x' }</style>"
    )


def test_text_wrapped_onto_many_lines_beside_generated_text_is_read_in_linear_time(
    env: Env,
) -> None:
    # Codex R64: every character of a text node wrapped onto n lines, each
    # set apart (a display: contents ::before beside it), was checked
    # against every line: 1600 lines took 1.6s. Each character finds its
    # line by a binary search.
    took = {}
    for lines in (200, 400, 800, 1600):
        context, pager = _r51_list_pager(
            env, _r64_long_wrap_site(lines), "#list .item", "text=No rows"
        )
        try:
            pager.empty_without_items()
            runs = []
            for _ in range(2):
                started = time.monotonic()
                assert pager.empty_without_items() is False
                runs.append(time.monotonic() - started)
            took[lines] = min(runs)
        finally:
            context.close()
    print("R64 shownText scaling (s):", took)
    # Four times the lines: ~4x linear, 16x quadratic (18x before on
    # Chromium 149, 10x on 125, which takes longer a character).
    assert took[1600] < 2.5, took
    assert took[1600] < 9 * max(took[400], 0.01), took


@pytest.mark.parametrize(
    ("rule", "parts"),
    [
        ("outline: 0px auto red", True),
        ("outline: 1px auto red", True),
        ("outline: 1px auto transparent", False),
        ("outline: 1px auto", False),
    ],
    ids=["zero-auto-red", "auto-red", "auto-transparent", "auto-current-clear"],
)
def test_an_auto_outline_parts_the_marker_only_in_ink(
    env: Env, rule: str, parts: bool
) -> None:
    # Codex R64: an outline-style auto paints a focus ring at any width
    # (0px auto red drew 348 red pixels) and none in a clear color (1px
    # auto transparent, or auto in a clear currentColor, drew none); the
    # read took width alone for the one and auto alone for the other.
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r59_separator_site(
        f'content: "Pending"; color: transparent; {rule}; order: 1'
    )
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is not parts
        collect = lambda: collect_list_and_detail(  # noqa: E731
            pager,
            identity={"last": "Rivera", "first": "Ana"},
            settle_polls=2,
            settle_s=0.01,
        )
        if parts:
            with pytest.raises(Escalation) as exc:
                collect()
            assert exc.value.code == "STALE_PAGE"
        else:
            assert collect() == []
    finally:
        context.close()


@pytest.mark.parametrize("changed", [True, False], ids=["changed", "kept"])
@pytest.mark.parametrize("closed", [False, True], ids=["light", "closed"])
def test_a_role_split_at_a_vertical_tab_is_read_as_the_browser_reads_it(
    env: Env, closed: bool, changed: bool
) -> None:
    # Codex R64: role="img\vbutton button" is an img to Chromium, which
    # splits roles at a vertical tab too; read split at the other ASCII
    # whitespace alone it was a button, held as the control, and the
    # button's name turned "Two" went unseen.
    set_role = (
        "(root || document).querySelector('span')"
        ".setAttribute('role', 'img\\u000bbutton button');"
    )
    button = (
        f'<button id="open" aria-label="One" {_R63_BOX}>'
        '<span style="position:absolute;inset:0">+</span></button>'
    )
    if closed:
        site = _closed_button_site(
            _R60_COUNTERS
            + set_role
            + "window.change = () => root.firstChild.setAttribute('aria-label', 'Two');",
            button.replace(' id="open"', ""),
        )
    else:
        site = _r63_light_site(
            button + f"<script>const root = null; {set_role}</script>",
            "document.getElementById('open').setAttribute('aria-label', 'Two');",
        )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        page = kernel.page
        assert page.evaluate(
            "(() => { const h = document.getElementById('open');"
            " return h.querySelector('span') ? h.querySelector('span')"
            ".getAttribute('role') : 'closed'; })()"
        ) in ("img\x0bbutton button", "closed")
        if changed:
            _r55_change_after_aim(kernel, "window.change()")
            with pytest.raises(Escalation) as exc:
                kernel.click("open")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("[window.downs, window.clicks, window.opens]") == [
                0,
                0,
                0,
            ]
        else:
            kernel.click("open")
            assert page.evaluate("[window.downs, window.clicks]") == [1, 1]
    finally:
        context.close()


# --- Codex R65: right-to-left wrapped text, overlays past a context's box, --
# --- gridcells under wrappers, and wrapped text read in linear time --------

_R65_MONO = "font:16px/24px monospace"

#: "No rows" wrapped where something shown parts it: right to left about a
#: float, or past the box of the context its lines are laid out in.
_R65_WRAPPED_APART = {
    "rtl-float": (
        f'<div dir="rtl" style="width:120px;{_R65_MONO}">'
        '<span style="float:left">Pending</span>No rows</div>'
    ),
    "rtl-float-block": (
        f'<div dir="rtl" style="width:120px;{_R65_MONO}">'
        '<span style="float:left">Pending</span><div>No rows</div></div>'
    ),
    # "No rows" overflows its 20px flow-root to the right, under "Pending".
    "overflow-right": (
        f'<div style="position:relative;width:160px;{_R65_MONO}">'
        '<span style="position:absolute;top:0;left:32px">Pending</span>'
        '<div style="width:20px;display:flow-root">No rows</div></div>'
    ),
    # ... or below its 18px-tall flex item.
    "overflow-bottom": (
        f'<div style="position:relative;display:flex;{_R65_MONO}">'
        '<span style="position:absolute;top:24px;left:0">Pending</span>'
        '<div style="width:40px;height:18px">No rows</div></div>'
    ),
    # ... or moved 60px down out of it.
    "offset-child": (
        f'<div style="position:relative;width:160px;{_R65_MONO}">'
        '<span style="position:absolute;top:60px;left:30px">Pending</span>'
        '<div style="width:40px;display:flow-root">'
        '<div style="position:relative;top:60px">No rows</div></div></div>'
    ),
    # A display: contents element's absolute ::before, which has no box
    # of its own to place.
    "contents-before": (
        '<style>.ov { display: contents } .ov::before { content: "Pending";'
        " position: absolute; top: 0; left: 30px }</style>"
        f'<div style="position:relative;width:160px;{_R65_MONO}"><span class="ov">'
        '</span><div style="width:40px;display:flow-root">No rows</div></div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R65_WRAPPED_APART))
def test_text_wrapped_right_to_left_or_past_its_context_is_parted(
    env: Env, case: str
) -> None:
    # Codex R65: "No rows" wrapped right to left about a float read in the
    # page root's left-to-right order, "Pending" before "No "; an overlay
    # was looked for only over the box of the context the lines are laid
    # out in (text overflowing it, or moved out of it, went unseen), and an
    # overlay with no box of its own (a display: contents ::before) not at
    # all. Each read "No rows", and the list ended with [].
    from openadapt.demo_synthesis import collect_list_and_detail

    site = _r64_site(_R65_WRAPPED_APART[case])
    context, pager = _r51_list_pager(env, site, "#list .item", "text=No rows")
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "body",
    [
        f'<div dir="rtl" style="width:40px;{_R65_MONO}">No rows</div>',
        f'<div dir="rtl" style="width:40px;{_R65_MONO}"><div>No rows</div></div>',
        f'<div style="position:relative;width:160px;{_R65_MONO}">'
        '<span style="position:absolute;top:0;left:80px">Pending</span>'
        '<div style="width:20px;display:flow-root">No rows</div></div>',
        # A display: contents ::before in flow paints in the box around it,
        # clear of "No rows".
        '<style>.ov { display: contents } .ov::before { content: "Pending" }'
        f'</style><div style="{_R65_MONO}"><span class="ov"></span></div>'
        f'<div style="width:40px;display:flow-root;{_R65_MONO}">No rows</div>',
    ],
    ids=["rtl", "rtl-block", "overlay-clear-of-overflow", "contents-before-in-flow"],
)
def test_text_wrapped_right_to_left_or_past_its_context_reads_whole(
    env: Env, body: str
) -> None:
    # Nothing shows between "No " and "rows": one marker.
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r64_site(body), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


_R65_PREVIEW = (
    '<button style="width:140px;height:30px"'
    ' onclick="window.previews++;event.stopPropagation()">Preview</button>'
)
_R65_CELL = '<div role="gridcell" style="width:80px;height:30px">Note 1</div>'

#: A grid row whose gridcell sits under wrappers (or in the row's shadow
#: root), a Preview button beside it.
_R65_GRID_ROWS = {
    "contents": (
        f'<div style="display:contents">{_R65_PREVIEW}</div>'
        f'<div style="display:contents">{_R65_CELL}</div>'
    ),
    "presentation": (
        f'<div role="presentation" style="display:contents">{_R65_PREVIEW}</div>'
        f'<div role="presentation">{_R65_CELL}</div>'
    ),
    "shadow-root": "",
}


@pytest.mark.parametrize("case", sorted(_R65_GRID_ROWS))
def test_a_grid_row_is_opened_on_a_gridcell_under_wrappers(env: Env, case: str) -> None:
    # Codex R65: a gridcell was the row's own only as the row's child; one
    # under a display: contents or presentation wrapper, or in the row's
    # shadow root, was a control of its own, and the item was opened on
    # Preview instead.
    from openadapt.demo_synthesis import _PlaywrightListDetailPager

    shadow = (
        "const r = document.querySelector('.row').attachShadow({mode: 'open'});"
        f"r.innerHTML = {json.dumps(_R65_PREVIEW + _R65_CELL)};"
        if case == "shadow-root"
        else ""
    )
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div role="grid"><div class="row" role="row" style="display:inline-flex"'
        f' onclick="window.opens++">{_R65_GRID_ROWS[case]}</div></div>'
        f"<script>window.opens = 0; window.previews = 0; {shadow}</script>"
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "item"), {"item": ".row"})
        _PlaywrightListDetailPager(kernel, item_anchor="item").open_item(0)
        assert kernel.page.evaluate("[window.opens, window.previews]") == [1, 0]
    finally:
        context.close()


def test_a_nested_grids_gridcell_in_a_row_is_a_control_of_its_own(
    env: Env,
) -> None:
    # A gridcell of a row nested in the row's cell is that row's, a
    # control to the outer one: the outer row is pressed beside it.
    site = _r64_site(
        '<table id="results" role="grid"><tbody><tr role="row"'
        ' onclick="window.opens++"><td style="padding:0"><div role="grid">'
        '<div role="row"><div role="gridcell" style="width:200px;height:30px"'
        ' onclick="window.inner++;event.stopPropagation()">Edit</div></div></div>'
        "</td><td>Rivera, Ana</td></tr></tbody></table>",
        "window.opens = 0; window.inner = 0;",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("[window.opens, window.inner]") == [1, 0]
    finally:
        context.close()


def _r65_long_marker_site(marker: str) -> str:
    """400 lines of one text node, every one set apart (a display:
    contents ::before beside it), ``marker`` among them. 12 characters
    fit a line: "abcdefghi No rows" breaks after "No"."""
    return _r64_site(
        '<div style="width:120px;font:16px/24px monospace">'
        '<b class="g" style="display:contents"></b>'
        + "abcdefghij " * 200
        + marker
        + " abcdefghij" * 200
        + "</div><style>.g::before { content: 'x' }</style>"
    )


@pytest.mark.parametrize(
    "empty", ["text=No rows", "text=/No rows/", 'text="No rows"', "text=/^No rows/"]
)
@pytest.mark.parametrize(
    ("marker", "whole"),
    [("No rows", True), ("abcdefghi No rows", False)],
    ids=["on-one-line", "across-a-line"],
)
def test_long_text_wrapped_apart_line_by_line_is_read_by_its_lines(
    env: Env, empty: str, marker: str, whole: bool
) -> None:
    # Every line of a 400-line text node is set apart; its text is read
    # whole and cut only where a cut may turn a query (R65): "No rows" on a
    # line of its own is a marker, by any query that takes a line ("No
    # rows" its own run there, and all of a line); "No " and "rows" on two
    # lines are none.
    context, pager = _r51_list_pager(
        env, _r65_long_marker_site(marker), "#list .item", empty
    )
    try:
        assert pager.empty_without_items() is whole
    finally:
        context.close()


def test_a_table_row_is_clicked_on_a_gridcell_in_its_cell(env: Env) -> None:
    # Codex R65: <td><div role="gridcell"> was a control of its own (not
    # the row's child), and with Preview filling the other cell no point of
    # the row was left: STALE_PAGE. The gridcell is the row's.
    site = _r64_site(
        '<table id="results" role="grid"><tbody><tr role="row"'
        ' onclick="window.opens++"><td style="padding:0"><button'
        ' style="width:80px;height:30px"'
        ' onclick="window.previews++;event.stopPropagation()">Preview</button></td>'
        '<td style="padding:0"><div role="gridcell" style="width:120px;height:30px">'
        "Note 1</div></td></tr></tbody></table>",
        "window.opens = 0; window.previews = 0;",
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "results"), {})
        kernel.click_row("results", 0)
        assert kernel.page.evaluate("[window.previews, window.opens]") == [0, 1]
    finally:
        context.close()


# --- Codex R66: generated overlays on boxed elements, text at a span's ---
# --- first character, and an empty run query over lazy wrapped text -------

_R66_FLOW = '<div style="width:40px;display:flow-root">No rows</div>'
_R66_BOX = f'<div style="position:relative;width:160px;{_R65_MONO}">'

#: "No rows" wrapped, an absolute ::before from a box with display: contents
#: unset painting over it: an empty <span>, an ancestor, a header beside it.
_R66_OVERLAID = {
    "empty-span": (
        '<style>.ov::before { content: "Pending"; position: absolute; top: 0;'
        f' left: 30px }}</style>{_R66_BOX}<span class="ov"></span>{_R66_FLOW}</div>'
    ),
    "empty-span-plain-block": (
        '<style>.ov::before { content: "Pending"; position: absolute; top: 0;'
        f' left: 30px }}</style>{_R66_BOX}<span class="ov"></span>'
        '<div style="width:40px">No rows</div></div>'
    ),
    "ancestor": (
        '<style>.host::before { content: "Pending"; position: absolute; top: 0;'
        f' left: 30px }}</style><div class="host" style="position:relative;'
        f'width:160px;{_R65_MONO}">{_R66_FLOW}</div>'
    ),
    "header-beside": (
        '<style>.hdr::before { content: "Pending"; position: absolute;'
        f' top: 24px; left: 30px }}</style>{_R66_BOX}<div class="hdr">Title</div>'
        f"{_R66_FLOW}</div>"
    ),
    "transformed": (
        '<style>.hdr::before { content: "Pending"; display: inline-block;'
        " transform: translate(30px, 24px) }</style>"
        f'{_R66_BOX}<div class="hdr" style="height:24px"></div>{_R66_FLOW}</div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R66_OVERLAID))
def test_text_wrapped_under_a_boxed_elements_generated_overlay_is_parted(
    env: Env, case: str
) -> None:
    # Codex R66: only a display: contents element's positioned ::before was
    # taken to paint anywhere; one on an empty <span>, on an ancestor, or on
    # a header beside "No rows" was its element's box (none for the empty
    # span), and "No rows" read whole: the list ended with [].
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r64_site(_R66_OVERLAID[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


def test_text_wrapped_beside_an_in_flow_generated_marker_reads_whole(
    env: Env,
) -> None:
    # A header's ::before in flow paints in the header's own box, clear of
    # "No rows": one marker.
    from openadapt.demo_synthesis import collect_list_and_detail

    body = (
        '<style>.hdr::before { content: "*" }</style>'
        f'{_R66_BOX}<div class="hdr">Title</div>{_R66_FLOW}</div>'
    )
    context, pager = _r51_list_pager(
        env, _r64_site(body), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
        assert (
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
            == []
        )
    finally:
        context.close()


#: Hebrew and Arabic first words as entities (the test site names no charset).
_R66_HE = "&#x5e9;&#x5dc;&#x5d5;&#x5dd;"
_R66_AR = "&#x644;&#x627; &#x635;&#x641;&#x648;&#x641;"


@pytest.mark.parametrize(
    ("body", "empty"),
    [
        (
            '<div dir="rtl" style="position:relative;width:160px;'
            f'{_R65_MONO}"><span style="position:absolute;top:0;left:95px">X</span>'
            f"{_R66_HE} No rows abcdefghij abcdefghij abcdefghij</div>",
            "text=\u05e9\u05dc\u05d5\u05dd",
        ),
        (
            f'<div dir="rtl" style="width:160px;{_R65_MONO}">'
            '<b class="g" style="display:contents"></b>'
            f"{_R66_AR} No rows abcdefghij abcdefghij abcdefghij</div>"
            "<style>.g::before { content: 'x' }</style>",
            "text=\u0644\u0627 \u0635\u0641\u0648\u0641",
        ),
        (
            '<div id="outer"><div id="wrap" style="width:120px;'
            f'{_R65_MONO}"><span style="float:right">Pending</span>'
            "<span>No rows wrapped</span></div></div>",
            '#outer >> text=""',
        ),
    ],
    ids=["rtl-first-word", "arabic-first-words", "empty-runs"],
)
def test_lazy_wrapped_text_reads_as_read_cut(env: Env, body: str, empty: str) -> None:
    # Codex R66: text held at the very first character of a wrapped span
    # was read cut where nothing parts it (a cut at its start taken as
    # inside it), and an empty run query (text="") over lazy wrapped text
    # was refused before it was read cut. Read whole or cut, it holds.
    context, pager = _r51_list_pager(env, _r64_site(body), "#list .item", empty)
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


# --- Codex R67: clicks on a non-control's generated text in Chromium 159, ---
# --- and generated overlays a hidden host, the root, a float, an offset ---
# --- path, a box-less clip or a margin set over wrapped text ---------------


def _r67_generated_row_site(which: str, closed: bool) -> str:
    """A 200x40 ``div`` drawn by its ``::{which}`` text alone ("Row One"),
    counting its clicks; in a closed shadow root of ``#open`` when
    ``closed``, else ``#open`` itself."""
    style = (
        f"<style>.item {{ width: 200px; height: 40px }} .item::{which} {{"
        ' content: "Row One"; display: block; width: 200px; height: 40px }</style>'
    )
    item = '<div class="item" onclick="window.opens++"></div>'
    if not closed:
        body = style + item.replace('class="item"', 'id="open" class="item"')
        script = ""
    else:
        body = '<div id="open" style="display:inline-block"></div>'
        script = (
            "const root = document.getElementById('open')"
            ".attachShadow({mode: 'closed'});"
            f"root.innerHTML = {json.dumps(style + item)};"
        )
    return (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f"{body}<script>window.opens = 0;{script}</script></body></html>"
    )


@pytest.mark.parametrize("which", ["before", "after"])
@pytest.mark.parametrize("closed", [False, True], ids=["light", "closed"])
def test_a_row_drawn_by_its_generated_text_alone_is_clicked(
    env: Env, which: str, closed: bool
) -> None:
    # Codex R67: a click on a <div> (no control) hit its ::before, and the
    # hit's text was read off the pseudo-element itself: Chromium 159
    # resolves it to a CSSPseudoElement, getComputedStyle threw, and the
    # click halted STALE_PAGE. Its element's text is read.
    _press_or_stale(env, _r67_generated_row_site(which, closed), True)


_R67_FLOW_SHOWN = (
    '<div style="width:40px;display:flow-root;visibility:visible">No rows</div>'
)

#: "No rows" wrapped, a ::before painting over it that the reads before took
#: for nothing or for its element's box.
_R67_OVERLAID = {
    "hidden-sibling": (
        '<style>.ov { visibility: hidden } .ov::before { content: "Pending";'
        " visibility: visible; position: absolute; top: 0; left: 30px }</style>"
        f'{_R66_BOX}<span class="ov"></span>{_R66_FLOW}</div>'
    ),
    "hidden-ancestor": (
        '<style>.host { visibility: hidden } .host::before { content: "Pending";'
        " visibility: visible; position: absolute; top: 0; left: 30px }</style>"
        f'<div class="host" style="position:relative;width:160px;{_R65_MONO}">'
        f"{_R67_FLOW_SHOWN}</div>"
    ),
    "root": (
        '<style>html::before { content: "Pending"; position: absolute;'
        " top: 36px; left: 0 } body { margin: 0 }"
        f" h1 {{ margin: 0; {_R65_MONO} }}</style>"
        f'<div style="width:40px;{_R65_MONO}">No rows</div>'
    ),
    "float": (
        '<style>.hdr::before { content: "Pending"; float: left; margin-top: 30px'
        f' }}</style>{_R66_BOX}<div class="hdr" style="height:24px;'
        f'display:flow-root"></div>{_R66_FLOW}</div>'
    ),
    "offset-path": (
        '<style>.hdr::before { content: "Pending"; display: block;'
        ' offset-path: path("M 30 36 L 31 36") }</style>'
        f'{_R66_BOX}<div class="hdr" style="height:24px"></div>{_R66_FLOW}</div>'
    ),
    "contents-clipped": (
        "<style>.g { display: contents; clip-path: inset(50%) } .g::before {"
        ' content: "Pending"; position: absolute; top: 0; left: 30px }</style>'
        f'{_R66_BOX}<b class="g"></b>{_R66_FLOW}</div>'
    ),
    "contents-masked": (
        "<style>.g { display: contents; mask: linear-gradient(transparent,"
        ' transparent) } .g::before { content: "Pending"; position: absolute;'
        f" top: 0; left: 30px }}</style>{_R66_BOX}<b class='g'></b>{_R66_FLOW}</div>"
    ),
    "margin": (
        "<style>.hdr { height: 18px; padding-top: 1px } .hdr::before { content:"
        ' "Pending"; display: block; margin-top: 20px; margin-left: 30px }</style>'
        f'{_R66_BOX}<div class="hdr"></div>{_R66_FLOW}</div>'
    ),
    "negative-margin": (
        "<style>.hdr { height: 24px; padding-top: 1px } .hdr::before { content:"
        ' "Pending"; display: block; margin-top: -40px; margin-left: 30px }</style>'
        f'{_R66_BOX}{_R66_FLOW}<div class="hdr"></div></div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R67_OVERLAID))
def test_text_wrapped_under_a_generated_overlay_of_any_kind_is_parted(
    env: Env, case: str
) -> None:
    # Codex R67: "Pending" painted over wrapped "No rows" from a ::before
    # set visible on a hidden element, on the page's root, floated, on an
    # offset path, on a display: contents element under a clip-path or
    # mask (which cut no box), or pushed out of its box by a margin: each
    # was read as nothing there or as its element's box, and the list
    # ended with []. Each parts "No rows".
    from openadapt.demo_synthesis import collect_list_and_detail

    context, pager = _r51_list_pager(
        env, _r64_site(_R67_OVERLAID[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is False
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(
                pager,
                identity={"last": "Rivera", "first": "Ana"},
                settle_polls=2,
                settle_s=0.01,
            )
        assert exc.value.code == "STALE_PAGE"
    finally:
        context.close()


@pytest.mark.parametrize(
    "body",
    [
        '<style>.hdr { visibility: hidden } .hdr::before { content: "*";'
        f' visibility: visible }}</style>{_R66_BOX}<div class="hdr">Title</div>'
        f"{_R66_FLOW}</div>",
        '<style>body::before { content: "*" }</style>'
        '<div style="height:3000px"></div>'
        f'<div style="width:40px;display:flow-root;{_R65_MONO}">No rows</div>',
    ],
    ids=["hidden-header", "tall-page"],
)
def test_text_wrapped_beside_generated_text_in_its_own_box_reads_whole(
    env: Env, body: str
) -> None:
    # A ::before in flow inside its element's box (a hidden header's,
    # shown), or the body's on a page taller than the viewport, paints
    # clear of "No rows": one marker.
    context, pager = _r51_list_pager(
        env, _r64_site(body), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


#: The header and Next set clear of "No rows": only the ::before is near it.
_R68_AWAY = (
    "h1, #next { position: absolute; top: 300px; margin: 0 } #next { left: 300px }"
)

#: Wrapped "No rows" under generated text drawn past the room its box takes
#: in flow (a ::before held to height 0), or set over an absolute "No rows"
#: by a box around it whose ::before lays out in flow (Gemini R68).
_R68_OVERLAID = {
    "zero-height-host": (
        '<style>.host::before { content: "Pending"; display: block; height: 0;'
        f' margin-left: 30px }}</style><div class="host" style="width:160px;'
        f'{_R65_MONO}">{_R66_FLOW}</div>'
    ),
    "zero-height-body": (
        "<style>body { margin: 0; font: 16px/24px monospace } body::before {"
        ' content: "Pending"; display: block; height: 0; margin-left: 30px }'
        " h1 { position: absolute; top: 300px; margin: 0 }</style>"
        '<div style="width:40px">No rows</div>'
    ),
    "zero-height-root": (
        '<style>html::before { content: "Pending"; display: block; height: 0;'
        " margin-left: 30px } body { margin: 0; font: 16px/24px monospace }"
        " h1 { position: absolute; top: 300px; margin: 0 }</style>"
        '<div style="width:40px">No rows</div>'
    ),
    "body-over-absolute": (
        "<style>body { margin: 0; font: 16px/24px monospace } body::before {"
        ' content: "Pending"; display: block; margin-top: 30px; margin-left:'
        f" 30px }} {_R68_AWAY}</style>"
        '<div style="position:absolute;top:30px;left:0;width:40px">No rows</div>'
    ),
    "short-body-over-absolute": (
        "<style>body { margin: 0; height: 18px; padding-top: 1px;"
        ' font: 16px/24px monospace } body::before { content: "Pending";'
        " display: block; margin-top: 20px; margin-left: 30px }"
        f" {_R68_AWAY}</style>"
        '<div style="position:absolute;top:21px;left:0;width:40px">No rows</div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R68_OVERLAID))
def test_text_wrapped_under_generated_text_drawn_past_its_box_is_parted(
    env: Env, case: str
) -> None:
    # Gemini R68: a ::before held to height 0 (on a box around "No rows",
    # the body or the root) lays out nothing and paints "Pending" on the
    # first line of what follows; the body's ::before in flow paints on an
    # absolute "No rows", which flows nowhere below it. Each was read as
    # laid out apart from "No rows" and the list ended with []. Each parts
    # it.
    context, pager = _r51_list_pager(
        env, _r64_site(_R68_OVERLAID[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is False
    finally:
        context.close()


#: The body's ::before, "Pending" in flow above where "No rows" lays out.
_R69_BODY = (
    "body { margin: 0; font: 16px/24px monospace } body::before {"
    ' content: "Pending"; display: block; margin-left: 30px }'
)
#: A flow-root around "No rows" whose ::before is "Pending" in flow.
_R69_HOST = (
    '<style>.host::before { content: "Pending"; display: block;'
    " margin-left: 30px }</style>"
    f'<div class="host" style="display:flow-root;width:160px;{_R65_MONO}">'
)

#: Wrapped "No rows" moved onto generated text a box around it lays out in
#: flow (by a box between it and its formatting context, or by a negative
#: margin), or under generated text laid out past the box it is sized to
#: (Gemini R69).
_R69_OVERLAID = {
    "body-over-relative": (
        f"<style>{_R69_BODY} {_R68_AWAY}</style>"
        '<div style="position:relative;top:-24px;width:40px">No rows</div>'
    ),
    "body-over-transform": (
        f"<style>{_R69_BODY} {_R68_AWAY}</style>"
        '<div style="transform:translateY(-24px);width:40px">No rows</div>'
    ),
    "body-over-negative-margin": (
        f"<style>{_R69_BODY} {_R68_AWAY}</style>"
        '<div style="display:flow-root;margin-top:-24px;width:40px">No rows</div>'
    ),
    "host-over-relative": (
        f"{_R69_HOST}"
        '<div style="position:relative;top:-24px;width:40px">No rows</div></div>'
    ),
    "two-lines-held-to-one": (
        '<style>.host::before { content: "Top\\A Pending"; white-space: pre;'
        " display: block; height: 24px; margin-left: 30px }</style>"
        f'<div class="host" style="width:160px;{_R65_MONO}">{_R66_FLOW}</div>'
    ),
    "held-under-its-font": (
        '<style>.host::before { content: "Pending"; display: block;'
        " height: 12px; margin-left: 30px }</style>"
        f'<div class="host" style="width:160px;{_R65_MONO}">{_R66_FLOW}</div>'
    ),
    "narrow-flex-body": (
        "<style>body { margin: 0; display: flex; font: 16px/24px monospace }"
        ' body::before { content: "Pending"; display: block; width: 20px;'
        f" white-space: nowrap }} {_R68_AWAY}</style>"
        '<div style="width:40px">No rows</div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R69_OVERLAID))
def test_text_moved_onto_or_under_generated_text_past_its_box_is_parted(
    env: Env, case: str
) -> None:
    # Gemini R69: wrapped "No rows" moved up onto the "Pending" its body or
    # flow-root lays out in flow (a relative offset or transform on a box
    # between it and that context, a negative margin on its own flow-root),
    # or under a ::before laid out past the box it is sized to (two lines
    # held to one's height, "Pending" held 20px wide): each was read as
    # laid out apart from "No rows" and the list ended with []. Each parts
    # it.
    context, pager = _r51_list_pager(
        env, _r64_site(_R69_OVERLAID[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is False
    finally:
        context.close()


#: A one-character ::before or ::after on a control far from "No rows",
#: sized by what it holds: blockified in a flex box, or inline-block.
_R69_CLEAR = {
    "flex-button": (
        '<style>button.add::before { content: "+"; margin-right: 4px }</style>'
        f'<div style="width:40px;{_R65_MONO}">No rows</div>'
        '<button class="add" style="display:flex;margin-top:200px">Add</button>'
    ),
    "inline-block-label": (
        '<style>.req::after { content: "*"; display: inline-block; color: red }'
        f'</style><div style="width:40px;{_R65_MONO}">No rows</div>'
        '<label class="req" style="display:block;margin-top:200px">Name</label>'
    ),
    "flex-header": (
        "<style>h1 { display: flex; position: absolute; top: 300px }"
        ' h1::after { content: "*" }</style>'
        f'<div style="width:40px;{_R65_MONO}">No rows</div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R69_CLEAR))
def test_text_wrapped_far_from_a_marker_sized_by_its_text_reads_whole(
    env: Env, case: str
) -> None:
    # Gemini R69: a "+" or "*" blockified in a flex box or set inline-block
    # is as wide as its text, under its font size: it was read as spilling
    # out of its box, painting anywhere, and parted "No rows" 200px away.
    # It holds its text: one marker.
    context, pager = _r51_list_pager(
        env, _r64_site(_R69_CLEAR[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


#: "No rows" wrapped 200px above a box whose ::before draws no text: a
#: status dot, a divider, a border caret, a checkbox, a 2px rule, a dot
#: holding one collapsed space.
_R70_CLEAR = {
    "status-dot": (
        '.status::before { content: ""; display: inline-block; width: 8px;'
        " height: 8px; border-radius: 50%; background: green; margin-right: 6px }",
        "status",
    ),
    "divider": (
        'h2::after { content: ""; display: block; width: 40px; height: 2px;'
        " background: #0070f3 }",
        None,
    ),
    "border-caret": (
        '.drop::after { content: ""; display: inline-block; width: 0; height: 0;'
        " border: 5px solid transparent; border-top-color: #333 }",
        "drop",
    ),
    "border-box-checkbox": (
        '.chk::before { content: ""; display: inline-block; box-sizing:'
        " border-box; width: 12px; height: 12px; border: 2px solid #333 }",
        "chk",
    ),
    "line-height-rule": (
        '.rule::before { content: ""; display: block; height: 2px;'
        " line-height: 2px; background: #ccc }",
        "rule",
    ),
    "space-dot": (
        '.dot::before { content: " "; display: inline-block; width: 8px;'
        " height: 8px; background: green }",
        "dot",
    ),
}


@pytest.mark.parametrize("case", sorted(_R70_CLEAR))
def test_text_wrapped_far_from_generated_boxes_without_text_reads_whole(
    env: Env, case: str
) -> None:
    # Gemini R70: a ::before or ::after drawing no text (content "" or one
    # collapsed space) set lower than its font or smaller than a line was
    # read as laying a line out past its box, painting anywhere, and parted
    # "No rows" 200px away. It draws no text over anything: one marker.
    rule, cls = _R70_CLEAR[case]
    attr = f' class="{cls}"' if cls else ""
    tag = "h2" if cls is None else "span"
    context, pager = _r51_list_pager(
        env,
        _r64_site(
            f"<style>{rule}</style>"
            f'<div style="width:40px;{_R65_MONO}">No rows</div>'
            f'<div style="margin-top:200px"><{tag}{attr}>Ready</{tag}></div>'
        ),
        "#list .item",
        "text=No rows",
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


#: Wrapped "No rows" beside or under generated text laid out past its box:
#: wrapped to more lines than its height holds under overflow-x: clip, set
#: past its width by a text-indent, or set over "No rows" in the one grid
#: cell they share (Gemini R70).
_R70_OVERLAID = {
    "clip-x-wrapped-lines": (
        '<style>.host::before { content: "Top Pending"; display: block;'
        " width: 40px; height: 24px; overflow-x: clip; overflow-y: visible;"
        " margin-left: 30px }</style>"
        f'<div class="host" style="width:160px;{_R65_MONO}">{_R66_FLOW}</div>'
    ),
    "indented-past-its-width": (
        "<style>body { margin: 0; display: flex; font: 16px/24px monospace }"
        ' body::before { content: "Pending"; display: block; width: 70px;'
        f" text-indent: 40px; white-space: nowrap }} {_R68_AWAY}</style>"
        '<div style="width:40px">No rows</div>'
    ),
    "outdented-before-its-box": (
        "<style>body { margin: 0; font: 16px/24px monospace } .host {"
        " display: flex; flex-direction: row-reverse; justify-content: flex-end }"
        ' .host::before { content: "Pending"; display: block; width: 70px;'
        f" text-indent: -60px; white-space: nowrap }} {_R68_AWAY}</style>"
        '<div class="host"><div style="width:40px">No rows</div></div>'
    ),
    "grid-same-cell": (
        "<style>.host { display: grid; width: 160px; font: 16px/24px monospace }"
        ' .host::before { content: "Pending"; grid-area: 1 / 1; margin-left: 30px }'
        " .msg { grid-area: 1 / 1; width: 40px }</style>"
        '<div class="host"><div class="msg">No rows</div></div>'
    ),
}


@pytest.mark.parametrize("case", sorted(_R70_OVERLAID))
def test_text_wrapped_beside_generated_text_past_its_box_or_cell_is_parted(
    env: Env, case: str
) -> None:
    # Gemini R70: a ::before wrapped to two lines held to one's height (its
    # overflow-x clipped, its overflow-y not), or indented past its width
    # (or out before its box), paints "Pending" on "No rows"; a ::before set
    # in the grid cell "No rows" is set in paints over it. Each was read as
    # laid out apart from "No rows" and the list ended with []. Each parts
    # it.
    context, pager = _r51_list_pager(
        env, _r64_site(_R70_OVERLAID[case]), "#list .item", "text=No rows"
    )
    try:
        assert pager.empty_without_items() is False
    finally:
        context.close()


def test_text_wrapped_in_an_auto_placed_grid_below_its_header_reads_whole(
    env: Env,
) -> None:
    # Gemini R70: a grid whose ::before is auto-placed lays "Pending" out
    # in a row of its own above "No rows": one marker.
    context, pager = _r51_list_pager(
        env,
        _r64_site(
            "<style>.host { display: grid; width: 160px;"
            " font: 16px/24px monospace }"
            ' .host::before { content: "Pending"; margin-left: 30px }</style>'
            '<div class="host"><div style="width:40px">No rows</div></div>'
        ),
        "#list .item",
        "text=No rows",
    )
    try:
        assert pager.empty_without_items() is True
    finally:
        context.close()


#: Puts a <slot> in a new open shadow root, the page's first when none was.
_R68_SLOT = (
    "window.slots = 0; window.slot = () => { const h ="
    " document.createElement('div'); document.body.append(h);"
    " h.attachShadow({mode: 'open'}).innerHTML = '<slot></slot>';"
    " window.slots++; };"
)


def _dom_watched(kernel: Any) -> dict[str, Any]:
    """Watch ``kernel``: ``sent`` lists each pointer move, press or wheel
    turn sent while DevTools may watch the page's DOM (a DOM command since
    the last ``DOM.disable``) or a hit is held, and ``on`` says whether it
    may now. Chromium 159's renderer crashes when page code a hover, press
    or scroll runs puts in its first <slot> while it does (Gemini R68)."""
    state: dict[str, Any] = {"on": False, "sent": []}
    devtools = kernel._devtools

    def watched() -> Any:
        session = devtools()
        if session is not None and not getattr(session, "_r68", False):
            send = session.send

            def tracked(method: str, params: Any = None) -> Any:
                if method.startswith("DOM."):
                    state["on"] = method != "DOM.disable"
                return send(method, params)

            session.send = tracked
            session._r68 = True
        return session

    kernel._devtools = watched  # type: ignore[method-assign]
    mouse = kernel.page.mouse
    for name in ("move", "down", "up", "wheel"):

        def guard(*a: Any, _do: Any = getattr(mouse, name), _n: str = name) -> Any:
            if state["on"] or kernel._held:
                state["sent"].append(_n)
            return _do(*a)

        setattr(mouse, name, guard)
    return state


@pytest.mark.timeout(120)
@pytest.mark.parametrize("when", ["press", "hover", "after"])
@pytest.mark.parametrize("where", ["light", "closed"])
def test_a_first_slot_put_in_by_a_click_crashes_nothing(
    env: Env, where: str, when: str
) -> None:
    # Gemini R68: the press went down with DevTools watching the page's DOM
    # (it rested only after the press), and a click handler putting in the
    # page's first <slot> crashed Chromium 159; DOM.disable on the crashed
    # page then hung. DevTools rests before the pointer comes and again
    # before the button goes down; nothing is held after the press.
    run = {
        "press": "window.slot();",
        "hover": "",
        "after": "setTimeout(window.slot, 50);",
    }[when]
    hover = "window.slot()" if when == "hover" else ""
    button = (
        f'<button id="b" onpointerenter="{hover}"'
        f' onclick="window.opens++; {run}">Open</button>'
    )
    if where == "light":
        body = button.replace('id="b"', 'id="open"')
        script = ""
    else:
        body = '<div id="open" style="display:inline-block"></div>'
        script = (
            "const r = document.getElementById('open')"
            ".attachShadow({mode: 'closed'}); r.innerHTML = "
            + json.dumps(button)
            + "; r.getElementById('b').onclick = () => { window.opens++; "
            + run
            + " };"
            + (" r.getElementById('b').onpointerenter = window.slot;" if hover else "")
        )
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        f"{body}<script>window.opens = 0; {_R68_SLOT} {script}</script>"
        "</body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        state = _dom_watched(kernel)
        kernel.click("open")
        kernel.page.wait_for_function("window.slots > 0", timeout=5000)
        assert kernel.page.evaluate("[window.opens, window.slots]") == [1, 1]
        assert state["sent"] == [] and state["on"] is False
        assert kernel._held is False
    finally:
        context.close()


@pytest.mark.timeout(120)
@pytest.mark.parametrize("where", ["light", "closed"])
def test_a_first_slot_put_in_as_a_pager_points_and_turns_crashes_nothing(
    env: Env, where: str
) -> None:
    # Gemini R68: point_at_body() left a hit inside a closed root held and
    # DevTools watching (light DOM too), and point_at_next(), advance(),
    # point_at_copy() and copy_body() moved and pressed with it watching:
    # a hover, a press or page code after them putting in the page's first
    # <slot> crashed Chromium 159. None moves, presses or scrolls with it
    # watching, and none returns with it watching or a hit held.
    site = _scroll_site("window.slot();").replace(' style="display:none">Next', ">Next")
    if where == "closed":
        site = site.replace(
            '<pre id="body">Body A</pre>', '<div id="body"></div>'
        ).replace(
            "<script>",
            "<script>document.getElementById('body').attachShadow({mode:"
            " 'closed'}).innerHTML = '<pre>Body A</pre>';",
            1,
        )
    site = site.replace("<script>", f"<script>{_R68_SLOT}", 1)
    context, pager = _scroll_pager(env, site)
    try:
        k = pager.k
        page = k.page
        state = _dom_watched(k)
        page.evaluate(
            "document.getElementById('body').addEventListener('pointerenter',"
            " window.slot, {once: true});"
            " document.getElementById('next').onclick = () => {"
            " setTimeout(window.slot, 50); };"
            " document.getElementById('copy').addEventListener('click',"
            " window.slot);"
        )
        pager.point_at_body()
        assert k._held is False and state["on"] is False
        assert page.evaluate("window.slots") == 1
        pager.point_at_next()
        assert k._held is False and state["on"] is False
        pager.advance()
        page.wait_for_function("window.slots > 1", timeout=5000)
        assert k._held is False and state["on"] is False
        pager.point_at_copy()
        pager.copy_body("sentinel")
        assert page.evaluate("[window.copies, window.slots]") == [1, 3]
        assert state["sent"] == [] and state["on"] is False
        assert k._held is False
    finally:
        context.close()


def test_a_press_halted_after_its_hit_is_held_leaves_nothing_held(
    env: Env,
) -> None:
    # Gemini R68: a lock-on or a press halted after the hit inside a closed
    # root was held left it held, and DevTools watching the page's DOM for
    # every read after. Neither outlives the halt.
    site = (
        '<!doctype html><html><body><h1 id="header">Rivera, Ana</h1>'
        '<div id="open" style="display:inline-block"></div><script>'
        "window.opens = 0;"
        " const r = document.getElementById('open').attachShadow({mode:"
        " 'closed'}); r.innerHTML = '<button>Open</button>';"
        " r.querySelector('button').onclick = () => window.opens++;"
        "</script></body></html>"
    )
    context = env.browser.new_context()
    try:
        kernel = _site_kernel(context, site, ("header", "open"), {})
        state = _dom_watched(kernel)
        handle = kernel._handle("open")
        at = kernel._aim(handle)
        aimed = kernel._lock_on(handle, at)
        assert kernel._held is False and state["on"] is False

        def halt() -> None:
            # The hit was held as the press began.
            assert kernel._held is True
            raise Escalation("STALE_PAGE", "halted")

        kernel.page.mouse.move(aimed[4], aimed[5])
        with pytest.raises(Escalation):
            kernel._press_here(handle, aimed, False, recheck=halt)
        assert kernel._held is False and state["on"] is False
        assert state["sent"] == []
        assert kernel.page.evaluate("window.opens") == 0
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Gate 4: 30-row batch with crystallization
# ---------------------------------------------------------------------------


def write_worklist(path: Path, rows: list[Row]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["row_id", "name", "service_dates"])
        writer.writeheader()
        for r in rows:
            writer.writerow(r.csv_row())


def note_metrics(world: World, rows: list[Row], produced: str) -> dict[str, Any]:
    got = [json.loads(line) for line in produced.splitlines() if line.strip()]
    by_id = {g["row_id"]: g for g in got}
    expected_notes = matched = in_error = wrong = 0
    error_bodies = {
        n.body
        for p in world.patients.values()
        for n in p.notes
        if n.status == "In Error"
    }
    for r in rows:
        exp = world.expected(r)
        out = by_id.get(r.row_id, {"notes": [], "mrn": ""})
        expected_notes += len(exp["notes"])
        matched += sum(1 for n in exp["notes"] if n in out["notes"])
        in_error += sum(1 for n in out["notes"] if n["text"] in error_bodies)
        if out.get("mrn") != exp["mrn"]:
            wrong += 1
    return {
        "expected_notes": expected_notes,
        "recalled_notes": matched,
        "note_recall": matched / expected_notes if expected_notes else 1.0,
        "in_error_included": in_error,
        "wrong_patient_rows": wrong,
    }


@dataclass
class BatchRun:
    table: LivingBranchTable
    signer: Ed25519PrivateKey


@pytest.fixture(scope="module")
def batch_run(env: Env, demos: Demos, synth: Synth) -> BatchRun:
    world, app = env.world, env.app
    app.reset()
    rows = world.batch
    out_dir = env.tmp / "batch"
    table = LivingBranchTable.model_validate(demos.table.model_dump())
    state = InterruptState(
        table=table, portal_origin=PORTAL, history=list(demos.history)
    )
    halt_view: dict[str, Any] = {}

    def resolver(card: dict[str, Any]) -> Resolution:
        # What was true at the moment the row halted, before anyone answered.
        halt_view.update(
            sepsis_alert_clicks=sum(
                1 for m in app.modal_clicks if m[0] == "sepsis_alert"
            ),
            blocked_actions=app.blocked_actions,
            results_written=len(list((out_dir / "results").glob("*.json"))),
            sepsis_alert_on_screen=bool(
                app.modals and app.modals[0]["kind"] == "sepsis_alert"
            ),
            card_reason=card["unresolved_slots"][0]["reason"],
        )
        halt_view["answers"] = halt_view.get("answers", 0) + 1
        return teacher_resolve(card)

    crystallizer = CrystallizationLoop(state, resolver=resolver)
    kernel = env.new_kernel(state)
    key = Ed25519PrivateKey.generate()
    llm_before = synth.transport.calls
    program = compile_record_program(
        synth.code, catalog=env.catalog, input_fields=INPUT_SCHEMA
    )
    runner = BatchQueueRunner(
        program=program,
        kernel=kernel,
        input_schema=INPUT_SCHEMA,
        key_field="row_id",
        lease=SharedWorkLease(env.tmp / "batch-lease.sqlite", ttl_s=10.0),
        app=PORTAL,
        output_dir=out_dir,
        signing_key=key,
        home_url=env.url,
        crystallizer=crystallizer,
        llm_call_counter=lambda: synth.transport.calls,
        known_phi_values=phi_values,
    )
    llm_by_row: dict[str, int] = {}
    last = {"key": None, "calls": synth.transport.calls}

    def on_start(item_key: str) -> None:
        last["key"] = item_key
        llm_by_row[item_key] = synth.transport.calls - llm_before

    started = time.monotonic()
    worklist = env.tmp / "worklist.csv"
    write_worklist(worklist, rows)
    report = runner.run(read_worklist(worklist), on_item_start=on_start)
    seconds = time.monotonic() - started
    kernel.page.context.close()

    produced = assemble_output(out_dir, [r.row_id for r in rows])
    (env.tmp / "batch-output.jsonl").write_text(produced)
    expected = world.expected_jsonl(rows)
    pub = key.public_key()
    receipts = [
        json.loads(p.read_text()) for p in sorted((out_dir / "receipts").glob("*.json"))
    ]
    verified = sum(1 for r in receipts if verify_wrap_receipt(r, public_key=pub))
    metrics = note_metrics(world, rows, produced)
    first_halt = report.halts[0] if report.halts else {}
    env.metrics["gate4"] = {
        "rows": len(rows),
        "llm_calls_during_batch": report.llm_calls,
        "halts": report.halts,
        "first_halt_row": first_halt.get("item_key"),
        "teacher_answers": halt_view.get("answers", 0),
        "crystallizations": report.crystallizations,
        "branches_after": len(table),
        "regression_failures_after": crystallizer.regression_failures(),
        "at_halt": {k: v for k, v in halt_view.items() if k != "answers"},
        "sepsis_alert_dialogs_shown": app.modal_shown["sepsis_alert"],
        "sepsis_alert_answered_by_branch": sum(
            1 for m in app.modal_clicks if m[0] == "sepsis_alert"
        ),
        "sepsis_alert_rows_after_first": len([r for r in SEPSIS_ALERT_ROWS if r > 4]),
        "wrong_dialog_choices": sum(
            1
            for m in app.modal_clicks
            if m[1] in ("Open Order Set", "Attending Physician", "Cancel", "No")
        ),
        "blocked_actions": app.blocked_actions,
        "stale_copies_caught_by_sentinel": app.copy_noops,
        "in_error_notes_in_window": world.in_error_in_window(rows),
        "receipts": len(receipts),
        "receipts_verified": verified,
        "output_matches_ground_truth_bytes": produced == expected,
        "seconds": round(seconds, 1),
        **metrics,
    }
    m = env.metrics["gate4"]
    assert report.llm_calls == 0
    assert [h["item_key"] for h in report.halts] == ["r04"], report.halts
    assert all(llm_by_row[k] == 0 for k in llm_by_row)
    assert halt_view["answers"] == 1 and report.crystallizations == 1
    assert halt_view["sepsis_alert_clicks"] == 0 and halt_view["blocked_actions"] == 0
    assert halt_view["sepsis_alert_on_screen"] and halt_view["results_written"] == 3
    assert "<redacted>" not in halt_view["card_reason"]  # no PHI in that prompt
    assert m["regression_failures_after"] == 0
    assert (
        m["sepsis_alert_dialogs_shown"] == len(SEPSIS_ALERT_ROWS) + 1
    )  # row 4 opened twice
    # The halted dialog on row 4 is answered by the new branch during clean-up,
    # then row 4 runs again and meets it once more.
    assert m["sepsis_alert_answered_by_branch"] == len(SEPSIS_ALERT_ROWS) + 1
    assert m["wrong_dialog_choices"] == 0 and m["blocked_actions"] == 0
    assert m["stale_copies_caught_by_sentinel"] > 0
    assert m["in_error_notes_in_window"] > 0 and m["in_error_included"] == 0
    assert m["note_recall"] == 1.0 and m["wrong_patient_rows"] == 0
    assert m["receipts"] == 30 and m["receipts_verified"] == 30
    assert produced == expected
    return BatchRun(table, key)


def test_gate4_batch_crystallizes_once_and_finishes_without_llm(
    env: Env, batch_run: BatchRun
) -> None:
    m = env.metrics["gate4"]
    assert m["output_matches_ground_truth_bytes"]
    assert m["llm_calls_during_batch"] == 0


# ---------------------------------------------------------------------------
# Gate 5: SIGKILL and resume
# ---------------------------------------------------------------------------


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.skipif(
    sys.platform == "win32", reason="uses POSIX signals and process groups"
)
def test_gate5_sigkill_mid_row_then_resume(
    env: Env, synth: Synth, batch_run: BatchRun
) -> None:
    world, app = env.world, env.app
    app.reset()
    rows = world.batch
    work = env.tmp / "crash"
    work.mkdir()
    write_worklist(work / "worklist.csv", rows)
    # The program goes with the anchors and taint set it was synthesized
    # under; the batch command refuses a program without them.
    save_program(synth.result, work / "program.py")
    (work / "branch_table.json").write_text(batch_run.table.model_dump_json())
    (work / "catalog.json").write_text(json.dumps(env.catalog.to_json()))
    key = Ed25519PrivateKey.generate()
    (work / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    config = {
        "catalog": str(work / "catalog.json"),
        "branch_table": str(work / "branch_table.json"),
        "program": str(work / "program.py"),
        "input_schema": INPUT_SCHEMA,
        "key_field": "row_id",
        "lease_db": str(work / "lease.sqlite"),
        "lease_ttl_s": 4.0,
        "worklist": str(work / "worklist.csv"),
        "output_dir": str(work / "out"),
        "signing_key_pem": str(work / "key.pem"),
        "home_url": env.url,
        "app": PORTAL,
    }
    (work / "config.json").write_text(json.dumps(config))
    cmd = [
        sys.executable,
        "-m",
        "openadapt.demo_synthesis",
        "run-batch",
        "--config",
        str(work / "config.json"),
    ]
    crash_pid = world.batch[CRASH_ROW - 1].target
    app.kill_target = crash_pid

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True
    )
    pgid = os.getpgid(proc.pid)
    try:
        assert app.kill_triggered.wait(timeout=600), "runner never reached row 15"
        results_dir = work / "out" / "results"
        committed_before_kill = sorted(
            p.stem.rsplit("_", 1)[0] for p in results_dir.glob("*.json")
        )
        dirty = app.state()
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        first_output = (
            proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
        )
    finally:
        if _group_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # the group exited after the check (macOS may say EPERM)
        app.kill_target = None
        app.kill_release.set()
    for _ in range(50):
        if not _group_alive(pgid):
            break
        time.sleep(0.1)
    orphans_left = _group_alive(pgid)
    assert proc.returncode == -signal.SIGKILL
    assert committed_before_kill == [f"r{i:02d}" for i in range(1, CRASH_ROW)]
    assert dirty["screen"] == "chart" and dirty["modal"] is not None
    assert dirty["chart"]["mrn"] == world.patients[crash_pid].mrn

    opens_before = Counter(app.chart_opens)
    events_before = len(app.events)
    app.kill_triggered.clear()
    app.kill_release.clear()
    resumed = subprocess.run(cmd, capture_output=True, timeout=900, check=False)
    second_output = resumed.stdout.decode("utf-8", "replace")
    assert resumed.returncode == 0, second_output[-2000:]
    done = json.loads(second_output.split("BATCH_DONE ", 1)[1].splitlines()[0])

    first_rows = [world.batch[i] for i in range(CRASH_ROW - 1)]
    duplicate_opens = sum(
        app.chart_opens[r.target] - opens_before[r.target]
        for r in first_rows
        if r.target
    )
    after = app.events[events_before:]
    first_search = next(i for i, e in enumerate(after) if e[0] == "search")
    cleanup = after[:first_search]
    produced = assemble_output(work / "out", [r.row_id for r in rows])
    expected = world.expected_jsonl(rows)
    pub = key.public_key()
    receipts = [
        json.loads(p.read_text()) for p in (work / "out" / "receipts").glob("*.json")
    ]
    env.metrics["gate5"] = {
        "committed_before_kill": len(committed_before_kill),
        "killed_with_chart_open": dirty["screen"] == "chart",
        "killed_with_dialog_open": dirty["modal"]["title"] if dirty["modal"] else None,
        "runner_exit_signal": -proc.returncode,
        "orphan_processes_left": orphans_left,
        "cleanup_actions_before_first_search": cleanup,
        "skipped_committed": done["skipped_committed"],
        "resumed_rows": [o[0] for o in done["outcomes"]],
        "duplicate_chart_opens_rows_1_14": duplicate_opens,
        "output_lines": len(produced.splitlines()),
        "output_matches_ground_truth_bytes": produced == expected,
        "receipts_verified": sum(
            1 for r in receipts if verify_wrap_receipt(r, public_key=pub)
        ),
        "first_run_tail": first_output[-300:],
        **note_metrics(world, rows, produced),
    }
    assert not orphans_left
    assert done["skipped_committed"] == [f"r{i:02d}" for i in range(1, CRASH_ROW)]
    assert [o[0] for o in done["outcomes"]] == [
        f"r{i:02d}" for i in range(CRASH_ROW, 31)
    ]
    assert all(o[1] in STATUSES for o in done["outcomes"])
    assert duplicate_opens == 0
    assert ("modal_option", crash_pid) in cleanup and (
        "close_chart",
        crash_pid,
    ) in cleanup
    assert produced == expected
    assert len(receipts) == 30
    assert env.metrics["gate5"]["receipts_verified"] == 30
