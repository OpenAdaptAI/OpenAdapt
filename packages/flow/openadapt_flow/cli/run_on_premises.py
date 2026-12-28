"""Register the "Run on premises" commands (docs/commands/08-run-on-premises/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_no_outbound(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``no-outbound``."""
    from openadapt_flow.cli_no_outbound import register as _register_no_outbound

    _register_no_outbound(sub)


def register_at_rest(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``at-rest``."""
    main._at_rest_cli.register(sub)


def register_service(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``service``."""
    from openadapt_flow.cli_service import register as _register_service

    _register_service(sub)


def _cmd_windows(args: argparse.Namespace) -> int:
    """List discoverable outside-VDI remote-display host windows."""
    import json

    from openadapt_flow.backends.remote_window_presets import list_host_windows

    windows = list_host_windows(preset=args.preset)
    if args.json:
        print(json.dumps(windows, indent=2))
        return 0
    if not windows:
        print("No matching host remote-display windows found.")
        return 0
    for w in windows:
        print(
            f"[{w.get('preset')}] hwnd={w.get('window_id')} pid={w.get('pid')} "
            f"{w.get('width')}x{w.get('height')} owner={w.get('owner')!r} "
            f"title={w.get('title')!r}"
        )
    return 0


def add_rdp_yield_flags(p: argparse.ArgumentParser) -> None:
    """Register outside-VDI RDP/Citrix, preset, session isolation, and human-yield flags."""
    p.add_argument(
        "--rdp-host",
        default=None,
        metavar="HOST",
        help=(
            "RDP host/IP for --backend rdp (network RDP via FreeRDP). Overrides "
            "backend.rdp_host. Replay/run only: record cannot connect local "
            "Capture to this endpoint. Record inside the remote session, or "
            "capture a local client with --window/--rdp-window."
        ),
    )
    p.add_argument(
        "--rdp-window",
        default=None,
        metavar="OWNER",
        help=(
            "Exact local remote-display window owner/process for --backend "
            "rdp or citrix. On Windows this is the process basename (for "
            "example wfica32); on macOS it is the app owner (for example "
            "'Citrix Viewer'). During record it also scopes local Capture to "
            "that window; during replay/run it overrides backend.rdp_window."
        ),
    )
    p.add_argument(
        "--rdp-window-title",
        default=None,
        metavar="TITLE",
        help=(
            "Exact local remote-display window title used to disambiguate "
            "multiple matching RDP/Citrix client windows. During record it "
            "also scopes local Capture; during replay/run it overrides "
            "backend.rdp_window_title."
        ),
    )
    p.add_argument(
        "--rdp-readiness-text",
        default=None,
        metavar="TEXT",
        help=(
            "Stable text that must be visible in the current remote frame "
            "before input. Required for governed Citrix `run`; overrides "
            "backend.rdp_readiness_text."
        ),
    )
    p.add_argument(
        "--rdp-preset",
        default=None,
        choices=("windows_app", "mstsc", "citrix", "parallels"),
        help=(
            "Declarative host-window preset for outside-VDI remote-display "
            "automation (Microsoft Windows App, mstsc, Citrix Workspace, or "
            "Parallels). Overrides backend.rdp_preset."
        ),
    )
    p.add_argument(
        "--session-id",
        default=None,
        metavar="ID",
        help=(
            "Isolated per-VDI session identifier. Separates state, "
            "checkpoints, and hash-chained local audit logs per remote window."
        ),
    )
    p.add_argument(
        "--human-yield",
        action="store_true",
        help=(
            "Immediately suspend execution when physical mouse or keyboard "
            "input is detected (ignoring synthetic SendInput events) or an "
            "emergency-stop hotkey is pressed."
        ),
    )
    p.add_argument(
        "--pause-on-call",
        action="store_true",
        help=(
            "Automatically pause execution while an active microphone/call "
            "session (Teams, Zoom, Meet, etc.) is detected on the host."
        ),
    )


def start_yield_monitor_for_args(
    args: argparse.Namespace,
    backend: object,
    *,
    backend_cfg: object | None = None,
) -> object:
    """Start and attach a HumanYieldMonitor if requested by CLI flags or backend config."""
    want_input = bool(getattr(args, "human_yield", False)) or bool(
        getattr(backend_cfg, "human_yield", False)
    )
    want_call = bool(getattr(args, "pause_on_call", False)) or bool(
        getattr(backend_cfg, "pause_on_call", False)
    )
    if not (want_input or want_call):
        return None
    from openadapt_flow.runtime.call_presence import EnterpriseCallPauseController
    from openadapt_flow.runtime.human_yield import (
        HumanYieldMonitor,
        Win32LowLevelInputMonitor,
    )

    monitor = HumanYieldMonitor(
        input_source=Win32LowLevelInputMonitor() if want_input else None,
        call_source=EnterpriseCallPauseController.from_env() if want_call else None,
        call_pause_enabled=want_call,
    )
    monitor.start()
    if hasattr(backend, "_yield_monitor"):
        backend._yield_monitor = monitor
    return monitor


def register_windows(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``windows`` for discovering outside-VDI remote-display windows."""
    p = sub.add_parser(
        "windows",
        help="List local remote-display host windows (Windows App, mstsc, Citrix, Parallels).",
        allow_abbrev=False,
    )
    p.add_argument(
        "--preset",
        default=None,
        choices=("windows_app", "mstsc", "citrix", "parallels"),
        help="Filter to a specific remote-display client preset.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit matching host windows as JSON.",
    )
    p.set_defaults(func=_cmd_windows)
