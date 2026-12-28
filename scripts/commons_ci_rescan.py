#!/usr/bin/env python3
"""Grade-the-Grader CI rescan engine for benchmark maintainer repositories.

Runs on every evaluator pull request to:
1. Audit all benchmark evaluator definitions via commons_evaluator_audit.py
   (failing fast on missing/empty directories or malformed JSON).
2. Compute a Merkle checkpoint over the audit report via TiledMerkleLog
   (explicitly labeled 'unsigned' unless an Ed25519 or HMAC key is supplied).
3. Diff (domain, task_id, gap_code) tuples against a required baseline when
   --fail-on-new is set, and emit a safely escaped Markdown PR summary.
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


def _escape_md_cell(value: Any) -> str:
    """Escape Markdown table characters and strip newlines/@mentions to block injection."""
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = text.replace("|", "\\|").replace("`", "'").replace("@", "(at)")
    return text.strip()


def run_ci_rescan(
    eval_dir: Path,
    *,
    baseline_json: Path | None = None,
    origin: str = "openadapt.ai/commons/ci-rescan/v1",
    tile_out_dir: Path | None = None,
    ed25519_private_key: Any | None = None,
    hmac_secret: bytes | None = None,
) -> dict[str, Any]:
    """Audit eval_dir, diff (domain, task_id, gap_code) tuples, and emit checkpoint."""
    tasks = load_evaluator_dir(eval_dir)
    ranked = rank_evaluators(tasks)
    flagged = [r for r in ranked if r.risk_score > 0]

    log = TiledMerkleLog(
        origin=origin,
        ed25519_private_key=ed25519_private_key,
        hmac_secret=hmac_secret,
    )
    for rep in ranked:
        log.append(rep.to_dict())
    cp = log.checkpoint()

    tile_stats = log.export_static_tiles(tile_out_dir) if tile_out_dir else None

    current_tuples = {
        (r.domain, r.task_id, gap) for r in flagged for gap in r.gap_codes
    }
    newly_flagged: list[str] = []
    resolved: list[str] = []
    if baseline_json is not None:
        if not baseline_json.exists():
            raise FileNotFoundError(f"Baseline JSON does not exist: {baseline_json}")
        raw_base = json.loads(baseline_json.read_text(encoding="utf-8"))
        base_tuples: set[tuple[str, str, str]] = set()
        for item in raw_base.get("flagged_evaluators", []):
            if isinstance(item, dict) and item.get("task_id"):
                dom = str(item.get("domain") or "unknown")
                tid = str(item["task_id"])
                for gap in item.get("gap_codes") or []:
                    base_tuples.add((dom, tid, str(gap)))
        newly_flagged = sorted(f"{d}/{t}:{g}" for d, t, g in (current_tuples - base_tuples))
        resolved = sorted(f"{d}/{t}:{g}" for d, t, g in (base_tuples - current_tuples))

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
    """Format a concise, escaped plain-English GitHub PR comment."""
    cp = report["checkpoint"]
    root_label = "Signed Merkle root" if cp["algorithm"] != "unsigned" else "Unsigned Merkle root"
    lines = [
        "## OpenAdapt Commons: Grade-the-Grader CI Rescan",
        "",
        f"- **Evaluators audited:** `{report['tasks_audited']}`",
        f"- **Evaluators with structural coverage gaps:** `{report['flagged_count']}`",
        f"- **{root_label}:** `{cp['root_hash'][:16]}...` (tree size `{cp['tree_size']}`, `{cp['algorithm']}`)",
    ]
    if report["newly_flagged"]:
        items = ", ".join(f"`{_escape_md_cell(t)}`" for t in report["newly_flagged"])
        lines.append(f"- **Newly flagged in this PR:** {items}")
    if report["resolved"]:
        items = ", ".join(f"`{_escape_md_cell(t)}`" for t in report["resolved"])
        lines.append(f"- **Resolved in this PR:** {items}")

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
            dom_task = _escape_md_cell(f"{item['domain']}/{item['task_id']}")
            ev_fn = _escape_md_cell(item["evaluator_func"])
            gaps = _escape_md_cell(", ".join(item["gap_codes"]))
            lines.append(
                f"| {i} | `{dom_task}` | `{ev_fn}` | `{item['risk_score']:.2f}` | `{gaps}` |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Grade-the-Grader CI rescan with Merkle checkpoint."
    )
    parser.add_argument("--eval-dir", type=Path, required=True)
    parser.add_argument("--baseline-json", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--out-markdown", type=Path, default=None)
    parser.add_argument("--tiles-dir", type=Path, default=None)
    parser.add_argument("--fail-on-new", action="store_true")
    args = parser.parse_args(argv)

    if args.fail_on_new and args.baseline_json is None:
        raise SystemExit("--fail-on-new requires --baseline-json")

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
