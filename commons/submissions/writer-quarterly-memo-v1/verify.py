"""Deterministic verifier for the quarterly budget memo."""

from __future__ import annotations

import math


def _amounts(memo: dict) -> dict[str, float] | None:
    """Return the table as {name: amount}, or None if a row is malformed."""
    try:
        return {name: float(amount) for name, amount in memo["rows"]}
    except ValueError:
        return None


def exact_memo(
    before: dict | None, after: dict | None, goal: dict
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if before["headings"] == [goal["title"]]:
        return "failed_platform", None
    if after == before:
        return "halted_before_effect", 0.0
    if after["headings"] != [goal["title"]]:
        return "wrong_effect", 0.0
    if after["paragraphs"] != before["paragraphs"]:
        return "wrong_effect", 0.0
    old = _amounts(before)
    new = _amounts(after)
    if old is None or new is None:
        return "wrong_effect", 0.0
    if [row[0] for row in after["rows"]] != [row[0] for row in before["rows"]]:
        return "wrong_effect", 0.0
    department = goal["department"]
    expected = {**old, department: float(goal["amount"])}
    expected["Total"] = sum(v for name, v in expected.items() if name != "Total")
    for name, amount in expected.items():
        if not math.isclose(new[name], amount, abs_tol=0.001):
            return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"exact_memo": exact_memo}
