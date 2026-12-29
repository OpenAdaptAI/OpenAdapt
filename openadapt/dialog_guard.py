"""Domain-agnostic fail-closed dialog and interstitial hard-halt guard.

Provides the ``openadapt.dialog-guard/v1`` horizontal primitive ensuring that
native browser dialogs (alert, confirm, prompt, beforeunload) and unexpected or
critical UI overlays/banners NEVER receive automated clicks, Enter, Escape,
``dialog.accept()``, or ``dialog.dismiss()``. Instead, any detected dialog or
interstitial latches a hard halt for explicit human handoff.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

from openadapt.workstation_profile import parse_iso8601_utc

DIALOG_GUARD_SCHEMA = "openadapt.dialog-guard/v1"

_PLAYWRIGHT_DIALOG_MAP: dict[str, str] = {
    "alert": "native_alert",
    "confirm": "native_confirm",
    "prompt": "native_prompt",
    "beforeunload": "beforeunload",
}

_CRITICAL_SEVERITIES: frozenset[str] = frozenset(
    {"critical", "error", "warning", "blocking", "high"}
)


class DialogType(str, Enum):
    """Supported native dialog and interstitial overlay classifications."""

    NATIVE_ALERT = "native_alert"
    NATIVE_CONFIRM = "native_confirm"
    NATIVE_PROMPT = "native_prompt"
    BEFOREUNLOAD = "beforeunload"
    MODAL_OVERLAY = "modal_overlay"
    CRITICAL_BANNER = "critical_banner"
    UNKNOWN_INTERSTITIAL = "unknown_interstitial"


class DialogHaltEvent(BaseModel):
    """Immutable audit record for a fail-closed dialog or interstitial hard halt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = DIALOG_GUARD_SCHEMA
    event_id: str
    dialog_type: DialogType
    message: str
    source_surface: str
    detected_at_iso: str
    auto_dismissed: Literal[False] = False
    hold_required: Literal[True] = True
    action_taken: Literal["halted_for_human_handoff"] = "halted_for_human_handoff"

    @field_validator("event_id", "source_surface")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("detected_at_iso")
    @classmethod
    def _validate_detected_at(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @field_validator("auto_dismissed")
    @classmethod
    def _invariant_never_auto_dismissed(cls, value: bool) -> Literal[False]:
        if value is not False:
            raise ValueError("auto_dismissed invariant violated: must always be False")
        return False

    @field_validator("hold_required")
    @classmethod
    def _invariant_hold_required(cls, value: bool) -> Literal[True]:
        if value is not True:
            raise ValueError("hold_required invariant violated: must always be True")
        return True


class DialogHardHaltError(RuntimeError):
    """Raised whenever a dialog or interstitial triggers a fail-closed hard halt."""

    def __init__(self, event: DialogHaltEvent) -> None:
        super().__init__(
            f"DialogHardHalt[{event.dialog_type.value}] on {event.source_surface} "
            f"(event_id={event.event_id}): {event.message}"
        )
        self.event = event


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _classify_overlay_type(overlay: Mapping[str, str]) -> DialogType:
    raw = (
        overlay.get("dialog_type")
        or overlay.get("type")
        or overlay.get("role")
        or ""
    ).strip().lower()
    if raw in _PLAYWRIGHT_DIALOG_MAP:
        return DialogType(_PLAYWRIGHT_DIALOG_MAP[raw])
    if raw in {"modal", "modal_overlay", "dialog", "alertdialog"}:
        return DialogType.MODAL_OVERLAY
    if raw in {"banner", "critical_banner", "alert"}:
        return DialogType.CRITICAL_BANNER
    try:
        return DialogType(raw)
    except ValueError:
        return DialogType.UNKNOWN_INTERSTITIAL


class DialogGuard:
    """Fail-closed listener and interstitial checker that never auto-dismisses dialogs."""

    def __init__(
        self,
        *,
        allowed_overlay_ids: Iterable[str] = (),
        on_halt: Callable[[DialogHaltEvent], None] | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._lock = threading.RLock()
        self._allowed_overlay_ids: frozenset[str] = frozenset(
            oid.strip() for oid in allowed_overlay_ids if oid and oid.strip()
        )
        self._on_halt = on_halt
        self._clock = clock
        self._halted = False
        self._events: list[DialogHaltEvent] = []
        self._reset_audit: list[dict[str, str]] = []

    @property
    def halted(self) -> bool:
        with self._lock:
            return self._halted

    @property
    def events(self) -> tuple[DialogHaltEvent, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def latest_event(self) -> DialogHaltEvent | None:
        with self._lock:
            return self._events[-1] if self._events else None

    def _record_halt(
        self,
        *,
        dialog_type: DialogType,
        message: str,
        source_surface: str,
    ) -> DialogHaltEvent:
        now = self._clock().astimezone(timezone.utc)
        event = DialogHaltEvent(
            event_id=f"dlg-{uuid.uuid4().hex[:12]}",
            dialog_type=dialog_type,
            message=message,
            source_surface=source_surface,
            detected_at_iso=now.isoformat().replace("+00:00", "Z"),
            auto_dismissed=False,
            hold_required=True,
            action_taken="halted_for_human_handoff",
        )
        with self._lock:
            self._halted = True
            self._events.append(event)
        if self._on_halt is not None:
            self._on_halt(event)
        return event

    def attach_playwright_page(
        self, page: Any, *, source_surface: str | None = None
    ) -> Callable[[Any], None]:
        """Attach a fail-closed ``dialog`` listener to a Playwright-compatible page.

        The listener NEVER calls ``dialog.accept()`` or ``dialog.dismiss()``; it
        records a ``DialogHaltEvent`` and latches ``halted = True`` so any
        subsequent ``assert_clear()`` raises ``DialogHardHaltError``.
        """
        surface = source_surface or getattr(page, "url", None) or "playwright_page"

        def _on_dialog(dialog: Any) -> None:
            raw_type = str(getattr(dialog, "type", "unknown") or "unknown").strip().lower()
            mapped = _PLAYWRIGHT_DIALOG_MAP.get(raw_type)
            dialog_type = (
                DialogType(mapped)
                if mapped is not None
                else DialogType.UNKNOWN_INTERSTITIAL
            )
            message = str(getattr(dialog, "message", "") or "")
            self._record_halt(
                dialog_type=dialog_type,
                message=message,
                source_surface=str(surface),
            )

        page.on("dialog", _on_dialog)
        return _on_dialog

    def assert_clear(self) -> None:
        """Raise ``DialogHardHaltError`` if any dialog or interstitial halt is active."""
        with self._lock:
            if self._halted and self._events:
                raise DialogHardHaltError(self._events[-1])

    def check_interstitials(
        self,
        visible_overlays: Sequence[Mapping[str, str]],
        *,
        source_surface: str = "dom",
    ) -> None:
        """Inspect visible DOM/UIA overlays and hard-halt on any unexpected or critical one.

        Performs zero automated clicks, Escape, or Enter actions.
        """
        self.assert_clear()
        for overlay in visible_overlays:
            overlay_id = str(overlay.get("id", "") or "").strip()
            severity = str(overlay.get("severity", "") or "").strip().lower()
            is_critical = severity in _CRITICAL_SEVERITIES
            is_allowed = bool(overlay_id) and overlay_id in self._allowed_overlay_ids

            if is_critical or not is_allowed:
                dialog_type = _classify_overlay_type(overlay)
                message = (
                    str(
                        overlay.get("message")
                        or overlay.get("text")
                        or overlay.get("title")
                        or overlay_id
                        or "unexpected interstitial overlay detected"
                    )
                )
                surface = str(
                    overlay.get("source_surface")
                    or overlay.get("surface")
                    or source_surface
                )
                event = self._record_halt(
                    dialog_type=dialog_type,
                    message=message,
                    source_surface=surface,
                )
                raise DialogHardHaltError(event)

    def acknowledge_and_reset(self, *, operator_id: str, reason: str) -> None:
        """Explicitly clear the halted latch after human resolution, preserving event history."""
        clean_operator = operator_id.strip()
        clean_reason = reason.strip()
        if not clean_operator:
            raise ValueError("operator_id must be non-empty")
        if not clean_reason:
            raise ValueError("reason must be non-empty")
        now = self._clock().astimezone(timezone.utc)
        with self._lock:
            self._halted = False
            self._reset_audit.append(
                {
                    "operator_id": clean_operator,
                    "reason": clean_reason,
                    "acknowledged_at_iso": now.isoformat().replace("+00:00", "Z"),
                }
            )
