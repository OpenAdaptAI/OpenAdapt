"""A history heading holding a populated field after its header is one, as
a whole text reads it; a bare history heading stacked many times is held
once; and a note in a later field's label never copies the line before it
(Codex R90).

``  History: | Note: archived`` over ``    {"ID": "Y"}`` under ``{"ID":
"A"}`` heads history as ``  History:`` alone does (:func:`~openadapt.
transducer_fields.current_fields` cuts the line at its header): ``  Mode:
Active`` below it stays ``A``'s, never ``B``'s, split or whole, live or
after a restart. ``History:`` stacked ``n`` times over ``n`` archived rows
holds each row by headings linear in them. And ``Mode<tab>`` repeated ``n``
times before ``Notes (type): x`` reads no slice of the line for a field
whose note opened before it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_transducer_record_r78 import _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r84 import OBLIGATIONS
from test_transducer_record_r87 import _all_paths, _whole
from test_transducer_record_r89 import JSON_A, PLAIN_A, _stacked
from test_transducer_record_r89_runtime import _cold_memo

from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt

NS = (32, 64, 128)

# -- P1 #1: a populated field after a history header heads history ----------

NOTED = "History: | Note: archived"
JSON_NOTED = JSON_A.replace("History:", NOTED)
PLAIN_NOTED = PLAIN_A.replace("History:", NOTED)


@pytest.mark.parametrize("text", [JSON_NOTED, PLAIN_NOTED], ids=["json", "plain"])
def test_r90_a_noted_history_header_keeps_the_live_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    # Before R90: [True, True, True], ``Mode: Active`` past ``History: |
    # Note: archived`` read by ``B`` too; the plain one split True, whole
    # False.
    assert _all_paths(f"r90-noted-{len(text)}", text) == [False] * 3
    assert not _whole(text)
    _reads_as_whole(monkeypatch, text)
    assert _cold_memo(tmp_path, f"r90-noted-cold-{len(text)}", text) == (
        "COMPLETED_UNVERIFIED"
    )


@pytest.mark.parametrize("text", [JSON_NOTED, PLAIN_NOTED], ids=["json", "plain"])
def test_r90_the_live_record_keeps_its_own_field_under_a_noted_header(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    own = text.replace("Ref: Beta", "Ref: Beta | Zone: Copper7", 1).replace(
        '"Ref":"Beta"}\n  History', '"Ref":"Beta","Zone":"Copper7"}\n  History'
    )
    assert _all_paths(f"r90-noted-own-{len(own)}", own) == [True] * 3
    assert _whole(own)
    _reads_as_whole(monkeypatch, own)


def test_r90_a_noted_history_header_holds_its_block() -> None:
    assert tf._opens_block(NOTED)
    assert tf._opens_block("Note: x | History:")
    assert tf._opens_block("Ref:")
    assert not tf._opens_block("Note: archived | Ref: Beta")
    assert not tf._opens_block('{"History": ""}')
    rows, found, _places, blocks = tf._records(JSON_NOTED)
    heads, _owned = tf._headings(rows, found)
    y = rows.index('    {"ID":"Y"}')
    assert heads[y] == [rows.index("  " + NOTED)]
    assert blocks[0] == [rows.index("  Mode: Active")]
    # As the whole text reads it: the header goes with its block, ``Note``
    # and ``Mode`` both history.
    assert tf.current_fields(NOTED + "\n  Mode: Active").strip() == ""


# -- P2 #5: a bare history heading stacked many times is held once ----------


def _held_by(n: int) -> int:
    rows, found, _places, _blocks = tf._records(_stacked(n))
    return sum(map(len, tf._headings(rows, found)[0].values()))


def test_r90_stacked_bare_headings_are_held_linearly() -> None:
    counts = [_held_by(n) for n in NS]
    # Before R90: 1,024 / 4,096 / 16,384, the whole chain copied into each
    # archived row's headings.
    assert all(r <= 2.1 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, NS)), counts
    assert not _strict(_stacked(4), OBLIGATIONS)


def test_r90_a_stacked_heading_goes_with_the_one_below_it() -> None:
    rows = ["History:", "History:", '  {"ID":"X"}', '  {"ID":"Y"}', '{"ID":"A"}']
    found = tf._records("\n".join(rows))[1]
    heads, _owned = tf._headings(rows, found)
    assert sorted(heads[2]) == [0, 1]  # the first row holds the stack
    assert heads[3] == [1]
    # Every record under it gone, the stack goes with it: no bare
    # ``History:`` left to take ``A`` as what it holds.
    texts = tf.json_records("\n".join(rows))
    assert texts[-1].strip() == '{"ID":"A"}', texts
    # One holding a line of its own stays its own heading.
    nested = ["History:", "  History:", '    {"ID":"X"}', '{"ID":"A"}']
    heads = tf._headings(nested, tf._records("\n".join(nested))[1])[0]
    assert heads[2] == [1, 0]


# -- P2 #6: a note opened before a field never copies the line --------------


class _Flat(str):
    """A line as :func:`~openadapt.transducer_fields.flat_parens` shows it,
    counting each character a slice of it copies."""

    seen = [0]

    def __getitem__(self, key: Any) -> str:
        got = str.__getitem__(self, key)
        if isinstance(key, slice):
            _Flat.seen[0] += len(got)
        return got


def _copied(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    flat = tf.flat_parens
    monkeypatch.setattr(tf, "flat_parens", lambda t: _Flat(flat(t)))
    _Flat.seen[0] = 0
    line = " | ".join(["Mode\t"] * n + ["Notes (type): x"])
    assert rt._field_values(line, "Mode") == [""] * n
    return _Flat.seen[0]


def test_r90_a_tab_field_before_a_noted_label_copies_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_copied(monkeypatch, n) for n in NS]
    # Before R90: 4,672 / 17,536 / 67,840 characters, ``flat[at:-1]`` the
    # rest of the line for each field outside any note.
    assert all(c <= 64 for c in counts), counts


def test_r90_a_note_in_a_label_still_holds_its_separator() -> None:
    assert tf.split_fields("Dose (Order (Billing; Type: A)) Reference: Wrong") == [
        "Dose (Order (Billing; Type: A)) Reference: Wrong"
    ]
    assert len(tf.split_fields("Reaction: :(; Ref: urn:demo:AX)")) == 2
    assert tf.split_fields("Mode\t | Notes (type): x") == ["Mode\t", "Notes (type): x"]
