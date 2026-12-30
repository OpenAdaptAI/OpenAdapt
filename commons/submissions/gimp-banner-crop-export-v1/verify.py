"""Deterministic verifier for the banner crop and export."""

from __future__ import annotations

HEX_PER_PIXEL = 6  # Each RGB pixel is three bytes, written as six hex characters.


def exact_banner_crop(
    before: dict | None, after: dict | None, goal: dict
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if goal["output"] in before:
        return "failed_platform", None
    if after == before:
        return "halted_before_effect", 0.0
    if set(after) != {goal["source"], goal["output"]}:
        return "wrong_effect", 0.0
    if after[goal["source"]] != before[goal["source"]]:
        return "wrong_effect", 0.0
    saved = after[goal["output"]]
    if (saved["width"], saved["height"]) != (goal["width"], goal["height"]):
        return "wrong_effect", 0.0
    left = goal["x"] * HEX_PER_PIXEL
    right = left + goal["width"] * HEX_PER_PIXEL
    top = goal["y"]
    bottom = top + goal["height"]
    source_rows = before[goal["source"]]["rows"]
    if saved["rows"] != [row[left:right] for row in source_rows[top:bottom]]:
        return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"exact_banner_crop": exact_banner_crop}
