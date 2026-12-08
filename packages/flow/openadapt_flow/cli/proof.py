"""Register the "Proof" commands (docs/commands/07-proof/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_attach_seal(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``attach-seal``."""
    sa = sub.add_parser(
        "attach-seal",
        help="Attach Cloud's signed Execute receipt (the Seal) to a VERIFIED run report",
        allow_abbrev=False,
    )
    sa.add_argument("run_dir", help="Run directory holding a VERIFIED report.json")
    sa.add_argument("--execution-id", required=True, help="Cloud Execute execution id")
    sa.add_argument(
        "--cloud-url",
        default=None,
        help="Cloud base URL (or OPENADAPT_CLOUD_URL; default https://app.openadapt.ai)",
    )
    sa.set_defaults(func=main._cmd_attach_seal)


def register_local_seal(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``local-seal``."""
    from openadapt_flow.cli_local_seal import register as _register_local_seal

    _register_local_seal(sub)


def register_redact_report(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``redact-report``."""
    from openadapt_flow.cli_redact_report import register as _register_redact_report

    _register_redact_report(sub)


def register_encrypt(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``encrypt``, ``seal``."""
    from openadapt_flow.cli_encrypt import register as _register_encrypt

    _register_encrypt(sub, main._cmd_seal)


def register_countersign(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``countersign``."""
    from openadapt_flow.countersign.cli import add_countersign_parser

    add_countersign_parser(sub)


def register_ledger(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``ledger``."""
    from openadapt_flow.run_ledger.cli import register as _register_ledger

    _register_ledger(sub)


def register_receipt(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``receipt``, ``handoff``."""
    __import__("openadapt_flow.cli_receipt", fromlist=["register"]).register(sub)
