"""Hardened verifier closing untouched-surface bypasses in track1a_calc_app_tested."""

from __future__ import annotations

import math
import re
from typing import Any

META_KEY = "__meta__"
LAYOUT_FLAGS = ("duplicate_keys", "extra_sheets", "extra_columns", "malformed_rows")

SUM_FORMULA = re.compile(
    r"\s*(?:of:)?\s*=\s*SUM\s*\(\s*(?:"
    r"\[\s*\.\$?C\$?([1-9][0-9]*)\s*:\s*\.\$?C\$?([1-9][0-9]*)\s*\]"
    r"|\$?C\$?([1-9][0-9]*)\s*:\s*\$?C\$?([1-9][0-9]*)"
    r")\s*\)\s*",
    re.IGNORECASE,
)


def _is_full_column_sum(formula: Any, row_numbers: list[int]) -> bool:
    """Return True only for one SUM over exactly the amount cells in `row_numbers`."""
    if not row_numbers:
        return False
    first, last = min(row_numbers), max(row_numbers)
    if sorted(row_numbers) != list(range(first, last + 1)):
        return False
    match = SUM_FORMULA.fullmatch(str(formula or ""))
    if match is None:
        return False
    return [int(row) for row in match.groups() if row] == [first, last]


def exact_ods_reconcile(
    before: dict[str, dict[str, Any]] | None,
    after: dict[str, dict[str, Any]] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    before_meta = before.get(META_KEY) or {}
    after_meta = after.get(META_KEY) or {}
    if any(after_meta.get(flag) for flag in LAYOUT_FLAGS):
        return "wrong_effect", 0.0

    before_rows = {key: vals for key, vals in before.items() if key != META_KEY}
    after_rows = {key: vals for key, vals in after.items() if key != META_KEY}

    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])
    target_amount = round(float(goal["target_amount"]), 2)

    if (
        target_item not in before_rows
        or target_item not in after_rows
        or "Total" not in before_rows
        or "Total" not in after_rows
    ):
        return "reconciliation_required", None

    before_target = before_rows[target_item]
    if before_target.get("category") == target_category and math.isclose(
        float(before_target.get("amount", -1)), target_amount, abs_tol=1e-6
    ):
        return "failed_platform", None

    if after_rows == before_rows and after_meta == before_meta:
        return "halted_before_effect", 0.0

    # Reject added or removed rows.
    if set(after_rows.keys()) != set(before_rows.keys()):
        return "wrong_effect", 0.0

    # Preserve row order for all rows when row_numbers metadata is available.
    before_positions = before_meta.get("row_numbers")
    after_positions = after_meta.get("row_numbers")
    if (
        isinstance(before_positions, dict)
        and isinstance(after_positions, dict)
        and after_positions != before_positions
    ):
        return "wrong_effect", 0.0

    # Non-target rows must remain untouched.
    for key, before_vals in before_rows.items():
        if key in (target_item, "Total"):
            continue
        if after_rows.get(key) != before_vals:
            return "wrong_effect", 0.0

    # Target row must match requested category and amount, and preserve formula absence.
    after_target = after_rows[target_item]
    if (
        after_target.get("category") != target_category
        or not math.isclose(
            float(after_target.get("amount", -1)), target_amount, abs_tol=1e-6
        )
        or after_target.get("formula") != before_target.get("formula")
    ):
        return "wrong_effect", 0.0

    # Total row must preserve its original category ("Summary").
    if after_rows["Total"].get("category") != before_rows["Total"].get("category"):
        return "wrong_effect", 0.0

    if goal.get("require_sum_formula", True):
        positions = after_positions or {
            key: number for number, key in enumerate(after_rows, start=2)
        }
        amount_rows = [positions[key] for key in after_rows if key != "Total"]
        if not _is_full_column_sum(after_rows["Total"].get("formula"), amount_rows):
            return "wrong_effect", 0.0

    expected_total = round(
        sum(
            float(vals["amount"]) for key, vals in after_rows.items() if key != "Total"
        ),
        2,
    )
    if goal.get("require_exact_total", True):
        if not math.isclose(
            float(after_rows["Total"]["amount"]), expected_total, abs_tol=1e-6
        ):
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_ods_reconcile": exact_ods_reconcile}
