"""Register the "Run and answer" commands (docs/commands/03-run-and-answer/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_exceptions(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``exceptions``."""
    __import__("openadapt_flow.exceptions.cli", fromlist=["register"]).register(sub)


def register_replay(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``replay``."""
    p = sub.add_parser(
        "replay",
        help=(
            "Replay a bundle against --url, the config's backend.url, or "
            "with --demo-app the bundled demo app"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument(
        "--stop-before-effect",
        action="store_true",
        help=(
            "Check it without application input: observe a prefilled screen, "
            "then stop before the first input. Unproved prefixes refuse; "
            "web requires an attached, already-open page."
        ),
    )
    p.add_argument(
        "--url",
        default=None,
        help="URL of the target app",
    )
    p.add_argument(
        "--demo-app",
        action="store_true",
        help=(
            "Serve the bundled demo app and replay against it (for a "
            "bundle recorded on it, such as the tutorial's)"
        ),
    )
    p.add_argument(
        "--drift",
        default=None,
        help=(
            "Comma-separated demo drift modes (theme,move,rename,modal) "
            "to demonstrate bounded drift resolution; only with --demo-app"
        ),
    )
    p.add_argument(
        "--run-dir",
        default=None,
        help=(
            "Run output directory "
            "(default: runs/replay-<UTC timestamp> under the current "
            "directory)"
        ),
    )
    p.add_argument(
        "--param",
        action="append",
        metavar="K=V",
        help="Parameter substitution (repeatable)",
    )
    p.add_argument(
        "--params-file",
        default=None,
        help=(
            "JSON object of parameter bindings; keeps values out of process "
            "arguments for managed execution"
        ),
    )
    p.add_argument(
        "--local-grounding",
        action="store_true",
        help=(
            "Pixel surfaces (Citrix, RDP, VNC): find icons and unlabeled "
            "controls again after a display-scale, zoom, font or theme change "
            "with a local model. Look-alikes halt the step. In process, no "
            "outbound calls; the pinned 24 MB weights are fetched once."
        ),
    )
    p.add_argument(
        "--allow-model-grounding",
        action="store_true",
        help=(
            "EGRESS OPT-IN (PHI audit REM-3): permit wiring an off-box model "
            "grounder / identity-VLM / state-verifier (a paid API or an on-prem "
            "VLM appliance via OPENADAPT_FLOW_VLM_URL). Screenshots may leave "
            "the box. Off by default: replay is fully local with zero outbound "
            "calls."
        ),
    )
    p.add_argument(
        "--save-healed-to",
        default=None,
        help="Write the healed bundle to this directory",
    )
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.add_argument(
        "--record-video",
        default=None,
        metavar="DIR",
        help=(
            "OPT-IN: capture a WebM video of the replay session into DIR "
            "(default: off; no effect on the run directory or report)"
        ),
    )
    main._add_backend_flags(p)
    main._add_surface_flags(p)
    main._add_browser_session_flags(p)
    main._add_deployment_flags(p, worklist=True)
    main._add_attest_flags(p)
    main._at_rest_cli.add_no_encrypt(p)
    p.set_defaults(func=main._cmd_replay)


def register_run(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``run``."""
    p = sub.add_parser(
        "run",
        help=(
            "Execute a bundle under a deployment config (--config): the replay "
            "path wired for a real deployment (backend / effects / actuation / "
            "durable / policy) instead of the demo"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument(
        "--first-screen",
        default=None,
        metavar="PNG",
        help=(
            "Variant sets only: the first screen to route on. Without it the "
            "router reads one frame through the selected backend."
        ),
    )
    p.add_argument(
        "--profile",
        choices=["demo", "standard", "regulated"],
        default=None,
        help=(
            "Named execution posture (or runtime.profile from --config). Demo "
            "is explicitly non-production; Standard "
            "requires certification, durability, identity, and independently "
            "verified consequential effects. Regulated additionally requires "
            "encrypted bundles, strictly sealed evidence assets, and encrypted "
            "durable checkpoints in a customer-controlled deployment. Omit only "
            "for compatibility with a pre-profile deployment."
        ),
    )
    p.add_argument(
        "--url",
        default=None,
        help="Target app URL (default: backend.url from --config)",
    )
    p.add_argument(
        "--run-dir",
        default=None,
        help="Run output directory (default: runs/replay-<UTC timestamp>)",
    )
    p.add_argument(
        "--param",
        action="append",
        metavar="K=V",
        help="Parameter substitution (repeatable)",
    )
    p.add_argument(
        "--params-file",
        default=None,
        help=(
            "JSON object of parameter bindings; keeps values out of process "
            "arguments for managed execution"
        ),
    )
    p.add_argument(
        "--local-grounding",
        action="store_true",
        help=(
            "Pixel surfaces (Citrix, RDP, VNC): find icons and unlabeled "
            "controls again after a display-scale, zoom, font or theme change "
            "with a local model. Look-alikes halt the step. In process, no "
            "outbound calls; the pinned 24 MB weights are fetched once."
        ),
    )
    p.add_argument(
        "--allow-model-grounding",
        action="store_true",
        help=(
            "EGRESS OPT-IN (PHI audit REM-3): permit wiring an off-box model "
            "component (also settable via runtime.allow_model_grounding)"
        ),
    )
    p.add_argument(
        "--save-healed-to",
        default=None,
        help="Write the healed bundle to this directory",
    )
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.add_argument(
        "--record-video", default=None, metavar="DIR", help=argparse.SUPPRESS
    )
    p.add_argument(
        "--hold-on-halt",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help=(
            "When a browser run halts, keep its page open for up to SECONDS "
            "so openadapt-agent can record a repair on it (see "
            "openadapt_flow.repair.hold). 0, the default, closes it at once. "
            "Max 1800."
        ),
    )
    from openadapt_flow.cli_self_repair import add_self_repair_flags

    add_self_repair_flags(p)
    main._add_backend_flags(p)
    main._add_surface_flags(p)
    main._add_browser_session_flags(p)
    main._add_deployment_flags(p, worklist=True)
    main._add_attest_flags(p)
    # Fail-closed admission-gate controls (see openadapt_flow.run_gate).
    p.add_argument(
        "--policy",
        default=None,
        metavar="NAME-OR-PATH",
        help=(
            "Certifying policy the bundle must PASS to run (default: the "
            "deployment config's policy, else 'clinical-write')"
        ),
    )
    p.add_argument(
        "--approve-unverified-writes",
        action="store_true",
        help=(
            "APPROVAL FALLBACK: explicitly approve executing writes whose "
            "effects cannot be independently verified in this deployment (no "
            "verifier configured). Without it such a bundle is refused"
        ),
    )
    p.add_argument(
        "--strict-templates",
        action="store_true",
        help=(
            "Refuse (not just warn) when template/screenshot assets are unsealed "
            "(plaintext at rest)"
        ),
    )
    p.add_argument(
        "--allow-unencrypted",
        action="store_true",
        help=(
            "Escape hatch: permit running a bundle whose workflow.json is NOT "
            "encrypted at rest (disables the encryption gate). Discouraged"
        ),
    )
    p.add_argument(
        "--pin-digest",
        default=None,
        metavar="SHA256",
        help="Refuse unless the bundle's sealed content digest equals this",
    )
    p.add_argument(
        "--pin-version",
        default=None,
        metavar="VERSION",
        help="Refuse unless the bundle's compiler version equals this",
    )
    # Set by the agent runner for an intake-granted run (#1890): the exact
    # bundle digest the grant admitted. Not an operator knob.
    p.add_argument("--admitted-bundle-sha256", default=None, help=argparse.SUPPRESS)
    main._add_subroutine_library_flags(p, for_run=True)
    p.add_argument("--managed-dispatch-file", default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--permission-trust",
        "--qualification-trust",
        dest="qualification_trust",
        default=None,
        metavar="PATH",
        help=(
            "Trusted signers for process run permissions. "
            "Also OPENADAPT_QUALIFICATION_TRUST or qualification-trust.json "
            "beside process-contract.json. "
            "--qualification-trust is deprecated; use --permission-trust."
        ),
    )
    p.add_argument(
        "--execute-url",
        default=None,
        metavar="URL",
        help=(
            "HTTPS Execute v1 base URL for process children "
            "(OPENADAPT_EXECUTE_URL). Local process run uses governed run "
            "unless this and a bearer token are set"
        ),
    )
    p.add_argument(
        "--execute-token",
        default=None,
        metavar="TOKEN",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--execute-environment-id",
        default=None,
        metavar="ID",
        help=(
            "Execute environment_id for process children "
            "(OPENADAPT_EXECUTE_ENVIRONMENT_ID)"
        ),
    )
    p.add_argument(
        "--code-trust",
        default=None,
        metavar="PATH",
        help=(
            "Code-admission Ed25519 signer registry for ProcessContract v1. "
            "Required when the contract contains a code child."
        ),
    )
    p.add_argument(
        "--code-runtime-environment-digest",
        default=None,
        metavar="SHA256",
        help="Exact admitted runtime-environment digest for code children",
    )
    p.add_argument(
        "--allow-trusted-code",
        action="store_true",
        help="Approve exact admitted code that uses the trusted_local profile",
    )
    p.add_argument(
        "--process-receipt-private-key",
        default=None,
        metavar="PATH",
        help="Raw 32-byte Ed25519 key for the ProcessContract v1 terminal receipt",
    )
    p.add_argument(
        "--process-receipt-issuer-key-id",
        default="runner-evidence-key",
    )
    p.add_argument("--process-environment-id", default="environment-local")
    p.add_argument("--process-runner-id", default="runner-local")
    p.add_argument(
        "--qualification-authority-file",
        default=None,
        metavar="PATH",
        help=(
            "Private owner-only Production qualification authority (v2 envelope "
            "or issued openadapt.qualification-admission/v4). Required for "
            "Standard and Regulated actuation; verified and re-read at every "
            "input edge"
        ),
    )
    p.add_argument(
        "--dry-run",
        "--explain",
        dest="dry_run",
        action="store_true",
        help="Print the fail-closed coverage report and exit WITHOUT executing",
    )
    p.add_argument(
        "--report",
        action="store_true",
        help=(
            "OPT-IN: after a SUCCESSFUL run, emit the PHI-free run summary to "
            "the paired hosted control plane (see `report-run`). Off by "
            "default — nothing is ever uploaded without this flag (or "
            "OPENADAPT_FLOW_REPORT_RUN=1)"
        ),
    )
    p.add_argument(
        "--cloud-execution-id",
        default=None,
        help=(
            "OpenAdapt Cloud Execute execution this run belongs to (or "
            "OPENADAPT_CLOUD_EXECUTION_ID). After a VERIFIED outcome, Cloud's "
            "signed receipt is fetched with OPENADAPT_EXECUTE_API_KEY and "
            "written into report.json as execute_receipt."
        ),
    )
    main._add_approval_flags(p)
    main._at_rest_cli.add_no_encrypt(p)
    p.set_defaults(func=main._cmd_run)


def register_resume(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``resume``."""
    p = sub.add_parser(
        "resume",
        help=(
            "Resume a durably-paused run from its last verified checkpoint "
            "(never re-running an already-confirmed write)"
        ),
        allow_abbrev=False,
    )
    p.add_argument("run_dir", help="The paused run directory (holds checkpoints)")
    p.add_argument("--managed-dispatch-file", default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--qualification-authority-file",
        default=None,
        metavar="PATH",
        help=(
            "Private owner-only Production qualification authority for the "
            "resumed input edge"
        ),
    )
    p.add_argument(
        "--qualification-campaign-authority-file",
        default=None,
        metavar="PATH",
        help=(
            "Private signed non-production campaign authority for a resumed "
            "qualification input edge"
        ),
    )
    p.add_argument(
        "--url",
        default=None,
        help="Target app URL to rebuild a live backend (default: backend.url)",
    )
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.add_argument(
        "--roll-back",
        action="store_true",
        help=(
            "Instead of resuming, roll the run back with its approved "
            "compensations and prove the store matches the read from before "
            "the run; also continues a rollback a crash interrupted"
        ),
    )
    p.add_argument(
        "--require-approval",
        action="store_true",
        help=(
            "Refuse to resume unless the pending escalation is 'approved' "
            "(see `approve`)"
        ),
    )
    p.add_argument(
        "--report",
        action="store_true",
        help=(
            "After a successful resume, send the PHI-minimal local completion "
            "summary to the paired control plane (also enabled by "
            "OPENADAPT_FLOW_REPORT_RUN=1)"
        ),
    )
    # A deployment whose effect verifier binds run parameters
    # (effects.path_params / search_param_exprs / sql_query_params) needs the
    # SAME params to rebuild the verifier on resume — without them the
    # construction fails loud and the resume refuses. Mirror replay/run.
    p.add_argument(
        "--param",
        action="append",
        metavar="K=V",
        help=(
            "Parameter substitution (repeatable); required again on resume "
            "when the effect-verifier config binds run parameters"
        ),
    )
    p.add_argument(
        "--params-file",
        default=None,
        help=(
            "JSON object of parameter bindings; keeps values out of process "
            "arguments for managed execution (see --param)"
        ),
    )
    main._add_backend_flags(p)
    main._add_browser_session_flags(p)
    main._add_deployment_flags(p)
    main._add_attest_flags(p)
    main._add_approval_flags(p)
    p.set_defaults(func=main._cmd_resume)


def register_approve(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``approve``."""
    p = sub.add_parser(
        "approve",
        help=(
            "Record an authenticated approval (approver / resolution / bundle "
            "version) authorizing a durably-paused run to resume"
        ),
        allow_abbrev=False,
    )
    p.add_argument("run_dir", help="The paused run directory (holds the escalation)")
    p.add_argument(
        "--approver",
        default=None,
        help=(
            "Optional check: the approver id the --approver-key must be "
            "registered as. The approval names the key's registered approver"
        ),
    )
    p.add_argument(
        "--resolution",
        default=None,
        help=(
            "The chosen resolution (defaults to the pause's first proposed "
            "option) — recorded for the audit trail"
        ),
    )
    p.add_argument(
        "--authorize-uncertain-retry",
        action="store_true",
        help=(
            "After reconciling an uncertain delivery, explicitly authorize one "
            "retry of the possibly dispatched step (ordinary approval refuses)"
        ),
    )
    main._add_approver_key_flags(p)
    p.set_defaults(func=main._cmd_approve)


def register_item_approval(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``item-approval``."""
    p = sub.add_parser(
        "item-approval",
        help=(
            "List, approve or decline the per-item approval requests a run is "
            "waiting on (Desktop's Run it)"
        ),
        allow_abbrev=False,
    )
    item_sub = p.add_subparsers(dest="item_approval_cmd", required=True)
    q = item_sub.add_parser(
        "show", help="Print the run's approval requests as JSON", allow_abbrev=False
    )
    q.add_argument("run_dir", help="The run directory")
    q.add_argument(
        "--all",
        action="store_true",
        help="Include answered, used and expired requests",
    )
    q.set_defaults(func=main._cmd_item_approval)
    for verb, verb_help in (
        ("approve", "Approve one save a person checked in Desktop's Run it"),
        ("decline", "Don't save: decline one save with a closed reason"),
    ):
        q = item_sub.add_parser(verb, help=verb_help, allow_abbrev=False)
        q.add_argument("run_dir", help="The run directory")
        q.add_argument("--request-id", required=True)
        q.add_argument(
            "--request-sha256",
            required=True,
            help="The request digest from `item-approval show` that the person saw",
        )
        q.add_argument(
            "--decided-by",
            required=True,
            help=(
                "Who decided: 'human', or 'automation' with --delegate-kind "
                "for an agent, system or rule the run's policy allows"
            ),
        )
        q.add_argument(
            "--route",
            required=True,
            help=(
                "Where it was decided: 'desktop_run_it' for a person; "
                "'local_cli' or 'mcp' for a delegated approver"
            ),
        )
        q.add_argument(
            "--delegate-kind",
            choices=["agent", "system"],
            default=None,
            help="A delegated approver's kind. The run's approver policy must allow it",
        )
        q.add_argument(
            "--delegate-id",
            default=None,
            help="The delegated approver's opaque id, such as agent:approver-bot",
        )
        q.add_argument(
            "--on-behalf-of",
            default=None,
            help="The organization or person the delegated approver acts for",
        )
        q.add_argument(
            "--approver-id",
            default=None,
            help="The approver's own OpenAdapt Cloud user id",
        )
        q.add_argument(
            "--auth-method",
            choices=["cloud_aal2", "cloud_aal1", "none"],
            default=None,
            help="How the approver signed in to Cloud",
        )
        q.add_argument(
            "--unauthenticated",
            action="store_true",
            help="Desktop was signed out: record the answer without a name",
        )
        main._add_approver_key_flags(q)
        q.add_argument(
            "--approver-signer",
            choices=["stdio"],
            default=None,
            help=(
                "The process that started this one holds the approver key and "
                "signs over stdin/stdout (Desktop's Keychain key). Flow writes "
                "one sign request line and reads one response line"
            ),
        )
        q.add_argument(
            "--approver-public-key",
            default=None,
            help="With --approver-signer: the registered approver key's public key (hex)",
        )
        q.add_argument(
            "--approver-head",
            default=None,
            metavar="SEQ:SHA256",
            help=(
                "A roster head the answering side recorded (Desktop's Keychain): "
                "the approver roster must extend it"
            ),
        )
        if verb == "decline":
            q.add_argument(
                "--reason",
                required=True,
                choices=["wrong_values", "wrong_record", "screen_problem"],
            )
        q.set_defaults(func=main._cmd_item_approval)


def register_triage(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``triage``."""
    from openadapt_flow.decision.cli import add_parser as _add_triage_parser

    _add_triage_parser(sub)


def register_explain(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``explain``."""
    p = sub.add_parser(
        "explain",
        help=(
            "Plain-language read of a completed run dir: what happened, why "
            "the outcome is the safe one, and the next suggested command "
            "(read-only)"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "run_dir",
        help="Completed run directory (holds report.json)",
    )
    p.set_defaults(func=main._cmd_explain)


def register_console(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``console``."""
    p = sub.add_parser(
        "console",
        help=(
            "Serve the operator console: a localhost-only web UI over compiled "
            "bundles, run reports/halt evidence, and skill-library lineage. "
            "Read-only unless --allow-actions; needs `pip install "
            "'openadapt-flow[console]'`"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--bundles",
        default=".",
        help=(
            "Directory scanned (2 levels deep) for workflow bundle "
            "directories (default: current directory)"
        ),
    )
    p.add_argument(
        "--runs",
        default="runs",
        help="Directory scanned for run directories (default: runs/)",
    )
    p.add_argument(
        "--skills",
        default=None,
        help=(
            "Extra directory scanned for skill libraries (skills.json); the "
            "bundles directory is always scanned too"
        ),
    )
    p.add_argument(
        "--port",
        type=int,
        default=7863,
        help="Port on 127.0.0.1 (the bind address is loopback-only, always)",
    )
    p.add_argument(
        "--allow-actions",
        action="store_true",
        help=(
            "Enable executing governed actions (approve / resume / certify / "
            "promote / rollback) from the UI after an explicit confirm that "
            "shows the exact command. Default: read-only — the UI renders the "
            "command for the operator to copy instead"
        ),
    )
    p.add_argument(
        "--repair-store",
        default=None,
        help=(
            "Repair store whose automatic repairs (standard changes) the "
            "console lists and, when attended, lets a person revert"
        ),
    )
    p.add_argument(
        "--attend",
        action="store_true",
        help=(
            "Open the authenticated local Needs Attention queue first. It is "
            "read-only unless --allow-actions is also supplied; attended "
            "mutations additionally require an engine-issued pause capability "
            "and qualified deployment service"
        ),
    )
    p.add_argument(
        "--url",
        default=None,
        help=(
            "Live browser URL for attended verification/continuation. Required "
            "for --backend web unless backend.url is set in --config."
        ),
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help=(
            "Keep the attended browser visible for the operator. The web "
            "attended-action path requires a headed session."
        ),
    )
    p.add_argument(
        "--local-grounding",
        action="store_true",
        help=(
            "Pixel surfaces (Citrix, RDP, VNC): find icons and unlabeled "
            "controls again after a display-scale, zoom, font or theme change "
            "with a local model. Look-alikes halt the step. In process, no "
            "outbound calls; the pinned 24 MB weights are fetched once."
        ),
    )
    p.add_argument(
        "--allow-model-grounding",
        action="store_true",
        help=(
            "EGRESS OPT-IN: permit configured off-box model components during "
            "fresh attended verification and deterministic continuation"
        ),
    )
    p.add_argument(
        "--remote-decisions",
        action="store_true",
        help=(
            "Publish open attended pauses to the hosted decision surface over "
            "an OUTBOUND-ONLY connection, so a paired phone can answer them "
            "from anywhere without any inbound port, certificate, or reverse "
            "proxy. Requires --attend --allow-actions, a --config whose "
            "human_decisions.remote is enabled with an exact tenant and runner, "
            "and OPENADAPT_RUNNER_TOKEN. Only the PHI-free signed task and the "
            "closed halt context cross the wire; screenshots never leave"
        ),
    )
    p.add_argument(
        "--remote-decision-host",
        default=None,
        metavar="URL",
        help=(
            "Hosted control-plane origin for --remote-decisions "
            "(default: the configured hosted host, https://app.openadapt.ai)"
        ),
    )
    main._add_backend_flags(p)
    main._add_deployment_flags(p)
    p.set_defaults(func=main._cmd_console)


def register_business_decisions(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``business-decisions``."""
    p = sub.add_parser(
        "business-decisions",
        help="Customer-runner typed-decision relay; it never resumes or acts.",
        allow_abbrev=False,
    )
    bdsub = p.add_subparsers(dest="business_decisions_cmd", required=True)
    ps = bdsub.add_parser(
        "serve", help="Serve the outbound-only non-actuating relay", allow_abbrev=False
    )
    ps.add_argument("--runs", required=True, help="Customer-local durable run root")
    ps.add_argument(
        "--runner-config", default=None, help="Operator-authored runner.toml"
    )
    ps.add_argument(
        "--profile", required=True, help="Named deployment profile from runner.toml"
    )
    ps.add_argument(
        "--cloud-origin",
        default=None,
        metavar="URL",
        help="Outbound HTTPS control-plane origin",
    )
    ps.add_argument(
        "--poll-wait-seconds",
        type=float,
        default=25.0,
        help="Cloud long-poll wait (0 through 25; default: 25)",
    )
    ps.add_argument("--once", action="store_true", help="Run one relay cycle and exit")
    ps.set_defaults(func=main._cmd_business_decisions_serve)


def register_deferred(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``deferred``."""
    from openadapt_flow.cli_deferred import register_deferred_parser

    register_deferred_parser(sub)
