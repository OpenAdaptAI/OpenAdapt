#!/usr/bin/env python3
"""Turn a commons_ci_gate.py JSON report into a Markdown pull request comment.

Usage:
    python3 scripts/commons_pr_preview.py --report gate.json --out comment.md
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

MARKER = "<!-- openadapt-commons-pr-preview -->"
RESULTS_URL = "https://openadapt.ai/commons/results"
TRACK_LABELS = {"1a": "1A", "1b": "1B", "red-team": "Red-Team", "harbor": "Harbor"}
MAX_ROWS = 50


def code(value: Any, limit: int = 300) -> str:
    """Show text from the pull request as inert inline code in a table cell."""
    text = re.sub(r"\s+", " ", str(value)).strip()
    text = text.replace("`", "'").replace("|", "/").replace("@", "(at)")
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return f"`{text}`" if text else ""


def relative_submission(value: Any) -> str:
    """Drop the runner's checkout path from a submission directory."""
    text = str(value)
    at = text.rfind("commons/")
    return text[at:] if at >= 0 else text


def render(report: dict[str, Any] | None, *, keys_changed: bool = False) -> str:
    """Render the comment body. `report` is None when the gate wrote no report."""
    lines = [MARKER, "### OpenAdapt Commons preview", ""]
    if not isinstance(report, dict):
        lines.append(
            "**Fail.** The gate stopped before it wrote a report. See the workflow log."
        )
        return "\n".join(lines) + "\n"

    results = report.get("results") or []
    passed = report.get("passed") is True
    if not passed:
        lines.append("**Fail.** Fix the errors below and push again.")
    elif results:
        lines.append("**Pass.** Every submission in this pull request passed the gate.")
    else:
        lines.append("**Pass.** This pull request changes no submission.")

    if report.get("error"):
        lines += ["", f"Error: {code(report['error'], 600)}"]

    if results:
        lines += [
            "",
            "| Submission | Result | Track | Maturity tier | Resets | Planted mistake |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for res in results[:MAX_ROWS]:
            name = code(relative_submission(res.get("submission", "")))
            if res.get("passed") is True:
                track = TRACK_LABELS.get(
                    str(res.get("track")), code(res.get("track", ""))
                )
                caught = (
                    "rejected"
                    if res.get("wrong_state_rejected") is True
                    else "not checked"
                )
                lines.append(
                    f"| {name} | Pass | {track} | {code(res.get('maturity_tier', ''))} "
                    f"| {code(res.get('resets_passed', ''))} | {caught} |"
                )
            else:
                lines.append(
                    f"| {name} | Fail: {code(res.get('error', 'unknown error'))} | | | | |"
                )
        if len(results) > MAX_ROWS:
            lines += [
                "",
                f"{len(results) - MAX_ROWS} more submissions are in the workflow log.",
            ]

        warnings = [w for res in results for w in res.get("warnings") or []]
        if warnings:
            lines += ["", "Warnings:", *(f"- {code(w)}" for w in warnings[:MAX_ROWS])]

    lines.append("")
    if report.get("receipts_error"):
        lines.append(
            f"Receipts: **signature check failed.** {code(report['receipts_error'])}"
        )
    elif report.get("receipts_verified"):
        count = len(report["receipts_verified"])
        lines.append(
            f"Receipts: {count} Ed25519 signatures in `commons/receipts/` are valid."
        )
    else:
        lines.append("Receipts: none to check.")
    if keys_changed:
        lines.append(
            "\n**Maintainer check needed:** this pull request changes `commons/receipts/KEYS.json`, "
            "the list of trusted keys. A valid signature from a key added here proves nothing "
            "until a maintainer confirms who owns the key."
        )

    lines += ["", f"Merged receipts appear on [the results page]({RESULTS_URL})."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        allow_abbrev=False, description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--report", type=Path, required=True, help="JSON from commons_ci_gate.py"
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="Markdown file to write"
    )
    parser.add_argument(
        "--keys-changed",
        action="store_true",
        help="Warn that the pull request changes the trusted key list.",
    )
    args = parser.parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        report = None
    args.out.write_text(
        render(report, keys_changed=args.keys_changed), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
