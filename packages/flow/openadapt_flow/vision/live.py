"""One local, read-only observation session. No recording or input authority."""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import secrets
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterator, Literal, Protocol, TypeVar

from openadapt_flow.remote_frame_contract import RemoteFrameContract

if TYPE_CHECKING:
    from PIL.Image import Image

T = TypeVar("T")
Bounds = tuple[float, float, float, float]
Phase = Literal["ready", "loading", "modal"]

_REFRESH_INTERVAL_S = 0.1


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _build_comparison_slices(
    width: int,
    height: int,
    volatile_regions: tuple[tuple[int, int, int, int], ...],
) -> tuple[tuple[int, int], ...]:
    """Precompute coalesced non-volatile RGB byte ranges for a fixed geometry."""
    stride = width * 3
    if not volatile_regions:
        return ((0, height * stride),)
    by_row: dict[int, list[tuple[int, int]]] = {}
    for x, y, rw, rh in volatile_regions:
        x0, x1 = max(0, x), min(width, x + rw)
        if x0 >= x1:
            continue
        for row in range(max(0, y), min(height, y + rh)):
            by_row.setdefault(row, []).append((x0, x1))
    slices: list[tuple[int, int]] = []
    for row in range(height):
        base = row * stride
        spans = by_row.get(row)
        if not spans:
            if slices and slices[-1][1] == base:
                slices[-1] = (slices[-1][0], base + stride)
            else:
                slices.append((base, base + stride))
            continue
        spans.sort()
        cursor = 0
        for x0, x1 in spans:
            if x0 > cursor:
                start, end = base + cursor * 3, base + x0 * 3
                if slices and slices[-1][1] == start:
                    slices[-1] = (slices[-1][0], end)
                else:
                    slices.append((start, end))
            if x1 > cursor:
                cursor = x1
        if cursor < width:
            start, end = base + cursor * 3, base + stride
            if slices and slices[-1][1] == start:
                slices[-1] = (slices[-1][0], end)
            else:
                slices.append((start, end))
    return tuple(slices)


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
        if (
            not isinstance(self.session, str)
            or not self.session
            or not isinstance(self.context_epoch, str)
            or not self.context_epoch
            or not isinstance(self.bounds, tuple)
            or len(self.bounds) != 4
            or not isinstance(self.viewport, tuple)
            or len(self.viewport) != 4
            or not _is_strict_int(self.window_id)
            or not _is_strict_int(self.pid)
            or not all(_is_strict_int(v) for v in self.viewport)
            or not all(
                _is_finite_number(v)
                for v in (*self.bounds, self.scale, self.process_start)
            )
        ):
            raise ValueError("invalid observation surface")
        x, y, w, h = self.viewport
        if (
            min(
                self.window_id,
                self.pid,
                self.process_start,
                self.scale,
                self.bounds[2],
                self.bounds[3],
                w,
                h,
            )
            <= 0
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
        from PIL import Image as pil_image

        if self._closed.wait(0.1 if self._sequence else 0):
            raise Lost("closed")
        captured = time.monotonic()
        data = self._grab(self._surface)
        buf = io.BytesIO(data)
        try:
            image = pil_image.open(buf, formats=["PNG"])
            if image.size != self._surface.size or self._closed.is_set():
                image.close()
                raise Lost("invalid screenshot")
            rgb: Image
            if image.mode == "RGB":
                image.load()
                rgb = image
            else:
                rgb = image.convert("RGB")
                image.close()
            self._sequence += 1
            return self._sequence, captured, rgb
        finally:
            buf.close()

    def close(self) -> None:
        self._closed.set()


@dataclass(frozen=True)
class Observation:
    surface: Surface
    generation: str
    sequence: int
    captured_at: float
    expires_at: float
    # Compatibility field name; value is a per-session HMAC, never an unkeyed hash.
    evidence_sha256: str
    revision: int
    phase: Phase
    complete: Literal[True] = True


@dataclass(frozen=True)
class _Frame:
    sequence: int
    captured_at: float
    expires_at: float
    revision: int
    phase: Phase
    evidence: str


class Expired(TimeoutError):
    """An observation is stale or superseded; fresh evidence may be requested."""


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
        remote_display_lsb_tolerance: int = 0,
    ):
        if source.binding != (
            surface.window_id,
            surface.pid,
            surface.process_start,
            surface.bounds,
        ):
            raise ValueError("source does not match authorization")
        if not _is_finite_number(max_age) or not 0 < max_age <= 2:
            raise ValueError("invalid freshness bound")
        if (
            not _is_strict_int(remote_display_lsb_tolerance)
            or remote_display_lsb_tolerance not in (0, 1)
            or (remote_display_lsb_tolerance and contract is None)
        ):
            raise ValueError(
                "remote display tolerance requires a frame contract and at most one LSB"
            )
        self._remote_display_lsb_tolerance = remote_display_lsb_tolerance
        if contract:
            contract.require_geometry(surface.size)
        self.surface = surface
        self._source = source
        self._guard = guard
        self._classify = classify
        self._contract = contract
        self._comparison_slices: tuple[tuple[int, int], ...] | None = (
            _build_comparison_slices(*surface.size, contract.volatile_regions)
            if contract and contract.volatile_regions
            else None
        )
        self._age = max_age
        self._condition = threading.Condition()
        self._frame: _Frame | None = None
        self._latest: Observation | None = None
        self._pixels: Image | None = None
        self._pending = False
        self._matched_from = 0.0
        # Only timestamps, not frame data. A bounded history lets any caller
        # choose its own cutoff without treating that cutoff as a capture.
        self._matching_stamps: deque[float] = deque(maxlen=512)
        self._evidence_key = secrets.token_bytes(32)
        self._started = 0.0
        self._started_flag = False
        self._failure = ""
        self._released = False
        self._generation = uuid.uuid4().hex
        self._worker = threading.Thread(target=self._run, daemon=True)

    def start(self) -> LiveObservation:
        self._check()
        with self._condition:
            if self._failure:
                raise Lost(self._failure)
            if self._started_flag:
                raise Lost("session already started")
            self._started_flag = True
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
            # An exception from an operator guard is a terminal refusal.
            # Do not leak the host error or carry on after a failed proof.
            self._invalidate("target lost")
            raise Lost("target lost") from None
        self._invalidate("target lost")
        raise Lost("target lost")

    def _comparison_digest(self, raw: bytes) -> bytes:
        slices = self._comparison_slices
        if slices is None:
            return hashlib.blake2b(raw, digest_size=32).digest()
        view = memoryview(raw)
        digest = hashlib.blake2b(digest_size=32)
        for start, end in slices:
            digest.update(view[start:end])
        return digest.digest()

    def _comparison_matches(self, baseline: Image, pixels: Image) -> bool:
        # Only opt-in advisory revision matching may ignore codec noise.
        # A per-channel ceiling (not an average) prevents any unmasked
        # meaningful local change from being diluted by the rest of the frame.
        from PIL import ImageChops

        tolerance = self._remote_display_lsb_tolerance
        with ImageChops.difference(baseline, pixels) as difference:
            raw = memoryview(difference.tobytes())
            if self._comparison_slices is None:
                return max(raw, default=0) <= tolerance
            return all(
                max(raw[start:end]) <= tolerance
                for start, end in self._comparison_slices
            )

    def _run(self) -> None:
        try:
            self._capture_loop()
        except Lost as exc:
            self._invalidate(str(exc) or "capture lost")
        finally:
            self._release()

    def _capture_loop(self) -> None:
        key: tuple[bytes | None, Phase] | None = None
        revision = 0
        baseline: Image | None = None
        sequence, stamp = 0, self._started
        try:
            while True:
                self._check()
                seq, captured, image = self._source.read()
                with self._condition:
                    self._pending = True
                self._check()
                now = time.monotonic()
                if (
                    type(seq) is not int
                    or seq <= sequence
                    or not _is_finite_number(captured)
                    or not (
                        (stamp <= captured if sequence == 0 else stamp < captured)
                        and captured <= now
                    )
                    or image.size != self.surface.size
                    or image.info.get("openadapt_frame_status", "complete")
                    != "complete"
                ):
                    raise Lost("invalid frame")
                sequence, stamp = seq, captured
                pixels = image if image.mode == "RGB" else image.convert("RGB")
                phase = self._classify(pixels.copy())
                if phase not in ("ready", "loading", "modal"):
                    raise Lost("unknown phase")
                raw = pixels.tobytes()
                evidence = hmac.digest(self._evidence_key, raw, "sha256").hex()
                comparison = None if phase == "modal" else self._comparison_digest(raw)
                same = key == (comparison, phase) or (
                    self._remote_display_lsb_tolerance
                    and baseline is not None
                    and key is not None
                    and key[1] == phase
                    and self._comparison_matches(baseline, pixels)
                )
                del raw
                self._check()
                with self._condition:
                    if self._failure:
                        return
                    commit_now = time.monotonic()
                    # A complete modal is a terminal safety event, not
                    # an actionable freshness claim. Never discard one just
                    # because local classification consumed the frame budget.
                    if phase != "modal" and commit_now >= captured + self._age:
                        self._pending = False
                        self._frame = self._latest = self._pixels = None
                        key = None
                        baseline = None
                        self._condition.notify_all()
                        continue
                    if phase == "modal" or not same:
                        revision += 1
                        self._matched_from = captured
                        self._matching_stamps.clear()
                        key = (comparison, phase)
                        baseline = (
                            pixels if self._remote_display_lsb_tolerance else None
                        )
                    self._matching_stamps.append(captured)
                    self._pending = False
                    self._frame = _Frame(
                        seq, captured, captured + self._age, revision, phase, evidence
                    )
                    if phase == "modal":
                        self._latest = Observation(
                            self.surface,
                            self._generation,
                            seq,
                            captured,
                            captured + self._age,
                            evidence,
                            revision,
                            phase,
                        )
                        self._pixels = None
                    else:
                        self._latest = None
                        self._pixels = pixels
                    self._condition.notify_all()
                    if phase == "modal":
                        # Latch the interstitial until stop, even if it disappears.
                        return
                del pixels, image
        except Lost:
            raise
        except Exception:
            # Normalize unknown source/classifier errors to a terminal loss.
            # The owning worker handles Lost, invalidates state and releases
            # capture. No exception details (possibly local data) escape.
            raise Lost("capture lost") from None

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
            self._frame = self._latest = self._pixels = None
            self._condition.notify_all()
        self._release()

    pause = stop

    def _same_state(self, frame: _Frame | None, obs: Observation) -> bool:
        return (
            frame is not None
            and obs.generation == self._generation
            and obs.surface == self.surface
            and frame.revision == obs.revision
            and frame.phase == obs.phase
            and frame.sequence >= obs.sequence
            and hmac.compare_digest(frame.evidence, obs.evidence_sha256)
        )

    def _wait_pending_locked(self, deadline: float) -> None:
        while self._pending and not self._failure:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._condition.wait(remaining)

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
            not _is_finite_number(timeout)
            or not _is_finite_number(quiet)
            or not _is_finite_number(since)
            or not 0 < timeout <= 10
            or not 0 <= quiet < self._age
        ):
            raise ValueError("invalid wait")
        if after and after.generation != self._generation:
            raise Lost("wrong stream")
        deadline = time.monotonic() + timeout
        last_refresh = 0.0
        while True:
            self._check()
            refresh = False
            with self._condition:
                if self._failure:
                    raise Lost(self._failure)
                if not self._started_flag:
                    raise Lost("session not started")
                now = time.monotonic()
                frame = self._frame
                if not self._pending and frame is not None and frame.phase == "modal":
                    # A modal may have appeared *during* delivery or an earlier
                    # wait. Report the latched interruption even after the
                    # post-delivery cutoff, without making it fresh or usable.
                    assert self._latest is not None
                    return self._latest
                if now >= deadline:
                    raise Expired("no fresh observation")
                settled = not quiet
                if (
                    quiet
                    and not self._pending
                    and frame is not None
                    and frame.phase == "ready"
                    and frame.captured_at >= since
                ):
                    # Both ends of the quiet interval must be actual
                    # matching captures at or after this caller's cutoff.
                    # The first revision timestamp handles arbitrarily old
                    # cutoffs; the bounded history covers more recent ones.
                    quiet_from = (
                        self._matched_from
                        if self._matched_from >= since
                        else next(
                            (t for t in self._matching_stamps if t >= since),
                            frame.captured_at,
                        )
                    )
                    settled = frame.captured_at >= quiet_from + quiet
                if not self._pending and frame is not None:
                    if (
                        now < frame.expires_at
                        and frame.captured_at >= since
                        and (after is None or frame.revision > after.revision)
                        and settled
                    ):
                        if self._latest is None:
                            self._latest = Observation(
                                self.surface,
                                self._generation,
                                frame.sequence,
                                frame.captured_at,
                                frame.expires_at,
                                frame.evidence,
                                frame.revision,
                                frame.phase,
                            )
                        return self._latest
                request_fresh = getattr(self._source, "request_fresh", None)
                if (
                    not self._pending
                    and callable(request_fresh)
                    and (
                        frame is None
                        or now >= frame.expires_at
                        or frame.captured_at < since
                        or (quiet and frame.phase == "ready" and not settled)
                    )
                    and now - last_refresh >= _REFRESH_INTERVAL_S
                ):
                    refresh = True
                    last_refresh = now
                if not refresh:
                    self._condition.wait(min(deadline - now, _REFRESH_INTERVAL_S))
            if refresh and callable(request_fresh):
                # Source owns capture; request only wakes exact-window sampling.
                try:
                    request_fresh()
                except Exception as exc:
                    self._invalidate("capture refresh failed")
                    raise Lost("capture refresh failed") from exc

    def changes(self, after: Observation, *, timeout: float) -> Iterator[Observation]:
        """Subscribe with a private cursor and one overall time budget."""
        if not _is_finite_number(timeout) or not 0 < timeout <= 10:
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

    def _validate_locked(self, obs: Observation, *, wait_pending: bool = True) -> None:
        if self._failure:
            raise Lost(self._failure)
        if not self._started_flag:
            raise Lost("session not started")
        if wait_pending:
            self._wait_pending_locked(obs.expires_at)
        if self._failure:
            raise Lost(self._failure)
        if (
            self._pending
            or not self._same_state(self._frame, obs)
            or time.monotonic() >= obs.expires_at
        ):
            raise Expired("expired observation")

    def validate(self, obs: Observation) -> Observation:
        """Check exact evidence and surface immediately before delivery."""
        self._check()
        with self._condition:
            self._validate_locked(obs)
        # The host guard is intentionally outside the condition: it may
        # itself cause a new frame to commit, latch a modal, or request Stop.
        # Therefore validate the exact state once more *after* the final
        # guard, without waiting on a pending capture. For input, this final
        # locked check is the admission boundary on the backend owner thread.
        # Capture stays able to latch an interstitial during entered delivery.
        self._check()
        with self._condition:
            self._validate_locked(obs, wait_pending=False)
        return obs

    def inspect(self, obs: Observation, local: Callable[[Image], T]) -> T:
        """Analyze the exact observed pixels and reject stale proposals."""
        self._check()
        with self._condition:
            self._validate_locked(obs)
            if self._pixels is None:
                raise Expired("observation has no inspectable pixels")
            image = self._pixels.copy()
        self._check()
        try:
            result = local(image)
        finally:
            image.close()
        self.validate(obs)
        return result

    def locate(
        self, obs: Observation, template: bytes
    ) -> tuple[int, int, int, int] | None:
        """Advisory Flow anchor match in window pixels, never an input lease."""
        from openadapt_flow.vision.match import find_template_image

        def match(image: Image) -> tuple[int, int, int, int] | None:
            found = find_template_image(
                image, template, search_region=self.surface.viewport
            )
            return found.region if found else None

        return self.inspect(obs, match)
