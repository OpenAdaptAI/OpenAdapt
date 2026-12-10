"""A value holding a reader mark is never confirmed by its reopened control
nor stands for a write's value, a form place a WAL logged as no text is a
place not known, two WAL rows of one locator logging other records leave
it contradicted, and a field reader reads each line by place (Codex R88,
runtime).

``Memo`` saved as ``Active\\x00B`` and reopened showing it confirms
nothing, nor meets ``Mode=Active`` (:func:`~openadapt.transducer_fresh_view.
value_in_confirmed_writes`). ``submitted_form`` logged as ``["A"]`` is a
form not known, never ``"['A']"``, and a legacy ``reopened_fields`` place
logged so stands everywhere (:func:`~openadapt.transducer_v3_runtime.
_wal_place`). ``write_records`` rows of ``#form`` and ``" #form "`` with
other views restore neither. And each field on a line of many reads the
line by its place, never a copy of what comes before and after it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import R69_MODE_ZONE, _claim, _r69_run, _r69_view
from test_transducer_record_r80 import _ratios
from test_transducer_record_r87_runtime import _legacy, _save_only, _two_commits

from openadapt import transducer_v3_runtime as rt
from openadapt.transducer_fresh_view import value_in_confirmed_writes

# -- P1 #5: a reopened control never confirms a marked value ------------------

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")


@pytest.mark.parametrize("mark", ["\x00", "\x01", "\x02"])
def test_r88_a_reopened_control_never_confirms_a_marked_value(mark: str) -> None:
    fields = [("#m", "Memo", f"Active{mark}B"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r88-control-{ord(mark)}", MODE_ZONE, fields)
    _r69_view(tr, task, "Ref: Beta", fields)
    # Before R88: VERIFIED, ``Memo`` confirmed by its control and its value
    # meeting ``Mode=Active``.
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"
    memo = next(w for w in tr._v3.ep(state).writes if w.label == "Memo")
    assert not memo.confirmed
    assert not value_in_confirmed_writes("Active", [f"Active{mark}B"])


def test_r88_a_plain_reopened_control_still_confirms() -> None:
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run("r88-control-plain", MODE_ZONE, fields)
    _r69_view(tr, task, "Ref: Beta", fields)
    assert _claim(tr, state) == "VERIFIED"
    assert value_in_confirmed_writes("Active", ["Active B", "Active\x00B"])


# -- P1 #6: a WAL place logged as no text is a place not known -----------------


@pytest.mark.parametrize("form", [["A"], {"form": "A"}])
def test_r88_a_submitted_form_logged_as_no_text_is_not_known(
    tmp_path: Path, form: Any
) -> None:
    # Before R88: ("['A']", "VERIFIED"), ``Dose: 50`` in A unread.
    assert _save_only(tmp_path, form) == ("", "COMPLETED_UNVERIFIED")


@pytest.mark.parametrize("place", [["#form"], {"p": "#form"}, 3])
def test_r88_a_legacy_place_logged_as_no_text_stands_everywhere(
    tmp_path: Path, place: Any
) -> None:
    # Before R88: VERIFIED, ``Mode: Pending`` logged at ``"['#form']"``.
    assert _legacy(tmp_path, "#form", place) == "COMPLETED_UNVERIFIED"


def test_r88_a_wal_place_reads_text_alone() -> None:
    assert rt._wal_place(" #form ") == "#form"
    assert rt._wal_place(None) == ""
    assert [rt._wal_place(v) for v in (["A"], {}, 0, False)] == [None] * 4
    assert rt._wal_text("#m") == "#m" and rt._wal_text(["#m"]) == ""


# -- P1 #7: colliding locators never erase a record ---------------------------


def _colliding(d: dict[str, Any]) -> dict[str, Any]:
    """Each ``write_records`` row logged again in ``" #form "`` with no
    views, one locator once read as places compare."""
    rows = d.get("write_records")
    if isinstance(rows, list):
        d = {**d, "write_records": [*rows, *[[*r[:4], " #form ", []] for r in rows]]}
    return d


def _same_again(d: dict[str, Any]) -> dict[str, Any]:
    """Each row logged again, padded, with the views it logged."""
    rows = d.get("write_records")
    if isinstance(rows, list):
        d = {
            **d,
            "write_records": [*rows, *[[*r[:4], " #form ", *r[5:]] for r in rows]],
        }
    return d


def test_r88_colliding_locators_never_erase_a_record(tmp_path: Path) -> None:
    final = "ID: B | Ref: Beta | Mode: Active | Zone: North7"
    # Before R88: ("COMPLETED_UNVERIFIED", "VERIFIED"), the later ``[]``
    # read alone, record A's restriction gone.
    assert _two_commits(tmp_path, final, _colliding) == ("COMPLETED_UNVERIFIED",) * 2


@pytest.mark.parametrize(
    ("record", "claim"), [("A", "VERIFIED"), ("B", "COMPLETED_UNVERIFIED")]
)
def test_r88_a_row_logged_twice_alike_keeps_its_record(
    tmp_path: Path, record: str, claim: str
) -> None:
    final = f"ID: {record} | Ref: Beta | Mode: Active | Zone: North7"
    assert _two_commits(tmp_path, final, _same_again) == (claim, claim)


# -- P2 #12: a field reads its line by place ----------------------------------


def _copied(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    chars = [0]
    real = rt._part_entries

    def spy(part: str, want: str, row: str, below: Any, *a: Any) -> Any:
        # The line itself, never a copy of what comes before or after.
        assert any(row is r for r in below[0]), row
        chars[0] += len(part)
        return real(part, want, row, below, *a)

    monkeypatch.setattr(rt, "_part_entries", spy)
    try:
        text = " | ".join(["Mode:"] * n) + "\n" * (n + 1) + "Active"
        assert rt._field_values(text, "Mode") == [""] * (n - 1) + ["active"]
    finally:
        monkeypatch.undo()
    return chars[0]


def test_r88_a_row_of_many_fields_is_read_by_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_copied(monkeypatch, n) for n in (32, 64, 128)]
    # Before R88: 7,936 / 32,256 / 130,048 characters of the line copied
    # before and after each field on it.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 8 * 128, counts


def test_r88_a_field_reads_as_before() -> None:
    assert rt._field_values("- Start\n2026-12-11", "Start") == ["2026-12-11"]
    assert rt._field_values("x Start\n2026-12-11", "Start") == []
    assert rt._field_values("Mode: | Zone: x\nActive", "Mode") == [""]
    assert rt._field_values("Zone: x | Mode:  \nActive", "Mode") == ["active"]
    assert rt._field_values("Note: a | Dose 5", "Dose") == ["5"]
