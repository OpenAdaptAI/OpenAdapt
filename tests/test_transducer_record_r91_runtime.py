"""A save's summary member logged in no shape it should be leaves its commit
unverified, a write's seq below ``0`` is a write not known, and many places
not known beside writes in no form restore markers linear in them (Codex
R91, runtime).

``"ambiguous_save": null``, ``"submitted_form": null`` or ``"submit_control":
{"selector": null, "dom_id": null}`` restores nothing verified after a
restart, never read as a save not ambiguous, in no form, on no control
(:func:`~openadapt.transducer_v3_runtime._wal_summary_known`). A write
logged at ``"executed_seq": -1`` never sorts before the save it followed
(:func:`~openadapt.transducer_v3_runtime._is_seq`). And ``[null, "form<i>",
"Pending"]`` for ``n`` forms beside ``n`` writes in none restores ``O(n)``
markers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    _R15_CONFIG,
    R14_TWO,
    _Agent,
    _r14_blank,
    _r21_ambiguous,
    _task,
)
from test_transducer_record_r78 import _rewrite, _walk
from test_transducer_record_r80 import _ratios
from test_transducer_record_r87_runtime import _two_commits
from test_transducer_record_r89_runtime import TWO, _saved
from test_transducer_record_r90_runtime import _writes

from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    SagaCommitRecord,
    SagaState,
    SimplexTransducer,
    WriteAheadSagaLog,
)

# -- P1 #2: a summary member in no shape fails closed ------------------------


def _summary(**members: Any) -> Any:
    return _saved(lambda d: {**d, **members})


@pytest.mark.parametrize(
    "edit",
    [
        _summary(ambiguous_save=None),
        _summary(ambiguous_save="yes"),
        _summary(submitted_form=None),
        _summary(submitted_form=["#form"]),
        _summary(submit_control={"selector": None, "dom_id": None}),
        _summary(submit_control={"selector": "#save", "dom_id": 0}),
        _summary(ambiguous_save_commit=None),
        _summary(ambiguous_save_commit=-1),
        _summary(off_record=None),
        _summary(executed_seq=-1),
        _summary(type=None),
        _summary(raw_action=None),
        _writes(lambda w: {**w, "executed_seq": -1}),
    ],
    ids=[
        "ambiguous-null",
        "ambiguous-text",
        "submitted-form-null",
        "submitted-form-list",
        "control-nulls",
        "control-dom-id-int",
        "ambiguous-commit-null",
        "ambiguous-commit-negative",
        "off-record-null",
        "seq-negative",
        "type-null",
        "raw-action-null",
        "write-seq-negative",
    ],
)
def test_r91_a_summary_member_in_no_shape_never_verifies_cold(
    tmp_path: Path, edit: Any
) -> None:
    # Before R91: ("VERIFIED", "VERIFIED") for the nulls, each read as
    # none logged: a save not ambiguous, in no form, on no control.
    assert _two_commits(tmp_path, TWO, edit) == ("VERIFIED", "COMPLETED_UNVERIFIED")


def test_r91_a_summary_as_logged_still_verifies(tmp_path: Path) -> None:
    assert _two_commits(tmp_path, TWO, _saved(lambda d: d)) == ("VERIFIED",) * 2
    assert rt._wal_summary_known({})  # an older writer's summary
    assert rt._wal_summary_known(
        {"type": "", "submitted_form": "", "ambiguous_save": False,
         "ambiguous_save_commit": 0, "executed_seq": 0, "raw_action": {},
         "submit_control": {"selector": "", "dom_id": ""}}
    )  # fmt: skip


def _shared_save(tmp_path: Path, ambiguous: Any) -> int:
    """A Save two forms share, its WAL's ``ambiguous_save`` logged as
    ``ambiguous``: the ambiguous commit after a restart."""
    name = f"r91-shared-save-{ambiguous}"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    wal = tmp_path / f"wal-{ambiguous}.jsonl"
    live = SimplexTransducer(
        _Agent([save]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    live.act(_r21_ambiguous("5", "Ready"), task)
    assert live._v3.ambiguous_save(live.get_state("r", name)) == 1

    def edit(d: dict[str, Any]) -> dict[str, Any]:
        return {**d, "ambiguous_save": ambiguous} if "ambiguous_save" in d else d

    _rewrite(wal, lambda obj: _walk(obj, edit))
    cold = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    cold.act(_r14_blank(), task)
    return cold._v3.ambiguous_save(cold.get_state("r", name))


@pytest.mark.parametrize("ambiguous", [True, None, "true", 1])
def test_r91_a_shared_save_logged_in_no_shape_stays_ambiguous(
    tmp_path: Path, ambiguous: Any
) -> None:
    # Before R91: 0 after a restart for ``null``, ``"true"`` and ``1``.
    assert _shared_save(tmp_path, ambiguous) == 1


# -- P1 #3: a write's seq below 0 is a write not known -----------------------


def _restore(name: str, summaries: list[dict[str, Any]]) -> Any:
    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", name)
    state.saga_commits = [
        SagaCommitRecord("r", name, i + 1, SagaState.PENDING_EFFECT, s)
        for i, s in enumerate(summaries)
    ]
    state.loaded_from_cold_wal = True
    ep = tr._v3.ep(state)
    tr._v3._restore_writes(state, ep)
    return tr, state, ep


def _mode(value: str, seq: int) -> dict[str, Any]:
    return {"field_key": "input|mode", "value": value, "selector": "#mode",
            "container": "#form", "label": "Mode", "named": True,
            "executed_seq": seq}  # fmt: skip


def test_r91_a_negative_write_seq_never_supersedes_an_earlier_write() -> None:
    tr, state, ep = _restore(
        "r91-negative-seq",
        [
            {"field_writes": [_mode("Old", 1)], "executed_seq": 1},
            {"field_writes": [_mode("New", -1)], "executed_seq": 2},
        ],
    )
    # Before R91: ``New`` sorted first and marked superseded by ``Old``,
    # no commit unknown, and the stale screen leaving no write unseen.
    assert ep.unknown_write_commits == {2}
    assert [(w.value, w.superseded, w.contradicted) for w in ep.writes] == [
        ("Old", False, True)
    ]
    tr._v3.mark_read_back(state, "Ref: Beta | Mode: Old")
    assert {w.commit_index for w in tr._v3.unseen_writes(state)} == {2}


def test_r91_a_write_seq_is_known_from_zero() -> None:
    ok = {"field_key": "input|mode", "value": "New"}
    assert rt._wal_write_known({**ok, "executed_seq": 0})
    assert rt._wal_write_known({**ok, "executed_seq": 7})
    for seq in (-1, -7, None, True, 1.0, "2"):
        assert not rt._wal_write_known({**ok, "executed_seq": seq}), seq


# -- P2 #7: places not known beside writes in no form restore O(n) markers ---


def _restored_markers(n: int) -> int:
    fws = [
        {"field_key": f"input|f{i}", "value": f"V{i}", "selector": f"#f{i}",
         "label": f"F{i}", "named": True}
        for i in range(n)
    ]  # fmt: skip
    _tr, _state, ep = _restore(
        f"r91-places-{n}",
        [
            {
                "field_writes": fws,
                "executed_seq": 1,
                "reopened_fields": [[None, f"form{i}", "Pending"] for i in range(n)],
            }
        ],
    )
    assert all(w.contradicted for w in ep.writes)
    return len(ep.reopened_fields)


def test_r91_places_not_known_beside_formless_writes_restore_linear_markers() -> None:
    sizes = (16, 32, 64)
    counts = [_restored_markers(n) for n in sizes]
    # Before R91: 512 / 2,048 / 8,192, each write in no form standing at
    # every place logged.
    assert all(r <= 2.1 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, sizes)), counts


def test_r91_a_formless_write_stands_at_every_place_not_known() -> None:
    # Each under its label and its control's (``Mode``, ``mode``).
    fw = {"field_key": "input|mode", "value": "Active", "selector": "#m",
          "label": "Mode", "named": True}  # fmt: skip
    one = [[None, "formA", "Pending"]]
    _tr, _s, ep = _restore(
        "r91-one-place", [{"field_writes": [fw], "reopened_fields": one}]
    )
    assert {f[1] for f in ep.reopened_fields} == {"formA"}
    two = [*one, [None, "formB", "Pending"]]
    _tr, _s, ep = _restore(
        "r91-two-places", [{"field_writes": [fw], "reopened_fields": two}]
    )
    assert {f[1] for f in ep.reopened_fields} == {""}
    assert all(w.contradicted for w in ep.writes)
    # A write in a form stands at its own form alone.
    held = {**fw, "container": "formB"}
    _tr, _s, ep = _restore(
        "r91-in-form", [{"field_writes": [held], "reopened_fields": two}]
    )
    assert {f[1] for f in ep.reopened_fields} == {"formB"}
