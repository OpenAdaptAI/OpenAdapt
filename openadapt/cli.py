"""Unified CLI for OpenAdapt ecosystem.

Usage:
    openadapt record --backend <surface> <target> --out rec   # record a workflow
                                    # target: --url for a web app, --window for a desktop app
    openadapt compile rec --out bundle        # compile it
    openadapt flow replay bundle --url <app>        # run it, local, $0
    openadapt flow lint bundle
    openadapt flow certify bundle --policy clinical-write

    openadapt capture start --name my-task
    openadapt capture list
    openadapt capture view <name>

    openadapt train start --capture my-task --model qwen3vl-2b
    openadapt train status
    openadapt train stop

    openadapt eval run --checkpoint model.pt --benchmark waa
    openadapt eval run --agent api-claude --benchmark waa

    openadapt serve --port 8080

    openadapt version
    openadapt doctor
"""

import argparse
import json
import os
import platform
import re
import shlex
import sys
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import Callable, Optional

import click

from openadapt.version import __version__


class _FlowAliasCommand(click.Command):
    """Parse a root alias exactly as the existing ``flow <verb>`` form."""

    def parse_args(self, ctx, args):
        return super().parse_args(ctx, [self.name, *args])


class _FlowFirstGroup(click.Group):
    """Present task names while retaining every original Click command."""

    def parse_args(self, ctx, args):
        # Lift this global switch before Click routes a task. The wrapped
        # command after a literal -- owns its own arguments.
        end = args.index("--") if "--" in args else len(args)
        if "--regulated" in args[:end]:
            args = [
                "--regulated",
                *(a for a in args[:end] if a != "--regulated"),
                *args[end:],
            ]
        return super().parse_args(ctx, args)

    def list_commands(self, ctx):
        from openadapt.cli_tasks import TASKS

        return list(TASKS)

    def format_commands(self, ctx, formatter):
        from openadapt.cli_tasks import TASKS

        with formatter.section("Commands"):
            formatter.write_dl(list(TASKS.items()))
        legacy = [
            (name, command.get_short_help_str())
            for name, command in sorted(self.commands.items())
            if not command.hidden and name not in TASKS
        ]
        if legacy:
            with formatter.section("Legacy commands"):
                formatter.write_dl(legacy)

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (SystemExit, click.exceptions.Exit) as exc:
            code = getattr(exc, "exit_code", getattr(exc, "code", None))
            if code == 0 and ctx.meta.get("alias_help"):
                click.echo("\n" + ctx.meta["alias_help"])
            raise

    def get_command(self, ctx, name):
        from openadapt.cli_tasks import NATIVE_ROUTES, TASKS

        command = super().get_command(ctx, name)
        if command is not None:
            aliases = [
                " ".join(path) for path, old in NATIVE_ROUTES.items() if old == (name,)
            ]
            note = "Also available as: " + ", ".join(aliases) if aliases else ""
            if name == "setup":
                note += "\nOperations: " + ", ".join(
                    path[1] for path in NATIVE_ROUTES if path[0] == "setup"
                )
            if note and note not in (command.epilog or ""):
                command.epilog = "\n".join(filter(None, [command.epilog, note]))
            return command
        # Completion can discover the visible Flow task names too. Execution
        # is routed once by resolve_command after Click consumes root options.
        return (
            self.commands.get("flow")
            if ctx.resilient_parsing and name in TASKS
            else None
        )

    def format_help(self, ctx, formatter):
        if not _python_supported():
            formatter.write(_python_remedy() + "\n\n")
        super().format_help(ctx, formatter)

    def resolve_command(self, ctx, args):
        from openadapt.cli_tasks import alias_help, alias_notice, group_help, translate

        # Click has consumed root options and its root -- delimiter. Route once
        # here, before resolving a child or stripping a leaf's literal --.
        raw = list(args)
        normalize = ctx.token_normalize_func
        root_name = normalize(raw[0]) if raw and normalize else (raw[0] if raw else "")
        if (
            not ctx.resilient_parsing
            and root_name == "verify"
            and raw[1:] in ([], ["-h"], ["--help"])
        ):
            click.echo(
                group_help(ctx.command_path, "verify"), err=len(raw) == 1, nl=False
            )
            ctx.exit(2 if len(raw) == 1 else 0)
        if (
            not ctx.resilient_parsing
            and root_name in {"inspect", "workflow", "services", "research"}
            and raw[1:] in (["-h"], ["--help"])
        ):
            click.echo(group_help(ctx.command_path, root_name), nl=False)
            ctx.exit()
        if (
            not ctx.resilient_parsing
            and root_name == "verify"
            and len(raw) > 1
            and not raw[1].startswith("-")
            and raw[1] not in _verify_operations(self.commands.get("verify"))
            and (
                Path(raw[1]).exists()
                or "/" in raw[1]
                or raw[1].endswith((".json", ".cbor"))
                or _is_seal_link(raw[1])
            )
        ):
            # `openadapt verify <file|folder|link>` checks a receipt; the
            # verify subcommands (serve, ledger, effect, ...) are never paths.
            raw = ["receipt", "verify", *raw[1:]]
        elif (
            not ctx.resilient_parsing
            and root_name == "verify"
            and len(raw) > 2
            and raw[1] == "receipt"
            and raw[2] not in {"verify", "keys", "anchor"}
            and not raw[2].startswith("-")
        ):
            # `openadapt verify receipt <file>` reads as English; it is the
            # same check as `openadapt verify <file>`. Flow's own `receipt
            # verify|keys|anchor` operations keep their spelling.
            raw = ["receipt", "verify", *raw[2:]]
        args = translate(raw, set(self.commands), normalize)
        name = normalize(args[0]) if args and normalize else (args[0] if args else "")
        if not ctx.resilient_parsing:
            from openadapt.regulated import regulated_dispatch

            ctx.with_resource(
                regulated_dispatch([name, *args[1:]], ctx.params["regulated"])
            )
        command = self.commands.get(name)
        if name in {"flow", "wrap"}:
            ctx.meta["task_argv"] = args[1:]
        elif isinstance(command, _FlowAliasCommand):
            # Retain main's native alias parser/callback and its version guard.
            # Both explicit Flow and root aliases preserve the same leaf --.
            ctx.meta["task_argv"] = [command.name, *args[1:]]
        if (
            args == raw
            and command is not None
            and (
                command.context_settings.get("help_option_names") == []
                or raw[:2] == ["verify", "serve"]
            )
        ):
            ctx.meta["alias_help"] = alias_help(raw, ctx.command_path)
        # `openadapt run` or `openadapt replay` is a Flow verb typed without
        # `flow`. Point at the launcher form instead of a bare "No such
        # command" or Click's nearest launcher name (`replay` -> `deploy`).
        if (
            not ctx.resilient_parsing
            and self.get_command(ctx, name) is None
            and name in _flow_verbs()
        ):
            raise click.UsageError(
                f"No such command '{name}'. Did you mean 'openadapt flow {name}'?",
                ctx,
            )
        if not ctx.resilient_parsing and self.get_command(ctx, name) is None:
            # A command this launcher doesn't know may be one a newer
            # openadapt elsewhere on PATH has.
            _warn_about_launcher_conflicts()
        resolved = super().resolve_command(ctx, args)
        if args == raw and not ctx.resilient_parsing:
            alias_notice(raw, ctx.command_path)
        return resolved


def _print_version(ctx: click.Context, _param, value: bool) -> None:
    """``--version``, then any other ``openadapt`` on PATH that would shadow it."""
    if not value or ctx.resilient_parsing:
        return
    click.echo(f"openadapt, version {__version__}")
    _warn_about_launcher_conflicts()
    ctx.exit()


@click.group(cls=_FlowFirstGroup)
@click.option(
    "--regulated",
    is_flag=True,
    help="Require signed, approved local execution with strict privacy controls.",
)
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version and exit.",
)
def main(regulated: bool):
    """Record, compile and run workflows with OpenAdapt.

    Compile a demonstrated workflow into deterministic local replay. Healthy
    runs make no model calls; configured checks can halt on ambiguity. Native
    and remote substrates use platform-specific extras and permissions;
    training/evaluation commands are research.

    \b
    Quick Start (uv fetches Python 3.12 if needed):
        uvx --python 3.12 openadapt@latest quickstart
    Or, on Python 3.11-3.14 (3.11-3.13 on an Intel Mac):
        python -m pip install --upgrade openadapt
        openadapt quickstart

    \b
    Manual Demo Lifecycle:
        openadapt flow demo-record --out rec
        openadapt compile rec --out bundle --name demo
        openadapt flow lint bundle
        openadapt flow certify bundle --policy permissive
        openadapt flow replay bundle --demo-app

    Lint lists the demo's coverage gaps. The demo has warnings, so
    `lint --strict` exits 1 on it.
    The manual demo is runnable but not certified for consequential work.
    Use `openadapt flow tutorial` for the effect-verified first run.

    \b
    Give an MCP client your compiled workflows:
        openadapt agent serve --bundles DIR --mode production
    """
    pass


# =============================================================================
# Flow Commands (the demonstration compiler — flagship path)
# =============================================================================

_FLOW_X11_SONAME_CASE = {
    "xcomposite": "Xcomposite",
    "xdamage": "Xdamage",
    "xfixes": "Xfixes",
    "xrandr": "Xrandr",
}


def _correct_released_flow_x11_sonames() -> None:
    """Correct the four case-sensitive X11 probes in released Flow builds."""
    if sys.platform != "linux":
        return
    try:
        import openadapt_flow._browser_setup as browser_setup
    except ImportError:
        return
    sonames = getattr(browser_setup, "_LINUX_CHROMIUM_SONAMES", None)
    if not isinstance(sonames, (list, tuple)):
        return
    corrected = tuple(_FLOW_X11_SONAME_CASE.get(name, name) for name in sonames)
    setattr(browser_setup, "_LINUX_CHROMIUM_SONAMES", corrected)


# Flow prints its own follow-up commands with the `openadapt-flow` executable
# name. A `uv tool install openadapt` (what https://openadapt.ai/install.sh
# runs) puts only `openadapt` on PATH, so a printed `openadapt-flow record ...`
# fails there. `openadapt flow <verb>` works for every install method.
_FLOW_COMMAND = re.compile(
    r"(?<![\w./\[-])(?<!uvx )openadapt-flow (?=([a-z][a-z-]*)\b)"
)
# Verbs to rewrite when Flow's parser can't be read. Only real Flow verbs are
# rewritten, so a package name or a sentence that mentions Flow stays as is.
_FALLBACK_FLOW_VERBS = frozenset(
    {
        "certify",
        "compile",
        "demo-record",
        "explain",
        "lint",
        "record",
        "replay",
        "run",
        "tutorial",
        "visualize",
    }
)


def _flow_subparsers() -> Optional[dict]:
    """Return the installed Flow's subcommand parsers, or None if unreadable."""
    try:
        import argparse

        from openadapt_flow.__main__ import build_parser

        parser = build_parser()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                return dict(action.choices)
    except Exception:
        pass
    return None


def _flow_verbs() -> frozenset[str]:
    """Return the installed Flow's top-level subcommand names."""
    subparsers = _flow_subparsers()
    return _FALLBACK_FLOW_VERBS if subparsers is None else frozenset(subparsers)


def _flow_tutorial_options() -> Optional[frozenset[str]]:
    """Return the installed Flow tutorial's long options, or None if unreadable."""
    tutorial = (_flow_subparsers() or {}).get("tutorial")
    if tutorial is None:
        return None
    try:
        names = tutorial._option_string_actions
    except AttributeError:
        return None
    return frozenset(name for name in names if name.startswith("--"))


def _launcher_spelling(text: str, verbs: frozenset[str]) -> str:
    """Rewrite printed `openadapt-flow <verb>` commands to `openadapt flow`."""

    def replace(match: re.Match) -> str:
        return "openadapt flow " if match.group(1) in verbs else match.group(0)

    return _FLOW_COMMAND.sub(replace, text)


class _LauncherSpellingStream:
    """Text stream that rewrites Flow's printed commands to launcher form.

    Everything except ``write`` delegates to the wrapped stream, so
    ``isatty``, ``fileno``, ``encoding``, and ``flush`` behave as before.
    """

    def __init__(self, stream, verbs: frozenset[str]):
        self._stream = stream
        self._verbs = verbs

    def write(self, text):
        self._stream.write(_launcher_spelling(text, self._verbs))
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _is_login(argv: list[str]) -> bool:
    """``login`` or ``setup login``, not its help."""
    if argv[:1] == ["login"]:
        rest = argv[1:]
    elif argv[:2] == ["setup", "login"]:
        rest = argv[2:]
    else:
        return False
    return not any(token in ("-h", "--help") for token in rest)


def _option_values(argv: list[str], name: str) -> Optional[list[str]]:
    """Every value of a repeatable ``--name VALUE`` option, or None."""
    values = []
    for index, token in enumerate(argv):
        if token == name and index + 1 < len(argv):
            values.append(argv[index + 1])
        elif token.startswith(name + "="):
            values.append(token[len(name) + 1 :])
    return values or None


def _option_value(argv: list[str], name: str) -> Optional[str]:
    """The value of ``--name VALUE`` or ``--name=VALUE`` in ``argv``, if any."""
    for index, token in enumerate(argv):
        if token == name and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(name + "="):
            return token[len(name) + 1 :]
    return None


def _invoke_flow(argv: list[str]) -> int:
    """Invoke the canonical engine once and return its exit code."""
    if not _python_supported():
        _rerun_with_supported_python()
        _echo_python_remedy()
        return 1
    try:
        from openadapt_flow.__main__ import main as flow_main
    except ImportError:
        click.echo("Error: openadapt-flow not installed.", err=True)
        click.echo("Reinstall with: pip install --upgrade openadapt", err=True)
        return 1

    if os.environ.get("OPENADAPT_REGULATED_MODE") == "1" and argv[:1] in (
        ["run"],
        ["replay"],
        ["resume"],
        ["record"],
        ["compile"],
    ):
        try:
            from openadapt_flow.cli_regulated import enforce_execution  # noqa: F401
        except ImportError:
            click.echo(
                "Regulated mode requires a newer openadapt-flow. Ask IT to update the local engine.",
                err=True,
            )
            return 2

    from contextlib import AbstractContextManager, nullcontext

    alias_context: AbstractContextManager[None]
    try:
        from openadapt_flow.cli_tasks import suppress_alias_notices
    except ImportError:
        alias_context = nullcontext()
    else:
        alias_context = suppress_alias_notices()
    with alias_context:
        _correct_released_flow_x11_sonames()
        if _is_login(argv):
            code = int(flow_main(argv))
            if code == 0:
                from openadapt.seal_claim import after_login

                after_login(
                    _option_value(argv, "--host"),
                    destination_kind=_option_value(argv, "--destination-kind"),
                    trusted_hosts=_option_values(argv, "--trusted-host"),
                )
            return code
        if argv[:1] != ["tutorial"]:
            return int(flow_main(argv))
        # The tutorial is the first-run path and ends by printing next steps.
        # Rewrite only its human-readable output; other verbs can print
        # machine-readable output that must stay byte-for-byte.
        from contextlib import redirect_stdout

        with redirect_stdout(_LauncherSpellingStream(sys.stdout, _flow_verbs())):
            return int(flow_main(argv))


def _run_flow(argv: list[str]) -> None:
    """Delegate to the openadapt-flow CLI, preserving its exit code.

    openadapt-flow exposes an argparse ``main(argv)`` entry point; each
    ``openadapt flow <verb>`` click command reconstructs that verb's argv
    and hands off here so behavior is identical to ``openadapt-flow <verb>``.
    Imported lazily so ``openadapt`` (and ``openadapt flow --help``) work
    even when openadapt-flow isn't installed.
    """
    sys.exit(_invoke_flow(argv))


_DEFAULT_QUICKSTART_DIR = "openadapt-quickstart"

# Oldest and newest interpreter the engine supports. openadapt-flow and
# openadapt-agent publish Requires-Python <3.15 (onnxruntime has no wheels for
# newer Pythons yet), so pyproject.toml installs them only below 3.15 while the
# launcher itself installs on any Python >=3.11. Without that split, pip on a
# newer Python silently backtracks to openadapt 1.3.0, an unrelated
# pre-compiler CLI, as it did on 3.13 and 3.14 before Flow supported them.
# tests/test_python_support.py keeps this range, the dependency markers, the
# classifiers, and the CI guard matrix in step.
_SUPPORTED_PYTHON = ((3, 11), (3, 14))

#: The supported range as printed, for example "3.11\u20133.14".
_SUPPORTED_RANGE = "{}.{}\u2013{}.{}".format(
    *_SUPPORTED_PYTHON[0], *_SUPPORTED_PYTHON[1]
)

# Newest interpreter the engine supports on an Intel Mac. Flow's vision stack
# needs onnxruntime, which publishes no macOS x86_64 wheel for Python 3.14, so
# pyproject.toml leaves the engine out there and pip installs the launcher
# alone (without that clause pip rejected 1.28.0 and fell back to 1.27.0).
_INTEL_MAC_NEWEST_PYTHON = (3, 13)

#: The documented first command: the newest launcher, on a Python the engine
#: supports, with nothing installed first. tests/test_quickstart_command.py
#: keeps README.md, llms.txt and the docs on exactly this spelling.
QUICKSTART_COMMAND = "uvx --python 3.12 openadapt@latest quickstart"

#: Set on the rerun under Python 3.12, so a rerun that still lands on an
#: unsupported Python prints the fix instead of running again.
_PYTHON_RERUN_ENV = "OPENADAPT_PYTHON_RERUN"


def _host_platform() -> str:
    return sys.platform


def _host_machine() -> str:
    return platform.machine()


def _intel_mac() -> bool:
    return _host_platform() == "darwin" and _host_machine() == "x86_64"


def _supported_python() -> tuple[tuple[int, int], tuple[int, int]]:
    """Return the oldest and newest interpreter the engine supports here."""
    oldest, newest = _SUPPORTED_PYTHON
    if _intel_mac():
        newest = min(newest, _INTEL_MAC_NEWEST_PYTHON)
    return oldest, newest


def _supported_range() -> str:
    """Return this host's supported range as printed, for example "3.11\u20133.13"."""
    oldest, newest = _supported_python()
    return "{}.{}\u2013{}.{}".format(*oldest, *newest)


def _python_fix() -> str:
    """Return the uv install steps for the shell this host uses."""
    if _host_platform() == "win32":
        # cmd and PowerShell can't run `curl ... | sh` or the POSIX script.
        installer = (
            '  powershell -ExecutionPolicy ByPass -c "irm '
            'https://astral.sh/uv/install.ps1 | iex"\n'
        )
        script = ""
    else:
        installer = "  curl -LsSf https://astral.sh/uv/install.sh | sh\n"
        script = (
            "\nOr use the installer script: https://raw.githubusercontent.com/"
            "OpenAdaptAI/OpenAdapt/main/packages/flow/scripts/install.sh"
        )
    return (
        "Run it with uv, which downloads Python 3.12 if you don't have it:\n"
        f"  {QUICKSTART_COMMAND}\n"
        "No uv yet? Install it first:\n"
        f"{installer}"
        "To keep OpenAdapt installed: uv tool install --python 3.12 openadapt"
        f"{script}"
    )


def _shell_quote(value) -> str:
    """Quote one argument for pasting into this host's usual shell.

    POSIX shells get ``shlex.quote``. Windows gets the double quotes that cmd
    and PowerShell both read; single quotes reach the program literally there.
    """
    import subprocess

    if _host_platform() == "win32":
        return subprocess.list2cmdline([str(value)])
    return shlex.quote(str(value))


def _pip_install(spec: str) -> str:
    """Return a pip command whose bracketed spec survives cmd, PowerShell and zsh."""
    return f'python -m pip install "{spec}"'


def _python_minor() -> tuple[int, int]:
    """Return this interpreter's ``(major, minor)`` version."""
    return (sys.version_info[0], sys.version_info[1])


def _python_supported() -> bool:
    """Return whether this interpreter is in the engine's supported range."""
    oldest, newest = _supported_python()
    return oldest <= _python_minor() <= newest


def _python_remedy() -> str:
    """Return the plain-language fix for this interpreter."""
    current = "{}.{}".format(*_python_minor())
    supported = _supported_range()
    if _python_supported():
        # A supported interpreter can still refuse installs (PEP 668).
        reason = (
            f"OpenAdapt needs Python {supported} in its own environment. "
            f"This Python {current} is managed by your operating system, so "
            "pip can't add packages to it."
        )
    elif _intel_mac() and _python_minor() <= _SUPPORTED_PYTHON[1]:
        reason = (
            f"OpenAdapt on an Intel Mac needs Python {supported}. This is "
            f"Python {current}, and onnxruntime, which the engine needs, has no "
            f"Intel Mac build for Python {current}, so only the launcher is "
            "installed."
        )
    else:
        reason = (
            f"OpenAdapt needs Python {supported}. This is Python "
            f"{current}, which the OpenAdapt engine doesn't support yet, so "
            "only the launcher is installed."
        )
    return f"{reason}\n{_python_fix()}"


def _echo_python_remedy() -> None:
    """Print the plain-language fix for an unsupported interpreter."""
    click.echo(_python_remedy(), err=True)


def _require_supported_python() -> None:
    """Stop before delegation when this interpreter cannot run the engine.

    On a Python newer than the engine supports, pip installs the launcher
    without the engine (see `_SUPPORTED_PYTHON`). Any command that needs the
    engine stops here with the remedy instead of an ImportError or a
    misleading reinstall hint.
    """
    if not _python_supported():
        _rerun_with_supported_python()
        _echo_python_remedy()
        raise click.exceptions.Exit(1)


def _rerun_command() -> Optional[tuple[list[str], str]]:
    """Under ``uvx`` on an unsupported Python: the same command on 3.12.

    Returns the argv to run and its shell spelling, or None when this isn't a
    ``uvx`` run, uv can't be found, or this already is the rerun. The rerun
    pins this launcher's own release (``openadapt@X.Y.Z``) so it runs the
    same version; a development build reruns ``openadapt@latest``.
    """
    import shutil

    if os.environ.get(_PYTHON_RERUN_ENV) or not _under_uvx():
        return None
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        return None
    pin = __version__ if re.fullmatch(r"\d+\.\d+\.\d+", __version__) else "latest"
    spec = ["--python", "3.12", f"openadapt@{pin}", *sys.argv[1:]]
    shown = " ".join(["uvx", *(_shell_quote(part) for part in spec)])
    return [uv, "tool", "run", *spec], shown


def _rerun_with_supported_python() -> None:
    """Rerun this command with Python 3.12 under ``uvx``; return if it can't.

    ``uvx openadapt@latest quickstart`` on a Python newer than the engine
    supports installs only the launcher. uv can fetch 3.12 itself,
    so the same command runs again with ``--python 3.12`` and its exit code
    becomes this one's. Elsewhere this returns and the caller prints the fix.
    """
    import subprocess

    rerun = _rerun_command()
    if rerun is None:
        return
    argv, shown = rerun
    current = "{}.{}".format(*_python_minor())
    click.echo(
        f"Python {current} can't run the OpenAdapt engine (it needs "
        f"{_supported_range()}), so this runs it with Python 3.12:\n  {shown}",
        err=True,
    )
    try:
        code = subprocess.call(argv, env={**os.environ, _PYTHON_RERUN_ENV: "1"})
    except OSError:
        return
    except KeyboardInterrupt:
        code = 130
    raise click.exceptions.Exit(code)


# openadapt-agent 2.0.1 requires `serve --bundles`. The bundle-free
# `serve --allow-run` that generates and serves the synthetic tutorial ships
# after it, so the quickstart offers that command only when it will work.
_AGENT_TUTORIAL_SERVE_MINIMUM = (2, 0, 2)


def _release_tuple(value: str) -> Optional[tuple[int, int, int]]:
    """Parse a stable ``X.Y.Z`` release, ignoring post and local suffixes."""
    match = re.fullmatch(
        r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?(?:\+[a-zA-Z0-9.-]+)?", value
    )
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def _agent_serves_tutorial() -> bool:
    """Return whether the installed agent bridge can serve the tutorial."""
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    try:
        installed = _release_tuple(dist_version("openadapt-agent"))
    except PackageNotFoundError:
        return False
    return installed is not None and installed >= _AGENT_TUTORIAL_SERVE_MINIMUM


def _transaction_outcome(run_dir: Path) -> Optional[str]:
    """Return the transaction outcome a run recorded, or None if unreadable."""
    import json

    try:
        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    outcome = report.get("transaction_outcome") if isinstance(report, dict) else None
    return outcome if isinstance(outcome, str) else None


def _halted_rerun_result(run_dir: Path) -> str:
    """Say what the halted rerun left behind, from its transaction outcome.

    Only HALTED_BEFORE_EFFECT proves that nothing was written. Any other
    value, a missing report, or an unknown outcome means a save may have gone
    through, so the line tells the reader to check the record and never says
    that a retry is safe.
    """
    outcome = _transaction_outcome(run_dir)
    detail = f"Transaction outcome: {outcome or 'unknown'}."
    if outcome == "HALTED_BEFORE_EFFECT":
        return (
            "Result: Stopped before saving. The engine proved nothing was written. "
            + detail
        )
    return (
        "Result: Check the record. "
        "A save may have gone through, so nothing is retried until a person "
        "checks the record. " + detail
    )


def _is_externally_managed_error(error: BaseException) -> bool:
    """Match pip's PEP 668 externally-managed-environment failure text."""
    return "externally-managed-environment" in str(error)


# Options quickstart parses itself. Click consumes them before passthrough,
# so they only matter here as suggestions for a mistyped flag.
_QUICKSTART_OPTIONS = frozenset(
    {
        "--out",
        "--app",
        "--watch",
        "--open",
        "--headless",
        "--no-restart",
        "--no-break",
        "--verbose",
        "--headed",
        "--break-it",
        "--more",
        "--help",
    }
)


def _refuse_unknown_tutorial_options(args: list[str]) -> None:
    """Stop on a long option that neither quickstart nor Flow's tutorial has.

    Without this, a typo such as ``--brek-it`` reaches the engine, whose
    parser prints its whole ``openadapt-flow`` command list. Names must match
    exactly: an abbreviation that Flow would expand (``--brea``) could change
    what runs without the launcher knowing. When Flow's options can't be read,
    everything forwards unchanged and Flow reports its own error.
    """
    import difflib

    options = _flow_tutorial_options()
    if options is None:
        return
    for token in args:
        name = token.split("=", 1)[0]
        if not name.startswith("--") or name == "--" or name in options:
            continue
        message = f"No such option: {name}."
        close = difflib.get_close_matches(
            name, sorted(options | _QUICKSTART_OPTIONS), n=1
        )
        if close:
            message += f" Did you mean {close[0]}?"
        raise click.UsageError(message)


@contextmanager
def _synthetic_scrub_off():
    """Keep the privacy scrub meant for patient data off the synthetic app.

    The bundled tutorial contains only fixed synthetic data, and an
    unconfigured privacy provider would block it. An operator's explicit
    ``OPENADAPT_FLOW_SCRUB`` is left alone; the default is restored
    afterwards. Encryption at rest keeps Flow's own default: run checkpoints
    are encrypted under the local key.
    """
    scrub = os.environ.get("OPENADAPT_FLOW_SCRUB")
    if scrub in (None, "auto"):
        os.environ["OPENADAPT_FLOW_SCRUB"] = "off"
    try:
        yield
    finally:
        if scrub is None:
            os.environ.pop("OPENADAPT_FLOW_SCRUB", None)
        elif scrub == "auto":
            os.environ["OPENADAPT_FLOW_SCRUB"] = scrub


def _flow_signs_synthetic_with_demo_key() -> bool:
    """Whether the installed Flow signs a synthetic run's receipt with its
    demo key (``demo_signer_for`` and ``receipt_after_run(synthetic=...)``)."""
    import inspect

    try:
        from openadapt_flow.offline_seal import demo_signer_for  # noqa: F401
        from openadapt_flow.receipt_record import receipt_after_run
    except ImportError:
        return False
    try:
        return "synthetic" in inspect.signature(receipt_after_run).parameters
    except (TypeError, ValueError):
        return False


def _quickstart_root(out: Optional[Path]) -> Path:
    if out is None:
        root = Path(_DEFAULT_QUICKSTART_DIR).resolve()
        suffix = 2
        while root.exists():
            root = Path(f"{_DEFAULT_QUICKSTART_DIR}-{suffix}").resolve()
            suffix += 1
        return root
    root = out.expanduser().resolve()
    if root.exists():
        raise click.UsageError(
            f"Output already exists: {root}. Pass --out with a new directory."
        )
    return root


def _quickstart_own(root: Path, url: Optional[str], watch: bool) -> None:
    """`openadapt quickstart --own`: see openadapt/quickstart/own.py."""
    from functools import partial

    from openadapt.quickstart.engine import display_available
    from openadapt.quickstart.own import OwnTaskError, run_own, share_runs

    def ask(prompt: str) -> str:
        return input(prompt)

    from contextlib import nullcontext

    context = _synthetic_scrub_off() if url is None else nullcontext()
    try:
        with context:
            run_own(
                root,
                url=url,
                visible=_watch_window(watch),
                can_record_here=sys.stdin.isatty() and display_available(),
                ask=ask,
                say=click.echo,
                hint=_hint,
                quote=_shell_quote,
                share=partial(share_runs, ask=ask, say=click.echo, command=_hint),
            )
    except OwnTaskError as error:
        raise click.ClickException(str(error)) from error
    except KeyboardInterrupt:
        click.echo(f"\nStopped. Anything written so far is in {root}", err=True)
        raise click.exceptions.Exit(130)


@main.command(
    "quickstart",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    },
)
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        f"Directory for the recording, program, and run reports. Default: "
        f"{_DEFAULT_QUICKSTART_DIR}, suffixed -2, -3, ... when taken."
    ),
)
@click.option(
    "--app",
    type=click.Choice(["mockmed", "openemr"]),
    default="mockmed",
    show_default=True,
    help=(
        "The app to run it in. mockmed is bundled (a few minutes, no Docker). "
        "openemr runs OpenEMR 8.0.0.3 in Docker from a clone of the repository; "
        "the first run downloads and installs it, later runs reuse it."
    ),
)
@click.option(
    "--watch",
    is_flag=True,
    help=(
        "Show the browser window while it runs. By default the browser is "
        "hidden and progress shows in the terminal."
    ),
)
@click.option(
    "--open",
    "open_seal",
    is_flag=True,
    help=(
        "Open your Seal page in the browser at the end. By default the "
        "finale prints a link to it."
    ),
)
@click.option(
    "--no-restart",
    "no_restart",
    is_flag=True,
    help=(
        "Skip the last part, where the runner is stopped partway through a "
        "batch and restarted."
    ),
)
# The old name of --no-restart, kept so existing scripts still work.
@click.option("--no-break", "no_break", is_flag=True, hidden=True)
@click.option(
    "--verbose",
    is_flag=True,
    help="Also print each run's engine detail and report path.",
)
@click.option(
    "--more",
    is_flag=True,
    help=(
        "Print every next step for the last quickstart in this folder (or "
        "--out) and exit. Runs nothing."
    ),
)
@click.option(
    "-y",
    "--yes",
    is_flag=True,
    help="Run straight through without pausing for Enter or prompts.",
)
# --headed is the older spelling of --watch. --headless was the opt-out when
# the window showed by default; hidden is the default now, so it changes
# nothing and is kept so older commands still run.
@click.option(
    "--own",
    is_flag=True,
    help=(
        "Your own task: record it (in the sample app, or your web app "
        "with --url), run it with new inputs, and end with an agent tool."
    ),
)
@click.option(
    "--url",
    default=None,
    help="With --own: your web app's address. Recording opens a browser window.",
)
@click.option(
    "--task",
    type=click.Choice(["night-shift", "calendar-block"]),
    default=None,
    help=(
        "Built-in OS everyday task (no sample app, no login): "
        "night-shift (macOS Night Shift / Windows Night Light) or "
        "calendar-block (parameterized recurring Calendar block)."
    ),
)
@click.option(
    "--title",
    default=None,
    help="With --task calendar-block: Calendar event title.",
)
@click.option(
    "--calendar",
    "calendar_name",
    default=None,
    help="With --task calendar-block: macOS Calendar name (default: Calendar).",
)
@click.option(
    "--start",
    "start_iso",
    default=None,
    help="With --task calendar-block: ISO-8601 start timestamp.",
)
@click.option(
    "--duration",
    "duration_minutes",
    type=int,
    default=None,
    help="With --task calendar-block: duration in minutes (default: 30).",
)
@click.option(
    "--recurrence",
    type=click.Choice(["none", "daily", "weekly", "weekdays"]),
    default=None,
    help="With --task calendar-block: recurrence cadence (default: weekly).",
)
@click.option(
    "--event-uid",
    default=None,
    help=(
        "With --task calendar-block: optional EventKit eventIdentifier to bind "
        "forward and revert checks to one specific event (without --event-uid, "
        "the check matches any event with the same calendar, title, time, and recurrence)."
    ),
)
@click.option(
    "--revert/--no-revert",
    default=True,
    show_default=True,
    help=(
        "With --task: write a revert_verify.yaml check file to run after undoing "
        "the change (withheld when baseline is not confirmed or Night Shift baseline is unreadable)."
    ),
)
@click.option(
    "--probe-baseline",
    is_flag=True,
    default=False,
    help=(
        "With --task calendar-block: run an opt-in read-only macOS EventKit "
        "baseline check (requires Calendars privacy permission)."
    ),
)
@click.option("--headed", is_flag=True, hidden=True)
@click.option("--headless", is_flag=True, hidden=True)
@click.option("--break-it", "break_it", is_flag=True, hidden=True)
@click.pass_context
def quickstart(
    command_ctx: click.Context,
    out: Optional[Path],
    app: str,
    watch: bool,
    open_seal: bool,
    no_restart: bool,
    no_break: bool,
    verbose: bool,
    more: bool,
    yes: bool,
    own: bool,
    url: Optional[str],
    task: Optional[str],
    title: Optional[str],
    calendar_name: Optional[str],
    start_iso: Optional[str],
    duration_minutes: Optional[int],
    recurrence: Optional[str],
    event_uid: Optional[str],
    revert: bool,
    probe_baseline: bool,
    headed: bool,
    headless: bool,
    break_it: bool,
) -> None:
    """Show OpenAdapt a task, then run it, stop it mid-batch and restart it.

    A few minutes, including the first browser start, in a synthetic
    clinic app on this computer. OpenAdapt
    turns one demonstration into a program, runs it on a new note and checks
    the save in the app's database. Then it starts a batch of two notes,
    stops the runner process hard after note 1 saves, and starts it again:
    the restart reads the write ledger on disk, skips note 1, and saves only
    note 2. The program makes no AI calls. Nothing in the output directory is
    overwritten.

    With --app openemr, the same three acts run on OpenEMR 8.0.0.3 in Docker,
    with the certified referral program: referrals registered at once and
    checked in OpenEMR's record, then a referral that matches an existing
    chart, where the program stops before saving. It runs from a clone of the
    repository and needs Docker; without either it says so and exits 2.

    The browser runs hidden, so nothing takes over the screen; --watch shows
    its window. Other flags of the engine tutorial (for example --guided or
    --interactive-record) run that tutorial instead, unchanged.
    """
    if more:
        _quickstart_more(out, app)
        return
    _require_supported_python()
    _bypass_proxy_for_loopback()
    if url is not None and not own:
        raise click.UsageError("--url works with --own.")
    calendar_opts_used = any(
        opt is not None
        for opt in (
            title,
            calendar_name,
            start_iso,
            duration_minutes,
            recurrence,
            event_uid,
        )
    )
    if (calendar_opts_used or probe_baseline) and task != "calendar-block":
        raise click.UsageError(
            "--title, --calendar, --start, --duration, --recurrence, --event-uid, "
            "and --probe-baseline require --task calendar-block."
        )
    if task is not None:
        if own:
            raise click.UsageError("--task cannot be combined with --own.")
        from openadapt.quickstart.everyday import (
            DEFAULT_CALENDAR_NAME,
            DEFAULT_CALENDAR_TITLE,
            DEFAULT_DURATION_MINUTES,
            DEFAULT_RECURRENCE,
            EverydayTaskError,
            run_everyday_task,
        )

        root = _quickstart_root(out)
        try:
            run_everyday_task(
                task,
                root,
                title=title if title is not None else DEFAULT_CALENDAR_TITLE,
                calendar_name=(
                    calendar_name
                    if calendar_name is not None
                    else DEFAULT_CALENDAR_NAME
                ),
                start_iso=start_iso,
                duration_minutes=(
                    duration_minutes
                    if duration_minutes is not None
                    else DEFAULT_DURATION_MINUTES
                ),
                recurrence=(
                    recurrence if recurrence is not None else DEFAULT_RECURRENCE
                ),
                event_uid=event_uid,
                revert=revert,
                probe_baseline=probe_baseline,
                say=click.echo,
            )
        except EverydayTaskError as error:
            raise click.ClickException(str(error)) from error
        return
    if own:
        _quickstart_own(_quickstart_root(out), url, watch or headed)
        return
    _refuse_unknown_tutorial_options(command_ctx.args)
    openemr = _openemr_checkout(command_ctx.args) if app == "openemr" else None
    root = _quickstart_root(out)

    if openemr is None and (command_ctx.args or not _flow_runs_quickstart()):
        # Engine-owned flags (--guided, --interactive-record, and future
        # engine additions) run the engine's own tutorial, as before. So does
        # a Flow older than the pieces the three-act quickstart uses.
        _engine_tutorial(root, out is None, watch or headed, break_it, command_ctx.args)
        return

    from openadapt.quickstart import next_steps, run_quickstart

    visible = _watch_window(watch or headed)
    steps = next_steps(
        _hint,
        _shell_quote,
        openemr is None and _agent_serves_tutorial(),
        keep=_keep_command(),
        shadow=_shadowing_openadapt if _under_uvx() else None,
        offer_publish=None if yes else _quickstart_publish_offer(),
    )
    try:
        with _synthetic_scrub_off():
            outcome = run_quickstart(
                root,
                visible=visible,
                last_act=not (no_restart or no_break),
                verbose=verbose,
                steps=steps,
                interactive=False if yes else None,
                openemr=openemr,
                open_seal=open_seal,
            )
    except KeyboardInterrupt:
        click.echo(f"\nStopped. Anything written so far is in {root}", err=True)
        raise click.exceptions.Exit(130)
    except Exception as error:
        if _is_externally_managed_error(error):
            _echo_python_remedy()
            raise click.exceptions.Exit(1) from error
        if type(error).__name__ in (
            "TutorialError",
            "DurableAuthorityBusy",
            "FixtureError",
            "ScreenCheckError",  # e.g. a Flow that can't mark its run synthetic
        ):
            raise click.ClickException(
                f"The quickstart stopped: {error}\nAnything it wrote is in {root}"
            ) from error
        raise
    restart = outcome.restart
    if (
        outcome.checked != len(outcome.runs)
        or (outcome.broken is not None and not outcome.broken.stopped)
        # A restart that ran and went another way; one that couldn't start
        # (no second process) was skipped, not failed.
        or (restart is not None and not restart.error and not restart.held)
    ):
        raise click.exceptions.Exit(1)


def _watch_window(watch: bool) -> bool:
    """Whether the quickstart shows its browser window (``--watch`` only).

    Linux without X11 or Wayland has nowhere to show a window, so the run
    stays hidden there and says so instead of failing to start the browser.
    """
    if not watch:
        return False
    if _host_platform().startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        click.echo(
            "No display here (DISPLAY and WAYLAND_DISPLAY are unset), so the "
            "browser stays hidden.",
            err=True,
        )
        return False
    return True


def _public_seals_available() -> bool:
    from openadapt.seal_publish import available

    return available()


def _quickstart_publish_offer():
    """The finale's one publish question, or None outside a terminal or under CI.

    Checked in this order, so nothing touches the network unless it could
    ask: CI or no terminal (no offer), an engine that cannot build public
    Seals (no offer), then, at the finale, Cloud's status route with a
    one-second limit. The question is asked only when Cloud answers
    ``{"enabled": true}``; otherwise the finale says nothing about publishing.
    """
    from openadapt.seal_publish import in_ci

    if os.environ.get("OPENADAPT_REGULATED_MODE") == "1":
        return None
    if in_ci() or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    if not _public_seals_available():
        return None

    def offer(run_dirs: list[Path] | Path, say, ask) -> bool:
        from openadapt.seal_publish import (
            PublishError,
            endpoint,
            hosted_seals_live,
            publish_quickstart,
        )

        try:
            if not hosted_seals_live(endpoint()):
                return False
        except PublishError:
            return False
        if isinstance(run_dirs, Path):
            run_dirs = [run_dirs]
        try:
            publish_quickstart(run_dirs, ask=ask, say=say, command=_hint)
        except PublishError as exc:
            say(str(exc))
        except (KeyboardInterrupt, EOFError):
            say("Not published.")
        except Exception as exc:  # noqa: BLE001 - the run already succeeded
            say(f"Not published: {exc}")
        return True

    return offer


def _last_quickstart_root(cwd: Optional[Path] = None) -> Optional[Path]:
    """The newest ``openadapt-quickstart[-N]`` folder here, or None."""
    base = cwd or Path.cwd()
    found = [
        path
        for path in base.glob(f"{_DEFAULT_QUICKSTART_DIR}*")
        if path.is_dir()
        and (
            path.name == _DEFAULT_QUICKSTART_DIR
            or re.fullmatch(rf"{_DEFAULT_QUICKSTART_DIR}-\d+", path.name)
        )
    ]
    return max(found, key=lambda path: path.stat().st_mtime) if found else None


def _quickstart_more(out: Optional[Path], app: str) -> None:
    """``openadapt quickstart --more``: every next step, then exit."""
    from openadapt.quickstart import next_steps
    from openadapt.quickstart.engine import DEMO_KEYS_FILE, SealFacts, is_signed_run
    from openadapt.quickstart.story import Outcome
    from openadapt.quickstart.view import more_lines

    root = out.expanduser().resolve() if out is not None else _last_quickstart_root()
    if root is None:
        root = Path(_DEFAULT_QUICKSTART_DIR).resolve()
    # Any run folder: run 1 may have retried (run-1-retry) or not been checked.
    runs = sorted(p for p in root.glob("run-*") if p.is_dir())
    sealed = any(is_signed_run(p) for p in runs)
    seal_page = next(
        (p / "seal.html" for p in runs if (p / "seal.html").is_file()), None
    )
    # MockMed runs are demo-signed: the printed verify command names the
    # demo key registry the quickstart wrote beside them.
    keys = root / DEMO_KEYS_FILE
    facts = SealFacts("", 1, keys=keys if keys.is_file() else None)
    outcome = Outcome(root=root, seal=facts if sealed else None)
    steps = next_steps(
        _hint,
        _shell_quote,
        app == "mockmed" and _agent_serves_tutorial(),
        keep=_keep_command(),
        shadow=_shadowing_openadapt if _under_uvx() else None,
    )(outcome)
    if not root.is_dir():
        click.echo(f"No quickstart folder here yet. Run: {_hint('quickstart')}")
    for line in more_lines(steps, root, seal_page):
        click.echo(line)


def _openemr_checkout(extra: list[str]) -> Path:
    """The clone's packages/flow for ``--app openemr``, or exit 2 saying why.

    Each missing piece is one line on stderr. Nothing falls back to MockMed.
    """
    from openadapt.quickstart.openemr import (
        checkout_problem,
        docker_problem,
        find_flow_checkout,
    )

    if extra:
        raise click.UsageError(
            f"--app openemr runs the three-act quickstart only; {extra[0]} "
            "belongs to the engine's MockMed tutorial."
        )
    problem = docker_problem()
    flow = find_flow_checkout() if problem is None else None
    problem = problem or checkout_problem(flow)
    if problem is not None or flow is None:
        click.echo(problem, err=True)
        raise click.exceptions.Exit(2)
    return flow


# The oldest Flow with every piece the three-act quickstart uses (shared
# browser, record checks bound to run inputs, the side-by-side page).
_QUICKSTART_FLOW_MINIMUM = (2, 2, 0)


def _flow_runs_quickstart() -> bool:
    """Return whether the installed Flow can run the three-act quickstart."""
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    try:
        installed = _release_tuple(dist_version("openadapt-flow"))
    except PackageNotFoundError:
        return False
    return installed is not None and installed >= _QUICKSTART_FLOW_MINIMUM


def _engine_tutorial(
    root: Path, announce: bool, headed: bool, break_it: bool, extra: list[str]
) -> None:
    """Run the engine's own tutorial with engine-only flags, as before.

    Refused, before anything runs, on a Flow with no demo key (4.2.0 and
    earlier): it can't mark the tutorial's run as synthetic, so a later sweep
    could sign that run with this computer's Seal key.
    """
    if not _flow_signs_synthetic_with_demo_key():
        click.echo(
            "This tutorial needs a newer openadapt-flow, one that marks a run "
            "on its synthetic app. Upgrade it (pip install -U openadapt-flow) "
            "and run this again. Nothing ran.",
            err=True,
        )
        raise click.exceptions.Exit(2)
    if announce:
        click.echo(f"Using output directory: {root}")
    argv = ["tutorial", "--out", str(root), "--name", "local-quickstart"]
    if headed:
        argv.append("--headed")
    if break_it:
        argv.append("--break-it")
    argv.extend(extra)
    try:
        with _synthetic_scrub_off():
            code = _invoke_flow(argv)
    except Exception as error:
        if _is_externally_managed_error(error):
            _echo_python_remedy()
            raise click.exceptions.Exit(1) from error
        raise
    if code:
        raise click.ClickException(
            f"The verified tutorial stopped with exit code {code}. "
            f"Any completed artifacts remain in {root}."
        )
    click.echo(f"\nBundle: {root / 'bundle'}")
    click.echo(f"Run evidence: {root / 'run'}")
    if break_it:
        click.echo(f"Caught-fault evidence: {root / 'run-broken' / 'REPORT.md'}")
        click.echo(_halted_rerun_result(root / "run-broken"))


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _bypass_proxy_for_loopback(env: Optional[dict] = None) -> None:
    """Keep requests to the quickstart's local apps off any HTTP proxy.

    The demo app and its read-backs listen on 127.0.0.1. Python's urllib
    sends those requests to ``HTTP_PROXY`` unless ``NO_PROXY`` names the
    host, so behind a corporate or local proxy the quickstart died with a
    raw ``HTTPError 400`` or a refused connection. Adding the loopback hosts
    to ``NO_PROXY`` and ``no_proxy`` covers this process and every worker it
    starts, and changes nothing for other hosts.
    """
    values = os.environ if env is None else env
    for name in ("NO_PROXY", "no_proxy"):
        current = [h.strip() for h in values.get(name, "").split(",") if h.strip()]
        missing = [h for h in _LOOPBACK_HOSTS if h not in current]
        if missing:
            values[name] = ",".join([*current, *missing])


def _hint(rest: str) -> str:
    """Spell an ``openadapt`` command so it works as printed.

    Under ``uvx`` this process runs from a throwaway environment in uv's cache,
    so the shell may have no ``openadapt`` or an older one that lacks the verb.
    Repeat the ``uvx`` form there, with ``openadapt@latest`` so it reaches the
    newest release (this one or later) and this Python's version; otherwise
    keep the plain command.
    """

    if _under_uvx():
        major, minor = sys.version_info[:2]
        return f"uvx --python {major}.{minor} openadapt@latest {rest}"
    return f"openadapt {rest}"


def _under_uvx() -> bool:
    """True when this process runs from a ``uvx`` throwaway environment."""
    return any(
        "/uv/archive-v" in path or ("uv" in path.lower() and "/archive-v" in path)
        for path in (
            sys.prefix.replace("\\", "/"),
            sys.executable.replace("\\", "/"),
        )
    )


def _keep_command() -> Optional[str]:
    """Under ``uvx``: the command that installs this launcher for good."""
    if not _under_uvx():
        return None
    major, minor = sys.version_info[:2]
    return f"uv tool install --python {major}.{minor} openadapt"


def _launcher_version(path: str, run=None) -> Optional[str]:
    """Ask the ``openadapt`` at ``path`` for its version; None when it can't say."""
    import subprocess

    try:
        result = (run or subprocess.run)(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, _NO_LAUNCHER_CHECK: "1"},
        )
        text = f"{result.stdout} {result.stderr}"
    except Exception:  # noqa: BLE001 - an unrunnable openadapt has no version
        return None
    match = re.search(r"\b(\d+\.\d+\.\d+\S*)", text)
    return match.group(1) if match else None


def _shadowing_openadapt(which=None, run=None) -> Optional[str]:
    """Warn when the shell's ``openadapt`` is another version than this one.

    Under ``uvx`` the printed commands repeat ``uvx`` and reach this version,
    but a person who types plain ``openadapt`` gets whatever is first on PATH,
    for example an older install in a Conda ``bin`` ahead of ``~/.local/bin``.
    A copy of this same version is fine and gets no warning.
    """
    import shutil

    found = (which or shutil.which)("openadapt")
    if not found:
        return None
    version = _launcher_version(found, run)
    if version == __version__:
        return None
    named = f"is {version}" if version else "is an unknown version"
    return (
        f"Your shell's openadapt {named} at {found}; the commands above use "
        "uvx so they run this version."
    )


def _path_launchers(environ=None) -> list[Path]:
    """Every ``openadapt`` executable on PATH, in PATH order (``which -a``)."""
    env = os.environ if environ is None else environ
    names = ["openadapt.exe", "openadapt"] if os.name == "nt" else ["openadapt"]
    found: list[Path] = []
    seen: set[Path] = set()
    for folder in env.get("PATH", "").split(os.pathsep):
        for name in names:
            candidate = Path(folder or ".") / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                real = candidate.resolve()
                if real not in seen:
                    seen.add(real)
                    found.append(candidate)
    return found


def _this_launcher_dir() -> Path:
    return (Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")).resolve()


def _uninstall_fix(path: Path) -> str:
    """How to remove the ``openadapt`` at ``path`` from its own environment."""
    folder = path.parent
    for name in ("python", "python3", "python.exe"):
        python = folder / name
        if python.is_file():
            return (
                f"{_shell_quote(python)} -m pip uninstall openadapt openadapt-flow, "
                "then run: hash -r"
            )
    return (
        f"pip uninstall openadapt openadapt-flow from {folder.parent}, "
        "then run: hash -r"
    )


def _launcher_conflicts(launchers=None, run=None) -> list[str]:
    """Plain warnings when PATH holds another ``openadapt`` that matters.

    Two cases: the first ``openadapt`` on PATH is another version than this
    one (so typing ``openadapt`` runs that one), or a newer ``openadapt`` is
    on PATH than the one running. Each names the paths and versions; the first
    also says how to remove the other install. Copies of this same version
    are fine.
    """
    here = _this_launcher_dir()
    others = [
        path
        for path in (_path_launchers() if launchers is None else launchers)
        if path.parent.resolve() != here
    ]
    if not others:
        return []
    versions = {path: _launcher_version(str(path), run) for path in others}
    lines = []
    first = (_path_launchers() if launchers is None else launchers)[0]
    if first in versions and versions[first] != __version__:
        named = versions[first] or "an unknown version"
        lines.append(
            f"Your shell runs openadapt {named} at {first} before this one "
            f"({__version__}). To remove it: {_uninstall_fix(first)}"
        )
    mine = _release_tuple(__version__)
    for path, version in versions.items():
        theirs = _release_tuple(version or "")
        if mine is not None and theirs is not None and theirs > mine:
            lines.append(
                f"A newer openadapt, {version}, is at {path}; this one is "
                f"{__version__}."
            )
    return lines


#: Set in the environment of every ``openadapt --version`` this check runs, so
#: the child never runs the check itself. Without it, two installs that both
#: carry the check ask each other for their version forever.
_NO_LAUNCHER_CHECK = "OPENADAPT_NO_LAUNCHER_CHECK"


def _warn_about_launcher_conflicts() -> None:
    if os.environ.get(_NO_LAUNCHER_CHECK):
        return
    try:
        lines = _launcher_conflicts()
    except Exception:  # noqa: BLE001 - a PATH check must never break a command
        return
    for line in lines:
        click.echo(line, err=True)


_SECRET_REFERENCE = re.compile(r"^(?:env:[A-Z][A-Z0-9_]*|keychain:[^/\s]+/[^/\s]+)$")
# Flow 1.33 and 1.34 probe four X11 libraries in the wrong case, so on Linux
# they refuse to download Chromium on hosts that have them. 1.35.0 fixed it.
# Launcher 1.22 requires Flow 3.2: `openadapt seal publish` uses its
# public_seal module, and the quickstart's encrypted checkpoints rely on its
# key derivation once per store. Launcher 1.23 requires Flow 3.3: the OpenEMR
# quickstart's referral program checks its date picker against the run's
# clock (`Postcondition.text_clock`), which Flow 3.2 ignores. Launcher 1.24
# requires Flow 4.0 (encryption at rest by default, receipts, handoffs/A2A,
# `openadapt wrap`, and `openadapt flight`). Launcher 1.24.1 requires Flow
# 4.0.1 (encrypted quickstart sealing fix #2683). Launcher 1.27 requires
# Flow 4.1 (the reproducible tutorial compile seed, #2881). Launcher 1.28
# requires Flow 4.2 (the first release that runs on Python 3.13 and 3.14).
_SUPPORTED_FLOW_RANGE = ">=4.2.0,<5.0.0"
_RDP_INSTALL_COMMAND = _pip_install("openadapt[rdp]")
_CHROMIUM_SYSTEM_LIBS_COMMAND = (
    f"{shlex.quote(sys.executable)} -m playwright install-deps chromium"
)


def _supported_flow_version(value: str) -> bool:
    """Return whether a stable Flow version is in the launcher's supported range."""
    parsed = _release_tuple(value)
    return parsed is not None and (4, 2, 0) <= parsed < (5, 0, 0)


# The Python modules each native or remote Flow backend imports when its
# surface opens, by host platform, and the extra that installs them. "*" means
# any host. A host that isn't listed can't open that surface: the macOS and
# Linux bindings install only on their own OS, and Flow's Citrix window client
# exists for macOS (Quartz) and Windows (Win32, through ctypes) hosts only.
_MAC_MODULES = ("AppKit", "Quartz", "ApplicationServices")
_NATIVE_BACKENDS: dict[str, tuple[dict[str, tuple[str, ...]], str]] = {
    "macos": ({"darwin": _MAC_MODULES}, "macos"),
    "linux": ({"linux": ("gi",)}, "linux"),
    "windows": ({"*": ("requests",)}, "windows"),
    "citrix": ({"darwin": _MAC_MODULES, "win32": ()}, "macos"),
}
_HOST_NAMES = {"darwin": "macOS", "linux": "Linux", "win32": "Windows"}


def _native_backend_status(
    backend: str, *, install_command: str | None = None
) -> tuple[str, str]:
    """Check one native or remote backend's Python dependencies on this host.

    Returns ``(status, message)`` with status ``OK``, ``MISSING``, or
    ``UNSUPPORTED``. Modules are located without being imported. Permissions,
    windows, and the target are still checked by Flow when the surface opens.
    """
    from importlib.util import find_spec

    hosts, extra = _NATIVE_BACKENDS[backend]
    host = _host_platform()
    modules = hosts.get(host, hosts.get("*"))
    if modules is None:
        supported = " or ".join(_HOST_NAMES[name] for name in hosts)
        return (
            "UNSUPPORTED",
            f"{backend}: Flow opens this surface from {supported} hosts only, "
            f"and this host is {_HOST_NAMES.get(host, host)}.",
        )
    missing = [name for name in modules if find_spec(name) is None]
    if missing:
        return (
            "MISSING",
            f"{backend}: {', '.join(missing)} not installed. "
            f"Run: {install_command or _pip_install(f'openadapt[{extra}]')}",
        )
    return (
        "OK",
        f"{backend}: its Python dependencies are installed. Flow checks "
        "permissions and the target when that surface opens.",
    )


@main.command("deploy")
@click.option(
    "--backend",
    type=click.Choice(["web", "windows", "macos", "linux", "rdp", "citrix"]),
    default="web",
    show_default=True,
    help="The execution surface that this customer deployment will use.",
)
@click.option(
    "--secret-ref",
    multiple=True,
    help="Secret reference only: env:NAME or keychain:service/item. Never pass a secret value.",
)
def deploy(backend: str, secret_ref: tuple[str, ...]) -> None:
    """Check this host and print the safe Flow/Desktop deployment path.

    This launcher command does not create another runtime or service manager.
    It records no secret value, starts no connector, and does not treat an
    incomplete preflight as a healthy deployment. It composes the installed
    Flow connector, operator console, and repair lifecycle instead.
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version
    from importlib.util import find_spec

    click.echo("OpenAdapt deployment preflight")
    click.echo("=" * 30)
    click.echo("Environment fingerprint:")
    click.echo(f"  platform: {platform.system()} {platform.release()}")
    click.echo(f"  machine: {platform.machine() or 'unknown'}")
    click.echo(f"  python: {platform.python_version()}")
    try:
        flow_version = dist_version("openadapt-flow")
    except PackageNotFoundError:
        flow_version = "not installed"
    click.echo(f"  openadapt-flow: {flow_version}")
    click.echo(f"  requested backend: {backend}")

    # [MISSING] and [UNSUPPORTED] items fail the preflight. [SETUP] items are
    # ones this command can't check, so their count turns a pass into
    # "incomplete" instead of failing a host that may be ready.
    failures = []
    setup_pending = 0
    bad_refs = [value for value in secret_ref if not _SECRET_REFERENCE.fullmatch(value)]
    click.echo("\nSecret references:")
    if not secret_ref:
        click.echo("  [--] none supplied (valid for a local-only preflight)")
    for value in secret_ref:
        if value in bad_refs:
            click.echo("  [INVALID] rejected secret reference (value hidden)")
        elif value.startswith("env:"):
            # Flow refuses an unset or empty variable, so this does too. Only
            # the reference is printed, never the value.
            if os.environ.get(value[len("env:") :]):
                click.echo(f"  [OK] {value} is set in this environment")
            else:
                failures.append(value)
                click.echo(
                    f"  [MISSING] {value} is not set (or is empty) in this environment"
                )
        else:
            setup_pending += 1
            click.echo(
                f"  [SETUP] {value}: this preflight can't check that the "
                "keychain item exists"
            )
    if bad_refs:
        raise click.UsageError(
            "Secret references must use env:NAME or keychain:service/item; "
            "do not pass secret values."
        )

    click.echo("\nHealth checks:")
    if not _python_supported():
        click.echo(
            f"  [UNSUPPORTED] Python {platform.python_version()}; the OpenAdapt "
            f"engine supports Python {_supported_range()}"
        )
        for line in _python_fix().splitlines():
            click.echo(f"     {line}")
        # The engine and Playwright can't install on this interpreter, so the
        # later checks would only suggest a reinstall that can't help here.
        raise click.ClickException(
            f"Preflight failed. Reinstall OpenAdapt with Python {_supported_range()} "
            "as shown above, and then run this command again."
        )
    flow_importable = find_spec("openadapt_flow") is not None
    flow_version_ready = flow_version != "not installed" and _supported_flow_version(
        flow_version
    )
    if flow_importable and flow_version_ready:
        click.echo(
            "  [OK] canonical openadapt-flow engine is installed at a supported version"
        )
    elif not flow_importable or flow_version == "not installed":
        failures.append("flow")
        click.echo("  [MISSING] canonical openadapt-flow engine is not installed")
    else:
        failures.append("flow-version")
        click.echo(
            f"  [UNSUPPORTED] openadapt-flow {flow_version}; this launcher "
            f"requires {_SUPPORTED_FLOW_RANGE}"
        )

    if backend == "web":
        browser_ready = find_spec("playwright") is not None
        if browser_ready:
            click.echo("  [OK] Playwright is installed for the web backend")
        else:
            failures.append("browser")
            click.echo(
                "  [MISSING] the base OpenAdapt install does not contain "
                "Playwright. Run: python -m pip install --upgrade openadapt"
            )
    elif backend == "rdp":
        if find_spec("aardwolf") is not None:
            click.echo("  [OK] RDP transport dependency is installed")
        else:
            failures.append("rdp")
            click.echo(
                "  [MISSING] RDP transport dependency is not installed. Run: "
                + _RDP_INSTALL_COMMAND
            )
    else:
        status, message = _native_backend_status(backend)
        if status != "OK":
            failures.append(backend)
        click.echo(f"  [{status}] {message}")
        setup_pending += 1
        click.echo(
            f"  [SETUP] {backend} target readiness is checked by Flow when the "
            "configured target opens; this guide does not claim it is ready."
        )

    console_ready = all(
        find_spec(name) is not None
        for name in ("fastapi", "uvicorn", "openadapt_types")
    )
    if console_ready:
        click.echo("  [OK] optional local operator console is installed")
    else:
        click.echo("  [--] optional local operator console is not installed")

    if failures:
        raise click.ClickException(
            "Preflight failed. Resolve every [MISSING] and [UNSUPPORTED] item "
            "above before service setup."
        )

    if setup_pending:
        items = "item" if setup_pending == 1 else "items"
        click.echo(
            "\nPreflight incomplete. The installed components passed, but this "
            f"command can't check the {setup_pending} [SETUP] {items} above. "
            "No service was started."
        )
    else:
        click.echo(
            "\nPreflight passed for the installed components. No service was started."
        )
    click.echo("\nGuided deployment path:")
    click.echo(
        "  1. Re-run full host diagnostics: openadapt doctor --backend " + backend
    )
    click.echo("  2. Open the authenticated Cloud connector settings:")
    click.echo("     https://app.openadapt.ai/dashboard/settings/connectors")
    click.echo(
        "     Create the customer-local connector there and put the issued "
        "references in its environment or OS keychain."
    )
    click.echo(
        "  3. Start one governed poll only after authenticated setup: "
        "openadapt flow connector run --profile deployment.yaml --once"
    )
    if console_ready:
        click.echo(
            "  4. Inspect local health, reports, and halt evidence: "
            "openadapt flow console --bundles bundles --runs runs"
        )
        click.echo(
            "     The console is loopback-only and read-only unless you explicitly "
            "enable its governed actions."
        )
    else:
        click.echo("  4. Optional local console setup:")
        click.echo("     " + _pip_install(f"openadapt-flow[console]=={flow_version}"))
        click.echo(
            "     Re-run this preflight after installation before you start the console."
        )
    click.echo(
        "  5. In OpenAdapt Desktop, use the signed-in workspace connection and "
        "open the matching run report; do not use the Desktop view as proof of effect."
    )
    click.echo(
        "  6. Upgrade the launcher and its pinned Flow dependency: "
        "python -m pip install --upgrade openadapt"
    )
    click.echo(
        "  7. Roll back a governed bundle, not an unverified package: "
        "openadapt flow repair rollback --store repair-store"
    )
    click.echo(
        "  8. Uninstall only after retaining required run evidence: "
        "python -m pip uninstall openadapt openadapt-flow"
    )


@main.command(
    "flow",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        # Flow owns its argparse help. Do not let Click consume --help first.
        "help_option_names": [],
    },
)
@click.pass_context
def flow(command_ctx: click.Context) -> None:
    """Run the canonical demonstration compiler and governed runtime.

    Every argument passes to openadapt-flow unchanged. This keeps the launcher
    command list, help, options, validation, and exit codes identical to the
    installed engine version.
    """
    argv = command_ctx.meta.get("task_argv", list(command_ctx.args))
    if argv[:1] == ["qualify"]:
        from openadapt.qualify_local import has_local_flag, run_local_qualify_cli

        if has_local_flag(argv[1:]):
            sys.exit(run_local_qualify_cli(argv[1:]))
    _run_flow(argv)


for _verb, _help in (
    ("record", "Record a workflow. Uses the same options as flow record."),
    ("compile", "Compile a recording. Uses the same options as flow compile."),
    ("run", "Run a bundle with its checks. Uses the same options as flow run."),
    (
        "handoff",
        "Handoffs to other parties: what they recorded, and who follows up.",
    ),
):
    main.add_command(
        _FlowAliasCommand(
            _verb,
            callback=flow.callback,
            help=_help,
            context_settings={
                "ignore_unknown_options": True,
                "allow_extra_args": True,
                "help_option_names": [],
            },
        )
    )


@main.command(
    "login",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def login(command_ctx: click.Context) -> None:
    """Sign in to OpenAdapt Cloud: `openadapt login` (same as `setup login`).

    Every argument passes to `openadapt-flow login` unchanged. After a
    successful sign-in, Seals this computer published are claimed into your
    workspace when Cloud supports it.
    """
    _require_supported_python()
    _run_flow(["login", *command_ctx.args])


@main.command(
    "pull",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def pull(command_ctx: click.Context) -> None:
    """Download a packaged workflow: `openadapt pull openemr/new-referral`.

    `openadapt pull --list` shows what is available. Every argument passes to
    `openadapt-flow pull` unchanged.
    """
    _require_supported_python()
    if "pull" not in _flow_verbs():
        args = list(command_ctx.args)
        if not args or args[0] in ("--help", "-h"):
            click.echo("Usage: openadapt pull <app>/<task> [--out DIR] | --list")
            click.echo("")
            click.echo("Pulling workflows needs a newer openadapt-flow:")
            click.echo("  pip install --upgrade openadapt-flow")
            sys.exit(0)
        click.echo("Error: this openadapt-flow has no `pull` command.", err=True)
        click.echo("Upgrade with: pip install --upgrade openadapt-flow", err=True)
        sys.exit(1)
    _run_flow(["pull", *command_ctx.args])


FIRST_TOOL_GUIDE = "https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/FIRST_TOOL.md"


@main.command("setup")
@click.option(
    "--dry-run", is_flag=True, help="List what setup would change, and change nothing."
)
@click.option("--undo", is_flag=True, help="Reverse what earlier setup runs changed.")
@click.option(
    "--client",
    "only",
    multiple=True,
    type=click.Choice(["claude", "cursor", "codex", "gemini"]),
    help="Set up only this client (repeat for more). Default: every one found.",
)
@click.option(
    "--app",
    "app_config",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "deploy.yaml naming one app (web, desktop, RDP or Citrix). The agent "
        "then teaches saves in that app, each read back with --verify."
    ),
)
@click.option(
    "--verify",
    "verify_config",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="With --app: the verify.yaml that reads the app's system of record.",
)
@click.option(
    "--authorization",
    "authorization",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "With --app: a person's signed teach authorization (openadapt-flow "
        "teach-authorization). Without one, nothing the agent teaches is admitted."
    ),
)
def setup(
    dry_run: bool,
    undo: bool,
    only: tuple[str, ...],
    app_config: Optional[Path],
    verify_config: Optional[Path],
    authorization: Optional[Path],
) -> None:
    """Add OpenAdapt to Claude Code, Cursor, Codex and Gemini CLI.

    For each one installed, register the OpenAdapt MCP server and install a
    skill that tells the agent how to turn an app task into a tool it can call
    again. By default the agent teaches read-only tasks in web apps. With
    --app and --verify it teaches saves in that one app, on the web, the
    desktop, or over RDP or Citrix. Prints every change. Running it again
    changes nothing that is already set up.
    """
    from openadapt.setup_clients import CLIENTS, Setup, app_serve_args, server_command

    _require_supported_python()
    if (app_config is None) != (verify_config is None):
        raise click.UsageError("--app and --verify go together")
    if authorization is not None and app_config is None:
        raise click.UsageError("--authorization needs --app and --verify")
    clients = [c for c in CLIENTS if not only or c.key in only]
    command = (
        server_command(
            serve_args=app_serve_args(app_config, verify_config, authorization)
        )
        if app_config is not None and verify_config is not None
        else server_command()
    )
    run = Setup(home=Path.home(), command=command, say=click.echo, dry_run=dry_run)
    if undo:
        run.undo()
        sys.exit(1 if run.failures else 0)
    found = run.install(clients)
    if not found:
        click.echo(
            "No supported agent found. Install Claude Code, Cursor, Codex or "
            "Gemini CLI, then run openadapt setup again."
        )
        sys.exit(1)
    if dry_run:
        sys.exit(1 if run.failures else 0)
    click.echo(
        "\nNext: restart your agent so it loads OpenAdapt. To try it on a "
        "local example app, run:\n"
        "  openadapt agent example-app\n"
        f"and follow {FIRST_TOOL_GUIDE}\n"
        "Undo with: openadapt setup --undo"
    )
    sys.exit(1 if run.failures else 0)


@main.group("bench")
def bench() -> None:
    """Public benchmarks you can rerun with your own agent."""


def _flow_checkout() -> Optional[Path]:
    """``packages/flow`` of the OpenAdapt checkout this runs from, if any.

    The benchmarks need their compose files and case sets, which live in the
    repository, not in the installed package.
    """
    here = Path(__file__).resolve().parents[1]
    for root in (here, *Path.cwd().resolve().parents, Path.cwd().resolve()):
        flow = root / "packages" / "flow"
        if (flow / "benchmark" / "fhir_medplum" / "public" / "run.py").is_file():
            return flow
    return None


@bench.command(
    "medplum",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,
)
@click.pass_context
def bench_medplum(ctx: click.Context) -> None:
    """Your agent writes to a local Medplum; OpenAdapt checks every write.

    Options go to the runner; `openadapt bench medplum --help` lists them.
    Needs Docker and an OpenAdapt checkout (see
    packages/flow/benchmark/fhir_medplum/public/README.md).
    """
    import subprocess

    _require_supported_python()
    flow = _flow_checkout()
    if flow is None:
        click.echo(
            "Error: run this from an OpenAdapt checkout "
            "(git clone https://github.com/OpenAdaptAI/OpenAdapt).",
            err=True,
        )
        sys.exit(1)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            p for p in (str(flow), os.environ.get("PYTHONPATH", "")) if p
        ),
    }
    cmd = [sys.executable, "-m", "benchmark.fhir_medplum.public.run", *ctx.args]
    sys.exit(subprocess.run(cmd, env=env).returncode)


@main.group("verify")
def verify() -> None:
    """Verify writes against the system of record, for any agent.

    Around each write your agent makes, it gets a verified receipt or a
    refusal, never an unverified success. Python agents use the SDK
    (`from openadapt.verify import ...`); any MCP client uses `openadapt
    verify serve`.
    """


@verify.command("serve")
@click.option(
    "--contracts",
    "contracts",
    required=True,
    type=click.Path(file_okay=False),
    help="Folder of write contracts (<name>.yaml, openadapt.verify/v1).",
)
@click.option(
    "--state",
    "state",
    default=None,
    type=click.Path(file_okay=False),
    help="Where baselines and receipts go (default ~/.openadapt/verify).",
)
def verify_serve(contracts: str, state: Optional[str]) -> None:
    """Serve verify_contracts, verify_begin, verify_check and verify_recheck
    over MCP (stdio)."""
    _require_supported_python()
    try:
        from openadapt_flow.agent.cli import main as agent_main
    except ImportError:
        click.echo("Error: the OpenAdapt engine is not installed.", err=True)
        click.echo("Reinstall with: pip install --upgrade openadapt", err=True)
        sys.exit(1)
    _protected_ledger_requested()
    argv = ["serve", "--verify", contracts]
    if state:
        argv += ["--verify-state", state]
    sys.exit(int(agent_main(argv) or 0))


@verify.command(
    "draft",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,
)
@click.pass_context
def verify_draft(ctx: click.Context) -> None:
    """Draft a write contract with a model; admit it only if OpenAdapt
    qualifies it on a sandbox.

    `openadapt verify draft --describe openapi.json --trace demo.har
    --task task.yaml --sandbox sandbox.yaml --out DIR`. The model (key from
    ANTHROPIC_API_KEY) works at setup only; an admitted contract runs with no
    model calls. `--help` lists every option.
    """
    _require_supported_python()
    draft_main = _optional_engine_entrypoint(
        ctx, ("openadapt_flow.verify_draft.draft",)
    )
    if draft_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no verify draft command.",
            err=True,
        )
        click.echo("Upgrade with: pip install --upgrade openadapt", err=True)
        sys.exit(2)
    sys.exit(int(draft_main(list(ctx.args)) or 0))


def _protected_ledger_requested() -> bool:
    name = "OPENADAPT_LEDGER_AUTHORITY_CONFIG"
    if name not in os.environ:
        return False
    from openadapt_flow import write_ledger

    if getattr(write_ledger, "PROTECTED_LEDGER_CONFIG_ENV", None) != name:
        raise click.ClickException("ledger_authority_unsupported")
    return True


@contextmanager
def _ledger_hold_error():
    """Report a named integrity hold without an operator traceback."""
    try:
        yield
    except RuntimeError as exc:
        from openadapt_flow import write_ledger

        held = getattr(write_ledger, "LedgerIntegrityHeld", None)
        if isinstance(held, type) and isinstance(exc, held):
            raise click.ClickException(str(exc)) from None
        raise


def _write_ledger(folder: Optional[str]):
    """The uncertain-write ledger (default ~/.openadapt/ledger)."""
    _require_supported_python()
    try:
        from openadapt_flow.write_ledger import FileLedger, Ledger, default_ledger
    except ImportError:
        click.echo("Error: the OpenAdapt engine is not installed.", err=True)
        sys.exit(1)
    with _ledger_hold_error():
        if _protected_ledger_requested():
            return default_ledger(root=folder)
        return Ledger(FileLedger(folder)) if folder else default_ledger()


_LEDGER_OPTION = click.option(
    "--ledger",
    "ledger_dir",
    default=None,
    type=click.Path(file_okay=False),
    help="Ledger folder (must match the configured protected journal, if set).",
)


@verify.group("ledger")
def verify_ledger() -> None:
    """Writes whose outcome isn't known yet, held so they aren't sent twice.

    Every verified write goes through the ledger. A write that may have
    landed, or was refuted, is held: no worker sends it again until a
    read-back resolves it (`reconcile`) or a person checks the record
    (`release`). The ledger holds no record values.
    """


@verify_ledger.command("list")
@_LEDGER_OPTION
def verify_ledger_list(ledger_dir: Optional[str]) -> None:
    """Show held and open writes: key, state, when it began, outcome.

    Also each provisional CONFIRMED whose recheck is still owed, with its due
    time, so a recheck isn't lost when the server that holds it restarts.
    """
    ledger = _write_ledger(ledger_dir)
    with _ledger_hold_error():
        rows = ledger.unresolved()
        owed = ledger.rechecks_owed()
    if not rows and not owed:
        click.echo("No held or open writes. No rechecks owed.")
        return
    for key, attempt in owed:
        click.echo(
            f"{key}  recheck-owed  began {attempt.begun.get('at')}  "
            f"due {attempt.recheck_owed}  by {attempt.begun.get('actor_kind')}:"
            f"{attempt.begun.get('actor_id')}"
        )
    for key, attempt in rows:
        outcome = (attempt.resolved or {}).get("outcome", "-")
        state = "review" if attempt.review else ledger.state(attempt)
        click.echo(
            f"{key}  {state:<11}  began {attempt.begun.get('at')}  "
            f"outcome {outcome}  by {attempt.begun.get('actor_kind')}:"
            f"{attempt.begun.get('actor_id')}"
        )


@verify_ledger.command("reconcile")
@click.option(
    "--contracts",
    "contracts",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Folder of write contracts (<name>.yaml) the writes were made under.",
)
@click.argument("key", required=False)
@_LEDGER_OPTION
def verify_ledger_reconcile(
    contracts: str, key: Optional[str], ledger_dir: Optional[str]
) -> None:
    """Read held writes back and resolve the ones the store now settles."""
    from openadapt_flow.verifier import Contract, VerifierError, reconcile

    ledger = _write_ledger(ledger_dir)
    by_digest = {}
    for path in sorted(Path(contracts).glob("*.y*ml")):
        try:
            contract = Contract.load(path)
        except VerifierError as exc:
            click.echo(f"Error: contract {path.name}: {exc}", err=True)
            sys.exit(2)
        by_digest[contract.identity] = contract
    with _ledger_hold_error():
        rows = [(k, a) for k, a in ledger.unresolved() if key is None or k == key]
    if key is not None and not rows:
        click.echo(f"Error: no held or open write with key {key}", err=True)
        sys.exit(2)
    for k, attempt in rows:
        held_contract = by_digest.get(str(attempt.begun.get("contract")))
        if held_contract is None:
            click.echo(f"{k}  skipped: its contract isn't in {contracts}")
            continue
        try:
            with _ledger_hold_error():
                state = reconcile(held_contract, k, ledger=ledger)
        except VerifierError as exc:
            click.echo(f"{k}  skipped: {exc}")
            continue
        click.echo(f"{k}  {state}")


@verify_ledger.command("release")
@click.argument("key")
@click.option("--by", "by", required=True, help="Who checked the record.")
@click.option("--reason", "reason", required=True, help="What they found.")
@click.option(
    "--found",
    "found",
    required=True,
    type=click.Choice(["absent", "landed"]),
    help="absent: the write isn't in the store, so it may be sent again. "
    "landed: it is, so it is never sent again.",
)
@_LEDGER_OPTION
def verify_ledger_release(
    key: str, by: str, reason: str, found: str, ledger_dir: Optional[str]
) -> None:
    """Release a held write after a person checked the record."""
    from openadapt_flow.write_ledger import LedgerError

    ledger = _write_ledger(ledger_dir)
    try:
        ledger.release(key, by=by, reason=reason, found=found)
    except LedgerError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    click.echo(f"{key}  released by {by} (found {found})")


@main.command(
    "shadow",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.pass_context
def shadow(command_ctx: click.Context) -> None:
    """Check each write your agent makes against the system of record.

    Never blocks or changes a write; writes report.html and report.json.
    Every argument passes to `openadapt flow shadow`; its options are listed
    by `openadapt flow shadow --help`.
    """
    if "shadow" not in _flow_verbs():
        click.echo(
            "Error: the installed openadapt-flow has no shadow command.", err=True
        )
        click.echo("Upgrade with: pip install --upgrade openadapt", err=True)
        sys.exit(2)
    _run_flow(["shadow", *command_ctx.args])


#: `openadapt flow flight` options that take a value, and flags. Click drops
#: the "--" before CMD, so the launcher puts it back after these.
FLIGHT_VALUE_OPTIONS = frozenset(
    {
        "--task-id",
        "--out",
        "--label",
        "--gate",
        "--approval-timeout",
        "--cdp",
        "--guard-config",
        "--guard-task",
        "--max-cost-usd",
        "--safe-label",
        "--known-value",
        "--ui-allowlist",
    }
)
FLIGHT_FLAGS = frozenset(
    {
        "--no-scrub",
        "--i-accept-unscrubbed",
        "--allow-unenforced-egress",
        "--no-egress-block",
        "--json",
        "-h",
        "--help",
    }
)


def _flight_argv(args: list[str]) -> list[str]:
    """``args`` with "--" restored before CMD, so CMD's options stay CMD's."""
    out: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in FLIGHT_VALUE_OPTIONS:
            out.extend(args[index : index + 2])
            index += 2
        elif token in FLIGHT_FLAGS or token.split("=", 1)[0] in FLIGHT_VALUE_OPTIONS:
            out.append(token)
            index += 1
        else:
            return [*out, "--", *args[index:]]
    return out


@main.command(
    "flight",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def flight(command_ctx: click.Context) -> None:
    """Record any agent you already run, and hold its saves for a person.

    `openadapt flight [OPTIONS] -- CMD ...` meters and prices the agent's
    model calls, scrubs text and PNG/JPEG/GIF/BMP/TIFF/WEBP screenshots before they leave the
    machine, blocks other egress on macOS, logs its actions and writes
    flight.json. Every argument passes to
    `openadapt flow flight`; its options are listed by
    `openadapt flight --help`. With an openadapt-flow older than 3.5.0 it
    says so and exits 4.
    """
    if "flight" not in _flow_verbs():
        installed = _installed_flow_version()
        needs = (
            f"openadapt flight needs openadapt-flow >= {FLIGHT_MIN_FLOW} "
            f"(installed: {installed}). Upgrade with: pip install --upgrade openadapt"
        )
        if any(arg in ("-h", "--help") for arg in command_ctx.args):
            # Help is always there; it says what is missing.
            click.echo(command_ctx.get_help())
            click.echo("\n" + needs)
            return
        click.echo("Error: " + needs, err=True)
        sys.exit(FLIGHT_ENGINE_TOO_OLD_EXIT)
    _run_flow(["flight", *_flight_argv(list(command_ctx.args))])


#: The first openadapt-flow release with the flight verb.
FLIGHT_MIN_FLOW = "3.5.0"
#: Exit status of `openadapt flight` when the installed Flow has no flight
#: verb (not argparse's 2, which means a bad option).
FLIGHT_ENGINE_TOO_OLD_EXIT = 4


def _installed_flow_version() -> str:
    from importlib import metadata

    try:
        return metadata.version("openadapt-flow")
    except metadata.PackageNotFoundError:
        return "not installed"


def _optional_engine_entrypoint(command_ctx: click.Context, modules: tuple[str, ...]):
    """Show pure help for absent commands; preserve installed-engine failures."""
    targets = {
        ".".join(parts[:end])
        for module in modules
        for parts in (module.split("."),)
        for end in range(1, len(parts) + 1)
    }
    try:
        loaded = [import_module(module) for module in modules]
    except ModuleNotFoundError as exc:
        if exc.name not in targets:
            raise
        if list(command_ctx.args) in (["--help"], ["-h"]):
            click.echo(command_ctx.get_help())
            command_ctx.exit(0)
        return None
    return loaded[-1].main


@main.command(
    "kernel",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def kernel(command_ctx: click.Context) -> None:
    """Run the minimal commit-boundary and shadow-to-autopilot runtime.

    An optional alpha extra: pip install 'openadapt[kernel]'
    """
    kernel_main = _optional_engine_entrypoint(command_ctx, ("openadapt_kernel.cli",))
    if kernel_main is None:
        click.echo(
            "Error: openadapt-kernel is not installed. It is an optional "
            "alpha extra. Install with: pip install 'openadapt[kernel]'",
            err=True,
        )
        sys.exit(2)
    sys.exit(int(kernel_main(list(command_ctx.args)) or 0))


@main.command(
    "mcpify",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        # openadapt_verify.mcpify owns its argparse help.
        "help_option_names": [],
    },
)
@click.pass_context
def mcpify(command_ctx: click.Context) -> None:
    """Serve compiled workflow packs or JIT plans as a local MCP server."""
    mcpify_main = _optional_engine_entrypoint(command_ctx, ("openadapt_verify.mcpify",))
    if mcpify_main is None:
        click.echo(
            "Error: openadapt-verify is not installed. "
            "Install it with: pip install openadapt-verify",
            err=True,
        )
        sys.exit(2)
    sys.exit(int(mcpify_main(list(command_ctx.args)) or 0))


@main.command(
    "hooks",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def hooks(command_ctx: click.Context) -> None:
    """Check a coding agent's writes to declared systems of record."""
    _require_supported_python()
    hooks_main = _optional_engine_entrypoint(command_ctx, ("openadapt_flow.hooks.cli",))
    if hooks_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no hooks command.", err=True
        )
        sys.exit(2)
    sys.exit(int(hooks_main(list(command_ctx.args)) or 0))


@main.command(
    "plan",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def plan(command_ctx: click.Context) -> None:
    """Legacy (superseded by `openadapt kernel`): dry-run a batch of writes to external systems."""
    _require_supported_python()
    plan_main = _optional_engine_entrypoint(command_ctx, ("openadapt_flow.txplan.cli",))
    if plan_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no plan command.", err=True
        )
        sys.exit(2)
    sys.exit(int(plan_main(list(command_ctx.args)) or 0))


@main.command(
    "proxy",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def proxy(command_ctx: click.Context) -> None:
    """Legacy (superseded by `openadapt kernel`): hold database credentials for preview/apply/undo."""
    _require_supported_python()
    proxy_main = _optional_engine_entrypoint(
        command_ctx, ("openadapt_flow.txplan.proxy_cli",)
    )
    if proxy_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no proxy command.", err=True
        )
        sys.exit(2)
    args = list(command_ctx.args)
    # Click drops a bare "--"; restore it from argv so the agent's arguments stay its own.
    if "--" in sys.argv and "--" not in args:
        tail = sys.argv[sys.argv.index("--") + 1 :]
        if tail and args[-len(tail) :] == tail:
            args = args[: -len(tail)] + ["--"] + tail
    sys.exit(int(proxy_main(args) or 0))


@main.command(
    "wrap",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def wrap(command_ctx: click.Context) -> None:
    """Run an agent task, then reuse its checked compiled tool."""
    _require_supported_python()
    wrap_main = _optional_engine_entrypoint(command_ctx, ("openadapt_flow.wrap.cli",))
    if wrap_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no wrap command.", err=True
        )
        sys.exit(2)
    argv = command_ctx.meta.get("task_argv", list(command_ctx.args))
    sys.exit(int(wrap_main(argv) or 0))


@main.command(
    "test",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        # openadapt_flow.agent_test owns its argparse help.
        "help_option_names": [],
    },
)
@click.pass_context
def agent_test_command(command_ctx: click.Context) -> None:
    """Test an agent on real apps with planted faults, for CI.

    Runs any agent against stateful scenarios on an app in local containers
    (OpenEMR, Dolibarr, EspoCRM), plants faults on its saves, grades the
    app's database, and gates against a stored baseline. Every argument
    passes to openadapt_flow.agent_test unchanged.
    """
    _require_supported_python()
    test_main = _optional_engine_entrypoint(
        command_ctx, ("openadapt_flow.agent_test.cli",)
    )
    if test_main is None:
        click.echo(
            "Error: this openadapt-flow installation has no test command.", err=True
        )
        sys.exit(2)
    sys.exit(int(test_main(list(command_ctx.args)) or 0))


@main.command(
    "agent",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        # The agent bridge owns its argparse help.
        "help_option_names": [],
    },
)
@click.pass_context
def agent(command_ctx: click.Context) -> None:
    """Serve compiled workflows to an MCP client (openadapt-agent).

    Every argument passes to openadapt-agent unchanged. Use this form where
    only `openadapt` is on PATH, as after `uv tool install openadapt` or
    pipx, which keep the `openadapt-agent` executable inside the tool's own
    environment. Nothing is written to stdout before the bridge starts, so an
    MCP client can launch this command directly.
    """
    _require_supported_python()
    agent_main = _optional_engine_entrypoint(command_ctx, ("openadapt_agent.cli",))
    if agent_main is None:
        click.echo("Error: openadapt-agent is not installed.", err=True)
        click.echo("Reinstall with: pip install --upgrade openadapt", err=True)
        sys.exit(1)
    sys.exit(int(agent_main(list(command_ctx.args)) or 0))


@main.command(
    "handoff",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def handoff(command_ctx: click.Context) -> None:
    """Hand a result to another agent with its run's receipt, and verify one.

    `send FILE --run RUN_DIR` attaches the run's receipt (inline, `--detached`
    beside the file, or `--post URL` to a webhook). `verify FILE.handoff.json`
    checks it against your pinned keys and says who signed it, what was
    checked, and that a valid signature proves who signed, not that the claim
    is true. Also available as `openadapt verify handoff`.
    """
    _require_supported_python()
    args = list(command_ctx.args)
    if args[:1] in ([], ["-h"], ["--help"]):
        click.echo(command_ctx.get_help())
        sys.exit(0 if args else 2)
    sys.exit(_invoke_flow(["handoff", *args]))


@main.group("audit")
def audit() -> None:
    """Sample verified runs for statistical compliance spot-checks."""


@audit.command("sample")
@click.option(
    "--receipts-dir",
    "--input",
    "receipts_dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Path to receipts directory or JSONL ledger (default: ~/.openadapt/verify).",
)
@click.option(
    "--rate",
    default=0.05,
    type=float,
    show_default=True,
    help="Fraction of eligible runs to sample, in (0.0, 1.0].",
)
@click.option(
    "--count",
    default=None,
    type=int,
    help="Explicit number of runs to sample instead of using --rate.",
)
@click.option(
    "--min-samples",
    default=None,
    type=int,
    help="Minimum number of runs to sample (capped at eligible count).",
)
@click.option(
    "--max-samples",
    default=None,
    type=int,
    help="Maximum number of runs to sample.",
)
@click.option(
    "--since",
    default=None,
    type=str,
    help="Include only runs at or after this ISO date/timestamp or window (e.g. 7d, 24h).",
)
@click.option(
    "--seed",
    default=None,
    type=str,
    help="Deterministic seed for reproducible sampling (omit for cryptographic random sampling).",
)
@click.option(
    "--status",
    default="verified".upper(),
    type=str,
    show_default=True,
    help="Run status filter (case-insensitive, comma-separated, or ALL).",
)
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Write an audit_sample_v1 manifest to a JSON or JSONL file.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print the audit_sample_v1 manifest as JSON to stdout.",
)
@click.option(
    "--exclude-already-sampled",
    "exclude_paths",
    multiple=True,
    type=click.Path(path_type=Path),
    help="Exclude run IDs and digests already in a prior manifest or ledger (repeatable).",
)
def audit_sample(
    receipts_dir: Optional[Path],
    rate: float,
    count: Optional[int],
    min_samples: Optional[int],
    max_samples: Optional[int],
    since: Optional[str],
    seed: Optional[str],
    status: str,
    out_path: Optional[Path],
    as_json: bool,
    exclude_paths: tuple[Path, ...],
) -> None:
    """Draw a random statistical spot-check sample of verified runs."""
    from openadapt.audit_sample import (
        DEFAULT_RECEIPTS_DIR,
        AuditSampleError,
        format_sample_table,
        sample_runs,
        write_sample_manifest,
    )

    source = receipts_dir if receipts_dir is not None else DEFAULT_RECEIPTS_DIR
    try:
        result = sample_runs(
            source,
            rate=rate,
            count=count,
            min_samples=min_samples,
            max_samples=max_samples,
            since=since,
            seed=seed,
            status=status,
            exclude_already_sampled=exclude_paths,
        )
    except AuditSampleError as exc:
        raise click.BadParameter(str(exc)) from None

    if out_path is not None:
        write_sample_manifest(result.manifest, out_path)

    if as_json:
        click.echo(json.dumps(result.manifest, indent=2))
    else:
        click.echo(format_sample_table(result.manifest))
        if out_path is not None:
            click.echo(f"\nManifest written to {out_path}")


@audit.command("status")
@click.argument("verdicts_path", type=click.Path(path_type=Path))
@click.option(
    "--alpha-max",
    default=0.05,
    type=float,
    show_default=True,
    help="Highest acceptable share of wrong signed commits, in (0, 1).",
)
@click.option(
    "--delta",
    default=0.05,
    type=float,
    show_default=True,
    help="Upper bound on the chance that the halt or certify test is wrong, in (0, 1).",
)
@click.option(
    "--arl",
    default=500.0,
    type=float,
    show_default=True,
    help="Least mean number of commits before a false regression alarm, above 1.",
)
@click.option(
    "--sample-rate",
    default=0.05,
    type=float,
    show_default=True,
    help="Sample rate to suggest while the workflow is on probation or certified.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print the audit_status_v1 summary as JSON.",
)
def audit_status(
    verdicts_path: Path,
    alpha_max: float,
    delta: float,
    arl: float,
    sample_rate: float,
    as_json: bool,
) -> None:
    """Decide halt, certify or keep sampling from recorded reviewer verdicts.

    VERDICTS_PATH is a JSONL file with one row per signed commit, in signing
    order, with the commit's sample rate, whether it was sampled, and the
    verdict once reviewed. Certification and rate bounds require a constant,
    content-independent sample rate; when recorded rates vary across commits,
    only the ht regression alarm runs and certification stays off. Fixed-size
    `audit sample` manifests are refused.
    """
    from openadapt.audit_sample import (
        AuditSampleError,
        evaluate_audit_verdicts,
        load_audit_verdicts,
    )

    for name, value in (("--alpha-max", alpha_max), ("--delta", delta)):
        if not 0.0 < value < 1.0:
            raise click.BadParameter(f"must be in (0, 1), got {value}", param_hint=name)
    if not 1.0 < arl < float("inf"):
        raise click.BadParameter(f"must be above 1, got {arl}", param_hint="--arl")
    if not 1e-9 <= sample_rate <= 1.0:
        raise click.BadParameter(
            f"must be in [1e-9, 1], got {sample_rate}", param_hint="--sample-rate"
        )
    try:
        summary = evaluate_audit_verdicts(
            load_audit_verdicts(verdicts_path),
            alpha_max=alpha_max,
            delta=delta,
            arl=arl,
            sample_rate=sample_rate,
        )
    except AuditSampleError as exc:
        raise click.ClickException(f"{verdicts_path}: {exc}") from None

    if as_json:
        click.echo(json.dumps(summary, indent=2, sort_keys=True))
        return
    click.echo(
        f"Mode: {summary['mode']}, next sample rate {summary['next_sample_rate']:g}\n"
        f"{summary['n_flagged']} flagged of {summary['n_resolved']} reviewed, "
        f"{summary['n_pending']} pending, {summary['n_commits']} commits\n"
        f"Flag rate between {summary['obs_lower']:.4f} and "
        f"{summary['obs_upper']:.4f} (target {alpha_max:g}, reviewers assumed correct)"
    )
    if not summary["consistent"]:
        click.echo("Verdicts fit no single rate; the rate may have changed.")


@main.group("trust")
def trust() -> None:
    """Manage customer-owned Ed25519 signing keys."""


@trust.command("init")
@click.option(
    "--key-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="User-level directory for trust metadata and 0600 key storage (default: ~/.openadapt/trust).",
)
@click.option(
    "--storage",
    type=click.Choice(["auto", "keychain", "file"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Private key storage backend.",
)
@click.option(
    "--owner",
    default="customer",
    show_default=True,
    type=str,
    help="Owner label stored in trust metadata.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite an existing trust key in the target directory.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print trust key metadata as JSON.",
)
def trust_init_cmd(
    key_dir: Optional[Path],
    storage: str,
    owner: str,
    force: bool,
    as_json: bool,
) -> None:
    """Generate a customer-owned Ed25519 keypair outside mutable bundle directories."""
    from openadapt.trust_init import (
        TrustInitError,
        init_trust_key,
        interactive_session,
    )

    interactive = interactive_session()
    try:
        result = init_trust_key(
            key_dir=key_dir,
            storage=storage.lower(),
            force=force,
            owner=owner,
            interactive=interactive,
        )
    except TrustInitError as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(f"Initialized trust key {result.key_id}")
        click.echo(f"  Fingerprint: {result.fingerprint_sha256}")
        click.echo(f"  Storage:     {result.storage_backend}")
        if result.private_key_path:
            click.echo(f"  Private key: {result.private_key_path} (mode 0600)")
        click.echo(f"  Public key:  {result.public_key_path}")
        click.echo(f"  Metadata:    {result.metadata_path}")
        if storage.lower() == "auto" and not interactive:
            click.echo(
                "No terminal to answer a keystore prompt, so the key is in a "
                "0600 file. To keep a new key in the OS keystore instead, run "
                "`openadapt trust init --storage keychain --force` in a terminal."
            )


@main.group("prepare")
def prepare() -> None:
    """Review prepare cards on this computer; only the decision is shared."""


@prepare.command("serve")
@click.option(
    "--dir",
    "root",
    default=None,
    type=click.Path(path_type=Path),
    help="Card directory (default: ~/.openadapt/prepare).",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Loopback address to listen on; other addresses are refused.",
)
@click.option("--port", default=8765, show_default=True, type=int, help="Port.")
@click.option(
    "--actor-role",
    default="clinic_staff",
    show_default=True,
    help="Reviewer role recorded with each decision.",
)
def prepare_serve_cmd(
    root: Optional[Path], host: str, port: int, actor_role: str
) -> None:
    """Serve the sign-off page on this computer only (loopback)."""
    from openadapt.local_prepare import (
        LocalPrepareServer,
        PrepareError,
        default_root,
    )

    try:
        server = LocalPrepareServer(
            root or default_root(), host=host, port=port, actor_role=actor_role
        )
    except (ValueError, PrepareError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Open {server.session_url}")
    click.echo("Card details stay on this computer. Press Ctrl-C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()


@main.command("cohort-receipt")
@click.option(
    "--worklist",
    default=None,
    type=click.Path(path_type=Path),
    help="Batch worklist JSON or JSONL file.",
)
@click.option(
    "--audit-sample",
    "audit_sample_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Optional audit_sample_v1 JSON manifest from `openadapt audit sample`.",
)
@click.option(
    "--receipts-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Optional receipts directory or JSON/JSONL ledger to reconcile worklist outcomes.",
)
@click.option(
    "--key-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Trust key directory initialized with `openadapt trust init`.",
)
@click.option(
    "--public-key",
    "public_key_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Explicit Ed25519 public key PEM file for --verify.",
)
@click.option(
    "--cohort-id",
    default=None,
    type=str,
    help="Optional cohort identifier.",
)
@click.option(
    "--pagination-complete/--pagination-incomplete",
    default=None,
    help="Override worklist pagination_complete flag.",
)
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Write signed cohort receipt manifest to this JSON path.",
)
@click.option(
    "--verify",
    "verify_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Verify an existing signed cohort receipt JSON file.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print output as JSON.",
)
def cohort_receipt_cmd(
    worklist: Optional[Path],
    audit_sample_path: Optional[Path],
    receipts_dir: Optional[Path],
    key_dir: Optional[Path],
    public_key_path: Optional[Path],
    cohort_id: Optional[str],
    pagination_complete: Optional[bool],
    out_path: Optional[Path],
    verify_path: Optional[Path],
    as_json: bool,
) -> None:
    """Build or verify a zero-PHI Ed25519 Merkle cohort receipt."""
    from openadapt.cohort_receipt import (
        CohortReceiptError,
        build_cohort_receipt,
        verify_cohort_receipt,
    )
    from openadapt.trust_init import TrustInitError

    if verify_path is not None:
        if not verify_path.is_file():
            raise click.ClickException(f"Cohort receipt not found: {verify_path}")
        try:
            doc = json.loads(verify_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise click.ClickException(
                f"Malformed JSON in {verify_path}: {exc}"
            ) from None
        try:
            ver = verify_cohort_receipt(
                doc,
                public_key_path=public_key_path,
                key_dir=key_dir,
            )
        except (CohortReceiptError, TrustInitError) as exc:
            raise click.ClickException(str(exc)) from None
        if as_json:
            click.echo(json.dumps(ver.to_dict(), indent=2, sort_keys=True))
        else:
            state = "valid" if ver.ok else "invalid"
            root_prefix = ver.merkle_root[:16]
            click.echo(
                f"Cohort receipt {state}: {ver.reason} (leaves={ver.leaf_count}, root={root_prefix})"
            )
        if not ver.ok:
            sys.exit(1)
        return

    if worklist is None:
        raise click.UsageError(
            "Provide --worklist to build a cohort receipt, or --verify FILE to verify one."
        )

    try:
        manifest = build_cohort_receipt(
            worklist,
            audit_sample_path=audit_sample_path,
            receipts_source=receipts_dir,
            key_dir=key_dir,
            cohort_id=cohort_id,
            pagination_complete=pagination_complete,
        )
    except (CohortReceiptError, TrustInitError) as exc:
        raise click.ClickException(str(exc)) from None

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    if as_json:
        click.echo(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        summary = manifest["summary"]
        click.echo(
            f"Cohort receipt {manifest['cohort_id']} | "
            f"expected={summary['total_expected']} verified={summary['verified']} "
            f"halted={summary['halted_for_human']} dropped={summary['silently_dropped']} "
            f"root={manifest['merkle']['root'][:16]}"
        )
        if out_path is not None:
            click.echo(f"Manifest written to {out_path}")


@main.group("pool")
def pool() -> None:
    """Manage containerized xfreerdp3 + Xvfb worker pools."""


@pool.command("up")
@click.option(
    "--workers",
    required=True,
    type=int,
    help="Number of worker containers to launch.",
)
@click.option(
    "--backend",
    type=click.Choice(["xfreerdp"], case_sensitive=False),
    default="xfreerdp",
    show_default=True,
    help="Remote desktop worker backend.",
)
@click.option(
    "--pool-name",
    default="openadapt-rdp",
    show_default=True,
    type=str,
    help="Logical name for the worker pool.",
)
@click.option(
    "--runtime",
    type=click.Choice(["auto", "docker", "orbstack"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Container runtime.",
)
@click.option(
    "--platform",
    "container_platform",
    type=click.Choice(["auto", "linux/amd64", "linux/arm64"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Container architecture platform (supports macOS Apple Silicon).",
)
@click.option(
    "--image",
    default=None,
    type=str,
    help="Worker container image.",
)
@click.option(
    "--display-base",
    default=99,
    show_default=True,
    type=int,
    help="Starting Xvfb display number.",
)
@click.option(
    "--rdp-host",
    default=None,
    type=str,
    help="Optional RDP host passed to worker containers.",
)
@click.option(
    "--state-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Directory for persisted pool state metadata.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Emit the container command plan without starting containers.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print pool plan as JSON.",
)
def pool_up_cmd(
    workers: int,
    backend: str,
    pool_name: str,
    runtime: str,
    container_platform: str,
    image: Optional[str],
    display_base: int,
    rdp_host: Optional[str],
    state_dir: Optional[Path],
    dry_run: bool,
    as_json: bool,
) -> None:
    """Launch containerized xfreerdp3 + Xvfb workers."""
    from openadapt.pool import DEFAULT_IMAGE, PoolError, pool_up

    try:
        plan = pool_up(
            workers=workers,
            backend=backend.lower(),
            pool_name=pool_name,
            runtime=runtime.lower(),
            container_platform=container_platform.lower(),
            image=image or DEFAULT_IMAGE,
            display_base=display_base,
            rdp_host=rdp_host,
            dry_run=dry_run,
            state_dir=state_dir,
        )
    except PoolError as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    else:
        mode = "DRY-RUN PLAN" if plan.dry_run else "STARTED"
        click.echo(
            f"Pool {plan.pool_name} ({mode}): {len(plan.workers)} {plan.backend} worker(s) "
            f"on {plan.platform} via {plan.runtime}"
        )
        for worker in plan.workers:
            click.echo(f"  - {worker.container_name} (DISPLAY={worker.display})")


@pool.command("status")
@click.option(
    "--pool-name",
    default="openadapt-rdp",
    show_default=True,
    type=str,
    help="Logical name for the worker pool.",
)
@click.option(
    "--runtime",
    type=click.Choice(["auto", "docker", "orbstack"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Container runtime.",
)
@click.option(
    "--state-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Directory for persisted pool state metadata.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print pool status as JSON.",
)
def pool_status_cmd(
    pool_name: str,
    runtime: str,
    state_dir: Optional[Path],
    as_json: bool,
) -> None:
    """Show worker pool container status and health."""
    from openadapt.pool import PoolError, pool_status

    try:
        info = pool_status(
            pool_name=pool_name,
            runtime=runtime.lower(),
            state_dir=state_dir,
        )
    except PoolError as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(info, indent=2, sort_keys=True))
    else:
        click.echo(
            f"Pool {info['pool_name']}: {info['running']}/{info['total']} running ({info['runtime']})"
        )
        for c in info["containers"]:
            click.echo(
                f"  - {c['container_name']}: state={c['state']} health={c['health']}"
            )


@pool.command("down")
@click.option(
    "--pool-name",
    default="openadapt-rdp",
    show_default=True,
    type=str,
    help="Logical name for the worker pool.",
)
@click.option(
    "--runtime",
    type=click.Choice(["auto", "docker", "orbstack"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Container runtime.",
)
@click.option(
    "--state-dir",
    default=None,
    type=click.Path(path_type=Path),
    help="Directory for persisted pool state metadata.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print teardown commands without removing containers.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print teardown result as JSON.",
)
def pool_down_cmd(
    pool_name: str,
    runtime: str,
    state_dir: Optional[Path],
    dry_run: bool,
    as_json: bool,
) -> None:
    """Stop and remove worker pool containers."""
    from openadapt.pool import PoolError, pool_down

    try:
        info = pool_down(
            pool_name=pool_name,
            runtime=runtime.lower(),
            dry_run=dry_run,
            state_dir=state_dir,
        )
    except PoolError as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(info, indent=2, sort_keys=True))
    else:
        action = "Planned removal of" if info["dry_run"] else "Removed"
        count = len(info["commands"]) if info["dry_run"] else len(info["removed"])
        click.echo(f"Pool {info['pool_name']}: {action} {count} container(s).")


@main.command("support-bundle")
@click.argument(
    "target",
    type=click.Path(path_type=Path),
)
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(path_type=Path),
    help="Output path for the deterministic .approved.zip archive.",
)
@click.option(
    "--verify",
    "verify_only",
    is_flag=True,
    default=False,
    help="Verify an existing .approved.zip archive instead of creating one.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print output as JSON.",
)
def support_bundle_cmd(
    target: Path,
    out_path: Optional[Path],
    verify_only: bool,
    as_json: bool,
) -> None:
    """Redact a run directory into a deterministic, hash-pinned .approved.zip."""
    from openadapt.support_bundle import (
        SupportBundleError,
        create_support_bundle,
        verify_support_bundle,
    )

    if verify_only:
        ver = verify_support_bundle(target)
        if as_json:
            click.echo(json.dumps(ver.to_dict(), indent=2, sort_keys=True))
        else:
            state = "valid" if ver.ok else "invalid"
            click.echo(f"Support bundle {state}: {ver.reason}")
        if not ver.ok:
            sys.exit(1)
        return

    try:
        result = create_support_bundle(target, out_path=out_path)
    except SupportBundleError as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(f"Support bundle written to {result.output_path}")
        included_count = len(result.included_files)
        digest_prefix = result.bundle_sha256[:16]
        click.echo(
            f"  Engine: {result.redaction_engine} | "
            f"included={included_count} excluded={result.excluded_count} "
            f"sha256={digest_prefix}"
        )


@main.command(
    "receipt",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def receipt(command_ctx: click.Context) -> None:
    """Check, view and share a run's receipt: `openadapt receipt verify <file|folder|link>`.

    A receipt is a signed, itemized record of one run: what it changed, how
    each change was checked, and who signed it. It doesn't grade the run.
    `verify` (also `openadapt verify`) prints who signed it and fails closed
    on an unknown key, schema or role; older formats still verify. `view
    RUN_DIR` writes the run's offline page and opens it. `publish [RUN_DIR]`
    uploads the run's public card (counts, outcomes and digests only) after
    you say yes; `unpublish RUN_DIR` takes it down. `keys pin` pins
    OpenAdapt Cloud's keys after a person confirms them.
    """
    _require_supported_python()
    args = list(command_ctx.args)
    if args[:1] in ([], ["-h"], ["--help"]):
        click.echo(command_ctx.get_help())
        sys.exit(0 if args else 2)
    if args[0] == "verify":

        def agent(argv: list[str]) -> int:
            agent_main = _optional_engine_entrypoint(
                command_ctx, ("openadapt_agent.seal_cli", "openadapt_agent.cli")
            )
            if agent_main is None:
                click.echo(
                    "Not verified: this openadapt-agent can't check that format."
                )
                return 1
            return int(agent_main(argv) or 0)

        sys.exit(_verify_receipts(args[1:], agent))
    if args[0] == "view":
        sys.exit(_view_sealed_runs(args[1:]))
    if args[0] == "publish":
        sys.exit(_publish_seal(args[1:]))
    if args[0] == "unpublish":
        sys.exit(_unpublish_seal(args[1:]))
    if args[0] == "keys":
        agent_main = _optional_engine_entrypoint(
            command_ctx, ("openadapt_agent.seal_cli", "openadapt_agent.cli")
        )
        if agent_main is None:
            click.echo("Error: this openadapt-agent cannot pin keys.", err=True)
            sys.exit(1)
        sys.exit(int(agent_main(["seal", *args]) or 0))
    raise click.UsageError(
        f"No such receipt command '{args[0]}'. Use verify, view, publish, "
        "unpublish or keys."
    )


def _verify_operations(group: Optional[click.Command]) -> set[str]:
    """`openadapt verify` subcommands and operations: never read as a path."""
    from openadapt.cli_tasks import FLOW_NAMES, NATIVE_ROUTES

    names = {
        route.split()[1]
        for route in FLOW_NAMES.values()
        if route.startswith("verify ") and len(route.split()) > 1
    }
    names |= {path[1] for path in NATIVE_ROUTES if path[0] == "verify"}
    names |= set(getattr(group, "commands", {}) or {})
    return names


def _verify_receipts(argv: list[str], agent: Callable[[list[str]], int]) -> int:
    """`openadapt verify <file|folder|link> [--keys FILE]`: any receipt, any format."""
    if not argv or any(arg in ("-h", "--help") for arg in argv):
        click.echo(
            "Usage: openadapt verify <file|folder|link> [--keys FILE]\n\n"
            "Checks a receipt (a run's receipt.json, or a receipt saved from "
            "openadapt.wrap) and prints who signed it. Fails closed on an "
            "unknown key, schema or role, and on an unsigned wrap receipt. "
            "Older formats (seal.json, public "
            "Seals, run summaries, write and tx receipts) still verify, "
            "labelled older format. --keys pins an openadapt.receipt-keys/v1 "
            "registry beside this computer's own key."
        )
        return 0 if argv else 2
    target, rest = argv[0], argv[1:]
    keys = None
    if "--keys" in rest:
        at = rest.index("--keys")
        if at + 1 >= len(rest):
            raise click.UsageError("--keys needs a FILE")
        keys = Path(rest[at + 1])
        rest = rest[:at] + rest[at + 2 :]
    try:
        from openadapt.receipt_verify import verify_path
    except ImportError:  # pragma: no cover - ships with the launcher
        click.echo("This install has no receipt verifier.", err=True)
        return 1

    try:
        return verify_path(
            target,
            keys=keys,
            extra=rest,
            say=click.echo,
            invoke_flow=_invoke_flow,
            invoke_agent=agent,
            legacy_folder=_verify_sealed_runs,
            legacy_link=_verify_seal_link,
            is_link=_is_seal_link,
        )
    except ImportError:
        click.echo(
            "Not verified: this openadapt-flow or openadapt-types is too old to "
            "check receipts. Upgrade with: pip install --upgrade openadapt"
        )
        return 1
    except (OSError, ValueError) as exc:
        click.echo(f"Not verified: {exc}")
        return 1


@main.command(
    "seal",
    hidden=True,
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    },
)
@click.pass_context
def seal(command_ctx: click.Context) -> None:
    """Check an OpenAdapt Seal offline: `openadapt seal verify <file|url|folder>`.

    A folder is a run folder (or a folder of them, such as the quickstart's)
    signed on this computer; each run's report is checked against its
    `seal.json`. `openadapt seal export RUN_DIR` signs a one-page reviewer
    summary. `openadapt seal view RUN_DIR` writes the run's Seal as one
    offline page (`RUN_DIR/seal.html`) and opens it. `openadapt seal publish
    [RUN_DIR]` uploads the run's public Seal (counts, outcomes and digests
    only) after you say yes and prints its link; `openadapt seal unpublish
    RUN_DIR` takes it down, and `openadapt seal verify <link>` checks a hosted
    Seal's signature here. `openadapt seal claim` puts the Seals you published
    in your Cloud workspace after `openadapt login` (login does it for you). Also `openadapt seal keys pin` to pin Cloud's Seal
    keys after a person confirms them. Every other argument passes to
    `openadapt-agent seal` unchanged.
    """
    _require_supported_python()
    args = list(command_ctx.args)
    if args[:1] == ["export"]:
        sys.exit(_export_seal(args[1:]))
    if args[:1] == ["view"]:
        sys.exit(_view_sealed_runs(args[1:]))
    if args[:1] == ["publish"]:
        sys.exit(_publish_seal(args[1:]))
    if args[:1] == ["unpublish"]:
        sys.exit(_unpublish_seal(args[1:]))
    if args[:1] == ["claim"]:
        sys.exit(_claim_seals(args[1:]))
    if len(args) >= 2 and args[0] == "verify" and _is_seal_link(args[1]):
        sys.exit(_verify_seal_link(args[1], args[2:]))
    if len(args) >= 2 and args[0] == "verify" and Path(args[1]).is_dir():
        sys.exit(_verify_sealed_runs(Path(args[1]), args[2:]))
    agent_main = _optional_engine_entrypoint(
        command_ctx, ("openadapt_agent.seal_cli", "openadapt_agent.cli")
    )
    if agent_main is None:
        click.echo("Error: this openadapt-agent cannot check Seals.", err=True)
        click.echo("Upgrade with: pip install --upgrade openadapt-agent", err=True)
        sys.exit(1)
    sys.exit(int(agent_main(["seal", *command_ctx.args]) or 0))


def _export_seal(argv: list[str]) -> int:
    """Write a signed, local reviewer copy, optionally with a printable PDF."""
    from openadapt.regulated import RegulatedModeError, required_signing_key
    from openadapt.reviewer_export import (
        ReviewerExportError,
        export_reviewer_summary,
        run_provenance,
    )

    parser = argparse.ArgumentParser(
        prog="openadapt seal export",
        description="Sign a local case audit summary for offline review.",
        allow_abbrev=False,
    )
    parser.add_argument("run_dir", type=Path, metavar="RUN_DIR")
    parser.add_argument("--out", type=Path, metavar="DIR", help="Default: RUN_DIR")
    parser.add_argument(
        "--category", metavar="LABEL", help="Short non-identifying lowercase label"
    )
    parser.add_argument(
        "--pdf",
        action="store_true",
        help="Also print a Letter PDF with headless Chromium",
    )
    options = parser.parse_args(argv)
    try:
        if run_provenance(options.run_dir) == "synthetic-tutorial":
            # Keep synthetic receipts separate from the machine identity,
            # just as quickstart.write_reviewer_copy does.
            try:
                from openadapt_flow.offline_seal import demo_signer_for
            except ImportError:
                raise ReviewerExportError(
                    "Upgrade openadapt-flow to sign sample runs with the demo key."
                ) from None
            signer = demo_signer_for()
        else:
            signer = required_signing_key()
        copy = export_reviewer_summary(
            options.run_dir,
            task_category=options.category,
            signing_key=signer,
        )
        if not copy.signed:
            raise ReviewerExportError("No signature. Run 'openadapt trust init' first.")
        for path in copy.write(options.out or options.run_dir):
            click.echo(f"Wrote {path}")
        if options.pdf:
            click.echo(f"Wrote {copy.write_pdf(options.out or options.run_dir)}")
    except (RegulatedModeError, ReviewerExportError) as exc:
        click.echo(f"Export stopped. {exc}", err=True)
        return 1
    except (OSError, RuntimeError, ValueError, TypeError):
        click.echo(
            "Export stopped. Check the run files, signing key and output permissions.",
            err=True,
        )
        return 1
    return 0


def _seal_view_parser() -> argparse.ArgumentParser:
    """Build the launcher's argparse command without reading or opening runs."""
    parser = argparse.ArgumentParser(
        prog="openadapt seal view",
        description=(
            "Write a sealed run's Seal as one offline page, RUN_DIR/seal.html, and "
            "open it. The page checks the Ed25519 signature over the run's report "
            "in the browser, replays the run over its program map, and makes no "
            "network requests. A folder of runs (such as the quickstart's) gets "
            "one page per sealed run."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "run_dir", type=Path, help="a sealed run folder, or a folder of them"
    )
    parser.add_argument(
        "--keys",
        type=Path,
        default=None,
        help="the Seal key registry to trust (default: this computer's Seal key)",
    )
    parser.add_argument(
        "--bundle",
        type=Path,
        default=None,
        help="the run's compiled bundle, for the program map (default: found next to the run)",
    )
    parser.add_argument("--no-open", action="store_true", help="write the page only")
    return parser


def _view_sealed_runs(argv: list[str]) -> int:
    """`openadapt seal view RUN_DIR`: write each sealed run's offline Seal page."""
    options = _seal_view_parser().parse_args(argv)
    folder = options.run_dir
    runs = _sealed_run_dirs(folder) if folder.is_dir() else []
    if not runs:
        click.echo(f"no sealed run in {folder} (no seal.json)", err=True)
        return 1
    try:
        from openadapt.seal_view import SealViewError, open_page, write_seal_page
    except ImportError:  # pragma: no cover - the viewer ships with the launcher
        click.echo("This install has no Seal viewer.", err=True)
        return 1
    keys = None
    if options.keys is not None:
        try:
            keys = json.loads(options.keys.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            click.echo(f"can't read the key registry {options.keys}: {exc}", err=True)
            return 1
    pages = []
    for run in runs:
        try:
            page = write_seal_page(
                run,
                keys=keys,
                bundle_dir=options.bundle,
                commands=_hint(f"seal verify {_shell_quote(run)}"),
            )
        except (SealViewError, ImportError) as exc:
            click.echo(f"  {run.name}  no page: {exc}", err=True)
            continue
        except Exception as exc:  # noqa: BLE001 - e.g. no Seal key on this computer
            click.echo(f"  {run.name}  no page: {type(exc).__name__}: {exc}", err=True)
            continue
        pages.append(page)
        click.echo(f"Seal: {page}")
    if not pages:
        return 1
    if not options.no_open:
        from openadapt.quickstart.engine import display_available

        if display_available():
            open_page(pages[0])
    return 0 if len(pages) == len(runs) else 1


def _seal_publish_parser() -> argparse.ArgumentParser:
    """``openadapt seal publish``: build, show, ask, upload."""
    parser = argparse.ArgumentParser(
        prog="openadapt seal publish",
        description=(
            "Upload a run's public Seal and print its link. The public Seal is "
            "RUN_DIR/public-seal.json: counts, outcomes, the step strip, digests "
            "and the hour the run started, signed by this computer's Seal key. "
            "It never holds inputs, typed values, screenshots or record "
            "contents. The program name is left out unless you pass --names "
            "(the synthetic tutorial includes it). The preview lists every field; "
            "--show prints the exact upload. Seals signed by the same key have the same public "
            "key ID. Confirm at the prompt, or pass --yes to publish without "
            "a prompt."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "run_dir",
        type=Path,
        nargs="?",
        default=None,
        help="a sealed run folder (default: the newest sealed run of the last quickstart here)",
    )
    parser.add_argument("--yes", action="store_true", help="publish without asking")
    parser.add_argument(
        "--no-gallery",
        action="store_true",
        help="keep a sample-app run out of the public receipt gallery",
    )
    parser.add_argument(
        "--allow-ci",
        action="store_true",
        help="with --yes, publish even when CI is set",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview all public fields and write public-seal.json; upload nothing",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="write the exact upload bytes to standard output and exit without publishing",
    )
    parser.add_argument(
        "--github",
        metavar="LOGIN",
        default=None,
        help="claim this GitHub login; the page shows whether github.com/LOGIN.keys lists your Seal key",
    )
    names = parser.add_mutually_exclusive_group()
    names.add_argument(
        "--names",
        dest="names",
        action="store_const",
        const=True,
        default=None,
        help=(
            "include the program name; it can be a person's name (default: "
            "only for the synthetic tutorial)"
        ),
    )
    names.add_argument(
        "--no-names",
        dest="names",
        action="store_const",
        const=False,
        help="leave the program name out, even for the tutorial",
    )
    parser.add_argument(
        "--endpoint",
        default=None,
        help="the Cloud origin (default: $OPENADAPT_SEAL_ENDPOINT, else https://app.openadapt.ai)",
    )
    return parser


def _newest_sealed_run() -> Optional[Path]:
    """The newest sealed run folder of the last quickstart in this folder."""
    root = _last_quickstart_root()
    if root is None:
        return None
    runs = _sealed_run_dirs(root)
    if not runs:
        return None
    # Ties (same mtime) break on the folder name, so run-2 beats run-1.
    return max(runs, key=lambda run: ((run / "seal.json").stat().st_mtime_ns, run.name))


def _ask_line(prompt: str) -> str:
    """One answer typed at the terminal; Ctrl-C or end of input means No."""
    try:
        return click.prompt(
            prompt.rstrip(), default="", show_default=False, prompt_suffix=" "
        )
    except click.Abort:
        click.echo()
        return ""


def _publish_seal(argv: list[str]) -> int:
    """`openadapt seal publish [RUN_DIR]`."""
    from openadapt.seal_publish import PublishError, build, public_bytes, publish

    options = _seal_publish_parser().parse_args(argv)
    run_dir = options.run_dir or _newest_sealed_run()
    if run_dir is None:
        click.echo(
            "No sealed run here. Name one: openadapt seal publish RUN_DIR", err=True
        )
        return 2
    run_dir = run_dir.expanduser().resolve()
    if not (run_dir / "seal.json").is_file():
        click.echo(f"Not published: {run_dir} has no seal.json.", err=True)
        return 2
    try:
        if options.show:
            doc = build(run_dir, names=options.names, github=options.github)
            click.get_binary_stream("stdout").write(public_bytes(doc))
            return 0
        publish(
            run_dir,
            yes=options.yes,
            allow_ci=options.allow_ci,
            dry_run=options.dry_run,
            names=options.names,
            github=options.github,
            gallery=not options.no_gallery,
            endpoint_value=options.endpoint,
            say=click.echo,
            ask=_ask_line,
            command=_hint,
        )
    except PublishError as exc:
        click.echo(str(exc), err=True)
        return exc.exit_code
    return 0


def _claim_seals(argv: list[str]) -> int:
    """`openadapt seal claim [RUN_DIR...]`: claim published Seals into your workspace."""
    from openadapt.seal_claim import claim_published, claims_live
    from openadapt.seal_publish import host_of, urllib_transport

    parser = argparse.ArgumentParser(
        prog="openadapt seal claim",
        description=(
            "Claim the Seals this computer published into the Cloud workspace "
            "you signed in to with `openadapt login`, so they show on the "
            "dashboard. The proof is a signature by this computer's Seal key; "
            "the delete token is never sent. `openadapt login` does this for "
            "you. Name run folders (or a quickstart folder) to include Seals "
            "published by an older openadapt."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "run_dirs", nargs="*", type=Path, help="published run folders to include"
    )
    parser.add_argument("--host", default=None, help="the Cloud you signed in to")
    parser.add_argument(
        "--destination-kind",
        default=None,
        help="as for `openadapt login`: the trust class of --host",
    )
    parser.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="as for `openadapt login`: an allowlisted customer origin",
    )
    options = parser.parse_args(argv)
    try:
        from openadapt_flow.hosted import HostedError, resolve_host, resolve_token
    except ImportError:
        click.echo("This openadapt-flow cannot sign in to Cloud.", err=True)
        return 1
    from openadapt.seal_claim import check_destination

    try:
        origin = resolve_host(options.host)
        check_destination(
            origin,
            destination_kind=options.destination_kind,
            trusted_hosts=options.trusted_host,
        )
        token = resolve_token(None, host=origin)
    except HostedError as exc:
        click.echo(f"Not claimed: {exc}", err=True)
        click.echo(f"Sign in first: {_hint('login')}", err=True)
        return 1
    if not claims_live(origin, transport=urllib_transport):
        click.echo(f"{host_of(origin)} does not take Seal claims yet.", err=True)
        return 1
    try:
        return claim_published(
            origin,
            token,
            run_dirs=[p.expanduser() for p in options.run_dirs],
            transport=urllib_transport,
        )
    except Exception as exc:  # noqa: BLE001 - e.g. no Seal key on this computer
        click.echo(f"Not claimed: {type(exc).__name__}: {exc}", err=True)
        return 1


def _unpublish_seal(argv: list[str]) -> int:
    """`openadapt seal unpublish RUN_DIR`: delete the hosted Seal."""
    from openadapt.seal_publish import (
        PublishError,
        endpoint,
        unpublish,
        urllib_transport,
    )

    parser = argparse.ArgumentParser(
        prog="openadapt seal unpublish",
        description=(
            "Take down a run's hosted Seal with the delete token saved in "
            "RUN_DIR/seal.publish.json. The link then shows that it was deleted. "
            "Taking a Seal down never asks, so --yes (accepted to match "
            "`openadapt seal publish`) changes nothing."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("run_dir", type=Path, help="the run folder you published")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="accepted for scripts that also publish; unpublish never asks",
    )
    parser.add_argument("--endpoint", default=None, help="the Cloud origin")
    options = parser.parse_args(argv)
    try:
        origin = endpoint(options.endpoint) if options.endpoint else None
        click.echo(
            unpublish(
                options.run_dir.expanduser().resolve(),
                origin=origin,
                transport=urllib_transport,
            )
        )
    except PublishError as exc:
        click.echo(str(exc), err=True)
        return exc.exit_code
    return 0


def _is_seal_link(value: str) -> bool:
    from openadapt.seal_publish import parse_link

    return parse_link(value) is not None


REQUIRE_PINNED = "--require-pinned"


def _verify_seal_link(url: str, extra: list[str]) -> int:
    """`openadapt seal verify <link>`: fetch a hosted Seal and check it here."""
    from openadapt.seal_publish import PublishError, check_link, urllib_transport

    pinned = None
    if extra == [REQUIRE_PINNED]:
        # The unified verify: a link's key must be pinned here, like a file's.
        from openadapt.receipt_verify import _registry

        def pinned(key_id: str) -> bool:
            return any(
                k.key_id == key_id and k.status == "active" for k in _registry(None)
            )

        extra = []
    if extra:
        raise click.UsageError("A Seal link takes no other options.")
    try:
        return check_link(
            url, transport=urllib_transport, say=click.echo, pinned=pinned
        )
    except PublishError as exc:
        click.echo(str(exc), err=True)
        return exc.exit_code


def _sealed_run_dirs(folder: Path) -> list[Path]:
    """The run folder itself when it is sealed, else its sealed run folders."""
    if (folder / "seal.json").is_file():
        return [folder]
    return sorted(
        child
        for child in folder.iterdir()
        if child.is_dir() and (child / "seal.json").is_file()
    )


def _verify_sealed_runs(folder: Path, extra: list[str]) -> int:
    """Check each sealed run under ``folder`` with Flow's offline Seal check.

    One sealed run folder goes to `openadapt flow local-seal verify` with
    every option. A folder of them (the quickstart's) is checked run by run
    against this computer's Seal key, or the keys pinned with ``--keys FILE``.
    """
    if any(arg in ("--help", "-h") for arg in extra):
        return _invoke_flow(["local-seal", "verify", "--help"])
    runs = _sealed_run_dirs(folder)
    if not runs:
        click.echo(f"not valid: no sealed run in {folder} (no seal.json)", err=True)
        return 1
    if runs == [folder]:
        return _invoke_flow(["local-seal", "verify", str(folder), *extra])
    try:
        from openadapt_flow.offline_seal import (
            load_registry,
            parse_key_registry,
            public_key_entry,
            seal_home,
            verify_run,
        )
    except ImportError:
        click.echo(
            "This openadapt-flow cannot check offline Seals. Upgrade with: "
            "pip install --upgrade openadapt",
            err=True,
        )
        return 1
    if extra[:1] == ["--keys"] and len(extra) == 2:
        registry = load_registry(Path(extra[1]))
        source = f"keys pinned in {extra[1]}"
    elif extra:
        raise click.UsageError(
            "A folder of runs takes only --keys FILE. Check one run folder for "
            "the other options."
        )
    else:
        entry = public_key_entry(seal_home())
        registry = parse_key_registry([entry])
        source = f"this computer's Seal key, {entry['key_id']}"
    click.echo(f"Checking {len(runs)} sealed runs in {folder} against {source}")
    valid = 0
    for run in runs:
        result = verify_run(run, registry)
        if result.ok:
            valid += 1
            click.echo(f"  {run.name}  valid")
        else:
            click.echo(f"  {run.name}  not valid: {result.reason}")
    click.echo(f"{valid} of {len(runs)} valid")
    return 0 if valid == len(runs) else 1


_DEFAULT_CONNECT_SERVER = "https://app.openadapt.ai"
_CONNECT_SUBCOMMANDS = frozenset({"run", "enroll", "rotate-token", "service"})


def _render_connect_service(target: str, *, server: str, name: str | None) -> str:
    """Return copy-paste OS service setup instructions without echoing raw tokens."""
    connector_name = name or "openadapt-connector"
    if target == "windows":
        return (
            "# Windows Service setup (run in an elevated PowerShell):\n"
            f"$env:CONTROL_PLANE_URL = {server!r}\n"
            "$env:BYOC_CONNECTOR_TOKEN = '<paste-connector-token>'\n"
            "openadapt flow connector service install\n"
            "openadapt flow connector service start\n"
            "openadapt flow connector service status\n"
        )
    if target == "systemd":
        return (
            f"# /etc/systemd/system/{connector_name}.service\n"
            "[Unit]\n"
            "Description=OpenAdapt BYOC Connector\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "EnvironmentFile=/etc/openadapt/connector.env\n"
            f"ExecStart=/usr/bin/env openadapt connect --server {server}\n"
            "Restart=on-failure\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
    return (
        "# Docker container setup:\n"
        f"docker run -d --name {connector_name} --restart unless-stopped \\\n"
        '  -e BYOC_CONNECTOR_TOKEN="$BYOC_CONNECTOR_TOKEN" \\\n'
        f"  -e CONTROL_PLANE_URL={server} \\\n"
        "  python:3.12-slim \\\n"
        f"  sh -c 'pip install -q openadapt && openadapt connect --server {server}'\n"
    )


@main.command(
    "connect",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    },
)
@click.option(
    "--token",
    default=None,
    help="Connector token from app.openadapt.ai (or set BYOC_CONNECTOR_TOKEN)",
)
@click.option(
    "--server",
    default=None,
    help="OpenAdapt control plane URL (default: https://app.openadapt.ai)",
)
@click.option(
    "--name",
    default=None,
    help="Connector name (for enrollment or --print-service templates)",
)
@click.option(
    "--print-service",
    "print_service",
    type=click.Choice(["windows", "systemd", "docker"], case_sensitive=False),
    default=None,
    help="Print OS service setup instructions (windows, systemd, or docker) and exit",
)
@click.option(
    "--once",
    is_flag=True,
    default=False,
    help="Poll the control plane once and exit",
)
@click.option(
    "--pairing", default=None, help="Five-minute pairing code from Cloud settings"
)
@click.option("--uri", default=None, help="Exact openadapt://connect desktop deep link")
@click.option(
    "--host", default=None, help="Cloud origin (default: https://app.openadapt.ai)"
)
@click.option("--device-name", default=None, help="Name shown for this computer")
@click.option(
    "--destination-kind",
    type=click.Choice(["openadapt-managed", "customer-managed", "local"]),
    default=None,
    help="Trust class for the pairing destination",
)
@click.option(
    "--trusted-host",
    multiple=True,
    help="Exact allowed customer-managed origin (repeatable)",
)
@click.pass_context
def connect(
    command_ctx,
    token,
    server,
    name,
    print_service,
    once,
    pairing,
    uri,
    host,
    device_name,
    destination_kind,
    trusted_host,
):
    """Connect this computer or VPC runner to OpenAdapt Cloud.

    Pass ``--token`` (or a connector subcommand such as ``enroll`` or
    ``service``) to run the BYOC connector over outbound HTTPS, ``--print-service``
    to print Windows Service, systemd, or Docker setup templates, or
    ``--pairing`` / ``--uri`` to claim a five-minute workspace pairing code.
    """
    control_plane = server or _DEFAULT_CONNECT_SERVER
    if print_service is not None:
        click.echo(
            _render_connect_service(
                print_service.lower(), server=control_plane, name=name
            ),
            nl=False,
        )
        return
    extra = list(command_ctx.args)
    if (
        token is not None or server is not None or name is not None or once or extra
    ) and not (pairing or uri):
        _require_supported_python()
        if extra and extra[0] in _CONNECT_SUBCOMMANDS:
            subcommand, rest = extra[0], extra[1:]
            flow_args = ["connector", subcommand]
            if (
                subcommand in {"run", "enroll", "rotate-token"}
                and "--control-plane-url" not in rest
            ):
                flow_args.extend(["--control-plane-url", control_plane])
            if subcommand == "run" and token is not None:
                flow_args.extend(["--token", token])
            if subcommand == "enroll" and name is not None:
                flow_args.extend(["--name", name])
            if subcommand == "run" and once and "--once" not in rest:
                flow_args.append("--once")
            flow_args.extend(rest)
        else:
            flow_args = ["connector", "run", "--control-plane-url", control_plane]
            if token is not None:
                flow_args.extend(["--token", token])
            if once:
                flow_args.append("--once")
            flow_args.extend(extra)
        _run_flow(flow_args)
        return

    if bool(pairing) == bool(uri):
        raise click.UsageError(
            "Pass --token for the BYOC connector, --print-service for service templates, "
            "or exactly one of --pairing or --uri."
        )
    _require_supported_python()
    try:
        from openadapt_flow import hosted

        if not hasattr(hosted, "connect"):
            raise ImportError
    except ImportError:
        click.echo(
            "Error: this connection flow needs a newer openadapt-flow. "
            "Run: pip install --upgrade openadapt",
            err=True,
        )
        raise click.exceptions.Exit(1)

    argv = ["connect", "--pairing", pairing] if pairing else ["connect", "--uri", uri]
    if host:
        argv += ["--host", host]
    if device_name:
        argv += ["--device-name", device_name]
    if destination_kind:
        argv += ["--destination-kind", destination_kind]
    for value in trusted_host:
        argv += ["--trusted-host", value]
    _run_flow(argv)


# =============================================================================
# Capture Commands
# =============================================================================


@main.group()
def capture():
    """Standalone local human GUI capture (optional [capture] extra).

    For a compile-ready workflow recording, prefer `openadapt flow record`.
    These commands observe the current interactive desktop; they do not choose
    or connect a replay target.

    \b
    Examples:
        openadapt capture start --name login-flow
        openadapt capture list
        openadapt capture view login-flow
    """
    pass


@capture.command("start")
@click.option("--name", "-n", required=True, help="Name for the capture session")
@click.option("--video/--no-video", default=True, help="Record video")
@click.option("--audio/--no-audio", default=False, help="Record audio")
def capture_start(name: str, video: bool, audio: bool):
    """Start a new capture session."""
    try:
        from openadapt_capture import Recorder

        click.echo(f"Starting capture session: {name}")
        click.echo("Press Ctrl+C (or Ctrl x3) to stop recording...")

        with Recorder(
            f"./{name}",
            task_description=name,
            capture_video=video,
            capture_audio=audio,
        ) as recorder:
            if not recorder.wait_for_ready():
                raise click.ClickException(
                    "Capture did not become ready. No successful capture was saved."
                )
            click.echo("Recording...")
            try:
                while recorder.is_recording:
                    import time

                    time.sleep(1)
            except KeyboardInterrupt:
                pass

        click.echo(f"\nCapture saved: ./{name}/ ({recorder.event_count} events)")

    except ImportError:
        click.echo("Error: openadapt-capture not installed.", err=True)
        click.echo("Install with: pip install openadapt-capture", err=True)
        sys.exit(1)


# Hidden: it can't stop a capture, so it isn't listed with the commands that
# work. Typing it still explains how to stop one, and it exits non-zero
# because nothing was stopped.
@capture.command("stop", hidden=True)
def capture_stop():
    """Explain how to stop a capture started in another terminal."""
    raise click.ClickException(
        "No separate capture-stop control channel is available. Stop the capture "
        "with Ctrl+C in the recorder terminal. A separate stop command will remain "
        "unavailable until Capture provides an authenticated, owner-only local "
        "control channel."
    )


@capture.command("list")
@click.option("--path", "-p", default=".", help="Path to search for captures")
def capture_list(path: str):
    """List available captures."""
    try:
        from pathlib import Path

        from openadapt_capture import Capture

        captures_found = 0
        for capture_dir in sorted(Path(path).iterdir()):
            if capture_dir.is_dir() and (capture_dir / "recording.db").exists():
                try:
                    cap = Capture.load(str(capture_dir))
                    desc = cap.task_description or ""
                    n_actions = sum(1 for _ in cap.actions())
                    cap.close()
                    click.echo(f"  {capture_dir.name}  ({n_actions} actions)  {desc}")
                    captures_found += 1
                except Exception:
                    continue

        if captures_found == 0:
            click.echo("No captures found.")
        else:
            click.echo(f"\nTotal: {captures_found} capture(s)")

    except ImportError:
        click.echo("Error: openadapt-capture not installed.", err=True)
        sys.exit(1)


@capture.command("view")
@click.argument("name")
@click.option("--open/--no-open", default=True, help="Open in browser")
def capture_view(name: str, open: bool):
    """View a capture recording."""
    try:
        from pathlib import Path

        from openadapt_capture import create_html

        capture_path = Path(name)
        if not capture_path.exists():
            click.echo(f"Error: Capture not found: {name}", err=True)
            sys.exit(1)

        output_path = capture_path / "viewer.html"
        create_html(str(capture_path), str(output_path))
        click.echo(f"Viewer generated: {output_path}")

        if open:
            import webbrowser

            webbrowser.open(f"file://{output_path.absolute()}")

    except ImportError:
        click.echo("Error: openadapt-capture not installed.", err=True)
        sys.exit(1)


# =============================================================================
# Train Commands
# =============================================================================


@main.group()
def train():
    """Research: train ML models on captured demonstrations.

    \b
    Examples:
        openadapt train start --capture login-flow --model qwen3vl-2b
        openadapt train status
        openadapt train stop
    """
    pass


@train.command("start")
@click.option("--capture", "-c", required=True, help="Path to capture directory")
@click.option("--model", "-m", default="qwen3vl-2b", help="Model to train")
@click.option("--config", help="Path to training config YAML")
@click.option("--output", "-o", default="training_output", help="Output directory")
@click.option("--open/--no-open", default=True, help="Open dashboard in browser")
def train_start(
    capture: str, model: str, config: Optional[str], output: str, open: bool
):
    """Start model training."""
    try:
        click.echo("Starting training...")
        click.echo(f"  Capture: {capture}")
        click.echo(f"  Output: {output}")

        # Import and run training. The model is determined by the config
        # file; --model is kept for backward compatibility only.
        from openadapt_ml.scripts.train import main as train_main

        if not config:
            from openadapt_ml.cloud.local import detect_device

            if "cuda" in detect_device():
                config = "configs/qwen3vl_capture.yaml"
            else:
                config = "configs/qwen3vl_capture_4bit.yaml"
        try:
            from openadapt_ml.cloud.local import resolve_config_path

            config = str(resolve_config_path(config))
        except ImportError:
            # Older openadapt-ml without resolve_config_path; use as-is.
            pass

        from pathlib import Path

        if not Path(config).exists():
            click.echo(f"Error: config not found: {config}", err=True)
            click.echo(
                "Upgrade openadapt-ml so bundled configs resolve, or pass "
                "--config with a path to a training config YAML.",
                err=True,
            )
            sys.exit(1)
        click.echo(f"  Config: {config}")

        train_main(
            config_path=config,
            capture_path=capture,
            output_dir=output,
            open_dashboard=open,
        )

    except ImportError as e:
        click.echo(f"Error: failed to import openadapt-ml ({e}).", err=True)
        click.echo('Install with: pip install "openadapt-ml[training]"', err=True)
        sys.exit(1)


@train.command("status")
@click.option("--output", "-o", default="training_output", help="Output directory")
def train_status(output: str):
    """Check training status."""
    try:
        import json
        from pathlib import Path

        log_path = Path(output) / "training_log.json"
        if not log_path.exists():
            click.echo("No active training found.")
            return

        with open(log_path) as f:
            log = json.load(f)

        status = log.get("status", "unknown")
        epoch = log.get("epoch", 0)
        loss = log.get("loss", 0)
        elapsed = log.get("elapsed_time", 0)

        click.echo(f"Status: {status}")
        click.echo(f"Epoch: {epoch}")
        click.echo(f"Loss: {loss:.4f}")
        click.echo(f"Elapsed: {elapsed / 60:.1f} minutes")

    except Exception as e:
        click.echo(f"Error reading training status: {e}", err=True)
        sys.exit(1)


@train.command("stop")
@click.option("--output", "-o", default="training_output", help="Output directory")
def train_stop(output: str):
    """Stop active training."""
    try:
        from pathlib import Path

        stop_file = Path(output) / "STOP_TRAINING"
        stop_file.touch()
        click.echo("Stop signal sent. Training will stop after current step.")

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


# =============================================================================
# Eval Commands
# =============================================================================


@main.group()
def eval():
    """Research: evaluate computer-use models on benchmarks.

    \b
    Examples:
        openadapt eval run --checkpoint model.pt --benchmark waa
        openadapt eval run --agent api-claude --benchmark waa
        openadapt eval mock --tasks 10
    """
    pass


@eval.command("run")
@click.option("--checkpoint", "-c", help="Path to model checkpoint")
@click.option(
    "--agent",
    "-a",
    type=click.Choice(["api-claude", "api-openai"]),
    help="API agent to use",
)
@click.option("--benchmark", "-b", default="waa", help="Benchmark name")
@click.option("--tasks", "-t", default=10, help="Number of tasks")
@click.option("--server", "-s", help="WAA server URL for live eval")
@click.option("--demo", help="Demo file for agent")
def eval_run(
    checkpoint: Optional[str],
    agent: Optional[str],
    benchmark: str,
    tasks: int,
    server: Optional[str],
    demo: Optional[str],
):
    """Run benchmark evaluation."""
    try:
        from openadapt_evals import (
            ApiAgent,
            WAALiveAdapter,
            WAAMockAdapter,
            compute_metrics,
            evaluate_agent_on_benchmark,
        )

        # Create agent
        if checkpoint:
            click.echo(f"Loading model from: {checkpoint}")
            from openadapt_evals import PolicyAgent

            eval_agent = PolicyAgent(checkpoint_path=checkpoint)
        elif agent:
            provider = "anthropic" if "claude" in agent else "openai"
            click.echo(f"Using API agent: {provider}")

            demo_text = None
            if demo:
                with open(demo) as f:
                    demo_text = f.read()

            eval_agent = ApiAgent(provider=provider, demo=demo_text)
        else:
            click.echo("Error: Specify --checkpoint or --agent", err=True)
            sys.exit(1)

        # Create adapter
        if server:
            click.echo(f"Connecting to: {server}")
            adapter = WAALiveAdapter(server_url=server)
        else:
            click.echo(f"Using mock adapter with {tasks} tasks")
            adapter = WAAMockAdapter(num_tasks=tasks)

        # Run evaluation
        click.echo("Running evaluation...")
        results = evaluate_agent_on_benchmark(eval_agent, adapter, max_steps=15)

        # Compute and display metrics
        metrics = compute_metrics(results)
        click.echo("\nResults:")
        click.echo(f"  Success rate: {metrics['success_rate']:.1%}")
        click.echo(f"  Avg steps: {metrics['avg_steps']:.1f}")
        click.echo(f"  Total tasks: {metrics['total_tasks']}")

    except ImportError as e:
        click.echo(f"Error: Missing dependency: {e}", err=True)
        sys.exit(1)


@eval.command("mock")
@click.option("--tasks", "-t", default=10, help="Number of mock tasks")
@click.option("--output", "-o", default="benchmark_results", help="Output directory")
def eval_mock(tasks: int, output: str):
    """Run mock evaluation for testing."""
    try:
        from openadapt_evals import (
            SmartMockAgent,
            WAAMockAdapter,
            compute_metrics,
            evaluate_agent_on_benchmark,
        )

        click.echo(f"Running mock evaluation with {tasks} tasks...")

        agent = SmartMockAgent()
        adapter = WAAMockAdapter(num_tasks=tasks)
        results = evaluate_agent_on_benchmark(agent, adapter, max_steps=15)

        metrics = compute_metrics(results)
        click.echo("\nResults:")
        click.echo(f"  Success rate: {metrics['success_rate']:.1%}")
        click.echo(f"  Avg steps: {metrics['avg_steps']:.1f}")

    except ImportError:
        click.echo("Error: openadapt-evals not installed.", err=True)
        sys.exit(1)


# =============================================================================
# Serve Command
# =============================================================================


@main.command()
@click.option("--port", "-p", default=8080, help="Port to serve on")
@click.option("--output", "-o", default="training_output", help="Output directory")
@click.option("--open/--no-open", default=True, help="Open in browser")
def serve(port: int, output: str, open: bool):
    """Research: serve the training dashboard and viewer.

    \b
    Examples:
        openadapt serve --port 8080
        openadapt serve --output training_output --open
    """
    try:
        click.echo(f"Starting server on port {port}...")
        click.echo(f"Serving from: {output}")

        import argparse
        from pathlib import Path

        from openadapt_ml.cloud import local as oa_local

        # cmd_serve resolves the 'current' run against the module-level
        # TRAINING_OUTPUT constant; point it at the requested directory
        # so --output is honored.
        oa_local.TRAINING_OUTPUT = Path(output)

        sys.exit(
            oa_local.cmd_serve(
                argparse.Namespace(
                    port=port,
                    benchmark=None,
                    no_regenerate=False,
                    start_page=None,
                    quiet=False,
                    open=open,
                )
            )
        )

    except ImportError as e:
        click.echo(f"Error: failed to import openadapt-ml ({e}).", err=True)
        click.echo('Install with: pip install "openadapt-ml[training]"', err=True)
        sys.exit(1)


# =============================================================================
# Utility Commands
# =============================================================================


@main.command()
def version():
    """Show version information for all packages."""
    # Read distribution metadata instead of importing the packages:
    # importing executes package code (openadapt-capture takes a
    # screenshot at import time, which crashes in headless environments
    # like CI), and metadata is what we actually want here.
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    def installed(name: str) -> Optional[str]:
        try:
            return dist_version(name)
        except PackageNotFoundError:
            return None

    click.echo("OpenAdapt Ecosystem Versions:")
    click.echo("=" * 40)

    # The base install brings in these four.
    for name in ("openadapt", "openadapt-flow", "openadapt-agent", "openadapt-types"):
        click.echo(f"  {name}: {installed(name) or 'not installed'}")
    capture = installed("openadapt-capture") or "not installed (optional extra)"
    click.echo(f"  openadapt-capture: {capture}")
    click.echo(
        "  OpenAdapt Desktop: a separate app, not a Python package, so its "
        "version isn't listed here"
    )

    # Research packages print only when installed, so a base install doesn't
    # look broken.
    research = [
        (name, number)
        for name in (
            "openadapt-ml",
            "openadapt-evals",
            "openadapt-viewer",
            "openadapt-grounding",
            "openadapt-retrieval",
        )
        if (number := installed(name))
    ]
    if research:
        click.echo("\nResearch (optional):")
        for name, number in research:
            click.echo(f"  {name}: {number}")


def _doctor_uv_tool_command(arguments: str) -> Optional[str]:
    """Translate a doctor ``pip install`` hint into ``uv tool install`` under ``uvx``."""
    prefix = "-m pip install "
    if not arguments.startswith(prefix):
        return None
    spec = arguments[len(prefix) :].strip()
    upgrade = False
    if spec.startswith("--upgrade "):
        upgrade = True
        spec = spec[len("--upgrade ") :].strip()
    if not (
        spec == "openadapt"
        or spec.startswith('"openadapt[')
        or spec.startswith("'openadapt[")
    ):
        return None
    major, minor = sys.version_info[:2]
    py = f"{major}.{minor}" if _python_supported() else "3.12"
    flag = " --upgrade" if upgrade else ""
    return f"uv tool install --python {py}{flag} {spec}"


def _doctor_python_command(arguments: str) -> str:
    """Show a command for the interpreter running doctor, in the host shell."""
    if _under_uvx():
        uv_cmd = _doctor_uv_tool_command(arguments)
        if uv_cmd is not None:
            return uv_cmd
    if _host_platform() == "win32":
        powershell = "'" + sys.executable.replace("'", "''") + "'"
        return (
            f"PowerShell: & {powershell} {arguments}\n"
            f'    Command Prompt: "{sys.executable}" {arguments}'
        )
    return f"{_shell_quote(sys.executable)} {arguments}"


def _doctor_macos_permissions() -> list[str]:
    """Inspect consent without asking for it or touching the desktop."""
    try:
        from openadapt_flow.backends.remote_display import MacWindowClient

        client = MacWindowClient()
    except Exception:
        click.echo("  [ERROR] macOS permissions could not be checked.")
        return ["macos-permissions"]

    from openadapt.macos_permissions import control_permission_guidance

    guidance = control_permission_guidance()
    failures = []
    for name, check, pane in (
        (guidance["label"], client.input_trusted, guidance["label"]),
        (
            "Screen Recording",
            client.capture_trusted,
            "Screen & System Audio Recording",
        ),
    ):
        try:
            granted = check()
        except Exception:
            failures.append(name)
            click.echo(f"  [ERROR] {name}: permission could not be checked.")
            continue
        if name == guidance["label"] and guidance["setup_mode"] != "legacy":
            if not granted:
                failures.append(name)
            state = "WARN" if granted else "UNCONFIRMED"
            detail = "passed" if granted else "did not confirm access"
            click.echo(
                f"  [{state}] {name}: AX process trust preflight {detail}; "
                "this does not verify access to the selected app. "
                + guidance["instructions"]
            )
        elif granted:
            click.echo(f"  [OK] {name}: permission is granted.")
        else:
            failures.append(name)
            click.echo(
                f"  [MISSING] {name}: permission is not granted or unavailable. "
                f"In System Settings > Privacy & Security > {pane}, enable "
                "the app that launches OpenAdapt, then restart that app."
            )
    return failures


def _doctor_ffmpeg_remedy() -> str:
    """Offer the installed Capture capability, or an explicit compatible upgrade."""
    from importlib import import_module

    try:
        capture_cli = import_module("openadapt_capture.cli")
        managed_install = callable(getattr(capture_cli, "install_ffmpeg", None))
    except Exception:
        managed_install = False
    if managed_install:
        return "install the managed runtime with: " + _doctor_python_command(
            "-m openadapt_capture.cli install-ffmpeg"
        )
    return "upgrade Capture, then rerun doctor: " + _doctor_python_command(
        '-m pip install --upgrade "openadapt-capture>=1.3.0,<2.0.0"'
    )


def _doctor_recording_prerequisites(backend: str) -> list[str]:
    """Resolve recording dependencies without capturing or testing an encoder."""
    from importlib.util import find_spec

    extra = "capture"
    if backend in ("macos", "windows", "linux", "rdp"):
        extra += f",{backend}"
    elif backend == "citrix" and _host_platform() == "darwin":
        extra += ",macos"
    install = _doctor_python_command(f'-m pip install "openadapt[{extra}]"')
    click.echo("\nNative recording prerequisites:")
    if find_spec("openadapt_capture") is None:
        click.echo("  [MISSING] Capture: not installed. Run: " + install)
        return ["capture"]
    try:
        from openadapt_capture.config import config
        from openadapt_capture.video import FFmpegUnavailableError, resolve_ffmpeg
    except Exception:
        click.echo(
            "  [ERROR] Capture: recording dependencies could not be imported. "
            "Reinstall with: " + install
        )
        return ["capture-check"]

    click.echo("  [OK] Capture: recording dependencies are importable.")
    try:
        provision = resolve_ffmpeg(config.VIDEO_FFMPEG_PATH, config.VIDEO_FFPROBE_PATH)
    except FFmpegUnavailableError:
        click.echo(
            "  [MISSING] FFmpeg: no executable could be resolved. Check any "
            "configured FFmpeg path, or " + _doctor_ffmpeg_remedy()
        )
        return ["ffmpeg"]
    except Exception:
        click.echo(
            "  [ERROR] FFmpeg: the recording executable could not be inspected. "
            "Check the configured FFmpeg path and reinstall Capture with: " + install
        )
        return ["ffmpeg-check"]
    click.echo(
        f"  [FOUND] FFmpeg: an executable was resolved from {provision.source}. "
        "The encoder is checked when recording starts; it was not tested here."
    )
    return []


@main.command()
@click.option(
    "--backend",
    type=click.Choice(["web", "windows", "macos", "linux", "rdp", "citrix"]),
    default=None,
    help="Explain setup for one execution surface.",
)
@click.option(
    "--install-browser",
    is_flag=True,
    help="Download Playwright's matching Chromium if missing; do not launch it.",
)
@click.option(
    "--recording",
    is_flag=True,
    help="Also check Capture and FFmpeg for an explicit native --backend.",
)
def doctor(backend: str | None, install_browser: bool, recording: bool):
    """Check system requirements and dependencies."""
    if install_browser and backend not in (None, "web"):
        raise click.UsageError(
            "--install-browser requires --backend web (or no backend)."
        )
    if recording and backend in (None, "web"):
        raise click.UsageError("--recording requires an explicit native --backend.")
    click.echo("OpenAdapt System Check")
    click.echo("=" * 40)

    # Check Python version
    import platform

    click.echo(f"\nPython: {platform.python_version()}")
    click.echo(f"Platform: {platform.system()} {platform.release()}")
    if not _python_supported():
        # Every later check would report the engine as missing and suggest a
        # reinstall that can't help on this interpreter. Say what will.
        click.echo(
            f"  [UNSUPPORTED] The OpenAdapt engine supports Python {_supported_range()}."
        )
        click.echo(_python_remedy())
        raise click.ClickException(
            f"System check failed. Reinstall OpenAdapt with Python {_supported_range()} "
            "as shown above, and then run this command again."
        )

    from importlib.util import find_spec

    failures = []
    native_host_supported = True
    reinstall = _doctor_python_command("-m pip install --upgrade openadapt")
    click.echo("\nSelected execution surface:")
    if backend == "rdp":
        if find_spec("aardwolf") is not None:
            click.echo(
                "  [OK] rdp: browser support is not required and the RDP "
                "transport dependency is installed. Flow checks the target "
                "and credentials when it opens the connection."
            )
        else:
            failures.append("rdp")
            click.echo(
                "  [MISSING] rdp: the RDP transport dependency is not installed. "
                "Run: " + _doctor_python_command('-m pip install "openadapt[rdp]"')
            )
    elif backend and backend != "web":
        extra = _NATIVE_BACKENDS[backend][1]
        status, message = _native_backend_status(
            backend,
            install_command=_doctor_python_command(
                f'-m pip install "openadapt[{extra}]"'
            ),
        )
        native_host_supported = status != "UNSUPPORTED"
        if status != "OK":
            failures.append(backend)
        click.echo(f"  [{status}] {message}")
        if backend == "macos" and status == "OK":
            failures.extend(_doctor_macos_permissions())
        click.echo(
            f"  [--] {backend}: browser support is not required; "
            "no Playwright or Chromium setup will run."
        )
    else:
        playwright = find_spec("playwright") is not None
        if not playwright:
            failures.append("playwright")
            click.echo(
                "  [MISSING] Browser: the base install does not contain "
                "Playwright. Run: " + reinstall
            )
        else:
            _correct_released_flow_x11_sonames()
            try:
                from openadapt_flow._browser_setup import (
                    BROWSER_ENV,
                    _chromium_present,
                    _missing_chromium_system_libs,
                    installed_browser_channel,
                )
            except (ImportError, AttributeError):
                failures.append("browser-diagnostics")
                click.echo(
                    "  [MISSING] Browser: the installed Flow version cannot check "
                    "Chromium dependencies. Run: " + reinstall
                )
            else:
                try:
                    missing_system_libs = _missing_chromium_system_libs()
                except Exception:
                    failures.append("browser-system-library-check")
                    click.echo(
                        "  [ERROR] Browser: OpenAdapt could not check Chromium's "
                        "system libraries. Reinstall OpenAdapt, then run this "
                        "command again."
                    )
                else:
                    if missing_system_libs:
                        failures.append("browser-system-libraries")
                        click.echo(
                            "  [MISSING] Browser: Chromium needs these system "
                            f"libraries: {', '.join(missing_system_libs)}"
                        )
                        click.echo(
                            "  Install them once: "
                            + _doctor_python_command(
                                "-m playwright install-deps chromium"
                            )
                        )
                    else:
                        try:
                            chromium = _chromium_present()
                        except Exception:
                            failures.append("chromium-check")
                            click.echo(
                                "  [ERROR] Browser: OpenAdapt could not inspect "
                                "the installed Chromium build. Reinstall "
                                "OpenAdapt, then run this command again."
                            )
                        else:
                            if not chromium and install_browser:
                                import subprocess

                                click.echo(
                                    "  [INSTALL] Downloading Playwright's matching "
                                    "Chromium (up to 5 minutes)."
                                )
                                try:
                                    subprocess.run(
                                        [
                                            sys.executable,
                                            "-m",
                                            "playwright",
                                            "install",
                                            "chromium",
                                        ],
                                        check=True,
                                        capture_output=True,
                                        text=True,
                                        timeout=300,
                                    )
                                    chromium = _chromium_present()
                                    if not chromium:
                                        raise RuntimeError("Chromium is still missing")
                                except Exception:
                                    failures.append("browser-install")
                                    click.echo(
                                        "  [ERROR] Browser: Chromium installation "
                                        "could not be confirmed. Retry with: "
                                        + _doctor_python_command(
                                            "-m playwright install chromium"
                                        )
                                    )
                            if chromium:
                                click.echo(
                                    "  [OK] Browser: Playwright, Chromium, and its "
                                    "system libraries are ready."
                                )
                            elif not install_browser:
                                choice = os.environ.get(BROWSER_ENV)
                                selection = (choice or "auto").strip().lower()
                                if choice is not None:
                                    click.echo(f"  {BROWSER_ENV} is set to {choice!r}.")
                                channel = (
                                    installed_browser_channel()
                                    if selection == "auto"
                                    else selection
                                )
                                if channel in ("chrome", "msedge"):
                                    name = "Chrome" if channel == "chrome" else "Edge"
                                    message = (
                                        f"OpenAdapt will use {name}. Nothing will be "
                                        "downloaded if it starts successfully."
                                    )
                                elif selection in ("auto", "bundled"):
                                    message = (
                                        "Playwright's headless Chromium will be "
                                        "downloaded once if missing, on the first "
                                        "web action."
                                    )
                                else:
                                    message = (
                                        f"Flow will reject this {BROWSER_ENV} value. "
                                        "Use auto, chrome, msedge, or bundled."
                                    )
                                click.echo(
                                    "  [READY] Browser: Playwright and Chromium's "
                                    f"system libraries are ready. {message}"
                                )

    if recording and backend is not None and native_host_supported:
        failures.extend(_doctor_recording_prerequisites(backend))

    # Core packages: installed by the base `pip install openadapt`. Only
    # these are treated as required; a missing one is a real problem.
    click.echo("\nCore packages (installed with `pip install openadapt`):")
    core = [
        "openadapt_flow",
        "openadapt_agent",
        "playwright",
    ]
    for pkg in core:
        # Inspect package presence without starting its runtime.
        if find_spec(pkg) is not None:
            click.echo(f"  [OK] {pkg}")
        else:
            failures.append(f"core:{pkg}")
            click.echo(
                f"  [MISSING] {pkg} (core dependency). Reinstall with: {reinstall}"
            )

    # Optional packages: opt-in extras the base install intentionally
    # excludes. A missing extra is expected, not a failure — report how to
    # install it rather than flagging it. Maps import name -> extra name.
    click.echo('\nOptional packages (install with `pip install "openadapt[...]"`):')
    optional = [
        ("openadapt_capture", "capture"),
        ("openadapt_ml", "ml"),
        ("openadapt_evals", "evals"),
        ("openadapt_viewer", "viewer"),
        ("openadapt_grounding", "grounding"),
        ("openadapt_retrieval", "retrieval"),
        ("openadapt_privacy", "privacy"),
    ]
    for pkg, extra in optional:
        if find_spec(pkg) is not None:
            click.echo(f"  [OK] {pkg}")
        else:
            click.echo(
                f"  [--] {pkg} (optional). Install with: "
                + _doctor_python_command(f'-m pip install "openadapt[{extra}]"')
            )

    # A GPU and model API keys matter only to the research extras (`openadapt
    # train`, `openadapt eval`). Healthy runs of compiled workflows make no
    # model calls, so a base install doesn't list them as missing.
    research = ("openadapt_ml", "openadapt_evals")
    if all(find_spec(name) is None for name in research):
        click.echo(
            "\nModel access: not required. Healthy runs of compiled workflows "
            "make no model calls."
        )
    else:
        click.echo("\nResearch extras (not used by compiled workflows):")
        try:
            import torch

            if torch.cuda.is_available():
                click.echo(f"  [OK] CUDA available: {torch.cuda.get_device_name(0)}")
            elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                click.echo("  [OK] MPS available (Apple Silicon)")
            else:
                click.echo("  [--] No GPU detected (CPU mode)")
        except ImportError:
            click.echo(
                "  [--] PyTorch not installed (needed only for `openadapt train` "
                "and `openadapt eval run --checkpoint`)"
            )

        for key, agent in (
            ("ANTHROPIC_API_KEY", "api-claude"),
            ("OPENAI_API_KEY", "api-openai"),
        ):
            if os.environ.get(key):
                click.echo(f"  [OK] {key} is set")
            else:
                click.echo(
                    f"  [--] {key} not set (needed only for "
                    f"`openadapt eval run --agent {agent}`)"
                )

    if failures:
        raise click.ClickException(
            "System check failed. Install each required dependency shown as "
            "[MISSING], or use a host that supports each [UNSUPPORTED] surface, "
            "and then run this command again."
        )


if __name__ == "__main__":
    main()
