"""Opt-in background observation for Shadow mode and Discovery.

One worker watches window switches, clicks and kinds of keys (never the
characters) and hands them to Shadow mode's miner and to Discovery.

Every event goes through one check first
(:meth:`~openadapt_desktop.semantic_discovery.SemanticDiscoveryService.screen`).
A sensitive screen, or an app or site that isn't approved, reaches neither of
them. When the check itself fails, the event is dropped.

- Runs only while Shadow mode is on, after its notice was acknowledged.
- Skips the excluded apps, and can be limited to one window.
- Pauses during a call or meeting when ``pause_on_call`` is set.
- Reads window titles only while Discovery is on, because Shadow mode's notice
  says it never reads them. A title is used in memory for the check and for a
  keyed id. Shadow mode never receives it.
- Can't read a browser's address, so browser events have no site and stay out
  of scope. A title is written by the page, so it is never taken as proof of
  the site.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from openadapt_desktop.context_scope import (
    PERSONAL_PROFILE_TOKENS,
    is_browser_app,
    is_remote_desktop_app,
)
from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature

DEFAULT_EXCLUDED_APPS: tuple[str, ...] = (
    "1Password",
    "Bitwarden",
    "KeePass",
    "KeePassXC",
    "Keychain Access",
    "Windows Security",
)

ActiveWindowFn = Callable[[], tuple[str, str]]
CallActiveFn = Callable[[], bool]
EventSinkFn = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class BackgroundObservationConfig:
    """Configuration for opt-in background observation."""

    enabled: bool = False
    target_window_owner: str | None = None
    excluded_apps: tuple[str, ...] = DEFAULT_EXCLUDED_APPS
    pause_on_call: bool = True
    poll_interval_s: float = 0.5


#: What each kind of key press is called in Discovery. Never the key itself.
_KEY_ACTIONS = {
    "text_entry": "type_field",
    "enter": "submit",
    "return": "submit",
}


def action_for(kind: str, key_category: str | None) -> str:
    """The Discovery action for one observed event. A key is never a click."""
    if kind == "key_category":
        return _KEY_ACTIONS.get(str(key_category or ""), "key_press")
    return kind


def _personal_profile_in(title: str) -> str:
    """The personal profile name a browser shows in its title, or ``""``.

    It can only rule an event out. A missing name doesn't rule anything in.
    """
    for part in reversed(title.replace("\u2014", "-").split(" - ")):
        if part.strip().lower() in PERSONAL_PROFILE_TOKENS:
            return part.strip()
    return ""


def _default_active_window(read_title: bool = False) -> tuple[str, str]:
    """``(app, title)`` for the window in front. The title only when asked."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return "", ""

            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            owner = ""
            if pid.value:
                handle = kernel32.OpenProcess(0x1000, False, pid.value)
                if handle:
                    try:
                        pbuf = ctypes.create_unicode_buffer(512)
                        size = wintypes.DWORD(len(pbuf))
                        if kernel32.QueryFullProcessImageNameW(handle, 0, pbuf, ctypes.byref(size)):
                            raw_path = pbuf.value
                            owner = raw_path.rsplit("\\", 1)[-1].rsplit(".", 1)[0]
                    finally:
                        kernel32.CloseHandle(handle)
            title = ""
            if read_title:
                tbuf = ctypes.create_unicode_buffer(512)
                if user32.GetWindowTextW(hwnd, tbuf, len(tbuf)):
                    title = tbuf.value
            return owner, title
        except (OSError, AttributeError):
            return "", ""
    if sys.platform == "darwin":
        try:
            from AppKit import NSWorkspace  # type: ignore[import-not-found]

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            if app is not None:
                title = _mac_title(int(app.processIdentifier())) if read_title else ""
                return str(app.localizedName() or ""), title
        except ImportError:
            return "", ""
    return "", ""


def _mac_title(pid: int) -> str:
    """The title of the app's front window. Empty without Screen Recording."""
    try:
        import Quartz  # type: ignore[import-not-found]

        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        )
    except (ImportError, AttributeError):
        return ""
    for window in windows or []:
        if window.get("kCGWindowOwnerPID") == pid and window.get("kCGWindowLayer") == 0:
            return str(window.get("kCGWindowName") or "")
    return ""


def _secure_input_active() -> bool:
    """macOS turns this on while a password field has the keyboard."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes

        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        carbon.IsSecureEventInputEnabled.restype = ctypes.c_bool
        return bool(carbon.IsSecureEventInputEnabled())
    except (OSError, AttributeError):
        return False


def _default_call_active_fn(data_dir: Path | None = None) -> CallActiveFn:
    """Return a callable that reports whether a call or meeting is active.

    This computer's microphone and camera are read every time, so a call that
    just started is never missed. Only the presence services (Microsoft Graph,
    Zoom) are cached, for 5 seconds, because each check is a web request.
    """
    presence: Any = None
    monitor_class: Any = None
    if sys.platform == "win32":
        try:
            presence = flow_feature("runtime.call_presence")
        except FlowFeatureUnavailable:
            # An older Flow can still watch the microphone.
            try:
                mod = importlib.import_module(
                    ".".join(("openadapt_flow", "runtime", "human_yield"))
                )
                monitor_class = mod.Win32AudioCaptureMonitor
            except (ImportError, AttributeError):
                monitor_class = None

    call_svc: Any = None
    if data_dir is not None:
        try:
            from openadapt_desktop.call_detection_service import CallDetectionService

            call_svc = CallDetectionService(data_dir)
        except (ImportError, OSError):
            call_svc = None

    cache: dict[str, Any] = {"ts": None, "paused": False}

    def _local_call() -> bool:
        # Read the list each time, so a change in Settings applies at once.
        allowed = call_svc.voice_copilots() if call_svc is not None else []
        if presence is not None:
            adapter = presence.HostAudioCameraAdapter(exempt_processes=allowed)
            return bool(adapter.poll(time.time()).active)
        if monitor_class is not None:
            return bool(monitor_class(ignored_processes=allowed).active_capture_processes())
        return False

    def _check() -> bool:
        if _local_call():
            return True
        if call_svc is None:
            return False
        now = time.monotonic()
        if cache["ts"] is None or now - float(cache["ts"]) >= 5.0:
            try:
                cache["paused"] = bool(call_svc.pause_reasons(call_svc.remote_signals()))
            except (OSError, ValueError, RuntimeError):
                # Not knowing is not an all-clear.
                cache["paused"] = True
            cache["ts"] = now
        return bool(cache["paused"])

    return _check


class BackgroundObservationWorker:
    """Runs opt-in background observation with call-pause and app filtering."""

    def __init__(
        self,
        on_event: EventSinkFn,
        *,
        config: BackgroundObservationConfig | None = None,
        data_dir: Path | None = None,
        active_window_fn: ActiveWindowFn | None = None,
        call_active_fn: CallActiveFn | None = None,
        clock: Callable[[], float] = time.time,
        use_os_hooks: bool = True,
        semantic_discovery: Any | None = None,
        secure_input_fn: Callable[[], bool] | None = None,
    ) -> None:
        """``semantic_discovery`` is the shared service. With only a
        ``data_dir``, the worker looks the shared one up. With neither, nothing
        is stored by Discovery and the default scope applies."""
        self._on_event = on_event
        self._config = config or BackgroundObservationConfig()
        self._active_window_fn: ActiveWindowFn = active_window_fn or self._front_window
        if secure_input_fn is None:
            # An injected window comes from a test or another computer, where
            # this computer's keyboard state means nothing.
            secure_input_fn = _secure_input_active if active_window_fn is None else lambda: False
        self._secure_input_fn = secure_input_fn
        self._call_active_fn: CallActiveFn = call_active_fn or _default_call_active_fn(data_dir)
        self._clock = clock
        self._use_os_hooks = use_os_hooks
        if semantic_discovery is None and data_dir is not None:
            from openadapt_desktop.semantic_discovery import shared_discovery_service

            semantic_discovery = shared_discovery_service(data_dir)
        self._semantic_discovery = semantic_discovery

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._mouse_listener: Any = None
        self._key_listener: Any = None
        self._running = False
        self._paused_for_call = False
        self._events_observed = 0
        self._last_window: tuple[str, str] = ("", "")

    @property
    def config(self) -> BackgroundObservationConfig:
        with self._lock:
            return self._config

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def paused_for_call(self) -> bool:
        with self._lock:
            return self._paused_for_call

    @property
    def events_observed(self) -> int:
        with self._lock:
            return self._events_observed

    def update_config(self, config: BackgroundObservationConfig) -> None:
        with self._lock:
            self._config = config

    def _front_window(self) -> tuple[str, str]:
        service = self._semantic_discovery
        return _default_active_window(service is not None and service.titles_allowed())

    def _checked(self, owner: str, title: str, action: str) -> tuple[bool, Any]:
        """``(allowed, screened event)``. The one check before both listeners."""
        context: dict[str, Any] = {
            "app_owner": owner,
            "window_title": title,
            "is_secure_desktop": self._secure_input_fn(),
        }
        if is_browser_app(owner):
            context["browser_profile"] = _personal_profile_in(title)
        if self._semantic_discovery is not None:
            seen = self._semantic_discovery.screen(
                action_kind=action, is_vdi_window=is_remote_desktop_app(owner), **context
            )
            return seen.allowed, seen
        from openadapt_desktop.context_scope import DEFAULT_VDI_WINDOWS, evaluate_context_scope
        from openadapt_desktop.sensitivity_gate import evaluate_sensitivity

        profile = context.pop("browser_profile", "")
        scope = evaluate_context_scope(
            app_owner=owner,
            policy={"allowlist_vdi_windows": DEFAULT_VDI_WINDOWS},
            browser_profile=profile,
        )
        return scope.allowed and not evaluate_sensitivity(**context).blocked, None

    def _window_allowed(self, owner: str, title: str) -> bool:
        cfg = self._config
        owner_l = owner.strip().lower()
        title_l = title.strip().lower()
        if not owner_l and not title_l:
            return False
        for excluded in cfg.excluded_apps:
            ex = excluded.strip().lower()
            if ex and (ex in owner_l or ex in title_l):
                return False
        if cfg.target_window_owner:
            target = cfg.target_window_owner.strip().lower()
            if target and target not in owner_l and target not in title_l:
                return False
        return True

    def record_interaction(
        self,
        kind: str,
        *,
        owner: str | None = None,
        title: str | None = None,
        button: str | None = None,
        key_category: str | None = None,
        x: int | None = None,
        y: int | None = None,
    ) -> bool:
        """Check one event, then pass it on.

        Returns True when the event was allowed and ``on_event`` received it.
        """
        with self._lock:
            if not self._running:
                return False
            in_call = bool(self._config.pause_on_call and self._call_active_fn())
            started = in_call and not self._paused_for_call
            self._paused_for_call = in_call
        if in_call:
            if started:
                self._note_gap("paused_for_call")
            return False
        with self._lock:
            if owner is None and title is None:
                win_owner, win_title = self._active_window_fn()
            else:
                win_owner = owner or ""
                win_title = title or ""
            in_window = self._window_allowed(win_owner, win_title)
        service = self._semantic_discovery
        if not in_window:
            # An excluded app or another window: a gap, with nothing about it.
            self._note_gap("app_excluded")
            return False
        try:
            allowed, seen = self._checked(win_owner, win_title, action_for(kind, key_category))
            if service is not None and seen.tier != "L0_off":
                # stop() takes this lock, so nothing is stored after a pause.
                with self._lock:
                    if not self._running:
                        return False
                    service.record(seen)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("Background event dropped: {}", type(exc).__name__)
            return False
        if not allowed:
            return False
        with self._lock:
            if not self._running:
                return False
            payload: dict[str, Any] = {
                "timestamp": self._clock(),
                "type": kind,
                "app": win_owner,
                "source": "background",
            }
            if button:
                payload["button"] = button
            if key_category:
                payload["key_category"] = key_category
            if x is not None and y is not None:
                payload["x"] = int(x)
                payload["y"] = int(y)
            self._events_observed += 1
        self._on_event(payload)
        return True

    def _note_gap(self, reason: str) -> None:
        if self._semantic_discovery is None:
            return
        try:
            self._semantic_discovery.mark_gap(reason)
        except (OSError, ValueError) as exc:
            logger.warning("Discovery gap not noted: {}", type(exc).__name__)

    def _poll_loop(self) -> None:
        while not self._stop_evt.is_set():
            cfg = self.config
            if cfg.pause_on_call:
                in_call = bool(self._call_active_fn())
                with self._lock:
                    started = in_call and not self._paused_for_call
                    self._paused_for_call = in_call
                if in_call:
                    if started:
                        self._note_gap("paused_for_call")
                    self._stop_evt.wait(cfg.poll_interval_s)
                    continue
            owner, title = self._active_window_fn()
            current = (owner, title)
            if current != self._last_window:
                previous, self._last_window = self._last_window, current
                if owner or title:
                    # Only Discovery uses "navigate": a new title in the same
                    # app. Shadow mode hears about app switches alone.
                    kind = "navigate" if owner == previous[0] else "window_focus"
                    self.record_interaction(kind, owner=owner, title=title)
                else:
                    # Nothing readable in front, such as the secure desktop.
                    self._note_gap("window_not_readable")
            self._stop_evt.wait(cfg.poll_interval_s)

    def _start_os_hooks(self) -> None:
        if not self._use_os_hooks:
            return
        try:
            from pynput import keyboard, mouse  # type: ignore[import-not-found]
        except ImportError:
            return

        def _on_click(x: float, y: float, button: Any, pressed: bool) -> None:
            if pressed:
                self.record_interaction(
                    "click", button=str(getattr(button, "name", button)), x=int(x), y=int(y)
                )

        def _on_press(key: Any) -> None:
            # Never record raw typed characters; record structural key categories only.
            name = getattr(key, "name", None)
            if name in ("enter", "return", "tab", "esc", "escape", "backspace", "delete"):
                category = str(name)
            elif name is None or name == "space":
                category = "text_entry"
            else:
                category = "other"  # shift, arrows, function keys
            self.record_interaction("key_category", key_category=category)

        try:
            self._mouse_listener = mouse.Listener(on_click=_on_click)
            self._mouse_listener.daemon = True
            self._mouse_listener.start()
            self._key_listener = keyboard.Listener(on_press=_on_press)
            self._key_listener.daemon = True
            self._key_listener.start()
        except (OSError, RuntimeError):
            self._stop_os_hooks()

    def _stop_os_hooks(self) -> None:
        for listener_attr in ("_mouse_listener", "_key_listener"):
            listener = getattr(self, listener_attr, None)
            setattr(self, listener_attr, None)
            if listener is not None:
                try:
                    listener.stop()
                except (OSError, RuntimeError):
                    pass

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._note_gap("observation_started")
            self._stop_evt.clear()
            self._running = True
            self._paused_for_call = False
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="openadapt-shadow-background",
                daemon=True,
            )
            self._thread.start()
            self._start_os_hooks()

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._paused_for_call = False
            self._stop_evt.set()
            thread = self._thread
            self._thread = None
        self._stop_os_hooks()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
