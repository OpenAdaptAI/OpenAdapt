"""An archived row at a record's indent never ends its block, a history
heading with fields before its header holds nothing over a heading that
heads none, no text whose every record history holds reads as one record,
and a line's URIs are each read once as it is parted (Codex R92).

``ID: A | Ref: Beta | History: | Note: archived`` over ``{"ID":"Y"}`` at
its own indent holds that row as history, as :func:`~openadapt.
transducer_fields.current_fields` reads it, so ``Mode: Active`` below stays
``A``'s, never ``B``'s. ``Note: x | History:`` over ``Details:`` gives no
row under ``Details:`` a history heading, ``Note: x`` a field of the text,
so two sibling rows never read back as one record. And ``URL: https://...``
``n`` times reads its URIs ``O(n)`` times, never at every break.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_transducer_fresh_view import _r69_run
from test_transducer_record_r75 import FIELDS, MODE_ZONE
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r87 import _all_paths, _whole
from test_transducer_record_r89_runtime import _cold_memo
from test_transducer_record_r91 import INLINE, INLINE_CASES, INLINE_IDS

from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt

NS = (32, 64, 128)


def _read_back(text: str) -> list[bool]:
    """Mode and Zone written, then ``text`` read back: each write's flag."""
    tr, state, _t = _r69_run(f"r92-read-back-{abs(hash(text))}", MODE_ZONE, FIELDS)
    tr._v3.mark_read_back(state, text)
    return [w.read_back for w in tr._v3.ep(state).writes]


def _rejects(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    assert _all_paths(f"r92-{abs(hash(text))}", text) == [False] * 3
    assert not _whole(text)
    assert _read_back(text) == [False, False]
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"r92-cold-{abs(hash(text))}", text) == (
        "COMPLETED_UNVERIFIED"
    )


def _verifies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    assert _all_paths(f"r92-own-{abs(hash(text))}", text) == [True] * 3
    assert _whole(text)
    assert _read_back(text) == [True, True]
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"r92-own-cold-{abs(hash(text))}", text) == ("VERIFIED")


# -- P1 #1: an archived row at the record's indent never ends its block -----

#: Each R91 row at the record's indent, but ``ID: Y | Ref: Beta | Mode:
#: Active | Zone: Copper7``: flush, it starts a field of its own, no value
#: of the header, a live record holding both writes.
FLUSH = [
    t.replace("\n    ", "\n")
    for t, i in zip(INLINE_CASES, INLINE_IDS)
    if i != "plain-full"
]
FLUSH_IDS = [i for i in INLINE_IDS if i != "plain-full"]
#: The same row under a history heading in the record's block.
UNDER = [
    'ID: A | Ref: Beta\nHistory:\n{"ID":"Y"}\nMode: Active\n'
    "ID: B | Ref: Beta | Zone: Copper7",
    'ID: A | Ref: Beta\nNote: x | History:\n{"ID":"Y"}\nMode: Active\n'
    "ID: B | Ref: Beta | Zone: Copper7",
]


@pytest.mark.parametrize(
    "text",
    FLUSH + UNDER,
    ids=[f"flush-{i}" for i in FLUSH_IDS] + ["under-bare", "under-noted"],
)
def test_r92_an_archived_row_at_the_record_s_indent_never_ends_its_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    # Before R92: [True, True, True] and VERIFIED cold for ``{"ID":"Y"}``,
    # the row ending ``A``'s block and ``Mode: Active`` left to ``B``.
    _rejects(monkeypatch, tmp_path, text)


def test_r92_the_flush_row_is_held_as_current_fields_reads_it() -> None:
    text = INLINE.replace("\n    ", "\n")
    assert '{"ID":"Y"}' not in tf.without_history_fields(tf.current_fields(text))
    rows, found, _places, blocks = tf._records(text)
    assert tf._headings(rows, found)[0][1] == [0]
    assert blocks[0] == [rows.index("Mode: Active")]
    assert tf._owners(rows, found)[rows.index("Mode: Active")] == 0
    assert tf.json_records(text)[-1].strip() == "ID: B | Ref: Beta | Zone: Copper7"
    # A record starting a field of its own is no value of the header: live.
    plain = INLINE.replace('    {"ID":"Y"}', "ID: Y | Ref: Old")
    rows, found, _places, _blocks = tf._records(plain)
    assert 1 not in tf._headings(rows, found)[0]


@pytest.mark.parametrize(
    "text",
    [
        FLUSH[0].replace("ID: A | Ref: Beta |", "ID: A | Ref: Beta | Zone: Copper7 |"),
        FLUSH[0]
        .replace("Mode: Active\n", "")
        .replace("Zone: Copper7", "Mode: Active | Zone: Copper7"),
    ],
    ids=["a-owns-both", "b-owns-both"],
)
def test_r92_each_record_keeps_its_own_fields_beside_a_flush_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    _verifies(monkeypatch, tmp_path, text)


# -- P1 #2: fields before a header hold nothing over another heading --------

ROW_A = '  {"Ref":"Beta","ID":"A","Mode":"Active"}'
ROW_B = '  {"Ref":"Beta","ID":"B","Zone":"Copper7"}'
BOTH_A = '  {"Ref":"Beta","ID":"A","Mode":"Active","Zone":"Copper7"}'
BARE_B = '  {"Ref":"Beta","ID":"B"}'
NOTED = "Note: x | History:\nDetails:\n"


@pytest.mark.parametrize(
    "rows", [[ROW_A, ROW_B], [ROW_B, ROW_A]], ids=["a-first", "b-first"]
)
def test_r92_a_noted_history_heading_over_details_never_joins_siblings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[str]
) -> None:
    text = NOTED + "\n".join(rows)
    # Before R92: ``mark_read_back`` [True, True], both rows archived under
    # ``Note: x | History:`` and the whole text read as one record.
    _rejects(monkeypatch, tmp_path, text)
    assert len(tf.current_record_parts(text)) == 2
    heads = tf._headings(text.split("\n"), tf._records(text)[1])[0]
    assert heads[2] == heads[3] == [1]
    assert "Note: x" in tf.without_history_fields(tf.current_fields(text))


@pytest.mark.parametrize(
    "rows", [[BOTH_A, BARE_B], [BARE_B, BOTH_A]], ids=["a-first", "b-first"]
)
def test_r92_one_record_under_a_noted_history_heading_still_verifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[str]
) -> None:
    # Before R92: strict False and COMPLETED_UNVERIFIED cold.
    _verifies(monkeypatch, tmp_path, NOTED + "\n".join(rows))


def test_r92_a_noted_history_heading_still_stacks_over_history() -> None:
    rows = ["Note: x | History:", "Audit log:", '  {"ID":"X"}', '{"ID":"A"}']
    heads = tf._headings(rows, tf._records("\n".join(rows))[1])[0]
    assert sorted(heads[2]) == [0, 1]


def test_r92_no_text_whose_every_record_is_history_reads_as_one() -> None:
    text = "History:\n" + "\n".join([ROW_A, ROW_B])
    # Before R92: ``[(text,)]``, both archived rows read as one record.
    assert tf.current_record_parts(text) == []
    assert tf.current_records(text) == []
    assert _read_back(text) == [False, False]
    assert not any(_all_paths("r92-all-history", text))
    # One left is the text whole, as ever.
    one = "History:\n" + ROW_B + "\n" + BOTH_A.strip()
    assert tf.current_record_parts(one) == [(one,)]


def test_r92_no_record_left_stands_no_write() -> None:
    text = "History:\n" + "\n".join([ROW_A, ROW_B])
    assert rt._on_one_record([], text, [], "") is None


# -- P2 #6: a line's URIs are each read once as it is parted ----------------


class _Spans(list):  # type: ignore[type-arg]
    """A line's URI spans, counting each one read."""

    seen = [0]

    def __iter__(self):  # type: ignore[no-untyped-def]
        for span in list.__iter__(self):
            _Spans.seen[0] += 1
            yield span

    def __getitem__(self, key):  # type: ignore[no-untyped-def]
        _Spans.seen[0] += 1
        return list.__getitem__(self, key)


_URI_SPANS = tf.uri_spans


def _visits(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    monkeypatch.setattr(tf, "uri_spans", lambda t: _Spans(_URI_SPANS(t)))
    _Spans.seen[0] = 0
    line = " | ".join(["URL: https://example.test/a"] * n)
    assert len(tf._field_spans(line)) == n
    return _Spans.seen[0]


def test_r92_a_line_s_uris_are_read_linearly(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [_visits(monkeypatch, n) for n in NS]
    # Before R92: 992 / 4,032 / 16,256, every URI read at every break.
    assert all(c <= 2 * n for c, n in zip(counts, NS)), counts
    assert all(r <= 2.1 for r in _ratios(counts)), counts


def test_r92_a_break_inside_a_uri_still_parts_nothing() -> None:
    assert tf.split_fields("Notes: Open https://example.test/item;version=2") == [
        "Notes: Open https://example.test/item;version=2"
    ]
    line = "A: https://a.test/x;y=1 | B: urn:demo:AX;b | C: 3"
    assert len(tf.split_fields(line)) == 3
