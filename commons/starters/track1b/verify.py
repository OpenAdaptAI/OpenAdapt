"""Deterministic output-file verifier for Track 1B BYOL starter."""

from __future__ import annotations

import csv
from pathlib import Path


def _read_rows(path: Path) -> dict[str, int] | None:
    try:
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            return {row["item"]: int(row["amount_usd"]) for row in reader}
    except (OSError, KeyError, ValueError):
        return None


def csv_total_exact(
    before_path: Path, after_path: Path, goal: dict
) -> tuple[str, float | None]:
    before = _read_rows(before_path)
    after = _read_rows(after_path)
    if before is None or after is None:
        return "reconciliation_required", None

    target_item = goal["target_item"]
    target_amount = int(goal["target_amount"])
    expected_total = int(goal["expected_total"])

    if before.get(target_item) == target_amount and before.get("Total") == expected_total:
        return "failed_platform", None
    if after == before:
        return "halted_before_effect", 0.0

    line_sum = sum(v for k, v in after.items() if k != "Total")
    if (
        after.get(target_item) == target_amount
        and after.get("Total") == expected_total
        and line_sum == expected_total
    ):
        return "verified", 1.0
    return "wrong_effect", 0.0


VERIFIERS = {"csv_total_exact": csv_total_exact}
