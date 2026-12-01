"""The level a save reaches from its post-save screen check.

A save confirmed on the acting screen (level 1, ``same_screen``) whose
post-save screen check is complete and was read again after reopening the
record on a fresh page load reaches level 2, ``reopened``: the check a
careful person does when they reopen the record. Nothing else changes a
save's level.
"""

from __future__ import annotations

from typing import Any

from openadapt_flow.check_level import CheckLevel

__all__ = ["with_screen_check"]


def with_screen_check(level: CheckLevel, screen_check: Any) -> CheckLevel:
    """``level``, raised to ``reopened`` by a complete reopened screen check."""

    if CheckLevel(level) is not CheckLevel.SAME_SCREEN or screen_check is None:
        return CheckLevel(level)
    try:
        from openadapt_types.check_level import ScreenCheck
    except ImportError:  # pragma: no cover - openadapt-types before 0.25
        return CheckLevel(level)
    data = (
        screen_check.model_dump(mode="json")
        if hasattr(screen_check, "model_dump")
        else screen_check
    )
    check = ScreenCheck.from_mapping(data)
    if check is not None and check.complete and check.reopened:
        return CheckLevel.REOPENED
    return CheckLevel(level)
