"""A value a history header above takes is never the record's below it, a
write its own history-named label holds clears what contradicted it, a
divider reads alike after any line break, and a field, a URI's head and many
URIs on one line are each read in linear time (Codex R95).

``ID: A | Ref: Beta | History:`` then ``Beta | ID: B | Mode: Active | Zone:
Copper7`` leaves ``Beta`` to ``A``'s ``History:``: ``B`` never shows it as
its ``Ref``. ``Previous Balance: 9`` then ``Previous Balance: 5`` read back
clears the contradiction the first showed, as ``{"Previous Balance": "5"}``
does. ``---`` then ``===`` is one record whatever line break parts them.
``| Note`` padded with ``n`` spaces, ``Note`` then ``n`` spaces before a
URI, and ``n`` URIs apart by spaces are each read in ``O(n)``; so are a
label after ``n`` spaces, and a URI before ``n`` closing brackets.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _Agent, _claim, _input, _screen, _task
from test_transducer_record_r92 import _rejects, _verifies

from openadapt import transducer_fields as tf
from openadapt.simplex_transducer import SimplexTransducer, SupervisorConfig

# -- P1 #1: a value a history header takes is never the record's below it ---

MIXED = "ID: A | Ref: Beta | History:\nBeta | ID: B | Mode: Active | Zone: Copper7"


@pytest.mark.parametrize(
    "text",
    [
        MIXED,
        "ID: A | Ref: Beta\nHistory:\nBeta | ID: B | Mode: Active | Zone: Copper7",
        "ID: A | Ref: Beta | Previous Ref:\nBeta | ID: B | Mode: Active | Zone: Copper7",
    ],
    ids=["inline-header", "bare-heading", "history-label"],
)
def test_r95_a_value_history_takes_is_never_the_record_below(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    # Before R95: screen, read back and cold VERIFIED, ``B`` showing the
    # header's ``Beta`` as its own once read apart from ``A``.
    _rejects(monkeypatch, tmp_path, text)
    records = tf.current_records(text)
    assert len(records) == 2
    assert "Beta" not in records[1]
    assert records[1].endswith(" | ID: B | Mode: Active | Zone: Copper7")


def test_r95_the_record_below_still_shows_its_own_ref(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = MIXED.replace("ID: B |", "ID: B | Ref: Beta |")
    _verifies(monkeypatch, tmp_path, text)


def test_r95_a_lead_no_history_takes_stays_the_records() -> None:
    text = "ID: A | Ref: Gamma\nBeta | ID: B | Mode: Active"
    assert tf.current_records(text)[1] == "Beta | ID: B | Mode: Active"
    rows, _found, _places, _blocks = tf._records(MIXED)
    # Blanked in place: the line's indent and its ``|`` stay put.
    assert rows[1] == tf.FIELD_BARRIER * 4 + " | ID: B | Mode: Active | Zone: Copper7"


# -- P2 #2: a write its history-named label holds clears its contradiction --


def _balance(name: str, texts: list[str]) -> tuple[bool, str]:
    """Previous Balance saved as ``5`` with no pinned record, each of
    ``texts`` read back in turn: whether the write stands contradicted,
    and the claim."""
    plan = {"fields": [{"selector": "#b", "name": "Previous Balance", "value": "5"}],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 3),
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    tr.act(_screen(_input("#b", "Previous Balance", ""), save), _task(name))
    state = tr.get_state("r", name)
    for text in texts:
        tr._v3.mark_read_back(state, text)
    (w,) = [w for w in tr._v3.ep(state).writes if not w.superseded]
    return w.contradicted, _claim(tr, state)


@pytest.mark.parametrize(
    "shown", ["Previous Balance: 5", '{"Previous Balance":"5"}'], ids=["text", "json"]
)
def test_r95_a_history_named_write_read_back_clears_its_contradiction(
    shown: str,
) -> None:
    # Before R95, text: contradicted, COMPLETED_UNVERIFIED, the field's own
    # line read as history holding every record.
    assert _balance(f"r95-balance-{shown[0]}", ["Previous Balance: 9"]) == (
        True,
        "COMPLETED_UNVERIFIED",
    )
    assert _balance(f"r95-balance-ok-{shown[0]}", ["Previous Balance: 9", shown]) == (
        False,
        "VERIFIED",
    )


def test_r95_a_kept_label_is_a_field_of_the_record() -> None:
    keep = ["Previous Balance"]
    assert tf.current_records("Previous Balance: 5", keep) == ["Previous Balance: 5"]
    assert tf.current_record_parts("Previous Balance: 5", keep) == [
        ("Previous Balance: 5",)
    ]
    # Not kept, it names history as before.
    assert tf.current_records("Previous Balance: 5") == []


@pytest.mark.parametrize(
    "text",
    [
        "History:\n  ID: A",
        '---\nHistory:\n  {"ID":"A"}',
        "History:\n  Previous Balance: 5",
        "Previous Entry:\n  Previous Balance: 5",
    ],
)
def test_r95_history_holding_the_kept_label_still_holds_no_record(text: str) -> None:
    assert tf.current_records(text, ["Previous Balance"]) == []
    assert tf.current_record_parts(text, ["Previous Balance"]) == []


# -- P2 #3: a divider reads alike after any line break ----------------------


@pytest.mark.parametrize("brk", ["\n", "\r", "\r\n", " ", "\x85"])
def test_r95_dividers_read_alike_after_any_line_break(brk: str) -> None:
    # Before R95: ``\n`` one record, ``\r`` and `` `` none.
    text = f"---{brk}==="
    assert not tf._shows(text)
    assert tf.current_records(text) == [text]
    assert tf.current_record_parts(text) == [(text,)]
    archived = f'---{brk}History:{brk}  {{"ID":"A"}}'
    assert tf.current_records(archived) == []


# -- P2 #4-#6 and the audit: each read in linear time -----------------------


def _ms(read: Callable[[str], Any], text: str) -> float:
    best = float("inf")
    for _ in range(7):
        start = time.perf_counter()
        read(text)
        best = min(best, time.perf_counter() - start)
    return best * 1000


def _linear(
    read: Callable[[str], Any], make: Callable[[int], str], ns: tuple[int, ...]
) -> list[float]:
    """Each read's best time at each size of ``ns`` (each twice the one
    before): four times the size takes well under the sixteen times a
    quadratic reader takes, judged end to end so a busy machine's jitter
    on one short read never decides it."""
    times = [_ms(read, make(n)) for n in ns]
    assert times[-1] / max(times[0], 1e-3) <= 2.0 * (ns[-1] / ns[0]), times
    return times


def test_r95_a_padded_label_part_is_read_linearly() -> None:
    def make(n: int) -> str:
        return "URL: https://example.test/a | Note" + " " * n + "end"

    # Before R95: 31.6 / 125.1 / 502.1 ms at 1,024 / 2,048 / 4,096.
    times = _linear(tf.current_records, make, (1024, 2048, 4096))
    assert times[-1] < 20.0, times
    assert tf.current_records(make(8)) == [make(8)]


@pytest.mark.parametrize(
    ("read", "make"),
    [
        (tf.FIELD_PART.match, lambda n: " " * n + "x"),
        (tf.FIELD_PART.match, lambda n: "a:" + " " * n + "x\n\n"),
        (tf.FIELD_PART.match, lambda n: "a: x" + " " * n + "y"),
        (tf.TAB_FIELD.match, lambda n: " " * n + "x"),
        (tf.TAB_FIELD.match, lambda n: " " * n + "Ref\t: N7"),
        (tf.TAB_FIELD.match, lambda n: " \t" * n + ":"),
        (tf.TAB_FIELD.match, lambda n: "-" + " \t" * n + ":"),
        (tf.TAB_FIELD.match, lambda n: "- " + " \t" * n + ":"),
        (tf._VALUE_HEAD.fullmatch, lambda n: " " * n + "Note x"),
        (tf._VALUE_HEAD.fullmatch, lambda n: "- " + " \t" * n + "x"),
    ],
    ids=[
        "fp-lead",
        "fp-break",
        "fp-value",
        "tf-lead",
        "tf-aligned",
        "tf-tabs",
        "tf-mark",
        "tf-mark-nbsp",
        "vh-lead",
        "vh-tabs",
    ],  # fmt: skip
)
def test_r95_space_around_a_label_is_read_once(
    read: Callable[[str], Any], make: Callable[[int], str]
) -> None:
    # Before R95, ``fp-lead``: 2.6 / 20.1 / 156.2 ms at 128 / 256 / 512.
    times = _linear(read, make, (1024, 2048, 4096))
    assert times[-1] < 5.0, times


def test_r95_a_uri_after_a_padded_label_is_read_linearly() -> None:
    def make(n: int) -> str:
        return "Note" + " " * n + "https://example.test/a"

    # Before R95: 5.5 / 22.0 / 87.8 ms at 1,024 / 2,048 / 4,096.
    times = _linear(tf._field_spans, make, (1024, 2048, 4096))
    assert times[-1] < 2.0, times


def test_r95_many_uris_on_a_line_are_read_linearly() -> None:
    def make(n: int) -> str:
        return " ".join(["https://example.test/a"] * n)

    # Before R95: 64.7 / 243.5 / 946.6 ms at 1,024 / 2,048 / 4,096.
    times = _linear(tf._field_spans, make, (1024, 2048, 4096))
    assert times[-1] < 60.0, times
    assert len(tf.iter_uri_spans(make(64))) == 64


@pytest.mark.parametrize("closer", [")", ".", ":", "'", '"'])
def test_r95_a_uri_before_many_closers_is_read_linearly(closer: str) -> None:
    def make(n: int) -> str:
        return "https://x.test/" + closer * n + "end"

    times = _linear(tf.iter_uri_spans, make, (1024, 2048, 4096))
    assert times[-1] < 5.0, times


@pytest.mark.parametrize("space", [" ", " "])
def test_r95_a_bullet_before_padding_is_read_linearly(space: str) -> None:
    def make(n: int) -> str:
        return "- " + space * n + "x"

    # Before R95: 16.2 / 66.9 / 317.3 ms at 1,024 / 2,048 / 4,096, the
    # space a sign's dash may hold parted between its two runs.
    times = _linear(tf.value_below, make, (1024, 2048, 4096))
    assert times[-1] < 15.0, times
    assert tf.value_below("- " + space * 8 + "x") == (10, 11)
    assert tf.value_below("- $ 5") == (0, 5)


# -- the readers read every other text as before ----------------------------


@pytest.mark.parametrize(
    ("line", "spans"),
    [
        ("Ref: https://a.test/P, Link: https://b.test/Q,", [(5, 21), (29, 46)]),
        ("Phase: Done, Ref: https://r.test/K,", [(18, 35)]),
        ("Status: Ready | Ref: https://a.test/P,", [(21, 38)]),
        ("Ships Monday; see https://a.test/P,", [(18, 34)]),
        ("Ref: urn:example:A,; Stage: Ready", [(5, 19)]),
        ("https://a.test/P; https://b.test/Q;", [(0, 16), (18, 34)]),
        ("- Link: https://a.test/P;", [(8, 25)]),
        ("Ref\turn:demo:Z,", [(4, 15)]),
        ("  \tNote\thttps://a.test/x,", [(8, 25)]),
        ("https://a.test/wiki/Item_(draft))", [(0, 32)]),
        ("see https://a.test/?op=.", [(4, 24)]),
    ],
)
def test_r95_whole_value_uris_read_as_before(
    line: str, spans: list[tuple[int, int]]
) -> None:
    assert tf.iter_uri_spans(line) == spans


@pytest.mark.parametrize(
    ("part", "field", "tab"),
    [
        (" \tNote\t: x", ((0, 10), {"label": "Note", "value": "x"}),
         ((0, 10), {"label": " ", "value": "Note\t: x"})),
        ("-  : x", ((0, 6), {"label": " ", "value": "x"}), None),
        ("   : x", ((0, 6), {"label": " ", "value": "x"}), None),
        ("- -\tx", None, ((0, 5), {"label": "- -", "value": "x"})),
        (" -\t", None, ((0, 3), {"label": " -", "value": ""})),
        ("- \tNote", None, ((0, 7), {"label": "- ", "value": "Note"})),
        ("Note\t: x", ((0, 8), {"label": "Note", "value": "x"}), None),
        ("\t\tNote\tx", None, ((0, 8), {"label": "Note", "value": "x"})),
        ("1.\tNote\tx", None, ((0, 9), {"label": "Note", "value": "x"})),
    ],
)  # fmt: skip
def test_r95_fields_read_as_before(part: str, field: Any, tab: Any) -> None:
    for pattern, want in ((tf.FIELD_PART, field), (tf.TAB_FIELD, tab)):
        m = pattern.match(part)
        assert (m and (m.span(), m.groupdict())) == want


@pytest.mark.parametrize(
    ("head", "label"),
    [
        ("", False),
        ("  ", False),
        ("- ", False),
        ("Ref: ", True),
        ("- Link: ", True),
        ("Ref\t", True),
        ("-\t", False),
        ("Note ", None),
        ("Ref: x ", None),
    ],
)
def test_r95_a_uri_head_reads_as_before(head: str, label: bool | None) -> None:
    m = tf._VALUE_HEAD.fullmatch(head)
    assert (None if m is None else bool(m["label"] or m["tab"])) is label
