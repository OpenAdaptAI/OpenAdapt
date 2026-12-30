"""Exact-window source for local observation, independent of recording."""

from __future__ import annotations

import math
import sys
import threading
import time
from typing import TYPE_CHECKING

from openadapt_capture.window_capture import (
    TargetWindow,
    WindowCaptureError,
    WindowTarget,
    _MacOSScreenCaptureKitStream,
    capture_window,
    prepare_macos_window_capture_runtime,
    resolve_window,
)

if TYPE_CHECKING:
    from PIL.Image import Image


def _display_seconds(ticks: int) -> float:
    # SCStreamFrameInfoDisplayTime is mach_absolute_time, the same clock
    # Python uses for monotonic() on macOS. Don't timestamp at dequeue.
    import CoreMedia

    return float(CoreMedia.CMTimeGetSeconds(CoreMedia.CMClockMakeHostTimeFromSystemUnits(ticks)))


class WindowFrames:
    """Single reader. Pin the operator-selected window, never follow a selector."""

    def __init__(self, window: TargetWindow, *, screenshot: bool = False):
        if (
            isinstance(window.window_id, bool)
            or window.window_id <= 0
            or isinstance(window.pid, bool)
            or window.pid <= 0
            or window.process_start_time is None
            or isinstance(window.process_start_time, bool)
            or not math.isfinite(window.process_start_time)
            or window.process_start_time <= 0
            or len(window.bounds) != 4
            or not all(
                not isinstance(v, bool) and math.isfinite(v) for v in window.bounds
            )
            or window.bounds[2] <= 0
            or window.bounds[3] <= 0
        ):
            raise ValueError("exact process identity required")
        if not screenshot and sys.platform != "darwin":
            raise ValueError("select exact-window screenshot fallback explicitly")
        if sys.platform == "darwin":
            prepare_macos_window_capture_runtime()
        self.window = window
        self._closed = threading.Event()
        self._sequence = 0
        self._stream = (
            None if screenshot else _MacOSScreenCaptureKitStream(frame_rate=20, complete_only=True)
        )

    @property
    def binding(self) -> tuple[int, int, float, tuple[float, float, float, float]]:
        w = self.window
        assert w.process_start_time is not None
        return (w.window_id, w.pid, w.process_start_time, w.bounds)

    def _check(self) -> None:
        if self._closed.is_set():
            raise WindowCaptureError("closed")
        current = resolve_window(WindowTarget(window_id=self.window.window_id))
        if (
            self._closed.is_set()
            or not current
            or not current.on_screen
            or current.identity != self.window.identity
            or current.bounds != self.window.bounds
        ):
            raise WindowCaptureError("lost or moved window")

    def read(self) -> tuple[int, float, Image]:
        """Block for new complete pixels. A timeout or loss ends the session."""
        if self._stream is None and self._sequence and self._closed.wait(0.1):
            raise WindowCaptureError("closed")
        self._check()
        if self._stream is not None:
            image = self._stream.capture(self.window)
            captured = _display_seconds(image.info["openadapt_pixel_display_time"])
            self._sequence = image.info["openadapt_stream_sequence"]
        else:
            captured = time.monotonic()
            image = capture_window(self.window)
            self._sequence += 1
        self._check()
        return self._sequence, captured, image

    def close(self) -> None:
        self._closed.set()
        if self._stream is not None:
            self._stream.close()
