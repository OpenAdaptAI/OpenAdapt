"""Pre-delivery governance guard hook evaluated immediately before Flow input.

Provides a minimal, domain-agnostic protocol seam so an outer governance shell
(such as workstation guard, dialog hard-halt, revocation, or panic-stop policy)
can veto physical input inside ``recheck_pending_delivery`` right before the
backend emits an input edge — without adding lines to ``replayer.py``.

A refusal raised here proves that the input was never attempted.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


class DeliveryGuardBlockedError(RuntimeError):
    """Raised by a ``DeliveryGuard`` to veto physical input before delivery."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        self.reason_code = reason_code.strip() or "delivery_guard_blocked"
        self.detail = detail.strip()
        message = (
            f"{self.reason_code}: {self.detail}" if self.detail else self.reason_code
        )
        super().__init__(message)


@runtime_checkable
class DeliveryGuard(Protocol):
    """Pre-delivery hook checked immediately before a Flow backend emits input."""

    def check_before_delivery(
        self,
        step_id: str,
        action_kind: str,
        target_summary: str,
    ) -> None:
        """Raise :class:`DeliveryGuardBlockedError` if delivery must be refused."""
        ...


def _extract_action_kind(replayer: Any, result: Any) -> str:
    raw = getattr(result, "action_kind", None)
    if raw is None:
        current_step = getattr(replayer, "_current_step", None)
        raw = getattr(current_step, "action", None)
    if raw is None:
        return ""
    return str(getattr(raw, "value", raw))


def resolve_delivery_guard(replayer: Any) -> Any:
    """Return an attached ``DeliveryGuard`` from ``yield_monitor`` or ``replayer``."""
    yield_monitor = getattr(replayer, "_yield_monitor", None)
    if yield_monitor is None:
        yield_monitor = getattr(replayer, "yield_monitor", None)
    if yield_monitor is not None:
        guard = getattr(yield_monitor, "delivery_guard", None)
        if guard is not None:
            return guard
    return getattr(replayer, "delivery_guard", None)


def evaluate_delivery_guard(replayer: Any, result: Any) -> None:
    """Invoke the attached ``DeliveryGuard`` immediately before backend input."""
    guard = resolve_delivery_guard(replayer)
    if guard is None:
        return
    check = getattr(guard, "check_before_delivery", None)
    if check is None:
        return
    step_id = str(getattr(result, "step_id", "") or "")
    action_kind = _extract_action_kind(replayer, result)
    target_summary = str(getattr(result, "intent", "") or "")
    check(step_id, action_kind, target_summary)


__all__ = [
    "DeliveryGuard",
    "DeliveryGuardBlockedError",
    "evaluate_delivery_guard",
    "resolve_delivery_guard",
]
