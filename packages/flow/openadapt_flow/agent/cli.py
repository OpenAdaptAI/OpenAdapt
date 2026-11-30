"""``openadapt-agent`` CLI: serve workflows over MCP, emit Agent Skills.

Subcommands:

- ``serve`` — with no flags, a sandbox: one synthetic workflow that shows
  every result your agent can get back. ``--mode production --bundles DIR``
  serves an operator's compiled workflows; ``--mode attended`` also lets a
  person at this computer answer paused runs. ``--bundles DIR`` alone stays
  read-only. ``--authoring`` adds first-demo stdio tools and does not imply
  runs.
- ``authoring connect`` — outbound mailbox client for hosted ChatGPT.com /
  Claude.ai (claim ``oab_``, poll wait=0, Allow-per-sub). Not an HTTP
  listener. Overlay chrome stays Desktop-only.
- ``seal verify`` / ``seal keys pin`` — check a Seal offline against keys a
  person pinned (trust on first use, explicit rotation).
- ``serve --teach-browser`` — read-only teach tools: the agent does a
  browser task once, and it becomes a ``taught_<name>`` tool that downloads
  a checked file with no model calls.
- ``example-app`` — a local reports portal to teach a first task on.
- ``emit-skill`` — write a PHI-safe Agent Skill for one workflow from its
  card: purpose, inputs, and how to read the four outcomes.

``serve`` stays local stdio. Hosted ChatGPT.com reaches this computer through
``authoring connect`` (outbound HTTPS), not a port-forwarded MCP server.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from openadapt_flow.agent import __version__
from openadapt_flow.agent.contract import APPROVAL_MODES
from openadapt_flow.agent.runner import RunnerConfig, default_runs_dir

__all__ = ["build_parser", "main"]


def _authoring_section(args: argparse.Namespace) -> object:
    """The ``backend:`` section to pin for authoring, with
    ``--authoring-from-config``; otherwise None.

    A ``--config`` given only for runs never pins authoring by itself. A web
    section is pinned with ``--url --headed`` instead (a fresh browser window).
    """

    from openadapt_flow.agent.authoring import AuthoringError

    if not getattr(args, "authoring_from_config", False):
        return None
    if not args.config:
        raise AuthoringError("--authoring-from-config needs --config deploy.yaml")
    from openadapt_flow.deployment import load_deployment

    try:
        section = load_deployment(args.config).backend
    except (OSError, ValueError) as exc:
        raise AuthoringError(f"could not read {args.config}: {exc}") from exc
    if (section.kind or "web").strip().lower() == "web":
        raise AuthoringError(
            "the deployment file names a web app; pass --url URL --headed to "
            "record it in a new Chromium window"
        )
    return section


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openadapt-agent",
        description=(
            "Your AI agent decides what to enter. OpenAdapt enters it in the app "
            "and checks that it saved. 'serve' with no flags starts a sandbox."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "serve",
        help=(
            "Serve workflows to your AI agent over MCP (stdio). With no flags, "
            "serve the sandbox."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--mode",
        choices=("sandbox", "attended", "production"),
        default=None,
        help=(
            "sandbox (default with no --bundles): one synthetic workflow that "
            "shows every result. production: run the compiled workflows in "
            "--bundles. attended: production plus decisions on paused runs by a "
            "person at this computer. --bundles without --mode stays read-only."
        ),
    )
    p.add_argument(
        "--bundles",
        default=None,
        help=(
            "Bundle directory: either one compiled bundle, or a directory "
            "whose immediate subdirectories are bundles. Needed for "
            "--mode production and --mode attended."
        ),
    )
    p.add_argument(
        "--sandbox-engine",
        choices=("auto", "flow", "simulated"),
        default="auto",
        help=(
            "Advanced. flow drives the synthetic app in a hidden browser (needs "
            "the tutorial extra); simulated returns the same results without "
            "opening it. auto picks flow when it can."
        ),
    )
    p.add_argument(
        "--authoring",
        action="store_true",
        help=(
            "Register first-demo authoring tools over local stdio: observe, "
            "start_record, click, halt. Local Claude Code path is the first "
            "authoring UI. Pass --url --headed to pin Playwright Chromium "
            "with empty cookies; pause_for_input is how a person signs in "
            "there. --url is not the Chrome window you already signed into. "
            "Omit --url to pin a unique frontmost Chrome window after login "
            "(macOS; no DOM identity). Local stdio may also type through the "
            "recorder; hosted MCP remains pause-only. Does not enable run "
            "tools. This process stays stdio and must not be served over HTTP."
        ),
    )
    p.add_argument(
        "--authoring-from-config",
        action="store_true",
        help=(
            "With --authoring and --config: record the app the deployment "
            "file's backend: section names (windows, macos, linux, a local "
            "rdp or citrix client window), the same app its runs drive. "
            "Network RDP (rdp_host) is refused for authoring."
        ),
    )
    p.add_argument(
        "--windows-agent-url",
        metavar="URL",
        help=(
            "With --authoring: drive a native Windows app through the Flow "
            "Windows agent server running on the Windows computer (for example "
            "http://localhost:5001, or an SSH-forwarded port from another "
            "computer). "
            "The agent's input goes through the same synthetic-input path "
            "replay uses. The token comes from OAFLOW_AGENT_TOKEN."
        ),
    )
    p.add_argument(
        "--remote-window",
        metavar="APP",
        help=(
            "With --authoring: drive the RDP or Citrix session shown in this "
            "local client window (app name, for example 'Microsoft Remote "
            "Desktop'). Screen-only: the agent clicks pixels and presses keys."
        ),
    )
    p.add_argument(
        "--remote-window-title",
        metavar="TITLE",
        help="With --remote-window or --citrix: pick one window by its title.",
    )
    p.add_argument(
        "--citrix",
        action="store_true",
        help=(
            "With --authoring: drive the local Citrix Workspace window "
            "(--remote-window overrides the app name). Screen-only."
        ),
    )
    p.add_argument(
        "--authoring-screens",
        choices=("off", "scrubbed", "unscrubbed"),
        default="off",
        help=(
            "With --authoring: let the agent see the pinned window through the "
            "screen tool, so it can drive a native Windows app or a remote "
            "session from pixels. scrubbed removes identifiers first and "
            "shares nothing if that fails. Default off."
        ),
    )
    p.add_argument(
        "--no-ledger",
        action="store_true",
        help=(
            "Don't serve the task-ledger tools (open_job, get_job, add_items, "
            "record_evidence, ask_user, get_answer, change_constraint, "
            "close_job). They are on whenever runs or guarded saves are."
        ),
    )
    p.add_argument(
        "--guard",
        default=None,
        metavar="VERIFY_YAML",
        help=(
            "Serve only the guarded-save tools (guard_begin, guard_commit, "
            "guard_confirm) for any agent's own writes. VERIFY_YAML is the "
            "verify-run file: the system-of-record reader and the record the "
            "save must produce. Needs --guard-tasks and --guard-state."
        ),
    )
    p.add_argument(
        "--teach",
        default=None,
        metavar="VERIFY_YAML",
        help=(
            "Add the teach tools: the agent does a task once in the app at --url "
            "(or the --config backend: Windows, macOS, Linux, RDP, Citrix), "
            "Flow checks the saved record through VERIFY_YAML's verifier, "
            "compiles the run, and once it is admitted the agent calls it as a "
            "tool with no model calls. Run 1 makes a real entry: use a test copy."
        ),
    )
    p.add_argument(
        "--verify",
        default=None,
        metavar="CONTRACTS_DIR",
        help=(
            "Serve only the verify tools (verify_contracts, verify_begin, "
            "verify_check, verify_recheck): any agent calls them around its own writes, and gets "
            "a verified receipt or a refusal. CONTRACTS_DIR holds the write "
            "contracts (<name>.yaml, openadapt.verify/v1)."
        ),
    )
    p.add_argument(
        "--verify-state",
        default=None,
        help="With --verify: where baselines and receipts go (default ~/.openadapt/verify)",
    )
    p.add_argument(
        "--teach-browser",
        action="store_true",
        help=(
            "Serve the read-only teach tools: the agent does a browser task "
            "once at a URL the person gives, the task ends in a download, and "
            "it becomes a taught_<name> tool that runs with no model calls. "
            "The browser sends no POST, PUT, PATCH or DELETE. Read-only "
            "teaching needs that guard, so a --config naming a desktop, RDP or "
            "Citrix app is refused; teach those apps with --teach VERIFY_YAML "
            "--config, where every save is read back. A web --config is "
            "refused too: --teach-browser takes its URL from the person."
        ),
    )
    p.add_argument(
        "--contracts",
        default=None,
        metavar="DIR",
        help=(
            "With --teach-browser: folder of write contracts (<name>.yaml, "
            "openadapt.verify/v1). A taught task that names one may save, and "
            "every run of it is verified against it."
        ),
    )
    p.add_argument(
        "--sign-in",
        action="append",
        default=[],
        metavar="NAME=ENV",
        help=(
            "With --teach-browser: an input the server types for the agent, "
            "from environment variable ENV (a username or password). The value "
            "never reaches the agent or the taught program. Repeat for more."
        ),
    )
    p.add_argument(
        "--tools-dir",
        default=None,
        help="With --teach-browser: where taught tools live (default ~/.openadapt/tools)",
    )
    p.add_argument(
        "--files-dir",
        default=None,
        help=(
            "With --teach-browser: where downloaded files go "
            "(default ~/Downloads/OpenAdapt)"
        ),
    )
    p.add_argument(
        "--teach-dir",
        default=None,
        metavar="DIR",
        help="With --teach: where drafts and taught programs live (default RUNS_DIR/teach)",
    )
    p.add_argument(
        "--teach-key",
        default=None,
        metavar="PEM",
        help=(
            "With --teach and --teach-policy: the encrypted key of the registered "
            "agent that may admit what it taught (passphrase from "
            "$OPENADAPT_JIT_KEY_PASSPHRASE). Without it, a person admits at a "
            "terminal (openadapt-flow compile-agent admit)."
        ),
    )
    p.add_argument(
        "--teach-policy",
        default=None,
        metavar="JSON",
        help=(
            "With --teach-key: the admission policy a person signed "
            "(openadapt-flow jit sign-policy). The agent admits its own draft "
            "only if it sets allow_self_admission."
        ),
    )
    p.add_argument(
        "--key-dir",
        default=None,
        metavar="DIR",
        help="With --teach: the JIT key directory (default $OPENADAPT_JIT_KEY_DIR or ~/.openadapt/jit)",
    )
    p.add_argument(
        "--teach-authorization",
        default=None,
        metavar="STATEMENT",
        help=(
            "With --teach or --teach-browser: a person's signed teach "
            "authorization (openadapt-flow teach-authorization). Run 1 is scoped "
            "by it; without one, --teach drafts are refused at admission and "
            "--teach-browser teaches and runs no write. With --repair-access: it lets a calling "
            "agent's fix be approved (it must cover repair). Its signer is checked under the deployment config's approvers section (--config) only."
        ),
    )
    p.add_argument(
        "--teach-hold",
        action="store_true",
        help=(
            "With --teach on a web app: a person also approves every save in "
            "the client's form (always on for other surfaces)."
        ),
    )
    p.add_argument(
        "--teach-screens",
        choices=("off", "scrubbed", "unscrubbed"),
        default="off",
        help=(
            "With --teach: add teach_screen so the agent sees the app (RDP and "
            "Citrix need it). scrubbed shares nothing if scrubbing fails."
        ),
    )
    p.add_argument(
        "--teach-tasks",
        default=None,
        metavar="DIR",
        help=(
            "With --teach: folder of <task_id>.json task files the operator "
            "wrote (openadapt.guard-task/v1). teach_start must then name one, "
            "and its record and inputs come from the file, not the agent."
        ),
    )
    p.add_argument(
        "--teach-allow-origin",
        action="append",
        default=[],
        metavar="URL",
        help=(
            "With --teach: another origin run 1's browser may reach (a sign-in "
            "host, a CDN); every origin but the app's is refused otherwise"
        ),
    )
    p.add_argument(
        "--teach-write-adapter",
        default=None,
        metavar="MODULE:ATTR",
        help=(
            "With --teach: the app's write adapter, so run 1's writes are read "
            "before they are sent (openadapt_flow.teach_scope.WriteAdapter)"
        ),
    )
    p.add_argument(
        "--guard-tasks",
        default=None,
        metavar="DIR",
        help="With --guard: folder of <task_id>.json task files the operator wrote",
    )
    p.add_argument(
        "--guard-state",
        default=None,
        metavar="DIR",
        help=(
            "With --guard: folder for baselines, approval requests, receipts and "
            "the per-task ledger"
        ),
    )
    p.add_argument(
        "--guard-approval",
        choices=("each_item", "not_gated"),
        default="each_item",
        help="With --guard: each_item (default) holds every save for a person",
    )
    p.add_argument(
        "--tutorial",
        action="store_true",
        help=(
            "Older name for --mode sandbox. Synthetic only. Cannot be combined "
            "with --bundles, --url, or --config."
        ),
    )
    p.add_argument(
        "--allow-run",
        action="store_true",
        help=(
            "Older name for --mode production (with --bundles) or --mode sandbox "
            "(without). Without a mode or this flag, --bundles stays read-only."
        ),
    )
    p.add_argument(
        "--allow-protected-export",
        action="store_true",
        help=(
            "DANGER: export raw workflow labels, recorded values, intents, "
            "local paths, reports, stdout, stderr, and exception detail to the "
            "MCP client. Off by default; enable only for an explicitly trusted "
            "local client inside the protected data boundary."
        ),
    )
    p.add_argument(
        "--allow-synthetic-recorded-defaults",
        action="store_true",
        help=(
            "DEMO ONLY: let omitted workflow parameters reuse recorded values. "
            "Use only with synthetic demonstrations; production requires every "
            "declared parameter so a run cannot silently target the recorded "
            "customer or record."
        ),
    )
    p.add_argument(
        "--allow-attended-actions",
        action="store_true",
        help=(
            "Part of --mode attended. Register governed Reject/Teach/Escalate tools "
            "for signed durable pauses. With --config, also register Continue/Skip "
            "through Flow's deployment-bound live verifier and deterministic "
            "resume path."
        ),
    )
    p.add_argument(
        "--url",
        default=None,
        help="Target app URL passed to every `openadapt-flow run` (operator-fixed)",
    )
    p.add_argument(
        "--config",
        default=None,
        metavar="YAML",
        help=(
            "Deployment config YAML forwarded to `openadapt-flow run --config`. "
            "With --authoring-from-config, its backend: section also names the "
            "app to record."
        ),
    )
    p.add_argument(
        "--policy",
        default=None,
        metavar="NAME-OR-PATH",
        help=(
            "Certifying policy forwarded to `openadapt-flow run --policy` "
            "and used by get_workflow's certification check"
        ),
    )
    p.add_argument(
        "--runs-dir",
        default=None,
        help=(
            "Directory for run records and evidence (default: "
            "$OPENADAPT_AGENT_RUNS_DIR, else ~/.openadapt/runs; the sandbox "
            "uses ~/.openadapt/agent-sandbox). Never relative to the folder "
            "the client starts the server in."
        ),
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        metavar="SECONDS",
        help="Per-call timeout for each governed run (default: 600)",
    )
    p.add_argument(
        "--approval-mode",
        choices=APPROVAL_MODES,
        default=None,
        help=(
            "Per-save approval passed to every `openadapt-flow run`. Unset "
            "(the default): Flow decides, and each save waits for approval "
            "(each_item) under every profile; a run waiting "
            "for that approval reports needs_review. not_gated turns the pause "
            "off for every run this server starts, and each run's result and "
            "Flow's report record that. Callers can't change it."
        ),
    )
    p.add_argument(
        "--admissions",
        default=None,
        metavar="DIR",
        help=(
            "Add prepare_admission, list_admissions and decide_admission: the "
            "`openadapt-flow admit` command over recordings in DIR/recordings "
            "and shadow candidates in DIR/shadow-candidates. A person decides "
            "in the client's form, or, with --delegate-approvals, the agent "
            "decides as that approver. An agent can't decide an admission it "
            "prepared."
        ),
    )
    p.add_argument(
        "--approver-grant",
        default=None,
        metavar="FILE",
        help=(
            "With --admissions and --delegate-approvals: the approver grant a "
            "person signed (openadapt-flow approver-grant sign) that lets "
            "AGENT_ID decide admissions. It must name AGENT_ID, cover the "
            "workflow and let an agent approve saves; Flow verifies it on "
            "every decision. Without it only a person decides."
        ),
    )
    p.add_argument(
        "--delegate-approvals",
        default=None,
        metavar="AGENT_ID",
        help=(
            "Let the calling agent answer saves that wait for an approval, as "
            "the opaque id AGENT_ID (for example agent:intake-bot). Adds the "
            "list_approval_requests and answer_approval_request tools. Flow "
            "accepts the agent's answer only under a person-signed approver "
            "grant (openadapt-flow run --approver-policy) that names AGENT_ID "
            "and allows an agent for that step; by default only a person may "
            "answer. Runs this server starts record AGENT_ID as their "
            "initiator, so the agent can never approve its own runs. Flow "
            "records the agent and the grant's digest as the approver."
        ),
    )
    p.add_argument(
        "--allow-url-override",
        action="store_true",
        help=(
            "Permit MCP callers to pass a per-call `url` argument (default: "
            "the target URL is fixed by --url/--config at server start)"
        ),
    )
    p.add_argument(
        "--flow-cli",
        default=None,
        help=(
            "Command used to invoke the flow CLI (default: this "
            "interpreter's `python -m openadapt_flow`, so the flow "
            "installed alongside this server is always the one that runs); "
            "may contain spaces, e.g. 'openadapt-flow'"
        ),
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help=(
            "Keep a deployment-configured attended web session visible to the "
            "local operator (required for web Continue/Skip)."
        ),
    )
    p.add_argument(
        "--allow-model-grounding",
        action="store_true",
        help=(
            "Explicit CLI opt-in for configured off-box model grounding. A "
            "deployment config may also opt in; otherwise verification remains local."
        ),
    )
    p.add_argument(
        "--extra-run-arg",
        action="append",
        default=[],
        metavar="ARG",
        help=(
            "Extra argument appended to every `openadapt-flow run` "
            "invocation (repeatable; operator-fixed, e.g. "
            "--extra-run-arg=--allow-unencrypted for a demo bundle)"
        ),
    )
    p.add_argument(
        "--repair-access",
        default=None,
        metavar="FILE",
        help=(
            "Screen access setting for repairs, written by `openadapt-agent "
            "repair access`. Without it, halted runs still return needs_repair "
            "but no screens, and teach_repair is not offered."
        ),
    )
    p.add_argument(
        "--repair-dir",
        default=None,
        metavar="DIR",
        help="Where repair tokens, approvals, and candidates live (default RUNS_DIR/.repair).",
    )
    p.add_argument(
        "--hold-on-halt",
        type=float,
        default=300.0,
        metavar="SECONDS",
        help=(
            "With --repair-access, keep a halted browser run's page open this "
            "long so teach_repair acts on it (default 300; 0 turns it off)."
        ),
    )
    p.add_argument(
        "--handoffs",
        action="store_true",
        help=(
            "Add get_handoff (a run's result with its signed receipt, to pass "
            "to another agent) and verify_handoff (check one another agent "
            "sent). --a2a turns this on."
        ),
    )
    p.add_argument(
        "--handoff-keys",
        default=None,
        metavar="REGISTRY",
        help=(
            "The key registry verify_handoff trusts (openadapt.receipt-keys/v1). "
            "Default: this computer's key and pinned OpenAdapt Cloud keys."
        ),
    )
    p.add_argument(
        "--a2a",
        action="store_true",
        help=(
            "Serve over the Agent2Agent (A2A) protocol (HTTP, JSON-RPC and "
            "HTTP+JSON) instead of MCP stdio, with an Agent Card at "
            "/.well-known/agent-card.json. Needs the a2a extra."
        ),
    )
    p.add_argument(
        "--a2a-host",
        default=None,
        help=(
            "Address to listen on (default: this computer's loopback address "
            "only). Any other needs --a2a-token-file."
        ),
    )
    p.add_argument("--a2a-port", type=int, default=8770, help="Port (default 8770)")
    p.add_argument(
        "--a2a-public-url",
        default=None,
        metavar="URL",
        help="The URL other agents use to reach this server, for the Agent Card.",
    )
    p.add_argument(
        "--a2a-token-file",
        default=None,
        metavar="FILE",
        help=(
            "A file holding the bearer token (32+ characters) every A2A request "
            "must carry. Required off loopback."
        ),
    )
    p.add_argument(
        "--a2a-tck-scenarios",
        action="store_true",
        help=(
            "For running the official A2A TCK: answer its scripted tck-* "
            "messages. Needs --mode sandbox and loopback."
        ),
    )
    p.set_defaults(func=_cmd_serve)

    repair = sub.add_parser(
        "repair",
        help="Control whether calling agents may help repair halted runs (local only).",
        allow_abbrev=False,
    )
    repair_sub = repair.add_subparsers(dest="repair_command", required=True)
    access = repair_sub.add_parser(
        "access",
        help="Set screen access for repairs for one workflow or the whole organization.",
        allow_abbrev=False,
    )
    scope = access.add_mutually_exclusive_group(required=True)
    scope.add_argument("--workflow", help="Workflow name from list_workflows")
    scope.add_argument("--org", action="store_true", help="Default for every workflow")
    access.add_argument(
        "--screens",
        required=True,
        choices=("off", "scrubbed_only", "ask_each_time", "allow_unscrubbed"),
    )
    access.add_argument(
        "--by", required=True, help="Your name, recorded with the setting"
    )
    access.add_argument("--file", required=True, help="The --repair-access file")
    access.set_defaults(func=_cmd_repair_access)
    approve = repair_sub.add_parser(
        "approve-screen",
        help="Look at the exact screen a calling agent would get for one repair, and approve it.",
        allow_abbrev=False,
    )
    approve.add_argument("token_id", help="token_id from the needs_repair result")
    approve.add_argument(
        "--by", required=True, help="Your name, recorded with the approval"
    )
    approve.add_argument("--repair-access", required=True, metavar="FILE")
    approve.add_argument("--repair-dir", required=True, metavar="DIR")
    approve.set_defaults(func=_cmd_repair_approve)

    authoring = sub.add_parser(
        "authoring",
        help=(
            "Hosted authoring mailbox client (ChatGPT.com / Claude.ai). "
            "Outbound HTTPS only; not an HTTP listener."
        ),
        allow_abbrev=False,
    )
    authoring_sub = authoring.add_subparsers(dest="authoring_command", required=True)
    connect = authoring_sub.add_parser(
        "connect",
        help=(
            "Claim an openadapt://runner link or pack URL, poll wait=0, "
            "and prompt Allow per chat account"
        ),
        description=(
            "Claim an openadapt://runner link or pack URL, poll wait=0, "
            "and prompt Allow per chat account. Overlay chrome stays "
            "Desktop-only. Continue uses record_observed; it does not type "
            "secrets. This process only makes outbound HTTPS."
        ),
        allow_abbrev=False,
    )
    connect.add_argument(
        "target",
        help=(
            "openadapt://runner?pack=…&bind=oab_…&origin=https://openadapt.ai "
            "or https://openadapt.ai/j/{id} (bind required to claim)"
        ),
    )
    connect.add_argument(
        "--url",
        default=None,
        help=(
            "Launch Playwright Chromium with empty cookies at this URL. "
            "Not the browser you are already signed into."
        ),
    )
    connect.add_argument(
        "--headed",
        action="store_true",
        help="Keep the Playwright window visible (required to sign in in the app).",
    )
    connect.set_defaults(func=_cmd_authoring_connect)

    p = sub.add_parser(
        "example-app",
        help=(
            "Run a small reports portal on this computer to teach a first task "
            "on: a date-filtered sales report with an Export CSV link."
        ),
        allow_abbrev=False,
    )
    p.add_argument("--port", type=int, default=8765, help="Port (default 8765)")
    p.set_defaults(func=_cmd_example_app)

    p = sub.add_parser(
        "emit-skill",
        help=(
            "Write an Agent Skill for one workflow: what it does, its inputs, and "
            "how to read the result. No recorded values, step text, or secrets."
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument("--out", required=True, help="Parent directory for the skill folder")
    p.add_argument(
        "--include-bundle",
        action="store_true",
        help=(
            "Also copy the compiled bundle next to SKILL.md. The copy is protected "
            "workflow data; install it only where that data may live."
        ),
    )
    p.set_defaults(func=_cmd_emit_skill)

    from openadapt_flow.agent.seal_cli import add_seal_parser

    add_seal_parser(sub)

    return parser


def _resolve_mode(args: argparse.Namespace) -> Optional[str]:
    """Pick the server mode from --mode and the older flags it replaces.

    Returns None for an authoring-only server. Raises ValueError with the
    message to print when the flags conflict.
    """
    if args.mode is not None:
        if args.mode == "sandbox":
            if args.bundles:
                raise ValueError("--mode sandbox cannot be combined with --bundles")
            return "sandbox"
        if not args.bundles:
            raise ValueError(f"--mode {args.mode} needs --bundles")
        args.allow_run = True
        if args.mode == "attended":
            args.allow_attended_actions = True
        return args.mode
    if args.tutorial:
        return "sandbox"
    if args.bundles:
        # Older flags: a person can answer paused runs with or without runs.
        return "attended" if args.allow_attended_actions else "production"
    if args.authoring:
        return None
    return "sandbox"


def _legacy_runs_dir(args: argparse.Namespace) -> Optional[Path]:
    """An earlier version's implicit ``./runs`` that this default would skip.

    Before ~/.openadapt/runs, the default was ./runs in whatever folder the
    client started the server. Its request-id ledger and pauses live there;
    silently using a new folder would let a resent request_id run again. Only
    checked when the operator named no folder.
    """
    if args.runs_dir or os.environ.get("OPENADAPT_AGENT_RUNS_DIR", "").strip():
        return None
    legacy = Path("runs").resolve()
    if not (legacy / "openadapt-agent").is_dir():
        return None
    if legacy == default_runs_dir().expanduser().resolve():
        return None
    return legacy


def _cmd_serve(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.bridge import AgentBridge
    from openadapt_flow.agent.flow_service import open_attended_service
    from openadapt_flow.agent.runner import default_flow_cli
    from openadapt_flow.agent.tutorial import TutorialError

    def serve(*bridges: Any, **options: Any) -> None:
        bridge = bridges[0] if bridges else None
        if bridge is not None and (args.handoffs or args.a2a):
            from openadapt_flow.agent.handoff_tools import HandoffTools

            bridge.handoffs = HandoffTools(registry_path=args.handoff_keys)
        if args.a2a:
            from openadapt_flow.agent import a2a_server

            a2a_server.serve(bridge, a2a_config)
            return
        from openadapt_flow.agent.mcp import serve as serve_mcp

        serve_mcp(*bridges, **options)

    a2a_config = None
    if args.a2a:
        problem = _a2a_problem(args)
        if problem:
            print(f"serve: {problem}", file=sys.stderr)
            return 2
        from openadapt_flow.agent import a2a_server

        try:
            a2a_config = a2a_server.A2AConfig(
                host=args.a2a_host or a2a_server.DEFAULT_HOST,
                port=args.a2a_port,
                public_url=args.a2a_public_url,
                token=a2a_server.read_token(args.a2a_token_file),
                tck_scenarios=args.a2a_tck_scenarios,
            )
        except (OSError, ValueError) as exc:
            print(f"serve: {exc}", file=sys.stderr)
            return 2
    elif args.a2a_token_file or args.a2a_public_url or args.a2a_tck_scenarios:
        print("serve: the --a2a-* flags need --a2a", file=sys.stderr)
        return 2

    if args.guard:
        return _serve_guard(args, serve)
    if args.verify:
        return _serve_verify(args, serve)
    if args.teach_browser:
        return _serve_teach_browser(args, serve)
    if args.tools_dir or args.files_dir or args.contracts or args.sign_in:
        print(
            "serve: --tools-dir, --files-dir, --contracts and --sign-in need "
            "--teach-browser",
            file=sys.stderr,
        )
        return 2
    if args.teach:
        return _serve_teach(args, serve)
    if (
        args.teach_key
        or args.teach_policy
        or args.teach_dir
        or args.teach_hold
        or args.teach_screens != "off"
    ):
        print("serve: the --teach-* flags need --teach VERIFY_YAML", file=sys.stderr)
        return 2
    desktop_pin = bool(
        args.windows_agent_url
        or args.remote_window
        or args.remote_window_title
        or args.citrix
        or args.authoring_screens != "off"
    )
    if desktop_pin and not args.authoring:
        print(
            "serve: --windows-agent-url, --remote-window, --remote-window-title, "
            "--citrix, and --authoring-screens need --authoring",
            file=sys.stderr,
        )
        return 2
    if args.authoring and args.tutorial:
        print("serve: --authoring cannot be combined with --tutorial", file=sys.stderr)
        return 2
    if args.authoring and args.allow_run and not args.bundles:
        print(
            "serve: --authoring does not imply --allow-run; --allow-run still "
            "requires --bundles",
            file=sys.stderr,
        )
        return 2
    if args.tutorial and (args.bundles or args.url or args.config):
        print(
            "serve: --tutorial cannot be combined with --bundles, --url, or --config",
            file=sys.stderr,
        )
        return 2
    try:
        mode = _resolve_mode(args)
    except ValueError as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    # After mode resolution, so --mode attended is covered too.
    if args.allow_attended_actions and args.flow_cli:
        print(
            "serve: attended actions require the openadapt-flow installed in "
            "this interpreter; --flow-cli cannot select a different runtime",
            file=sys.stderr,
        )
        return 2
    if mode == "sandbox" and (args.url or args.config):
        print(
            "serve: the sandbox runs a synthetic app; --url and --config need "
            "--mode production --bundles DIR",
            file=sys.stderr,
        )
        return 2
    if args.approval_mode and mode not in {"production", "attended"}:
        print(
            "serve: --approval-mode applies to runs of your workflows; it needs "
            "--mode production or --mode attended with --bundles",
            file=sys.stderr,
        )
        return 2
    if args.approval_mode and not args.flow_cli:
        from openadapt_flow.agent import approval

        if not approval.flow_supports_approval_modes():
            print(
                "serve: --approval-mode needs an openadapt-flow with approval "
                "modes; the one installed here has none, so its runs have no "
                "per-save pause to set",
                file=sys.stderr,
            )
            return 2
    if getattr(args, "approver_grant", None) is not None and (
        args.delegate_approvals is None or getattr(args, "admissions", None) is None
    ):
        print(
            "serve: --approver-grant needs --admissions and --delegate-approvals",
            file=sys.stderr,
        )
        return 2
    if args.delegate_approvals is not None:
        import re as _re

        from openadapt_flow.agent.delegated import DELEGATE_ID_PATTERN

        if mode not in {"production", "attended"}:
            print(
                "serve: --delegate-approvals needs --mode production or --mode "
                "attended with --bundles",
                file=sys.stderr,
            )
            return 2
        if not _re.match(DELEGATE_ID_PATTERN, args.delegate_approvals):
            print(
                "serve: --delegate-approvals needs an opaque id such as "
                "agent:intake-bot, never a name or email",
                file=sys.stderr,
            )
            return 2
    if args.allow_synthetic_recorded_defaults and not (args.allow_run and args.bundles):
        print(
            "serve: --allow-synthetic-recorded-defaults requires --allow-run",
            file=sys.stderr,
        )
        return 2
    legacy = _legacy_runs_dir(args) if mode in {"production", "attended"} else None
    if legacy is not None:
        default = default_runs_dir().expanduser().resolve()
        print(
            f"serve: {legacy} holds run records from an earlier version, which "
            "kept them in the folder the server started in. This version keeps "
            f"them in {default}, so it wouldn't know the request_ids sent before "
            f"and could enter one of those requests again. Pass --runs-dir "
            f"{legacy} to keep using that folder, or --runs-dir {default} to "
            "start a new one.",
            file=sys.stderr,
        )
        return 2

    sandbox_engine = None
    authoring_bridge = None
    try:
        if args.authoring:
            from openadapt_flow.agent.authoring import (
                AuthoringBridge,
                AuthoringError,
                open_authoring_session,
            )

            if args.runs_dir:
                authoring_root = Path(args.runs_dir)
            elif mode == "sandbox":
                from openadapt_flow.agent.sandbox import default_sandbox_dir

                authoring_root = default_sandbox_dir()
            else:
                authoring_root = default_runs_dir()
            authoring_dir = authoring_root.expanduser().resolve() / "authoring"
            try:
                authoring_bridge = AuthoringBridge(
                    open_authoring_session(
                        out_dir=authoring_dir,
                        url=args.url,
                        headed=args.headed,
                        windows_agent_url=args.windows_agent_url,
                        windows_agent_token=os.environ.get("OAFLOW_AGENT_TOKEN")
                        or None,
                        remote_window=args.remote_window,
                        remote_window_title=args.remote_window_title,
                        citrix=args.citrix,
                        deployment_backend=_authoring_section(args),
                    ),
                    out_dir=authoring_dir,
                    screens=args.authoring_screens,
                )
            except AuthoringError as exc:
                print(f"serve: {exc}", file=sys.stderr)
                return 2

        if mode is None:
            print(
                f"openadapt-agent {__version__}: authoring tools enabled over "
                "local stdio; run tools disabled; --authoring does not imply "
                "--allow-run",
                file=sys.stderr,
            )
            _serve(serve, None, authoring_bridge)
            return 0

        if mode == "sandbox":
            from openadapt_flow.agent.copy import TUTORIAL_SERVE_COMMAND
            from openadapt_flow.agent.sandbox import SandboxEngine, default_sandbox_dir

            runs_dir = (
                Path(args.runs_dir).expanduser()
                if args.runs_dir
                else default_sandbox_dir()
            )
            runs_dir.mkdir(parents=True, exist_ok=True)
            sandbox_engine = SandboxEngine(
                runs_dir, engine=args.sandbox_engine, headed=args.headed
            )
            bridge = AgentBridge(
                None,
                RunnerConfig(runs_dir=runs_dir, timeout_s=args.timeout),
                sandbox=sandbox_engine,
                mode="sandbox",
            )
            _attach_ledger(args, bridge, runs_dir)
            note = ""
            if sandbox_engine.unavailable_reason == "browser_extra_missing":
                note = (
                    " To drive the synthetic app in a hidden browser instead, "
                    f"install the tutorial extra: {TUTORIAL_SERVE_COMMAND}"
                )
            print(
                f"openadapt-agent {__version__}: sandbox mode. One workflow "
                f"({next(iter(bridge.catalog))}) on a synthetic app; engine "
                f"{sandbox_engine.engine}. Tools: list_workflows, run_workflow, "
                f"get_run{'' if bridge.ledger is None else ', and the task-ledger tools'}. "
                f"Nothing real changes.{note}",
                file=sys.stderr,
            )
            _serve(serve, bridge, authoring_bridge)
            return 0

        extra_run_args = list(args.extra_run_arg)
        # Resolve once, so every part of the server (runs, pauses, the
        # request-id ledger) uses the same absolute folder.
        runs_dir = (
            (Path(args.runs_dir) if args.runs_dir else default_runs_dir())
            .expanduser()
            .resolve()
        )
        runner_config = RunnerConfig(
            flow_cli=(
                tuple(shlex.split(args.flow_cli))
                if args.flow_cli
                else default_flow_cli()
            ),
            runs_dir=runs_dir,
            url=args.url,
            deployment_config=args.config,
            policy=args.policy,
            timeout_s=args.timeout,
            allow_url_override=args.allow_url_override,
            extra_run_args=tuple(extra_run_args),
            approval_mode=args.approval_mode,
            delegate_approver_id=args.delegate_approvals,
            hold_on_halt_s=(
                max(0.0, min(args.hold_on_halt, 1800.0)) if args.repair_access else 0.0
            ),
        )
        with open_attended_service(
            enabled=args.allow_attended_actions,
            deployment_config=args.config,
            url=args.url,
            headed=args.headed,
            allow_model_grounding=args.allow_model_grounding,
        ) as attended_service:
            bridge = AgentBridge(
                Path(args.bundles),
                runner_config,
                allow_run=args.allow_run,
                allow_attended_actions=args.allow_attended_actions,
                attended_service=attended_service,
                allow_protected_export=args.allow_protected_export,
                allow_recorded_defaults=args.allow_synthetic_recorded_defaults,
                mode=mode,
                repair_desk=_repair_desk(args, runner_config.runs_dir),
                admission_desk=_admission_desk(args),
            )
            if bridge.allow_run:
                _attach_ledger(args, bridge, runs_dir)
            n = len(bridge.workflows)
            print(
                f"openadapt-agent {__version__}: {mode} mode; serving {n} workflow(s) "
                "over local stdio; run tools "
                f"{'enabled' if args.allow_run else 'disabled (read-only)'}; attended "
                f"decisions {'enabled' if args.allow_attended_actions else 'disabled'}; "
                "live Continue/Skip "
                f"{'ready' if bridge.attended.live_actions_ready else 'not configured'}; "
                "protected MCP export "
                f"{'ENABLED' if args.allow_protected_export else 'disabled'}; "
                "synthetic recorded defaults "
                f"{'ENABLED' if args.allow_synthetic_recorded_defaults else 'disabled'}; "
                f"authoring {'enabled' if authoring_bridge is not None else 'disabled'}; "
                + (
                    f"approval mode {args.approval_mode} (chosen with --approval-mode); "
                    if args.approval_mode
                    else "approval mode set by Flow (each save waits for approval); "
                )
                + f"runs folder {runs_dir}",
                file=sys.stderr,
            )
            _serve(serve, bridge, authoring_bridge)
    except TutorialError as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    finally:
        if sandbox_engine is not None:
            sandbox_engine.close()
        if authoring_bridge is not None:
            closer = getattr(authoring_bridge.session, "close", None)
            if callable(closer):
                closer()
    return 0


def _serve_guard(args: argparse.Namespace, serve) -> int:
    """Serve only the guarded-save tools over local stdio."""
    from openadapt_flow.agent.guard_tools import GuardBridge
    from openadapt_flow.guard import GuardedSave
    from openadapt_flow.verify_run import VerifyRunError

    if args.authoring or args.bundles or args.tutorial:
        print(
            "serve: --guard serves only the guarded-save tools; it cannot be "
            "combined with --authoring, --bundles or --tutorial",
            file=sys.stderr,
        )
        return 2
    if not args.guard_tasks or not args.guard_state:
        print("serve: --guard needs --guard-tasks and --guard-state", file=sys.stderr)
        return 2
    try:
        approvers = _config_approvers(args)
        guarded = GuardedSave.from_file(
            args.guard,
            Path(args.guard_state).expanduser().resolve(),
            approval=args.guard_approval,
            # Only the deployment config names who may approve; the agent's
            # environment (OPENADAPT_APPROVER_ROOT) never counts here.
            key_dir=Path(approvers.key_dir)
            if approvers and approvers.key_dir
            else None,
            approver_root=approvers.root_public_key if approvers else None,
            config_only=True,
            config_head=tuple(approvers.head) if approvers and approvers.head else None,
        )
    except VerifyRunError as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    print(
        f"openadapt-agent {__version__}: guarded-save tools over local stdio; "
        f"approval {args.guard_approval}; tasks {args.guard_tasks}",
        file=sys.stderr,
    )
    guard = GuardBridge(guarded, Path(args.guard_tasks).expanduser())
    _attach_ledger(args, guard, Path(args.guard_state).expanduser().resolve())
    serve(None, guard=guard)
    return 0


def _teach_app(args: argparse.Namespace) -> tuple[Optional[str], Any]:
    """The app to teach in: (url, None) for a web app, (None, backend section)
    for any other surface."""

    if not args.config:
        if not args.url:
            raise ValueError("--teach needs the app: --url, or --config deploy.yaml")
        return args.url, None
    from openadapt_flow.deployment import load_deployment

    section = load_deployment(args.config).backend
    if (section.kind or "web").strip().lower() == "web":
        url = args.url or getattr(section, "url", None)
        if not url:
            raise ValueError("the deployment names a web app; pass --url")
        return url, None
    if args.url:
        raise ValueError("--url names a web app; the deployment names another surface")
    if section.kind == "rdp" and section.rdp_host:
        raise ValueError(
            "network RDP (rdp_host) can't be taught; use the local client window "
            "(rdp_window), as for authoring"
        )
    return None, section


def _teach_write_adapter(ref: Optional[str]) -> Any:
    if not ref:
        return None
    from openadapt_flow.teach_scope import load_write_adapter

    return load_write_adapter(ref)


def _served_authority(args: argparse.Namespace) -> Any:
    """``--teach-authorization`` for a server the agent runs, or ``None``.

    The roster's root, key directory and head come only from the deployment
    config's ``approvers`` section (``--config``): the agent starts this
    server, so the environment and flags it sets never count. Without that
    pin the statement verifies nowhere.
    """

    path = getattr(args, "teach_authorization", None)
    if not path:
        return None
    from openadapt_flow.teach_authorization import TeachAuthority

    approvers = _config_approvers(args)
    return TeachAuthority(
        Path(path).expanduser().resolve(),
        key_dir=Path(approvers.key_dir) if approvers and approvers.key_dir else None,
        approver_root=approvers.root_public_key if approvers else None,
        config_only=True,
        at_least=tuple(approvers.head) if approvers and approvers.head else None,
    )


def _config_trust(args: argparse.Namespace) -> Any:
    """The deployment config's roster pin, for checking kept statements, or ``None``."""

    approvers = _config_approvers(args)
    if approvers is None or not approvers.key_dir:
        return None
    from openadapt_flow.teach_authorization import TeachAuthority

    return TeachAuthority(
        Path("."),  # no statement: only the pin is used
        key_dir=Path(approvers.key_dir),
        approver_root=approvers.root_public_key,
        config_only=True,
        at_least=tuple(approvers.head) if approvers.head else None,
    )


def _teach_authority(args: argparse.Namespace, key_dir: Optional[Path]) -> Any:
    """``--teach-authorization``, checked now so a bad one stops the server."""

    from openadapt_flow.teach_authorization import TeachAuthorizationError

    authority = _served_authority(args)
    if authority is None:
        return None
    try:
        authority.verify(purpose="teach")
    except TeachAuthorizationError as exc:
        raise ValueError(f"--teach-authorization doesn't verify: {exc}") from None
    return authority


def _serve_verify(args: argparse.Namespace, serve) -> int:
    """Serve only the verify tools over local stdio."""
    from openadapt_flow.agent.verify_tools import VerifyBridge

    if args.teach or args.teach_browser or args.authoring or args.bundles or args.guard:
        print(
            "serve: --verify serves only the verify tools; it can't be combined "
            "with --teach, --teach-browser, --authoring, --bundles or --guard",
            file=sys.stderr,
        )
        return 2
    try:
        bridge = VerifyBridge(
            Path(args.verify),
            Path(args.verify_state)
            if args.verify_state
            else Path.home() / ".openadapt" / "verify",
        )
    except (OSError, ValueError) as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    print(
        f"openadapt-agent {__version__}: verify tools over local stdio; "
        f"{len(bridge.contracts)} contract(s): {', '.join(sorted(bridge.contracts))}",
        file=sys.stderr,
    )
    serve(None, None, None, bridge)
    return 0


def _serve_teach_browser(args: argparse.Namespace, serve) -> int:
    """Serve only the read-only browser teach tools over local stdio."""
    from openadapt_flow.agent.browser_teach import (
        BrowserTeachBridge,
        read_only_teach_refusal,
    )

    if args.config:
        # A deployment names the app. Read-only teaching needs a guard that
        # stops writes before they leave; a backend without one is refused
        # here by name. A web deployment passes this check but is still
        # refused below: --teach-browser never takes a --config.
        from openadapt_flow.deployment import load_deployment

        try:
            kind = load_deployment(args.config, allow_unresolved=True).backend.kind
        except Exception as exc:  # noqa: BLE001 - reported, nothing served
            print(f"serve: could not read {args.config}: {exc}", file=sys.stderr)
            return 2
        refusal = read_only_teach_refusal(kind or "web")
        if refusal is not None:
            print(f"serve: {refusal}. Nothing was served.", file=sys.stderr)
            return 2
    if (
        args.teach
        or args.authoring
        or args.tutorial
        or args.bundles
        or args.mode
        or args.url
        or args.config
    ):
        print(
            "serve: --teach-browser serves only the read-only teach tools; the "
            "person names the URL to teach on in the chat. It can't be combined "
            "with --teach, --authoring, --tutorial, --bundles, --mode, --url or "
            "--config",
            file=sys.stderr,
        )
        return 2
    contracts = {}
    if args.contracts:
        from openadapt_flow.verifier import Contract

        folder = Path(args.contracts)
        for path in sorted(folder.glob("*.y*ml")):
            try:
                contracts[path.stem] = Contract.load(path)
            except Exception as exc:  # noqa: BLE001 - reported, nothing served
                print(f"serve: contract {path.name}: {exc}", file=sys.stderr)
                return 2
        if not contracts:
            print(f"serve: no write contracts (*.yaml) in {folder}", file=sys.stderr)
            return 2
    sign_in = {}
    for item in args.sign_in:
        name, sep, env = item.partition("=")
        if not sep or not name or not env:
            print("serve: --sign-in takes NAME=ENV", file=sys.stderr)
            return 2
        sign_in[name] = env
    try:
        bridge = BrowserTeachBridge(
            Path(args.tools_dir) if args.tools_dir else None,
            Path(args.files_dir) if args.files_dir else None,
            headless=not args.headed,
            contracts=contracts,
            secrets=sign_in,
            # What lets a write be taught: a person's signed statement,
            # checked under the deployment config's approvers only. A bad or
            # expired one refuses teach_start, not the server.
            teach_authorization=_served_authority(args),
            # What lets taught write tools run: the config's roster pin.
            approvers=_config_trust(args),
        )
    except ValueError as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    print(
        f"openadapt-agent {__version__}: read-only browser teach tools over local "
        f"stdio; {len(bridge.programs)} taught tool(s) in {bridge.tools_dir}; "
        f"downloads go to {bridge.files_dir}",
        file=sys.stderr,
    )
    try:
        serve(None, None, None, bridge)
    finally:
        bridge.close()
    return 0


def _cmd_example_app(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.example_app import main as example_main

    return example_main(args.port)


def _serve_teach(args: argparse.Namespace, serve) -> int:
    """Serve the teach tools next to the workflow tools over local stdio."""
    from openadapt_flow.agent.bridge import AgentBridge
    from openadapt_flow.agent.runner import default_flow_cli
    from openadapt_flow.agent.teach import TeachBridge, TeachConfig

    if args.authoring or args.tutorial or args.mode in ("sandbox", "attended"):
        print(
            "serve: --teach has its own recording tools; it can't be combined "
            "with --authoring, --tutorial, or --mode sandbox/attended",
            file=sys.stderr,
        )
        return 2
    if bool(args.teach_key) != bool(args.teach_policy):
        print("serve: --teach-key and --teach-policy go together", file=sys.stderr)
        return 2
    if args.bundles and args.mode != "production":
        print(
            "serve: with --teach, --bundles needs --mode production",
            file=sys.stderr,
        )
        return 2
    try:
        from openadapt_flow.record_sor import load_observer

        url, surface = _teach_app(args)
        # Read the verifier now: a typo fails here, not at the agent's first task.
        load_observer(Path(args.teach).expanduser().resolve())
        key_dir = Path(args.key_dir).expanduser().resolve() if args.key_dir else None
        admitter = None
        if args.teach_key:
            from openadapt_flow.jit import authority, lifecycle

            admitter = authority.principal_from_key(
                authority.load_encrypted_key(Path(args.teach_key)),
                key_dir or lifecycle.default_key_dir(),
                policy=authority.SignedAdmissionPolicy.load(args.teach_policy),
            )
        runs_dir = (
            (Path(args.runs_dir) if args.runs_dir else default_runs_dir())
            .expanduser()
            .resolve()
        )
        config = TeachConfig(
            verify=Path(args.teach).expanduser().resolve(),
            cache_dir=(
                Path(args.teach_dir).expanduser().resolve()
                if args.teach_dir
                else runs_dir / "teach"
            ),
            url=url,
            surface=surface,
            key_dir=key_dir,
            admitter=admitter,
            hold=args.teach_hold,
            headless=not args.headed,
            screens=args.teach_screens,
            tasks_dir=(
                Path(args.teach_tasks).expanduser().resolve()
                if args.teach_tasks
                else None
            ),
            allow_origins=tuple(args.teach_allow_origin),
            write_adapter=_teach_write_adapter(args.teach_write_adapter),
            teach_authorization=_teach_authority(args, key_dir),
        )
    except Exception as exc:  # noqa: BLE001 - every setup problem is a refusal
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    runner_config = RunnerConfig(
        flow_cli=(
            tuple(shlex.split(args.flow_cli)) if args.flow_cli else default_flow_cli()
        ),
        runs_dir=runs_dir,
        url=args.url,
        deployment_config=args.config,
        policy=args.policy,
        timeout_s=args.timeout,
        approval_mode=args.approval_mode,
    )
    bridge = AgentBridge(
        Path(args.bundles) if args.bundles else None,
        runner_config,
        allow_run=True,
        mode="production",
    )
    _attach_ledger(args, bridge, runs_dir)
    teach = TeachBridge(config, workflows=bridge)
    print(
        f"openadapt-agent {__version__}: teach tools over local stdio on the "
        f"{teach.backend_kind} app; admission "
        + (
            f"by agent {admitter.principal_id} under policy "
            f"{admitter.policy.policy.policy_id}"
            if admitter is not None
            else "by a person at a terminal"
        )
        + f"; {len(teach.taught)} taught workflow(s); runs folder {runs_dir}",
        file=sys.stderr,
    )
    try:
        serve(bridge, teach=teach)
    finally:
        teach.close()
    return 0


def _config_approvers(args: argparse.Namespace) -> Any:
    """The deployment config's ``approvers`` section, or ``None``.

    The only source of the approver root on the agent's servers: the agent
    starts them, so the environment and flags it sets never count.
    """

    if not getattr(args, "config", None):
        return None
    from openadapt_flow.deployment import load_deployment

    try:
        return load_deployment(args.config, allow_unresolved=True).approvers
    except (OSError, ValueError) as exc:
        raise SystemExit(
            f"REFUSED (deployment_config_unreadable): {args.config}: {exc}"
        ) from None


def _a2a_problem(args: argparse.Namespace) -> Optional[str]:
    """Why --a2a can't be combined with these flags, or None."""
    from openadapt_flow.agent import a2a_server

    for flag, value in (
        ("--authoring", args.authoring),
        ("--guard", args.guard),
        ("--verify", args.verify),
        ("--teach", args.teach),
        ("--teach-browser", args.teach_browser),
    ):
        if value:
            return (
                f"--a2a serves run and handoff tools only; {flag} needs a person "
                "in an MCP client, so it stays on MCP stdio"
            )
    if args.allow_protected_export:
        return (
            "--allow-protected-export stays on local MCP stdio; --a2a never "
            "sends protected workflow data"
        )
    if not a2a_server.a2a_available():
        return a2a_server.A2A_INSTALL_HINT
    return None


def _attach_ledger(args: argparse.Namespace, bridge: Any, runs_dir: Path) -> None:
    """Give the bridge a task ledger one level inside its runs folder.

    One level inside, so a question shows wherever that folder's save
    approvals already show: the paired phone and Desktop's Run it.
    """
    if getattr(args, "no_ledger", False):
        return
    from openadapt_flow.agent.ledger import TaskLedger

    # The agent runs this server, so nothing it sets (the environment, a
    # flag) may name the approver root: only the deployment config's pin
    # counts. Without one, no person-level answer in the ledger counts.
    approvers = _config_approvers(args)
    bridge.ledger = TaskLedger(
        Path(runs_dir) / "task-ledger",
        key_dir=Path(approvers.key_dir) if approvers and approvers.key_dir else None,
        approver_root=approvers.root_public_key if approvers else None,
        config_only=True,
        config_head=tuple(approvers.head) if approvers and approvers.head else None,
    )


def _serve(serve, bridge, authoring):
    """Call serve without surprising 1-arg monkeypatches in existing tests."""
    if authoring is None:
        serve(bridge)
        return
    serve(bridge, authoring=authoring)


def _cmd_authoring_connect(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.mailbox import MailboxError, connect_mailbox

    try:
        return connect_mailbox(
            args.target,
            url=args.url,
            headed=args.headed,
        )
    except MailboxError as exc:
        print(f"authoring connect: {exc}", file=sys.stderr)
        return 2


def _cmd_emit_skill(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.skill import emit_agent_skill

    try:
        skill_dir = emit_agent_skill(
            Path(args.bundle), Path(args.out), include_bundle=args.include_bundle
        )
    except ValueError as exc:
        print(f"emit-skill: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote Agent Skill folder: {skill_dir}")
    return 0


def _admission_desk(args: argparse.Namespace) -> Optional[Any]:
    """The admission tools, only when the operator passed ``--admissions``."""
    if getattr(args, "admissions", None) is None:
        return None
    from openadapt_flow.agent.admission import AdmissionDesk

    return AdmissionDesk(
        args.admissions,
        delegate_id=args.delegate_approvals,
        approver_grant=getattr(args, "approver_grant", None),
    )


def _repair_desk(args: argparse.Namespace, runs_dir: Path):
    from openadapt_flow.agent.repair import (
        LazyBackendDemonstrator,
        RepairAccessPolicy,
        RepairDesk,
    )

    if not args.repair_access:
        policy = RepairAccessPolicy(None)
        demonstrator = None
    else:
        policy = RepairAccessPolicy(args.repair_access)
        demonstrator = LazyBackendDemonstrator(url=args.url, headed=args.headed)
    authority = _served_authority(args)
    return RepairDesk(
        Path(args.repair_dir) if args.repair_dir else Path(runs_dir) / ".repair",
        policy,
        demonstrator=demonstrator,
        teach_authorization=authority,
    )


def _cmd_repair_access(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.repair import RepairError, confirm_at_terminal, set_access

    if args.screens == "allow_unscrubbed" and not confirm_at_terminal(
        "Calling agents will see screens with names, dates of birth, and record "
        "numbers left in. Type 'share unscrubbed' to confirm: ",
        "share unscrubbed",
    ):
        print(
            "Not changed. allow_unscrubbed needs confirmation at a terminal.",
            file=sys.stderr,
        )
        return 1
    try:
        set_access(
            args.file,
            workflow=None if args.org else args.workflow,
            mode=args.screens,
            enabled_by=args.by,
        )
    except RepairError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    target = "every workflow" if args.org else args.workflow
    print(f"Screen access for repairs on {target}: {args.screens} (set by {args.by}).")
    return 0


def _cmd_repair_approve(args: argparse.Namespace) -> int:
    from openadapt_flow.agent.repair import (
        LazyBackendDemonstrator,
        RepairAccessPolicy,
        RepairDesk,
        RepairError,
        confirm_at_terminal,
    )

    desk = RepairDesk(
        args.repair_dir,
        RepairAccessPolicy(args.repair_access),
        demonstrator=LazyBackendDemonstrator(),
    )
    try:
        sha, record = desk.find(args.token_id)
        if desk.policy.for_workflow(record["workflow"]).mode != "ask_each_time":
            raise RepairError(
                "this workflow isn't set to ask_each_time; nothing to approve"
            )
        image, evidence = desk.prepare_preview(sha, record)
    except RepairError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    preview = Path(args.repair_dir) / "approvals" / f"preview-{args.token_id}.png"
    preview.parent.mkdir(parents=True, exist_ok=True)
    preview.write_bytes(image)
    os.chmod(preview, 0o600)
    print(f"The calling agent would get exactly this image: {preview}")
    print(f"Personal data removed: {'yes' if evidence else 'NO'}.")
    if not confirm_at_terminal(
        f"Type the token id ({args.token_id}) to share it for this one repair: ",
        args.token_id,
    ):
        print("Not approved. Nothing was shared.", file=sys.stderr)
        return 1
    try:
        desk.approve_screen(sha, approved_by=args.by, image=image, evidence=evidence)
    except RepairError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Approved for this repair only.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
