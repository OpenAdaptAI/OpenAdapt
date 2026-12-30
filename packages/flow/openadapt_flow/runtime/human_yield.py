"""Instant physical human-yield, active-call auto-pause, and authorized resume.

Operators running desktop or remote-desktop automation on their own workstation
must retain immediate physical control at all times:

* **Physical mouse/keyboard preemption ("human-yield")**: on Windows, low-level
  hooks (``WH_MOUSE_LL`` / ``WH_KEYBOARD_LL``) observe every input event and
  ignore synthetic injected events (``LLMHF_INJECTED`` /
  ``LLMHF_LOWER_IL_INJECTED`` / ``LLKHF_INJECTED`` / ``LLKHF_LOWER_IL_INJECTED``)
  so OpenAdapt's own ``SendInput`` bursts never self-trigger. The instant the
  user physically moves the mouse (past a small micro-jitter threshold), clicks,
  scrolls, or presses a key, execution suspends immediately.
* **Emergency-stop hotkey**: a configurable chord (default ``Ctrl+Alt+Pause`` or
  ``Ctrl+Shift+F12``) immediately triggers a hard stop requiring explicit reset.
* **Active-call / mic-in-use auto-pause**: polls Windows WASAPI
  (``IMMDeviceEnumerator`` -> ``eCapture`` -> ``IAudioSessionManager2``) to
  detect any active microphone capture session (Microsoft Teams, Zoom, Meet,
  Webex, Slack, softphones) without hardcoding per-app logic, with a manual
  override toggle.
* **Authorized checkpoint resume**: resuming from a paused checkpoint requires
  explicit human authorization bound to the exact ``checkpoint_id``,
  ``session_id``, and ``bundle_version``, plus acknowledgment of any
  prompt-injection flags carried by ``ApprovalProvenance``.

All OS calls live behind narrow protocol seams (``InputPreemptionSource``,
``CallActivitySource``) and pure stdlib ``ctypes`` on Windows (no pywin32).
This module imports cleanly on macOS, Linux, and Windows.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import math
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Iterable,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

# -- Win32 low-level hook constants (safe to define on all platforms) ---------

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_QUIT = 0x0012

# MSLLHOOKSTRUCT.flags / KBDLLHOOKSTRUCT.flags injected-event bits.
LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002

# Common Windows virtual-key codes for emergency-stop hotkey chords.
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_PAUSE = 0x13
VK_F12 = 0x7B
VK_ESCAPE = 0x1B

_MODIFIER_VK_GROUPS: dict[str, frozenset[int]] = {
    "ctrl": frozenset({VK_CONTROL, VK_LCONTROL, VK_RCONTROL}),
    "alt": frozenset({VK_MENU, VK_LMENU, VK_RMENU}),
    "shift": frozenset({VK_SHIFT, VK_LSHIFT, VK_RSHIFT}),
}

_NAMED_TRIGGER_VKS: dict[str, int] = {
    "pause": VK_PAUSE,
    "break": VK_PAUSE,
    "f12": VK_F12,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
}

#: Default emergency-stop hotkey chords: Ctrl+Alt+Pause OR Ctrl+Shift+F12.
DEFAULT_EMERGENCY_HOTKEYS: tuple[tuple[str, ...], ...] = (
    ("ctrl", "alt", "pause"),
    ("ctrl", "shift", "f12"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class YieldReason(str, Enum):
    """Why an automation run yielded or paused."""

    HUMAN_YIELD = "human_yield"
    CALL_ACTIVE = "call_active"
    EMERGENCY_STOP = "emergency_stop"
    MANUAL_PAUSE = "manual_pause"


@dataclass(frozen=True)
class YieldEvent:
    """Immutable record of one preemption, call-pause, or emergency stop."""

    reason: YieldReason
    source: str
    detail: str
    hard_stop: bool = False
    timestamp_iso: str = field(default_factory=_utc_now_iso)
    timestamp_monotonic: float = field(default_factory=time.monotonic)


class HumanYieldInterrupt(RuntimeError):
    """Raised when execution is preempted by physical input, a call, or E-stop."""

    def __init__(self, event: YieldEvent) -> None:
        self.event = event
        super().__init__(f"{event.reason.value}: {event.detail}")


# -- Pure event-classification helpers (unit-testable on every OS) ------------


def is_injected_mouse_flags(flags: int) -> bool:
    """Return True when ``MSLLHOOKSTRUCT.flags`` marks synthetic injected input."""
    return bool(int(flags) & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))


def is_injected_keyboard_flags(flags: int) -> bool:
    """Return True when ``KBDLLHOOKSTRUCT.flags`` marks synthetic injected input."""
    return bool(int(flags) & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))


def mouse_displacement_px(
    prev: Optional[tuple[int, int]], curr: tuple[int, int]
) -> float:
    """Euclidean distance in pixels between consecutive physical mouse points."""
    if prev is None:
        return 0.0
    return math.hypot(curr[0] - prev[0], curr[1] - prev[1])


def matches_hotkey_chord(
    vk_code: int,
    pressed_vks: Iterable[int],
    hotkeys: Sequence[Sequence[str]] = DEFAULT_EMERGENCY_HOTKEYS,
) -> Optional[str]:
    """Return the matched hotkey label if ``(vk_code, pressed_vks)`` hits a chord."""
    pressed = set(int(v) for v in pressed_vks)
    pressed.add(int(vk_code))
    for chord in hotkeys:
        if not chord:
            continue
        tokens = [t.strip().lower() for t in chord if t.strip()]
        if not tokens:
            continue
        trigger_tok = tokens[-1]
        trigger_vk = _NAMED_TRIGGER_VKS.get(trigger_tok)
        if trigger_vk is None and len(trigger_tok) == 1:
            trigger_vk = ord(trigger_tok.upper())
        if trigger_vk is None or int(vk_code) != trigger_vk:
            continue
        modifiers_ok = True
        for mod in tokens[:-1]:
            group = _MODIFIER_VK_GROUPS.get(mod)
            if group is None or not (pressed & group):
                modifiers_ok = False
                break
        if modifiers_ok:
            return "+".join(t.capitalize() for t in tokens)
    return None


# -- Protocol seams -----------------------------------------------------------


@runtime_checkable
class InputPreemptionSource(Protocol):
    """Platform-abstracted source of physical input preemption events."""

    def start(self, on_event: Callable[[YieldEvent], None]) -> None: ...

    def stop(self) -> None: ...


@runtime_checkable
class CallActivitySource(Protocol):
    """Platform-abstracted probe for active voice/video call microphone capture."""

    def active_capture_processes(self) -> list[str]:
        """Return process basenames currently capturing audio (empty if idle)."""
        ...


# -- Windows low-level input hook implementation ------------------------------


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", _POINT),
        ("mouseData", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.c_uint32),
        ("scanCode", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class Win32LowLevelInputMonitor:
    """Windows ``WH_MOUSE_LL`` + ``WH_KEYBOARD_LL`` physical input monitor.

    Ignores synthetic events (``LLMHF_INJECTED`` / ``LLKHF_INJECTED``) so
    OpenAdapt's own ``SendInput`` calls never trigger a false preemption.
    Physical mouse moves beyond ``move_threshold_px``, physical clicks/wheels,
    or physical key presses immediately emit a :class:`YieldEvent`.
    """

    def __init__(
        self,
        *,
        move_threshold_px: float = 4.0,
        emergency_hotkeys: Sequence[Sequence[str]] = DEFAULT_EMERGENCY_HOTKEYS,
    ) -> None:
        if move_threshold_px < 0:
            raise ValueError("move_threshold_px must be non-negative")
        self._move_threshold_px = float(move_threshold_px)
        self._hotkeys = tuple(tuple(c) for c in emergency_hotkeys)
        self._last_mouse_pt: Optional[tuple[int, int]] = None
        self._pressed_vks: set[int] = set()
        self._on_event: Optional[Callable[[YieldEvent], None]] = None
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._stop_requested = threading.Event()
        self._startup_error: Optional[BaseException] = None

    def handle_mouse_event(
        self,
        *,
        msg: int,
        x: int,
        y: int,
        flags: int,
    ) -> Optional[YieldEvent]:
        """Classify one ``WH_MOUSE_LL`` event (pure logic, testable anywhere)."""
        if is_injected_mouse_flags(flags):
            return None
        pt = (int(x), int(y))
        if msg == WM_MOUSEMOVE:
            if self._last_mouse_pt is None:
                self._last_mouse_pt = pt
                return None
            dist = mouse_displacement_px(self._last_mouse_pt, pt)
            self._last_mouse_pt = pt
            if dist < self._move_threshold_px:
                return None
            return YieldEvent(
                reason=YieldReason.HUMAN_YIELD,
                source="mouse_move",
                detail=f"physical mouse moved {dist:.1f} px to {pt}",
            )
        if msg in (
            WM_LBUTTONDOWN,
            WM_RBUTTONDOWN,
            WM_MBUTTONDOWN,
            WM_MOUSEWHEEL,
            WM_MOUSEHWHEEL,
        ):
            self._last_mouse_pt = pt
            return YieldEvent(
                reason=YieldReason.HUMAN_YIELD,
                source="mouse_button",
                detail=f"physical mouse input (msg=0x{msg:04X}) at {pt}",
            )
        return None

    def handle_keyboard_event(
        self,
        *,
        msg: int,
        vk_code: int,
        flags: int,
    ) -> Optional[YieldEvent]:
        """Classify one ``WH_KEYBOARD_LL`` event (pure logic, testable anywhere)."""
        if is_injected_keyboard_flags(flags):
            return None
        vk = int(vk_code)
        if msg in (WM_KEYUP, WM_SYSKEYUP):
            self._pressed_vks.discard(vk)
            return None
        if msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
            self._pressed_vks.add(vk)
            matched = matches_hotkey_chord(vk, self._pressed_vks, self._hotkeys)
            if matched is not None:
                return YieldEvent(
                    reason=YieldReason.EMERGENCY_STOP,
                    source="emergency_hotkey",
                    detail=f"emergency-stop hotkey pressed ({matched})",
                    hard_stop=True,
                )
            return YieldEvent(
                reason=YieldReason.HUMAN_YIELD,
                source="keyboard",
                detail=f"physical keypress (vk=0x{vk:02X})",
            )
        return None

    def start(self, on_event: Callable[[YieldEvent], None]) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32LowLevelInputMonitor is only supported on Windows")
        if self._thread is not None and self._thread.is_alive():
            return
        self._on_event = on_event
        self._stop_requested.clear()
        self._ready.clear()
        self._startup_error = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name="openadapt-win32-human-yield",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._startup_error is not None:
            raise RuntimeError(
                f"failed to install Win32 human-yield hooks: {self._startup_error}"
            ) from self._startup_error

    def stop(self) -> None:
        self._stop_requested.set()
        if sys.platform == "win32" and self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(  # type: ignore[attr-defined]
                    self._thread_id, WM_QUIT, 0, 0
                )
            except (AttributeError, OSError):
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
            self._thread_id = None

    def _run_loop(self) -> None:  # pragma: no cover - Windows-only native loop
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        self._thread_id = kernel32.GetCurrentThreadId()

        hook_proc_t = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            ctypes.c_ssize_t,
            ctypes.c_int,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        )

        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            hook_proc_t,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.UnhookWindowsHookEx.restype = ctypes.c_bool

        def _mouse_cb(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                data = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                ev = self.handle_mouse_event(
                    msg=int(w_param),
                    x=int(data.pt.x),
                    y=int(data.pt.y),
                    flags=int(data.flags),
                )
                if ev is not None and self._on_event is not None:
                    self._on_event(ev)
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        def _kbd_cb(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                data = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                ev = self.handle_keyboard_event(
                    msg=int(w_param),
                    vk_code=int(data.vkCode),
                    flags=int(data.flags),
                )
                if ev is not None and self._on_event is not None:
                    self._on_event(ev)
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        mouse_cb = hook_proc_t(_mouse_cb)
        kbd_cb = hook_proc_t(_kbd_cb)
        h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_cb, None, 0)
        h_kbd = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kbd_cb, None, 0)
        if not h_mouse or not h_kbd:
            err = ctypes.get_last_error()  # type: ignore[attr-defined]
            if h_mouse:
                user32.UnhookWindowsHookEx(h_mouse)
            if h_kbd:
                user32.UnhookWindowsHookEx(h_kbd)
            self._startup_error = OSError(
                f"SetWindowsHookExW failed (last_error={err})"
            )
            self._ready.set()
            return

        self._ready.set()
        try:
            msg = ctypes.wintypes.MSG()  # type: ignore[attr-defined]
            while not self._stop_requested.is_set():
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnhookWindowsHookEx(h_mouse)
            user32.UnhookWindowsHookEx(h_kbd)


# -- Windows WASAPI active-call / mic-in-use monitor --------------------------


class Win32AudioCaptureMonitor:
    """Detect active microphone capture sessions (Teams, Zoom, Meet, etc.).

    General by default: any active Windows WASAPI communications/capture audio
    session triggers auto-pause unless its process basename is listed in
    ``ignored_processes`` (or ``monitored_processes`` restricts the set).
    Uses a lightweight probe function so tests can inject deterministic states
    on any platform.
    """

    def __init__(
        self,
        *,
        probe_fn: Optional[Callable[[], list[str]]] = None,
        ignored_processes: Iterable[str] = (),
        monitored_processes: Optional[Iterable[str]] = None,
    ) -> None:
        self._probe_fn = probe_fn
        self._ignored = frozenset(
            p.strip().lower() for p in ignored_processes if p.strip()
        )
        self._monitored = (
            frozenset(p.strip().lower() for p in monitored_processes if p.strip())
            if monitored_processes is not None
            else None
        )
        #: Why the last read couldn't see every app, or ``None``. An empty list
        #: beside a reason means "not known", not "no app is listening".
        self.probe_error: str | None = None

    def _filter(self, raw_processes: Iterable[str]) -> list[str]:
        active: list[str] = []
        for proc in raw_processes:
            norm = proc.strip().lower()
            if not norm:
                continue
            stem = norm[:-4] if norm.endswith(".exe") else norm
            if norm in self._ignored or stem in self._ignored:
                continue
            if self._monitored is not None:
                if norm not in self._monitored and stem not in self._monitored:
                    continue
            active.append(proc.strip())
        return active

    def active_capture_processes(self) -> list[str]:
        self.probe_error = None
        try:
            if self._probe_fn is not None:
                return self._filter(self._probe_fn())
            if sys.platform != "win32":
                return []
            return self._filter(_query_windows_active_mic_processes())
        except CaptureProbeError as exc:
            self.probe_error = str(exc)
            return self._filter(exc.active)
        except OSError as exc:
            self.probe_error = capture_probe_failure("microphone", exc)
            return []


class CaptureProbeError(OSError):
    """Windows refused part of a microphone or camera check.

    ``active`` holds the apps that were still seen, so a call that was visible
    keeps pausing the run.
    """

    def __init__(self, message: str, active: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.active = list(active)


def capture_probe_failure(device: str, exc: Exception) -> str:
    return f"Couldn't read which apps use the {device} ({type(exc).__name__})."


def _query_windows_active_mic_processes() -> list[str]:
    """Query Windows registry CapabilityAccessManager for active mic use.

    Windows 10/11 maintains live per-process microphone usage timestamps under
    ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\CapabilityAccessManager\\ConsentStore\\microphone``
    where an active capture session has ``LastUsedTimeStop == 0`` (and
    ``LastUsedTimeStart > 0``). This requires zero elevated privileges and
    captures both packaged (Microsoft Teams, Store apps) and Win32 desktop apps
    (Zoom, Chrome/Edge Meet, Webex, Slack, softphones) reliably without COM
    apartment conflicts on worker threads.
    """
    return query_windows_capture_apps("microphone", "microphone")


def query_windows_capture_apps(capability: str, device: str) -> list[str]:
    """Apps using one ``ConsentStore`` capability now (empty off Windows).

    A key that isn't there means no app used the device. A key Windows won't
    open means nobody knows, so that raises :class:`CaptureProbeError` with
    the apps that could still be read.
    """
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError as exc:
        raise CaptureProbeError(capture_probe_failure(device, exc)) from exc

    base = (
        r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager"
        rf"\ConsentStore\{capability}"
    )
    active: list[str] = []
    refused: list[OSError] = []

    def _scan_key(subpath: str) -> None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subpath) as key:
                idx = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, idx)
                    except PermissionError:
                        raise
                    except OSError:
                        break  # no more keys
                    idx += 1
                    child_path = f"{subpath}\\{name}"
                    if name == "NonPackaged":
                        _scan_key(child_path)
                        continue
                    try:
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, child_path) as ck:
                            start_val, _ = winreg.QueryValueEx(ck, "LastUsedTimeStart")
                            stop_val, _ = winreg.QueryValueEx(ck, "LastUsedTimeStop")
                            if int(start_val) > 0 and int(stop_val) == 0:
                                # NonPackaged keys use '#' in place of '\'
                                clean = name.replace("#", "\\").rsplit("\\", 1)[-1]
                                active.append(clean)
                    except FileNotFoundError:
                        continue  # the app never used it, or was just removed
                    except OSError as exc:
                        refused.append(exc)
        except FileNotFoundError:
            return
        except OSError as exc:
            refused.append(exc)

    _scan_key(base)
    if refused:
        raise CaptureProbeError(capture_probe_failure(device, refused[0]), active)
    return active


# -- Unified HumanYieldMonitor ------------------------------------------------


class HumanYieldMonitor:
    """Thread-safe preemption & call-pause coordinator for Replayer / Backends."""

    def __init__(
        self,
        *,
        input_source: Optional[InputPreemptionSource] = None,
        call_source: Optional[CallActivitySource] = None,
        call_pause_enabled: bool = True,
        on_yield: Optional[Callable[[YieldEvent], None]] = None,
        delivery_guard: Optional[Any] = None,
    ) -> None:
        self._input_source = input_source
        self._call_source = call_source
        self._call_pause_enabled = bool(call_pause_enabled)
        self._call_pause_override = False
        self._on_yield = on_yield
        self.delivery_guard = delivery_guard
        self._lock = threading.Lock()
        self._active_event: Optional[YieldEvent] = None
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        if self._input_source is not None:
            self._input_source.start(self.record_event)

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
        if self._input_source is not None:
            self._input_source.stop()

    def __enter__(self) -> "HumanYieldMonitor":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    def record_event(self, event: YieldEvent) -> None:
        """Record a preemption or stop event (emergency stop always wins)."""
        callback: Optional[Callable[[YieldEvent], None]] = None
        with self._lock:
            if self._active_event is None or (
                event.hard_stop and not self._active_event.hard_stop
            ):
                self._active_event = event
                callback = self._on_yield
        if callback is not None:
            callback(event)

    def request_manual_pause(
        self, detail: str = "operator requested pause"
    ) -> YieldEvent:
        ev = YieldEvent(
            reason=YieldReason.MANUAL_PAUSE,
            source="operator",
            detail=detail,
            hard_stop=False,
        )
        self.record_event(ev)
        return ev

    def trigger_emergency_stop(
        self, detail: str = "operator emergency stop"
    ) -> YieldEvent:
        ev = YieldEvent(
            reason=YieldReason.EMERGENCY_STOP,
            source="operator",
            detail=detail,
            hard_stop=True,
        )
        self.record_event(ev)
        return ev

    def set_call_pause_override(self, override: bool) -> None:
        """Allow operator to manually override active-call auto-pause."""
        with self._lock:
            self._call_pause_override = bool(override)
            if (
                self._call_pause_override
                and self._active_event is not None
                and self._active_event.reason == YieldReason.CALL_ACTIVE
            ):
                self._active_event = None

    @property
    def call_pause_override(self) -> bool:
        with self._lock:
            return self._call_pause_override

    def clear_soft_pause(self) -> bool:
        """Clear a soft pause (human yield / manual / call); never clears E-stop."""
        with self._lock:
            if self._active_event is None:
                return True
            if self._active_event.hard_stop:
                return False
            self._active_event = None
            return True

    def reset_emergency_stop(self) -> None:
        """Explicitly clear an emergency stop after operator verification."""
        with self._lock:
            self._active_event = None

    def current_event(self) -> Optional[YieldEvent]:
        """Return the active yield/stop event, polling call activity if needed."""
        with self._lock:
            if self._active_event is not None:
                return self._active_event
            check_call = (
                self._call_source is not None
                and self._call_pause_enabled
                and not self._call_pause_override
            )
        if check_call and self._call_source is not None:
            procs = self._call_source.active_capture_processes()
            if procs:
                ev = YieldEvent(
                    reason=YieldReason.CALL_ACTIVE,
                    source="audio_capture",
                    detail=f"active microphone/call session detected: {', '.join(procs)}",
                    hard_stop=False,
                )
                self.record_event(ev)
                return ev
        return None

    def is_yielded(self) -> bool:
        return self.current_event() is not None

    def check_or_raise(self) -> None:
        """Raise :class:`HumanYieldInterrupt` immediately if yielded or stopped."""
        ev = self.current_event()
        if ev is not None:
            raise HumanYieldInterrupt(ev)


# -- Authorized checkpoint resume contract ------------------------------------


@dataclass(frozen=True)
class ResumeAuthorization:
    """Explicit human authorization to resume from a validated checkpoint."""

    checkpoint_id: str
    session_id: str
    bundle_version: str
    authorized_by: str
    authorized_at: str
    signature_sha256: str
    acknowledged_injection_flags: bool = False

    @classmethod
    def issue(
        cls,
        *,
        checkpoint_id: str,
        session_id: str,
        bundle_version: str,
        authorized_by: str,
        signing_secret: bytes,
        acknowledged_injection_flags: bool = False,
        authorized_at: Optional[str] = None,
    ) -> "ResumeAuthorization":
        ts = authorized_at or _utc_now_iso()
        sig = _resume_mac(
            signing_secret,
            checkpoint_id=checkpoint_id,
            session_id=session_id,
            bundle_version=bundle_version,
            authorized_by=authorized_by,
            authorized_at=ts,
            acknowledged_injection_flags=acknowledged_injection_flags,
        )
        return cls(
            checkpoint_id=checkpoint_id,
            session_id=session_id,
            bundle_version=bundle_version,
            authorized_by=authorized_by,
            authorized_at=ts,
            signature_sha256=sig,
            acknowledged_injection_flags=acknowledged_injection_flags,
        )


def _resume_mac(
    secret: bytes,
    *,
    checkpoint_id: str,
    session_id: str,
    bundle_version: str,
    authorized_by: str,
    authorized_at: str,
    acknowledged_injection_flags: bool,
) -> str:
    msg = "|".join(
        [
            "openadapt-resume-v1",
            checkpoint_id,
            session_id,
            bundle_version,
            authorized_by,
            authorized_at,
            "1" if acknowledged_injection_flags else "0",
        ]
    ).encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


class ResumeAuthorizationError(RuntimeError):
    """Raised when a checkpoint resume lacks valid human authorization."""


def validate_resume_authorization(
    auth: Optional[ResumeAuthorization],
    *,
    expected_checkpoint_id: str,
    expected_session_id: str,
    expected_bundle_version: str,
    signing_secret: bytes,
    has_prompt_injection_flags: bool = False,
    postconditions_still_hold: bool = True,
) -> None:
    """Verify explicit human authorization before resuming a paused run.

    Refuses if:
    * authorization is missing or HMAC signature is invalid;
    * ``checkpoint_id``, ``session_id``, or ``bundle_version`` do not match;
    * ``ApprovalProvenance`` flagged prompt-injection text and the operator
      did not explicitly acknowledge it;
    * retained postconditions for the last completed step no longer hold on the
      live screen.
    """
    if auth is None:
        raise ResumeAuthorizationError(
            "checkpoint resume requires explicit human authorization"
        )
    if auth.checkpoint_id != expected_checkpoint_id:
        raise ResumeAuthorizationError(
            f"authorization checkpoint_id {auth.checkpoint_id!r} does not match "
            f"{expected_checkpoint_id!r}"
        )
    if auth.session_id != expected_session_id:
        raise ResumeAuthorizationError(
            f"authorization session_id {auth.session_id!r} does not match "
            f"active session {expected_session_id!r}"
        )
    if auth.bundle_version != expected_bundle_version:
        raise ResumeAuthorizationError(
            f"bundle changed since pause ({auth.bundle_version!r} != "
            f"{expected_bundle_version!r}); refusing resume"
        )
    expected_sig = _resume_mac(
        signing_secret,
        checkpoint_id=auth.checkpoint_id,
        session_id=auth.session_id,
        bundle_version=auth.bundle_version,
        authorized_by=auth.authorized_by,
        authorized_at=auth.authorized_at,
        acknowledged_injection_flags=auth.acknowledged_injection_flags,
    )
    if not hmac.compare_digest(auth.signature_sha256, expected_sig):
        raise ResumeAuthorizationError("invalid resume authorization signature")
    if has_prompt_injection_flags and not auth.acknowledged_injection_flags:
        raise ResumeAuthorizationError(
            "screen/ticket text triggered prompt-injection flags; operator must "
            "explicitly acknowledge before resuming"
        )
    if not postconditions_still_hold:
        raise ResumeAuthorizationError(
            "live screen no longer satisfies the last checkpoint's retained "
            "postconditions; refusing unsafe resume"
        )


def check_step_yield(monitor: Any, step: Any) -> Any:
    """Return a halted StepResult if ``monitor`` has yielded, else None."""
    if monitor is None:
        return None
    try:
        monitor.check_or_raise()
    except HumanYieldInterrupt as exc:
        from openadapt_flow.ir import StepResult

        return StepResult(
            step_id=step.id,
            intent=step.intent,
            ok=False,
            error=str(exc),
            safety_halt=True,
            failure_category="continuation_preempted",
        )
    return None
