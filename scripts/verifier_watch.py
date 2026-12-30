#!/usr/bin/env python3
"""OpenAdapt Commons Verifier Watch — tracks GUI-agent verification papers & loopholes.

Uses descriptive Exa Auto/Deep Search seeded on our published papers and core
external benchmarks (`arXiv:2610.09142`, `arXiv:2611.39728`, OSWorld, Reward
Hacking Benchmark, `arXiv:2607.28367`), verifies primary `arxiv.org` and
`openreview.net` URLs, and regenerates `commons/RELATED_BENCHMARKS.md`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from openadapt.drift.exa_client import ExaClient
from openadapt.drift.sanitizer import sanitize_untrusted_excerpt

PRIMARY_PAPER_DOMAINS = (
    "arxiv.org",
    "openreview.net",
    "aclanthology.org",
    "proceedings.neurips.cc",
)

SEED_PAPERS: list[dict[str, str]] = [
    {
        "id": "arXiv:2610.09142",
        "name": "Automated Evaluator Loopholes in GUI Agents (OpenAdapt, NeurIPS 2026 Workshop)",
        "url": "https://arxiv.org/abs/2610.09142",
        "oracle_type": "Adversarial red-team mutation + real app reopen",
        "documented_loopholes": "Duplicate row shadowing, formula substring spoofing, unchecked headers/sheets, stale cached XML floats",
        "commons_coverage": "Covered (`commons/CALC_VERIFIER_AUDIT.md`, `commons/fixtures/track1a_calc_app_tested/`)",
    },
    {
        "id": "arXiv:2611.39728",
        "name": "Persisted-State Verification for Computer-Use Agents (OpenAdapt Preprint)",
        "url": "https://arxiv.org/abs/2611.39728",
        "oracle_type": "Post-save screen check + clean second-process reopen readback",
        "documented_loopholes": "Single-screen false passes, partial-save drops, crash/restart duplicate writes",
        "commons_coverage": "Covered (`openadapt.wrap`, WAL resume, reopened-record basis)",
    },
    {
        "id": "OSWorld",
        "name": "OSWorld: Benchmarking Multimodal Agents for Open Environments",
        "url": "https://arxiv.org/abs/2404.07972",
        "oracle_type": "Task-specific Python scripts inspecting files/app state",
        "documented_loopholes": "Offline file-XML checks can disagree with live app recalculation or accept untouched-surface edits",
        "commons_coverage": "Audited in Commons Calc verifier matrix (`22/62 -> 0/62`)",
    },
    {
        "id": "Reward-Hacking-Bench",
        "name": "Reward Hacking / Verifier Gaming Benchmarks for Autonomous Agents",
        "url": "https://arxiv.org/abs/2502.18635",
        "oracle_type": "Planted reward-hacking / specification-gaming probes",
        "documented_loopholes": "Hardcoded outputs, spoofed status indicators, bypassing test assertions",
        "commons_coverage": "Tracked via Red-Team verifier break track + metamorphic perturbation probes",
    },
    {
        "id": "arXiv:2607.28367",
        "name": "GUI Agent Reliability & State Verification Study (arXiv:2607.28367)",
        "url": "https://arxiv.org/abs/2607.28367",
        "oracle_type": "Execution-effect & state-transition evaluation",
        "documented_loopholes": "Unverified intermediate saves, evaluator blind spots on collateral mutations",
        "commons_coverage": "Tracked in Verifier Watch + Commons regression fixtures",
    },
]

WATCH_QUERIES: tuple[str, ...] = (
    "GUI agent evaluator loopholes verifier bypass benchmark OSWorld arxiv",
    "computer use agent persisted state verification reward hacking openreview arxiv",
    "desktop agent evaluation false pass spreadsheet file XML verifier arxiv",
)


def is_primary_paper_url(url: str) -> bool:
    host = urlparse(url.lower()).netloc
    return any(host == d or host.endswith(f".{d}") for d in PRIMARY_PAPER_DOMAINS)


def _canonical_paper_key(url: str) -> str:
    m = re.search(r"arxiv\.org/(?:abs|html|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?", url.lower())
    if m:
        return f"arxiv:{m.group(1)}"
    return url.lower().rstrip("/")


def run_verifier_watch(
    *,
    web: bool = False,
    exa_client: ExaClient | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run descriptive Exa searches for new GUI-agent verification papers."""
    discovered: list[dict[str, Any]] = []
    seen_keys: set[str] = {_canonical_paper_key(p["url"]) for p in SEED_PAPERS}
    total_usd = 0.0

    if web:
        client = exa_client or ExaClient(tool_name="verifier-watch")
        for idx, query in enumerate(WATCH_QUERIES, start=1):
            resp = client.search(
                query,
                search_type="auto",
                num_results=5,
                include_domains=list(PRIMARY_PAPER_DOMAINS),
                case_id=f"verifier-watch-{idx}",
                use_cache=use_cache,
            )
            total_usd += resp.estimated_usd
            for item in resp.results:
                url = str(item.get("url") or "").strip()
                key = _canonical_paper_key(url)
                if not url or key in seen_keys or not is_primary_paper_url(url):
                    continue
                seen_keys.add(key)
                discovered.append(
                    {
                        "url": url,
                        "title": sanitize_untrusted_excerpt(
                            str(item.get("title") or url), max_chars=160
                        ),
                        "excerpt": sanitize_untrusted_excerpt(
                            str(item.get("text") or ""), max_chars=280
                        ),
                        "query": query,
                    }
                )

    return {
        "seed_papers": SEED_PAPERS,
        "discovered_papers": discovered,
        "estimated_usd": round(total_usd, 6),
    }


def render_related_benchmarks_markdown(data: dict[str, Any]) -> str:
    lines = [
        "# Related Benchmarks & Verifier Watch",
        "",
        "OpenAdapt Commons tracks external GUI-agent benchmarks, verifier studies, and documented evaluator loopholes so every regression fixture traces to an observed external failure mode rather than invented traps.",
        "",
        "## Seed Benchmark & Paper Comparison",
        "",
        "| ID / Benchmark | Primary Link | Oracle / Verification Approach | Documented Evaluator Loopholes | OpenAdapt Commons Coverage |",
        "|---|---|---|---|---|",
    ]
    for p in data["seed_papers"]:
        lines.append(
            f"| **{p['id']}** | [{p['name']}]({p['url']}) | {p['oracle_type']} | "
            f"{p['documented_loopholes']} | {p['commons_coverage']} |"
        )

    lines.extend(
        [
            "",
            "## Proposed Commons Regression Fixture (from Documented Loopholes)",
            "",
            "- **[`commons/fixtures/verifier_watch_stale_cache_control/`](fixtures/verifier_watch_stale_cache_control/README.md)**: "
            "Tests the circular-formula / spoofed-cached-float loophole documented in `arXiv:2610.09142` and "
            "[`CALC_VERIFIER_AUDIT.md`](CALC_VERIFIER_AUDIT.md), where an offline XML check accepts a cached `820` "
            "while real headless LibreOffice Calc evaluates `of:=SUM([.C2:.C5])-[.C5]` to `Err:522`.",
            "",
        ]
    )

    discovered = data.get("discovered_papers") or []
    lines.append("## Latest Primary Papers Discovered (Verifier Watch)")
    lines.append("")
    if not discovered:
        lines.append(
            "_Run `python3 scripts/verifier_watch.py --web --write` with `EXA_API_KEY` set to refresh primary arXiv/OpenReview discoveries._"
        )
    else:
        for item in discovered:
            lines.append(f"- **[{item['title']}]({item['url']})** — {item['excerpt']}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAdapt Commons Verifier Watch")
    parser.add_argument(
        "--web",
        action="store_true",
        help="Query Exa for new primary arXiv/OpenReview papers",
    )
    parser.add_argument(
        "--write", action="store_true", help="Write commons/RELATED_BENCHMARKS.md"
    )
    parser.add_argument(
        "--json", action="store_true", dest="as_json", help="Print JSON output"
    )
    args = parser.parse_args(argv)

    data = run_verifier_watch(web=args.web)
    md = render_related_benchmarks_markdown(data)
    if args.write:
        out = (
            Path(__file__).resolve().parent.parent
            / "docs"
            / "drift"
            / "RELATED_BENCHMARKS.md"
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        print(f"Wrote {out} (cost=${data['estimated_usd']:.4f})", file=sys.stderr)
    elif args.as_json:
        print(json.dumps(data, indent=2))
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
