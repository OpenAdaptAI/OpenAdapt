"""Tests for AVC444/H.264 frame-settle polling and hover-jitter tolerance."""

from __future__ import annotations

import hashlib
import io
from typing import Optional

import pytest
from PIL import Image

from openadapt_flow.backends.remote_display import (
    DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA,
    RemoteDisplayBackend,
    RemoteDisplayError,
    WindowInfo,
    frame_max_tile_delta,
    frame_mean_abs_delta,
    points_within_hover_jitter,
    resolve_mac_key,
    wait_for_frame_settle,
)
from openadapt_flow.runtime.resolver import visual_resolution_point_fingerprint


def _solid_png(rgb: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return buf.getvalue()


def test_frame_mean_abs_delta_exact_and_resize() -> None:
    a = _solid_png((100, 100, 100))
    b = _solid_png((101, 101, 101))
    c = _solid_png((100, 100, 100), size=(40, 32))
    assert frame_mean_abs_delta(a, a) == pytest.approx(0.0)
    assert frame_mean_abs_delta(a, b) == pytest.approx(1.0)
    assert frame_mean_abs_delta(a, c) == float("inf")


def _button_frame_png(
    button_rgb: tuple[int, int, int],
    *,
    size: tuple[int, int] = (1920, 1080),
    box: tuple[int, int, int, int] = (900, 500, 1020, 530),
) -> bytes:
    """A white full-HD frame with one 120x30 button in ``button_rgb``."""
    image = Image.new("RGB", size, (255, 255, 255))
    image.paste(button_rgb, box)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_frame_max_tile_delta_sees_small_local_change_on_large_frame() -> None:
    # Grok #2751 probe: a 120x30 button turning white -> black on a 1920x1080
    # frame moves the whole-frame mean by under 0.5, below the 1.5 threshold.
    white = _button_frame_png((255, 255, 255))
    black = _button_frame_png((0, 0, 0))
    assert frame_mean_abs_delta(white, black) == pytest.approx(
        120 * 30 * 255 / (1920 * 1080)
    )
    assert frame_mean_abs_delta(white, black) < DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA
    assert frame_max_tile_delta(white, black) > 100.0
    assert frame_max_tile_delta(white, white) == 0.0
    # Worst-case tile alignment for a small change still clears the threshold.
    off_grid = _button_frame_png((0, 0, 0), box=(911, 509, 915, 513))
    assert frame_max_tile_delta(white, off_grid) > DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA
    assert frame_max_tile_delta(white, _solid_png((0, 0, 0), (32, 32))) == float("inf")
    with pytest.raises(ValueError, match="tile_px"):
        frame_max_tile_delta(white, white, tile_px=0)


def test_wait_for_frame_settle_refuses_alternating_small_region() -> None:
    # Grok #2751 probe: frames alternating between the two button states
    # returned settled=True after 2 frames under the whole-frame mean.
    frames = [_button_frame_png((255, 255, 255)), _button_frame_png((0, 0, 0))]
    step = 0
    now = 0.0

    def capture() -> bytes:
        nonlocal step
        frame = frames[step % 2]
        step += 1
        return frame

    def fake_sleep(dt: float) -> None:
        nonlocal now
        now += dt

    result = wait_for_frame_settle(
        capture,
        max_wait_s=0.2,
        poll_interval_s=0.05,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: now,
    )
    assert result.settled is False
    assert result.frames_checked > 2
    assert result.last_mean_delta > DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA


def test_wait_for_frame_settle_accepts_uniform_low_noise_on_large_frame() -> None:
    base = Image.new("RGB", (1920, 1080), (120, 120, 120))
    noisy = Image.new("RGB", (1920, 1080), (121, 121, 121))
    pngs = []
    for image in (base, noisy):
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        pngs.append(buf.getvalue())
    step = 0

    def capture() -> bytes:
        nonlocal step
        frame = pngs[step % 2]
        step += 1
        return frame

    result = wait_for_frame_settle(capture, max_wait_s=0.2, poll_interval_s=0.0)
    assert result.settled is True
    assert result.frames_checked == 2
    assert result.last_mean_delta == pytest.approx(1.0)


def test_wait_for_frame_settle_returns_immediately_on_stable_frames() -> None:
    stable = _solid_png((120, 120, 120))
    sleeps: list[float] = []
    calls = 0

    def capture() -> bytes:
        nonlocal calls
        calls += 1
        return stable

    result = wait_for_frame_settle(
        capture,
        max_wait_s=0.6,
        poll_interval_s=0.05,
        sleep_fn=sleeps.append,
    )
    assert result.settled is True
    assert result.frames_checked == 2
    assert result.last_mean_delta == pytest.approx(0.0)
    assert result.frame_png == stable
    assert sleeps == []
    assert calls == 2


def test_wait_for_frame_settle_waits_through_progressive_codec_refinement() -> None:
    # Simulate progressive AVC444 refinement: large delta -> moderate delta -> settled.
    frames = [
        _solid_png((80, 80, 80)),
        _solid_png((100, 100, 100)),
        _solid_png((106, 106, 106)),
        _solid_png((107, 107, 107)),  # delta 1.0 <= 1.5 default threshold
    ]
    idx = 0
    now = 0.0
    sleeps: list[float] = []

    def capture() -> bytes:
        nonlocal idx
        frame = frames[min(idx, len(frames) - 1)]
        idx += 1
        return frame

    def fake_sleep(dt: float) -> None:
        nonlocal now
        sleeps.append(dt)
        now += dt

    result = wait_for_frame_settle(
        capture,
        max_wait_s=0.6,
        poll_interval_s=0.05,
        max_mean_delta=DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: now,
    )
    assert result.settled is True
    assert result.frames_checked == 4
    assert result.last_mean_delta == pytest.approx(1.0)
    assert result.frame_png == frames[-1]
    assert len(sleeps) == 2


def test_wait_for_frame_settle_returns_cleanly_on_timeout() -> None:
    step = 0
    now = 0.0

    def capture() -> bytes:
        nonlocal step
        step += 1
        val = (step * 25) % 256
        return _solid_png((val, val, val))

    def fake_sleep(dt: float) -> None:
        nonlocal now
        now += dt

    result = wait_for_frame_settle(
        capture,
        max_wait_s=0.2,
        poll_interval_s=0.05,
        max_mean_delta=1.5,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: now,
    )
    assert result.settled is False
    assert result.frames_checked >= 2
    assert result.last_mean_delta > 1.5
    assert result.elapsed_s >= 0.2


def test_points_within_hover_jitter_tolerates_1_to_2px_and_refuses_drift() -> None:
    assert points_within_hover_jitter((100, 200), (100, 200)) is True
    assert points_within_hover_jitter((100, 200), (101, 199)) is True
    assert points_within_hover_jitter((100, 200), (102, 198)) is True
    assert points_within_hover_jitter((100, 200), (103, 200)) is False
    assert points_within_hover_jitter((100, 200), (100, 203)) is False
    assert points_within_hover_jitter((100, 200), (101, 200), max_jitter_px=0) is False


class _MinimalWindowClient:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = list(frames)
        self._idx = 0
        self._win = WindowInfo(
            window_id=7,
            owner="Citrix Viewer",
            title="Session",
            pid=42,
            bounds=(0.0, 0.0, 32.0, 32.0),
            on_screen=True,
        )
        self.clicks: list[tuple[float, float]] = []
        self.edges: list[tuple[str, bool, float, float]] = []
        self.moves: list[tuple[float, float]] = []

    def input_trusted(self) -> bool:
        return True

    def frontmost_pid(self) -> Optional[int]:
        return 42

    def find_windows(self, owner: str, title: Optional[str]) -> list[WindowInfo]:
        return [self._win]

    def key_window_id(self, pid: int) -> Optional[int]:
        return 7

    def window_at_point(self, x: float, y: float) -> Optional[int]:
        return 7

    def capture(self, window_id: int) -> tuple[bytes, int, int]:
        frame = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return frame, 32, 32

    def activate(self, pid: int) -> None:
        return None

    def mouse(
        self, x: float, y: float, *, button: str, down: bool, click_count: int
    ) -> None:
        self.edges.append((button, down, x, y))
        if down:
            self.clicks.append((x, y))

    def mouse_move(self, x: float, y: float) -> None:
        self.moves.append((x, y))

    def type_chars(self, text: str) -> None:
        return None

    def key(self, keycode: int, *, down: bool, flags: list[str]) -> None:
        return None

    def scroll(self, dx: int, dy: int) -> None:
        return None

    def resolve_key(self, token: str):
        return resolve_mac_key(token)


def test_remote_display_backend_wait_for_frame_settle_and_hover_jitter() -> None:
    stable = _solid_png((90, 90, 90))
    client = _MinimalWindowClient([stable])
    backend = RemoteDisplayBackend(
        client,
        owner_substr="Citrix Viewer",
        settle_s=0.0,
        pointer_settle_stable_frames=2,
        hover_jitter_tolerance_px=2,
    )

    settle = backend.wait_for_frame_settle(max_wait_s=0.2, poll_interval_s=0.0)
    assert settle.settled is True
    assert settle.frames_checked == 2

    # 2px jitter after pointer prepare is accepted, but the button edge lands
    # on the hovered point (Grok #2751: it used to land at (12, 11)); 3px
    # drift is refused.
    backend.prepare_pointer_actuation(10, 10)
    backend.acquire_actuation_frame()
    backend.click(12, 11)
    assert client.clicks == [(10.0, 10.0)]

    backend.prepare_pointer_actuation(10, 10)
    backend.acquire_actuation_frame()
    with pytest.raises(RemoteDisplayError, match="not pre-positioned"):
        backend.click(13, 10)


def _jitter_backend(frames: Optional[list[bytes]] = None):
    client = _MinimalWindowClient(frames or [_solid_png((90, 90, 90))])
    backend = RemoteDisplayBackend(
        client,
        owner_substr="Citrix Viewer",
        settle_s=0.0,
        pointer_settle_stable_frames=2,
        hover_jitter_tolerance_px=2,
    )
    backend.screenshot()
    return client, backend


def _prepare_and_lease(client: _MinimalWindowClient, backend, x: int, y: int):
    backend.prepare_pointer_actuation(x, y)
    frame = backend.acquire_actuation_frame()
    # Anything after the lease is acquired must not move the pointer.
    client.moves.clear()
    return frame


@pytest.mark.parametrize("double", [False, True])
def test_leased_click_within_jitter_delivers_every_edge_at_hovered_point(
    double: bool,
) -> None:
    client, backend = _jitter_backend()
    _prepare_and_lease(client, backend, 10, 10)
    backend.click(12, 11, double=double)
    expected = 2 if double else 1
    assert client.clicks == [(10.0, 10.0)] * expected
    assert {(x, y) for _button, _down, x, y in client.edges} == {(10.0, 10.0)}
    assert client.moves == []


def test_leased_right_click_within_jitter_delivers_at_hovered_point() -> None:
    client, backend = _jitter_backend()
    _prepare_and_lease(client, backend, 10, 10)
    backend.right_click(11, 12)
    assert client.edges == [
        ("right", True, 10.0, 10.0),
        ("right", False, 10.0, 10.0),
    ]
    assert client.moves == []


def test_leased_drag_within_jitter_starts_at_hovered_point() -> None:
    client, backend = _jitter_backend()
    _prepare_and_lease(client, backend, 10, 10)
    backend.drag(12, 9, 20, 20)
    assert client.edges[0] == ("left", True, 10.0, 10.0)
    assert client.moves[0] == (20.0, 20.0)


@pytest.mark.parametrize(
    "action",
    [
        lambda b: b.click(13, 10),
        lambda b: b.click(10, 7, double=True),
        lambda b: b.right_click(13, 13),
        lambda b: b.drag(7, 10, 20, 20),
    ],
)
def test_leased_actions_beyond_jitter_refuse_and_invalidate_lease(action) -> None:
    client, backend = _jitter_backend()
    _prepare_and_lease(client, backend, 10, 10)
    with pytest.raises(RemoteDisplayError, match="not pre-positioned"):
        action(backend)
    assert client.edges == []
    assert client.moves == []
    # The lease is gone: a retry at the exact point is refused as well.
    with pytest.raises(RemoteDisplayError, match="lease was invalidated"):
        backend.click(10, 10)
    assert client.edges == []


def test_guarded_receipts_fingerprint_the_hovered_point() -> None:
    client, backend = _jitter_backend()
    frame = _prepare_and_lease(client, backend, 10, 10)
    digest = hashlib.sha256(frame).hexdigest()
    receipt = backend.click_guarded(12, 11, expected_frame_sha256=digest)
    assert client.clicks == [(10.0, 10.0)]
    assert receipt.target_fingerprint == visual_resolution_point_fingerprint(
        digest, (10, 10)
    )

    frame = _prepare_and_lease(client, backend, 20, 20)
    digest = hashlib.sha256(frame).hexdigest()
    receipt = backend.right_click_guarded(21, 22, expected_frame_sha256=digest)
    assert client.edges[-2:] == [
        ("right", True, 20.0, 20.0),
        ("right", False, 20.0, 20.0),
    ]
    assert receipt.target_fingerprint == visual_resolution_point_fingerprint(
        digest, (20, 20)
    )

    frame = _prepare_and_lease(client, backend, 5, 5)
    digest = hashlib.sha256(frame).hexdigest()
    receipt = backend.drag_guarded(6, 4, 25, 25, expected_frame_sha256=digest)
    assert ("left", True, 5.0, 5.0) in client.edges
    assert receipt.target_fingerprint == visual_resolution_point_fingerprint(
        digest, (5, 5)
    )
