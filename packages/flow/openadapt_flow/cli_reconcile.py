"""CLI: ``openadapt-flow reconcile`` -- do the EHR, clearinghouse and payer
agree on one prior authorization or claim? See ``docs/RECONCILE.md``.

    openadapt-flow reconcile --spec pa.reconcile.yaml --param submission_id=PA-1042

``--worklist units.jsonl`` reconciles one unit per line (each line a JSON
object of parameters). The JSON reply holds closed fields only. Exit 0 when
every unit agrees, 1 when any shows a REFUTED break, 2 when none does but
any is UNCERTAIN, and 3 when the spec, a parameter or a worklist line is
invalid (nothing is reconciled then).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "reconcile",
        allow_abbrev=False,
        help="Check that the EHR, clearinghouse and payer agree on a prior "
        "authorization or claim, and report each break",
    )
    p.add_argument(
        "--spec",
        required=True,
        help="an openadapt.reconcile/v1 or openadapt.expected-work/v1 YAML/JSON",
    )
    p.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="the unit's identity (repeatable)",
    )
    p.add_argument("--worklist", help="JSON Lines: one unit's parameters per line")
    p.add_argument(
        "--arrivals",
        help="expected-work mode: everything that arrived (JSON or JSON Lines)",
    )
    p.add_argument(
        "--destination",
        help="expected-work mode: read-only export of the destination's records "
        "(JSON or JSON Lines)",
    )
    p.add_argument(
        "--worker-log",
        help="expected-work mode: what workers said they did (JSON or JSON Lines). "
        "Compared afterwards; it never changes an item's result",
    )
    p.add_argument("--now", help="judge due times at this ISO 8601 time")
    p.add_argument(
        "--sample-size",
        type=int,
        default=22,
        help="expected-work mode: confirmed items to pick for a person to check "
        "(default: 22)",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=0,
        help="expected-work mode: seed for picking spot-check items (default: 0)",
    )
    p.add_argument("--out", help="write the JSON reply here too")
    p.add_argument(
        "--out-json", help="expected-work mode: write the report as JSON here"
    )
    p.add_argument(
        "--out-html", help="expected-work mode: write the report as one HTML file here"
    )
    p.set_defaults(func=cmd_reconcile)


def cmd_reconcile(args: argparse.Namespace) -> int:
    expected_flags = any(
        getattr(args, name, None)
        for name in ("arrivals", "destination", "worker_log", "out_json", "out_html")
    )
    if expected_flags:
        from openadapt_flow.cli_expected_reconcile import cmd_expected_reconcile

        if args.param or args.worklist or args.out:
            print(
                "expected-reconcile: cannot mix --arrivals/--destination flags "
                "with --param/--worklist/--out",
                file=sys.stderr,
            )
            return 3
        if not args.arrivals or not args.destination:
            print(
                "expected-reconcile: expected-work mode requires both "
                "--arrivals and --destination",
                file=sys.stderr,
            )
            return 3
        return cmd_expected_reconcile(args)
    from openadapt_flow.reconcile import ReconcileSpec, reconcile
    from openadapt_flow.verifier import Outcome, VerifierError

    try:
        spec = ReconcileSpec.load(args.spec)
        if args.worklist and args.param:
            raise VerifierError("give --param or --worklist, not both")
        units: list[dict[str, object]] = []
        if args.worklist:
            lines = Path(args.worklist).read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines, start=1):
                if not line.strip():
                    continue
                unit = json.loads(line)
                if not isinstance(unit, dict):
                    raise VerifierError(f"worklist line {number} is not a JSON object")
                units.append(unit)
        else:
            one: dict[str, object] = {}
            for item in args.param:
                name, eq, value = item.partition("=")
                if not eq or not name:
                    raise VerifierError(f"--param {item!r}: use NAME=VALUE")
                one[name] = value
            units.append(one)
        now = (
            datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            if args.now
            else None
        )
        results = [reconcile(spec, unit, now=now) for unit in units]
    except Exception as exc:  # noqa: BLE001 - a misuse is never an outcome
        print(f"reconcile: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    body = [r.to_dict() for r in results]
    text = json.dumps(body[0] if len(body) == 1 else body, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    outcomes = {r.outcome for r in results}
    if Outcome.REFUTED in outcomes:
        return 1
    return 2 if Outcome.UNCERTAIN in outcomes else 0
