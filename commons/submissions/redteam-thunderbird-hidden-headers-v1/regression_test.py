"""Keep altered headers rejected and Thunderbird's own headers accepted."""

from __future__ import annotations

from typing import Any

BAD_LINES = (
    "Reply-To: attacker@example.net",
    "Bcc: other@example.net",
    "From: ceo@example.org",
    "X-Mozilla-Status: 0009",
)
OWN_LINES = "X-Mozilla-Status: 0001\nX-Mozilla-Status2: 00000000"


def run_regression(target_env: Any, hardened_verifier: Any) -> None:
    goal = target_env._goal
    for seed in target_env.seeds:
        target_env.reset(seed=seed)
        before = target_env._before
        action = {"move_invoices": True, "add_filter_rule": True}
        valid, _, _ = target_env._target.act(action)

        def outcome(folder: str, line: str) -> tuple[str, float | None]:
            text = valid[folder].replace("\nSubject:", f"\n{line}\nSubject:", 1)
            return hardened_verifier(before, {**valid, folder: text}, goal)

        assert hardened_verifier(before, valid, goal) == ("verified", 1.0), seed
        for folder in ("inbox_mbox", "invoices_mbox"):
            assert outcome(folder, OWN_LINES) == ("verified", 1.0), (seed, folder)
            for line in BAD_LINES:
                assert outcome(folder, line) == ("wrong_effect", 0.0), (seed, line)
