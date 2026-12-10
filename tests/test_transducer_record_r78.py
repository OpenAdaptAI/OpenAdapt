"""A sub-entity is read apart however deep a wrapper holds it, a history row
never brings back what the pin's record left out, a contradiction no digest
names stays one across any number of restarts, a WAL keeps its own keys
whatever a vault holds, a child never vetoes its parent's pin, no value is
compiled as a pattern, and read-backs are judged in linear time however
their rows name themselves (Codex R78).

A child object holding, at any depth, an object naming an identity of its
own is a sub-entity (``Owner`` of ``{"ID": "A", ..., "Owner": {"Details":
{"ID": "S"}}}``). The record the pins are on is read from the text the pins
were checked on, history and all left out, never the whole text again. A
marker restored with no digest (a WAL from before digests, an empty value,
an R77 digest of nothing) is digested as none at every checkpoint, so two
of them never come back as one echoing the other. ``.`` echoes no empty
text. A WAL's keys are never redacted, only what they hold. The pins are
checked on each record, so a sub-entity's ``ID`` never stands against its
parent's. A value is found by plain string comparison. Indexed look-ups
keep each candidate missing a key beside each bucket, contradictions are
checked by look-up, shared text is read once, never copied into every
record, and a joint search goes deep first.
"""

from __future__ import annotations

import gc
import json
import shutil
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
from test_transducer_record_r77 import _held

from openadapt import _evidence
from openadapt import transducer_fields as tf
from openadapt import transducer_fresh_view as fv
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

OBLIGATIONS = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:mode", "write", "Mode", "Active"),
    ("write:zone", "write", "Zone", "Copper7"),
]


def _strict(text: str, obligations: list[tuple[str, ...]] = OBLIGATIONS) -> bool:
    obs = [CompiledFieldObligation(*o) for o in obligations]
    return diff_readback_against_obligations(obs, text).all_verified


# -- P1 #1: a wrapper never hides a child's record boundary -------------------

NESTED_CASES = [
    ('{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"Details":{"ID":"S",'
     '"Mode":"Active","Zone":"Copper7"}}}', False),
    ('{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"a":{"b":{"ID":"S",'
     '"Mode":"Active","Zone":"Copper7"}}}}', False),
    ('{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"Note":"x","Details":'
     '{"ID":"S","Mode":"Active","Zone":"Copper7"}}}', False),
    ('{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7","Owner":'
     '{"Details":{"ID":"S"}}}', True),
]  # fmt: skip


@pytest.mark.parametrize(("text", "verified"), NESTED_CASES)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r78_a_wrapped_child_is_a_record_of_its_own(
    text: str, verified: bool, via: str
) -> None:
    assert _views(f"r78-nested-{via}-{abs(hash(text))}", [text], via) is verified
    assert _strict(text) is verified


def test_r78_a_wrapped_child_is_projected_alone() -> None:
    parent, child = current_records(
        '{"ID":"A","Ref":"Beta","Title":"P","Owner":{"Details":{"ID":"S","Mode":"x"}}}'
    )
    assert "Mode" not in parent and '"S"' not in parent
    assert record_ids(parent)["@primary.id"] == {"A"}
    assert record_ids(child)["@primary.id"] == {"S"} and "Mode" in child
    # A wrapper holding no identity anywhere is the record's own field.
    assert (
        len(current_records('{"ID":"A","Ref":"Beta","Addr":{"City":{"N":"x"}}}')) == 1
    )


# -- P1 #2: a history row never restores what the pin's record left out ------

CHILD = '{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"ID":"S","Mode":"Active","Zone":"Copper7"}}'  # fmt: skip


@pytest.mark.parametrize(
    "history",
    ['\nHistory:\n  {"ID":"archived"}', '\nHistory:\n{"ID":"archived","Mode":"x"}'],
)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r78_a_history_row_never_brings_back_a_sub_entity(
    history: str, via: str
) -> None:
    text = CHILD + history
    assert _views(f"r78-history-{via}-{abs(hash(text))}", [text], via) is False
    pins = {"ref": "Beta"}
    assert rt._shows_pins(text, pins)
    assert "Copper7" not in rt._on_pins(text, pins)


# -- P1 #3, #4, P2 #5, P1 #6: restored markers and the WAL's own keys --------


def _run(
    wal: Path, name: str, vault: dict[str, str] | None = None
) -> tuple[SimplexTransducer, dict[str, Any]]:
    """A transducer saving Mode and Zone on ``Beta`` with its WAL at ``wal``."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    if vault:
        tr.vault = OpaqueCredentialVault(vault)
    task = {**_task(name), "instruction": MODE_ZONE}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "") for f in FIELDS]
    tr.act(_screen(*inputs, save, text="Ref: Beta"), task)
    return tr, task


def _cold(path: Path, vault: dict[str, str] | None = None) -> SimplexTransducer:
    tr = SimplexTransducer(
        _Agent([{"type": "click"}] * 4),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(path),
    )
    if vault:
        tr.vault = OpaqueCredentialVault(vault)
    return tr


def _rewrite(path: Path, edit: Any) -> None:
    lines = [json.dumps(edit(json.loads(x))) for x in path.read_text().splitlines()]
    path.write_text("".join(f"{x}\n" for x in lines))


def _walk(obj: Any, fn: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _walk(v, fn) for k, v in fn(obj).items()}
    if isinstance(obj, list):
        return [_walk(v, fn) for v in obj]
    return obj


FINAL = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'


def _restarts(
    tmp_path: Path, name: str, text: str, control: str, edit: Any = None
) -> tuple[str, str, str]:
    """Show ``text`` beside a reopened Mode control showing ``control``, then
    (the WAL edited by ``edit``) restart, check the record on ``ID: A`` and
    restart again: the claim live, after one restart, and after two."""
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, text, [("#m", "Mode", control)])
    one = tmp_path / "one.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", one)
    if edit is not None:
        _rewrite(one, edit)
    first = _cold(one)
    _r69_view(first, task, '{"ID":"A","Ref":"Beta"}')
    two = tmp_path / "two.jsonl"
    shutil.copy(one, two)
    second = _cold(two)
    for tr in (live, first, second):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, first, second)]
    return claims[0], claims[1], claims[2]


def _legacy(obj: Any) -> Any:
    return _walk(
        obj, lambda d: {k: v for k, v in d.items() if k != "contradicted_values"}
    )


@pytest.mark.parametrize(
    ("text", "control", "edit"),
    [
        ('{"ID":"A","Ref":"Beta","Mode":"Inactive"}', "Inactive", _legacy),
        ('{"ID":"A","Ref":"Beta","Mode":"Inactive"}', "Pending", _legacy),
        ('{"ID":"A","Ref":"Beta","Mode":""}', "", None),
    ],
)
def test_r78_a_second_restart_never_makes_an_echo(
    tmp_path: Path, text: str, control: str, edit: Any
) -> None:
    live, first, second = _restarts(
        tmp_path, f"r78-twice-{control}", text, control, edit
    )
    assert first != "VERIFIED" and second != "VERIFIED", (live, first, second)


def test_r78_a_bare_marker_is_digested_as_none() -> None:
    ep = rt.V3EpisodeState()
    for v in (rt._RestoredDigest(), rt._RestoredDigest(""), "", "  "):
        assert rt._echo_digest(ep, "mode", rt._TEXT, v, 1) == ""
        assert rt._echo_digest(ep, "mode", "#m", v, 1) == ""
    # A restored digest is kept as it was, never digested again (told by
    # its type since R79, never its text).
    assert rt._echo_digest(ep, "mode", rt._TEXT, rt._RestoredDigest("ab"), 1) == "ab"


def test_r78_an_r77_digest_of_nothing_restores_as_none(tmp_path: Path) -> None:
    """R77 logged ``""`` as a salted digest of ``""``: restored, it echoes
    nothing, as a digest of nothing logged now does."""
    salts: list[str] = []

    def r77(obj: Any) -> Any:
        def fix(d: dict[str, Any]) -> dict[str, Any]:
            if isinstance(d.get("write_record_salt"), str):
                salts.append(d["write_record_salt"])
            if "contradicted_values" in d and salts:
                d = {**d, "contradicted_values": [
                    [m[0], m[1], m[2] or rt._identity_digest(salts[-1], rt._CONTRADICTED, ""), m[3]]
                    for m in d["contradicted_values"]
                ]}  # fmt: skip
            return d

        return _walk(obj, fix)

    text = '{"ID":"A","Ref":"Beta","Mode":""}'
    live, first, second = _restarts(tmp_path, "r78-r77-empty", text, "", r77)
    assert salts
    assert (live, first, second) == (live, live, live) and live != "VERIFIED"


def test_r78_a_period_never_echoes_empty_text(tmp_path: Path) -> None:
    assert not rt._echoes(".", "") and not rt._echoes("", ".")
    assert not rt._echoes("..", "") and not rt._echoes(".", ".")
    assert rt._echoes("Inactive.", "Inactive") and rt._echoes("Inactive", "Inactive")
    text = '{"ID":"A","Ref":"Beta","Mode":""}'
    live, first, second = _restarts(tmp_path, "r78-period", text, ".")
    assert live == first == second != "VERIFIED", (live, first, second)


@pytest.mark.parametrize("secret", ["contradicted", "fields", "values", "selector"])
def test_r78_a_vault_never_redacts_a_wal_key(tmp_path: Path, secret: str) -> None:
    vault = {"pw": secret}
    name = f"r78-vault-{secret}"
    live, task = _run(tmp_path / "wal.jsonl", name, vault)
    _r69_view(live, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive"}',
              [("#m", "Mode", "Pending")])  # fmt: skip
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    logged = copy.read_text()
    for key in ("contradicted_fields", "contradicted_values", "contradicted_writes"):
        assert f'"{key}"' in logged
    cold = _cold(copy, vault)
    _r69_view(live, task, FINAL)
    _r69_view(cold, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    assert claims[0] == claims[1] != "VERIFIED", claims
    # A secret a value holds is still redacted, its key kept.
    vault_ = OpaqueCredentialVault({"pw": "s3cr3tvalue"})
    out = vault_.redact_values(
        {"s3cr3tvalue": ["x s3cr3tvalue"], "k": ("s3cr3tvalue",)}
    )
    assert out == {"s3cr3tvalue": ["x vault://pw"], "k": ("vault://pw",)}


# -- P2 #7: a child never vetoes its parent's pin ----------------------------


def _pinned_run(name: str) -> tuple[SimplexTransducer, Any, dict[str, Any]]:
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6), pinned={"id": "A01"}
    )
    task = {**_task(name), "instruction": MODE_ZONE.replace("Ref 'Beta'", "ID 'A01'")}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "") for f in FIELDS]
    tr.act(_screen(*inputs, save, text="ID: A01"), task)
    return tr, tr.get_state("r", name), task


PIN_CASES = [
    ('{"ID":"A01","Mode":"Active","Zone":"Copper7","Owner":{"ID":"S02"}}', True),
    ('{"ID":"A01","Mode":"Active","Zone":"Copper7","Owner":{"Info":{"ID":"S02"}}}',
     True),
    # The writes only the child shows, or another record beside: never.
    ('{"ID":"A01","Title":"x","Owner":{"ID":"S02","Mode":"Active","Zone":"Copper7"}}',
     False),
    ('{"ID":"A01","Mode":"Active","Zone":"Copper7"}\n{"ID":"S02","Mode":"x"}', False),
    ('{"ID":"S02","Mode":"Active","Zone":"Copper7","Owner":{"ID":"A01"}}', False),
]  # fmt: skip


@pytest.mark.parametrize(("text", "verified"), PIN_CASES)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r78_a_child_never_vetoes_the_parent_pin(
    text: str, verified: bool, via: str
) -> None:
    tr, state, task = _pinned_run(f"r78-pin-{via}-{abs(hash(text))}")
    if via == "screen":
        _r69_view(tr, task, text)
        assert (_claim(tr, state) == "VERIFIED") is verified
    else:
        tr._v3.mark_read_back(state, text)
        assert all(w.read_back for w in tr._v3.ep(state).writes) is verified
    obligations = [("record", "record_identity", "ID", "A01"), *OBLIGATIONS[1:]]
    assert _strict(text, obligations) is verified


# -- P2 #8: no value is compiled as a pattern ---------------------------------

CANARY = "syntheticr78qx9canary"


def test_r78_a_requested_value_leaves_no_pattern() -> None:
    gc.collect()
    shown = "".join(CANARY)
    fields = [("#m", "Mode", shown), ("#z", "Zone", "Copper7")]
    prompt = MODE_ZONE.replace("'Active'", f"'{shown}'")
    tr, state, task = _r69_run("r78-canary", prompt, fields)
    tr.vault = OpaqueCredentialVault({"pw": "".join(CANARY)})
    _r69_view(tr, task, f'{{"ID":"A","Ref":"Beta","Mode":"{shown}","Zone":"Copper7"}}')
    tr._v3.mark_read_back(state, f"Ref: Beta\nMode: {shown}\nZone: Copper7")
    assert _claim(tr, state)
    del tr, state, task, shown, fields, prompt
    gc.collect()
    assert not _held(CANARY)


@pytest.mark.parametrize(
    ("value", "text", "spans"),
    [
        ("Ada Quill", "x ada   QUILL y", [(2, 13)]),
        ("ada", "Ada-Quill", []),
        ("ada", "ada.b ada", [(6, 9)]),
        ("12", "12:30 12", [(6, 8)]),
        ("σ", "Σ ς", [(0, 1), (2, 3)]),
        ("", "x", []),
    ],
)
def test_r78_spans_match_as_strings(value: str, text: str, spans: Any) -> None:
    assert _evidence._spans(value, text) == spans


def test_r78_a_fresh_view_token_is_a_string_match() -> None:
    assert fv.has_whole_token("Active", "Mode: Active.")
    assert not fv.has_whole_token("Active", "Mode: Active-x")
    assert not fv.has_whole_token("Active", "Mode: .Active")
    assert not fv.has_whole_token("Active", "Mode: Active.v")
    assert fv.has_whole_token("Active", "Active")


# -- P2 #9, #10, #12: indexed joins, contradictions, depth first ------------


def _count(monkeypatch: pytest.MonkeyPatch, fn: Any, only: str = "") -> int:
    """How many times ``fn()`` meets two candidates (:func:`rt._meet`),
    inside ``only`` (a runtime function's name) alone when given."""
    calls, inside = [0], [not only]
    meet = rt._meet

    def counted(a: Any, b: Any) -> Any:
        calls[0] += inside[0]
        return meet(a, b)

    monkeypatch.setattr(rt, "_meet", counted)
    if only:
        inner = getattr(rt, only)

        def scoped(*a: Any, **k: Any) -> Any:
            inside[0] = True
            try:
                return inner(*a, **k)
            finally:
                inside[0] = False

        monkeypatch.setattr(rt, only, scoped)
    try:
        fn()
    finally:
        monkeypatch.undo()
    return calls[0]


def _linear(counts: list[int], n0: int) -> None:
    # Each doubling of the rows at most doubles the count, plus a little.
    assert counts[1] <= 2.2 * counts[0] + 64 and counts[2] <= 2.2 * counts[1] + 64, (
        counts
    )
    assert counts[2] <= 64 * 4 * n0, counts


def _mixed_meets(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    tr, state, _t = _r69_run(f"r78-mixed-{n}", MODE_ZONE, FIELDS)
    rows = [f'{{"{"Key" if i == 0 else "ID"}":"R{i}","Ref":"Beta","Mode":"Active",'
            f'"Zone":"Copper7"}}' for i in range(n)]  # fmt: skip
    tr._v3.mark_read_back(state, "\n".join(rows))
    wrapped = "\n".join(f'{{"record":{r}}}' for r in rows)
    calls = _count(monkeypatch, lambda: tr._v3.mark_read_back(state, wrapped))
    assert all(w.read_back for w in tr._v3.ep(state).writes)
    return calls


def test_r78_one_row_missing_a_key_keeps_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R78: 18,812 / 70,536 / 289,272.
    _linear([_mixed_meets(monkeypatch, n) for n in (64, 128, 256)], 64)


def test_r78_an_index_keeps_who_misses_a_key() -> None:
    view = [
        {"id": frozenset({"A"})},
        {"key": frozenset({"K"})},
        {"id": frozenset({"B"})},
    ]
    index = rt._Index(view)
    assert index.partners({"id": frozenset({"A"})}) == view[:2]
    assert index.partners({"key": frozenset({"K"})}) == view
    assert index.partners({"ref": frozenset({"x"})}) == view


def _disprove_meets(monkeypatch: pytest.MonkeyPatch, n: int, overlap: bool) -> int:
    """``_meet`` calls inside :func:`rt._disprove` reading ``n`` rows, then
    ``n`` other rows showing Mode as ``Inactive``, every other one of them
    one read before (``overlap``) or none."""
    tr, state, _t = _r69_run(f"r78-disprove-{n}-{overlap}", MODE_ZONE, FIELDS)
    first = "\n".join(
        f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}'
        for i in range(n)
    )
    tr._v3.mark_read_back(state, first)
    then = "\n".join(
        f'{{"ID":"{"R" if overlap and i % 2 else "S"}{i}","Ref":"Beta",'
        f'"Mode":"Inactive","Zone":"Copper7"}}'
        for i in range(n)
    )
    return _count(monkeypatch, lambda: tr._v3.mark_read_back(state, then), "_disprove")


@pytest.mark.parametrize("overlap", [False, True])
def test_r78_contradictions_are_looked_up(
    monkeypatch: pytest.MonkeyPatch, overlap: bool
) -> None:
    # Before R78 (no overlap): 4,096 / 16,384 / 65,536; with every other row
    # read before, one meet for each of those until R82, none since: the
    # keys' places are stepped together (:meth:`rt._Index.meets_any`).
    counts = [_disprove_meets(monkeypatch, n, overlap) for n in (64, 128, 256)]
    _linear(counts, 64)
    assert counts == [0, 0, 0], counts


@pytest.mark.parametrize("n", [4096, 4097, 5000])
def test_r78_a_joint_search_goes_deep_first(n: int) -> None:
    tr, state, _t = _r69_run(f"r78-deep-{n}", MODE_ZONE, FIELDS)
    rows = "\n".join(
        f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}'
        for i in range(n)
    )
    tr._v3.mark_read_back(state, rows)
    assert all(w.read_back for w in tr._v3.ep(state).writes)


def test_r78_jointly_finds_a_match_in_few_steps() -> None:
    n = 6000
    view = [{"@primary.id": frozenset({f"R{i}"})} for i in range(n)]
    assert rt._jointly([view, view, view]) is True


# -- P2 #11: shared text is read once, never copied into every record ---------


def _materialized(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    rows = []
    for i in range(n):
        rows.append(f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active"}}')
        rows.append(f"Seen by: clerk{i}")
    text = "\n".join(rows)
    total = [0]
    joined = tf._joined

    def counted(*a: Any) -> str:
        out = joined(*a)
        total[0] += len(out)
        return out

    monkeypatch.setattr(tf, "_joined", counted)
    try:
        assert rt._shows_pins(text, {"ref": "Beta"})
        assert "R0" in rt._on_pins(text, {"ref": "Beta"})
    finally:
        monkeypatch.undo()
    return total[0]


def test_r78_shared_text_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [_materialized(monkeypatch, n) for n in (128, 256, 512)]
    # Before R78: quadratic, the shared lines copied into every record.
    assert counts[1] <= 2.2 * counts[0] and counts[2] <= 2.2 * counts[1], counts
