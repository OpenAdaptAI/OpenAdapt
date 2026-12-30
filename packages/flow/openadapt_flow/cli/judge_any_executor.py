"""Register the "Judge any executor's write" commands (docs/commands/04-judge-any-executor/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_verify_run(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``verify-run``."""
    p = sub.add_parser(
        "verify-run",
        help=(
            "Read the system of record and rule on an effect that an agent, "
            "script, or person claims it made; writes an unsigned "
            "openadapt.effect-receipt/v1. The executor's own record is "
            "hashed, never trusted"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--verify",
        default=None,
        metavar="YAML",
        help="verify.yaml: verifier wiring and effect contract",
    )
    p.add_argument(
        "--params",
        default=None,
        metavar="JSON",
        help="The authorized task's values the contract binds",
    )
    p.add_argument(
        "--run-record",
        default=None,
        metavar="JSON",
        help="The executor's run record (needs executor_kind)",
    )
    p.add_argument(
        "--authorization-ref",
        default=None,
        help="Opaque id of the authorization in your own system",
    )
    p.add_argument(
        "--baseline",
        default=None,
        metavar="JSON",
        help="Baseline captured before the executor ran",
    )
    p.add_argument(
        "--capture-baseline",
        default=None,
        metavar="JSON",
        help="Read the store now and write a private baseline, then exit",
    )
    p.add_argument(
        "--provenance",
        default=None,
        metavar="JSON",
        help=(
            "Where each parameter came from (openadapt.param-provenance/v1, as "
            "intake writes it). The saved record is then compared with the "
            "source document, not only with --params"
        ),
    )
    p.add_argument(
        "--source",
        action="append",
        default=None,
        metavar="FILE",
        help="A source document the provenance cites (repeatable)",
    )
    p.add_argument(
        "--out", default=None, metavar="DIR", help="Directory for effect-receipt.json"
    )
    p.add_argument(
        "--check",
        default=None,
        metavar="JSON",
        help="Check a signed effect receipt offline instead",
    )
    p.add_argument(
        "--keys",
        default=None,
        metavar="JSON",
        help="Pinned Seal key registry for --check",
    )
    p.add_argument(
        "--accept-outcome",
        action="append",
        default=None,
        choices=[
            "halted_before_effect",
            "reconciliation_required",
            "rejected_policy",
            "failed_platform",
        ],
        help=(
            "With --check: also exit 0 for this outcome when the signature is "
            "genuine (repeatable; no value accepts every outcome)"
        ),
    )
    p.add_argument(
        "--approver",
        default=None,
        metavar="JSON",
        help="Who approved the write: {kind, id, policy_ref}; id is opaque",
    )
    p.add_argument(
        "--remediates",
        default=None,
        metavar="RECEIPT_ID",
        help="receipt_id of an earlier effect receipt this run remediates",
    )
    p.add_argument(
        "--correlation-id",
        default=None,
        metavar="ID",
        help="Your own opaque id linking this receipt to a ticket or trace",
    )
    p.set_defaults(func=main._cmd_verify_run)


def register_serve_reward(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``serve-reward``."""
    p = sub.add_parser(
        "serve-reward",
        help=(
            "Score training episodes by reading the system of record through "
            "an independent oracle. Receipts are self-signed reward receipts, "
            "not Execute Seals. Needs `pip install 'openadapt-flow[reward]'`"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--contract",
        default=None,
        help=(
            "Reward contract bundle directory (contract.json, "
            "required_effects.json, forbidden_effects.json, oracle.json, "
            "optional certificate.json). Defaults to the seeded demo "
            "tier-2 bundle when --seed-mockmed is given."
        ),
    )
    p.add_argument(
        "--port",
        type=int,
        default=8788,
        help="Port (default: 8788)",
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    p.add_argument(
        "--data-dir",
        default=None,
        help="Local data directory (default: ~/.openadapt/reward-ref)",
    )
    p.add_argument(
        "--token",
        default=None,
        help="Bearer token (default: generated on first start in --data-dir)",
    )
    p.add_argument(
        "--seed-mockmed",
        action="store_true",
        help=(
            "Write the synthetic demo reward bundles (tier-2 read-only "
            "SQLite oracle with a calibrated synthetic certificate; tier-0 "
            "screen dump)"
        ),
    )
    p.set_defaults(func=main._cmd_serve_reward)


def register_reconcile(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``reconcile``."""
    __import__("openadapt_flow.cli_reconcile", fromlist=["register"]).register(sub)


def register_expected_reconcile(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``expected-reconcile``."""
    from openadapt_flow.cli_expected_reconcile import register

    register(sub)
