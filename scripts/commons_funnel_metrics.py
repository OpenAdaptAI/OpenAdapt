#!/usr/bin/env python3
"""Compute OpenAdapt Commons contributor funnel metrics from GitHub PR data.

Zero local CLI telemetry: this script runs only in GitHub Actions (querying the
GitHub REST API) or offline against a local JSON fixture (`--input-json`).

Writes `metrics.json` containing:
- `pr_opened`: total Commons pull requests opened
- `ci_first_pass_rate`: share of Commons PRs whose first Commons CI gate run passed
- `merged_count`: number of merged Commons pull requests
- `repeat_contributors_ge2`: count of unique contributors with >= 2 merged Commons PRs
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

METRICS_SCHEMA = "openadapt.commons.funnel_metrics/v1"
COMMONS_LABELS = frozenset(
    {
        "commons",
        "good-first-task",
        "track-1a",
        "track-1b",
        "commons-submission",
    }
)
GATE_CHECK_NAMES = frozenset({"commons-pr-gate", "Commons PR Gate", "gate"})


def is_commons_pr(pr: dict[str, Any]) -> bool:
    """Return True if a PR record belongs to OpenAdapt Commons."""
    if pr.get("is_commons") is True:
        return True
    labels = {
        (lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)).lower()
        for lbl in (pr.get("labels") or [])
    }
    if labels & COMMONS_LABELS:
        return True
    files = pr.get("files") or []
    for entry in files:
        filename = entry.get("filename", "") if isinstance(entry, dict) else str(entry)
        if filename.startswith("commons/"):
            return True
    if pr.get("track") in ("1a", "1b"):
        return True
    return False


def _infer_track(pr: dict[str, Any]) -> str | None:
    if pr.get("track") in ("1a", "1b"):
        return str(pr["track"])
    labels = {
        (lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)).lower()
        for lbl in (pr.get("labels") or [])
    }
    if "track-1a" in labels:
        return "1a"
    if "track-1b" in labels:
        return "1b"
    return None


def compute_funnel_metrics(
    pr_records: list[dict[str, Any]],
    *,
    repo: str,
    source: str,
    generated_at_utc: str | None = None,
) -> dict[str, Any]:
    """Compute contributor funnel metrics from normalized PR records."""
    commons_prs = [pr for pr in pr_records if is_commons_pr(pr)]
    pr_opened = len(commons_prs)

    first_pass_num = 0
    first_pass_den = 0
    merged_count = 0
    merged_by_author: Counter[str] = Counter()
    opened_by_author: Counter[str] = Counter()
    track_counts: Counter[str] = Counter()

    for pr in commons_prs:
        author = str(
            pr.get("author") or (pr.get("user") or {}).get("login") or "unknown"
        )
        opened_by_author[author] += 1

        track = _infer_track(pr)
        if track:
            track_counts[track] += 1

        first_pass = pr.get("ci_first_pass")
        if first_pass is not None:
            first_pass_den += 1
            if bool(first_pass):
                first_pass_num += 1

        merged = bool(pr.get("merged") or pr.get("merged_at"))
        if merged:
            merged_count += 1
            merged_by_author[author] += 1

    ci_first_pass_rate = (
        round(first_pass_num / first_pass_den, 4) if first_pass_den > 0 else 0.0
    )
    repeat_merged_logins = sorted(
        login for login, count in merged_by_author.items() if count >= 2
    )
    repeat_opened_logins = sorted(
        login for login, count in opened_by_author.items() if count >= 2
    )

    timestamp = generated_at_utc or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return {
        "schema": METRICS_SCHEMA,
        "generated_at_utc": timestamp,
        "source": source,
        "repo": repo,
        "pr_opened": pr_opened,
        "ci_first_pass_rate": ci_first_pass_rate,
        "merged_count": merged_count,
        "repeat_contributors_ge2": len(repeat_merged_logins),
        "details": {
            "ci_first_pass_numerator": first_pass_num,
            "ci_first_pass_denominator": first_pass_den,
            "by_track": {
                "1a": track_counts["1a"],
                "1b": track_counts["1b"],
            },
            "repeat_contributor_logins": repeat_merged_logins,
            "repeat_submitters_ge2": len(repeat_opened_logins),
        },
    }


def _github_get_json(url: str, token: str | None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "openadapt-commons-metrics/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_github_prs(
    repo: str, *, token: str | None = None, max_pages: int = 5
) -> list[dict[str, Any]]:
    """Fetch PR metadata and first-commit CI gate outcome via GitHub REST API."""
    records: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode(
            {
                "state": "all",
                "per_page": 100,
                "page": page,
                "sort": "created",
                "direction": "desc",
            }
        )
        url = f"https://api.github.com/repos/{repo}/pulls?{query}"
        batch = _github_get_json(url, token)
        if not batch:
            break
        for pr in batch:
            num = pr["number"]
            labels = [lbl["name"] for lbl in pr.get("labels") or []]
            files = _github_get_json(
                f"https://api.github.com/repos/{repo}/pulls/{num}/files?per_page=100",
                token,
            )
            filenames = [f["filename"] for f in files]
            record: dict[str, Any] = {
                "number": num,
                "author": (pr.get("user") or {}).get("login", "unknown"),
                "labels": labels,
                "files": filenames,
                "merged": bool(pr.get("merged_at")),
                "merged_at": pr.get("merged_at"),
                "ci_first_pass": None,
            }
            if not is_commons_pr(record):
                continue

            # Determine first-commit CI pass rate from the PR's earliest commit check-runs.
            commits = _github_get_json(
                f"https://api.github.com/repos/{repo}/pulls/{num}/commits?per_page=10",
                token,
            )
            if commits:
                first_sha = commits[0]["sha"]
                checks = _github_get_json(
                    f"https://api.github.com/repos/{repo}/commits/{first_sha}/check-runs",
                    token,
                )
                gate_runs = [
                    run
                    for run in checks.get("check_runs") or []
                    if run.get("name") in GATE_CHECK_NAMES
                    and run.get("status") == "completed"
                ]
                if gate_runs:
                    gate_runs.sort(key=lambda r: r.get("started_at") or "")
                    record["ci_first_pass"] = (
                        gate_runs[0].get("conclusion") == "success"
                    )

            records.append(record)
        if len(batch) < 100:
            break
    return records


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_funnel_metrics.py",
        description="Compute OpenAdapt Commons contributor funnel metrics (zero local CLI telemetry).",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "OpenAdaptAI/OpenAdapt"),
        help="GitHub owner/repo (default: GITHUB_REPOSITORY or OpenAdaptAI/OpenAdapt).",
    )
    parser.add_argument(
        "--input-json",
        type=Path,
        help="Read PR records from a local JSON file instead of querying GitHub API.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("metrics.json"),
        help="Path to write metrics JSON (default: metrics.json).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=5,
        help="Maximum GitHub PR pages (100/page) to fetch in live mode.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.input_json is not None:
        raw = json.loads(args.input_json.read_text(encoding="utf-8"))
        prs = raw["pull_requests"] if isinstance(raw, dict) else raw
        source = "fixture_json"
    else:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        prs = fetch_github_prs(args.repo, token=token, max_pages=args.max_pages)
        source = "github_api"

    metrics = compute_funnel_metrics(prs, repo=args.repo, source=source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
