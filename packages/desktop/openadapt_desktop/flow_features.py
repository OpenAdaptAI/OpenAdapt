"""Flow modules Desktop uses when the installed Flow has them.

Desktop releases against an exact Flow pin that can be older than these
modules. They are loaded when a person uses the feature, by a name built at
run time, so ``tests/test_flow_import_contract.py`` keeps checking what every
build needs. ``test_flow_features.py`` checks these names against the Flow in
this checkout. A build without one says so and does nothing else.
"""

from __future__ import annotations

import importlib
from typing import Any

#: Module path under ``openadapt_flow`` and the names Desktop uses from it.
OPTIONAL_MODULES: dict[str, tuple[str, ...]] = {
    "bundle_validation": ("derive_verified_workflow",),
    "voice_intent": ("build_voice_pack", "parse_voice_intent"),
    "compiler.cleanup": ("propose_cleanup", "protected_positions", "network_writes"),
    "compiler.patch": (
        "CollapseBacktrack",
        "KeepStep",
        "PatchSafetyLinter",
        "PruneStep",
        "WorkflowPatch",
        "apply_patch",
    ),
    "runtime.call_presence": ("HostAudioCameraAdapter",),
    "runtime.human_yield": ("HumanYieldMonitor", "Win32LowLevelInputMonitor"),
    "backends.remote_window_presets": ("REMOTE_WINDOW_PRESETS", "list_host_windows"),
}


class FlowFeatureUnavailable(RuntimeError):
    """The installed Flow is older than the feature a person asked for."""


def flow_feature(name: str) -> Any:
    """Load one optional Flow module, or say plainly that this build lacks it."""

    needed = OPTIONAL_MODULES[name]
    try:
        module = importlib.import_module(".".join(("openadapt_flow", *name.split("."))))
    except ImportError as exc:
        raise FlowFeatureUnavailable(_message()) from exc
    if any(not hasattr(module, item) for item in needed):
        raise FlowFeatureUnavailable(_message())
    return module


def _message() -> str:
    return (
        "The OpenAdapt Flow in this build of Desktop doesn't have this feature. "
        "It needs a newer one."
    )
