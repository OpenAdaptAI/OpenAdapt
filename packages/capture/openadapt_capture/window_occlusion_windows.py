"""Windows: refuse a frame when another window covers part of the target.

The Windows frame is a region grab of the target's screen rectangle, so any
window above the target in z-order that overlaps that rectangle would be
stored as the target's pixels (and could later become an anchor template or
evidence). This module walks the windows above the target and reports the
first one that shows pixels inside the rectangle.

A window above the target is ignored only when it provably shows no pixels
there: it is hidden, minimized, cloaked by DWM, has an empty rectangle, or
does not intersect the target. It is also ignored when it is the target's own
UI: a window whose root owner is the target (its dialogs, owned popups and
tooltips), or a tool window created on the target's UI thread (menus and
dropdown lists, which Win32 creates as unowned top-level popups). These are
structural rules, so no application is named. Everything else, including a
layered or click-through window, counts as covering the target; an
unreadable rectangle counts as covering all of it, and an unreadable cloak
state or UI thread never excuses a window.
"""

from __future__ import annotations

GW_HWNDPREV = 3
GA_ROOTOWNER = 3
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
# Bounds the z-order walk. The z-order can change while it is walked, and a
# walk that does not end cannot prove the target is uncovered.
MAX_WINDOWS_ABOVE = 10_000

Rect = tuple[int, int, int, int]


def _intersection(a: Rect, b: Rect) -> Rect | None:
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


def _get_window_rect(user32: object, hwnd: int) -> Rect | None:
    import ctypes
    import ctypes.wintypes as wintypes

    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):  # type: ignore[attr-defined]
        return None
    return (rect.left, rect.top, rect.right, rect.bottom)


def _window_provably_cloaked(hwnd: int) -> bool:
    """Return True only when DWM reports ``hwnd`` as cloaked.

    Unlike ``window_capture._window_cloaked``, which skips a capture candidate
    whose state is unreadable, a failed query here means the window may show
    pixels over the target, so it is not cloaked.
    """
    import ctypes
    import ctypes.wintypes as wintypes

    DWMWA_CLOAKED = 14
    cloaked = wintypes.DWORD()
    try:
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(  # type: ignore[attr-defined,unused-ignore]
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
    except (AttributeError, OSError):
        return False
    return res == 0 and cloaked.value != 0


def find_window_occlusion(target_hwnd: int, target_rect: Rect) -> Rect | None:
    """Return the first area of ``target_rect`` another window covers, or None.

    The returned rectangle is in screen coordinates. Only windows above
    ``target_hwnd`` in z-order are considered.
    """
    import ctypes
    import ctypes.wintypes as wintypes

    from openadapt_capture.window_capture import _window_rect

    user32 = ctypes.windll.user32  # type: ignore[attr-defined,unused-ignore]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetAncestor.restype = wintypes.HWND
    target_thread = user32.GetWindowThreadProcessId(target_hwnd, None)

    hwnd = int(user32.GetWindow(target_hwnd, GW_HWNDPREV) or 0)
    for _ in range(MAX_WINDOWS_ABOVE):
        if not hwnd:
            return None
        if (
            user32.IsWindowVisible(hwnd)
            and not user32.IsIconic(hwnd)
            and not _window_provably_cloaked(hwnd)
            and int(user32.GetAncestor(hwnd, GA_ROOTOWNER) or 0) != target_hwnd
            and not (
                target_thread != 0
                and user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW
                and user32.GetWindowThreadProcessId(hwnd, None) == target_thread
            )
        ):
            rect = _window_rect(hwnd) or _get_window_rect(user32, hwnd)
            if rect is None:
                return target_rect
            overlap = _intersection(rect, target_rect)
            if overlap is not None:
                return overlap
        hwnd = int(user32.GetWindow(hwnd, GW_HWNDPREV) or 0)
    return target_rect
