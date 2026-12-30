"""Opt-in standalone background observation worker for Shadow Mode.

Observes structural user interactions (window switches, clicks, and non-text
key categories, NEVER raw typed characters or passwords) while the person works
and feeds anonymized events into ``ShadowModeService`` so repeated workflows
can be surfaced as drafts.

Privacy and safety guarantees:
- Off by default; starts only after Shadow Mode consent is acknowledged.
- Skips excluded apps (password managers and OS security prompts by default).
- Can be scoped to a single host window (for example ``WindowsApp`` or ``msrdc``)
  so only interactions with a target remote desktop are observed.
- Automatically pauses while an active microphone/call session is detected
  (Teams, Zoom, Meet) when ``pause_on_call=True``.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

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


def _default_active_window() -> tuple[str, str]:
    """Return ``(owner_app, "")`` for the current foreground window.

    Window titles are intentionally NEVER read, matching Shadow Mode's
    consent notice.
    """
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
            return owner, ""
        except (OSError, AttributeError):
            return "", ""
    if sys.platform == "darwin":
        try:
            from AppKit import NSWorkspace  # type: ignore[import-not-found]

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            if app is not None:
                return str(app.localizedName() or ""), ""
        except ImportError:
            return "", ""
    return "", ""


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
    ) -> None:
        self._on_event = on_event
        self._config = config or BackgroundObservationConfig()
        self._active_window_fn: ActiveWindowFn = active_window_fn or _default_active_window
        self._call_active_fn: CallActiveFn = call_active_fn or _default_call_active_fn(data_dir)
        self._clock = clock
        self._use_os_hooks = use_os_hooks
        self._semantic_discovery = semantic_discovery
        if self._semantic_discovery is None and data_dir is not None:
            try:
                from openadapt_desktop.semantic_discovery import SemanticDiscoveryService

                self._semantic_discovery = SemanticDiscoveryService(data_dir, clock=clock)
            except (ImportError, OSError):
                self._semantic_discovery = None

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
        """Record one structural interaction if allowed and not paused for a call.

        Returns True when the event was forwarded to ``on_event``.
        """
        with self._lock:
            if not self._running:
                return False
            if self._config.pause_on_call and self._call_active_fn():
                self._paused_for_call = True
                return False
            self._paused_for_call = False
            if owner is None and title is None:
                win_owner, win_title = self._active_window_fn()
            else:
                win_owner = owner or ""
                win_title = title or ""
            if not self._window_allowed(win_owner, win_title):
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
        if self._semantic_discovery is not None:
            try:
                policy = self._semantic_discovery.get_policy()
                if policy.get("tier") != "L0_off":
                    vdi_names = {
                        str(v).strip().lower() for v in policy.get("allowlist_vdi_windows", [])
                    }
                    is_vdi = win_owner.strip().lower() in vdi_names
                    self._semantic_discovery.observe_event(
                        app_owner=win_owner,
                        action_kind=kind,
                        window_title=win_title,
                        is_vdi_window=is_vdi,
                    )
            except (OSError, ValueError, RuntimeError):
                pass
        return True

    def _poll_loop(self) -> None:
        while not self._stop_evt.is_set():
            cfg = self.config
            if cfg.pause_on_call:
                in_call = bool(self._call_active_fn())
                with self._lock:
                    self._paused_for_call = in_call
                if in_call:
                    self._stop_evt.wait(cfg.poll_interval_s)
                    continue
            owner, title = self._active_window_fn()
            current = (owner, title)
            if current != self._last_window and (owner or title):
                self._last_window = current
                self.record_interaction("window_focus", owner=owner, title=title)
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
            else:
                category = "text_entry"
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
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
