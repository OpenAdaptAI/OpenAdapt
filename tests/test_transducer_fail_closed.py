"""Regression tests: transducer paths that used to fail open.

Each test fails on ``a32c13e87`` and passes once the fix is in:

* ``rollback_all`` deleted the workspace's ``.git`` (directory or worktree file);
* an action returned from a re-prompt (verification subgoal, HOLD_DONE repair,
  trap repair, WAL skip) reached the executor without the shell gate;
* "nothing changed in the workspace" verified a GUI commit at tier 2;
* a verifier result that was truthy but not ``True`` verified a commit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openadapt.simplex_transducer import SimplexTransducer, TransducerAction
from openadapt.transducer_fact_ledger import verifier_passed
from openadapt.transducer_transactions import TransactionalWorkspaceGuard

_OBS = {"url": "https://emr.example/patient/1", "screenshot": b"\x00\x01\x02\x03" * 50}
_TASK = {"instruction": "Update patient 1 allergy", "task_id": "t1", "max_steps": 30}
_SAVE = {"type": "click", "raw_action": {"is_commit": True, "selector": "#save"}}
_DONE = {"type": "done", "raw_action": {}}
_RM_HOME = {"type": "bash", "raw_action": {"command": "rm -rf ~"}}


class _Script:
    def __init__(self, *actions: Any) -> None:
        self.actions = list(actions)

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        return self.actions.pop(0) if self.actions else dict(_DONE)


def _abstained(action: Any) -> bool:
    return isinstance(action, TransducerAction) and action.is_abstained


# -- rollback keeps .git -----------------------------------------------------


def test_rollback_all_keeps_git_directory(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".git" / "objects").mkdir(parents=True)
    (ws / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("a")
    guard = TransactionalWorkspaceGuard(ws)
    guard.begin_transaction()
    (ws / "src" / "a.py").write_text("b")
    (ws / "new_dir").mkdir()
    (ws / "new_dir" / "f.txt").write_text("f")

    assert guard.rollback_all()

    assert (ws / ".git" / "HEAD").read_text() == "ref: refs/heads/main\n"
    assert (ws / ".git" / "objects").is_dir()
    assert (ws / "src" / "a.py").read_text() == "a"
    assert not (ws / "new_dir").exists()
    guard.cleanup()


def test_rollback_all_keeps_git_worktree_file(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git").write_text("gitdir: /elsewhere/.git/worktrees/ws\n")
    (ws / "a.txt").write_text("a")
    guard = TransactionalWorkspaceGuard(ws)
    guard.begin_transaction()

    assert not guard.has_workspace_changes()
    (ws / "a.txt").write_text("b")
    assert guard.rollback_all()

    assert (ws / ".git").read_text() == "gitdir: /elsewhere/.git/worktrees/ws\n"
    assert (ws / "a.txt").read_text() == "a"
    guard.cleanup()


# -- re-prompted actions pass the shell gate ----------------------------------


def test_direct_destructive_command_is_blocked() -> None:
    out = SimplexTransducer(_Script(_RM_HOME, _RM_HOME, _RM_HOME)).act(_OBS, _TASK)
    assert _abstained(out)


def test_verification_subgoal_reprompt_passes_shell_gate() -> None:
    # Save, then DONE triggers the "reopen and confirm" re-prompt, whose answer
    # is a destructive command. It must be blocked like a first action.
    transducer = SimplexTransducer(
        _Script(_SAVE, _DONE, _RM_HOME, _RM_HOME, _RM_HOME, _RM_HOME)
    )
    transducer.act(_OBS, _TASK)
    out = transducer.act(_OBS, _TASK)
    assert out != _RM_HOME


def test_reprompted_commit_is_recorded_in_wal() -> None:
    # The re-prompt answers with a second commit; it must go through the WAL
    # like any commit instead of being released unrecorded.
    second_save = {
        "type": "click",
        "raw_action": {"is_commit": True, "selector": "#save2"},
    }
    transducer = SimplexTransducer(_Script(_SAVE, _DONE, second_save))
    transducer.act(_OBS, _TASK)
    before = len(transducer.wal.commits_for("default-run", "t1"))
    out = transducer.act(_OBS, _TASK)
    released = (
        out == second_save
        or getattr(out, "raw_action", None) == second_save["raw_action"]
    )
    after = len(transducer.wal.commits_for("default-run", "t1"))
    assert released == (after == before + 1)


# -- workspace evidence does not verify GUI commits ---------------------------


def test_clean_workspace_does_not_verify_a_gui_save(tmp_path: Path) -> None:
    transducer = SimplexTransducer(_Script(_SAVE, _DONE), workspace_root=str(tmp_path))
    transducer.act(_OBS, _TASK)
    transducer.act(_OBS, _TASK)
    receipt = transducer.last_receipt
    assert not (
        receipt.outcome == "VERIFIED"
        and receipt.observed_effect_strength == "independent_system_of_record"
    ), receipt.reason


def test_regression_pass_does_not_verify_a_gui_save(tmp_path: Path) -> None:
    transducer = SimplexTransducer(
        _Script(
            _SAVE,
            {"type": "bash", "raw_action": {"command": "echo x > out.txt"}},
            _DONE,
        ),
        workspace_root=str(tmp_path),
        regression_test_runner=lambda: (True, ""),
    )
    for _ in range(3):
        transducer.act(_OBS, _TASK)
    receipt = transducer.last_receipt
    assert receipt.reason != "Existing regression tests pass after the edits."


# -- verifier results must be exactly True ------------------------------------


@pytest.mark.parametrize(
    "result",
    [(False, "mismatch"), "false", 1, [False], {"verified": "false"}, {"verified": 1}],
)
def test_truthy_verifier_result_is_not_a_pass(result: Any) -> None:
    assert verifier_passed(result) is False


@pytest.mark.parametrize("result", [True, {"verified": True}])
def test_exact_true_verifier_result_passes(result: Any) -> None:
    assert verifier_passed(result) is True


@pytest.mark.parametrize("result", [(False, "mismatch"), {"verified": "false"}])
def test_rung3_truthy_failure_does_not_verify(result: Any) -> None:
    transducer = SimplexTransducer(
        _Script(_SAVE, _DONE), rung3_verifier=lambda o, t, s: result
    )
    transducer.act(_OBS, _TASK)
    transducer.act(_OBS, _TASK)
    receipt = transducer.last_receipt
    assert receipt.reason != "Verified by attached Rung 3 system-of-record check."
