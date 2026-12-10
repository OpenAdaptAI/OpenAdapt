"""The fields before an inline history header are the record's whose block
the line sits in past any row nested in it, an archived heading stays under
the history heading around it, a label cut back to no value keeps its
barrier once a record goes, a tab parts a label as a colon does, an
ordinary heading hides no history heading's fields, and archived headings
are read once (Codex R88).

``  History:`` then ``    {"ID": "Y"}`` under ``{"ID": "A"}`` leaves ``
Mode: Active | History:`` below it ``A``'s, never ``B``'s. ``History:``
over ``  Audit log:`` then ``  Mode: Active | Zone: Copper7 | History:``
keeps both writes history apart as whole. ``Mode: | History:`` keeps ``Mode:
\\x00`` on the record kept once an archived record goes. ``Mode<tab> |
History:`` and ``Note: x | Ref<tab>`` read as ``Mode: | History:`` and
``Note: x | Ref:``. ``Details:`` over a record and its inline history
keeps the record's ``Mode: Active``. And a padded history heading is
tested once, never again for each archived row below it.
"""

from __future__ import annotations

import pytest
from test_transducer_record_r78 import _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r84 import OBLIGATIONS
from test_transducer_record_r87 import (
    LIVE,
    NESTED,
    OWNED,
    SWEPT,
    _all_paths,
    _subheaded,
    _whole,
)

from openadapt import transducer_fields as tf

# -- P1 #1: an archived row nested in a record keeps its next field the owner's

NESTED_ROW = OWNED.replace(
    "  Mode: Active | History:", '  History:\n    {"ID":"Y"}\n  Mode: Active | History:'
)


@pytest.mark.parametrize(
    "text", [NESTED_ROW, "Details:\n" + NESTED_ROW.replace("\n", "\n  ")],
    ids=["top", "under-details"],
)  # fmt: skip
def test_r88_an_archived_row_leaves_the_next_field_the_owner_s(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R88: [True, True, True], ``Mode: Active`` read by ``B``, the
    # record right above it archived ``Y``.
    assert _all_paths(f"r88-nested-row-{len(text)}", text) == [False] * 3
    assert not _whole(text)
    _reads_as_whole(monkeypatch, text)


def test_r88_an_owner_reads_its_field_past_a_nested_row() -> None:
    rows = NESTED_ROW.split("\n")
    owners = tf._owners(rows, tf._records(NESTED_ROW)[1])
    assert owners[rows.index("  Mode: Active | History:")] == 0  # ``A``'s


# -- P1 #2: a stacked heading stays under the history heading around it ------

STACKED = NESTED.replace("History:\n", "History:\n  Audit log:\n", 1) + LIVE


def test_r88_a_stacked_heading_keeps_archived_writes_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R88: [True, False, False], ``Audit log:`` and the inline
    # history line read apart at one indent, the outer ``History:`` gone.
    assert _all_paths("r88-stacked", STACKED) == [False] * 3
    assert not _whole(STACKED)
    _reads_as_whole(monkeypatch, STACKED)
    for parts in tf.json_record_parts(STACKED):
        for part in parts:
            if "Mode: Active | Zone" in part:
                assert part.startswith("History:"), part


# -- P1 #3: a sub-entity gone keeps a cut label's barrier --------------------

BARRED = SWEPT.replace("ID: Old", '{"ID":"X"}').replace(
    "\nZone: Copper7", '\n{"ID":"B","Zone":"Copper7","Owner":{"ID":"C"}}'
)


def test_r88_a_record_gone_keeps_a_cut_label_s_barrier() -> None:
    assert tf.current_fields(BARRED).split("\n")[1] == "Mode: " + tf.FIELD_BARRIER
    # Before R88: [False, False, True], ``Mode: | History:`` gone with the
    # archived row, ``Active`` read back alone.
    assert _all_paths("r88-barred", BARRED) == [False] * 3
    rows, found, places, blocks = tf._records(BARRED)
    kept = {at for at in places if '"B"' in rows[at[0]] and not at[1]}
    pinned = tf._alone(rows, found, kept, blocks)
    assert "Mode: " + tf.FIELD_BARRIER in pinned.split("\n"), pinned


# -- P1 #4 / P2 #9: a tab parts a label as a colon does ----------------------

TAB_CUT = "Mode\t | History:\n  old\nRef: Beta | Mode: Active | Zone: Copper7"
TAB_ROW = (
    "Note: x | Ref\t\n  Beta | ID: A | Mode: Active | Zone: Copper7\n  Beta | ID: B"
)


@pytest.mark.parametrize(
    ("text", "verified"), [(TAB_CUT, False), (TAB_ROW, True)], ids=["cut", "row"]
)
@pytest.mark.parametrize("sep", ["\t", ":"])
def test_r88_a_tab_parts_a_label_as_a_colon_does(
    monkeypatch: pytest.MonkeyPatch, text: str, verified: bool, sep: str
) -> None:
    text = text.replace("Mode\t", f"Mode{sep}").replace("Ref\t", f"Ref{sep}")
    # Before R88: strict True on ``Mode<tab> | History:`` and False on
    # ``Ref<tab>``, the tab trimmed off.
    assert _all_paths(f"r88-tab-{len(text)}-{ord(sep)}", text) == [verified] * 3
    assert _whole(text) is verified
    _reads_as_whole(monkeypatch, text)


def test_r88_a_trim_keeps_a_label_s_tab() -> None:
    assert tf._live_prefix("Mode\t | History:", in_place=True) == "Mode\t\x00"
    assert tf._live_prefix("Mode: | History:", in_place=True) == "Mode: \x00"
    assert tf._trimmed("Ref\t  ") == "Ref\t"
    assert tf._trimmed("Ref:" + " " * 9) == "Ref:"
    assert tf._trimmed("Ref " + "\t" * 9) == "Ref\t"


# -- P2 #8: an ordinary heading hides no history heading's fields ------------

OWN_ZONE = (
    '{"ID":"A","Ref":"Beta","Zone":"Copper7"}\n  Mode: Active | History:\n'
    '    {"ID":"X"}\n{"ID":"B","Ref":"Beta"}'
)


@pytest.mark.parametrize(
    "text",
    [
        OWN_ZONE,
        "Details:\n  " + OWN_ZONE.replace("\n", "\n  "),
        "Details:\n  "
        + OWN_ZONE.replace("\n", "\n  ").replace(' | History:\n      {"ID":"X"}', ""),
    ],
    ids=["top", "under-details", "no-history"],
)
def test_r88_an_ordinary_heading_keeps_the_owner_s_field(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R88: [False, False, False] under ``Details:``, ``Mode:
    # Active`` dropped with the outermost heading read alone.
    assert _all_paths(f"r88-details-{len(text)}", text) == [True] * 3
    assert _whole(text)
    _reads_as_whole(monkeypatch, text)


# -- P2 #10: a padded history heading is tested once -------------------------


def _header_chars(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    chars = [0]
    real = tf._is_header

    def counted(row: str) -> bool:
        chars[0] += len(row)
        return real(row)

    monkeypatch.setattr(tf, "_is_header", counted)
    try:
        tf.json_record_parts(_subheaded(n))
    finally:
        monkeypatch.undo()
    return chars[0]


def test_r88_a_padded_history_heading_is_tested_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_header_chars(monkeypatch, n) for n in (32, 64, 128)]
    # Before R88: 17,216 / 67,200 / 265,472 characters stripped, the heading
    # stripped again for each archived row.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= len(_subheaded(n)) for c, n in zip(counts, (32, 64, 128)))
    assert not _strict(_subheaded(4), OBLIGATIONS)


def test_r88_a_header_alone_is_read_as_before() -> None:
    assert tf._is_header("  History:   ")
    assert not tf._is_header("Note: x | History:")
