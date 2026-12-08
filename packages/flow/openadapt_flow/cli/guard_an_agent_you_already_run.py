"""Register the "Guard an agent you already run" commands (docs/commands/11-guard-an-agent-you-already-run/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_shadow(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``shadow``."""
    __import__("openadapt_flow.cli_shadow", fromlist=["register"]).register(sub)


def register_gate(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``gate``."""
    __import__("openadapt_flow.cli_gate", fromlist=["register"]).register(sub)


def register_readiness(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``readiness``."""
    __import__("openadapt_flow.readiness.cli", fromlist=["register"]).register(sub)


def register_learn(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``learn``."""
    __import__("openadapt_flow.learn", fromlist=["register"]).register(sub)


def register_guard(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``guard``."""
    from openadapt_flow.agent_guard.cli import add_parser as _add_guard_parser

    _add_guard_parser(sub)


def register_flight(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``flight``."""
    from openadapt_flow.flight.cli import add_parser as _add_flight_parser

    _add_flight_parser(sub)


def register_hooks(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``hooks``."""
    from openadapt_flow.hooks.cli import add_parser as _add_hooks_parser

    _add_hooks_parser(sub)


def register_plan(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``plan``."""
    from openadapt_flow.txplan.cli import add_parser as _add_plan_parser

    _add_plan_parser(sub)


def register_proxy(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``proxy``."""
    from openadapt_flow.txplan.proxy_cli import add_parser as _add_proxy_parser

    _add_proxy_parser(sub)
