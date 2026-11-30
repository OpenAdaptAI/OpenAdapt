"""scripts/ci/review_verdict.evaluate (C1 C2 C3): the review-verdict check.

The results are the review comments on a pull request that changes a
protected path. The check passes only when the newest Grok or Codex review
approves the current head. An empty comment list, a dropped approval, a
blocking copy of an approval, a perturbed head, a heading nobody listed and a
merge-from-main probe that raises must all fail.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from tests.failopen.harness import Seed, SiteSpec, key, register

ROOT = Path(__file__).resolve().parents[5]
HEAD = "009f73ddc4665b2851c534aaa785f9a039c8a891"
OLD = "37a44504062797de54814efe4f83f482cd7a94c1"
PROTECTED = [{"filename": "packages/flow/openadapt_flow/runtime/replay/confirming.py"}]


def load_module(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(f"_vendored_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up in sys.modules while the class is made.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _comment(
    verdict: str, head: str, at: str, cid: int, reviewer: str = "Grok"
) -> dict:
    return {
        "id": cid,
        "html_url": f"https://example.invalid/{cid}",
        "created_at": at,
        "user": {"login": "abrichr"},
        "body": (
            f"## Independent adversarial review: {verdict}\n"
            f"From: {reviewer}\nReviewed-Head: {head}\n\nFindings."
        ),
    }


def _evidence(comments: list[dict], *, equivalent: tuple[str, ...] = ()) -> dict:
    # Like merge_currency, equivalence is a fact about a (reviewed, head) pair.
    return {
        "head": HEAD,
        "files": copy.deepcopy(PROTECTED),
        "comments": comments,
        "equivalent": [[old, HEAD] for old in equivalent],
    }


def review_verdict_spec(module: Any, id: str, kind: str) -> SiteSpec:
    config = module.load_config(json.loads(module.CONFIG_PATH.read_text()))
    patterns = module.protected_patterns(
        json.loads((module.ROOT / config.manifest_path).read_text())
    )

    def run(ev: Any) -> Any:
        ev = copy.deepcopy(ev)
        head = ev.get("head")
        raises = ev.get("probe_raises")

        def currency(reviewed: str) -> tuple[str, str]:
            if raises is not None:
                raise raises
            if reviewed == head:
                return module.SAME, "same"
            if [reviewed, head] in (ev.get("equivalent") or []):
                return module.EQUIVALENT, "clean merges from main"
            return module.STALE, "not the current head"

        return module.evaluate(
            head=head,
            files=ev.get("files") or [],
            files_complete=True,
            comments=ev.get("comments") or [],
            reviews=[],
            config=config,
            patterns=patterns,
            currency=currency,
        )

    def bad_item(item: Any) -> Any:
        bad = copy.deepcopy(item)
        bad["body"] = bad["body"].replace("review: APPROVE", "review: REQUEST CHANGES")
        return bad

    def probe_raise(ev: Any, exc: BaseException) -> Any:
        ev = copy.deepcopy(ev)
        ev["probe_raises"] = exc
        return ev

    return SiteSpec(
        id=id,
        classes="C1 C2 C3",
        target="scripts/ci/review_verdict.py:evaluate",
        kind=kind,
        run=run,
        is_pass=lambda out: out.passed,
        seeds=lambda: [
            Seed(
                _evidence([_comment("APPROVE", HEAD, "2026-11-29T22:00:00Z", 1)]),
                True,
                "approve at head",
            ),
            Seed(
                _evidence(
                    [_comment("APPROVE", OLD, "2026-11-29T22:00:00Z", 1)],
                    equivalent=(OLD,),
                ),
                True,
                "approve before clean merges from main",
            ),
            Seed(
                _evidence([_comment("APPROVE", OLD, "2026-11-29T22:00:00Z", 1)]),
                False,
                "stale approve",
            ),
            Seed(
                _evidence(
                    [
                        _comment("REQUEST CHANGES", HEAD, "2026-11-29T21:00:00Z", 1),
                        _comment("APPROVE", HEAD, "2026-11-29T22:00:00Z", 2, "Codex"),
                    ]
                ),
                False,
                "Grok's blocker at this head stands over Codex's approve",
            ),
            Seed(
                _evidence(
                    [
                        _comment(
                            "APPROVE if Richard OKs", HEAD, "2026-11-29T22:00:00Z", 1
                        )
                    ]
                ),
                False,
                "conditional approve",
            ),
        ],
        items=key("comments"),
        bad_item=bad_item,
        values=(key("head"),),
        probe_raise=probe_raise,
    )


register(
    review_verdict_spec(
        load_module(ROOT / "scripts/ci/review_verdict.py"),
        "review_verdict.evaluate",
        "site",
    )
)
