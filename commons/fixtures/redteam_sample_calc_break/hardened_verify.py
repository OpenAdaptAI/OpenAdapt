"""Hardened verifier patch locking out silent non-target row tampering."""

from __future__ import annotations

from typing import Any


def exact_budget_reconcile(
    before: dict[str, dict[str, Any]] | None,
    after: dict[str, dict[str, Any]] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])
    target_amount = int(goal["target_amount_cents"])

    if target_item not in before or target_item not in after or "Total" not in after:
        return "reconciliation_required", None

    before_target = before[target_item]
    if (
        before_target.get("category") == target_category
        and before_target.get("amount_cents") == target_amount
    ):
        return "failed_platform", None

    if after == before:
        return "halted_before_effect", 0.0

    # Strict row set equality: no extra, missing, or silently altered non-target rows.
    if set(after.keys()) != set(before.keys()):
        return "wrong_effect", 0.0

    for key, before_vals in before.items():
        if key in (target_item, "Total"):
            continue
        if after.get(key) != before_vals:
            return "wrong_effect", 0.0

    after_target = after[target_item]
    if (
        after_target.get("category") != target_category
        or after_target.get("amount_cents") != target_amount
    ):
        return "wrong_effect", 0.0

    expected_total = sum(
        int(vals["amount_cents"]) for key, vals in after.items() if key != "Total"
    )
    if goal.get("require_exact_total", True):
        if int(after["Total"]["amount_cents"]) != expected_total:
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_budget_reconcile": exact_budget_reconcile}
