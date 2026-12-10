"""One record's identity, one owner per field, history kept apart (Codex R71).

A save verifies only when every value asked for shows on one record, read the
same way whatever the rendering (JSON, nested JSON, ``ID:`` on its own line,
pipe rows), whichever order the rows come in, and the same after a cold
restart as in the running process. A shortened label proves a write only when
it is that write's alone, and a current field never proves a history one.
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

from openadapt.simplex_transducer import (
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import json_records, record_ids
from openadapt.transducer_v3_runtime import _identity_digest, _key_digest
from openadapt.transducer_write_intents import compile_write_obligations

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]


def _both(name: str, text: str, prompt: str = MODE_ZONE) -> tuple[bool, bool]:
    """Whether the evaluator and the runtime each verify ``text``, a screen
    of the record with Ref ``Beta`` after saving ``Mode`` and ``Zone``."""
    tr, state, task = _r69_run(name, prompt, FIELDS)
    _r69_view(tr, task, text)
    return _r44_ok(compile_write_obligations(prompt), text), (
        _claim(tr, state) == "VERIFIED"
    )


def _two_views(name: str, first: str, second: str, via: str) -> bool:
    tr, state, task = _r69_run(name, MODE_ZONE, FIELDS)
    if via == "screen":
        _r69_view(tr, task, first)
        _r69_view(tr, task, second)
        return _claim(tr, state) == "VERIFIED"
    tr._v3.mark_read_back(state, first)
    tr._v3.mark_read_back(state, second)
    return all(w.read_back for w in tr._v3.ep(state).writes if not w.superseded)


# -- 1: a cold restart keeps the record a verified write was confirmed on ----


def _plan(*fields: tuple[str, str, str]) -> dict[str, Any]:
    plan = {"fields": [{"selector": s, "name": lb, "value": v} for s, lb, v in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    return {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}


def _form(text: str, *inputs: dict[str, Any]) -> dict[str, Any]:
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    raw = {"dom_elements": [*inputs, save], "readback_text": text}
    return {"url": "https://app.test", "raw_observation": raw}


@pytest.mark.parametrize(
    ("final", "verified"),
    [
        ("ID: B | Ref: Beta | Mode: Active | Zone: North7", False),
        ("ID: A | Ref: Beta | Mode: Active | Zone: North7", True),
    ],
)
def test_r71_a_cold_restart_keeps_a_verified_write_s_record(
    tmp_path: Path, final: str, verified: bool
) -> None:
    prompt = (
        "Open the record with Ref 'Beta' and set Mode to 'Active' and set Flag to"
        " 'Copper7'. Save it."
    )
    name = f"r71-cold-{verified}"
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    first = _plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7"))
    live = SimplexTransducer(
        _Agent([first, {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Ref: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    assert live.wal.is_commit_verified("r", name, 1)  # both, on ID A
    live.act(_form("ID: A | Ref: Beta", _input("#z", "Zone")), task)
    state = live.get_state("r", name)
    assert state.next_commit_index == 3
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    # The fresh view the running process recorded is in its memory alone:
    # the cold copy is judged on the read-back as the screen shows it.
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    live.act(_form(final), task)
    cold.act(_form(final), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal

    def zone(tr: SimplexTransducer, st: Any) -> bool:
        (w,) = [w for w in tr._v3.ep(st).writes if w.value == "North7"]
        return w.confirmed

    assert zone(live, state) is zone(cold, restored) is verified
    assert [w.field_key for w in cold._v3.unseen_writes(restored)] == [
        w.field_key for w in live._v3.unseen_writes(state)
    ]
    assert (_claim(live, state) == "VERIFIED") is verified
    assert _claim(cold, restored) == _claim(live, state)


def test_r71_an_older_wal_without_write_records_still_restores() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _restored_records

    w = SavedWrite("input|mode", "Active", 1)
    assert _restored_records([w], [{"write_records": "junk"}, {}], "t") is None
    assert w.record == []
    # A salt and digests shaped as logged (R79: one shaped otherwise is
    # none this run computes, and fails closed).
    salt, d1, d2 = "5a" * 16, "d1" * 32, "d2" * 32
    row = [1, "input|mode", "", "", "", [{"id": [d1]}, {"id": [d2]}]]
    logged = {"write_records": [row], "write_record_salt": salt}
    assert _restored_records([w], [logged], "t") == salt
    key = _key_digest(salt, "id")  # the plain key a later WAL never logs
    assert w.record == [[{key: frozenset({d1})}, {key: frozenset({d2})}]]


# -- 2: a shortened label proves a write only when it is that one's alone ----


def test_r71_one_shortened_label_never_proves_two_writes() -> None:
    obs = compile_write_obligations(R70_STATUS_PROMPT)
    text = "Ref: Beta\nStatus: Active"
    assert not _r44_ok(obs, text)
    tr, state, task = _r69_run(
        "r71-status", R70_STATUS_PROMPT, [("#s", "Status", "Active")]
    )
    _r69_view(tr, task, text)
    assert _claim(tr, state) != "VERIFIED"
    # One write asked for: its shortened label is its own.
    one = "Open the record with Ref 'Beta' and set Billing Status to 'Active'. Save it."
    assert _r44_ok(compile_write_obligations(one), text)
    tr, state, task = _r69_run("r71-status-one", one, [("#s", "Status", "Active")])
    _r69_view(tr, task, text)
    assert _claim(tr, state) == "VERIFIED"


# -- 3: a dropped history heading takes the plain lines it holds -------------


R71_HISTORY = (
    'Ref: Beta\nHistory\n  Mode: Active\n  {"ID":"Old"}\n'
    '{"ID":"A","Mode":"Active"}\n{"ID":"B","Zone":"Copper7"}'
)


def test_r71_a_dropped_history_heading_takes_its_plain_children() -> None:
    texts = json_records(R71_HISTORY)
    assert len(texts) == 3
    old, a, b = texts
    assert "History" in old and "  Mode: Active" in old
    for t in (a, b):
        assert "History" not in t and "Mode: Active\n" not in t.split('{"ID"')[0]
    assert _both("r71-history", R71_HISTORY) == (False, False)


# -- 4: one record identity, however it is rendered --------------------------


def test_r71_an_id_on_the_line_below_its_label_is_an_identity() -> None:
    assert record_ids("ID:\nA\nRef: Beta") == {
        "id": frozenset({"A"}),
        "ref": frozenset({"Beta"}),
        "@primary.id": frozenset({"A"}),
        "@primary.ref": frozenset({"Beta"}),
    }


@pytest.mark.parametrize(("second", "verified"),
                         [("ID:\nB", False), ("ID:\nA", True)])  # fmt: skip
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r71_ids_on_their_own_lines_never_pool(
    second: str, verified: bool, via: str
) -> None:
    got = _two_views(
        f"r71-nl-{via}-{verified}",
        "ID:\nA\nRef: Beta\nMode: Active",
        f"{second}\nRef: Beta\nZone: Copper7",
        via,
    )
    assert got is verified


def test_r71_identity_is_keyed_by_its_path() -> None:
    # A sub-entity is a record of its own (R76), never a key of its parent's.
    owner = '{"ID":"A","Mode":"x","Owner":{"ID":"S"}}'
    assert [record_ids(t) for t in json_records(owner)] == [
        {"id": frozenset({"A"}), "@primary.id": frozenset({"A"})},
        {"owner.id": frozenset({"S"}), "@primary.id": frozenset({"S"})},
    ]


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r71_a_shared_nested_id_never_joins_two_records(
    second: str, verified: bool, via: str
) -> None:
    got = _two_views(
        f"r71-nested-{via}-{verified}",
        '{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S"}}',
        f'{{"ID":"{second}","Ref":"Beta","Zone":"Copper7","Owner":{{"ID":"S"}}}}',
        via,
    )
    assert got is verified


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ("ID: A | Ref: Beta | Mode: Active\nID: B | Ref: Beta | Zone: Copper7", False),
        ("ID: A | Ref: Beta | Mode: Active | Zone: Copper7\nID: B | Ref: Beta", True),
        ("ID\tA | Ref\tBeta | Mode\tActive\nID\tB | Ref\tBeta | Zone\tCopper7", False),
    ],
)
def test_r71_identified_plain_rows_are_records_of_their_own(
    text: str, verified: bool
) -> None:
    assert len(json_records(text)) == 2
    assert _both(f"r71-rows-{verified}-{len(text)}", text) == (verified, verified)


# -- 5: a multi-record screen keeps the identity a reopened control needs ----


@pytest.mark.parametrize(("ids", "verified"), [(("B", "C"), False), (("C", "A"), True)])
def test_r71_a_reopened_control_beside_records_keeps_their_identity(
    ids: tuple[str, str], verified: bool
) -> None:
    tr, state, task = _r69_run(f"r71-multi-{verified}", MODE_ZONE, FIELDS)
    _r69_view(tr, task, "ID: A | Ref: Beta | Mode: Active")
    rows = "\n".join(f'{{"ID":"{i}","Ref":"Beta"}}' for i in ids)
    _r69_view(tr, task, rows, [FIELDS[1]])
    assert (_claim(tr, state) == "VERIFIED") is verified


# -- 6: a read-back that omits the ID keeps the one known --------------------


@pytest.mark.parametrize(("third", "verified"), [("B", False), ("A", True)])
def test_r71_a_partial_read_back_keeps_a_known_id(third: str, verified: bool) -> None:
    tr, state, _task_ = _r69_run(f"r71-partial-{verified}", MODE_ZONE, FIELDS)
    tr._v3.mark_read_back(state, "ID: A | Ref: Beta | Mode: Active")
    tr._v3.mark_read_back(state, "Ref: Beta | Mode: Active")
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    salt = tr._v3.ep(state).record_salt
    assert [[c.get(_key_digest(salt, "id")) for c in v] for v in mode.record] == [
        [frozenset({_identity_digest(salt, "id", "A")})]
    ]
    tr._v3.mark_read_back(state, f"ID: {third} | Ref: Beta | Zone: Copper7")
    writes = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert all(w.read_back for w in writes) is verified


# -- 7: a current field never proves a history one, nor the reverse ----------


@pytest.mark.parametrize(
    ("asked", "saved"),
    [("Previous Balance", "Balance"), ("Balance", "Previous Balance")],
)
def test_r71_history_words_part_labels_both_ways(asked: str, saved: str) -> None:
    prompt = f"Open the record with Ref 'Beta' and set {asked} to 'Approved'. Save it."
    text = f"Ref: Beta\n{saved}: Approved"
    assert not _r44_ok(compile_write_obligations(prompt), text)
    tr, state, task = _r69_run(f"r71-hist-{asked}", prompt, [("#b", saved, "Approved")])
    _r69_view(tr, task, text)
    assert _claim(tr, state) != "VERIFIED"


# -- 8: a wrapper object is never an identity value --------------------------


def test_r71_a_wrapper_object_is_never_an_identity_value() -> None:
    # The wrapper's key stays on the path: its record's ``ID`` is
    # ``record.id`` on every screen, whatever sits beside it (Codex R74).
    assert record_ids('{"record":{"ID":"A","Ref":"Beta"}}') == {
        "record.id": frozenset({"A"}),
        "record.ref": frozenset({"Beta"}),
        "@primary.id": frozenset({"A"}),
        "@primary.ref": frozenset({"Beta"}),
    }
    got = _two_views(
        "r71-wrapper",
        '{"record":{"ID":"A","Ref":"Beta","Mode":"Active"}}',
        '{"record":{"ID":"A","Ref":"Beta","Zone":"Copper7"}}',
        "screen",
    )
    assert got


# -- 9: row order never decides which record confirms a write ----------------


@pytest.mark.parametrize("order", [("B", "A"), ("A", "B")])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r71_row_order_never_decides_the_record(
    order: tuple[str, str], via: str
) -> None:
    rows = "\n".join(f'{{"ID":"{i}","Ref":"Beta","Zone":"Copper7"}}' for i in order)
    assert _two_views(
        f"r71-order-{via}-{order}", '{"ID":"A","Ref":"Beta","Mode":"Active"}', rows, via
    )


# -- 10: projecting JSON lines is linear in the text -------------------------


def test_r71_json_lines_project_in_linear_output() -> None:
    def size(n: int) -> int:
        return sum(
            len(t) for t in json_records("\n".join(f'{{"ID":{i}}}' for i in range(n)))
        )

    sizes = [size(n) for n in (1000, 2000, 4000)]
    assert sizes[1] <= 2.2 * sizes[0] and sizes[2] <= 2.2 * sizes[1]
    assert sizes[2] < 40 * 4000
