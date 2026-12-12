"""Input and frames share one recording clock across a wall-clock step (#2811).

Frames are stamped ``start_time + (perf_counter() - start_perf_counter)``. An
NTP step, or sleep and wake, moves ``time.time()`` but not that clock. Input
stamped with ``time.time()`` then pairs with the wrong frame.
"""

from __future__ import annotations

import time

import pytest

from openadapt_capture import utils
from openadapt_capture.input_observer.darwin import DarwinInputObserver
from openadapt_capture.input_observer.factory import create_input_observer

from .test_input_observer_darwin import FakeApplicationServices, FakeEvent, FakeQuartz

# Flow pairs an action with a frame within this window (FRAME_TOLERANCE_S).
FRAME_TOLERANCE_S = 2.0


class FakeClocks:
    """Wall and monotonic time that move apart only when told to."""

    def __init__(self) -> None:
        self.wall = 1_000_000.0
        self.perf = 50.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.perf += seconds

    def step_wall(self, seconds: float) -> None:
        self.wall += seconds


@pytest.fixture
def clocks(monkeypatch):
    fake = FakeClocks()
    monkeypatch.setattr(utils.time, "time", lambda: fake.wall)
    monkeypatch.setattr(utils.time, "perf_counter", lambda: fake.perf)
    monkeypatch.setattr(utils, "_start_time", None)
    monkeypatch.setattr(utils, "_start_perf_counter", None)
    return fake


def _observer(events: list, quartz: FakeQuartz, clock) -> DarwinInputObserver:
    return DarwinInputObserver(
        events.append,
        observe_keyboard=True,
        observe_mouse=True,
        capture_mouse_moves=True,
        startup_timeout=0.5,
        shutdown_timeout=0.5,
        clock=clock,
        _quartz=quartz,
        _application_services=FakeApplicationServices(),
    )


def _paired_frame(frames: list[float], action: float) -> float | None:
    """The latest frame at or before the action, within the pairing window."""
    earlier = [f for f in frames if f <= action and action - f <= FRAME_TOLERANCE_S]
    return max(earlier) if earlier else None


@pytest.mark.parametrize("wall_step", [60.0, 30.0, -5.0])
def test_input_stays_on_its_frame_across_a_wall_clock_step(clocks, wall_step):
    utils.set_start_time()
    quartz = FakeQuartz()
    recorded: list = []
    wall_stamped: list = []
    recording = _observer(recorded, quartz, lambda: utils.get_timestamp())
    wall = _observer(wall_stamped, quartz, time.time)
    recording.start()
    wall.start()
    frames: list[float] = []
    try:
        for step in range(2):
            clocks.advance(1.0)
            frames.append(utils.get_timestamp())
            clocks.advance(0.2)
            for observer in (recording, wall):
                observer._event_callback(None, quartz.kCGEventMouseMoved, FakeEvent(), None)
            if step == 0:
                # An NTP step or sleep/wake between the two actions.
                clocks.step_wall(wall_step)
    finally:
        recording.stop()
        wall.stop()

    actions = [event.timestamp for event in recorded]
    assert len(actions) == 2
    for frame, action in zip(frames, actions):
        assert action - frame == pytest.approx(0.2, abs=1e-6)
        assert _paired_frame(frames, action) == frame

    # The wall-clock stamp is what drifted before the fix.
    drifted = wall_stamped[1].timestamp
    assert abs(drifted - frames[1]) == pytest.approx(abs(wall_step + 0.2), abs=1e-6)
    assert _paired_frame(frames, drifted) != frames[1]


@pytest.mark.parametrize("platform_name", ["darwin", "win32", "linux"])
def test_factory_passes_the_recording_clock_to_every_observer(platform_name):
    def clock() -> float:
        return 7.0

    observer = create_input_observer(lambda _event: None, platform_name=platform_name, clock=clock)
    assert observer._clock is clock


@pytest.mark.parametrize("platform_name", ["darwin", "win32", "linux"])
def test_observers_default_to_wall_clock_outside_a_recording(monkeypatch, platform_name):
    observer = create_input_observer(lambda _event: None, platform_name=platform_name)
    monkeypatch.setattr(time, "time", lambda: 42.0)
    assert observer._clock() == 42.0
