#!/usr/bin/env python3
"""Grade-the-Grader CI rescan engine for benchmark maintainer repositories.

Runs on every evaluator pull request to:
1. Audit all benchmark evaluator definitions via commons_evaluator_audit.py.
2. Compute a deterministic signed Merkle checkpoint over the audit report via
   TiledMerkleLog in commons_scale_engine.py.
3. Emit a crisp Markdown PR summary + JSON artifact showing newly flagged or
   resolved evaluator coverage gaps before a benchmark change ships.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from commons_evaluator_audit import load_evaluator_dir, rank_evaluators
from commons_scale_engine import TiledMerkleLog


def run_ci_rescan(
    eval_dir: Path,
    *,
    baseline_json: Path | None = None,
    origin: str = "openadapt.ai/commons/ci-rescan/v1",
    tile_out_dir: Path | None = None,
) -> dict[str, Any]:
    """Audit eval_dir, diff against optional baseline, and emit signed Merkle checkpoint."""
    tasks = load_evaluator_dir(eval_dir)
    ranked = rank_evaluators(tasks)
    flagged = [r for r in ranked if r.risk_score > 0]

    log = TiledMerkleLog(origin=origin)
    for rep in ranked:
        log.append(rep.to_dict())
    cp = log.checkpoint()

    tile_stats = log.export_static_tiles(tile_out_dir) if tile_out_dir else None

    baseline_ids: set[str] = set()
    if baseline_json and baseline_json.exists():
        raw_base = json.loads(baseline_json.read_text(encoding="utf-8"))
        for item in raw_base.get("flagged_evaluators", []):
            if isinstance(item, dict) and item.get("task_id"):
                baseline_ids.add(str(item["task_id"]))

    current_ids = {r.task_id for r in flagged}
    newly_flagged = sorted(current_ids - baseline_ids) if baseline_json else []
    resolved = sorted(baseline_ids - current_ids) if baseline_json else []

    return {
        "schema_version": "commons.ci_rescan/1.0",
        "tasks_audited": len(tasks),
        "flagged_count": len(flagged),
        "newly_flagged": newly_flagged,
        "resolved": resolved,
        "checkpoint": asdict(cp),
        "tile_stats": tile_stats,
        "flagged_evaluators": [r.to_dict() for r in flagged],
    }


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Format a concise, plain-English GitHub PR comment."""
    cp = report["checkpoint"]
    lines = [
        "## OpenAdapt Commons: Grade-the-Grader CI Rescan",
        "",
        f"- **Evaluators audited:** `{report['tasks_audited']}`",
        f"- **Evaluators with structural coverage gaps:** `{report['flagged_count']}`",
        f"- **Signed Merkle root:** `{cp['root_hash'][:16]}...` (tree size `{cp['tree_size']}`, `{cp['algorithm']}`)",
    ]
    if report["newly_flagged"]:
        lines.append(f"- **Newly flagged in this PR:** {', '.join(f'`{t}`' for t in report['newly_flagged'])}")
    if report["resolved"]:
        lines.append(f"- **Resolved in this PR:** {', '.join(f'`{t}`' for t in report['resolved'])}")

    top = report["flagged_evaluators"][:10]
    if top:
        lines.extend(
            [
                "",
                "| Rank | Domain / Task | Evaluator | Risk | Gaps |",
                "|---:|---|---|---:|---|",
            ]
        )
        for i, item in enumerate(top, 1):
            gaps = ", ".join(item["gap_codes"])
            lines.append(
                f"| {i} | `{item['domain']}/{item['task_id']}` | `{item['evaluator_func']}` | "
                f"`{item['risk_score']:.2f}` | `{gaps}` |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Grade-the-Grader CI rescan with signed Merkle checkpoint."
    )
    parser.add_argument("--eval-dir", type=Path, required=True)
    parser.add_argument("--baseline-json", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--out-markdown", type=Path, default=None)
    parser.add_argument("--tiles-dir", type=Path, default=None)
    parser.add_argument("--fail-on-new", action="store_true")
    args = parser.parse_args(argv)

    report = run_ci_rescan(
        args.eval_dir,
        baseline_json=args.baseline_json,
        tile_out_dir=args.tiles_dir,
    )
    md = render_markdown_summary(report)

    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.out_markdown:
        args.out_markdown.parent.mkdir(parents=True, exist_ok=True)
        args.out_markdown.write_text(md, encoding="utf-8")
    else:
        print(md)

    if args.fail_on_new and report["newly_flagged"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
