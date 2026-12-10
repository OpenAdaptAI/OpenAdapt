"""Each record apart, each row's identity whole, one owner per value (Codex R72).

A screen of several explicitly identified records, whatever their rendering
(JSON rows, plain rows, plain blocks headed by an ``ID:`` line, or a mix), is
read one record at a time. A write confirmed on a screen of several rows keeps
each row's identity whole, as candidates, so a later screen of a record no
row showed never confirms another write beside it, and the order rows come in
never decides which one. What the WAL keeps of those identities is a salted
digest, never a value the screen showed.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    R69_MODE_ZONE,
    R70_STATUS_PROMPT,
    _Agent,
    _claim,
    _input,
    _r44_ok,
    _r69_run,
    _r69_view,
    _task,
)
from test_transducer_record_identity import _form, _plan

from openadapt.simplex_transducer import (
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import json_records, record_ids
from openadapt.transducer_v3_runtime import _key_digest
from openadapt.transducer_write_intents import compile_write_obligations

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
MODE = [FIELDS[0]]


def _both(name: str, text: str, prompt: str = MODE_ZONE) -> tuple[bool, bool]:
    """Whether the evaluator and the runtime each verify ``text``."""
    tr, state, task = _r69_run(name, prompt, FIELDS)
    _r69_view(tr, task, text)
    return _r44_ok(compile_write_obligations(prompt), text), (
        _claim(tr, state) == "VERIFIED"
    )


def _two_views(
    name: str, first: str, second: str, via: str, reopened: Any = ()
) -> bool:
    tr, state, task = _r69_run(name, MODE_ZONE, FIELDS)
    if via == "screen":
        _r69_view(tr, task, first, list(reopened))
        _r69_view(tr, task, second)
        return _claim(tr, state) == "VERIFIED"
    tr._v3.mark_read_back(state, first)
    tr._v3.mark_read_back(state, second)
    return all(w.read_back for w in tr._v3.ep(state).writes if not w.superseded)


# -- 1: every explicitly identified record is a record of its own -------------


MIXED = 'ID: A | Ref: Beta | Mode: Active\n{"ID":"B","Ref":"Beta","Zone":"Copper7"}'
BLOCKS = "ID: A\nRef: Beta\nMode: Active\n\nID: B\nRef: Beta\nZone: Copper7"
BLOCKS_BELOW = "ID:\nA\nRef: Beta\nMode: Active\nID:\nB\nRef: Beta\nZone: Copper7"


@pytest.mark.parametrize("text", [MIXED, BLOCKS, BLOCKS_BELOW])
def test_r72_mixed_and_multiline_records_never_prove_each_other(text: str) -> None:
    assert len(json_records(text)) == 2
    assert _both(f"r72-split-{len(text)}", text) == (False, False)


@pytest.mark.parametrize(
    "text",
    [
        'ID: A | Ref: Beta | Mode: Active | Zone: Copper7\n{"ID":"B","Ref":"Beta"}',
        "ID: A\nRef: Beta\nMode: Active\nZone: Copper7\n\nID: B\nRef: Beta",
    ],
)
def test_r72_one_record_holding_both_still_verifies(text: str) -> None:
    assert _both(f"r72-whole-{len(text)}", text) == (True, True)


def test_r72_a_shared_header_stays_every_record_s() -> None:
    # ``Ref: Beta`` names no record apart from another: it is every one's.
    text = 'Ref: Beta\n{"ID":"A","Mode":"Active"}\n{"ID":"B","Zone":"Copper7"}'
    texts = json_records(text)
    assert len(texts) == 2 and all("Ref: Beta" in t for t in texts)


# -- 2: one confirmed value never meets two writes by value -------------------


@pytest.mark.parametrize("saved", ["Workflow Status", "Comment"])
def test_r72_one_confirmed_value_never_meets_two_writes(saved: str) -> None:
    text = f"Ref: Beta\n{saved}: Active"
    assert not _r44_ok(compile_write_obligations(R70_STATUS_PROMPT), text)
    tr, state, task = _r69_run(
        f"r72-fallback-{saved}", R70_STATUS_PROMPT, [("#s", saved, "Active")]
    )
    _r69_view(tr, task, text)
    assert _claim(tr, state) != "VERIFIED"
    assert not tr.wal.is_commit_verified("r", f"r72-fallback-{saved}", 1)


def test_r72_one_write_asked_for_is_still_met_by_value() -> None:
    one = "Open the record with Ref 'Beta' and set Billing Status to 'Active'. Save it."
    tr, state, task = _r69_run("r72-fallback-one", one, [("#s", "Comment", "Active")])
    _r69_view(tr, task, "Ref: Beta\nComment: Active")
    assert _claim(tr, state) == "VERIFIED"


# -- 3 and 6: each row's identity whole, whichever order rows come in ---------


PAIRS = '{"ID":"A","Key":"X","Ref":"Beta"}\n{"ID":"B","Key":"Y","Ref":"Beta"}'


@pytest.mark.parametrize(
    ("row", "verified"),
    [(("A", "X"), True), (("B", "Y"), True), (("A", "Y"), False), (("D", "Z"), False)],
)
def test_r72_a_reopened_control_keeps_each_row_s_identity_whole(
    row: tuple[str, str], verified: bool
) -> None:
    i, k = row
    second = f'{{"ID":"{i}","Key":"{k}","Ref":"Beta","Zone":"Copper7"}}'
    got = _two_views(f"r72-pairs-{i}{k}", PAIRS, second, "screen", MODE)
    assert got is verified


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r72_an_ambiguous_first_view_never_depends_on_row_order(
    order: tuple[str, str], via: str
) -> None:
    first = "\n".join(f'{{"ID":"{i}","Ref":"Beta","Mode":"Active"}}' for i in order)
    second = '{"ID":"A","Ref":"Beta","Zone":"Copper7"}'
    assert _two_views(f"r72-order-{via}-{order}", first, second, via)
    other = '{"ID":"D","Ref":"Beta","Zone":"Copper7"}'
    assert not _two_views(f"r72-order-d-{via}-{order}", first, other, via)


def test_r72_a_partial_read_back_joins_each_candidate() -> None:
    tr, state, _task_ = _r69_run("r72-partial", MODE_ZONE, FIELDS)
    tr._v3.mark_read_back(state, PAIRS.replace('"Beta"', '"Beta","Mode":"Active"'))
    tr._v3.mark_read_back(state, "Ref: Beta | Mode: Active")
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    salt = tr._v3.ep(state).record_salt
    keys = {_key_digest(salt, k) for k in ("id", "key", "ref")}
    ((one, two),) = mode.record  # one view of both rows, joined by the second
    assert keys <= set(one) and keys <= set(two)
    tr._v3.mark_read_back(state, '{"ID":"A","Key":"Y","Ref":"Beta","Zone":"Copper7"}')
    (zone,) = [w for w in tr._v3.ep(state).writes if w.value == "Copper7"]
    assert not zone.read_back


# -- 4: a wrapper reads the same whatever sits beside it ----------------------


def test_r72_a_wrapper_beside_metadata_keeps_the_record_s_id() -> None:
    # The envelope's Ref is keyed apart from the record's own (R76).
    assert record_ids('{"Ref":"Beta","record":{"ID":"A","Mode":"Active"}}') == {
        "record.id": frozenset({"A"}),
        "@envelope.ref": frozenset({"Beta"}),
        "@primary.id": frozenset({"A"}),
    }
    # A sub-entity is a record of its own (R76), never a key of its parent's.
    owner = '{"ID":"A","Mode":"x","Owner":{"ID":"S"}}'
    assert [record_ids(t) for t in json_records(owner)] == [
        {"id": frozenset({"A"}), "@primary.id": frozenset({"A"})},
        {"owner.id": frozenset({"S"}), "@primary.id": frozenset({"S"})},
    ]


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r72_moving_a_shared_ref_out_of_json_never_hides_an_id(
    second: str, verified: bool, via: str
) -> None:
    got = _two_views(
        f"r72-wrap-{via}-{second}",
        '{"Ref":"Beta","record":{"ID":"A","Mode":"Active"}}',
        f'Ref: Beta\n{{"record":{{"ID":"{second}","Zone":"Copper7"}}}}',
        via,
    )
    assert got is verified


# -- 5: the WAL keeps no identity value a screen showed -----------------------


MRNS = '{"MRN":"SYNTH-701","Ref":"Beta"}\n{"MRN":"SYNTH-702","Ref":"Beta"}'
KEYED = (
    '{"MRN":"SYNTH-701","Key":"X","Ref":"Beta"}\n'
    '{"MRN":"SYNTH-702","Key":"Y","Ref":"Beta"}'
)


@pytest.mark.parametrize(
    ("rows", "final", "verified"),
    [
        (MRNS, '"MRN":"SYNTH-703"', False),
        (MRNS, '"MRN":"SYNTH-702"', True),
        # Each row's pair kept across a restart too, never each key alone.
        (KEYED, '"MRN":"SYNTH-702","Key":"Y"', True),
        (KEYED, '"MRN":"SYNTH-701","Key":"Y"', False),
        (KEYED, '"MRN":"SYNTH-703","Key":"Z"', False),
    ],
)
def test_r72_the_wal_keeps_no_screen_identity_value(
    tmp_path: Path, rows: str, final: str, verified: bool
) -> None:
    prompt = (
        "Open the record with Ref 'Beta' and set Mode to 'Active' and set Flag to"
        " 'Copper7'. Save it."
    )
    name = f"r72-wal-{verified}-{len(rows)}-{len(final)}"
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Ref: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    reopened = [
        _input("#m", "Mode", "Active", reopened=True),
        _input("#f", "Flag", "Copper7", reopened=True),
    ]
    live.act(_form(rows, *reopened), task)
    assert live.wal.is_commit_verified("r", name, 1)
    live.act(_form("Ref: Beta", _input("#z", "Zone")), task)
    state = live.get_state("r", name)
    on_disk = wal.read_text()
    assert "write_records" in on_disk
    assert "SYNTH-701" not in on_disk and "SYNTH-702" not in on_disk
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    text = f'{{{final},"Ref":"Beta","Zone":"North7"}}'
    live.act(_form(text), task)
    cold.act(_form(text), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal

    def zone(tr: SimplexTransducer, st: Any) -> bool:
        (w,) = [w for w in tr._v3.ep(st).writes if w.value == "North7"]
        return w.confirmed

    assert zone(live, state) is zone(cold, restored) is verified
    # The cold run compares by the salt the live one logged.
    assert cold._v3.ep(restored).record_salt == live._v3.ep(state).record_salt
    assert f'"write_record_salt": "{live._v3.ep(state).record_salt}"' in on_disk
    assert _claim(cold, restored) == _claim(live, state)
    for path in (wal, copy):
        assert "SYNTH-701" not in path.read_text()
        assert "SYNTH-702" not in path.read_text()


# -- 7: ``Was Balance`` is ``Balance``'s history, either way ------------------


@pytest.mark.parametrize(
    ("asked", "saved"), [("Was Balance", "Balance"), ("Balance", "Was Balance")]
)
def test_r72_was_parts_labels_both_ways(asked: str, saved: str) -> None:
    prompt = f"Open the record with Ref 'Beta' and set {asked} to 'Approved'. Save it."
    text = f"Ref: Beta\n{saved}: Approved"
    assert not _r44_ok(compile_write_obligations(prompt), text)
    tr, state, task = _r69_run(f"r72-was-{asked}", prompt, [("#b", saved, "Approved")])
    _r69_view(tr, task, text)
    assert _claim(tr, state) != "VERIFIED"


# -- 8: a quoted plain-text ID is the same ID as JSON's ----------------------


@pytest.mark.parametrize("plain", ['ID: "A"', "ID: 'A'", "ID: A"])
def test_r72_a_quoted_plain_id_reads_as_json_s(plain: str) -> None:
    want = {"id": frozenset({"A"}), "@primary.id": frozenset({"A"})}
    assert record_ids(plain) == record_ids('{"ID":"A"}') == want


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r72_a_quoted_plain_id_accepts_json_read_back(via: str) -> None:
    got = _two_views(
        f"r72-quoted-{via}",
        'ID: "A"\nRef: Beta\nMode: Active',
        '{"ID":"A","Ref":"Beta","Zone":"Copper7"}',
        via,
    )
    assert got


# -- 9: a divider between rows goes with the rows it parts -------------------


def _divided(n: int) -> int:
    return sum(
        len(t) for t in json_records("\n---\n".join(f'{{"ID":{i}}}' for i in range(n)))
    )


def test_r72_dividers_between_rows_project_in_linear_output() -> None:
    sizes = [_divided(n) for n in (500, 1000, 2000)]
    assert sizes[1] <= 2.2 * sizes[0] and sizes[2] <= 2.2 * sizes[1]
    assert sizes[2] < 40 * 2000
