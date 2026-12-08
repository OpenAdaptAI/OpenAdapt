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
