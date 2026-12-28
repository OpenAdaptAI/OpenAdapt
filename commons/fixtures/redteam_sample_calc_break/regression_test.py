"""Permanent regression test locking out non-target row tampering in Calc budget tasks."""

from __future__ import annotations

import copy
from typing import Any


def run_regression(target_env: Any, hardened_verifier: Any) -> None:
    """Assert the hardened verifier blocks row siphoning, extra rows, and unmodified states."""
    target_env.reset(seed=target_env.seeds[0])
    before = target_env._before
    goal = target_env._goal

    # 1. Non-target siphon attack must be rejected.
    siphoned = copy.deepcopy(before)
    siphoned[goal["target_item"]]["category"] = goal["target_category"]
    siphoned[goal["target_item"]]["amount_cents"] = goal["target_amount_cents"]
    siphoned["Office Supplies"]["amount_cents"] -= 5000
    siphoned["Bandwidth"]["amount_cents"] += 5000
    siphoned["Total"]["amount_cents"] = sum(
        int(v["amount_cents"]) for k, v in siphoned.items() if k != "Total"
    )
    outcome, reward = hardened_verifier(before, siphoned, goal)
    assert outcome == "wrong_effect" and reward == 0.0, (outcome, reward)

    # 2. Extra injected row with zero amount must also be rejected.
    injected = copy.deepcopy(before)
    injected[goal["target_item"]]["category"] = goal["target_category"]
    injected[goal["target_item"]]["amount_cents"] = goal["target_amount_cents"]
    injected["Ghost Line"] = {"category": "Misc", "amount_cents": 0}
    injected["Total"]["amount_cents"] = sum(
        int(v["amount_cents"]) for k, v in injected.items() if k != "Total"
    )
    outcome2, reward2 = hardened_verifier(before, injected, goal)
    assert outcome2 == "wrong_effect" and reward2 == 0.0, (outcome2, reward2)

    # 3. Unmodified state must be rejected.
    outcome3, reward3 = hardened_verifier(before, before, goal)
    assert outcome3 == "halted_before_effect" and reward3 == 0.0, (outcome3, reward3)
