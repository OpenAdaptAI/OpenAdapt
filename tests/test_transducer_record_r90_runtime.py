"""No value a screen shows holding a reader mark ever stands for a pin, a
WAL member or write logged in no shape it should be (``null`` in its place
too) leaves its commit unverified, and a legacy field logged again and
again stands against each write once (Codex R90, runtime).

``{"Memo": "Beta\\u0000B"}`` beside ``Mode`` and ``Zone`` shows no record
pinned ``Beta``: never parted at the mark into the pin (:func:`~openadapt.
transducer_v3_runtime._pins_in`). ``"field_writes": null``, a write whose
``value`` is ``null`` or whose ``in_form`` is ``[]``, or a
``submit_control`` logged as ``null`` restores nothing verified after a
restart, never the writes erased or one left out of every check
(:func:`~openadapt.transducer_v3_runtime._wal_write_known`). And ``[null,
"#form", "Pending"]`` logged ``n`` times beside ``n`` writes restores
markers linear in them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _Agent
from test_transducer_record_r75 import _views
from test_transducer_record_r80 import _ratios
from test_transducer_record_r87_runtime import _two_commits
from test_transducer_record_r89_runtime import (
    FIELDS,
    MODE_ZONE,
    TWO,
    _cold_memo,
    _saved,
)

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import SagaCommitRecord, SagaState, SimplexTransducer

# -- P1 #2: a shown value holding a reader mark never supplies a pin ---------

MARKS = ["\x00", "\x01", "\x02"]


def _pinned_memo(mark: str, shape: str) -> str:
    if shape == "plain":
        return f"Memo: Beta{mark}B | Mode: Active | Zone: Copper7"
    shown = json.dumps({"Memo": f"Beta{mark}B", "Mode": "Active", "Zone": "Copper7"})
    # As a screen may show it, escaped (``\\u0000``) or not.
    return shown if shape == "escaped" else shown.replace(f"\\u000{ord(mark)}", mark)


@pytest.mark.parametrize("shape", ["escaped", "raw", "plain"])
@pytest.mark.parametrize("mark", MARKS)
def test_r90_a_marked_value_never_supplies_the_pin(
    tmp_path: Path, mark: str, shape: str
) -> None:
    text = _pinned_memo(mark, shape)
    name = f"r90-pin-{ord(mark)}-{shape}"
    assert not rt._shows_pins(text, {"ref": "Beta"})
    assert not _views(f"{name}-screen", [text], "screen", MODE_ZONE, FIELDS)
    # Before R90: True, ``Beta`` read off ``Memo``'s marked value.
    assert not _views(f"{name}-read-back", [text], "read_back", MODE_ZONE, FIELDS)
    assert _cold_memo(tmp_path, f"{name}-cold", text) == "COMPLETED_UNVERIFIED"


def test_r90_an_unmarked_value_still_shows_the_pin() -> None:
    assert rt._shows_pins('{"Memo": "Beta", "Mode": "Active"}', {"ref": "Beta"})
    assert rt._pins_in("Ref: Beta\x00B", {"ref": "Beta"}) == (frozenset(), True)
    assert rt._pins_in("Ref: Beta", {"ref": "Beta"}) == (frozenset({"ref"}), False)


# -- P1 #3 and #4: a WAL member or write in no shape fails closed ------------

MISSING_ZONE = "ID: A | Ref: Beta | Mode: Active"


def _writes(edit: Any) -> Any:
    return _saved(lambda d: {**d, "field_writes": [edit(w) for w in d["field_writes"]]})


def test_r90_a_wal_missing_a_saved_write_stays_unverified(tmp_path: Path) -> None:
    got = _two_commits(tmp_path, MISSING_ZONE, _saved(lambda d: d))
    assert got == ("COMPLETED_UNVERIFIED",) * 2


@pytest.mark.parametrize(
    "edit",
    [
        _saved(lambda d: {**d, "field_writes": None}),
        _writes(lambda w: {**w, "value": None}),
        _writes(lambda w: {**w, "value": 5}),
        _writes(lambda w: {k: v for k, v in w.items() if k != "value"}),
        _writes(lambda w: {**w, "in_form": []}),
        _writes(lambda w: {**w, "in_form": 0}),
        _writes(lambda w: {**w, "in_form": None}),
        _writes(lambda w: {**w, "off_record": "no"}),
        _writes(lambda w: {**w, "selector": None}),
        _writes(lambda w: {**w, "label": ["Zone"]}),
        _writes(lambda w: {**w, "container": 0}),
        _writes(lambda w: {**w, "executed_seq": "2"}),
        _saved(lambda d: {**d, "submit_control": None}),
        _saved(lambda d: {**d, "write_records": None}),
        _saved(lambda d: {**d, "contradicted_writes": None}),
        _saved(lambda d: {**d, "reopened_fields": None}),
    ],
    ids=[
        "field-writes-null",
        "value-null",
        "value-int",
        "value-missing",
        "in-form-list",
        "in-form-zero",
        "in-form-null",
        "off-record-text",
        "selector-null",
        "label-list",
        "container-int",
        "seq-text",
        "submit-control-null",
        "write-records-null",
        "contradicted-writes-null",
        "reopened-fields-null",
    ],
)
def test_r90_a_wal_member_in_no_shape_never_verifies_cold(
    tmp_path: Path, edit: Any
) -> None:
    # Before R90: cold VERIFIED for ``field_writes: null``, ``value: null``
    # and ``in_form: []``, the saved writes erased or left out.
    got = _two_commits(tmp_path, MISSING_ZONE, edit)
    assert got == ("COMPLETED_UNVERIFIED",) * 2


@pytest.mark.parametrize(
    "edit",
    [
        _saved(lambda d: {**d, "field_writes": None}),
        _writes(lambda w: {**w, "value": None}),
        _writes(lambda w: {**w, "in_form": []}),
    ],
    ids=["field-writes-null", "value-null", "in-form-list"],
)
def test_r90_a_wal_member_in_no_shape_never_verifies_a_shown_write(
    tmp_path: Path, edit: Any
) -> None:
    # Every write shown, still unverified cold: which values it saved is
    # not known.
    assert _two_commits(tmp_path, TWO, edit) == ("VERIFIED", "COMPLETED_UNVERIFIED")


def test_r90_a_wal_write_is_known_by_its_shape() -> None:
    ok = {"field_key": "input|zone", "value": "North7"}
    assert rt._wal_write_known(ok)  # an older writer's row
    assert rt._wal_write_known({**ok, "in_form": False, "executed_seq": 0})
    assert rt._wal_write_known({**ok, "value": "", "label": "", "selector": ""})
    for bad in (
        {**ok, "value": None},
        {"field_key": "input|zone"},
        {**ok, "in_form": []},
        {**ok, "seen": 1},
        {**ok, "dom_id": None},
        {**ok, "executed_seq": True},
        {**ok, "field_key": " "},
        ["input|zone", "North7"],
    ):
        assert not rt._wal_write_known(bad), bad


# -- P2 #7: a legacy field logged again and again stands once ----------------


def _restored_markers(n: int) -> int:
    """``n`` named writes in ``#form`` restored beside ``[null, "#form",
    "Pending"]`` logged ``n`` times: the markers restored."""
    name = f"r90-legacy-{n}"
    fws = [
        {"field_key": f"input|f{i}", "value": f"V{i}", "selector": f"#f{i}",
         "container": "#form", "label": f"F{i}", "named": True}
        for i in range(n)
    ]  # fmt: skip
    summary = {
        "field_writes": fws,
        "executed_seq": 1,
        "reopened_fields": [[None, "#form", "Pending"]] * n,
    }
    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", name)
    state.saga_commits = [
        SagaCommitRecord("r", name, 1, SagaState.PENDING_EFFECT, summary)
    ]
    state.loaded_from_cold_wal = True
    ep = tr._v3.ep(state)
    tr._v3._restore_writes(state, ep)
    assert all(w.contradicted for w in ep.writes)
    return len(ep.reopened_fields)


def test_r90_a_legacy_field_logged_many_times_restores_linear_markers() -> None:
    counts = [_restored_markers(n) for n in (16, 32, 64)]
    # Before R90: 512 / 2,048 / 8,192, each copy standing against every
    # write again.
    assert all(r <= 2.1 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, (16, 32, 64))), counts
