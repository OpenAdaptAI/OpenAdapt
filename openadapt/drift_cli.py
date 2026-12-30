"""``openadapt drift``: maintainer dependency-drift diagnosis and DriftBench CLI.

Strictly offline/maintainer tooling in the root launcher package. Never imported
by runtime packages under ``packages/``. Requires ``--web`` and ``EXA_API_KEY``
for live Exa search; all local verification and spend inspection work offline.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from openadapt.drift.cases import DRIFT_CASES, verify_case
from openadapt.drift.diagnose import (
    diagnose_case,
    evaluate_driftbench,
    render_driftbench_markdown,
    render_markdown_report,
)
from openadapt.drift.exa_client import SpendLedger


@click.group("drift")
def drift() -> None:
    """Diagnose upstream dependency drift and verify regression cases."""


@drift.command("list")
def drift_list() -> None:
    """List curated OpenAdapt DriftBench cases."""
    for case in DRIFT_CASES:
        kind = "drift" if case.expected_upstream_drift else "control"
        click.echo(
            f"{case.case_id} [{kind}] {case.package} {case.old_version} -> {case.new_version}"
        )
        click.echo(f"  {case.title}")


@drift.command("diagnose")
@click.option("--case", "case_id", required=True, help="DriftBench case ID.")
@click.option(
    "--web",
    is_flag=True,
    default=False,
    help="Query live web sources (Exa / GitHub / PyPI).",
)
@click.option(
    "--baseline",
    type=click.Choice(["exa", "github-pypi", "combined"]),
    default="exa",
    show_default=True,
    help="Retrieval backend when --web is set.",
)
@click.option(
    "--search-type",
    type=click.Choice(["auto", "deep"]),
    default="auto",
    show_default=True,
    help="Exa search mode (auto or deep).",
)
@click.option(
    "--snapshot-as-of",
    default=None,
    help="Optional Exa Snapshot ISO date cutoff (YYYY-MM-DD); falls back gracefully if unavailable.",
)
@click.option(
    "--no-cache", is_flag=True, default=False, help="Bypass local disk response cache."
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output JSON instead of Markdown.",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write output to file.",
)
def drift_diagnose(
    case_id: str,
    web: bool,
    baseline: str,
    search_type: str,
    snapshot_as_of: str | None,
    no_cache: bool,
    as_json: bool,
    out_path: Path | None,
) -> None:
    """Diagnose a failure signature with quote-or-nothing primary-source verification."""
    try:
        report = diagnose_case(
            case_id,
            web=web,
            baseline=baseline,
            search_type=search_type,
            snapshot_as_of=snapshot_as_of,
            use_cache=not no_cache,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    rendered = (
        json.dumps(report.to_dict(), indent=2)
        if as_json
        else render_markdown_report(report)
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        click.echo(f"Wrote {out_path}")
    else:
        click.echo(rendered)


@drift.command("verify")
@click.option(
    "--case", "case_id", required=True, help="DriftBench case ID to verify locally."
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output JSON.")
def drift_verify(case_id: str, as_json: bool) -> None:
    """Run the local offline regression test for a DriftBench case."""
    try:
        result = verify_case(case_id)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(
            json.dumps(
                {
                    "case_id": result.case_id,
                    "passed": result.passed,
                    "summary": result.summary,
                    "details": result.details,
                },
                indent=2,
            )
        )
    else:
        status = "PASS" if result.passed else "FAIL"
        click.echo(f"[{status}] {result.case_id}: {result.summary}")
    if not result.passed:
        sys.exit(1)


@drift.command("bench")
@click.option(
    "--web",
    is_flag=True,
    default=False,
    help="Run live queries across Exa, GitHub+PyPI, and combined.",
)
@click.option(
    "--snapshot",
    is_flag=True,
    default=False,
    help="Pass case snapshot_as_of dates to Exa.",
)
@click.option("--no-cache", is_flag=True, default=False, help="Bypass local cache.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output raw JSON.")
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write report to file.",
)
def drift_bench(
    web: bool,
    snapshot: bool,
    no_cache: bool,
    as_json: bool,
    out_path: Path | None,
) -> None:
    """Run the 5-case OpenAdapt DriftBench comparison across baselines."""
    try:
        results = evaluate_driftbench(
            web=web,
            use_snapshot=snapshot,
            use_cache=not no_cache,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    rendered = (
        json.dumps(results, indent=2)
        if as_json
        else render_driftbench_markdown(results)
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        click.echo(f"Wrote {out_path}")
    else:
        click.echo(rendered)


@drift.command("spend")
def drift_spend() -> None:
    """Show Exa API spend recorded in the local JSONL ledger."""
    ledger = SpendLedger()
    today_usd, total_usd, live_calls = ledger.totals()
    click.echo(f"Ledger: {ledger.path}")
    click.echo(f"Today:  ${today_usd:.4f} / ${ledger.daily_cap_usd:.2f} daily cap")
    click.echo(f"Total:  ${total_usd:.4f} / ${ledger.total_cap_usd:.2f} sprint cap")
    click.echo(f"Live calls: {live_calls}")
