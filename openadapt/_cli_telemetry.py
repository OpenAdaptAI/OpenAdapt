"""Usage stats for the ``openadapt`` command. See :mod:`openadapt.telemetry`.

An invocation reports the names of the command, its subcommand and the options
given, how long it took, and its exit code. A name is reported only when it is
in OpenAdapt's own lists of commands and options, so an argument, a path or an
option's value never is, whatever position it was typed in.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import click

from openadapt import telemetry

client = telemetry.Telemetry("cli", "openadapt")


class _Invocation:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.names: dict[str, Any] = {"command": "none", "subcommand": "none"}
        self.error: BaseException | None = None


_current: _Invocation | None = None


def _known(token: str) -> bool:
    return token in telemetry.PROPERTIES["command"]


def _names(command: click.Command | None, args: Sequence[str]) -> dict[str, Any]:
    """The command, its subcommand and its options, as known names only."""
    rest = [str(arg) for arg in args[1:]]
    typed = [arg for arg in rest if not arg.startswith("-")]
    subcommand = "none"
    if isinstance(command, click.Group):
        # Click defines these names. The last one is the operation:
        # ``verify ledger list`` reports ``list``.
        group: click.Command | None = command
        for token in rest:
            group = (
                group.commands.get(token) if isinstance(group, click.Group) else None
            )
            if group is None:
                break
            subcommand = token
    elif typed and rest[0] == typed[0] and command is not None:
        # A command that hands its arguments to another parser. Its first
        # argument is an operation if OpenAdapt has one by that name.
        passes_through = command.context_settings.get("ignore_unknown_options")
        if passes_through and _known(typed[0]):
            subcommand = typed[0]
    options = rest[: rest.index("--")] if "--" in rest else rest
    flags = [arg.partition("=")[0] for arg in options if arg.startswith("--")]
    return {
        "command": str(args[0]) if args else "none",
        "subcommand": subcommand,
        "flags": flags,
    }


@telemetry.quietly
def resolved(command: click.Command | None, args: Sequence[str]) -> None:
    """Report the command the launcher is about to run."""
    if _current is None:
        return
    _current.names = _names(command, args)
    client.capture("cli_command_invoked", _current.names)


def failed(exc: BaseException) -> None:
    """Remember what stopped the command. Click turns it into an exit code."""
    if _current is not None:
        _current.error = exc


def _exit_code(exc: BaseException | None) -> int:
    if exc is None:
        return 0
    code = getattr(exc, "code", 1) if isinstance(exc, SystemExit) else 1
    if code is None:
        return 0
    return code & 0xFF if isinstance(code, int) else 1


@telemetry.quietly
def _finish(run: _Invocation, exc: BaseException | None) -> None:
    code = _exit_code(exc)
    properties = {
        **run.names,
        "exit_code": code,
        "duration_ms": (time.monotonic() - run.started) * 1000,
    }
    if code == 0:
        client.capture("cli_command_completed", properties)
    else:
        properties["error_class"] = run.error or exc
        client.capture("cli_command_failed", properties)


def _silent(argv: Sequence[str]) -> bool:
    """Runs that report nothing: shell completion and ``openadapt telemetry``."""
    if "_OPENADAPT_COMPLETE" in os.environ:
        return True
    return next((a for a in argv if not a.startswith("-")), None) == "telemetry"


def _quiet(argv: Sequence[str]) -> bool:
    options = argv[: argv.index("--")] if "--" in argv else argv
    return "--json" in options or "--quiet" in options


@contextmanager
def invocation(args: Sequence[str] | None = None) -> Iterator[None]:
    """Time one run of the command line and report how it ended.

    ``args`` is what Click was given; without it, the process's own. The
    first-run notice comes first, before anything is sent.
    """
    global _current
    argv = [str(arg) for arg in (sys.argv[1:] if args is None else args)]
    if _current is not None or _silent(argv) or not client.enabled():
        yield
        return
    telemetry.maybe_print_first_run_notice(quiet=_quiet(argv))
    run = _current = _Invocation()
    try:
        yield
    except BaseException as exc:
        _finish(run, exc)
        raise
    else:
        _finish(run, None)
    finally:
        _current = None
