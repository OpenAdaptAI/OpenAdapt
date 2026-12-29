"""Unit tests for openadapt.dialog_guard (openadapt.dialog-guard/v1)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from openadapt.dialog_guard import (
    DialogGuard,
    DialogHaltEvent,
    DialogHardHaltError,
    DialogType,
)

_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


class _FakePlaywrightDialog:
    def __init__(self, dialog_type: str, message: str) -> None:
        self.type = dialog_type
        self.message = message
        self.accept_called = False
        self.dismiss_called = False

    def accept(self, prompt_text: str | None = None) -> None:
        self.accept_called = True
        raise AssertionError("DialogGuard must NEVER call dialog.accept()")

    def dismiss(self) -> None:
        self.dismiss_called = True
        raise AssertionError("DialogGuard must NEVER call dialog.dismiss()")


class _FakePlaywrightPage:
    def __init__(self, url: str = "https://erp.acme.example/orders/123") -> None:
        self.url = url
        self._listeners: dict[str, list[Any]] = {}

    def on(self, event_name: str, handler: Any) -> None:
        self._listeners.setdefault(event_name, []).append(handler)

    def emit_dialog(self, dialog: _FakePlaywrightDialog) -> None:
        for handler in self._listeners.get("dialog", []):
            handler(dialog)


def test_dialog_halt_event_enforces_never_auto_dismissed_invariants() -> None:
    with pytest.raises(ValidationError):
        DialogHaltEvent(
            event_id="dlg-1",
            dialog_type=DialogType.NATIVE_ALERT,
            message="Warning",
            source_surface="page",
            detected_at_iso="2026-06-15T12:00:00Z",
            auto_dismissed=True,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        DialogHaltEvent(
            event_id="dlg-2",
            dialog_type=DialogType.NATIVE_ALERT,
            message="Warning",
            source_surface="page",
            detected_at_iso="2026-06-15T12:00:00Z",
            hold_required=False,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("pw_type", "expected_enum"),
    [
        ("alert", DialogType.NATIVE_ALERT),
        ("confirm", DialogType.NATIVE_CONFIRM),
        ("prompt", DialogType.NATIVE_PROMPT),
        ("beforeunload", DialogType.BEFOREUNLOAD),
        ("custom_unknown", DialogType.UNKNOWN_INTERSTITIAL),
    ],
)
def test_attach_playwright_page_halts_without_accept_or_dismiss(
    pw_type: str, expected_enum: DialogType
) -> None:
    recorded: list[DialogHaltEvent] = []
    guard = DialogGuard(on_halt=recorded.append, clock=lambda: _NOW)
    page = _FakePlaywrightPage()
    guard.attach_playwright_page(page)

    guard.assert_clear()
    assert guard.halted is False

    dialog = _FakePlaywrightDialog(pw_type, f"Confirm action ({pw_type})")
    page.emit_dialog(dialog)

    assert dialog.accept_called is False
    assert dialog.dismiss_called is False
    assert guard.halted is True
    assert len(recorded) == 1
    assert recorded[0].dialog_type == expected_enum
    assert recorded[0].auto_dismissed is False
    assert recorded[0].hold_required is True
    assert recorded[0].action_taken == "halted_for_human_handoff"

    with pytest.raises(DialogHardHaltError) as exc_info:
        guard.assert_clear()
    assert exc_info.value.event == recorded[0]


def test_check_interstitials_allows_benign_allowlisted_and_halts_on_unexpected_or_critical() -> (
    None
):
    guard = DialogGuard(
        allowed_overlay_ids=("session-help-tooltip",),
        clock=lambda: _NOW,
    )

    # Benign allowlisted overlay does not halt.
    guard.check_interstitials(
        [
            {
                "id": "session-help-tooltip",
                "type": "tooltip",
                "severity": "info",
                "message": "Keyboard shortcuts available",
            }
        ]
    )
    assert guard.halted is False

    # Critical severity ALWAYS halts even if ID is in allowed_overlay_ids.
    with pytest.raises(DialogHardHaltError) as exc_info:
        guard.check_interstitials(
            [
                {
                    "id": "session-help-tooltip",
                    "type": "critical_banner",
                    "severity": "critical",
                    "message": "Threshold exceeded — approval required",
                }
            ]
        )
    assert exc_info.value.event.dialog_type == DialogType.CRITICAL_BANNER
    assert exc_info.value.event.auto_dismissed is False
    assert exc_info.value.event.hold_required is True
    assert guard.halted is True

    # Subsequent calls remain halted until explicit human acknowledgment.
    with pytest.raises(DialogHardHaltError):
        guard.check_interstitials([])

    # Explicit human reset clears the latch while retaining audit history.
    guard.acknowledge_and_reset(
        operator_id="operator.alice",
        reason="Reviewed banner and resolved threshold manually",
    )
    assert guard.halted is False
    assert len(guard.events) == 1
    guard.assert_clear()

    # Unexpected modal overlay halts with zero automated clicks.
    with pytest.raises(DialogHardHaltError) as exc_info2:
        guard.check_interstitials(
            [
                {
                    "id": "unexpected-confirm-modal",
                    "role": "alertdialog",
                    "message": "Proceed with irreversible submission?",
                }
            ],
            source_surface="erp_checkout_modal",
        )
    assert exc_info2.value.event.dialog_type == DialogType.MODAL_OVERLAY
    assert exc_info2.value.event.source_surface == "erp_checkout_modal"
    assert len(guard.events) == 2
