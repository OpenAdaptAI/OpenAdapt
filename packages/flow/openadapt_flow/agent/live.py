"""Operator-bound advisory observations for local stdio authoring."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, TypeVar

from openadapt_flow.agent.bridge import BridgeError
from openadapt_flow.vision.live import Expired, LiveObservation, Observation

T = TypeVar("T")

TOOLS = {
    "observe_current": "Latest local window evidence. Prefer observe for structural controls.",
    "wait_for_change": "Wait for a meaningful change since the last live observation.",
    "wait_for_stable_state": "Wait for a quiet, ready window. Modal interrupts. Does not verify success.",
    "stop_observation": "Release local capture and discard pixels. Ends live authoring.",
}

_SCHEMA = "openadapt.authoring.perception/v1"


class LiveTools:
    def __init__(
        self,
        stream: LiveObservation,
        *,
        preflight: Callable[[Observation, str, dict[str, Any]], bool],
        template: bytes | None = None,
    ):
        self.stream = stream
        self._preflight = preflight
        self._template = template
        self._last: Observation | None = None
        self._since = 0.0
        self._input_revision: int | None = None
        self._lock = threading.Lock()
        self._active_thread: threading.Thread | None = None
        self._active_operation: str | None = None
        self._stopped = threading.Event()

    def dispatch(self, name: str) -> dict[str, Any]:
        if name not in TOOLS:
            raise BridgeError("unknown observation tool")
        result: dict[str, Any] = {"schema_version": _SCHEMA}
        if name == "stop_observation":
            self.stop()
            return {**result, "status": "stopped"}
        if not self._lock.acquire(blocking=False):
            raise BridgeError("observation busy")
        try:
            self._active_thread = threading.current_thread()
            self._active_operation = "observation"
            if self._stopped.is_set():
                raise BridgeError("live observation stopped")
            if name == "wait_for_change" and self._last is None:
                raise BridgeError("observe_current required")
            obs = self.stream.wait(
                after=self._last if name == "wait_for_change" else None,
                since=self._since,
                quiet=0.1 if name == "wait_for_stable_state" else 0,
            )
            if self._template and obs.phase == "ready":
                result["candidate"] = self.stream.locate(obs, self._template)
            if self._stopped.is_set():
                raise BridgeError("live observation stopped")
            self._last = obs
            # The opaque generation binds the private session and process.
            return {
                **result,
                "status": obs.phase,
                "generation": obs.generation,
                "sequence": obs.sequence,
                "revision": obs.revision,
                "captured_at": obs.captured_at,
                "expires_at": obs.expires_at,
                "complete": obs.complete,
                "changed_since_input": (
                    self._input_revision is not None
                    and obs.revision != self._input_revision
                ),
                "evidence_sha256": obs.evidence_sha256,
                "viewport": obs.surface.viewport,
                "scale": obs.surface.scale,
            }
        except TimeoutError:
            return {**result, "status": "timeout"}
        except BridgeError:
            raise
        except Exception:
            raise BridgeError("live observation unavailable") from None
        finally:
            self._finish_operation_locked()

    def _finish_operation_locked(self) -> None:
        self._active_thread = None
        self._active_operation = None
        if self._stopped.is_set():
            self._last = None
            self._template = None
        self._lock.release()

    @staticmethod
    def _matches_ready_state(current: Observation, obs: Observation) -> bool:
        return (
            current.generation == obs.generation
            and current.surface == obs.surface
            and current.phase == "ready"
            and current.revision == obs.revision
        )

    def stop(self) -> None:
        """Cancel queued inputs and wait for an already-entered delivery to exit.

        Stop is not undo. Set intent before interrupting the observation source;
        acknowledgement is serialized with the backend delivery boundary.
        """
        self._stopped.set()
        try:
            self.stream.stop()
        finally:
            # A trusted guard/preflight callback can request Stop inside
            # either an observation or a delivery. It cannot wait on its own
            # operation or claim an acknowledgement.
            if self._active_thread is threading.current_thread():
                raise BridgeError(
                    f"stop requested inside active {self._active_operation}"
                )
            with self._lock:
                self._last = None
                self._template = None

    def _require_baseline_locked(self, baseline: Observation | None) -> Observation:
        if self._stopped.is_set() or baseline is None or baseline.phase != "ready":
            raise BridgeError("live input preconditions failed")
        if baseline.captured_at < self._since:
            raise BridgeError("observe current post-input evidence first")
        return baseline

    def bind_input(self) -> Observation:
        """Bind the observed revision before an input joins the owner queue."""
        if not self._lock.acquire(blocking=False):
            raise BridgeError("observation busy")
        try:
            return self._require_baseline_locked(self._last)
        finally:
            self._lock.release()

    def _before_input_locked(
        self, name: str, arguments: dict[str, Any], baseline: Observation
    ) -> Observation:
        """Re-ground against the submitted revision on the backend owner."""
        # The latest frame can be refreshed on a static window; a prior
        # observation is only the semantic revision anchor, not fresh evidence.
        deadline = time.monotonic() + 1.0
        for _ in range(3):
            if self._stopped.is_set():
                raise BridgeError("live observation stopped")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                current = self.stream.wait(timeout=remaining, since=self._since)
                if not self._matches_ready_state(current, baseline):
                    raise BridgeError("live input state changed")
                # Never pass the older observation to the host's preflight.
                try:
                    approved = self._preflight(current, name, dict(arguments))
                except TimeoutError as exc:
                    # A host authorization timeout is not expired frame
                    # evidence. Refuse once, rather than asking again and
                    # delivering on a subsequent positive decision.
                    raise BridgeError("live input preflight timed out") from exc
                if approved is not True:
                    raise BridgeError("live input preconditions failed")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                latest = self.stream.wait(timeout=remaining, since=self._since)
                if not self._matches_ready_state(latest, baseline):
                    raise BridgeError("live input state changed")
                if latest.evidence_sha256 != current.evidence_sha256:
                    # Volatile-only refreshes may change the exact evidence
                    # without changing semantic revision. Re-run preflight on
                    # the new frame; never attach it to older evidence.
                    continue
                self.stream.validate(latest)
                if self._stopped.is_set():
                    raise BridgeError("live observation stopped")
                return latest
            except Expired:
                continue
            except BridgeError:
                raise
            except Exception as exc:
                # Preserve a refusal, not a silently ignored backend exception.
                raise BridgeError(
                    "live input observation or preflight unavailable"
                ) from exc
        raise BridgeError("live input evidence did not remain fresh")

    def deliver(
        self,
        name: str,
        arguments: dict[str, Any],
        invoke: Callable[[], T],
        *,
        expected: Observation | None = None,
    ) -> T:
        """Gate and perform one input atomically, on the backend owner thread."""
        if not self._lock.acquire(blocking=False):
            raise BridgeError("observation busy")
        try:
            self._active_thread = threading.current_thread()
            self._active_operation = "delivery"
            baseline = self._require_baseline_locked(
                self._last if expected is None else expected
            )
            current = self._before_input_locked(name, arguments, baseline)
            if self._stopped.is_set():
                raise BridgeError("live observation stopped")
            try:
                return invoke()
            finally:
                # Even a failed or interrupted call might have delivered input.
                # Require a genuinely new post-delivery sample before another
                # action or stability claim, rather than retrying uncertain input.
                self._input_revision = current.revision
                self._since = time.monotonic()
        finally:
            self._finish_operation_locked()
