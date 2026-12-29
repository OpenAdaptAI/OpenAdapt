"""``openadapt diff``: compare two sets of agent runs on this computer.

The comparing is done by ``openadapt.diff_card``, the same module the
``diff-card`` GitHub Action runs. Nothing here calls a model or the network.
"""

from __future__ import annotations

import json
import sys
from importlib import resources
from pathlib import Path
from typing import Any

import click

from openadapt import diff_card as dc

REPORT_NAME = "openadapt-diff-card.md"
CARDS_NAME = "openadapt-case-cards.json"
MAX_LISTED = 10

WORKFLOW = """\
# Compares your agent's runs in a pull request with the runs you accepted.
#
# Before you commit this file:
#   1. Commit the accepted runs under @BASELINE@.
#   2. Replace the "Run the agent" step with the command that runs your agent's
#      tests and writes one receipt for each case under @CANDIDATE@.
#      openadapt.diff_receipt.write_comparison writes them for you.
#
# The report is redacted by pattern, which can't recognize every name. Anyone
# who can read this repository can download it, so use test data.
name: OpenAdapt diff

on:
  pull_request:

permissions:
  contents: read

jobs:
  diff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1

      - name: Run the agent
        run: |
          echo "Replace this step with the command that writes @CANDIDATE@"
          exit 1

      # @main can change without notice. Before you rely on this check, replace
      # "main" with the full commit SHA of the OpenAdapt release you use, as the
      # other steps do. Look for it at https://github.com/OpenAdaptAI/OpenAdapt/tags
      - name: Compare the runs
        uses: OpenAdaptAI/OpenAdapt/.github/actions/diff-card@main
        with:
          baseline: @BASELINE@
          candidate: @CANDIDATE@

      - name: Keep the report
        if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: openadapt-diff
          path: |
            openadapt-diff-card.md
            openadapt-case-cards.json
          if-no-files-found: warn
"""


class _CannotCompare(click.ClickException):
    """The runs could not be compared. Exit 1 means that they regressed."""

    exit_code = 2


class _CompareByDefault(click.Group):
    """``openadapt diff A B`` is ``openadapt diff compare A B``."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if args and args[0] not in self.commands and args[0] not in ("--help", "-h"):
            args = ["compare", *args]
        return super().parse_args(ctx, args)


@click.group(
    "diff",
    cls=_CompareByDefault,
    short_help="Compare two sets of agent runs and list what changed.",
)
def diff() -> None:
    """Compare two sets of agent runs and list only what changed.

    \b
    openadapt diff --demo                 32 recorded runs, no setup
    openadapt diff BASELINE CANDIDATE     your own receipts, files or folders
    openadapt diff init-ci                write a GitHub Actions workflow

    Exit codes: 0 no regression, 1 a run regressed, 2 the runs could not be
    compared. Every option is listed by `openadapt diff compare --help`.
    """


@diff.command("compare")
@click.argument("paths", nargs=-1, metavar="[BASELINE CANDIDATE]")
@click.option("--demo", is_flag=True, help="Compare 32 recorded runs that ship here.")
@click.option("--baseline", help="Receipt file or folder of the accepted version.")
@click.option(
    "--candidate",
    help="Receipt file or folder of the new version. On its own, it is audited.",
)
@click.option(
    "--out-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Folder for the report and the case cards. "
    "[default: openadapt-diff, or openadapt-diff-demo with --demo]",
)
@click.option(
    "--accepted-outcomes",
    default=dc.DEFAULT_ACCEPTED,
    show_default=True,
    help="Comma-separated outcomes that count as a pass. openadapt.wrap and "
    "cross-app filing receipts have their own rules and need no setting.",
)
@click.option(
    "--stopped-outcomes",
    default="",
    help="Comma-separated outcomes of your own that do not count as a pass.",
)
@click.option(
    "--allow-empty-baseline",
    is_flag=True,
    help="Compare even when no baseline run was accepted.",
)
@click.option(
    "--fail-on-regression/--no-fail-on-regression",
    default=True,
    show_default=True,
    help="Exit 1 when a run regressed.",
)
def compare(
    paths: tuple[str, ...],
    demo: bool,
    baseline: str | None,
    candidate: str | None,
    out_dir: Path | None,
    accepted_outcomes: str,
    stopped_outcomes: str,
    allow_empty_baseline: bool,
    fail_on_regression: bool,
) -> None:
    """Compare BASELINE with CANDIDATE. This is what `openadapt diff` runs.

    Saved values are compared when both receipts hold them. When they don't, the
    report says so and compares outcomes and checks only. Signatures are not
    checked here; `openadapt verify` does that.
    """
    # A receipt can hold text that a Windows code page can't print.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")
    if demo:
        if paths or baseline or candidate:
            raise click.UsageError("--demo brings its own runs, so give no paths")
        _run_demo(out_dir or Path("openadapt-diff-demo"))
        return
    if paths:
        if len(paths) != 2 or baseline or candidate:
            raise click.UsageError(
                "give two paths, BASELINE and CANDIDATE, or use --baseline and "
                "--candidate"
            )
        baseline, candidate = paths
    if not candidate:
        raise click.UsageError(
            "give BASELINE and CANDIDATE, or try `openadapt diff --demo`"
        )
    folder = out_dir or Path("openadapt-diff")
    result = _compare(
        candidate,
        baseline or "",
        folder,
        "OpenAdapt diff",
        accepted_outcomes=accepted_outcomes,
        stopped_outcomes=stopped_outcomes,
        allow_empty_baseline=allow_empty_baseline,
    )
    _print_result(result.report)
    _print_files(folder, len(result.cards["cards"]))
    if fail_on_regression and result.report.regressed:
        raise click.exceptions.Exit(1)


def _compare(
    candidate: str, baseline: str, folder: Path, title: str, **settings: Any
) -> dc.Comparison:
    cards_path, summary_path = folder / CARDS_NAME, folder / REPORT_NAME
    try:
        dc.check_output_paths(cards_path, summary_path, candidate, baseline)
        return dc.compare_paths(
            candidate,
            baseline,
            cards_path=cards_path,
            summary_path=summary_path,
            title=title,
            **settings,
        )
    except dc.DiffCardError as exc:
        raise _CannotCompare(str(exc)) from None
    except OSError as exc:
        raise _CannotCompare(f"could not read the runs: {exc.strerror}") from None


def _describe(item: dc.Item, single_run: bool) -> str:
    runs = [r for r in (item.baseline, item.candidate) if r is not None]
    words = [dc.show_outcome(r) for r in runs]
    if words[0] == words[-1]:
        words = words[:1]
    details = [*item.notes]
    for change in item.changes[:3]:
        before, after = dc.show_pair(change, 60)
        name = dc.show_field(change.path, change.private)
        details.append(f"{name}: {before} -> {after}")
    if len(item.changes) > 3:
        details.append(f"{len(item.changes) - 3} more fields changed")
    text = f"{dc.result_label(item, single_run)}: {dc.display_id(item)}"
    title = dc.scrub_text(runs[-1].title)[0]
    if title:
        text += f", {dc.clip(title, 80)}"
    return f"  {text}\n    " + "; ".join([" -> ".join(words), *details])


def _print_result(report: dc.Report) -> None:
    click.echo(dc.headline(report))
    same = len(report.items) - len(report.surfaced)
    if not report.single_run:
        click.echo(f"  {report.same_label}: {same}")
    listed = report.surfaced
    for item in listed[:MAX_LISTED]:
        click.echo(_describe(item, report.single_run))
    if len(listed) > MAX_LISTED:
        click.echo(f"  {len(listed) - MAX_LISTED} more in the report")


def _print_files(folder: Path, cards: int) -> None:
    root = folder.resolve()
    click.echo(f"\nReport:     {root / REPORT_NAME}")
    click.echo(f"Case cards: {root / CARDS_NAME} ({cards})")


def load_demo() -> dict[str, Any]:
    text = resources.files("openadapt").joinpath("diff_demo.json").read_text("utf-8")
    return json.loads(text)


def _demo_receipt(run: dict[str, Any], records: int) -> dict[str, Any]:
    one = records == 1
    return {
        "task_id": run["ref"],
        "title": f"Create one {run['kind']} for {run['topic']}",
        "app": run["app"],
        "agent_claim": True,
        "outcome": "ONE_RECORD" if one else "DUPLICATE",
        "grade": "pass" if one else "fail",
        "reopened_record": {"Matching records": records},
    }


def _run_demo(folder: Path) -> None:
    from openadapt.cli import _hint, _shell_quote

    demo = load_demo()
    try:
        for side in ("baseline", "candidate"):
            (folder / side).mkdir(parents=True, exist_ok=True)
            for run in demo["runs"]:
                receipt = _demo_receipt(run, run[f"{side}_records"])
                text = json.dumps(receipt, indent=2) + "\n"
                path = folder / side / f"{run['ref']}.json"
                path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise _CannotCompare(f"could not write the demo: {exc.strerror}") from None

    source = demo["source"]
    click.echo(
        f"{len(demo['runs'])} recorded pairs of runs on four real apps with test "
        "data. Nothing is run again: no\nmodel calls, and the comparison makes no "
        "network calls.\n\n"
        "Two agent workers got the same list of records to create.\n"
        "  Baseline (arm 3):  they shared a work lease.\n"
        "  Candidate (arm 0): they did not.\n"
        "Both times the agent reported every item done. A separate browser session "
        "then counted\nthe records it could find for each one.\n"
    )
    result = _compare(
        str(folder / "candidate"),
        str(folder / "baseline"),
        folder,
        "Recorded two-worker test: shared work lease, then none",
        accepted_outcomes="ONE_RECORD",
    )
    _print_result(result.report)
    _print_files(folder, len(result.cards["cards"]))
    click.echo(f"Inputs:     {folder.resolve()} (baseline/ and candidate/)")
    click.echo(
        f"Source:     {source['experiment']}, {source['license']} license\n"
        f"            {source['repository']}/tree/{source['commit'][:12]}"
    )
    found = [i.item_id for i in result.report.surfaced if i.fails]
    if (len(result.report.items), sorted(found)) != (
        len(demo["runs"]),
        sorted(demo["expected_disputes"]),
    ):
        raise _CannotCompare(
            "this is not the published result. If you changed the demo's folder, "
            "compare it with `openadapt diff` instead, or use a new --out-dir"
        )
    same = _shell_quote(str(folder / "baseline"))
    click.echo(
        "\nCompare the baseline with itself, and nothing changes:\n"
        f"  {_hint(f'diff {same} {same} --accepted-outcomes ONE_RECORD')}\n"
        "Compare two versions of your own agent:\n"
        f"  {_hint('diff receipts/baseline receipts/candidate')}\n"
        "openadapt.diff_receipt.write_comparison writes those folders from your tests."
    )


@diff.command("init-ci")
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path(".github/workflows/openadapt-diff.yml"),
    show_default=True,
    help="Where to write the workflow.",
)
@click.option("--force", is_flag=True, help="Replace the file if it exists.")
def init_ci(output: Path, force: bool) -> None:
    """Write a GitHub Actions workflow that compares runs on pull requests."""
    if output.exists() and not force:
        raise _CannotCompare(f"{output} already exists. Use --force to replace it")
    text = WORKFLOW.replace("@BASELINE@", "receipts/baseline")
    text = text.replace("@CANDIDATE@", "receipts/candidate")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise _CannotCompare(f"could not write {output}: {exc.strerror}") from None
    click.echo(f"Wrote {output}")
    click.echo(
        "Commit your accepted runs under receipts/baseline, and replace the "
        '"Run the agent" step with your own command.'
    )
