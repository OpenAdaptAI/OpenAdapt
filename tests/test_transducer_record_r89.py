"""A record history holds nested in a live record's block never ends it, a
listed heading stays under the history heading around it, every history
heading stacked at its own indent keeps its fields before the header, and a
bare history header stacked many times is one part (Codex R89).

``  History:`` then ``    {"ID": "Y"}`` under ``ID: A | Ref: Beta`` or
``{"ID": "A"}`` leaves ``  Mode: Active`` below it ``A``'s, never ``B``'s.
``History:`` over ``- Audit log:`` then ``- Mode: Active | Zone: Copper7 |
History:`` keeps both writes history apart as whole. ``History:`` over
``Mode: | History:`` keeps ``Mode: \\x00`` once an archived record goes, and
``  History:`` over ``  Mode: Active | History:`` keeps ``Mode: Active``.
And ``History:`` stacked ``n`` times over ``n`` archived rows reads as parts
linear in them.
"""

from __future__ import annotations

import pytest
from test_transducer_record_r78 import _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r84 import OBLIGATIONS
from test_transducer_record_r87 import _all_paths, _whole
from test_transducer_record_r88 import BARRED, NESTED_ROW, OWN_ZONE, STACKED

from openadapt import transducer_fields as tf

# -- P1 #1: an archived record nested in a live one never ends its block ------

PLAIN_A = NESTED_ROW.replace('{"ID":"A","Ref":"Beta"}', "ID: A | Ref: Beta")
JSON_A = NESTED_ROW.replace(
    '  Mode: Active | History:\n    {"ID":"X"}', "  Mode: Active"
)
PLAIN_BOTH = JSON_A.replace('{"ID":"A","Ref":"Beta"}', "ID: A | Ref: Beta")


@pytest.mark.parametrize(
    "text",
    [PLAIN_A, JSON_A, PLAIN_BOTH, "Details:\n  " + JSON_A.replace("\n", "\n  ")],
    ids=["plain-inline", "json-plain-field", "plain-plain-field", "under-details"],
)
def test_r89_an_archived_record_never_ends_the_live_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R89: [True, True, True], ``Mode: Active`` past the archived
    # ``Y`` left to ``B`` as no record's.
    assert _all_paths(f"r89-nested-{len(text)}-{text[:2]}", text) == [False] * 3
    assert not _whole(text)
    _reads_as_whole(monkeypatch, text)


@pytest.mark.parametrize("text", [PLAIN_A, JSON_A, PLAIN_BOTH])
def test_r89_the_live_record_keeps_its_own_field(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    own = text.replace("Ref: Beta", "Ref: Beta | Zone: Copper7", 1).replace(
        '"Ref":"Beta"}\n  History', '"Ref":"Beta","Zone":"Copper7"}\n  History'
    )
    assert _all_paths(f"r89-own-{len(own)}-{own[:2]}", own) == [True] * 3
    assert _whole(own)
    _reads_as_whole(monkeypatch, own)


def test_r89_a_block_runs_past_a_nested_archived_record() -> None:
    rows, found, _places, blocks = tf._records(JSON_A)
    mode = rows.index("  Mode: Active")
    assert blocks[0] == [mode]  # ``A``'s, never the archived ``Y`` itself
    rows, found, _places, blocks = tf._records(PLAIN_BOTH)
    assert blocks[0] == [rows.index("  Mode: Active")]
    rows = PLAIN_A.split("\n")
    owners = tf._owners(rows, tf._records(PLAIN_A)[1])
    assert owners[rows.index("  Mode: Active | History:")] == 0
    # One at the record's indent never ends it either (R92): ``Mode:
    # Active`` below the archived ``Y`` is ``A``'s, never left to ``B``.
    top = 'ID: A | Ref: Beta\nHistory:\n{"ID":"Y"}\nMode: Active\nID: B | Zone: Copper7'
    assert tf._records(top)[3].get(0) == [3]


def test_r89_live_ends_are_read_in_one_pass() -> None:
    rows = ["{}", "  History:", "    {}", "      {}", "  {}", "{}"]
    past = {2, 3}
    assert tf._live_ends(rows, [0, 2, 3, 4, 5], past) == [4, 4, 4, 5, 6]


# -- P1 #2: a listed heading stays under the history heading around it --------

LISTED = STACKED.replace("  Audit log:", "- Audit log:").replace("  Mode:", "- Mode:")


def test_r89_a_listed_heading_keeps_archived_writes_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R89: [True, False, False], ``- Mode:`` read under ``- Audit
    # log:`` with the outer ``History:`` popped at its indent.
    assert _all_paths("r89-listed", LISTED) == [False] * 3
    assert not _whole(LISTED)
    _reads_as_whole(monkeypatch, LISTED)
    for parts in tf.json_record_parts(LISTED):
        for part in parts:
            if "Mode: Active | Zone" in part:
                assert part.startswith("History:"), part


def test_r89_a_list_item_nests_as_the_whole_text_reads_it() -> None:
    assert tf._nests((0, False), (0, True))  # ``History:`` over ``- x:``
    assert not tf._nests((0, True), (0, True))  # items side by side
    assert not tf._nests((0, False), (0, False))
    assert tf._nests((0, True), (2, False))
    assert tf._line_place("  - Mode:") == (2, True)


# -- P1 #3: every history heading stacked at its own indent keeps its fields --

STACKED_CUT = BARRED.replace("Mode: | History:", "History:\nMode: | History:")
STACKED_OWN = OWN_ZONE.replace("  Mode:", "  History:\n  Mode:")


def test_r89_a_stacked_history_heading_keeps_a_cut_label_s_barrier() -> None:
    now = tf.current_fields(STACKED_CUT).split("\n")
    assert now[2] == "Mode: " + tf.FIELD_BARRIER
    # Before R89: [False, False, True], ``History:`` above read alone and
    # the barrier gone with the archived row, ``Active`` read back alone.
    assert _all_paths("r89-stacked-cut", STACKED_CUT) == [False] * 3
    rows, found, places, blocks = tf._records(STACKED_CUT)
    kept = {at for at in places if '"B"' in rows[at[0]] and not at[1]}
    pinned = tf._alone(rows, found, kept, blocks)
    assert "Mode: " + tf.FIELD_BARRIER in pinned.split("\n"), pinned


@pytest.mark.parametrize(
    "text",
    [STACKED_OWN, "Details:\n  " + STACKED_OWN.replace("\n", "\n  ")],
    ids=["top", "under-details"],
)
def test_r89_a_stacked_history_heading_keeps_a_populated_field(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R89: [False, False, False], ``Mode: Active`` dropped with the
    # first heading read alone.
    assert _all_paths(f"r89-stacked-own-{len(text)}", text) == [True] * 3
    assert _whole(text)
    _reads_as_whole(monkeypatch, text)


def test_r89_a_history_heading_inside_another_is_history_whole() -> None:
    rows = ["History:", "  Mode: Active | History:", '    {"ID":"X"}']
    assert tf._history_tops(rows, {2: [1, 0]}) == {0}
    rows = ["History:", "- Mode: Active | History:", '    {"ID":"X"}']
    assert tf._history_tops(rows, {2: [1, 0]}) == {0}
    rows = ["History:", "Mode: Active | History:", '  {"ID":"X"}']
    assert tf._history_tops(rows, {2: [1, 0]}) == {0, 1}


# -- P2 #10: a bare history header stacked many times is one part -------------


def _stacked(n: int) -> str:
    return "History:\n" * n + '  {"ID":"X"}\n' * n + '{"ID":"A"}\n{"ID":"B"}'


def test_r89_stacked_bare_headers_read_in_linear_parts() -> None:
    counts = [sum(map(len, tf.json_record_parts(_stacked(n)))) for n in (32, 64, 128)]
    # Before R89: 1,060 / 4,164 / 16,516 parts, every header a part of
    # each archived row.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= 3 * n for c, n in zip(counts, (32, 64, 128))), counts
    assert not _strict(_stacked(4), OBLIGATIONS)


def test_r89_a_bare_header_holding_a_line_keeps_its_part() -> None:
    text = 'History:\nHistory:\nHistory:\n  Mode: Active\n  {"ID":"X"}\n' + (
        'Ref: Beta\n{"ID":"A"}\n{"ID":"B","Zone":"Copper7"}'
    )
    # The empty headers one part, the one holding a line its own, under it.
    assert tf.json_record_parts(text)[0][1:] == ("History:", "History:\n  Mode: Active")
    assert not _strict(text, OBLIGATIONS)
