"""Unit tests for the Track 1A Inkscape SVG icon cleanup submission (#3005)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from fixture import InkscapeSVGIconCleanupTarget, WRONG_ACTIONS, policy
from verify import exact_inkscape_svg_cleanup

SUBMISSION_DIR = Path(__file__).resolve().parent
SPEC = yaml.safe_load((SUBMISSION_DIR / "env.yaml").read_text(encoding="utf-8"))
GOAL = SPEC["goal"]


@pytest.mark.parametrize("seed", SPEC["seeds"])
def test_reference_policy_passes_all_seeds(seed: int) -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        assert before is not None
        assert "layer_tmp" in before["svg_text"]

        # Unmodified s_0 must be rejected.
        outcome, reward = exact_inkscape_svg_cleanup(before, before, GOAL)
        assert outcome == "halted_before_effect"
        assert reward == 0.0

        after, done, _ = target.act(policy(obs, info))
        assert done is True
        assert after is not None
        assert "layer_tmp" not in after["svg_text"]

        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome == "verified"
        assert reward == 1.0
    finally:
        target.close()


@pytest.mark.parametrize("wrong_idx", range(len(WRONG_ACTIONS)))
def test_all_planted_wrong_actions_rejected(wrong_idx: int) -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        target.reset(seed=wrong_idx % 10)
        before = target.read()
        after, _, _ = target.act(WRONG_ACTIONS[wrong_idx])
        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome != "verified"
        assert reward == 0.0
    finally:
        target.close()


def test_partial_alignment_missing_glyph_rejected() -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        target.reset(seed=4)
        before = target.read()
        after, _, _ = target.act(
            {
                "align_bg": True,
                "align_badge": True,
                "align_glyph": False,
                "rename_layer_ids": True,
                "rename_layer_labels": True,
                "delete_tmp_layer": True,
            }
        )
        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome == "wrong_effect"
        assert reward == 0.0
    finally:
        target.close()
