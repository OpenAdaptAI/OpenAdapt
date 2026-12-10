"""A record holding any number of sub-entities is read apart from each, the
pin and the writes are on one record, a contradiction no digest names never
echoes another, an echo compiles no pattern of what a screen shows, and
judging read-backs stays linear in their rows, wrapped or not (Codex R77).

An object naming an identity and holding a field of its own is a record,
and each object it holds naming an identity of its own is a sub-entity, one
of them or many (``Owner`` and ``Team``): neither one's fields are the
other's. The record a pin names is read the same way: a parent's pin never
proves a write only its sub-entity shows. What a restart restores of a
contradiction with no digest (a WAL from before digests were logged, or an
empty value) echoes nothing, live and restored alike. Whether a control
echoes the text is decided by plain string comparison, never a pattern
:mod:`re` caches. A wrapped row (``{"record": {...}}``) is looked up by the
key it shares with the plain rows before it, and a view is found again by
the object it is, never by hashing every candidate it holds for each row.
"""

from __future__ import annotations

import gc
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    _Agent,
    _claim,
    _input,
    _r69_run,
    _r69_view,
    _screen,
    _task,
)
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import current_records, record_ids
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

# -- P1 #1, #2: sub-entities, one or many, and the record a pin names ---------

ENTITY_CASES = [
    # R77 #1: a second child object never makes parent and child one record.
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S","Zone":"Copper7"},'
     '"Team":{"ID":"T"}}', False),
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S","Zone":"Copper7"}}',
     False),
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S"},'
     '"Team":{"ID":"T","Zone":"Copper7"}}', False),
    # R77 #2: the parent's pin never verifies writes only its child shows.
    ('{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"ID":"S","Mode":"Active",'
     '"Zone":"Copper7"}}', False),
    ('{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"ID":"S","Mode":"Active",'
     '"Zone":"Copper7"},"Team":{"ID":"T"}}', False),
    # The parent carrying the pin and the writes beside its sub-entities.
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7","Owner":{"ID":"S"}}',
     True),
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7","Owner":{"ID":"S"},'
     '"Team":{"ID":"T","Name":"Ops"}}', True),
]  # fmt: skip


@pytest.mark.parametrize(("text", "verified"), ENTITY_CASES)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r77_sub_entities_are_records_of_their_own(
    text: str, verified: bool, via: str
) -> None:
    name = f"r77-entity-{via}-{abs(hash(text))}"
    assert _views(name, [text], via) is verified
    obligations = [
        CompiledFieldObligation("record", "record_identity", "Ref", "Beta"),
        CompiledFieldObligation("write:mode", "write", "Mode", "Active"),
        CompiledFieldObligation("write:zone", "write", "Zone", "Copper7"),
    ]
    # The strict evaluator reads them so too.
    assert diff_readback_against_obligations(obligations, text).all_verified is (
        verified
    )


@pytest.mark.parametrize("children", [1, 2, 3])
def test_r77_each_child_object_is_projected_alone(children: int) -> None:
    kids = ",".join(f'"K{i}":{{"ID":"S{i}","Zone":"Z{i}"}}' for i in range(children))
    parent, *rest = current_records(f'{{"ID":"A","Ref":"Beta","Mode":"x",{kids}}}')
    assert len(rest) == children
    assert "Zone" not in parent and '"K0"' not in parent
    assert record_ids(parent)["@primary.id"] == {"A"}
    for i, child in enumerate(rest):
        assert "Mode" not in child and '"A"' not in child and f"Z{i}" in child
        assert record_ids(child)["@primary.id"] == {f"S{i}"}


# -- P1 #3, P2 #5: a contradiction with no digest echoes nothing --------------


def _without_values(obj: Any) -> Any:
    """``obj``, a WAL line's JSON, as a WAL from before contradiction
    digests were logged has it: no ``contradicted_values`` anywhere."""
    if isinstance(obj, dict):
        return {
            k: _without_values(v) for k, v in obj.items() if k != "contradicted_values"
        }
    if isinstance(obj, list):
        return [_without_values(v) for v in obj]
    return obj


def _wal_run(
    tmp_path: Path, name: str, text: str, control: str, legacy: bool
) -> tuple[str, str, str]:
    """Save Mode and Zone on ``Beta``, show ``text`` beside a reopened Mode
    control showing ``control``, then the record with both written, live
    and in a cold restart of the WAL as it was before (``legacy``: as a WAL
    logging no digests had it): both claims, and what the WAL logged."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    task = {**_task(name), "instruction": MODE_ZONE}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "") for f in FIELDS]
    live.act(_screen(*inputs, save, text="Ref: Beta"), task)
    _r69_view(live, task, text, [("#m", "Mode", control)])
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    logged = copy.read_text()
    if legacy:
        lines = [
            json.dumps(_without_values(json.loads(x))) for x in logged.splitlines()
        ]
        copy.write_text("".join(f"{x}\n" for x in lines))
        assert "contradicted_values" not in copy.read_text()
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(copy),
    )
    final = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'
    _r69_view(live, task, final)
    _r69_view(cold, task, final)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal
    return _claim(live, live.get_state("r", name)), _claim(cold, restored), logged


@pytest.mark.parametrize("control", ["Pending", "Inactive"])
def test_r77_a_legacy_wal_never_restores_an_echo(tmp_path: Path, control: str) -> None:
    text = '{"ID":"A","Ref":"Beta","Mode":"Inactive"}'
    live, cold, logged = _wal_run(
        tmp_path, f"r77-legacy-{control}", text, control, True
    )
    assert "contradicted_values" in logged
    # The control and the text restore as markers naming no digest: neither
    # echoes the other, so the control still stands (fail closed). Live, a
    # control saying what the text said goes with it; a WAL that lost the
    # digests cannot tell, so a restart refuses where the process verified.
    assert cold != "VERIFIED", (live, cold)
    assert (live == "VERIFIED") is (control == "Inactive"), (live, cold)
    if control == "Pending":
        assert live == cold, (live, cold)


def test_r77_an_empty_value_echoes_nothing_live_or_restored(tmp_path: Path) -> None:
    text = '{"ID":"A","Ref":"Beta","Mode":""}'
    live, cold, logged = _wal_run(tmp_path, "r77-empty", text, "", False)
    assert live == cold != "VERIFIED", (live, cold)
    assert "contradicted_values" in logged


def test_r77_only_two_digests_echo() -> None:
    # Restored markers are told by their type (R79), never their text.
    marker = rt._RestoredDigest("1f")
    assert rt._echoes(marker, rt._RestoredDigest("1f"))
    assert not rt._echoes(rt._RestoredDigest(), rt._RestoredDigest())
    assert not rt._echoes(rt._RestoredDigest(""), rt._RestoredDigest(""))
    assert not rt._echoes("", "")
    ep = rt.V3EpisodeState()
    assert rt._echo_digest(ep, "mode", rt._TEXT, "", 1) == ""
    assert rt._echo_digest(ep, "mode", rt._TEXT, "  ", 1) == ""
    assert rt._echo_digest(ep, "mode", rt._TEXT, "Inactive", 1)


# -- P2 #4: an echo compiles no pattern of what a screen shows ----------------

#: A secret shown in a contradicting control and text.
CANARY = "syntheticr77qx9canary"


def _held(secret: str) -> list[str]:
    """Every string (or pattern) :mod:`re` or an :mod:`openadapt` module
    keeps reachable that holds ``secret`` in any case, this module's
    constant aside."""
    want = secret.casefold()
    roots: list[Any] = [vars(re), getattr(re, "_cache", {})]
    roots += [getattr(re, "_cache2", {})]
    roots += [
        vars(m) for n, m in list(sys.modules.items()) if n.startswith("openadapt")
    ]
    seen: set[int] = set()
    found: list[str] = []
    todo = list(roots)
    while todo:
        obj = todo.pop()
        if id(obj) in seen or type(obj).__name__ == "module":
            continue
        seen.add(id(obj))
        if isinstance(obj, re.Pattern):
            obj = str(obj.pattern)
        if isinstance(obj, str):
            if want in obj.casefold() and obj is not secret:
                found.append(obj[:60])
            continue
        todo.extend(gc.get_referents(obj))
    return found


def test_r77_an_echo_leaves_no_value_in_a_regex_cache() -> None:
    gc.collect()
    tr, state, task = _r69_run("r77-canary", MODE_ZONE, FIELDS)
    tr.vault = OpaqueCredentialVault({"pw": "".join(CANARY)})
    shown = "".join(CANARY)
    _r69_view(tr, task, f'{{"ID":"A","Ref":"Beta","Mode":"{shown}"}}',
              [("#m", "Mode", shown)])  # fmt: skip
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}')
    assert _claim(tr, state)
    del tr, state, task, shown
    gc.collect()
    assert not _held(CANARY)


def test_r77_a_value_is_compared_as_a_string() -> None:
    assert rt._is_value("MRN: 12.".split(": ")[1], "12")
    assert rt._is_value("12", "12") and rt._is_value("  12 ", "12")
    assert not rt._is_value("12..", "12") and not rt._is_value("1x2", "1.2")
    assert not rt._is_value("120", "12") and rt._is_value(".", "")
    assert not rt._is_value("a.b", "a*b")


# -- P2 #6, #7: read-backs judged in linear time, wrapped or not --------------


def _salt(id_first: bool) -> str:
    """A record salt under which the digest of the key ``id`` sorts before
    that of ``@primary.id`` (``id_first``) or after it: before R77 a view
    was indexed by one key, the first of those tied in that order, so the
    plain rows were looked up by ``id``, which no wrapped row shows, under
    one salt in two."""
    for i in range(1000):
        salt = f"r77-salt-{i}"
        if (rt._key_digest(salt, "id") < rt._key_digest(salt, "@primary.id")) is (
            id_first
        ):
            return salt
    raise AssertionError("no salt")


def _wrapped_meets(monkeypatch: pytest.MonkeyPatch, n: int, id_first: bool) -> int:
    """How many times reading back ``n`` plain rows, each its own ``ID``,
    then the same rows wrapped (``{"record": {...}}``) meets two candidates
    in the second read-back (:func:`~openadapt.transducer_v3_runtime._meet`),
    under a salt sorting ``id`` first or not (:func:`_salt`)."""
    tr, state, _t = _r69_run(f"r77-wrapped-{n}-{id_first}", MODE_ZONE, FIELDS)
    tr._v3.ep(state).record_salt = _salt(id_first)
    row = '{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}'
    plain = "\n".join(row.format(i=i) for i in range(n))
    wrapped = "\n".join(f'{{"record":{row.format(i=i)}}}' for i in range(n))
    tr._v3.mark_read_back(state, plain)
    calls = [0]
    meet = rt._meet

    def counted(a: Any, b: Any) -> Any:
        calls[0] += 1
        return meet(a, b)

    monkeypatch.setattr(rt, "_meet", counted)
    try:
        tr._v3.mark_read_back(state, wrapped)
    finally:
        monkeypatch.setattr(rt, "_meet", meet)
    assert all(w.read_back for w in tr._v3.ep(state).writes)
    return calls[0]


@pytest.mark.parametrize("id_first", [True, False])
def test_r77_wrapped_rows_meet_linearly(
    monkeypatch: pytest.MonkeyPatch, id_first: bool
) -> None:
    counts = [_wrapped_meets(monkeypatch, n, id_first) for n in (128, 256, 512)]
    # Before R77, under a salt sorting ``id`` first, quadratic (Codex:
    # 86,272 / 287,232 / 1,082,368); now a constant few, then the same
    # number for each row, whichever key sorts first.
    assert counts[2] - counts[1] == 2 * (counts[1] - counts[0]), counts
    assert counts[2] <= 32 * 512, counts


class _Key(str):
    """An identity key that counts how often it is hashed."""

    calls = 0

    def __hash__(self) -> int:
        _Key.calls += 1
        return super().__hash__()


def _hashes(n: int) -> int:
    """How often the keys of ``n`` candidates are hashed judging each of
    them, alone, against a view of all of them already read
    (:func:`~openadapt.transducer_v3_runtime._jointly`)."""
    pid, ref = _Key("@primary.id"), _Key("ref")
    view = [{pid: frozenset({f"R{i}"}), ref: frozenset({"Beta"})} for i in range(n)]
    memo = rt._Views()
    memo.index(view)
    _Key.calls = 0
    for c in view:
        assert rt._jointly([view, [c]], memo) is True
    return _Key.calls


def test_r77_a_view_is_found_again_without_hashing_it() -> None:
    counts = [_hashes(n) for n in (64, 128, 256, 512)]
    # Before R77, quadratic: 18,688 / 70,144 / 271,360 at 128 / 256 / 512.
    assert counts == [counts[0] * k for k in (1, 2, 4, 8)], counts
    assert counts[0] <= 64 * 64, counts
