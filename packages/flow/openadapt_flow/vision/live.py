"""One local, read-only observation session. No recording or input authority."""

from __future__ import annotations

import hashlib
import io
import math
import threading
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterator, Literal, Protocol, TypeVar

from openadapt_flow.remote_frame_contract import RemoteFrameContract

if TYPE_CHECKING:
    from PIL.Image import Image

T = TypeVar("T")
Bounds = tuple[float, float, float, float]
Phase = Literal["ready", "loading", "modal"]


class FrameSource(Protocol):
    """Single-owner source. read blocks until complete, fails on loss.
    close must interrupt read. Timestamp in local monotonic seconds.
    """

    @property
    def binding(self) -> tuple[int, int, float, Bounds]: ...
    def read(self) -> tuple[int, float, Image]: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Surface:
    window_id: int
    pid: int
    process_start: float
    session: str
    context_epoch: str
    bounds: Bounds
    scale: float
    viewport: tuple[int, int, int, int]

    def __post_init__(self) -> None:
        x, y, w, h = self.viewport
        if (
            not self.session
            or not self.context_epoch
            or not all(
                map(math.isfinite, (*self.bounds, self.scale, self.process_start))
            )
            or min(self.window_id, self.pid, self.process_start, self.scale, w, h) <= 0
            or min(x, y) < 0
            or x + w > self.size[0]
            or y + h > self.size[1]
        ):
            raise ValueError("invalid observation surface")

    @property
    def size(self) -> tuple[int, int]:
        return round(self.bounds[2] * self.scale), round(self.bounds[3] * self.scale)


class PinnedScreenshots:
    """Runner fallback. The host must capture only the supplied exact surface."""

    def __init__(self, surface: Surface, grab: Callable[[Surface], bytes]):
        self.binding = (
            surface.window_id,
            surface.pid,
            surface.process_start,
            surface.bounds,
        )
        self._surface = surface
        self._grab = grab
        self._closed = threading.Event()
        self._sequence = 0

    def read(self) -> tuple[int, float, Image]:
        from PIL import Image

        if self._closed.wait(0.1 if self._sequence else 0):
            raise Lost("closed")
        captured = time.monotonic()
        data = self._grab(self._surface)
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.size != self._surface.size or self._closed.is_set():
                raise Lost("invalid screenshot")
            self._sequence += 1
            return self._sequence, captured, image.convert("RGB")

    def close(self) -> None:
        self._closed.set()


@dataclass(frozen=True)
class Observation:
    surface: Surface
    generation: str
    sequence: int
    captured_at: float
    expires_at: float
    evidence_sha256: str
    revision: int
    phase: Phase
    complete: Literal[True] = True


class Lost(RuntimeError):
    """Terminal invalidation. Reauthorization requires a new session."""


class LiveObservation:
    """Bounded latest value with independent, coalescing change cursors."""

    def __init__(
        self,
        surface: Surface,
        source: FrameSource,
        *,
        guard: Callable[[], Surface | None],
        classify: Callable[[Image], Phase],
        contract: RemoteFrameContract | None = None,
        max_age: float = 0.5,
    ):
        if source.binding != (
            surface.window_id,
            surface.pid,
            surface.process_start,
            surface.bounds,
        ):
            raise ValueError("source does not match authorization")
        if not 0 < max_age <= 2:
            raise ValueError("invalid freshness bound")
        if contract:
            contract.require_geometry(surface.size)
        self.surface = surface
        self._source = source
        self._guard = guard
        self._classify = classify
        self._contract = contract
        self._age = max_age
        self._condition = threading.Condition()
        self._latest: Observation | None = None
        self._pixels: Image | None = None
        self._pending = False
        self._changed = 0.0
        self._failure = ""
        self._released = False
        self._generation = uuid.uuid4().hex
        self._worker = threading.Thread(target=self._run, daemon=True)

    def start(self) -> LiveObservation:
        self._check()
        if self._worker.ident is not None:
            raise Lost("session already started")
        self._started = time.monotonic()
        self._worker.start()
        return self

    def _check(self) -> None:
        if self._failure:
            raise Lost(self._failure)
        try:
            if self._guard() == self.surface:
                return
        except Exception:
            pass
        self._invalidate("target lost")
        raise Lost("target lost")

    def _run(self) -> None:
        key = None
        revision = 0
        sequence, stamp = 0, self._started
        try:
            while True:
                self._check()
                seq, captured, image = self._source.read()
                with self._condition:
                    self._pending = True
                self._check()
                if (
                    type(seq) is not int
                    or seq <= sequence
                    or not stamp < captured <= time.monotonic()
                    or image.size != self.surface.size
                    or image.info.get("openadapt_frame_status", "complete")
                    != "complete"
                ):
                    raise Lost("invalid frame")
                sequence, stamp = seq, captured
                pixels = image.convert("RGB")
                digest = hashlib.sha256(pixels.tobytes()).hexdigest()
                phase = self._classify(pixels.copy())
                if phase not in ("ready", "loading", "modal"):
                    raise Lost("unknown phase")
                comparison = digest
                if self._contract:
                    comparison = hashlib.sha256(
                        self._contract.comparison_image(pixels).tobytes()
                    ).hexdigest()
                self._check()
                with self._condition:
                    if self._failure:
                        return
                    if time.monotonic() >= captured + self._age:
                        raise Lost("stale frame")
                    if key != (comparison, phase):
                        revision += 1
                        self._changed = time.monotonic()
                        key = comparison, phase
                    self._pending = False
                    self._latest = Observation(
                        self.surface,
                        self._generation,
                        seq,
                        captured,
                        captured + self._age,
                        digest,
                        revision,
                        phase,
                    )
                    self._pixels = None if phase == "modal" else pixels
                    self._condition.notify_all()
                    if phase == "modal":
                        # Latch the interstitial until stop, even if it disappears.
                        return
                del pixels, image
        except Exception:
            self._invalidate("capture lost")
        finally:
            self._release()

    def _release(self) -> None:
        with self._condition:
            if self._released:
                return
            self._released = True
        self._source.close()

    def stop(self) -> None:
        self._invalidate("stopped")

    def _invalidate(self, reason: str) -> None:
        with self._condition:
            if self._failure:
                return
            self._failure = reason
            self._latest = self._pixels = None
            self._condition.notify_all()
        self._release()

    pause = stop

    def wait(
        self,
        *,
        after: Observation | None = None,
        timeout: float = 1,
        quiet: float = 0,
        since: float = 0,
    ) -> Observation:
        """Latest, next meaningful revision, or ready after a quiet interval.
        A modal interrupts even a stable wait. Silence never extends freshness.
        """
        if (
            not 0 < timeout <= 10
            or not 0 <= quiet < self._age
            or not math.isfinite(since)
        ):
            raise ValueError("invalid wait")
        if after and after.generation != self._generation:
            raise Lost("wrong stream")
        deadline = time.monotonic() + timeout
        while True:
            self._check()
            with self._condition:
                if self._failure:
                    raise Lost(self._failure)
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError
                wake = deadline
                obs = self._latest
                if not self._pending and obs and now < obs.expires_at:
                    if obs.phase == "modal":
                        return obs
                    if obs.captured_at >= since and (
                        after is None or obs.revision > after.revision
                    ):
                        ready_at = max(self._changed, since) + quiet
                        if not quiet or (obs.phase == "ready" and now >= ready_at):
                            return obs
                        if obs.phase == "ready":
                            wake = min(wake, ready_at)
                self._condition.wait(wake - now)

    def changes(self, after: Observation, *, timeout: float) -> Iterator[Observation]:
        """Subscribe with a private cursor and one overall time budget."""
        if not 0 < timeout <= 10:
            raise ValueError("invalid subscription")
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                after = self.wait(after=after, timeout=remaining)
            except TimeoutError:
                return
            yield after
            if after.phase == "modal":
                return

    def inspect(self, obs: Observation, local: Callable[[Image], T]) -> T:
        """Run trusted local analysis on a copy, discard superseded proposals."""
        self._check()
        with self._condition:
            if (
                self._pending
                or self._latest != obs
                or self._pixels is None
                or time.monotonic() >= obs.expires_at
            ):
                raise Lost("expired observation")
            image = self._pixels.copy()
        result = local(image)
        self._check()
        with self._condition:
            if (
                self._pending
                or self._latest != obs
                or time.monotonic() >= obs.expires_at
            ):
                raise Lost("expired observation")
        return result

    def locate(
        self, obs: Observation, template: bytes
    ) -> tuple[int, int, int, int] | None:
        """Advisory Flow anchor match in window pixels, never an input lease."""
        from openadapt_flow.vision.match import find_template

        def match(image: Image) -> tuple[int, int, int, int] | None:
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            found = find_template(
                buf.getvalue(), template, search_region=self.surface.viewport
            )
            return found.region if found else None

        return self.inspect(obs, match)
