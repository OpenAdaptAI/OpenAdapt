"""Sibling records never join, a write stays disproved until a record takes
it again, history is never a record, a short labelled value narrows, a
blank line keeps a record's continuation, no secret is compiled, a control
disproves only the record it shows, and joining views is linear (Codex R75).

Each JSON record also names its own identity under one key whatever path
it sits at (``@primary.id``), so ``a.id`` ``A`` and ``b.id`` ``B`` are two
records, as an envelope's ``ID`` beside its record's never stands for it
and a sub-entity's (``Owner``) never for the record's own. A write's
contradiction clears only once the record it is shown on again is one every
write may be on, and a disproved write logs its views of none. A history
block's rows are dropped by the heading holding them, never by how many
lines a reader left. A short value under its own label (``Mode: On``)
narrows the record a confirmed write is on. A line indented below a record,
past a blank line, is that record's. Redaction compiles no pattern of a
secret. A reopened control showing another value takes from a write's views
only the records the text shows that value on. Joining two views of many
candidates compares each by its identity, never every pair.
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
    R69_MODE_ZONE,
    _Agent,
    _claim,
    _input,
    _r69_run,
    _r69_view,
    _task,
)
from test_transducer_record_identity import _form, _plan

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import current_records, record_ids

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]


def _views(
    name: str,
    texts: list[str],
    via: str,
    prompt: str = MODE_ZONE,
    fields: list[tuple[str, ...]] = FIELDS,
    reopened: dict[int, list[tuple[str, ...]]] | None = None,
) -> bool:
    tr, state, task = _r69_run(name, prompt, fields)
    for i, text in enumerate(texts):
        if via == "screen":
            _r69_view(tr, task, text, (reopened or {}).get(i, []))
        else:
            tr._v3.mark_read_back(state, text)
    if via == "screen":
        return _claim(tr, state) == "VERIFIED"
    return all(w.read_back for w in tr._v3.ep(state).writes if not w.superseded)


# -- P1 #1: sibling records never join across their paths ---------------------


def test_r75_a_json_record_names_its_own_identity() -> None:
    assert record_ids('{"a":{"ID":"A","Mode":"Active"}}')["@primary.id"] == {"A"}
    envelope = record_ids('{"Ref":"Beta","ID":"B","record":{"ID":"A","Mode":"X"}}')
    assert envelope["@envelope.id"] == {"B"} and envelope["record.id"] == {"A"}
    assert envelope["@primary.id"] == {"A"} and "id" not in envelope
    owner = current_records('{"ID":"A","Mode":"x","Owner":{"ID":"S"}}')
    assert [record_ids(t)["@primary.id"] for t in owner] == [{"A"}, {"S"}]
    assert record_ids('{"Ref":"Beta","record":{"ID":"A"}}')["@primary.id"] == {"A"}
    assert record_ids("ID: B | Ref: Beta")["@primary.id"] == {"B"}


SIBLING_CASES = [
    # R75 #1: two sibling records, Mode on a's and Zone on b's.
    (
        [
            'Ref: Beta\n{"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}',
            'Ref: Beta\n{"a":{"ID":"A"},"b":{"ID":"B","Zone":"Copper7"}}',
        ],
        False,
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
    # R73 #5, R72 #4: a repeated or moved Ref beside a wrapped record.
    (
        [
            'Ref: Beta\n{"Ref":"Beta","record":{"ID":"A","Mode":"Active"}}',
            '{"record":{"ID":"B","Zone":"Copper7"},"Ref":"Beta"}',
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
    (
        [
            'Ref: Beta\n{"record":{"ID":"A","Mode":"Active"}}',
            "ID: A | Ref: Beta | Zone: Copper7",
        ],
        True,
    ),
    # A record wrapped under a key naming no identity, against a plain one.
    (
        [
            '{"Ref":"Beta","data":{"ID":"A","Mode":"Active"}}',
            "ID: B | Ref: Beta | Zone: Copper7",
        ],
        False,
    ),
    # A record's own ID beside a sub-entity's.
    (
        [
            '{"ID":"A","Ref":"Beta","Mode":"Active","Owner":{"ID":"S"}}',
            '{"ID":"B","Ref":"Beta","Zone":"Copper7","Owner":{"ID":"S"}}',
        ],
        False,
    ),
]


@pytest.mark.parametrize(("texts", "verified"), SIBLING_CASES)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r75_sibling_records_never_join(
    texts: list[str], verified: bool, via: str
) -> None:
    name = f"r75-siblings-{via}-{abs(hash(tuple(texts)))}"
    assert _views(name, texts, via) is verified


# -- P1 #2: a contradiction clears only once a record takes the write ---------


def _cold_case(tmp_path: Path, final: str) -> tuple[str, str]:
    prompt = (
        "Open the record with Name 'Beta' and set Mode to 'Active' and set Flag to"
        " 'Copper7'. Save it."
    )
    name = f"r75-cold-{final[:12]}"
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 6),
        pinned={"name": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Name: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    live.act(_form('{"Name":"Beta","ID":"A","Mode":"Active","Flag":"Copper7"}'), task)
    state = live.get_state("r", name)
    assert all(w.confirmed for w in live._v3.ep(state).writes)
    live.act(_form("Name: Beta", _input("#z", "Zone")), task)
    live.act(_form('{"Name":"Beta","ID":"A","Mode":"Inactive"}'), task)
    live.act(_form('{"Name":"Beta","ID":"B","Mode":"Active"}'), task)
    (mode,) = [w for w in live._v3.ep(state).writes if w.value == "Active"]
    # B is no record Flag may be on with it: Mode stays disproved.
    assert mode.contradicted and mode.record == []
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
    return _claim(live, state), _claim(cold, restored)


def test_r75_a_cold_restart_never_revives_a_disproved_write(tmp_path: Path) -> None:
    final = '{"Name":"Beta","ID":"A","Flag":"Copper7","Zone":"North7"}'
    live, cold = _cold_case(tmp_path, final)
    assert live == cold != "VERIFIED"


def test_r75_a_disproved_write_logs_its_empty_views() -> None:
    tr, state, task = _r69_run("r75-logged", MODE_ZONE, FIELDS)
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Active"}')
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive"}')
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    # Cleared by a later view on a record no write stands against.
    mode.contradicted = False
    rows = tr._v3.record_markers(state)["write_records"]
    assert [row[5] for row in rows if row[1] == mode.field_key] == [[]]


# -- P1 #3: a trailing history block is no record -----------------------------


@pytest.mark.parametrize("indent", ["  ", ""])
def test_r75_a_trailing_history_block_is_no_record(indent: str) -> None:
    text = f'{{"ID":"A","Ref":"Beta"}}\nHistory:\n{indent}{{"ID":"Old"}}'
    assert [record_ids(t)["id"] for t in current_records(text)] == [{"A"}]
    two = text + '\n{"ID":"B","Ref":"Beta"}'
    assert [record_ids(t)["id"] for t in current_records(two)] == [{"A"}, {"B"}]


def test_r75_a_record_with_no_identity_is_still_one() -> None:
    texts = current_records('{"ID":"A","Mode":"x"}\n{"Mode":"y"}')
    assert len(texts) == 2 and "id" not in record_ids(texts[1])


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("indent", ["  ", ""])
def test_r75_a_trailing_history_block_gives_no_candidate(
    second: str, verified: bool, indent: str
) -> None:
    name = f"r75-history-{second}-{len(indent)}"
    tr, state, task = _r69_run(name, MODE_ZONE, FIELDS)
    text = f'{{"ID":"A","Ref":"Beta"}}\nHistory:\n{indent}{{"ID":"Old"}}'
    _r69_view(tr, task, text, [FIELDS[0]])
    _r69_view(tr, task, f'{{"ID":"{second}","Ref":"Beta","Zone":"Copper7"}}')
    assert (_claim(tr, state) == "VERIFIED") is verified


# -- P1 #4: a short labelled value narrows a confirmed write ------------------


@pytest.mark.parametrize("mode", ["On", "Active"])
@pytest.mark.parametrize(("last", "verified"), [("B", False), ("A", True)])
def test_r75_a_short_labelled_value_narrows_a_confirmed_write(
    mode: str, last: str, verified: bool
) -> None:
    prompt = R69_MODE_ZONE.format(mode=mode, zone="Copper7")
    fields = [("#m", "Mode", mode), ("#z", "Zone", "Copper7")]
    texts = [
        "Ref: Beta",
        f"ID: A | Ref: Beta | Mode: {mode}",
        f"ID: {last} | Ref: Beta | Zone: Copper7",
    ]
    name = f"r75-short-{mode}-{last}"
    got = _views(name, texts, "screen", prompt, fields, {0: [fields[0]]})
    assert got is verified


# -- P1 #5: a blank line keeps a record's indented continuation ---------------


BLANK_KEY = (
    '{"Ref":"Beta","ID":"A"}\n\n  Key: X | Ref: Beta | Mode: Active\n'
    '{"Ref":"Beta","ID":"C","Key":"Y"}'
)


@pytest.mark.parametrize(("last", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r75_a_blank_line_keeps_an_identifying_continuation(
    last: str, verified: bool, via: str
) -> None:
    texts = [BLANK_KEY, f'{{"Ref":"Beta","ID":"{last}","Zone":"Copper7"}}']
    assert _views(f"r75-blank-{via}-{last}", texts, via) is verified


def test_r75_a_continuation_past_a_blank_line_is_its_record_s() -> None:
    texts = current_records(BLANK_KEY)
    assert [record_ids(t)["id"] for t in texts] == [{"A"}, {"C"}]
    assert record_ids(texts[0])["key"] == {"X"} and "Mode" in texts[0]


# -- P2 #6: redaction compiles no pattern of a secret -------------------------


CANARY = "SYNTHcanary7Q4ZX"


def _cached() -> list[str]:
    """Every string holding :data:`CANARY` (in any case) a module of
    :mod:`re` or :mod:`openadapt` keeps reachable, this module's constant
    aside."""
    roots: list[Any] = [vars(re), getattr(re, "_cache", {})]
    roots += [getattr(re, "_cache2", {})]
    roots += [
        vars(m) for n, m in list(sys.modules.items()) if n.startswith("openadapt")
    ]
    want = CANARY.casefold()
    seen: set[int] = set()
    found: list[str] = []
    todo = list(roots)
    while todo:
        obj = todo.pop()
        if id(obj) in seen or type(obj).__name__ == "module":
            continue
        seen.add(id(obj))
        if isinstance(obj, str):
            if want in obj.casefold() and obj is not CANARY:
                found.append(obj[:60])
            continue
        if isinstance(obj, re.Pattern):
            if want in str(obj.pattern).casefold():
                found.append(str(obj.pattern)[:60])
            continue
        todo.extend(gc.get_referents(obj))
    return found


def test_r75_redaction_leaves_no_secret_in_a_regex_cache() -> None:
    gc.collect()
    vault = OpaqueCredentialVault({"pw": "".join(CANARY)})
    assert vault.redact("nothing to see here") == "nothing to see here"
    shown = f"pw={CANARY.lower()}; again {CANARY}"
    assert vault.redact(shown) == "pw=vault://pw; again vault://pw"
    del vault
    gc.collect()
    assert not _cached()


# -- P2 #7: a control disproves only the record its text shows ----------------


@pytest.mark.parametrize("control", [False, True])
def test_r75_a_control_disproves_only_the_record_shown(control: bool) -> None:
    texts = [
        '{"ID":"A","Ref":"Beta","Mode":"Active"}\n{"ID":"B","Ref":"Beta","Mode":"Active"}',
        '{"ID":"B","Ref":"Beta","Mode":"Inactive"}',
        '{"ID":"C","Ref":"Beta","Mode":"Active"}',
        '{"ID":"A","Ref":"Beta","Zone":"Copper7"}',
    ]
    reopened = {1: [("#m", "Mode", "Inactive")]} if control else {}
    name = f"r75-control-{control}"
    assert _views(name, texts, "screen", reopened=reopened)


def test_r75_a_control_on_a_screen_naming_no_record_disproves_every_one() -> None:
    tr, state, task = _r69_run("r75-control-all", MODE_ZONE, FIELDS)
    _r69_view(
        tr,
        task,
        '{"ID":"A","Ref":"Beta","Mode":"Active"}\n{"ID":"B","Ref":"Beta","Mode":"Active"}',
    )
    _r69_view(tr, task, "Ref: Beta", [("#m", "Mode", "Inactive")])
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    assert mode.contradicted and mode.record == []


# -- P2 #8: joining views compares by identity, never every pair --------------


def _meets(monkeypatch: pytest.MonkeyPatch, one: list[Any], two: list[Any]) -> int:
    calls = [0]
    meet = rt._meet

    def counted(a: Any, b: Any) -> Any:
        calls[0] += 1
        return meet(a, b)

    monkeypatch.setattr(rt, "_meet", counted)
    try:
        rt._next_views([one], two)
    finally:
        monkeypatch.setattr(rt, "_meet", meet)
    return calls[0]


def _ids(n: int, at: int = 0) -> list[dict[str, frozenset[str]]]:
    return [
        {"id": frozenset({f"R{i}"}), "ref": frozenset({"Beta"})}
        for i in range(at, at + n)
    ]


@pytest.mark.parametrize("shape", ["identical", "sparse", "disjoint"])
def test_r75_joining_views_meets_linearly(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    counts = []
    for n in (256, 512, 1024):
        at = {"identical": 0, "sparse": n - 2, "disjoint": n}[shape]
        counts.append(_meets(monkeypatch, _ids(n), _ids(n, at)))
    # 4x the candidates: about 4x the calls when linear, 16x when quadratic
    # (66,048 / 263,168 / 1,050,624 for identical views before R75).
    assert counts[2] < 6 * counts[0], counts
    assert counts[2] < 4 * 1024, counts


def test_r75_a_sparse_overlap_narrows_to_the_records_shared() -> None:
    assert rt._next_views([_ids(1024)], _ids(1024, 1022)) == [_ids(2, 1022)]


def test_r75_a_view_joined_with_itself_is_itself() -> None:
    view = rt._distinct([{"a": frozenset({"1"})}, {"b": frozenset({"2"})}])
    assert rt._next_views([view], view) == [view]
    narrowed = rt._next_views([_ids(3)], [{"id": frozenset({"R1"})}])
    assert narrowed == [[_ids(3)[1]]]
