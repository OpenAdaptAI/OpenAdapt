"""What a run on this computer can really do, read from the Flow that runs it.

Flow's deployment config ignores settings it doesn't know, so an older Flow
accepts ``human_yield: true`` and then never watches the mouse. Its version
number doesn't settle the question either: a source checkout and a published
release can share one. This inventory therefore looks at the runtime itself:
the flags its ``run`` command takes, the modules it ships, and the host.

Three things read it, so they can't disagree: Settings and the "Where it runs"
form (over ``get_runtime_capabilities``), and the engine, which refuses a run
that asks for something this computer can't do (:meth:`refusal`).
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature

SCHEMA = "openadapt-desktop.runtime-capabilities/v1"

#: Backend settings that change nothing in a Flow that doesn't know them, the
#: capability each one needs, and the name the person sees for it.
GUARDED_SETTINGS: dict[str, tuple[str, str]] = {
    "human_yield": ("human_yield", "Pause immediately when I move the mouse or type"),
    "pause_on_call": ("pause_on_call", "Auto-pause while a microphone or call is active"),
    "rdp_preset": ("remote_window_presets", "Remote desktop preset"),
}


@dataclass(frozen=True)
class Capability:
    available: bool
    reason: str

    def public(self) -> dict[str, Any]:
        return {"available": self.available, "reason": self.reason}


def requested_settings(backend: Mapping[str, Any]) -> tuple[str, ...]:
    """The guarded settings a merged backend config turns on."""

    return tuple(name for name in GUARDED_SETTINGS if backend.get(name))


class RuntimeCapabilityInventory:
    """Build the report from probes. Every probe can be replaced in a test.

    ``run_flags`` returns the flags Flow's ``run`` command takes and
    ``dry_run`` whether ``replay`` can stop before all input. ``FlowBridge``
    asks the Flow that will do the work and remembers the answer, so only the
    first report starts a process.
    """

    def __init__(
        self,
        *,
        run_flags: Callable[[], frozenset[str]],
        dry_run: Callable[[], bool],
        call_config: Callable[[], Mapping[str, Any]],
        flow_version: Callable[[], str | None],
        feature: Callable[[str], Any] = flow_feature,
        platform: str | None = None,
    ) -> None:
        self._run_flags = run_flags
        self._dry_run = dry_run
        self._call_config = call_config
        self._flow_version = flow_version
        self._feature = feature
        self.platform = platform or sys.platform

    def _has(self, module: str, flag: str) -> bool:
        """The Flow that runs tasks takes the flag, and this build has the module."""

        if flag not in self._run_flags():
            return False
        try:
            self._feature(module)
        except FlowFeatureUnavailable:
            return False
        return True

    def capabilities(self) -> dict[str, Capability]:
        version = self._flow_version()
        flow = f"OpenAdapt Flow {version}" if version else "OpenAdapt Flow"
        lacks = f"This version of Desktop runs {flow}, which can't "
        windows = self.platform == "win32"
        calls = self._has("runtime.call_presence", "--pause-on-call")

        if not windows:
            takeover = Capability(
                False, "Pausing when you move the mouse or type works only on Windows."
            )
        elif not self._has("runtime.human_yield", "--human-yield"):
            takeover = Capability(False, lacks + "pause when you move the mouse or type.")
        else:
            takeover = Capability(True, "A run pauses when you move the mouse or type.")

        if not windows:
            host_audio = Capability(False, "Microphone and camera checks work only on Windows.")
        elif not calls:
            host_audio = Capability(False, lacks + "pause for a call.")
        else:
            host_audio = Capability(True, "A run can check this computer's microphone and camera.")

        graph_zoom = (
            Capability(
                True,
                "A run can check your Teams or Zoom status after you turn it on and save a token.",
            )
            if calls
            else Capability(False, lacks + "pause for a call.")
        )

        return {
            "human_yield": takeover,
            "call_presence_host_audio": host_audio,
            "call_presence_graph_zoom": graph_zoom,
            "pause_on_call": self._pause_on_call(host_audio, graph_zoom),
            "remote_window_presets": (
                Capability(True, "Desktop can list open remote desktop windows and use presets.")
                if self._has("backends.remote_window_presets", "--rdp-preset")
                else Capability(
                    False,
                    lacks + "find remote desktop windows or use presets. "
                    "Enter the window's owner and title instead.",
                )
            ),
            "dry_run": (
                Capability(True, "Check it can stop before OpenAdapt types or clicks anything.")
                if self._dry_run()
                else Capability(False, lacks + "check a workflow without typing or clicking.")
            ),
            "checkpoint_resume": self.checkpoint_resume(),
        }

    def checkpoint_resume(self) -> Capability:
        """Whether a run stopped by a person or a call can go on where it was.

        No Flow keeps a pause that ``resume`` accepts after such a stop, and
        ``resume`` doesn't watch for the person or the call afterwards.
        tests/test_pinned_flow_capabilities.py checks that against the real
        runtime and fails when it changes. Starts no process.
        """

        version = self._flow_version()
        flow = f"OpenAdapt Flow {version}" if version else "OpenAdapt Flow"
        return Capability(
            False,
            f"{flow} can't continue a run from the step where it stopped. "
            "Run the item again from the start.",
        )

    def _pause_on_call(self, host_audio: Capability, graph_zoom: Capability) -> Capability:
        """Whether at least one call check that is turned on works here."""

        if not graph_zoom.available:
            return graph_zoom
        config = self._call_config()
        if host_audio.available and config.get("host_audio_camera"):
            return Capability(True, "A run pauses while the microphone or camera is in use.")
        if config.get("graph_presence_enabled") or config.get("zoom_presence_enabled"):
            return Capability(True, "A run pauses while Teams or Zoom says you're in a call.")
        if host_audio.available:
            return Capability(False, "Turn on a call check in Settings first.")
        return Capability(
            False, f"{host_audio.reason} Turn on Teams or Zoom status in Settings first."
        )

    def report(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "flow_version": self._flow_version(),
            "platform": self.platform,
            "capabilities": {
                name: capability.public() for name, capability in self.capabilities().items()
            },
        }

    def refusal(self, requested: tuple[str, ...]) -> str | None:
        """Why a run that asks for these settings must not start, or ``None``."""

        if not requested:
            return None
        capabilities = self.capabilities()
        for name in requested:
            capability_name, label = GUARDED_SETTINGS[name]
            capability = capabilities[capability_name]
            if not capability.available:
                return (
                    f'"{label}" is on, but it can\'t work here. {capability.reason} '
                    'Nothing was run. Turn it off under "Where it runs" or in the '
                    "deployment settings file to run without it."
                )
        return None


def for_engine(flow_bridge: Any, data_dir: Path) -> RuntimeCapabilityInventory:
    """The inventory for the Flow this engine runs."""

    from openadapt_desktop.call_detection_service import CallDetectionService
    from openadapt_desktop.flow_bridge import _installed_flow_version

    return RuntimeCapabilityInventory(
        # An injected bridge without these probes supports none of it.
        run_flags=getattr(flow_bridge, "run_flags", frozenset),
        dry_run=getattr(flow_bridge, "supports_dry_run", lambda: False),
        call_config=lambda: CallDetectionService(data_dir).get_config(),
        flow_version=_installed_flow_version,
    )


__all__ = [
    "GUARDED_SETTINGS",
    "SCHEMA",
    "Capability",
    "RuntimeCapabilityInventory",
    "for_engine",
    "requested_settings",
]
