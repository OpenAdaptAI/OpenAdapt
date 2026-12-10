"""A form's place compares without the space around it wherever a cold WAL
restores one, a value holding a reader mark is never read back, and a field
reader looks below only for a field ending its line (Codex R87, runtime).

``submitted_form``, a legacy ``reopened_fields`` place and a
``write_records`` locator restored as ``" #form "`` are ``#form``, as the
write restored with them is (:func:`~openadapt.transducer_v3_runtime.
_place`, :func:`~openadapt.transducer_v3_runtime._locator`): a contradiction
logged there still halts, and an older WAL's records still replay. A write
whose value holds ``\\x00``, ``\\x01`` or ``\\x02`` is never read back nor
met by a confirmed write. And an empty field with another field after it
on its line reads nothing below, each blank run read once.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    _R15_CONFIG,
    _R20_DOSE,
    R69_MODE_ZONE,
    _Agent,
    _claim,
    _input,
    _r15_verifier,
    _r19_forms,
    _r69_view,
    _task,
)
from test_transducer_record_identity import _form, _plan
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _strict, _walk
from test_transducer_record_r79 import R71_PROMPT
from test_transducer_record_r80 import _ratios
from test_transducer_record_r86 import _contradicted_in

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fresh_view import value_in_confirmed_writes

# -- P1 #4A: a restored submitted form compares without space -----------------


def _save_only(tmp_path: Path, form: str) -> tuple[str, str]:
    """Save form A with nothing typed, restore ``submitted_form`` as
    ``form``, then reopen A showing ``Dose: 50`` beside a verifier reading
    ``Dose: 5``: the form restored and the claim."""
    wal = tmp_path / "wal.jsonl"
    name = f"r87-save-only-{len(form)}"
    task = {**_task(name), "instruction": _R20_DOSE}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    first = SimplexTransducer(
        _Agent([save_a]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_r19_forms("5", ""), task)

    def edit(d: dict[str, Any]) -> dict[str, Any]:
        return {**d, "submitted_form": form} if "submitted_form" in d else d

    _rewrite(wal, lambda obj: _walk(obj, edit))
    second = SimplexTransducer(
        _Agent([{"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    second.act(_r19_forms("50", "50", reopened=True), task)
    state = second.get_state("r", name)
    return second._v3.ep(state).submitted_form, _claim(second, state)


@pytest.mark.parametrize("form", ["A", " A "])
def test_r87_a_restored_submitted_form_compares_without_space(
    tmp_path: Path, form: str
) -> None:
    # Before R87: (" A ", "VERIFIED") for ``" A "``, Dose 50 in A unread.
    assert _save_only(tmp_path, form) == ("A", "COMPLETED_UNVERIFIED")


# -- P1 #4B: a legacy reopened field's place compares without space ----------


def _legacy(tmp_path: Path, form: str, place: str) -> str:
    """Mode and Zone saved, the WAL rewritten as an older writer logged it:
    each write in ``form`` and ``mode`` reopened ``Pending`` at ``place``
    (``reopened_fields``), then :data:`FINAL` shown cold: the claim."""
    name = "r87-legacy"
    _live, task = _contradicted_in(tmp_path, name, "#form")
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)

    def edit(d: dict[str, Any]) -> dict[str, Any]:
        if "contradicted_fields" in d:
            d = {k: v for k, v in d.items() if not k.startswith("contradicted_")}
            d["reopened_fields"] = [["mode", place, "Pending"]]
        if "field_key" in d and "container" in d:
            d = {**d, "container": form}
        return d

    _rewrite(copy, lambda obj: _walk(obj, edit))
    assert '"reopened_fields"' in copy.read_text()
    cold = _cold(copy)
    _r69_view(cold, task, FINAL)
    return _claim(cold, cold.get_state("r", name))


@pytest.mark.parametrize(
    ("form", "place"),
    [("#form", "#form"), (" #form ", " #form "), ("#form", " #form ")],
)
def test_r87_a_legacy_reopened_place_compares_without_space(
    tmp_path: Path, form: str, place: str
) -> None:
    # Before R87: VERIFIED for a padded place, ``Mode: Pending`` unread.
    assert _legacy(tmp_path, form, place) == "COMPLETED_UNVERIFIED"


def test_r87_a_locator_compares_its_form_without_space() -> None:
    padded = rt._locator((1, "mode", "", "#m", " #form "))
    assert padded == ("1", "mode", "", "#m", "#form")
    assert rt._locator(["1", "k", "d", "s", None]) == ("1", "k", "d", "s", "")


# -- P2 #6: an older WAL's padded locator keeps its record --------------------


def _padded(d: dict[str, Any]) -> dict[str, Any]:
    """As a writer before R86 logged a write in ``" #form "``."""
    rows = d.get("write_records")
    if isinstance(rows, list):
        d = {**d, "write_records": [[*r[:4], " #form ", *r[5:]] for r in rows]}
    if "field_key" in d and "container" in d:
        d = {**d, "container": " #form "}
    return d


def _two_commits(tmp_path: Path, final: str, edit: Any) -> tuple[str, str]:
    """Mode and Flag verified on ``ID: A`` in ``#form`` (commit 1), Zone
    saved (commit 2), the WAL edited by ``edit``, then ``final`` shown live
    and cold: the two claims."""
    name = "r87-two-commits"
    task = {**_task(name), "instruction": R71_PROMPT}
    wal = tmp_path / "wal.jsonl"
    form = {"form": "#form"}
    first = _plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7"))
    live = SimplexTransducer(
        _Agent([first, {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(
        _form("Ref: Beta", _input("#m", "Mode", **form), _input("#f", "Flag", **form)),
        task,
    )
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    assert live.wal.is_commit_verified("r", name, 1)
    live.act(_form("ID: A | Ref: Beta", _input("#z", "Zone", **form)), task)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    if edit is not None:
        _rewrite(copy, lambda obj: _walk(obj, edit))
        assert '" #form "' in copy.read_text()
    assert '"write_records"' in copy.read_text()
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    live.act(_form(final), task)
    cold.act(_form(final), task)
    return _claim(live, live.get_state("r", name)), _claim(
        cold, cold.get_state("r", name)
    )


@pytest.mark.parametrize("edit", [None, _padded], ids=["as-logged", "padded"])
@pytest.mark.parametrize(
    ("record", "claim"), [("A", "VERIFIED"), ("B", "COMPLETED_UNVERIFIED")]
)
def test_r87_an_older_wal_s_padded_locator_keeps_its_record(
    tmp_path: Path, edit: Any, record: str, claim: str
) -> None:
    final = f"ID: {record} | Ref: Beta | Mode: Active | Zone: North7"
    # Before R87: cold COMPLETED_UNVERIFIED on A for the padded WAL, every
    # write's record left out as its row named no write restored.
    assert _two_commits(tmp_path, final, edit) == (claim, claim)


# -- P1 #5: a value holding a reader mark is never read back ------------------


def _mode_as(mode: str) -> tuple[str, str, list[tuple[str, ...]]]:
    text = json.dumps({"ID": "A", "Ref": "Beta", "Mode": mode, "Zone": "Copper7"})
    prompt = R69_MODE_ZONE.format(mode=mode, zone="Copper7")
    return text, prompt, [("#m", "Mode", mode), ("#z", "Zone", "Copper7")]


@pytest.mark.parametrize("mark", ["\x00", "\x01", "\x02"])
def test_r87_a_value_holding_a_reader_mark_is_never_read_back(mark: str) -> None:
    mode = f"A{mark}B"
    text, prompt, fields = _mode_as(mode)
    assert not _strict(text, [
        ("record", "record_identity", "Ref", "Beta"),
        ("write:mode", "write", "Mode", mode),
        ("write:zone", "write", "Zone", "Copper7"),
    ])  # fmt: skip
    name = f"r87-mark-{ord(mark)}"
    # Before R87: True on both, ``Mode`` read back under its own field.
    assert not _views(f"{name}-screen", [text], "screen", prompt, fields)
    assert not _views(f"{name}-read-back", [text], "read_back", prompt, fields)
    assert not rt._read_back_in(rt.SavedWrite("mode", mode, 1), text)
    assert not value_in_confirmed_writes(mode, [mode])


def test_r87_a_value_with_no_reader_mark_is_read_back() -> None:
    text, prompt, fields = _mode_as("AB")
    assert _views("r87-plain-screen", [text], "screen", prompt, fields)
    assert _views("r87-plain-read-back", [text], "read_back", prompt, fields)
    assert value_in_confirmed_writes("AB", ["AB"])


# -- P2 #11A: a field reads below only when it ends its line ------------------


def _looked_below(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    rows = [0]
    real = rt._below

    def counted(lines: Any, at: int, filled: dict[int, int]) -> str:
        before = len(filled)
        got = real(lines, at, filled)
        rows[0] += len(filled) - before + 1
        return got

    monkeypatch.setattr(rt, "_below", counted)
    try:
        text = " | ".join(["Mode:"] * n) + "\n" * (n + 1) + "Active"
        values = rt._field_values(text, "Mode")
        assert values == [""] * (n - 1) + ["active"]
    finally:
        monkeypatch.undo()
    return rows[0]


def test_r87_a_field_reads_below_only_ending_its_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_looked_below(monkeypatch, n) for n in (32, 64, 128)]
    # Before R87: 1,056 / 4,160 / 16,512 rows looked at, every empty field
    # searching below before asking whether it ends its line.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * 128 + 4, counts
    assert rt._field_values("Mode: | Zone: x\nActive", "Mode") == [""]
    assert rt._field_values("Mode:\n\n\nActive", "Mode") == ["active"]
    text = "Zone\t\n\nCopper7\nMode:\n\nActive"
    assert rt._field_values(text, "Zone") == ["copper7"]
    assert rt._field_values(text, "Mode") == ["active"]


def test_r87_each_blank_run_is_read_once() -> None:
    rows = ["Mode:", "", "", "Active", "", "Zone"]
    filled: dict[int, int] = {}
    assert rt._below(rows, 1, filled) == "Active"
    assert filled == {1: 3, 2: 3, 3: 3}
    assert rt._below(rows, 2, filled) == "Active"
    assert rt._below(rows, 4, filled) == "Zone"
    assert rt._below(rows, 6, filled) == ""
