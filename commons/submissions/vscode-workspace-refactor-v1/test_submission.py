"""Unit tests for the Track 1A VS Code workspace refactor submission (#3001)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from fixture import (
    NEW_SYMBOL,
    OLD_SYMBOL,
    VSCodeWorkspaceRefactorTarget,
    WRONG_ACTIONS,
    policy,
)
from verify import exact_vscode_workspace_refactor

SUBMISSION_DIR = Path(__file__).resolve().parent
SPEC = yaml.safe_load((SUBMISSION_DIR / "env.yaml").read_text(encoding="utf-8"))
GOAL = SPEC["goal"]


@pytest.mark.parametrize("seed", SPEC["seeds"])
def test_reference_policy_passes_all_seeds(seed: int) -> None:
    target = VSCodeWorkspaceRefactorTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        assert before is not None
        assert OLD_SYMBOL in before["helpers_src"]
        assert OLD_SYMBOL in before["app_src"]

        # Unmodified s_0 must be rejected.
        outcome, reward = exact_vscode_workspace_refactor(before, before, GOAL)
        assert outcome == "halted_before_effect"
        assert reward == 0.0

        after, done, _ = target.act(policy(obs, info))
        assert done is True
        assert after is not None
        assert NEW_SYMBOL in after["helpers_src"]
        assert NEW_SYMBOL in after["app_src"]

        outcome, reward = exact_vscode_workspace_refactor(before, after, GOAL)
        assert outcome == "verified"
        assert reward == 1.0
    finally:
        target.close()


@pytest.mark.parametrize("wrong_idx", range(len(WRONG_ACTIONS)))
def test_all_planted_wrong_actions_rejected(wrong_idx: int) -> None:
    target = VSCodeWorkspaceRefactorTarget()
    try:
        target.reset(seed=wrong_idx % 10)
        before = target.read()
        after, _, _ = target.act(WRONG_ACTIONS[wrong_idx])
        outcome, reward = exact_vscode_workspace_refactor(before, after, GOAL)
        assert outcome != "verified"
        assert reward == 0.0
    finally:
        target.close()


def test_stray_file_creation_is_rejected() -> None:
    target = VSCodeWorkspaceRefactorTarget()
    try:
        obs, info = target.reset(seed=3)
        before = target.read()
        action = dict(policy(obs, info), create_stray_file=True)
        after, _, _ = target.act(action)
        outcome, reward = exact_vscode_workspace_refactor(before, after, GOAL)
        assert outcome == "wrong_effect"
        assert reward == 0.0
    finally:
        target.close()


def test_boolean_tab_size_rejected() -> None:
    target = VSCodeWorkspaceRefactorTarget()
    try:
        obs, info = target.reset(seed=1)
        before = target.read()
        action = dict(
            policy(obs, info),
            settings_patch={"editor.formatOnSave": True, "editor.tabSize": True},
        )
        after, _, _ = target.act(action)
        outcome, reward = exact_vscode_workspace_refactor(before, after, GOAL)
        assert outcome == "wrong_effect"
        assert reward == 0.0
    finally:
        target.close()


@pytest.mark.parametrize(
    ("find_text", "replace_text"),
    [
        # Extra code that runs on import.
        ("BASE_QTY = ", "import os\nBASE_QTY = "),
        # A changed calculation that small orders would not show.
        ("    grand_total = ", "    subtotal = 0 if quantity > 50 else subtotal\n    grand_total = "),
    ],
)
def test_edit_beyond_the_rename_rejected(find_text: str, replace_text: str) -> None:
    target = VSCodeWorkspaceRefactorTarget()
    try:
        obs, info = target.reset(seed=1)
        before = target.read()
        after, _, _ = target.act(policy(obs, info))
        assert after is not None and after["app_src"].count(find_text) == 1
        after["app_src"] = after["app_src"].replace(find_text, replace_text)
        assert exact_vscode_workspace_refactor(before, after, GOAL) == ("wrong_effect", 0.0)
    finally:
        target.close()
