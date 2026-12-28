"""Deterministic App tested verifier for OpenDocument Spreadsheet (.ods) Calc reconciliation."""

from __future__ import annotations

import math
import re
from typing import Any

META_KEY = "__meta__"
LAYOUT_FLAGS = ("duplicate_keys", "extra_sheets", "extra_columns", "malformed_rows")
# Parts of the sheet the task never asks anyone to change. `row_numbers` covers row order.
UNTOUCHED_LAYOUT = ("sheet_name", "header", "row_numbers", "label_formulas")

# One SUM over one range in column C, as ODF `[.C2:.C4]` or plain `C2:C4`. Spaces are allowed
# only between tokens, and `$` only before a column or row.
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

    # Reject content that the row mapping cannot represent, such as a second row with the
    # same item name, another sheet, or a filled cell beyond column C.
    meta = after.get(META_KEY) or {}
    if any(meta.get(flag) for flag in LAYOUT_FLAGS):
        return "wrong_effect", 0.0
    # The .ods reader always reports the layout. Only hand-built states have none, and
    # then both sides must have none.
    before_meta = before.get(META_KEY) or {}
    layout_changed = any(
        meta.get(key) != before_meta.get(key) for key in UNTOUCHED_LAYOUT
    )
    before = {key: vals for key, vals in before.items() if key != META_KEY}
    after = {key: vals for key, vals in after.items() if key != META_KEY}

    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])
    target_amount = round(float(goal["target_amount"]), 2)

    if any(key not in state for key in (target_item, "Total") for state in (before, after)):
        return "reconciliation_required", None

    before_target = before[target_item]
    if (
        before_target.get("category") == target_category
        and math.isclose(float(before_target.get("amount", -1)), target_amount, abs_tol=1e-6)
    ):
        return "failed_platform", None

    if after == before and not layout_changed:
        return "halted_before_effect", 0.0

    # Reject a changed sheet name, header row, row position, or label formula.
    if layout_changed:
        return "wrong_effect", 0.0

    # Reject added, removed, or reordered rows (blocks extra-row total padding).
    if list(after) != list(before):
        return "wrong_effect", 0.0

    # The task does not ask for a new Total label.
    if after["Total"].get("category") != before["Total"].get("category"):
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
    # The target amount is typed in as a number. A formula there (`of:=450`) shows the same
    # value but changes what the cell is.
    if after_target.get("formula") != before_target.get("formula"):
        return "wrong_effect", 0.0

    if goal.get("require_sum_formula", True):
        # Without reader metadata, rows are numbered in order below the header row.
        positions = meta.get("row_numbers") or {
            key: number for number, key in enumerate(after, start=2)
        }
        amount_rows = [positions[key] for key in after if key != "Total"]
        if not _is_full_column_sum(after["Total"].get("formula"), amount_rows):
            return "wrong_effect", 0.0

    expected_total = round(
        sum(float(vals["amount"]) for key, vals in after.items() if key != "Total"), 2
    )
    if goal.get("require_exact_total", True):
        if not math.isclose(float(after["Total"]["amount"]), expected_total, abs_tol=1e-6):
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_ods_reconcile": exact_ods_reconcile}
