"""Register the "Give agents the program" commands (docs/commands/06-give-agents-the-program/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_wrap_dispatch(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``wrap-dispatch``."""
    __import__("openadapt_flow.wrap.dispatch_cli", fromlist=["_"]).register(sub)


def register_emit_skill(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``emit-skill``."""
    p = sub.add_parser(
        "emit-skill",
        help="Emit an Agent Skills folder for a bundle",
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument("--out", required=True, help="Parent directory for the skill folder")
    p.set_defaults(func=main._cmd_emit_skill)


def register_emit_mcp(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``emit-mcp``."""
    p = sub.add_parser(
        "emit-mcp",
        help="Emit a standalone MCP server.py for a bundle",
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument("--out", required=True, help="Path for the generated server.py")
    p.set_defaults(func=main._cmd_emit_mcp)


def register_serve_execute(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``serve-execute``."""
    p = sub.add_parser(
        "serve-execute",
        help=(
            "Host the public Execute v1 HTTP+MCP contract locally. Receipts "
            "are self-signed with a local key. They are not OpenAdapt "
            "production Seals. Needs `pip install 'openadapt-flow[execute]'`"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--port",
        type=int,
        default=8787,
        help="Port (default: 8787)",
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    p.add_argument(
        "--data-dir",
        default=None,
        help="Local data directory (default: ~/.openadapt/execute-ref)",
    )
    p.add_argument(
        "--token",
        default=None,
        help="Bearer token (default: generated on first start in --data-dir)",
    )
    p.add_argument(
        "--seed-mockmed",
        action="store_true",
        help="Write the synthetic demo ok and banner-lie admissions",
    )
    p.add_argument(
        "--config",
        default=None,
        metavar="DEPLOY_YAML",
        help=(
            "Deployment file for bundles recorded off the web (Windows, "
            "macOS, Linux, RDP, Citrix): they run through `openadapt-flow run "
            "--config` on its backend. An admission's own `deployment` wins."
        ),
    )
    p.set_defaults(func=main._cmd_serve_execute)


def register_handoff_list(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``handoff list``."""
    # After any other ``handoff`` verbs: it adds ``list`` to the same group.
    from openadapt_flow.cli_handoff_list import register_handoff_list

    register_handoff_list(sub)
