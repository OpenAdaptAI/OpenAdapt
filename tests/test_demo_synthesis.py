"""Regression tests for the PHI-egress, sandbox and runtime fixes in demo synthesis.

Each test pins one finding from the adversarial review of
``openadapt/demo_synthesis.py``. Most run without a browser; the few that need
a real DOM use headless Chromium and skip when it is not installed.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_kernel.egress_guard")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from openadapt_kernel.egress_guard import (  # noqa: E402
    EgressPolicy,
    inspect_outbound_payload,
)

from openadapt.demo_synthesis import (  # noqa: E402
    AnchorCatalog,
    AnchorSpec,
    BatchQueueRunner,
    DemoTrace,
    Escalation,
    FormatPreservingPhiShifter,
    InterruptState,
    ModalSnapshot,
    NameParam,
    PlaywrightAnchorKernel,
    TraceSynthesizer,
    _identity_matches,
    assemble_output,
    canonical_json,
    collect_paginated,
    compile_record_program,
    parse_record,
    record_to_json,
    shift_trace,
    verify_record_program_ast,
)
from openadapt.transducer_concurrency import SharedWorkLease  # noqa: E402

SECRET = b"demo-synthesis-regression-secret"
TODAY = dt.date(2026, 12, 1)
HEAD = "def process_record(record, ctx):\n"
SCHEMA = {"row_id": "label", "name": "name"}
OUT_SCHEMA = {"status": "label"}

PROGRAM = """
def process_record(record, ctx):
    ctx.fill("search", record.name.last)
    ctx.click("go")
    return {"status": "OK"}
"""


class StubTransport:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.sent: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.sent.append(prompt)
        return self.reply


def _catalog(**descriptions: str) -> AnchorCatalog:
    specs = [
        AnchorSpec("search", "#search", "input", descriptions.get("search", "")),
        AnchorSpec("go", "#go", "button", descriptions.get("go", "")),
        AnchorSpec("status_text", "#status", "text", value_type="label"),
        AnchorSpec("close", "#close", "button"),
    ]
    return AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="search",
        close_anchors=("close",),
    )


PEOPLE = [("Tanaka", "Tomas"), ("Zielinski", "Zara"), ("Haddad", "Viktor")]


def _traces(extra_events: list[dict[str, Any]] | None = None) -> list[DemoTrace]:
    traces = []
    for i, (last, first) in enumerate(PEOPLE, start=1):
        record = parse_record({"row_id": f"D{i}", "name": f"{last}, {first}"}, SCHEMA)
        events = [
            {"op": "fill", "anchor": "search", "value": last},
            {"op": "click", "anchor": "go"},
            *(extra_events or []),
        ]
        traces.append(
            DemoTrace(record_to_json(record, SCHEMA), events, {"status": "OK"})
        )
    return traces


def _synthesize(
    tmp_path: Path,
    *,
    narration: str = "Search for the person and click go.",
    catalog: AnchorCatalog | None = None,
    traces: list[DemoTrace] | None = None,
) -> tuple[str, Any]:
    transport = StubTransport(PROGRAM)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SECRET, today_ref=TODAY),
        catalog=catalog or _catalog(),
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration=narration,
    )
    result = synth.synthesize(
        traces or _traces(),
        replay=lambda code, trace: trace.output,
        held_out_index=2,
        allowed_literals=("OK",),
    )
    return transport.sent[0], result


# ---------------------------------------------------------------------------
# 1. P0: PHI approves itself
# ---------------------------------------------------------------------------


def test_narration_phi_is_not_whitelisted_into_the_egress_vocabulary(
    tmp_path: Path,
) -> None:
    narration = (
        "Search for the person and click go. Patient Okonkwo was seen "
        "2026-03-04, chart https://ehr.example/p/731942 MRN A12345X."
    )
    wire, _ = _synthesize(tmp_path, narration=narration)
    low = wire.casefold()
    for leaked in (
        "okonkwo",
        "2026-03-04",
        "https",
        "ehr.example",
        "731942",
        "a12345x",
    ):
        assert leaked not in low, leaked
    # The ordinary instruction words still reach the model.
    assert "search for the person" in low


def test_catalog_description_phi_is_not_whitelisted(tmp_path: Path) -> None:
    catalog = _catalog(go="Opens the chart of Okonkwo Adaeze")
    wire, _ = _synthesize(tmp_path, catalog=catalog)
    assert "okonkwo" not in wire.casefold() and "adaeze" not in wire.casefold()


def test_screen_label_value_does_not_approve_itself(tmp_path: Path) -> None:
    read = {"op": "read_text", "anchor": "status_text", "result": "Okonkwo Adaeze"}
    wire, _ = _synthesize(tmp_path, traces=_traces([read]))
    assert "okonkwo" not in wire.casefold() and "adaeze" not in wire.casefold()


# ---------------------------------------------------------------------------
# 2. P0: structured identifiers survive shifting
# ---------------------------------------------------------------------------


def test_joined_name_pair_of_common_words_is_shifted() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    shifter.register_name(NameParam("WARD", "MAY"))
    for text in ("Search WARD-MAY now", "label may_ward", "WARD/MAY", "Ward.May"):
        out = shifter.shift_text(text).casefold()
        assert "ward" not in out and "may" not in out, (text, out)
    # Lone everyday words in free text still carry no identity.
    assert shifter.shift_text("Follow up in May.") == "Follow up in May."


def test_structured_name_values_are_always_shifted() -> None:
    catalog = _catalog()
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    trace = DemoTrace(
        {"row_id": "D1", "name": {"last": "WARD", "first": "MAY"}},
        [
            {"op": "fill", "anchor": "search", "value": "WARD"},
            {
                "op": "read_text",
                "anchor": "status_text",
                "result": "Found WARD-MAY",
            },
        ],
        {"status": "OK"},
    )
    out = shift_trace(
        trace,
        shifter,
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        catalog=catalog,
    )
    events = canonical_json(out["events"]).casefold()
    assert "ward" not in events and "may" not in events, events


def test_non_latin_names_are_shifted() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    name = NameParam("王", "小明")
    fake = shifter.shift_name(name)
    assert "王" not in fake.last and "小明" not in fake.first
    cyr = NameParam("Иванов", "Иван")
    shifter.register_name(cyr)
    out = shifter.shift_text("Пациент Иванов осмотрен")
    assert "Иванов" not in out
    lat = shifter.shift_name(NameParam("Łukasiewicz", "Zoë"))
    assert "Ł" not in lat.last and "ë" not in lat.first


def test_alphanumeric_identifiers_shift_letters_and_digits() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    raw = "AB12CD-9x"
    out = shifter.shift_identifier(raw)
    assert len(out) == len(raw) and out[6] == "-"
    assert out[:2].isupper() and out[2:4].isdigit() and out[4:6].isupper()
    assert out[7].isdigit() and out[8].islower()
    assert "AB" not in out and "CD" not in out and out != raw
    assert shifter.shift_identifier(raw) == out  # stable


# ---------------------------------------------------------------------------
# 3. P0: numeric leaves
# ---------------------------------------------------------------------------


def test_numeric_leaves_in_unhandled_results_are_shifted() -> None:
    catalog = _catalog()
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    trace = DemoTrace(
        {"row_id": "D1", "name": {"last": "Tanaka", "first": "Tomas"}},
        [
            {
                "op": "custom_lookup",
                "anchor": "go",
                "result": {"mrn": 731942, "rows": [{"acct": 5551234, "ok": True}]},
            },
            {"op": "read_text", "anchor": "status_text", "result": 8675309},
        ],
        {"status": "OK"},
    )
    out = shift_trace(
        trace, shifter, input_schema=SCHEMA, output_schema=OUT_SCHEMA, catalog=catalog
    )
    wire = canonical_json(out)
    for real in ("731942", "5551234", "8675309"):
        assert real not in wire, real
    assert out["events"][0]["result"]["rows"][0]["ok"] is True


def test_egress_guard_checks_numeric_leaves_when_asked() -> None:
    payload = {"result": {"mrn": 731942}}
    assert inspect_outbound_payload(payload, EgressPolicy()).allowed  # default kept
    verdict = inspect_outbound_payload(
        payload, EgressPolicy(inspect_numeric_leaves=True)
    )
    assert not verdict.allowed and "731942" in verdict.rejected_tokens


def test_synthesizer_never_sends_an_integer_mrn(tmp_path: Path) -> None:
    lookup = {"op": "custom_lookup", "anchor": "go", "result": {"mrn": 731942}}
    wire, _ = _synthesize(tmp_path, traces=_traces([lookup]))
    assert "731942" not in wire


# ---------------------------------------------------------------------------
# 4. P1: implicit attribute reads and builtin rebinding
# ---------------------------------------------------------------------------


def _violations(code: str, tainted: tuple[str, ...] = ()) -> tuple[str, ...]:
    return verify_record_program_ast(
        code, catalog=_catalog(), input_fields=SCHEMA, tainted_literals=tainted
    ).violations


def test_match_statement_is_rejected() -> None:
    code = (
        HEAD
        + "    match ctx:\n"
        + "        case str(page=p):\n"
        + "            return {}\n"
        + "    return {}\n"
    )
    assert "forbidden_syntax:Match" in _violations(code)


@pytest.mark.parametrize(
    "body",
    [
        "    len = ctx.read_text\n    return {}\n",
        "    for str in [1]:\n        pass\n    return {}\n",
        "    x = [int for int in [1]]\n    return {}\n",
        "    len, y = 1, 2\n    return {}\n",
    ],
)
def test_builtin_rebinding_is_rejected(body: str) -> None:
    assert "builtin_rebinding" in _violations(HEAD + body)


# ---------------------------------------------------------------------------
# 5. P1: loop, literal and runtime work limits
# ---------------------------------------------------------------------------


def test_comprehension_range_bound_is_checked() -> None:
    code = HEAD + "    x = [i for i in range(1001)]\n    return {}\n"
    assert "range_bound_too_large" in _violations(code)


class _ListCtx:
    def __init__(self, n: int) -> None:
        self.n = n

    def read_table(self, anchor: str) -> list[dict[str, str]]:
        return [{"a": str(i)} for i in range(self.n)]


def test_comprehension_over_more_than_the_loop_bound_escalates_at_runtime() -> None:
    code = (
        HEAD
        + "    rows = ctx.read_table('status_text')\n"
        + "    out = [r for r in rows]\n"
        + "    return {'status': str(len(out))}\n"
    )
    program = compile_record_program(code, catalog=_catalog(), input_fields=SCHEMA)
    record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
    assert program(record, _ListCtx(1000)) == {"status": "1000"}
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        program(record, _ListCtx(1001))


def test_total_runtime_work_is_bounded() -> None:
    code = (
        HEAD
        + "    total = 0\n"
        + "    for i in range(1000):\n"
        + "        for j in range(1000):\n"
        + "            total = total + 1\n"
        + "    return {'status': str(total)}\n"
    )
    program = compile_record_program(code, catalog=_catalog(), input_fields=SCHEMA)
    record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        program(record, object())


def test_split_tainted_literal_is_folded_and_caught() -> None:
    code = HEAD + "    ctx.fill('search', 'NAKA' + 'MURA')\n    return {}\n"
    assert "tainted_demo_literal" in _violations(code, tainted=("NAKAMURA",))
    split_date = HEAD + "    ctx.fill('search', '01/02/' + '2026')\n    return {}\n"
    assert "hardcoded_date_literal" in _violations(split_date)


@pytest.mark.parametrize("literal", ["2026-01-02", "01-02-2026", "2026/01/02"])
def test_iso_and_other_date_literals_are_rejected(literal: str) -> None:
    code = HEAD + f"    ctx.fill('search', '{literal}')\n    return {{}}\n"
    assert "hardcoded_date_literal" in _violations(code)


# ---------------------------------------------------------------------------
# 6. P1: batch execution keeps the synthesis restrictions
# ---------------------------------------------------------------------------


def test_restricted_catalog_does_not_inject_unused_close_anchors() -> None:
    restricted = _catalog().restricted_to({"search", "go"})
    assert "close" not in restricted
    assert set(restricted.anchors) == {"search", "go"}


def test_batch_loads_the_synthesis_anchor_and_taint_restrictions(
    tmp_path: Path,
) -> None:
    from openadapt.demo_synthesis import load_synthesized_program, save_program

    _, result = _synthesize(tmp_path)
    assert set(result.allowed_anchors) == {"search", "go"}
    program_path = tmp_path / "program.py"
    meta_path = save_program(result, program_path)
    meta_text = meta_path.read_text()
    for last, first in PEOPLE:  # taint is stored as salted digests, not names
        assert last not in meta_text and first not in meta_text

    full = _catalog()
    load_synthesized_program(program_path, catalog=full, input_fields=SCHEMA)

    # A program that clicks an anchor never demonstrated is refused.
    program_path.write_text(HEAD + "    ctx.click('close')\n    return {}\n")
    with pytest.raises(Escalation, match="PROGRAM_META_MISMATCH|unknown_anchor_id"):
        load_synthesized_program(program_path, catalog=full, input_fields=SCHEMA)

    # A tainted demonstration value is refused at batch time too.
    tainted = HEAD + "    ctx.fill('search', 'Zielinski')\n    return {}\n"
    program_path.write_text(tainted)
    meta = json.loads(meta_text)
    import hashlib

    meta["program_sha256"] = hashlib.sha256(tainted.encode()).hexdigest()
    meta_path.write_text(json.dumps(meta))
    with pytest.raises(Escalation, match="tainted_demo_literal"):
        load_synthesized_program(program_path, catalog=full, input_fields=SCHEMA)

    # No metadata: fail closed instead of compiling unrestricted.
    meta_path.unlink()
    with pytest.raises(Escalation, match="PROGRAM_META_MISSING"):
        load_synthesized_program(program_path, catalog=full, input_fields=SCHEMA)


# ---------------------------------------------------------------------------
# 8. P1: identity must match whole tokens
# ---------------------------------------------------------------------------


def test_identity_match_uses_whole_tokens() -> None:
    expected = {"last": "Long", "mrn": "123"}
    assert not _identity_matches("Longer 91234", expected)
    assert not _identity_matches("LONG, AMY 1234", expected)
    assert _identity_matches("LONG, AMY MRN 123", expected)
    assert _identity_matches(
        "Garcia-Lopez, Mary Ann 123", {"l": "Garcia-Lopez", "m": "123"}
    )


class _OnePagePager:
    def identity_text(self) -> str:
        return "Longer 91234"

    def is_empty(self) -> bool:
        return False


def test_collect_paginated_refuses_a_substring_identity() -> None:
    with pytest.raises(Escalation, match="WRONG_RECORD"):
        collect_paginated(_OnePagePager(), identity={"last": "Long", "mrn": "123"})


# ---------------------------------------------------------------------------
# 9 and 10. P1: batch runner commits and file names
# ---------------------------------------------------------------------------


class _Loc:
    def count(self) -> int:
        return 1

    @property
    def first(self) -> _Loc:
        return self

    def is_visible(self) -> bool:
        return True


class _Page:
    def locator(self, selector: str) -> _Loc:
        return _Loc()

    def wait_for_timeout(self, ms: int) -> None:
        return None


class FakeKernel:
    """Just enough of PlaywrightAnchorKernel for BatchQueueRunner."""

    def __init__(self, catalog: AnchorCatalog) -> None:
        self.catalog = catalog
        self.page = _Page()
        self.interrupts = InterruptState(table=None, portal_origin="records.example")
        self.rejections = 0
        self.commits_sent = 0
        self.clicks: list[str] = []
        self.on_click: Any = None

    def clear_interrupts(self) -> int:
        return 0

    def probe_modal(self) -> ModalSnapshot | None:
        return None

    def error_banner_visible(self) -> bool:
        return False

    def screenshot(self) -> bytes:
        return b"png"

    def is_visible(self, anchor_id: str) -> bool:
        return True

    def wait(self, seconds: float) -> None:
        return None

    def click(self, anchor_id: str) -> None:
        self.clicks.append(anchor_id)
        if self.catalog.spec(anchor_id).commits:
            self.commits_sent += 1
        if self.on_click is not None:
            self.on_click(anchor_id)


def _write_catalog() -> AnchorCatalog:
    specs = [
        AnchorSpec("home", "#home"),
        AnchorSpec("save", "#save", "button", commits=True),
    ]
    return AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="home",
    )


def _runner(
    tmp_path: Path, kernel: FakeKernel, program: Any, **kw: Any
) -> tuple[BatchQueueRunner, SharedWorkLease]:
    lease = SharedWorkLease(tmp_path / "lease.sqlite", ttl_s=10.0)
    runner = BatchQueueRunner(
        program=program,
        kernel=kernel,  # type: ignore[arg-type]
        input_schema={"row_id": "label"},
        key_field="row_id",
        lease=lease,
        app="records.example",
        output_dir=tmp_path / "out",
        signing_key=Ed25519PrivateKey.generate(),
        **kw,
    )
    return runner, lease


def _save_program(record: Any, ctx: Any) -> dict[str, Any]:
    ctx.click("save")
    return {"status": "OK"}


def test_rejected_save_is_not_committed_even_if_the_program_says_ok(
    tmp_path: Path,
) -> None:
    kernel = FakeKernel(_write_catalog())

    def rejected(anchor: str) -> None:
        # The app answered the save with an error that has since cleared;
        # the screen is clean and the program goes on to return OK.
        kernel.rejections += 1

    kernel.on_click = rejected
    runner, lease = _runner(tmp_path, kernel, _save_program)
    report = runner.run([{"row_id": "r1"}])
    outcome = report.outcomes[0]
    assert outcome.status != "OK", outcome
    rec = lease.status("records.example", "r1")
    assert rec is not None and rec.state.value != "COMMITTED"
    assert not list((tmp_path / "out" / "results").glob("*.json"))


class _Crystallizer:
    def __init__(self) -> None:
        self.calls = 0

    def crystallize(self, snapshot: Any, *, known_phi_values: Any) -> None:
        self.calls += 1


def test_unseen_dialog_after_a_write_leaves_the_row_uncertain(tmp_path: Path) -> None:
    kernel = FakeKernel(_write_catalog())

    def dialog_after_save(anchor: str) -> None:
        raise Escalation("UNSEEN_MODAL", "no approved branch", ModalSnapshot([], []))

    kernel.on_click = dialog_after_save
    crystallizer = _Crystallizer()
    runner, lease = _runner(tmp_path, kernel, _save_program, crystallizer=crystallizer)
    report = runner.run([{"row_id": "r1"}])
    assert kernel.clicks == ["save"], "the write must not be sent twice"
    assert report.outcomes[0].status == "UNCERTAIN"
    rec = lease.status("records.example", "r1")
    assert rec is not None and rec.uncertain and rec.state.value == "PENDING"


def test_keys_that_slug_the_same_do_not_overwrite_each_other(tmp_path: Path) -> None:
    kernel = FakeKernel(_catalog_home_only())

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        return {"status": "OK", "which": record.row_id}

    runner, _ = _runner(tmp_path, kernel, program)
    report = runner.run([{"row_id": "A/B"}, {"row_id": "A_B"}])
    assert [o.status for o in report.outcomes] == ["OK", "OK"]
    assert len(list((tmp_path / "out" / "results").glob("*.json"))) == 2
    assert len(list((tmp_path / "out" / "receipts").glob("*.json"))) == 2
    lines = assemble_output(tmp_path / "out", ["A/B", "A_B"]).splitlines()
    assert [json.loads(line)["which"] for line in lines] == ["A/B", "A_B"]


def _catalog_home_only() -> AnchorCatalog:
    return AnchorCatalog(
        portal_origin="records.example",
        anchors={"home": AnchorSpec("home", "#home")},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="home",
    )


# ---------------------------------------------------------------------------
# 7. P1: hidden first modal, error banners, post-navigation origin (browser)
# ---------------------------------------------------------------------------

_PAGES = {
    "/hidden-first": (
        '<div class="modal" style="display:none"><div class="title">Old</div>'
        '<button class="option">Gone</button></div>'
        '<div class="modal"><div class="title">Confirm discharge?</div>'
        '<button class="option">Yes</button><button class="option">No</button></div>'
        '<button id="go">Go</button>'
    ),
    "/banner": (
        '<div role="alert"></div>'
        '<button id="go" onclick="document.getElementById(\'err\').hidden=false">'
        'Save</button><div id="err" class="alert-danger" hidden>Save failed</div>'
    ),
    "/reject": (
        "<button id=\"go\" onclick=\"fetch('/save', {method: 'POST', body: 'x'})\">"
        "Save</button>"
    ),
    "/modal": (
        '<div class="modal"><div class="title">Confirm discharge?</div>'
        '<button class="option" onclick="this.closest(\'.modal\').remove()">Yes'
        '</button></div><button id="go">Go</button>'
    ),
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        body = _PAGES.get(self.path.split("?")[0], "<p>home</p>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = b'{"status": "error"}'
        self.send_response(422)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.fixture(scope="module")
def browser_site() -> Any:
    sync_api = pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:  # noqa: BLE001 - missing browser build
                pytest.skip(f"Chromium is not installed for Playwright: {exc}")
            yield browser, server.server_port
            browser.close()
    finally:
        server.shutdown()


class _RecordingTable:
    """Answers any dialog with "Yes", but only for the configured portal."""

    def __init__(self) -> None:
        self.origins: list[str] = []

    def match(self, *, modal_ocr_words: Any, observed_options: Any, portal_origin: str):
        self.origins.append(portal_origin)
        if portal_origin != "records.example":
            return None

        class Branch:
            branch_id = "b1"
            chosen_option = "Yes"

        return Branch()


def _kernel(browser: Any, port: int, path: str, table: Any = None) -> Any:
    page = browser.new_context().new_page()
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={"go": AnchorSpec("go", "#go", "button")},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="go",
    )
    state = InterruptState(table=table, portal_origin="records.example")
    kernel = PlaywrightAnchorKernel(page, catalog, state, timeout_ms=3000)
    kernel.goto(f"http://127.0.0.1:{port}{path}")
    return kernel


def test_probe_skips_a_hidden_first_modal(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/hidden-first")
    try:
        snap = kernel.probe_modal()
        assert snap is not None and snap.options == ["Yes", "No"]
    finally:
        kernel.page.context.close()


def test_visible_error_banner_halts_the_next_action(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/banner")
    try:
        with pytest.raises(Escalation, match="ERROR_BANNER"):
            kernel.click("go")
        assert kernel.rejections == 1
        with pytest.raises(Escalation, match="ERROR_BANNER"):
            kernel.click("go")  # still on screen: the next action halts too
    finally:
        kernel.page.context.close()


def test_branch_matching_uses_the_page_origin_after_navigation(
    browser_site: Any,
) -> None:
    browser, port = browser_site
    table = _RecordingTable()
    kernel = _kernel(browser, port, "/", table)
    try:
        kernel.page.goto(f"http://127.0.0.1:{port}/modal")
        assert kernel.clear_interrupts() == 1  # same origin: answered
        kernel.page.goto(f"http://localhost:{port}/modal")
        with pytest.raises(Escalation, match="UNSEEN_MODAL"):
            kernel.clear_interrupts()
        assert table.origins[-1] == f"http://localhost:{port}"
    finally:
        kernel.page.context.close()


def test_write_the_server_refuses_is_counted_and_stays_counted(
    browser_site: Any,
) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/reject")
    try:
        try:
            kernel.click("go")
        except Escalation as esc:
            assert esc.code == "WRITE_REJECTED"
        kernel.page.wait_for_timeout(300)
        # A later clean screen does not undo the refusal the runner checks.
        assert kernel.rejections == 1
    finally:
        kernel.page.context.close()
