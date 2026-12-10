"""A save's summary logged as no map, a write logged after the save that
wrote it, and a seq no ``int`` holds leave their commit unverified after a
restart (Codex R92, runtime).

``"action_summary": null`` or ``[]`` is a summary not known, never read as
one an older writer logged empty (:class:`~openadapt.simplex_transducer.
SagaCommitRecord`). A write logged at ``"executed_seq": 3`` in the save
that ran first (seq ``1``) never sorts after a later save's write and
supersedes it (:meth:`~openadapt.transducer_v3_runtime.TransducerV3Hooks.
_rebuild_writes`).
And ``"executed_seq": 1e309`` read as ``inf`` is a seq not known, never an
``OverflowError`` (:func:`~openadapt.simplex_transducer._executed_seq`).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _Agent, _claim, _input, _task
from test_transducer_record_identity import _form, _plan
from test_transducer_record_r78 import _rewrite, _walk
from test_transducer_record_r79 import R71_PROMPT
from test_transducer_record_r87_runtime import _padded, _two_commits
from test_transducer_record_r89_runtime import TWO, _saved

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    SagaCommitRecord,
    SagaState,
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
    _executed_seq,
)

#: Commit 1's Mode and Flag shown, commit 2's Zone not.
NO_ZONE = "ID: A | Ref: Beta | Mode: Active"

# -- P1 #3: a summary logged as no map is a summary not known ----------------


def _summary_as(value: Any) -> Any:
    def run(d: dict[str, Any]) -> dict[str, Any]:
        if d.get("commit_index") == 2 and "action_summary" in d:
            return {**d, "action_summary": value}
        return _padded(d)

    return run


@pytest.mark.parametrize("value", [None, [], 17, "bad"], ids=repr)
def test_r92_a_summary_logged_as_no_map_never_verifies_cold(
    tmp_path: Path, value: Any
) -> None:
    # Before R92: ("COMPLETED_UNVERIFIED", "VERIFIED"), the summary read as
    # ``{}`` and commit 2's Zone never restored.
    got = _two_commits(tmp_path, NO_ZONE, _summary_as(value))
    assert got == ("COMPLETED_UNVERIFIED",) * 2


def test_r92_a_summary_left_out_or_empty_is_an_older_writer_s() -> None:
    base = {"run_id": "r", "task_id": "t", "commit_index": 1, "state": "VERIFIED"}
    for data in (base, {**base, "action_summary": {}}):
        rec = SagaCommitRecord.from_json(data)
        assert rec.action_summary == {} and not rec.summary_malformed
        assert "action_summary_malformed" not in rec.to_json()
    bad = SagaCommitRecord.from_json({**base, "action_summary": None})
    assert bad.summary_malformed
    # Logged so, it stays so after the next restart.
    assert SagaCommitRecord.from_json(bad.to_json()).summary_malformed


def test_r92_a_summary_as_logged_still_verifies(tmp_path: Path) -> None:
    assert _two_commits(tmp_path, TWO, _saved(lambda d: d)) == ("VERIFIED",) * 2


# -- P1 #4: a write logged after its own save is a write not known -----------


def _overwritten(tmp_path: Path, final: str, mode_seq: int) -> tuple[str, str]:
    """Mode and Flag saved (seq 1), then Zone and Mode ``New`` (seq 2),
    commit 1's Mode write logged at ``mode_seq``: the two claims on
    ``final``, live then cold."""
    name = "r92-overwritten"
    task = {**_task(name), "instruction": R71_PROMPT}
    wal = tmp_path / "wal.jsonl"
    form = {"form": "#form"}
    first = _plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7"))
    second = _plan(("#z", "Zone", "North7"), ("#m", "Mode", "New"))
    live = SimplexTransducer(
        _Agent([first, {"type": "done"}, second] + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    live.act(
        _form("Ref: Beta", _input("#m", "Mode", **form), _input("#f", "Flag", **form)),
        task,
    )
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    live.act(
        _form(
            "ID: A | Ref: Beta",
            _input("#z", "Zone", **form),
            _input("#m", "Mode", **form),
        ),
        task,
    )
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)

    def edit(d: dict[str, Any]) -> dict[str, Any]:
        if d.get("value") == "Active" and "field_key" in d:
            return {**d, "executed_seq": mode_seq}
        return d

    _rewrite(copy, lambda obj: _walk(obj, edit))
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


STALE = "ID: A | Ref: Beta | Mode: Active | Zone: North7"
FRESH = "ID: A | Ref: Beta | Mode: New | Zone: North7"


def test_r92_a_write_logged_after_its_save_never_supersedes_cold(
    tmp_path: Path,
) -> None:
    # Before R92: ("COMPLETED_UNVERIFIED", "VERIFIED"), ``Active`` (seq 3)
    # sorted after ``New`` (seq 2) and ``New`` marked superseded.
    got = _overwritten(tmp_path, STALE, 3)
    assert got == ("COMPLETED_UNVERIFIED",) * 2
    got = _overwritten(tmp_path / "fresh", FRESH, 3)
    assert got[1] == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize("seq", [0, 1])
def test_r92_a_write_logged_at_or_before_its_save_restores_as_before(
    tmp_path: Path, seq: int
) -> None:
    # Live asks a fresh view of each save; cold, as configured, does not.
    assert _overwritten(tmp_path, FRESH, seq)[1] == "VERIFIED"
    assert _overwritten(tmp_path / "s", STALE, seq) == ("COMPLETED_UNVERIFIED",) * 2


def _restore(summaries: list[dict[str, Any]]) -> Any:
    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", "r92-restore")
    state.saga_commits = [
        SagaCommitRecord("r", "r92-restore", i + 1, SagaState.PENDING_EFFECT, s)
        for i, s in enumerate(summaries)
    ]
    state.loaded_from_cold_wal = True
    ep = tr._v3.ep(state)
    tr._v3._restore_writes(state, ep)
    return ep


def _mode(value: str, seq: int) -> dict[str, Any]:
    return {"field_key": "input|mode", "value": value, "selector": "#mode",
            "container": "#form", "label": "Mode", "named": True,
            "executed_seq": seq}  # fmt: skip


def test_r92_a_write_after_its_save_is_skipped_and_its_commit_unknown() -> None:
    ep = _restore(
        [
            {"field_writes": [_mode("Active", 3)], "executed_seq": 1},
            {"field_writes": [_mode("New", 2)], "executed_seq": 2},
        ]
    )
    assert ep.unknown_write_commits == {1}
    assert [(w.value, w.superseded, w.contradicted) for w in ep.writes] == [
        ("New", False, True)
    ]
    # A save logging no seq (an older writer's) bounds none of its writes.
    ep = _restore([{"field_writes": [_mode("Active", 3)]}])
    assert not ep.unknown_write_commits


# -- P2 #5: a seq no ``int`` holds is a seq not known ------------------------


@pytest.mark.parametrize(
    "seq", [float("inf"), float("-inf"), float("nan"), 1.5], ids=repr
)
def test_r92_a_seq_no_int_holds_never_raises_cold(tmp_path: Path, seq: Any) -> None:
    # Before R92: ``OverflowError`` (``inf``) or ``ValueError`` (``nan``)
    # from ``get_state`` on the first cold ``act``.
    edit = _saved(lambda d: {**d, "executed_seq": seq})
    assert _two_commits(tmp_path, TWO, edit) == ("VERIFIED", "COMPLETED_UNVERIFIED")


def test_r92_a_seq_no_int_holds_reads_as_none() -> None:
    for seq in (float("inf"), float("-inf"), float("nan"), 1.5, "2", True, -1):
        rec = SagaCommitRecord("r", "t", 1, SagaState.VERIFIED, {"executed_seq": seq})
        assert _executed_seq(rec) == 0, seq
    for seq in (float("inf"), float("-inf"), float("nan")):
        assert rt._int(seq) == 0, seq
    rec = SagaCommitRecord("r", "t", 1, SagaState.VERIFIED, {"executed_seq": 4})
    assert _executed_seq(rec) == 4
