"""Local-OS pixel backend: drive a REMOTE-DISPLAY CLIENT WINDOW, pixels only.

This is the faithful **Citrix analog** the healthcare pilot actually reuses. Over
Citrix, the local machine holds a **Citrix Workspace/Receiver window that paints
the pixels of a remote session**; there is no in-guest agent on our side of the
ICA boundary and **UIA/MSAA does not cross ICA**. The production Accuro-over-Citrix
wire is therefore NOT the RDP protocol client (:mod:`openadapt_flow.backends.rdp_backend`
speaks RDP, which is not ICA) — it is a **local-OS backend that screenshots the
Workspace client window and injects OS-level input into it**. This module is that
backend, built on macOS (Quartz / AppKit) against any on-screen client window.

For the proof on infra we control the client window is the **Parallels Desktop VM
window** showing the guest desktop: same *class* of substrate as Citrix Workspace
— host-side pixels of a remote guest, host OS input injected into the window, and
**no access to the guest UIA tree through the window**. Swapping the target from
the Parallels window to a "Citrix Workspace"/"Accuro" window is a one-line title
change; the screenshot + inject code is identical. (What real Citrix adds — HDX
compression, network latency, DPI/credential/lock-screen drift — is documented in
``docs/desktop/CITRIX_PIXEL.md``, not simulated here.)

Faithful pixel-only property (the whole point):

* :meth:`RemoteDisplayBackend.screenshot` captures **only the client window's
  pixels** (``CGWindowListCreateImage`` by window id) — the driving process sees
  the remote display, nothing else.
* input is injected at the **host OS level** (``CGEvent`` mouse / keyboard /
  wheel) into that window, mapped from screenshot-pixel space to screen points.
* the backend deliberately does NOT implement ``StructuralBackend``,
  ``IdentityBackend`` or ``StructuralActionBackend``. So the resolver's
  ``structural`` (UIA) rung is **unavailable** and record identity still uses
  qualified pixel/OCR regions. It may implement the separate
  ``ExecutionContextIdentityBackend`` contract when explicitly configured with
  PHI-free on-screen application/workflow/session markers or a live session
  digest observer. Those observers never expose captured text.

Permission checks: capture needs Screen Recording; app control uses Accessibility
before macOS 27.3 and System & App Protection Override on macOS 27.3 or later.
Process AX trust remains a conservative preflight, not proof of target-app scope.
Input still requires the exact target/focus/frame checks below. A denied or
unconfirmed permission must never turn a dropped event into a claimed effect.

The macOS bindings are isolated behind :class:`MacWindowClient` (a small
:class:`WindowClient` seam) so the coordinate math, the pixel<->point mapping, and
the fail-loud contract are unit-testable with a fake client and no live window.
The Windows-host counterpart of that seam is
:class:`openadapt_flow.backends.win32_window_client.Win32WindowClient`
(PrintWindow/BitBlt client-area capture + SendInput injection, per-monitor-v2
DPI, same fail-loud contract); :class:`RemoteDisplayBackend` picks the host's
client automatically when none is injected.
"""

from __future__ import annotations

import hashlib
import io
import struct
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from PIL import Image, ImageChops

from openadapt_flow.backend import (
    ActionDeliveryUncertain,
    FreshActuationRequired,
    StructuralResolutionRefused,
)
from openadapt_flow.ir import ActionDeliveryReceipt
from openadapt_flow.remote_frame_contract import RemoteFrameContract
from openadapt_flow.runtime.resolver import visual_resolution_point_fingerprint
from openadapt_flow.runtime.step_timing import timed_span

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LEASE_NONE = 0
_LEASE_ARMED = 1
_LEASE_INVALIDATED = 2
_SESSION_DIGEST_HEX_LENGTH = 64

DEFAULT_FRAME_SETTLE_MAX_WAIT_S = 0.6
DEFAULT_FRAME_SETTLE_POLL_S = 0.05
DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA = 1.5
#: Side of the square tiles the settle metric averages over.  A whole-frame
#: mean hides a small region that is still refining (a 120x30 px button on a
#: 1920x1080 frame moves the mean by under 0.5), so settle gates on the
#: worst tile instead.
DEFAULT_FRAME_SETTLE_TILE_PX = 32
DEFAULT_HOVER_JITTER_TOLERANCE_PX = 2

_MACOS_CHROME_AX_TITLE_SUFFIXES = {
    "Google Chrome": "Google Chrome",
    "Google Chrome for Testing": "Google Chrome for Testing",
}


class RemoteDisplayError(RuntimeError):
    """A remote-display capture/inject operation failed (or is not permitted)."""


class RemoteInputRefused(RemoteDisplayError):
    """A client proved that it emitted no input edge.

    A ``WindowClient`` can raise this only for a completed pre-delivery check.
    Other client exceptions remain delivery-uncertain because the host API can
    fail after it starts an input operation.
    """


class _RemoteDisplayFreshActuationRequired(
    FreshActuationRequired,
    RemoteDisplayError,
):
    """A typed zero-edge mismatch that preserves backend error compatibility."""


@dataclass(frozen=True)
class WindowInfo:
    """One on-screen window, as reported by the window server.

    ``bounds`` is ``(x, y, w, h)`` in **screen points** (top-left origin — the
    same space ``CGEvent`` mouse coordinates use), so a captured-pixel point maps
    to a screen point by ``bounds_origin + pixel / scale``.
    """

    window_id: int
    owner: str
    title: str
    pid: int
    bounds: tuple[float, float, float, float]
    on_screen: bool = True


def _ax_top_level(element: Any) -> Any:
    """The window or sheet an AX element is in, or None.

    ``AXTopLevelUIElement`` when the element reports it. Some toolkits (Qt's
    item views and their inline editors) report none; the answer is then the
    nearest ``AXWindow`` or ``AXSheet`` up the ``AXParent`` chain, within 32
    levels. None on any read failure or when the chain reaches the
    application first, so callers keep failing closed.
    """
    from ApplicationServices import (
        AXUIElementCopyAttributeValue,
        kAXTopLevelUIElementAttribute,
    )

    error, top = AXUIElementCopyAttributeValue(
        element, kAXTopLevelUIElementAttribute, None
    )
    if error == 0 and top is not None:
        return top
    from ApplicationServices import kAXParentAttribute, kAXRoleAttribute

    node = element
    for _ in range(32):
        error, node = AXUIElementCopyAttributeValue(node, kAXParentAttribute, None)
        if error != 0 or node is None:
            return None
        _error, role = AXUIElementCopyAttributeValue(node, kAXRoleAttribute, None)
        if str(role or "") in ("AXWindow", "AXSheet"):
            return node
        if str(role or "") == "AXApplication":
            return None
    return None


def _ax_write_selected_text(element: Any, text: str) -> bool:
    """Replace the selection in one AX text element; True only when delivered.

    The selection is replaced through ``AXSelectedText`` when the element
    allows it. Some toolkits (Qt's line edits) allow only ``AXValue``: the new
    value is then the current value with ``text`` spliced over the selected
    range (``AXSelectedTextRange``; an empty field needs none), and it counts
    as delivered only when ``AXValue`` reads back exactly that. Setting
    ``AXValue`` is a programmatic edit (in Qt it fires ``textChanged``, not
    ``textEdited``), so the record check stays the authority on the save.
    Anything else is False: a range that can't be read on a non-empty field,
    characters outside the Basic Multilingual Plane (AX ranges count UTF-16
    units), or a field that changed between the read and the write.
    """
    from ApplicationServices import (
        AXUIElementIsAttributeSettable,
        AXUIElementSetAttributeValue,
        kAXSelectedTextAttribute,
    )

    settable_error, settable = AXUIElementIsAttributeSettable(
        element, kAXSelectedTextAttribute, None
    )
    if settable_error == 0 and settable:
        return (
            AXUIElementSetAttributeValue(element, kAXSelectedTextAttribute, text) == 0
        )
    from ApplicationServices import (
        AXUIElementCopyAttributeValue,
        AXValueCreate,
        AXValueGetValue,
        kAXSelectedTextRangeAttribute,
        kAXValueAttribute,
        kAXValueCFRangeType,
    )

    value_error, value_settable = AXUIElementIsAttributeSettable(
        element, kAXValueAttribute, None
    )
    if value_error != 0 or not value_settable:
        return False

    def read() -> Optional[tuple[str, int, int]]:
        current_error, current = AXUIElementCopyAttributeValue(
            element, kAXValueAttribute, None
        )
        if current_error != 0 or not isinstance(current, str):
            return None
        # AX ranges count UTF-16 units; Python indexes code points. They
        # agree only without characters outside the Basic Multilingual Plane.
        if any(ord(character) > 0xFFFF for character in current):
            return None
        range_error, raw_range = AXUIElementCopyAttributeValue(
            element, kAXSelectedTextRangeAttribute, None
        )
        if range_error == 0 and raw_range is not None:
            ok, selected = AXValueGetValue(raw_range, kAXValueCFRangeType, None)
            if not ok:
                return None
            try:
                start, length = (int(part) for part in selected)
            except TypeError:
                start, length = int(selected.location), int(selected.length)
            if start < 0 or length < 0 or start + length > len(current):
                return None
            return current, start, length
        return (current, 0, 0) if current == "" else None

    if any(ord(character) > 0xFFFF for character in text):
        return False
    before = read()
    if before is None:
        return False
    current, start, length = before
    expected = current[:start] + text + current[start + length :]
    # The whole value is replaced: refuse if the field changed since it was
    # read, so nothing typed or completed meanwhile is overwritten.
    if read() != before:
        return False
    if AXUIElementSetAttributeValue(element, kAXValueAttribute, expected) != 0:
        return False
    read_error, delivered = AXUIElementCopyAttributeValue(
        element, kAXValueAttribute, None
    )
    if read_error != 0 or delivered != expected:
        return False
    # Typing leaves the caret after the inserted text; so does this. The
    # delivery is already proved, so a field that ignores the caret is fine.
    try:
        caret = AXValueCreate(kAXValueCFRangeType, (start + len(text), 0))
        AXUIElementSetAttributeValue(element, kAXSelectedTextRangeAttribute, caret)
    except Exception:  # noqa: BLE001 - the caret is cosmetic once delivered
        pass
    return True


def _macos_ax_title_matches(window: WindowInfo, ax_title: object) -> bool:
    """Match one CG title to AX without widening beyond known Chrome suffixes."""

    candidate = str(ax_title or "")
    exact = candidate == window.title
    suffix = _MACOS_CHROME_AX_TITLE_SUFFIXES.get(window.owner)
    known_suffix = suffix is not None and candidate == f"{window.title} - {suffix}"
    return exact or known_suffix


# macOS US-layout virtual key codes for printable characters. A synthetic
# Unicode keystroke (keycode 0 + ``CGEventKeyboardSetUnicodeString``) is NOT
# forwarded into a Parallels/Citrix guest — the remote display forwards
# hardware-like SCANCODES, so a real key code (with Shift for the upper glyph)
# is required. ``(keycode, needs_shift)``.
_CHAR_KEYCODES: dict[str, tuple[int, bool]] = {}
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _CHAR_KEYCODES[_ch] = (
        {
            "a": 0x00,
            "b": 0x0B,
            "c": 0x08,
            "d": 0x02,
            "e": 0x0E,
            "f": 0x03,
            "g": 0x05,
            "h": 0x04,
            "i": 0x22,
            "j": 0x26,
            "k": 0x28,
            "l": 0x25,
            "m": 0x2E,
            "n": 0x2D,
            "o": 0x1F,
            "p": 0x23,
            "q": 0x0C,
            "r": 0x0F,
            "s": 0x01,
            "t": 0x11,
            "u": 0x20,
            "v": 0x09,
            "w": 0x0D,
            "x": 0x07,
            "y": 0x10,
            "z": 0x06,
        }[_ch],
        False,
    )
    _CHAR_KEYCODES[_ch.upper()] = (_CHAR_KEYCODES[_ch][0], True)
_DIGIT_KEYCODES = {
    "0": 0x1D,
    "1": 0x12,
    "2": 0x13,
    "3": 0x14,
    "4": 0x15,
    "5": 0x17,
    "6": 0x16,
    "7": 0x1A,
    "8": 0x1C,
    "9": 0x19,
}
for _d, _kc in _DIGIT_KEYCODES.items():
    _CHAR_KEYCODES[_d] = (_kc, False)
# punctuation / symbols used by clinical text (base glyph, then shifted glyph)
_CHAR_KEYCODES.update(
    {
        " ": (0x31, False),
        ".": (0x2F, False),
        ",": (0x2B, False),
        "-": (0x1B, False),
        "/": (0x2C, False),
        ";": (0x29, False),
        "=": (0x18, False),
        "'": (0x27, False),
        "[": (0x21, False),
        "]": (0x1E, False),
        "\\": (0x2A, False),
        "`": (0x32, False),
        ":": (0x29, True),
        "_": (0x1B, True),
        "?": (0x2C, True),
        "!": (0x12, True),
        "(": (0x19, True),
        ")": (0x1D, True),
        "+": (0x18, True),
        '"': (0x27, True),
        "@": (0x13, True),
        "#": (0x14, True),
        "%": (0x17, True),
        "&": (0x1A, True),
        "*": (0x1C, True),
        "$": (0x15, True),
    }
)

# macOS virtual key codes for the named keys the Backend protocol emits. A
# printable character is typed via ``_CHAR_KEYCODES`` above, so only
# non-printable keys need a code here.
_MAC_KEYCODES = {
    "enter": 0x24,
    "return": 0x24,
    "tab": 0x30,
    "escape": 0x35,
    "esc": 0x35,
    "backspace": 0x33,
    "delete": 0x75,  # forward delete
    "space": 0x31,
    "home": 0x73,
    "end": 0x77,
    "pageup": 0x74,
    "pagedown": 0x79,
    "up": 0x7E,
    "down": 0x7D,
    "left": 0x7B,
    "right": 0x7C,
    # function keys (macOS virtual key codes; F2 edits the current cell in
    # many item views)
    "f1": 0x7A,
    "f2": 0x78,
    "f3": 0x63,
    "f4": 0x76,
    "f5": 0x60,
    "f6": 0x61,
    "f7": 0x62,
    "f8": 0x64,
    "f9": 0x65,
    "f10": 0x6D,
    "f11": 0x67,
    "f12": 0x6F,
    # single letters used inside chords (e.g. Ctrl+A select-all)
    "a": 0x00,
    "c": 0x08,
    "v": 0x09,
    "x": 0x07,
    "z": 0x06,
}

# Modifier tokens -> a symbolic flag name resolved against Quartz at call time
# (kept as strings so this module imports without Quartz, for CI). On a Windows
# GUEST the app expects Ctrl-based shortcuts, so ``meta``/``ctrl``/``controlormeta``
# all map to the CONTROL flag — a Ctrl+A the guest reads as select-all — matching
# WindowsBackend's ``controlormeta -> ctrl`` decision.
_MODIFIER_FLAGS = {
    "ctrl": "control",
    "control": "control",
    "controlormeta": "control",
    "meta": "control",
    "cmd": "control",
    "command": "control",
    "win": "control",
    "alt": "alternate",
    "option": "alternate",
    "shift": "shift",
}

_NAMED_KEY_ALIASES = {
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
}


def _png_size(png: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from a PNG's IHDR chunk."""
    if len(png) < 24 or not png.startswith(_PNG_SIGNATURE):
        raise ValueError("not a PNG frame")
    w, h = struct.unpack(">II", png[16:24])
    return int(w), int(h)


def _canonical_rgb_digest(png: bytes) -> bytes:
    """Hash decoded dimensions and RGB pixels, not PNG container bytes."""
    with Image.open(io.BytesIO(png)) as image:
        rgb = image.convert("RGB")
        digest = hashlib.sha256()
        digest.update(struct.pack(">II", *rgb.size))
    digest.update(rgb.tobytes())
    return digest.digest()


@dataclass(frozen=True)
class FrameSettleResult:
    """Outcome of bounded AVC444/H.264 frame-settle polling."""

    frame_png: bytes
    settled: bool
    frames_checked: int
    #: Largest per-tile mean delta of the last frame pair
    #: (see :func:`frame_max_tile_delta`).
    last_mean_delta: float
    elapsed_s: float


def frame_mean_abs_delta(frame_a_png: bytes, frame_b_png: bytes) -> float:
    """Return per-pixel mean absolute RGB delta in [0, 255] between two PNG frames.

    Returns ``float("inf")`` when the decoded frame dimensions differ so a
    window resize or DPI change never counts as settled.
    """
    with Image.open(io.BytesIO(frame_a_png)) as img_a:
        rgb_a = img_a.convert("RGB")
    with Image.open(io.BytesIO(frame_b_png)) as img_b:
        rgb_b = img_b.convert("RGB")
    if rgb_a.size != rgb_b.size:
        return float("inf")
    total_samples = rgb_a.size[0] * rgb_a.size[1] * 3
    if total_samples == 0:
        return 0.0
    diff = ImageChops.difference(rgb_a, rgb_b)
    hist = diff.histogram()
    weighted_sum = sum((idx % 256) * count for idx, count in enumerate(hist))
    return weighted_sum / float(total_samples)


def frame_max_tile_delta(
    frame_a_png: bytes,
    frame_b_png: bytes,
    *,
    tile_px: int = DEFAULT_FRAME_SETTLE_TILE_PX,
) -> float:
    """Return the largest per-tile mean absolute RGB delta in [0, 255].

    The frames are split into ``tile_px`` square tiles (edge tiles may be
    smaller) and the mean absolute delta of each tile and channel is taken.
    Progressive AVC444/H.264 refinement is local to the changed regions, so a
    single tile still refining keeps this metric high even when the rest of
    the frame is static.  Returns ``float("inf")`` when the decoded frame
    dimensions differ.
    """
    if tile_px < 1:
        raise ValueError("tile_px must be at least 1")
    with Image.open(io.BytesIO(frame_a_png)) as img_a:
        rgb_a = img_a.convert("RGB")
    with Image.open(io.BytesIO(frame_b_png)) as img_b:
        rgb_b = img_b.convert("RGB")
    if rgb_a.size != rgb_b.size:
        return float("inf")
    if rgb_a.size[0] == 0 or rgb_a.size[1] == 0:
        return 0.0
    diff = ImageChops.difference(rgb_a, rgb_b)
    # Image.reduce box-averages each tile_px x tile_px block (partial edge
    # blocks are averaged over the pixels they contain).
    tiles = diff.reduce(tile_px) if tile_px > 1 else diff
    peak = 0.0
    for band in tiles.split():
        hi = band.getextrema()[1]
        peak = max(peak, float(max(hi)) if isinstance(hi, tuple) else float(hi))
    return peak


def wait_for_frame_settle(
    capture_fn: Callable[[], bytes],
    *,
    max_wait_s: float = DEFAULT_FRAME_SETTLE_MAX_WAIT_S,
    poll_interval_s: float = DEFAULT_FRAME_SETTLE_POLL_S,
    max_mean_delta: float = DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA,
    stable_pairs: int = 1,
    tile_px: int = DEFAULT_FRAME_SETTLE_TILE_PX,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> FrameSettleResult:
    """Poll consecutive frames until AVC444/H.264 refinement settles or times out.

    Captures an initial frame and compares consecutive frames using
    :func:`frame_max_tile_delta`, so a small region that is still refining
    keeps the frame unsettled. Returns immediately once ``stable_pairs``
    consecutive frame pairs stay at or below ``max_mean_delta`` in every tile (for the
    default ``stable_pairs=1``, two consecutive stable frames return without
    sleeping). On timeout, returns the latest frame with ``settled=False``
    rather than raising.
    """
    if max_wait_s < 0:
        raise ValueError("max_wait_s must be non-negative")
    if poll_interval_s < 0:
        raise ValueError("poll_interval_s must be non-negative")
    if max_mean_delta < 0:
        raise ValueError("max_mean_delta must be non-negative")
    if stable_pairs < 1:
        raise ValueError("stable_pairs must be at least 1")
    if tile_px < 1:
        raise ValueError("tile_px must be at least 1")

    start = monotonic_fn()
    deadline = start + max_wait_s
    prev = capture_fn()
    frames_checked = 1
    consecutive_stable = 0
    last_delta = 0.0

    while True:
        curr = capture_fn()
        frames_checked += 1
        last_delta = frame_max_tile_delta(prev, curr, tile_px=tile_px)
        if last_delta <= max_mean_delta:
            consecutive_stable += 1
            if consecutive_stable >= stable_pairs:
                return FrameSettleResult(
                    frame_png=curr,
                    settled=True,
                    frames_checked=frames_checked,
                    last_mean_delta=last_delta,
                    elapsed_s=max(0.0, monotonic_fn() - start),
                )
        else:
            consecutive_stable = 0
        prev = curr
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return FrameSettleResult(
                frame_png=prev,
                settled=False,
                frames_checked=frames_checked,
                last_mean_delta=last_delta,
                elapsed_s=max(0.0, monotonic_fn() - start),
            )
        if poll_interval_s > 0:
            sleep_fn(min(poll_interval_s, remaining))


def points_within_hover_jitter(
    expected: tuple[int, int],
    observed: tuple[int, int],
    *,
    max_jitter_px: int = DEFAULT_HOVER_JITTER_TOLERANCE_PX,
    target_box: Optional[tuple[int, int, int, int]] = None,
) -> bool:
    """Return True when ``observed`` is within ``max_jitter_px`` of ``expected``.

    Uses Chebyshev distance (max of ``|dx|``, ``|dy|``) so a 1 to 2 px
    sub-pixel or hover-highlight shift under H.264/AVC444 compression is
    tolerated while real layout drift or occlusion still fails strictly.
    When ``target_box`` ``(x, y, w, h)`` is supplied, ``observed`` must also
    lie inside the target's own bounding box so jitter can never drift onto an
    adjacent control.
    """
    if max_jitter_px < 0:
        raise ValueError("max_jitter_px must be non-negative")
    ox, oy = int(observed[0]), int(observed[1])
    dx = abs(int(expected[0]) - ox)
    dy = abs(int(expected[1]) - oy)
    if max(dx, dy) > int(max_jitter_px):
        return False
    if target_box is not None:
        bx, by, bw, bh = target_box
        if bw <= 0 or bh <= 0:
            return False
        if not (bx <= ox < bx + bw and by <= oy < by + bh):
            return False
    return True


def _clean_marker(marker: Optional[str], *, name: str) -> Optional[str]:
    """Normalize an explicitly PHI-free marker without observing screen text."""

    if marker is None:
        return None
    cleaned = unicodedata.normalize("NFKC", marker).strip()
    if not cleaned:
        raise ValueError(f"{name} must be non-empty when configured")
    if len(cleaned.encode("utf-8")) > 128 or not all(
        character.isprintable() for character in cleaned
    ):
        raise ValueError(
            f"{name} must be one printable PHI-free token of at most 128 bytes"
        )
    return cleaned


def _marker_probe(
    marker: Optional[str],
    probe: Optional[Callable[[bytes], bool]],
) -> Optional[Callable[[bytes], bool]]:
    """Return a boolean frame probe; callbacks never return observed text."""

    if marker is None:
        if probe is not None:
            raise ValueError("a marker probe requires its PHI-free marker")
        return None
    if probe is not None:
        return probe

    def _ocr_probe(png: bytes) -> bool:
        from openadapt_flow import vision

        return vision.find_text(png, marker, min_ratio=1.0) is not None

    return _ocr_probe


def _session_marker_digest(marker: str) -> str:
    """Opaque digest for a verified, PHI-free, session-unique visual marker."""

    payload = b"openadapt.remote-session-marker.v1\x00" + marker.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _valid_session_digest(value: object) -> Optional[str]:
    """Accept only a transport-supplied SHA-256-shaped digest."""

    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if len(candidate) != _SESSION_DIGEST_HEX_LENGTH:
        return None
    if any(ch not in "0123456789abcdef" for ch in candidate):
        return None
    return candidate


def _split_chord(key: str) -> tuple[list[str], str]:
    """Split ``'ControlOrMeta+a'`` into (modifier tokens, final key token).

    Returns the modifiers (canonicalized flag names) and the final key token
    (a named key or a single character), each lower-cased. Raises ValueError on
    an empty chord.
    """
    parts = [p for p in key.split("+") if p]
    if not parts:
        raise ValueError(f"empty key chord: {key!r}")
    mods: list[str] = []
    for p in parts[:-1]:
        flag = _MODIFIER_FLAGS.get(p.lower())
        if flag is None:
            raise ValueError(f"unknown modifier in chord {key!r}: {p!r}")
        mods.append(flag)
    final = parts[-1]
    final = _NAMED_KEY_ALIASES.get(final.lower(), final)
    return mods, final


@runtime_checkable
class WindowClient(Protocol):
    """Minimal host-OS window client the backend drives (seam for tests).

    Deliberately tiny and honest: locate a window, capture its pixels, and
    inject OS-level input at screen points. The real macOS implementation is
    :class:`MacWindowClient`; tests pass a fake. Coordinates passed to the input
    methods are **screen points** (top-left origin).
    """

    def input_trusted(self) -> bool:
        """Process input preflight; callers must also verify the exact target."""
        ...

    def frontmost_pid(self) -> Optional[int]:
        """PID of the frontmost application, or None if unknown."""
        ...

    def find_windows(self, owner: str, title: Optional[str]) -> list[WindowInfo]:
        """Return every exact owner/title match in window-server z-order."""
        ...

    def key_window_id(self, pid: int) -> Optional[int]:
        """Return the front/key normal-window id for ``pid``, or None."""
        ...

    def window_at_point(self, x: float, y: float) -> Optional[int]:
        """Return the topmost visible window id accepting a screen point."""
        ...

    def capture(self, window_id: int) -> tuple[bytes, int, int]:
        """Capture window ``window_id``; return ``(png_bytes, px_w, px_h)``."""
        ...

    def activate(self, pid: int) -> None:
        """Un-hide and bring the app owning ``pid`` frontmost (route keystrokes)."""
        ...

    def mouse(
        self, x: float, y: float, *, button: str, down: bool, click_count: int
    ) -> None:
        """Post a mouse button transition at screen point (x, y)."""
        ...

    def mouse_move(self, x: float, y: float) -> None:
        """Post a mouse-moved event to screen point (x, y)."""
        ...

    def type_chars(self, text: str) -> None:
        """Type ``text`` into the focused window via hardware-like key codes."""
        ...

    def key(self, keycode: int, *, down: bool, flags: list[str]) -> None:
        """Post a key transition for ``keycode`` with modifier ``flags``."""
        ...

    def scroll(self, dx: int, dy: int) -> None:
        """Post a wheel gesture (line units; Backend sign convention)."""
        ...

    def resolve_key(self, token: str) -> Optional[tuple[int, bool]]:
        """Resolve a named-key or single-character token from a chord to
        ``(client keycode, needs_shift)``, or None when unmapped.

        Keycodes are CLIENT-DEFINED (macOS virtual key codes vs Windows VKs);
        the backend never interprets them, it only round-trips them into
        :meth:`key`. An unmapped token makes the backend halt loudly.
        """
        ...


def resolve_mac_key(token: str) -> Optional[tuple[int, bool]]:
    """macOS key resolution: named-key table first, then US-layout characters.

    Shared by :class:`MacWindowClient` and the offline test fakes so the
    backend's chord semantics stay byte-identical to the historical in-backend
    lookup (named keys resolve unshifted; an upper-case character token adds
    Shift).
    """
    code = _MAC_KEYCODES.get(token.lower())
    if code is not None:
        return code, False
    return _CHAR_KEYCODES.get(token)


def _default_window_client() -> "WindowClient":
    """The host OS's live window client (macOS Quartz or Win32).

    Fail-loud on hosts with no window-scoped replay client rather than
    constructing a client whose bindings can never work.
    """
    if sys.platform == "darwin":
        return MacWindowClient()
    if sys.platform == "win32":
        from openadapt_flow.backends.win32_window_client import Win32WindowClient

        return Win32WindowClient()
    raise RemoteDisplayError(
        f"no host WindowClient exists for platform {sys.platform!r}; "
        "window-scoped remote-display replay is implemented on macOS "
        "(Quartz) and Windows (Win32) hosts only"
    )


class RemoteDisplayBackend:
    """`Backend` over a remote-display CLIENT WINDOW (pixels in, OS input out).

    Args:
        client: The host-OS window client (a real :class:`MacWindowClient` /
            ``Win32WindowClient`` or a fake). Defaults to the current host's
            live client; unsupported hosts fail loud at construction.
        owner_substr: Exact case-insensitive owner-app name (default
            ``"Parallels Desktop"``; use the exact Citrix Workspace owner name
            for a real ICA client).
        title_substr: Optional exact case-insensitive window title. Zero or
            multiple matches fail closed; the backend never picks the largest
            result from a partial match.
        require_input_trust: When True (default) every input method raises if the
            process is not Accessibility-trusted, so a silently-dropped click can
            never masquerade as a completed action.
        activate_before_input: When True (default) raise the target app frontmost
            before each input burst so keystrokes route to it.
        settle_s: Seconds to pause after activating / between click edges.
        pointer_settle_stable_frames: Consecutive exact post-pointer frames
            required before the runtime may acquire its final consequential
            actuation frame. Remote clients can acknowledge pointer/hover paint
            asynchronously, so a fixed delay is not a sufficient boundary.
        pointer_settle_timeout_s: Maximum time to wait for those exact frames.
            A surface that keeps repainting halts before target re-resolution.
        max_frame_age_s: Maximum age of the captured frame whose pixel geometry
            an input may use. Older coordinates are refused and must be
            re-captured/re-resolved.
        readiness_probe: Optional deployment-specific pixel predicate evaluated
            before every input. Return False on a lock/login/disconnect or
            unexpected application screen to fail closed. Generic client-window
            capture cannot identify a remote session lock state portably.
        application_marker: Optional PHI-free label whose presence in a fresh
            bounded client-window frame proves the current application. The
            verified marker itself is returned; arbitrary OCR text is never
            returned.
        application_marker_probe: Optional custom predicate for
            ``application_marker``. When omitted, the marker is found with the
            existing OCR text resolver.
        workflow_state_marker: Optional PHI-free state label, verified and
            returned under the same contract as ``application_marker``.
        workflow_state_marker_probe: Optional custom predicate for
            ``workflow_state_marker``.
        session_marker: Optional PHI-free, session-unique on-screen marker. Its
            verified value is returned only as a namespaced SHA-256 digest.
        session_marker_probe: Optional custom predicate for ``session_marker``.
        session_identity_observer: Optional passive callback returning a live
            64-hex transport/session digest. Raw usernames, titles, patient
            text, and other identifiers are rejected. It is mutually exclusive
            with ``session_marker``.
    """

    def __init__(
        self,
        client: Optional[WindowClient] = None,
        *,
        owner_substr: str = "Parallels Desktop",
        title_substr: Optional[str] = None,
        require_input_trust: bool = True,
        activate_before_input: bool = True,
        settle_s: float = 0.03,
        pointer_settle_stable_frames: int = 4,
        pointer_settle_timeout_s: float = 2.0,
        max_frame_age_s: float = 10.0,
        readiness_probe: Optional[Callable[[bytes], bool]] = None,
        application_marker: Optional[str] = None,
        application_marker_probe: Optional[Callable[[bytes], bool]] = None,
        application_version_marker: Optional[str] = None,
        application_version_marker_probe: Optional[Callable[[bytes], bool]] = None,
        environment_marker: Optional[str] = None,
        environment_marker_probe: Optional[Callable[[bytes], bool]] = None,
        workflow_state_marker: Optional[str] = None,
        workflow_state_marker_probe: Optional[Callable[[bytes], bool]] = None,
        session_marker: Optional[str] = None,
        session_marker_probe: Optional[Callable[[bytes], bool]] = None,
        session_identity_observer: Optional[Callable[[], Optional[str]]] = None,
        remote_frame_contract: Optional["RemoteFrameContract"] = None,
        hover_jitter_tolerance_px: int = 0,
        yield_monitor: Optional[Any] = None,
    ) -> None:
        self._client = client if client is not None else _default_window_client()
        self._remote_frame_contract = remote_frame_contract
        self._yield_monitor = yield_monitor
        self._hover_jitter_tolerance_px = int(hover_jitter_tolerance_px)
        if not (0 <= self._hover_jitter_tolerance_px <= 4):
            raise ValueError("hover_jitter_tolerance_px must be between 0 and 4")
        self._owner_substr = owner_substr
        self._title_substr = title_substr
        self._require_input_trust = require_input_trust
        self._activate_before_input = activate_before_input
        self._settle_s = settle_s
        self._pointer_settle_stable_frames = int(pointer_settle_stable_frames)
        self._pointer_settle_timeout_s = float(pointer_settle_timeout_s)
        if self._pointer_settle_stable_frames < 2:
            raise ValueError("pointer_settle_stable_frames must be at least 2")
        if self._pointer_settle_timeout_s <= 0:
            raise ValueError("pointer_settle_timeout_s must be positive")
        self._max_frame_age_s = float(max_frame_age_s)
        if self._max_frame_age_s <= 0:
            raise ValueError("max_frame_age_s must be positive")
        self._readiness_probe = readiness_probe
        self._application_marker = _clean_marker(
            application_marker, name="application_marker"
        )
        self._application_marker_probe = _marker_probe(
            self._application_marker,
            application_marker_probe,
        )
        self._application_version_marker = _clean_marker(
            application_version_marker, name="application_version_marker"
        )
        self._application_version_marker_probe = _marker_probe(
            self._application_version_marker,
            application_version_marker_probe,
        )
        self._environment_marker = _clean_marker(
            environment_marker, name="environment_marker"
        )
        self._environment_marker_probe = _marker_probe(
            self._environment_marker,
            environment_marker_probe,
        )
        self._workflow_state_marker = _clean_marker(
            workflow_state_marker, name="workflow_state_marker"
        )
        self._workflow_state_marker_probe = _marker_probe(
            self._workflow_state_marker,
            workflow_state_marker_probe,
        )
        self._session_marker = _clean_marker(session_marker, name="session_marker")
        self._session_marker_probe = _marker_probe(
            self._session_marker,
            session_marker_probe,
        )
        if self._session_marker is not None and session_identity_observer is not None:
            raise ValueError(
                "configure either session_marker or session_identity_observer, not both"
            )
        self._session_identity_observer = session_identity_observer
        self._window: Optional[WindowInfo] = None
        # The window the owner/title selectors matched first. Later lookups
        # find this exact window id, whatever its title becomes.
        self._pinned_window: Optional[WindowInfo] = None
        self._viewport: Optional[tuple[int, int]] = None
        self._scale: float = 1.0
        self._scale_x: float = 1.0
        self._scale_y: float = 1.0
        self._frame_window: Optional[WindowInfo] = None
        self._last_frame_monotonic: Optional[float] = None
        self._last_frame_digest: Optional[bytes] = None
        self._last_comparison_digest: Optional[bytes] = None
        self._actuation_frame_png: Optional[bytes] = None
        self._last_session_identity: Optional[str] = None
        self._qualification_environment: Optional[tuple[str, str, str, str]] = None
        self._qualification_input_guard: Optional[Callable[[], None]] = None
        self._actuation_lease_state = _LEASE_NONE
        self._prepared_pointer_point: Optional[tuple[int, int]] = None
        # Serialize capture/geometry validation with the entire input gesture;
        # otherwise another thread can replace the frame lease between mouse
        # down and up or between a key's down/up edges.
        self._input_lock = threading.RLock()

    # -- window resolution ---------------------------------------------------

    def _target_candidates(self, client: Any) -> list[WindowInfo]:
        """Return the windows that can be the target, pinned after one match.

        The owner/title selectors choose the window once. Later lookups find
        that exact window id by owner and ignore the title: an application
        (a browser above all) retitles its window as its content changes,
        and a title lookup would lose the window or find another window that
        now carries the old title.
        """
        pinned = self._pinned_window
        if pinned is None:
            return client.find_windows(self._owner_substr, self._title_substr)
        # A client that tracks a unique input target (the Win32 client) needs
        # the lookup itself to be by id: an owner-only query would see every
        # window of a multi-window client (RemoteApp seamless windows, a
        # browser) and refuse input as ambiguous.
        find_pinned = getattr(client, "find_pinned_window", None)
        if find_pinned is not None:
            return list(find_pinned(self._owner_substr, pinned.window_id))
        return [
            window
            for window in client.find_windows(self._owner_substr, None)
            if window.window_id == pinned.window_id
        ]

    def _pin_target(
        self, window: WindowInfo, error: type[RemoteDisplayError]
    ) -> WindowInfo:
        """Pin the first unique match; refuse a different owning process."""
        pinned = self._pinned_window
        if pinned is None:
            self._pinned_window = window
        elif window.window_id != pinned.window_id or window.pid != pinned.pid:
            raise error(
                "the process that owns the pinned target window exited or "
                "restarted; refusing input to a window it did not bind"
            )
        self._window = window
        return window

    def _pinned_window_closed(self, error: type[RemoteDisplayError]) -> None:
        """Fail closed when the pinned target window is gone."""
        if self._pinned_window is not None:
            raise error(
                "the pinned target window closed or is no longer listed; "
                "refusing to rebind to another window"
            )

    def _resolve_window(self, *, refresh: bool = False) -> WindowInfo:
        """Locate (and cache) the target client window.

        Raises:
            RemoteDisplayError: If no matching window is on screen, or the
                pinned window closed or its process restarted.
        """
        if self._window is not None and not refresh:
            return self._window
        matches = self._target_candidates(self._client)
        if not matches:
            self._pinned_window_closed(RemoteDisplayError)
            raise RemoteDisplayError(
                "no window exactly matching the configured remote-display "
                "target; is the client window open and visible?"
            )
        if len(matches) != 1:
            raise RemoteDisplayError(
                "ambiguous remote-display target: expected one exact owner/title "
                f"match, found {len(matches)}; target identities are withheld "
                "because window titles can contain sensitive record data"
            )
        return self._pin_target(matches[0], RemoteDisplayError)

    def ensure_foreground(self, *, retries: int = 10, settle_s: float = 0.4) -> None:
        """Un-hide + activate the client window and wait until it is on screen.

        A remote-display client window can be Cmd+H-hidden or de-fronted between
        actions; a hidden window captures nothing. Call this once before driving
        (and the harness may re-call it). Requires input trust only insofar as
        activation is a UI operation; it never injects input.

        Raises:
            RemoteDisplayError: If the window never comes on screen.
        """
        with self._input_lock:
            win = self._resolve_window(refresh=True)
            for _ in range(max(1, retries)):
                self._client.activate(win.pid)
                time.sleep(settle_s)
                win = self._resolve_window(refresh=True)
                # on_screen alone is insufficient: a window occluded by another
                # app is still "on screen", yet clicks would hit the occluder.
                if win.on_screen and self._window_focus_matches(win):
                    return
        raise RemoteDisplayError(
            "configured client window did not come to the foreground "
            "(frontmost check failed)"
        )

    def _window_focus_matches(self, window: WindowInfo) -> bool:
        """Whether global input is presently routed to this exact window."""

        return (
            self._client.frontmost_pid() == window.pid
            and self._client.key_window_id(window.pid) == window.window_id
        )

    # -- Backend protocol ----------------------------------------------------

    @property
    def viewport(self) -> tuple[int, int]:
        """(width, height) of the captured client-window frame, in pixels."""
        if self._viewport is None:
            self.screenshot()
        assert self._viewport is not None
        return self._viewport

    def _capture_window(self, win: WindowInfo) -> tuple[bytes, int, int]:
        """The target window's pixels; a subclass may add windows it owns."""

        return self._client.capture(win.window_id)

    @timed_span("screenshot")
    def screenshot(self) -> bytes:
        """Return the client window's current pixels as PNG bytes.

        Captures ONLY the target window (``CGWindowListCreateImage`` by id), so
        the frame is exactly the remote display — the coordinate space
        :meth:`click` maps into. Also refreshes the cached scale (captured
        pixels per screen point) and viewport so they can never disagree with
        the frame just returned.

        Raises:
            RemoteDisplayError: If the window is gone or capture returns nothing.
        """
        with self._input_lock:
            # Refresh on every capture: a cached id/bounds is unsafe after the
            # user moves, resizes, zooms, or reopens a remote-display window.
            win = self._resolve_window(refresh=True)
            try:
                png, px_w, px_h = self._capture_window(win)
            except RemoteDisplayError:
                # Retry a transient capture failure once. The lookup stays
                # pinned, so a reopened window fails closed here.
                win = self._resolve_window(refresh=True)
                png, px_w, px_h = self._capture_window(win)
            if not png or px_w <= 0 or px_h <= 0:
                raise RemoteDisplayError("client-window capture returned no pixels")
            # Validate and record the frame's true pixel size.
            w, h = _png_size(png)
            if (w, h) != (int(px_w), int(px_h)):
                raise RemoteDisplayError(
                    f"capture metadata {(px_w, px_h)!r} disagrees with PNG {(w, h)!r}"
                )
            bounds_w, bounds_h = win.bounds[2], win.bounds[3]
            if bounds_w <= 0 or bounds_h <= 0:
                raise RemoteDisplayError(
                    f"client window has invalid bounds {win.bounds!r}"
                )
            scale_x, scale_y = w / bounds_w, h / bounds_h
            # One captured-pixel coordinate must map to one unambiguous screen
            # point. Anisotropic scaling indicates chrome/crop/zoom geometry we
            # have not calibrated; guessing would mis-target clicks.
            if abs(scale_x - scale_y) > max(0.01, 0.01 * max(scale_x, scale_y)):
                raise RemoteDisplayError(
                    "captured frame and client bounds have inconsistent DPI scale "
                    f"({scale_x:.4f}x vs {scale_y:.4f}y); refusing uncalibrated input"
                )
            self._viewport = (w, h)
            if self._remote_frame_contract is not None:
                self._remote_frame_contract.require_geometry(self._viewport)
            self._scale_x, self._scale_y = scale_x, scale_y
            self._scale = scale_x  # compatibility for existing diagnostics
            self._frame_window = win
            self._last_frame_monotonic = time.monotonic()
            self._last_frame_digest = _canonical_rgb_digest(png)
            self._last_comparison_digest = (
                self._remote_frame_contract.comparison_digest(png)
                if self._remote_frame_contract is not None
                else self._last_frame_digest
            )
            self._last_session_identity = self._session_identity_from_frame(png)
            # An ordinary observation is not permission to perform a
            # consequential remote action.  Only acquire_actuation_frame arms
            # the one-shot content lease after focus/readiness are established.
            # If another observation arrives while a lease is armed, preserve
            # that fact as INVALIDATED so the next input cannot silently fall
            # back to the ordinary reversible-input path.
            if self._actuation_lease_state == _LEASE_ARMED:
                self._actuation_lease_state = _LEASE_INVALIDATED
                self._actuation_frame_png = None
            return png

    def acquire_actuation_frame(self) -> bytes:
        """Acquire the exact client window and arm a one-shot content lease.

        The runtime re-resolves the target and record identity on the returned
        frame.  The next input method captures once more under ``_input_lock``
        and refuses before its first input edge if the frame changed.
        """
        with self._input_lock:
            if self._yield_monitor is not None:
                self._yield_monitor.check_or_raise()
            if self._require_input_trust and not self._client.input_trusted():
                raise RemoteDisplayError(
                    "process is not trusted to inject OS input; refusing to "
                    "acquire a remote actuation lease"
                )
            win = self._resolve_window(refresh=True)
            self._client.activate(win.pid)
            time.sleep(self._settle_s)
            win = self._resolve_window(refresh=True)
            if not win.on_screen or not self._window_focus_matches(win):
                raise RemoteDisplayError(
                    "the exact remote-display window is not visible, "
                    "app-frontmost, and keyboard-frontmost; refusing to acquire "
                    "an actuation lease"
                )
            png = self.screenshot()
            assert self._frame_window is not None
            lease = self._frame_window
            current = self._resolve_window(refresh=True)
            if (
                current.window_id != lease.window_id
                or current.pid != lease.pid
                or current.bounds != lease.bounds
                or not current.on_screen
                or not self._window_focus_matches(current)
            ):
                raise RemoteDisplayError(
                    "remote-display window identity, focus, or geometry changed "
                    "while acquiring the actuation frame"
                )
            if self._readiness_probe is not None and not self._readiness_probe(png):
                self._actuation_lease_state = _LEASE_INVALIDATED
                raise RemoteDisplayError(
                    "remote-display readiness probe rejected the fresh actuation "
                    "frame (locked, disconnected, or unexpected session)"
                )
            if (
                self._session_identity_configured
                and self._last_session_identity is None
            ):
                self._actuation_lease_state = _LEASE_INVALIDATED
                raise RemoteDisplayError(
                    "configured remote session identity is unavailable on the "
                    "fresh actuation frame"
                )
            if self._qualification_environment is not None and (
                self._qualification_environment_from_frame(png)
                != self._qualification_environment
            ):
                self._actuation_lease_state = _LEASE_INVALIDATED
                raise RemoteDisplayError(
                    "qualified application, version, environment, or session "
                    "changed on the "
                    "fresh actuation frame"
                )
            self._actuation_lease_state = _LEASE_ARMED
            self._actuation_frame_png = png
            return png

    def arm_remote_frame_contract(
        self, *, protected_regions: tuple[tuple[int, int, int, int], ...]
    ) -> None:
        if self._remote_frame_contract is not None:
            self._remote_frame_contract.arm(protected_regions)

    def reset_fresh_actuation_state(self) -> None:
        """Reset only a typed zero-input content invalidation.

        This clears the stale prepared point but grants no actuation authority.
        The runtime must prepare, acquire, and validate a new lease.
        """

        with self._input_lock:
            if self._actuation_lease_state != _LEASE_INVALIDATED:
                raise RemoteDisplayError(
                    "remote-display fresh-actuation reset requires a typed "
                    "invalidated lease"
                )
            self._actuation_lease_state = _LEASE_NONE
            self._actuation_frame_png = None
            self._prepared_pointer_point = None

    # -- Optional ExecutionContextIdentityBackend --------------------------

    def application_identity(self) -> Optional[str]:
        """Return a PHI-free application marker verified on a fresh frame."""

        return self._verified_marker_identity(
            self._application_marker,
            self._application_marker_probe,
        )

    def application_version_identity(self) -> Optional[str]:
        """Return a PHI-free version marker verified on a fresh frame."""

        return self._verified_marker_identity(
            self._application_version_marker,
            self._application_version_marker_probe,
        )

    def _qualification_environment_from_frame(
        self, png: bytes
    ) -> Optional[tuple[str, str, str, str]]:
        """Verify all qualification environment signals on one exact frame."""

        marker_pairs = (
            (self._application_marker, self._application_marker_probe),
            (
                self._application_version_marker,
                self._application_version_marker_probe,
            ),
            (self._environment_marker, self._environment_marker_probe),
        )
        if any(marker is None or probe is None for marker, probe in marker_pairs):
            return None
        try:
            if not all(bool(probe(png)) for _marker, probe in marker_pairs if probe):
                return None
        except Exception:  # noqa: BLE001 - observer failure is unverifiable
            return None
        session = self._session_identity_from_frame(png)
        if session is None:
            return None
        assert self._application_marker is not None
        assert self._application_version_marker is not None
        assert self._environment_marker is not None
        environment_digest = hashlib.sha256(
            f"remote-display-environment-v1\0{self._environment_marker}".encode("utf-8")
        ).hexdigest()
        return (
            self._application_marker,
            self._application_version_marker,
            session,
            environment_digest,
        )

    def qualification_environment_identity(
        self,
    ) -> Optional[tuple[str, str, str, str]]:
        """Bind app, version, and session from one fresh remote frame."""

        with self._input_lock:
            png = self._fresh_identity_frame()
            if png is None:
                return None
            observed = self._qualification_environment_from_frame(png)
            if observed is None:
                self._invalidate_actuation_lease()
                return None
            self._qualification_environment = observed
            return observed

    def workflow_state_identity(self) -> Optional[str]:
        """Return a PHI-free workflow-state marker verified on a fresh frame."""

        return self._verified_marker_identity(
            self._workflow_state_marker,
            self._workflow_state_marker_probe,
        )

    def session_identity(self) -> Optional[str]:
        """Return only a live, verified 64-hex remote-session digest."""

        if not self._session_identity_configured:
            return None
        with self._input_lock:
            png = self._fresh_identity_frame()
            if png is None:
                return None
            observed = self._session_identity_from_frame(png)
            if self._session_identity_configured and observed is None:
                self._invalidate_actuation_lease()
                return None
            if (
                self._actuation_lease_state == _LEASE_ARMED
                and observed != self._last_session_identity
            ):
                self._invalidate_actuation_lease()
                return None
            return observed

    def prepare_pointer_actuation(self, x: int, y: int) -> None:
        """Position the pointer before the runtime's final resolve/identity pass.

        Remote cursor and hover paint are expected consequences of positioning,
        so they must occur before ``acquire_actuation_frame`` establishes the
        exact-content lease.  This method emits no button edge.  The subsequent
        armed click must use this exact point without moving again.
        """

        with self._input_lock:
            point = (int(x), int(y))
            # If a prior final lease exists (a bounded re-prepare), validate and
            # consume it before intentionally moving the pointer.  With an
            # ordinary observation this still validates focus, geometry, trust,
            # frame age, bounds, and occlusion.
            self._ensure_input_ready(point=point, operation="remote_pointer_prepare")
            sx, sy = self._to_screen(*point)
            self._assert_click_target(sx, sy)
            self._assert_frame_fresh()
            self._client.mouse_move(sx, sy)
            time.sleep(self._settle_s)
            self._wait_for_pointer_settle()
            self._prepared_pointer_point = point

    def hover(self, x: int, y: int) -> None:
        """Rest the pointer on (x, y) with the same checks as a pre-positioned
        click (:meth:`prepare_pointer_actuation`); emits no button edge."""
        self.prepare_pointer_actuation(x, y)

    def wait_for_frame_settle(
        self,
        *,
        max_wait_s: float = DEFAULT_FRAME_SETTLE_MAX_WAIT_S,
        poll_interval_s: float = DEFAULT_FRAME_SETTLE_POLL_S,
        max_mean_delta: float = DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA,
        stable_pairs: int = 1,
        tile_px: int = DEFAULT_FRAME_SETTLE_TILE_PX,
    ) -> FrameSettleResult:
        """Poll consecutive screenshots until progressive codec refinement settles."""
        return wait_for_frame_settle(
            self.screenshot,
            max_wait_s=max_wait_s,
            poll_interval_s=poll_interval_s,
            max_mean_delta=max_mean_delta,
            stable_pairs=stable_pairs,
            tile_px=tile_px,
        )

    def _lease_delivery_point(
        self, point: tuple[int, int]
    ) -> Optional[tuple[int, int]]:
        """Return the hovered point a leased button edge must land on.

        ``point`` may differ from the prepared point by at most
        ``hover_jitter_tolerance_px``.  The jitter only decides whether the
        lease is accepted; the edge is always delivered at the prepared point,
        which is the one that was hovered and whose post-hover frame was
        validated.  Returns ``None`` when the lease does not cover ``point``.
        """
        prepared = self._prepared_pointer_point
        if prepared is None:
            return None
        if not points_within_hover_jitter(
            prepared,
            point,
            max_jitter_px=self._hover_jitter_tolerance_px,
        ):
            return None
        return prepared

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        """Click (or double-click) at captured-pixel coordinates (x, y)."""
        with self._input_lock:
            point = (int(x), int(y))
            if self._actuation_lease_state == _LEASE_ARMED:
                delivered = self._lease_delivery_point(point)
                if delivered is None:
                    self._actuation_lease_state = _LEASE_INVALIDATED
                    self._prepared_pointer_point = None
                    raise RemoteDisplayError(
                        "consequential remote click was not pre-positioned at "
                        "the freshly resolved target; refusing pointer delivery"
                    )
                point = delivered
                # Exact post-hover frame/context validation happens immediately
                # before the first button edge.  No cursor move occurs after
                # this check.
                self._ensure_input_ready(
                    point=point,
                    operation="remote_double_click" if double else "remote_click",
                )
            else:
                # Reversible/direct callers retain the ordinary path.  They do
                # not carry a consequential content lease, but still validate
                # trust, focus, geometry, bounds, occlusion, and freshness.
                self._ensure_input_ready(
                    point=point,
                    operation="remote_double_click" if double else "remote_click",
                )
                sx, sy = self._to_screen(*point)
                self._assert_click_target(sx, sy)
                self._client.mouse_move(sx, sy)
                time.sleep(self._settle_s)
                self._ensure_input_ready(
                    point=point,
                    operation="remote_double_click" if double else "remote_click",
                )
            sx, sy = self._to_screen(*point)
            self._prepared_pointer_point = None
            counts = 2 if double else 1
            for i in range(counts):
                # Activation/focus and the move/settle call above can block.
                # Revalidate immediately before every pointer-down edge.
                self._assert_click_target(sx, sy)
                self._assert_frame_fresh()
                try:
                    self._client.mouse(
                        sx,
                        sy,
                        button="left",
                        down=True,
                        click_count=i + 1,
                    )
                    time.sleep(self._settle_s)
                    self._client.mouse(
                        sx,
                        sy,
                        button="left",
                        down=False,
                        click_count=i + 1,
                    )
                    time.sleep(self._settle_s)
                except Exception as exc:
                    try:
                        self._client.mouse(
                            sx,
                            sy,
                            button="left",
                            down=False,
                            click_count=i + 1,
                        )
                    except Exception:
                        pass
                    raise ActionDeliveryUncertain(
                        operation=("remote_double_click" if double else "remote_click"),
                        native=False,
                        cause_type=type(exc).__name__,
                    ) from exc

    def click_guarded(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
        double: bool = False,
    ) -> ActionDeliveryReceipt:
        """Click through the exact remote-display fresh-frame lease."""

        point = (int(x), int(y))
        with self._input_lock:
            self._require_exact_actuation_frame(expected_frame_sha256, "click")
            # The receipt names the point the edge lands on (the hovered one).
            point = self._lease_delivery_point(point) or point
            self.click(*point, double=double)
        return ActionDeliveryReceipt(
            receipt_id=f"remote-click-{uuid.uuid4().hex}",
            operation="remote_double_click" if double else "remote_click",
            native=False,
            target_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                point,
            ),
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def right_click(self, x: int, y: int) -> None:
        """Right-click through the same exact-frame remote input lease."""

        with self._input_lock:
            point = (int(x), int(y))
            if self._actuation_lease_state == _LEASE_ARMED:
                delivered = self._lease_delivery_point(point)
                if delivered is None:
                    self._actuation_lease_state = _LEASE_INVALIDATED
                    self._prepared_pointer_point = None
                    raise RemoteDisplayError(
                        "consequential remote right click was not pre-positioned "
                        "at the freshly resolved target"
                    )
                point = delivered
                self._ensure_input_ready(point=point, operation="remote_right_click")
            else:
                self._ensure_input_ready(point=point, operation="remote_right_click")
                sx, sy = self._to_screen(*point)
                self._assert_click_target(sx, sy)
                self._client.mouse_move(sx, sy)
                time.sleep(self._settle_s)
                self._ensure_input_ready(point=point, operation="remote_right_click")
            sx, sy = self._to_screen(*point)
            self._prepared_pointer_point = None
            self._assert_click_target(sx, sy)
            self._assert_frame_fresh()
            try:
                self._client.mouse(
                    sx,
                    sy,
                    button="right",
                    down=True,
                    click_count=1,
                )
                self._client.mouse(
                    sx,
                    sy,
                    button="right",
                    down=False,
                    click_count=1,
                )
            except Exception as exc:
                try:
                    self._client.mouse(
                        sx,
                        sy,
                        button="right",
                        down=False,
                        click_count=1,
                    )
                except Exception:
                    pass
                raise ActionDeliveryUncertain(
                    operation="remote_right_click",
                    native=False,
                    cause_type=type(exc).__name__,
                ) from exc
            time.sleep(self._settle_s)

    def right_click_guarded(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
    ) -> ActionDeliveryReceipt:
        """Right-click through the exact remote-display fresh-frame lease."""

        point = (int(x), int(y))
        with self._input_lock:
            self._require_exact_actuation_frame(
                expected_frame_sha256,
                "right click",
            )
            point = self._lease_delivery_point(point) or point
            self.right_click(*point)
        return ActionDeliveryReceipt(
            receipt_id=f"remote-right-click-{uuid.uuid4().hex}",
            operation="remote_right_click",
            native=False,
            target_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                point,
            ),
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def drag(self, x: int, y: int, end_x: int, end_y: int) -> None:
        """Drag between two points resolved on one fresh remote frame."""

        with self._input_lock:
            start = (int(x), int(y))
            end = (int(end_x), int(end_y))
            if self._actuation_lease_state == _LEASE_ARMED:
                delivered = self._lease_delivery_point(start)
                if delivered is None:
                    self._actuation_lease_state = _LEASE_INVALIDATED
                    self._prepared_pointer_point = None
                    raise RemoteDisplayError(
                        "consequential remote drag was not pre-positioned at "
                        "the freshly resolved source"
                    )
                start = delivered
                self._ensure_input_ready(point=start, operation="remote_drag")
            else:
                self._ensure_input_ready(point=start, operation="remote_drag")
                start_sx, start_sy = self._to_screen(*start)
                self._assert_click_target(start_sx, start_sy)
                self._client.mouse_move(start_sx, start_sy)
                time.sleep(self._settle_s)
                self._ensure_input_ready(point=start, operation="remote_drag")
            assert self._viewport is not None
            if not (
                0 <= end[0] < self._viewport[0] and 0 <= end[1] < self._viewport[1]
            ):
                raise RemoteDisplayError(
                    f"drag destination {end!r} is outside captured frame "
                    f"{self._viewport!r}"
                )
            start_sx, start_sy = self._to_screen(*start)
            end_sx, end_sy = self._to_screen(*end)
            self._assert_click_target(start_sx, start_sy)
            self._assert_click_target(end_sx, end_sy)
            self._assert_frame_fresh()
            self._prepared_pointer_point = None
            down_attempted = False
            try:
                down_attempted = True
                self._client.mouse(
                    start_sx,
                    start_sy,
                    button="left",
                    down=True,
                    click_count=1,
                )
                self._client.mouse_move(end_sx, end_sy)
            except Exception as exc:
                if down_attempted:
                    raise ActionDeliveryUncertain(
                        operation="remote_drag",
                        native=False,
                        cause_type=type(exc).__name__,
                    ) from exc
            finally:
                if down_attempted:
                    try:
                        self._client.mouse(
                            end_sx,
                            end_sy,
                            button="left",
                            down=False,
                            click_count=1,
                        )
                    except Exception as exc:
                        raise ActionDeliveryUncertain(
                            operation="remote_drag",
                            native=False,
                            cause_type=type(exc).__name__,
                        ) from exc
            time.sleep(self._settle_s)

    def drag_guarded(
        self,
        x: int,
        y: int,
        end_x: int,
        end_y: int,
        *,
        expected_frame_sha256: str,
    ) -> ActionDeliveryReceipt:
        """Drag through the exact remote-display fresh-frame lease."""

        start = (int(x), int(y))
        end = (int(end_x), int(end_y))
        with self._input_lock:
            self._require_exact_actuation_frame(expected_frame_sha256, "drag")
            start = self._lease_delivery_point(start) or start
            self.drag(*start, *end)
        return ActionDeliveryReceipt(
            receipt_id=f"remote-drag-{uuid.uuid4().hex}",
            operation="remote_drag",
            native=False,
            target_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                start,
            ),
            destination_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                end,
            ),
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def verify_active_window_focus(self) -> bool:
        """Return True iff the bound remote-display window currently holds active focus."""
        try:
            win = self._resolve_window(refresh=True)
        except RemoteDisplayError:
            return False
        if not win.on_screen:
            return False
        return self._window_focus_matches(win)

    def paste_and_verify(
        self,
        text: str,
        *,
        clipboard: Any = None,
        paste_chord: str = "ControlOrMeta+v",
        select_all_chord: str = "ControlOrMeta+a",
        copy_chord: str = "ControlOrMeta+c",
        verify_mode: str = "select_all_copy",
        ocr_reader: Any = None,
        region: Optional[tuple[int, int, int, int]] = None,
        settle_s: float = 0.0,
    ) -> Any:
        """Paste ``text`` via the host clipboard, verify exact landing, and scrub."""
        from openadapt_flow.backends.clipboard_paste import paste_and_verify

        return paste_and_verify(
            self,
            text,
            clipboard=clipboard,
            paste_chord=paste_chord,
            select_all_chord=select_all_chord,
            copy_chord=copy_chord,
            verify_mode=verify_mode,
            ocr_reader=ocr_reader,
            region=region,
            settle_s=settle_s,
        )

    def type_text(self, text: str) -> None:
        """Type ``text`` into the focused control (hardware-like key codes)."""
        if not text:
            return
        with self._input_lock:
            self._ensure_input_ready(operation="remote_type_text")
            try:
                self._client.type_chars(text)
            except RemoteInputRefused:
                raise
            except Exception as exc:
                raise ActionDeliveryUncertain(
                    operation="remote_type_text",
                    native=False,
                    cause_type=type(exc).__name__,
                ) from exc

    def press(self, key: str) -> None:
        """Press a key or chord, e.g. ``'Enter'`` or ``'ControlOrMeta+a'``.

        Modifiers are pressed (flags applied to the key events), the final key
        is pressed and released, then modifiers are released. Every key-up is
        best-effort in a ``finally`` so a failure can never leave a modifier
        latched (a stuck Ctrl silently corrupts the next input — a wrong action).
        """
        mods, final = _split_chord(key)
        with self._input_lock:
            self._ensure_input_ready(operation="remote_press")
            # A bare printable key with no modifiers: type it as a character.
            if len(final) == 1 and not mods:
                try:
                    self._client.type_chars(final)
                except RemoteInputRefused:
                    raise
                except Exception as exc:
                    raise ActionDeliveryUncertain(
                        operation="remote_press",
                        native=False,
                        cause_type=type(exc).__name__,
                    ) from exc
                return
            # Named key, or a modified key: the CLIENT owns the keycode
            # namespace (macOS virtual key codes vs Windows VKs), so key
            # resolution is delegated to it; an unmapped token halts loudly.
            resolved = self._client.resolve_key(final)
            if resolved is None:
                raise RemoteDisplayError(f"no key mapping for {final!r} in {key!r}")
            code, shift = resolved
            flags = list(mods) + (["shift"] if shift else [])
            dispatch_error: Optional[Exception] = None
            release_error: Optional[Exception] = None
            try:
                self._client.key(code, down=True, flags=flags)
            except RemoteInputRefused:
                raise
            except Exception as exc:  # noqa: BLE001 - host input boundary
                dispatch_error = exc
            try:
                self._client.key(code, down=False, flags=flags)
            except Exception as exc:  # noqa: BLE001 - best-effort release
                release_error = exc
            failure = dispatch_error or release_error
            if failure is not None:
                raise ActionDeliveryUncertain(
                    operation="remote_press",
                    native=False,
                    cause_type=type(failure).__name__,
                ) from failure

    def scroll(self, dx: int, dy: int) -> None:
        """Dispatch a wheel gesture by ``(dx, dy)`` pixels."""
        if dx == 0 and dy == 0:
            return
        with self._input_lock:
            self._ensure_input_ready(operation="remote_scroll")
            try:
                self._client.scroll(int(dx), int(dy))
            except RemoteInputRefused:
                raise
            except Exception as exc:
                raise ActionDeliveryUncertain(
                    operation="remote_scroll",
                    native=False,
                    cause_type=type(exc).__name__,
                ) from exc

    # -- internals -----------------------------------------------------------

    def _wait_for_pointer_settle(self) -> None:
        """Require exact consecutive frames after remote pointer positioning.

        RDP/Citrix/noVNC clients can return from a host pointer move before its
        hover/cursor update reaches the remote framebuffer.  Sampling one frame
        after a fixed sleep can therefore arm a lease on the old pixels and
        invalidate it moments later.  This gate waits for consecutive,
        byte-decoded RGB-identical frames outside any reviewed volatile regions.
        The contract applies only to derived comparisons. It never changes the
        exact raw frame evidence or learns regions from ordinary runs.
        """

        deadline = time.monotonic() + self._pointer_settle_timeout_s
        previous_digest: Optional[bytes] = None
        stable_frames = 0
        poll_s = max(0.01, self._settle_s)
        while time.monotonic() < deadline:
            self.screenshot()
            digest = self._last_comparison_digest
            if digest is not None and digest == previous_digest:
                stable_frames += 1
            else:
                previous_digest = digest
                stable_frames = 1
            if stable_frames >= self._pointer_settle_stable_frames:
                return
            time.sleep(poll_s)
        raise RemoteDisplayError(
            "remote-display pixels did not settle after pointer positioning; "
            "refusing to acquire a consequential actuation frame"
        )

    def _ensure_input_ready(
        self,
        *,
        point: Optional[tuple[int, int]] = None,
        consume_actuation_lease: bool = True,
        operation: str = "remote_input",
    ) -> None:
        """Fail LOUD if input can't actually be delivered; else focus the app.

        A silently-dropped synthetic event (Accessibility not granted) would let
        a no-op look like a completed click/keystroke — the silent wrong action
        this project refuses. So refuse to act at all when untrusted.
        """
        if self._yield_monitor is not None:
            self._yield_monitor.check_or_raise()
        if self._require_input_trust and not self._client.input_trusted():
            raise RemoteDisplayError(
                "process is not trusted to inject OS input, so input would be "
                "silently dropped. macOS: " + _mac_control_remedy() + " "
                "Windows: the target window belongs to an elevated (or "
                "unknown-elevation) process and UIPI would discard our input "
                "— run the driver elevated. Refusing to emit an input that "
                "cannot be delivered (a dropped click must never look like "
                "success)."
            )
        if point is not None and self._last_frame_monotonic is None:
            raise RemoteDisplayError(
                "no captured frame lease for coordinate input; capture and resolve "
                "the target before clicking"
            )
        if self._activate_before_input:
            win = self._resolve_window(refresh=True)
            self._client.activate(win.pid)
            time.sleep(self._settle_s)
        current = self._resolve_window(refresh=True)
        if not current.on_screen or not self._window_focus_matches(current):
            raise RemoteDisplayError(
                "the exact remote-display window is not visible, app-frontmost, "
                "and keyboard-frontmost after activation; refusing input"
            )
        if self._last_frame_monotonic is None:
            # Establish a frame lease for direct Backend callers. Once a lease
            # exists, staleness fails closed so pixel coordinates are never
            # silently refreshed without resolver involvement.
            self.screenshot()
            current = self._resolve_window(refresh=True)
        assert self._last_frame_monotonic is not None
        self._assert_frame_fresh()
        assert self._frame_window is not None
        lease = self._frame_window
        if (
            current.window_id != lease.window_id
            or current.pid != lease.pid
            or current.bounds != lease.bounds
        ):
            raise RemoteDisplayError(
                "remote-display window identity or geometry changed since capture; "
                "capture and re-resolve before input"
            )
        assert self._viewport is not None
        if point is not None:
            x, y = point
            if not (0 <= x < self._viewport[0] and 0 <= y < self._viewport[1]):
                raise RemoteDisplayError(
                    f"input point {(x, y)!r} is outside captured frame "
                    f"{self._viewport!r}"
                )
        if self._actuation_lease_state == _LEASE_INVALIDATED:
            raise RemoteDisplayError(
                "remote-display actuation lease was invalidated by another "
                "observation; refusing input and requiring a fresh lease"
            )
        if (
            self._readiness_probe is not None
            or self._actuation_lease_state == _LEASE_ARMED
            or self._session_identity_configured
            or self._qualification_environment is not None
        ):
            # Check current pixels without replacing the resolver's coordinate
            # lease. This detects a lock/disconnect or content change after the
            # runtime re-resolved the fresh actuation frame.
            png, px_w, px_h = self._capture_window(current)
            if _png_size(png) != self._viewport or (px_w, px_h) != self._viewport:
                self._actuation_lease_state = _LEASE_INVALIDATED
                raise RemoteDisplayError(
                    "remote-display dimensions changed during readiness check; "
                    "capture and re-resolve before input"
                )
            if self._readiness_probe is not None and not self._readiness_probe(png):
                self._actuation_lease_state = _LEASE_INVALIDATED
                raise RemoteDisplayError(
                    "remote-display readiness probe rejected the current frame "
                    "(locked, disconnected, or unexpected session); refusing input"
                )
            current_session_identity = self._session_identity_from_frame(png)
            if self._session_identity_configured and (
                current_session_identity is None
                or current_session_identity != self._last_session_identity
            ):
                self._invalidate_actuation_lease()
                raise RemoteDisplayError(
                    "remote session identity changed or became unverifiable "
                    "after capture; refusing input"
                )
            if self._qualification_environment is not None and (
                self._qualification_environment_from_frame(png)
                != self._qualification_environment
            ):
                self._invalidate_actuation_lease()
                raise RemoteDisplayError(
                    "qualified application, version, environment, or session "
                    "changed after "
                    "target resolution; refusing input"
                )
            if self._actuation_lease_state == _LEASE_ARMED:
                # Consume once before the first input edge.  A double click or
                # multi-character type is one gesture and must not invalidate
                # itself after its first state-changing edge.
                raw_digest = _canonical_rgb_digest(png)
                digest = (
                    self._remote_frame_contract.comparison_digest(png)
                    if self._remote_frame_contract is not None
                    else raw_digest
                )
                if (
                    self._last_comparison_digest is None
                    or digest != self._last_comparison_digest
                ):
                    changed_pixel_count, changed_bbox = self._frame_difference(
                        self._actuation_frame_png,
                        png,
                    )
                    self._actuation_lease_state = _LEASE_INVALIDATED
                    self._actuation_frame_png = None
                    raise _RemoteDisplayFreshActuationRequired(
                        operation=operation,
                        changed_pixel_count=changed_pixel_count,
                        changed_bbox=changed_bbox,
                        frame_size=self._viewport,
                    )
                if consume_actuation_lease:
                    self._actuation_lease_state = _LEASE_NONE
                    self._actuation_frame_png = None
        # Activation, window resolution, capture and readiness/OCR may all
        # block. Re-resolve the exact window/key identity and age again at the
        # last common point before input.
        post = self._resolve_window(refresh=True)
        if (
            not post.on_screen
            or not self._window_focus_matches(post)
            or post.window_id != lease.window_id
            or post.pid != lease.pid
            or post.bounds != lease.bounds
        ):
            raise RemoteDisplayError(
                "remote-display window identity, key-window state, or geometry "
                "changed during readiness validation; refusing input"
            )
        if self._qualification_input_guard is not None:
            self._qualification_input_guard()
        self._assert_frame_fresh()

    def set_qualification_input_guard(
        self, guard: Optional[Callable[[], None]]
    ) -> None:
        """Install or clear the run-scoped qualification input guard."""

        self._qualification_input_guard = guard

    @property
    def _session_identity_configured(self) -> bool:
        return (
            self._session_marker is not None
            or self._session_identity_observer is not None
        )

    def _invalidate_actuation_lease(self) -> None:
        if self._actuation_lease_state == _LEASE_ARMED:
            self._actuation_lease_state = _LEASE_INVALIDATED
        self._actuation_frame_png = None

    @staticmethod
    def _frame_difference(
        expected_png: Optional[bytes], observed_png: bytes
    ) -> tuple[int, tuple[int, int, int, int]]:
        """Return exact, payload-free diff geometry for a rejected frame."""

        if expected_png is None:
            raise RemoteDisplayError(
                "armed remote-display lease has no retained actuation frame"
            )
        expected = Image.open(io.BytesIO(expected_png)).convert("RGB")
        observed = Image.open(io.BytesIO(observed_png)).convert("RGB")
        if expected.size != observed.size:
            raise RemoteDisplayError(
                "remote-display diff frames have inconsistent dimensions"
            )
        difference = ImageChops.difference(expected, observed)
        raw_bbox = difference.getbbox()
        if raw_bbox is None:
            raise RemoteDisplayError(
                "remote-display frame digest changed without a pixel difference"
            )
        x1, y1, x2, y2 = raw_bbox
        red, green, blue = difference.split()
        changed_mask = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        changed_pixel_count = sum(changed_mask.histogram()[1:])
        return changed_pixel_count, (x1, y1, x2 - x1, y2 - y1)

    def _require_exact_actuation_frame(
        self,
        expected_frame_sha256: str,
        operation: str,
    ) -> None:
        """Refuse a guarded pointer action without its exact PNG lease."""

        leased_png = self._actuation_frame_png
        if (
            self._actuation_lease_state != _LEASE_ARMED
            or leased_png is None
            or hashlib.sha256(leased_png).hexdigest() != expected_frame_sha256
        ):
            self._invalidate_actuation_lease()
            raise StructuralResolutionRefused(
                f"remote-display {operation} lacks its exact fresh-frame lease"
            )

    def _fresh_identity_frame(self) -> Optional[bytes]:
        """Passively capture one bounded frame without replacing a valid lease.

        Context-identity checks run after the runtime has acquired the exact
        pre-actuation frame. A normal ``screenshot()`` would invalidate that
        lease even when the pixels are unchanged. This observer instead
        captures the same exact window under the shared lock, preserves an
        armed lease only when window identity, geometry, dimensions, readiness,
        and canonical pixels still match, and otherwise invalidates it.
        """

        if self._actuation_lease_state == _LEASE_INVALIDATED:
            return None
        try:
            current = self._resolve_window(refresh=True)
            png, px_w, px_h = self._capture_window(current)
            size = _png_size(png)
            if size != (int(px_w), int(px_h)):
                self._invalidate_actuation_lease()
                return None
            if self._readiness_probe is not None and not self._readiness_probe(png):
                self._invalidate_actuation_lease()
                return None
            if self._actuation_lease_state == _LEASE_ARMED:
                lease = self._frame_window
                if (
                    lease is None
                    or current.window_id != lease.window_id
                    or current.pid != lease.pid
                    or current.bounds != lease.bounds
                    or not current.on_screen
                    or self._viewport != size
                    or self._last_frame_digest is None
                    or _canonical_rgb_digest(png) != self._last_frame_digest
                ):
                    self._invalidate_actuation_lease()
                    return None
            return png
        except Exception:  # noqa: BLE001 - observer failure is unverifiable
            self._invalidate_actuation_lease()
            return None

    def _verified_marker_identity(
        self,
        marker: Optional[str],
        probe: Optional[Callable[[bytes], bool]],
    ) -> Optional[str]:
        if marker is None or probe is None:
            return None
        with self._input_lock:
            png = self._fresh_identity_frame()
            if png is None:
                return None
            try:
                verified = bool(probe(png))
            except Exception:  # noqa: BLE001 - observer failure is unverifiable
                verified = False
            if not verified:
                self._invalidate_actuation_lease()
                return None
            return marker

    def _session_identity_from_frame(self, png: bytes) -> Optional[str]:
        if self._session_identity_observer is not None:
            try:
                return _valid_session_digest(self._session_identity_observer())
            except Exception:  # noqa: BLE001 - observer failure is unverifiable
                return None
        if self._session_marker is None or self._session_marker_probe is None:
            return None
        try:
            if not self._session_marker_probe(png):
                return None
        except Exception:  # noqa: BLE001 - observer failure is unverifiable
            return None
        return _session_marker_digest(self._session_marker)

    def _assert_frame_fresh(self) -> None:
        if self._last_frame_monotonic is None:
            raise RemoteDisplayError("no captured frame lease")
        age = time.monotonic() - self._last_frame_monotonic
        if age > self._max_frame_age_s:
            raise RemoteDisplayError(
                f"remote-display frame is stale ({age:.3f}s > "
                f"{self._max_frame_age_s:.3f}s); halting intentionally so the "
                "runtime can capture, re-resolve, and re-check identity"
            )

    def _assert_click_target(self, sx: float, sy: float) -> None:
        assert self._frame_window is not None
        hit = self._client.window_at_point(sx, sy)
        if hit != self._frame_window.window_id:
            raise RemoteDisplayError(
                f"screen point {(sx, sy)!r} is covered by window {hit!r}, not "
                f"the leased remote-display window {self._frame_window.window_id}; "
                "refusing a click that could hit an occluder"
            )

    def _to_screen(self, px: int, py: int) -> tuple[float, float]:
        """Map a captured-pixel point to a screen point (for CGEvent)."""
        if self._frame_window is None or self._viewport is None:
            raise RemoteDisplayError("no captured frame lease; capture before input")
        win = self._frame_window
        ox, oy = win.bounds[0], win.bounds[1]
        return (ox + px / self._scale_x, oy + py / self._scale_y)


# =============================================================================
# Real macOS client (Quartz / AppKit). Imported lazily so this module loads on
# any platform / in CI without pyobjc.
# =============================================================================

#: The pyobjc framework modules the native macOS client imports. The
#: ``[macos]`` extra installs all three.
MACOS_PYOBJC_MODULES: tuple[str, ...] = ("Quartz", "ApplicationServices", "AppKit")


class MacOSDependencyMissing(RemoteDisplayError):
    """pyobjc, which the native macOS client needs, can't be imported.

    This is a setup problem, kept apart from a denied Screen Recording or
    Accessibility permission so the message points at the install command
    instead of System Settings.
    """


def _pyobjc_missing_message(missing: list[str]) -> str:
    return (
        "The native macOS backend needs pyobjc, but Python can't import "
        f"{', '.join(missing)}. Install it with: python -m pip install "
        "'openadapt-flow[macos]' (if you use the OpenAdapt launcher: "
        "python -m pip install 'openadapt[macos]'), then run the command again."
    )


def _load_pyobjc_module(name: str) -> Any:
    """Load only a declared native framework, preserving raw ImportError."""
    if name == "Quartz":
        import Quartz

        return Quartz
    if name == "ApplicationServices":
        import ApplicationServices

        return ApplicationServices
    if name == "AppKit":
        import AppKit

        return AppKit
    raise ValueError("unknown macOS framework module")


def _pyobjc_module(name: str) -> Any:
    """Import one pyobjc framework module, naming the extra when it's absent."""
    try:
        return _load_pyobjc_module(name)
    except ImportError as exc:
        raise MacOSDependencyMissing(_pyobjc_missing_message([name])) from exc


def require_pyobjc() -> None:
    """Refuse up front when any pyobjc framework module can't be imported."""
    missing: list[str] = []
    for name in MACOS_PYOBJC_MODULES:
        try:
            _load_pyobjc_module(name)
        except ImportError:
            missing.append(name)
    if missing:
        raise MacOSDependencyMissing(_pyobjc_missing_message(missing))


def _hit_test_pid(x: float, y: float) -> Optional[int]:
    """The process the system's accessibility hit test says a click at a
    screen point goes to, or None when it can't tell."""
    try:
        from ApplicationServices import (
            AXUIElementCopyElementAtPosition,
            AXUIElementCreateSystemWide,
            AXUIElementGetPid,
        )

        error, element = AXUIElementCopyElementAtPosition(
            AXUIElementCreateSystemWide(), float(x), float(y), None
        )
        if error != 0 or element is None:
            return None
        pid_error, pid = AXUIElementGetPid(element, None)
        if pid_error != 0 or not pid:
            return None
        return int(pid)
    except Exception:  # noqa: BLE001 - no answer; the caller fails closed
        return None


def _mac_control_remedy() -> str:
    from openadapt_flow.macos_permissions import control_permission_guidance

    return control_permission_guidance()["instructions"]


class MacWindowClient:
    """Live :class:`WindowClient` over Quartz (capture/input) + AppKit (activate).

    Every macOS binding is imported inside the method that uses it, so importing
    this class costs nothing and CI (Linux) can import the module to unit-test
    :class:`RemoteDisplayBackend` against a fake client.
    """

    # A missing pyobjc raises MacOSDependencyMissing from the trust checks
    # below. Only a failure of the permission API itself reads as untrusted,
    # so a missing install never sends the user to System Settings.

    def input_trusted(self) -> bool:
        services = _pyobjc_module("ApplicationServices")
        try:
            return bool(services.AXIsProcessTrusted())
        except Exception:  # noqa: BLE001 - an API failure == untrusted
            return False

    def resolve_key(self, token: str) -> Optional[tuple[int, bool]]:
        """macOS virtual key code for a named-key/character chord token."""
        return resolve_mac_key(token)

    def capture_trusted(self) -> bool:
        """Whether this process may capture other applications' windows."""
        Quartz = _pyobjc_module("Quartz")
        try:
            preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            # Screen Recording consent did not exist before macOS 10.15. When
            # the preflight API is absent, window capture itself remains the
            # authoritative check performed by ``capture``.
            return True if preflight is None else bool(preflight())
        except Exception:  # noqa: BLE001 - absence cannot be treated as consent
            return False

    def request_capture_access(self) -> bool:
        """Ask macOS to show its Screen Recording consent prompt."""
        Quartz = _pyobjc_module("Quartz")
        try:
            request = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
            return True if request is None else bool(request())
        except Exception:  # noqa: BLE001
            return False

    def request_input_access(self) -> bool:
        """Request legacy consent; newer macOS requires manual Settings setup."""
        from openadapt_flow.macos_permissions import control_permission_guidance

        if control_permission_guidance()["setup_mode"] != "legacy":
            return self.input_trusted()
        services = _pyobjc_module("ApplicationServices")
        try:
            return bool(
                services.AXIsProcessTrustedWithOptions(
                    {services.kAXTrustedCheckOptionPrompt: True}
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def find_windows(self, owner: str, title: Optional[str]) -> list[WindowInfo]:
        """Return every exact owner/title match, front to back.

        Both the native macOS and remote-display backends perform their own
        uniqueness gate. Exact case-insensitive matching here keeps a broad
        substring from silently expanding the candidate set between capture
        and input while still tolerating harmless case variation.
        """
        import Quartz

        owner_l = owner.casefold()
        title_l = title.casefold() if title is not None else None
        # kCGWindowListOptionAll (not OnScreenOnly): a remote-display client is
        # sometimes momentarily HIDDEN (Cmd+H / focus loss) — we still need its
        # pid to un-hide + foreground it, and CGWindowListCreateImage can capture
        # a de-fronted window. on_screen is recorded so a caller can foreground.
        opts = Quartz.kCGWindowListOptionAll
        wins = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
        matches: list[WindowInfo] = []
        for w in wins or []:
            actual_owner = str(w.get("kCGWindowOwnerName", "") or "")
            name = str(w.get("kCGWindowName", "") or "")
            if actual_owner.casefold() != owner_l:
                continue
            if title_l is not None and name.casefold() != title_l:
                continue
            if int(w.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            b = w.get("kCGWindowBounds", {}) or {}
            bounds = (
                float(b.get("X", 0.0)),
                float(b.get("Y", 0.0)),
                float(b.get("Width", 0.0)),
                float(b.get("Height", 0.0)),
            )
            window_id = int(w.get("kCGWindowNumber", 0) or 0)
            pid = int(w.get("kCGWindowOwnerPID", 0) or 0)
            if window_id <= 0 or pid <= 0 or bounds[2] <= 0 or bounds[3] <= 0:
                continue
            matches.append(
                WindowInfo(
                    window_id=window_id,
                    owner=actual_owner,
                    title=name,
                    pid=pid,
                    bounds=bounds,
                    on_screen=bool(w.get("kCGWindowIsOnscreen", False)),
                )
            )
        return matches

    def find_pinned_window(self, owner: str, window_id: int) -> list[WindowInfo]:
        """Return the one window with ``window_id``, whatever its title now is."""
        return [
            window
            for window in self.find_windows(owner, None)
            if window.window_id == window_id
        ]

    def find_window(self, owner: str, title: Optional[str]) -> Optional[WindowInfo]:
        """Compatibility helper over the exact, ambiguity-visible candidate API."""
        best: Optional[WindowInfo] = None
        best_area = -1.0
        for window in self.find_windows(owner, title):
            area = window.bounds[2] * window.bounds[3]
            if area > best_area:
                best_area = area
                best = window
        return best

    def key_window_id(self, pid: int) -> Optional[int]:
        """Best public window-server proxy for an app's keyboard/key window.

        CoreGraphics returns on-screen windows front-to-back. The first normal
        layer window owned by the frontmost app is the only window we admit for
        keyboard input; multiple same-process windows therefore cannot be
        confused by merely checking the PID.
        """
        import Quartz

        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
        )
        for w in wins or []:
            if int(w.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            if int(w.get("kCGWindowOwnerPID", 0) or 0) != int(pid):
                continue
            return int(w.get("kCGWindowNumber", 0) or 0) or None
        return None

    def window_at_point(self, x: float, y: float) -> Optional[int]:
        """Return the topmost visible window accepting a screen point."""
        return self.window_id_at_point(x, y)

    def frontmost_window_id(self) -> Optional[int]:
        """ID of the topmost on-screen normal window, or None if unknown."""
        try:
            import Quartz

            opts = (
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements
            )
            wins = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
            for window in wins or []:
                if int(window.get("kCGWindowLayer", 0) or 0) != 0:
                    continue
                window_id = int(window.get("kCGWindowNumber", 0) or 0)
                if window_id > 0:
                    return window_id
        except Exception:  # noqa: BLE001
            return None
        return None

    def window_id_at_point(self, x: float, y: float) -> Optional[int]:
        """The visible window a click at a screen point goes to, any layer.

        The frontmost window containing the point, except one the system's
        own hit test passes through: on macOS 15 the Dock (and Notification
        Center while a banner shows) owns a full-screen window above every
        app, and a click outside the Dock or the banner goes to the window
        under it. When the accessibility hit test names the process that
        gets the click, the frontmost window of that process at the point is
        the answer; a window of another process in front of it is skipped
        only then. When the hit test can't answer, or names a process with no
        window at the point, the frontmost window is returned, so an unknown
        cover still refuses the input.
        """
        try:
            import Quartz

            opts = (
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements
            )
            wins = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
            hit_pid = _hit_test_pid(x, y)
            first: Optional[int] = None
            for window in wins or []:
                bounds = window.get("kCGWindowBounds", {}) or {}
                left = float(bounds.get("X", 0.0))
                top = float(bounds.get("Y", 0.0))
                width = float(bounds.get("Width", 0.0))
                height = float(bounds.get("Height", 0.0))
                if width <= 0 or height <= 0:
                    continue
                if left <= x < left + width and top <= y < top + height:
                    window_id = int(window.get("kCGWindowNumber", 0) or 0)
                    if window_id <= 0:
                        return None
                    if first is None:
                        first = window_id
                    if hit_pid is None or (
                        int(window.get("kCGWindowOwnerPID", 0) or 0) == hit_pid
                    ):
                        return window_id
            return first
        except Exception:  # noqa: BLE001 - unknown point target fails closed
            return None

    def raise_window(self, window: WindowInfo) -> bool:
        """Raise one exact native window within its owning application.

        App activation alone does not select a document when macOS restores
        several windows into one process. Match the already-unique
        CoreGraphics target by its exact AX title, or by one explicitly allowed
        Chrome application-name suffix, require one AX candidate, and perform
        ``AXRaise``. The native backend independently re-checks the exact
        CoreGraphics window id afterward, so a stale title or failed AX mapping
        remains a fail-closed refusal.
        """
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                AXUIElementPerformAction,
                AXUIElementSetAttributeValue,
                kAXFocusedAttribute,
                kAXFocusedWindowAttribute,
                kAXMainAttribute,
                kAXRaiseAction,
                kAXTitleAttribute,
                kAXWindowsAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if error != 0 or ax_windows is None:
                return False
            matches = []
            for candidate in ax_windows:
                title_error, title = AXUIElementCopyAttributeValue(
                    candidate, kAXTitleAttribute, None
                )
                if title_error == 0 and _macos_ax_title_matches(window, title):
                    matches.append(candidate)
            if len(matches) != 1:
                return False
            target = matches[0]
            # AXRaise alone changes visual stacking but need not make the
            # document the app's key/main window. Request all three states;
            # unsupported attributes remain harmless because the native
            # backend independently requires the exact topmost CoreGraphics
            # id. Physical/global input additionally requires active app PID;
            # exact-element AX text does not route through that global stream.
            for element, attribute, value in (
                (app, kAXFocusedWindowAttribute, target),
                (target, kAXMainAttribute, True),
                (target, kAXFocusedAttribute, True),
            ):
                try:
                    AXUIElementSetAttributeValue(element, attribute, value)
                except Exception:  # noqa: BLE001 - final foreground gate decides
                    pass
            if AXUIElementPerformAction(target, kAXRaiseAction) != 0:
                return False
            focused_error, focused_window = AXUIElementCopyAttributeValue(
                app, kAXFocusedWindowAttribute, None
            )
            main_error, is_main = AXUIElementCopyAttributeValue(
                target, kAXMainAttribute, None
            )
            return (
                focused_error == 0
                and focused_window == target
                and main_error == 0
                and bool(is_main)
            )
        except Exception:  # noqa: BLE001 - caller verifies exact topmost id
            return False

    @staticmethod
    def _focused_element_for_window(window: WindowInfo) -> Any:
        """Return the exact window's focused AX element, or ``None``.

        The returned value is an opaque, process-local AX object.  It is never
        serialized or logged: the native backend retains it only across the
        final identity check so delivery can prove that focus did not move to
        another control whose pixels happen to be indistinguishable.
        """
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                kAXFocusedUIElementAttribute,
                kAXFocusedWindowAttribute,
                kAXMainAttribute,
                kAXTitleAttribute,
                kAXWindowsAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            windows_error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if windows_error != 0 or ax_windows is None:
                return None
            matching_windows = []
            for candidate in ax_windows:
                title_error, title = AXUIElementCopyAttributeValue(
                    candidate, kAXTitleAttribute, None
                )
                if title_error == 0 and _macos_ax_title_matches(window, title):
                    matching_windows.append(candidate)
            if len(matching_windows) != 1:
                return None
            target = matching_windows[0]

            focused_window_error, focused_window = AXUIElementCopyAttributeValue(
                app, kAXFocusedWindowAttribute, None
            )
            main_error, is_main = AXUIElementCopyAttributeValue(
                target, kAXMainAttribute, None
            )
            if (
                focused_window_error != 0
                or focused_window != target
                or main_error != 0
                or not bool(is_main)
            ):
                return None

            focused_error, focused = AXUIElementCopyAttributeValue(
                app, kAXFocusedUIElementAttribute, None
            )
            if focused_error != 0 or focused is None:
                return None
            top_level = _ax_top_level(focused)
            if top_level is None or top_level != target:
                return None
            top_title_error, top_title = AXUIElementCopyAttributeValue(
                top_level, kAXTitleAttribute, None
            )
            if top_title_error != 0 or not _macos_ax_title_matches(window, top_title):
                return None
            return focused
        except Exception:  # noqa: BLE001 - unknown AX focus fails closed
            return None

    def focused_element_token(self, window: WindowInfo) -> Any:
        """Opaque token for the exact live AX focus, never customer content."""
        return self._focused_element_for_window(window)

    def focused_element_token_at_point(
        self,
        window: WindowInfo,
        x: float,
        y: float,
    ) -> Any:
        """Return focus only when the hit-tested control is that same control."""
        focused = self._focused_element_for_window(window)
        if focused is None:
            return None
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCopyElementAtPosition,
                AXUIElementCreateApplication,
                kAXParentAttribute,
                kAXTitleAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            hit_error, hit = AXUIElementCopyElementAtPosition(
                app,
                float(x),
                float(y),
                None,
            )
            if hit_error != 0 or hit is None:
                return None
            top_level = _ax_top_level(hit)
            if top_level is None:
                return None
            title_error, title = AXUIElementCopyAttributeValue(
                top_level,
                kAXTitleAttribute,
                None,
            )
            if title_error != 0 or not _macos_ax_title_matches(window, title):
                return None

            # A hit test may return an internal text child while AX focus is on
            # its editable parent (or vice versa). Admit only that direct
            # ancestry relationship; never accept merely sharing the same
            # top-level window, which would confuse sibling fields.
            def _lineage(element: Any) -> list[Any]:
                lineage = [element]
                current = element
                for _ in range(6):
                    parent_error, parent = AXUIElementCopyAttributeValue(
                        current,
                        kAXParentAttribute,
                        None,
                    )
                    if parent_error != 0 or parent is None or parent == top_level:
                        break
                    lineage.append(parent)
                    current = parent
                return lineage

            hit_lineage = _lineage(hit)
            focused_lineage = _lineage(focused)
            if not any(
                hit_node == focused_node
                for hit_node in hit_lineage
                for focused_node in focused_lineage
            ):
                return None
            return focused
        except Exception:  # noqa: BLE001 - unknown hit/focus relation refuses
            return None

    def focused_element_matches(self, window: WindowInfo, expected: Any) -> bool:
        """Whether the exact same AX object remains focused in ``window``."""
        if expected is None:
            return False
        current = self._focused_element_for_window(window)
        return current is not None and current == expected

    def replace_selected_text_guarded(
        self,
        window: WindowInfo,
        text: str,
        *,
        expected_focused_element: Any,
    ) -> bool:
        """Write only to the AX element retained from final revalidation.

        The current focused object must equal the opaque retained object.  The
        setter is then addressed to that object itself, so a subsequent focus
        switch cannot redirect the write to a different control.
        """
        try:
            focused = self._focused_element_for_window(window)
            if (
                focused is None
                or expected_focused_element is None
                or focused != expected_focused_element
            ):
                return False
            return _ax_write_selected_text(focused, text)
        except Exception:  # noqa: BLE001 - unsupported AX is a safe refusal
            return False

    def replace_selected_text(self, window: WindowInfo, text: str) -> bool:
        """Replace the selection in the exact target window's focused element.

        Quartz events may carry a Unicode payload, but application frameworks
        are permitted to ignore that payload and translate only the virtual
        keycode. A discarded payload must not look like successful native text
        delivery. Accessibility selected-text replacement is layout independent
        and returns an explicit delivery result. This method requires a unique
        AX window title and proves that the focused element belongs to it before
        writing; only an explicitly allowed Chrome application-name suffix may
        differ. The caller separately verifies the exact topmost CG id. The
        active-app PID remains mandatory only for global/physical input.
        """
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                kAXFocusedUIElementAttribute,
                kAXFocusedWindowAttribute,
                kAXMainAttribute,
                kAXTitleAttribute,
                kAXWindowsAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            windows_error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if windows_error != 0 or ax_windows is None:
                return False
            matching_windows = []
            for candidate in ax_windows:
                title_error, title = AXUIElementCopyAttributeValue(
                    candidate, kAXTitleAttribute, None
                )
                if title_error == 0 and _macos_ax_title_matches(window, title):
                    matching_windows.append(candidate)
            if len(matching_windows) != 1:
                return False
            target = matching_windows[0]

            focused_window_error, focused_window = AXUIElementCopyAttributeValue(
                app, kAXFocusedWindowAttribute, None
            )
            main_error, is_main = AXUIElementCopyAttributeValue(
                target, kAXMainAttribute, None
            )
            if (
                focused_window_error != 0
                or focused_window != target
                or main_error != 0
                or not bool(is_main)
            ):
                return False

            focused_error, focused = AXUIElementCopyAttributeValue(
                app, kAXFocusedUIElementAttribute, None
            )
            if focused_error != 0 or focused is None:
                return False
            top_level = _ax_top_level(focused)
            if top_level is None:
                return False
            top_title_error, top_title = AXUIElementCopyAttributeValue(
                top_level, kAXTitleAttribute, None
            )
            if top_title_error != 0 or not _macos_ax_title_matches(window, top_title):
                return False
            if top_level != target:
                return False

            return _ax_write_selected_text(focused, text)
        except Exception:  # noqa: BLE001 - unsupported AX is a safe refusal
            return False

    def exact_window_focused_main(self, window: WindowInfo) -> bool:
        """Whether one exact AX window is both focused and main, read-only."""
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                kAXFocusedWindowAttribute,
                kAXMainAttribute,
                kAXTitleAttribute,
                kAXWindowsAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            windows_error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if windows_error != 0 or ax_windows is None:
                return False
            matches = []
            for candidate in ax_windows:
                title_error, title = AXUIElementCopyAttributeValue(
                    candidate, kAXTitleAttribute, None
                )
                if title_error == 0 and _macos_ax_title_matches(window, title):
                    matches.append(candidate)
            if len(matches) != 1:
                return False
            target = matches[0]
            focused_error, focused = AXUIElementCopyAttributeValue(
                app, kAXFocusedWindowAttribute, None
            )
            main_error, is_main = AXUIElementCopyAttributeValue(
                target, kAXMainAttribute, None
            )
            return (
                focused_error == 0
                and focused == target
                and main_error == 0
                and bool(is_main)
            )
        except Exception:  # noqa: BLE001 - missing proof must fail closed
            return False

    def capture(self, window_id: int) -> tuple[bytes, int, int]:
        import Quartz

        img_ref = Quartz.CGWindowListCreateImage(
            Quartz.CGRectNull,
            Quartz.kCGWindowListOptionIncludingWindow,
            window_id,
            Quartz.kCGWindowImageBoundsIgnoreFraming,
        )
        if img_ref is None:
            raise RemoteDisplayError(
                f"CGWindowListCreateImage returned None for {window_id}"
            )
        return self._png_of(img_ref)

    def capture_stack(
        self, window_ids: list[int], bounds: tuple[float, float, float, float]
    ) -> tuple[bytes, int, int]:
        """Capture exactly ``window_ids`` (front first) composited over ``bounds``.

        Used for a window and the sheet attached to it: no other window's
        pixels are included, whatever overlaps.
        """
        import Quartz

        img_ref = Quartz.CGWindowListCreateImageFromArray(
            Quartz.CGRectMake(*bounds),
            [int(i) for i in window_ids],
            Quartz.kCGWindowImageBoundsIgnoreFraming,
        )
        if img_ref is None:
            raise RemoteDisplayError(
                f"CGWindowListCreateImageFromArray returned None for {window_ids}"
            )
        return self._png_of(img_ref)

    def attached_sheet(
        self, window: WindowInfo
    ) -> Optional[tuple[int, tuple[float, float, float, float]]]:
        """The one sheet attached to ``window``: its CG window id and bounds.

        A sheet is a separate CoreGraphics window. It counts only when the
        window's own AX element lists exactly one ``AXSheet`` child, and
        exactly one on-screen, normal-layer window of the same process has
        that sheet's bounds and lies inside the window. None otherwise.
        """
        try:
            import Quartz
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                AXValueGetValue,
                kAXChildrenAttribute,
                kAXPositionAttribute,
                kAXRoleAttribute,
                kAXSizeAttribute,
                kAXTitleAttribute,
                kAXValueCGPointType,
                kAXValueCGSizeType,
                kAXWindowsAttribute,
            )

            app = AXUIElementCreateApplication(int(window.pid))
            error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if error != 0 or ax_windows is None:
                return None
            targets = [
                w
                for w in ax_windows
                if _macos_ax_title_matches(
                    window, AXUIElementCopyAttributeValue(w, kAXTitleAttribute, None)[1]
                )
            ]
            if len(targets) != 1:
                return None
            error, children = AXUIElementCopyAttributeValue(
                targets[0], kAXChildrenAttribute, None
            )
            sheets = [
                child
                for child in children or []
                if str(AXUIElementCopyAttributeValue(child, kAXRoleAttribute, None)[1])
                == "AXSheet"
            ]
            if len(sheets) != 1:
                return None
            _e, pos = AXUIElementCopyAttributeValue(
                sheets[0], kAXPositionAttribute, None
            )
            _e, size = AXUIElementCopyAttributeValue(sheets[0], kAXSizeAttribute, None)
            ok_p, point = AXValueGetValue(pos, kAXValueCGPointType, None)
            ok_s, extent = AXValueGetValue(size, kAXValueCGSizeType, None)
            if not ok_p or not ok_s:
                return None
            ax = (
                float(point.x),
                float(point.y),
                float(extent.width),
                float(extent.height),
            )
            wx, wy, ww, wh = window.bounds
            if not (
                ax[2] > 0
                and ax[3] > 0
                and ax[0] >= wx
                and ax[1] >= wy
                and ax[0] + ax[2] <= wx + ww + 0.5
                and ax[1] + ax[3] <= wy + wh + 0.5
            ):
                return None
            # The sheet sits directly above its window: only the window
            # immediately above it in the window server's order may match.
            above = list(
                Quartz.CGWindowListCopyWindowInfo(
                    Quartz.kCGWindowListOptionOnScreenAboveWindow,
                    int(window.window_id),
                )
                or []
            )
            found = []
            for info in above[-1:]:
                number = int(info.get("kCGWindowNumber", 0) or 0)
                if (
                    int(info.get("kCGWindowOwnerPID", -1)) != int(window.pid)
                    or int(info.get("kCGWindowLayer", 0) or 0) != 0
                    or number in (0, window.window_id)
                ):
                    continue
                b = dict(info.get("kCGWindowBounds") or {})
                cg = (
                    float(b.get("X", -1)),
                    float(b.get("Y", -1)),
                    float(b.get("Width", -1)),
                    float(b.get("Height", -1)),
                )
                if all(abs(a - c) <= 0.5 for a, c in zip(ax, cg)):
                    found.append((number, cg))
            return found[0] if len(found) == 1 else None
        except Exception:  # noqa: BLE001 - no proof of a sheet means no sheet
            return None

    def window_owner_pid(self, window_id: int) -> Optional[int]:
        """The pid owning on-screen window ``window_id``, or None."""
        try:
            import Quartz

            for info in (
                Quartz.CGWindowListCopyWindowInfo(
                    Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
                )
                or []
            ):
                if int(info.get("kCGWindowNumber", 0) or 0) == int(window_id):
                    return int(info.get("kCGWindowOwnerPID", -1))
        except Exception:  # noqa: BLE001
            return None
        return None

    def exact_window_or_sheet_focused(self, window: WindowInfo) -> bool:
        """``exact_window_focused_main``, or its one attached sheet focused instead.

        True when the AX focused window is the one ``AXSheet`` child of the one
        exact AX window (the sheet ``attached_sheet`` matched), and that window
        is still main. Every AX read must succeed.
        """
        if self.exact_window_focused_main(window):
            return True
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                kAXChildrenAttribute,
                kAXFocusedWindowAttribute,
                kAXMainAttribute,
                kAXRoleAttribute,
                kAXTitleAttribute,
                kAXWindowsAttribute,
            )
            from CoreFoundation import CFEqual

            app = AXUIElementCreateApplication(int(window.pid))
            error, focused = AXUIElementCopyAttributeValue(
                app, kAXFocusedWindowAttribute, None
            )
            if error != 0 or focused is None:
                return False
            error, ax_windows = AXUIElementCopyAttributeValue(
                app, kAXWindowsAttribute, None
            )
            if error != 0:
                return False
            targets = [
                w
                for w in ax_windows or []
                if _macos_ax_title_matches(
                    window, AXUIElementCopyAttributeValue(w, kAXTitleAttribute, None)[1]
                )
            ]
            if len(targets) != 1:
                return False
            error, children = AXUIElementCopyAttributeValue(
                targets[0], kAXChildrenAttribute, None
            )
            if error != 0:
                return False
            sheets = [
                c
                for c in children or []
                if str(AXUIElementCopyAttributeValue(c, kAXRoleAttribute, None)[1])
                == "AXSheet"
            ]
            if len(sheets) != 1 or not CFEqual(sheets[0], focused):
                return False
            error, is_main = AXUIElementCopyAttributeValue(
                targets[0], kAXMainAttribute, None
            )
            return error == 0 and bool(is_main)
        except Exception:  # noqa: BLE001 - missing proof must fail closed
            return False

    @staticmethod
    def _png_of(img_ref: Any) -> tuple[bytes, int, int]:
        import Quartz
        from PIL import Image

        w = int(Quartz.CGImageGetWidth(img_ref))
        h = int(Quartz.CGImageGetHeight(img_ref))
        if w <= 0 or h <= 0:
            raise RemoteDisplayError("captured image has zero size")
        bpr = int(Quartz.CGImageGetBytesPerRow(img_ref))
        provider = Quartz.CGImageGetDataProvider(img_ref)
        data = Quartz.CGDataProviderCopyData(provider)
        buf = bytes(data)
        # CGImage from the window server is BGRA, premultiplied; PIL reads BGRA
        # with a row stride and we drop alpha for a stable RGB PNG.
        img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", bpr, 1)
        out = io.BytesIO()
        img.convert("RGB").save(out, format="PNG")
        return out.getvalue(), w, h

    @staticmethod
    def _drain_workspace_updates() -> None:
        """Apply NSWorkspace's pending updates before reading it.

        ``frontmostApplication`` is updated by notifications the current run
        loop delivers. A process that never runs one (a Python run, a test
        harness) keeps reading the app that was frontmost when it first asked,
        even after that app exited. One non-blocking pass applies them.
        """
        try:
            from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop

            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, NSDate.date()
            )
        except Exception:  # noqa: BLE001 - a stale read then fails the focus check
            pass

    def frontmost_pid(self) -> Optional[int]:
        try:
            from AppKit import NSWorkspace

            self._drain_workspace_updates()
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            return int(app.processIdentifier()) if app is not None else None
        except Exception:  # noqa: BLE001
            return None

    def focused_application_pid(self) -> Optional[int]:
        """PID accepting keyboard input according to system-wide AX state.

        ``NSWorkspace.frontmostApplication`` can lag behind the accessibility
        and WindowServer focus state under remote control. Global physical
        input therefore uses the system-wide ``AXFocusedApplication`` proof,
        which Apple defines as the application accepting keyboard input. Any
        missing attribute, AX error, invalid PID, or binding failure is an
        unknown result and must remain a fail-closed refusal at the backend.
        """
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateSystemWide,
                AXUIElementGetPid,
                kAXFocusedApplicationAttribute,
            )

            system = AXUIElementCreateSystemWide()
            focused_error, focused_app = AXUIElementCopyAttributeValue(
                system, kAXFocusedApplicationAttribute, None
            )
            if focused_error != 0 or focused_app is None:
                return None
            pid_error, pid = AXUIElementGetPid(focused_app, None)
            if pid_error != 0 or pid is None or int(pid) <= 0:
                return None
            return int(pid)
        except Exception:  # noqa: BLE001 - missing proof must fail closed
            return None

    def activate(self, pid: int) -> None:
        # Use AppKit's explicit source-aware handoff where available. Merely
        # raising an AX window can put it visually above the active application
        # while NSWorkspace still routes key events elsewhere. The caller must
        # observe the target as both active app and exact topmost CG window.
        try:
            from AppKit import (
                NSApplicationActivateAllWindows,
                NSApplicationActivateIgnoringOtherApps,
                NSRunningApplication,
                NSWorkspace,
            )

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is None:
                return
            if app.isHidden():
                app.unhide()
            options = (
                NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows
            )
            self._drain_workspace_updates()
            source = NSWorkspace.sharedWorkspace().frontmostApplication()
            transfer = getattr(app, "activateFromApplication_options_", None)
            transferred = False
            if (
                source is not None
                and int(source.processIdentifier()) != int(pid)
                and transfer is not None
            ):
                transferred = bool(transfer(source, options))
            if not transferred:
                app.activateWithOptions_(options)
        except Exception:  # noqa: BLE001 - activation is best-effort focus
            pass
        # Preserve the remote-display/Citrix path's legacy focus fallback.
        # Accessory/background driver processes cannot always transfer focus
        # through AppKit alone. This exact-PID System Events request changes
        # only application focus; native input still verifies AX focused-app,
        # exact AX window, and exact topmost CG id before emitting any event.
        if self.frontmost_pid() == pid:
            return
        try:
            import subprocess

            subprocess.run(
                [
                    "osascript",
                    "-e",
                    'tell application "System Events" to set frontmost of '
                    f"(first process whose unix id is {int(pid)}) to true",
                ],
                capture_output=True,
                timeout=5,
            )
        except Exception:  # noqa: BLE001 - caller's focus proof is authoritative
            pass

    # -- input injection (screen points) ------------------------------------

    def _flags_mask(self, flags: list[str]) -> int:
        import Quartz

        mask = 0
        table = {
            "control": Quartz.kCGEventFlagMaskControl,
            "command": Quartz.kCGEventFlagMaskCommand,
            "alternate": Quartz.kCGEventFlagMaskAlternate,
            "shift": Quartz.kCGEventFlagMaskShift,
        }
        for f in flags:
            mask |= int(table.get(f, 0))
        return mask

    def _post(self, event: object) -> None:
        import Quartz

        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def mouse(
        self, x: float, y: float, *, button: str, down: bool, click_count: int
    ) -> None:
        import Quartz

        kind = {
            ("left", True): Quartz.kCGEventLeftMouseDown,
            ("left", False): Quartz.kCGEventLeftMouseUp,
            ("right", True): Quartz.kCGEventRightMouseDown,
            ("right", False): Quartz.kCGEventRightMouseUp,
        }[(button, down)]
        btn = (
            Quartz.kCGMouseButtonLeft
            if button == "left"
            else Quartz.kCGMouseButtonRight
        )
        ev = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), btn)
        if click_count > 1:
            Quartz.CGEventSetIntegerValueField(
                ev, Quartz.kCGMouseEventClickState, int(click_count)
            )
        self._post(ev)

    def mouse_move(self, x: float, y: float) -> None:
        import Quartz

        ev = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, (x, y), Quartz.kCGMouseButtonLeft
        )
        self._post(ev)

    def type_chars(self, text: str) -> None:
        import Quartz

        for ch in text:
            mapping = _CHAR_KEYCODES.get(ch)
            if mapping is not None:
                keycode, shift = mapping
                flags = ["shift"] if shift else []
                self.key(keycode, down=True, flags=flags)
                self.key(keycode, down=False, flags=flags)
            else:
                # Fallback for a character with no US-layout code: a synthetic
                # Unicode keystroke. NOTE: a remote-display guest may drop this
                # (it forwards scancodes) — hence the keycode path is primary.
                for down in (True, False):
                    ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
                    Quartz.CGEventKeyboardSetUnicodeString(ev, len(ch), ch)
                    self._post(ev)
            time.sleep(0.006)

    def key(self, keycode: int, *, down: bool, flags: list[str]) -> None:
        import Quartz

        ev = Quartz.CGEventCreateKeyboardEvent(None, keycode, down)
        mask = self._flags_mask(flags)
        if mask:
            Quartz.CGEventSetFlags(ev, mask)
        self._post(ev)

    def scroll(self, dx: int, dy: int) -> None:
        import Quartz

        # Backend sign convention: positive dy scrolls content up / view down.
        # CGEvent wheel positive scrolls content down / view up, so negate dy.
        lines_v = -_lines(dy)
        lines_h = _lines(dx)
        ev = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitLine, 2, lines_v, lines_h
        )
        self._post(ev)


def _lines(pixels: int) -> int:
    """Convert a pixel delta to wheel lines (~40 px per line; >=1 when nonzero)."""
    if pixels == 0:
        return 0
    lines = round(abs(pixels) / 40)
    return max(1, lines) * (1 if pixels > 0 else -1)
