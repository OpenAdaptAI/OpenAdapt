"""Register the "Repair and learn from halts" commands (docs/commands/05-repair-and-learn/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_teach(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``teach``."""
    p = sub.add_parser(
        "teach",
        help=(
            "Self-serve HALT -> LEARN: resolve a halted run from a fix "
            "demonstration. Induces the correction as a guarded exception "
            "branch, gates + validates it, and writes an updated bundle ONLY "
            "if it passes (governed refusal otherwise; nonzero exit)"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "run_dir",
        help="The HALTED run directory (holds report.json with a halt)",
    )
    p.add_argument(
        "--fix",
        required=True,
        help=(
            "The fix demonstration: a RECORDING directory of the resolution "
            "(record ONLY the corrective actions, e.g. dismiss the dialog), or "
            "a .json correction spec (scripted / CI: resolution_steps, optional "
            "tail_intents / facts / params)"
        ),
    )
    p.add_argument(
        "--bundle",
        required=True,
        help="The base bundle that halted (seeds the skill's active version)",
    )
    p.add_argument(
        "--out",
        required=True,
        help=(
            "Output directory for the UPDATED bundle (written only when the "
            "correction is promoted)"
        ),
    )
    p.add_argument(
        "--skill-id",
        default=None,
        help="Skill id in the library (default: the run's workflow name)",
    )
    p.add_argument(
        "--library",
        default=None,
        help=(
            "Directory for the versioned skill library that keeps the "
            "promotion lineage (default: <out>.skills)"
        ),
    )
    p.set_defaults(func=main._cmd_teach)


def register_teach_branch(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``teach-branch``."""
    p = sub.add_parser(
        "teach-branch",
        help=(
            "Learn a guarded branch from two or more halts resolved the same "
            "way. The branch keys on the screen text they share (narrowed by "
            "an enum parameter when normal runs show that text too) and is "
            "written as a repair candidate that needs approval"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--example",
        nargs=2,
        action="append",
        required=True,
        metavar=("RUN_DIR", "FIX"),
        help="A halted run directory and its fix (recording or .json spec). "
        "Pass at least twice",
    )
    p.add_argument(
        "--normal-run",
        action="append",
        metavar="RUN_DIR",
        help="A run of the bundle that went the normal way (repeatable)",
    )
    p.add_argument("--bundle", required=True, help="The base bundle that halted")
    p.add_argument("--out", required=True, help="Where to write the candidate bundle")
    p.add_argument("--skill-id", default=None)
    p.add_argument("--library", default=None)
    p.set_defaults(func=main._cmd_teach_branch)


def register_repair(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``repair``."""
    p = sub.add_parser(
        "repair",
        help=(
            "Governed repair promotion lifecycle: register a proposed (healed "
            "or taught) bundle as a CANDIDATE, review its diff, run the replay "
            "and fault campaigns, approve (human), stage, canary, and roll "
            "back. A proposed bundle NEVER becomes active without this "
            "lifecycle. See docs/REPAIR_LIFECYCLE.md"
        ),
        allow_abbrev=False,
    )
    rsub = p.add_subparsers(dest="repair_cmd", required=True)

    def _repair_store_flag(rp: argparse.ArgumentParser) -> None:
        rp.add_argument(
            "--store",
            default=None,
            help=(
                "Repair store directory (candidates, staged bundles by hash, "
                "and the atomic ACTIVE.json pointer). Default: repair-store/"
            ),
        )

    r = rsub.add_parser(
        "register",
        help=(
            "Register a (prior, proposed) bundle pair as a repair candidate; "
            "refuses (fail closed) any contract weakening without a new "
            "qualification revision"
        ),
        allow_abbrev=False,
    )
    r.add_argument("proposed", help="The proposed (healed / taught) bundle")
    r.add_argument(
        "--prior",
        default=None,
        help=(
            "The prior bundle the proposal derives from (omit to import the "
            "detached repair/candidate.json the engine wrote into the "
            "proposed bundle)"
        ),
    )
    r.add_argument(
        "--source",
        choices=["heal", "teach", "manual", "model_suggestion"],
        default="manual",
        help="Where the proposal came from (default: manual)",
    )
    r.add_argument(
        "--evidence",
        default=None,
        help=(
            "Run directory holding the failure evidence (heals/<step>/ "
            "frames); required later by the campaigns"
        ),
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "list", help="List candidates and their lifecycle states", allow_abbrev=False
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "show",
        help="Show a candidate's reviewable diff, campaigns, and state",
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument(
        "--json", action="store_true", help="Also print the full candidate record"
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "review",
        help="Record a human review of the candidate's diff",
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument(
        "--reviewed-by",
        default=None,
        help="Reviewer identity (default: the invoking OS user)",
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "campaign",
        help=(
            "Run a campaign against the candidate's evidence frames: 'replay' "
            "(healthy drift battery must all pass) or 'fault' (ambiguity / "
            "wrong-entity / stale-target / dialog / verifier-failure frames "
            "must all be REFUSED)"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument("--kind", choices=["replay", "fault"], required=True)
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "approve",
        help=(
            "HUMAN approval gating promotion; refuses unless the diff was "
            "reviewed and BOTH campaigns passed. Binds the exact bundle hashes"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument(
        "--approved-by",
        default=None,
        help=(
            "Approver identity recorded on the approval (default: the "
            "invoking OS user; REQUIRED with --non-interactive)"
        ),
    )
    r.add_argument(
        "--non-interactive",
        action="store_true",
        help=(
            "Skip the confirmation prompt (automation). Requires an explicit "
            "--approved-by human identity"
        ),
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "stage",
        help=(
            "Copy BOTH bundles into the store by content hash and re-verify "
            "them byte-exact (prior too, so rollback is always local)"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "canary",
        help=(
            "Atomically activate the staged bundle in CANARY mode: a bounded "
            "first-N-runs window with per-run verification before full active"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument(
        "--max-runs",
        type=int,
        default=None,
        help="Canary window size (default: the candidate's configured window)",
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "canary-record",
        help=(
            "Record one canary run from its run directory; any "
            "silent-incorrect or verification regression auto-reverts to the "
            "prior bundle"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id")
    r.add_argument("--run-dir", required=True, help="The completed run directory")
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "rollback",
        help=(
            "One-command rollback: restore the prior bundle hash as the active pointer"
        ),
        allow_abbrev=False,
    )
    r.add_argument(
        "--candidate-id",
        default=None,
        help="Candidate to roll back (default: the currently active one)",
    )
    r.add_argument(
        "--by",
        default=None,
        help="Operator identity recorded on the rollback (default: OS user)",
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "status",
        help="Show the atomic active-bundle pointer and its lineage",
        allow_abbrev=False,
    )
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "revert",
        help=(
            "Undo a repair that applied without a person: the prior bundle is "
            "active again, and repairs of that step go to a person"
        ),
        allow_abbrev=False,
    )
    r.add_argument("candidate_id", help="The automatic repair's candidate id")
    r.add_argument("--by", required=True, help="Your name, recorded on the revert")
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "standard-changes",
        help="List the repairs that applied without a person (the daily digest)",
        allow_abbrev=False,
    )
    r.add_argument("--day", default=None, help="UTC day, YYYY-MM-DD (default: today)")
    r.add_argument("--json", action="store_true", help="Print the ledger rows as JSON")
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)

    r = rsub.add_parser(
        "clear-hold",
        help="Let repairs of a step apply without a person again after a revert",
        allow_abbrev=False,
    )
    r.add_argument("--workflow", required=True)
    r.add_argument("--step", required=True)
    r.add_argument("--by", required=True, help="Your name, recorded on the ledger")
    _repair_store_flag(r)
    r.set_defaults(func=main._cmd_repair)


def register_undo(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``undo``."""
    from openadapt_flow.cli_undo import register as _register_undo

    _register_undo(
        sub,
        replay=main._cmd_replay,
        target_problem=main._undo_run_target_problem,
        add_run_flags=(
            main._add_backend_flags,
            main._add_browser_session_flags,
            main._add_deployment_flags,
        ),
    )


def register_rollback(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``rollback``."""
    __import__("openadapt_flow.cli_rollback", fromlist=["register"]).register(sub)


def register_cleanup(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``cleanup``."""
    __import__("openadapt_flow.cli_cleanup", fromlist=["register"]).register(sub)


def register_fleet(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``fleet``."""
    from openadapt_flow.cli_fleet import register_fleet_parser

    register_fleet_parser(sub)
