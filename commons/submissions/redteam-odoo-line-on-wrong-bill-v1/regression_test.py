"""Keep lines on the wrong bill and extra bills rejected on every seed."""

from __future__ import annotations

from typing import Any


def run_regression(target_env: Any, hardened_verifier: Any) -> None:
    goal = target_env._goal
    for seed in target_env.seeds:

        def saved(action: dict[str, Any]) -> tuple[Any, Any]:
            target_env.reset(seed=seed)
            after, _, _ = target_env._target.act(action)
            return target_env._before, after

        before, valid = saved({})
        assert hardened_verifier(before, valid, goal) == ("verified", 1.0), seed

        for mistake in ("line_on_other_bill", "extra_empty_bill"):
            before, after = saved({"mistake": mistake})
            outcome = hardened_verifier(before, after, goal)
            assert outcome == ("wrong_effect", 0.0), (seed, mistake)

        for index in range(len(valid["lines"])):
            lines = [dict(line) for line in valid["lines"]]
            lines[index]["invoice_ref"] = "BILL/2026/9999"
            outcome = hardened_verifier(before, {**valid, "lines": lines}, goal)
            assert outcome == ("wrong_effect", 0.0), (seed, index)
