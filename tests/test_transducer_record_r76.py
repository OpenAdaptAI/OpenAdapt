"""Recovered writes are judged together, a JSON record is the deepest object
naming an identity and a sub-entity a record of its own, a short write is
judged on one record, two contradictions never restore as an echo, an echo
compares as a write does, redaction matches each character in any case, and
repeated read-backs are judged in linear time (Codex R76).

Writes a screen shows again after a contradiction (one by its reopened
control, one by text) clear only once one record may hold them all, judged
in one check. A JSON record is the deepest object naming an identity down a
run of keys each holding one object: what an object above it names is its
envelope's (``@envelope.id``), never compared with a record's, and an object
naming an identity under a key naming no record inside one naming its own
(``{"ID": "A", "Owner": {"ID": "S"}}``) is a record of its own, neither
one's fields the other's. A short value (``Mode: On``) is judged on one
record as a long one is. What the WAL logs of a contradiction is a salted
digest of each value, so two values that differed never restore as one
echoing the other, and a control echoes text only by the comparison a write
is verified by (a URL's path in its own case). Redaction matches a secret
with each character in any case (``Iıdemo9`` for ``ııdemo9``) and compiles
no pattern of it. Judging a read-back of many rows meets each with the
candidates sharing its identity alone, never every earlier one again.
"""

from __future__ import annotations

import gc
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
from test_transducer_record_identity import _form, _plan
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import case_key as _case_key
from openadapt.transducer_fields import current_records, record_ids
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

# -- P1 #1: recovered writes are judged together -----------------------------


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        # Mode by its control on A, Zone by text on B: no one record.
        ('{"ID":"A","Ref":"Beta","Mode":"Active"}\n'
         '{"ID":"B","Ref":"Beta","Zone":"Copper7"}', False),
        ('{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}', True),
    ],
)  # fmt: skip
def test_r76_recovered_writes_are_judged_together(text: str, verified: bool) -> None:
    tr, state, task = _r69_run(f"r76-recover-{verified}", MODE_ZONE, FIELDS)
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive","Zone":"Lead"}')
    writes = tr._v3.ep(state).writes
    assert all(w.contradicted for w in writes)
    _r69_view(tr, task, text, [FIELDS[0]])
    assert (_claim(tr, state) == "VERIFIED") is verified
    # Mode may be on A again; Zone, shown on B, on no record Mode is on.
    (zone,) = [w for w in writes if w.value == "Copper7"]
    assert zone.contradicted is not verified


# -- P1 #2, #3, P2 #7: one JSON record and identity model ---------------------


JSON_CASES = [
    # R76 #2: an envelope's metadata (Page) beside sibling records.
    (
        [
            '{"Ref":"Beta","ID":"E","Page":1,"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}',
            '{"Ref":"Beta","ID":"E","Page":1,"a":{"ID":"A"},"b":{"ID":"B","Zone":"Copper7"}}',
        ],
        False,
    ),
    # R77 #1, #2: an object naming an identity and holding a field of its
    # own (Page) is a record, each object naming its own a sub-entity, one
    # or many: the pin E shows never proves writes only A shows.
    (
        [
            '{"Ref":"Beta","ID":"E","Page":1,"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}',
            '{"Ref":"Beta","ID":"E","Page":1,"a":{"ID":"A","Zone":"Copper7"},"b":{"ID":"B"}}',
        ],
        False,
    ),
    # An envelope naming nothing but identities beside sibling records.
    (
        [
            '{"Ref":"Beta","ID":"E","a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}',
            '{"Ref":"Beta","ID":"E","a":{"ID":"A","Zone":"Copper7"},"b":{"ID":"B"}}',
        ],
        True,
    ),
    # R76 #3: a sub-entity's field never verifies its parent's write.
    (
        ['{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S","Zone":"Copper7"}}'],
        False,
    ),
    # R76 #7: an envelope's ID never stands against a plain record's.
    (
        [
            '{"Ref":"Beta","ID":"E","record":{"ID":"A","Mode":"Active"}}',
            "ID: A | Ref: Beta | Zone: Copper7",
        ],
        True,
    ),
    # R74 #4: an envelope's ID never stands for its record's.
    (
        [
            '{"Ref":"Beta","ID":"B","record":{"ID":"A","Mode":"Active"}}',
            '{"Ref":"Beta","record":{"ID":"B","Zone":"Copper7"}}',
        ],
        False,
    ),
    (
        [
            '{"Ref":"Beta","ID":"B","record":{"ID":"A","Mode":"Active"}}',
            '{"Ref":"Beta","record":{"ID":"A","Zone":"Copper7"}}',
        ],
        True,
    ),
    # R75 #1: sibling records.
    (
        [
            'Ref: Beta\n{"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}',
            'Ref: Beta\n{"a":{"ID":"A"},"b":{"ID":"B","Zone":"Copper7"}}',
        ],
        False,
    ),
    # A wrapped record against a plain one.
    (
        [
            'Ref: Beta\n{"record":{"ID":"A","Mode":"Active"}}',
            "ID: B | Ref: Beta | Zone: Copper7",
        ],
        False,
    ),
    # An envelope naming nothing but its identity wraps the record.
    (
        [
            '{"Ref":"Beta","data":{"ID":"A","Mode":"Active"}}',
            "ID: A | Ref: Beta | Zone: Copper7",
        ],
        True,
    ),
    (
        [
            '{"Ref":"Beta","data":{"ID":"A","Mode":"Active"}}',
            "ID: B | Ref: Beta | Zone: Copper7",
        ],
        False,
    ),
    # A record's own ID beside a sub-entity's, its fields its own.
    (
        [
            '{"ID":"A","Ref":"Beta","Owner":{"ID":"S"},"Mode":"Active"}',
            '{"ID":"A","Ref":"Beta","Owner":{"ID":"S"},"Zone":"Copper7"}',
        ],
        True,
    ),
    (
        [
            '{"ID":"A","Ref":"Beta","Owner":{"ID":"S"},"Mode":"Active"}',
            '{"ID":"B","Ref":"Beta","Owner":{"ID":"S"},"Zone":"Copper7"}',
        ],
        False,
    ),
]


@pytest.mark.parametrize(("texts", "verified"), JSON_CASES)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r76_one_json_record_model(texts: list[str], verified: bool, via: str) -> None:
    name = f"r76-json-{via}-{abs(hash(tuple(texts)))}"
    assert _views(name, texts, via) is verified


def _ids(text: str) -> list[dict[str, set[str]]]:
    return [
        {k: set(v) for k, v in record_ids(t).items()} for t in current_records(text)
    ]


def test_r76_a_record_is_the_deepest_object_naming_an_identity() -> None:
    sibling = '{"Ref":"Beta","ID":"E","a":{"ID":"A"},"b":{"ID":"B"}}'
    a, b = _ids(sibling)
    assert a["@primary.id"] == {"A"} and b["@primary.id"] == {"B"}
    assert a["@envelope.id"] == b["@envelope.id"] == {"E"} and "id" not in a
    assert a["a.id"] == {"A"} and b["b.id"] == {"B"}
    # With a field of its own (Page), E is a record and A and B its
    # sub-entities (R77 #1), none an envelope's.
    e, a, b = _ids('{"Ref":"Beta","ID":"E","Page":1,"a":{"ID":"A"},"b":{"ID":"B"}}')
    assert e["@primary.id"] == {"E"} and e["@primary.ref"] == {"Beta"}
    assert a == {"a.id": {"A"}, "@primary.id": {"A"}}
    assert b == {"b.id": {"B"}, "@primary.id": {"B"}}
    (wrapped,) = _ids('{"Ref":"Beta","ID":"E","record":{"ID":"A","Mode":"Active"}}')
    assert wrapped == {
        "@envelope.ref": {"Beta"},
        "@envelope.id": {"E"},
        "record.id": {"A"},
        "@primary.id": {"A"},
    }
    (plain,) = _ids("ID: A | Ref: Beta | Zone: Copper7")
    assert plain["id"] == plain["@primary.id"] == {"A"}


def test_r76_a_sub_entity_is_a_record_of_its_own() -> None:
    text = '{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S","Zone":"Copper7"}}'
    parent, child = current_records(text)
    assert "Owner" not in parent and "Zone" not in parent and "Mode" in parent
    assert "Mode" not in child and '"A"' not in child and "Zone" in child
    assert record_ids(parent)["@primary.id"] == {"A"}
    assert record_ids(child) == {"owner.id": {"S"}, "@primary.id": {"S"}}
    # Each reads as one record again, and a record under a key naming one
    # (``record``) is an envelope's, never a sub-entity.
    assert current_records(parent) == [parent] and current_records(child) == [child]
    assert len(current_records('{"ID":"E","record":{"ID":"A","Mode":"x"}}')) == 1
    # An object holding nothing but its identity is the envelope of the one
    # it holds, no record beside it.
    (wrapped,) = current_records('{"ID":"A","Owner":{"ID":"S","Zone":"x"}}')
    assert record_ids(wrapped) == {
        "@envelope.id": {"A"},
        "owner.id": {"S"},
        "@primary.id": {"S"},
    }


def test_r76_an_envelope_s_record_is_verified_and_a_sub_entity_s_is_not() -> None:
    obligations = [
        CompiledFieldObligation("record", "record_identity", "Ref", "Beta"),
        CompiledFieldObligation("write:mode", "write", "Mode", "Active"),
    ]
    envelope = '{"Ref":"Beta","data":{"ID":"A","Mode":"Active"}}'
    assert diff_readback_against_obligations(obligations, envelope).all_verified
    entity = '{"ID":"A","Ref":"Beta","Zone":"x","Owner":{"ID":"S","Mode":"Active"}}'
    assert not diff_readback_against_obligations(obligations, entity).all_verified


# -- P1 #4: a short write is judged on one record -----------------------------


def _cold(
    tmp_path: Path, mode: str, off: str, final: str
) -> tuple[str, str, rt.SavedWrite]:
    """Verify Mode (``mode``) and Flag on ``A``, save Zone, show ``A``'s Mode
    as ``off`` and then ``B``'s as ``mode``; the live claim and a cold
    restart's, each after ``final``, with the live Mode write."""
    prompt = (
        f"Open the record with Name 'Beta' and set Mode to '{mode}' and set Flag to"
        " 'Copper7'. Save it."
    )
    name = f"r76-cold-{mode}"
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", mode), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 6),
        pinned={"name": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Name: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    shown = f'{{"Name":"Beta","ID":"A","Mode":"{mode}","Flag":"Copper7"}}'
    live.act(_form(shown, _input("#m", "Mode", mode, reopened=True)), task)
    state = live.get_state("r", name)
    assert all(w.confirmed for w in live._v3.ep(state).writes)
    live.act(_form("Name: Beta", _input("#z", "Zone")), task)
    live.act(_form(f'{{"Name":"Beta","ID":"A","Mode":"{off}"}}'), task)
    live.act(_form(f'{{"Name":"Beta","ID":"B","Mode":"{mode}"}}'), task)
    (w,) = [w for w in live._v3.ep(state).writes if w.value == mode]
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"name": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    live.act(_form(final), task)
    cold.act(_form(final), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal
    return _claim(live, state), _claim(cold, restored), w


@pytest.mark.parametrize(("mode", "off"), [("On", "Off"), ("Active", "Inactive")])
def test_r76_a_short_write_stays_disproved_across_a_restart(
    tmp_path: Path, mode: str, off: str
) -> None:
    final = '{"Name":"Beta","ID":"A","Flag":"Copper7","Zone":"North7"}'
    live, cold, w = _cold(tmp_path, mode, off, final)
    # B is no record Flag may be on with it: Mode stays disproved.
    assert w.contradicted and w.record == []
    assert live == cold != "VERIFIED"


# -- P1 #5, #6: an echo, live and restored ------------------------------------


def _wal_run(
    tmp_path: Path,
    name: str,
    prompt: str,
    fields: list[tuple[str, ...]],
    views: list[tuple[str, list[tuple[str, ...]]]],
    final: str,
) -> tuple[str, str, str]:
    """Save ``fields``, show ``views`` (text and reopened controls), then
    ``final``, live and in a cold restart of the WAL as it was before it:
    both claims, and what the WAL logged."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    task = {**_task(name), "instruction": prompt}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "") for f in fields]
    live.act(_screen(*inputs, save, text="Ref: Beta"), task)
    for text, reopened in views:
        _r69_view(live, task, text, reopened)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    logged = copy.read_text()
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(copy),
    )
    _r69_view(live, task, final)
    _r69_view(cold, task, final)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal
    return _claim(live, live.get_state("r", name)), _claim(cold, restored), logged


@pytest.mark.parametrize(
    ("control", "verified"), [("Pending", False), ("Inactive", True)]
)
def test_r76_two_contradictions_never_restore_as_an_echo(
    tmp_path: Path, control: str, verified: bool
) -> None:
    text = '{"ID":"A","Ref":"Beta","Mode":"Inactive"}'
    views = [(text, [("#m", "Mode", control)])]
    final = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'
    name = f"r76-echo-{verified}"
    live, cold, logged = _wal_run(tmp_path, name, MODE_ZONE, FIELDS, views, final)
    # A control that said what the text said goes with it; one that said
    # another value stands, live and after a restart alike.
    assert live == cold and (live == "VERIFIED") is verified, (live, cold)
    assert "contradicted_values" in logged
    # Neither value a screen showed is logged, only their salted digests.
    assert "Pending" not in logged and "Inactive" not in logged


@pytest.mark.parametrize("shown", ["https://x.test/path", "https://x.test/Path"])
def test_r76_an_echo_compares_as_a_write_does(tmp_path: Path, shown: str) -> None:
    url = "https://x.test/Path"
    prompt = f"Open the record with Ref 'Beta' and set Link to '{url}'. Save it."
    text = f'{{"ID":"A","Ref":"Beta","Link":"{url}"}}'
    views = [(text, [("#l", "Link", shown)])]
    name = f"r76-url-{shown[-4:]}"
    live, cold, _ = _wal_run(tmp_path, name, prompt, [("#l", "Link", url)], views, text)
    # A URL's path in its own case: ``/path`` is no echo of ``/Path``.
    assert live == cold and (live == "VERIFIED") is (shown == url), (live, cold)


def test_r76_an_echo_reads_values_as_writes_do() -> None:
    assert rt._echoes("2026-12-16", "12/16/2026")
    assert not rt._echoes("https://x.test/path", "https://x.test/Path")
    assert rt._echoes("https://X.test/Path", "https://x.test/Path")
    marker = f"{rt._CONTRADICTED}:1f"
    assert rt._echoes(marker, marker) and not rt._echoes(marker, f"{marker}0")


# -- P2 #8: redaction matches each character in any case ----------------------


#: A secret one character of which may be shown in another case than the
#: rest (``Iıdemo9``): ``ı`` uppercases to ``I``, which folds to ``i``.
DOTLESS = "ııdemo9Q4ZXcanary"


def _held(secret: str) -> list[str]:
    """Every string (or pattern) :mod:`re` or an :mod:`openadapt` module
    keeps reachable that holds ``secret`` in any case, each character read
    by :func:`_case_key`, this module's constant aside."""
    want = "".join(_case_key(c) for c in secret)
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
            if want in "".join(_case_key(c) for c in obj) and obj is not DOTLESS:
                found.append(obj[:60])
            continue
        todo.extend(gc.get_referents(obj))
    return found


def test_r76_a_case_key_is_shared_by_every_case_of_a_character() -> None:
    assert {_case_key(c) for c in "ıIi"} == {"i"}
    assert {_case_key(c) for c in "ςσΣ"} == {"σ"}
    assert _case_key("ß") == "ss" and _case_key("K") == "k"


def test_r76_redaction_matches_each_character_in_any_case() -> None:
    assert DOTLESS.capitalize().startswith("Iı")
    gc.collect()
    vault = OpaqueCredentialVault({"pw": "".join(DOTLESS)})
    for shown in (
        DOTLESS,
        DOTLESS.capitalize(),
        DOTLESS.upper(),
        DOTLESS.swapcase(),
        "iI" + DOTLESS[2:],
        "I" + DOTLESS[1:].upper(),
    ):
        assert vault.redact(f"x {shown} y") == "x vault://pw y", shown
    assert vault.redact("x idemo9Q4ZXcanary y") == "x idemo9Q4ZXcanary y"
    del vault, shown
    gc.collect()
    # No pattern of it compiled, so nothing of it left in :mod:`re`'s cache.
    assert not _held(DOTLESS)


# -- P2 #9: repeated read-backs are judged in linear time ---------------------


def _read_back_meets(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    """How many times two read-backs of ``n`` rows, each its own ``ID``,
    meet two candidates (:func:`~openadapt.transducer_v3_runtime._meet`)."""
    tr, state, _t = _r69_run(f"r76-meets-{n}", MODE_ZONE, FIELDS)
    rows = "\n".join(
        f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}'
        for i in range(n)
    )
    calls = [0]
    meet = rt._meet

    def counted(a: Any, b: Any) -> Any:
        calls[0] += 1
        return meet(a, b)

    monkeypatch.setattr(rt, "_meet", counted)
    try:
        tr._v3.mark_read_back(state, rows)
        tr._v3.mark_read_back(state, rows)
    finally:
        monkeypatch.setattr(rt, "_meet", meet)
    assert all(w.read_back for w in tr._v3.ep(state).writes)
    return calls[0]


def test_r76_repeated_read_backs_meet_linearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_read_back_meets(monkeypatch, n) for n in (64, 128, 256, 512)]
    # 18 meets a row and 6 more since R78 searches depth first (24 a row
    # before): before R76, 9,600 / 68,096 / 136,704 / 535,552.
    assert counts == [18 * n + 6 for n in (64, 128, 256, 512)], counts
