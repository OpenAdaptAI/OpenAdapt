"""Register the "Share safely with OpenAdapt Cloud" commands (docs/commands/09-share-with-cloud/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_connect(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``connect``."""
    p = sub.add_parser(
        "connect",
        help=(
            "Claim a one-time browser pairing and store the workspace credential "
            "in the OS keychain"
        ),
        allow_abbrev=False,
    )
    pairing_source = p.add_mutually_exclusive_group(required=True)
    pairing_source.add_argument(
        "--pairing",
        default=None,
        help="Five-minute one-time pairing code from Cloud settings",
    )
    pairing_source.add_argument(
        "--uri",
        default=None,
        help="Exact openadapt://connect deep link supplied by the desktop app",
    )
    p.add_argument(
        "--host",
        default=None,
        help="Cloud origin (default: https://app.openadapt.ai)",
    )
    p.add_argument(
        "--device-name",
        default=None,
        help="Name shown for this computer (default: local hostname)",
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help="Trust class for the pairing destination",
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin (repeatable)",
    )
    p.set_defaults(func=main._cmd_connect)


def register_login(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``login``."""
    p = sub.add_parser(
        "login",
        help=(
            "Sign in to OpenAdapt Cloud through the browser, or validate an "
            "ingest token, and keep the credential in the OS keychain"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--token",
        default=None,
        help=(
            "Ingest token (oai_ingest_…). Falls back to OPENADAPT_INGEST_TOKEN, "
            "then OS keychain, then an existing config migration token. "
            "Mint one at <host>/dashboard/settings/ingest."
        ),
    )
    p.add_argument(
        "--host",
        default=None,
        help="Hosted base URL (default: config.toml host, else https://app.openadapt.ai)",
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help="Trust class for the token destination",
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin (repeatable)",
    )
    p.add_argument(
        "--no-save",
        action="store_true",
        help="Validate only; do not store the host or token",
    )
    p.add_argument(
        "--allow-plaintext-token",
        action="store_true",
        help=(
            "Explicitly allow mode-0600 config token storage when no OS keychain "
            "is available (insecure fallback)"
        ),
    )
    from openadapt_flow.browser_login import add_cli_arguments

    add_cli_arguments(p)
    p.set_defaults(func=main._cmd_login)


def register_sanitize(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``sanitize``."""
    p = sub.add_parser(
        "sanitize",
        help="Create a verified PHI-scrubbed derivative without modifying the original",
        allow_abbrev=False,
    )
    p.add_argument("path", help="Original recording or bundle directory")
    p.add_argument("--out", required=True, help="New sanitized derivative directory")
    p.add_argument(
        "--kind", choices=["recording", "bundle"], required=True, help="Artifact type"
    )
    p.add_argument(
        "--redactions",
        default=None,
        help="Optional local JSON file with additional text/image redactions",
    )
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing derivative (never modifies the original)",
    )
    p.set_defaults(func=main._cmd_sanitize)


def register_review_sanitized(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``review-sanitized``."""
    p = sub.add_parser(
        "review-sanitized",
        help="Review original vs sanitized content in a loopback-only local viewer",
        allow_abbrev=False,
    )
    p.add_argument("path", help="Sanitized derivative directory")
    p.add_argument("--original", required=True, help="Original artifact directory")
    p.add_argument(
        "--port", type=int, default=0, help="Loopback port (default: random)"
    )
    p.add_argument(
        "--no-open", action="store_true", help="Print the viewer URL without opening it"
    )
    p.set_defaults(func=main._cmd_review_sanitized)


def register_materialize_approved(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``materialize-approved``."""
    p = sub.add_parser(
        "materialize-approved",
        help="Rebuild an approved derivative from its archive and approval record",
        description=(
            "Approval binds the archive's own SHA-256, so the archive cannot "
            "carry it and an archive unzipped elsewhere reads as unapproved. "
            "This places the reviewer's existing approval record beside the "
            "extracted bytes and then runs the unchanged approval gate. It "
            "approves nothing."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--archive", required=True, help="Approved immutable archive (.approved.zip)"
    )
    p.add_argument(
        "--approval",
        required=True,
        help=(
            "Existing approval record: either the derivative's "
            ".openadapt-approval.json or the openadapt.sanitization/v1 ingest "
            "envelope a deployment persisted for it"
        ),
    )
    p.add_argument(
        "--out", required=True, help="New, empty derivative directory to materialize"
    )
    p.add_argument(
        "--expect-archive-sha256",
        default=None,
        help=(
            "Pin the archive to a digest the caller already trusts, checked "
            "independently of the approval record"
        ),
    )
    p.set_defaults(func=main._cmd_materialize_approved)


def register_approve_sanitized(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``approve-sanitized``."""
    p = sub.add_parser(
        "approve-sanitized",
        help="Approve and freeze the exact reviewed derivative as an immutable archive",
        allow_abbrev=False,
    )
    p.add_argument("path", help="Sanitized derivative directory")
    p.add_argument("--original", required=True, help="Original artifact directory")
    p.add_argument(
        "--reviewer", required=True, help="Reviewer identity for the audit record"
    )
    p.set_defaults(func=main._cmd_approve_sanitized)


def register_validate_hosted(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``validate-hosted``."""
    p = sub.add_parser(
        "validate-hosted",
        help=(
            "Bind strict lint, policy certification, and a successful local "
            "replay to an expiring Cloud challenge and exact approved artifacts. "
            "Standard and Regulated activation also binds the sealed governed "
            "authorization template."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--recording",
        required=True,
        help="Approved sanitized recording derivative used to compile the bundle",
    )
    p.add_argument(
        "--bundle",
        required=True,
        help="Approved sanitized bundle derivative whose exact archive will upload",
    )
    p.add_argument(
        "--run-dir",
        required=True,
        help="Successful governed replay directory containing report.json",
    )
    p.add_argument(
        "--policy",
        required=True,
        help="Named or file-backed policy that the bundle must pass",
    )
    p.add_argument(
        "--risk-class",
        required=True,
        choices=["low", "consequential"],
        help=(
            "Compiled workflow risk class: low for reversible-only workflows, "
            "consequential when any step is irreversible; must match the bundle"
        ),
    )
    p.add_argument(
        "--environment",
        required=True,
        help=(
            "Non-PHI validation environment identifier; only its SHA-256 is uploaded"
        ),
    )
    p.add_argument(
        "--target-kind",
        choices=["web", "windows", "macos", "linux", "rdp", "citrix"],
        default=None,
        help=(
            "Optional expected replay substrate. The signed value is derived "
            "from report.json; a supplied value must match it exactly."
        ),
    )
    p.add_argument(
        "--target-url",
        default=None,
        help=(
            "Web only: exact non-PHI HTTPS entry URL used by the validated "
            "browser workflow; required for web and refused for native/remote"
        ),
    )
    p.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help=(
            "Additional exact hostname the hosted browser may reach (repeatable); "
            "the target hostname is included automatically"
        ),
    )
    p.add_argument(
        "--compiler-config",
        default=None,
        help="Optional JSON object describing the compile configuration",
    )
    p.add_argument("--out", required=True, help="Attestation JSON output path")
    p.add_argument(
        "--host",
        default=None,
        help="Hosted base URL (default: configured host or https://app.openadapt.ai)",
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help="Trust class for the challenge destination",
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin (repeatable)",
    )
    p.add_argument(
        "--token",
        default=None,
        help="Ingest token used to acquire and sign the one-time challenge",
    )
    p.set_defaults(func=main._cmd_validate_hosted)


def register_push(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``push``."""
    p = sub.add_parser(
        "push",
        help=(
            "Upload the exact approved sanitized archive to /api/ingest; "
            "raw input is sanitized locally and paused for review"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "path",
        nargs="?",
        default=None,
        help=(
            "Recording (or bundle) directory to push. Default: the most-recent "
            "recording directory found under the current directory."
        ),
    )
    p.add_argument(
        "--kind",
        choices=["recording", "bundle"],
        default="recording",
        help="What the directory is (default: recording)",
    )
    p.add_argument(
        "--name",
        default=None,
        help="Workflow name (the server auto-suggests one otherwise)",
    )
    p.add_argument(
        "--workflow-id",
        default=None,
        help=(
            "Existing hosted workflow UUID to receive this validated bundle as "
            "a new active version (bundle uploads only)"
        ),
    )
    p.add_argument(
        "--deployment-kind",
        choices=["cloud", "byoc", "regulated"],
        default=None,
        help=(
            "Execution deployment lane (independent of destination trust; default: "
            "OPENADAPT_FLOW_DEPLOYMENT_KIND env, then config.toml "
            "deployment_lane, else cloud). All lanes may upload only a verified "
            "sanitized derivative."
        ),
    )
    p.add_argument(
        "--attest-non-phi",
        action="store_true",
        help=(
            "Deprecated and refused: declarations no longer bypass sanitization, "
            "review, or exact-hash approval."
        ),
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help=(
            "Trust class for the upload endpoint. app.openadapt.ai is recognized "
            "automatically; customer-managed endpoints also require --trusted-host."
        ),
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin, e.g. https://control.example (repeatable)",
    )
    p.add_argument(
        "--sanitized-out",
        default=None,
        help="Where to create the derivative when PATH is raw (default: OPENADAPT_HOME)",
    )
    p.add_argument(
        "--auto-approve",
        action="store_true",
        default=None,
        help=(
            "Administrator policy approval for fully covered, stable derivatives; "
            "human review is the default."
        ),
    )
    p.add_argument(
        "--validation-attestation",
        default=None,
        help=("Challenge-bound runtime-validation JSON required for runnable bundles"),
    )
    p.add_argument(
        "--resolves-run-id",
        default=None,
        help=(
            "Halted run UUID resolved by this validated replacement; requires "
            "--kind bundle and --workflow-id"
        ),
    )
    p.add_argument(
        "--host",
        default=None,
        help="Hosted base URL (default: config.toml host, else https://app.openadapt.ai)",
    )
    p.add_argument(
        "--token",
        default=None,
        help=(
            "Ingest token (default: OPENADAPT_INGEST_TOKEN env, OS keychain, "
            "then an existing config migration token)"
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit one stable openadapt.push-result/v1 JSON object for Desktop "
            "and other local controllers"
        ),
    )
    p.set_defaults(func=main._cmd_push)


def register_report_break(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``report-break``."""
    p = sub.add_parser(
        "report-break",
        help=(
            "Emit a PHI-free break diagnostic from a halted run's report.json "
            "to /api/runs/ingest-report (the recording stays local)"
        ),
        allow_abbrev=False,
    )
    p.add_argument("run_dir", help="The halted run directory (holds report.json)")
    p.add_argument(
        "--workflow-id",
        required=True,
        help="The hosted workflow id this run belongs to (from `push`/dashboard)",
    )
    p.add_argument(
        "--deployment-kind",
        choices=["cloud", "byoc"],
        default="cloud",
        help=(
            "Backward-compatible hint; v2 provenance is derived server-side "
            "and this value is not sent"
        ),
    )
    p.add_argument(
        "--org-id",
        default=None,
        help=(
            "Backward-compatible hint; token ownership is derived server-side "
            "and this value is not sent"
        ),
    )
    p.add_argument(
        "--host",
        default=None,
        help="Hosted base URL (default: config.toml host, else https://app.openadapt.ai)",
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help="Trust class for the break-report destination",
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin (repeatable)",
    )
    p.add_argument(
        "--token",
        default=None,
        help=(
            "Ingest token (default: OPENADAPT_INGEST_TOKEN env, OS keychain, "
            "then an existing config migration token)"
        ),
    )
    p.set_defaults(func=main._cmd_report_break)


def register_report_run(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``report-run``."""
    p = sub.add_parser(
        "report-run",
        help=(
            "Emit a PHI-free SUCCESS summary from a completed run's "
            "report.json to /api/runs/ingest-report (bounded counts, duration, "
            "and exact pushed-bundle identity — the recording stays local)"
        ),
        allow_abbrev=False,
    )
    p.add_argument("run_dir", help="The completed run directory (holds report.json)")
    p.add_argument(
        "--workflow-id",
        default=None,
        help=(
            "Hosted workflow id (from `push`/dashboard). When omitted the "
            "summary binds by the exact pushed bundle content digest"
        ),
    )
    p.add_argument(
        "--deployment-kind",
        choices=["local", "cloud", "byoc"],
        default="local",
        help=(
            "Deprecated compatibility input from Flow 1.18.0; accepted but "
            "ignored because authenticated server provenance is authoritative"
        ),
    )
    p.add_argument(
        "--backend",
        choices=["web", "windows", "macos", "linux", "rdp", "citrix"],
        default=None,
        help=(
            "Backend/substrate this run executed on "
            "(web/windows/macos/linux/rdp/citrix)"
        ),
    )
    p.add_argument(
        "--org-id",
        default=None,
        help=(
            "Deprecated compatibility input from Flow 1.18.0; accepted but "
            "ignored because token ownership is authoritative"
        ),
    )
    p.add_argument(
        "--host",
        default=None,
        help="Hosted base URL (default: config.toml host, else https://app.openadapt.ai)",
    )
    p.add_argument(
        "--destination-kind",
        choices=["openadapt-managed", "customer-managed", "local"],
        default=None,
        help="Trust class for the run-summary destination",
    )
    p.add_argument(
        "--trusted-host",
        action="append",
        default=None,
        help="Exact allowed customer-managed origin (repeatable)",
    )
    p.add_argument(
        "--token",
        default=None,
        help=(
            "Ingest token (default: OPENADAPT_INGEST_TOKEN env, OS keychain, "
            "then an existing config migration token)"
        ),
    )
    p.add_argument(
        "--receipt",
        default=None,
        metavar="DIR",
        help=(
            "LOCAL ONLY: write a shareable run summary (run-summary.png / .json / "
            ".md) into DIR instead of contacting any host. The receipt is "
            "generated from a closed allow-list -- closed enums, counts, "
            "digests, versions -- and can carry no screenshot, OCR text, typed "
            "value, parameter, URL, hostname, coordinate, or free-form text"
        ),
    )
    p.add_argument(
        "--production",
        action="store_true",
        help=(
            "--receipt only: explicitly mark this as a real production run. "
            "A production receipt must go "
            "through sanitize/approve before it leaves your trust boundary"
        ),
    )
    p.set_defaults(func=main._cmd_report_run)


def register_connector(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``connector``."""
    from openadapt_flow.connector.cli import register_connector_parser

    register_connector_parser(sub, main._cmd_connector)
