"""Usage stats for the tray. On unless a person turns them off.

The tray follows the answer saved by OpenAdapt Desktop or
``openadapt telemetry off``. Events carry fixed words
only: never a capture's name, an error's text, an address or a path. The rules
and the sender are in :mod:`openadapt_tray._telemetry_core`.

A recording the tray shows is also reported by the package that made it
(Desktop or Capture), so count recordings by ``package``, not across packages.
"""

from __future__ import annotations

from collections.abc import Callable

from openadapt_tray import _telemetry_core as core
from openadapt_tray.state import TrayState

client = core.Telemetry("tray", "openadapt-tray")

_RECORDING = frozenset(
    {TrayState.RECORDING_STARTING, TrayState.RECORDING, TrayState.RECORDING_STOPPING}
)


def new_session(origin: Callable[[], str] | None = None) -> core.Session:
    """This run of the tray app."""
    client.runner_origin = origin
    return core.Session(client.capture, surface="tray")


def recording_transition(previous: TrayState, current: TrayState) -> None:
    """Report a recording that started, was saved, or failed."""
    if previous == current:
        return
    if current == TrayState.RECORDING and previous != TrayState.RECORDING_STOPPING:
        client.capture("recording_started")
    elif current == TrayState.ERROR and previous in _RECORDING:
        starting = previous == TrayState.RECORDING_STARTING
        code = "start_failed" if starting else "recorder_failed"
        client.capture("recording_failed", {"error_code": code})
    elif (
        current in {TrayState.IDLE, TrayState.COMPILING}
        and previous in _RECORDING
        and previous != TrayState.RECORDING_STARTING
    ):
        # A start that never reached RECORDING was called off, not stopped.
        client.capture("recording_stopped", {"outcome": "completed"})


def opened(view: str) -> None:
    """A menu item or notification opened another window."""
    client.capture("view_navigated", {"view": view})


def sign_in_started() -> None:
    client.capture("cloud_signin_started", {"method": "browser"})


def sync_changed() -> None:
    client.capture("settings_changed", {"setting": "cloud_sync"})
