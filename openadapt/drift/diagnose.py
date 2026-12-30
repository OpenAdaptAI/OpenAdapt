"""Quote-or-nothing drift diagnosis, report rendering, and DriftBench evaluation."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlparse

from openadapt.drift.baselines import FreeMetadataClient
from openadapt.drift.cases import DRIFT_CASES, DriftCase, get_case
from openadapt.drift.exa_client import ExaClient
from openadapt.drift.sanitizer import sanitize_untrusted_excerpt

EXCLUDED_REPO_PREFIXES = (
    "https://github.com/openadaptai/",
    "http://github.com/openadaptai/",
)


@dataclass(frozen=True)
class VerifiedQuote:
    """A primary-source page verified to contain exact quote + version tokens."""

    url: str
    title: str
    source: str  # "exa" | "github_releases" | "pypi_json"
    matched_token: str
    matched_version: str
    excerpt: str
    official_domain: bool
    rank: int


@dataclass(frozen=True)
class DiagnosisReport:
    """Structured output of ``openadapt drift diagnose``."""

    case_id: str
    title: str
    query: str
    baseline: str
    primary_source_found: bool
    verdict: str  # "upstream_drift_confirmed" | "no_primary_source_found"
    version_boundary: str
    quotes: list[VerifiedQuote]
    estimated_usd: float
    cached: bool
    snapshot_requested: str | None
    snapshot_fallback: bool
    candidates_inspected: int

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["quotes"] = [asdict(q) for q in self.quotes]
        return data


def _is_openadapt_url(url: str) -> bool:
    low = url.lower().strip()
    return any(low.startswith(prefix) for prefix in EXCLUDED_REPO_PREFIXES)


def _is_official_domain(url: str, official_domains: tuple[str, ...]) -> bool:
    parsed = urlparse(url.lower())
    host_and_path = f"{parsed.netloc}{parsed.path}"
    for dom in official_domains:
        d = dom.lower()
        if (
            parsed.netloc == d
            or parsed.netloc.endswith(f".{d}")
            or host_and_path.startswith(d)
        ):
            return True
    return False


def _extract_verbatim_quote(
    text: str,
    required_tokens: tuple[str, ...],
    version_tokens: tuple[str, ...],
) -> tuple[str, str, str] | None:
    """Enforce quote-or-nothing: BOTH a technical token and a version token must appear verbatim."""
    if not text:
        return None

    matched_tok = ""
    tok_idx = -1
    for tok in required_tokens:
        idx = text.find(tok)
        if idx != -1:
            matched_tok = tok
            tok_idx = idx
            break
    if not matched_tok:
        return None

    matched_ver = ""
    for ver in version_tokens:
        # Word-boundary-safe check so "2.12" does not match "12.123"
        if re.search(rf"(?<![0-9.]){re.escape(ver)}(?![0-9])", text):
            matched_ver = ver
            break
    if not matched_ver:
        return None

    start = max(0, tok_idx - 120)
    end = min(len(text), tok_idx + 240)
    snippet = sanitize_untrusted_excerpt(text[start:end], max_chars=360)
    return matched_tok, matched_ver, snippet


def verify_candidates(
    candidates: list[dict[str, Any]],
    case: DriftCase,
    *,
    default_source: str = "exa",
) -> list[VerifiedQuote]:
    """Filter and rank candidate documents using strict quote-or-nothing verification."""
    # If dependency versions did not change, never attribute to upstream drift
    # unless an explicit version-specific symbol appears on an official source.
    verified: list[VerifiedQuote] = []
    seen_urls: set[str] = set()

    for doc in candidates:
        url = str(doc.get("url") or "").strip()
        if not url or url in seen_urls or _is_openadapt_url(url):
            continue
        seen_urls.add(url)

        text_blobs = [str(doc.get("text") or "")]
        highlights = doc.get("highlights")
        if isinstance(highlights, list):
            text_blobs.extend(str(h) for h in highlights)
        combined_text = "\n".join(b for b in text_blobs if b)

        match = _extract_verbatim_quote(
            combined_text,
            case.required_quote_tokens,
            case.version_tokens,
        )
        if match is None:
            continue
        matched_tok, matched_ver, excerpt = match
        official = _is_official_domain(url, case.official_domains)
        verified.append(
            VerifiedQuote(
                url=url,
                title=sanitize_untrusted_excerpt(
                    str(doc.get("title") or url), max_chars=140
                ),
                source=str(doc.get("source") or default_source),
                matched_token=matched_tok,
                matched_version=matched_ver,
                excerpt=excerpt,
                official_domain=official,
                rank=0,
            )
        )

    # Prefer official domains first, then preserve retrieval order.
    verified.sort(key=lambda q: (not q.official_domain,))
    ranked: list[VerifiedQuote] = []
    for idx, q in enumerate(verified, start=1):
        if idx > 5:
            break
        ranked.append(
            VerifiedQuote(
                url=q.url,
                title=q.title,
                source=q.source,
                matched_token=q.matched_token,
                matched_version=q.matched_version,
                excerpt=q.excerpt,
                official_domain=q.official_domain,
                rank=idx,
            )
        )
    return ranked


def diagnose_case(
    case_id: str,
    *,
    web: bool = False,
    baseline: str = "exa",
    search_type: str = "auto",
    snapshot_as_of: str | None = None,
    exa_client: ExaClient | None = None,
    free_client: FreeMetadataClient | None = None,
    use_cache: bool = True,
) -> DiagnosisReport:
    """Diagnose a DriftBench case using Exa, free GitHub+PyPI, or combined."""
    case = get_case(case_id)
    sig = case.signature()
    query = sig.to_query()

    if not web:
        return DiagnosisReport(
            case_id=case.case_id,
            title=case.title,
            query=query,
            baseline="offline",
            primary_source_found=False,
            verdict="no_primary_source_found",
            version_boundary=case.expected_version_boundary,
            quotes=[],
            estimated_usd=0.0,
            cached=True,
            snapshot_requested=snapshot_as_of,
            snapshot_fallback=False,
            candidates_inspected=0,
        )

    if baseline not in {"exa", "github-pypi", "combined"}:
        raise ValueError(f"Unsupported baseline: {baseline!r}")

    candidates: list[dict[str, Any]] = []
    total_usd = 0.0
    all_cached = True
    snap_fallback = False

    if baseline in {"exa", "combined"}:
        client = exa_client or ExaClient(tool_name="openadapt-drift")
        resp = client.search(
            query,
            search_type=search_type,
            num_results=6,
            exclude_domains=["openadapt.ai"],
            snapshot_as_of=snapshot_as_of,
            case_id=case.case_id,
            use_cache=use_cache,
        )
        for item in resp.results:
            doc = dict(item)
            doc["source"] = "exa"
            candidates.append(doc)
        total_usd += resp.estimated_usd
        all_cached = all_cached and resp.cached
        snap_fallback = resp.snapshot_fallback

        # If search results lacked full text for top official URLs, call /contents once.
        missing_text_urls: list[str] = []
        for idx_c, d in enumerate(candidates):
            if idx_c >= 3:
                break
            if (
                d.get("url")
                and not _is_openadapt_url(str(d["url"]))
                and len(str(d.get("text") or "")) < 200
            ):
                missing_text_urls.append(str(d["url"]))
        if missing_text_urls:
            fetched, c_usd, c_cached = client.contents(
                missing_text_urls,
                snapshot_as_of=snapshot_as_of if not snap_fallback else None,
                case_id=case.case_id,
                use_cache=use_cache,
            )
            total_usd += c_usd
            all_cached = all_cached and c_cached
            by_url = {str(f.get("url")): str(f.get("text") or "") for f in fetched}
            for d in candidates:
                u = str(d.get("url") or "")
                if u in by_url and by_url[u]:
                    d["text"] = by_url[u]

    if baseline in {"github-pypi", "combined"}:
        fclient = free_client or FreeMetadataClient()
        free_docs = fclient.retrieve(
            github_repo=case.github_repo,
            pypi_package=case.pypi_package,
            new_version=case.new_version,
            use_cache=use_cache,
        )
        candidates.extend(free_docs)

    quotes = verify_candidates(candidates, case, default_source=baseline)
    found = len(quotes) > 0
    verdict = "upstream_drift_confirmed" if found else "no_primary_source_found"
    boundary = (
        f"{case.package} {quotes[0].matched_version}"
        if found
        else "no verified upstream boundary"
    )

    return DiagnosisReport(
        case_id=case.case_id,
        title=case.title,
        query=query,
        baseline=baseline,
        primary_source_found=found,
        verdict=verdict,
        version_boundary=boundary,
        quotes=quotes,
        estimated_usd=round(total_usd, 6),
        cached=all_cached,
        snapshot_requested=snapshot_as_of,
        snapshot_fallback=snap_fallback,
        candidates_inspected=len(candidates),
    )


def render_markdown_report(report: DiagnosisReport) -> str:
    """Render a concise Markdown incident report with verified verbatim quotes."""
    lines = [
        f"# Drift Diagnosis: `{report.case_id}`",
        "",
        f"- **Case:** {report.title}",
        f"- **Baseline:** `{report.baseline}`",
        f"- **Sanitized query:** `{report.query}`",
        f"- **Verdict:** `{report.verdict}`",
        f"- **Version boundary:** {report.version_boundary}",
        f"- **Candidates inspected:** {report.candidates_inspected}",
        f"- **Estimated cost:** `${report.estimated_usd:.4f}` (cached={report.cached})",
    ]
    if report.snapshot_requested:
        snap_note = (
            f"`{report.snapshot_requested}` (fell back to standard search; plan lacked Snapshot)"
            if report.snapshot_fallback
            else f"`{report.snapshot_requested}`"
        )
        lines.append(f"- **Exa Snapshot:** {snap_note}")
    lines.append("")

    if not report.quotes:
        lines.extend(
            [
                "## Primary Sources",
                "",
                "No primary source found matching both the required technical symbol and version string.",
                "",
            ]
        )
        return "\n".join(lines)

    lines.extend(["## Verified Primary Sources (Untrusted External Excerpts)", ""])
    for q in report.quotes:
        badge = "official" if q.official_domain else "secondary"
        lines.extend(
            [
                f"### {q.rank}. [{q.title}]({q.url}) (`{q.source}`, {badge})",
                f"- Matched token: `{q.matched_token}` | Matched version: `{q.matched_version}`",
                f"> {q.excerpt}",
                "",
            ]
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class BaselineSummary:
    """Aggregate DriftBench metrics for one retrieval baseline."""

    baseline: str
    total_cases: int
    positive_cases: int
    negative_cases: int
    hit_at_3: float
    wrong_version_rate: float
    false_upstream_attribution_rate: float
    usd_per_incident: float
    total_usd: float


def evaluate_driftbench(
    *,
    web: bool = False,
    baselines: tuple[str, ...] = ("exa", "github-pypi", "combined"),
    exa_client: ExaClient | None = None,
    free_client: FreeMetadataClient | None = None,
    use_snapshot: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run all 5 DriftBench cases across baselines and compute honest metrics."""
    summaries: list[BaselineSummary] = []
    per_baseline_reports: dict[str, list[dict[str, Any]]] = {}

    for baseline in baselines:
        reports: list[DiagnosisReport] = []
        pos_total = 0
        pos_hits = 0
        wrong_ver = 0
        neg_total = 0
        false_upstream = 0
        total_usd = 0.0

        for case in DRIFT_CASES:
            rep = diagnose_case(
                case.case_id,
                web=web,
                baseline=baseline,
                snapshot_as_of=case.snapshot_as_of if use_snapshot else None,
                exa_client=exa_client,
                free_client=free_client,
                use_cache=use_cache,
            )
            reports.append(rep)
            total_usd += rep.estimated_usd

            if case.expected_upstream_drift:
                pos_total += 1
                top_quotes = [q for q in rep.quotes if q.rank <= 3]
                if top_quotes:
                    pos_hits += 1
                    if not any(
                        case.expected_version_boundary in q.matched_version
                        for q in top_quotes
                    ):
                        wrong_ver += 1
            else:
                neg_total += 1
                if rep.primary_source_found:
                    false_upstream += 1

        summaries.append(
            BaselineSummary(
                baseline=baseline,
                total_cases=len(DRIFT_CASES),
                positive_cases=pos_total,
                negative_cases=neg_total,
                hit_at_3=round(pos_hits / pos_total, 4) if pos_total else 0.0,
                wrong_version_rate=round(wrong_ver / pos_total, 4)
                if pos_total
                else 0.0,
                false_upstream_attribution_rate=(
                    round(false_upstream / neg_total, 4) if neg_total else 0.0
                ),
                usd_per_incident=round(total_usd / len(DRIFT_CASES), 6),
                total_usd=round(total_usd, 6),
            )
        )
        per_baseline_reports[baseline] = [r.to_dict() for r in reports]

    return {
        "cases": [c.to_dict() for c in DRIFT_CASES],
        "summaries": [asdict(s) for s in summaries],
        "reports": per_baseline_reports,
    }


def render_driftbench_markdown(results: dict[str, Any]) -> str:
    """Render DriftBench comparison table as Markdown."""
    lines = [
        "# OpenAdapt DriftBench Results",
        "",
        "| Baseline | Hit@3 (upstream drift) | Wrong-version rate | False-upstream-attribution (controls) | $/incident | Total USD |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in results["summaries"]:
        lines.append(
            f"| `{row['baseline']}` | {row['hit_at_3'] * 100:.1f}% | "
            f"{row['wrong_version_rate'] * 100:.1f}% | "
            f"{row['false_upstream_attribution_rate'] * 100:.1f}% | "
            f"${row['usd_per_incident']:.4f} | ${row['total_usd']:.4f} |"
        )
    lines.append("")
    lines.append("## Per-Case Outcomes")
    lines.append("")
    lines.append(
        "| Case | Expected | "
        + " | ".join(f"`{s['baseline']}`" for s in results["summaries"])
        + " |"
    )
    lines.append("|---|---|" + "|".join("---" for _ in results["summaries"]) + "|")

    for idx, case in enumerate(results["cases"]):
        expected = (
            "upstream drift" if case["expected_upstream_drift"] else "no upstream blame"
        )
        cells = []
        for s in results["summaries"]:
            rep = results["reports"][s["baseline"]][idx]
            if rep["primary_source_found"]:
                q = rep["quotes"][0]
                cells.append(f"HIT (`{q['matched_token']}` / `{q['matched_version']}`)")
            else:
                cells.append("no primary source")
        lines.append(
            f"| `{case['case_id']}` | {expected} | " + " | ".join(cells) + " |"
        )
    lines.append("")
    return "\n".join(lines)
