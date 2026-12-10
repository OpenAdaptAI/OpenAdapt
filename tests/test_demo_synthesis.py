"""Regression tests for the PHI-egress, sandbox and runtime fixes in demo synthesis.

Each test pins one finding from the adversarial review of
``openadapt/demo_synthesis.py``. Most run without a browser; the few that need
a real DOM use headless Chromium and skip when it is not installed.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import re
import threading
import time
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
    item_digest_of,
    item_file_name,
    load_synthesized_program,
    parse_record,
    program_bundle_sha256,
    record_to_json,
    save_program,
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


def test_default_egress_guard_blocks_nested_integer_mrns() -> None:
    for payload in (
        {"result": {"mrn": 731942}},
        {"rows": [{"acct": 5551234}]},
        {"result": {"mrn": 731942.0}},
        [123],
    ):
        verdict = inspect_outbound_payload(payload, EgressPolicy())
        assert not verdict.allowed, payload
    # Layout, counts, scores and HTTP status still pass by default.
    structural = {
        "bbox": {"x": 640, "y": 1200, "width": 320, "height": 48},
        "count": 3,
        "status_code": 422,
        "confidence": 0.93,
        "turn": 7,
        "ok": True,
    }
    keys = frozenset({"bbox", "x", "y", "count", "confidence"})
    policy = EgressPolicy(extra_allowed_tokens=keys)  # numbers still inspected
    assert policy.inspect_numeric_leaves
    assert inspect_outbound_payload(structural, policy).allowed
    # Opting out keeps the old string-only behaviour.
    off = EgressPolicy(inspect_numeric_leaves=False)
    assert inspect_outbound_payload({"result": {"mrn": 731942}}, off).allowed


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
    meta["bundle_sha256"] = program_bundle_sha256(tainted, meta)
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


def test_identifiers_with_digits_match_with_their_case() -> None:
    # aB12 and Ab12 are two identifiers: only the digits make one an ID.
    assert not _identity_matches("SYNTH Ab12", {"l": "SYNTH", "id": "aB12"})
    assert _identity_matches("SYNTH aB12", {"l": "SYNTH", "id": "aB12"})
    assert not _identity_matches("SYNTH p-100A", {"l": "SYNTH", "id": "P-100a"})
    assert _identity_matches("SYNTH P-100a", {"l": "SYNTH", "id": "P-100a"})
    # Names still match a header in capitals.
    assert _identity_matches(
        "HARTWELL, MAREN MRN 4471029",
        {"f": "Maren", "l": "Hartwell", "m": "4471029"},
    )
    assert _identity_matches("synth aB12", {"l": "SYNTH", "id": "aB12"})


def test_identifiers_differing_only_in_case_stay_two_identity_values() -> None:
    from openadapt.demo_synthesis import _distinct_identity

    identity = {"l": "SYNTH", "a": "aB12", "b": "Ab12"}
    # Deduplicated under the same case rule as the match: two identifiers.
    assert _distinct_identity(identity) == ["SYNTH", "aB12", "Ab12"]
    # Plain words still fold: "long" adds nothing to "Jane Long".
    assert _distinct_identity({"a": "Jane Long", "b": "long"}) == ["Jane Long"]

    class Pager(_CopyPager):
        def identity_text(self) -> str:
            return "SYNTH aB12"

    # Without the fix, Ab12 folds into aB12 and this header passes.
    with pytest.raises(Escalation, match="WRONG_RECORD"):
        collect_paginated(Pager("", ""), identity=identity, settle_s=0)  # type: ignore[arg-type]


def test_identity_match_and_dedup_fold_case_alike() -> None:
    from openadapt.demo_synthesis import _distinct_identity

    # One case fold (str.casefold) for both: "Straße" is "STRASSE", while
    # "KIR" and "Kır" stay two words, so one "KIR" never counts as both.
    assert _identity_matches("STRASSE 12", {"a": "Straße"})
    assert _identity_matches("Straße", {"a": "STRASSE"})
    expected = {"a": "KIR", "b": "Kır"}
    assert _distinct_identity(expected) == ["KIR", "Kır"]
    assert not _identity_matches("KIR KIR", expected)
    assert _identity_matches("KIR, Kır", expected)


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
        self.before_commit: Any = None
        self.reads_since_commit: list[str] = []
        self.screen_text = ""

    def clear_interrupts(self) -> int:
        return 0

    def require_origin(self) -> None:
        return None

    def on_origin(self) -> bool:
        return True

    def settle_writes(self) -> bool:
        return True

    def row_acknowledged(self, values: Any) -> bool:
        return any(v in t for t in self.reads_since_commit for v in values)

    def read_text(self, anchor_id: str) -> str:
        self.reads_since_commit.append(self.screen_text)
        return self.screen_text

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
        if self.catalog.spec(anchor_id).commits:
            if self.before_commit is not None:
                self.before_commit()
            self.commits_sent += 1
            self.reads_since_commit.clear()
        self.clicks.append(anchor_id)
        if self.on_click is not None:
            self.on_click(anchor_id)


def _write_catalog() -> AnchorCatalog:
    specs = [
        AnchorSpec("home", "#home"),
        AnchorSpec("save", "#save", "button", commits=True),
        AnchorSpec("status", "#status", "text"),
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
    "/status-alert": (
        '<div id="status" role="alert">Save failed: the form is invalid</div>'
        '<button id="go">Go</button>'
    ),
    "/status-ok": (
        '<div id="status" class="invalid-feedback">Looks good</div>'
        '<button id="go">Go</button>'
    ),
    "/modal-error": (
        '<div class="modal"><div class="title">Confirm discharge?</div>'
        '<div class="error">Could not save the record</div>'
        '<button class="option" onclick="this.closest(\'.modal\').remove()">Yes'
        '</button></div><button id="go">Go</button>'
    ),
    "/modal-behind-error": (
        '<div class="alert-danger">Session refused the last save</div>'
        '<div class="modal"><div class="title">Confirm discharge?</div>'
        '<button class="option" onclick="this.closest(\'.modal\').remove()">Yes'
        '</button></div><button id="go">Go</button>'
    ),
    "/write": (
        "<button id=\"go\" onclick=\"fetch('/save', {method: 'POST', body: 'x'})"
        '.catch(() => 0)">Save</button>'
    ),
    # No #go yet; 300 ms later the page goes to another origin that has one.
    "/late-go": (
        "<p>loading</p><script>setTimeout(() => { location.href = "
        "'http://localhost:' + location.port + '/has-go'; }, 300);</script>"
    ),
    "/has-go": (
        "<button id=\"go\" onclick=\"fetch('/clicked', {method: 'POST', "
        'body: \'x\'})">Go</button><input id="status" '
        "oninput=\"fetch('/clicked', {method: 'POST', body: 'x'})\">"
    ),
    "/aria-invalid": (
        '<label>Email <input id="email" aria-invalid="true"></label>'
        '<button id="go">Go</button>'
    ),
    "/pager": (
        '<div id="ident">LONG, JANE MRN 123</div><div id="item">Note 1</div>'
        '<div id="body">First note body</div>'
        '<button id="copy" onclick="navigator.clipboard.writeText('
        "document.getElementById('body').innerText)\">Copy</button>"
        '<button id="next" disabled>Next</button>'
    ),
}

#: Chart pages whose Save posts to ``/save-<answer>``; on ``{"ok": true}``
#: the status line says the note was saved, unless ``quiet``.
for _name, _answer, _shows in (
    ("/chart-ok", "ok", True),
    ("/chart-refused", "refused", True),
    ("/chart-quiet", "ok", False),
):
    _PAGES[_name] = (
        '<div id="header">Patient: LONG, JANE</div><div id="status"></div>'
        f"<button id=\"save\" onclick=\"fetch('/save-{_answer}', {{method: 'POST', "
        "body: 'x'}).then(r => r.json()).then(d => { if (d.ok && "
        f"{'true' if _shows else 'false'}) document.getElementById('status')"
        ".innerText = 'Saved note for LONG, JANE'; })\">Save</button>"
    )
#: A status container whose unchanged patient line sits next to a banner
#: that Save changes: to unrelated text, or to a line naming the row.
for _name, _banner in (
    ("/chart-banner", "Saved"),
    ("/chart-banner-row", "Saved note for LONG, JANE"),
):
    _PAGES[_name] = (
        '<div id="header">Chart</div><div id="status"><div>Patient: LONG, JANE'
        '</div><div id="banner">Draft</div></div>'
        "<button id=\"save\" onclick=\"fetch('/save-ok', {method: 'POST', "
        "body: 'x'}).then(r => r.json()).then(d => { "
        f"document.getElementById('banner').innerText = '{_banner}'; }})\">"
        "Save</button>"
    )
#: A write already in flight when Save (which sends nothing) is clicked; its
#: late 2xx answer and the line it shows belong to no click.
#: The status shows below Save: the late answer never moves Save from
#: under the pointer, which would halt the click before the press.
_PAGES["/chart-inflight"] = (
    '<div id="header">Patient: LONG, JANE</div>'
    "<script>fetch('/save-slow', {method: 'POST', body: 'x'}).then(r => r.json())"
    ".then(d => { document.getElementById('status').innerText = "
    "'Saved note for LONG, JANE'; });</script>"
    '<button id="save">Save</button><div id="status"></div>'
)
_PAGES["/pager-bad-copy"] = _PAGES["/pager"].replace(
    "document.getElementById('body').innerText", "'Some other text'"
)
_PAGES["/chart-silent"] = (
    '<div id="header">Patient: LONG, JANE</div><div id="status"></div>'
    '<button id="save">Save</button>'
)

#: Hovering Save sends a write; the click itself sends none.
_PAGES["/chart-hover"] = (
    '<div id="header">Patient: LONG, JANE</div><div id="status"></div>'
    "<button id=\"save\" onmouseenter=\"fetch('/save-ok', {method: 'POST', "
    "body: 'x'})\" onclick=\"document.getElementById('status').innerText = "
    "'Saved note for LONG, JANE'\">Save</button>"
)
#: A table whose Save changes only a status cell, or adds a new row.
for _name, _js in (
    ("/table-status", "t.rows[1].cells[2].innerText = 'Signed'"),
    (
        "/table-new-row",
        "t.tBodies[0].insertRow().innerHTML = '<td>r9</td>"
        "<td>LONG, JANE</td><td>Draft</td>'",
    ),
):
    _PAGES[_name] = (
        '<table id="rows"><thead><tr><th>ID</th><th>Name</th><th>Status</th>'
        "</tr></thead><tbody><tr><td>r1</td><td>LONG, JANE</td><td>Draft</td>"
        "</tr></tbody></table>"
        "<button id=\"save\" onclick=\"fetch('/save-ok', {method: 'POST', "
        "body: 'x'}).then(r => r.json()).then(d => { "
        f"const t = document.getElementById('rows'); {_js}; }})\">Save</button>"
    )

#: POST paths the test server has seen, in order.
_POSTS: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        if self.path.startswith("/redirect"):
            # Sends the browser to another origin (localhost, not 127.0.0.1).
            port = self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{port}/banner")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = _PAGES.get(self.path.split("?")[0], "<p>home</p>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        _POSTS.append(self.path)
        if self.path == "/save-slow":
            time.sleep(0.6)
            self.path = "/save-ok"
        code, body = {
            "/clicked": (200, b"{}"),
            "/save-ok": (200, b'{"ok": true}'),
            "/save-refused": (200, b'{"ok": false, "error": "rejected"}'),
        }.get(self.path, (422, b'{"status": "error"}'))
        self.send_response(code)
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


def _kernel(
    browser: Any, port: int, path: str, table: Any = None, **kernel_kw: Any
) -> Any:
    page = browser.new_context().new_page()
    specs = [
        AnchorSpec("go", "#go", "button"),
        AnchorSpec("status", "#status", "text"),
    ]
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="go",
    )
    state = InterruptState(table=table, portal_origin="records.example")
    kernel = PlaywrightAnchorKernel(page, catalog, state, timeout_ms=3000, **kernel_kw)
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
        # Off the authorized origin the dialog is never read or matched.
        with pytest.raises(Escalation, match="CROSS_ORIGIN"):
            kernel.clear_interrupts()
        assert table.origins == ["records.example"]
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


# ---------------------------------------------------------------------------
# Round 2 regressions
# ---------------------------------------------------------------------------


def _vetting_shifter() -> FormatPreservingPhiShifter:
    from openadapt.demo_synthesis import _structural_vocab

    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    shifter.vocabulary = _structural_vocab()
    shifter.allowed_labels = frozenset({"ok"})
    return shifter


def test_nonstructural_schema_keys_and_headers_are_aliased_on_the_wire(
    tmp_path: Path,
) -> None:
    schema = {"row_id": "label", "name": "name", "chart48291": "label"}
    specs = [
        AnchorSpec("search", "#search", "input"),
        AnchorSpec("go", "#go", "button"),
        AnchorSpec("okonkwo_grid", "#grid", "table", columns={"Okonkwo": "label"}),
    ]
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={a.anchor_id: a for a in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="search",
    )
    traces = []
    for i, (last, first) in enumerate(PEOPLE, start=1):
        row = {"row_id": f"D{i}", "name": f"{last}, {first}", "chart48291": "x"}
        record = parse_record(row, schema)
        events = [
            {"op": "fill", "anchor": "search", "value": last},
            {"op": "click", "anchor": "go"},
            {
                "op": "read_table",
                "anchor": "okonkwo_grid",
                "result": [{"Okonkwo": "OK"}],
            },
        ]
        traces.append(
            DemoTrace(record_to_json(record, schema), events, {"status": "OK"})
        )
    reply = (
        HEAD
        + "    ctx.fill('search', record.field_1)\n"
        + "    rows = ctx.read_table('anchor_1')\n"
        + "    return {'status': rows[0]['col_1']}\n"
    )
    transport = StubTransport(reply)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SECRET, today_ref=TODAY),
        catalog=catalog,
        input_schema=schema,
        output_schema=OUT_SCHEMA,
        narration="Search, read the Okonkwo column of the grid, click go.",
    )
    result = synth.synthesize(
        traces,
        replay=lambda code, trace: trace.output,
        held_out_index=2,
        allowed_literals=("OK",),
    )
    wire = transport.sent[0].casefold()
    for raw in ("chart48291", "48291", "okonkwo"):
        assert raw not in wire, raw
    assert "field_1" in wire and "col_1" in wire and "anchor_1" in wire
    # The program the model wrote with aliases runs on the real names.
    assert "record.chart48291" in result.code
    assert "'okonkwo_grid'" in result.code and "'Okonkwo'" in result.code
    assert result.firewall.ok, result.firewall.violations


def test_screen_labels_survive_only_when_known_whole() -> None:
    shifter = _vetting_shifter()
    for label in ("12-34-56", "patient denied care", "Seen 7 days ago", "12 34 56"):
        out = shifter.vet_screen_text(label)
        assert out.startswith("<OPAQUE_") and out.endswith(">"), (label, out)
    assert shifter.vet_screen_text("OK") == "OK"
    assert shifter.vet_screen_text("Draft") == "Draft"
    # A shifted date read from the screen stays a date.
    shifted = shifter.vet_screen_text("03/15/2026")
    assert shifted != "03/15/2026" and "/" in shifted
    # Narration keeps small counts but not a grouped number.
    narration = shifter.vet_text("subtract 7 days then type 12-34-56")
    assert " 7 " in narration and "12" not in narration and "56" not in narration


def test_digits_in_structured_names_are_shifted() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    for name in (NameParam("Smith 48291", "Ann"), NameParam("Smith48291", "Ann")):
        fake = shifter.shift_name(name)
        assert "48291" not in str(fake) and "Smith" not in str(fake), fake
        assert any(c.isdigit() for c in fake.last)
    assert "48291" not in shifter.output_vocabulary()
    assert "48291" not in shifter.shift_text("chart 48291 reviewed")


def test_nested_containers_never_pass_through_untouched() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    trace = DemoTrace(
        {"row_id": "D1", "name": {"last": "Tanaka", "first": "Tomas"}},
        [
            {"op": "read_text", "anchor": "status_text", "result": {"m": [731942]}},
            {
                "op": "custom",
                "anchor": "go",
                "result": {"rows": [{"cell": {"deep": ["Tanaka", 5551234]}}]},
            },
        ],
        {"status": "OK"},
    )
    out = shift_trace(
        trace,
        shifter,
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        catalog=_catalog(),
    )
    wire = canonical_json(out)
    for real in ("731942", "5551234", "Tanaka"):
        assert real not in wire, real


@pytest.mark.parametrize(
    "body",
    [
        "    ctx.today = record.name\n    return {}\n",
        "    record.name.last = 'x'\n    return {}\n",
        "    ctx.today += 1\n    return {}\n",
    ],
)
def test_attribute_stores_are_rejected(body: str) -> None:
    assert "attribute_store" in _violations(HEAD + body)


class _RowsCtx:
    def __init__(self, n: int) -> None:
        self.n = n

    def read_table(self, anchor: str) -> list[str]:
        return [str(i) for i in range(self.n)]


@pytest.mark.parametrize(
    "line",
    [
        "    x = sorted(rows)\n",
        "    x = ','.join(rows)\n",
        "    x = list(rows)\n",
        "    x = max(rows)\n",
        "    x = sum([1 for r in rows if r])\n",
    ],
)
def test_eager_builtins_are_metered(line: str) -> None:
    code = (
        HEAD + "    rows = ctx.read_table('status_text')\n" + line + "    return {}\n"
    )
    program = compile_record_program(code, catalog=_catalog(), input_fields=SCHEMA)
    record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
    program(record, _RowsCtx(10))
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        program(record, _RowsCtx(1001))


@pytest.mark.parametrize(
    "body",
    [
        "    x = 'a' * 100000\n",
        "    x = [0] * 5000\n",
        "    x = 'a'\n    x *= 100000\n",
        "    s = 'ab'\n    for i in range(60):\n        s = s + s\n",
        "    x = 10 ** 100000\n",
    ],
)
def test_sequence_growth_is_bounded(body: str) -> None:
    program = compile_record_program(
        HEAD + body + "    return {}\n", catalog=_catalog(), input_fields=SCHEMA
    )
    record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        program(record, object())


@pytest.mark.parametrize(
    "literal", ["2025-04-12T10:30:00", "2025-04-12.", "12.04.2025."]
)
def test_timestamps_and_sentence_end_dates_are_rejected(literal: str) -> None:
    code = HEAD + f"    ctx.fill('search', '{literal}')\n    return {{}}\n"
    assert "hardcoded_date_literal" in _violations(code)


def test_numeric_demo_identifiers_are_tainted() -> None:
    from openadapt.demo_synthesis import TaintSet, _trace_literals_json

    trace = {"events": [{"op": "custom", "result": {"mrn": 731942}, "index": 123}]}
    taint = TaintSet.from_literals(_trace_literals_json(trace))
    code = HEAD + "    ctx.fill('search', str(731942))\n    return {}\n"
    assert "tainted_demo_literal" in _violations_with(code, taint)
    ok = HEAD + "    ctx.fill('search', str(123))\n    return {}\n"
    assert "tainted_demo_literal" not in _violations_with(ok, taint)


def _violations_with(code: str, taint: Any) -> tuple[str, ...]:
    return verify_record_program_ast(
        code, catalog=_catalog(), input_fields=SCHEMA, tainted_literals=taint
    ).violations


def test_unverified_program_cannot_be_saved(tmp_path: Path) -> None:
    import dataclasses

    _, result = _synthesize(tmp_path)
    failed = dataclasses.replace(result, lodo_passed=False)
    with pytest.raises(ValueError, match="leave-one-out"):
        save_program(failed, tmp_path / "p.py")
    assert not (tmp_path / "p.py").exists()


def test_load_checks_the_bundle_digest_and_exact_anchor_definitions(
    tmp_path: Path,
) -> None:
    _, result = _synthesize(tmp_path)
    program_path = tmp_path / "program.py"
    meta_path = save_program(result, program_path)
    load_synthesized_program(program_path, catalog=_catalog(), input_fields=SCHEMA)

    # The batch catalog moved the "go" anchor or made it write: refused.
    for changed in (
        AnchorSpec("go", "#elsewhere", "button"),
        AnchorSpec("go", "#go", "button", commits=True),
    ):
        catalog = _catalog()
        catalog.anchors["go"] = changed
        with pytest.raises(Escalation, match="ANCHOR_CHANGED"):
            load_synthesized_program(program_path, catalog=catalog, input_fields=SCHEMA)

    # Editing the recorded verdict or anchors breaks the bundle digest.
    meta = json.loads(meta_path.read_text())
    meta["verification"]["lodo_passed"] = False
    meta_path.write_text(json.dumps(meta))
    with pytest.raises(Escalation, match="PROGRAM_META_MISMATCH"):
        load_synthesized_program(program_path, catalog=_catalog(), input_fields=SCHEMA)
    meta["verification"]["lodo_passed"] = True
    meta["anchors"][0]["commits"] = True
    meta_path.write_text(json.dumps(meta))
    with pytest.raises(Escalation, match="PROGRAM_META_MISMATCH"):
        load_synthesized_program(program_path, catalog=_catalog(), input_fields=SCHEMA)


@pytest.mark.parametrize(
    ("saved", "loaded"), [((), ("A",)), (("A",), ()), (("A",), ("B",))]
)
def test_load_checks_the_identity_labels_each_anchor_was_verified_with(
    tmp_path: Path, saved: tuple[str, ...], loaded: tuple[str, ...]
) -> None:
    import dataclasses

    def catalog(labels: tuple[str, ...]) -> AnchorCatalog:
        cat = _catalog()
        cat.anchors["go"] = dataclasses.replace(
            cat.anchors["go"], identity_labels=labels
        )
        return cat

    _, result = _synthesize(tmp_path, catalog=catalog(saved))
    program_path = tmp_path / "program.py"
    meta_path = save_program(result, program_path)
    recorded = json.loads(meta_path.read_text())["anchors"]
    go = next(a for a in recorded if a["anchor_id"] == "go")
    assert go.get("identity_labels", []) == list(saved)
    load_synthesized_program(program_path, catalog=catalog(saved), input_fields=SCHEMA)
    # The same anchor with other identity labels splits headers differently.
    with pytest.raises(Escalation, match="ANCHOR_CHANGED"):
        load_synthesized_program(
            program_path, catalog=catalog(loaded), input_fields=SCHEMA
        )


def test_identity_needs_contiguous_phrases_and_distinct_values() -> None:
    assert not _identity_matches("Mary Smith Ann", {"f": "Mary Ann", "l": "Smith"})
    assert _identity_matches("SMITH, MARY-ANN 123", {"f": "Mary Ann", "m": "123"})
    with pytest.raises(Escalation, match="WEAK_IDENTITY"):
        collect_paginated(_OnePagePager(), identity={"last": "Long", "dup": " LONG "})


class _Crash(BaseException):
    """Stands in for SIGKILL: nothing after it runs."""


def test_write_intent_is_durable_before_the_click(tmp_path: Path) -> None:
    kernel = FakeKernel(_write_catalog())
    seen: list[bool] = []

    def crash(anchor: str) -> None:
        rec = lease.status("records.example", "r1")
        seen.append(bool(rec and rec.uncertain))
        raise _Crash()

    kernel.on_click = crash
    runner, lease = _runner(tmp_path, kernel, _save_program)
    with pytest.raises(_Crash):
        runner.run([{"row_id": "r1"}])
    assert seen == [True], "the marker must be on disk before Save is clicked"

    # A new process after the TTL: the row is held, and Save is not sent again.
    kernel2 = FakeKernel(_write_catalog())
    runner2, lease2 = _runner(tmp_path, kernel2, _save_program)
    lease2.clock = lambda: 10**10
    report = runner2.run([{"row_id": "r1"}])
    assert kernel2.clicks == []
    assert report.outcomes[0].status == "NOT_CLAIMED"
    assert report.outcomes[0].escalation == "HELD_UNCERTAIN"


def test_unseen_dialog_before_any_write_is_taught_and_retried(tmp_path: Path) -> None:
    kernel = FakeKernel(_write_catalog())
    kernel.screen_text = "Saved r1"
    calls = {"n": 0}

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise Escalation(
                "UNSEEN_MODAL", "no approved branch", ModalSnapshot([], [])
            )
        ctx.click("save")
        ctx.read_text("status")
        return {"status": "OK"}

    crystallizer = _Crystallizer()
    runner, lease = _runner(tmp_path, kernel, program, crystallizer=crystallizer)
    report = runner.run([{"row_id": "r1"}])
    assert crystallizer.calls == 1
    assert report.outcomes[0].status == "OK", report.outcomes[0]
    assert kernel.clicks == ["save"]
    rec = lease.status("records.example", "r1")
    assert rec is not None and rec.state.value == "COMMITTED" and not rec.uncertain


@pytest.mark.parametrize("screen", ["", "Saved", "Saved r2"])
def test_write_needs_a_row_specific_readback(tmp_path: Path, screen: str) -> None:
    kernel = FakeKernel(_write_catalog())
    kernel.screen_text = screen

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        ctx.click("save")
        if screen:
            ctx.read_text("status")
        return {"status": "OK"}

    runner, lease = _runner(tmp_path, kernel, program)
    report = runner.run([{"row_id": "r1"}])
    assert report.outcomes[0].status == "UNCERTAIN", report.outcomes[0]
    rec = lease.status("records.example", "r1")
    assert rec is not None and rec.state.value != "COMMITTED"


def _result_file(out: Path, name: str, data: dict[str, Any]) -> None:
    (out / "results").mkdir(parents=True, exist_ok=True)
    (out / "results" / name).write_text(canonical_json(data))


def _key_record(out: Path, key: str, recorded: str) -> None:
    """What the runner records beside the result file of ``key``."""
    (out / "keys").mkdir(parents=True, exist_ok=True)
    (out / "keys" / item_file_name(key)).write_text(canonical_json({"key": recorded}))


def test_legacy_slug_only_results_are_adopted_only_for_the_same_key(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    # Keys are case-folded before they are slugged, so the legacy name of
    # "A/B" is "a_b.json" (on case-sensitive file systems too).
    _result_file(out, "a_b.json", {"row_id": "A/B", "status": "OK"})
    _result_file(out, "r9.json", {"row_id": "other", "status": "OK"})
    text = assemble_output(out, ["A/B", "r9"], key_field="row_id")
    assert [json.loads(line)["row_id"] for line in text.splitlines()] == ["A/B"]
    names = sorted(p.name for p in (out / "results").iterdir())
    assert "a_b.json" not in names and "A_B.json" not in names  # migrated
    assert [n for n in names if n.startswith("a_b_")] == [item_file_name("a/b")]
    # Two keys with the same legacy slug: neither is adopted.
    _result_file(out, "x_y.json", {"row_id": "X/Y", "status": "OK"})
    assert assemble_output(out, ["X/Y", "X_Y"], key_field="row_id") == ""
    # A committed row with no result file is an error, not a silent gap.
    with pytest.raises(Escalation, match="RESULT_MISSING"):
        assemble_output(out, ["A/B", "r9"], key_field="row_id", committed=["r9"])


def test_resume_reports_a_committed_row_without_a_result(tmp_path: Path) -> None:
    kernel = FakeKernel(_catalog_home_only())

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        return {"status": "OK"}

    runner, lease = _runner(tmp_path, kernel, program)
    runner.run([{"row_id": "r1"}, {"row_id": "r2"}])
    for p in (tmp_path / "out" / "results").glob("r2_*.json"):
        p.unlink()
    # r1 was written by an older version under its slug-only name.
    for p in (tmp_path / "out" / "results").glob("r1_*.json"):
        p.rename(p.with_name("r1.json"))
    report = runner.run([{"row_id": "r1"}, {"row_id": "r2"}])
    assert report.skipped_committed == ["r1", "r2"]
    assert report.missing_results == ["r2"]
    assert [(o.item_key, o.status) for o in report.outcomes] == [
        ("r2", "RESULT_MISSING")
    ]


def test_redirect_to_another_origin_is_not_pinned(browser_site: Any) -> None:
    browser, port = browser_site
    page = browser.new_context().new_page()
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={"go": AnchorSpec("go", "#go", "button")},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="go",
    )
    kernel = PlaywrightAnchorKernel(
        page, catalog, InterruptState(table=None, portal_origin="records.example")
    )
    try:
        with pytest.raises(Escalation, match="CROSS_ORIGIN"):
            kernel.goto(f"http://127.0.0.1:{port}/redirect")
        assert kernel.bound_origin == f"http://127.0.0.1:{port}"
        with pytest.raises(Escalation, match="CROSS_ORIGIN"):
            kernel.click("go")  # the page is on localhost: nothing is clicked
    finally:
        page.context.close()


def test_every_action_checks_the_origin_without_a_dialog(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/status-ok")
    try:
        assert kernel.is_visible("go")
        kernel.page.goto(f"http://localhost:{port}/status-ok")
        for action in (
            lambda: kernel.click("go"),
            lambda: kernel.read_text("status"),
            lambda: kernel.is_visible("go"),
            lambda: kernel.fill("status", "x"),
        ):
            with pytest.raises(Escalation, match="CROSS_ORIGIN"):
                action()
    finally:
        kernel.page.context.close()


def test_cataloged_status_that_reports_an_error_halts(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/status-alert")
    try:
        with pytest.raises(Escalation, match="ERROR_BANNER"):
            kernel.click("go")
    finally:
        kernel.page.context.close()
    # A cataloged status line the error selector also matches, with no error
    # role, class or wording, is still read rather than treated as a refusal.
    kernel = _kernel(browser, port, "/status-ok")
    try:
        kernel.click("go")
        assert kernel.read_text("status") == "Looks good"
    finally:
        kernel.page.context.close()


@pytest.mark.parametrize("path", ["/modal-error", "/modal-behind-error"])
def test_no_approved_dialog_choice_is_clicked_next_to_an_error(
    browser_site: Any, path: str
) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, path, _RecordingTable())
    try:
        with pytest.raises(Escalation, match="ERROR_BANNER"):
            kernel.clear_interrupts()
        assert kernel.page.locator(".modal").count() == 1  # Yes was not clicked
    finally:
        kernel.page.context.close()


def test_failed_and_unanswered_writes_are_rejections(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/write", write_settle_ms=300)
    try:
        kernel.page.route("**/save", lambda route: route.abort())
        kernel.page.click("#go")
        kernel.page.wait_for_timeout(300)
        assert kernel.rejections == 1  # aborted in transit
        kernel.page.unroute("**/save")
        kernel.page.route("**/save", lambda route: None)  # never answered
        kernel.page.click("#go")
        kernel.page.wait_for_timeout(100)
        assert kernel.settle_writes() is False
        assert kernel.rejections == 2
    finally:
        kernel.page.context.close()


def test_kernel_argument_names_are_whole_names_on_the_wire(tmp_path: Path) -> None:
    # A structural name stays; any other is aliased whole, never word by word.
    fields = {"visit_date": "status_text", "note_status": "status_text"}
    event = {
        "op": "collect_paginated",
        "args": {"item_anchor": "go", "fields": fields, "identity": {}},
        "result": [{"visit_date": "03/02/2026", "note_status": "Draft"}],
    }
    wire, _ = _synthesize(tmp_path, traces=_traces([event]))
    sent = json.loads(wire)["demonstrations"][0]["events"][-1]
    alias = (set(sent["args"]["fields"]) - {"visit_date"}).pop()
    assert re.fullmatch(r"field_\d+", alias)
    assert set(sent["result"][0]) == {"visit_date", alias}
    assert "note_status" not in wire


def test_a_status_label_read_back_does_not_acknowledge_a_write(tmp_path: Path) -> None:
    kernel = FakeKernel(_write_catalog())
    kernel.screen_text = "Saved OK"

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        ctx.click("save")
        ctx.read_text("status")
        return {"status": "OK"}

    lease = SharedWorkLease(tmp_path / "lease.sqlite", ttl_s=10.0)
    runner = BatchQueueRunner(
        program=program,
        kernel=kernel,  # type: ignore[arg-type]
        input_schema={"row_id": "label", "flag": "label"},
        key_field="row_id",
        lease=lease,
        app="records.example",
        output_dir=tmp_path / "out",
        signing_key=Ed25519PrivateKey.generate(),
    )
    report = runner.run([{"row_id": "r1", "flag": "OK"}])
    assert report.outcomes[0].status == "UNCERTAIN"


def test_integer_growth_is_bounded() -> None:
    body = "    x = 3\n    for i in range(40):\n        x = x * x\n"
    program = compile_record_program(
        HEAD + body + "    return {}\n", catalog=_catalog(), input_fields=SCHEMA
    )
    record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        program(record, object())


def test_recovery_goes_home_when_the_page_left_the_origin(browser_site: Any) -> None:
    from openadapt.demo_synthesis import recover_home_state

    browser, port = browser_site
    kernel = _kernel(browser, port, "/status-ok")
    try:
        kernel.page.goto(f"http://localhost:{port}/status-ok")
        recover_home_state(kernel, home_url=f"http://127.0.0.1:{port}/status-ok")
        assert kernel.page.url.startswith(f"http://127.0.0.1:{port}/")
    finally:
        kernel.page.context.close()


# ---------------------------------------------------------------------------
# Round 3 regressions
# ---------------------------------------------------------------------------


def test_structural_names_are_whole_fixed_strings() -> None:
    from openadapt.demo_synthesis import _WireAliases

    aliases = _WireAliases(reserved=())
    # Each word is ordinary, but together they can be a person's name.
    assert aliases.name("May Day", "col") == "col_1"
    assert aliases.name("may_day", "field") == "field_1"
    assert aliases.name("Grace Hope", "anchor") == "anchor_1"
    for kept in ("status", "MRN", "DOB", "Name", "notes", "result", "row_id"):
        assert aliases.name(kept, "field") == kept


def test_multiword_header_of_common_words_never_leaves(tmp_path: Path) -> None:
    catalog = _catalog()
    catalog.anchors["grid"] = AnchorSpec(
        "grid", "#grid", "table", columns={"May Day": "label"}
    )
    event = {"op": "read_table", "anchor": "grid", "result": [{"May Day": "OK"}]}
    transport = StubTransport(PROGRAM)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SECRET, today_ref=TODAY),
        catalog=catalog,
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration="Search for the person and click go.",
    )
    synth.synthesize(
        _traces([event]),
        replay=lambda code, trace: trace.output,
        held_out_index=2,
        allowed_literals=("OK",),
    )
    wire = transport.sent[0]
    assert "may day" not in wire.casefold()
    assert "col_1" in wire
    # Alias numbers are not allowlisted words: a bare "1" still needs a type.
    vocabulary = synth.shifter.vocabulary or frozenset()
    assert "col_1" in vocabulary and "1" not in vocabulary


def test_replay_feedback_never_carries_runtime_text(tmp_path: Path) -> None:
    transport = StubTransport(PROGRAM)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SECRET, today_ref=TODAY),
        catalog=_catalog(),
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration="Search for the person and click go.",
    )
    calls = {"n": 0}

    def replay(code: str, trace: DemoTrace) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            # A program may escalate with text it read off the screen.
            raise Escalation("Okonkwo 48291 refused")
        if calls["n"] == 2:
            raise KeyError("Okonkwo")
        return trace.output

    result = synth.synthesize(
        _traces(), replay=replay, held_out_index=2, allowed_literals=("OK",)
    )
    assert result.lodo_passed
    second = transport.sent[1]
    assert "okonkwo" not in second.casefold() and "48291" not in second
    feedback = json.loads(second)["checker_feedback"]
    assert feedback == [
        "replay_held_out:escalated:REPLAY_ESCALATED",
        "replay_train:REPLAY_ERROR",
    ]


def test_shifted_identifier_never_equals_its_input() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    again = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    runs = [str(i) for i in range(100)] + [f"{i:02d}" for i in range(10)]
    runs += ["A", "z", "Q7", "a1"]
    for run in runs:
        out = shifter.shift_identifier(run)
        assert out != run, run
        assert len(out) == len(run) and out == again.shift_identifier(run)
    for i in range(100):
        name = NameParam(f"Smith {i}", "Ann")
        assert f" {i}" not in str(shifter.shift_name(name)).split(",")[0][-3:]


def test_numbers_in_lists_are_never_structural() -> None:
    for payload in (
        {"result": {"parts": [12, 34, 56]}},
        {"status_code": [12, 34]},
        {"bbox": {"x": [640, 1200]}},
        [12, 34],
        {"parts": [12.0, 34.0]},
        {"result": {"parts": [[12], [34]]}},
    ):
        assert not inspect_outbound_payload(payload, EgressPolicy()).allowed, payload
    # One keyed scalar, a fraction, and structural scalars still pass.
    keys = frozenset({"bbox", "x", "count", "confidence", "scores"})
    policy = EgressPolicy(extra_allowed_tokens=keys)
    ok = {"bbox": {"x": 640}, "count": 3, "confidence": 0.93, "scores": [0.5, 0.25]}
    assert inspect_outbound_payload(ok, policy).allowed


def test_kernel_arguments_that_are_not_anchors_are_screen_text(
    tmp_path: Path,
) -> None:
    event = {
        "op": "collect_paginated",
        "args": {
            "item_anchor": "Okonkwo 48291",
            "next_anchor": {"real": "Okonkwo"},
            "fields": {"note_status": "Okonkwo", "visit_date": ["Okonkwo", 731942]},
            "Okonkwo": {"nested": ["Okonkwo", 731942]},
            "identity": {},
        },
        "result": [],
    }
    wire, _ = _synthesize(tmp_path, traces=_traces([event]))
    assert "okonkwo" not in wire.casefold() and "731942" not in wire
    sent = json.loads(wire)["demonstrations"][0]["events"][-1]["args"]
    assert "visit_date" in sent["fields"] and len(sent["fields"]) == 2
    assert "note_status" not in sent["fields"]


def test_navigation_while_waiting_never_acts_on_the_new_origin(
    browser_site: Any,
) -> None:
    browser, port = browser_site
    for action in (
        lambda k: k.click("go"),
        lambda k: k.fill("status", "typed"),
        lambda k: k.read_text("go"),
    ):
        kernel = _kernel(browser, port, "/late-go")
        try:
            del _POSTS[:]
            with pytest.raises(Escalation, match="CROSS_ORIGIN"):
                action(kernel)
            kernel.page.wait_for_timeout(200)
            assert kernel.page.url.startswith(f"http://localhost:{port}/")
            assert _POSTS == [], "nothing may be clicked or typed on the new origin"
        finally:
            kernel.page.context.close()


def test_aria_invalid_input_with_no_text_halts(browser_site: Any) -> None:
    from openadapt.demo_synthesis import DEFAULT_ERROR_SELECTOR

    assert "[aria-invalid='true']" in DEFAULT_ERROR_SELECTOR
    browser, port = browser_site
    kernel = _kernel(browser, port, "/aria-invalid")
    try:
        with pytest.raises(Escalation, match="ERROR_BANNER"):
            kernel.click("go")
    finally:
        kernel.page.context.close()


def test_identity_fields_need_distinct_spans() -> None:
    from openadapt.demo_synthesis import _distinct_identity

    review = {"full_name": "Jane Long", "last_name": "Long"}
    assert _distinct_identity(review) == ["Jane Long"]
    with pytest.raises(Escalation, match="WEAK_IDENTITY"):
        collect_paginated(_OnePagePager(), identity=review)
    # Same words, other separators: one value.
    assert len(_distinct_identity({"a": "long_jane", "b": "Long, Jane"})) == 1
    # Overlapping phrases cannot both claim the shared word.
    assert not _identity_matches("MARY ANN SMITH", {"a": "Mary Ann", "b": "Ann Smith"})
    assert _identity_matches("MARY ANN, ANN SMITH", {"a": "Mary Ann", "b": "Ann Smith"})
    assert _identity_matches("LONG, JANE MRN 123", {"a": "Jane", "b": "123"})


def test_join_and_replace_are_refused_before_building(monkeypatch: Any) -> None:
    from openadapt import demo_synthesis as ds

    for body in (
        "    x = 'a' * 1000\n    y = x.replace('', x)\n",
        "    x = 'a' * 1000\n    y = x.join([x for i in range(1000)])\n",
    ):
        program = compile_record_program(
            HEAD + body + "    return {}\n", catalog=_catalog(), input_fields=SCHEMA
        )
        record = parse_record({"row_id": "r", "name": "A, B"}, SCHEMA)
        with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
            program(record, object())
    # The size check runs first: no oversize string is ever built.
    big = "a" * 1000
    calls: list[int] = []
    monkeypatch.setattr(ds, "_sized", lambda v, cap=0: calls.append(1) or v)
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        ds._bounded_replace(big, "", big)
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        ds._bounded_join(big, [big] * 1000, ds._WorkBudget())
    assert calls == []


def test_subscript_augmented_assignment_is_rejected() -> None:
    code = HEAD + "    d = {'k': 'a'}\n    d['k'] += 'b'\n    return d\n"
    result = verify_record_program_ast(code, catalog=_catalog(), input_fields=SCHEMA)
    assert "augmented_assign_needs_a_name" in result.violations


def test_float_literals_are_tainted_and_checked() -> None:
    from openadapt.demo_synthesis import _trace_literals_json

    literals = _trace_literals_json({"result": {"mrn": 731942.0, "ratio": 12.5}})
    assert {"731942", "731942.0", "12.5"} <= literals
    for literal in ("731942.0", "731942"):
        code = HEAD + f"    return {{'status': {literal}}}\n"
        result = verify_record_program_ast(
            code, catalog=_catalog(), input_fields=SCHEMA, tainted_literals=literals
        )
        assert "tainted_demo_literal" in result.violations, literal


def test_a_result_changed_after_replay_cannot_be_saved(tmp_path: Path) -> None:
    import dataclasses

    _, result = _synthesize(tmp_path)
    assert len(result.verified_bundle_sha256) == 64
    changed_anchor = dict(result.anchor_specs[0], selector="#elsewhere")
    for changed in (
        dataclasses.replace(result, code=result.code + "\n# edited\n"),
        dataclasses.replace(
            result, anchor_specs=(changed_anchor, *result.anchor_specs[1:])
        ),
        dataclasses.replace(result, held_out_index=0),
        dataclasses.replace(result, verified_bundle_sha256=""),
    ):
        with pytest.raises(ValueError, match="changed after"):
            save_program(changed, tmp_path / "p.py")
    assert not (tmp_path / "p.py").exists()
    program_path = tmp_path / "program.py"
    save_program(result, program_path)
    load_synthesized_program(
        program_path,
        catalog=_catalog(),
        input_fields=SCHEMA,
        expected_bundle_sha256=result.verified_bundle_sha256,
    )
    with pytest.raises(Escalation, match="PROGRAM_META_MISMATCH"):
        load_synthesized_program(
            program_path,
            catalog=_catalog(),
            input_fields=SCHEMA,
            expected_bundle_sha256="0" * 64,
        )


def _pager_kernel(browser: Any, port: int, path: str = "/pager") -> Any:
    context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    page = context.new_page()
    specs = [
        AnchorSpec("ident", "#ident", "text"),
        AnchorSpec("item", "#item", "text"),
        AnchorSpec("body", "#body", "text"),
        AnchorSpec("copy", "#copy", "button", commits=True),
        AnchorSpec("next", "#next", "button", commits=True),
    ]
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="ident",
    )
    state = InterruptState(table=None, portal_origin="records.example")
    kernel = PlaywrightAnchorKernel(page, catalog, state, timeout_ms=3000)
    kernel.goto(f"http://127.0.0.1:{port}{path}")
    return kernel


def test_pager_controls_marked_committing_pass_the_write_fence(
    browser_site: Any,
) -> None:
    browser, port = browser_site
    kernel = _pager_kernel(browser, port)
    fenced: list[int] = []
    kernel.before_commit = lambda: fenced.append(kernel.commits_sent)
    try:
        items = kernel.collect_paginated(
            item_anchor="item",
            next_anchor="next",
            copy_anchor="copy",
            body_anchor="body",
            identity_anchor="ident",
            fields={},
            identity={"last": "Long", "mrn": "123"},
        )
        assert [i["text"] for i in items] == ["First note body"]
        assert fenced == [0] and kernel.commits_sent == 1
    finally:
        kernel.page.context.close()


def _chart_kernel(browser: Any, port: int, path: str) -> Any:
    page = browser.new_context().new_page()
    specs = [
        AnchorSpec("header", "#header", "text"),
        AnchorSpec("status", "#status", "text"),
        AnchorSpec("save", "#save", "button", commits=True),
    ]
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="header",
    )
    state = InterruptState(table=None, portal_origin="records.example")
    kernel = PlaywrightAnchorKernel(page, catalog, state, timeout_ms=3000)
    kernel.goto(f"http://127.0.0.1:{port}{path}")
    return kernel


@pytest.mark.parametrize(
    ("path", "read", "acknowledged"),
    [
        ("/chart-ok", "status", True),  # 2xx, then a new saved line
        ("/chart-ok", "header", False),  # the old header proves nothing
        ("/chart-quiet", "header", False),  # 2xx but nothing new on screen
        ("/chart-silent", "header", False),  # no write went out at all
    ],
)
def test_write_confirmation_needs_new_evidence(
    browser_site: Any, path: str, read: str, acknowledged: bool
) -> None:
    browser, port = browser_site
    kernel = _chart_kernel(browser, port, path)
    try:
        kernel.read_text("header")  # the operator looked at the chart first
        kernel.click("save")
        if acknowledged:
            kernel.page.wait_for_selector("#status:not(:empty)", timeout=3000)
        else:
            kernel.page.wait_for_timeout(100)
        kernel.read_text(read)
        assert kernel.settle_writes()
        assert kernel.row_acknowledged(["Long", "LONG, JANE"]) is acknowledged
    finally:
        kernel.page.context.close()


def test_a_2xx_answer_that_reports_an_error_is_a_rejection(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _chart_kernel(browser, port, "/chart-refused")
    try:
        with pytest.raises(Escalation, match="WRITE_REJECTED"):
            kernel.click("save")
        assert kernel.rejections == 1
        kernel.read_text("header")
        assert not kernel.row_acknowledged(["Long"])
    finally:
        kernel.page.context.close()


def test_result_files_must_store_this_rows_key(tmp_path: Path) -> None:
    from openadapt.demo_synthesis import find_result_file

    out = tmp_path / "out"
    # A current-format file whose stored key is another row's.
    _result_file(out, item_file_name("r1"), {"row_id": "r2", "status": "OK"})
    assert find_result_file(out, "r1", key_field="row_id") is None
    assert assemble_output(out, ["r1"], key_field="row_id") == ""
    # A legacy file is moved with exactly the bytes that were checked.
    raw = '{"row_id": "r3",   "status": "OK"}\n'
    (out / "results" / "r3.json").write_text(raw)
    path = find_result_file(out, "r3", key_field="row_id")
    assert path is not None and path.name == item_file_name("r3")
    assert path.read_text() == raw
    assert not (out / "results" / "r3.json").exists()


# ---------------------------------------------------------------------------
# Round 4 regressions
# ---------------------------------------------------------------------------


def test_kernel_argument_keys_are_aliased_whole_and_translated_back(
    tmp_path: Path,
) -> None:
    # Ordinary words, but together a name: never sent word by word.
    event = {
        "op": "collect_paginated",
        "args": {
            "item_anchor": "go",
            "fields": {"may_day": "status_text"},
            "identity": {"rose_hill": "x", "mrn": "y"},
        },
        "result": [{"may_day": "Draft", "text": "body"}],
    }
    reply = (
        "def process_record(record, ctx):\n"
        "    items = ctx.collect_paginated(item_anchor='go', fields={'FIELD': "
        "'status_text'}, identity={'IDENT': record.row_id, 'mrn': "
        "record.name.last})\n"
        "    return {'status': items[0]['FIELD']}\n"
    )
    sent_prompts: list[str] = []

    def answer(prompt: str) -> str:
        sent = json.loads(prompt)["demonstrations"][0]["events"][-1]
        field = next(iter(sent["args"]["fields"]))
        ident = next(k for k in sent["args"]["identity"] if k != "mrn")
        sent_prompts.append(prompt)
        return reply.replace("FIELD", field).replace("IDENT", ident)

    synth = TraceSynthesizer(
        transport=answer,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(SECRET, today_ref=TODAY),
        catalog=_catalog(),
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration="Collect the notes.",
    )
    result = synth.synthesize(
        _traces([event]),
        replay=lambda code, trace: trace.output,
        held_out_index=2,
        allowed_literals=("OK",),
    )
    wire = sent_prompts[0]
    sent = json.loads(wire)["demonstrations"][0]["events"][-1]
    assert "may_day" not in wire and "rose_hill" not in wire
    (field,) = sent["args"]["fields"]
    assert re.fullmatch(r"field_\d+", field)
    assert set(sent["result"][0]) == {field, "text"}
    ident = set(sent["args"]["identity"]) - {"mrn"}
    assert len(ident) == 1 and re.fullmatch(r"field_\d+", ident.pop())
    assert "'may_day'" in result.code and "'rose_hill'" in result.code
    assert "field_" not in result.code


def test_punctuation_only_identifiers_still_change() -> None:
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    for raw in ("---", "/", "#.#", "*"):
        out = shifter.shift_identifier(raw)
        assert out and out != raw, raw
        assert shifter.shift_identifier(raw) == out  # stable
    # A punctuation-only identifier does not rewrite slashes in free text.
    shifted = shifter.shift_text("seen 03/15/2026")
    assert re.search(r"\d\d/\d\d/\d{4}", shifted), shifted


@pytest.mark.parametrize(
    "line",
    [
        "    x = 'a'.replace('a', 'aa', count=5)\n",
        "    x = ','.join(['a'], **{})\n",
    ],
)
def test_replace_and_join_with_keywords_are_rejected(line: str) -> None:
    out = _violations(HEAD + line + "    return {}\n")
    assert any(v.startswith("forbidden_") for v in out), out


@pytest.mark.parametrize("op", ["+=", "-=", "*=", "|=", "%=", "//=", "^=", ">>="])
def test_every_subscript_augmented_assign_is_rejected(op: str) -> None:
    body = f"    d = {{'k': 1}}\n    d['k'] {op} 2\n    return {{}}\n"
    assert "augmented_assign_needs_a_name" in _violations(HEAD + body)


def test_negative_number_literals_are_checked_signed() -> None:
    from openadapt.demo_synthesis import TaintSet, _trace_literals_json

    taint = TaintSet.from_literals(_trace_literals_json({"result": -731942.0}))
    for lit in ("-731942.0", "-731942", "731942"):
        code = HEAD + f"    x = {lit}\n    return {{}}\n"
        assert "tainted_demo_literal" in _violations_with(code, taint), lit
    signed_only = TaintSet.from_literals(["-731942.0"])
    code = HEAD + "    x = -731942.0\n    return {}\n"
    assert "tainted_demo_literal" in _violations_with(code, signed_only)
    ok = HEAD + "    x = -7\n    return {}\n"
    assert "tainted_demo_literal" not in _violations_with(ok, taint)


def test_off_origin_dialogs_and_screens_are_never_read(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/modal", table=_RecordingTable())
    try:
        kernel.page.goto(f"http://localhost:{port}/modal")
        for call in (kernel.probe_modal, kernel.clear_interrupts, kernel.screenshot):
            with pytest.raises(Escalation) as exc:
                call()
            assert exc.value.code == "CROSS_ORIGIN", call
        with pytest.raises(Escalation) as exc:
            kernel.click("go")
        assert exc.value.code == "CROSS_ORIGIN"
        assert kernel.interrupts.table.origins == []
    finally:
        kernel.page.context.close()


def test_no_screenshot_is_taken_off_the_authorized_origin(tmp_path: Path) -> None:
    kernel = FakeKernel(_catalog_home_only())
    shots: list[int] = []
    kernel.screenshot = lambda: shots.append(1) or b"png"  # type: ignore[method-assign]
    off = {"now": False}

    def require_origin() -> None:
        if off["now"]:
            raise Escalation("CROSS_ORIGIN", "the page left the authorized origin")

    kernel.require_origin = require_origin  # type: ignore[method-assign]

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        off["now"] = True
        raise Escalation("UNSEEN_MODAL", "no approved branch", ModalSnapshot([], []))

    crystallizer = _Crystallizer()
    runner, _ = _runner(tmp_path, kernel, program, crystallizer=crystallizer)
    report = runner.run([{"row_id": "r1"}])
    assert report.outcomes[0].escalation == "CROSS_ORIGIN"
    assert shots == [] and crystallizer.calls == 0


def test_a_committing_copy_is_never_clicked_twice(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _pager_kernel(browser, port, "/pager-bad-copy")
    try:
        with pytest.raises(Escalation) as exc:
            kernel.collect_paginated(
                item_anchor="item",
                next_anchor="next",
                copy_anchor="copy",
                body_anchor="body",
                identity_anchor="ident",
                fields={},
                identity={"last": "Long", "mrn": "123"},
            )
        assert exc.value.code == "STALE_CLIPBOARD"
        assert kernel.commits_sent == 1
    finally:
        kernel.page.context.close()


def test_a_non_committing_copy_is_still_retried() -> None:
    class Pager:
        copies = 0

        def identity_text(self) -> str:
            return "LONG, JANE MRN 123"

        def is_empty(self) -> bool:
            return False

        def page_digest(self) -> str:
            return "d1"

        def read_fields(self) -> dict[str, str]:
            return {}

        def visible_body(self) -> str:
            return "body"

        def copy_body(self, sentinel: str) -> str:
            Pager.copies += 1
            return "wrong"

        def wait(self, seconds: float) -> None:
            return None

    for retries, clicks in ((0, 1), (2, 3)):
        Pager.copies = 0
        with pytest.raises(Escalation, match="STALE_CLIPBOARD"):
            collect_paginated(
                Pager(),  # type: ignore[arg-type]
                identity={"last": "Long", "mrn": "123"},
                copy_retries=retries,
                settle_s=0,
            )
        assert Pager.copies == clicks


class _CopyPager:
    """One page whose visible body and clipboard text a test sets."""

    def __init__(self, visible: str, copied: str) -> None:
        self.visible, self.copied = visible, copied

    def identity_text(self) -> str:
        return "LONG, JANE MRN 123"

    def is_empty(self) -> bool:
        return False

    def page_digest(self) -> str:
        return "d1"

    def read_fields(self) -> dict[str, str]:
        return {}

    def visible_body(self) -> str:
        return self.visible

    def copy_body(self, sentinel: str) -> str:
        return self.copied

    def next_state(self) -> bool:
        return False

    def wait(self, seconds: float) -> None:
        return None


class _SwitchDuringReadPager(_CopyPager):
    """Record A12's last page turns into record B34's while it is read."""

    def __init__(self, when: str, change: str) -> None:
        super().__init__("note of A12", "note of A12")
        self.when, self.change = when, change
        self.header, self.digest = "SYNTH A12", "page of A12"

    def _switch(self) -> None:
        if self.change == "record":
            self.header = "SYNTH B34"
        self.digest = "page of B34"
        self.visible = self.copied = "note of B34"

    def identity_text(self) -> str:
        return self.header

    def page_digest(self) -> str:
        return self.digest

    def read_fields(self) -> dict[str, str]:
        fields = {"title": "note of A12"}
        if self.when == "read":
            self._switch()
        return fields

    def copy_body(self, sentinel: str) -> str:
        copied = self.copied
        if self.when == "copy":
            self._switch()
            # A record switch lands just after the copy; a page switch lands
            # before the clipboard is filled.
            if self.change == "page":
                copied = self.copied
        return copied


@pytest.mark.parametrize(
    ("when", "change", "code"),
    [
        ("read", "record", "WRONG_RECORD"),
        ("read", "page", "STALE_PAGE"),
        ("copy", "record", "WRONG_RECORD"),
        # The clipboard holds B34's note, which is not the body checked.
        ("copy", "page", "STALE_CLIPBOARD"),
    ],
)
def test_a_page_that_changes_during_its_read_or_copy_is_refused(
    when: str, change: str, code: str
) -> None:
    # Next is disabled: no later page check could catch the switch instead.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            _SwitchDuringReadPager(when, change),  # type: ignore[arg-type]
            identity={"l": "SYNTH", "id": "A12"},
            settle_s=0,
        )
    assert exc.value.code == code


class _FieldsOfAnotherItemPager(_CopyPager):
    """The title is read while item B shows; the body once item A is back."""

    def __init__(self) -> None:
        super().__init__("Body A", "Body A")
        self.title_reads = 0

    def read_fields(self) -> dict[str, str]:
        self.title_reads += 1
        return {"title": "Title B" if self.title_reads == 1 else "Title A"}


def test_a_pager_read_field_by_field_never_mixes_two_items() -> None:
    # Header and page digest show item A on both looks; without reading the
    # item's content again this returns Title B beside Body A.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            _FieldsOfAnotherItemPager(),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"


def test_a_snapshot_whose_digest_is_not_its_content_is_refused() -> None:
    from openadapt.demo_synthesis import item_digest_of

    class Pager(_CopyPager):
        def read_page_snapshot(self) -> tuple[str, dict[str, str], str, str]:
            digest = item_digest_of({"title": "Title A"}, "Body A")
            return "LONG, JANE MRN 123", {"title": "Title B"}, "Body A", digest

    with pytest.raises(Escalation) as exc:
        collect_paginated(
            Pager("Body A", "Body A"),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"


class _LegacyPager(_CopyPager):
    """A pager with no snapshot: another record with the same note loads as
    its Next control is looked at, and shows Next disabled."""

    def __init__(self) -> None:
        super().__init__("Same note.", "Same note.")
        self.header = "LONG, JANE MRN 123"

    def identity_text(self) -> str:
        return self.header

    def next_state(self) -> bool:
        self.header = "LONG, JOHN MRN 456"
        return False


def test_a_record_switch_during_the_next_lookup_halts_without_a_snapshot() -> None:
    # The item's fields and body read again are the same: only the identity
    # header shows the other record. Without that check this returns one
    # note filed under MRN 123 and ends the list on MRN 456's Next.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            _LegacyPager(),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "WRONG_RECORD"


class _PositionMovesOnNextLookupPager(_CopyPager):
    """A pager with no snapshot whose two notes differ only in their position
    label: the second shows, with Next disabled, as Next is looked at."""

    def __init__(self) -> None:
        super().__init__("Same note.", "Same note.")
        self.position = "Item 1 of 2"

    def page_digest(self) -> str:
        return self.position

    def next_state(self) -> bool:
        self.position = "Item 2 of 2"
        return False


def test_a_page_change_during_the_next_lookup_halts_without_a_snapshot() -> None:
    # Fields, body and header read again are the same: only the page digest
    # shows the other note. Ending there returns one note of two.
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            _PositionMovesOnNextLookupPager(),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"


class _DigestMovesOnHoverPager(_CopyPager):
    """Three items; items 1 and 2 share fields and body, and only the page
    digest tells them apart. Item 2 takes the screen as the pointer reaches
    Next, before it is pressed."""

    def __init__(self) -> None:
        super().__init__("Same note.", "Same note.")
        self.at = 1
        self.pointed = False

    def empty_shown(self) -> bool:
        return False

    def page_digest(self) -> str:
        return f"page {self.at}"

    def visible_body(self) -> str:
        return "Same note." if self.at < 3 else "Last note."

    def copy_body(self, sentinel: str) -> str:
        return self.visible_body()

    def next_state(self) -> bool:
        return self.at < 3

    def point_at_next(self) -> None:
        if not self.pointed:
            self.pointed = True
            self.at = 2

    def advance(self) -> None:
        self.at += 1


def test_a_page_change_as_the_pointer_reaches_next_halts_without_a_snapshot() -> None:
    # Fields, body and header read again after the hover are item 1's: only
    # the page digest shows item 2. Pressing Next would skip it.
    pager = _DigestMovesOnHoverPager()
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"
    assert pager.at == 2


class _FourValueSnapshotHoverPager(_DigestMovesOnHoverPager):
    """:class:`_DigestMovesOnHoverPager` read from a four-value snapshot,
    which gives no item text to tell items 1 and 2 apart."""

    def read_page_snapshot(self) -> tuple[str, dict[str, str], str, str]:
        body = self.visible_body()
        return self.identity_text(), {}, body, item_digest_of({}, body)


def test_a_four_value_snapshot_still_has_its_page_digest_checked_on_hover() -> None:
    # The snapshot read again after the hover is item 1's: only the page
    # digest shows item 2. Pressing Next would skip it.
    pager = _FourValueSnapshotHoverPager()
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"
    assert pager.at == 2


class _CopyBringsUpTwinPager(_CopyPager):
    """Two items alike in fields and body; the copy copies item 1 and shows
    item 2, whose Next is disabled. Only the page digest tells them apart."""

    def __init__(self) -> None:
        super().__init__("Same note.", "Same note.")
        self.at = 1

    def empty_shown(self) -> bool:
        return False

    def page_digest(self) -> str:
        return f"page {self.at}"

    def copy_body(self, sentinel: str) -> str:
        self.at = 2
        return self.copied

    def next_state(self) -> bool:
        return self.at < 2


def test_a_copy_that_brings_up_a_twin_item_halts_without_item_text() -> None:
    # Ending on item 2's disabled Next would return one item of two.
    pager = _CopyBringsUpTwinPager()
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"
    assert pager.at == 2


class _TwinDuringSecondSnapshotPager(_CopyBringsUpTwinPager):
    """Twin items told apart only by the page digest; item 2 takes the screen
    during the second snapshot, the one that checks the item read."""

    def __init__(self) -> None:
        super().__init__()
        self.snapshots = 0

    def read_page_snapshot(self) -> tuple[str, dict[str, str], str, str, str]:
        self.snapshots += 1
        if self.snapshots == 2:
            self.at = 2
        body = self.visible
        return self.identity_text(), {}, body, item_digest_of({}, body), ""

    def copy_body(self, sentinel: str) -> str:
        return self.copied


def test_a_page_switch_during_the_second_snapshot_never_resets_the_baseline() -> None:
    # Item 2's digest, taken after the switch, would pass every later check
    # and its disabled Next would end the list on one item of two.
    pager = _TwinDuringSecondSnapshotPager()
    with pytest.raises(Escalation) as exc:
        collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_s=0,
        )
    assert exc.value.code == "STALE_PAGE"
    assert pager.at == 2


def _copy(visible: str, copied: str, *, ocr_spacing: bool) -> list[dict[str, str]]:
    return collect_paginated(
        _CopyPager(visible, copied),  # type: ignore[arg-type]
        identity={"last": "Long", "mrn": "123"},
        settle_s=0,
        ocr_spacing=ocr_spacing,
    )


def test_paging_waits_for_the_next_page_and_never_ends_on_a_blank_one() -> None:
    class Pager(_CopyPager):
        def __init__(self, pages: list[str], loading: int, marker: bool) -> None:
            super().__init__("", "")
            self.pages, self.at = pages, 0
            self.loading_polls, self.loading = loading, 0
            self.marker = marker

        def _body(self) -> str:
            return "" if self.loading else self.pages[self.at]

        def is_empty(self) -> bool:
            return not self._body()

        def empty_shown(self) -> bool:
            return self.marker and not self.loading and not self.pages[self.at]

        def page_digest(self) -> str:
            return self._body()

        def visible_body(self) -> str:
            return self._body()

        def copy_body(self, sentinel: str) -> str:
            return self._body()

        def next_state(self) -> bool:
            return self.at < len(self.pages) - 1

        def advance(self) -> None:
            self.at += 1
            self.loading = self.loading_polls

        def wait(self, seconds: float) -> None:
            self.loading = max(0, self.loading - 1)

    def run(pages: list[str], loading: int = 0, marker: bool = False) -> list[str]:
        out = collect_paginated(
            Pager(pages, loading, marker),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_polls=3,
            settle_s=0,
        )
        return [o["text"] for o in out]

    # The old page's rows are gone while the next one loads: keep waiting.
    assert run(["note one", "note two"], loading=2) == ["note one", "note two"]
    # Still blank when the wait runs out: halt, never a partial list.
    with pytest.raises(Escalation, match="STALE_PAGE"):
        run(["note one", "note two"], loading=50)
    # A blank page after Next with no empty marker halts too.
    with pytest.raises(Escalation, match="STALE_PAGE"):
        run(["note one", ""])
    # The catalog's empty marker is a real end of the list.
    assert run(["note one", ""], marker=True) == ["note one"]


def test_paging_never_turns_past_max_pages() -> None:
    class Pager(_CopyPager):
        def __init__(self, pages: list[str]) -> None:
            super().__init__("", "")
            self.pages, self.at = pages, 0

        def empty_shown(self) -> bool:
            return False

        def page_digest(self) -> str:
            return self.pages[self.at]

        def visible_body(self) -> str:
            return self.pages[self.at]

        def copy_body(self, sentinel: str) -> str:
            return self.pages[self.at]

        def next_state(self) -> bool:
            return self.at < len(self.pages) - 1

        def advance(self) -> None:
            self.at += 1

    def run(pager: Pager, max_pages: int) -> list[str]:
        out = collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_polls=3,
            settle_s=0,
            max_pages=max_pages,
        )
        return [o["text"] for o in out]

    # One page allowed and Next still enabled: halt, never turned.
    pager = Pager(["note one", "note two"])
    with pytest.raises(Escalation, match="LOOP_GUARD_EXCEEDED"):
        run(pager, 1)
    assert pager.at == 0
    assert run(Pager(["note one", "note two"]), 2) == ["note one", "note two"]


def test_scrolling_never_reads_past_max_pages() -> None:
    class Pager(_CopyPager):
        def __init__(self, pages: list[str]) -> None:
            super().__init__("", "")
            self.pages, self.at, self.copies = pages, 0, 0

        def empty_shown(self) -> bool:
            return False

        def page_digest(self) -> str:
            return self.pages[self.at]

        def visible_body(self) -> str:
            return self.pages[self.at]

        def copy_body(self, sentinel: str) -> str:
            self.copies += 1
            return self.pages[self.at]

        def next_state(self) -> None:
            return None

        def advance(self) -> None:
            self.at = min(self.at + 1, len(self.pages) - 1)

    def run(pager: Pager, max_pages: int) -> list[str]:
        out = collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_polls=3,
            settle_s=0,
            max_pages=max_pages,
        )
        return [o["text"] for o in out]

    # Scroll mode, one page allowed: the scroll brings up a second page,
    # never read or copied.
    pager = Pager(["note one", "note two"])
    with pytest.raises(Escalation, match="LOOP_GUARD_EXCEEDED"):
        run(pager, 1)
    assert pager.copies == 1
    # The scroll leaves the one page in place: the list ended within bound.
    assert run(Pager(["note one"]), 1) == ["note one"]
    assert run(Pager(["note one", "note two"]), 2) == ["note one", "note two"]


class _OneItemScrollPager(_CopyPager):
    """Scroll mode, one item then ``after`` ("" for the empty marker)."""

    def __init__(self, pages: list[str]) -> None:
        super().__init__("", "")
        self.pages, self.at, self.copies = pages, 0, 0

    def is_empty(self) -> bool:
        return not self.pages[self.at]

    def empty_shown(self) -> bool:
        return not self.pages[self.at]

    def page_digest(self) -> str:
        return self.pages[self.at]

    def visible_body(self) -> str:
        return self.pages[self.at]

    def copy_body(self, sentinel: str) -> str:
        self.copies += 1
        return self.pages[self.at]

    def next_state(self) -> None:
        return None

    def advance(self) -> None:
        self.at = min(self.at + 1, len(self.pages) - 1)


def _scroll_run(pager: _OneItemScrollPager, max_pages: int) -> list[str]:
    out = collect_paginated(
        pager,  # type: ignore[arg-type]
        identity={"last": "Long", "mrn": "123"},
        settle_polls=3,
        settle_s=0,
        max_pages=max_pages,
    )
    return [o["text"] for o in out]


@pytest.mark.parametrize("max_pages", [0, -1])
def test_no_page_allowed_reads_and_copies_nothing(max_pages: int) -> None:
    # Codex R33: max_pages=0 never reads or copies page 1: an item on
    # screen halts, an empty list ends.
    pager = _OneItemScrollPager(["note one"])
    with pytest.raises(Escalation, match="LOOP_GUARD_EXCEEDED"):
        _scroll_run(pager, max_pages)
    assert pager.copies == 0
    assert _scroll_run(_OneItemScrollPager([""]), max_pages) == []


@pytest.mark.parametrize("max_pages", [1, 2])
def test_a_scroll_to_the_empty_marker_on_the_last_page_ends_the_list(
    max_pages: int,
) -> None:
    # Codex R33: the probe scroll past the one page allowed brings up the
    # empty marker: the list ended there, its one item kept.
    pager = _OneItemScrollPager(["note one", ""])
    assert _scroll_run(pager, max_pages) == ["note one"]
    assert pager.copies == 1


class _MarkerBesideItemPager(_OneItemScrollPager):
    """Codex R34: the scroll brings up "note two" with the empty marker
    beside it."""

    def is_empty(self) -> bool:
        return self.at > 0 or not self.pages[self.at]

    def empty_shown(self) -> bool:
        return self.at > 0

    def has_item(self) -> bool:
        return bool(self.pages[self.at])


def test_an_item_beside_the_empty_marker_past_the_last_page_is_no_end() -> None:
    pager = _MarkerBesideItemPager(["note one", "note two"])
    with pytest.raises(Escalation, match="LOOP_GUARD_EXCEEDED"):
        _scroll_run(pager, 1)
    # With pages to go, the page is neither read nor taken as the end.
    with pytest.raises(Escalation, match="STALE_PAGE"):
        _scroll_run(_MarkerBesideItemPager(["note one", "note two"]), 2)


class _HeaderOnlyScrollPager(_OneItemScrollPager):
    """Codex R34: the scroll turns only the identity header to another
    record's, the item and the page digest alike."""

    def identity_text(self) -> str:
        return "LONG, JANE MRN 123" if self.at == 0 else "SHORT, BOB MRN 456"

    def advance(self) -> None:
        self.at = 1


def test_a_scroll_that_turns_only_the_header_does_not_end_the_list() -> None:
    pager = _HeaderOnlyScrollPager(["note one", "note one"])
    with pytest.raises(Escalation, match="WRONG_RECORD"):
        _scroll_run(pager, 5)


def test_dialog_words_take_interactive_with_flow_4_2_ocr_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # openadapt-flow 4.2.0's OcrWord has six fields, no ``interactive``.
    import dataclasses

    import openadapt_flow.pixel_prepare_card as card

    from openadapt.demo_synthesis import ocr_word

    @dataclasses.dataclass(frozen=True)
    class OcrWord:
        text: str
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        confidence: float = 1.0

    monkeypatch.setattr(card, "OcrWord", OcrWord)
    word = ocr_word(text="Continue", x=1, y=2, width=3, height=4, interactive=True)
    assert isinstance(word, OcrWord)
    assert (word.text, word.width, word.interactive) == ("Continue", 3, True)
    assert ocr_word(text="Save changes?").interactive is False
    # Flow's own OcrWord is used as it is when it has the field (4.3 on);
    # 4.2.0's, which has not, gets a subclass of it that has.
    monkeypatch.undo()
    word = ocr_word(text="Continue", interactive=True)
    assert isinstance(word, card.OcrWord) and word.interactive is True
    if any(f.name == "interactive" for f in dataclasses.fields(card.OcrWord)):
        assert type(word) is card.OcrWord


def test_paging_waits_for_a_first_page_still_loading() -> None:
    class Pager(_CopyPager):
        def __init__(self, body: str, loading: int, marker: bool) -> None:
            super().__init__("", "")
            self.body, self.loading, self.marker = body, loading, marker

        def _body(self) -> str:
            return "" if self.loading else self.body

        def is_empty(self) -> bool:
            return not self._body()

        def empty_shown(self) -> bool:
            return self.marker and not self.loading and not self.body

        def page_digest(self) -> str:
            return self._body()

        def visible_body(self) -> str:
            return self._body()

        def copy_body(self, sentinel: str) -> str:
            return self._body()

        def wait(self, seconds: float) -> None:
            self.loading = max(0, self.loading - 1)

    def run(body: str, loading: int, marker: bool) -> list[str]:
        out = collect_paginated(
            Pager(body, loading, marker),  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            settle_polls=3,
            settle_s=0,
        )
        return [o["text"] for o in out]

    # A marker is declared: the first page's rows are waited for.
    assert run("note one", loading=2, marker=True) == ["note one"]
    # Neither rows nor the marker before the wait runs out: halt.
    with pytest.raises(Escalation, match="STALE_PAGE"):
        run("note one", loading=50, marker=True)
    # The marker on the first page is a truly empty list.
    assert run("", loading=0, marker=True) == []
    # No marker declared: the first row, arriving after 2 polls, is waited for.
    assert run("note one", loading=2, marker=False) == ["note one"]
    # No marker declared and no row ever arrives: halt, never an empty list.
    with pytest.raises(Escalation, match="STALE_PAGE"):
        run("note one", loading=50, marker=False)
    with pytest.raises(Escalation, match="STALE_PAGE"):
        run("", loading=0, marker=False)


def test_paging_checks_identity_again_after_the_first_page_loads() -> None:
    class Pager(_CopyPager):
        def __init__(self, body: str, marker: bool) -> None:
            super().__init__("", "")
            self.body, self.marker = body, marker
            self.loading, self.header = 2, "Long 123"

        def identity_text(self) -> str:
            return self.header

        def _body(self) -> str:
            return "" if self.loading else self.body

        def is_empty(self) -> bool:
            return not self._body()

        def empty_shown(self) -> bool:
            return self.marker and not self.loading and not self.body

        def page_digest(self) -> str:
            return self._body()

        def visible_body(self) -> str:
            return self._body()

        def copy_body(self, sentinel: str) -> str:
            return self._body()

        def wait(self, seconds: float) -> None:
            # Record B finishes loading while record A's header was shown.
            self.loading = max(0, self.loading - 1)
            if not self.loading:
                self.header = "Long 456"

    for body, marker in (("note of B", False), ("", True)):
        with pytest.raises(Escalation, match="WRONG_RECORD"):
            collect_paginated(
                Pager(body, marker),  # type: ignore[arg-type]
                identity={"last": "Long", "mrn": "123"},
                settle_polls=3,
                settle_s=0,
            )


def test_every_paged_item_is_charged_even_with_no_skip_statuses() -> None:
    from openadapt.demo_synthesis import _ACTIVE_BUDGET, _WorkBudget

    class Pager(_CopyPager):
        def __init__(self, pages: int) -> None:
            super().__init__("", "")
            self.pages, self.at = pages, 0

        def page_digest(self) -> str:
            return f"page {self.at}"

        def visible_body(self) -> str:
            return f"note {self.at}"

        def copy_body(self, sentinel: str) -> str:
            return f"note {self.at}"

        def empty_shown(self) -> bool:
            return False

        def next_state(self) -> bool:
            return self.at < self.pages - 1

        def advance(self) -> None:
            self.at += 1

    def run(pages: int, max_steps: int) -> int:
        token = _ACTIVE_BUDGET.set(_WorkBudget(max_steps))
        try:
            return len(
                collect_paginated(
                    Pager(pages),  # type: ignore[arg-type]
                    identity={"last": "Long", "mrn": "123"},
                    skip_statuses=[],
                    settle_s=0,
                )
            )
        finally:
            _ACTIVE_BUDGET.reset(token)

    assert run(5, 5) == 5
    with pytest.raises(Escalation, match="WORK_BUDGET_EXCEEDED"):
        run(6, 5)


@pytest.mark.parametrize("ocr_spacing", [False, True])
def test_a_copy_that_splits_a_number_never_matches(ocr_spacing: bool) -> None:
    # "1 25 mg" is not "125 mg", whether the screen was read from the DOM
    # or by OCR.
    for visible, copied in (("125 mg", "1 25 mg"), ("1 25 mg", "125 mg")):
        with pytest.raises(Escalation, match="STALE_CLIPBOARD"):
            _copy(visible, copied, ocr_spacing=ocr_spacing)
    # Nor a number split from its unit by OCR.
    with pytest.raises(Escalation, match="STALE_CLIPBOARD"):
        _copy("Give 125mg daily", "Give 125 mg daily", ocr_spacing=True)


def test_dom_copies_compare_on_normalized_whitespace_only() -> None:
    out = _copy("Give  125 mg\n daily", " Give 125 mg daily ", ocr_spacing=False)
    assert out == [{"text": " Give 125 mg daily "}]
    # A lost word space is a difference on a DOM-read screen.
    with pytest.raises(Escalation, match="STALE_CLIPBOARD"):
        _copy("Thepatient was seen", "The patient was seen", ocr_spacing=False)


def test_ocr_copies_tolerate_a_lost_space_between_words() -> None:
    out = _copy(
        "Thepatient wasseen, 125 mg", "The patient was seen, 125 mg", ocr_spacing=True
    )
    assert out == [{"text": "The patient was seen, 125 mg"}]
    # Any other difference still fails.
    with pytest.raises(Escalation, match="STALE_CLIPBOARD"):
        _copy(
            "The patient was seen, 12.5 mg",
            "The patient was seen, 125 mg",
            ocr_spacing=True,
        )


@pytest.mark.parametrize(
    ("path", "acknowledged"),
    [
        ("/chart-banner", False),  # new banner, unchanged patient line
        ("/chart-banner-row", True),  # the new line itself names the row
    ],
)
def test_only_the_new_lines_can_name_the_saved_row(
    browser_site: Any, path: str, acknowledged: bool
) -> None:
    browser, port = browser_site
    kernel = _chart_kernel(browser, port, path)
    try:
        kernel.click("save")
        kernel.page.wait_for_selector("#banner:not(:text-is('Draft'))", timeout=3000)
        assert "LONG, JANE" in kernel.read_text("status")
        assert kernel.settle_writes()
        assert kernel.row_acknowledged(["Long", "LONG, JANE"]) is acknowledged
    finally:
        kernel.page.context.close()


def test_a_write_in_flight_before_the_click_confirms_nothing(
    browser_site: Any,
) -> None:
    browser, port = browser_site
    kernel = _chart_kernel(browser, port, "/chart-inflight")
    try:
        kernel.click("save")  # sends no write; the earlier one answers late
        kernel.page.wait_for_selector("#status:not(:empty)", timeout=3000)
        assert "LONG, JANE" in kernel.read_text("status")
        kernel.settle_writes()
        assert kernel.writes_confirmed == 0
        assert not kernel.row_acknowledged(["Long", "LONG, JANE"])
    finally:
        kernel.page.context.close()


def test_assembled_output_verifies_every_stored_key(tmp_path: Path) -> None:
    out = tmp_path / "out"
    # Without key_field, a file under this key's name storing another key
    # is still refused.
    _result_file(out, item_file_name("r1"), {"row_id": "r2", "status": "OK"})
    _result_file(out, item_file_name("r5"), {"row_id": "r5", "status": "OK"})
    _key_record(out, "r5", "r5")
    assert assemble_output(out, ["r1", "r5"]).splitlines() == [
        canonical_json({"row_id": "r5", "status": "OK"})
    ]
    with pytest.raises(Escalation, match="RESULT_MISSING"):
        assemble_output(out, ["r1"], committed=["r1"])


def test_assembled_output_reads_each_result_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    _result_file(out, item_file_name("r1"), {"row_id": "r1", "status": "OK"})
    reads: list[str] = []
    real = Path.read_bytes

    def counted(self: Path) -> bytes:
        reads.append(f"{self.parent.name}/{self.name}")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", counted)
    monkeypatch.setattr(
        Path, "read_text", lambda *a, **k: pytest.fail("result read twice")
    )
    assert json.loads(assemble_output(out, ["r1"], key_field="row_id")) == {
        "row_id": "r1",
        "status": "OK",
    }
    # The key record (none here) is a separate file; the result is read once.
    assert [r for r in reads if r.startswith("results/")] == [
        f"results/{item_file_name('r1')}"
    ]


def test_legacy_results_move_byte_for_byte(tmp_path: Path) -> None:
    from openadapt.demo_synthesis import find_result_file

    out = tmp_path / "out"
    (out / "results").mkdir(parents=True)
    (out / "receipts").mkdir(parents=True)
    raw = b'{"row_id": "r3",\r\n "status": "OK"}\r\n'
    receipt = b'{"sig": "x"}\r\n'
    (out / "results" / "r3.json").write_bytes(raw)
    (out / "receipts" / "r3.json").write_bytes(receipt)
    path = find_result_file(out, "r3", key_field="row_id")
    assert path is not None and path.read_bytes() == raw
    assert (out / "receipts" / path.name).read_bytes() == receipt
    assert assemble_output(out, ["r3"], key_field="row_id") == raw.decode() + "\n"


# ---------------------------------------------------------------------------
# Round 5 regressions
# ---------------------------------------------------------------------------


def test_aliased_keyword_names_are_translated_back() -> None:
    from openadapt.demo_synthesis import _unalias_code

    back = {"field_1": "rose_hill", "field_2": "May Day", "field_3": "mrn"}
    code = (
        "def process_record(record, ctx):\n"
        "    return ctx.collect_paginated(identity=dict(field_1=record.row_id, "
        "field_3=record.name.last), fields=dict(field_2='status_text'))\n"
    )
    out = _unalias_code(code, back)
    assert "field_" not in out
    call = ast.parse(out).body[0].body[0].value  # type: ignore[attr-defined]
    identity = next(kw.value for kw in call.keywords if kw.arg == "identity")
    assert [kw.arg for kw in identity.keywords] == ["rose_hill", "mrn"]
    # "May Day" is no identifier: the dict(...) call becomes a dict literal.
    fields = next(kw.value for kw in call.keywords if kw.arg == "fields")
    assert isinstance(fields, ast.Dict)
    assert [k.value for k in fields.keys] == ["May Day"]  # type: ignore[union-attr]
    # Any other call gets it spread from a dict.
    spread = _unalias_code("f(field_2=1, field_1=2)\n", back)
    assert ast.dump(ast.parse(spread)) == ast.dump(
        ast.parse("f(rose_hill=2, **{'May Day': 1})")
    )


def test_a_navigation_during_the_screenshot_discards_it(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _kernel(browser, port, "/status-ok")
    real = kernel.page

    class Page:
        """The real page, but it leaves and comes back while capturing."""

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def screenshot(self) -> bytes:
            real.goto(f"http://localhost:{port}/banner")
            real.goto(f"http://127.0.0.1:{port}/status-ok")
            return real.screenshot()

    try:
        assert kernel.screenshot()
        kernel.page = Page()
        with pytest.raises(Escalation) as exc:
            kernel.screenshot()
        assert exc.value.code == "CROSS_ORIGIN"
        assert kernel.page.url.startswith(f"http://127.0.0.1:{port}")
    finally:
        real.context.close()


def test_a_write_sent_on_hover_does_not_confirm_the_click(browser_site: Any) -> None:
    browser, port = browser_site
    kernel = _chart_kernel(browser, port, "/chart-hover")
    try:
        kernel.click("save")
        assert "LONG, JANE" in kernel.read_text("status")
        assert kernel.settle_writes()
        assert "/save-ok" in _POSTS  # the hover write went out and was answered
        assert kernel.writes_confirmed == 0
        assert not kernel.row_acknowledged(["Long", "LONG, JANE"])
    finally:
        kernel.page.context.close()


def _table_kernel(browser: Any, port: int, path: str) -> Any:
    page = browser.new_context().new_page()
    specs = [
        AnchorSpec("rows", "#rows", "table"),
        AnchorSpec("save", "#save", "button", commits=True),
    ]
    catalog = AnchorCatalog(
        portal_origin="records.example",
        anchors={s.anchor_id: s for s in specs},
        modal_selector=".modal",
        modal_text_selector=".title",
        modal_option_selector=".option",
        home_anchor="rows",
    )
    state = InterruptState(table=None, portal_origin="records.example")
    kernel = PlaywrightAnchorKernel(page, catalog, state, timeout_ms=3000)
    kernel.goto(f"http://127.0.0.1:{port}{path}")
    return kernel


@pytest.mark.parametrize(
    ("path", "values", "acknowledged"),
    [
        ("/table-status", ["r1", "LONG, JANE"], False),  # only Status changed
        ("/table-new-row", ["r9"], True),  # a new row ID cell
    ],
)
def test_table_evidence_is_judged_cell_by_cell(
    browser_site: Any, path: str, values: list[str], acknowledged: bool
) -> None:
    browser, port = browser_site
    kernel = _table_kernel(browser, port, path)
    try:
        kernel.read_table("rows")
        kernel.click("save")
        kernel.page.wait_for_function(
            "() => !document.body.innerText.includes('Draft') || "
            "document.querySelectorAll('#rows tbody tr').length > 1",
            timeout=3000,
        )
        kernel.read_table("rows")
        assert kernel.settle_writes() and kernel.writes_confirmed == 1
        assert kernel.row_acknowledged(values) is acknowledged
    finally:
        kernel.page.context.close()


def test_a_page_cycle_halts_before_copying_a_page_again() -> None:
    class Pager:
        def __init__(self) -> None:
            self.pages = ["A", "B", "A", "B"]
            self.at = 0
            self.copies: list[str] = []

        def identity_text(self) -> str:
            return "LONG, JANE MRN 123"

        def is_empty(self) -> bool:
            return False

        def page_digest(self) -> str:
            return self.pages[self.at]

        def read_fields(self) -> dict[str, str]:
            return {}

        def visible_body(self) -> str:
            return f"body {self.page_digest()}"

        def copy_body(self, sentinel: str) -> str:
            self.copies.append(self.page_digest())
            return self.visible_body()

        def empty_shown(self) -> bool:
            return False

        def next_state(self) -> bool:
            return True

        def advance(self) -> None:
            self.at += 1

        def wait(self, seconds: float) -> None:
            return None

    pager = Pager()
    with pytest.raises(Escalation, match="STALE_PAGE"):
        collect_paginated(
            pager,  # type: ignore[arg-type]
            identity={"last": "Long", "mrn": "123"},
            copy_retries=0,
            settle_s=0,
        )
    assert pager.copies == ["A", "B"]


def test_without_key_field_only_the_recorded_key_counts(tmp_path: Path) -> None:
    from openadapt.demo_synthesis import find_result_file

    out = tmp_path / "out"
    # Another row's result that mentions r1 in an unrelated field.
    _result_file(out, item_file_name("r1"), {"row_id": "r2", "related_id": "r1"})
    assert find_result_file(out, "r1") is None
    assert assemble_output(out, ["r1"]) == ""
    # A key record for another key is refused also with key_field.
    _key_record(out, "r1", "r2")
    _result_file(out, item_file_name("r1"), {"row_id": "r1", "status": "OK"})
    assert find_result_file(out, "r1") is None
    assert find_result_file(out, "r1", key_field="row_id") is None
    # The runner records the key with every result it writes.
    kernel = FakeKernel(_catalog_home_only())
    runner, _ = _runner(tmp_path, kernel, lambda record, ctx: {"status": "OK"})
    runner.run([{"row_id": "r7"}])
    assert json.loads(assemble_output(out, ["r7"])) == {"row_id": "r7", "status": "OK"}


# ---------------------------------------------------------------------------
# Round 6 regressions
# ---------------------------------------------------------------------------


def test_a_returned_key_for_another_row_is_refused(tmp_path: Path) -> None:
    kernel = FakeKernel(_catalog_home_only())

    def program(record: Any, ctx: Any) -> dict[str, Any]:
        return {"row_id": "r2", "status": "OK"}

    runner, _ = _runner(tmp_path, kernel, program)
    report = runner.run([{"row_id": "r1"}])
    assert report.outcomes[0].status != "OK"
    assert report.outcomes[0].escalation.startswith("CONFLICTING_OUTPUT_KEY")
    assert not list((tmp_path / "out" / "results").glob("*.json"))
    # Returning this row's own key is fine.
    runner, _ = _runner(
        tmp_path, kernel, lambda record, ctx: {"row_id": record.row_id, "status": "OK"}
    )
    runner.run([{"row_id": "r3"}])
    assert json.loads(assemble_output(tmp_path / "out", ["r3"]))["row_id"] == "r3"


def _evidence_kernel() -> Any:
    kernel = object.__new__(PlaywrightAnchorKernel)
    kernel.reads_since_commit = []
    kernel.fresh_reads_since_commit = []
    kernel._last_reads = {}
    kernel._pre_commit_reads = {}
    kernel._pre_commit_lines = set()
    kernel._pre_commit_screen = ""
    kernel.writes_confirmed = 1
    return kernel


@pytest.mark.parametrize(
    ("before", "after", "acknowledged"),
    [
        ("r1\tPending", "r1\tError", False),  # only the status cell changed
        ("r1  Pending", "r1  Error", False),
        ("r1\tPending", "r1\tPending\nSaved r1", True),
        ("r1  Pending", "Confirmation for r1", True),
    ],
)
def test_text_table_evidence_is_judged_cell_by_cell(
    before: str, after: str, acknowledged: bool
) -> None:
    kernel = _evidence_kernel()
    kernel._note_read(before, "status")
    kernel._note_pre_commit_screen(before)  # what the click sees first
    kernel.fresh_reads_since_commit.clear()
    kernel._note_read(after, "status")
    assert kernel.row_acknowledged(["r1"]) is acknowledged


class _ScreenshotPage:
    def __init__(self, kernel: Any, leave: bool) -> None:
        self.kernel = kernel
        self.leave = leave
        self.url = "https://records.example/chart"

    def screenshot(self) -> bytes:
        if self.leave:
            self.url = "https://other.example/"
            self.kernel._main_navigations += 1
            self.kernel._left_origin += 1
        raise RuntimeError("Target page, context or browser has been closed")


@pytest.mark.parametrize("leave", [True, False])
def test_a_screenshot_cut_short_by_leaving_is_a_cross_origin_halt(leave: bool) -> None:
    kernel = object.__new__(PlaywrightAnchorKernel)
    kernel.bound_origin = "https://records.example"
    kernel._main_navigations = 0
    kernel._left_origin = 0
    kernel.page = _ScreenshotPage(kernel, leave)
    if leave:
        with pytest.raises(Escalation) as exc:
            kernel.screenshot()
        assert exc.value.code == "CROSS_ORIGIN"
    else:
        with pytest.raises(RuntimeError):  # an unrelated error is not hidden
            kernel.screenshot()


def test_aliased_keywords_beside_a_base_dict_pass_the_firewall() -> None:
    from openadapt.demo_synthesis import _unalias_code

    code = (
        "def process_record(record, ctx):\n"
        "    base = dict(status=ctx.read_text('status_text'))\n"
        "    return dict(base, field_1=record.row_id)\n"
    )
    out = _unalias_code(code, {"field_1": "May Day"})
    assert verify_record_program_ast(out, catalog=_catalog(), input_fields=SCHEMA).ok, (
        out
    )
    program = compile_record_program(out, catalog=_catalog(), input_fields=SCHEMA)

    class Ctx:
        def read_text(self, anchor: str) -> str:
            return "OK"

    record = parse_record({"row_id": "r1", "name": "LONG, JANE"}, SCHEMA)
    assert program(record, Ctx()) == {"status": "OK", "May Day": "r1"}


def test_aliased_keywords_beside_a_pair_list_and_canonical_keys(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from openadapt.demo_synthesis import _unalias_code

    code = (
        "def process_record(record, ctx):\n"
        "    base = [('status', 'OK')]\n"
        "    return dict(base, field_1=record.row_id)\n"
    )
    out = _unalias_code(code, {"field_1": "May Day"})
    assert verify_record_program_ast(out, catalog=_catalog(), input_fields=SCHEMA).ok, (
        out
    )
    program = compile_record_program(out, catalog=_catalog(), input_fields=SCHEMA)
    record = parse_record({"row_id": "r1", "name": "LONG, JANE"}, SCHEMA)
    assert program(record, object()) == {"status": "OK", "May Day": "r1"}

    # Output key checks match _result_for_key: None cannot overwrite "None",
    # while "R1" and "r1" share the same canonical key and confirm cleanly.
    runner = object.__new__(BatchQueueRunner)
    runner.kernel = FakeKernel(_catalog())
    runner.key_field = "row_id"
    runner.input_schema = SCHEMA
    runner.signing_key = None
    runner.output_dir = tmp_path

    runner.program = lambda rec, ctx: {"row_id": None, "status": "OK"}
    with pytest.raises(Escalation) as exc:
        runner._wrapped(SimpleNamespace(row_id="None"), {})("none", 1, 1)
    assert exc.value.code == "CONFLICTING_OUTPUT_KEY"

    runner.program = lambda rec, ctx: {"row_id": "r1", "status": "OK"}
    holder: dict[str, object] = {}
    wrapped = runner._wrapped(SimpleNamespace(row_id="R1"), holder)
    wrapped("r1", 1, 1)
    assert holder["output"]["row_id"] == "r1"
    assert wrapped.last_receipt is not None
    assert wrapped.last_receipt.outcome == "confirmed"


def _selector_text(selector: str) -> list[str] | None:
    """The one ask of a selector of one branch asking one thing
    (:func:`_selector_says`), or None for one that asks nothing."""
    from openadapt.demo_synthesis import _selector_says

    says = _selector_says(selector)
    if says is None:
        return None
    assert len(says) == 1 and len(says[0][1]) == 1, says
    return says[0][1][0]


@pytest.mark.parametrize(
    ("selector", "want"),
    [
        ('internal:text="Caf\\u00e9"s', ["exact", "Café", ""]),
        ('text="say \\"hi\\""', ["runs", 'say "hi"', ""]),
        ("text='it\\'s'", ["runs", "it's", ""]),
        ('internal:text="No\\trows"i', ["contains", "No rows", ""]),
        ('text="Caf\\u00e9"', ["runs", "Cafu00e9", ""]),
        ('"Caf\\u00e9"', ["runs", "Cafu00e9", ""]),
        ('text="a\\\\b"', ["runs", "a\\b", ""]),
    ],
    ids=[
        "unicode-escape",
        "escaped-quote",
        "single-quoted",
        "tab-escape",
        "public-unicode-kept",
        "bare-unicode-kept",
        "public-backslash",
    ],
)
def test_a_quoted_text_query_is_read_with_its_escapes_undone(
    selector: str, want: list[str]
) -> None:
    # Codex R39: Playwright reads a double-quoted internal:text as JSON
    # reads it, so "Caf\\u00e9" is "Café". Codex R40: a public text= (or a
    # bare quoted string) only drops each backslash, keeping the character
    # after it: "Caf\\u00e9" is "Cafu00e9".
    from openadapt.demo_synthesis import _text_engine

    assert _text_engine(selector) == want
    assert _selector_text(selector) == want


@pytest.mark.parametrize(
    ("selector", "want"),
    [
        ('text="Say "go""', ["runs", 'Say "go"', ""]),
        ("text='it's'", ["runs", "it's", ""]),
        ('internal:text="Another\\q row"s', None),
        ("internal:text='No rows'", None),
        ('text="No rows"i', ["contains", '"No rows"i', ""]),
    ],
    ids=[
        "inner-double-quotes",
        "inner-single-quote",
        "internal-bad-json",
        "internal-single-quoted",
        "public-suffix-literal",
    ],
)
def test_a_text_query_is_unquoted_whole_as_playwright_unquotes_it(
    selector: str, want: list[str] | None
) -> None:
    # Codex R41: Playwright unquotes a text= body wrapped whole in one kind
    # of quote, inner quotes kept (text="Say "go"" is Say "go"); an
    # internal:text JSON cannot read, or single-quoted, is refused there, so
    # it is never matched here: Playwright raises its error.
    from openadapt.demo_synthesis import _text_engine

    assert _text_engine(selector) == want
    assert _selector_text(selector) == want
    assert _selector_text(f"{selector} >> visible=true") == want


@pytest.mark.parametrize(
    ("selector", "want"),
    [
        ('text="Invoice\ufeffrow"', ["runs", "Invoice row", ""]),
        ("text=Invoice\u3000\u00a0row", ["contains", "Invoice row", ""]),
        ('text="Invoice\x1crow"', ["runs", "Invoice\x1crow", ""]),
        ('internal:text="i', None),
        ('internal:text="s', None),
        ('internal:text="', ["contains", '"', ""]),
    ],
    ids=["bom", "ideographic-nbsp", "file-separator", "bad-i", "bad-s", "lone-quote"],
)
def test_a_text_query_is_spaced_and_parsed_as_playwright_s_javascript_does(
    selector: str, want: list[str] | None
) -> None:
    # Codex R42: Playwright collapses JavaScript's whitespace (\s: U+FEFF
    # too, never U+001C), and reads internal:text="i as the "..."i form
    # around an unterminated JSON string, which it refuses: never matched
    # here. A lone quote is plain text to it.
    from openadapt.demo_synthesis import _text_engine

    assert _text_engine(selector) == want
    assert _selector_text(selector) == want


@pytest.mark.parametrize(
    ("selector", "want"),
    [
        ('text= "Invoice row"', ["contains", '"Invoice row"', ""]),
        ('internal:text= "Invoice row"', ["contains", '"Invoice row"', ""]),
        ('internal:text="i﻿', None),
        ('﻿text="No rows"﻿', ["runs", "No rows", ""]),
    ],
    ids=["public-space", "internal-space", "bom-unterminated", "bom-trimmed"],
)
def test_a_text_query_s_body_is_kept_verbatim_as_playwright_keeps_it(
    selector: str, want: list[str] | None
) -> None:
    # Codex R43: Playwright trims a part as JavaScript's trim() does (U+FEFF
    # too) and keeps the body after "=" verbatim: text= "Invoice row" asks
    # for the quotes too, and internal:text="i﻿ is internal:text="i, which
    # it refuses.
    from openadapt.demo_synthesis import _text_engine

    assert _text_engine(selector) == want
    assert _selector_text(selector) == want


@pytest.mark.parametrize(
    ("selector", "parts", "bare", "says"),
    [
        (
            'main >> text="A >> B"',
            [("css", "main"), ("text", '"A >> B"')],
            'main >> text="A >> B"',
            ["runs", "A >> B", ""],
        ),
        (
            "#marker >> visible= true",
            [("css", "#marker"), ("visible", " true")],
            "#marker >> visible= true",
            None,
        ),
        (
            "#marker >> visible=true",
            [("css", "#marker"), ("visible", "true")],
            "#marker ",
            None,
        ),
        (
            'text= "A >> B"',
            [("text", ' "A'), ("css", 'B"')],
            'text= "A >> B"',
            None,
        ),
    ],
    ids=["quoted-chain", "visible-space", "visible", "quote-inside-body"],
)
def test_a_selector_is_split_into_parts_as_playwright_splits_it(
    selector: str, parts: list[tuple[str, str]], bare: str, says: list[str] | None
) -> None:
    # Codex R43: Playwright 1.61's parseSelectorString: a >> inside quotes
    # splits nothing, but a quote after a text= body has begun opens none;
    # only a visible=true part, its body exactly "true", is Playwright's
    # visible=true.
    from openadapt.demo_synthesis import _selector_parts, _visible_bare

    assert [p[:2] for p in _selector_parts(selector)] == parts
    assert _visible_bare(selector) == bare
    assert _selector_text(selector) == says


@pytest.mark.parametrize(
    ("selector", "parts", "says"),
    [
        ("*text=No rows", [("text", "No rows", True)], ["contains", "No rows", ""]),
        (
            "main >> *css=p >> text=No rows",
            [("css", "main", False), ("css", "p", True), ("text", "No rows", False)],
            ["contains", "No rows", ""],
        ),
        (
            "main >> text=No rows >> nth=0",
            [("css", "main", False), ("text", "No rows", False), ("nth", "0", False)],
            ["contains", "No rows", ""],
        ),
        (
            'role=main >> text="No rows" >> nth=-1 >> visible=true',
            [
                ("role", "main", False),
                ("text", '"No rows"', False),
                ("nth", "-1", False),
                ("visible", "true", False),
            ],
            ["runs", "No rows", ""],
        ),
    ],
    ids=["capture", "capture-mid", "nth", "nth-visible"],
)
def test_a_text_query_is_read_past_capture_and_trailing_filters(
    selector: str, parts: list[tuple[str, str, bool]], says: list[str]
) -> None:
    # Codex R44: Playwright strips a capture "*" off an engine's name, and
    # what a chain's matched element must say is its text query's, past
    # the nth= and visible=true filters after it.
    from openadapt.demo_synthesis import _selector_parts

    assert [(p[0], p[1], p[3]) for p in _selector_parts(selector)] == parts
    assert _selector_text(selector) == says


@pytest.mark.parametrize(
    ("selector", "says"),
    [
        ("*text=No rows >> i", ["contains", "No rows", ""]),
        ('*text="No rows" >> nth=0 >> i', ["runs", "No rows", ""]),
        ('main >> *css=p >> text="No rows"', ["contains", "No rows", ""]),
        ('main:has-text("No rows"):visible', ["contains", "No rows", ""]),
        ('p:text-is("No rows") >> visible=true', ["runs", "No rows", ""]),
        ('p:text-matches("^No", "i"):first-child', ["regex", "^No", "i"]),
        ('main:has-text("a)b"):visible', ["contains", "a)b", ""]),
        ('main:not(:has-text("Loading"))', None),
        ('main:has-text("No rows") p', None),
    ],
    ids=[
        "capture-child",
        "capture-filtered",
        "capture-ancestor",
        "has-text-then-visible",
        "text-is",
        "text-matches-mid",
        "paren-in-quotes",
        "inside-not",
        "ancestor-compound",
    ],
)
def test_a_captured_part_or_a_css_text_pseudo_class_is_what_is_asked(
    selector: str, says: list[str] | None
) -> None:
    # Codex R45: Playwright returns a capture's element ("*text=No rows >>
    # i" is the main holding "No rows"), and a CSS part's :has-text,
    # :text, :text-is or :text-matches asks its text wherever it stands in
    # the compound selector it returns, never inside another function or
    # of an ancestor compound.
    assert _selector_text(selector) == says


@pytest.mark.parametrize(
    ("selector", "says"),
    [
        (
            'main:has-text("Loading"):has-text("No rows")',
            [[None, [["contains", "Loading", ""], ["contains", "No rows", ""]]]],
        ),
        (
            'main:has-text("No rows"), .missing',
            [["main", [["contains", "No rows", ""]]], [".missing", []]],
        ),
        (
            'main:has-text("No rows") , p:text-is("Empty")',
            [
                ["main", [["contains", "No rows", ""]]],
                ["p", [["runs", "Empty", ""]]],
            ],
        ),
        ('main:text-is("No rows")', [[None, [["runs", "No rows", ""]]]]),
        ('main:has-text("a, b") p, .x', None),
    ],
    ids=["two-has-text", "comma-branch", "spaced-comma", "text-is-runs", "none"],
)
def test_every_text_pseudo_class_of_each_branch_is_asked(
    selector: str, says: list[list[object]] | None
) -> None:
    # Codex R46: the second :has-text of a compound was dropped, and a comma
    # cleared the first: each comma branch keeps every text pseudo-class of
    # its last compound, all asked, with the branch (text pseudo-classes
    # taken out) to tell which one an element matches. :text-is holds for a
    # run of text right in the element, as Playwright matches it.
    from openadapt.demo_synthesis import _selector_says

    assert _selector_says(selector) == says


@pytest.mark.parametrize(
    "selector",
    [
        'main:has(span:TEXT-IS("No rows"))',
        'main:HAS(span:Has-Text("No rows"))',
        'main:has(span:text\\-is("No rows"))',
        'main:has(span:t\\65xt-is("No rows"))',
        'css:light=main:has(span:text-is("No rows"))',
        'main >> css:light=div:has(p:TEXT-MATCHES("No rows"))',
    ],
    ids=["upper", "mixed", "escaped", "hex-escaped", "css-light", "chained-light"],
)
def test_a_nested_text_ask_in_any_case_or_engine_is_never_read(selector: str) -> None:
    # Codex R49: :TEXT-IS and css:light= slipped past the nested-text
    # refusal, which looked for lowercase names and the css engine alone.
    # Playwright reads pseudo-classes in any case, escaped or not, and
    # css:light as CSS: so is each read here, and none is held.
    from openadapt.demo_synthesis import _css_marker_branches, _text_steps

    assert _text_steps(selector) is None
    assert _css_marker_branches(selector) is None


@pytest.mark.parametrize(
    ("selector", "says"),
    [
        ('main:HAS-TEXT("No rows")', [[None, [["contains", "No rows", ""]]]]),
        ('main:Text-Is("No rows")', [[None, [["runs", "No rows", ""]]]]),
        ('css:light=main:text-is("No rows")', [[None, [["runs", "No rows", ""]]]]),
    ],
    ids=["upper-has-text", "mixed-text-is", "css-light"],
)
def test_a_text_pseudo_class_is_asked_in_any_case_or_light_engine(
    selector: str, says: list[list[object]]
) -> None:
    # Codex R49: the same ask in another case, or under css:light, is the
    # same ask: its paint is checked as the lowercase css one's is.
    from openadapt.demo_synthesis import _selector_says, _text_steps

    assert _selector_says(selector) == says
    steps = _text_steps(selector)
    assert steps is not None and [s for _p, s in steps] == [says]


def test_an_argument_named_after_a_record_id_is_no_anchor_parameter() -> None:
    # Codex R40: "R123_anchor" ends like an anchor parameter but is none of
    # the ops': its name is screen text, shifted with the record's ID, while
    # item_anchor, a real parameter, is kept.
    shifter = FormatPreservingPhiShifter(SECRET, today_ref=TODAY)
    trace = DemoTrace(
        {"row_id": "R123"},
        [
            {
                "op": "collect_paginated",
                "args": {"item_anchor": "go", "R123_anchor": "go"},
                "result": [],
            }
        ],
        {"status": "OK"},
    )
    out = shift_trace(
        trace,
        shifter,
        input_schema={"row_id": "identifier"},
        output_schema=OUT_SCHEMA,
        catalog=_catalog(),
    )
    args = out["events"][0]["args"]
    assert "item_anchor" in args
    assert "R123" not in canonical_json(out["events"])


def test_the_kernel_argument_names_are_the_collectors_parameters() -> None:
    # Codex R40: the names kept as parameters are exactly those the kernels'
    # collect_paginated and collect_list_and_detail take, so a new one is
    # never shifted as text, nor an unknown "*_anchor" kept.
    import inspect

    from openadapt.demo_synthesis import _KERNEL_ARG_NAMES, PlaywrightAnchorKernel
    from openadapt.demo_synthesis_pixel import PixelAnchorKernel

    taken = {
        name
        for kernel in (PlaywrightAnchorKernel, PixelAnchorKernel)
        for op in ("collect_paginated", "collect_list_and_detail")
        for name, p in inspect.signature(getattr(kernel, op)).parameters.items()
        if p.kind is inspect.Parameter.KEYWORD_ONLY
    }
    assert taken <= _KERNEL_ARG_NAMES
    assert {n for n in _KERNEL_ARG_NAMES if n.endswith("_anchor")} <= taken
