"""Flow callers that still count loose text as proof, run on the shared corpus.

Each case below is one ``packages/types/tests/evidence_corpus.json`` case
whose verdict is not ``match``. The caller must refuse it. Cases a caller
passes today are ``xfail(strict=True)`` with the change that fixes it: when
the fix lands the case passes, the strict marker turns that into a failure,
and whoever lands the fix deletes the marker. The list is in
``packages/types/docs/evidence-migration.md``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from openadapt_flow.guard import check_identity
from openadapt_flow.runtime import worklist_copilot

CORPUS = json.loads(
    (
        Path(__file__).resolve().parents[2] / "types" / "tests" / "evidence_corpus.json"
    ).read_text(encoding="utf-8")
)["cases"]
REFUSED_FIELDS = [
    c
    for c in CORPUS
    if c["fn"] == "match_field" and c["verdict"] != "match" and c["expected"]
]
REFUSED_PHRASES = [
    c for c in CORPUS if c["fn"] == "phrase_affirmed" and c["verdict"] != "match"
]

GUARD_REASON = (
    "guard.check_identity ends a token at - , . / and finds values anywhere on "
    "the screen; fixed by the field-bound identity guard change "
    "(branch claude/gallant-williams-db2f9a)"
)
GUARD_PASSES_TODAY = {
    "amount-inside-larger-total",
    "amount-inside-larger-total-labelled",
    "partial-date",
    "partial-date-on-page",
    "name-with-hyphenated-suffix",
    "name-with-hyphenated-suffix-unlabelled",
    "mrn-on-worklist-with-other-mrn",
    "mrn-on-worklist-unlabelled",
    "negative-balance",
    "accounting-negative",
    "one-label-two-values",
    "one-label-two-names",
    "two-numbers-in-one-field",
    "name-inside-page-text",
    "name-with-suffix-word",
    "hour-of-a-time",
    "local-part-of-email",
    "short-code-in-prose",
    "label-bound-to-another-value",
}

WORKLIST_REASON = (
    "worklist_copilot._contains_affirmed_phrase ignores questions, modal and "
    "future forms, control labels and text already on the draft frame; "
    "PR #2778 fixes the pixel commit observer"
)
WORKLIST_PASSES_TODAY = {
    "confirm-dialog-question",
    "future-tense",
    "previous-signature-in-both-frames",
    "to-be-signed",
    "toast-with-ok-button",
    "menu-item-in-both-frames",
}


def _params(cases: list[dict], failing: set[str], reason: str) -> list:
    return [
        pytest.param(
            c,
            id=c["id"],
            marks=[pytest.mark.xfail(strict=True, reason=reason)]
            if c["id"] in failing
            else [],
        )
        for c in cases
    ]


@pytest.mark.parametrize(
    "case", _params(REFUSED_FIELDS, GUARD_PASSES_TODAY, GUARD_REASON)
)
def test_guard_check_identity_refuses(case: dict) -> None:
    verdict, _ = check_identity(
        {case["label"] or "value": case["expected"]}, case["observed"]
    )
    assert verdict != "verified"


def _tokens(text: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", text.casefold())


@pytest.mark.parametrize(
    "case", _params(REFUSED_PHRASES, WORKLIST_PASSES_TODAY, WORKLIST_REASON)
)
def test_worklist_affirmed_phrase_refuses(case: dict) -> None:
    # The helper sees only the new frame's tokens; the caller compares frames.
    assert not worklist_copilot._contains_affirmed_phrase(
        _tokens(case["after"]), tuple(_tokens(case["phrase"]))
    )
