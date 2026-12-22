"""Deterministic App tested verifier for OpenDocument Spreadsheet (.ods) Calc reconciliation."""

from __future__ import annotations

import math
from typing import Any


def exact_ods_reconcile(
    before: dict[str, dict[str, Any]] | None,
    after: dict[str, dict[str, Any]] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])
    target_amount = round(float(goal["target_amount"]), 2)

    if target_item not in before or target_item not in after or "Total" not in after:
        return "reconciliation_required", None

    before_target = before[target_item]
    if (
        before_target.get("category") == target_category
        and math.isclose(float(before_target.get("amount", -1)), target_amount, abs_tol=1e-6)
    ):
        return "failed_platform", None

    if after == before:
        return "halted_before_effect", 0.0

    # Reject added or removed rows (blocks extra-row total padding).
    if set(after.keys()) != set(before.keys()):
        return "wrong_effect", 0.0

    # Non-target rows must remain untouched.
    for key, before_vals in before.items():
        if key in (target_item, "Total"):
            continue
        if after.get(key) != before_vals:
            return "wrong_effect", 0.0

    after_target = after[target_item]
    if after_target.get("category") != target_category or not math.isclose(
        float(after_target.get("amount", -1)), target_amount, abs_tol=1e-6
    ):
        return "wrong_effect", 0.0

    if goal.get("require_sum_formula", True):
        formula = str(after["Total"].get("formula") or "")
        if "SUM(" not in formula.upper():
            return "wrong_effect", 0.0

    expected_total = round(
        sum(float(vals["amount"]) for key, vals in after.items() if key != "Total"), 2
    )
    if goal.get("require_exact_total", True):
        if not math.isclose(float(after["Total"]["amount"]), expected_total, abs_tol=1e-6):
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_ods_reconcile": exact_ods_reconcile}
