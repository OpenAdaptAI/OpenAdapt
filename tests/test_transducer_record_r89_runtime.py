"""No value a screen shows holding a reader mark ever stands for a write, a
live form named by no text is a form not known, a WAL member or write
logged in no shape it should be leaves every write contradicted, a legacy
field logged with no label stands against every write, and a tab field
asks only where its line's text ends (Codex R89, runtime).

``{"Memo": "Active\\x00B"}`` shown beside a write of ``Mode=Active``
confirms nothing live or cold (:func:`~openadapt.transducer_v3_runtime.
_verbatim_in`). A Save button whose ``form`` is ``["A"]`` names no form, never
``"['A']"`` (:func:`~openadapt.transducer_v3_runtime._place`). A
``submit_control`` logged as ``["#save"]``, ``field_writes`` logged as
``17``, or a write whose ``field_key`` is ``[]``, ``0``, ``None`` or ``{}``
restores nothing verified, never a ``TypeError`` nor a write skipped. A
legacy ``reopened_fields`` row whose label is ``None`` stands against every
write in its place, never as a field named ``"None"``. And an empty tab
field never copies the rest of its line to ask whether it ends it.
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
    _screen,
    _task,
)
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _walk
from test_transducer_record_r80 import _ratios
from test_transducer_record_r86 import _contradicted_in
from test_transducer_record_r87_runtime import _padded, _two_commits

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import SimplexTransducer, WriteAheadSagaLog

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]

# -- P1 #4: a shown value holding a reader mark never stands for a write ------


def _memo(mark: str, plain: bool = False) -> str:
    if plain:
        return f"Ref: Beta | Memo: Active{mark}B | Zone: Copper7"
    return json.dumps({"Ref": "Beta", "Memo": f"Active{mark}B", "Zone": "Copper7"})


def _cold_memo(tmp_path: Path, name: str, text: str) -> str:
    """Mode and Zone saved with a WAL, then ``text`` shown after a restart:
    the cold claim."""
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
    cold = _cold(wal)
    _r69_view(cold, task, text)
    return _claim(cold, cold.get_state("r", name))


@pytest.mark.parametrize("plain", [False, True], ids=["json", "plain"])
@pytest.mark.parametrize("mark", ["\x00", "\x01", "\x02"])
def test_r89_a_marked_shown_value_never_stands_for_a_write(
    mark: str, plain: bool
) -> None:
    text = _memo(mark, plain)
    name = f"r89-memo-{ord(mark)}-{plain}"
    # Before R89: True on both, ``Active`` read off ``Memo``'s marked value.
    assert not _views(f"{name}-screen", [text], "screen", MODE_ZONE, FIELDS)
    assert not _views(f"{name}-read-back", [text], "read_back", MODE_ZONE, FIELDS)
    assert not rt._read_back_in(rt.SavedWrite("mode", "Active", 1), text)


def test_r89_a_marked_shown_value_never_stands_cold(tmp_path: Path) -> None:
    # Before R89: VERIFIED after a restart too.
    assert _cold_memo(tmp_path, "r89-memo-cold", _memo("\x00")) == (
        "COMPLETED_UNVERIFIED"
    )


def test_r89_a_marked_value_is_shown_as_none() -> None:
    closed = rt._marked_closed(_memo("\x00"))
    assert json.loads(closed) == {"Ref": "Beta", "Memo": "", "Zone": "Copper7"}
    plain = rt._marked_closed("Ref: Beta | Memo: Active\x01B | Zone: Copper7")
    assert plain == "Ref: Beta | Memo: \x00 | Zone: Copper7"
    assert rt._marked_closed("Active\x02B\nZone: Copper7") == "\x00\nZone: Copper7"
    assert rt._marked_closed("Mode: \x00\nActive") == "Mode: \x00\nActive"
    shown = 'Ref: Beta\n{"Memo": "Active B"}'
    assert rt._marked_closed(shown) is shown


def test_r89_an_unmarked_shown_value_still_stands(tmp_path: Path) -> None:
    text = _memo(" ")
    assert _views("r89-memo-plain-screen", [text], "screen", MODE_ZONE, FIELDS)
    assert _views("r89-memo-plain-read-back", [text], "read_back", MODE_ZONE, FIELDS)
    assert _cold_memo(tmp_path, "r89-memo-plain-cold", text) == "VERIFIED"


# -- P1 #5: a live form named by no text is a form not known ------------------


def _forms(dose: str, other: str, form: Any, reopened: bool = False) -> Any:
    obs = _r19_forms(dose, other, reopened=reopened)
    obs["raw_observation"]["dom_elements"][1]["form"] = form
    return obs


def _save_a(tmp_path: Path, form: Any) -> tuple[str, str]:
    """Save A through a Save button whose ``form`` is ``form``, then reopen
    both forms showing ``Dose: 50`` beside a verifier reading ``Dose: 5``:
    the live and cold claims."""
    wal = tmp_path / "wal.jsonl"
    name = f"r89-save-a-{type(form).__name__}"
    task = {**_task(name), "instruction": _R20_DOSE}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    live = SimplexTransducer(
        _Agent([save_a, {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    live.act(_forms("5", "", form), task)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(copy),
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    claims = []
    for tr in (live, cold):
        tr.act(_forms("50", "50", form, reopened=True), task)
        claims.append(_claim(tr, tr.get_state("r", name)))
    return claims[0], claims[1]


@pytest.mark.parametrize("form", [["A"], {"form": "A"}, 7, True])
def test_r89_a_live_form_named_by_no_text_is_not_known(
    tmp_path: Path, form: Any
) -> None:
    # Before R89: ("VERIFIED", "VERIFIED"), the form read as ``"['A']"``,
    # ``Dose: 50`` in A unread.
    assert _save_a(tmp_path, form) == ("COMPLETED_UNVERIFIED",) * 2


def test_r89_a_place_reads_text_alone() -> None:
    assert rt._place(" A ") == "A"
    assert [rt._place(v) for v in (None, ["A"], {"a": 1}, 0, 7, True)] == [""] * 6
    assert rt._container_of({"form": ["A"], "container": "B"}) == ""
    assert rt._container_of({"form": "", "container": " B "}) == "B"
    assert rt._container_of({"container": "B"}) == "B"


# -- P1 #6: a WAL member or write in no shape it should be fails closed -------

TWO = "ID: A | Ref: Beta | Mode: Active | Zone: North7"


def _saved(edit: Any) -> Any:
    """``edit`` of each saved summary (one logging ``field_writes``), padded
    as :func:`_two_commits` asks."""

    def run(d: dict[str, Any]) -> dict[str, Any]:
        d = _padded(d)
        return edit(d) if "field_writes" in d else d

    return run


def _raw_submit(control: Any) -> Any:
    return _saved(lambda d: {**d, "raw_action": {}, "submit_control": control})


def _extra_write(key: Any) -> Any:
    extra = {"field_key": key, "selector": "#m", "value": "Pending"}
    return _saved(lambda d: {**d, "field_writes": [*d["field_writes"], extra]})


def test_r89_a_wal_restored_as_logged_still_verifies(tmp_path: Path) -> None:
    assert _two_commits(tmp_path, TWO, _saved(lambda d: d)) == ("VERIFIED",) * 2


@pytest.mark.parametrize("control", [["#save"], "#save", 17])
def test_r89_a_submit_control_in_no_shape_fails_closed(
    tmp_path: Path, control: Any
) -> None:
    # Before R89: cold VERIFIED, the control read off an empty ``raw_action``.
    got = _two_commits(tmp_path, TWO, _raw_submit(control))
    assert got == ("VERIFIED", "COMPLETED_UNVERIFIED")


@pytest.mark.parametrize("key", [[], 0, None, {}, "", " ", ["mode"]])
def test_r89_a_write_keyed_by_no_text_fails_closed(tmp_path: Path, key: Any) -> None:
    # Before R89: cold VERIFIED, the write skipped as falsy.
    got = _two_commits(tmp_path, TWO, _extra_write(key))
    assert got == ("VERIFIED", "COMPLETED_UNVERIFIED")


@pytest.mark.parametrize("writes", [17, "x", {"field_key": "mode"}, [17]])
def test_r89_field_writes_in_no_shape_fail_closed(tmp_path: Path, writes: Any) -> None:
    # Before R89: ``TypeError`` restoring ``17``; ``[17]`` skipped.
    got = _two_commits(tmp_path, TWO, _saved(lambda d: {**d, "field_writes": writes}))
    assert got == ("VERIFIED", "COMPLETED_UNVERIFIED")


# -- P1 #7: a legacy field logged with no label stands against every write ----


def _legacy_label(tmp_path: Path, label: Any, place: Any = "#form") -> str:
    """Mode and Zone saved in ``#form``, the WAL rewritten as an older writer
    logged it with ``label`` reopened ``Pending`` at ``place``, then
    :data:`FINAL` shown cold: the claim."""
    name = "r89-legacy"
    _live, task = _contradicted_in(tmp_path, name, "#form")
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)

    def edit(d: dict[str, Any]) -> dict[str, Any]:
        if "contradicted_fields" in d:
            d = {k: v for k, v in d.items() if not k.startswith("contradicted_")}
            d["reopened_fields"] = [[label, place, "Pending"]]
        return d

    _rewrite(copy, lambda obj: _walk(obj, edit))
    assert '"reopened_fields"' in copy.read_text()
    cold = _cold(copy)
    _r69_view(cold, task, FINAL)
    return _claim(cold, cold.get_state("r", name))


@pytest.mark.parametrize("label", [None, [], 0, {}, ["mode"]])
@pytest.mark.parametrize("place", ["#form", None, ["#form"]])
def test_r89_a_legacy_field_with_no_label_stands_against_every_write(
    tmp_path: Path, label: Any, place: Any
) -> None:
    # Before R89: VERIFIED, the field read as one named ``"None"``.
    assert _legacy_label(tmp_path, label, place) == "COMPLETED_UNVERIFIED"


def test_r89_a_legacy_field_of_another_label_still_replays(tmp_path: Path) -> None:
    assert _legacy_label(tmp_path, "Notes") == "VERIFIED"
    assert _legacy_label(tmp_path, "mode") == "COMPLETED_UNVERIFIED"


# -- P2 #8: an empty tab field asks where its line's text ends ---------------


NS = (32, 64, 128)


class _Counted(str):
    """A text whose lines count each character a slice to their end copies."""

    seen = [0]

    def __str__(self) -> str:
        return self

    def split(self, *a: Any, **k: Any) -> list[str]:  # type: ignore[override]
        return [_Line(x) for x in str.split(self, *a, **k)]


class _Line(str):
    def __getitem__(self, key: Any) -> str:
        got = str.__getitem__(self, key)
        if isinstance(key, slice) and key.stop is None:
            _Counted.seen[0] += len(got)
        return got


def _suffix_chars(n: int) -> int:
    _Counted.seen[0] = 0
    text = _Counted(" | ".join(["Mode\t"] * n) + "\nActive")
    assert rt._field_values(text, "Mode") == [""] * (n - 1) + ["active"]
    return _Counted.seen[0]


def test_r89_an_empty_tab_field_reads_its_line_by_place() -> None:
    counts = [_suffix_chars(n) for n in NS]
    # Before R89: 3,968 / 16,128 / 65,024 characters of the line's rest
    # copied for each empty tab field on it.
    # Each field's own text aside, linear in the line however many it holds.
    assert all(r <= 2.3 for r in _ratios([c + n for c, n in zip(counts, NS)]))
    assert all(c <= 8 * n for c, n in zip(counts, NS)), counts


def test_r89_a_tab_field_reads_as_before() -> None:
    assert rt._field_values("Zone\t\nCopper7", "Zone") == ["copper7"]
    assert rt._field_values("Zone\t  \nCopper7", "Zone") == ["copper7"]
    assert rt._field_values("Zone\t | Mode: x\nCopper7", "Zone") == [""]
    assert rt._field_values("Zone\tN7 | Mode: x", "Zone") == ["n7"]
