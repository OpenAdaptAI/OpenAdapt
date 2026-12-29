"""OpenAdapt Tray - System tray application for OpenAdapt."""

from typing import TYPE_CHECKING, Any

from openadapt_tray.state import (
    AppState,
    CredentialState,
    CredentialStatus,
    StateManager,
    SyncState,
    TrayState,
)

if TYPE_CHECKING:
    from openadapt_tray.app import TrayApplication, main
    from openadapt_tray.config import TrayConfig
    from openadapt_tray.hosted import CountResult, HostedPoller

__version__ = "0.3.7"

__all__ = [
    "AppState",
    "CountResult",
    "CredentialState",
    "CredentialStatus",
    "HostedPoller",
    "StateManager",
    "SyncState",
    "TrayApplication",
    "TrayConfig",
    "TrayState",
    "main",
]


def __getattr__(name: str) -> Any:
    """Keep the GUI, keyboard and HTTP dependencies out of telemetry imports."""
    if name == "TrayConfig":
        from openadapt_tray.config import TrayConfig

        return TrayConfig
    if name in {"TrayApplication", "main"}:
        from openadapt_tray import app

        return getattr(app, name)
    if name in {"CountResult", "HostedPoller"}:
        from openadapt_tray import hosted

        return getattr(hosted, name)
    raise AttributeError(name)
