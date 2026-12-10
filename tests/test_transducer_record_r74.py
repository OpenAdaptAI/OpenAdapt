"""A disproved record stays disproved, every view refines what it confirmed,
each record's own block is its own, and screen rows live only as long as
the episode reading them (Codex R74).

A write its own field shows with another value on a record is on no record
it was seen on there, and a later match elsewhere never brings one back. A
text-only screen showing a confirmed write again narrows the record it is
on, as a read-back does. A history row is no record, however it is
indented. A wrapper's identity keeps its path, whatever the envelope holds.
A line indented below a record is that record's, across a blank line and on
a line of sibling records too. An empty candidate is one, cold or live.
Joining views never spells out every pair first, and no module keeps a row
a screen showed.
"""

from __future__ import annotations

import gc
import shutil
import sys
import tracemalloc
import types
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    R69_MODE_ZONE,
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
from openadapt.transducer_fields import current_records, json_records, record_ids
from openadapt.transducer_v3_runtime import SavedWrite, _restored_records
from openadapt.transducer_write_intents import compile_write_obligations

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]


def _both(name: str, text: str) -> tuple[bool, bool]:
    tr, state, task = _r69_run(name, MODE_ZONE, FIELDS)
    _r69_view(tr, task, text)
    return _r44_ok(compile_write_obligations(MODE_ZONE), text), (
        _claim(tr, state) == "VERIFIED"
    )


def _views(name: str, texts: list[str], via: str) -> bool:
    tr, state, task = _r69_run(name, MODE_ZONE, FIELDS)
    for text in texts:
        if via == "screen":
            _r69_view(tr, task, text)
        else:
            tr._v3.mark_read_back(state, text)
    if via == "screen":
        return _claim(tr, state) == "VERIFIED"
    return all(w.read_back for w in tr._v3.ep(state).writes if not w.superseded)


# -- P1 #1: a record its own field disproved never comes back -----------------


@pytest.mark.parametrize(("last", "verified"), [("A", False), ("B", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r74_a_contradicted_record_is_never_revived(
    last: str, verified: bool, via: str
) -> None:
    texts = [
        '{"ID":"A","Ref":"Beta","Mode":"Active"}',
        '{"ID":"A","Ref":"Beta","Mode":"Inactive"}',
        '{"ID":"B","Ref":"Beta","Mode":"Active"}',
        f'{{"ID":"{last}","Ref":"Beta","Zone":"Copper7"}}',
    ]
    assert _views(f"r74-revive-{via}-{last}", texts, via) is verified


def test_r74_a_disproved_write_logs_no_view_and_restores_none() -> None:
    tr, state, task = _r69_run("r74-revive-wal", MODE_ZONE, FIELDS)
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Active"}')
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive"}')
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    assert mode.contradicted and mode.record == []
    rows = tr._v3.record_markers(state)["write_records"]
    assert [row[5] for row in rows if row[1] == mode.field_key] == [[]]
    # An earlier save's views never stand for the ones logged as none.
    w = SavedWrite(mode.field_key, "Active", 1)
    stale = [1, mode.field_key, "", "", "", [[{"k": ["v"]}]]]
    none = [1, mode.field_key, "", "", "", []]
    _restored_records([w], [{"write_records": [stale]}, {"write_records": [none]}], "s")
    assert w.record == []


# -- P1 #2: a text-only screen narrows a confirmed write's record -------------


@pytest.mark.parametrize(("last", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r74_a_text_screen_narrows_a_confirmed_write(
    last: str, verified: bool, via: str
) -> None:
    texts = [
        "Ref: Beta\nMode: Active",
        "ID: A\nRef: Beta\nMode: Active",
        f"ID: {last}\nRef: Beta\nZone: Copper7",
    ]
    assert _views(f"r74-narrow-{via}-{last}", texts, via) is verified


# -- P1 #3: a history row is no record, however it is indented ----------------


UNINDENTED = 'History:\n{"ID":"Old"}\n{"ID":"A","Ref":"Beta"}'


def test_r74_an_unindented_history_row_is_no_record() -> None:
    assert [record_ids(t) for t in current_records(UNINDENTED)] == [
        {
            "id": frozenset({"A"}),
            "ref": frozenset({"Beta"}),
            "@primary.id": frozenset({"A"}),
            "@primary.ref": frozenset({"Beta"}),
        }
    ]
    texts = current_records(UNINDENTED + '\n{"ID":"B","Ref":"Beta"}')
    assert [record_ids(t)["id"] for t in texts] == [{"A"}, {"B"}]


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
def test_r74_an_unindented_history_row_gives_no_candidate(
    second: str, verified: bool
) -> None:
    tr, state, task = _r69_run(f"r74-history-{second}", MODE_ZONE, FIELDS)
    _r69_view(tr, task, UNINDENTED, [FIELDS[0]])
    _r69_view(tr, task, f'{{"ID":"{second}","Ref":"Beta","Zone":"Copper7"}}')
    assert (_claim(tr, state) == "VERIFIED") is verified


# -- P1 #4: a wrapped identity keeps its path ---------------------------------


def test_r74_a_wrapped_identity_keeps_its_path() -> None:
    # An envelope's identity is keyed apart from its record's (R76).
    assert record_ids('{"Ref":"Beta","ID":"B","record":{"ID":"A"}}') == {
        "@envelope.ref": frozenset({"Beta"}),
        "@envelope.id": frozenset({"B"}),
        "record.id": frozenset({"A"}),
        "@primary.id": frozenset({"A"}),
    }
    assert record_ids('{"Ref":"Beta","record":{"ID":"B"}}') == {
        "@envelope.ref": frozenset({"Beta"}),
        "record.id": frozenset({"B"}),
        "@primary.id": frozenset({"B"}),
    }


@pytest.mark.parametrize(("inner", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r74_an_envelope_id_never_stands_for_the_record_s(
    inner: str, verified: bool, via: str
) -> None:
    texts = [
        '{"Ref":"Beta","ID":"B","record":{"ID":"A","Mode":"Active"}}',
        f'{{"Ref":"Beta","record":{{"ID":"{inner}","Zone":"Copper7"}}}}',
    ]
    assert _views(f"r74-envelope-{via}-{inner}", texts, via) is verified


# -- P1 #5: an indented line is the record above it's, never shared -----------


SIBLINGS = (
    '{"a":{"ID":"A","Ref":"Beta"},"b":{"ID":"B","Ref":"Beta"}}\n'
    "  Mode: Active\n"
    '{"ID":"C","Ref":"Beta","Zone":"Copper7"}'
)
BLANK = '{"ID":"A","Ref":"Beta"}\n\n  Mode: Active\n{"ID":"B","Ref":"Beta","Zone":"Copper7"}'


@pytest.mark.parametrize("text", [SIBLINGS, BLANK], ids=["siblings", "blank"])
def test_r74_an_indented_line_never_leaks_into_another_record(text: str) -> None:
    texts = json_records(text)
    assert "Mode" not in texts[-1] and "Zone" in texts[-1]
    assert _both(f"r74-indent-{len(text)}", text) == (False, False)


# -- P2 #6: an empty candidate restores as one --------------------------------


@pytest.mark.parametrize(("final", "verified"), [("B", True), ("A", True)])
def test_r74_a_cold_restore_keeps_an_empty_candidate(
    tmp_path: Path, final: str, verified: bool
) -> None:
    prompt = (
        "Open the record with Name 'Beta' and set Mode to 'Active' and set Flag to"
        " 'Copper7'. Save it."
    )
    name = f"r74-empty-{final}"
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"name": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Name: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    live.act(
        _form(
            '{"Name":"Beta","Mode":"Active","Flag":"Copper7"}\n'
            '{"Name":"Beta","ID":"A","Mode":"Active","Flag":"Copper7"}'
        ),
        task,
    )
    state = live.get_state("r", name)
    (mode,) = [w for w in live._v3.ep(state).writes if w.value == "Active"]
    assert {} in mode.record[0]
    live.act(_form("Name: Beta", _input("#z", "Zone")), task)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"name": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    text = f"Name: Beta | ID: {final} | Mode: Active | Zone: North7"
    live.act(_form(text), task)
    cold.act(_form(text), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal

    def zone(tr: SimplexTransducer, st: Any) -> bool:
        (w,) = [w for w in tr._v3.ep(st).writes if w.value == "North7"]
        return w.confirmed

    assert zone(live, state) is zone(cold, restored) is verified
    assert _claim(cold, restored) == _claim(live, state)


# -- P2 #7: joining views never spells out every pair -------------------------


def _join_peak(n: int) -> int:
    from openadapt import transducer_v3_runtime as rt

    one = [{"a": frozenset({str(i)}), "k": frozenset({"x"})} for i in range(n)]
    two = [{"b": frozenset({str(i)}), "k": frozenset({"x"})} for i in range(n)]
    tracemalloc.start()
    try:
        rt._next_views([one], two)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_r74_joining_views_allocates_linearly() -> None:
    peaks = [_join_peak(n) for n in (32, 64, 128)]
    # 4x the candidates: about 4x the memory when linear, 16x when quadratic.
    assert peaks[2] < 6 * peaks[0], peaks
    assert peaks[2] < 2_000_000, peaks


# -- P2 #8: no module keeps a row a screen showed -----------------------------


SHOWN = "SYNTH-394971"


def _retained() -> list[str]:
    """Every string holding :data:`SHOWN` reachable from an ``openadapt``
    module's globals (a cache of a function among them), modules aside: a
    row the screen showed, or a value read out of it."""
    roots = [vars(m) for n, m in list(sys.modules.items()) if n.startswith("openadapt")]
    seen: set[int] = set()
    found: list[str] = []
    todo: list[Any] = list(roots)
    while todo:
        obj = todo.pop()
        if id(obj) in seen or isinstance(obj, types.ModuleType):
            continue
        seen.add(id(obj))
        if isinstance(obj, str):
            # This module's own constant is no row a screen showed.
            if SHOWN in obj and obj is not SHOWN:
                found.append(obj[:80])
            continue
        todo.extend(gc.get_referents(obj))
    return found


def test_r74_no_module_keeps_a_screen_row() -> None:
    gc.collect()
    tr, state, task = _r69_run("r74-privacy", MODE_ZONE, FIELDS)
    _r69_view(tr, task, f"MRN: {SHOWN} | Ref: Beta | Mode: Active")
    del tr, state, task
    gc.collect()
    assert not _retained()
