"""``openadapt-flow compile-agent``: compile an agent's first verified run.

A computer-use agent does the task once in the app at ``--url``. That run is
real: the agent makes the entry in that app. Point ``--url`` at a test copy
with test records. If the system of record shows exactly the record the task
named, the run is compiled into a program that later runs with no model calls.

::

    openadapt-flow compile-agent "Open the referral for Jane Sample and save this note: {note}" \\
        --url http://localhost:8080/#tasks --verify verify.yaml \\
        --param note="Follow up in two weeks" \\
        --expect patient_id=p1 --on-screen "Jane Sample" --on-screen "MRN P1" \\
        --admit-key agent.pem --admission-policy signed-policy.json

    openadapt-flow compile-agent run <task dir> --param note="Recheck in ten days"

    openadapt-flow compile-agent admit <task dir> --admit-as "Dana Reviewer" \\
        --canary-param note="Canary test note"

``admit`` is for a draft that waits for a person, such as one an agent taught
over MCP (``openadapt-agent serve --teach``): at an interactive terminal the
person confirms the proposed record checks if nobody has yet, reviews the
steps, attends the canary and admits. ``--admit-key`` admits with a
registered key instead, after the checks are confirmed.

The command is re-entrant. Run it again with the same arguments and it picks
up where it stopped: the agent runs only when the task has no draft and no
admitted program. Confirming the proposed record checks is a person's step at
an interactive terminal; without one, the command stops with the draft
waiting and says so.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = ["add_parser", "cmd_compile_agent"]


def _write_adapter(ref: Optional[str]) -> Any:
    if not ref:
        return None
    from openadapt_flow.teach_scope import load_write_adapter

    try:
        return load_write_adapter(ref)
    except (ImportError, AttributeError, ValueError) as exc:
        raise SystemExit(f"--write-adapter: {exc}") from None


def _teach_authority(args: argparse.Namespace) -> Any:
    """``--teach-authorization`` as a TeachAuthority, checked now; or None."""

    path = getattr(args, "teach_authorization", None)
    if not path:
        return None
    from openadapt_flow.teach_authorization import TeachAuthority

    return TeachAuthority(
        Path(path),
        key_dir=Path(args.key_dir) if args.key_dir else None,
        approver_root=getattr(args, "approver_root", None),
    )


def _pairs(items: Optional[list[str]], flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise SystemExit(f"{flag} takes NAME=VALUE, got {item!r}")
        out[name] = value
    return out


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "compile-agent",
        help=(
            "Run a computer-use agent once against --url (it writes to that app; "
            "use a test copy), check the record it wrote, and compile the run "
            "into a program that runs with no model calls"
        ),
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    p.add_argument(
        "prompt",
        help=(
            'the task, with {name} for each --param; "run" to run a compiled '
            'task; "admit" to confirm and admit a waiting draft; or "emit" / '
            '"re-emit" to re-emit mcp/server.py and skills for an admitted task'
        ),
    )
    p.add_argument(
        "task_dir",
        nargs="?",
        help="with run, admit, emit, or re-emit: the compiled task directory",
    )
    p.add_argument("--param", action="append", metavar="NAME=VALUE")
    p.add_argument(
        "--url",
        help="the app's entry URL; the agent makes real entries there, so use a test copy",
    )
    p.add_argument(
        "--backend",
        choices=["web", "windows", "macos", "linux", "rdp", "citrix"],
        default="web",
        help=(
            "the surface the app runs on, as for record --backend. A desktop, "
            "RDP or Citrix app is named by --config instead"
        ),
    )
    p.add_argument(
        "--config",
        help=(
            "deployment.yaml; a non-web backend section (windows, macos, linux, "
            "rdp, citrix) is the app the agent drives, built by build_backend"
        ),
    )
    p.add_argument(
        "--verify",
        help="verify.yaml whose verifier: section reads the system of record",
    )
    p.add_argument(
        "--expect",
        action="append",
        metavar="FIELD=VALUE",
        help="a field the new record must have, such as patient_id=p1",
    )
    p.add_argument(
        "--on-screen",
        action="append",
        metavar="TEXT",
        help="the record's identity as the screen shows it; checked before every save",
    )
    p.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        metavar="URL",
        help=(
            "another origin run 1's browser may reach (a sign-in host, a CDN); "
            "every origin but the app's is refused otherwise"
        ),
    )
    p.add_argument(
        "--allow-text",
        action="append",
        default=[],
        metavar="TEXT",
        help=(
            "more text the agent may type in run 1 (a test user name); it may "
            "always type the inputs, the --expect values and the --on-screen text"
        ),
    )
    p.add_argument(
        "--write-adapter",
        metavar="MODULE:ATTR",
        help=(
            "the app's write adapter (openadapt_flow.teach_scope.WriteAdapter): "
            "run 1's writes are read before they are sent"
        ),
    )
    p.add_argument(
        "--teach-authorization",
        metavar="STATEMENT",
        help=(
            "a person's signed teach authorization (openadapt-flow "
            "teach-authorization): run 1 is scoped by it, and the flags may only "
            "narrow it. Without one the draft is refused at admission"
        ),
    )
    p.add_argument(
        "--approver-root",
        default=None,
        help=(
            "the approver root the teach authorization's signer is checked under "
            "(default OPENADAPT_APPROVER_ROOT)"
        ),
    )
    p.add_argument(
        "--agent",
        default="claude",
        help=(
            "claude (default), or a JSON file of scripted steps or code-action "
            "scripts (no model calls)"
        ),
    )
    p.add_argument(
        "--vision",
        choices=["code", "selective", "every_turn"],
        default="code",
        help=(
            "code (default): act through one terminal-style tool, every save read "
            "back (docs/CODE_AS_ACTION.md); selective: the structural listing; "
            "every_turn: a screenshot after every action"
        ),
    )
    p.add_argument(
        "--model",
        default=None,
        help="model id (default claude-sonnet-5-5 for code, claude-opus-5-5 otherwise)",
    )
    p.add_argument("--effort", default="medium")
    p.add_argument("--max-cost", type=float, default=2.0, help="USD cap for run 1")
    p.add_argument("--task-id", default=None)
    p.add_argument("--cache", default=".openadapt-compile-agent")
    p.add_argument("--key-dir", default=None, help="JIT admission key directory")
    p.add_argument("--policy", default="clinical-write", help="Flow risk policy")
    p.add_argument(
        "--drop-field",
        action="append",
        default=[],
        help="a proposed match field to leave out of the checks (changes every save)",
    )
    p.add_argument(
        "--admit-key",
        help="encrypted key of a registered admitter, or of an agent with --admission-policy",
    )
    p.add_argument("--admission-policy", help="signed admission policy for --admit-key")
    p.add_argument(
        "--canary-param",
        action="append",
        metavar="NAME=VALUE",
        help=(
            "the value each canary saves; a canary is a real save on the record "
            "--expect names, so use a value that is safe there (required to admit)"
        ),
    )
    p.add_argument(
        "--admit-as",
        help="a person who reviews, attends the canary and admits at this terminal",
    )
    p.add_argument(
        "--hold",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="ask at this terminal before every save in run 1 (default: on at a terminal)",
    )
    p.add_argument("--show-browser", action="store_true")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.set_defaults(func=cmd_compile_agent)


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _agent(args: argparse.Namespace) -> Any:
    from openadapt_flow.compile_agent.agents import ClaudeAgent, ScriptedAgent

    if args.agent == "claude":
        return ClaudeAgent(
            vision=args.vision,
            model=args.model or "",
            effort=args.effort,
            max_cost_usd=args.max_cost,
        )
    raw = json.loads(Path(args.agent).read_text(encoding="utf-8"))
    if "scripts" in raw:
        from openadapt_flow.compile_agent.code_action import ScriptedCodeAgent

        return ScriptedCodeAgent(
            scripts=raw["scripts"], principal_id=raw.get("principal_id")
        )
    return ScriptedAgent(steps=raw["steps"], principal_id=raw.get("principal_id"))


def _admitter(args: argparse.Namespace) -> Any:
    if not args.admit_key:
        return None
    from openadapt_flow.jit import authority, lifecycle

    key_dir = Path(args.key_dir) if args.key_dir else lifecycle.default_key_dir()
    policy = (
        authority.SignedAdmissionPolicy.load(args.admission_policy)
        if args.admission_policy
        else None
    )
    return authority.principal_from_key(
        authority.load_encrypted_key(Path(args.admit_key)), key_dir, policy=policy
    )


def _terminal_confirm(
    ask: Callable[[str], str],
) -> Callable[[dict[str, Any]], Optional[str]]:
    def confirm(proposed: dict[str, Any]) -> Optional[str]:
        print("Proposed record checks (from the records read around run 1):")
        for effect in proposed["effects"]:
            print(f"  {effect['kind']}:")
            for name, value in effect["match"].items():
                print(f"    {name} = {value}")
        print(f"  file: {proposed['file']}")
        print(
            "Parameters (each run supplies a new value): "
            + (", ".join(proposed["params"]) or "none")
        )
        name = ask("Your name (the person confirming these checks): ").strip()
        if not name:
            return None
        if ask("Type ok to confirm them: ").strip().lower() != "ok":
            return None
        return name

    return confirm


def _terminal_review(
    ask: Callable[[str], str],
) -> Callable[[str, dict[str, Any]], bool]:
    def review(stage: str, shown: dict[str, Any]) -> bool:
        if stage == "review":
            print("The compiled program's steps:")
            for step in shown["steps"]:
                print(
                    f"  {step.get('id')}: {step.get('action')} {step.get('intent') or ''}"
                )
            print(f"Parameters: {', '.join(shown['params']) or 'none'}")
            prompt = "Type ok to confirm you reviewed every step: "
        else:
            for canary in shown["canaries"]:
                stamp = canary.get("stamp") or {}
                # The suffix tells the person which record the canary saved.
                suffix = (
                    f" ({stamp['param']} ends in {stamp['suffix']})"
                    if stamp.get("param") and stamp.get("suffix")
                    else ""
                )
                print(
                    f"Canary: {canary['status']}, receipt "
                    f"{canary['receipt_outcome']}{suffix}"
                )
            prompt = "Type ok to admit this program: "
        return ask(prompt).strip().lower() == "ok"

    return review


def _terminal_hold(ask: Callable[[str], str]) -> Callable[[Any], bool]:
    def hold(request: Any) -> bool:
        print(
            f"The agent is about to press {request.control!r} with "
            f"{', '.join(request.identity)} on screen."
        )
        if request.screenshot:
            print(f"  screen: {request.screenshot}")
        return ask("Allow this save? [y/N] ").strip().lower() in ("y", "yes")

    return hold


def _print(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return
    for key, value in result.items():
        if value in (None, {}, []):
            continue
        if isinstance(value, dict):
            value = json.dumps(value, sort_keys=True, default=str)
        print(f"{key}: {value}")


def cmd_compile_agent(
    args: argparse.Namespace,
    *,
    ask: Callable[[str], str] = input,
    interactive: Callable[[], bool] = _interactive,
) -> int:
    from openadapt_flow.compile_agent.pipeline import (
        FirstRunCompiler,
        compile_first_run,
    )

    params = _pairs(getattr(args, "param", None), "--param")
    if args.prompt == "admit":
        return _cmd_admit(args, ask=ask, interactive=interactive)
    if args.prompt == "run":
        if not args.task_dir:
            raise SystemExit("compile-agent run needs the compiled task directory")
        replay = FirstRunCompiler.load(args.task_dir).run(**params)
        _print(replay.to_dict(), args.json)
        return 0 if replay.verified else 1
    if args.prompt in ("emit", "re-emit"):
        if not args.task_dir:
            raise SystemExit(
                f"compile-agent {args.prompt} needs the compiled task directory"
            )
        compiler = FirstRunCompiler.load(args.task_dir)
        jit = compiler._jit()
        if not jit.admitted:
            raise SystemExit(
                f"{args.task_dir} has no admitted program; compile and admit first"
            )
        emitted = compiler.emit()
        _print(emitted, args.json)
        return 0
    from openadapt_flow.compile_agent.pipeline import UnsupportedTarget, check_target

    backend = args.backend
    surface_config = None
    if args.config:
        from openadapt_flow.backends.factory import _normalize_kind
        from openadapt_flow.compile_agent.pipeline import BACKENDS
        from openadapt_flow.deployment import load_deployment

        section = load_deployment(args.config, allow_unresolved=True).backend
        backend = (section.kind or "web").strip().lower()
        if backend not in BACKENDS:
            print(
                f"compile-agent: --config names backend {backend!r}; use one of "
                f"{', '.join(BACKENDS)}. Nothing ran.",
                file=sys.stderr,
            )
            return 2
        if _normalize_kind(backend) != "web":
            # A native or remote app: the deployment's backend section names
            # it, and build_backend opens it for run 1, the canaries and runs.
            surface_config = args.config
    try:
        if surface_config is None:
            check_target(args.url or "http://unset", backend)
        elif args.url:
            raise UnsupportedTarget(
                f"--url names a web app; the {backend!r} app comes from --config. "
                "Nothing ran."
            )
    except UnsupportedTarget as exc:
        print(f"compile-agent: {exc}", file=sys.stderr)
        return 2
    missing = [f for f in ("verify",) if not getattr(args, f)]
    if surface_config is None and not args.url:
        missing.append("url")
    if missing or not args.expect or not args.on_screen:
        raise SystemExit(
            "compile-agent needs --url (or --config for a desktop, RDP or Citrix "
            "app), --verify, at least one --expect FIELD=VALUE and at least one "
            "--on-screen TEXT"
        )
    tty = interactive()
    hold = (
        _terminal_hold(ask) if (args.hold if args.hold is not None else tty) else None
    )
    if hold is not None and not tty:
        raise SystemExit("--hold asks a person at this terminal; there is none")
    model_key = None
    agent = _agent(args)
    if getattr(agent, "requires_model_key", True):
        from openadapt_flow.jit.keys import load_customer_model_key

        model_key = load_customer_model_key("anthropic")
    result = compile_first_run(
        args.prompt,
        params=params,
        url=args.url,
        verify=args.verify,
        expect=_pairs(args.expect, "--expect"),
        on_screen=args.on_screen,
        agent=agent,
        surface_config=surface_config,
        confirm_checks=_terminal_confirm(ask) if tty else None,
        drop_fields=args.drop_field,
        admitter=_admitter(args),
        person=args.admit_as,
        review=_terminal_review(ask) if (tty and args.admit_as) else None,
        canary_params=(
            [_pairs(args.canary_param, "--canary-param")] if args.canary_param else None
        ),
        hold=hold,
        task_id=args.task_id,
        policy=args.policy,
        cache_dir=args.cache,
        key_dir=args.key_dir,
        model_key=model_key,
        headless=not args.show_browser,
        allow_origins=args.allow_origin,
        constants=args.allow_text,
        write_adapter=_write_adapter(args.write_adapter),
        teach_authorization=_teach_authority(args),
    )
    out = result.to_dict()
    if result.status == "draft" and not tty:
        out["next"] = (
            "a person confirms the proposed checks: run this same command again at "
            "an interactive terminal"
        )
    _print(out, args.json)
    return (
        0
        if result.admitted
        else (3 if result.status in ("draft", "needs_person") else 1)
    )


def _cmd_admit(
    args: argparse.Namespace,
    *,
    ask: Callable[[str], str],
    interactive: Callable[[], bool],
) -> int:
    """A person (or a registered key) admits a draft that waits in TASK_DIR."""

    from openadapt_flow.compile_agent.pipeline import CONFIRMED_FILE, FirstRunCompiler

    if not args.task_dir:
        raise SystemExit("compile-agent admit needs the compiled task directory")
    compiler = FirstRunCompiler.load(args.task_dir)
    compiler.teach_authorization = _teach_authority(args)
    jit = compiler._jit()
    if jit.admitted:
        _print({"status": "admitted", "detail": "already admitted"}, args.json)
        return 0
    if jit.candidate() is None:
        raise SystemExit(f"{args.task_dir} has no draft waiting")
    tty = interactive()
    if not (compiler.out_dir / CONFIRMED_FILE).is_file():
        if not tty:
            raise SystemExit(
                "a person confirms the proposed record checks at an interactive "
                "terminal; there is none"
            )
        name = _terminal_confirm(ask)(compiler.proposed())
        if name is None:
            print("Not confirmed; nothing changed.")
            return 3
        compiler.confirm_checks(principal_id=name, drop_fields=args.drop_field)
    admitter = _admitter(args)
    if admitter is None and not args.admit_as:
        raise SystemExit("pass --admit-as YOUR NAME, or --admit-key")
    if admitter is None and not tty:
        raise SystemExit("--admit-as needs an interactive terminal")
    result = compiler.admit(
        admitter=admitter,
        person=None if admitter is not None else args.admit_as,
        review=_terminal_review(ask) if admitter is None else None,
        canary_params=(
            [_pairs(args.canary_param, "--canary-param")] if args.canary_param else None
        ),
    )
    if result.admitted:
        result.emitted = compiler.emit()
    _print(result.to_dict(), args.json)
    return (
        0
        if result.admitted
        else (3 if result.status in ("draft", "needs_person") else 1)
    )
