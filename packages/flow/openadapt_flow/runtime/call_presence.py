"""Multi-signal enterprise call and meeting detection controller.

Combines independent, privacy-preserving signals on the physical host without
installing anything inside remote VDIs (Windows 365, AVD, RDP, Citrix):

1. **Microsoft Graph Presence** (``/v1.0/me/presence``): catches Teams calls on
   any device or inside unredirected VDIs. Reads status only, never content.
2. **Zoom Presence** (``/v2/users/me/presence_status``): catches Zoom meetings
   and phone calls across devices. Reads status only, never content.
3. **Host Audio & Camera**: checks host microphone and webcam capture activity
   (including redirected VDI audio and Teams/Zoom/Citrix media optimization).
4. **Local Visual Call Controls**: inspects visible VDI frame text locally in
   memory for active call toolbars (e.g. Leave/Mute + call timer) and discards
   the frame immediately.
5. **Calendar Busy Hint**: optional free/busy hint (low confidence by default).

Combining rule:
- Any active **high-confidence** signal pauses immediately.
- Two independent active **medium-confidence** signals pause immediately.
- While a named voice copilot holds the microphone, that microphone session no
  longer counts as a call, so any other active signal pauses on its own. A
  copilot can never hide a call that another signal sees.
- A stale or failing **required** signal pauses safely rather than guessing.
- After all signals clear, ``clear_hold_s`` (default 15 s) must elapse before
  the controller reports clear.
- Only signal adapter names, boolean states, and timestamps are logged.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

from openadapt_flow.runtime.human_yield import Win32AudioCaptureMonitor

SignalConfidence = Literal["high", "medium", "low"]

GRAPH_PRESENCE_URL = "https://graph.microsoft.com/v1.0/me/presence"
ZOOM_PRESENCE_URL = "https://api.zoom.us/v2/users/me/presence_status"

VOICE_COPILOTS_ENV = "OPENADAPT_VOICE_COPILOTS"
#: The most voice copilots a list may name, and the longest name.
MAX_VOICE_COPILOTS = 32
MAX_VOICE_COPILOT_CHARS = 128

#: The exact signals a caller such as Desktop turned on, as a JSON object. The
#: tokens never go in it: they come from the two variables below.
CALL_SIGNALS_ENV = "OPENADAPT_CALL_SIGNALS"
GRAPH_TOKEN_ENV = "OPENADAPT_GRAPH_ACCESS_TOKEN"
ZOOM_TOKEN_ENV = "OPENADAPT_ZOOM_ACCESS_TOKEN"
_CALL_SIGNAL_FLAGS = (
    "host_audio_camera",
    "graph_presence",
    "zoom_presence",
    "pause_on_stale_required",
)

_GRAPH_CALL_ACTIVITIES = frozenset(
    {"InACall", "InAConferenceCall", "InAMeeting", "Presenting"}
)
_GRAPH_STRICT_CALL_ACTIVITIES = frozenset({"InACall", "InAConferenceCall"})
_ZOOM_CALL_STATUSES = frozenset(
    {"In_A_Meeting", "On_A_Phone_Call", "Presenting", "Sharing_Screen"}
)

_CALL_TIMER_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_CALL_ACTION_TOKENS = frozenset({"leave", "end call", "hang up", "leave meeting"})
_CALL_MEDIA_TOKENS = frozenset({"mute", "unmute", "camera", "share", "participants"})


@dataclass(frozen=True)
class CallSignal:
    """Single privacy-preserving signal snapshot (status + timestamp only)."""

    adapter: str
    active: bool
    confidence: SignalConfidence
    reason: str
    observed_at: float
    required: bool = False
    stale: bool = False
    error: str | None = None
    exempt_microphone_active: bool = False

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "active": self.active,
            "confidence": self.confidence,
            "reason": self.reason,
            "observed_at": self.observed_at,
            "required": self.required,
            "stale": self.stale,
            "error": self.error,
            "exempt_microphone_active": self.exempt_microphone_active,
        }


@dataclass(frozen=True)
class CallPausePolicy:
    """Policy governing how multiple signals combine into a pause decision."""

    require_two_medium_signals: bool = True
    pause_on_stale_required: bool = True
    stale_after_s: float = 45.0
    clear_hold_s: float = 15.0


@dataclass(frozen=True)
class CallPauseDecision:
    """Aggregated pause decision across all configured signal adapters."""

    paused: bool
    reasons: tuple[str, ...]
    signals: tuple[CallSignal, ...]
    decided_at: float
    holding_clear_until: float | None = None

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "paused": self.paused,
            "reasons": list(self.reasons),
            "decided_at": self.decided_at,
            "holding_clear_until": self.holding_clear_until,
            "signals": [s.to_audit_dict() for s in self.signals],
        }


class CallSignalAdapter(Protocol):
    """Protocol implemented by every pluggable call-detection signal."""

    name: str
    required: bool

    def poll(self, now: float) -> CallSignal: ...


HttpGetJsonFn = Callable[[str, Mapping[str, str], float], dict[str, Any]]


def _default_http_get_json(
    url: str, headers: Mapping[str, str], timeout_s: float
) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return dict(json.loads(resp.read().decode("utf-8")))


def presence_error(exc: Exception) -> str:
    """Say what failed without the exception's text, which can hold the token."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"The presence service answered with HTTP {exc.code}"
    return f"The presence check failed ({type(exc).__name__})"


#: Answers that say the service does not know whether the person is in a call.
_UNKNOWN_PRESENCE = frozenset({"", "unknown", "presenceunknown"})


class MicrosoftGraphPresenceAdapter:
    """Polls Microsoft Graph ``/v1.0/me/presence`` for Teams call/meeting state."""

    name = "microsoft_graph_presence"

    def __init__(
        self,
        *,
        token_provider: Callable[[], str | None],
        endpoint: str = GRAPH_PRESENCE_URL,
        include_meetings: bool = True,
        required: bool = False,
        timeout_s: float = 4.0,
        http_get: HttpGetJsonFn | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._endpoint = endpoint
        self._include_meetings = include_meetings
        self.required = required
        self._timeout_s = timeout_s
        self._http_get: HttpGetJsonFn = http_get or _default_http_get_json

    def poll(self, now: float) -> CallSignal:
        token = self._token_provider()
        if not token:
            return CallSignal(
                adapter=self.name,
                active=False,
                confidence="high",
                reason="no_token_configured",
                observed_at=now,
                required=self.required,
                stale=self.required,
                error="Microsoft Graph access token not configured",
            )
        try:
            data = self._http_get(
                self._endpoint,
                {"Authorization": f"Bearer {token}", "Accept": "application/json"},
                self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return CallSignal(
                adapter=self.name,
                active=False,
                confidence="high",
                reason="poll_error",
                observed_at=now,
                required=self.required,
                stale=True,
                error=presence_error(exc),
            )
        activity = str(data.get("activity") or "").strip()
        allowed = (
            _GRAPH_CALL_ACTIVITIES
            if self._include_meetings
            else _GRAPH_STRICT_CALL_ACTIVITIES
        )
        in_call = activity in allowed
        return CallSignal(
            adapter=self.name,
            active=in_call,
            confidence="high",
            reason=f"graph_activity:{activity or 'unknown'}",
            observed_at=now,
            required=self.required,
            stale=activity.lower() in _UNKNOWN_PRESENCE,
        )


class ZoomPresenceAdapter:
    """Polls Zoom ``/v2/users/me/presence_status`` for active Zoom calls/meetings."""

    name = "zoom_presence"

    def __init__(
        self,
        *,
        token_provider: Callable[[], str | None],
        endpoint: str = ZOOM_PRESENCE_URL,
        required: bool = False,
        timeout_s: float = 4.0,
        http_get: HttpGetJsonFn | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._endpoint = endpoint
        self.required = required
        self._timeout_s = timeout_s
        self._http_get: HttpGetJsonFn = http_get or _default_http_get_json

    def poll(self, now: float) -> CallSignal:
        token = self._token_provider()
        if not token:
            return CallSignal(
                adapter=self.name,
                active=False,
                confidence="high",
                reason="no_token_configured",
                observed_at=now,
                required=self.required,
                stale=self.required,
                error="Zoom access token not configured",
            )
        try:
            data = self._http_get(
                self._endpoint,
                {"Authorization": f"Bearer {token}", "Accept": "application/json"},
                self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return CallSignal(
                adapter=self.name,
                active=False,
                confidence="high",
                reason="poll_error",
                observed_at=now,
                required=self.required,
                stale=True,
                error=presence_error(exc),
            )
        status = str(data.get("status") or "").strip()
        in_call = status in _ZOOM_CALL_STATUSES
        return CallSignal(
            adapter=self.name,
            active=in_call,
            confidence="high",
            reason=f"zoom_status:{status or 'unknown'}",
            observed_at=now,
            required=self.required,
            stale=status.lower() in _UNKNOWN_PRESENCE,
        )


def _query_windows_active_camera_processes() -> list[str]:
    """Return active webcam capture process names on Windows (empty elsewhere)."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []
    base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam"
    active: list[str] = []

    def _scan(subpath: str) -> None:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, subpath)
        except OSError:
            return
        with key:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(key, idx)
                except OSError:
                    break
                idx += 1
                child_path = f"{subpath}\\{name}"
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, child_path) as child:
                        start_ts, _ = winreg.QueryValueEx(child, "LastUsedTimeStart")
                        stop_ts, _ = winreg.QueryValueEx(child, "LastUsedTimeStop")
                        if int(start_ts) > 0 and int(stop_ts) == 0:
                            active.append(name.split("#")[-1])
                except OSError:
                    continue

    _scan(base)
    _scan(f"{base}\\NonPackaged")
    return active


class HostAudioCameraAdapter:
    """Checks local host microphone and webcam capture sessions (zero cloud auth)."""

    name = "host_audio_camera"

    def __init__(
        self,
        *,
        mic_provider: Callable[[], Sequence[str]] | None = None,
        camera_provider: Callable[[], Sequence[str]] | None = None,
        exempt_processes: Sequence[str] = (),
        required: bool = False,
    ) -> None:
        # Only the microphone can be shared with an explicitly named copilot.
        # One read of the capture sessions feeds both the full and the
        # filtered list, so the two never describe different moments.
        self._all_mics = Win32AudioCaptureMonitor(
            probe_fn=(lambda: list(mic_provider())) if mic_provider else None,
        )
        self._exempt_processes = tuple(exempt_processes)
        self._camera_provider = (
            camera_provider or _query_windows_active_camera_processes
        )
        self.required = required

    def poll(self, now: float) -> CallSignal:
        all_mics = self._all_mics.active_capture_processes()
        mic_procs = Win32AudioCaptureMonitor(
            probe_fn=lambda: all_mics,
            ignored_processes=self._exempt_processes,
        ).active_capture_processes()
        cam_procs = list(self._camera_provider())
        active = bool(mic_procs or cam_procs)
        parts: list[str] = []
        if mic_procs:
            parts.append(f"mic:{','.join(mic_procs[:3])}")
        if cam_procs:
            parts.append(f"camera:{','.join(cam_procs[:3])}")
        return CallSignal(
            adapter=self.name,
            active=active,
            confidence="high",
            reason=";".join(parts) if parts else "host_audio_camera_idle",
            observed_at=now,
            required=self.required,
            stale=False,
            exempt_microphone_active=len(mic_procs) < len(all_mics),
        )


def voice_copilots_from_env() -> tuple[str, ...]:
    """Process names the operator approved as voice copilots, or none.

    ``OPENADAPT_VOICE_COPILOTS`` holds a JSON list of exact process names, held
    to the same rules as the list Desktop saves: at most 32 apps, each name at
    most 128 printable characters and never a path. Anything else exempts
    nothing, so a bad value can only add pauses.
    """
    try:
        names = json.loads(os.environ.get(VOICE_COPILOTS_ENV, "[]"))
    except ValueError:
        return ()
    if not isinstance(names, list):
        return ()
    kept: dict[str, str] = {}
    for raw in names:
        if not isinstance(raw, str):
            return ()
        name = raw.strip()
        # Two spellings of one app (case, or a trailing .exe) are one entry.
        key = name.lower().removesuffix(".exe")
        if (
            not key
            or len(name) > MAX_VOICE_COPILOT_CHARS
            or not name.isprintable()
            or "/" in name
            or "\\" in name
        ):
            return ()
        kept.setdefault(key, name)
    if len(kept) > MAX_VOICE_COPILOTS:
        return ()
    return tuple(kept.values())


def call_signals_from_env() -> dict[str, Any] | None:
    """The signals the caller turned on, or ``None`` when it didn't say.

    A value that isn't exactly this shape raises, so a run never starts with
    fewer call checks than its caller believes it has.
    """
    raw = os.environ.get(CALL_SIGNALS_ENV)
    if not raw:
        return None
    try:
        config = json.loads(raw)
    except ValueError:
        config = None
    if (
        not isinstance(config, dict)
        or set(config) != {*_CALL_SIGNAL_FLAGS, "clear_hold_s"}
        or not all(isinstance(config[name], bool) for name in _CALL_SIGNAL_FLAGS)
        or isinstance(config["clear_hold_s"], bool)
        or not isinstance(config["clear_hold_s"], (int, float))
        or not 0 <= config["clear_hold_s"] <= 300
    ):
        raise ValueError(f"{CALL_SIGNALS_ENV} is not a valid call-signal setting")
    return config


class LocalVisualCallControlAdapter:
    """Detects visible in-VDI meeting controls locally in memory (frame discarded).

    Requires at least one call-action token (e.g. ``Leave`` / ``End call``) PLUS
    either a media control token (``Mute`` / ``Unmute`` / ``Camera``) or an active
    call timer (``MM:SS``) to avoid false positives on ordinary documents.
    """

    name = "local_visual_call_controls"

    def __init__(
        self,
        frame_text_provider: Callable[[], str | None],
        *,
        required: bool = False,
    ) -> None:
        self._frame_text_provider = frame_text_provider
        self.required = required

    def poll(self, now: float) -> CallSignal:
        raw_text = self._frame_text_provider()
        if not raw_text:
            return CallSignal(
                adapter=self.name,
                active=False,
                confidence="medium",
                reason="no_frame_text",
                observed_at=now,
                required=self.required,
                stale=False,
            )
        lowered = raw_text.lower()
        has_action = any(tok in lowered for tok in _CALL_ACTION_TOKENS)
        has_media = any(tok in lowered for tok in _CALL_MEDIA_TOKENS)
        has_timer = bool(_CALL_TIMER_RE.search(lowered))
        active = has_action and (has_media or has_timer)
        return CallSignal(
            adapter=self.name,
            active=active,
            confidence="medium",
            reason="visual_call_controls_visible" if active else "no_call_controls",
            observed_at=now,
            required=self.required,
            stale=False,
        )


class CalendarBusyAdapter:
    """Optional calendar free/busy hint (medium or low confidence)."""

    name = "calendar_busy"

    def __init__(
        self,
        is_busy_fn: Callable[[], bool],
        *,
        confidence: SignalConfidence = "medium",
        required: bool = False,
    ) -> None:
        self._is_busy_fn = is_busy_fn
        self._confidence = confidence
        self.required = required

    def poll(self, now: float) -> CallSignal:
        busy = bool(self._is_busy_fn())
        return CallSignal(
            adapter=self.name,
            active=busy,
            confidence=self._confidence,
            reason="calendar_busy" if busy else "calendar_free",
            observed_at=now,
            required=self.required,
            stale=False,
        )


@dataclass
class EnterpriseCallPauseController:
    """Combines multiple call-detection adapters with clear-hold and stale safety.

    Implements ``active_capture_processes()`` so it drops straight into
    :class:`~openadapt_flow.runtime.human_yield.HumanYieldMonitor`.
    """

    adapters: list[CallSignalAdapter] = field(default_factory=list)
    policy: CallPausePolicy = field(default_factory=CallPausePolicy)
    clock: Callable[[], float] = time.time
    dictation_busy: Callable[[], bool] | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _last_active_at: float | None = field(default=None, repr=False)
    _last_decision: CallPauseDecision | None = field(default=None, repr=False)

    @classmethod
    def from_env(
        cls,
        *,
        include_host_audio_camera: bool = True,
        exempt_processes: Sequence[str] = (),
        dictation_busy: Callable[[], bool] | None = None,
        policy: CallPausePolicy | None = None,
    ) -> "EnterpriseCallPauseController":
        """Build the controller for a run.

        With ``OPENADAPT_CALL_SIGNALS`` set, exactly the signals it turns on
        are checked. A presence service that is on but has no token, or that
        fails, then pauses the run when ``pause_on_stale_required`` is true.
        Without it, each presence service with a token is checked.
        """
        signals = call_signals_from_env()
        if signals is None:
            use_graph = bool(os.environ.get(GRAPH_TOKEN_ENV))
            use_zoom = bool(os.environ.get(ZOOM_TOKEN_ENV))
            required = False
        else:
            include_host_audio_camera = signals["host_audio_camera"]
            use_graph = signals["graph_presence"]
            use_zoom = signals["zoom_presence"]
            required = True
            policy = policy or CallPausePolicy(
                pause_on_stale_required=signals["pause_on_stale_required"],
                clear_hold_s=float(signals["clear_hold_s"]),
            )
        adapters: list[CallSignalAdapter] = []
        if include_host_audio_camera:
            adapters.append(
                HostAudioCameraAdapter(
                    exempt_processes=exempt_processes or voice_copilots_from_env()
                )
            )
        if use_graph:
            adapters.append(
                MicrosoftGraphPresenceAdapter(
                    token_provider=lambda: os.environ.get(GRAPH_TOKEN_ENV),
                    required=required,
                )
            )
        if use_zoom:
            adapters.append(
                ZoomPresenceAdapter(
                    token_provider=lambda: os.environ.get(ZOOM_TOKEN_ENV),
                    required=required,
                )
            )
        return cls(
            adapters=adapters,
            policy=policy or CallPausePolicy(),
            dictation_busy=dictation_busy,
        )

    def _dictation_state(self) -> Literal["busy", "free", "unknown"]:
        if self.dictation_busy is None:
            return "free"
        try:
            busy = self.dictation_busy()
        except Exception:
            return "unknown"
        return "free" if busy is False else "busy"

    def evaluate(self) -> CallPauseDecision:
        """Poll all adapters and compute the aggregated pause decision."""
        now = self.clock()
        signals: list[CallSignal] = []
        for adapter in self.adapters:
            signals.append(adapter.poll(now))

        # An exempt microphone session would have paused the run by itself.
        # With it set aside, any other active signal is enough to pause.
        copilot_listening = any(sig.exempt_microphone_active for sig in signals)

        reasons: list[str] = []
        medium_active: list[str] = []
        for sig in signals:
            is_stale = sig.stale or (now - sig.observed_at > self.policy.stale_after_s)
            if sig.required and is_stale and self.policy.pause_on_stale_required:
                reasons.append(f"{sig.adapter}:stale_required")
                continue
            if not sig.active:
                continue
            if sig.confidence == "high" or copilot_listening:
                reasons.append(f"{sig.adapter}:{sig.reason}")
            elif sig.confidence == "medium":
                medium_active.append(f"{sig.adapter}:{sig.reason}")

        if self.policy.require_two_medium_signals:
            if len(medium_active) >= 2:
                reasons.extend(medium_active)
        elif medium_active:
            reasons.extend(medium_active)

        # Dictation owns keyboard focus only while actively entering text.
        # It must neither start nor shorten the hold after a real call.
        busy = self._dictation_state() != "free"

        with self._lock:
            holding_until: float | None = None
            if reasons:
                self._last_active_at = now
                paused = True
            elif (
                self._last_active_at is not None
                and self.policy.clear_hold_s > 0
                and (now - self._last_active_at) < self.policy.clear_hold_s
            ):
                holding_until = self._last_active_at + self.policy.clear_hold_s
                reasons.append("clear_hold_window")
                paused = True
            else:
                paused = False

            if busy:
                reasons.append("dictation_busy")
                paused = True

            decision = CallPauseDecision(
                paused=paused,
                reasons=tuple(reasons),
                signals=tuple(signals),
                decided_at=now,
                holding_clear_until=holding_until,
            )
            self._last_decision = decision
            return decision

    def active_capture_processes(self) -> list[str]:
        """HumanYieldMonitor-compatible interface returning active pause reasons."""
        decision = self.evaluate()
        return list(decision.reasons) if decision.paused else []
