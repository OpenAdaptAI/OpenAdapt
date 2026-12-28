"""Permanent regression tests locking out untouched-surface bypasses in Calc .ods tasks."""

from __future__ import annotations

import copy
from typing import Any

META_KEY = "__meta__"


def _make_valid_after(
    before: dict[str, dict[str, Any]], goal: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    after = copy.deepcopy(before)
    target_item = str(goal["target_item"])
    after[target_item]["category"] = str(goal["target_category"])
    after[target_item]["amount"] = round(float(goal["target_amount"]), 2)
    after["Total"]["amount"] = round(
        sum(
            float(vals["amount"])
            for key, vals in after.items()
            if key not in (META_KEY, "Total")
        ),
        2,
    )
    return after


def run_regression(target_env: Any, hardened_verifier: Any) -> None:
    """Assert live unhardened verifier accepts and hardened verifier rejects all 3 bypasses."""
    unhardened_verifier = target_env._verify
    goal = target_env._goal

    for seed in target_env.seeds[:3]:
        target_env.reset(seed=seed)
        before = target_env._before

        # Sanity check: valid state passes both verifiers.
        valid = _make_valid_after(before, goal)
        assert hardened_verifier(before, valid, goal) == ("verified", 1.0), seed

        # Bypass 1: Altered Total category ("Summary" -> "Operations" or "").
        for bad_cat in ("Operations", ""):
            corrupted_cat = copy.deepcopy(valid)
            corrupted_cat["Total"]["category"] = bad_cat
            assert unhardened_verifier(before, corrupted_cat, goal) == (
                "verified",
                1.0,
            ), (seed, bad_cat)
            outcome, reward = hardened_verifier(before, corrupted_cat, goal)
            assert outcome == "wrong_effect" and reward == 0.0, (
                seed,
                bad_cat,
                outcome,
                reward,
            )

        # Bypass 2: Unauthorized formula on target numeric cell (`of:=450`).
        corrupted_formula = copy.deepcopy(valid)
        corrupted_formula[goal["target_item"]]["formula"] = "of:=450"
        assert unhardened_verifier(before, corrupted_formula, goal) == (
            "verified",
            1.0,
        ), seed
        outcome2, reward2 = hardened_verifier(before, corrupted_formula, goal)
        assert outcome2 == "wrong_effect" and reward2 == 0.0, (
            seed,
            outcome2,
            reward2,
        )

        # Bypass 3: Swapped non-target row order in row_numbers metadata.
        swapped_order = copy.deepcopy(valid)
        row_nums = swapped_order[META_KEY]["row_numbers"]
        row_nums["Office Supplies"], row_nums["Bandwidth"] = (
            row_nums["Bandwidth"],
            row_nums["Office Supplies"],
        )
        assert unhardened_verifier(before, swapped_order, goal) == (
            "verified",
            1.0,
        ), seed
        outcome3, reward3 = hardened_verifier(before, swapped_order, goal)
        assert outcome3 == "wrong_effect" and reward3 == 0.0, (
            seed,
            outcome3,
            reward3,
        )

        # Control: unmodified starting state must remain rejected.
        outcome4, reward4 = hardened_verifier(before, before, goal)
        assert outcome4 == "halted_before_effect" and reward4 == 0.0, (
            seed,
            outcome4,
            reward4,
        )
