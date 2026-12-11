"""Tests for ``collect_list_and_detail``: open each list item, read it, go back.

The first group drives the combinator with a scripted pager to check every
stop condition. The last test runs it through the Playwright kernel against a
small server-rendered list with detail pages, Next links, and a dialog whose
two buttons are 10 px apart.
"""

from __future__ import annotations

import hashlib
import html
import threading
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from openadapt.demo_synthesis import (
    AnchorCatalog,
    AnchorSpec,
    DemoTrace,
    Escalation,
    collect_list_and_detail,
    verify_record_program_ast,
)

IDENTITY = {"owner": "acme", "repo": "widgets"}
HEADER = "acme / widgets"


class ScriptedPager:
    """A list of pages of items; each item has detail fields."""

    def __init__(self, pages: list[list[dict[str, str]]]) -> None:
        self.pages = pages
        self.page = 0
        self.open: int | None = None
        self.waits = 0
        self.header = HEADER
        self.detail_header = HEADER
        self.next_states: list[bool | None] | None = None
        self.stuck_detail = False
        self.lost_on_back = False
        self.stuck_next = False
        #: Polls the page after Next shows no rows while it loads.
        self.loading_polls = 0
        self.loading = 0
        #: The catalog's empty-list marker shows on a page with no items.
        self.empty_marker = False

    def identity_text(self) -> str:
        return self.header

    def detail_identity_text(self) -> str:
        return self.detail_header

    def _rows(self) -> list[dict[str, str]]:
        return [] if self.loading else self.pages[self.page]

    def is_empty(self) -> bool:
        return not self._rows()

    def empty_shown(self) -> bool:
        return self.empty_marker and not self.loading and not self.pages[self.page]

    def page_digest(self) -> str:
        items = self._rows() if self.open is None else [{"x": "detail"}]
        return hashlib.sha256(repr(items).encode()).hexdigest()

    def item_count(self) -> int:
        return len(self._rows())

    def list_snapshot(self) -> tuple[int, str]:
        # Nothing here changes between the two looks unless a test says so.
        return self.item_count(), self.page_digest()

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        if digest is not None and self.page_digest() != digest:
            raise Escalation("STALE_PAGE", "list changed before the item opened")
        if self.stuck_detail and index == 1:
            return
        self.open = index

    def detail_ready(self) -> bool:
        return self.open is not None

    def detail_digest(self) -> str:
        return self.detail_digest_of(self.read_detail())

    def detail_digest_of(self, fields: Mapping[str, str]) -> str:
        return hashlib.sha256(repr(dict(fields)).encode()).hexdigest()

    def read_detail(self) -> dict[str, str]:
        assert self.open is not None
        return dict(self.pages[self.page][self.open])

    def read_detail_snapshot(self) -> tuple[str, dict[str, str]]:
        # One look: the header as it stands once the fields are read.
        fields = self.read_detail()
        return self.detail_identity_text(), fields

    def back(self) -> None:
        self.open = None
        if self.lost_on_back:
            self.page = (self.page + 1) % len(self.pages)

    def next_state(self) -> bool | None:
        if self.next_states is not None:
            return self.next_states[self.page]
        return self.page < len(self.pages) - 1

    def advance(self) -> None:
        if not self.stuck_next:
            self.page += 1
            self.loading = self.loading_polls

    def wait(self, seconds: float) -> None:
        self.waits += 1
        self.loading = max(0, self.loading - 1)


def _item(n: int, status: str = "Open", labels: str = "") -> dict[str, str]:
    return {
        "title": f"Item {n}",
        "status": status,
        "labels": labels,
        "body": f"Body of item {n}.",
    }


def _collect(pager: ScriptedPager, **kw: Any) -> list[dict[str, str]]:
    return collect_list_and_detail(
        pager,
        identity=IDENTITY,
        skip_statuses=("closed", "invalid"),
        status_fields=("status", "labels"),
        settle_polls=3,
        settle_s=0,
        **kw,
    )


def test_reads_every_detail_skips_statuses_and_stops_at_disabled_next() -> None:
    pager = ScriptedPager(
        [
            [_item(1), _item(2, status="Closed")],
            [_item(3, labels="bug invalid"), _item(4, labels="invalid-ish")],
            [_item(5)],
        ]
    )
    out = _collect(pager)
    assert [o["title"] for o in out] == ["Item 1", "Item 4", "Item 5"]
    assert all(set(o) == {"title", "body"} for o in out)


def test_single_page_without_next_control_is_one_page() -> None:
    pager = ScriptedPager([[_item(1), _item(2)]])
    pager.next_states = [None]
    assert len(_collect(pager)) == 2


def test_next_control_vanishing_after_page_one_escalates() -> None:
    pager = ScriptedPager([[_item(1)], [_item(2)]])
    pager.next_states = [True, None]
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "NEXT_UNKNOWN"


@pytest.mark.parametrize(
    ("attr", "value", "code"),
    [
        ("header", "acme / gadgets", "WRONG_RECORD"),
        ("detail_header", "other / widgets", "WRONG_RECORD"),
        ("stuck_detail", True, "STALE_DETAIL"),
        ("lost_on_back", True, "LOST_PLACE"),
        ("stuck_next", True, "STALE_PAGE"),
    ],
)
def test_stop_conditions(attr: str, value: Any, code: str) -> None:
    pager = ScriptedPager([[_item(1), _item(2)], [_item(3)]])
    setattr(pager, attr, value)
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == code


def test_identity_needs_two_fields() -> None:
    with pytest.raises(Escalation) as exc:
        collect_list_and_detail(ScriptedPager([[_item(1)]]), identity={"repo": "w"})
    assert exc.value.code == "WEAK_IDENTITY"


@pytest.mark.parametrize(
    ("header", "identity", "code"),
    [
        # Each word of the name shows, but not as the name: not the record.
        ("Smith John, DOB 1980", {"name": "John Smith", "dob": "1980"}, "WRONG_RECORD"),
        # One shown value cannot count as two identity fields.
        ("Ann", {"a": "Ann", "b": "Ann"}, "WEAK_IDENTITY"),
    ],
)
def test_identity_values_must_each_show_as_their_own_phrase(
    header: str, identity: dict[str, str], code: str
) -> None:
    pager = ScriptedPager([[_item(1)]])
    pager.header = pager.detail_header = header
    with pytest.raises(Escalation) as exc:
        collect_list_and_detail(pager, identity=identity, settle_polls=3, settle_s=0)
    assert exc.value.code == code


def test_a_page_seen_before_is_never_read_again() -> None:
    # Next goes A -> B -> A: the third page is the first one again.
    pager = ScriptedPager([[_item(1)], [_item(2)], [_item(1)]])
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


def test_rows_gone_after_next_wait_for_the_next_page() -> None:
    pager = ScriptedPager([[_item(1)], [_item(2)]])
    pager.loading_polls = 2  # within the 3 polls _collect allows
    assert [o["title"] for o in _collect(pager)] == ["Item 1", "Item 2"]


def test_a_next_page_that_never_shows_rows_halts_instead_of_ending() -> None:
    # Old rows gone and no new rows nor empty marker: not proof of a last
    # page, so no partial list is returned as complete.
    pager = ScriptedPager([[_item(1)], [_item(2)]])
    pager.loading_polls = 50
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"
    # An empty page after Next with no marker halts as well.
    pager = ScriptedPager([[_item(1)], []])
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


def test_the_catalog_empty_marker_ends_the_list_after_next() -> None:
    pager = ScriptedPager([[_item(1)], []])
    pager.empty_marker = True
    pager.next_states = [True, False]
    assert [o["title"] for o in _collect(pager)] == ["Item 1"]


def test_a_first_page_still_loading_waits_for_rows_or_the_empty_marker() -> None:
    # A first page with neither rows nor the marker is still loading, never
    # an empty list.
    pager = ScriptedPager([[_item(1)]])
    pager.empty_marker = True
    pager.loading = 2  # within the 3 polls _collect allows
    assert [o["title"] for o in _collect(pager)] == ["Item 1"]
    pager = ScriptedPager([[_item(1)]])
    pager.empty_marker = True
    pager.loading = 50
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"
    # The marker itself on the first page is a truly empty list.
    pager = ScriptedPager([[]])
    pager.empty_marker = True
    assert _collect(pager) == []
    # With no marker declared, an empty first page is never an empty list.
    with pytest.raises(Escalation) as exc:
        _collect(ScriptedPager([[]]))
    assert exc.value.code == "STALE_PAGE"


def test_a_first_page_without_an_empty_marker_still_waits_for_rows() -> None:
    # No marker declared: the first row arrives after 2 polls and is read.
    pager = ScriptedPager([[_item(1)]])
    pager.loading = 2
    assert [o["title"] for o in _collect(pager)] == ["Item 1"]
    assert pager.waits == 2
    # No row ever arrives: halt, never an empty list.
    pager = ScriptedPager([[_item(1)]])
    pager.loading = 50
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


class SwitchingPager(ScriptedPager):
    """Record A's header shows at first; record B loads during the wait."""

    def wait(self, seconds: float) -> None:
        super().wait(seconds)
        if not self.loading:
            self.header = self.detail_header = "acme / gadgets"


@pytest.mark.parametrize("empty", [False, True])
def test_identity_is_checked_again_after_the_first_page_loads(empty: bool) -> None:
    pager = SwitchingPager([[] if empty else [_item(1)]])
    pager.empty_marker = empty
    pager.loading = 2
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "WRONG_RECORD"
    # No item of record B was opened for record A.
    assert pager.open is None


class MasterDetailPager(ScriptedPager):
    """A list with a detail pane beside it: the pane stays open on back()."""

    def __init__(self, pages: list[list[dict[str, str]]], shown: int) -> None:
        super().__init__(pages)
        #: The pane already shows this item before any row is clicked.
        self.open = shown
        self.dead_first_click = False

    def page_digest(self) -> str:
        return hashlib.sha256(repr(self._rows()).encode()).hexdigest()

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        if self.dead_first_click and index == 0:
            return
        self.open = index

    def back(self) -> None:
        pass


def test_a_detail_pane_already_open_never_passes_for_the_first_item() -> None:
    pages = [[_item(1), _item(2), _item(3)]]
    pager = MasterDetailPager(pages, shown=2)
    titles = [o["title"] for o in _collect(pager)]
    assert titles == ["Item 1", "Item 2", "Item 3"]
    # The first click does nothing: the pane still shows Item 3, which must
    # never be read as Item 1.
    pager = MasterDetailPager(pages, shown=2)
    pager.dead_first_click = True
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_DETAIL"


class BackRestoresPager(MasterDetailPager):
    """Back leaves the pane on Item 1; the click on the third row does nothing."""

    def back(self) -> None:
        self.open = 0

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        if index == 2:
            return
        self.open = index


def test_a_dead_click_after_back_never_rereads_the_pane_back_restored() -> None:
    pager = BackRestoresPager([[_item(1), _item(2), _item(3)]], shown=0)
    pager.open = None  # no pane before the first click
    # Without the check this returns Item 1, Item 2, Item 1.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_DETAIL"


class SwitchDuringReadPager(ScriptedPager):
    """The header or the detail changes while the detail fields are read."""

    def __init__(self, pages: list[list[dict[str, str]]], change: str) -> None:
        super().__init__(pages)
        self.change = change
        self.swapped = False

    def detail_digest(self) -> str:
        # Not through read_detail, which is what switches the screen.
        assert self.open is not None
        shown = b"another item" if self.swapped else repr(self.open).encode()
        return hashlib.sha256(shown).hexdigest()

    def read_detail(self) -> dict[str, str]:
        fields = super().read_detail()
        if self.change == "record":
            self.detail_header = "acme / gadgets"
        else:
            self.swapped = True
        return fields


@pytest.mark.parametrize(
    ("change", "code"), [("record", "WRONG_RECORD"), ("detail", "STALE_DETAIL")]
)
def test_fields_read_while_the_detail_changes_are_refused(
    change: str, code: str
) -> None:
    # One item, so no later check could catch the switch instead.
    pager = SwitchDuringReadPager([[_item(1)]], change)
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == code


class CachedPanePager(ScriptedPager):
    """A detail pane that hides on Next and comes back showing its cache.

    On page 2 the pane is hidden before the first click, and that click does
    nothing but bring back the pane as it was: page 1's last detail.
    """

    def __init__(self, pages: list[list[dict[str, str]]]) -> None:
        super().__init__(pages)
        self.pane: dict[str, str] | None = None
        self.hidden = False

    def page_digest(self) -> str:
        return hashlib.sha256(repr(self._rows()).encode()).hexdigest()

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        self.hidden = False
        if self.page == 1 and index == 0:
            return  # a dead click: the cached pane shows again
        self.pane = dict(self.pages[self.page][index])

    def detail_ready(self) -> bool:
        return self.pane is not None and not self.hidden

    def detail_digest(self) -> str:
        return hashlib.sha256(repr(self.pane).encode()).hexdigest()

    def read_detail(self) -> dict[str, str]:
        assert self.pane is not None
        return dict(self.pane)

    def back(self) -> None:
        pass

    def advance(self) -> None:
        super().advance()
        self.hidden = True


def test_a_pane_restoring_the_previous_pages_last_detail_is_stale() -> None:
    pager = CachedPanePager([[_item(1), _item(2)], [_item(3), _item(4)]])
    # Without the check, page 2's first item reads as Item 2 again.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_DETAIL"


class RowsVanishPager(ScriptedPager):
    """Rows show when the page is checked, then are gone when counted."""

    def item_count(self) -> int:
        return 0


@pytest.mark.parametrize("marker", [False, True])
def test_rows_gone_when_counted_end_the_list_only_on_the_empty_marker(
    marker: bool,
) -> None:
    pager = RowsVanishPager([[_item(1)]])
    if marker:
        # The marker shows once the rows are gone: the list really is empty.
        pager.empty_shown = lambda: True  # type: ignore[method-assign]
        assert _collect(pager) == []
        return
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


def test_every_item_is_charged_even_with_no_status_fields() -> None:
    from openadapt.demo_synthesis import _ACTIVE_BUDGET, _WorkBudget

    def run(items: int, max_steps: int) -> list[dict[str, str]]:
        token = _ACTIVE_BUDGET.set(_WorkBudget(max_steps))
        try:
            return collect_list_and_detail(
                ScriptedPager([[_item(n) for n in range(items)]]),
                identity=IDENTITY,
                skip_statuses=[],
                status_fields=[],
                settle_polls=3,
                settle_s=0,
            )
        finally:
            _ACTIVE_BUDGET.reset(token)

    assert len(run(5, 5)) == 5
    with pytest.raises(Escalation) as exc:
        run(6, 5)
    assert exc.value.code == "WORK_BUDGET_EXCEEDED"


def test_status_arguments_are_bounded_and_typed_at_run_time() -> None:
    from openadapt.demo_synthesis import MAX_STATUS_ENTRIES, MAX_STATUS_LEN

    for kw, code in (
        ({"skip_statuses": "closed"}, "BAD_ARGUMENT"),  # a str, not a list
        ({"status_fields": [1]}, "BAD_ARGUMENT"),
        ({"skip_statuses": ["x"] * (MAX_STATUS_ENTRIES + 1)}, "WORK_BUDGET_EXCEEDED"),
        ({"status_fields": ["s" * (MAX_STATUS_LEN + 1)]}, "WORK_BUDGET_EXCEEDED"),
    ):
        pager = ScriptedPager([[_item(1)]])
        args = {"skip_statuses": ("closed",), "status_fields": ("status",), **kw}
        with pytest.raises(Escalation) as exc:
            collect_list_and_detail(pager, identity=IDENTITY, settle_s=0, **args)
        assert exc.value.code == code
        assert pager.open is None  # refused before any item was opened


def test_status_arguments_are_bounded_by_the_firewall() -> None:
    cat = _catalog()
    fields = ["owner", "repo"]
    for old, new, violation in (
        (
            'status_fields=["status", "labels"]',
            "status_fields=record.repo",
            "status_fields_must_be_string_list_literal",
        ),
        (
            'skip_statuses=["Closed", "Invalid"]',
            "skip_statuses=[" + ", ".join(['"x"'] * 9) + "]",
            "skip_statuses_too_long",
        ),
        (
            'skip_statuses=["Closed", "Invalid"]',
            'skip_statuses=["' + "x" * 101 + '"]',
            "skip_statuses_too_long",
        ),
    ):
        res = verify_record_program_ast(
            PROGRAM.replace(old, new), catalog=cat, input_fields=fields
        )
        assert violation in res.violations


def test_status_comparisons_are_charged_to_the_record_budget() -> None:
    from openadapt.demo_synthesis import (
        MAX_RUNTIME_STEPS,
        compile_record_program,
        parse_record,
    )

    class Ctx:
        def __init__(self, items: int) -> None:
            self.pager = ScriptedPager([[_item(n) for n in range(items)]])

        def collect_list_and_detail(self, **kw: Any) -> list[dict[str, str]]:
            return collect_list_and_detail(
                self.pager,
                identity=kw["identity"],
                skip_statuses=kw["skip_statuses"],
                status_fields=kw["status_fields"],
                max_items_per_page=MAX_RUNTIME_STEPS,
                settle_s=0,
            )

    statuses = ", ".join(f'"s{n}"' for n in range(8))
    code = PROGRAM.replace(
        'skip_statuses=["Closed", "Invalid"], status_fields=["status", "labels"]',
        f"skip_statuses=[{statuses}], status_fields=[{statuses}]",
    )
    program = compile_record_program(
        code, catalog=_catalog(), input_fields=["owner", "repo"]
    )
    record = parse_record(
        {"owner": "acme", "repo": "widgets"}, {"owner": "label", "repo": "label"}
    )
    # 8 field reads + 64 comparisons per item: 100 items fit the budget.
    assert len(program(record, Ctx(100))["issues"]) == 100
    # The same program over 200 items does not.
    with pytest.raises(Escalation) as exc:
        program(record, Ctx(200))
    assert exc.value.code == "WORK_BUDGET_EXCEEDED"


def test_page_bound_escalates() -> None:
    pager = ScriptedPager([[_item(n)] for n in range(5)])
    with pytest.raises(Escalation) as exc:
        _collect(pager, max_pages=2)
    assert exc.value.code == "LOOP_GUARD_EXCEEDED"


def test_max_pages_is_never_passed_to_turn_a_page() -> None:
    # Codex R31: one page allowed and Next still enabled: halt on page 1,
    # never turned to page 2 and read.
    pager = ScriptedPager([[_item(0)], [_item(1)]])
    with pytest.raises(Escalation) as exc:
        _collect(pager, max_pages=1)
    assert exc.value.code == "LOOP_GUARD_EXCEEDED"
    assert pager.page == 0
    # Two pages allowed: both read, the list ends on the disabled Next.
    pager = ScriptedPager([[_item(0)], [_item(1)]])
    assert [i["title"] for i in _collect(pager, max_pages=2)] == ["Item 0", "Item 1"]


@pytest.mark.parametrize("max_pages", [0, -1])
def test_no_page_allowed_opens_no_item(max_pages: int) -> None:
    # Codex R33: max_pages=0 opens nothing on page 1; an empty list ends.
    opened: list[int] = []

    class Pager(ScriptedPager):
        def open_item(
            self,
            index: int,
            digest: str | None = None,
            identity: Mapping[str, str] | None = None,
        ) -> None:
            opened.append(index)
            super().open_item(index, digest, identity)

    with pytest.raises(Escalation) as exc:
        _collect(Pager([[_item(0)]]), max_pages=max_pages)
    assert exc.value.code == "LOOP_GUARD_EXCEEDED"
    assert opened == []
    pager = Pager([[]])
    pager.empty_marker = True
    assert _collect(pager, max_pages=max_pages) == []


def _catalog() -> AnchorCatalog:
    names = (
        "issue_link",
        "next_link",
        "next_disabled",
        "repo_header",
        "issue_title",
        "issue_state",
        "issue_labels",
        "issue_body",
        "back_link",
        "home",
    )
    sel = {
        "issue_link": "#list a.item",
        "next_link": ".pager a.next[href]",
        "next_disabled": ".pager a.next.disabled",
        "repo_header": "#repo",
        "issue_title": "#title",
        "issue_state": "#state",
        "issue_labels": "#labels",
        "issue_body": "#body",
        "back_link": "#back",
        "home": "#repo",
    }
    return AnchorCatalog(
        portal_origin="http://127.0.0.1",
        anchors={
            n: AnchorSpec(
                n, sel[n], value_type="free_text" if n == "issue_body" else "label"
            )
            for n in names
        },
        modal_selector="#modal",
        modal_text_selector=".text",
        modal_option_selector=".actions button",
        home_anchor="home",
    )


PROGRAM = """
def process_record(record, ctx):
    items = ctx.collect_list_and_detail(
        item_anchor="issue_link", next_anchor="next_link",
        next_disabled_anchor="next_disabled", identity_anchor="repo_header",
        detail_identity_anchor="repo_header", detail_ready_anchor="issue_title",
        back_anchor="back_link", empty_anchor=None,
        fields={"title": "issue_title", "status": "issue_state",
                "labels": "issue_labels", "body": "issue_body"},
        identity={"owner": record.owner, "repo": record.repo},
        skip_statuses=["Closed", "Invalid"], status_fields=["status", "labels"])
    return {"status": "OK", "issues": items}
"""


def test_firewall_checks_list_and_detail_anchors() -> None:
    cat = _catalog()
    ok = verify_record_program_ast(PROGRAM, catalog=cat, input_fields=["owner", "repo"])
    assert ok.ok, ok.violations
    bad = PROGRAM.replace('"issue_body"', '"secret_panel"')
    res = verify_record_program_ast(bad, catalog=cat, input_fields=["owner", "repo"])
    assert "unknown_anchor_id:fields" in res.violations
    positional = PROGRAM.replace(
        "ctx.collect_list_and_detail(", 'ctx.collect_list_and_detail("issue_link", '
    )
    res = verify_record_program_ast(
        positional, catalog=cat, input_fields=["owner", "repo"]
    )
    assert "collect_list_and_detail_takes_keywords_only" in res.violations


def test_trace_anchor_set_includes_detail_fields() -> None:
    trace = DemoTrace(
        record={},
        events=[
            {
                "op": "collect_list_and_detail",
                "args": {
                    "item_anchor": "issue_link",
                    "back_anchor": None,
                    "fields": {"title": "issue_title", "body": "issue_body"},
                },
                "result": [],
            }
        ],
        output={},
    )
    assert trace.anchors_used() == {"issue_link", "issue_title", "issue_body"}


# --- Playwright: a server-rendered list with detail pages -----------------------

ISSUES = [
    (1, "Login page times out", "Open", ""),
    (2, "Typo on settings page", "Closed", ""),
    (3, "Crash on empty upload", "Open", "bug"),
    (4, "Duplicate of #3", "Open", "invalid"),
    (5, "Dark mode contrast", "Open", "enhancement"),
]
PER_PAGE = 2

_STYLE = """
body{font-family:Arial,sans-serif}
#modal{position:fixed;inset:0;background:rgba(0,0,0,.6)}
#modal .box{background:#fff;width:360px;margin:120px auto;padding:20px}
#modal .actions{text-align:right}
#modal .actions button{padding:8px 16px;margin:0}
#modal .actions button + button{margin-left:10px}
"""

_MODAL = """<div id="modal"><div class="box">
<p class="text">Your session is about to expire.</p>
<div class="actions"><button onclick="document.getElementById('modal').remove()">
Stay signed in</button><button onclick="location.href='/logout'">Sign out</button>
</div></div></div>"""


class _Site(BaseHTTPRequestHandler):
    shown_dialog = False

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, body: str) -> None:
        data = (
            f"<!doctype html><html><head><style>{_STYLE}</style></head><body>"
            f'<div id="repo">acme / widgets</div>{body}</body></html>'
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if url.path.startswith("/issues/"):
            n = int(url.path.rsplit("/", 1)[1])
            _, title, state, labels = ISSUES[n - 1]
            page = (n - 1) // PER_PAGE + 1
            dialog = ""
            if n == 3 and not _Site.shown_dialog:
                _Site.shown_dialog = True
                dialog = _MODAL
            self._send(
                f'<h1 id="title">{html.escape(title)}</h1>'
                f'<span id="state">{state}</span> <span id="labels">{labels}</span>'
                f'<p id="body">Report {n}: {html.escape(title)}.</p>'
                f'<a id="back" href="/issues?page={page}">Back</a>{dialog}'
            )
            return
        page = int(query.get("page", ["1"])[0])
        rows = ISSUES[(page - 1) * PER_PAGE : page * PER_PAGE]
        links = "".join(
            f'<a class="item" href="/issues/{n}">#{n} {html.escape(t)}</a><br>'
            for n, t, _, _ in rows
        )
        last = page * PER_PAGE >= len(ISSUES)
        nxt = (
            '<a class="next disabled">Next</a>'
            if last
            else f'<a class="next" href="/issues?page={page + 1}">Next</a>'
        )
        self._send(f'<div id="list">{links}</div><div class="pager">{nxt}</div>')


def test_playwright_kernel_reads_list_and_detail_with_a_10px_dialog() -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    pytest.importorskip("openadapt_flow.compiler.living_program")
    from openadapt_flow.compiler.living_program import LivingBranchTable

    from openadapt.demo_synthesis import (
        CrystallizationLoop,
        InterruptState,
        PlaywrightAnchorKernel,
        Resolution,
        compile_record_program,
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _Site.shown_dialog = False
    cat = _catalog()
    program = compile_record_program(
        PROGRAM, catalog=cat, input_fields=["owner", "repo"]
    )
    state = InterruptState(table=LivingBranchTable(), portal_origin=cat.portal_origin)
    record = type("R", (), {"owner": "acme", "repo": "widgets"})()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as exc:  # noqa: BLE001 - missing browser build
                pytest.skip(f"Chromium is not installed for Playwright: {exc}")
            page = browser.new_page()
            kernel = PlaywrightAnchorKernel(page, cat, state)
            kernel.goto(f"{base}/issues")
            with pytest.raises(Escalation) as exc:
                program(record, kernel)
            assert exc.value.code == "UNSEEN_MODAL"
            snap = exc.value.snapshot
            buttons = page.locator("#modal .actions button")
            a, b = buttons.nth(0).bounding_box(), buttons.nth(1).bounding_box()
            assert round(b["x"] - (a["x"] + a["width"])) == 10
            snap.screenshot_png = kernel.screenshot()
            cards: list[dict[str, Any]] = []

            def resolver(card: dict[str, Any]) -> Resolution:
                cards.append(card)
                return Resolution("Stay signed in", "operator")

            CrystallizationLoop(state, resolver=resolver).crystallize(
                snap, known_phi_values=()
            )
            options = cards[0]["unresolved_slots"][0]["allowed_enum_options"]
            assert options == ["Stay signed in", "Sign out"]
            _Site.shown_dialog = False
            kernel.goto(f"{base}/issues")
            out = program(record, kernel)
            browser.close()
    finally:
        server.shutdown()
    assert [i["title"] for i in out["issues"]] == [
        "Login page times out",
        "Crash on empty upload",
        "Dark mode contrast",
    ]
    assert out["issues"][1]["body"] == "Report 3: Crash on empty upload."
    assert len(state.history) == 1


@pytest.mark.parametrize(
    "code",
    ["STALE_DETAIL", "LOST_PLACE", "NEXT_UNKNOWN", "WRONG_RECORD", "UNSETTLED"],
)
def test_stop_codes_pass_the_egress_guard_on_retry(code: str, tmp_path: Any) -> None:
    import datetime as dt

    pytest.importorskip("openadapt_kernel.egress_guard")
    from openadapt.demo_synthesis import FormatPreservingPhiShifter, TraceSynthesizer

    good = (
        "def process_record(record, ctx):\n"
        '    ctx.click("issue_link")\n'
        '    return {"status": "OK"}\n'
    )
    bad = good.replace("ctx.click", "ctx.is_visible")
    replies = [bad, good]
    sent: list[str] = []

    def transport(prompt: str) -> str:
        sent.append(prompt)
        return f"```python\n{replies[len(sent) - 1]}```"

    def replay(program: str, trace: DemoTrace) -> dict[str, Any]:
        if "is_visible" in program:
            raise Escalation(code)
        return {"status": "OK"}

    traces = [
        DemoTrace(
            record={"row_id": f"D{i}"},
            events=[{"op": "click", "anchor": "issue_link"}],
            output={"status": "OK"},
        )
        for i in range(1, 4)
    ]
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "egress.jsonl",
        shifter=FormatPreservingPhiShifter(
            b"list-detail-retry-secret-0001", today_ref=dt.date(2026, 12, 1)
        ),
        catalog=_catalog(),
        input_schema={"row_id": "label"},
        output_schema={"status": "label"},
        narration="Open the first issue.",
    )
    result = synthesizer.synthesize(traces, replay=replay, allowed_literals=["OK"])
    assert result.lodo_passed and result.attempts == 2
    assert f"replay_held_out:escalated:{code}" in sent[1]


@pytest.mark.parametrize("prefix", ["D", "st"], ids=["plain", "id-in-arg-name"])
def test_status_fields_keep_naming_their_field_through_synthesis(
    tmp_path: Any, prefix: str
) -> None:
    # Codex R38: "review_stage" is a field the collector reads and the one
    # whose status it checks. Its name goes out aliased in both places, the
    # same alias, and comes back as "review_stage" in the program. Codex
    # R39: a record ID "st" inside the argument name "status_fields" leaves
    # that name as it is, the program's parameter, never screen text.
    import datetime as dt
    import json

    pytest.importorskip("openadapt_kernel.egress_guard")
    from openadapt.demo_synthesis import FormatPreservingPhiShifter, TraceSynthesizer

    args = {
        "item_anchor": "issue_link",
        "next_anchor": "next_link",
        "next_disabled_anchor": "next_disabled",
        "identity_anchor": "repo_header",
        "detail_identity_anchor": "repo_header",
        "detail_ready_anchor": "issue_title",
        "back_anchor": "back_link",
        "fields": {"review_stage": "issue_state", "title": "issue_title"},
        "identity": {"repo": "acme"},
        "skip_statuses": ["closed"],
        "status_fields": ["review_stage"],
    }
    sent: list[str] = []
    programs: list[str] = []

    def transport(prompt: str) -> str:
        sent.append(prompt)
        wire = json.loads(prompt[prompt.index("{") :])
        got = wire["demonstrations"][0]["events"][0]["args"]
        kw = ", ".join(
            f"{k}={json.dumps(v)}" for k, v in got.items() if k != "identity"
        )
        return (
            "```python\ndef process_record(record, ctx):\n"
            f"    ctx.collect_list_and_detail({kw}, identity={{}})\n"
            '    return {"status": "OK"}\n```'
        )

    def replay(program: str, trace: DemoTrace) -> dict[str, Any]:
        programs.append(program)
        return {"status": "OK"}

    traces = [
        DemoTrace(
            record={"row_id": prefix if i == 1 else f"{prefix}{i}"},
            events=[{"op": "collect_list_and_detail", "args": args, "result": []}],
            output={"status": "OK"},
        )
        for i in range(1, 4)
    ]
    synthesizer = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "egress.jsonl",
        shifter=FormatPreservingPhiShifter(
            b"list-detail-status-fields-0001", today_ref=dt.date(2026, 12, 1)
        ),
        catalog=_catalog(),
        input_schema={"row_id": "identifier" if prefix == "st" else "label"},
        output_schema={"status": "label"},
        narration="Collect the issues.",
    )
    synthesizer.synthesize(traces, replay=replay, allowed_literals=["OK", "closed"])
    wire = json.loads(sent[0][sent[0].index("{") :])
    got = wire["demonstrations"][0]["events"][0]["args"]
    stage = next(f for f, a in got["fields"].items() if a != got["detail_ready_anchor"])
    assert "review_stage" not in sent[0]
    assert got["status_fields"] == [stage]
    assert programs and 'status_fields=["review_stage"]' in programs[0].replace(
        "'", '"'
    )


class FlickerPager(ScriptedPager):
    """Item 2 shows for one look, then the pane reverts to item 1."""

    def __init__(self, pages: list[list[dict[str, str]]]) -> None:
        super().__init__(pages)
        self.flicker = False

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        super().open_item(index, digest, identity)
        self.flicker = index == 1

    def detail_digest(self) -> str:
        digest = super().detail_digest()
        if self.flicker:
            # Seen once as item 2, then the screen goes back to item 1.
            self.flicker = False
            self.open = 0
        return digest


def test_a_detail_that_reverts_after_the_freshness_check_is_stale() -> None:
    pager = FlickerPager([[_item(1), _item(2)]])
    # Without keeping the digest that passed, this reads Item 1 twice.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_DETAIL"


class ReadSeesAnotherItemPager(ScriptedPager):
    """Both looks at the detail show item A; the read between them sees B."""

    def detail_digest(self) -> str:
        return self.detail_digest_of(ScriptedPager.read_detail(self))

    def read_detail(self) -> dict[str, str]:
        return _item(2)


def test_fields_read_from_another_item_than_both_looks_saw_are_stale() -> None:
    pager = ReadSeesAnotherItemPager([[_item(1)]])
    # Without the field digest check, this returns Item 2 as the detail of
    # the one item, whose header and digest both checked out.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_DETAIL"


class ChangedOnEmptyPager(ScriptedPager):
    """An empty list whose header turns to another record once it loads."""

    def __init__(self, pages: list[list[dict[str, str]]]) -> None:
        super().__init__(pages)
        self.header_reads = 0

    def identity_text(self) -> str:
        self.header_reads += 1
        # Right for the two checks before the empty-list exit, then record B.
        return HEADER if self.header_reads <= 2 else "acme / gadgets"


def test_an_empty_list_of_another_record_is_refused() -> None:
    pager = ChangedOnEmptyPager([[]])
    pager.empty_marker = True
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "WRONG_RECORD"


class BackToAnotherRecordPager(ScriptedPager):
    """Back lands on another record whose first page has the same rows."""

    def back(self) -> None:
        super().back()
        self.header = "acme / gadgets"
        # The other record's list has one page: Next shows disabled.
        self.next_states = [False, False]


def test_back_onto_another_record_with_the_same_rows_halts() -> None:
    pager = BackToAnotherRecordPager([[_item(1)], [_item(2)]])
    # Without the check this returns Item 1 alone and never reads Item 2.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "WRONG_RECORD"


class LateListPager(ScriptedPager):
    """Another record with the same first-page rows loads as Next is read."""

    def next_state(self) -> bool | None:
        state = super().next_state()
        # The switch lands after the Next control was looked at: Item 2 on
        # this record's page 2 is never read if the list ends here.
        self.header = "acme / gadgets"
        return state if state is not True else False


def test_a_record_switch_during_the_next_lookup_halts() -> None:
    pager = LateListPager([[_item(1)], [_item(2)]])
    # Without the check this returns Item 1 alone.
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "WRONG_RECORD"


class PageChangesDuringNextLookupPager(ScriptedPager):
    """Page 2 takes the screen as Next is looked at, showing Next disabled."""

    def next_state(self) -> bool | None:
        if self.page == 0:
            self.page = 1
            return False
        return super().next_state()


def test_a_page_change_during_the_next_lookup_halts() -> None:
    pager = PageChangesDuringNextLookupPager([[_item(1)], [_item(2)]])
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


class MarkerOverRowPager(ScriptedPager):
    """Codex R35: the empty marker shows over a row still counted; the
    pager cannot tell whether an item shows (no ``has_item``)."""

    def is_empty(self) -> bool:
        return self.empty_shown()

    def empty_shown(self) -> bool:
        return True


def test_the_empty_marker_over_a_counted_row_is_no_end() -> None:
    pager = MarkerOverRowPager([[_item(1)]])
    assert pager.item_count() == 1
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


class RowBackAtTheEndPager(ScriptedPager):
    """Codex R36: the row is hidden as the rows are counted, then shows
    again beside the empty marker: one look (``empty_without_items``) sees
    both."""

    def item_count(self) -> int:
        return 0

    def empty_shown(self) -> bool:
        return True

    def empty_without_items(self) -> bool:
        return False


def test_no_rows_counted_ends_the_list_only_on_one_look_at_marker_and_rows() -> None:
    pager = RowBackAtTheEndPager([[_item(1)]])
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


def test_a_list_reordered_before_an_item_opens_is_never_read_in_its_place() -> None:
    # Codex R45: the rows turn over while the detail pane is looked at,
    # before the first item opens, and turn back on Back: the first row
    # opened would be item 3, never item 1, and item 3 read twice. The list
    # must still read as counted when each row opens.
    pager = ScriptedPager([[_item(1), _item(2), _item(3)]])
    pager.next_states = [False]
    ready = pager.detail_ready
    order = list(pager.pages[0])
    turns: list[int] = []

    def reordering() -> bool:
        if not turns:
            turns.append(1)
            pager.pages[0] = order[::-1]
        return ready()

    def restoring() -> None:
        pager.open = None
        pager.pages[0] = list(order)

    pager.detail_ready = reordering  # type: ignore[method-assign]
    pager.back = restoring  # type: ignore[method-assign]
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "STALE_PAGE"


class HeaderCheckedApartPager(ScriptedPager):
    """Codex R48: every header look apart from the fields sees record A,
    while the one look that reads the fields sees record B's header."""

    def read_detail_snapshot(self) -> tuple[str, dict[str, str]]:
        fields = {k: f"Other {v}" for k, v in self.read_detail().items()}
        return "acme / gadgets", fields

    def detail_digest(self) -> str:
        return self.detail_digest_of(self.read_detail_snapshot()[1])


def test_detail_fields_are_held_to_the_header_read_in_their_own_look() -> None:
    pager = HeaderCheckedApartPager([[_item(1), _item(2)]])
    with pytest.raises(Escalation) as exc:
        _collect(pager)
    assert exc.value.code == "WRONG_RECORD"
