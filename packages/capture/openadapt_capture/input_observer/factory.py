"""Factory for the supported native input observers."""

from __future__ import annotations

import sys
from typing import Callable

from .base import (
    InputCallback,
    InputObserver,
    InputObserverUnavailableError,
    wall_clock,
)


def create_input_observer(
    callback: InputCallback,
    *,
    observe_keyboard: bool = True,
    observe_mouse: bool = True,
    capture_mouse_moves: bool = True,
    platform_name: str | None = None,
    clock: Callable[[], float] = wall_clock,
) -> InputObserver:
    """Create the complete native observer for the current desktop platform.

    ``clock`` stamps native receipt. A recording passes the clock its frames
    use; without one, input is stamped with wall-clock time.
    """
    selected = platform_name or sys.platform
    kwargs = {
        "callback": callback,
        "observe_keyboard": observe_keyboard,
        "observe_mouse": observe_mouse,
        "capture_mouse_moves": capture_mouse_moves,
    }
    if selected == "darwin":
        from .darwin import DarwinInputObserver

        return DarwinInputObserver(**kwargs, clock=clock)
    if selected == "win32":
        from .windows import WindowsInputObserver

        return WindowsInputObserver(**kwargs, clock=clock)
    if selected.startswith("linux"):
        if sys.platform.startswith("linux"):
            from openadapt_capture.x11_threads import ensure_xlib_thread_support

            ensure_xlib_thread_support()
        from .linux import LinuxXInputObserver

        return LinuxXInputObserver(**kwargs, clock=clock)
    raise InputObserverUnavailableError(
        f"native input observation is not implemented for platform {selected!r}"
    )
