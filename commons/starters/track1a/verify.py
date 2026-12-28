"""Deterministic Track 1A verifier for synthetic VS Code settings."""

from __future__ import annotations


def exact_settings(before: dict | None, after: dict | None, goal: dict) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if before == goal:
        return "failed_platform", None
    if after == goal:
        return "verified", 1.0
    if after == before:
        return "halted_before_effect", 0.0
    return "wrong_effect", 0.0


VERIFIERS = {"exact_settings": exact_settings}
