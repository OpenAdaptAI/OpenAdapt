"""Deterministic Track 1A verifier for monthly expense ledger reconciliation (#3000)."""

from __future__ import annotations

import re
from typing import Any

EXPECTED_HEADER = ["expense_id", "description", "category", "amount"]
ALLOWED_CATEGORIES = frozenset({"Operations", "Infrastructure", "Travel"})
_AMOUNT_RE = re.compile(r"^\$?(?P<whole>\d+(?:,\d{3})*|\d+)(?:\.(?P<frac>\d{1,2}))?$")


def _parse_amount_cents(raw: Any) -> int | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    match = _AMOUNT_RE.fullmatch(text)
    if match is None:
        return None
    whole = int(match.group("whole").replace(",", ""))
    frac_str = match.group("frac") or "00"
    frac = int(frac_str.ljust(2, "0"))
    return whole * 100 + frac


def _parse_ledger(state: dict[str, Any] | None) -> dict[str, dict[str, Any]] | None:
    if not isinstance(state, dict):
        return None
    if state.get("header") != EXPECTED_HEADER:
        return None
    if state.get("extra_columns") or state.get("malformed_rows"):
        return None
    rows = state.get("rows")
    if not isinstance(rows, list) or not rows:
        return None

    parsed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        expense_id = str(row.get("expense_id", "")).strip()
        description = str(row.get("description", "")).strip()
        category = str(row.get("category", "")).strip()
        cents = _parse_amount_cents(row.get("amount"))
        if not expense_id or not description or not category or cents is None:
            return None
        # Reject duplicate row keys (prevents duplicate-key shadowing).
        if expense_id in parsed:
            return None
        parsed[expense_id] = {
            "description": description,
            "category": category,
            "amount_cents": cents,
        }
    return parsed


def exact_expense_ledger_reconcile(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_rows = _parse_ledger(before)
    if before_rows is None:
        return "reconciliation_required", None

    after_rows = _parse_ledger(after)
    if after_rows is None:
        return "wrong_effect", 0.0

    target_id = str(goal["target_expense_id"])
    target_desc = str(goal["target_description"])
    target_category = str(goal["target_category"])
    target_amount = int(goal["target_amount_cents"])
    expected_line_count = int(goal.get("expected_line_count", 10))

    if target_id not in before_rows or "Total" not in before_rows:
        return "reconciliation_required", None

    before_line_sum = sum(
        vals["amount_cents"] for key, vals in before_rows.items() if key != "Total"
    )
    if (
        before_rows[target_id]["category"] == target_category
        and before_rows[target_id]["amount_cents"] == target_amount
        and before_rows["Total"]["amount_cents"] == before_line_sum
    ):
        return "failed_platform", None

    # Exact row key set equality and line count check.
    if set(after_rows.keys()) != set(before_rows.keys()):
        return "wrong_effect", 0.0

    line_keys = [k for k in after_rows if k != "Total"]
    if len(line_keys) != expected_line_count:
        return "wrong_effect", 0.0

    # Non-target expense rows must remain completely untouched.
    for key, before_vals in before_rows.items():
        if key in (target_id, "Total"):
            continue
        if after_rows[key] != before_vals:
            return "wrong_effect", 0.0

    # Target expense row must match description, category, and exact cents.
    after_target = after_rows[target_id]
    if (
        after_target["description"] != target_desc
        or after_target["category"] != target_category
        or after_target["category"] not in ALLOWED_CATEGORIES
        or after_target["amount_cents"] != target_amount
    ):
        return "wrong_effect", 0.0

    # Total row must preserve its Summary category and description and match exact sum.
    if (
        after_rows["Total"]["category"] != before_rows["Total"]["category"]
        or after_rows["Total"]["description"] != before_rows["Total"]["description"]
    ):
        return "wrong_effect", 0.0

    expected_total = sum(after_rows[k]["amount_cents"] for k in line_keys)
    if goal.get("require_exact_total", True):
        if after_rows["Total"]["amount_cents"] != expected_total:
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_expense_ledger_reconcile": exact_expense_ledger_reconcile}
