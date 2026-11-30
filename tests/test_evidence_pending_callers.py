"""Launcher callers that still count loose text as proof, on the shared corpus.

Each case is one ``packages/types/tests/evidence_corpus.json`` case whose
verdict is not ``match``; the caller must refuse it. Cases a caller passes
today are ``xfail(strict=True)`` naming the change that fixes it, so the fix
turns them into failures until the marker is deleted. The list is in
``packages/types/docs/evidence-migration.md``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt.simplex_transducer import SimplexTransducer

CORPUS = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "types"
        / "tests"
        / "evidence_corpus.json"
    ).read_text(encoding="utf-8")
)["cases"]
REFUSED_PHRASES = [
    c for c in CORPUS if c["fn"] == "phrase_affirmed" and c["verdict"] != "match"
]

FRAME_REASON = (
    "SimplexTransducer._evaluate_verification_frame accepts any status string "
    "not on its denylist; no fix yet (PR #2776 edits this file but leaves "
    "this check as it is)"
)
FRAME_PASSES_TODAY = {c["id"] for c in REFUSED_PHRASES}


class _Agent:
    def act(self, *args, **kwargs):  # pragma: no cover - never called
        return None


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            c,
            id=c["id"],
            marks=[pytest.mark.xfail(strict=True, reason=FRAME_REASON)]
            if c["id"] in FRAME_PASSES_TODAY
            else [],
        )
        for c in REFUSED_PHRASES
    ],
)
def test_verification_frame_status_refuses(case: dict) -> None:
    transducer = SimplexTransducer(agent=_Agent())
    verified, _, _ = transducer._evaluate_verification_frame({"status": case["after"]})
    assert verified is not True
