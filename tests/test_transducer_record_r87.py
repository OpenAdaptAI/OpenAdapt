"""The fields before an inline history header are the record's whose block
the line sits in, nothing inside a history block is ever current, a label
left with no value takes no line after an archived block nor drops the
fields before it, a sub-entity gone keeps them, and record parts share the
labels they copy (Codex R87).

``  Mode: Active | History:`` indented under ``{"ID": "A"}`` is ``A``'s,
never ``B``'s below the block. ``History:`` over ``  Mode: Active | Zone:
Copper7 | History:``, or ``History: | Ref:`` over ``  Details:`` then
``    Mode: Active``, keeps both writes history, read apart as whole. ``Mode:
| History:`` cut back once its block goes shows ``Mode`` with no value,
never ``Active`` after the block, while ``Mode: Active | Note: | History:``
keeps ``Mode: Active``, and so does that line when a sub-entity below is
gone. And a label or history header copied into each record's part is
copied without the space after it.
"""

from __future__ import annotations

import pytest
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r83 import _json_parts_chars
from test_transducer_record_r84 import OBLIGATIONS

from openadapt import transducer_fields as tf
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)


def _whole(text: str) -> bool:
    obs = [CompiledFieldObligation(*o) for o in OBLIGATIONS]
    return any(
        diff_readback_against_obligations(obs, t).all_verified
        for t in tf.json_records(text)
    )


def _all_paths(name: str, text: str) -> list[bool]:
    return [
        _strict(text, OBLIGATIONS),
        _views(f"{name}-screen", [text], "screen"),
        _views(f"{name}-read-back", [text], "read_back"),
    ]


# -- P1 #1: fields before inline history are the owning record's -------------

OWNED = (
    '{"ID":"A","Ref":"Beta"}\n  Mode: Active | History:\n    {"ID":"X"}\n'
    '{"ID":"B","Ref":"Beta","Zone":"Copper7"}'
)


@pytest.mark.parametrize(
    "text",
    [OWNED, OWNED.replace(' | History:\n    {"ID":"X"}', "")],
    ids=["inline-history", "no-history"],
)
def test_r87_fields_before_inline_history_stay_the_owners(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R87: [True, True, True] with the history block, ``Mode:
    # Active`` read by ``B`` too.
    assert _all_paths(f"r87-owned-{len(text)}", text) == [False] * 3
    assert not _whole(text)
    _reads_as_whole(monkeypatch, text)


def test_r87_the_owner_reads_its_fields_before_inline_history() -> None:
    parts = tf.json_record_parts(OWNED)
    assert "Mode: Active" not in parts[0][0]  # no record shares it
    assert any("Mode: Active" in p for p in parts[0][1:])  # ``A``'s own
    assert all("Mode: Active" not in p for p in parts[2])  # never ``B``'s
    # One no record holds is every record's still (R86).
    top = (
        'Mode: Active | History:\n  {"ID":"X"}\nRef: Beta\n{"ID":"B","Zone":"Copper7"}'
    )
    assert _strict(top, OBLIGATIONS)


# -- P1 #2: nothing inside a history block is ever current -------------------

LIVE = 'Ref: Beta\n{"ID":"A","Mode":"Active"}\n{"ID":"B","Zone":"Copper7"}'
NESTED = 'History:\n  Mode: Active | Zone: Copper7 | History:\n    {"ID":"X"}\n'
REBUILT = (
    'History: | Ref:\n  Details:\n    Mode: Active | Zone: Copper7\n    {"ID":"X"}\n'
)


@pytest.mark.parametrize("head", [NESTED, REBUILT], ids=["nested", "rebuilt"])
def test_r87_an_archived_heading_never_supplies_a_write(
    monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    text = head + LIVE
    assert not _whole(text)
    # Before R87: [True, False, False], split read apart from whole.
    assert _all_paths(f"r87-archived-{len(head)}", text) == [False] * 3
    _reads_as_whole(monkeypatch, text)


def test_r87_an_archived_heading_keeps_its_header_alone() -> None:
    assert tf._history_label("  History: | Ref:   ") == "  History:"
    assert tf._history_label("Note: x | History:" + " " * 9) == "History:"
    parts = tf.json_record_parts(REBUILT + LIVE)
    assert all("Ref:\n" not in p for p in parts[0])


# -- P1 #3: a label left with no value takes no line after the block ---------

SWEPT = "Ref: Beta\nMode: | History:\nAudit log:\n  ID: Old\nActive\nZone: Copper7"


@pytest.mark.parametrize(
    "text",
    [SWEPT, SWEPT.replace("Audit log:\n", "")],
    ids=["stacked", "own-block"],
)
def test_r87_a_cut_label_takes_no_value_after_the_block(text: str) -> None:
    # Before R87: [True, True, True] stacked, ``Mode:`` left to take
    # ``Active``.
    assert _all_paths(f"r87-swept-{len(text)}", text) == [False] * 3
    now = tf.current_fields(text)
    assert now.split("\n")[1] == "Mode: " + tf.FIELD_BARRIER, now
    assert tf.current_fields(now) == now


def test_r87_a_populated_field_before_a_cut_header_stays() -> None:
    stacked = "Note: x | History:\nAudit log:\n  ID: Old\n" + FINAL
    assert tf.current_fields(stacked).split("\n") == ["Note: x", "", "", FINAL]
    assert tf._live_prefix("Mode: Active | Note: | History:") == "Mode: Active"
    assert tf._live_prefix("Mode: | History:") == ""
    assert tf._live_prefix("Mode: | History:", in_place=True) == "Mode: \x00"
    assert tf._live_prefix("Note: x") == "Note: x"


# -- P2 #7: a trailing empty label drops no populated field ------------------

TRAILING = (
    'Ref: Beta\nMode: Active | Note: | History:\n  {"ID":"X"}\n'
    '{"ID":"B","Zone":"Copper7"}'
)


def test_r87_a_trailing_empty_label_keeps_the_fields_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R87: [False, True, True], ``Mode: Active`` dropped with
    # ``Note:``.
    assert _all_paths("r87-trailing", TRAILING) == [True] * 3
    assert all("Note:" not in parts[0] for parts in tf.json_record_parts(TRAILING))
    _reads_as_whole(monkeypatch, TRAILING)


# -- P2 #8: a sub-entity gone keeps the fields before inline history ---------

OWNER = (
    'Mode: Active | History:\n  {"ID":"X"}\nRef: Beta\n'
    '{"ID":"B","Zone":"Copper7","Owner":{"ID":"C"}}'
)


@pytest.mark.parametrize(
    "text", [OWNER, OWNER.replace(',"Owner":{"ID":"C"}', "")], ids=["owner", "none"]
)
def test_r87_a_sub_entity_gone_keeps_the_heading_s_fields(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Before R87: [True, False, False] with ``Owner``, the heading blanked
    # whole as the sub-entity went.
    assert _all_paths(f"r87-owner-{len(text)}", text) == [True] * 3
    assert "Mode: Active" in tf.without_sub_entities(text)
    _reads_as_whole(monkeypatch, text)


# -- P2 #9: a label copied into each part is copied without its padding ------


def _siblings(n: int) -> str:
    rows = [f"  Beta | ID: {i}" for i in range(n)]
    return "\n".join(["Note: x | Ref:" + " " * (16 * n), *rows])


def _subheaded(n: int) -> str:
    lines = ["Note: x | History:" + " " * (16 * n)]
    for i in range(n):
        lines += [f"  Section{i}:", f'    {{"ID":"H{i}","Ref":"Beta"}}']
    return "\n".join([*lines, '{"ID":"A"}', '{"ID":"B"}'])


@pytest.mark.parametrize("make", [_siblings, _subheaded], ids=["siblings", "archived"])
def test_r87_a_padded_label_is_never_copied_per_part(make: object) -> None:
    assert callable(make)
    counts = [_json_parts_chars(make(n)) for n in (32, 64, 128)]
    # Before R87: 17,060 / 66,884 / 264,864 (siblings), 17,634 / 68,002 /
    # 267,070 (archived) distinct-string characters.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(make(128)), counts
    assert not _strict(_subheaded(4), OBLIGATIONS)
