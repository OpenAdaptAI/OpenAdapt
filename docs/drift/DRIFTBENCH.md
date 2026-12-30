# OpenAdapt DriftBench & `openadapt drift`

`openadapt drift` is an offline/maintainer tool for diagnosing upstream dependency breakages and verifying local regressions across versions.

## Production Boundary & Privacy Guardrails

1. **Zero Exa imports in runtime packages:** Nothing under `packages/` (`openadapt-flow`, `openadapt-types`, `openadapt-capture`, `openadapt-agent`, `openadapt-verify`) imports Exa or `openadapt.drift`. Enforced by `tests/test_no_exa_in_packages.py`.
2. **Zero base-install weight increase:** The Exa adapter uses only Python's standard library (`urllib.request`, `json`, `hashlib`). No new dependencies are added to `pyproject.toml`.
3. **Allowlist-only outbound queries:** `openadapt.drift.sanitizer` allows only public package/app names, version strings, and short symbol tokens. Emails, file paths, secrets, raw logs, and PHI-like patterns are rejected before any request leaves the machine.
4. **Quote-or-nothing verification:** A retrieved page is accepted only if both a required technical token (for example `exclude_if`) and the relevant version string (for example `2.12`) appear verbatim in the retrieved page text. OpenAdapt's own repositories are excluded. If no page passes, `openadapt drift` reports `no_primary_source_found` instead of guessing.
5. **Spend caps & local caching:** Every Exa call is logged to `~/.openadapt/exa_spend_ledger.jsonl`, checked against daily (default `$5.00`) and sprint/total (default `$15.00`) caps, and cached locally on disk by payload digest.

## Curated 5-Case Benchmark

| Case ID | Type | Package & Versions | OpenAdapt Reference |
|---|---|---|---|
| `pydantic-2.12-contract-digest` | Upstream drift | `pydantic` `2.11.2 -> 2.12.5` | Commit `5d795e7a` (`ParamSpec` `exclude_if` digest regression) |
| `calc-verifier-audit-control` | Internal verifier control | `libreoffice` `24.2.7 -> 24.2.7` | `commons/CALC_VERIFIER_AUDIT.md` (PR #3015 / #3044; must NOT blame LibreOffice) |
| `onnxruntime-1.24-wheel-drop` | Upstream drift | `onnxruntime` `1.23.2 -> 1.24.3` | `pyproject.toml` & `CHANGELOG.md` v1.28.0 (`#2908`, `cp310` / `x86_64` wheel drop) |
| `opencv-python-4.13-macos14` | Upstream drift | `opencv-python` `4.12.0.88 -> 4.13.0.90` | `pyproject.toml` & `CHANGELOG.md` v1.28.0 (macOS 14 wheel floor) |
| `local-fixture-negative-control` | Negative control | `pydantic` `2.12.5 -> 2.12.5` | Unchanged deps + stale local fixture hash (must NOT blame upstream) |

## Quickstart

```bash
# Load EXA_API_KEY (optional; offline list/verify/spend work without it)
source ~/.config/openadapt/exa.env

# List all 5 DriftBench cases
openadapt drift list

# Verify the Pydantic 2.11.2 vs 2.12.5 contract digest fix locally (offline after uv wheel cache)
openadapt drift verify --case pydantic-2.12-contract-digest

# Diagnose with standard Exa Auto Search + /contents (default; Snapshot is opt-in via --snapshot-as-of)
openadapt drift diagnose --case pydantic-2.12-contract-digest --web

# Compare Exa vs. free GitHub Releases + PyPI APIs vs. Combined
openadapt drift bench --web --out docs/drift/DRIFTBENCH_RESULTS.md

# Inspect local Exa spend ledger
openadapt drift spend
```

## Baseline Comparison

Run `openadapt drift bench --web` to regenerate live metrics across:
- `exa`: Exa Auto/Deep `/search` + `/contents` (with optional `snapshotAsOf` fallback)
- `github-pypi`: Free GitHub Releases API + PyPI JSON API (`$0.00`)
- `combined`: Both sources ranked through the same quote-or-nothing verifier

Metrics reported honestly (both hits and misses):
- **Hit@3** on the 3 real upstream drift cases
- **Wrong-version rate** on top-3 citations
- **False-upstream-attribution rate** on the 2 negative/internal controls (target `0.0%`)
- **USD per incident** from the local JSONL spend ledger
