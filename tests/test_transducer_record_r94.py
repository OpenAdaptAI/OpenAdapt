"""A flush record below a bare history heading is a record of its own, so
is one after a value on its line, a text whose only fields history holds
holds no record, dividers aside, stacked history headings grow one list,
and a label padded with spaces is read once (Codex R94).

``ID: A | Ref: Beta | Mode: Active`` then ``History:`` then a flush ``ID: B
| Ref: Beta | Zone: Copper7`` is two records, as under an inline header
(R93). ``2025 | ID: B | ...`` below ``... | History:`` starts ``B``, never
the header's value. ``History:`` then ``  ID: A``, and ``---`` beside an
archived row, leave no record. ``Note: x | History:`` stacked ``n`` times
materializes ``O(n)`` heading references. And ``| Note`` padded with ``n``
spaces before no separator is parted in ``O(n)``.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import FrameType
from typing import Any

import pytest
from test_transducer_record_r87 import _all_paths
from test_transducer_record_r92 import _read_back, _rejects

from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt

NS = (32, 64, 128)

# -- P1 #1: a flush record below a bare history heading is its own ----------

BARE = "ID: A | Ref: Beta | Mode: Active\nHistory:\nID: B | Ref: Beta | Zone: Copper7"


def test_r94_a_flush_record_below_a_bare_history_heading_is_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Before R94: strict, whole, screen, read back and cold all True and
    # VERIFIED, ``ID: B`` archived and ``A``'s Mode and ``B``'s Zone one.
    _rejects(monkeypatch, tmp_path, BARE)
    assert len(tf.current_records(BARE)) == 2
    rows, found, _places, _blocks = tf._records(BARE)
    assert 2 not in tf._archived(BARE, rows, found)


@pytest.mark.parametrize(
    "text",
    [
        'History:\n{"ID":"Y"}\nID: B | Ref: Beta',
        "ID: A | Ref: Beta\nHistory:\n  ID: Y | Ref: Beta\nID: B | Ref: Beta",
    ],
    ids=["flush-json", "indented-record"],
)
def test_r94_a_bare_history_heading_still_holds_its_rows(text: str) -> None:
    rows, found, _places, _blocks = tf._records(text)
    assert rows.index(next(r for r in rows if "Y" in r)) in tf._archived(
        text, rows, found
    )


# -- P1 #2: a record after a value on its line is its own -------------------

MIXED = (
    "ID: A | Ref: Beta | Mode: Active | History:\n"
    "2025 | ID: B | Ref: Beta | Zone: Copper7"
)


def test_r94_a_record_after_a_value_on_its_line_is_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Before R94: the line read as the header's value (``2025``), ``ID: B``
    # with it, ``Zone`` live on ``A``: every path True and VERIFIED.
    _rejects(monkeypatch, tmp_path, MIXED)
    assert len(tf.current_records(MIXED)) == 2


def test_r94_a_value_line_holds_no_field() -> None:
    assert tf._value_line("2025")
    assert tf._value_line("2025 | archived")
    assert tf._value_line('{"ID": "Y"}')
    assert not tf._value_line("2025 | ID: B | Zone: Copper7")
    assert not tf._value_line("ID: B")


# -- P2 #3: a text whose only fields history holds holds no record ----------


@pytest.mark.parametrize(
    "text",
    [
        "History:\n  ID: A",
        '---\nHistory:\n  {"ID":"A"}',
        'History:\n  {"ID":"A"}\n---',
        '---\nHistory:\n  {"ID":"A"}\n  {"ID":"B"}',
    ],
    ids=["text-row", "divider-above", "divider-below", "divider-two"],
)
def test_r94_a_text_history_holds_whole_holds_no_record(text: str) -> None:
    # Before R94: ``[text]`` and ``[(text,)]``, ``_control_ids`` accepting.
    assert tf.current_records(text) == []
    assert tf.current_record_parts(text) == []
    assert rt._control_ids([], text, [], "") is None
    assert _read_back(text) == [False, False]
    assert not any(_all_paths(f"r94-archived-{abs(hash(text))}", text))


@pytest.mark.parametrize("text", ["", "---", "Mode: Active", "Mode: Active\n---"])
def test_r94_a_text_showing_no_history_is_still_read_whole(text: str) -> None:
    assert tf.current_records(text) == [text]
    assert tf.current_record_parts(text) == [(text,)]


# -- P2 #4: stacked history headings grow one list --------------------------


def _stacked(n: int) -> str:
    return "Note: x | History:\n" * n + '  {"ID":"X"}\n' * n + '{"ID":"A"}'


def _materialized(text: str) -> int:
    """Every list ``_headings`` binds to ``stack``, by its largest length:
    the heading references built while stacking, each list once."""
    seen: dict[int, tuple[list[int], int]] = {}
    code = tf._headings.__code__

    def local(frame: FrameType, event: str, _arg: Any) -> Any:
        stack = frame.f_locals.get("stack")
        if isinstance(stack, list):
            kept = seen.get(id(stack))
            seen[id(stack)] = (stack, max(len(stack), kept[1] if kept else 0))
        return local

    def trace(frame: FrameType, event: str, _arg: Any) -> Any:
        return local if frame.f_code is code else None

    rows = text.split("\n")
    found = tf._records(text)[1]
    prev = sys.gettrace()
    sys.settrace(trace)
    try:
        tf._headings(rows, found)
    finally:
        sys.settrace(prev)
    return sum(size for _stack, size in seen.values())


def test_r94_stacked_history_headings_grow_one_list() -> None:
    counts = [_materialized(_stacked(n)) for n in NS]
    # Before R94: 465 / 1,953 / 8,001 references copied, ``n * (n - 1) / 2``.
    assert all(c <= 2 * n for c, n in zip(counts, NS)), counts
    text = _stacked(3)
    heads = tf._headings(text.split("\n"), tf._records(text)[1])[0]
    assert sorted(heads[3]) == [0, 1, 2]


# -- P2 #5: a label padded with spaces is read once -------------------------


def _ms(line: str) -> float:
    best = float("inf")
    for _ in range(7):
        start = time.perf_counter()
        tf._field_spans(line)
        best = min(best, time.perf_counter() - start)
    return best * 1000


@pytest.mark.parametrize(
    "head",
    ["URL: https://example.test/a | Note", "URL: https://example.test/a"],
    ids=["label", "uri"],
)
def test_r94_a_padded_label_is_parted_linearly(head: str) -> None:
    times = [_ms(head + " " * n + "end") for n in (512, 1024, 2048)]
    # Before R94, ``| Note``: 1.7 / 7.2 / 28.7 ms, 122 ms at 4,096.
    assert all(b / a <= 3.0 for a, b in zip(times, times[1:])), times
    assert _ms(head + " " * 4096 + "end") < 2.0
    line = head + " " * 8 + "end"
    assert tf._field_spans(line) == [(0, len(line))]


@pytest.mark.parametrize(
    ("line", "fields"),
    [
        ("Tag: A | Note   : x", ["Tag: A", "Note   : x"]),
        ("Tag: A | Note \t : x", ["Tag: A", "Note \t : x"]),
        ("Tag: A | Note : x", ["Tag: A", "Note : x"]),
        ('Tag: A | " Dose  " : 9', ["Tag: A", '" Dose  " : 9']),
        ('Tag: A | "Dose\t": 9', ["Tag: A", '"Dose\t": 9']),
        ('Notes: a | "see" x": 9', ["Notes: a", '"see" x": 9']),
        ("Tag: A | #  : 9", ["Tag: A", "#  : 9"]),
        ("Tag: A | Previous Ref  \tN7", ["Tag: A", "Previous Ref  \tN7"]),
        ('Tag: A | "Dose"  \t9', ["Tag: A", '"Dose"  \t9']),
        ("Tag: A | Ref\t: N7", ["Tag: A", "Ref\t: N7"]),
        ("Notes: a | b", ["Notes: a | b"]),
        ("Notes: a | b   c", ["Notes: a | b   c"]),
        ("Tag: A, Dose  = 5", ["Tag: A", "Dose  = 5"]),
    ],
)
def test_r94_labels_with_space_before_their_separator_still_part(
    line: str, fields: list[str]
) -> None:
    assert tf.split_fields(line) == fields
