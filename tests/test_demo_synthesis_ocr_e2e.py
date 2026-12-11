"""End-to-end demo synthesis on a screen read only through pixels and OCR.

The app is a small server-rendered patient chart (lookup, encounter table,
paged notes with a copy button, a paged order list with order detail pages,
and pop-up dialogs that dim the page). The kernel under test,
``PixelAnchorKernel``, gets a screen object that can only take screenshots,
click, type and use the clipboard. Its Playwright page is wrapped so that
any DOM text read (locators, ``inner_text``, page content, scripts other
than the two clipboard calls) raises. Every value the program sees comes from
local OCR of rendered PNG screenshots, the way a remote desktop client sees
an app.

What is checked:

* Dialogs are found from pixels (a dimmed page with a bright panel), taught
  once from a zero-PHI card built from OCR words, and matched again by the
  ``LivingBranchTable`` from OCR words. Both dialogs have two buttons whose
  borders are 10 px apart, and the card lists them as two options.
* The encounter table is parsed from OCR. To exercise the date parser's
  tolerance for a zero read as the letter O, the OCR layer is wrapped to
  replace the leading zero of every date-shaped word with the letter O. The
  program's dates come out right and no real date reaches the synthesizer in
  either form.
* ``collect_paginated`` and ``collect_list_and_detail``, the shifter, the
  egress guard, the AST firewall, leave-one-out replay, the batch runner and
  its Ed25519 receipts all run on this surface.
"""

from __future__ import annotations

import datetime as dt
import html
import io
import json
import re
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("openadapt_flow.compiler.living_program")
pytest.importorskip("openadapt_flow.vision.ocr")
pytest.importorskip("openadapt_kernel.egress_guard")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from openadapt_flow.compiler.living_program import LivingBranchTable  # noqa: E402

from openadapt import demo_synthesis_pixel as pixel  # noqa: E402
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
    RecordingKernel,
    Resolution,
    TraceSynthesizer,
    _identity_matches,
    assemble_output,
    collect_paginated,
    compile_record_program,
    parse_record,
    read_worklist,
    record_to_json,
    recover_home_state,
    verify_record_program_ast,
)
from openadapt.demo_synthesis_pixel import PixelAnchorKernel, local_ocr  # noqa: E402
from openadapt.transducer_concurrency import SharedWorkLease  # noqa: E402
from openadapt.wrap_sdk import verify_wrap_receipt  # noqa: E402

PORTAL = "chart-pixels.example"
TODAY = dt.date(2026, 12, 1)
F = "%m/%d/%Y"
VIEWPORT = {"width": 900, "height": 600}
INPUT_SCHEMA = {
    "row_id": "label",
    "name": "name",
    "mrn": "identifier",
    "visit_date": "date",
}
OUTPUT_SCHEMA = {
    "status": "label",
    "admit": "date",
    "notes": [{"date": "date", "text": "free_text"}],
    "orders": [{"title": "label", "text": "free_text"}],
}
SKIP = ("In Error", "Discontinued", "OK", "NO_ENCOUNTER")
SHIFT_SECRET = b"demo-synthesis-ocr-test-secret-1"

# --- world -----------------------------------------------------------------------


@dataclass
class Note:
    date: dt.date
    status: str  # Signed or In Error
    text: str


@dataclass
class Order:
    title: str
    status: str  # Active or Discontinued
    text: str


@dataclass
class Patient:
    last: str
    first: str
    mrn: str
    encounters: list[tuple[dt.date, dt.date, str]]
    notes: list[Note]
    orders: list[Order]
    dialog: str | None = None
    visit: dt.date = TODAY

    def row(self, row_id: str) -> dict[str, str]:
        return {
            "row_id": row_id,
            "name": f"{self.last}, {self.first}",
            "mrn": self.mrn,
            "visit_date": self.visit.strftime(F),
        }


def _d(text: str) -> dt.date:
    return dt.datetime.strptime(text, F).date()


def _patient(
    last: str,
    first: str,
    mrn: str,
    admit: str,
    discharge: str,
    notes: list[tuple[str, str, str]],
    orders: list[tuple[str, str, str]],
    dialog: str | None = None,
) -> Patient:
    a, b = _d(admit), _d(discharge)
    return Patient(
        last,
        first,
        mrn,
        [
            (a, b, "Medicine"),
            (a - dt.timedelta(days=200), a - dt.timedelta(days=196), "Cardiology"),
        ],
        [Note(_d(day), status, text) for day, status, text in notes],
        [Order(title, status, text) for title, status, text in orders],
        dialog,
        a + dt.timedelta(days=1),
    )


PATIENTS = [
    _patient(
        "HARTWELL",
        "MAREN",
        "4471029",
        "04/14/2025",
        "04/18/2025",
        [
            ("04/15/2025", "Signed", "Patient walked the hall twice today."),
            ("04/16/2025", "In Error", "Wrong chart entry please ignore."),
            ("04/17/2025", "Signed", "Plan discharge home tomorrow morning."),
            ("09/20/2024", "Signed", "Clinic visit before the stay."),
        ],
        [
            ("Basic metabolic panel", "Active", "Draw with morning labs."),
            ("Chest film", "Discontinued", "Cancelled by the team."),
            ("Physical therapy consult", "Active", "Evaluate gait and balance."),
        ],
        dialog="reminder",
    ),
    _patient(
        "QUENNEL",
        "ODETTE",
        "5820316",
        "02/03/2025",
        "02/09/2025",
        [
            ("02/04/2025", "Signed", "Fever resolved after the first dose."),
            ("02/08/2025", "Signed", "Tolerating a regular diet now."),
        ],
        [("Blood culture", "Active", "Two sets from two sites.")],
    ),
    _patient(
        "VANTERPOOL",
        "ISIDORE",
        "6093471",
        "06/10/2025",
        "06/16/2025",
        [
            ("06/11/2025", "Signed", "Pain is controlled on oral medicine."),
            ("06/12/2025", "In Error", "Duplicate note entered by mistake."),
            ("06/15/2025", "Signed", "Wound edges are clean and dry."),
        ],
        [
            ("Wound care", "Active", "Change the dressing every day."),
            ("Complete blood count", "Active", "Repeat in two days."),
            ("Urine culture", "Discontinued", "Not needed after review."),
        ],
    ),
    # Batch rows: the second one shows a dialog the demonstrations never saw.
    _patient(
        "BRANDVOLD",
        "TEODORA",
        "7314852",
        "03/02/2025",
        "03/06/2025",
        [("03/03/2025", "Signed", "Breathing is easier this morning.")],
        [("Oxygen titration", "Active", "Keep saturation above ninety.")],
    ),
    _patient(
        "MUIRHEAD",
        "CASIMIR",
        "8250637",
        "07/21/2025",
        "07/27/2025",
        [
            ("07/22/2025", "Signed", "Swelling in the left leg is better."),
            ("07/26/2025", "In Error", "Entered on the wrong day."),
        ],
        [
            ("Leg ultrasound", "Active", "Look for a clot in the left leg."),
            ("Heparin drip", "Discontinued", "Switched to tablets."),
        ],
        dialog="alert",
    ),
    _patient(
        "SELLWOOD",
        "PRISCA",
        "9146205",
        "10/05/2025",
        "10/08/2025",
        [
            ("10/06/2025", "Signed", "Ate a full breakfast and lunch."),
            ("10/07/2025", "Signed", "Ready for discharge with home care."),
        ],
        [
            ("Dietitian consult", "Active", "Review salt intake at home."),
            ("Home care referral", "Active", "Nurse visit within two days."),
        ],
    ),
]
DEMOS = PATIENTS[:3]
BATCH = PATIENTS[3:]
BY_MRN = {p.mrn: p for p in PATIENTS}

DIALOGS = {
    "reminder": (
        "Visit reminder: confirm the visit reason today.",
        "Continue",
        "Dismiss",
    ),
    "alert": (
        "Clinical alert: review the care plan before charting.",
        "Acknowledge",
        "Dismiss",
    ),
}
CHOICE = {"reminder": "Continue", "alert": "Acknowledge"}


def expected(p: Patient, row_id: str) -> dict[str, Any]:
    admit, discharge, _ = p.encounters[0]
    return {
        "row_id": row_id,
        "status": "OK",
        "admit": admit.strftime(F),
        "notes": [
            {"date": n.date.strftime(F), "text": n.text}
            for n in p.notes
            if n.status == "Signed" and admit <= n.date <= discharge
        ],
        "orders": [
            {"title": o.title, "text": o.text} for o in p.orders if o.status == "Active"
        ],
    }


# --- the app ----------------------------------------------------------------------

_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:Arial,Helvetica,sans-serif;font-size:18px;color:#1a1a1a;
     background:#fff}
.a{position:absolute;white-space:nowrap}
a.btn,button.btn{position:absolute;display:inline-block;padding:6px 14px;
     border:1px solid #777;border-radius:4px;background:#f2f2f2;color:#1a1a1a;
     text-decoration:none;font-size:18px;font-family:inherit;cursor:pointer}
.off{position:absolute;padding:6px 14px;color:#b5b5b5;border:1px solid #e6e6e6;
     border-radius:4px}
table{position:absolute;left:20px;top:64px;border-collapse:collapse}
td,th{width:200px;text-align:left;padding:6px 0;font-weight:normal}
#dim{position:fixed;inset:0;background:rgba(0,0,0,.6)}
#panel{position:absolute;left:220px;top:180px;width:460px;background:#fff;
     padding:24px;border-radius:6px}
#panel .actions{margin-top:28px;text-align:right}
#panel button{font-size:18px;font-family:inherit;padding:8px 16px;margin:0;
     border:1px solid #777;border-radius:4px;background:#f2f2f2}
#panel button + button{margin-left:10px}
"""

PER_ORDER_PAGE = 2


class ChartApp:
    def __init__(self) -> None:
        self.dialog_on: set[str] = set()
        self.dialogs_shown: list[str] = []
        self.lock = threading.Lock()

    def page(self, path: str, query: dict[str, str]) -> str:
        if path == "/":
            return (
                '<div class="a" style="left:20px;top:16px">Patient Lookup</div>'
                '<form action="/chart"><div class="a" style="left:20px;top:80px">'
                'MRN</div><input name="mrn" autocomplete="off" style="position:'
                'absolute;left:90px;top:72px;width:260px;height:38px;font-size:18px">'
                '<button class="btn" style="left:380px;top:72px">Open Chart</button>'
                "</form>"
            )
        p = BY_MRN[query["mrn"]]
        head = (
            f'<div class="a" style="left:20px;top:16px">{p.last}, {p.first}'
            f"&nbsp;&nbsp;&nbsp;&nbsp;MRN {p.mrn}</div>"
        )
        mrn = urllib.parse.quote(p.mrn)
        if path == "/chart":
            rows = "".join(
                f"<tr><td>{a.strftime(F)}</td><td>{b.strftime(F)}</td><td>{u}</td></tr>"
                for a, b, u in p.encounters
            )
            body = (
                f"<table><tr><th>Admit</th><th>Discharge</th><th>Unit</th></tr>{rows}"
                "</table>"
                f'<a class="btn" style="left:20px;top:220px" href="/notes?mrn={mrn}'
                '&page=1">Notes</a>'
                f'<a class="btn" style="left:140px;top:220px" href="/orders?mrn={mrn}'
                '&page=1">Orders</a>'
                '<a class="btn" style="left:270px;top:220px" href="/">Close</a>'
            )
            with self.lock:
                if p.dialog and p.mrn in self.dialog_on:
                    self.dialog_on.discard(p.mrn)
                    self.dialogs_shown.append(p.dialog)
                    prompt, yes, no = DIALOGS[p.dialog]
                    body += (
                        f'<div id="dim"><div id="panel"><div>{prompt}</div>'
                        '<div class="actions">'
                        f"<button onclick=\"document.getElementById('dim').remove()\">"
                        f'{yes}</button><button onclick="document.getElementById('
                        f"'dim').remove()\">{no}</button></div></div></div>"
                    )
            return head + body
        if path == "/notes":
            n = int(query["page"])
            note = p.notes[n - 1]
            last = n == len(p.notes)
            nxt = (
                '<span class="off" style="left:130px;top:250px">Next</span>'
                if last
                else f'<a class="btn" style="left:130px;top:250px" '
                f'href="/notes?mrn={mrn}&page={n + 1}">Next</a>'
            )
            return head + (
                f'<div class="a" style="left:20px;top:70px">{note.date.strftime(F)}'
                "</div>"
                f'<div class="a" style="left:340px;top:70px">{note.status}</div>'
                f'<div class="a" id="body" style="left:20px;top:120px">'
                f"{html.escape(note.text)}</div>"
                '<button class="btn" style="left:20px;top:250px" onclick="navigator.'
                "clipboard.writeText(document.getElementById('body').innerText)\">"
                "Copy</button>"
                f"{nxt}"
                f'<a class="btn" style="left:240px;top:250px" href="/chart?mrn={mrn}">'
                "Chart</a>"
            )
        if path == "/orders":
            n = int(query["page"])
            chunk = list(enumerate(p.orders))[
                (n - 1) * PER_ORDER_PAGE : n * PER_ORDER_PAGE
            ]
            links = "".join(
                f'<a class="a" style="left:20px;top:{70 + 44 * j}px;color:#1a1a1a" '
                f'href="/order?mrn={mrn}&id={i}&page={n}">{html.escape(o.title)}</a>'
                for j, (i, o) in enumerate(chunk)
            )
            last = n * PER_ORDER_PAGE >= len(p.orders)
            nxt = (
                '<span class="off" style="left:20px;top:180px">Next</span>'
                if last
                else f'<a class="btn" style="left:20px;top:180px" '
                f'href="/orders?mrn={mrn}&page={n + 1}">Next</a>'
            )
            return head + links + nxt
        if path == "/order":
            o = p.orders[int(query["id"])]
            return head + (
                f'<div class="a" style="left:20px;top:70px">{html.escape(o.title)}'
                "</div>"
                f'<div class="a" style="left:20px;top:114px">{o.status}</div>'
                f'<div class="a" style="left:20px;top:158px">{html.escape(o.text)}'
                "</div>"
                f'<a class="btn" style="left:20px;top:230px" href="/orders?mrn={mrn}'
                f'&page={query["page"]}">Back</a>'
            )
        raise KeyError(path)


def _handler(app: ChartApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            url = urllib.parse.urlsplit(self.path)
            query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            try:
                inner = app.page(url.path, query)
                code = 200
            except KeyError:
                inner, code = "Not found", 404
            data = (
                f"<!doctype html><html><head><style>{_CSS}</style></head>"
                f"<body>{inner}</body></html>"
            ).encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


# --- the pixel-only screen ----------------------------------------------------------

_CLIPBOARD_WRITE = "s => navigator.clipboard.writeText(s)"
_CLIPBOARD_READ = "() => navigator.clipboard.readText()"


class _OriginOnlyDevtools:
    """A DevTools session that answers only frame origins, boxes and focus."""

    _METHODS = frozenset(
        {
            "Page.getFrameTree",
            "Page.createIsolatedWorld",
            "DOM.getFrameOwner",
            "DOM.getBoxModel",
        }
    )

    def __init__(self, session: Any, blocked: list[str]) -> None:
        self._session, self._blocked = session, blocked

    def send(self, method: str, params: Any = None) -> Any:
        allowed = method in self._METHODS or (
            method == "Runtime.evaluate"
            and (params or {}).get("expression") == pixel.FRAME_TRUTH_JS
        )
        if not allowed:
            self._blocked.append(method)
            raise PermissionError(f"{method} is disabled on the pixel surface")
        return self._session.send(method, params)


class _OriginOnlyContext:
    def __init__(self, page: Any, blocked: list[str]) -> None:
        self._page, self._blocked = page, blocked

    def new_cdp_session(self, target: Any) -> _OriginOnlyDevtools:
        # The page, or one of its frames that runs out of process.
        target = self._page if isinstance(target, NoDomPage) else target
        session = self._page.context.new_cdp_session(target)
        return _OriginOnlyDevtools(session, self._blocked)


class NoDomPage:
    """A Playwright page with every way to read text from the DOM removed.

    Left: screenshots, mouse, keyboard, page loads, the address bar and
    navigation events, the two clipboard scripts, the script that reads
    which origin would receive input (origins only, no text), and DevTools
    for frame origins, boxes and focus only.
    """

    _ALLOWED = frozenset(
        {
            "screenshot",
            "mouse",
            "keyboard",
            "goto",
            # The browser's Back button: no DOM read.
            "go_back",
            "wait_for_timeout",
            "url",
            "on",
            "main_frame",
            # Frames are listed only to read their origins, boxes and focus.
            "frames",
        }
    )

    def __init__(self, page: Any) -> None:
        object.__setattr__(self, "_page", page)
        object.__setattr__(self, "blocked", [])

    @property
    def context(self) -> _OriginOnlyContext:
        return _OriginOnlyContext(self._page, self.blocked)

    def evaluate(self, script: str, *args: Any) -> Any:
        if script not in (_CLIPBOARD_WRITE, _CLIPBOARD_READ, pixel.INPUT_ORIGIN_JS):
            self.blocked.append("evaluate")
            raise PermissionError("DOM scripts are disabled on the pixel surface")
        return self._page.evaluate(script, *args)

    def __getattr__(self, name: str) -> Any:
        if name not in self._ALLOWED:
            self.blocked.append(name)
            raise PermissionError(f"{name} is disabled on the pixel surface")
        return getattr(self._page, name)


class PlaywrightPixelScreen(pixel.PlaywrightPixelScreen):
    """The kernel's Playwright screen on a page with DOM reads removed."""

    def __init__(self, page: Any, base: str) -> None:
        super().__init__(NoDomPage(page), base)
        self.screenshots = 0

    def screenshot(self) -> bytes:
        self.screenshots += 1
        # A screenshot taken while a click's page load commits can stall in
        # Chromium; the next one returns at once.
        for attempt in range(5):
            try:
                return self.page.screenshot(scale="css", timeout=2000)
            except sync_api.TimeoutError:
                if attempt == 4:
                    raise
        raise AssertionError("unreachable")


_LEADING_ZERO_DATE = re.compile(r"^0(\d/\d{2}/\d{4})$")


def ocr_reading_zero_as_o(png: bytes) -> list[Any]:
    """Local OCR, then read the leading zero of every date as the letter O."""
    words = local_ocr(png)
    for i, word in enumerate(words):
        m = _LEADING_ZERO_DATE.match(word.text)
        if m:
            words[i] = type(word)(**{**word.__dict__, "text": "O" + m.group(1)})
    return words


# --- catalog, teacher, narration --------------------------------------------------


def pixel_catalog() -> AnchorCatalog:
    def a(anchor: str, selector: str, desc: str, **kw: Any) -> AnchorSpec:
        return AnchorSpec(anchor, selector, "control", desc, **kw)

    specs = [
        a("lookup_title", "text:Patient Lookup", "Title of the lookup screen"),
        a("mrn_field", "region:90,72,260,38", "MRN input on the lookup screen"),
        a("open_chart", "text:Open Chart", "Opens the chart for the typed MRN"),
        a(
            "chart_header",
            "region:10,8,880,40",
            "Name and MRN of the open chart",
            value_type="free_text",
            identity_labels=("MRN",),
        ),
        a(
            "encounters",
            "table:10,60,640,140",
            "Encounter table",
            columns={"Admit": "date", "Discharge": "date", "Unit": "label"},
        ),
        a("notes_tab", "text:Notes@10,210,880,50", "Opens the notes"),
        a("orders_tab", "text:Orders@10,210,880,50", "Opens the orders"),
        a("close_chart", "text:Close@10,210,880,50", "Closes the chart"),
        a("note_item", "region:10,60,880,100", "Date, status and text of the note"),
        a("note_date", "region:10,62,320,34", "Date of the note", value_type="date"),
        a("note_status", "region:330,62,300,34", "Status of the note"),
        a(
            "note_body",
            "region:10,110,880,40",
            "Text of the note",
            value_type="free_text",
        ),
        a("note_copy", "text:Copy@10,240,880,50", "Copies the note text"),
        a("note_next", "text:Next@10,240,880,50", "Next note"),
        a("chart_link", "text:Chart@10,240,880,50", "Back to the chart"),
        a("order_rows", "rows:10,60,880,100", "Orders on this page"),
        a("order_next", "text:Next@10,170,880,50#enabled", "Next order page"),
        a(
            "order_next_disabled",
            "text:Next@10,170,880,50#disabled",
            "Next order page, shown disabled",
        ),
        a("order_title", "region:10,62,880,34", "Order detail title"),
        a("order_status", "region:10,106,880,34", "Order detail status"),
        a(
            "order_body",
            "region:10,150,880,34",
            "Order detail text",
            value_type="free_text",
        ),
        a("order_back", "text:Back@10,220,880,50", "Back to the order list"),
    ]
    return AnchorCatalog(
        portal_origin=PORTAL,
        anchors={s.anchor_id: s for s in specs},
        modal_selector="dim:160",
        # A strip no screen of the app draws on: any text there is an error.
        error_selector="region:0,540,900,60",
        modal_text_selector="",
        modal_option_selector="",
        home_anchor="lookup_title",
        close_anchors=("close_chart", "chart_link", "order_back"),
    )


TEACHER_PROGRAM = """
def process_record(record, ctx):
    ctx.fill("mrn_field", record.mrn)
    ctx.click("open_chart")
    found = False
    admit = record.visit_date
    discharge = record.visit_date
    for row in ctx.read_table("encounters"):
        start = ctx.date(row["Admit"])
        end = ctx.date(row["Discharge"])
        if start <= record.visit_date and record.visit_date <= end:
            found = True
            admit = start
            discharge = end
    if not found:
        return {"status": "NO_ENCOUNTER", "admit": "", "notes": [], "orders": []}
    ctx.click("notes_tab")
    notes = ctx.collect_paginated(
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        fields={"date": "note_date", "status": "note_status"},
        identity={"last": record.name.last, "mrn": record.mrn},
        skip_statuses=["In Error"],
    )
    kept = []
    for note in notes:
        day = ctx.date(note["date"])
        if admit <= day and day <= discharge:
            kept.append({"date": day.strftime("%m/%d/%Y"), "text": note["text"]})
    ctx.click("chart_link")
    ctx.click("orders_tab")
    orders = ctx.collect_list_and_detail(
        item_anchor="order_rows",
        next_anchor="order_next",
        next_disabled_anchor="order_next_disabled",
        identity_anchor="chart_header",
        detail_identity_anchor="chart_header",
        detail_ready_anchor="order_title",
        back_anchor="order_back",
        fields={"title": "order_title", "status": "order_status", "text": "order_body"},
        identity={"last": record.name.last, "mrn": record.mrn},
        skip_statuses=["Discontinued"],
        status_fields=["status"],
    )
    return {
        "status": "OK",
        "admit": admit.strftime("%m/%d/%Y"),
        "notes": kept,
        "orders": orders,
    }
"""

NARRATION = (
    "Type the MRN into the lookup box and open the chart. Find the encounter "
    "whose admit and discharge dates contain the visit date; if none does, "
    "return NO_ENCOUNTER. Open Notes and copy every note page by page, "
    "checking that the header shows the last name and MRN; skip notes marked "
    "In Error and keep notes dated inside the encounter. Go back to the chart, "
    "open Orders, open each order, skip Discontinued ones, and keep the title "
    "and text of the rest. Return OK with the admit date, the notes and the "
    "orders."
)


def teacher_resolve(card: dict[str, Any]) -> Resolution:
    slot = card["unresolved_slots"][0]
    reason = re.sub(r"\W", "", slot["reason"].casefold())
    for kind, (prompt, _yes, _no) in DIALOGS.items():
        if re.sub(r"\W", "", prompt.casefold()) in reason:
            pick = CHOICE[kind]
            break
    else:
        raise AssertionError(f"teacher does not know this dialog: {slot}")
    options = slot["allowed_enum_options"]
    assert pick in options, options
    return Resolution(chosen_option=pick, operator_id="teacher")


def phi_values(record: Any) -> list[str]:
    n = record.name
    return [f"{n.last}, {n.first}", f"{n.last},{n.first}", n.last, n.first, record.mrn]


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text).casefold())


def _same(got: dict[str, Any], want: dict[str, Any]) -> bool:
    """Equal, with OCR-read titles and texts compared on letters and digits."""
    return json.dumps(_norm(got), sort_keys=True) == json.dumps(
        _norm(want), sort_keys=True
    )


def _norm(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_norm(v) for v in value]
    return _compact(value) if isinstance(value, str) else value


# --- fixtures -----------------------------------------------------------------------


@dataclass
class Env:
    app: ChartApp
    base: str
    browser: Any
    screens: list[PlaywrightPixelScreen] = field(default_factory=list)
    contexts: list[Any] = field(default_factory=list)

    def kernel(self, state: InterruptState) -> PixelAnchorKernel:
        # One live screen at a time, like one remote session.
        while self.contexts:
            self.contexts.pop().close()
        context = self.browser.new_context(
            viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
        )
        self.contexts.append(context)
        screen = PlaywrightPixelScreen(context.new_page(), self.base)
        self.screens.append(screen)
        kernel = PixelAnchorKernel(
            screen,
            pixel_catalog(),
            state,
            today=DateParam(TODAY),
            ocr_fn=ocr_reading_zero_as_o,
        )
        kernel.goto("/", origin=self.base)
        return kernel


@pytest.fixture(scope="module")
def env() -> Any:
    app = ChartApp()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(app))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as exc:  # noqa: BLE001 - missing browser build
                pytest.skip(f"Chromium is not installed for Playwright: {exc}")
            yield Env(app, base, browser)
            browser.close()
    finally:
        server.shutdown()


def _run_with_teacher(
    kernel: PixelAnchorKernel,
    program: Any,
    record: Any,
    crystallizer: CrystallizationLoop,
) -> tuple[dict[str, Any], RecordingKernel]:
    for _ in range(4):
        recover_home_state(kernel, home_url="/")
        kernel.interrupts.reset_counts()
        rec = RecordingKernel(kernel)  # type: ignore[arg-type]
        try:
            return program(record, rec), rec
        except Escalation as esc:
            if esc.code != "UNSEEN_MODAL":
                raise
            esc.snapshot.screenshot_png = kernel.screenshot()
            crystallizer.crystallize(esc.snapshot, known_phi_values=phi_values(record))
    raise AssertionError("demonstration did not finish")


@dataclass
class Demos:
    traces: list[DemoTrace]
    state: InterruptState
    cards: list[dict[str, Any]]
    ok: list[bool]


@pytest.fixture(scope="module")
def demos(env: Env) -> Demos:
    state = InterruptState(table=LivingBranchTable(), portal_origin=PORTAL)
    crystallizer = CrystallizationLoop(state, resolver=teacher_resolve)
    kernel = env.kernel(state)
    teacher = compile_record_program(
        TEACHER_PROGRAM, catalog=pixel_catalog(), input_fields=INPUT_SCHEMA
    )
    env.app.dialog_on = {p.mrn for p in DEMOS if p.dialog}
    traces, ok = [], []
    for i, p in enumerate(DEMOS, start=1):
        record = parse_record(p.row(f"D{i}"), INPUT_SCHEMA)
        out, rec = _run_with_teacher(kernel, teacher, record, crystallizer)
        traces.append(DemoTrace(record_to_json(record, INPUT_SCHEMA), rec.events, out))
        ok.append(_same({"row_id": f"D{i}", **out}, expected(p, f"D{i}")))
    return Demos(traces, state, crystallizer.cards, ok)


class StubTransport:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0
        self.sent: list[bytes] = []

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        self.sent.append(prompt.encode("utf-8"))
        return f"```python\n{self.reply}```"


@dataclass
class Synth:
    result: Any
    transport: StubTransport
    shifter: FormatPreservingPhiShifter
    ledger: Path


@pytest.fixture(scope="module")
def synth(env: Env, demos: Demos, tmp_path_factory: pytest.TempPathFactory) -> Synth:
    ledger = tmp_path_factory.mktemp("ocr-synth") / "egress.jsonl"
    shifter = FormatPreservingPhiShifter(SHIFT_SECRET, today_ref=TODAY)
    transport = StubTransport(TEACHER_PROGRAM)
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=ledger,
        shifter=shifter,
        catalog=pixel_catalog(),
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        narration=NARRATION,
    )

    def replay(code: str, trace: DemoTrace) -> dict[str, Any]:
        st = InterruptState(table=demos.state.table, portal_origin=PORTAL)
        kernel = env.kernel(st)
        program = compile_record_program(
            code, catalog=pixel_catalog(), input_fields=INPUT_SCHEMA
        )
        name = trace.record["name"]
        row = {
            "row_id": trace.record["row_id"],
            "name": f"{name['last']}, {name['first']}",
            "mrn": trace.record["mrn"],
            "visit_date": trace.record["visit_date"],
        }
        return program(parse_record(row, INPUT_SCHEMA), kernel)

    result = synthesizer.synthesize(
        demos.traces, replay=replay, held_out_index=2, allowed_literals=SKIP
    )
    return Synth(result, transport, shifter, ledger)


# --- tests ------------------------------------------------------------------------


def test_dialog_buttons_are_10px_apart_and_read_as_two_options(
    env: Env, demos: Demos
) -> None:
    # Layout check of the fixture itself, from the browser (not the kernel).
    page = env.browser.new_page()
    env.app.dialog_on.add(DEMOS[0].mrn)
    page.goto(f"{env.base}/chart?mrn={DEMOS[0].mrn}")
    boxes = [b.bounding_box() for b in page.locator("#panel button").all()]
    page.close()
    gap = boxes[1]["x"] - boxes[0]["x"] - boxes[0]["width"]
    assert round(gap) == 10
    # The card the person saw was built from OCR words only.
    assert len(demos.cards) == 1
    assert demos.cards[0]["unresolved_slots"][0]["allowed_enum_options"] == [
        "Continue",
        "Dismiss",
    ]
    assert env.app.dialogs_shown.count("reminder") >= 1
    # The branch table matches the dialog again from OCR words.
    kernel = env.kernel(InterruptState(table=demos.state.table, portal_origin=PORTAL))
    env.app.dialog_on.add(DEMOS[0].mrn)
    kernel.goto(f"/chart?mrn={DEMOS[0].mrn}")
    snap = kernel.probe_modal()
    assert snap is not None and snap.options == ["Continue", "Dismiss"]
    assert kernel.clear_interrupts() == 1
    assert kernel.probe_modal() is None


def test_demonstrations_run_on_pixels_only(env: Env, demos: Demos) -> None:
    assert demos.ok == [True, True, True]
    assert all(s.screenshots > 0 for s in env.screens)
    assert all(not s.page.blocked for s in env.screens)


def test_the_playwright_screen_counts_every_page_load(env: Env) -> None:
    kernel = env.kernel(InterruptState(table=LivingBranchTable(), portal_origin=PORTAL))
    first = kernel.screen.generation()
    assert first > 0
    kernel.goto(f"/chart?mrn={DEMOS[1].mrn}")
    second = kernel.screen.generation()
    assert second > first
    # A page load back to the same address is still a new document.
    kernel.goto(f"/chart?mrn={DEMOS[1].mrn}")
    assert kernel.screen.generation() > second


def test_a_click_lands_on_its_control_at_device_scale_factor_two(env: Env) -> None:
    import dataclasses
    import io

    from PIL import Image

    context = env.browser.new_context(viewport=VIEWPORT, device_scale_factor=2)
    try:
        page = context.new_page()
        doc = (
            '<body style="margin:0;background:#fff">'
            '<button style="position:absolute;left:600px;top:400px;width:72px;'
            'height:28px;font:16px sans-serif" '
            'onclick="window.hits=(window.hits||0)+1">Apply</button></body>'
        )
        page.route(
            "http://dpr.example/**",
            lambda route: route.fulfill(content_type="text/html", body=doc),
        )
        # The kernel's own screen, not the test's DOM-free subclass.
        screen = pixel.PlaywrightPixelScreen(page)
        cat = pixel_catalog()
        anchors = dict(cat.anchors)
        anchors["apply"] = AnchorSpec("apply", "text:Apply", "control", "Apply")
        kernel = PixelAnchorKernel(
            screen,
            dataclasses.replace(cat, anchors=anchors),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("http://dpr.example/")
        # Captured in CSS pixels, the units the mouse clicks in.
        with Image.open(io.BytesIO(screen.screenshot())) as img:
            assert img.size == (VIEWPORT["width"], VIEWPORT["height"])
        kernel.click("apply")
        assert page.evaluate("() => window.hits || 0") == 1
    finally:
        context.close()


def test_encounter_dates_read_as_letter_o_are_recovered(demos: Demos) -> None:
    reads = [
        ev["result"]
        for t in demos.traces
        for ev in t.events
        if ev["op"] == "read_table"
    ]
    cells = [row["Admit"] for rows in reads for row in rows]
    assert any(c.startswith("O") for c in cells), cells
    assert demos.traces[0].output["admit"] == "04/14/2025"
    assert demos.traces[1].output["admit"] == "02/03/2025"


def test_zero_phi_egress_on_pixel_traces(demos: Demos, synth: Synth) -> None:
    from openadapt_kernel.egress_guard import LocalEgressGuard

    wire = [b.decode("utf-8") for b in synth.transport.sent]
    assert wire
    entries = LocalEgressGuard(synth.ledger).read_ledger()
    assert [e["payload_verbatim"] for e in entries] == wire
    assert all(e["allowed"] for e in entries)
    secrets = set()
    dates = set()
    for p in DEMOS:
        secrets |= {p.last, p.first, p.mrn, f"{p.last},{p.first}"}
        secrets |= {n.text for n in p.notes} | {o.text for o in p.orders}
        days = [n.date for n in p.notes] + [d for e in p.encounters for d in e[:2]]
        days.append(p.visit)
        for d in days:
            text = d.strftime(F)
            dates |= {text, "O" + text[1:] if text.startswith("0") else text}
    leaks = [s for s in secrets | dates for t in wire if s.casefold() in t.casefold()]
    assert leaks == []
    shifted = {str(synth.shifter.shift_date(DateParam.parse(d))) for d in dates}
    for t in wire:
        for m in DATE_RE.finditer(t):
            assert m.group(0) in shifted or m.group(0) == str(
                synth.shifter.shifted_today
            )


def test_firewall_and_leave_one_out_on_pixel_surface(
    demos: Demos, synth: Synth
) -> None:
    assert synth.result.firewall.ok
    assert synth.result.lodo_passed
    assert synth.result.held_out_index == 2
    bad = TEACHER_PROGRAM.replace("record.mrn)", f'"{DEMOS[0].mrn}")', 1)
    res = verify_record_program_ast(
        bad,
        catalog=pixel_catalog(),
        input_fields=INPUT_SCHEMA,
        tainted_literals=[DEMOS[0].mrn],
    )
    assert "tainted_demo_literal" in res.violations


def test_batch_crystallizes_once_and_signs_every_row(
    env: Env, demos: Demos, synth: Synth, tmp_path: Path
) -> None:
    table = LivingBranchTable.model_validate(demos.state.table.model_dump())
    state = InterruptState(
        table=table, portal_origin=PORTAL, history=list(demos.state.history)
    )
    halts: list[dict[str, Any]] = []

    def resolver(card: dict[str, Any]) -> Resolution:
        halts.append(card)
        return teacher_resolve(card)

    crystallizer = CrystallizationLoop(state, resolver=resolver)
    kernel = env.kernel(state)
    env.app.dialog_on = {p.mrn for p in BATCH if p.dialog}
    shown_before = list(env.app.dialogs_shown)
    key = Ed25519PrivateKey.generate()
    program = compile_record_program(
        synth.result.code, catalog=pixel_catalog(), input_fields=INPUT_SCHEMA
    )
    calls_before = synth.transport.calls
    runner = BatchQueueRunner(
        program=program,
        kernel=kernel,  # type: ignore[arg-type]
        input_schema=INPUT_SCHEMA,
        key_field="row_id",
        lease=SharedWorkLease(tmp_path / "lease.sqlite", ttl_s=10.0),
        app=PORTAL,
        output_dir=tmp_path / "out",
        signing_key=key,
        home_url="/",
        crystallizer=crystallizer,
        llm_call_counter=lambda: synth.transport.calls,
        known_phi_values=phi_values,
    )
    worklist = tmp_path / "worklist.csv"
    rows = [p.row(f"R{i}") for i, p in enumerate(BATCH, start=1)]
    worklist.write_text(
        "row_id,name,mrn,visit_date\n"
        + "".join(
            f'{r["row_id"]},"{r["name"]}",{r["mrn"]},{r["visit_date"]}\n' for r in rows
        )
    )
    report = runner.run(read_worklist(worklist))
    produced = assemble_output(tmp_path / "out", [r["row_id"] for r in rows])
    got = [json.loads(line) for line in produced.splitlines()]
    want = [expected(p, f"R{i}") for i, p in enumerate(BATCH, start=1)]
    assert [o.status for o in report.outcomes] == ["OK"] * len(BATCH)
    assert all(_same(g, w) for g, w in zip(got, want, strict=True)), got
    assert report.crystallizations == 1
    assert len(halts) == 1
    assert halts[0]["unresolved_slots"][0]["allowed_enum_options"] == [
        "Acknowledge",
        "Dismiss",
    ]
    assert env.app.dialogs_shown[len(shown_before) :] == ["alert"]
    assert synth.transport.calls == calls_before
    assert crystallizer.regression_failures() == 0
    receipts = [
        json.loads(p.read_text()) for p in sorted((tmp_path / "out/receipts").iterdir())
    ]
    assert len(receipts) == len(BATCH)
    assert all(verify_wrap_receipt(r, public_key=key.public_key()) for r in receipts)
    assert all(not s.page.blocked for s in env.screens)


def test_one_ocr_box_over_two_buttons_is_cut_at_their_borders() -> None:
    import io

    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image, ImageDraw

    from openadapt.demo_synthesis_pixel import control_pieces, inside_control

    img = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(img)
    # Two bordered buttons whose borders are 10 px apart, and plain text.
    draw.rectangle((40, 60, 120, 96), fill=(242, 242, 242), outline=(119, 119, 119))
    draw.rectangle((131, 60, 211, 96), fill=(242, 242, 242), outline=(119, 119, 119))
    draw.text((62, 70), "Yes", fill=(20, 20, 20))
    draw.text((156, 70), "No", fill=(20, 20, 20))
    draw.text((40, 20), "Save the changes?", fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()
    merged = OcrWord(text="Yes No", x=58, y=68, width=120, height=16)
    pieces = control_pieces(png, merged)
    assert len(pieces) == 2
    assert pieces[0][1] <= 121 and pieces[1][0] >= 130
    assert inside_control(png, OcrWord(text="Yes", x=60, y=70, width=24, height=14))
    assert not inside_control(
        png, OcrWord(text="Save the changes?", x=40, y=20, width=110, height=14)
    )


def test_error_message_read_from_pixels_stops_the_step() -> None:
    import dataclasses
    import io

    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (400, 200), "white").save(buf, format="PNG")
    png = buf.getvalue()

    class StillScreen:
        def screenshot(self) -> bytes:
            return png

        def wait(self, seconds: float) -> None:
            pass

        def origin(self) -> str:
            return "http://127.0.0.1:1"

        def generation(self) -> int:
            return 1

    words = [
        OcrWord(text="Patient Lookup", x=20, y=16, width=140, height=22),
        OcrWord(text="Error: the save failed", x=20, y=120, width=200, height=22),
    ]
    catalog = dataclasses.replace(pixel_catalog(), error_selector="region:0,100,400,60")
    kernel = PixelAnchorKernel(
        StillScreen(),  # type: ignore[arg-type]
        catalog,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: words,
        origin="http://127.0.0.1:1",
    )
    with pytest.raises(Escalation) as exc:
        kernel.is_visible("lookup_title")
    assert exc.value.code == "ERROR_BANNER"
    assert kernel.rejections == 1


class _FakeScreen:
    """A screen whose pixels and origin a test sets directly."""

    def __init__(self, *, changing: bool = False) -> None:
        import io

        from PIL import Image

        self.changing = changing
        self.shots = 0
        self.at = "http://127.0.0.1:1"
        self.gen = 1
        #: Where ``open`` lands, and generations a capture or a click adds.
        self.lands = ""
        self.gen_per_shot = 0
        self.gen_per_click = 0
        self.opened: list[str] = []
        self.clicks: list[tuple[int, int]] = []
        self.keys: list[str] = []
        self.typed: list[str] = []
        buf = io.BytesIO()
        Image.new("RGB", (400, 200), "white").save(buf, format="PNG")
        self.png = buf.getvalue()

    def screenshot(self) -> bytes:
        self.shots += 1
        # Away and back to the same origin while the capture is taken.
        self.gen += self.gen_per_shot
        # A changing screen differs on every capture (a trailing counter).
        return self.png + self.shots.to_bytes(4, "big") if self.changing else self.png

    def open(self, target: str) -> None:
        self.opened.append(target)
        self.at = self.lands or self.at
        self.gen += 1

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))
        self.gen += self.gen_per_click

    def move(self, x: int, y: int) -> None:
        pass

    def click_in_place(self, x: int, y: int) -> None:
        # Its pointer has no hover: pressing where it rests is a click there.
        self.click(x, y)

    def press(self, key: str) -> None:
        self.keys.append(key)

    def type_text(self, text: str) -> None:
        self.typed.append(text)

    def wait(self, seconds: float) -> None:
        pass

    def origin(self) -> str:
        return self.at

    def generation(self) -> int:
        return self.gen


def _fake_kernel(
    screen: _FakeScreen,
    catalog: AnchorCatalog,
    *,
    words: list[Any] | None = None,
    origin: str | None = "http://127.0.0.1:1",
) -> PixelAnchorKernel:
    from openadapt_flow.pixel_prepare_card import OcrWord

    if words is None:
        words = [OcrWord(text="Patient Lookup", x=20, y=16, width=140, height=22)]
    return PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        catalog,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: list(words),
        origin=origin,
    )


def test_a_catalog_whose_error_message_cannot_be_read_is_refused() -> None:
    import dataclasses

    from openadapt.demo_synthesis import DEFAULT_ERROR_SELECTOR

    catalog = dataclasses.replace(
        pixel_catalog(), error_selector=DEFAULT_ERROR_SELECTOR
    )
    with pytest.raises(ValueError, match="error_selector"):
        _fake_kernel(_FakeScreen(), catalog)


def test_a_catalog_with_a_committing_control_is_refused() -> None:
    import dataclasses

    cat = pixel_catalog()
    anchors = dict(cat.anchors)
    anchors["open_chart"] = dataclasses.replace(anchors["open_chart"], commits=True)
    with pytest.raises(ValueError, match="confirm a write"):
        _fake_kernel(_FakeScreen(), dataclasses.replace(cat, anchors=anchors))


def test_a_screen_that_never_stops_changing_escalates() -> None:
    screen = _FakeScreen(changing=True)
    kernel = _fake_kernel(screen, pixel_catalog())
    with pytest.raises(Escalation) as exc:
        kernel.settle()
    assert exc.value.code == "UNSETTLED"
    assert screen.shots == kernel.settle_polls + 1


def test_nothing_is_read_or_captured_off_the_bound_origin() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    assert kernel.is_visible("lookup_title")
    screen.at = "http://elsewhere.example"
    shots = screen.shots
    for act in (
        lambda: kernel.is_visible("lookup_title"),
        kernel.probe_modal,
        kernel.screenshot,
    ):
        with pytest.raises(Escalation) as exc:
            act()
        assert exc.value.code == "CROSS_ORIGIN"
    assert screen.shots == shots
    assert not kernel.on_origin()


# --- origin pinned before the first open -------------------------------------------


def test_a_relative_first_target_needs_an_explicit_origin() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog(), origin=None)
    with pytest.raises(ValueError, match="origin="):
        kernel.goto("/")
    assert screen.opened == [] and kernel.bound_origin is None
    with pytest.raises(ValueError, match="not on the given origin"):
        kernel.goto("http://127.0.0.1:1/", origin="http://127.0.0.1:2")
    with pytest.raises(ValueError, match="scheme://host"):
        kernel.goto("/", origin="http://127.0.0.1:1/home")
    with pytest.raises(ValueError, match="needs a scheme"):
        kernel.goto("//127.0.0.1:1/")
    assert screen.opened == []
    kernel.goto("/", origin="http://127.0.0.1:1")
    assert kernel.bound_origin == "http://127.0.0.1:1"
    assert screen.opened == ["http://127.0.0.1:1/"]


def test_the_origin_is_pinned_from_the_target_not_from_where_the_screen_lands() -> None:
    screen = _FakeScreen()
    screen.lands = "http://attacker.example"
    kernel = _fake_kernel(screen, pixel_catalog(), origin=None)
    with pytest.raises(Escalation) as exc:
        kernel.goto("http://127.0.0.1:1/")
    assert exc.value.code == "CROSS_ORIGIN"
    # The redirect target was never adopted as the authorized origin.
    assert kernel.bound_origin == "http://127.0.0.1:1"
    assert not kernel.on_origin()


def test_a_bound_kernel_never_opens_a_foreign_target() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    for target, origin in (
        ("http://elsewhere.example/", None),
        ("/", "http://elsewhere.example"),
    ):
        with pytest.raises(Escalation) as exc:
            kernel.goto(target, origin=origin)
        assert exc.value.code == "CROSS_ORIGIN"
    assert screen.opened == []
    # A relative target (recovering home) stays on the bound origin.
    kernel.goto("/")
    assert screen.opened == ["http://127.0.0.1:1/"]


class _FakePage:
    """The few Playwright page calls PlaywrightPixelScreen makes, recorded."""

    def __init__(self, png: bytes) -> None:
        self.main_frame = object()
        #: No child frames: the frame checks find nothing to refuse.
        self.frames: list[Any] = []
        self.url = "about:blank"
        self.png = png
        self.visited: list[str] = []
        self.keys: list[str] = []
        #: Navigate the main frame after this many keys (0: never).
        self.navigate_after_keys = 0
        #: Navigate the main frame while the input-origin check runs.
        self.navigate_on_check = False
        self._handlers: list[Any] = []
        self.keyboard = self
        self.mouse = self

    def on(self, event: str, handler: Any) -> None:
        assert event == "framenavigated"
        self._handlers.append(handler)

    def _navigated(self) -> None:
        for handler in self._handlers:
            handler(self.main_frame)

    def goto(self, url: str) -> None:
        self.visited.append(url)
        self.url = url
        self._navigated()

    def screenshot(self, **kw: Any) -> bytes:
        return self.png

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def evaluate(self, script: str, *args: Any) -> Any:
        # Only the input-origin check: no frames here, input stays on the page.
        assert script == pixel.INPUT_ORIGIN_JS
        if self.navigate_on_check:
            # Delivered only now, while Python waits on Playwright.
            self.navigate_on_check = False
            self._navigated()
        return True

    def click(self, x: int, y: int) -> None:
        pass

    def press(self, key: str) -> None:
        self.keys.append(key)

    def type(self, text: str) -> None:
        self.keys.append(text)
        if len(self.keys) == self.navigate_after_keys:
            self._navigated()


class _SpoofingSrcdocFrame:
    """An about:srcdoc frame whose script claims the page's origin."""

    url = "about:srcdoc"
    parent_frame = object()

    def is_detached(self) -> bool:
        return False

    def evaluate(self, script: str, *args: Any) -> Any:
        return False if "hasFocus" in script else "http://127.0.0.1:1"

    def frame_element(self) -> Any:
        return self

    def bounding_box(self) -> dict[str, float]:
        return {"x": 0, "y": 0, "width": 50, "height": 50}


def test_without_devtools_a_frame_with_no_origin_of_its_own_is_foreign() -> None:
    # A page with no DevTools session (another browser): the frame's word
    # for its origin and focus is never taken.
    page = _FakePage(_FakeScreen().png)
    page.url = "http://127.0.0.1:1/"
    page.frames = [_SpoofingSrcdocFrame()]
    screen = pixel.PlaywrightPixelScreen(page)
    for send in (lambda: screen.click(10, 10), lambda: screen.press("x")):
        with pytest.raises(Escalation) as exc:
            send()
        assert exc.value.code == "CROSS_ORIGIN"
    assert page.keys == []
    # Outside the frame's box, a click is the page's own.
    screen.click(200, 200)


class _SameAddressFrame(_SpoofingSrcdocFrame):
    """A frame at the page's own address, which a sandbox can still make
    an opaque origin: its address proves nothing about its origin."""

    url = "https://127.0.0.1:1/form"


def test_without_devtools_a_frame_at_the_pages_address_is_unverifiable() -> None:
    page = _FakePage(_FakeScreen().png)
    page.url = "https://127.0.0.1:1/"
    page.frames = [_SameAddressFrame()]
    screen = pixel.PlaywrightPixelScreen(page)
    for send in (lambda: screen.click(10, 10), lambda: screen.press("x")):
        with pytest.raises(Escalation) as exc:
            send()
        assert exc.value.code == "CROSS_ORIGIN"
    assert page.keys == []
    # Outside the frame's box, a click is the page's own.
    screen.click(200, 200)


def test_a_relative_target_is_resolved_once_against_the_bound_origin() -> None:
    # The screen's own base is another origin: the relative target must
    # reach page.goto already resolved against the bound origin.
    page = _FakePage(_FakeScreen().png)
    screen = pixel.PlaywrightPixelScreen(page, base="http://foreign.example")
    kernel = _fake_kernel(screen, pixel_catalog())  # type: ignore[arg-type]
    kernel.goto("/home")
    kernel.goto("chart?mrn=1")
    assert page.visited == [
        "http://127.0.0.1:1/home",
        "http://127.0.0.1:1/chart?mrn=1",
    ]
    assert all(url.startswith("http://127.0.0.1:1/") for url in page.visited)


# --- one document per capture and per typed value ----------------------------------


def test_a_capture_across_a_redirect_away_and_back_is_refused() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    assert kernel.screenshot()
    # Same origin before and after, but another document in between.
    screen.gen_per_shot = 2
    for act in (kernel.screenshot, lambda: kernel.read_text("lookup_title")):
        with pytest.raises(Escalation) as exc:
            act()
        assert exc.value.code == "NAVIGATED"


def test_a_screen_off_the_bound_origin_never_settles() -> None:
    # Two identical captures of a foreign screen are not a settled screen.
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    screen.at = "http://elsewhere.example"
    with pytest.raises(Escalation) as exc:
        kernel.settle()
    assert exc.value.code == "CROSS_ORIGIN"
    assert screen.shots == 0
    # Nor one that leaves the origin during a capture.
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    real_shot = screen.screenshot

    def shot_then_leave() -> bytes:
        png = real_shot()
        screen.at = "http://elsewhere.example"
        return png

    screen.screenshot = shot_then_leave  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        kernel.settle()
    assert exc.value.code == "CROSS_ORIGIN"
    assert screen.shots == 1


def test_a_screen_that_keeps_navigating_never_settles() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    screen.gen_per_shot = 1
    with pytest.raises(Escalation) as exc:
        kernel.settle()
    assert exc.value.code == "UNSETTLED"


def test_text_is_typed_only_into_the_document_the_field_was_clicked_in() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    kernel.fill("mrn_field", "4471029")
    assert screen.typed == ["4471029"] and len(screen.clicks) == 1
    # The focus click navigates: halt before a key is sent.
    screen.gen_per_click = 1
    with pytest.raises(Escalation) as exc:
        kernel.fill("mrn_field", "5820316")
    assert exc.value.code == "NAVIGATED"
    assert screen.typed == ["4471029"] and screen.keys == ["ControlOrMeta+A"]
    # So does a focus click that leaves the origin.
    screen.gen_per_click = 0
    real_click = screen.click

    def click_away(x: int, y: int) -> None:
        real_click(x, y)
        screen.at = "http://elsewhere.example"

    screen.click = click_away  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        kernel.fill("mrn_field", "5820316")
    assert exc.value.code == "CROSS_ORIGIN"
    assert screen.typed == ["4471029"]


def test_a_page_that_navigates_while_typing_halts() -> None:
    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    real_type = screen.type_text

    def type_then_navigate(text: str) -> None:
        real_type(text)
        screen.gen += 1

    screen.type_text = type_then_navigate  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        kernel.fill("mrn_field", "4471029")
    assert exc.value.code == "NAVIGATED"
    # The Playwright screen types one key at a time and sends no key after
    # the page changes under it.
    page = _FakePage(_FakeScreen().png)
    page.navigate_after_keys = 3
    pw_screen = pixel.PlaywrightPixelScreen(page, base="http://127.0.0.1:1")
    with pytest.raises(Escalation) as exc:
        pw_screen.type_text("4471029")
    assert exc.value.code == "NAVIGATED"
    assert page.keys == ["4", "4", "7"]


@pytest.mark.parametrize("pass_generation", [False, True])
@pytest.mark.parametrize("send", ["type", "press"])
def test_a_navigation_delivered_during_the_key_origin_check_sends_no_key(
    send: str, pass_generation: bool
) -> None:
    page = _FakePage(_FakeScreen().png)
    pw_screen = pixel.PlaywrightPixelScreen(page, base="http://127.0.0.1:1")
    gen = pw_screen.generation() if pass_generation else None
    # The navigation reaches Python only while the origin check yields.
    page.navigate_on_check = True
    with pytest.raises(Escalation) as exc:
        if send == "type":
            pw_screen.type_text("abc", expected_generation=gen)
        else:
            pw_screen.press("x", expected_generation=gen)
    assert exc.value.code == "NAVIGATED"
    assert page.keys == []


def test_fill_types_only_into_the_document_it_checked() -> None:
    class Screen(_FakeScreen):
        def __init__(self) -> None:
            super().__init__()
            self.key_gens: list[int | None] = []

        def press(self, key: str, expected_generation: int | None = None) -> None:
            self.key_gens.append(expected_generation)
            super().press(key)

        def type_text(self, text: str, expected_generation: int | None = None) -> None:
            self.key_gens.append(expected_generation)
            super().type_text(text)

    screen = Screen()
    kernel = _fake_kernel(screen, pixel_catalog())
    kernel.fill("mrn_field", "4471029")
    # The select-all and the typing both carry the document fill checked.
    assert screen.key_gens == [screen.gen, screen.gen]
    assert screen.typed == ["4471029"]


# --- identity headers keep whole identifiers ---------------------------------------


@pytest.mark.parametrize(
    ("header", "matches"),
    [
        ("HARTWELL,MARENMRN123", True),  # label run into the number
        ("HARTWELL,MAREN MRN 123", True),
        ("HARTWELL,MARENMRN123A", False),  # 123A is another record
        ("HARTWELL,MAREN 123A", False),
        ("HARTWELL,MARENMRN1234", False),
    ],
)
def test_ocr_identity_never_splits_digits_from_the_letters_after_them(
    header: str, matches: bool
) -> None:
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import (
        _PixelListDetailPager,
        _PixelPager,
        ocr_word_breaks,
    )

    assert ocr_word_breaks("123A") == "123A"
    words = [
        OcrWord(text=header, x=20, y=16, width=400, height=22),
        # The list's empty marker: only a declared marker ends a list empty.
        OcrWord(text="No notes", x=20, y=100, width=90, height=22),
    ]
    cat = pixel_catalog()
    marker = AnchorSpec("no_notes", "text:No notes", "control", "No notes yet")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "no_notes": marker})
    kernel = _fake_kernel(_FakeScreen(), cat, words=words)
    anchors = {
        "item_anchor": "note_item",
        "identity_anchor": "chart_header",
        "detail_identity_anchor": "chart_header",
        "empty_anchor": "no_notes",
    }
    identity = {"last": "Hartwell", "mrn": "123"}
    pager = _PixelPager(kernel, **anchors)
    if matches:
        assert collect_paginated(pager, identity=identity, settle_s=0) == []
    else:
        with pytest.raises(Escalation) as exc:
            collect_paginated(pager, identity=identity, settle_s=0)
        assert exc.value.code == "WRONG_RECORD"
    detail = _PixelListDetailPager(kernel, **anchors)
    assert _identity_matches(detail.detail_identity_text(), identity) is matches


@pytest.mark.parametrize(
    ("header", "mrn", "labels", "matches"),
    [
        ("HARTWELL,MAREN A123", "123", ("MRN",), False),  # A123 is not 123
        ("HARTWELL,MAREN A123", "A123", ("MRN",), True),
        ("HARTWELL,MAREN 123A", "123", ("MRN",), False),
        ("HARTWELL,MARENMRNA123", "123", ("MRN",), False),
        ("HARTWELL,MARENMRN4471029", "4471029", ("MRN",), True),
        # Without the declared label nothing is split.
        ("HARTWELL,MARENMRN4471029", "4471029", (), False),
    ],
)
def test_identity_splits_only_after_a_declared_label(
    header: str, mrn: str, labels: tuple[str, ...], matches: bool
) -> None:
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelPager, ocr_word_breaks

    assert ocr_word_breaks("A123", ("MRN",)) == "A123"
    assert ocr_word_breaks("123A", ("MRN",)) == "123A"
    cat = pixel_catalog()
    anchors = dict(cat.anchors)
    anchors["chart_header"] = dataclasses.replace(
        anchors["chart_header"], identity_labels=labels
    )
    cat = dataclasses.replace(cat, anchors=anchors)
    words = [OcrWord(text=header, x=20, y=16, width=400, height=22)]
    kernel = _fake_kernel(_FakeScreen(), cat, words=words)
    pager = _PixelPager(kernel, identity_anchor="chart_header")
    identity = {"last": "Hartwell", "mrn": mrn}
    assert _identity_matches(pager.identity_text(), identity) is matches


@pytest.mark.parametrize(
    ("header", "identity", "matches"),
    [
        # "MRN" inside the identifier A12MRN345 is not the label: 345 is not
        # shown, with or without a separate "MRN" in the header.
        ("SYNTH MRN A12MRN345", {"last": "SYNTH", "mrn": "345"}, False),
        ("SYNTH A12MRN345", {"last": "SYNTH", "mrn": "345"}, False),
        ("SYNTH MRN A12MRN345", {"last": "SYNTH", "mrn": "A12MRN345"}, True),
        # The label twice, both run in: which one is the label cannot be told.
        ("SYNTH MRNA12XMRN345", {"last": "SYNTH", "mrn": "345"}, False),
        ("SYNTH MRNA12XMRN345", {"last": "SYNTH", "mrn": "A12X"}, False),
        # The label run into the name before it and the value after it.
        (
            "HARTWELL,MARENMRN4471029",
            {"last": "HARTWELL", "first": "MAREN", "mrn": "4471029"},
            True,
        ),
        ("HARTWELL,MAREN MRN4471029", {"last": "HARTWELL", "mrn": "4471029"}, True),
    ],
)
def test_a_declared_label_inside_an_identifier_is_never_split(
    header: str, identity: dict[str, str], matches: bool
) -> None:
    from openadapt.demo_synthesis_pixel import ocr_word_breaks

    labels = ("MRN",)
    assert ocr_word_breaks("A12MRN345", labels) == "A12MRN345"
    assert ocr_word_breaks("SYNTH MRN A12MRN345", labels) == "SYNTH MRN A12MRN345"
    assert ocr_word_breaks("MARENMRN4471029", labels) == "MAREN MRN 4471029"
    assert ocr_word_breaks("SYNTH MRNA12XMRN345", labels) == "SYNTH MRNA12XMRN345"
    assert ocr_word_breaks("SYNTH mrnA12XMRN345", labels) == "SYNTH mrnA12XMRN345"
    text = ocr_word_breaks(header, labels)
    assert _identity_matches(text, identity) is matches


def test_identity_labels_round_trip_through_catalog_json() -> None:
    cat = pixel_catalog()
    data = cat.to_json()
    header = next(a for a in data["anchors"] if a["anchor_id"] == "chart_header")
    assert header["identity_labels"] == ["MRN"]
    # Anchors with no labels keep their JSON exactly as before.
    title = next(a for a in data["anchors"] if a["anchor_id"] == "lookup_title")
    assert "identity_labels" not in title
    back = AnchorCatalog.from_json(data)
    assert back.spec("chart_header").identity_labels == ("MRN",)
    assert back.spec("lookup_title").identity_labels == ()


# --- a dialog answer is clicked only on the approved dialog ------------------------


def _dialog_png(
    buttons: list[tuple[str, int]], prompt: str = "Save the changes?"
) -> bytes:
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (900, 600), (60, 60, 60))  # the page, dimmed
    draw = ImageDraw.Draw(img)
    draw.rectangle((250, 200, 650, 400), fill=(255, 255, 255))
    draw.text((380, 250), prompt, fill=(20, 20, 20))
    for label, x in buttons:
        draw.rectangle((x, 320, x + 110, 360), fill=(242, 242, 242), outline=(119,) * 3)
        draw.text((x + 25, 333), label, fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _dialog_words(prompt: str, buttons: list[tuple[str, int]]) -> list[Any]:
    from openadapt_flow.pixel_prepare_card import OcrWord

    words = [OcrWord(text=prompt, x=380, y=248, width=110, height=16)]
    for label, x in buttons:
        words.append(OcrWord(text=label, x=x + 22, y=330, width=60, height=16))
    return words


def _dialog_kernel(
    buttons: list[tuple[str, int]],
) -> tuple[PixelAnchorKernel, _FakeScreen, list[Any]]:
    screen = _FakeScreen()
    screen.png = _dialog_png(buttons)
    words = _dialog_words("Save the changes?", buttons)
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    return kernel, screen, words


TWO_BUTTONS = [("Continue", 300), ("Dismiss", 480)]


def test_the_approved_dialog_is_answered_on_its_one_matching_control() -> None:
    kernel, screen, _words = _dialog_kernel(TWO_BUTTONS)
    snap = kernel.probe_modal()
    assert snap is not None and snap.options == ["Continue", "Dismiss"]
    kernel.choose_modal_option("Continue")
    assert screen.clicks == [(352, 338)]
    # The approval is used once: a second answer needs a fresh probe.
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "OPTION_MISSING"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("prompt", "DIALOG_CHANGED"),  # same buttons, another question
        ("options", "DIALOG_CHANGED"),  # same question, another button
        ("closed", "OPTION_MISSING"),
    ],
)
def test_a_dialog_replaced_after_approval_is_not_answered(
    change: str, code: str
) -> None:
    kernel, screen, words = _dialog_kernel(TWO_BUTTONS)
    assert kernel.probe_modal() is not None
    if change == "prompt":
        screen.png = _dialog_png(TWO_BUTTONS, "Delete the chart?")
        words[:] = _dialog_words("Delete the chart?", TWO_BUTTONS)
    elif change == "options":
        swapped = [("Continue", 300), ("Discard", 480)]
        screen.png = _dialog_png(swapped)
        words[:] = _dialog_words("Save the changes?", swapped)
    else:
        screen.png = _FakeScreen().png
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == code
    assert screen.clicks == []


def test_a_dialog_prompt_keeps_its_decimal_point_and_digits() -> None:
    def kernel_for(prompt: str) -> tuple[PixelAnchorKernel, _FakeScreen, list[Any]]:
        screen = _FakeScreen()
        screen.png = _dialog_png(TWO_BUTTONS, prompt)
        words = _dialog_words(prompt, TWO_BUTTONS)
        return _fake_kernel(screen, pixel_catalog(), words=words), screen, words

    kernel, screen, words = kernel_for("Confirm 1.25 mg?")
    assert kernel.probe_modal() is not None
    screen.png = _dialog_png(TWO_BUTTONS, "Confirm 125 mg?")
    words[:] = _dialog_words("Confirm 125 mg?", TWO_BUTTONS)
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "DIALOG_CHANGED"
    assert screen.clicks == []
    # Only spacing may differ between the approved and the current prompt.
    kernel, screen, words = kernel_for("Confirm 1.25 mg?")
    assert kernel.probe_modal() is not None
    words[:] = _dialog_words("Confirm  1.25   mg?", TWO_BUTTONS)
    kernel.choose_modal_option("Continue")
    assert screen.clicks == [(352, 338)]


def test_a_dialog_prompt_keeps_its_case() -> None:
    screen = _FakeScreen()
    screen.png = _dialog_png(TWO_BUTTONS, "Confirm record aB12?")
    words = _dialog_words("Confirm record aB12?", TWO_BUTTONS)
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    assert kernel.probe_modal() is not None
    # Another record whose identifier differs only in case.
    screen.png = _dialog_png(TWO_BUTTONS, "Confirm record Ab12?")
    words[:] = _dialog_words("Confirm record Ab12?", TWO_BUTTONS)
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "DIALOG_CHANGED"
    assert screen.clicks == []


def test_an_unselected_option_changed_after_approval_is_not_answered() -> None:
    # Both addresses redact to the same PrepareCard option, so only the raw
    # labels, kept in memory, tell the two dialogs apart.
    first = [("alice@example.com", 270), ("Dismiss", 480)]
    second = [("bob@example.com", 270), ("Dismiss", 480)]
    screen = _FakeScreen()
    screen.png = _dialog_png(first)
    words = _dialog_words("Save the changes?", first)
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    snap = kernel.probe_modal()
    assert snap is not None and "alice@example.com" not in snap.options
    screen.png = _dialog_png(second)
    words[:] = _dialog_words("Save the changes?", second)
    assert kernel._read_dialog(screen.png).options == snap.options
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Dismiss")
    assert exc.value.code == "DIALOG_CHANGED"
    assert screen.clicks == []
    # Unchanged, the same dialog is answered.
    screen.png = _dialog_png(first)
    words[:] = _dialog_words("Save the changes?", first)
    assert kernel.probe_modal() is not None
    kernel.choose_modal_option("Dismiss")
    assert len(screen.clicks) == 1


def test_a_label_on_two_controls_is_never_clicked() -> None:
    dup = [("Continue", 270), ("Continue", 400), ("Dismiss", 530)]
    kernel, screen, words = _dialog_kernel(TWO_BUTTONS)
    assert kernel.probe_modal() is not None
    # The approved dialog grows a second control with the approved label.
    screen.png = _dialog_png(dup)
    words[:] = _dialog_words("Save the changes?", dup)
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code in ("DIALOG_CHANGED", "OPTION_AMBIGUOUS")
    assert screen.clicks == []
    # Approved with the duplicate already on screen: still never clicked.
    kernel, screen, _words = _dialog_kernel(dup)
    assert kernel.probe_modal() is not None
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "OPTION_AMBIGUOUS"
    assert screen.clicks == []


def test_a_dialog_option_whose_label_swaps_as_the_pointer_comes_is_not_pressed() -> (
    None
):
    # Continue and Dismiss trade labels on pointerenter: the press would land
    # on Dismiss, so nothing is pressed.
    kernel, screen, words = _dialog_kernel(TWO_BUTTONS)
    assert kernel.probe_modal() is not None
    swapped = [("Dismiss", 300), ("Continue", 480)]

    def move(x: int, y: int) -> None:
        screen.png = _dialog_png(swapped)
        words[:] = _dialog_words("Save the changes?", swapped)

    screen.move = move  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "STALE_PAGE"
    assert screen.clicks == []


def test_a_dialog_option_is_not_pressed_once_an_error_shows_on_hover() -> None:
    # Codex R31: the pointer's arrival on Continue brings up an error in the
    # catalog's error strip, outside the dialog: nothing is pressed.
    from openadapt_flow.pixel_prepare_card import OcrWord

    kernel, screen, words = _dialog_kernel(TWO_BUTTONS)
    assert kernel.probe_modal() is not None

    def move(x: int, y: int) -> None:
        screen.png = _dialog_png(TWO_BUTTONS, prompt="Save the changes?!")
        words.append(OcrWord(text="Error", x=20, y=560, width=60, height=16))

    screen.move = move  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "ERROR_BANNER"
    assert screen.clicks == []


def test_an_answer_without_a_probed_dialog_is_refused() -> None:
    kernel, screen, _words = _dialog_kernel(TWO_BUTTONS)
    with pytest.raises(Escalation) as exc:
        kernel.choose_modal_option("Continue")
    assert exc.value.code == "OPTION_MISSING"
    assert screen.clicks == []


# --- text anchors keep their digits and match one control -------------------------


def _anchor_kernel(
    words: list[Any], selector: str
) -> tuple[PixelAnchorKernel, _FakeScreen]:
    import dataclasses

    cat = pixel_catalog()
    spec = AnchorSpec("dose", selector, "control", "Dose button")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "dose": spec})
    screen = _FakeScreen()
    return _fake_kernel(screen, cat, words=words), screen


@pytest.mark.parametrize("shown", ["125 mg", "1 25 mg", "1,25 mg", "1.25mg"])
def test_a_text_anchor_never_clicks_another_number(shown: str) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    words = [OcrWord(text=shown, x=40, y=40, width=80, height=20)]
    kernel, screen = _anchor_kernel(words, "text:1.25 mg")
    with pytest.raises(Escalation) as exc:
        kernel.click("dose")
    assert exc.value.code == "UNKNOWN_ANCHOR"
    assert screen.clicks == []


def test_a_text_anchor_ignores_only_case_and_spacing_between_words() -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    words = [OcrWord(text="GIVEDOSE  1.25 MG", x=40, y=40, width=80, height=20)]
    kernel, screen = _anchor_kernel(words, "text:Give dose 1.25 mg")
    kernel.click("dose")
    assert screen.clicks == [(80, 50)]


def test_a_text_anchor_on_two_controls_is_never_clicked() -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    words = [
        OcrWord(text="1.25 mg", x=40, y=40, width=80, height=20),
        OcrWord(text="1.25 mg", x=40, y=120, width=80, height=20),
    ]
    kernel, screen = _anchor_kernel(words, "text:1.25 mg")
    with pytest.raises(Escalation) as exc:
        kernel.click("dose")
    assert exc.value.code == "ANCHOR_AMBIGUOUS"
    assert screen.clicks == []


# --- a list page digest keeps row order and punctuation ---------------------------


def test_a_page_digest_changes_when_rows_swap_or_lose_a_decimal_point() -> None:
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    cat = pixel_catalog()
    rows = AnchorSpec("doses", "rows:0,0,400,200", "control", "Dose rows")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "doses": rows})

    def digest(texts: list[str]) -> str:
        words = [
            OcrWord(text=t, x=40, y=40 + 40 * i, width=80, height=20)
            for i, t in enumerate(texts)
        ]
        kernel = _fake_kernel(_FakeScreen(), cat, words=words)
        return _PixelListDetailPager(kernel, item_anchor="doses").page_digest()

    first = digest(["1.25 mg", "125 mg"])
    assert first == digest(["1.25  mg", "125 mg"])  # only spacing is normalized
    assert first != digest(["125 mg", "1.25 mg"])  # rows swapped
    assert first != digest(["125 mg", "125 mg"])  # a decimal point lost
    assert first != digest(["1.25 mg 125 mg"])  # two rows read as one


class _TwinNotesScreen(_FakeScreen):
    """Two notes alike in date, status and body; Copy brings up note 2.

    Only the position label in the note's region tells them apart. With
    ``copy_hides`` Copy sits in the note's region and is gone once clicked,
    and the note stays: a control, not the note, changed.
    """

    def __init__(self, *, copy_hides: bool) -> None:
        import io

        from PIL import Image

        super().__init__()
        self.copy_hides = copy_hides
        self.note = 1
        self.copied = False
        self.clipboard = ""
        buf = io.BytesIO()
        Image.new("RGB", (900, 600), "white").save(buf, format="PNG")
        self.base_png = buf.getvalue()

    def screenshot(self) -> bytes:
        self.shots += 1
        return self.base_png + bytes([self.note, int(self.copied)])

    def words(self) -> list[Any]:
        from openadapt_flow.pixel_prepare_card import OcrWord

        words = [
            OcrWord(text="HARTWELL,MAREN MRN 123", x=20, y=16, width=300, height=22),
            OcrWord(text="Final", x=340, y=66, width=60, height=22),
            OcrWord(text="Stable.", x=20, y=116, width=80, height=22),
            OcrWord(text="Next", x=100, y=250, width=50, height=22),
        ]
        if self.copy_hides:
            if not self.copied:
                words.append(OcrWord(text="Copy", x=760, y=66, width=50, height=22))
        else:
            label = f"Item {self.note} of 2"
            words.append(OcrWord(text=label, x=700, y=66, width=90, height=22))
            words.append(OcrWord(text="Copy", x=20, y=250, width=50, height=22))
        return words

    def click(self, x: int, y: int) -> None:
        super().click(x, y)
        copy = next(w for w in self.words() if w.text == "Copy")
        if copy.x <= x <= copy.x + copy.width and copy.y <= y <= copy.y + 22:
            self.clipboard = "Stable."
            self.copied = True
            if not self.copy_hides:
                self.note = 2

    def clipboard_write(self, text: str) -> None:
        self.clipboard = text

    def clipboard_read(self) -> str:
        return self.clipboard


@pytest.mark.parametrize("copy_hides", [False, True], ids=["position", "copy-hides"])
def test_a_twin_notes_position_label_is_part_of_its_ocr_digest(
    copy_hides: bool,
) -> None:
    import dataclasses

    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    if copy_hides:
        copy = AnchorSpec("note_copy", "text:Copy@10,60,880,100", "control", "Copy")
        cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    screen = _TwinNotesScreen(copy_hides=copy_hides)
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        cat,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: screen.words(),
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(
        kernel,
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        empty_anchor=None,
        fields={"date": "note_date", "status": "note_status"},
    )
    identity = {"last": "Hartwell", "mrn": "123"}
    if copy_hides:
        # Copy, gone once clicked, is no part of the note: one note, read.
        notes = collect_paginated(pager, identity=identity, settle_s=0)
        assert [n["text"] for n in notes] == ["Stable."]
        return
    # "Item 1 of 2" -> "Item 2 of 2" is the only sign the copy brought up
    # note 2, whose Next reads disabled: ending there returns one note of two.
    with pytest.raises(Escalation) as exc:
        collect_paginated(pager, identity=identity, settle_s=0)
    assert exc.value.code == "STALE_PAGE"
    assert screen.note == 2


class _NumberedCopyScreen(_TwinNotesScreen):
    """Two notes alike in date, status and body; a Copy control shown
    throughout in the note's region reads "Copy note 1", and pressing it
    brings up note 2 ("Copy note 2")."""

    def __init__(self) -> None:
        super().__init__(copy_hides=False)

    def words(self) -> list[Any]:
        from openadapt_flow.pixel_prepare_card import OcrWord

        label = f"Copy note {self.note}"
        return [
            OcrWord(text="HARTWELL,MAREN MRN 123", x=20, y=16, width=300, height=22),
            OcrWord(text="Final", x=340, y=66, width=60, height=22),
            OcrWord(text="Stable.", x=20, y=116, width=80, height=22),
            OcrWord(text="Next", x=100, y=250, width=50, height=22),
            OcrWord(text=label, x=700, y=66, width=120, height=22),
        ]

    def click(self, x: int, y: int) -> None:
        _FakeScreen.click(self, x, y)
        if 690 <= x <= 890 and 60 <= y <= 94:
            self.clipboard = "Stable."
            self.copied = True
            self.note = 2


def test_an_always_shown_copy_label_that_changes_is_part_of_the_ocr_digest() -> None:
    import dataclasses

    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    copy = AnchorSpec("note_copy", "region:690,60,200,34", "control", "Copy note")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    screen = _NumberedCopyScreen()
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        cat,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: screen.words(),
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(
        kernel,
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        empty_anchor=None,
        fields={"date": "note_date", "status": "note_status"},
    )
    # "Copy note 1" -> "Copy note 2", shown in both reads, is the only sign
    # the copy brought up note 2, whose Next reads disabled: ending there
    # returns one note of two.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager, identity={"last": "Hartwell", "mrn": "123"}, settle_s=0
        )
    assert exc.value.code == "STALE_PAGE"
    assert screen.note == 2


class _ToolbarCopyScreen(_NumberedCopyScreen):
    """As :class:`_NumberedCopyScreen`, its Copy control in a toolbar below
    the note's region."""

    def words(self) -> list[Any]:
        from openadapt_flow.pixel_prepare_card import OcrWord

        label = f"Copy note {self.note}"
        return [
            *super().words()[:-1],
            OcrWord(text=label, x=700, y=246, width=120, height=22),
        ]

    def click(self, x: int, y: int) -> None:
        _FakeScreen.click(self, x, y)
        if 690 <= x <= 890 and 240 <= y <= 274:
            self.clipboard = "Stable."
            self.copied = True
            self.note = 2


def test_a_toolbar_copy_label_that_changes_is_part_of_the_ocr_digest() -> None:
    import dataclasses

    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    copy = AnchorSpec("note_copy", "text:Copy note 1@690,240,200,34", "control", "")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    screen = _ToolbarCopyScreen()
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        cat,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: screen.words(),
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(
        kernel,
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        empty_anchor=None,
        fields={"date": "note_date", "status": "note_status"},
    )
    # Where "Copy note 1" was, "Copy note 2" reads once it is pressed: the
    # only sign of note 2, whose Next reads disabled.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager, identity={"last": "Hartwell", "mrn": "123"}, settle_s=0
        )
    assert exc.value.code == "STALE_PAGE"
    assert screen.note == 2


class _ToolbarCopyWordsScreen(_ToolbarCopyScreen):
    """As :class:`_ToolbarCopyScreen`, its label OCR'd as three words, the
    number at ``number_x``."""

    def __init__(self, number_x: int = 792) -> None:
        super().__init__()
        self.number_x = number_x

    def words(self) -> list[Any]:
        from openadapt_flow.pixel_prepare_card import OcrWord

        return [
            *super().words()[:-1],
            OcrWord(text="Copy", x=700, y=246, width=40, height=22),
            OcrWord(text="note", x=746, y=246, width=40, height=22),
            OcrWord(text=str(self.note), x=self.number_x, y=246, width=12, height=22),
        ]


# 825: a gap wider than a line's height, still in the control's region.
@pytest.mark.parametrize("number_x", [792, 825], ids=["close", "far"])
def test_every_word_of_a_toolbar_copy_region_is_part_of_the_ocr_digest(
    number_x: int,
) -> None:
    import dataclasses

    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    copy = AnchorSpec("note_copy", "text:Copy@690,240,200,34", "control", "")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    screen = _ToolbarCopyWordsScreen(number_x)
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        cat,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda _png: screen.words(),
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(
        kernel,
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        empty_anchor=None,
        fields={"date": "note_date", "status": "note_status"},
    )
    # Only "Copy" matches the selector; "1" turning "2" beside it, in the
    # control's region, is the only sign of note 2.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager, identity={"last": "Hartwell", "mrn": "123"}, settle_s=0
        )
    assert exc.value.code == "STALE_PAGE"
    assert screen.note == 2


#: Three notes on one page, laid out as the chart app's notes page. Next's
#: first pointerenter shows note 2; a press shows the note after the one
#: shown; note 3's Next is drawn disabled.
_HOVER_NOTES_PAGE = (
    f"<!doctype html><html><head><style>{_CSS}</style></head><body>"
    '<div class="a" style="left:20px;top:16px">Hartwell, Maren'
    "&nbsp;&nbsp;&nbsp;&nbsp;MRN 123</div>"
    '<div class="a" id="date" style="left:20px;top:70px"></div>'
    '<div class="a" style="left:340px;top:70px">Final</div>'
    '<div class="a" id="body" style="left:20px;top:120px"></div>'
    '<button class="btn" style="left:20px;top:250px" onclick="navigator.'
    "clipboard.writeText(document.getElementById('body').innerText)\">"
    "Copy</button>"
    '<button class="btn" id="next" style="left:130px;top:250px">Next</button>'
    '<span class="off" id="off" style="left:130px;top:250px" hidden>Next</span>'
    "<script>let at = 1, entered = false;"
    "const bodies = ['', 'Pressure ulcer reviewed.', 'Wound dressing changed.',"
    " 'Discharge plan agreed.'];"
    "window.show = n => { at = n;"
    " document.getElementById('date').innerText = `03/0${n}/2024`;"
    " document.getElementById('body').innerText = bodies[n];"
    " document.getElementById('next').hidden = n === 3;"
    " document.getElementById('off').hidden = n !== 3; };"
    "document.getElementById('next').onpointerenter = () => {"
    " if (!entered) { entered = true; show(2); } };"
    "document.getElementById('next').onclick = () => show(at + 1);"
    "show(1);</script></body></html>"
)


def test_an_ocr_note_that_changes_as_the_pointer_reaches_next_is_never_skipped(
    env: Env,
) -> None:
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        context.route(
            "https://pixel-notes.example/",
            lambda route: route.fulfill(
                content_type="text/html", body=_HOVER_NOTES_PAGE
            ),
        )
        page = context.new_page()
        kernel = PixelAnchorKernel(
            pixel.PlaywrightPixelScreen(page),
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("https://pixel-notes.example/")
        identity = {"last": "Hartwell", "mrn": "123"}
        # Pressing Next once the pointer is on it turns note 2 into note 3
        # unread: notes 1 and 3 come back, note 2 skipped.
        with pytest.raises(Escalation) as exc:
            kernel.collect_paginated(
                item_anchor="note_item",
                next_anchor="note_next",
                copy_anchor="note_copy",
                body_anchor="note_body",
                identity_anchor="chart_header",
                fields={"date": "note_date", "status": "note_status"},
                identity=identity,
            )
        assert exc.value.code == "STALE_PAGE"
        assert page.inner_text("#body") == "Wound dressing changed."
    finally:
        context.close()


class _ClickOnlyScreen(pixel.PlaywrightPixelScreen):
    """A screen that can click but never move the pointer alone."""

    move = None  # type: ignore[assignment]


class _ProtocolClickOnlyScreen(pixel.PixelScreen):
    """A screen declared a :class:`PixelScreen` that implements all but
    ``move``, so it inherits the protocol's empty one."""

    def __init__(self, page: Any) -> None:
        self.inner = pixel.PlaywrightPixelScreen(page)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


for _name in (
    "screenshot click type_text press clipboard_write clipboard_read wait open"
    " origin generation"
).split():
    setattr(
        _ProtocolClickOnlyScreen,
        _name,
        lambda self, *a, _n=_name, **kw: getattr(self.inner, _n)(*a, **kw),
    )


@pytest.mark.parametrize(
    "screen", [_ClickOnlyScreen, _ProtocolClickOnlyScreen], ids=["none", "inherited"]
)
def test_an_ocr_note_on_a_screen_that_cannot_hover_never_presses_next(
    env: Env, screen: Any
) -> None:
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        context.route(
            "https://pixel-notes.example/",
            lambda route: route.fulfill(
                content_type="text/html", body=_HOVER_NOTES_PAGE
            ),
        )
        page = context.new_page()
        kernel = PixelAnchorKernel(
            screen(page),
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("https://pixel-notes.example/")
        # Its click brings the pointer and presses Next in one: note 2 shows
        # and turns into note 3 unchecked, and notes 1 and 3 come back.
        with pytest.raises(Escalation) as exc:
            kernel.collect_paginated(
                item_anchor="note_item",
                next_anchor="note_next",
                copy_anchor="note_copy",
                body_anchor="note_body",
                identity_anchor="chart_header",
                fields={"date": "note_date", "status": "note_status"},
                identity={"last": "Hartwell", "mrn": "123"},
            )
        assert exc.value.code == "STALE_PAGE"
        assert page.inner_text("#body") == "Pressure ulcer reviewed."
    finally:
        context.close()


#: As :data:`_HOVER_NOTES_PAGE`, but the pointer first reaching Copy brings
#: up note 2; ``window.copies`` counts presses of Copy.
_COPY_HOVER_NOTES_PAGE = _HOVER_NOTES_PAGE.replace(
    '<button class="btn" style="left:20px;top:250px" onclick="',
    '<button class="btn" id="copy" style="left:20px;top:250px" onclick="'
    "window.copies++;",
).replace(
    "document.getElementById('next').onpointerenter",
    "window.copies = 0; document.getElementById('copy').onpointerenter",
)


def test_an_ocr_note_that_changes_as_the_pointer_reaches_copy_is_never_copied(
    env: Env,
) -> None:
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        context.route(
            "https://pixel-notes.example/",
            lambda route: route.fulfill(
                content_type="text/html", body=_COPY_HOVER_NOTES_PAGE
            ),
        )
        page = context.new_page()
        kernel = PixelAnchorKernel(
            pixel.PlaywrightPixelScreen(page),
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("https://pixel-notes.example/")
        # Pressing Copy as the pointer arrives copies note 2's body, on every
        # retry: the pointer is brought onto Copy and the note read again
        # first, so nothing is pressed.
        with pytest.raises(Escalation) as exc:
            kernel.collect_paginated(
                item_anchor="note_item",
                next_anchor="note_next",
                copy_anchor="note_copy",
                body_anchor="note_body",
                identity_anchor="chart_header",
                fields={"date": "note_date", "status": "note_status"},
                identity={"last": "Hartwell", "mrn": "123"},
            )
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.copies") == 0
        assert page.inner_text("#body") == "Wound dressing changed."
    finally:
        context.close()


# --- Codex R18: pressed in place, a region's control moved, dialogs ----------


def _ocr_hover_kernel(context: Any, body: str, catalog: Any = None) -> Any:
    context.route(
        "https://pixel-notes.example/",
        lambda route: route.fulfill(content_type="text/html", body=body),
    )
    page = context.new_page()
    kernel = PixelAnchorKernel(
        pixel.PlaywrightPixelScreen(page),
        catalog or pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
    )
    kernel.goto("https://pixel-notes.example/")
    return page, kernel


def _collect_ocr_notes(kernel: Any) -> list[dict[str, str]]:
    return kernel.collect_paginated(
        item_anchor="note_item",
        next_anchor="note_next",
        copy_anchor="note_copy",
        body_anchor="note_body",
        identity_anchor="chart_header",
        fields={"date": "note_date", "status": "note_status"},
        identity={"last": "Hartwell", "mrn": "123"},
    )


@pytest.mark.parametrize("control", ["copy", "next"])
def test_an_ocr_press_sends_no_second_pointer_move(env: Env, control: str) -> None:
    # The control's second pointermove brings up note 2: a press that moves
    # the pointer there again (as mouse.click does) copies note 2's body or
    # skips note 2. Pressed where the pointer rests, all three are read.
    body = _HOVER_NOTES_PAGE.replace(
        '<button class="btn" style="left:20px;top:250px"',
        '<button class="btn" id="copy" style="left:20px;top:250px"',
    ).replace(
        "document.getElementById('next').onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };",
        f"let moves = 0; document.getElementById('{control}').onpointermove ="
        " () => { if (++moves === 2) show(2); };",
    )
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        _page, kernel = _ocr_hover_kernel(context, body)
        notes = _collect_ocr_notes(kernel)
        assert [n["text"] for n in notes] == [
            "Pressure ulcer reviewed.",
            "Wound dressing changed.",
            "Discharge plan agreed.",
        ]
    finally:
        context.close()


def test_an_ocr_region_copy_that_moves_aside_on_hover_is_never_pressed(
    env: Env,
) -> None:
    import dataclasses

    # Copy moves aside as the pointer reaches it, uncovering an unlabeled
    # button in the region declared for Copy.
    body = _HOVER_NOTES_PAGE.replace(
        '<button class="btn" style="left:20px;top:250px"',
        '<button class="btn" id="decoy" style="left:20px;top:250px;width:80px;'
        'height:36px" onclick="window.decoys++"></button>'
        '<button class="btn" id="copy" style="left:20px;top:250px;z-index:1"',
    ).replace(
        "document.getElementById('next').onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };",
        "window.decoys = 0; document.getElementById('copy').onpointerenter ="
        " e => { e.target.style.top = '320px'; };",
    )
    cat = pixel_catalog()
    copy = dataclasses.replace(cat.anchors["note_copy"], selector="region:15,245,90,45")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, cat)
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.decoys") == 0
    finally:
        context.close()


def test_an_ocr_dialog_answered_after_copy_is_pointed_at_never_presses_elsewhere(
    env: Env,
) -> None:
    from types import SimpleNamespace

    from openadapt.demo_synthesis import ModalSnapshot

    # Copy's first pointerenter opens a known dialog; answering it leaves the
    # pointer over another button. Copy is pressed only where the pointer
    # was brought onto it.
    body = _HOVER_NOTES_PAGE.replace(
        '<button class="btn" style="left:20px;top:250px"',
        '<button class="btn" id="other" style="left:500px;top:400px"'
        ' onclick="window.others++">Other</button>'
        '<button class="btn" id="copy" style="left:20px;top:250px"',
    ).replace(
        "document.getElementById('next').onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };",
        "window.others = 0; window.dialog = false;"
        " document.getElementById('copy').onpointerenter = () => {"
        " if (!entered) { entered = true; window.dialog = true; } };",
    )
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body)
        page.evaluate(
            "window.copies = 0; document.getElementById('copy')"
            ".addEventListener('click', () => { window.copies++; })"
        )
        kernel.interrupts = InterruptState(
            table=SimpleNamespace(
                match=lambda **_kw: SimpleNamespace(branch_id="ok", chosen_option="OK")
            ),
            portal_origin=PORTAL,
        )

        def probe() -> Any:
            if page.evaluate("window.dialog"):
                return ModalSnapshot(words=[], options=["OK"])
            return None

        def choose(_option: str) -> None:
            # As an answer's click does: the pointer goes to the dialog.
            page.evaluate("window.dialog = false")
            kernel._send_click((520, 410), kernel.require_document())

        kernel.probe_modal = probe  # type: ignore[method-assign]
        kernel.choose_modal_option = choose  # type: ignore[method-assign]
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("[window.copies, window.others]") == [0, 1]
    finally:
        context.close()


# --- Codex R19: the word under the pointer, punctuation, no in-place press ---


def _next_aside(body: str) -> str:
    """Next (and its disabled twin) moved right, clear of a wide Copy."""
    return body.replace("left:130px;top:250px", "left:400px;top:250px")


def test_an_ocr_region_copy_moved_sideways_within_its_region_is_never_pressed(
    env: Env,
) -> None:
    import dataclasses

    # Copy slides right as the pointer reaches it, still inside its region
    # (which reads "Copy" throughout), leaving an unlabeled button under the
    # pointer.
    body = (
        _next_aside(_HOVER_NOTES_PAGE)
        .replace(
            '<button class="btn" style="left:20px;top:250px"',
            '<button class="btn" id="decoy" style="left:90px;top:250px;width:90px;'
            'height:36px" onclick="window.decoys++"></button>'
            '<button class="btn" id="copy" style="left:90px;top:250px;z-index:1"',
        )
        .replace(
            "document.getElementById('next').onpointerenter = () => {"
            " if (!entered) { entered = true; show(2); } };",
            "window.decoys = 0; document.getElementById('copy').onpointerenter ="
            " e => { e.target.style.left = '170px'; };",
        )
    )
    cat = pixel_catalog()
    copy = dataclasses.replace(
        cat.anchors["note_copy"], selector="region:15,245,240,45"
    )
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, cat)
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.decoys") == 0
    finally:
        context.close()


def test_an_ocr_region_label_whose_punctuation_changes_is_never_pressed(
    env: Env,
) -> None:
    import dataclasses

    # Next, in a row of its own below Copy's, reads "Next 1.25" until the
    # pointer reaches it, then "Next 125": another control, though the same
    # with its punctuation dropped.
    body = (
        _HOVER_NOTES_PAGE.replace(
            'id="next" style="left:130px;top:250px">Next</button>',
            'id="next" style="left:130px;top:250px">Next 1.25</button>',
        )
        .replace("left:130px;top:250px", "left:130px;top:310px")
        .replace(
            "document.getElementById('next').onpointerenter = () => {"
            " if (!entered) { entered = true; show(2); } };",
            "window.nexts = 0; document.getElementById('next').onpointerenter ="
            " e => { e.target.innerText = 'Next 125'; };",
        )
        .replace(
            "document.getElementById('next').onclick = () => show(at + 1);",
            "document.getElementById('next').onclick = () => {"
            " window.nexts++; show(at + 1); };",
        )
    )
    cat = pixel_catalog()
    nxt = dataclasses.replace(
        cat.anchors["note_next"], selector="region:120,305,200,45"
    )
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_next": nxt})
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, cat)
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.nexts") == 0
    finally:
        context.close()


# --- Codex R20: an unlabeled control in a region, checked by its shape -------

#: A triangle (Copy's icon) and a circle: no text for OCR to read.
_TRIANGLE_ICON = (
    '<svg width="22" height="22"><path d="M2 20 L11 2 L20 20 Z" fill="#000"/></svg>'
)
_CIRCLE_ICON = (
    '<svg width="22" height="22"><circle cx="11" cy="11" r="9" fill="#000"/></svg>'
)


def _unlabeled_copy_page(hover_js: str, decoy: bool, icon: str = _TRIANGLE_ICON) -> str:
    """The hover notes page, its Copy an unlabeled ``icon`` button (presses
    counted in ``window.copies``); ``decoy`` puts another unlabeled button,
    a circle, under it."""
    under = (
        '<button class="btn" id="decoy" style="left:20px;top:250px;width:80px;'
        f'height:36px" onclick="window.decoys++">{_CIRCLE_ICON}</button>'
        if decoy
        else ""
    )
    return (
        _HOVER_NOTES_PAGE.replace("</style>", "#copy:hover{background:#e3e9f5}</style>")
        .replace(
            '<button class="btn" style="left:20px;top:250px"',
            f'{under}<button class="btn" id="copy" style="left:20px;top:250px;'
            'width:80px;height:36px;z-index:1"',
        )
        .replace(">Copy</button>", f">{icon}</button>")
        .replace(
            "document.getElementById('next').onpointerenter = () => {"
            " if (!entered) { entered = true; show(2); } };",
            "window.decoys = 0; window.copies = 0; document.getElementById('copy')"
            f".addEventListener('click', () => {{ window.copies++; }}); {hover_js}",
        )
    )


def _unlabeled_copy_catalog() -> Any:
    import dataclasses

    cat = pixel_catalog()
    copy = dataclasses.replace(cat.anchors["note_copy"], selector="region:15,245,90,45")
    return dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})


def test_an_unlabeled_ocr_region_copy_moved_aside_on_hover_is_never_pressed(
    env: Env,
) -> None:
    # Copy, an icon with no text, moves aside as the pointer reaches it,
    # uncovering another unlabeled button: no words before, none after.
    body = _unlabeled_copy_page(
        "document.getElementById('copy').onpointerenter ="
        " e => { e.target.style.top = '320px'; };",
        decoy=True,
    )
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, _unlabeled_copy_catalog())
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.decoys") == 0
    finally:
        context.close()


def test_an_unlabeled_ocr_region_copy_that_stays_put_is_pressed(env: Env) -> None:
    # The icon button only tints as the pointer reaches it.
    body = _unlabeled_copy_page("", decoy=False)
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        _page, kernel = _ocr_hover_kernel(context, body, _unlabeled_copy_catalog())
        notes = _collect_ocr_notes(kernel)
        assert [n["text"] for n in notes] == [
            "Pressure ulcer reviewed.",
            "Wound dressing changed.",
            "Discharge plan agreed.",
        ]
    finally:
        context.close()


def _icon_png(draw: Callable[[Any], None], fill: int = 0xF2) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("L", (120, 80), 0xFF)
    pen = ImageDraw.Draw(img)
    pen.rectangle((20, 22, 100, 58), fill=fill, outline=0x77)
    draw(pen)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _squares(pen: Any) -> None:
    pen.rectangle((50, 30, 62, 42), outline=0, width=2)
    pen.rectangle((56, 36, 68, 48), outline=0, width=2)


def test_the_press_point_shape_survives_a_hover_tint_but_not_another_control() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    at = (60, 40)
    before = _press_shape(_icon_png(_squares), at)
    assert before is not None
    # Tinted on hover: the same edges.
    assert _same_press_shape(before, _press_shape(_icon_png(_squares, 0xE0), at))
    # Another button there: a circle, or the squares moved aside.
    circle = _icon_png(lambda pen: pen.ellipse((50, 30, 70, 50), fill=0))
    assert not _same_press_shape(before, _press_shape(circle, at))
    assert not _same_press_shape(before, _press_shape(_icon_png(lambda pen: None), at))
    # A flat patch has no shape to check by.
    from PIL import Image

    buf = io.BytesIO()
    Image.new("L", (120, 80), 0xFF).save(buf, format="PNG")
    assert _press_shape(buf.getvalue(), at) is None


# --- Codex R21: the press point tagged, its shape by gradient across and down

#: A white + and - on a black disc: icons OCR reads no word on.
_CIRCLED_PLUS = (
    '<svg width="22" height="22"><circle cx="11" cy="11" r="10" fill="#000"/>'
    '<path d="M6 11 H16 M11 6 V16" stroke="#fff" stroke-width="2"/></svg>'
)
_CIRCLED_MINUS = _CIRCLED_PLUS.replace(" M11 6 V16", "")


def test_a_blank_ocr_region_copy_beside_a_word_is_never_pressed(env: Env) -> None:
    import dataclasses

    # A blank Copy, "Toolbar" elsewhere in its region: no word holds the
    # point and no edge is around it, so nothing tells Copy from the empty
    # page left as it moves aside.
    body = _next_aside(
        _unlabeled_copy_page(
            "document.getElementById('copy').onpointerenter ="
            " e => { e.target.style.top = '320px'; };",
            decoy=False,
            icon="",
        )
    ).replace(
        "<script>", '<div class="a" style="left:20px;top:222px">Toolbar</div><script>'
    )
    # The region's middle, where the pointer is brought, is Copy's.
    cat = pixel_catalog()
    copy = dataclasses.replace(cat.anchors["note_copy"], selector="region:15,220,90,96")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_copy": copy})
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, cat)
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_an_unlabeled_ocr_region_copy_whose_icon_changes_is_never_pressed(
    env: Env,
) -> None:
    # A circled + turns into a circled - as the pointer reaches it: another
    # control, though its outline is the same.
    body = _unlabeled_copy_page(
        "let swapped = false; document.getElementById('copy').onpointerenter ="
        " e => { if (!swapped) { swapped = true;"
        f" e.currentTarget.innerHTML = '{_CIRCLED_MINUS}'; }} }};",
        decoy=False,
        icon=_CIRCLED_PLUS,
    )
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, _unlabeled_copy_catalog())
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.copies") == 0
    finally:
        context.close()


def test_an_unlabeled_ocr_region_circled_plus_that_only_tints_is_pressed(
    env: Env,
) -> None:
    body = _unlabeled_copy_page("", decoy=False, icon=_CIRCLED_PLUS)
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, _unlabeled_copy_catalog())
        notes = _collect_ocr_notes(kernel)
        assert [n["text"] for n in notes] == [
            "Pressure ulcer reviewed.",
            "Wound dressing changed.",
            "Discharge plan agreed.",
        ]
        assert page.evaluate("window.copies") == 3
    finally:
        context.close()


def _circled(pen: Any, plus: bool) -> None:
    pen.ellipse((50, 30, 70, 50), outline=0, width=2)
    pen.line((54, 40, 66, 40), fill=0, width=2)
    if plus:
        pen.line((60, 34, 60, 46), fill=0, width=2)


def test_the_press_point_gradients_tell_a_circled_plus_from_a_minus() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    at = (60, 40)
    plus = _press_shape(_icon_png(lambda pen: _circled(pen, True)), at)
    tinted = _press_shape(_icon_png(lambda pen: _circled(pen, True), 0xE0), at)
    minus = _press_shape(_icon_png(lambda pen: _circled(pen, False)), at)
    assert _same_press_shape(plus, tinted)
    assert not _same_press_shape(plus, minus)
    assert not _same_press_shape(minus, plus)


# --- Codex R22: a thin icon in a bold ring, a word beside the point, ------
# --- edges cut off by the alignment -------------------------------------

#: A thin gray + and - in a bold black ring: the ring's edges outweigh
#: the icon's over the whole patch.
_RINGED_PLUS = (
    '<svg width="22" height="22"><circle cx="11" cy="11" r="10.5" fill="none"'
    ' stroke="#000" stroke-width="2"/><path d="M5.5 11.5 H17.5 M11.5 5.5 V17.5"'
    ' stroke="#999" stroke-width="1"/></svg>'
)
_RINGED_MINUS = _RINGED_PLUS.replace(" M11.5 5.5 V17.5", "")


def _ringed(plus: bool) -> Callable[[Any], None]:
    def draw(pen: Any) -> None:
        pen.ellipse((49, 29, 71, 51), outline=0, width=2)
        pen.line((55, 40, 65, 40), fill=0x55, width=1)
        if plus:
            pen.line((60, 35, 60, 45), fill=0x55, width=1)

    return draw


def test_the_press_point_core_tells_a_thin_plus_from_a_minus_in_a_bold_ring() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    at = (60, 40)
    plus = _press_shape(_icon_png(_ringed(True)), at)
    tinted = _press_shape(_icon_png(_ringed(True), 0xE0), at)
    minus = _press_shape(_icon_png(_ringed(False)), at)
    assert _same_press_shape(plus, tinted)
    assert not _same_press_shape(plus, minus)
    assert not _same_press_shape(minus, plus)


def test_patches_whose_edges_the_alignment_cuts_off_never_match() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    # A line at the patch's left edge, against one at its right: shifted a
    # pixel, both are cut off, leaving nothing to compare.
    at = (60, 40)
    left = _press_shape(_icon_png(lambda pen: pen.line((48, 0, 48, 79), fill=0)), at)
    right = _press_shape(_icon_png(lambda pen: pen.line((72, 0, 72, 79), fill=0)), at)
    assert left is not None and right is not None
    assert _same_press_shape(left, left)
    assert not _same_press_shape(left, right)
    assert not _same_press_shape(right, left)


def test_a_point_beside_a_word_is_read_by_its_own_shape() -> None:
    from types import SimpleNamespace

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelPager, _same_press_read

    # "Copy" ends 4px left of the point; the icon at the point turns from a
    # vertical stroke to a horizontal one as the pointer comes.
    class Kernel:
        catalog = SimpleNamespace(
            spec=lambda _a: SimpleNamespace(selector="region:0,0,120,80")
        )

        def _find(self, _anchor: str, _png: Any = None) -> list[Any]:
            return [OcrWord(text="Copy", x=26, y=34, width=30, height=12)]

    pager = _PixelPager(Kernel())  # type: ignore[arg-type]
    at = (60, 40)
    vertical = _icon_png(lambda pen: pen.line((63, 32, 63, 48), fill=0, width=2))
    across = _icon_png(lambda pen: pen.line((58, 37, 70, 37), fill=0, width=2))
    before = pager._region_read("copy", vertical, at)
    now = pager._region_read("copy", across, at)
    assert before is not None and now is not None
    assert before[2][0] == "patch"
    assert _same_press_read(before, pager._region_read("copy", vertical, at))
    assert not _same_press_read(before, now)


@pytest.mark.parametrize(
    ("swap", "pressed"), [(True, 0), (False, 3)], ids=["turns-minus", "only-tints"]
)
def test_an_unlabeled_ocr_region_thin_plus_in_a_bold_ring_is_checked_by_its_core(
    env: Env, swap: bool, pressed: int
) -> None:
    hover = (
        "let swapped = false; document.getElementById('copy').onpointerenter ="
        " e => { if (!swapped) { swapped = true;"
        f" e.currentTarget.innerHTML = '{_RINGED_MINUS}'; }} }};"
        if swap
        else ""
    )
    body = _unlabeled_copy_page(hover, decoy=False, icon=_RINGED_PLUS)
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, _unlabeled_copy_catalog())
        if swap:
            with pytest.raises(Escalation) as exc:
                _collect_ocr_notes(kernel)
            assert exc.value.code == "STALE_PAGE"
        else:
            assert len(_collect_ocr_notes(kernel)) == 3
        assert page.evaluate("window.copies") == pressed
    finally:
        context.close()


class _NoInPlaceScreen(pixel.PlaywrightPixelScreen):
    """A Playwright screen that can move the pointer and click, but not
    press where the pointer rests."""

    click_in_place = None  # type: ignore[assignment]


def test_an_ocr_screen_without_an_in_place_press_never_presses_copy(
    env: Env,
) -> None:
    # Copy's second pointermove brings up note 2: a click that moves the
    # pointer onto Copy again copies note 2's body as note 1's.
    body = _HOVER_NOTES_PAGE.replace(
        '<button class="btn" style="left:20px;top:250px"',
        '<button class="btn" id="copy" style="left:20px;top:250px"',
    ).replace(
        "document.getElementById('next').onpointerenter = () => {"
        " if (!entered) { entered = true; show(2); } };",
        "let moves = 0; document.getElementById('copy').onpointermove ="
        " () => { if (++moves === 2) show(2); };",
    )
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        context.route(
            "https://pixel-notes.example/",
            lambda route: route.fulfill(content_type="text/html", body=body),
        )
        page = context.new_page()
        kernel = PixelAnchorKernel(
            _NoInPlaceScreen(page),
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("https://pixel-notes.example/")
        page.evaluate(
            "window.copies = 0; document.getElementById('copy')"
            ".addEventListener('pointerdown', () => { window.copies++; })"
        )
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.evaluate("window.copies") == 0
        assert page.inner_text("#body") == "Pressure ulcer reviewed."
    finally:
        context.close()


def test_an_ocr_next_shown_only_after_it_was_looked_for_is_never_pressed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from openadapt.demo_synthesis_pixel import _PixelPager

    # Next, in a row of its own below Copy's, shows only once next_state has
    # found none; its first pointerenter brings up note 2, which a press
    # would turn to note 3 unread.
    body = _HOVER_NOTES_PAGE.replace(
        "left:130px;top:250px", "left:130px;top:310px"
    ).replace(
        "show(1);</script>",
        "document.getElementById('next').style.visibility = 'hidden';show(1);</script>",
    )
    cat = pixel_catalog()
    nxt = dataclasses.replace(
        cat.anchors["note_next"], selector="text:Next@10,300,880,50"
    )
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_next": nxt})
    real = _PixelPager.next_state

    def late(self: Any) -> Any:
        state = real(self)
        self.k.screen.page.evaluate(
            "document.getElementById('next').style.visibility = ''"
        )
        return state

    monkeypatch.setattr(_PixelPager, "next_state", late)
    context = env.browser.new_context(
        viewport=VIEWPORT, permissions=["clipboard-read", "clipboard-write"]
    )
    try:
        page, kernel = _ocr_hover_kernel(context, body, cat)
        with pytest.raises(Escalation) as exc:
            _collect_ocr_notes(kernel)
        assert exc.value.code == "STALE_PAGE"
        assert page.inner_text("#body") == "Pressure ulcer reviewed."
    finally:
        context.close()


# --- a click goes only to the document its capture showed --------------------------


@pytest.mark.parametrize(
    ("change", "code"), [("generation", "NAVIGATED"), ("origin", "CROSS_ORIGIN")]
)
def test_a_page_change_during_ocr_sends_no_click(change: str, code: str) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    screen = _FakeScreen()
    words = [OcrWord(text="Open Chart", x=40, y=40, width=100, height=20)]

    def ocr_then_navigate(_png: bytes) -> list[Any]:
        # The page changes while OCR reads the capture.
        if change == "generation":
            screen.gen += 1
        else:
            screen.at = "http://127.0.0.1:2"
        return list(words)

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr_then_navigate,
        origin="http://127.0.0.1:1",
    )
    with pytest.raises(Escalation) as exc:
        kernel._click_anchor("open_chart")
    assert exc.value.code == code
    assert screen.clicks == []


# --- input never reaches a frame from another origin -------------------------------

_FRAME_BUTTON = (
    '<button style="position:absolute;left:20px;top:20px;width:90px;height:30px;'
    'font:16px sans-serif" onclick="window.hits=(window.hits||0)+1">{}</button>'
)
_FOREIGN_FRAME = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Apply")
    + '<input id="field" style="position:absolute;left:20px;top:80px">'
    "</body>"
)
_SAME_FRAME = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Inner")
    + '<iframe src="http://frames-b.example/frame" style="position:absolute;'
    'left:20px;top:80px;width:300px;height:140px;border:0"></iframe></body>'
)
_MAIN_PAGE = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Main")
    + '<iframe src="http://frames-b.example/frame" style="position:absolute;'
    'left:300px;top:40px;width:300px;height:140px;border:0"></iframe>'
    '<iframe src="http://frames-a.example/same" style="position:absolute;'
    'left:40px;top:250px;width:400px;height:240px;border:0"></iframe></body>'
)


def test_input_over_a_cross_origin_frame_is_never_sent(env: Env) -> None:
    import dataclasses

    pages = {
        "http://frames-a.example/": _MAIN_PAGE,
        "http://frames-a.example/same": _SAME_FRAME,
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        # The kernel's own screen, not the test's DOM-free subclass.
        screen = pixel.PlaywrightPixelScreen(page)
        cat = pixel_catalog()
        apply = AnchorSpec("apply", "text:Apply@300,40,300,140", "control", "Apply")
        cat = dataclasses.replace(cat, anchors={**cat.anchors, "apply": apply})
        kernel = PixelAnchorKernel(
            screen,
            cat,
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("http://frames-a.example/")
        main = page.main_frame
        same = next(f for f in page.frames if f.url.endswith("/same"))
        foreign = next(f for f in main.child_frames if "frames-b" in f.url)
        nested = next(f for f in same.child_frames if "frames-b" in f.url)

        def hits(frame: Any) -> int:
            return int(frame.evaluate("() => window.hits || 0"))

        # Found by OCR on the cross-origin frame: halted before the click.
        with pytest.raises(Escalation) as exc:
            kernel.click("apply")
        assert exc.value.code == "CROSS_ORIGIN"
        # The same frame directly, and one nested in a same-origin frame.
        for x, y in ((365, 75), (125, 365)):
            with pytest.raises(Escalation) as exc:
                screen.click(x, y)
            assert exc.value.code == "CROSS_ORIGIN"
        assert hits(foreign) == 0 and hits(nested) == 0
        # The page's own controls and its same-origin frame take clicks.
        screen.click(65, 35)
        screen.click(105, 285)
        assert hits(main) == 1 and hits(same) == 1
        # Focus moved into the cross-origin frame: no key is sent.
        foreign.focus("#field")
        for send in (lambda: screen.type_text("abc"), lambda: screen.press("x")):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert foreign.evaluate("() => document.getElementById('field').value") == ""
    finally:
        context.close()


_SHADOW_PAGE = (
    '<body style="margin:0;background:#fff">'
    '<div id="host" style="position:absolute;left:300px;top:40px;'
    'width:300px;height:200px"></div><script>'
    "document.getElementById('host').attachShadow({mode: 'open'}).innerHTML = "
    + json.dumps(
        _FRAME_BUTTON.format("Inner")
        + '<iframe src="http://frames-b.example/frame" style="position:absolute;'
        'left:0;top:50px;width:300px;height:140px;border:0"></iframe>'
    )
    + ";</script></body>"
)


def test_input_over_a_cross_origin_frame_in_a_shadow_root_is_never_sent(
    env: Env,
) -> None:
    pages = {
        "http://frames-a.example/": _SHADOW_PAGE,
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        kernel = PixelAnchorKernel(
            screen,
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("http://frames-a.example/")
        foreign = next(f for f in page.frames if "frames-b" in f.url)

        def hits(frame: Any) -> int:
            return int(frame.evaluate("() => window.hits || 0"))

        # The frame's Apply button, inside the open shadow root.
        with pytest.raises(Escalation) as exc:
            screen.click(365, 125)
        assert exc.value.code == "CROSS_ORIGIN"
        assert hits(foreign) == 0
        # The shadow root's own button is the page's and takes the click.
        screen.click(365, 75)
        assert hits(page.main_frame) == 1
        screen.press("Shift")
        screen.type_text("a")
        # Focus in the shadowed cross-origin frame: no key is sent.
        foreign.focus("#field")
        for send in (lambda: screen.type_text("abc"), lambda: screen.press("x")):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert foreign.evaluate("() => document.getElementById('field').value") == ""
    finally:
        context.close()


_CLOSED_SHADOW_PAGE = _SHADOW_PAGE.replace("mode: 'open'", "mode: 'closed'")
assert _CLOSED_SHADOW_PAGE != _SHADOW_PAGE


def test_input_over_a_cross_origin_frame_in_a_closed_shadow_root_is_never_sent(
    env: Env,
) -> None:
    pages = {
        "http://frames-a.example/": _CLOSED_SHADOW_PAGE,
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        foreign = next(f for f in page.frames if "frames-b" in f.url)
        foreign.wait_for_load_state()

        def hits(frame: Any) -> int:
            return int(frame.evaluate("() => window.hits || 0"))

        # The DOM walk sees only the host of a closed shadow root.
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, [365, 125]) is True
        # The frame's Apply button, inside the closed shadow root.
        with pytest.raises(Escalation) as exc:
            screen.click(365, 125)
        assert exc.value.code == "CROSS_ORIGIN"
        assert hits(foreign) == 0
        # The shadow root's own button is the page's and takes the click.
        screen.click(365, 75)
        assert hits(page.main_frame) == 1
        # Focus on the page's own button: an unfocused foreign frame on the
        # page does not stop keys.
        screen.press("Shift")
        screen.type_text("a")
        # Focus in the closed-shadow cross-origin frame: no key is sent.
        foreign.focus("#field")
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, None) is True
        for send in (lambda: screen.type_text("abc"), lambda: screen.press("x")):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert foreign.evaluate("() => document.getElementById('field').value") == ""
    finally:
        context.close()


def _sandboxed_srcdoc_page(sandbox: str, frame_html: str = _FOREIGN_FRAME) -> str:
    """A closed shadow root holding a srcdoc frame sandboxed ``sandbox``."""
    frame = html.escape(frame_html, quote=True)
    return _CLOSED_SHADOW_PAGE.split("<script>")[0] + (
        "<script>document.getElementById('host')"
        ".attachShadow({mode: 'closed'}).innerHTML = "
        + json.dumps(
            _FRAME_BUTTON.format("Inner")
            + f'<iframe sandbox="{sandbox}" srcdoc="{frame}" '
            'style="position:absolute;left:0;top:50px;width:300px;'
            'height:140px;border:0"></iframe>'
        )
        + ";</script></body>"
    )


@pytest.mark.parametrize(
    ("sandbox", "opaque"),
    [("allow-scripts", True), ("allow-scripts allow-same-origin", False)],
)
def test_input_into_an_opaque_srcdoc_frame_in_a_closed_shadow_root_is_never_sent(
    env: Env, sandbox: str, opaque: bool
) -> None:
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            "http://frames-a.example/",
            lambda route: route.fulfill(
                content_type="text/html", body=_sandboxed_srcdoc_page(sandbox)
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        inner = next(f for f in page.frames if f.parent_frame is not None)
        inner.wait_for_selector("#field")
        # The srcdoc frame's address carries no origin of its own.
        assert inner.url == "about:srcdoc"
        origin = inner.evaluate("() => window.origin")
        assert (origin == "null") is opaque

        def hits(frame: Any) -> int:
            return int(frame.evaluate("() => window.hits || 0"))

        # The DOM walk sees only the host of the closed shadow root.
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, [365, 125]) is True
        if not opaque:
            # A srcdoc frame of the page's own origin takes input as before.
            screen.click(365, 125)
            assert hits(inner) == 1
            return
        with pytest.raises(Escalation) as exc:
            screen.click(365, 125)
        assert exc.value.code == "CROSS_ORIGIN"
        assert hits(inner) == 0
        # The shadow root's own button is the page's and takes the click.
        screen.click(365, 75)
        assert hits(page.main_frame) == 1
        # Focus in the opaque frame: no key is sent.
        inner.focus("#field")
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, None) is True
        for send in (lambda: screen.type_text("abc"), lambda: screen.press("x")):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert inner.evaluate("() => document.getElementById('field').value") == ""
    finally:
        context.close()


#: An opaque frame whose script claims the page's origin and says it never
#: holds focus.
_SPOOFING_FRAME = _FOREIGN_FRAME.replace(
    "</body>",
    "<script>Object.defineProperty(window, 'origin', "
    "{value: 'http://frames-a.example'});"
    "Document.prototype.hasFocus = () => false;</script></body>",
)


def test_an_opaque_frame_claiming_the_pages_origin_never_takes_input(
    env: Env,
) -> None:
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            "http://frames-a.example/",
            lambda route: route.fulfill(
                content_type="text/html",
                body=_sandboxed_srcdoc_page("allow-scripts", _SPOOFING_FRAME),
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        inner = next(f for f in page.frames if f.parent_frame is not None)
        inner.wait_for_selector("#field")
        # The frame's own script answers for it with the page's origin.
        assert inner.url == "about:srcdoc"
        assert inner.evaluate("() => window.origin") == "http://frames-a.example"
        assert inner.evaluate("() => document.hasFocus()") is False

        def hits(frame: Any) -> int:
            return int(frame.evaluate("() => window.hits || 0"))

        with pytest.raises(Escalation) as exc:
            screen.click(365, 125)
        assert exc.value.code == "CROSS_ORIGIN"
        assert hits(inner) == 0
        # The shadow root's own button is the page's and takes the click.
        screen.click(365, 75)
        assert hits(page.main_frame) == 1
        inner.focus("#field")
        for send in (lambda: screen.type_text("abc"), lambda: screen.press("x")):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert inner.evaluate("() => document.getElementById('field').value") == ""
    finally:
        context.close()


class _IsolatedFrameSite(BaseHTTPRequestHandler):
    """A page on 127.0.0.1 framing a page on localhost: another site, which
    Chromium runs out of process under site isolation. The frame sits in a
    closed shadow root, where the page's own script sees only its host, and
    its script says it never holds focus."""

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        port = self.server.server_address[1]
        if self.path == "/":
            body = (
                '<input id="main" style="position:absolute;left:20px;top:20px">'
                '<div id="host"></div><script>'
                "document.getElementById('host').attachShadow({mode: 'closed'})"
                f'.innerHTML = \'<iframe src="http://localhost:{port}/frame" '
                'style="position:absolute;left:300px;top:40px;width:300px;'
                "height:140px;border:0\"></iframe>';</script>"
            )
        else:
            body = (
                '<input id="field" style="position:absolute;left:20px;top:20px">'
                "<script>Document.prototype.hasFocus = () => false;</script>"
            )
        data = f"<!doctype html><html><body>{body}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_focus_in_an_out_of_process_frame_is_read_from_the_browser(env: Env) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _IsolatedFrameSite)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    # Playwright turns site isolation off by default: on, as in Chrome.
    browser = env.browser.browser_type.launch(args=["--site-per-process"])
    try:
        page = browser.new_context(viewport=VIEWPORT).new_page()
        screen = PlaywrightPixelScreen(page, base)
        page.goto(base + "/")
        inner = next(f for f in page.frames if f.parent_frame is not None)
        inner.wait_for_selector("#field")
        # The frame runs in its own process: the page's frame tree
        # leaves it out, and its own script denies holding focus.
        tree = page.context.new_cdp_session(page).send("Page.getFrameTree")
        assert tree["frameTree"].get("childFrames", []) == []
        inner.focus("#field")
        assert inner.evaluate("() => document.hasFocus()") is False
        for send in (
            lambda: screen.type_text("abc"),
            lambda: screen.press("x"),
        ):
            with pytest.raises(Escalation) as exc:
                send()
            assert exc.value.code == "CROSS_ORIGIN"
        assert inner.evaluate("() => document.getElementById('field').value") == ""
        # Over the frame, no click either.
        with pytest.raises(Escalation) as exc:
            screen.click(400, 100)
        assert exc.value.code == "CROSS_ORIGIN"
        # Focus on the page's own field: keys go through.
        page.focus("#main")
        screen.type_text("ok")
        assert page.evaluate("() => document.getElementById('main').value") == "ok"
        assert screen.page.blocked == []
    finally:
        browser.close()
        server.shutdown()


_PADDED_PAGE = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Main")
    + '<iframe src="http://frames-a.example/padded" style="position:absolute;'
    'left:40px;top:250px;width:400px;height:240px;border:0;padding:40px">'
    "</iframe></body>"
)
_PADDED_SAME_FRAME = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Inner")
    + '<iframe src="http://frames-b.example/frame" style="position:absolute;'
    'left:200px;top:0;width:60px;height:100px;border:0"></iframe></body>'
)


def test_input_into_a_padded_frame_maps_inside_its_padding(env: Env) -> None:
    pages = {
        "http://frames-a.example/": _PADDED_PAGE,
        "http://frames-a.example/padded": _PADDED_SAME_FRAME,
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        foreign = next(f for f in page.frames if "frames-b" in f.url)
        padded = next(f for f in page.frames if f.url.endswith("/padded"))
        foreign.wait_for_load_state()
        padded.wait_for_load_state()
        # The foreign Apply button shows at (40 + 40 + 200 + 30, 250 + 40 + 35).
        # Mapped without the padding, the point lands 40px right and down,
        # off the foreign frame, on the same-origin page.
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, [310, 325]) is False
        with pytest.raises(Escalation) as exc:
            screen.click(310, 325)
        assert exc.value.code == "CROSS_ORIGIN"
        assert int(foreign.evaluate("() => window.hits || 0")) == 0
        # On the frame's padding no document of the frame is there: refused.
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, [60, 270]) is False
        # The padded frame's own button, mapped through the padding.
        assert page.evaluate(pixel.INPUT_ORIGIN_JS, [145, 325]) is True
        screen.click(145, 325)
        assert int(padded.evaluate("() => window.hits || 0")) == 1
    finally:
        context.close()


_NAV_PAGE = (
    '<body style="margin:0;background:#fff">'
    '<button style="position:absolute;left:40px;top:40px;width:100px;height:20px"'
    ' onclick="window.hits=(window.hits||0)+1">Open</button>'
    '<iframe src="http://frames-a.example/one" style="position:absolute;'
    'left:40px;top:250px;width:300px;height:140px;border:0"></iframe></body>'
)


@pytest.mark.parametrize("navigate", [False, True])
def test_a_same_origin_frame_navigating_during_ocr_sends_no_click(
    env: Env, navigate: bool
) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    pages = {
        "http://frames-a.example/": _NAV_PAGE,
        "http://frames-a.example/one": "<body>one</body>",
        "http://frames-a.example/two": "<body>two</body>",
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-a\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        words = [OcrWord(text="Open Chart", x=40, y=40, width=100, height=20)]
        armed: list[bool] = []

        def ocr_then_navigate(_png: bytes) -> list[Any]:
            # The same-origin frame changes page while OCR reads the capture.
            if armed and navigate:
                armed.clear()
                child = next(f for f in page.frames if f.url.endswith("/one"))
                child.goto("http://frames-a.example/two")
            return list(words)

        kernel = PixelAnchorKernel(
            screen,
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
            ocr_fn=ocr_then_navigate,
        )
        kernel.goto("http://frames-a.example/")
        armed.append(True)
        if navigate:
            with pytest.raises(Escalation) as exc:
                kernel._click_anchor("open_chart")
            assert exc.value.code == "NAVIGATED"
            assert page.evaluate("() => window.hits || 0") == 0
        else:
            kernel._click_anchor("open_chart")
            assert page.evaluate("() => window.hits || 0") == 1
    finally:
        context.close()


# --- error selectors are checked when the kernel is built --------------------------


@pytest.mark.parametrize(
    "selector",
    [
        "text:",
        "text:   ",
        "text:@0,0,10,10",
        "text:#enabled",
        "text:Error@0,0,0,10",
        "region:0,0,0,10",
        "region:0,0,10,-1",
        "region:0,0,inf,10",
        "region:0,0,nan,10",
        "region:1,2,3",
        "region:a,b,c,d",
        "region:",
    ],
)
def test_an_error_selector_that_reads_nothing_is_refused(selector: str) -> None:
    import dataclasses

    catalog = dataclasses.replace(pixel_catalog(), error_selector=selector)
    with pytest.raises(ValueError, match="error_selector"):
        _fake_kernel(_FakeScreen(), catalog)


def test_a_screen_without_document_generations_is_refused() -> None:
    class NoGeneration(_FakeScreen):
        generation = None  # type: ignore[assignment]

    with pytest.raises(ValueError, match="generation"):
        _fake_kernel(NoGeneration(), pixel_catalog())


# --- R5: overlapping labels, late navigation events, deep and scaled frames --------


def test_a_label_that_overlaps_itself_is_never_split() -> None:
    from openadapt.demo_synthesis_pixel import ocr_word_breaks

    # "ABA" starts twice in "ABABA123": which one is the label is unknown.
    assert ocr_word_breaks("SYNTH ABABA123", ("ABA",)) == "SYNTH ABABA123"
    text = ocr_word_breaks("SYNTH ABABA123", ("ABA",))
    assert not _identity_matches(text, {"last": "SYNTH", "mrn": "BA123"})
    assert ocr_word_breaks("SYNTH ABA123", ("ABA",)) == "SYNTH ABA 123"


_LATE_NAV_PAGE = (
    '<body style="margin:0;background:#fff">'
    '<button style="position:absolute;left:40px;top:40px;width:100px;height:20px"'
    ' onclick="window.hits=(window.hits||0)+1">Open</button>'
    '<iframe srcdoc="<body>one</body>" style="position:absolute;'
    'left:40px;top:250px;width:300px;height:140px;border:0"></iframe></body>'
)


def test_a_frame_navigation_seen_only_during_the_origin_check_sends_no_click(
    env: Env,
) -> None:
    import time

    from openadapt_flow.pixel_prepare_card import OcrWord

    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-a\.example/.*"),
            lambda route: route.fulfill(content_type="text/html", body=_LATE_NAV_PAGE),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        words = [OcrWord(text="Open Chart", x=40, y=40, width=100, height=20)]
        armed: list[bool] = []

        def slow_ocr(_png: bytes) -> list[Any]:
            # Blocking OCR: the frame navigates in Chromium meanwhile, but
            # Python sees the event only at its next call into Playwright.
            if armed:
                armed.clear()
                time.sleep(1.0)
            return list(words)

        kernel = PixelAnchorKernel(
            screen,
            pixel_catalog(),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
            ocr_fn=slow_ocr,
        )
        kernel.goto("http://frames-a.example/")
        page.wait_for_timeout(100)
        before = screen.generation()
        page.evaluate(
            "() => setTimeout(() => {"
            " document.querySelector('iframe').srcdoc = '<body>two</body>';"
            " }, 100)"
        )
        armed.append(True)
        with pytest.raises(Escalation) as exc:
            kernel._click_anchor("open_chart")
        assert exc.value.code == "NAVIGATED"
        assert screen.generation() > before
        assert page.evaluate("() => window.hits || 0") == 0
    finally:
        context.close()


def _nested_shadow_page(depth: int, inner: str) -> str:
    # ``depth`` open shadow roots, each holding the next host, all one size.
    return (
        '<body style="margin:0;background:#fff">'
        '<div id="host" style="position:absolute;left:300px;top:40px;'
        'width:300px;height:200px"></div><script>'
        "let host = document.getElementById('host');"
        f"for (let i = 0; i < {depth}; i++) {{"
        "  const root = host.attachShadow({mode: 'open'});"
        "  const next = document.createElement('div');"
        "  next.style.cssText = 'position:absolute;left:0;top:0;"
        "width:300px;height:200px';"
        "  root.appendChild(next);"
        "  host = next;"
        "}"
        f"host.attachShadow({{mode: 'open'}}).innerHTML = {json.dumps(inner)};"
        "</script></body>"
    )


@pytest.mark.parametrize("depth", [3, 40])
def test_input_under_shadow_roots_too_deep_to_walk_is_never_sent(
    env: Env, depth: int
) -> None:
    inner = (
        '<iframe src="http://frames-b.example/frame" style="position:absolute;'
        'left:0;top:0;width:300px;height:200px;border:0"></iframe>'
    )
    pages = {
        "http://frames-a.example/": _nested_shadow_page(depth, inner),
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        foreign = next(f for f in page.frames if "frames-b" in f.url)
        foreign.wait_for_load_state()
        # The foreign frame's Apply button, under every shadow root.
        with pytest.raises(Escalation) as exc:
            screen.click(365, 75)
        assert exc.value.code == "CROSS_ORIGIN"
        assert int(foreign.evaluate("() => window.hits || 0")) == 0
    finally:
        context.close()


_SCALED_PAGE = (
    '<body style="margin:0;background:#fff">'
    + _FRAME_BUTTON.format("Main")
    + '<iframe src="http://frames-a.example/same" style="position:absolute;'
    "left:40px;top:250px;width:400px;height:240px;border:0;"
    'transform:scale(0.5);transform-origin:0 0"></iframe></body>'
)
_SCALED_SAME_FRAME = (
    '<body style="margin:0;background:#fff">'
    '<iframe src="http://frames-b.example/frame" style="position:absolute;'
    'left:200px;top:0;width:200px;height:240px;border:0"></iframe></body>'
)


def test_input_into_a_scaled_frame_is_never_sent(env: Env) -> None:
    pages = {
        "http://frames-a.example/": _SCALED_PAGE,
        "http://frames-a.example/same": _SCALED_SAME_FRAME,
        "http://frames-b.example/frame": _FOREIGN_FRAME,
    }
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        context.route(
            re.compile(r"http://frames-[ab]\.example/.*"),
            lambda route: route.fulfill(
                content_type="text/html", body=pages[route.request.url]
            ),
        )
        page = context.new_page()
        screen = pixel.PlaywrightPixelScreen(page)
        page.goto("http://frames-a.example/")
        foreign = next(f for f in page.frames if "frames-b" in f.url)
        foreign.wait_for_load_state()
        # The foreign Apply button shows at (40 + (200 + 65) / 2, 250 + 35 / 2)
        # on screen; unscaled, that point maps to the same-origin page.
        with pytest.raises(Escalation) as exc:
            screen.click(172, 267)
        assert exc.value.code == "CROSS_ORIGIN"
        assert int(foreign.evaluate("() => window.hits || 0")) == 0
        # The page's own control, outside the scaled frame, still takes clicks.
        screen.click(65, 35)
        assert int(page.evaluate("() => window.hits || 0")) == 1
    finally:
        context.close()


# --- Codex R23: both cores checked, kept edge energy, half-open word boxes ----


def _lines_png(lines: list[tuple[int, int]]) -> bytes:
    """A white capture with a 1px vertical line at each ``(x, gray)``."""
    from PIL import Image, ImageDraw

    img = Image.new("L", (120, 80), 0xFF)
    pen = ImageDraw.Draw(img)
    for x, gray in lines:
        pen.line((x, 0, x, 79), fill=gray)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_the_press_point_core_of_each_patch_is_checked_both_ways() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    # A strong line outside both cores lines up a pixel apart; only the
    # second patch has an edge in its own core, which that alignment
    # leaves out of the first's core window.
    at = (60, 40)
    before = _press_shape(_lines_png([(50, 0)]), at)
    now = _press_shape(_lines_png([(49, 0), (66, 205)]), at)
    assert not _same_press_shape(before, now)
    assert not _same_press_shape(now, before)


def test_an_alignment_keeping_under_60_percent_of_edge_energy_never_matches() -> None:
    from openadapt.demo_synthesis_pixel import _press_shape, _same_press_shape

    # A line at the patch's edge holds half of its squared gradient: the
    # alignment that matches the other line cuts it off (its norm, 71%,
    # would pass a linear 60%).
    at = (60, 40)
    before = _press_shape(_lines_png([(48, 0), (58, 75)]), at)
    now = _press_shape(_lines_png([(57, 75)]), at)
    assert before is not None and now is not None
    assert not _same_press_shape(before, now)
    assert not _same_press_shape(now, before)


def test_a_point_just_past_a_words_right_or_bottom_edge_is_not_in_it() -> None:
    from types import SimpleNamespace

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelPager

    # The word covers pixels 50..61 across and 34..45 down.
    class Kernel:
        catalog = SimpleNamespace(
            spec=lambda _a: SimpleNamespace(selector="region:0,0,120,80")
        )

        def _find(self, _anchor: str, _png: Any = None) -> list[Any]:
            return [OcrWord(text="Copy", x=50, y=34, width=12, height=12)]

    pager = _PixelPager(Kernel())  # type: ignore[arg-type]
    png = _icon_png(_squares)
    for inside in ((61, 40), (55, 45)):
        read = pager._region_read("copy", png, inside)
        assert read is not None and read[2][0] == "word"
    for past in ((62, 40), (55, 46)):
        read = pager._region_read("copy", png, past)
        assert read is not None and read[2][0] != "word"


# --- Codex R24: a public click checked after the pointer comes, edge energy ---
# --- kept before any axis is skipped -------------------------------------------


@pytest.mark.parametrize("moves", [True, False], ids=["moves-away", "stays-put"])
def test_a_public_click_presses_only_a_control_still_under_the_pointer(
    env: Env, moves: bool
) -> None:
    import dataclasses

    # Copy sits over another control and moves aside as the pointer comes:
    # the press would reach the control uncovered.
    hover = "e.target.style.top = '300px';" if moves else ""
    context = env.browser.new_context(viewport=VIEWPORT)
    try:
        page = context.new_page()
        doc = (
            '<body style="margin:0;background:#fff">'
            '<button id="under" style="position:absolute;left:600px;top:400px;'
            'width:72px;height:28px;font:16px sans-serif">Erase</button>'
            '<button id="copy" style="position:absolute;left:600px;top:400px;'
            'width:72px;height:28px;font:16px sans-serif">Copy</button><script>'
            "window.unders = 0; window.copies = 0;"
            "document.getElementById('under').addEventListener('pointerdown',"
            " () => { window.unders++; });"
            "document.getElementById('copy').onclick = () => { window.copies++; };"
            f"document.getElementById('copy').onpointerenter = e => {{ {hover} }};"
            "</script></body>"
        )
        page.route(
            "http://hover.example/**",
            lambda route: route.fulfill(content_type="text/html", body=doc),
        )
        screen = pixel.PlaywrightPixelScreen(page)
        cat = pixel_catalog()
        anchors = dict(cat.anchors)
        anchors["copy"] = AnchorSpec("copy", "text:Copy", "control", "Copy")
        kernel = PixelAnchorKernel(
            screen,
            dataclasses.replace(cat, anchors=anchors),
            InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        )
        kernel.goto("http://hover.example/")
        if moves:
            with pytest.raises(Escalation) as exc:
                kernel.click("copy")
            assert exc.value.code == "STALE_PAGE"
            assert page.evaluate("window.copies") == 0
        else:
            kernel.click("copy")
            assert page.evaluate("window.copies") == 1
        assert page.evaluate("window.unders") == 0
    finally:
        context.close()


def test_an_alignment_dropping_a_faint_edge_axis_keeps_its_energy_checked() -> None:
    import numpy as np

    from openadapt.demo_synthesis_pixel import _same_press_shape

    # Across: one strong step in the middle. Down: a faint step (under the
    # edge threshold) along the top row, most of the patch's squared
    # gradient, which the one-pixel shift matching the strong step cuts off.
    gx = np.zeros((24, 24))
    gy = np.zeros((24, 24))
    gx[12, 12] = 100.0
    gy[0, :] = 23.0
    before = (gx, gy)
    moved = np.zeros((24, 24))
    moved[11, 12] = 100.0
    now = (moved, np.zeros((24, 24)))
    assert not _same_press_shape(before, now)
    assert not _same_press_shape(now, before)


# --- Codex R25: a capture bound to its document, a row read whole -------------


@pytest.mark.parametrize("path", ["click", "pager"])
def test_a_navigation_right_after_the_capture_sends_nothing(path: str) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelPager

    # The page changes after the capture was checked, before the point on
    # it is worked out: the new page has a label in the same place.
    screen = _FakeScreen()
    moves: list[tuple[int, int]] = []
    screen.move = lambda x, y: moves.append((x, y))  # type: ignore[method-assign]
    words = [
        OcrWord(text="Open Chart", x=40, y=40, width=100, height=20),
        OcrWord(text="Copy", x=40, y=260, width=60, height=20),
    ]
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    real_point = kernel._anchor_point

    def navigate_then_point(*args: Any, **kwargs: Any) -> Any:
        screen.gen += 1
        return real_point(*args, **kwargs)

    kernel._anchor_point = navigate_then_point  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        if path == "click":
            kernel.click("open_chart")
        else:
            _PixelPager(kernel, copy_anchor="note_copy")._point_at("note_copy")
    assert exc.value.code == "NAVIGATED"
    assert screen.clicks == [] and moves == []


@pytest.mark.parametrize("changes", [True, False], ids=["changes", "stays"])
def test_a_row_whose_text_changes_as_the_pointer_comes_is_not_pressed(
    changes: bool,
) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    # "Note Alpha" reads "Note Beta" once the pointer is on "Note".
    screen = _FakeScreen()
    first = screen.png
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), "#fefefe").save(buf, format="PNG")
    hovered = buf.getvalue()

    def move(x: int, y: int) -> None:
        if changes:
            screen.png = hovered

    screen.move = move  # type: ignore[method-assign]

    def ocr(png: bytes) -> list[Any]:
        second = "Alpha" if png == first else "Beta"
        return [
            OcrWord(text="Note", x=20, y=70, width=50, height=20),
            OcrWord(text=second, x=80, y=70, width=60, height=20),
        ]

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    if changes:
        with pytest.raises(Escalation) as exc:
            kernel.click_row("order_rows", 0)
        assert exc.value.code == "STALE_PAGE"
        assert screen.clicks == []
    else:
        kernel.click_row("order_rows", 0)
        assert len(screen.clicks) == 1


# --- Codex R28: case kept in a row's recheck, conflicting Next controls ----


def test_a_row_whose_identifier_changes_case_as_the_pointer_comes_is_not_pressed() -> (
    None
):
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    # "Note aB12" reads "Note Ab12" once the pointer is on "Note": another
    # record, though alike but for case.
    screen = _FakeScreen()
    first = screen.png
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), "#fefefe").save(buf, format="PNG")
    hovered = buf.getvalue()
    screen.move = lambda x, y: setattr(screen, "png", hovered)  # type: ignore[method-assign]

    def ocr(png: bytes) -> list[Any]:
        return [
            OcrWord(text="Note", x=20, y=70, width=50, height=20),
            OcrWord(
                text="aB12" if png == first else "Ab12", x=80, y=70, width=60, height=20
            ),
        ]

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    with pytest.raises(Escalation) as exc:
        kernel.click_row("order_rows", 0)
    assert exc.value.code == "STALE_PAGE"
    assert screen.clicks == []


# --- Codex R47: the whole list read again once the pointer is on a row -----


@pytest.mark.parametrize("changes", [True, False])
def test_a_list_another_row_of_which_changes_on_hover_is_not_pressed(
    changes: bool,
) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    # Row 0 reads as it did once the pointer is on it, but the row below it
    # turns "Marker A" to "Marker B": another list, so no row of it opens.
    screen = _FakeScreen()
    first = screen.png
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), "#fefefe").save(buf, format="PNG")
    hovered = buf.getvalue()
    screen.move = lambda x, y: setattr(screen, "png", hovered)  # type: ignore[method-assign]

    def ocr(png: bytes) -> list[Any]:
        other = "B" if changes and png != first else "A"
        return [
            OcrWord(text="Order", x=20, y=70, width=50, height=20),
            OcrWord(text="Marker", x=20, y=120, width=60, height=20),
            OcrWord(text=other, x=90, y=120, width=20, height=20),
        ]

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    count, digest = pager.list_snapshot()
    assert count == 2
    if changes:
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert screen.clicks == []
    else:
        pager.open_item(0, digest)
        assert len(screen.clicks) == 1


# --- Codex R48: the target read again last, after the list check ----------


@pytest.mark.parametrize("covers", [True, False])
def test_a_button_that_covers_the_row_while_the_list_is_read_is_not_pressed(
    covers: bool,
) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    # The list read with the pointer on row 0 takes a while; a "Delete"
    # button comes over the row meanwhile. The row is read again off a
    # capture taken after that read, right before the press: no press.
    screen = _FakeScreen()

    def png(color: str) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (400, 200), color).save(buf, format="PNG")
        return buf.getvalue()

    hovered, covered = png("#fefefe"), png("#fdfdfd")
    screen.move = lambda x, y: setattr(screen, "png", hovered)  # type: ignore[method-assign]

    def ocr(shot: bytes) -> list[Any]:
        first = "Delete" if shot == covered else "Order"
        return [
            OcrWord(text=first, x=20, y=70, width=50, height=20),
            OcrWord(text="Marker", x=20, y=120, width=60, height=20),
        ]

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    _count, digest = pager.list_snapshot()
    digest_on = pager._digest_on

    def reading(shot: bytes) -> str:
        got = digest_on(shot)
        if covers and shot == hovered:
            screen.png = covered
        return got

    pager._digest_on = reading  # type: ignore[method-assign]
    if covers:
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest)
        assert exc.value.code == "STALE_PAGE"
        assert screen.clicks == []
    else:
        pager.open_item(0, digest)
        assert len(screen.clicks) == 1


# --- Codex R54: the header read on the press's own capture, whole --------


def _r54_header_pager(header_of: Any) -> tuple[Any, Any, Any]:
    """A two-row pixel list under header ``header_of(shot)`` (its text on
    each capture), the pointer's arrival turning the screen to ``hovered``
    and the hover's list read to ``final``: ``(screen, pager, final)``."""
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()

    def png(color: str) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (400, 200), color).save(buf, format="PNG")
        return buf.getvalue()

    hovered, final = png("#fefefe"), png("#fdfdfd")
    screen.move = lambda x, y: setattr(screen, "png", hovered)  # type: ignore[method-assign]

    def ocr(shot: bytes) -> list[Any]:
        state = "final" if shot == final else "hovered" if shot == hovered else "first"
        return [
            OcrWord(text=header_of(state), x=20, y=16, width=300, height=22),
            OcrWord(text="Order", x=20, y=70, width=50, height=20),
            OcrWord(text="Marker", x=20, y=120, width=60, height=20),
        ]

    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    pager = _PixelListDetailPager(
        kernel, item_anchor="order_rows", identity_anchor="chart_header", fields={}
    )
    digest_on = pager._digest_on

    def reading(shot: bytes) -> str:
        got = digest_on(shot)
        if shot == hovered:
            screen.png = final
        return got

    pager._digest_on = reading  # type: ignore[method-assign]
    return screen, pager, final


@pytest.mark.parametrize("turns", [True, False])
def test_a_header_turned_on_the_last_capture_before_the_press_opens_nothing(
    turns: bool,
) -> None:
    # Codex R54: the row's pixels stay; the header turns "Stone Mira" to
    # "North Cora" while the hovered list is read. The last capture, taken
    # right before the press, showed "North Cora", but only the row was
    # read on it: (45, 80) was pressed. The header is read on that same
    # capture too.
    def header_of(state: str) -> str:
        return "North Cora" if turns and state == "final" else "Stone Mira"

    screen, pager, _final = _r54_header_pager(header_of)
    _count, digest = pager.list_snapshot()
    identity = {"last": "Stone", "first": "Mira"}
    if turns:
        with pytest.raises(Escalation) as exc:
            pager.open_item(0, digest, identity)
        assert exc.value.code == "WRONG_RECORD"
        assert screen.clicks == []
    else:
        pager.open_item(0, digest, identity)
        assert len(screen.clicks) == 1


@pytest.mark.parametrize("state", ["hovered", "final"])
def test_a_header_whose_record_number_turns_as_the_pointer_comes_opens_nothing(
    state: str,
) -> None:
    # Codex R54: only the header's record number turns (ID 100 to ID 200),
    # the authorized name still shown. The whole header is held as it read
    # before the pointer came.
    def header_of(now: str) -> str:
        turned = now == state or (state == "hovered" and now == "final")
        return "Stone Mira ID 200" if turned else "Stone Mira ID 100"

    screen, pager, _final = _r54_header_pager(header_of)
    _count, digest = pager.list_snapshot()
    with pytest.raises(Escalation) as exc:
        pager.open_item(0, digest, {"last": "Stone", "first": "Mira"})
    assert exc.value.code == "WRONG_RECORD"
    assert screen.clicks == []


@pytest.mark.parametrize(
    ("inks", "state"),
    [
        (("#cccccc", "#000000"), None),
        (("#000000", "#cccccc"), None),
        (("#000000", "#000000"), True),
        (("#cccccc", "#cccccc"), False),
        (("#000000",), True),
        (("#cccccc",), False),
    ],
    ids=["dim-then-dark", "dark-then-dim", "both-dark", "both-dim", "dark", "dim"],
)
def test_next_shown_both_enabled_and_disabled_halts(
    inks: tuple[str, ...], state: bool | None
) -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image, ImageDraw

    from openadapt.demo_synthesis_pixel import _PixelPager

    # Each Next's box half inked: #cccccc on white measures 51, black 255,
    # either side of the 140 threshold.
    image = Image.new("RGB", (900, 400), "white")
    draw = ImageDraw.Draw(image)
    words = []
    for i, ink in enumerate(inks):
        x = 100 + 300 * i
        draw.rectangle((x, 255, x + 29, 274), fill=ink)
        words.append(OcrWord(text="Next", x=x, y=255, width=60, height=20))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    screen = _FakeScreen()
    screen.png = buf.getvalue()
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda png: list(words),
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(kernel, next_anchor="note_next")
    if state is None:
        # Ending the list on the dim one would drop the items after the
        # enabled one, unread.
        with pytest.raises(Escalation) as exc:
            pager.next_state()
        assert exc.value.code == "STALE_PAGE"
    else:
        assert pager.next_state() is state
    assert screen.clicks == []


# --- Codex R29: Next dimmed as the pointer comes ---------------------------


def test_next_that_dims_as_the_pointer_comes_is_not_pressed() -> None:
    from openadapt_flow.pixel_prepare_card import OcrWord
    from PIL import Image, ImageDraw

    from openadapt.demo_synthesis_pixel import _PixelPager

    # Next reads the same, in the same box, but its ink turns #cccccc (51,
    # under the 140 threshold) once the pointer is on it: disabled now.
    def shot(ink: str) -> bytes:
        image = Image.new("RGB", (400, 400), "white")
        ImageDraw.Draw(image).rectangle((100, 255, 129, 274), fill=ink)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue()

    screen = _FakeScreen()
    screen.png = shot("#000000")
    dimmed = shot("#cccccc")
    screen.move = lambda x, y: setattr(screen, "png", dimmed)  # type: ignore[method-assign]
    kernel = PixelAnchorKernel(
        screen,  # type: ignore[arg-type]
        pixel_catalog(),
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=lambda png: [OcrWord(text="Next", x=100, y=255, width=60, height=20)],
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(kernel, next_anchor="note_next")
    assert pager.next_state() is True
    pager.point_at_next()
    assert pager.next_state() is False
    with pytest.raises(Escalation) as exc:
        pager.advance()
    assert exc.value.code == "STALE_PAGE"
    assert screen.clicks == []


def test_a_status_outside_the_item_region_is_part_of_the_ocr_digest() -> None:
    # Codex R34: the status sits below the note's region; Next turns only
    # it, "In Error" to "Final", the body and Copy alike: another note.
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    status = AnchorSpec("note_status", "region:10,180,300,34", "control", "Status")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_status": status})

    def digest(shown: str) -> str:
        words = [
            OcrWord(text="HARTWELL,MAREN MRN 123", x=20, y=16, width=300, height=22),
            OcrWord(text="Stable.", x=20, y=116, width=80, height=22),
            OcrWord(text=shown, x=20, y=186, width=80, height=22),
            OcrWord(text="Copy", x=20, y=250, width=50, height=22),
        ]
        kernel = _fake_kernel(_FakeScreen(), cat, words=words)
        pager = _PixelPager(
            kernel,
            item_anchor="note_item",
            next_anchor="note_next",
            copy_anchor="note_copy",
            body_anchor="note_body",
            identity_anchor="chart_header",
            empty_anchor=None,
            fields={"status": "note_status"},
        )
        return pager.page_digest()

    assert digest("In Error") == digest("In  Error")
    assert digest("In Error") != digest("Final")


def test_an_empty_marker_and_no_item_are_seen_on_one_capture() -> None:
    # Codex R35: one capture shows a row beside "No rows", the next one
    # nothing (still loading): neither is a list ended empty.
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis import _ends_empty
    from openadapt.demo_synthesis_pixel import _PixelPager

    cat = pixel_catalog()
    empty = AnchorSpec("note_empty", "text:No rows@10,60,880,100", "control", "None")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "note_empty": empty})
    shown = [
        OcrWord(text="Real row", x=20, y=70, width=80, height=22),
        OcrWord(text="No rows", x=20, y=120, width=80, height=22),
    ]

    def ocr(png: bytes) -> list[Any]:
        return shown if int.from_bytes(png[-4:], "big") % 2 else []

    kernel = PixelAnchorKernel(
        _FakeScreen(changing=True),  # type: ignore[arg-type]
        cat,
        InterruptState(table=LivingBranchTable(), portal_origin=PORTAL),
        ocr_fn=ocr,
        origin="http://127.0.0.1:1",
    )
    pager = _PixelPager(kernel, item_anchor="note_item", empty_anchor="note_empty")
    assert not _ends_empty(pager)
    assert not pager.empty_without_items()


def test_a_detail_pane_left_showing_is_no_part_of_the_list_digest() -> None:
    # Codex R35: the detail last opened stays on screen after Back ("Detail
    # A" where "Previous" was): the list's rows, and so its place, alike.
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    cat = pixel_catalog()
    rows = AnchorSpec("doses", "rows:0,0,400,100", "control", "Dose rows")
    pane = AnchorSpec("pane", "region:0,120,400,60", "control", "Detail pane")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "doses": rows, "pane": pane})

    def digest(texts: list[str], detail: str) -> str:
        words = [
            OcrWord(text=t, x=40, y=20 + 30 * i, width=80, height=20)
            for i, t in enumerate(texts)
        ]
        words.append(OcrWord(text=detail, x=40, y=140, width=120, height=20))
        kernel = _fake_kernel(_FakeScreen(), cat, words=words)
        pager = _PixelListDetailPager(
            kernel, item_anchor="doses", fields={"title": "pane"}
        )
        return pager.page_digest()

    first = digest(["Dose A", "Dose B"], "Previous")
    assert first == digest(["Dose A", "Dose B"], "Detail A")
    assert first != digest(["Dose C", "Dose D"], "Previous")


def test_dialog_controls_stand_apart_for_a_card_builder_without_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R35: openadapt-flow 4.2.0's card builder knows no ``interactive``
    # and joins boxes by their gap alone: two buttons 10 px apart read
    # "Continue Dismiss". Its words are spread so the gap alone parts them.
    import dataclasses

    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    real = card.OcrWord

    @dataclasses.dataclass(frozen=True)
    class OcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0

    words = [
        ocr_word(OcrWord, text="Visit reminder:", x=20, y=20, width=120, height=20),
        ocr_word(OcrWord, text="confirm", x=146, y=20, width=60, height=20),
        ocr_word(
            OcrWord, text="Continue", x=20, y=60, width=90, height=30, interactive=True
        ),
        ocr_word(
            OcrWord, text="Dismiss", x=120, y=60, width=80, height=30, interactive=True
        ),
    ]

    def segments(ws: list[Any]) -> list[list[str]]:
        # As 4.2.0 groups them: Flow's rows with no word marked.
        plain = [
            real(text=w.text, x=w.x, y=w.y, width=w.width, height=w.height) for w in ws
        ]
        return card._group_ocr_rows(plain)

    assert segments(words) == [["Visit reminder: confirm"], ["Continue Dismiss"]]
    monkeypatch.setattr(card, "OcrWord", OcrWord)
    spread = card_ocr_words(words)
    assert [w.text for w in spread] == [w.text for w in words]
    assert segments(spread) == [["Visit reminder: confirm"], ["Continue", "Dismiss"]]

    # A Flow whose OcrWord keeps the mark (4.3 on): the words go as they
    # are, whichever Flow is installed here.
    @dataclasses.dataclass(frozen=True)
    class MarkedOcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0
        interactive: bool = False

    monkeypatch.setattr(card, "OcrWord", MarkedOcrWord)
    assert card_ocr_words(words) == words


def test_staggered_dialog_controls_stand_apart_for_a_card_builder_without_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R36: Approve, Back and Cancel a few pixels off one line each.
    # openadapt-flow 4.2.0 groups rows by a running middle, so all three
    # share one row, 10 px apart: no two controls may be left near enough
    # to join, whichever line each was read on. Codex R39: read on that one
    # row, across, as this tree's builder reads them.
    import dataclasses

    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    real = card.OcrWord

    @dataclasses.dataclass(frozen=True)
    class OcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0

    def control(text: str, x: int, y: int) -> Any:
        return ocr_word(
            OcrWord, text=text, x=x, y=y, width=70, height=20, interactive=True
        )

    words = [
        ocr_word(OcrWord, text="Leave", x=20, y=20, width=50, height=20),
        ocr_word(OcrWord, text="page?", x=76, y=20, width=50, height=20),
        control("Approve", 20, 60),
        control("Back", 180, 68),
        control("Cancel", 100, 74),
    ]

    def segments(ws: list[Any]) -> list[list[str]]:
        plain = [
            real(text=w.text, x=w.x, y=w.y, width=w.width, height=w.height) for w in ws
        ]
        return card._group_ocr_rows(plain)

    assert segments(words) == [["Leave page?"], ["Approve Cancel Back"]]
    monkeypatch.setattr(card, "OcrWord", OcrWord)
    spread = card_ocr_words(words)
    assert [w.text for w in spread] == [w.text for w in words]
    assert segments(spread) == [["Leave page?"], ["Approve", "Cancel", "Back"]]


def test_a_tables_header_row_is_no_list_item() -> None:
    # Codex R36: a table's first row holds its column headers: one data row
    # under it is one item, as the kernel opens it.
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    cat = pixel_catalog()
    table = AnchorSpec("doses", "table:0,0,400,100", "control", "Dose table")
    cat = dataclasses.replace(cat, anchors={**cat.anchors, "doses": table})
    words = [
        OcrWord(text="Dose", x=40, y=20, width=60, height=20),
        OcrWord(text="Status", x=200, y=20, width=60, height=20),
        OcrWord(text="Dose A", x=40, y=50, width=60, height=20),
        OcrWord(text="Open", x=200, y=50, width=60, height=20),
    ]
    kernel = _fake_kernel(_FakeScreen(), cat, words=words)
    pager = _PixelListDetailPager(kernel, item_anchor="doses", fields={})
    assert pager.item_count() == 1
    png = kernel.screenshot()
    assert kernel._anchor_read("doses", 0, png)[1] == "Dose A Open"
    with pytest.raises(Escalation) as exc:
        kernel._anchor_read("doses", 1, png)
    assert exc.value.code == "UNKNOWN_ANCHOR"


def test_a_prompt_read_across_a_control_keeps_its_order_for_a_card_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R37: "Discard" and "changes?" a line apart, a Help button left
    # of and between them. For openadapt-flow 4.2.0 each line is set on a
    # band of its own: the prompt reads "Discard changes?" in order, each
    # control apart.
    import dataclasses

    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    real = card.OcrWord

    @dataclasses.dataclass(frozen=True)
    class OcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0

    def control(text: str, x: int, y: int) -> Any:
        return ocr_word(
            OcrWord, text=text, x=x, y=y, width=60, height=20, interactive=True
        )

    words = [
        ocr_word(OcrWord, text="Discard", x=110, y=20, width=56, height=20),
        control("Help", 10, 28),
        ocr_word(OcrWord, text="changes?", x=171, y=34, width=64, height=20),
        control("Cancel", 20, 80),
        control("OK", 90, 80),
    ]

    def segments(ws: list[Any]) -> list[list[str]]:
        plain = [
            real(text=w.text, x=w.x, y=w.y, width=w.width, height=w.height) for w in ws
        ]
        return card._group_ocr_rows(plain)

    monkeypatch.setattr(card, "OcrWord", OcrWord)
    spread = card_ocr_words(words)
    assert [w.text for w in spread] == [w.text for w in words]
    # The three words of the first line share one middle, the controls
    # under them another.
    assert len({w.y + w.height // 2 for w in spread[:3]}) == 1
    assert len({w.y + w.height // 2 for w in spread}) == 2
    assert segments(spread) == [["Help", "Discard changes?"], ["Cancel", "OK"]]


@pytest.mark.parametrize(
    ("words", "prompt", "options"),
    [
        (
            # Codex R38: Draft and Final are inline controls in the prompt.
            [
                ("Move", 20, 20, 44, False),
                ("from", 70, 20, 40, False),
                ("Draft", 116, 16, 50, True),
                ("to", 172, 20, 18, False),
                ("Final", 196, 16, 46, True),
                ("?", 248, 20, 8, False),
                ("Cancel", 20, 70, 70, True),
                ("OK", 100, 70, 40, True),
            ],
            "Move from Draft to Final ?",
            ["Cancel", "OK"],
        ),
        (
            [
                ("Discard", 20, 20, 60, False),
                ("changes?", 86, 20, 70, False),
                ("Cancel", 20, 70, 70, True),
                ("Discard", 100, 70, 70, True),
            ],
            "Discard changes?",
            ["Cancel", "Discard"],
        ),
        (
            # Continue a control box, Dismiss a word no box was found for.
            [
                ("Visit", 20, 20, 40, False),
                ("reminder:", 66, 20, 80, False),
                ("Continue", 20, 70, 90, True),
                ("Dismiss", 120, 70, 70, False),
            ],
            "Visit reminder:",
            ["Continue", "Dismiss"],
        ),
        (
            # Staggered controls a few pixels off one line, 10 px apart.
            [
                ("Leave", 20, 20, 50, False),
                ("page?", 76, 20, 50, False),
                ("Approve", 20, 60, 70, True),
                ("Back", 100, 68, 70, True),
                ("Cancel", 180, 74, 70, True),
            ],
            "Leave page?",
            ["Approve", "Back", "Cancel"],
        ),
    ],
    ids=["inline-controls", "discard", "control-then-word", "staggered"],
)
def test_a_card_builder_without_the_mark_reads_the_prompt_as_shown(
    words: list[tuple[str, int, int, int, bool]], prompt: str, options: list[str]
) -> None:
    # Codex R38: openadapt-flow 4.2.0 (the launcher's lock) or this tree's,
    # whichever is installed, builds the same card from these words: each
    # control its own option, and the prompt read in its order, inline
    # controls where they are ("Move from Draft to Final ?", never "Draft
    # Final Move from to ?").
    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    shown = [
        ocr_word(text=t, x=x, y=y, width=w, height=20 if not on else 28, interactive=on)
        for t, x, y, w, on in words
    ]
    built = [card._normalize_ocr_word(w) for w in card_ocr_words(shown)]
    got = card._split_prompt_and_options(card._group_ocr_rows(built), field_label="x")
    assert got == (prompt, options, True)


def test_a_card_builder_without_the_mark_keeps_a_line_whose_middles_drift() -> None:
    # Codex R39: "Archive", the control Draft and "now?" share a line, their
    # middles 30, 34 and 20 px down: Flow's running middle takes all three
    # on one line, as this tree's builder or 4.2.0's (the launcher's lock)
    # reads them, never "now?" before Draft.
    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    words = [
        ("Archive", 10, 16, 28, False),
        ("Draft", 70, 16, 36, True),
        ("now?", 130, 12, 16, False),
        ("Cancel", 10, 70, 28, True),
        ("OK", 70, 70, 28, True),
    ]
    shown = [
        ocr_word(text=t, x=x, y=y, width=52, height=h, interactive=on)
        for t, x, y, h, on in words
    ]
    built = [card._normalize_ocr_word(w) for w in card_ocr_words(shown)]
    got = card._split_prompt_and_options(card._group_ocr_rows(built), field_label="x")
    assert got == ("Archive Draft now?", ["Cancel", "OK"], True)


def test_a_card_builder_without_the_mark_keeps_fragments_set_at_one_x_in_order() -> (
    None
):
    # Codex R40: "Sync" (8 px tall) and "now?" (10 px, 8 px lower) start at
    # one x on one line: centered on their line's band, "now?" would sit
    # higher, and 4.2.0 (the launcher's lock), which takes a row's words by
    # x then y, would read "now? Sync". Read as shown, on either builder.
    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    words = [
        ("Sync", 10, 0, 30, 8, False),
        ("now?", 10, 8, 34, 10, False),
        ("Cancel", 10, 60, 52, 20, True),
        ("OK", 80, 60, 52, 20, True),
    ]
    shown = [
        ocr_word(text=t, x=x, y=y, width=w, height=h, interactive=on)
        for t, x, y, w, h, on in words
    ]
    built = [card._normalize_ocr_word(w) for w in card_ocr_words(shown)]
    got = card._split_prompt_and_options(card._group_ocr_rows(built), field_label="x")
    assert got == ("Sync now?", ["Cancel", "OK"], True)


def test_a_card_builder_without_the_mark_keeps_the_gaps_after_a_word_set_apart() -> (
    None
):
    # Codex R41: "Not" and "now" start at one x, "Yes" 19 px past "now": a
    # choice apart (Flow parts words more than 18 px apart on a 12 px
    # line). "now" set 1 px right of "Not" for 4.2.0 (the launcher's lock)
    # moves "Yes" with it, so the two choices stay two, on either builder.
    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import card_ocr_words, ocr_word

    words = [
        ("Apply", 10, 0, 40),
        ("update?", 56, 0, 60),
        ("Not", 10, 60, 15),
        ("now", 10, 60, 20),
        ("Yes", 49, 60, 24),
    ]
    shown = [
        ocr_word(text=t, x=x, y=y, width=w, height=12, interactive=False)
        for t, x, y, w in words
    ]
    built = [card._normalize_ocr_word(w) for w in card_ocr_words(shown)]
    got = card._split_prompt_and_options(card._group_ocr_rows(built), field_label="x")
    assert got == ("Apply update?", ["Not now", "Yes"], True)


def test_a_list_and_detail_screen_goes_back_with_no_back_control(env: Env) -> None:
    # Codex R38: with no back_anchor, the pager goes back as the browser's
    # Back button does: no key Playwright sends (Alt+ArrowLeft, or Cmd+[ on
    # macOS) reaches headless Chromium's own shortcuts.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    p = next(p for p in PATIENTS if p.orders)
    kernel = env.kernel(InterruptState(table=LivingBranchTable(), portal_origin=PORTAL))
    mrn = urllib.parse.quote(p.mrn)
    kernel.goto(f"/orders?mrn={mrn}&page=1")
    kernel.goto(f"/order?mrn={mrn}&id=0&page=1")
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    pager.back()
    assert urllib.parse.urlsplit(env.screens[-1].page.url).path == "/orders"


@pytest.mark.parametrize(
    ("platform", "change", "keys"),
    [
        ("darwin", "", ["Alt+ArrowLeft", "Meta+BracketLeft"]),
        ("darwin", "list", ["Alt+ArrowLeft"]),
        ("darwin", "flicker", ["Alt+ArrowLeft", "Meta+BracketLeft"]),
        ("linux", "", ["Alt+ArrowLeft"]),
    ],
    ids=["mac-unmoved", "mac-moved", "mac-flicker", "linux"],
)
def test_a_screen_with_no_back_of_its_own_is_sent_the_platform_back_key(
    monkeypatch: pytest.MonkeyPatch, platform: str, change: str, keys: list[str]
) -> None:
    # Codex R39: a screen that names no platform is sent Alt+Left first, the
    # Back of Windows and Linux; only from a Mac, the screen unmoved by it,
    # Cmd+[ after. Codex R40: unmoved as read, its words alike: one pixel
    # that flickers meanwhile is no Back.
    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    words = [OcrWord(text="Order 7 detail", x=20, y=16, width=140, height=22)]
    if change:
        # The screen Alt+Left leaves: the list read in place of the detail,
        # or the detail still, one pixel of it changed.
        def press(key: str) -> None:
            screen.keys.append(key)
            screen.png += b"\x01"
            if change == "list":
                words[:] = [OcrWord(text="Orders", x=20, y=16, width=80, height=22)]

        screen.press = press  # type: ignore[method-assign]
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    monkeypatch.setattr(pixel.sys, "platform", platform)
    _PixelListDetailPager(kernel, item_anchor="order_rows", fields={}).back()
    assert screen.keys == keys


def test_a_screen_alt_left_took_to_another_document_is_sent_no_second_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R41: Alt+Left loads another document (the screen's generation
    # grows) that happens to read as the detail did: Back went through, and
    # Cmd+[ after it would go back a second page.
    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    words = [OcrWord(text="Order 7 detail", x=20, y=16, width=140, height=22)]

    def press(key: str) -> None:
        screen.keys.append(key)
        screen.gen += 1

    screen.press = press  # type: ignore[method-assign]
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    _PixelListDetailPager(kernel, item_anchor="order_rows", fields={}).back()
    assert screen.keys == ["Alt+ArrowLeft"]


def test_a_screen_that_moves_on_while_read_again_is_sent_no_second_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R42: the screen's generation grows while it is read after
    # Alt+Left, its words alike: Back went through as it was read, and
    # Cmd+[ after it would go back a second page.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    read = pager._screen_read
    reads: list[str] = []

    def reading() -> str:
        got = read()
        reads.append(got)
        if len(reads) == 2:
            screen.gen += 1
        return got

    pager._screen_read = reading  # type: ignore[method-assign]
    pager.back()
    assert len(reads) == 2
    assert screen.keys == ["Alt+ArrowLeft"]


def test_a_screen_that_moves_on_while_checked_for_errors_is_sent_no_second_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R43: the screen's generation grows while the second step looks
    # for an error message, after the generation was last asked: Back went
    # through then, and Cmd+[ sent after that look would go back a second
    # page. Asked right before the key is sent, it is never sent.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    check = kernel.error_banner_visible
    checks: list[bool] = []

    def checking(*args: Any, **kwargs: Any) -> bool:
        got = check(*args, **kwargs)
        checks.append(got)
        if len(checks) == 2:
            screen.gen += 1
        return got

    kernel.error_banner_visible = checking  # type: ignore[method-assign]
    pager.back()
    assert len(checks) == 2
    assert screen.keys == ["Alt+ArrowLeft"]


def test_a_back_key_is_sent_with_the_document_it_was_meant_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R43: a screen whose press takes expected_generation is given
    # the document Back was meant for, to check right before it sends the
    # key: each Back key carries the generation first read.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    class _Checking(_FakeScreen):
        def __init__(self) -> None:
            super().__init__()
            self.expected: list[int | None] = []

        def press(self, key: str, expected_generation: int | None = None) -> None:
            self.expected.append(expected_generation)
            super().press(key)

    screen = _Checking()
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    pager.back()
    assert screen.keys == ["Alt+ArrowLeft", "Meta+BracketLeft"]
    assert screen.expected == [1, 1]


@pytest.mark.parametrize(
    ("said", "keys"),
    [("win32", ["Alt+ArrowLeft"]), ("darwin", ["Meta+BracketLeft"])],
)
def test_a_screen_naming_its_platform_is_sent_that_platform_s_back_key(
    monkeypatch: pytest.MonkeyPatch, said: str, keys: list[str]
) -> None:
    # Codex R39: a simulated Windows screen driven from a Mac, its own
    # press and no back(), goes back with Alt+Left, never Cmd+[.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    screen.platform = said  # type: ignore[attr-defined]
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    _PixelListDetailPager(kernel, item_anchor="order_rows", fields={}).back()
    assert screen.keys == keys


@pytest.mark.parametrize("list_detail", [False, True], ids=["pager", "list-detail"])
def test_a_table_showing_only_its_headers_beside_the_marker_ends_empty(
    list_detail: bool,
) -> None:
    # Codex R37: an OCR table with its column headers and no row under
    # them, "No rows" shown apart: no item shows, and the list ends empty.
    import dataclasses

    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis import _ends_empty
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager, _PixelPager

    cat = pixel_catalog()
    table = AnchorSpec("doses", "table:0,0,400,100", "control", "Dose table")
    empty = AnchorSpec("none", "text:No rows@0,120,400,60", "control", "None")
    cat = dataclasses.replace(
        cat, anchors={**cat.anchors, "doses": table, "none": empty}
    )
    words = [
        OcrWord(text="Dose", x=40, y=20, width=60, height=20),
        OcrWord(text="Status", x=200, y=20, width=60, height=20),
        OcrWord(text="No rows", x=40, y=140, width=80, height=20),
    ]
    kernel = _fake_kernel(_FakeScreen(), cat, words=words)
    cls = _PixelListDetailPager if list_detail else _PixelPager
    pager = cls(kernel, item_anchor="doses", empty_anchor="none", fields={})
    assert pager.has_item() is False
    assert pager.is_empty() is True
    assert pager.empty_without_items() is True
    assert _ends_empty(pager) is True
    if list_detail:
        assert pager.item_count() == 0
    # One data row under the headers is an item.
    row = OcrWord(text="Dose A", x=40, y=50, width=60, height=20)
    kernel = _fake_kernel(_FakeScreen(), cat, words=[*words, row])
    pager = cls(kernel, item_anchor="doses", empty_anchor="none", fields={})
    assert pager.has_item() is True
    assert _ends_empty(pager) is False


def test_a_screen_that_moves_on_while_first_read_is_sent_no_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex R44: the screen's generation grows while it is first read,
    # before any Back: it has left the document Back was meant for, so the
    # document it shows now is sent no key at all.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "darwin")
    pager = _PixelListDetailPager(kernel, item_anchor="order_rows", fields={})
    read = pager._screen_read
    reads: list[str] = []

    def reading() -> str:
        got = read()
        reads.append(got)
        if len(reads) == 1:
            screen.gen += 1
        return got

    pager._screen_read = reading  # type: ignore[method-assign]
    pager.back()
    assert screen.keys == []


class _NativeBack(_FakeScreen):
    """A screen with its own ``back``, told the document it is meant for."""

    def __init__(self) -> None:
        super().__init__()
        self.backs: list[int | None] = []

    def back(self, expected_generation: int | None = None) -> None:
        self.backs.append(expected_generation)


@pytest.mark.parametrize("moves", [False, True], ids=["held", "moved"])
@pytest.mark.parametrize("kind", ["native", "win32", "unnamed"])
def test_every_back_is_meant_for_the_document_first_shown(
    monkeypatch: pytest.MonkeyPatch, kind: str, moves: bool
) -> None:
    # Codex R44: each way Back goes (the screen's own back(), the key of
    # the platform it names, the keys of the platform it runs on) carries
    # the generation asked before anything else is looked at, and is sent
    # nothing once the screen has moved on while its step looked for an
    # error message.
    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen: _FakeScreen = _NativeBack() if kind == "native" else _FakeScreen()
    if kind == "win32":
        screen.platform = "win32"  # type: ignore[attr-defined]
    kernel = _fake_kernel(screen, pixel_catalog())
    monkeypatch.setattr(pixel.sys, "platform", "win32")
    check = kernel.error_banner_visible

    def checking(*args: Any, **kwargs: Any) -> bool:
        got = check(*args, **kwargs)
        if moves:
            screen.gen += 1
        return got

    kernel.error_banner_visible = checking  # type: ignore[method-assign]
    _PixelListDetailPager(kernel, item_anchor="order_rows", fields={}).back()
    if kind == "native":
        assert screen.backs == ([] if moves else [1])  # type: ignore[attr-defined]
    else:
        assert screen.keys == ([] if moves else ["Alt+ArrowLeft"])


@pytest.mark.parametrize("moves", [False, True], ids=["held", "moved"])
def test_a_back_control_is_clicked_only_on_the_document_first_shown(
    monkeypatch: pytest.MonkeyPatch, moves: bool
) -> None:
    # Codex R45: with a Back control (back_anchor), the generation is asked
    # before anything else is looked at too: a screen that moves on while
    # the step looks for an error message is clicked nowhere, never at
    # the control found on the document it moved to.
    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    screen = _FakeScreen()
    words = [OcrWord(text="Open Chart", x=40, y=80, width=60, height=18)]
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    check = kernel.error_banner_visible

    def checking(*args: Any, **kwargs: Any) -> bool:
        got = check(*args, **kwargs)
        if moves:
            screen.gen += 1
        return got

    kernel.error_banner_visible = checking  # type: ignore[method-assign]
    pager = _PixelListDetailPager(
        kernel, item_anchor="order_rows", back_anchor="open_chart", fields={}
    )
    pager.back()
    assert screen.clicks == ([] if moves else [(70, 89)])


class _NoGenerationScreen(_FakeScreen, pixel.PixelScreen):
    """A screen declared a :class:`PixelScreen` that leaves out
    ``generation``, so it inherits the protocol's empty one."""


_NoGenerationScreen.generation = pixel.PixelScreen.generation  # type: ignore[method-assign]


class _NoneGenerationScreen(_FakeScreen):
    """A screen whose ``generation`` answers None once the kernel holds it."""

    tells = True

    def generation(self) -> int:
        return self.gen if self.tells else None  # type: ignore[return-value]


def test_a_screen_that_tells_no_document_is_never_sent_back() -> None:
    # Codex R46: a PixelScreen inheriting the protocol's empty generation()
    # passed callable() and answered None, so Back taken on document 1 was
    # clicked at (70, 89) on document 2: None == None. The inherited stub
    # is refused up front, and a generation of None halts NAVIGATED before
    # any Back is sent.
    from openadapt_flow.pixel_prepare_card import OcrWord

    from openadapt.demo_synthesis_pixel import _PixelListDetailPager

    with pytest.raises(ValueError, match="generation"):
        _fake_kernel(_NoGenerationScreen(), pixel_catalog())
    screen = _NoneGenerationScreen()
    words = [OcrWord(text="Open Chart", x=40, y=80, width=60, height=18)]
    kernel = _fake_kernel(screen, pixel_catalog(), words=words)
    check = kernel.error_banner_visible

    def checking(*args: Any, **kwargs: Any) -> bool:
        got = check(*args, **kwargs)
        screen.gen += 1
        screen.tells = False
        return got

    kernel.error_banner_visible = checking  # type: ignore[method-assign]
    pager = _PixelListDetailPager(
        kernel, item_anchor="order_rows", back_anchor="open_chart", fields={}
    )
    with pytest.raises(Escalation) as exc:
        pager.back()
    assert exc.value.code == "NAVIGATED"
    assert screen.clicks == []
