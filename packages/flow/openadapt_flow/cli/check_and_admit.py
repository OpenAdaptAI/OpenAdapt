"""Register the "Check and admit" commands (docs/commands/02-check-and-admit/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_approver_grant(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``approver-grant``."""
    p = sub.add_parser(
        "approver-grant",
        help=(
            "Sign or check a grant that lets named agents or systems answer "
            "some saves. Only a registered person signs, at a terminal"
        ),
        allow_abbrev=False,
    )
    grant_sub = p.add_subparsers(dest="approver_grant_cmd", required=True)
    q = grant_sub.add_parser(
        "sign", help="Sign a grant with your policy-signer key", allow_abbrev=False
    )
    q.add_argument("grant", help="Unsigned openadapt-flow/approver-grant/v1 JSON")
    q.add_argument("--key", required=True, help="Your encrypted policy-signer key")
    q.add_argument("--out", required=True)
    q.add_argument("--key-dir", default=None)
    q.set_defaults(func=main._cmd_approver_grant)
    q = grant_sub.add_parser(
        "verify", help="Check a signed grant against the registry", allow_abbrev=False
    )
    q.add_argument("grant", help="Signed grant JSON")
    q.add_argument("--key-dir", default=None)
    q.set_defaults(func=main._cmd_approver_grant)


def register_teach_authorization(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``teach-authorization``."""
    p = sub.add_parser(
        "teach-authorization",
        help=(
            "Create, sign or check a teach authorization: what a teaching agent "
            "may do, signed by a person with their approver key"
        ),
        allow_abbrev=False,
    )
    ta_sub = p.add_subparsers(dest="teach_auth_cmd", required=True)
    q = ta_sub.add_parser(
        "create", help="Write the unsigned statement for a spec", allow_abbrev=False
    )
    q.add_argument(
        "spec", help="JSON: task, purposes, origins, inputs, writes, forbidden"
    )
    q.add_argument("--out", required=True, help="Folder for teach-authorization.json")
    q.add_argument("--authorizer", required=True, help="Your principal on the roster")
    q.add_argument(
        "--authorizer-public-key", required=True, help="Your approver key (64 hex)"
    )
    q.add_argument(
        "--expires-in-hours",
        type=float,
        default=24.0,
        help="How long it may be used to teach (default 24, at most 2160)",
    )
    q.set_defaults(func=main._cmd_teach_authorization)
    for verb, text in (
        ("sign", "Show what the statement allows, then sign it with your approver key"),
        ("verify", "Check a signed statement against the approver roster"),
    ):
        q = ta_sub.add_parser(verb, help=text, allow_abbrev=False)
        q.add_argument("statement", help="teach-authorization.json or its folder")
        q.add_argument("--key-dir", default=None, help="Holds the approver roster")
        q.add_argument(
            "--approver-root",
            default=None,
            help="The approver root to pin (default OPENADAPT_APPROVER_ROOT)",
        )
        if verb == "sign":
            q.add_argument(
                "--approver-key",
                required=True,
                help="Your encrypted approver key file (passphrase from "
                "OPENADAPT_JIT_KEY_PASSPHRASE)",
            )
        q.set_defaults(func=main._cmd_teach_authorization)


def register_lint(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``lint``."""
    p = sub.add_parser(
        "lint",
        help=(
            "Report a bundle's coverage gaps (unarmed clicks, vacuous "
            "postconditions, under-classified risk); exits nonzero by severity"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit nonzero on warnings too (default: only on errors)",
    )
    p.set_defaults(func=main._cmd_lint)


def register_scaffold_verifier(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``scaffold-verifier``."""
    p = sub.add_parser(
        "scaffold-verifier",
        help=(
            "Build a record check from the reads the app made after the save "
            "and test it against injected bad writes (record_check.proposed.yaml "
            "+ record_check.proof.json; exit 1 when it misses one). Without a "
            "read, drafts effect_contract.yaml for a person to fill in. Never "
            "approves; refuses demonstrations with no consequential (write) step"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "source",
        help="Recording directory OR workflow bundle directory",
    )
    p.add_argument(
        "-o",
        "--out",
        default=None,
        metavar="DIR",
        help=(
            "Directory for the proposed check or drafted effect_contract.yaml "
            "(default: beside the input)"
        ),
    )
    p.add_argument(
        "--db",
        default=None,
        metavar="SQLITE",
        help=(
            "Read-only database read path (SQLite file): find the saved row in "
            "every table and guard the rest with a no-new-rows check"
        ),
    )
    p.add_argument(
        "--verifier",
        default=None,
        metavar="YAML",
        help=(
            "A verify.yaml whose `verifier:` section reads the system of "
            "record (REST, FHIR, SQL); read once to find the saved record"
        ),
    )
    p.add_argument(
        "--prove",
        default=None,
        metavar="FIXTURE",
        help=(
            "Also run the proposed check end to end against this "
            "caller-supplied fault fixture (requires an injected proof source)"
        ),
    )
    p.add_argument(
        "--complete-read",
        action="store_true",
        help=(
            "Declare that the reads return everything the save can change "
            "(one store, no other tables). Recorded as declared, not proven"
        ),
    )
    p.add_argument(
        "--fault-gate",
        action="store_true",
        help=(
            "With --db: write each bad save to a copy of the database and let "
            "the check read it through its own read (the fault gate). A fault "
            "the read can't see keeps the check a draft"
        ),
    )
    p.add_argument(
        "--probe-reads",
        action="store_true",
        help=(
            "When the recording never reads the saved record back, derive "
            "reads from the captured write and probe them with GET on a local "
            "copy of the app; use one only when it returns the written values. "
            "Every probe is recorded in the proof"
        ),
    )
    p.add_argument(
        "--probe-base",
        default=None,
        metavar="URL",
        help=(
            "With --probe-reads: the local copy of the app to probe (default: "
            "the recorded origin, which must be the local machine)"
        ),
    )
    p.add_argument(
        "--recording",
        default=None,
        metavar="DIR",
        help="The recording a bundle was compiled from (when SOURCE is a bundle)",
    )
    p.add_argument(
        "--bundle",
        default=None,
        metavar="DIR",
        help=(
            "The bundle compiled from this recording, for identity coverage "
            "(when SOURCE is a recording)"
        ),
    )
    p.set_defaults(func=main._cmd_scaffold_verifier)


def register_known_ids(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``known-ids``."""
    from openadapt_flow.cli_known_ids import register as _register_known_ids

    _register_known_ids(sub)


def register_bind_record_checks(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``bind-record-checks``."""
    p = sub.add_parser(
        "bind-record-checks",
        help=(
            "Attach reviewed record checks (system-of-record effect contracts) "
            "to a compiled program's save step, in a new bundle; reports which "
            "entered fields they compare"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Compiled workflow bundle directory (not modified)")
    p.add_argument(
        "--binding",
        required=True,
        help="Record-check binding file (openadapt.record-check-binding/v1, JSON or YAML)",
    )
    p.add_argument(
        "-o",
        "--out",
        default=None,
        help="New bundle directory to publish (must not exist); required unless --check",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="Validate the binding and print entered-field coverage; write nothing",
    )
    p.add_argument("--json", action="store_true", help="Print the result as JSON")
    p.set_defaults(func=main._cmd_bind_record_checks)


def register_certify(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``certify``."""
    p = sub.add_parser(
        "certify",
        help=(
            "Enforce a policy on a bundle (exits nonzero + reports if it "
            "fails); passing means the bundle meets that policy's rules, "
            "not that it is safe to run"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument(
        "--policy",
        default=None,
        help=(
            "Policy YAML path, or a built-in name (permissive, clinical-write). "
            "Defaults to policy.policy from --config."
        ),
    )
    p.add_argument(
        "--config",
        default=None,
        metavar="YAML",
        help="Deployment config YAML to read the policy from when --policy is omitted",
    )
    p.set_defaults(func=main._cmd_certify)


def register_qualify(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``qualify``."""
    p = sub.add_parser(
        "qualify",
        help=main.QUALIFY_DEFINITION
        + " Also: create, edit, test, explain and certify the qualification "
        "project sealed into a bundle.",
        description=main.QUALIFY_HELP,
        usage=(
            "%(prog)s <bundle> --verify verify.yaml [--cases ...] [--out DIR] "
            "[--certify [POLICY]] [--run-params FILE]\n"
            "       %(prog)s <command> ..."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    main._definition_first(p)
    qsub = p.add_subparsers(dest="qualify_cmd", required=True)

    q = qsub.add_parser(
        "campaign",
        help=(
            "Qualify a bundle from verify.yaml (also the default form: "
            "`qualify <bundle> --verify verify.yaml`)"
        ),
        description=main.QUALIFY_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    main._definition_first(q)
    q.add_argument("bundle", help="Compiled workflow bundle directory")
    q.add_argument(
        "--verify",
        required=True,
        metavar="YAML",
        help="verify.yaml: the per-workflow read-back, field mapping, save step and inputs",
    )
    q.add_argument(
        "--cases",
        nargs="+",
        default=None,
        metavar="CASE",
        help=(
            "Run only these cases (representative, fault-ambiguity, "
            "fault-wrong-identity, fault-stale-identity, fault-weak-effect, "
            "fault-missing-effect). Certification needs all six."
        ),
    )
    q.add_argument(
        "--trials",
        type=int,
        default=None,
        help="Trials per case (default: verify.yaml, 3)",
    )
    q.add_argument("--out", default=None, metavar="DIR", help="New output directory")
    q.add_argument(
        "--certify",
        nargs="?",
        const="__from_verify__",
        default=None,
        metavar="POLICY",
        help=(
            "Certify under this policy (default: campaign.policy in verify.yaml, "
            "usually clinical-write). See "
            "https://docs.openadapt.ai/reference/glossary/#certification-policy."
        ),
    )
    q.add_argument(
        "--run-params",
        default=None,
        metavar="JSON",
        help="After certifying, run the certified bundle once with these inputs",
    )
    q.add_argument(
        "--campaign-id",
        default=None,
        help="Campaign id (default: verify.yaml or generated)",
    )
    main._add_subroutine_library_flags(q)
    q.set_defaults(func=main._cmd_qualify_campaign)

    q = qsub.add_parser(
        "schema", help="Print the qualification-project JSON Schema", allow_abbrev=False
    )
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "label",
        help="Optionally set, remove, or list presentation-only entity labels",
        allow_abbrev=False,
    )
    label_sub = q.add_subparsers(dest="label_cmd", required=True)
    label = label_sub.add_parser(
        "set",
        help="Set an optional presentation label for one qualified step",
        allow_abbrev=False,
    )
    label.add_argument("bundle", help="Workflow bundle directory")
    label.add_argument("--step", required=True, help="Exact qualified workflow step ID")
    label.add_argument(
        "--label",
        required=True,
        help=(
            "Local class label, for example: insurance claim. Reviewed labels "
            "can cross a remote boundary; other labels use the neutral fallback."
        ),
    )
    label.add_argument(
        "--fallback",
        choices=("record", "item"),
        default=None,
        help=(
            "Neutral remote label for a custom class (default: record). "
            "Reviewed labels use their canonical fallback."
        ),
    )
    label.set_defaults(func=main._cmd_qualify)
    label = label_sub.add_parser(
        "remove", help="Remove a step entity label", allow_abbrev=False
    )
    label.add_argument("bundle", help="Workflow bundle directory")
    label.add_argument("--step", required=True, help="Exact qualified workflow step ID")
    label.set_defaults(func=main._cmd_qualify)
    label = label_sub.add_parser(
        "list", help="List qualification-owned entity labels", allow_abbrev=False
    )
    label.add_argument("bundle", help="Workflow bundle directory")
    label.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "init", help="Initialize a bundle's qualification project", allow_abbrev=False
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument(
        "--target",
        required=True,
        choices=("web", "windows", "macos", "linux", "rdp", "citrix"),
    )
    q.add_argument("--application", required=True)
    q.add_argument("--application-version", required=True)
    q.add_argument("--environment-digest", required=True)
    q.add_argument(
        "--runtime-version",
        default=None,
        help="Exact qualified runtime version (default: installed Flow version)",
    )
    q.add_argument("--require-capability", action="append", default=[])
    q.add_argument("--minimum-tier", type=int, choices=(1, 2, 3, 4), default=3)
    q.add_argument("--replace", action="store_true")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "propose",
        help=(
            "Draft application, environment, identity, and effect pins from "
            "the compiled demo. Missing pins HALT; nothing is guessed. "
            "Runs the proposed oracle against a --break-it fault."
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Compiled workflow bundle directory")
    q.add_argument(
        "--recording",
        default=None,
        help="Recording directory (meta.json) used to mine application and environment pins",
    )
    q.add_argument(
        "--policy-pack",
        choices=("community", "cloud", "regulated"),
        default="community",
        help="Which shipped pack to bind (default: community)",
    )
    q.add_argument(
        "--proposer",
        choices=("off", "llm"),
        default="off",
        help=(
            "Optional compile-time sketch proposer. Off by default. "
            "Suggestions are flagged and still face the oracle gates."
        ),
    )
    q.add_argument("--out", default=None, help="Write the draft JSON to this path")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "accept",
        help=(
            "Confirm every proposed pin in one command after the proposed "
            "oracle catches a --break-it fault. Refusing a pin HALTs."
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Compiled workflow bundle directory")
    q.add_argument(
        "--proposal", required=True, help="Draft qualification-proposal JSON"
    )
    q.add_argument(
        "--refuse-pin",
        choices=("application", "environment", "identity", "effect"),
        default=None,
        help="Refuse one pin instead of accepting. The command HALTs.",
    )
    q.add_argument(
        "--admit-local",
        action="store_true",
        help="Sign a local-dev admission that production trust maps refuse",
    )
    q.add_argument("--replace", action="store_true", help="Replace an existing project")
    q.add_argument("--out", default=None, help="Write the accepted proposal JSON")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "admit-local",
        help=(
            "Sign a local-dev admission for an accepted proposal. "
            "The signer cannot enter a production trust map."
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Compiled workflow bundle directory")
    q.add_argument(
        "--proposal", required=True, help="Accepted qualification-proposal JSON"
    )
    q.add_argument("--out", default=None, help="Write the local-dev admission JSON")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "from-demo",
        help=(
            "Propose pins from the demo, accept them, and optionally sign a "
            "local-dev admission. After record and compile."
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Compiled workflow bundle directory")
    q.add_argument(
        "--recording",
        required=True,
        help="Recording directory that produced the bundle",
    )
    q.add_argument(
        "--policy-pack",
        choices=("community", "cloud", "regulated"),
        default="community",
    )
    q.add_argument(
        "--admit-local",
        action="store_true",
        help="Sign a local-dev admission that production trust maps refuse",
    )
    q.add_argument(
        "--proposer",
        choices=("off", "llm"),
        default="off",
        help="Optional compile-time sketch proposer. Off by default.",
    )
    q.add_argument("--out", default=None, help="Write the accepted proposal JSON")
    q.set_defaults(func=main._cmd_qualify)

    for verb in ("inspect", "explain", "report"):
        q = qsub.add_parser(
            verb, help=f"{verb.title()} qualification coverage", allow_abbrev=False
        )
        q.add_argument("bundle", help="Workflow bundle directory")
        q.add_argument("--policy", default=None)
        q.add_argument("--evidence-root", default=None)
        q.add_argument("--json", action="store_true")
        q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "set-identity",
        help="Set exact/normalized identity fields and their quorum",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--step", required=True)
    q.add_argument("--canonical-ladder", action="store_true")
    q.add_argument(
        "--signal",
        action="append",
        metavar="KEY=SOURCE:MODE[:NORMALIZER,...]",
    )
    q.add_argument(
        "--signal-region",
        action="append",
        default=[],
        metavar="KEY=X,Y,W,H",
        help="Explicit qualified pixel region for a context/identifier signal",
    )
    q.add_argument(
        "--signal-param",
        action="append",
        default=[],
        metavar="KEY=PARAM",
        help="Bind a complete workflow parameter value to an identity signal",
    )
    q.add_argument(
        "--signal-extract",
        action="append",
        default=[],
        metavar="KEY=REGEX",
        help=(
            "Extract one named (?P<value>...) field from a structured or "
            "captured-context signal"
        ),
    )
    q.add_argument(
        "--signal-expected",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=(
            "Bind a qualified PHI-free expected value to an "
            "application/session/workflow-state signal"
        ),
    )
    q.add_argument("--quorum", type=int)
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "set-risk",
        help="Confirm an action's reviewed business-risk classification",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--step", required=True)
    q.add_argument(
        "--classification",
        required=True,
        choices=("read_only", "state_changing", "consequential", "irreversible"),
    )
    q.add_argument("--explanation", required=True)
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "trust-runner",
        help="Trust an Ed25519 qualification-runner public key",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--key-id", required=True)
    q.add_argument("--public-key", required=True, help="Raw 32-byte key in base64")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "set-effect",
        help="Assign verification-strength tier to an existing effect",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--step", required=True)
    q.add_argument("--effect-index", type=int, required=True)
    q.add_argument(
        "--path",
        choices=("gui", "api"),
        default="gui",
        help="Actuation path whose effect is being qualified (default: gui)",
    )
    q.add_argument("--tier", type=int, choices=(1, 2, 3, 4), required=True)
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "business-decision",
        help=(
            "Add, update, or inspect one reviewed finite business decision "
            "without editing the workflow manifest"
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument(
        "--input",
        metavar="JSON",
        help=(
            "Local openadapt.business-decision-authoring/v1 JSON file "
            "(required without --check)"
        ),
    )
    q.add_argument(
        "--check",
        action="store_true",
        help="List the bundle's current typed decisions without changing it",
    )
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "judgment-cases",
        help=(
            "Store or check reviewed local judgment cases; this command never "
            "synthesizes an executable rule from examples"
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument(
        "--input",
        metavar="JSON",
        help="Local openadapt.judgment-case-set/v1 JSON file (required without --check)",
    )
    q.add_argument(
        "--check",
        action="store_true",
        help="Evaluate the bundle's current stored cases without changing it",
    )
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "add-case", help="Add a representative or fault case", allow_abbrev=False
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--case-id", required=True)
    q.add_argument(
        "--kind",
        required=True,
        choices=(
            "representative",
            "ambiguity",
            "wrong_identity",
            "stale_identity",
            "weak_effect",
            "missing_effect",
        ),
    )
    q.add_argument(
        "--expected-outcome",
        required=True,
        choices=(
            "verified",
            "completed_unverified",
            "halted",
            "failed",
            "rolled_back",
        ),
    )
    q.add_argument("--description", default="")
    q.add_argument("--input-ref", default=None)
    q.add_argument("--optional", action="store_true")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "run",
        help=(
            "Import case results produced by the Desktop/local/customer-controlled "
            "qualification runner"
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--results", required=True, metavar="JSON")
    q.add_argument("--evidence-root", required=True)
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "run-case",
        help=(
            "Run one current qualification case (the practice item or a "
            "readiness drill) with Flow-owned Standard authorization"
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Sealed workflow bundle directory")
    q.add_argument(
        "--case-id", required=True, help="Declared practice case or readiness drill"
    )
    q.add_argument(
        "--inputs",
        required=True,
        metavar="JSON",
        help=(
            "Private canonical runtime-input artifact from Desktop "
            "(mode 0600; params and worklists only)"
        ),
    )
    q.add_argument("--campaign-id", required=True, help="Local campaign identity")
    q.add_argument("--run-id", required=True, help="One local case-attempt identity")
    q.add_argument(
        "--qualification-campaign-authority-file",
        default=None,
        metavar="PATH",
        help=(
            "Private owner-only signed non-production authority for this exact "
            "trial; required once the run actuates under a campaign permit"
        ),
    )
    q.add_argument(
        "--run-dir", required=True, help="New durable case-attempt directory"
    )
    q.add_argument("--url", default=None, help="Target app URL")
    q.add_argument("--headed", action="store_true", help="Run browser headed")
    q.add_argument("--dry-run", action="store_true", help="Validate without input")
    q.add_argument("--save-healed-to", default=None, help=argparse.SUPPRESS)
    q.add_argument(
        "--fault-driver",
        default=None,
        metavar="NAME",
        help=(
            "A drill's fault driver from the openadapt_flow."
            "qualification_fault_drivers entry point (a configured campaign). "
            "Without it, a drill uses this computer's local drill campaign "
            "(see `qualify drills`)."
        ),
    )
    main._add_backend_flags(q)
    main._add_browser_session_flags(q)
    main._add_deployment_flags(q)
    main._add_approval_flags(q)
    main._add_subroutine_library_flags(q, for_run=True)
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "drills",
        help=(
            "Add the five readiness drills for the practice case's save and "
            "trust this computer's local drill key (a local campaign)"
        ),
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Sealed workflow bundle directory")
    q.add_argument(
        "--from-case",
        default=None,
        help="The practice (representative) case to drill from",
    )
    q.add_argument(
        "--save-step",
        default=None,
        help="The save to drill (default: the practice case's first save)",
    )
    q.add_argument("--json", action="store_true", help="Print the campaign as JSON")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "add-requalification",
        help="Add a condition that requires this workflow to be requalified",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument(
        "--kind",
        required=True,
        choices=(
            "workflow_changed",
            "application_version_changed",
            "environment_changed",
            "identity_policy_changed",
            "effect_policy_changed",
            "runtime_version_changed",
            "expiry",
            "operator_requested",
        ),
    )
    q.add_argument("--description", default="")
    q.set_defaults(func=main._cmd_qualify)

    q = qsub.add_parser(
        "certify",
        help="Persist a combined qualification and existing-policy decision",
        allow_abbrev=False,
    )
    q.add_argument("bundle", help="Workflow bundle directory")
    q.add_argument("--policy", default="clinical-write")
    q.add_argument(
        "--profile",
        choices=("standard", "regulated"),
        default="standard",
        help="Production execution profile bound into the emitted template",
    )
    q.add_argument("--evidence-root", required=True)
    q.add_argument("--json", action="store_true")
    main._add_subroutine_library_flags(q)
    q.add_argument(
        "--subroutine-workflow-id",
        default=None,
        metavar="ID",
        help="Id to register this workflow under (default: the workflow name)",
    )
    q.set_defaults(func=main._cmd_qualify)


def register_propose_qualification(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``propose-qualification``."""
    p = sub.add_parser(
        "propose-qualification",
        help=(
            "Draft a production-shaped qualification contract from a compiled "
            "demo. Alias of `qualify propose`."
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Compiled workflow bundle directory")
    p.add_argument(
        "--recording",
        default=None,
        help="Recording directory (meta.json) used to mine application and environment pins",
    )
    p.add_argument(
        "--policy-pack",
        choices=("community", "cloud", "regulated"),
        default="community",
        help="Which shipped pack to bind (default: community)",
    )
    p.add_argument(
        "--proposer",
        choices=("off", "llm"),
        default="off",
        help="Optional compile-time sketch proposer. Off by default.",
    )
    p.add_argument("--out", default=None, help="Write the draft JSON to this path")
    p.set_defaults(func=main._cmd_propose_qualification)


def register_admit(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``admit``."""
    from openadapt_flow.cli_admit import register_admit_parser

    register_admit_parser(sub)


def register_check(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``check``."""
    from openadapt_flow.cli_check import register_check_parser

    register_check_parser(sub)


def register_api(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``api``."""
    from openadapt_flow.cli_api import register_api_parser

    register_api_parser(sub)


def register_onboard(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``onboard``."""
    __import__("openadapt_flow.onboard.cli", fromlist=["register"]).register(sub)


def register_jit(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``jit``."""
    from openadapt_flow.jit.cli import add_parser as _add_jit_parser

    _add_jit_parser(sub)
