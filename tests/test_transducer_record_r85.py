"""Every row an inline history header holds is history, a WAL locator is
restored as validated and once, a label above a plain row takes its value,
a history field before an inline header stays, no synthetic separator is a
pin, the WAL's text place survives any vault, and archived subheadings,
look-ups, fallback folds and archive sweeps stay linear (Codex R85).

``Note: x | History:`` heads every row indented below it as ``History:``
alone does, the second as the first. A ``contradicted_fields`` locator is
restored as it is validated (``" #form "`` as ``#form``), each once
however often it is logged. ``Note: x | Ref:`` right above ``Beta | ID:
A`` binds ``Beta`` to ``Ref`` read apart as whole. ``Previous Balance: 5 |
History:`` keeps ``Previous Balance: 5`` for the records below the block.
:data:`~openadapt.transducer_fields.FIELD_BARRIER` never shows a literal
NUL pin. The WAL's ``\\x00text`` place is logged as is whatever a vault
holds (``text``). And a note over many archived subheadings is kept once,
a look-up reads each row once, a fallback fold reads a shared envelope
once, and an archive sweep tests a line above it once.
"""

from __future__ import annotations

import bisect
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_transducer_fresh_view import _Agent, _claim, _input, _r69_view, _screen, _task
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _run, _strict, _walk
from test_transducer_record_r80 import CURRENCY, _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r83 import _json_parts_chars, _pins_apart
from test_transducer_record_r84 import INLINE_REF, OBLIGATIONS, _read_back_on

from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import SimplexTransducer, WriteAheadSagaLog

# -- P1 #1: every row an inline history header holds is history --------------

SECOND_ROW = (
    'Note: x | History:\n  {"ID":"X"}\n'
    '  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '{"ID":"B","Ref":"Beta"}'
)
SECOND_ROWS = [SECOND_ROW, SECOND_ROW.replace("History:", "History: ")]


@pytest.mark.parametrize("text", SECOND_ROWS, ids=["plain", "nbsp"])
def test_r85_every_row_under_inline_history_is_history(text: str) -> None:
    # Before R85: True, the second row read as current.
    assert not _strict(text, OBLIGATIONS)
    rows, found, _places, blocks = tf._records(text)
    assert tf._past(text, rows, found, blocks) == {1, 2}
    assert '"ID":"A"' not in tf.current_fields(text)


@pytest.mark.parametrize("via", ["screen", "read_back"])
@pytest.mark.parametrize("text", SECOND_ROWS, ids=["plain", "nbsp"])
def test_r85_every_row_under_inline_history_never_reads_back(
    via: str, text: str
) -> None:
    assert not _views(f"r85-second-{via}-{len(text)}", [text], via)


def test_r85_an_inline_history_header_heads_its_block() -> None:
    assert tf._heads_history("Note: x | History:")
    assert tf._heads_history("Note: x | History: ")
    assert tf._heads_history("History:")
    assert not tf._heads_history("Note: x | History: Old")
    assert not tf._heads_history("Note: x | Ref:")
    assert not tf._heads_history("Previous Balance: | Ref:")


# -- P1 #2, P2 #11: a WAL locator is restored as validated, and once ---------


def _mode_contradicted(tmp_path: Path, name: str) -> tuple[Any, dict[str, Any]]:
    """Mode and Zone saved in ``#form``, then ``Mode: Inactive`` shown beside
    Mode controls in ``#form`` showing ``Inactive`` and ``Pending``."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    live = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
    )
    task = {**_task(name), "instruction": MODE_ZONE}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "", form="#form") for f in FIELDS]
    live.act(_screen(*inputs, save, text="Ref: Beta"), task)
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive",
              [("#m", "Mode", "Inactive", "#form"),
               ("#m2", "Mode", "Pending", "#form")])  # fmt: skip
    return live, task


def _edited_cold(tmp_path: Path, fix: Any) -> Any:
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    _rewrite(copy, lambda obj: _walk(obj, fix))
    return _cold(copy), copy.read_text()


def test_r85_a_padded_locator_restores_as_validated(tmp_path: Path) -> None:
    name = "r85-padded"
    live, task = _mode_contradicted(tmp_path, name)

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        places = d.get("contradicted_fields")
        if not isinstance(places, list):
            return d
        return {**d, "contradicted_fields": [
            [m[0], f" {m[1]} "] if m[1] == "#form" else m for m in places
        ]}  # fmt: skip

    cold, logged = _edited_cold(tmp_path, fix)
    assert '"mode", " #form "' in logged
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R85: cold VERIFIED, ``" #form "`` validated as ``#form`` and
    # restored as itself, no write's container.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


def test_r85_duplicate_locators_restore_once(tmp_path: Path) -> None:
    name = "r85-duplicates"
    _mode_contradicted(tmp_path, name)

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        values = d.get("contradicted_values")
        if not isinstance(values, list) or not values:
            return d
        m = next(v for v in values if v[1] == "#form")
        return {
            **d,
            "contradicted_fields": [[m[0], m[1]]] * 128,
            "contradicted_values": [[*m[:3], i] for i in range(128)],
        }

    cold, _logged = _edited_cold(tmp_path, fix)
    state = cold.get_state("r", name)
    cold._v3.off_record_commits(state)
    # Before R85: 16,384, each copy of the locator restoring all 128.
    assert len(cold._v3.ep(state).reopened_fields) == 128


# -- P2 #3: a label above a plain row takes the row's value ------------------

PLAIN_ROW = (
    "Note: x | Ref:\n  Beta | ID: A | Mode: Active | Zone: Copper7\n"
    '{"ID":"B","Ref":"Beta"}'
)


def test_r85_a_label_above_a_plain_row_takes_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reads_as_whole(monkeypatch, PLAIN_ROW)
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.current_records(PLAIN_ROW)]
    assert whole == [True, True]
    # Before R85: [False, True], the heading read apart from the row.
    assert _pins_apart(PLAIN_ROW) == whole
    assert _strict(PLAIN_ROW, OBLIGATIONS)
    # A JSON row between still takes the label (R84 #2).
    assert _pins_apart(INLINE_REF) == [False, True]


# -- P2 #4: a field before an inline history header stays --------------------

PREVIOUS = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:previous", "write", "Previous Balance", "5"),
]
BEFORE_HISTORY = 'Previous Balance: 5 | History:\n  {"ID":"X"}\nRef: Beta\n{"ID":"B"}'


def test_r85_a_field_before_inline_history_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R85: False, the whole heading line left out of what B reads.
    assert _strict(BEFORE_HISTORY, PREVIOUS)
    assert not _strict(BEFORE_HISTORY.replace(": 5", ": 6"), PREVIOUS)
    now = tf.current_fields(BEFORE_HISTORY)
    assert now.startswith("Previous Balance: 5\n") and '"X"' not in now, now
    monkeypatch.setattr(tob, "json_record_parts",
                        lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
    assert _strict(BEFORE_HISTORY, PREVIOUS)


# -- P2 #5: the field barrier is no NUL a pin may ask for --------------------


def test_r85_a_field_barrier_shows_no_nul_pin() -> None:
    # Before R85: [True, True], ``Mode`` and ``Zone`` parted by ``\x00``.
    assert _read_back_on("\x00", "Mode: Active\nZone: Copper7") == [False, False]
    assert not rt._pins_in("Mode: Active\nZone: Copper7", {"ref": "\x00"})[0]
    assert not rt._pins_in("Mode: Active\nZone: Copper7", {"ref": "a\x00b"})[0]


# -- P2 #6: the WAL's text place survives a vault holding ``text`` -----------


def test_r85_the_text_place_survives_any_vault(tmp_path: Path) -> None:
    name = "r85-vault-text"
    live, task = _run(tmp_path / "wal.jsonl", name, vault={"pw": "text"})
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive")
    logged = (tmp_path / "wal.jsonl").read_text()
    assert json.dumps(rt._TEXT) in logged and "vault://" not in logged
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    cold = _cold(copy, vault={"pw": "text"})
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R85: cold COMPLETED_UNVERIFIED, ``\x00text`` logged as
    # ``\x00vault://pw``, a place no restart reads.
    assert claims == ["VERIFIED"] * 2, claims


# -- P2 #7: a note over archived subheadings is kept once --------------------


def _subheadings(n: int) -> str:
    lines = ["History:", "  Note: " + "x" * (16 * n)]
    for i in range(n):
        lines += [f"  Section{i}:", f'    {{"ID":"H{i}","Ref":"Beta"}}']
    return "\n".join([*lines, '{"ID":"A"}', '{"ID":"B"}'])


def test_r85_a_note_over_archived_subheadings_is_kept_once() -> None:
    counts = [_json_parts_chars(_subheadings(n)) for n in (64, 128, 256)]
    # Before R85: 67,519 / 266,139 / 1,056,667 chars.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_subheadings(256)), counts
    assert not _strict(_subheadings(4), OBLIGATIONS)


# -- P2 #8: a look-up reads each candidate row once --------------------------


def _bisects(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    fs = frozenset
    view = []
    for i in range(n):
        view += [{"id": fs([str(i)]), "ref": fs(["Y"])},
                 {"id": fs(["B"]), "ref": fs(["X"])}]  # fmt: skip
    calls = [0]

    def counted(fn: Any) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            calls[0] += 1
            return fn(*a, **k)

        return call

    monkeypatch.setattr(rt, "bisect", SimpleNamespace(
        bisect_left=counted(bisect.bisect_left),
        bisect_right=counted(bisect.bisect_right),
    ))  # fmt: skip
    try:
        ids = {"ref": fs(["X"]), "id": fs(str(i) for i in range(n))}
        assert not rt._Index(view).meets_any(ids)
    finally:
        monkeypatch.undo()
    return calls[0]


def test_r85_a_look_up_reads_each_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [_bisects(monkeypatch, n) for n in (32, 64, 128)]
    # Before R85: 1,088 / 4,224 / 16,640 values visited.
    assert all(c <= 4 * n for c, n in zip(counts, (32, 64, 128))), counts


# -- P2 #9: a fallback fold reads a shared envelope once ---------------------


def _envelope(n: int) -> str:
    env: dict[str, Any] = {f"Currency option{i}": "USD" for i in range(n)}
    for i in range(n):
        env[f"g{i}"] = {
            "Note": "x",
            "a": {"ID": f"A{i}", "Ref": "Beta"},
            "b": {"ID": f"B{i}", "Ref": "Beta"},
        }
    return json.dumps(env)


def _envelope_reads(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    reads = [0]

    class Counted(dict):  # type: ignore[type-arg]
        def items(self) -> Any:
            for kv in super().items():
                reads[0] += 1
                yield kv

        def values(self) -> Any:
            for v in super().values():
                reads[0] += 1
                yield v

        def __iter__(self) -> Any:
            for k in super().__iter__():
                reads[0] += 1
                yield k

    real = tob._write_verdicts

    def counted(*a: Any, **k: Any) -> Any:
        got = real(*a, **k)
        return Counted(got) if isinstance(got, dict) else got

    monkeypatch.setattr(tob, "_write_verdicts", counted)
    try:
        assert not _strict(_envelope(n), CURRENCY)
    finally:
        monkeypatch.undo()
    return reads[0]


def test_r85_a_fallback_fold_reads_a_shared_envelope_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_envelope_reads(monkeypatch, n) for n in (16, 32, 64)]
    # Before R85: 256 / 1,024 / 4,096 entries read.
    assert all(c <= 4 * n for c, n in zip(counts, (16, 32, 64))), counts


# -- P2 #10: an archive sweep tests a line above it once ---------------------


def _swept(monkeypatch: pytest.MonkeyPatch, n: int, blocks: bool = False) -> int:
    note = "Note: " + "x" * (16 * n)
    rows = [f'  {{"ID":"H{i}"}}' for i in range(n)]
    if blocks:  # a block of its own for each row, one after another
        rows = [x for r in rows for x in ("History:", r)]
    text = "\n".join([note, "History:", *rows, '{"ID":"A"}'])
    calls = [0]
    real = tf._history_heading

    def counted(line: str, *a: Any, **k: Any) -> Any:
        calls[0] += line == note
        return real(line, *a, **k)

    monkeypatch.setattr(tf, "_history_heading", counted)
    try:
        tf.current_fields(text)
    finally:
        monkeypatch.undo()
    return calls[0]


def test_r85_an_archive_sweep_tests_a_line_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for blocks in (False, True):
        counts = [_swept(monkeypatch, n, blocks) for n in (32, 64, 128)]
        # Before R85: 33 / 65 / 129.
        assert all(c <= 2 for c in counts), (blocks, counts)
    text = "Note: x\nAudit log:\n\nHistory:\n  Dose: 2\nHistory:\n  Dose: 3\nZone: 1"
    assert tf.current_fields(text).split("\n") == ["Note: x", *[""] * 6, "Zone: 1"]
