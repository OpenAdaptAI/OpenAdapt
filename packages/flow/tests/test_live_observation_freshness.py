"""Synthetic checks for exact-frame evidence and recoverable freshness."""

import queue
import time

import pytest
from PIL import Image

from openadapt_flow.remote_frame_contract import RemoteFrameContract
from openadapt_flow.vision.live import Expired, LiveObservation, Lost, Surface

SURFACE = Surface(1, 2, 3, "session", "epoch", (0, 0, 8, 4), 1, (0, 0, 8, 4))


class Source:
    binding = (1, 2, 3, SURFACE.bounds)

    def __init__(self):
        self.frames = queue.Queue()
        self.sequence = 0
        self.refresh = False

    def send(self, *, noise=False, color="white", pixel=None):
        self.sequence += 1
        frame = Image.new("RGB", SURFACE.size, color)
        if pixel is not None:
            frame.putpixel((0, 0), pixel)
        if noise:
            frame.putpixel((7, 0), (0, 0, 0))
        self.frames.put((self.sequence, time.monotonic(), frame))

    def request_fresh(self):
        if self.refresh:
            self.refresh = False
            self.send()

    def read(self):
        frame = self.frames.get(timeout=3)
        if frame is None:
            raise OSError
        return frame

    def close(self):
        self.frames.put(None)


def session(source, **kw):
    return LiveObservation(
        SURFACE, source, guard=lambda: SURFACE, classify=lambda _: "ready", **kw
    ).start()


def test_quiet_wait_needs_second_capture_not_elapsed_time():
    source = Source()
    with_session = session(source)
    try:
        cutoff = time.monotonic()
        source.send()
        first = with_session.wait(since=cutoff)
        with pytest.raises(Expired):
            with_session.wait(since=cutoff, quiet=0.01, timeout=0.04)
        source.send()
        second = with_session.wait(since=cutoff, quiet=0.01, timeout=0.2)
        assert second.sequence > first.sequence
        assert second.captured_at - first.captured_at >= 0.01
    finally:
        with_session.stop()


def test_quiet_wait_requires_two_actual_post_cutoff_samples():
    source = Source()
    stream = session(source)
    try:
        source.send(color="green")
        before = stream.wait()
        cutoff = time.monotonic()
        time.sleep(0.12)
        source.send(color="green")
        first = stream.wait(since=cutoff)
        assert first.revision == before.revision
        assert first.captured_at >= cutoff + 0.1
        with pytest.raises(Expired):
            stream.wait(since=cutoff, quiet=0.1, timeout=0.11)
        source.send(color="green")
        second = stream.wait(since=cutoff, quiet=0.1, timeout=0.2)
        assert second.revision == first.revision
        assert second.captured_at - first.captured_at >= 0.1
    finally:
        stream.stop()


def test_static_source_expiry_and_refresh_do_not_close_session():
    source = Source()
    stream = session(source, max_age=0.12)
    try:
        source.send()
        first = stream.wait()
        time.sleep(max(0, first.expires_at - time.monotonic()) + 0.01)
        with pytest.raises(Expired):
            stream.validate(first)
        with pytest.raises(Expired):
            stream.wait(timeout=0.02)
        source.refresh = True
        cutoff = time.monotonic()
        second = stream.wait(since=cutoff, timeout=0.4)
        assert second.captured_at >= cutoff
        assert second.revision == first.revision
        stream.stop()
        with pytest.raises(Lost):
            stream.validate(second)
    finally:
        stream.stop()


def test_exact_evidence_rejects_masked_pixel_change_and_is_session_scoped():
    a, b = Source(), Source()
    one = session(
        a,
        contract=RemoteFrameContract(
            frame_width=8, frame_height=4, volatile_regions=((7, 0, 1, 4),)
        ),
    )
    two = session(b)
    try:
        a.send()
        b.send()
        first = one.wait()
        assert first.evidence_sha256 != two.wait().evidence_sha256
        cutoff = time.monotonic()
        a.send(noise=True)
        second = one.wait(since=cutoff)
        assert second.revision == first.revision
        assert second.evidence_sha256 != first.evidence_sha256
        with pytest.raises(Expired):
            one.inspect(first, lambda _: pytest.fail("wrong evidence delivered"))
        assert one.inspect(second, lambda image: image.getpixel((7, 0))) == (0, 0, 0)
    finally:
        one.stop()
        two.stop()


def test_remote_jitter_is_local_bounded_and_cannot_accumulate():
    source = Source()
    stream = session(
        source,
        contract=RemoteFrameContract(
            frame_width=8, frame_height=4, volatile_regions=((7, 0, 1, 4),)
        ),
        remote_display_lsb_tolerance=1,
    )
    try:
        source.send(color=(10, 10, 10))
        base = stream.wait()
        cutoff = time.monotonic()
        source.send(color=(11, 11, 11))
        jitter = stream.wait(since=cutoff)
        assert jitter.revision == base.revision
        assert jitter.evidence_sha256 != base.evidence_sha256
        cutoff = time.monotonic()
        source.send(color=(12, 12, 12))
        drift = stream.wait(since=cutoff)
        assert drift.revision == base.revision + 1
        cutoff = time.monotonic()
        source.send(color=(12, 12, 12), pixel=(12, 14, 12))
        changed = stream.wait(since=cutoff)
        assert changed.revision == drift.revision + 1
    finally:
        stream.stop()


@pytest.mark.parametrize("tolerance", [True, -1, 2])
def test_unbounded_tolerance_is_rejected(tolerance):
    with pytest.raises(ValueError, match="tolerance"):
        session(
            Source(),
            contract=RemoteFrameContract(
                frame_width=8, frame_height=4, volatile_regions=((7, 0, 1, 4),)
            ),
            remote_display_lsb_tolerance=tolerance,
        )


def test_modal_that_expires_during_classification_is_still_latched():
    import threading

    source = Source()
    entered, unblock = threading.Event(), threading.Event()

    def classify(image):
        if image.getpixel((0, 0)) == (255, 0, 0):
            entered.set()
            assert unblock.wait(2)
            return "modal"
        return "ready"

    stream = LiveObservation(
        SURFACE, source, guard=lambda: SURFACE, classify=classify, max_age=0.1
    ).start()
    try:
        source.send()
        first = stream.wait()
        source.send(color="red")
        assert entered.wait(1)
        time.sleep(0.15)
        cutoff = time.monotonic()
        unblock.set()
        modal = stream.wait(since=cutoff, quiet=0.01, timeout=0.5)
        assert modal.phase == "modal" and modal.captured_at < cutoff
        assert modal.revision > first.revision
        with pytest.raises(Expired):
            stream.validate(modal)
        assert stream.wait(since=time.monotonic()) == modal
    finally:
        unblock.set()
        stream.stop()


def test_unexpected_classifier_error_terminates_capture_without_details():
    source = Source()

    def classify(_):
        raise RuntimeError("local synthetic screen detail")

    stream = LiveObservation(
        SURFACE,
        source,
        guard=lambda: SURFACE,
        classify=classify,
    ).start()
    try:
        source.send()
        with pytest.raises(Lost, match="^capture lost$"):
            stream.wait()
        # The underlying error cannot permit a later observation.
        with pytest.raises(Lost, match="^capture lost$"):
            stream.wait()
    finally:
        stream.stop()
