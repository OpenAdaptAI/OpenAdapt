"""EXTRACT: typed rows from a real browser page, and every reason it stops."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError

from openadapt_flow.compiler.codegen import render_workflow_py
from openadapt_flow.compiler.compile import compile_recording
from openadapt_flow.ir import ActionKind, Step, Workflow
from openadapt_flow.recorder import Recorder
from openadapt_flow.records.run import write_sealed_reads
from openadapt_flow.records.schema import (
    ExtractResult,
    ExtractStepSpec,
    FieldSpec,
    GradeGate,
    NextPageControl,
    PageCheck,
    PageFieldSource,
    PageTotal,
    ReadProof,
    RecordSchema,
)
from openadapt_flow.records.web import ExtractHalt, extract_page, extract_records
from openadapt_flow.runtime.replayer import Replayer
from tests.test_replayer import FakeBackend

pytest.importorskip("playwright.sync_api")

VISITS = RecordSchema(
    name="visit",
    fields=(
        FieldSpec(name="provider"),
        FieldSpec(name="day", kind="date"),
        FieldSpec(name="patient"),
        FieldSpec(name="encounter", kind="code"),
    ),
    identity_fields=("encounter",),
)
SCHEDULE = ExtractStepSpec(
    record_schema=VISITS,
    rows="table",
    sources={
        "provider": PageFieldSource(column="Provider", fill_down=True),
        "day": PageFieldSource(column="Date"),
        "patient": PageFieldSource(column="Patient"),
        "encounter": PageFieldSource(
            detail_row=True, pattern=r"Comments: Encounter (\d+)"
        ),
    },
    total=PageTotal(pattern=r"Total number of appointments: (\d+)"),
    empty_text="No appointments",
)


def _visit(provider: str, day: str, patient: str, encounter: str) -> str:
    return (
        f"<tr><td>{provider}</td><td>{day}</td><td>{patient}</td><td></td></tr>"
        f"<tr><td></td><td colspan=3>Comments: Encounter {encounter}</td></tr>"
    )


def _schedule(rows: str, total: str = "2") -> str:
    # The list sits in a layout table, beside a calendar, as on a real EHR page.
    return f"""<body><table><tr><td>Provider</td><td>
      <table><thead><tr><th>Provider</th><th>Date</th><th> Patient
      </th><th>Home</th></tr></thead><tbody>{rows}</tbody></table>
      </td></tr></table>
      <table><tr><th>Sun</th><th>Date</th></tr><tr><td>1</td><td>2</td></tr></table>
      <p>Total number of appointments: {total}</p></body>"""


TWO = _visit("Vale, Morgan", "2026-12-26", "Ann Example", "2000") + _visit(
    "", "2026-12-26", "Bo Example", "2001"
)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        chromium = pw.chromium.launch(
            **(
                {"executable_path": os.environ["OA_CHROMIUM"]}
                if os.getenv("OA_CHROMIUM")
                else {}
            )
        )
        yield chromium
        chromium.close()


@pytest.fixture
def web(browser: Any) -> Iterator[Any]:
    from openadapt_flow.backends.playwright_backend import PlaywrightBackend

    context = browser.new_context(viewport={"width": 900, "height": 700})
    yield PlaywrightBackend(context.new_page())
    context.close()


# The limit covers the whole read, and CI runs four browsers at once. A read
# that works returns early, so READ_S costs nothing; one that must halt waits
# for HALT_S.
READ_S = 15
HALT_S = 2


def _read(web: Any, spec: ExtractStepSpec, html: str, **kwargs: Any) -> ExtractResult:
    web.page.set_content(html)
    return extract_records(web, spec, **{"timeout_s": READ_S, **kwargs})


def _halts(web: Any, spec: ExtractStepSpec, html: str, **kwargs: Any) -> str:
    with pytest.raises(ExtractHalt) as caught:
        _read(web, spec, html, **{"timeout_s": HALT_S, **kwargs})
    return caught.value.reason


def _table(rows: str, **changes: Any) -> tuple[ExtractStepSpec, str]:
    spec = ExtractStepSpec(
        **{
            "record_schema": RecordSchema(
                name="item",
                fields=(FieldSpec(name="code", kind="code"), FieldSpec(name="label")),
                identity_fields=("code",),
            ),
            "rows": "table",
            "sources": {
                "code": PageFieldSource(column="Code"),
                "label": PageFieldSource(column="Label"),
            },
            **changes,
        }
    )
    head = "<tr><th>Code</th><th>Label</th></tr>"
    return spec, f"<table>{head}{rows}</table>"


# -- what it reads -----------------------------------------------------------


def test_a_schedule_becomes_typed_rows(web: Any) -> None:
    got = _read(web, SCHEDULE, _schedule(TWO))
    assert got.values() == [
        {
            "provider": "Vale, Morgan",
            "day": "2026-12-26",
            "patient": "Ann Example",
            "encounter": "2000",
        },
        {
            "provider": "Vale, Morgan",
            "day": "2026-12-26",
            "patient": "Bo Example",
            "encounter": "2001",
        },
    ]
    assert (got.completeness, got.page_total, got.pages) == ("counted", 2, 1)
    read = got.rows[0].fields[0]
    assert read.reads[0].channel == "structure"
    assert read.grade == "unchecked"  # one channel proves nothing more


def test_a_total_printed_as_a_table_row_is_not_a_record(web: Any) -> None:
    # OpenEMR's appointment report ends its table with the total.
    line = "<tr><td colspan=2>Total number of appointments: 2</td><td>x</td></tr>"
    page = _schedule(TWO + line).replace("<p>Total number of appointments: 2</p>", "")
    assert len(_read(web, SCHEDULE, page).rows) == 2
    other = page.replace("Total number of appointments: 2", "See also page 2")
    assert _halts(web, SCHEDULE, other) == "unexpected_row"


def test_a_list_inside_nested_frames(web: Any) -> None:
    web.page.set_content(
        "<iframe name=outer></iframe><script>"
        "const o = document.querySelector('iframe').contentDocument;"
        "o.body.innerHTML = '<iframe name=inner></iframe>';"
        "o.querySelector('iframe').contentDocument.body.innerHTML = "
        + json.dumps(_schedule(TWO)).replace("</", "<\\/")
        + "</script>"
    )
    path = ('iframe[name="outer"]', 'iframe[name="inner"]')
    spec = SCHEDULE.model_copy(update={"frame_path": path})
    assert len(extract_records(web, spec, timeout_s=READ_S).rows) == 2


def test_blocks_labels_attributes_and_controls(web: Any) -> None:
    schema = RecordSchema(
        name="note",
        fields=(
            FieldSpec(name="ref", kind="code"),
            FieldSpec(name="text"),
            FieldSpec(name="units", kind="integer"),
            FieldSpec(name="status", kind="enum", choices=("Open", "Signed")),
            FieldSpec(name="link", required=False),
        ),
        identity_fields=("ref",),
    )
    spec = ExtractStepSpec(
        record_schema=schema,
        rows="blocks",
        row_selector=".note",
        sources={
            "ref": PageFieldSource(
                selector=":scope", attribute="id", pattern=r"note~(\d+)"
            ),
            "text": PageFieldSource(label="Subjective"),
            "units": PageFieldSource(label="Units"),
            "status": PageFieldSource(selector="select"),
            "link": PageFieldSource(selector="a", attribute="href"),
        },
    )
    note = (
        "<div class=note id=note~{0}><div><span>Subjective: </span>"
        "<span>{1}</span></div><label for=u{0}>Units</label><input id=u{0} value={2}>"
        "<select><option>Open<option selected>Signed</select></div>"
    )
    got = _read(web, spec, note.format(7, "Stable.", 2) + note.format(8, "Well.", 1))
    assert got.values()[0] == {
        "ref": "7",
        "text": "Stable.",
        "units": "2",
        "status": "Signed",
        "link": None,
    }
    assert got.completeness == "visible_page"


def test_an_empty_list_must_say_so(web: Any) -> None:
    empty = _schedule("<tr><td colspan=4>No appointments</td></tr>", "0")
    got = _read(web, SCHEDULE, empty)
    assert (got.rows, got.completeness) == ((), "counted")
    # A printed total of 0 says so too, with or without the table.
    assert _read(web, SCHEDULE, _schedule("", "0")).rows == ()
    gone = "<p>Total number of appointments: 0</p>"
    assert _read(web, SCHEDULE, gone).rows == ()
    spec, html = _table("")
    assert _halts(web, spec, html) == "empty_not_stated"
    assert _halts(web, SCHEDULE, _schedule("", "2")) == "empty_not_stated"


def test_the_original_text_is_kept_exactly(web: Any) -> None:
    spec, html = _table("<tr><td>A</td><td>One<br>two  <br><br> three</td></tr>")
    read = _read(web, spec, html).rows[0].fields[1]
    assert read.reads[0].raw == "One\ntwo\n\nthree"
    assert read.value == "One two three"


def test_the_id_of_a_detail_row_can_be_read(web: Any) -> None:
    rows = "<tr><td>A</td><td>x</td></tr><tr id=d7><td colspan=2>Comment</td></tr>"
    spec, html = _table(rows)
    sources = {
        **spec.sources,
        "label": PageFieldSource(detail_row=True, attribute="id"),
    }
    spec = spec.model_copy(update={"sources": sources})
    assert _read(web, spec, html).values() == [{"code": "A", "label": "d7"}]


def test_it_waits_for_rows_that_load_late(web: Any) -> None:
    web.page.set_content(_schedule("", "2"))
    web.page.evaluate(
        "html => setTimeout(() => "
        "document.querySelectorAll('tbody')[1].innerHTML = html, 400)",
        TWO,
    )
    assert len(extract_records(web, SCHEDULE, timeout_s=READ_S).rows) == 2


# -- why it stops ------------------------------------------------------------


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (_schedule(TWO, "3"), "total_mismatch"),
        (_schedule(TWO).replace("Total number", "Count"), "total_not_found"),
        (_schedule(TWO).replace(">Date<", ">Day<"), "table_not_found"),
        (_schedule(TWO) + _schedule(TWO), "table_ambiguous"),
        (_schedule(TWO).replace(">Home<", ">Date<"), "heading_repeated"),
        (_schedule(TWO.replace("<td>Ann", "<td rowspan=2>Ann")), "merged_cells"),
        (_schedule(TWO.replace("2026-12-26", "soon")), "value_needs_review"),
        (_schedule(TWO.replace("Encounter 2001", "none")), "value_needs_review"),
        (_schedule(TWO.replace("2001", "2000")), "duplicate_identity_conflict"),
        ("<p aria-busy=true>Loading</p>" + _schedule(TWO), "page_busy"),
        (
            _schedule(TWO.replace("Bo Example", "<s>Bo Example</s>")),
            "value_needs_review",
        ),
        (
            _schedule("<tr><td colspan=4>Clinic closed</td></tr>" + TWO),
            "unexpected_row",
        ),
    ],
)
def test_it_stops_when_the_rows_are_in_doubt(web: Any, html: str, reason: str) -> None:
    assert _halts(web, SCHEDULE, html) == reason


def test_values_it_will_not_guess(web: Any) -> None:
    two = "<tr><td>A</td><td><input value=1><input value=2></td></tr>"
    spec, html = _table(two)
    assert _halts(web, spec, html) == "several_controls"
    spec, html = _table("<tr><td>A</td><td><input type=password value=x></td></tr>")
    assert _halts(web, spec, html) == "password_field"
    spec, html = _table("<tr><td>A</td><td>x</td></tr>" * 2)
    assert _halts(web, spec, html) == "identity_not_unique"


def test_hidden_rows_are_counted_and_not_returned(web: Any) -> None:
    spec, html = _table(
        "<tr><td>A</td><td>x</td></tr>"
        "<tr style='display:none'><td>B</td><td>y</td></tr>"
    )
    got = _read(web, spec, html)
    assert [row["code"] for row in got.values()] == ["A"]
    assert got.hidden_rows == 1


def test_a_column_nobody_can_see_is_not_read(web: Any) -> None:
    # OpenEMR's fee sheet hides its provider column on some visits. The text
    # of a hidden cell is still in the page, options and all.
    spec, html = _table(
        "<tr><td>A</td><td style='display:none'><select><option>One"
        "<option selected>Two</select></td></tr>"
    )
    assert _halts(web, spec, html) == "not_displayed"
    hidden = html.replace("<th>Label", "<th style='display:none'>Label")
    assert _halts(web, spec, hidden) == "table_not_found"


def test_a_hidden_record_id_is_read_only_as_an_attribute(web: Any) -> None:
    row = "<tr><td>A<input type=hidden name=id value=41></td><td>x</td></tr>"
    spec, html = _table(row)
    sources = {
        "code": PageFieldSource(selector="input[name=id]", attribute="value"),
        "label": PageFieldSource(column="Label"),
    }
    spec = spec.model_copy(update={"sources": sources})
    assert _read(web, spec, html).values() == [{"code": "41", "label": "x"}]
    sources["code"] = PageFieldSource(selector="input[name=id]")
    assert _halts(web, spec, html) == "value_needs_review"


def test_on_review_continue_keeps_the_row_for_review(web: Any) -> None:
    spec, html = _table("<tr><td>A</td><td></td></tr>", on_review="continue")
    got = _read(web, spec, html)
    assert got.needs_review and got.rows[0].fields[1].value is None


def test_the_page_must_show_the_right_record(web: Any) -> None:
    rows = "<tr><td>A</td><td>x</td></tr>"
    check = PageCheck(selector="header", text="Chart of {patient}", match="line")
    spec, html = _table(rows, checks=(check,))
    head = "<header><p>{}</p><p>41 years</p></header>"
    who = {"patient": "Ann Lee"}
    assert _read(web, spec, head.format("Chart of Ann Lee") + html, params=who).rows
    for shown in ("Bo Lee", "Ann Leeds", "Ann Lee Smith", "Ann"):
        page = head.format(f"Chart of {shown}") + html
        assert _halts(web, spec, page, params=who) == "page_check_failed"
    two = head.format("Chart of Ann Lee") * 2 + html
    assert _halts(web, spec, two, params=who) == "page_check_failed"
    assert _halts(web, spec, html, params={}) == "check_parameter_missing"


def test_a_filter_field_can_be_checked(web: Any) -> None:
    check = PageCheck(selector="#from", text="{day}")
    spec, html = _table("<tr><td>A</td><td>x</td></tr>", checks=(check,))
    page = "<input id=from value=2026-12-26>" + html
    assert _read(web, spec, page, params={"day": "2026-12-26"}).rows
    assert _halts(web, spec, page, params={"day": "2026-12-27"}) == "page_check_failed"


def test_halt_messages_carry_no_values(web: Any) -> None:
    for html in (
        _schedule(TWO.replace("2001", "2000")),
        _schedule(TWO.replace("2026-12-26", "Zebra")),
        _schedule(TWO, "3"),
    ):
        with pytest.raises(ExtractHalt) as caught:
            _read(web, SCHEDULE, html)
        for value in ("Example", "2000", "Zebra", "Vale"):
            assert value not in str(caught.value)
        assert caught.value.__cause__ is None


def test_a_surface_with_no_page_structure_halts() -> None:
    with pytest.raises(ExtractHalt, match="no_page_structure"):
        extract_records(FakeBackend(), SCHEDULE)


# -- pages -------------------------------------------------------------------

PAGED = """<table><thead><tr><th>Code</th><th>Label</th></tr></thead><tbody></tbody></table>
<p id=n></p><button id=next>Next</button><script>
let at = 0; const pages = %s
const show = () => {
  document.querySelector('tbody').innerHTML =
    pages[at].map(c => `<tr><td>${c}</td><td>row ${c}</td></tr>`).join('')
  document.querySelector('#n').innerText = 'Total: %d'
  %s
}
document.querySelector('#next').onclick = () => setTimeout(() => {%s at++; show()}, 60)
show()</script>"""
DISABLE = "document.querySelector('#next').disabled = at === pages.length - 1"
REMOVE = "if (at === pages.length - 1) document.querySelector('#next').remove()"
PAGES = [["A", "B"], ["C", "D"], ["E"]]


def _paged(
    last: str = DISABLE, before: str = "", **changes: Any
) -> tuple[ExtractStepSpec, str]:
    spec, _ = _table("", next_page=NextPageControl(name="Next"), **changes)
    return spec, PAGED % (json.dumps(PAGES), 5, last, before)


def _open(web: Any, html: str) -> list[str]:
    """Load ``html`` from a local address; returns the POSTs that got out.

    A next-page click is held from writing, and that hold only trusts a page
    that was opened after the backend was built.
    """

    posts: list[str] = []

    def serve(route: Any) -> None:
        if route.request.method == "POST":
            posts.append(route.request.url)
        route.fulfill(body=html, content_type="text/html")

    web.page.context.unroute_all()
    web.page.context.route("http://127.0.0.1:9/**", serve)
    web.page.goto("http://127.0.0.1:9/list")
    return posts


def _read_paged(
    web: Any, spec: ExtractStepSpec, html: str, **kwargs: Any
) -> ExtractResult:
    _open(web, html)
    return extract_records(web, spec, **{"timeout_s": READ_S, **kwargs})


def test_it_follows_pages_to_the_end(web: Any) -> None:
    spec, html = _paged()
    got = _read_paged(web, spec, html)
    assert [row["code"] for row in got.values()] == list("ABCDE")
    assert (got.pages, got.completeness) == (3, "paged_to_end")
    spec, html = _paged(total=PageTotal(pattern=r"Total: (\d+)"))
    assert _read_paged(web, spec, html).completeness == "counted"


def test_a_next_control_that_disappears_needs_proof(web: Any) -> None:
    spec, html = _paged(last=REMOVE)
    with pytest.raises(ExtractHalt, match="pager_missing"):
        _read_paged(web, spec, html)
    gone = NextPageControl(name="Next", absent_on_last_page=True)
    spec = spec.model_copy(update={"next_page": gone})
    assert _read_paged(web, spec, html).completeness == "paged_to_end"


def test_paging_that_cannot_be_relied_on_halts(web: Any) -> None:
    stuck, stuck_html = _paged(before="return;")
    capped, html = _paged(max_pages=2)
    plain, _ = _paged()
    twice = html + "<button>Next</button>"
    for spec, page, options, reason in (
        (stuck, stuck_html, {"timeout_s": 5}, "pager_stalled"),
        (capped, html, {}, "page_cap_reached"),
        (plain, twice, {}, "pager_ambiguous"),
        (plain, html, {"authorize": lambda: "no"}, "not_authorized"),
    ):
        with pytest.raises(ExtractHalt) as caught:
            _read_paged(web, spec, page, **options)
        assert caught.value.reason == reason


def test_a_next_control_that_posts_is_held_and_halts(web: Any) -> None:
    spec, html = _paged()
    posts = _open(
        web,
        html.replace(
            "setTimeout(() =>", "fetch('/save', {method: 'POST'}); setTimeout(() =>"
        ),
    )
    with pytest.raises(ExtractHalt, match="pager_writes"):
        extract_records(web, spec, timeout_s=READ_S)
    assert posts == []


# -- as a workflow step ------------------------------------------------------


def _step(spec: ExtractStepSpec = SCHEDULE, **changes: Any) -> Step:
    return Step(
        id="s0",
        intent="read visits",
        action=ActionKind.EXTRACT,
        extract=spec,
        timeout_s=5,
        **changes,
    )


def _run(web: Any, tmp_path: Any, *steps: Step, params: Any = None) -> Any:
    (tmp_path / "bundle/templates").mkdir(parents=True, exist_ok=True)
    return Replayer(web).run(
        Workflow(name="visits", steps=list(steps)),
        params=params or {},
        bundle_dir=tmp_path / "bundle",
        run_dir=tmp_path / "run",
    )


def test_a_run_returns_the_rows_with_no_model_calls(web: Any, tmp_path: Any) -> None:
    web.page.set_content(_schedule(TWO))
    report = _run(web, tmp_path, _step())
    assert report.success, [r.error for r in report.results]
    assert report.model_calls == 0
    (result,) = report.results
    assert [v["encounter"] for v in result.extraction.values()] == ["2000", "2001"]
    assert result.delivery_attempted is False
    again = type(report).model_validate_json(report.model_dump_json())
    assert again.results[0].extraction == result.extraction


def test_a_run_halts_for_a_person(web: Any, tmp_path: Any) -> None:
    web.page.set_content(_schedule(TWO, "9"))
    report = _run(web, tmp_path, _step())
    assert not report.success
    (result,) = report.results
    assert result.safety_halt and "total_mismatch" in result.error
    assert result.extraction is None


def test_a_write_gate_does_not_accept_one_row_of_a_list(
    web: Any, tmp_path: Any
) -> None:
    web.page.set_content(_schedule(TWO))
    gate = GradeGate(min_grade="unchecked", fields=("patient",))
    write = Step(id="s1", intent="k", action=ActionKind.KEY, key="a", read_gate=gate)
    report = _run(web, tmp_path, _step(), write)
    assert not report.success and "patient" in report.results[-1].error


def test_rows_are_written_beside_the_receipt(web: Any, tmp_path: Any) -> None:
    schema = VISITS.model_copy(update={"proof": ReadProof(seal=True)})
    web.page.set_content(_schedule(TWO))
    report = _run(
        web, tmp_path, _step(SCHEDULE.model_copy(update={"record_schema": schema}))
    )
    receipt = tmp_path / "out" / "receipt.json"
    receipt.parent.mkdir()
    receipt.write_text("{}")
    path = write_sealed_reads(report, receipt)
    assert path is not None and path.name == "rows.json"
    rows = json.loads(path.read_text())
    assert len(rows) == 2 and rows[0]["fields"][0]["seal"]["receipt_sha256"]


def test_a_recorded_extract_compiles_and_replays(web: Any, tmp_path: Any) -> None:
    web.page.set_content(_schedule(TWO))
    recorder = Recorder(web, tmp_path / "rec", settle_timeout_s=0.5)
    shown = recorder.mark_extract(SCHEDULE)
    assert len(shown.rows) == 2
    with pytest.raises(ExtractHalt):
        recorder.mark_extract(_table("")[0].model_copy(update={"empty_text": "x"}))
    recorder.finish()
    workflow = compile_recording(tmp_path / "rec", tmp_path / "wf", name="visits")
    (step,) = workflow.steps
    assert step.action is ActionKind.EXTRACT and step.extract == SCHEDULE
    assert "flow.extract(" in render_workflow_py(workflow)
    # The spec is kept; the rows that were on the screen are not.
    assert "Ann Example" not in workflow.model_dump_json()
    report = Replayer(web).run(
        workflow, params={}, bundle_dir=tmp_path / "wf", run_dir=tmp_path / "run"
    )
    assert report.success, [r.error for r in report.results]


def test_extract_page_reads_one_page_only(web: Any) -> None:
    spec, html = _paged(total=PageTotal(pattern=r"Total: (\d+)"))
    web.page.set_content(html)
    got = extract_page(web, spec)
    assert (len(got.rows), got.completeness) == (2, "visible_page")


def test_old_bundles_and_steps_with_no_spec(web: Any, tmp_path: Any) -> None:
    bare = Step(id="s0", intent="read", action=ActionKind.EXTRACT)
    raw = json.loads(Workflow(name="old", steps=[bare]).model_dump_json())
    # Saved as before the field existed, so older bundles keep their seals.
    assert "extract" not in raw["steps"][0]
    assert Workflow.model_validate(raw).steps[0].extract is None
    web.page.set_content(_schedule(TWO))
    report = _run(web, tmp_path, bare)
    assert not report.success and "does not say what" in report.results[0].error


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"sources": {}}, "every field"),
        ({"row_selector": ".x"}, "column headings"),
        ({"rows": "blocks"}, "need a table read"),
        (
            {
                "record_schema": VISITS.model_copy(
                    update={"proof": ReadProof(double_read=True)}
                )
            },
            "one channel",
        ),
    ],
)
def test_specs_that_make_no_sense(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        ExtractStepSpec(**{**dict(SCHEDULE), **changes})


def test_sources_and_steps_that_make_no_sense() -> None:
    for bad in (
        {},
        {"column": "A", "label": "B"},
        {"column": "A", "attribute": "id"},
        {"selector": "a", "attribute": "onclick"},
        {"column": "A", "pattern": "no group"},
        {"label": "A", "fill_down": True},
    ):
        with pytest.raises(ValidationError):
            PageFieldSource(**bad)
    with pytest.raises(ValidationError, match="only EXTRACT"):
        Step(id="s", intent="k", action=ActionKind.KEY, key="a", extract=SCHEDULE)
    with pytest.raises(ValidationError, match="reversible"):
        _step(risk="irreversible")


def test_native_identity_and_conflicting_content_are_case_sensitive(web: Any) -> None:
    spec, html = _table(
        "<tr><td>A</td><td>Signed</td></tr><tr><td>a</td><td>signed</td></tr>"
    )
    result = _read(web, spec, html)
    assert [row.record_key for row in result.rows] == ["A", "a"]
    spec, html = _table(
        "<tr><td>A</td><td>Signed</td></tr><tr><td>A</td><td>signed</td></tr>"
    )
    assert _halts(web, spec, html) == "duplicate_identity_conflict"


def test_repeated_identical_totals_are_ambiguous(web: Any) -> None:
    assert (
        _halts(web, SCHEDULE, _schedule(TWO) + "<p>Total number of appointments: 2</p>")
        == "total_not_found"
    )
    assert (
        _halts(
            web, SCHEDULE, _schedule("", "0") + "<p>Total number of appointments: 0</p>"
        )
        == "empty_not_stated"
    )


def test_frame_replacement_and_cross_origin_refuse_without_rows(web: Any) -> None:
    web.page.set_content("<iframe name=child></iframe>")
    child = web.page.frames[-1]
    child.set_content(_schedule(TWO))
    spec = SCHEDULE.model_copy(update={"frame_path": ('iframe[name="child"]',)})

    def replace_frame(_seconds: float) -> None:
        web.page.evaluate(
            "document.querySelector('iframe').outerHTML = '<iframe name=child></iframe>'"
        )
        web.page.frames[-1].set_content(_schedule(TWO))

    with pytest.raises(ExtractHalt, match="page_unreadable"):
        extract_records(web, spec, timeout_s=READ_S, sleep=replace_frame)

    web.page.context.route(
        "http://127.0.0.1:9/**",
        lambda route: route.fulfill(
            body='<iframe name=child src="http://localhost:9/other"></iframe>'
        ),
    )
    web.page.context.route(
        "http://localhost:9/**",
        lambda route: route.fulfill(body=_schedule(TWO)),
    )
    web.page.goto("http://127.0.0.1:9/list")
    with pytest.raises(ExtractHalt, match="page_unreadable"):
        extract_records(web, spec, timeout_s=READ_S)


def test_same_frame_navigation_during_settle_is_refused(web: Any) -> None:
    web.page.context.route(
        "http://127.0.0.1:9/**",
        lambda route: route.fulfill(body=_schedule(TWO)),
    )
    web.page.goto("http://127.0.0.1:9/list")

    def navigate(_seconds: float) -> None:
        web.page.goto("http://127.0.0.1:9/another-chart")

    with pytest.raises(ExtractHalt, match="page_unreadable"):
        extract_records(web, SCHEDULE, timeout_s=READ_S, sleep=navigate)


def test_no_fence_refuses_before_click(web: Any, monkeypatch: Any) -> None:
    spec, html = _paged()
    _open(web, html)
    monkeypatch.setattr(web, "write_fence", None)
    with pytest.raises(ExtractHalt, match="pager_unusable"):
        extract_records(web, spec, timeout_s=READ_S)
    assert web.page.locator("td").all_text_contents() == [
        "A",
        "row A",
        "B",
        "row B",
    ]


def test_control_swapped_during_authorization_never_clicks(web: Any) -> None:
    spec, html = _paged()
    _open(web, html)

    def swap() -> None:
        web.page.evaluate("""
          const next = document.querySelector('#next');
          const replacement = next.cloneNode(true);
          replacement.onclick = () => window.clicked = true;
          next.replaceWith(replacement);
        """)

    with pytest.raises(ExtractHalt, match="pager_unusable"):
        extract_records(web, spec, timeout_s=READ_S, authorize=swap)
    assert web.page.evaluate("Boolean(window.clicked)") is False


def test_stop_during_capture_refuses_before_publication(web: Any) -> None:
    web.page.set_content(_schedule(TWO))
    stopped = False

    def sleep_then_stop(_seconds: float) -> None:
        nonlocal stopped
        stopped = True

    with pytest.raises(ExtractHalt, match="not_authorized"):
        extract_records(
            web,
            SCHEDULE,
            timeout_s=READ_S,
            sleep=sleep_then_stop,
            check_active=lambda: "stopped" if stopped else None,
        )


def test_deadline_is_not_reset_between_pages(web: Any) -> None:
    spec, html = _paged()
    _open(web, html)
    with pytest.raises(ExtractHalt):
        extract_records(web, spec, timeout_s=0.7)
    # Three pages take at least two fence tails and two settle intervals.
    assert web.page.locator("td").first.inner_text() != "E"


def test_struck_attribute_and_check_are_refused(web: Any) -> None:
    spec, html = _table('<tr><td><s><span id="A">X</span></s></td><td>x</td></tr>')
    spec = spec.model_copy(
        update={
            "sources": {
                **spec.sources,
                "code": PageFieldSource(selector="span", attribute="id"),
            }
        }
    )
    assert _halts(web, spec, html) == "value_needs_review"
    checked = SCHEDULE.model_copy(
        update={"checks": (PageCheck(selector="#patient", text="ID-1"),)}
    )
    assert (
        _halts(web, checked, "<div id=patient><s>ID-1</s></div>" + _schedule(TWO))
        == "page_check_failed"
    )


def test_opaque_sandboxed_frame_is_not_trusted_by_url(web: Any) -> None:
    web.page.context.route(
        "http://127.0.0.1:9/**",
        lambda route: route.fulfill(
            body=(
                '<iframe name=child sandbox src="/child"></iframe>'
                if route.request.url.endswith("/outer")
                else _schedule(TWO)
            )
        ),
    )
    web.page.goto("http://127.0.0.1:9/outer")
    spec = SCHEDULE.model_copy(update={"frame_path": ('iframe[name="child"]',)})
    with pytest.raises(ExtractHalt, match="page_unreadable"):
        extract_records(web, spec, timeout_s=READ_S)


def test_same_url_document_reload_does_not_reuse_capture(web: Any) -> None:
    web.page.context.route(
        "http://127.0.0.1:9/**", lambda route: route.fulfill(body=_schedule(TWO))
    )
    web.page.goto("http://127.0.0.1:9/list")
    with pytest.raises(ExtractHalt, match="page_unreadable"):
        extract_records(
            web, SCHEDULE, timeout_s=READ_S, sleep=lambda _: web.page.reload()
        )


def test_duplicate_review_evidence_is_not_silently_dropped(web: Any) -> None:
    spec, html = _table(
        "<tr><td>A</td><td>old value</td></tr>"
        "<tr><td>A</td><td><s>old value</s></td></tr>",
        on_review="continue",
    )
    assert _halts(web, spec, html) == "duplicate_identity_conflict"


def test_hidden_row_cannot_donate_its_adjacent_detail(web: Any) -> None:
    rows = (
        "<tr><td>Visible A</td><td>2026-12-26</td><td>A</td><td></td></tr>"
        "<tr hidden><td>Hidden B</td><td>2026-12-26</td><td>B</td><td></td></tr>"
        "<tr><td colspan=4>Comments: Encounter 9999</td></tr>"
    )
    with pytest.raises(ExtractHalt) as caught:
        _read(web, SCHEDULE, _schedule(rows, "1"), timeout_s=2)
    assert caught.value.reason == "unexpected_row"
    assert "9999" not in str(caught.value)


def test_missing_table_cannot_use_unscoped_empty_message(web: Any) -> None:
    spec, _ = _table("", empty_text="No records")
    html = "<aside>No records</aside><p id='results'>No records</p>"
    assert _halts(web, spec, html) == "table_not_found"
    assert (
        _halts(web, spec.model_copy(update={"empty_selector": "body"}), html)
        == "bad_selector"
    )
    scoped = spec.model_copy(update={"empty_selector": "#results"})
    assert _read(web, scoped, html).rows == ()
    assert (
        _halts(web, scoped, "<aside>No records</aside><p id='results'>Loading</p>")
        == "table_not_found"
    )


def test_next_enabled_after_rows_render_is_not_a_terminal_page(web: Any) -> None:
    spec, html = _paged(
        last="""
       document.querySelector('#next').disabled = true;
       if (at < pages.length - 1) setTimeout(() => {document.querySelector('#next').disabled = false}, 350);
    """
    )
    got = _read_paged(web, spec, html)
    assert got.pages == 3 and got.completeness == "paged_to_end"
    assert [r["code"] for r in got.values()] == list("ABCDE")


def test_page_cap_never_clicks_an_extra_page(web: Any) -> None:
    spec, html = _paged(max_pages=1)
    _open(web, html)
    with pytest.raises(ExtractHalt, match="page_cap_reached"):
        extract_records(web, spec, timeout_s=READ_S)
    assert web.page.locator("td").all_text_contents() == ["A", "row A", "B", "row B"]
    terminal, one = _table(
        "<tr><td>A</td><td>one</td></tr>",
        next_page=NextPageControl(name="Next"),
        max_pages=1,
    )
    assert (
        _read_paged(web, terminal, one + "<button disabled>Next</button>").completeness
        == "paged_to_end"
    )


def test_delayed_document_navigation_pins_record_query_and_uses_fence(web: Any) -> None:
    import time
    from urllib.parse import parse_qs, urlsplit

    check = PageCheck(selector="#record", text="Record 1")
    pager = NextPageControl(
        name="Next", role="link", absent_on_last_page=True, query_parameters=("page",)
    )
    spec, _ = _table("", checks=(check,), next_page=pager)
    requests = []

    def serve(route: Any) -> None:
        url = route.request.url
        requests.append(url)
        args = parse_qs(urlsplit(url).query)
        second = args.get("page") == ["2"]
        if second:
            time.sleep(0.8)  # longer than the old fence tail
        _, html = _table(
            "<tr><td>B</td><td>two</td></tr>"
            if second
            else "<tr><td>A</td><td>one</td></tr>"
        )
        link = "" if second else "<a href='/list?pid=1&page=2'>Next</a>"
        route.fulfill(
            body="<h1 id=record>Record 1</h1>" + html + link, content_type="text/html"
        )

    web.page.context.route("http://127.0.0.1:9/**", serve)
    web.page.goto("http://127.0.0.1:9/list?pid=1&page=1")
    got = extract_records(web, spec, timeout_s=READ_S)
    assert got.values() == [
        {"code": "A", "label": "one"},
        {"code": "B", "label": "two"},
    ]
    assert got.pages == 2 and got.completeness == "paged_to_end"
    assert sum("page=2" in url for url in requests) == 1


def test_pager_cannot_navigate_to_another_record_query(web: Any) -> None:
    requests = []
    _, table = _table("<tr><td>A</td><td>one</td></tr>")
    html = table + "<a href='/list?pid=2&page=2'>Next</a>"

    def serve(route: Any) -> None:
        requests.append(route.request.url)
        route.fulfill(body=html, content_type="text/html")

    web.page.context.route("http://127.0.0.1:9/**", serve)
    web.page.goto("http://127.0.0.1:9/list?pid=1&page=1")
    spec, _ = _table("", next_page=NextPageControl(role="link", name="Next"))
    with pytest.raises(ExtractHalt, match="pager_unusable"):
        extract_records(web, spec, timeout_s=READ_S)
    assert not any("pid=2" in url for url in requests)


def test_js_pager_outside_admitted_get_navigation_is_blocked(web: Any) -> None:
    spec, html = _table(
        "<tr><td>A</td><td>one</td></tr>", next_page=NextPageControl(name="Next")
    )
    html += "<button onclick=\"location.href='/another-record?pid=2'\">Next</button>"
    requests = []

    def serve(route: Any) -> None:
        requests.append(route.request.url)
        route.fulfill(body=html, content_type="text/html")

    web.page.context.route("http://127.0.0.1:9/**", serve)
    web.page.goto("http://127.0.0.1:9/list?pid=1")
    with pytest.raises(ExtractHalt, match="pager_writes"):
        extract_records(web, spec, timeout_s=READ_S)
    assert not any("/another-record" in url for url in requests)


def test_extract_page_keeps_printed_total_rows_for_parsing(web: Any) -> None:
    spec, html = _table(
        "<tr><td>A</td><td>one</td></tr><tr><td colspan=2>Total: 3</td></tr>",
        total=PageTotal(pattern=r"Total: (\d+)"),
    )
    web.page.set_content(html)
    got = extract_page(web, spec)
    assert got.completeness == "visible_page" and got.page_total == 3
    assert got.values() == [{"code": "A", "label": "one"}]


def test_single_record_list_halt_is_a_safe_extract_halt(
    web: Any, monkeypatch: Any
) -> None:
    from openadapt_flow.records.web import WebPageReader
    from openadapt_flow.runtime.list_source import ListHalt

    schema = RecordSchema(
        name="single", identity_fields=("id",), fields=(FieldSpec(name="id"),)
    )
    spec = ExtractStepSpec(
        record_schema=schema,
        rows="single",
        sources={"id": PageFieldSource(selector="#record")},
    )
    web.page.set_content("<span id=record>fiction</span>")

    def missing(_self: Any) -> list[dict[str, str]]:
        raise ListHalt("row_identity_missing", "sensitive value must not escape")

    monkeypatch.setattr(WebPageReader, "read_page", missing)
    with pytest.raises(ExtractHalt) as caught:
        extract_records(web, spec, timeout_s=READ_S)
    assert caught.value.reason == "row_identity_missing"
    assert "sensitive" not in str(caught.value)
