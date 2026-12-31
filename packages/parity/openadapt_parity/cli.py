"""Command line entry point.

Exit codes: 0 for success (for ``compare``, cutover approved), 1 for cutover
blocked, 2 for input or usage errors.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .discover import DEFAULT_IDLE_CAP_MINUTES
from .graph import (
    build_operational_graph,
    render_html,
    to_cypher,
    to_graphml,
    to_jsonld,
)
from .io import InputError, json_text, read_json, read_jsonl, write_json, write_text
from .linker import (
    LinkerConfig,
    choose_keys,
    link_events,
    parse_events,
    parse_resolutions,
)
from .parity import (
    INPUT_HASHES,
    compare,
    parse_catalog,
    parse_obligations,
    rejected_input_report,
    summarize,
)


def _parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Link work events into cases and compare old and new system outputs.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    link = commands.add_parser("link", help="group capture events into cases")
    link.add_argument("events", type=Path, help="capture_events.jsonl")
    link.add_argument(
        "-o", "--output", type=Path, required=True, help="linked_cases.json to write"
    )
    link.add_argument(
        "--primary-key",
        action="append",
        default=[],
        metavar="KEY",
        help="identifier that names a case, such as order_id; repeat in order of "
        "preference (default: chosen from the data)",
    )
    link.add_argument(
        "--secondary-key",
        action="append",
        default=[],
        metavar="KEY",
        help="identifier that several cases share, such as agent_id; repeatable",
    )
    link.add_argument(
        "--window-days",
        type=float,
        default=LinkerConfig.window_days,
        metavar="DAYS",
        help="infer a link only to a case with an event this close in time "
        "(default: %(default)g)",
    )
    link.add_argument(
        "--resolutions",
        type=Path,
        metavar="FILE",
        help='JSONL of links a person chose, as {"event_id": ..., "case_id": ...}',
    )

    graph = commands.add_parser(
        "graph",
        help="write the graph as JSON, JSON-LD, GraphML and Cypher, and an HTML viewer",
    )
    graph.add_argument("cases", type=Path, help="linked_cases.json")
    graph.add_argument(
        "-o", "--output", type=Path, required=True, help="directory to write to"
    )
    graph.add_argument(
        "--idle-cap-minutes",
        type=float,
        default=DEFAULT_IDLE_CAP_MINUTES,
        metavar="MINUTES",
        help="longest gap counted as work in labor estimates (default: %(default)g)",
    )

    comparison = commands.add_parser(
        "compare", help="compare outputs; exits 0 only if cutover is approved"
    )
    comparison.add_argument(
        "--legacy", type=Path, required=True, help="legacy_outputs.jsonl"
    )
    comparison.add_argument(
        "--candidate", type=Path, required=True, help="candidate_outputs.jsonl"
    )
    comparison.add_argument(
        "--catalog", type=Path, required=True, help="rule_catalog.json"
    )
    comparison.add_argument(
        "--cases", type=Path, required=True, help="linked_cases.json"
    )
    comparison.add_argument(
        "-o", "--output", type=Path, required=True, help="parity_report.json to write"
    )
    comparison.add_argument(
        "--critical-field",
        action="append",
        default=[],
        metavar="FIELD",
        help="also block on any difference in this field, at the top level or in "
        "metadata; a name or a path such as metadata.producer_id; repeatable",
    )
    return parser


def _protect_inputs(output: Path, inputs: Sequence[Path]) -> None:
    if any(output.resolve() == path.resolve() for path in inputs):
        raise InputError([f"{output}: the output would overwrite an input file"])


def _link(args: argparse.Namespace) -> int:
    inputs = [args.events, *([args.resolutions] if args.resolutions else [])]
    _protect_inputs(args.output, inputs)
    config = LinkerConfig(
        primary_keys=tuple(args.primary_key),
        secondary_keys=tuple(args.secondary_key),
        window_days=args.window_days,
    )
    malformed: list[int] = []
    events = parse_events(read_jsonl(args.events, malformed=malformed))
    resolutions = (
        parse_resolutions(read_jsonl(args.resolutions)) if args.resolutions else {}
    )
    document = link_events(
        events, config, resolutions=resolutions, malformed_lines=malformed
    )
    write_json(args.output, document)
    review = sum(case["needs_human_review"] for case in document["cases"])
    linked = sum(len(case["events"]) for case in document["cases"])
    keys = choose_keys(events, config).primary
    if keys:
        print(f"Cases are named by: {', '.join(keys)}")
    else:
        print("No identifier looks like a case key. Name one with --primary-key.")
    print(
        f"Linked {linked:,} events into {len(document['cases']):,} cases. "
        f"{review:,} cases and "
        f"{len(document['flagged_ambiguous_events']) - len(malformed):,} "
        "unlinked events need review."
    )
    if malformed:
        print(f"Set aside {len(malformed):,} lines that are not valid JSON.")
    if unused := len(resolutions.keys() - {event.event_id for event in events}):
        print(f"{unused:,} resolutions name events that are not in {args.events}.")
    print(f"Wrote {args.output}")
    return 0


def _graph(args: argparse.Namespace) -> int:
    document = read_json(args.cases)
    graph = build_operational_graph(document, idle_cap_minutes=args.idle_cap_minutes)
    outputs = {
        "operational_graph.json": json_text(graph),
        "operational_graph.jsonld": json_text(to_jsonld(graph)),
        "operational_graph.graphml": to_graphml(graph),
        "operational_graph.cypher": to_cypher(graph),
        "workflow_library.html": render_html(graph, document),
    }
    for name in outputs:
        _protect_inputs(args.output / name, [args.cases])
    for name, text in outputs.items():
        write_text(args.output / name, text)
        print(f"Wrote {args.output / name}")
    return 0


def _compare(args: argparse.Namespace) -> int:
    inputs = [args.legacy, args.candidate, args.catalog, args.cases]
    _protect_inputs(args.output, inputs)
    hashes: dict[Path, str] = {}

    def input_hashes() -> dict[str, str]:
        return {k: hashes[p] for k, p in zip(INPUT_HASHES, inputs) if p in hashes}

    try:
        report = compare(
            parse_obligations(read_jsonl(args.legacy, hashes)),
            parse_obligations(read_jsonl(args.candidate, hashes)),
            parse_catalog(read_json(args.catalog, hashes)),
            read_json(args.cases, hashes),
            args.critical_field,
        )
        report["details"]["input_hashes"].update(input_hashes())
        text = json_text(report)
    except Exception as exc:
        # Whatever went wrong, an earlier approval must not stay on disk.
        error = (
            exc
            if isinstance(exc, InputError)
            else InputError([f"cannot compare these files: {exc!r}"])
        )
        write_json(args.output, rejected_input_report(error.problems, input_hashes()))
        raise error from exc
    write_text(args.output, text)
    print(summarize(report))
    print(f"Wrote {args.output}")
    return 0 if report["cutover_approved"] else 1


def main(argv: Sequence[str] | None = None, prog: str = "openadapt-parity") -> int:
    args = _parser(prog).parse_args(argv)
    try:
        if args.command == "link":
            return _link(args)
        if args.command == "graph":
            return _graph(args)
        return _compare(args)
    except InputError as exc:
        for problem in exc.problems[:20]:
            print(f"error: {problem}", file=sys.stderr)
        if len(exc.problems) > 20:
            print(f"error: and {len(exc.problems) - 20} more", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
