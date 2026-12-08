"""Register the "Try it and measure it" commands (docs/commands/10-try-and-measure/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_demo(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``demo``."""
    p = sub.add_parser(
        "demo",
        help=(
            "See the proof in one command: a checked run and a run whose save "
            "drops the note, side by side on one page (fake clinic data, no AI calls)"
        ),
        description=(
            "Run the bundled tutorial twice on a fake clinic app: once with a "
            "normal save, and once with a save that drops the typed note. "
            "Writes one self-contained HTML "
            "page with both final screens, the record check for each run, and "
            "what a person sees when a run stops, and opens it when a display "
            "is available. Exit 0 when the first run is Done and checked and "
            "the second stopped; 1 when the pair didn't show that; 2 when the "
            "demo refused to start or lacked evidence."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--out",
        default=None,
        help=(
            "Folder for the page and both runs' evidence (default: "
            "./openadapt-demo, then -2, -3, ... so an earlier demo is never "
            "overwritten). An existing non-empty folder is refused, and so is "
            "a folder an earlier demo used, even after it was deleted."
        ),
    )
    p.add_argument(
        "--no-open",
        action="store_true",
        help="Write the page but don't open it in a browser",
    )
    p.add_argument(
        "--headed", action="store_true", help="Show the browser while the runs happen"
    )
    p.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Also print each engine stage as it runs",
    )
    p.set_defaults(func=main._cmd_demo)


def register_tutorial(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``tutorial``."""
    p = sub.add_parser(
        "tutorial",
        help=(
            "Run the bundled tutorial end to end against a real local system "
            "of record: record, compile, certify, govern, and VERIFY the write "
            "out of band, then write a shareable local receipt"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--out",
        default=None,
        help=(
            "Directory for the tutorial's recording, bundle, and run "
            "(default: tutorials/tutorial-<UTC timestamp> under the current "
            "directory)"
        ),
    )
    p.add_argument(
        "--name",
        default=None,
        help="Workflow name for the compiled bundle (default: local-quickstart)",
    )
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.add_argument(
        "--guided",
        action="store_true",
        help=(
            "Presentation mode: record the demonstration yourself, then watch "
            "a visibly paced governed replay"
        ),
    )
    p.add_argument(
        "--interactive-record",
        action="store_true",
        help=(
            "Perform the tutorial demonstration yourself in a headed browser; "
            "the browser closes after the saved record is observed"
        ),
    )
    p.add_argument(
        "--presentation-delay",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "Tutorial-only pause before each scripted recording action and "
            "replay step (0-5 seconds; guided default: 1)"
        ),
    )
    p.add_argument(
        "--no-receipt",
        action="store_true",
        help="Skip writing the local receipt (the run and its report are unchanged)",
    )
    p.add_argument(
        "--break-it",
        action="store_true",
        dest="break_it",
        help=(
            "After the clean VERIFIED run, rerun the SAME certified bundle "
            "against an app whose save keeps the encounter but drops the typed "
            "note while still showing it as saved -- and watch the engine HALT "
            "when it reopens the record and finds the note blank. The halted "
            "run's evidence lands in <out>/run-broken/REPORT.md"
        ),
    )
    p.set_defaults(func=main._cmd_tutorial)


def register_bench(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``bench``."""
    p = sub.add_parser(
        "bench",
        help="Replay a bundle N times against the bundled demo and aggregate",
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument("--n", type=int, default=3, help="Number of iterations")
    p.add_argument(
        "--drift",
        default=None,
        help="Comma-separated drift modes forwarded to the demo URL",
    )
    p.add_argument("--run-root", required=True, help="Directory for per-iteration runs")
    p.add_argument(
        "--param",
        action="append",
        metavar="K=V",
        help="Parameter substitution (repeatable)",
    )
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.set_defaults(func=main._cmd_bench)


def register_benchmark(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``benchmark``."""
    p = sub.add_parser(
        "benchmark",
        help=(
            "Benchmark compiled replay vs. a Claude computer-use agent on "
            "the bundled demo task (agent arm needs an Anthropic API key "
            "and costs real money)"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--n-compiled",
        type=int,
        default=100,
        help="Compiled-replay iterations",
    )
    p.add_argument("--n-agent", type=int, default=20, help="Agent iterations")
    p.add_argument(
        "--out",
        default="benchmark/",
        help="Output directory for results.json / BENCHMARK.md / chart",
    )
    p.add_argument(
        "--note-text",
        default="Follow-up in 2 weeks; BP recheck.",
        help="Note text both arms enter",
    )
    p.add_argument("--headed", action="store_true", help="Run the browsers headed")
    p.set_defaults(func=main._cmd_benchmark)


def register_silent_saves(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``silent-saves``."""
    # Arguments are parsed by the benchmark itself (benchmark/silent_saves),
    # which ships in the source checkout, not the wheel. prefix_chars="+"
    # passes every "-" option through untouched.
    p = sub.add_parser(
        "silent-saves",
        help=(
            "Score any GUI agent on injected bad saves: how often it reports "
            "success while the record is wrong (source checkout)"
        ),
        add_help=False,
        prefix_chars="+",
        allow_abbrev=False,
    )
    p.add_argument("silent_saves_argv", nargs="*")
    p.set_defaults(func=main._cmd_silent_saves)
