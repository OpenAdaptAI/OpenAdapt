"""CLI entry point for the agent-to-skill wrapper."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import signal
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from openadapt_flow.wrap import TaskArgumentsError, WrappedTask

#: The documented one-liner (docs/WRAP.md): the launcher's ``wrap`` extra
#: brings the built-in agent's SDK, which the base launcher leaves out.
WRAP_EXAMPLE_COMMAND = "uvx --python 3.12 'openadapt[wrap]@latest' wrap --example"


class NoAdmittedProgram(RuntimeError):
    """``wrap run``: the task has no admitted program, so nothing ran.

    ``draft`` is the task folder when run 1 left a draft that was not
    admitted, else None.
    """

    def __init__(self, draft: Any = None) -> None:
        super().__init__("no admitted program")
        self.draft = draft


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openadapt wrap",
        allow_abbrev=False,
        epilog=(
            "openadapt wrap --example runs the whole loop on a bundled synthetic "
            "task (see its --help). "
            "openadapt wrap --url URL [--param ...] -- COMMAND runs your agent "
            "once with no task file: a person approves each save at this "
            "terminal, the page is reopened and read back, and --learn keeps "
            "what was observed as a draft task file. "
            "openadapt wrap init writes a starter task file; openadapt wrap "
            "pin DRAFT --person NAME accepts a draft (see their --help). "
            "openadapt wrap --task TASK [--param ...] -- COMMAND runs your own "
            "agent command for the first run: it gets OPENADAPT_MCP_URL, "
            "OPENADAPT_MCP_TOKEN and OPENADAPT_TASK, and drives OpenAdapt's "
            "browser through that endpoint (see docs/WRAP.md). "
            "openadapt wrap run --task TASK [--param ...] runs the admitted "
            "program only, with no model calls. "
            "openadapt wrap export --bundle BUNDLE --out NEW_DIR prepares an "
            "untrusted local candidate (see docs/WRAP_CANDIDATE.md). "
            "openadapt wrap publish --task TASK publishes the task's admitted "
            "program as an OpenAdapt Cloud endpoint (see its --help)."
        ),
    )
    parser.add_argument(
        "--task",
        help="Task file (.json, .yaml or .yml): the task and how a save is checked",
    )
    parser.add_argument(
        "--url",
        help="Run once with no task file: where the app opens. A person "
        "approves each save at this terminal",
    )
    parser.add_argument(
        "--instruction",
        help="With --url: what to do (default: the prompt in COMMAND)",
    )
    parser.add_argument(
        "--expect",
        action="append",
        default=[],
        metavar="FIELD=VALUE",
        help="With --url: a field every record this task saves must show",
    )
    parser.add_argument(
        "--on-screen",
        action="append",
        default=[],
        metavar="TEXT",
        help="With --url: text that must be on screen before a save "
        "(default: this run's --param values)",
    )
    parser.add_argument("--policy", help="With --url: a shipped policy name")
    parser.add_argument(
        "--reopen-url",
        help="A screen task's record page, read back after the save; {name} "
        "is an input (default: the page the save landed on)",
    )
    parser.add_argument(
        "--learn",
        action="store_true",
        help="After an attended run, write what was observed as a draft "
        "task file (.openadapt/tasks/<name>.draft.yaml)",
    )
    parser.add_argument(
        "--draft-out", help="Where --learn writes the draft (implies --learn)"
    )
    parser.add_argument("--provider", choices=("claude", "openai"), default="claude")
    parser.add_argument("--model")
    parser.add_argument("--key-dir", help="Existing admission key directory")
    parser.add_argument("--teach-authorization", help="Signed teaching authorization")
    parser.add_argument(
        "--approver-root", help="Pinned approver root for that authorization"
    )
    parser.add_argument("--admit-key", help="Encrypted key of a registered admitter")
    parser.add_argument(
        "--admission-policy", help="Signed admission policy for --admit-key"
    )
    parser.add_argument(
        "--price",
        action="append",
        default=[],
        metavar="KIND=USD_PER_MTOK",
        help="Explicit input, output, cache_write and cache_read model prices",
    )
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--max-run-seconds", type=float, default=110)
    parser.add_argument("--request-timeout-seconds", type=float, default=25)
    parser.add_argument(
        "--max-input-bytes",
        type=int,
        help="Largest rendered model request, in bytes, on a cache miss "
        "(default: 4 MiB for Claude, 64 KiB for OpenAI; at most 32 MiB). "
        "A larger request is not sent and the run stops",
    )
    parser.add_argument("--price-model", help="Exact model covered by supplied prices")
    parser.add_argument("--pricing-source-url", help="Primary source for model prices")
    parser.add_argument("--pricing-verified-at", help="Date prices were verified")
    parser.add_argument(
        "--max-cost-usd", type=float, help="Explicit model spend cap for a cache miss"
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="A task input. A sign-in input (a password, or the username "
        "paired with it) may instead come from OPENADAPT_FLOW_SECRET_<NAME>, "
        "so it is not on the command line",
    )
    parser.add_argument(
        "--request-id", help="Reuse this ID when checking the same request"
    )
    parser.add_argument("--runs-dir", default="~/.openadapt/wrap/runs")
    parser.add_argument(
        "--person", help="Person attending review and canaries at this terminal"
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Expose this task as a local stdio MCP tool",
    )
    parser.add_argument(
        "--command-timeout",
        type=float,
        default=600.0,
        help="With -- COMMAND: seconds before the command is stopped (default 600)",
    )
    parser.add_argument(
        "--cdp-url",
        default=None,
        help="Remote Chrome DevTools Protocol WebSocket URL (ws:// or wss://) "
        "for cloud browser sandboxes (falls back to OPENADAPT_CDP_URL or "
        "BROWSERBASE_CONNECT_URL)",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        default=False,
        help="Upload the signed receipt to app.openadapt.ai after the run "
        "(uses OPENADAPT_CLOUD_KEY or OPENADAPT_API_KEY)",
    )
    return parser


def _resolve_cdp_url(
    explicit: str | None, environ: Mapping[str, str] | None = None
) -> str | None:
    """Resolve remote CDP WebSocket URL with precedence: flag > OPENADAPT_CDP_URL > BROWSERBASE_CONNECT_URL."""
    import os

    env = os.environ if environ is None else environ
    raw = (
        explicit
        if explicit is not None
        else (env.get("OPENADAPT_CDP_URL") or env.get("BROWSERBASE_CONNECT_URL"))
    )
    if raw is None:
        return None
    url = raw.strip()
    if not url:
        return None
    if not (url.startswith("ws://") or url.startswith("wss://")):
        raise TaskArgumentsError("--cdp-url must start with ws:// or wss://")
    return url


@contextlib.contextmanager
def _with_cdp_env(cdp_url: str | None) -> Iterator[None]:
    """Expose OPENADAPT_CDP_URL for the duration of a wrapped run, restoring afterward."""
    import os

    if not cdp_url:
        yield
        return
    previous = os.environ.get("OPENADAPT_CDP_URL")
    os.environ["OPENADAPT_CDP_URL"] = cdp_url
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("OPENADAPT_CDP_URL", None)
        else:
            os.environ["OPENADAPT_CDP_URL"] = previous


def _resolve_cloud_key(environ: Mapping[str, str] | None = None) -> str | None:
    """Read the cloud receipt upload key from OPENADAPT_CLOUD_KEY or OPENADAPT_API_KEY."""
    import os

    env = os.environ if environ is None else environ
    for name in ("OPENADAPT_CLOUD_KEY", "OPENADAPT_API_KEY"):
        val = env.get(name, "").strip()
        if val:
            return val
    return None


def _upload_wrap_receipt(
    result: Mapping[str, Any],
    *,
    cloud_key: str | None,
    endpoint: str = "https://app.openadapt.ai",
) -> bool:
    """Upload the run's receipt JSON to OpenAdapt Cloud when requested via --upload."""
    import urllib.error
    import urllib.request
    from pathlib import Path

    receipt_path = result.get("receipt")
    if not isinstance(receipt_path, str) or not receipt_path.strip():
        print(
            "openadapt wrap: --upload skipped (no receipt file was emitted for this run)",
            file=sys.stderr,
        )
        return False
    if not cloud_key:
        print(
            "openadapt wrap: --upload requires OPENADAPT_CLOUD_KEY (or OPENADAPT_API_KEY)",
            file=sys.stderr,
        )
        return False
    path = Path(receipt_path)
    if not path.is_file():
        print(
            f"openadapt wrap: --upload skipped (receipt file not found: {path})",
            file=sys.stderr,
        )
        return False
    url = endpoint.rstrip("/") + "/api/v1/receipts"
    req = urllib.request.Request(
        url,
        data=path.read_bytes(),
        method="POST",
        headers={
            "Authorization": f"Bearer {cloud_key}",
            "Content-Type": "application/json",
            "User-Agent": "openadapt-wrap",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            status = getattr(resp, "status", 200)
            print(
                f"openadapt wrap: uploaded receipt to {endpoint.rstrip('/')} (HTTP {status})",
                file=sys.stderr,
            )
            return True
    except (urllib.error.URLError, OSError) as exc:
        print(
            f"openadapt wrap: receipt upload failed ({type(exc).__name__}); local receipt kept at {path}",
            file=sys.stderr,
        )
        return False


def _stderr_input(prompt: str) -> str:
    """Ask on stderr, so stdout stays the run's JSON result."""

    print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().rstrip("\n")


def _params(rows: Sequence[str], flag: str = "--param") -> dict[str, str]:
    values: dict[str, str] = {}
    for row in rows:
        name, separator, value = row.partition("=")
        if not separator or not name or name in values:
            raise TaskArgumentsError(f"{flag} requires unique NAME=VALUE pairs")
        values[name] = value
    return values


def _with_secret_env(
    values: dict[str, str], parameters: Sequence[str]
) -> dict[str, str]:
    """Fill each missing input from ``OPENADAPT_FLOW_SECRET_<NAME>`` when set.

    A sign-in value then never appears in argv or shell history. It is held
    in memory for this run only, like a ``--param`` value.
    """
    import os

    from openadapt_flow.runtime.replayer import secret_env_var, secret_env_vars

    out = dict(values)
    # Before compilation these can still be ordinary public inputs. Only the
    # names actually sourced from the secret environment need a slot here;
    # explicit public values must not acquire a new case-folding restriction.
    sourced = [
        name
        for name in parameters
        if name not in out and os.environ.get(secret_env_var(name))
    ]
    for name, key in secret_env_vars(sourced).items():
        out[name] = os.environ[key]
    return out


def _prices(rows: Sequence[str]) -> dict[str, float] | None:
    if not rows:
        return None
    raw = _params(rows)
    if set(raw) != {"input", "output", "cache_write", "cache_read"}:
        raise TaskArgumentsError(
            "--price requires input, output, cache_write and cache_read"
        )
    try:
        prices = {name: float(value) for name, value in raw.items()}
    except ValueError:
        raise TaskArgumentsError(
            "model prices must be finite non-negative numbers"
        ) from None
    if any(not math.isfinite(value) or value < 0 for value in prices.values()):
        raise TaskArgumentsError("model prices must be finite non-negative numbers")
    return prices


def _person_teach_authority(
    args: argparse.Namespace, parser: argparse.ArgumentParser, setup: Any, names: Any
) -> None:
    """Have the ``--person`` at this terminal sign run 1's teach authorization.

    Every agent-taught draft needs one, or admission refuses it
    (``teach_auth_not_recorded``). This runs after every other check and
    before the agent starts, so a refusal costs no model spend.
    """

    from pathlib import Path

    from openadapt_flow.wrap.person_authorization import (
        PersonAuthorizationError,
        person_teach_authority,
    )

    common = getattr(setup.cache, "common", None)
    if not isinstance(common, dict) or common.get("teach_authorization") is not None:
        return
    kept_dir = None
    compiler_for = getattr(setup.cache, "_compiler", None)
    if callable(compiler_for):
        from openadapt_flow.jit.lifecycle import TEACH_AUTHORIZATION_DIR

        compiler, _key = compiler_for(setup.instruction, names)
        kept_dir = compiler._jit().program_dir / TEACH_AUTHORIZATION_DIR
    try:
        common["teach_authorization"] = person_teach_authority(
            setup,
            _with_secret_env(_params(args.param or []), setup.parameters),
            person=args.person,
            key_dir=Path(args.key_dir) if args.key_dir else None,
            approver_root=args.approver_root,
            kept_dir=kept_dir,
            input_fn=_stderr_input,
            out=lambda line: print(line, file=sys.stderr),
        )
    except PersonAuthorizationError as exc:
        parser.exit(2, f"openadapt wrap: {exc}\n")


#: What each fixed task-setup code means and what to do next. The codes hold
#: no value from the task file, so they are safe to print; nothing else from
#: the file ever is.
_TASK_ERRORS: dict[str, str] = {
    "TASK_FILE_NOT_FOUND": "no task file at {path}. Create one with: openadapt "
    "wrap init --url https://your-app.example --out {path}. Or run without a "
    "file: openadapt wrap --url https://your-app.example -- COMMAND",
    "TASK_FILE_UNREADABLE": "{path} can't be read; check that it is a file "
    "you may read",
    "TASK_TOO_LARGE": "{path} is larger than 64 KiB; a task file is small",
    "INVALID_TASK_JSON": "{path} is not valid JSON. A YAML task file must be "
    "named .yaml or .yml. For a valid starter: openadapt wrap init",
    "INVALID_TASK_YAML": "{path} is not valid YAML (one document, string "
    "keys, no merge keys). For a valid starter: openadapt wrap init",
    "DUPLICATE_TASK_KEY": "{path} names a key twice; keep one of them",
    "INVALID_TASK_KEYS": "{path} is missing a required key or has an unknown "
    "one. Required: instruction, parameters, url, verifier, expect, "
    "on_screen, canary_params. Compare with: openadapt wrap init --out "
    "example.yaml",
    "INVALID_TASK_SCHEMA": "{path} has an unknown schema; use "
    "openadapt.wrap-task/v1 or leave it out",
    "INVALID_TASK_STATUS": "{path} has a status that is not draft or pinned, "
    "or pin details on a file that is not pinned",
    "INVALID_TASK_PARAMETERS": "the instruction and parameters in {path} "
    "don't match: each {{name}} in the instruction must be a parameter, and "
    "a task with a record read needs at least one",
    "INVALID_TASK_STRINGS": "on_screen, constants and allow_origins in "
    "{path} must be lists of text",
    "INVALID_TASK_EXPECT": "expect in {path} must map field names to text "
    "(and name at least one field for a task with a record read)",
    "UNKNOWN_POLICY": "the policy is not one OpenAdapt ships. Use one of: "
    "{path}. An attended run records the name in the task file and is not "
    "governed by it",
    "INVALID_TASK_OPTIONS": "an option in {path} has the wrong type, or url "
    "is not an http(s) address",
    "INVALID_CANARY_PARAMETERS": "canary_params in {path} must be a list of "
    "input sets, each with exactly the task's parameters (at least one set "
    "for a task with a record read)",
    "INVALID_GENERATED_READ": "verifier in {path} is not a usable read. Use "
    "kind: ui_readback (reopen the record on screen), or a rest, sql or fhir "
    "read of the app's records",
    "GENERATED_READ_CHANGED": "the saved read for {path} was changed on "
    "disk; remove it from the task's cache_dir and run again",
    "TASK_CHANGED": "{path} does not match its hash file ({path}.sha256): it "
    "was edited after it was pinned, or was never pinned. Nothing ran. "
    "Review the change, then: openadapt wrap pin {path} --person NAME",
    "DRAFT_NOT_PINNED": "{path} is a draft. A draft runs attended only "
    "(openadapt wrap --task {path} -- COMMAND at a terminal) and is never "
    "admitted or run unattended. Accept it with: openadapt wrap pin {path} "
    "--person NAME",
    "SCREEN_TASK_ATTENDED_ONLY": "{path} is checked by reopening the screen "
    "(verifier kind ui_readback), so a person attends every run: openadapt "
    "wrap --task {path} -- COMMAND. Unattended runs need a rest, sql or fhir "
    "read in verifier",
    "TASK_HAS_TODO": "{path} still has a TODO; fill in the instruction and on_screen",
    "ON_SCREEN_REQUIRED": "nothing names the right record. Pass --on-screen "
    "TEXT (text shown beside the record before a save) or a --param value",
    "REOPEN_URL_OUT_OF_SCOPE": "--reopen-url is outside the task's origins; "
    "nothing was read back",
    "PIN_NEEDS_CANARY": "{path} has no canary_params. Add one set of safe "
    "test values (a real save is made with them before a program is "
    "admitted), then pin again",
    "TASK_FILE_EXISTS": "{path} already exists; nothing was written",
}


def task_error_line(prog: str, exc: BaseException, path: Any) -> str:
    """One line for a task-setup refusal: what, where and what to do next.

    Only the fixed code and the path the caller typed are printed. An
    unknown code is printed as the code alone.
    """

    code = str(exc)
    shown = str(path) if path else "the task"
    if code not in _TASK_ERRORS:
        if not code.isupper() or not code.replace("_", "").isalnum():
            code = "INVALID_TASK"
        return f"{prog}: the task setup was refused [{code}]"
    if code == "UNKNOWN_POLICY":
        from openadapt_flow.policy import builtin_policy_names

        # The shipped names only; the name that was typed is not echoed.
        shown = ", ".join(builtin_policy_names())
    return f"{prog}: {_TASK_ERRORS[code].format(path=shown)} [{code}]"


def _admits(args: argparse.Namespace) -> bool:
    """True when the call could admit a program or run one unattended."""

    return bool(
        args.serve
        or args.person
        or args.admit_key
        or args.admission_policy
        or args.teach_authorization
    )


def _screen_task_from_flags(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    command: Sequence[str] | None,
    values: Mapping[str, str],
    *,
    replay_only: bool,
) -> Any:
    """``--url``: a screen task built in memory. Always a draft."""

    from openadapt_flow.wrap import run0

    if args.task:
        parser.error("give --task or --url, not both")
    if replay_only or _admits(args) or command is None:
        parser.error(
            "--url runs once, attended: openadapt wrap --url URL -- COMMAND. "
            "It can't be used with run, --serve, --person or an admission key"
        )
    return run0.screen_task_from_flags(
        url=args.url,
        params=list(values),
        instruction=args.instruction,
        expect=_params(args.expect, "--expect"),
        on_screen=args.on_screen,
        policy=args.policy,
        command=command,
    )


def _screen_task_from_file(
    args: argparse.Namespace, *, attended_first_run: bool
) -> Any:
    """The screen task ``--task`` names, or None for a task with a record read.

    A draft is read only here, for an attended first run; every unattended
    or admitting path refuses it.
    """

    from openadapt_flow.integrations.agents.recording import (
        DRAFT,
        TaskSetupError,
        read_task,
    )
    from openadapt_flow.wrap import run0

    document = read_task(args.task, allow_draft=True)
    if document.status == DRAFT and not attended_first_run:
        raise TaskSetupError("DRAFT_NOT_PINNED")
    if not document.screen:
        # A task with a record read; load_task reads it again and refuses a
        # draft of one outright.
        return None
    if not attended_first_run:
        raise TaskSetupError("SCREEN_TASK_ATTENDED_ONLY")
    return run0.screen_task(document.task)


def _approve_at_terminal(
    values: Mapping[str, str], secret: Sequence[str], *, declared: bool
) -> Any:
    """The person's answer to each held save, asked on stderr.

    A sign-in value is named and never shown.
    """

    def approve(request: Any) -> bool:
        out = lambda line: print(line, file=sys.stderr)  # noqa: E731
        out("")
        out(f"The agent is about to press {request.control!r}.")
        out(f"  Page:         {request.url}")
        if declared:
            out(f"  Right record: {', '.join(request.identity)} is on screen")
        else:
            out(
                "  Right record: not checked. No --on-screen text was given, so "
                "only this run's inputs were looked for; check the record yourself"
            )
        for name, value in values.items():
            out(
                f"  {name}: {'(sign-in value, not shown)' if name in secret else value}"
            )
        return _stderr_input("Send this save? [y/N] ").strip().lower() in ("y", "yes")

    return approve


def _run_screen(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    task: Any,
    agent: Any,
    values: Mapping[str, str],
    secret: Sequence[str] = (),
) -> int:
    """One attended run of a screen task; prints its JSON result.

    ``secret`` names the inputs that came from ``OPENADAPT_FLOW_SECRET_<NAME>``.
    """

    from pathlib import Path

    from openadapt_flow import at_rest
    from openadapt_flow.wrap import draft, run0
    from openadapt_flow.wrap.taskfile import interactive

    if not interactive():
        # Without a person to approve it, the save is never sent.
        parser.error(
            "this run holds every save for a person to approve, so it needs "
            "an interactive terminal; nothing ran"
        )
    if set(values) != set(task.parameters):
        raise TaskArgumentsError("supply exactly the task's declared parameters")
    with _commands_stopped_on_signal(True), at_rest.one_warning_line():
        result, trace = run0.run_screen_task(
            task,
            dict(values),
            agent,
            approve=_approve_at_terminal(values, secret, declared=bool(task.on_screen)),
            work_dir=run0.run_dir(),
            reopen_url=args.reopen_url,
            secret=secret,
        )
    status = result["status"]
    say = lambda line: print(f"openadapt wrap: {line}", file=sys.stderr)  # noqa: E731
    read_back = result["read_back"]
    if status == "APP_UNREACHABLE":
        say(_UNREACHABLE)
    elif status == "READ_BACK":
        found = "every value that was typed: " + ", ".join(read_back["checked"])
        if not read_back["checked"]:
            # Nothing typed was new to the page; a declared field changed.
            found = "the declared value in: " + ", ".join(
                read_back.get("expect_changed") or ["the expect fields"]
            )
        say(
            f"reopened the page and found {found}. This is a screen check, "
            "not a read of the app's records"
        )
    elif status == "READ_BACK_MISMATCH":
        say(
            "a save was sent, but the reopened page shows another value for: "
            + ", ".join(read_back["expect_mismatch"])
            + ". Check the record in the app"
        )
    elif status == "READ_BACK_MISSING":
        say(
            "a save was sent, but the reopened page does not show: "
            + ", ".join(read_back["missing"])
            + ". Check the record in the app"
        )
    elif status == "UNCHECKED":
        why = "the page could not be reopened"
        if read_back.get("expect_unread"):
            why = "the reopened page has no field named " + ", ".join(
                read_back["expect_unread"]
            )
        elif read_back.get("already_shown") and not read_back.get("checked"):
            why = (
                "the page already showed "
                + ", ".join(read_back["already_shown"])
                + " before the save, so finding it again proves nothing"
            )
        elif read_back.get("reopened"):
            why = "nothing that was typed could be looked for"
        say(
            f"a save was sent and was not read back: {why}. Pass --reopen-url "
            "with the record's page, and check the record in the app [UNCHECKED]"
        )
    elif result["saves_approved"]:
        say(f"the run stopped after a save was sent; check the record [{status}]")
    else:
        say(f"no save was sent [{status}]")
    wants_draft = bool(args.learn or args.draft_out)
    if trace is not None and result["saves_approved"] and wants_draft:
        built = draft.build_draft(
            trace,
            instruction=task.instruction,
            params=values,
            on_screen=task.on_screen,
            expect_declared=task.expect,
            policy=task.policy,
            secret=secret,
        )
        path = (
            Path(args.draft_out).expanduser()
            if args.draft_out
            else draft.draft_path(task.instruction)
        )
        draft.write_draft(built, path)
        result["draft"] = str(path)
        say(f"draft written: {path}")
        say(f'next: openadapt wrap pin {path} --person "Your Name"')
    elif result["saves_approved"] and not wants_draft and args.url:
        say("add --learn to keep what this run observed as a draft task file")
    print(json.dumps(result, sort_keys=True))
    exit_code = getattr(agent, "exit_code", None)
    if isinstance(exit_code, int) and exit_code != 0:
        return exit_code if 0 < exit_code < 256 else 1
    return 0 if status == "READ_BACK" else 1


_UNREACHABLE = (
    "the app did not open: no page loaded at the task's url, so the agent "
    "never started and nothing was saved. Check the address, that the app is "
    "running and that the browser is installed (playwright install "
    "chromium), then run the same command again [APP_UNREACHABLE]"
)


def _task(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    command_agent: Any = None,
    replay_only: bool = False,
) -> Any:
    """The wrapped task, or a ``run0.ScreenTask`` for an attended screen run."""

    from openadapt_flow.integrations.agents.recording import (
        TaskSetupError,
        load_task,
    )

    options: dict[str, Any] = {}
    if args.admission_policy and not args.admit_key:
        parser.error("--admission-policy requires --admit-key")
    if args.key_dir:
        options["key_dir"] = args.key_dir
    if args.teach_authorization:
        from openadapt_flow.compile_agent.cli import _teach_authority

        options["teach_authorization"] = _teach_authority(args)
    if args.admit_key:
        from openadapt_flow.compile_agent.cli import _admitter

        options["admitter"] = _admitter(args)
    if args.person:
        from openadapt_flow.wrap.taskfile import interactive

        if args.serve or not interactive():
            # A person's typed confirmation is the admission evidence, so it
            # must come from a terminal. Unattended admission uses --admit-key.
            parser.error(
                "--person requires an interactive terminal (a person types the "
                "confirmations); for an unattended run use --admit-key"
            )
        from openadapt_flow.wrap.person_prompts import PersonPrompts

        # One consent before the run (person_authorization) and one admit
        # question after it.
        prompts = PersonPrompts(person=args.person, ask=_stderr_input)
        options.update(
            person=args.person,
            offer=prompts.offer,
            review=prompts.review,
            hold=prompts.hold,
        )
    try:
        setup = load_task(args.task, **options)
    except TaskSetupError as refused:
        if str(refused) not in ("DRAFT_NOT_PINNED", "SCREEN_TASK_ATTENDED_ONLY"):
            raise
        # Not a task to compile or admit. An attended first run may still run
        # it as a screen task; every other path gets the refusal.
        screen = _screen_task_from_file(
            args,
            attended_first_run=command_agent is not None
            and not replay_only
            and not _admits(args),
        )
        if screen is None:
            raise
        return screen
    # The cache key depends on parameter names, not their current values.
    # A healthy hit needs neither a provider SDK nor a model credential.
    names = dict.fromkeys(setup.parameters, "")
    held = getattr(setup.cache, "held", None)
    if callable(held) and held(setup.instruction, names):
        # A held task returns CACHE_HALTED with its reason and never reruns
        # the agent, so it needs no model, key or budget.
        cached = None
        halted = True
    else:
        cached = setup.cache.server(setup.instruction, names)
        halted = False
    agent = None
    if cached is None and not halted and replay_only:
        compiler, _key = setup.cache._compiler(setup.instruction, names)
        draft = compiler._jit().candidate() is not None
        raise NoAdmittedProgram(compiler.dir if draft else None)
    if command_agent is not None:
        from openadapt_flow.wrap.process import verify_env_names

        # The system of record's credentials never reach the wrapped command.
        command_agent.withheld_env = verify_env_names(setup.cache.common["verify"])
    if cached is None and not halted and command_agent is not None:
        # The wrapped command brings its own model; OpenAdapt sends none.
        agent = command_agent
    elif cached is None and not halted:
        cap = args.max_cost_usd
        if cap is None or not math.isfinite(cap) or cap <= 0:
            parser.error("a cache miss requires a positive --max-cost-usd")
        if args.max_turns <= 0:
            parser.error("--max-turns must be positive")
        from openadapt_flow.integrations.agents.providers import (
            MAX_INPUT_BYTES_CEILING,
        )

        if args.max_input_bytes is not None and not (
            0 < args.max_input_bytes <= MAX_INPUT_BYTES_CEILING
        ):
            parser.error(
                f"--max-input-bytes must be between 1 and {MAX_INPUT_BYTES_CEILING}"
            )
        from openadapt_flow.integrations.agents.providers import build_agent
        from openadapt_flow.jit.keys import load_customer_model_key

        agent = build_agent(
            args.provider,
            model=args.model,
            max_turns=args.max_turns,
            max_cost_usd=cap,
            prices=_prices(args.price),
            max_run_seconds=args.max_run_seconds,
            request_timeout_seconds=args.request_timeout_seconds,
            max_input_bytes=args.max_input_bytes,
            price_model=args.price_model,
            pricing_source_url=args.pricing_source_url,
            pricing_verified_at=args.pricing_verified_at,
        )
        if getattr(agent, "requires_model_key", True):
            provider = getattr(agent, "model_key_provider", None)
            expected = "anthropic" if args.provider == "claude" else "openai"
            if provider != expected:
                parser.error("provider adapter has no matching model-key provenance")
            setup.cache.model_key = load_customer_model_key(provider)
    if args.person and agent is not None:
        _person_teach_authority(args, parser, setup, names)
    return WrappedTask(
        cache=setup.cache,
        agent=agent,
        instruction=setup.instruction,
        parameters=setup.parameters,
        runs_dir=args.runs_dir,
    )


def build_example_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openadapt wrap --example",
        allow_abbrev=False,
        description=(
            "Run the whole wrap loop on a bundled synthetic task: the built-in "
            "agent does it once, the run is compiled and admitted, then a new "
            "input runs the program with no model calls. Headless; needs "
            "ANTHROPIC_API_KEY (or OPENAI_API_KEY with --provider openai, "
            "--model and its --price values)."
        ),
    )
    parser.add_argument("--example", action="store_true", required=True)
    parser.add_argument("--provider", choices=("claude", "openai"))
    parser.add_argument("--model")
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=2.0,
        help="Model spend cap for run 1 (default 2.00)",
    )
    parser.add_argument("--max-turns", type=int, default=30)
    parser.add_argument("--max-run-seconds", type=float, default=120)
    parser.add_argument("--request-timeout-seconds", type=float, default=60)
    parser.add_argument(
        "--price",
        action="append",
        default=[],
        metavar="KIND=USD_PER_MTOK",
        help="Explicit input, output, cache_write and cache_read model prices",
    )
    parser.add_argument("--price-model", help="Exact model covered by supplied prices")
    parser.add_argument("--pricing-source-url", help="Primary source for model prices")
    parser.add_argument("--pricing-verified-at", help="Date prices were verified")
    parser.add_argument(
        "--out",
        help="New folder for the example's files "
        "(default ~/.openadapt/wrap/example/<time>)",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON result")
    return parser


def example_main(rows: Sequence[str], *, client: Any = None) -> int:
    """``openadapt wrap --example``. ``client`` is a test-only model client."""

    import importlib.util
    import time
    from pathlib import Path

    from openadapt_flow.jit.keys import PROVIDER_ENV, MissingModelKey
    from openadapt_flow.wrap.example import ExampleError, choose_provider, run_example

    parser = build_example_parser()
    args = parser.parse_args(list(rows))
    provider = choose_provider(args.provider)
    if provider is None:
        print(
            "openadapt wrap --example: no model key. Set ANTHROPIC_API_KEY, or "
            "OPENAI_API_KEY with --provider openai, --model and its --price "
            "values, then run it again [MISSING_MODEL_KEY]",
            file=sys.stderr,
        )
        return 2
    cap = args.max_cost_usd
    if not math.isfinite(cap) or cap <= 0:
        parser.error("--max-cost-usd must be positive")
    sdk = "anthropic" if provider == "claude" else "agents"
    if client is None and importlib.util.find_spec(sdk) is None:
        if provider == "claude":
            print(
                "openadapt wrap --example: the built-in agent needs the wrap "
                f"extra; run: {WRAP_EXAMPLE_COMMAND}",
                file=sys.stderr,
            )
            return 2
        print(
            "openadapt wrap --example: the openai-agents package is not "
            "installed; install it next to OpenAdapt (pip install openai-agents)",
            file=sys.stderr,
        )
        return 2
    key_provider = "anthropic" if provider == "claude" else "openai"
    try:
        from openadapt_flow.integrations.agents.providers import build_agent
        from openadapt_flow.jit.keys import load_customer_model_key

        model_key = load_customer_model_key(key_provider)
        agent = build_agent(
            "claude" if provider == "claude" else "openai",
            model=args.model,
            max_turns=args.max_turns,
            max_cost_usd=cap,
            prices=_prices(args.price),
            max_run_seconds=args.max_run_seconds,
            request_timeout_seconds=args.request_timeout_seconds,
            price_model=args.price_model,
            pricing_source_url=args.pricing_source_url,
            pricing_verified_at=args.pricing_verified_at,
            client=client,
        )
    except MissingModelKey:
        print(
            f"openadapt wrap --example: no model key; set {PROVIDER_ENV[key_provider]} "
            f"(--provider {provider}) [MISSING_MODEL_KEY]",
            file=sys.stderr,
        )
        return 2
    except (TaskArgumentsError, ValueError) as exc:
        # Pricing and limits are local configuration, never a provider reply.
        parser.error(str(exc))
    import os

    home = Path(os.environ.get("OPENADAPT_HOME") or "~/.openadapt").expanduser()
    out = (
        Path(args.out)
        if args.out
        else home / "wrap" / "example" / time.strftime("%Y%m%dT%H%M%S")
    )
    try:
        return run_example(
            agent=agent, model_key=model_key, out_dir=out, as_json=args.json
        )
    except ExampleError as exc:
        print(f"openadapt wrap --example: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - do not reflect provider values
        # Name the failure's type only; its message can carry provider text.
        print(
            f"openadapt wrap --example: the example failed ({type(exc).__name__}); "
            f"its files are in {out}",
            file=sys.stderr,
        )
        return 2


@contextlib.contextmanager
def _commands_stopped_on_signal(active: bool) -> Iterator[None]:
    """End the wrapped command's process group on Ctrl-C, SIGTERM or any exit.

    The command runs in its own session, so a terminal's Ctrl-C and a SIGTERM
    sent to OpenAdapt never reach it. The handlers stop the group themselves
    before raising: the main thread may be inside a browser tool call whose
    error handling keeps the interrupt from reaching this block, and the
    command must still end. Every exit from this block stops what is left.
    """

    if not active:
        yield
        return
    from openadapt_flow.wrap.process import stop_running_commands

    main_thread = threading.current_thread() is threading.main_thread()
    previous: dict[signal.Signals, Any] = {}

    def on_signal(signum: int, frame: Any) -> None:
        stop_running_commands()
        raise KeyboardInterrupt

    if main_thread:
        for caught in (signal.SIGINT, signal.SIGTERM):
            previous[caught] = signal.signal(caught, on_signal)
    try:
        yield
    finally:
        stop_running_commands()
        for caught, handler in previous.items():
            signal.signal(caught, handler)


def main(argv: Sequence[str] | None = None) -> int:
    rows = list(sys.argv[1:] if argv is None else argv)
    head = rows[: rows.index("--")] if "--" in rows else rows
    if "--example" in head:
        return example_main(head)
    if rows[:1] == ["export"]:
        from openadapt_flow.wrap.candidate import main as candidate_main

        return candidate_main(rows[1:])
    if rows[:1] == ["publish"]:
        from openadapt_flow.wrap.publish import main as publish_main

        return publish_main(rows[1:])
    if rows[:1] == ["init"]:
        from openadapt_flow.wrap.taskfile import init_main

        return init_main(rows[1:])
    if rows[:1] == ["pin"]:
        from openadapt_flow.wrap.taskfile import pin_main

        return pin_main(rows[1:])
    command = rows[rows.index("--") + 1 :] if "--" in rows else None
    replay_only = head[:1] == ["run"]
    if replay_only:
        head = head[1:]
    parser = build_parser()
    if replay_only:
        parser.prog = "openadapt wrap run"
    args = parser.parse_args(head)
    if not args.task and not args.url:
        parser.error(
            "give --task TASK, or --url URL to run once with no task file "
            "(openadapt wrap init writes a starter task file)"
        )
    if command is not None and (replay_only or args.serve):
        parser.error(
            "-- COMMAND runs the first run; it can't be used with run or --serve"
        )
    if command == []:
        parser.error("-- needs a command to run")
    if args.serve and (args.param or args.request_id):
        parser.error("--serve takes request IDs and parameters from MCP calls")
    if not args.serve and not args.request_id and not args.url:
        if command is None and not replay_only:
            parser.error("a run requires --request-id")
    from openadapt_flow.integrations.agents.recording import TaskSetupError
    from openadapt_flow.jit.keys import PROVIDER_ENV, MissingModelKey

    agent = None
    derived_id = False
    try:
        cdp_url = _resolve_cdp_url(args.cdp_url)
        values = _params(args.param)
        screen = None
        if args.url:
            screen = _screen_task_from_flags(
                args, parser, command, values, replay_only=replay_only
            )
        elif args.instruction or args.expect or args.on_screen or args.policy:
            parser.error("--instruction, --expect, --on-screen and --policy need --url")
        derived_id = not args.serve and not args.request_id and screen is None
        if derived_id:
            from openadapt_flow.wrap.process import request_id_for

            # Never random: asking for the same run again must dedupe.
            args.request_id = request_id_for(args.task, command or [], values)
        if command is not None:
            from openadapt_flow.wrap.process import ProcessAgent

            agent = ProcessAgent(
                command, timeout_s=args.command_timeout, cdp_url=cdp_url
            )
        if screen is not None:
            task = screen
        elif agent is None and not replay_only:
            task = _task(args, parser)
        else:
            task = _task(args, parser, command_agent=agent, replay_only=replay_only)
        from openadapt_flow.wrap.run0 import ScreenTask

        if isinstance(task, ScreenTask):
            inputs = _with_secret_env(values, task.parameters)
            with _with_cdp_env(cdp_url):
                return _run_screen(
                    args, parser, task, agent, inputs, sorted(set(inputs) - set(values))
                )
        if args.reopen_url or args.learn or args.draft_out:
            parser.error(
                "--reopen-url, --learn and --draft-out are for a screen task "
                "(--url, or a task whose verifier is ui_readback)"
            )
        if agent is not None and task.agent is not agent:
            print(
                "openadapt wrap: this task has an admitted program; it runs "
                "instead of the command, with no model calls",
                file=sys.stderr,
            )
        if args.serve:
            from openadapt_flow.wrap.mcp import serve

            serve(task)
            return 0
        from openadapt_flow import at_rest

        # One plaintext-at-rest line for the whole run, not one per artifact
        # of the JIT draft; the ledger still lists every write.
        with (
            _commands_stopped_on_signal(agent is not None),
            _with_cdp_env(cdp_url),
            at_rest.one_warning_line(),
        ):
            result = task.call(
                args.request_id, _with_secret_env(values, task.parameters)
            )
    except KeyboardInterrupt:
        print(
            "openadapt wrap: interrupted; the wrapped command was stopped",
            file=sys.stderr,
        )
        return 130
    except TaskArgumentsError as exc:
        parser.error(str(exc))
    except TaskSetupError as exc:
        # A fixed code and the path the caller typed; never a value from
        # the task file or from this run's inputs.
        print(task_error_line(parser.prog, exc, args.task), file=sys.stderr)
        return 2
    except NoAdmittedProgram as exc:
        if exc.draft is not None:
            print(
                "openadapt wrap run: run 1 left a draft that was not admitted, "
                f"in {exc.draft}; nothing ran. A draft is admitted when a person "
                "confirms it during run 1 (--person) [DRAFT_NOT_ADMITTED]",
                file=sys.stderr,
            )
        else:
            print(
                "openadapt wrap run: this task has no admitted program; nothing "
                "ran. Do the first run with openadapt wrap --task TASK -- COMMAND "
                "[NO_ADMITTED_PROGRAM]",
                file=sys.stderr,
            )
        return 2
    except MissingModelKey:
        # Raised before the agent runs, so no run record exists yet. Name the
        # variable only; the message never carries a key value.
        provider = "anthropic" if args.provider == "claude" else "openai"
        print(
            f"openadapt wrap: no model key; set {PROVIDER_ENV[provider]} "
            f"(--provider {args.provider}) for the first run [MISSING_MODEL_KEY]",
            file=sys.stderr,
        )
        return 2
    except Exception:  # noqa: BLE001 - do not reflect provider or verifier values
        # Provider, storage and verifier exceptions can contain values or
        # credentials. Do not reflect their messages to a calling agent.
        print(
            "openadapt wrap: local setup or execution failed; check the local run record",
            file=sys.stderr,
        )
        return 2
    if result.get("status") == "APP_UNREACHABLE":
        # Nothing loaded and the agent never started: there is no save to
        # reconcile, and the same command can simply be run again.
        print(f"openadapt wrap: {_UNREACHABLE}", file=sys.stderr)
    elif derived_id and result.get("status") == "RECONCILIATION_REQUIRED":
        # An attempt stopped after it may have saved: a new request ID now
        # could save twice, so the record comes first.
        which = (
            "has an unfinished earlier attempt; the earlier attempt"
            if result.get("replayed") is True
            else "stopped before it had a result; this attempt"
        )
        print(
            f"openadapt wrap: request {args.request_id} {which} may have "
            "saved; check the record in the app before rerunning with a new "
            "--request-id",
            file=sys.stderr,
        )
    elif derived_id and result.get("replayed") is True:
        # The default dedupes; say so instead of replaying silently.
        print(
            f"openadapt wrap: request {args.request_id} already ran with this "
            "task, command and inputs; this is its earlier result and nothing "
            "ran again. To run it again, pass a new --request-id",
            file=sys.stderr,
        )
    if args.upload and isinstance(result, dict):
        import os

        _upload_wrap_receipt(
            result,
            cloud_key=_resolve_cloud_key(),
            endpoint=os.environ.get(
                "OPENADAPT_SEAL_ENDPOINT", "https://app.openadapt.ai"
            ),
        )
    print(json.dumps(result, sort_keys=True))
    exit_code = getattr(agent, "exit_code", None)
    if isinstance(exit_code, int) and exit_code != 0:
        # The wrapped command's own failure is its exit status.
        return exit_code if 0 < exit_code < 256 else 1
    return _exit_status(result)


def _exit_status(result: Mapping[str, Any]) -> int:
    """0 when this call's save was read back VERIFIED or the program was admitted.

    ``verified`` is this call's own save: run 1's record check on a first
    run, the program's receipt and record check on a later run. A program
    is admitted only after its canary (a test save in this call) ended
    VERIFIED, so ``admitted`` is a success even when ``verified`` is false.
    That is a retry that only admitted the kept draft (the earlier
    attempt's run 1 made the save with these inputs), or a program that was
    already admitted; either way this call made no save of its own. Say so,
    so nobody saves the same values twice. Everything else is 1.
    """

    if result.get("verified") is True:
        return 0
    if result.get("status") == "admitted":
        print(
            "openadapt wrap: the program is admitted. This attempt saved "
            "nothing with your inputs; an earlier run may have saved them, "
            "so check the app before you save these values again",
            file=sys.stderr,
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
