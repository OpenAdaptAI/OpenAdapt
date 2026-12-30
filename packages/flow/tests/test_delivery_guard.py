"""Unit tests for the Flow pre-delivery governance hook (DeliveryGuard)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openadapt_flow.backend import StructuralResolutionRefused
from openadapt_flow.runtime.delivery_freshness import recheck_pending_delivery
from openadapt_flow.runtime.delivery_guard import (
    DeliveryGuard,
    DeliveryGuardBlockedError,
    evaluate_delivery_guard,
    resolve_delivery_guard,
)
from openadapt_flow.runtime.human_yield import HumanYieldMonitor


class _RecordingGuard:
    def __init__(self, *, block_reason: str | None = None, detail: str = "") -> None:
        self.calls: list[tuple[str, str, str]] = []
        self._block_reason = block_reason
        self._detail = detail

    def check_before_delivery(
        self,
        step_id: str,
        action_kind: str,
        target_summary: str,
    ) -> None:
        self.calls.append((step_id, action_kind, target_summary))
        if self._block_reason is not None:
            raise DeliveryGuardBlockedError(self._block_reason, self._detail)


def test_delivery_guard_protocol_runtime_checkable() -> None:
    guard = _RecordingGuard()
    assert isinstance(guard, DeliveryGuard)


def test_recheck_pending_delivery_passes_when_guard_allows() -> None:
    guard = _RecordingGuard()
    monitor = HumanYieldMonitor(delivery_guard=guard)
    replayer = SimpleNamespace(
        _yield_monitor=monitor,
        _current_step=SimpleNamespace(action="click"),
    )
    result = SimpleNamespace(
        step_id="step_1",
        intent="Click Save",
        safety_halt=False,
        failure_category=None,
        delivery_attempted=None,
    )

    recheck_pending_delivery(replayer, (), result)

    assert guard.calls == [("step_1", "click", "Click Save")]
    assert result.safety_halt is False
    assert result.failure_category is None
    assert result.delivery_attempted is None


@pytest.mark.parametrize(
    "reason_code,detail",
    [
        ("panic_stop_active", "operator triggered panic stop"),
        ("undeclared_dialog_halt", "unexpected modal dialog blocking target"),
        ("workstation_screen_locked", "OS screen is locked"),
        ("grant_revoked", "device grant revoked before delivery"),
    ],
)
def test_recheck_pending_delivery_vetoes_input_without_attempt(
    reason_code: str, detail: str
) -> None:
    guard = _RecordingGuard(block_reason=reason_code, detail=detail)
    monitor = HumanYieldMonitor(delivery_guard=guard)
    replayer = SimpleNamespace(
        _yield_monitor=monitor,
        _current_step=SimpleNamespace(action=SimpleNamespace(value="type")),
    )
    result = SimpleNamespace(
        step_id="step_submit",
        intent="Enter order code",
        safety_halt=False,
        failure_category=None,
        delivery_attempted=False,
    )

    with pytest.raises(StructuralResolutionRefused) as exc_info:
        recheck_pending_delivery(replayer, (), result)

    assert isinstance(exc_info.value.__cause__, DeliveryGuardBlockedError)
    assert exc_info.value.__cause__.reason_code == reason_code
    assert result.safety_halt is True
    assert result.failure_category == reason_code
    assert result.delivery_attempted is False
    assert guard.calls == [("step_submit", "type", "Enter order code")]


def test_recheck_pending_delivery_noop_when_no_guard_attached() -> None:
    replayer = SimpleNamespace(_yield_monitor=HumanYieldMonitor())
    result = SimpleNamespace(
        step_id="step_1",
        intent="Read status",
        safety_halt=False,
        failure_category=None,
    )

    assert resolve_delivery_guard(replayer) is None
    evaluate_delivery_guard(replayer, result)
    recheck_pending_delivery(replayer, (), result)
    assert result.safety_halt is False
