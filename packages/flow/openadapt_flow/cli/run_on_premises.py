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
        print(
            json.dumps(
                [
                    {
                        "preset": w.preset,
                        "owner": w.owner,
                        "title": w.title,
                        "window_id": w.window_id,
                        "pid": w.pid,
                        "width": w.width,
                        "height": w.height,
                    }
                    for w in windows
                ],
                indent=2,
            )
        )
        return 0
    if not windows:
        print("No matching host remote-display windows found.")
        return 0
    for w in windows:
        print(
            f"[{w.preset}] hwnd={w.window_id} pid={w.pid} "
            f"{w.width}x{w.height} owner={w.owner!r} title={w.title!r}"
        )
    return 0


def register_windows(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``windows`` for discovering outside-VDI remote-display windows."""
    p = sub.add_parser(
        "windows",
        help="List local remote-display host windows (Windows App, mstsc, Citrix, Parallels).",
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
