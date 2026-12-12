"""A Windows frame is refused when another window covers part of the target (#2812).

Runs on every platform: ``ctypes.windll`` is replaced with a fake z-order.
"""

from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

import openadapt_capture.utils as capture_utils
import openadapt_capture.window_capture as window_capture_module
from openadapt_capture.window_capture import (
    TargetWindow,
    WindowCaptureError,
    WindowCaptureOccludedError,
)
from openadapt_capture.window_occlusion_windows import (
    WS_EX_TOOLWINDOW,
    find_window_occlusion,
)

try:
    import ctypes.wintypes  # noqa: F401
except (ImportError, ValueError):  # pragma: no cover - very old interpreters
    pytest.skip("ctypes.wintypes is unavailable on this interpreter", allow_module_level=True)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
TARGET = 100
TARGET_RECT = (100, 100, 500, 400)


def _window(**overrides):
    window = {
        "visible": True,
        "iconic": False,
        "cloaked": 0,
        "rect": (0, 0, 0, 0),
        "owner": None,
        "exstyle": 0,
        "thread": 9000,
        "dwm_rect": True,
        "window_rect": True,
        "cloak_error": None,
    }
    window.update(overrides)
    return window


class FakeDesktop:
    """Top-level windows in z-order, topmost first."""

    def __init__(self, monkeypatch):
        self.windows = {TARGET: _window(rect=TARGET_RECT, thread=1)}
        self.z_order = [TARGET]
        user32 = SimpleNamespace(
            GetWindow=lambda hwnd, command: self._get_window(hwnd, command),
            GetAncestor=lambda hwnd, flag: self._root_owner(hwnd, flag),
            GetWindowThreadProcessId=lambda hwnd, _pid: self.windows[int(hwnd)]["thread"],
            GetWindowLongW=lambda hwnd, _index: self.windows[int(hwnd)]["exstyle"],
            IsWindowVisible=lambda hwnd: self.windows[int(hwnd)]["visible"],
            IsIconic=lambda hwnd: self.windows[int(hwnd)]["iconic"],
            GetWindowRect=self._get_window_rect,
        )
        dwmapi = SimpleNamespace(DwmGetWindowAttribute=self._dwm_attribute)
        monkeypatch.setattr(
            ctypes, "windll", SimpleNamespace(user32=user32, dwmapi=dwmapi), raising=False
        )

    def above(self, hwnd, **attributes):
        """Put a new window directly above the target."""
        self.windows[hwnd] = _window(**attributes)
        self.z_order.insert(self.z_order.index(TARGET), hwnd)

    def below(self, hwnd, **attributes):
        self.windows[hwnd] = _window(**attributes)
        self.z_order.append(hwnd)

    def _get_window(self, hwnd, command):
        assert command == 3  # GW_HWNDPREV
        index = self.z_order.index(int(hwnd))
        return self.z_order[index - 1] if index > 0 else None

    def _root_owner(self, hwnd, flag):
        assert flag == 3  # GA_ROOTOWNER
        hwnd = int(hwnd)
        while self.windows[hwnd]["owner"] is not None:
            hwnd = self.windows[hwnd]["owner"]
        return hwnd

    def _get_window_rect(self, hwnd, rect_ref):
        if not self.windows[hwnd.value]["window_rect"]:
            return 0
        rect = rect_ref._obj
        rect.left, rect.top, rect.right, rect.bottom = self.windows[hwnd.value]["rect"]
        return 1

    def _dwm_attribute(self, hwnd, attribute, value_ref, _size):
        window = self.windows[int(hwnd.value)]
        if attribute.value == DWMWA_CLOAKED:
            if window["cloak_error"] == "raise":
                raise OSError("DwmGetWindowAttribute failed")
            if window["cloak_error"] == "fail":
                value_ref._obj.value = 2  # garbage left behind by the failed call
                return 0x80070057  # E_INVALIDARG
            value_ref._obj.value = window["cloaked"]
        elif attribute.value == DWMWA_EXTENDED_FRAME_BOUNDS and window["dwm_rect"]:
            rect = value_ref._obj
            rect.left, rect.top, rect.right, rect.bottom = window["rect"]
        else:
            return 1
        return 0


@pytest.fixture
def desktop(monkeypatch):
    return FakeDesktop(monkeypatch)


def test_unoccluded_target_is_not_flagged(desktop):
    assert find_window_occlusion(TARGET, TARGET_RECT) is None


def test_overlapping_window_above_target_is_reported(desktop):
    desktop.above(200, rect=(400, 300, 700, 600))  # a toast over the corner

    assert find_window_occlusion(TARGET, TARGET_RECT) == (400, 300, 500, 400)


def test_occluder_is_found_through_ignored_windows(desktop):
    desktop.above(300, rect=(0, 0, 50, 50))  # elsewhere on screen
    desktop.above(301, rect=TARGET_RECT, visible=False)
    desktop.z_order.insert(0, 302)  # topmost, covering the whole target
    desktop.windows[302] = _window(rect=(0, 0, 1000, 1000))

    assert find_window_occlusion(TARGET, TARGET_RECT) == TARGET_RECT


@pytest.mark.parametrize(
    "rect",
    [
        (600, 100, 900, 400),  # beside the target
        (500, 100, 800, 400),  # shares the target's right edge only
        (100, 400, 500, 700),  # shares the target's bottom edge only
    ],
)
def test_non_overlapping_window_above_is_not_flagged(desktop, rect):
    desktop.above(200, rect=rect)

    assert find_window_occlusion(TARGET, TARGET_RECT) is None


def test_overlapping_window_behind_target_is_not_flagged(desktop):
    desktop.below(200, rect=(0, 0, 1000, 1000))

    assert find_window_occlusion(TARGET, TARGET_RECT) is None


@pytest.mark.parametrize(
    "attributes",
    [
        {"visible": False},
        {"iconic": True},
        {"cloaked": 2},  # on another virtual desktop
        {"rect": (200, 200, 200, 300)},  # zero width
        {"rect": (200, 200, 300, 200)},  # zero height
    ],
)
def test_window_above_that_shows_no_pixels_is_ignored(desktop, attributes):
    desktop.above(200, **{"rect": (150, 150, 450, 350), **attributes})

    assert find_window_occlusion(TARGET, TARGET_RECT) is None


def test_targets_own_popups_are_not_occlusion(desktop):
    desktop.above(200, rect=(150, 150, 300, 300), owner=TARGET)  # dialog or tooltip
    desktop.above(201, rect=(160, 160, 250, 250), owner=200)  # owned by that dialog
    # A menu or dropdown list: an unowned tool window on the target's UI thread.
    desktop.above(202, rect=(120, 120, 220, 380), exstyle=WS_EX_TOOLWINDOW, thread=1)

    assert find_window_occlusion(TARGET, TARGET_RECT) is None


@pytest.mark.parametrize(
    "attributes",
    [
        {"exstyle": WS_EX_TOOLWINDOW},  # another app's tool window
        {"thread": 1},  # a second, ordinary window on the target's thread
        {"owner": 999},  # owned by some other window
    ],
)
def test_other_windows_are_occlusion(desktop, attributes):
    desktop.windows[999] = _window()
    desktop.above(200, **{"rect": (150, 150, 300, 300), **attributes})

    assert find_window_occlusion(TARGET, TARGET_RECT) == (150, 150, 300, 300)


def test_rect_without_dwm_bounds_falls_back_to_window_rect(desktop):
    desktop.above(200, rect=(450, 350, 800, 800), dwm_rect=False)

    assert find_window_occlusion(TARGET, TARGET_RECT) == (450, 350, 500, 400)


@pytest.mark.parametrize("cloak_error", ["fail", "raise"])
def test_unreadable_cloak_state_does_not_excuse_a_covering_window(desktop, cloak_error):
    desktop.above(200, rect=(400, 300, 700, 600), cloak_error=cloak_error)

    assert find_window_occlusion(TARGET, TARGET_RECT) == (400, 300, 500, 400)


def test_unreadable_ui_thread_does_not_excuse_a_tool_window(desktop):
    # GetWindowThreadProcessId returns 0 on error; two zeros are not one thread.
    desktop.windows[TARGET]["thread"] = 0
    desktop.above(200, rect=(150, 150, 300, 300), exstyle=WS_EX_TOOLWINDOW, thread=0)

    assert find_window_occlusion(TARGET, TARGET_RECT) == (150, 150, 300, 300)


def test_unreadable_rect_counts_as_covering_the_whole_target(desktop):
    desktop.above(200, rect=(0, 0, 10, 10), dwm_rect=False, window_rect=False)

    assert find_window_occlusion(TARGET, TARGET_RECT) == TARGET_RECT


def test_unbounded_z_order_walk_fails_closed(desktop, monkeypatch):
    import openadapt_capture.window_occlusion_windows as occlusion

    monkeypatch.setattr(occlusion, "MAX_WINDOWS_ABOVE", 2)
    for hwnd in (200, 201, 202):
        desktop.above(hwnd, visible=False)

    assert find_window_occlusion(TARGET, TARGET_RECT) == TARGET_RECT


def _target_window() -> TargetWindow:
    left, top, right, bottom = TARGET_RECT
    return TargetWindow(
        window_id=TARGET,
        owner="app.exe",
        title="Target",
        pid=4100,
        bounds=(float(left), float(top), float(right - left), float(bottom - top)),
        on_screen=True,
    )


class FakeGrabber:
    def __init__(self, on_grab=None):
        self.grabs = []
        self.on_grab = on_grab

    def grab(self, monitor):
        self.grabs.append(monitor)
        if self.on_grab is not None:
            self.on_grab()
        size = (monitor["width"], monitor["height"])
        return SimpleNamespace(size=size, bgra=b"\x10\x20\x30\x00" * (size[0] * size[1]))


def test_unoccluded_window_is_captured(desktop, monkeypatch):
    grabber = FakeGrabber()
    monkeypatch.setattr(capture_utils, "get_process_local_sct", lambda: grabber)

    image = window_capture_module._capture_window_windows(_target_window())

    assert image.size == (400, 300)
    assert grabber.grabs == [{"left": 100, "top": 100, "width": 400, "height": 300}]


def test_occluded_window_frame_is_refused_before_the_grab(desktop, monkeypatch):
    grabber = FakeGrabber()
    monkeypatch.setattr(capture_utils, "get_process_local_sct", lambda: grabber)
    desktop.above(200, rect=(400, 300, 700, 600))

    with pytest.raises(WindowCaptureOccludedError, match="100x100 pixels") as excinfo:
        window_capture_module._capture_window_windows(_target_window())

    assert isinstance(excinfo.value, WindowCaptureError)
    assert grabber.grabs == []


def test_window_that_appears_during_the_grab_refuses_the_frame(desktop, monkeypatch):
    grabber = FakeGrabber(on_grab=lambda: desktop.above(200, rect=(0, 0, 200, 200)))
    monkeypatch.setattr(capture_utils, "get_process_local_sct", lambda: grabber)

    with pytest.raises(WindowCaptureOccludedError, match="after the frame"):
        window_capture_module._capture_window_windows(_target_window())

    assert len(grabber.grabs) == 1
