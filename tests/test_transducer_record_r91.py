"""A record's line heading history inline holds its block as a heading
alone does; an empty history heading over another heading holds nothing
unless that one heads history too; an annotated history heading stacked
many times is held once; and a note's separators never copy the label
before it again (Codex R91).

``ID: A | Ref: Beta | History: | Note: archived`` over ``    {"ID": "Y"}``
holds that row as history, so it never ends ``A``'s block: ``Mode:
Active`` below stays ``A``'s, never ``B``'s, split or whole, live or after
a restart. ``History:`` over ``Details:`` gives no row under ``Details:``
a heading the others lack. ``History: | Note: archived`` stacked ``n``
times holds each row by headings linear in them. And ``X (; Type: a ...)
Dose: x`` reads ``X`` once, however many breaks the note holds.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_transducer_record_r78 import _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r84 import OBLIGATIONS
from test_transducer_record_r87 import _all_paths, _whole
from test_transducer_record_r89 import _stacked
from test_transducer_record_r89_runtime import _cold_memo
from test_transducer_record_r90 import _Flat

from openadapt import transducer_fields as tf

NS = (32, 64, 128)

# -- P1 #1: a record's line heading history inline holds its block ----------

INLINE = (
    'ID: A | Ref: Beta | History: | Note: archived\n    {"ID":"Y"}\n'
    "Mode: Active\nID: B | Ref: Beta | Zone: Copper7"
)
INLINE_CASES = [
    INLINE,
    INLINE.replace('{"ID":"Y"}', "ID: Y"),
    INLINE.replace('{"ID":"Y"}', "Ref: Old"),
    INLINE.replace('{"ID":"Y"}', "ID: Y | Ref: Beta | Mode: Active | Zone: Copper7"),
    INLINE.replace("History: | Note: archived", "History:"),
]
INLINE_IDS = ["json", "plain-id", "plain-ref", "plain-full", "bare"]


@pytest.mark.parametrize("text", INLINE_CASES, ids=INLINE_IDS)
def test_r91_a_record_s_inline_history_never_ends_its_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    # Before R91: [True, True, True] and VERIFIED cold, the archived row
    # ending ``A``'s block and ``Mode: Active`` left to ``B``.
    assert _all_paths(f"r91-inline-{len(text)}", text) == [False] * 3
    assert not _whole(text)
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"r91-inline-cold-{len(text)}", text) == (
        "COMPLETED_UNVERIFIED"
    )


@pytest.mark.parametrize(
    "text",
    [
        INLINE.replace("ID: A | Ref: Beta |", "ID: A | Ref: Beta | Zone: Copper7 |"),
        INLINE.replace("Mode: Active\n", "").replace(
            "Zone: Copper7", "Mode: Active | Zone: Copper7"
        ),
    ],
    ids=["a-owns-both", "b-owns-both"],
)
def test_r91_each_record_keeps_its_own_fields_beside_inline_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    assert _all_paths(f"r91-inline-own-{len(text)}", text) == [True] * 3
    assert _whole(text)
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"r91-inline-own-cold-{len(text)}", text) == (
        "VERIFIED"
    )


def test_r91_a_record_s_inline_history_holds_the_row_below_it() -> None:
    rows, found, _places, blocks = tf._records(INLINE)
    heads, _owned = tf._headings(rows, found)
    assert heads[1] == [0]  # ``{"ID":"Y"}`` is history the record heads
    assert blocks[0] == [rows.index("Mode: Active")]
    # ``B`` reads neither ``A``'s line nor its field.
    texts = tf.json_records(INLINE)
    assert texts[-1].strip() == "ID: B | Ref: Beta | Zone: Copper7", texts


# -- P2 #4: sibling rows under one heading read alike -----------------------

ROW_A = '  {"Ref":"Beta","ID":"A","Mode":"Active","Zone":"Copper7"}'
ROW_B = '  {"Ref":"Beta","ID":"B"}'


@pytest.mark.parametrize(
    "rows", [[ROW_A, ROW_B], [ROW_B, ROW_A]], ids=["a-first", "b-first"]
)
def test_r91_an_empty_history_heading_over_details_holds_no_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[str]
) -> None:
    text = "History:\nDetails:\n" + "\n".join(rows)
    name = f"r91-details-{rows[0] == ROW_A}"
    # Before R91: strict False with ``A`` first, ``A`` alone given the
    # empty ``History:`` heading.
    assert _all_paths(name, text) == [True] * 3
    assert _whole(text)
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"{name}-cold", text) == "VERIFIED"
    found = tf._records(text)[1]
    heads = tf._headings(text.split("\n"), found)[0]
    assert heads[2] == heads[3] == [1]


def test_r91_stacked_history_headings_still_go_together() -> None:
    rows = ["History:", "Audit log:", '  {"ID":"X"}', '{"ID":"A"}']
    heads = tf._headings(rows, tf._records("\n".join(rows))[1])[0]
    assert sorted(heads[2]) == [0, 1]
    assert tf.json_records("\n".join(rows))[-1].strip() == '{"ID":"A"}'


# -- P2 #5: an annotated history heading stacked many times is held once ----


def _held_by(n: int) -> int:
    rows, found, _places, _blocks = tf._records(
        _stacked(n).replace("History:", "History: | Note: archived")
    )
    return sum(map(len, tf._headings(rows, found)[0].values()))


def test_r91_stacked_annotated_headings_are_held_linearly() -> None:
    counts = [_held_by(n) for n in NS]
    # Before R91: 1,024 / 4,096 / 16,384, the stack compacted only when
    # bare.
    assert all(r <= 2.1 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, NS)), counts
    noted = _stacked(4).replace("History:", "History: | Note: archived")
    assert not _strict(noted, OBLIGATIONS)


# -- P2 #6: a note's separators read the label before it once ---------------


def _copied(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    flat = tf.flat_parens
    monkeypatch.setattr(tf, "flat_parens", lambda t: _Flat(flat(t)))
    _Flat.seen[0] = 0
    line = "X" * n + " (" + "; Type: a" * n + ") Dose: x"
    assert tf._field_spans(line) == [(0, len(line))]
    return _Flat.seen[0]


def test_r91_a_note_s_separators_copy_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_copied(monkeypatch, n) for n in NS]
    # Before R91: 1,056 / 4,160 / 16,512 characters, ``flat[at:o]`` for
    # each ``;`` the note holds.
    assert all(c <= 64 for c in counts), counts


def test_r91_a_note_still_parts_as_before() -> None:
    assert len(tf.split_fields("Dose: 5 (a; Type: b) | Ref: Beta")) == 3
    assert tf.split_fields("Note (test: A) (inner; Dose: 9) Text: x") == [
        "Note (test: A) (inner; Dose: 9) Text: x"
    ]
    assert len(tf.split_fields("Label (a) (b; c: 1) | Mode: x (y; z: 2)")) == 3
    assert tf.split_fields("-\tNote (test: A) (inner; Dose: 9) Text: x") == [
        "-\tNote (test: A) (inner; Dose: 9) Text: x"
    ]
