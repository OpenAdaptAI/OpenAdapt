"""Operator-bound advisory observations for local stdio authoring."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from openadapt_flow.agent.bridge import BridgeError
from openadapt_flow.vision.live import LiveObservation, Observation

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
        self._lock = threading.Lock()

    def dispatch(self, name: str) -> dict[str, Any]:
        result: dict[str, Any] = {"schema_version": _SCHEMA}
        if name == "stop_observation":
            self.stream.stop()
            return {**result, "status": "stopped"}
        if not self._lock.acquire(blocking=False):
            raise BridgeError("observation busy")
        try:
            if name == "wait_for_change" and self._last is None:
                raise BridgeError("observe_current required")
            obs = self.stream.wait(
                after=self._last if name == "wait_for_change" else None,
                since=self._since,
                quiet=0.1 if name == "wait_for_stable_state" else 0,
            )
            if self._template and obs.phase == "ready":
                result["candidate"] = self.stream.locate(obs, self._template)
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
                "evidence_sha256": obs.evidence_sha256,
                "viewport": obs.surface.viewport,
                "scale": obs.surface.scale,
            }
        except TimeoutError:
            return {**result, "status": "timeout"}
        except Exception:
            raise BridgeError("live observation unavailable") from None
        finally:
            self._lock.release()

    def before_input(self, name: str, arguments: dict[str, Any]) -> None:
        if not self._lock.acquire(blocking=False):
            raise BridgeError("observation busy")
        try:
            try:
                obs = self._last
                if (
                    obs
                    and obs.phase == "ready"
                    and obs.captured_at >= self._since
                    and self.stream.wait(timeout=0.05) == obs
                    and self._preflight(obs, name, dict(arguments)) is True
                    and self.stream.wait(timeout=0.05) == obs
                ):
                    self._since = time.monotonic()
                    return
            except Exception:
                pass
            raise BridgeError("live input preconditions failed")
        finally:
            self._lock.release()
