"""Offline unit tests for scripts/verifier_watch.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from openadapt.drift.exa_client import ExaClient, SpendLedger

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "verifier_watch", REPO_ROOT / "scripts" / "verifier_watch.py"
)
assert spec and spec.loader
vw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vw)


def test_verifier_watch_filters_to_primary_paper_urls(tmp_path: Path) -> None:
    def fake_transport(
        url: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "results": [
                {
                    "url": "https://arxiv.org/abs/2612.00001",
                    "title": "Evaluating GUI Agent Verifiers Under State Perturbation",
                    "text": "We audit desktop agent verifiers against cached-value loopholes.",
                },
                {
                    "url": "https://randomblog.example.com/ai-agents",
                    "title": "Unverified Blog Post",
                    "text": "Not a primary paper URL; must be filtered out.",
                },
            ],
            "costDollars": {"total": 0.005},
        }

    ledger = SpendLedger(path=tmp_path / "ledger.jsonl")
    client = ExaClient(
        api_key="test-key",
        ledger=ledger,
        cache_dir=tmp_path / "cache",
        transport=fake_transport,
    )
    data = vw.run_verifier_watch(web=True, exa_client=client)
    urls = [p["url"] for p in data["discovered_papers"]]
    assert urls == ["https://arxiv.org/abs/2612.00001"]
    md = vw.render_related_benchmarks_markdown(data)
    assert "arXiv:2610.09142" in md
    assert "https://arxiv.org/abs/2612.00001" in md
    assert "randomblog.example.com" not in md
