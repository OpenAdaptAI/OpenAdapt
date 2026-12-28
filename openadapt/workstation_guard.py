"""Pre-action enterprise WorkstationGuard evaluated before every UI/actuator action.

Enforces fail-closed workstation safety invariants:
1. OS screen-lock check via pluggable probe.
2. System sleep / wall-clock jump detection latching a hold until explicit human resume.
3. Configurable local work-window schedule (days and hours).
4. Strict origin and path allowlisting with traversal, null-byte, and scheme rejection.
5. Human takeover hold latching paused until explicit resume.
6. Voice-copilot-aware microphone yield policy (`pause_on_microphone=False` default).
7. Unresolved reconciliation hold blocking new mutations until reconciled.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote, urlsplit

from openadapt.workstation_profile import GuardPolicy


@dataclass(frozen=True)
class GuardDecision:
    """Structured pre-action guard decision without sensitive payload details."""

    allowed: bool
    reason_code: str
    detail: str


def _normalize_origin(origin: str) -> str | None:
    if not origin or "\x00" in origin or any(ord(ch) < 32 for ch in origin):
        return None
    parsed = urlsplit(origin)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname.lower()
    if parsed.port is not None:
        return f"{scheme}://{host}:{parsed.port}"
    return f"{scheme}://{host}"


def _validate_target_path(target_path: str) -> tuple[bool, str]:
    """Validate target path against traversal, null bytes, backslashes, and schemes."""
    if not target_path:
        return False, "empty target path"
    if "\x00" in target_path or "\\" in target_path:
        return False, "target path contains null byte or backslash"
    if "://" in target_path:
        return False, "target path must not contain a URI scheme"

    decoded = unquote(target_path)
    if "\x00" in decoded or "\\" in decoded or "://" in decoded:
        return False, "decoded target path contains forbidden sequence"

    for candidate in (target_path, decoded):
        if any(ord(ch) < 32 for ch in candidate):
            return False, "target path contains control characters"
        segments = candidate.split("/")
        if ".." in segments:
            return False, "target path contains '..' traversal segment"

    normalized = decoded if decoded.startswith("/") else f"/{decoded}"
    return True, normalized


def _path_matches_prefix(normalized_path: str, prefix: str) -> bool:
    clean_prefix = prefix.rstrip("/")
    if not clean_prefix:
        return normalized_path.startswith("/")
    return normalized_path == clean_prefix or normalized_path.startswith(
        f"{clean_prefix}/"
    )


class WorkstationGuard:
    """Fail-closed pre-action guard evaluated before every UI or actuator operation."""

    def __init__(
        self,
        policy: GuardPolicy,
        *,
        allowed_origins: Iterable[str] = (),
        screen_lock_probe: Callable[[], bool] | None = None,
        microphone_active_probe: Callable[[], bool] | None = None,
        reconciliation_pending_probe: Callable[[], bool] | None = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        local_datetime_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.policy = policy
        normalized_origins: set[str] = set()
        for raw_origin in allowed_origins:
            norm = _normalize_origin(raw_origin)
            if norm is None:
                raise ValueError(f"invalid allowed origin: {raw_origin!r}")
            normalized_origins.add(norm)
        self._allowed_origins: frozenset[str] = frozenset(normalized_origins)
        self._screen_lock_probe = screen_lock_probe
        self._microphone_active_probe = microphone_active_probe
        self._reconciliation_pending_probe = reconciliation_pending_probe
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._local_datetime_fn = local_datetime_fn or datetime.now

        self._lock = threading.Lock()
        self._last_wall_ts = float(self._wall_clock())
        self._last_mono_ts = float(self._monotonic_clock())
        self._clock_jump_latched = False
        self._human_takeover_latched = False
        self._unresolved_reconciliation = False

    def mark_human_takeover(self) -> None:
        """Latch a human-takeover hold until explicit human resume()."""
        with self._lock:
            self._human_takeover_latched = True

    def mark_unresolved_reconciliation(self, pending: bool = True) -> None:
        """Set or clear the unresolved reconciliation hold."""
        with self._lock:
            self._unresolved_reconciliation = pending

    def resume(
        self,
        *,
        clear_human_takeover: bool = True,
        clear_clock_jump: bool = True,
    ) -> None:
        """Explicitly resume after latched holds and reset clock-jump baseline."""
        with self._lock:
            if clear_human_takeover:
                self._human_takeover_latched = False
            if clear_clock_jump:
                self._clock_jump_latched = False
            self._last_wall_ts = float(self._wall_clock())
            self._last_mono_ts = float(self._monotonic_clock())

    def active_holds(self) -> tuple[str, ...]:
        """Return currently latched hold identifiers for operational diagnostics."""
        with self._lock:
            holds: list[str] = []
            if self._clock_jump_latched:
                holds.append("clock_jump_hold")
            if self._human_takeover_latched:
                holds.append("human_takeover_hold")
            if self._unresolved_reconciliation:
                holds.append("unresolved_reconciliation")
            return tuple(holds)

    def check_pre_action(
        self,
        *,
        target_origin: str | None = None,
        target_path: str | None = None,
        action_kind: str = "mutation",
    ) -> GuardDecision:
        """Evaluate all guard invariants before executing a UI or actuator action."""
        screen_decision = self._evaluate_screen_lock()
        if not screen_decision.allowed:
            return screen_decision

        clock_decision = self._evaluate_clock_jump()
        if not clock_decision.allowed:
            return clock_decision

        takeover_decision = self._evaluate_human_takeover()
        if not takeover_decision.allowed:
            return takeover_decision

        reconciliation_decision = self._evaluate_reconciliation(action_kind)
        if not reconciliation_decision.allowed:
            return reconciliation_decision

        window_decision = self._evaluate_work_window()
        if not window_decision.allowed:
            return window_decision

        mic_decision = self._evaluate_microphone()
        if not mic_decision.allowed:
            return mic_decision

        origin_decision = self._evaluate_origin(target_origin)
        if not origin_decision.allowed:
            return origin_decision

        path_decision = self._evaluate_path(target_path)
        if not path_decision.allowed:
            return path_decision

        return GuardDecision(
            allowed=True,
            reason_code="allow",
            detail="pre-action guard permitted action",
        )

    def _evaluate_screen_lock(self) -> GuardDecision:
        if not self.policy.require_unlocked_screen or self._screen_lock_probe is None:
            return GuardDecision(allowed=True, reason_code="allow", detail="ok")
        try:
            locked = self._screen_lock_probe()
        except (OSError, RuntimeError, ValueError):
            return GuardDecision(
                allowed=False,
                reason_code="screen_lock_probe_error",
                detail="screen lock probe failed; failing closed",
            )
        if not isinstance(locked, bool):
            return GuardDecision(
                allowed=False,
                reason_code="screen_lock_probe_error",
                detail="screen lock probe returned non-boolean value",
            )
        if locked:
            return GuardDecision(
                allowed=False,
                reason_code="screen_locked",
                detail="workstation screen is locked",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_clock_jump(self) -> GuardDecision:
        with self._lock:
            now_wall = float(self._wall_clock())
            now_mono = float(self._monotonic_clock())
            wall_delta = now_wall - self._last_wall_ts
            mono_delta = now_mono - self._last_mono_ts
            drift = abs(wall_delta - mono_delta)

            if drift > self.policy.max_clock_jump_seconds:
                self._clock_jump_latched = True
            else:
                self._last_wall_ts = now_wall
                self._last_mono_ts = now_mono

            if self._clock_jump_latched:
                return GuardDecision(
                    allowed=False,
                    reason_code="clock_jump_hold",
                    detail="sleep or wall-clock jump detected; explicit human resume required",
                )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_human_takeover(self) -> GuardDecision:
        with self._lock:
            latched = self._human_takeover_latched
        if self.policy.pause_on_human_takeover and latched:
            return GuardDecision(
                allowed=False,
                reason_code="human_takeover_hold",
                detail="human takeover hold active; explicit resume required",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_reconciliation(self, action_kind: str) -> GuardDecision:
        if (
            not self.policy.block_on_unresolved_reconciliation
            or action_kind == "read_only"
        ):
            return GuardDecision(allowed=True, reason_code="allow", detail="ok")
        with self._lock:
            pending = self._unresolved_reconciliation
        if not pending and self._reconciliation_pending_probe is not None:
            try:
                pending = bool(self._reconciliation_pending_probe())
            except (OSError, RuntimeError, ValueError):
                return GuardDecision(
                    allowed=False,
                    reason_code="reconciliation_probe_error",
                    detail="reconciliation probe failed; blocking mutation",
                )
        if pending:
            return GuardDecision(
                allowed=False,
                reason_code="unresolved_reconciliation",
                detail="unresolved reconciliation pending; mutations blocked",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_work_window(self) -> GuardDecision:
        now_local = self._local_datetime_fn()
        if (
            self.policy.work_window_days is not None
            and now_local.weekday() not in self.policy.work_window_days
        ):
            return GuardDecision(
                allowed=False,
                reason_code="outside_work_window",
                detail="current weekday is outside configured work window",
            )
        if (
            self.policy.work_window_start_hour is not None
            and self.policy.work_window_end_hour is not None
        ):
            hour = now_local.hour
            if not (
                self.policy.work_window_start_hour
                <= hour
                < self.policy.work_window_end_hour
            ):
                return GuardDecision(
                    allowed=False,
                    reason_code="outside_work_window",
                    detail="current local hour is outside configured work window",
                )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_microphone(self) -> GuardDecision:
        if not self.policy.pause_on_microphone or self._microphone_active_probe is None:
            return GuardDecision(allowed=True, reason_code="allow", detail="ok")
        try:
            mic_active = self._microphone_active_probe()
        except (OSError, RuntimeError, ValueError):
            return GuardDecision(
                allowed=False,
                reason_code="microphone_probe_error",
                detail="microphone probe failed; failing closed",
            )
        if mic_active:
            return GuardDecision(
                allowed=False,
                reason_code="microphone_active",
                detail="microphone is active and pause_on_microphone is enabled",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_origin(self, target_origin: str | None) -> GuardDecision:
        if target_origin is None:
            if self._allowed_origins:
                return GuardDecision(
                    allowed=False,
                    reason_code="origin_required",
                    detail="target_origin is required when origin allowlist is configured",
                )
            return GuardDecision(allowed=True, reason_code="allow", detail="ok")

        normalized = _normalize_origin(target_origin)
        if normalized is None:
            return GuardDecision(
                allowed=False,
                reason_code="invalid_target_origin",
                detail="target_origin is malformed or uses a disallowed scheme",
            )
        if self._allowed_origins and normalized not in self._allowed_origins:
            return GuardDecision(
                allowed=False,
                reason_code="origin_not_allowed",
                detail="target_origin is not in workstation allowlist",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")

    def _evaluate_path(self, target_path: str | None) -> GuardDecision:
        if target_path is None:
            return GuardDecision(allowed=True, reason_code="allow", detail="ok")
        ok, normalized_or_err = _validate_target_path(target_path)
        if not ok:
            return GuardDecision(
                allowed=False,
                reason_code="path_traversal_rejected",
                detail=normalized_or_err,
            )
        prefixes = self.policy.allowed_path_prefixes
        if prefixes and not any(
            _path_matches_prefix(normalized_or_err, prefix) for prefix in prefixes
        ):
            return GuardDecision(
                allowed=False,
                reason_code="path_not_allowed",
                detail="target_path is outside configured allowed_path_prefixes",
            )
        return GuardDecision(allowed=True, reason_code="allow", detail="ok")
