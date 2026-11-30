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

CORPUS_PATH = (
    Path(__file__).resolve().parents[2] / "types" / "tests" / "evidence_corpus.json"
)
if not CORPUS_PATH.exists():  # an sdist outside the monorepo
    pytest.skip("shared evidence corpus not available", allow_module_level=True)
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["cases"]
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
    "(branch claude/gallant-williams-db2f9a, no PR yet)"
)
GUARD_STILL_LOOSE_REASON = (
    "guard.check_identity accepts a value found in longer text; the "
    "field-bound identity guard change (branch claude/gallant-williams-db2f9a) "
    "still passes this case, so no fix yet"
)
#: check_identity passes these today; the guard branch refuses them.
GUARD_FIXED_ON_BRANCH = {
    "accounting-negative",
    "amount-inside-larger-total",
    "amount-inside-larger-total-labelled",
    "hour-of-a-time",
    "label-bound-to-another-value",
    "local-part-of-email",
    "mrn-on-worklist-unlabelled",
    "mrn-on-worklist-with-other-mrn",
    "name-with-hyphenated-suffix",
    "name-with-hyphenated-suffix-unlabelled",
    "negative-balance",
    "one-label-two-names",
    "one-label-two-values",
    "partial-date",
    "partial-date-on-page",
}
#: check_identity passes these today, and the guard branch passes them too.
GUARD_STILL_LOOSE = {
    "code-then-second-code",
    "mrn-then-second-mrn",
    "name-inside-page-text",
    "name-with-suffix-word",
    "short-code-in-prose",
    "two-numbers-in-one-field",
}

WORKLIST_REASON = (
    "worklist_copilot._contains_affirmed_phrase ignores questions, modal, "
    "future and conditional forms, control labels and text already on the "
    "draft frame; no fix yet (PR #2778 changes the pixel observer around it, "
    "not this helper)"
)
WORKLIST_PASSES_TODAY = {
    "can-be-signed",
    "conditional-if",
    "conditional-once",
    "confirm-dialog-question",
    "future-tense",
    "menu-item-in-both-frames",
    "must-be-signed",
    "previous-signature-in-both-frames",
    "to-be-signed",
    "toast-with-ok-button",
}


def _params(cases: list[dict], failing: dict[str, str]) -> list:
    """One param per case; a case the caller passes today is a strict xfail."""
    return [
        pytest.param(
            c,
            id=c["id"],
            marks=[pytest.mark.xfail(strict=True, reason=failing[c["id"]])]
            if c["id"] in failing
            else [],
        )
        for c in cases
    ]


@pytest.mark.parametrize(
    "case",
    _params(
        REFUSED_FIELDS,
        {
            **dict.fromkeys(GUARD_FIXED_ON_BRANCH, GUARD_REASON),
            **dict.fromkeys(GUARD_STILL_LOOSE, GUARD_STILL_LOOSE_REASON),
        },
    ),
)
def test_guard_check_identity_refuses(case: dict) -> None:
    verdict, _ = check_identity(
        {case["label"] or "value": case["expected"]}, case["observed"]
    )
    assert verdict != "verified"


def _tokens(text: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", text.casefold())


@pytest.mark.parametrize(
    "case",
    _params(REFUSED_PHRASES, dict.fromkeys(WORKLIST_PASSES_TODAY, WORKLIST_REASON)),
)
def test_worklist_affirmed_phrase_refuses(case: dict) -> None:
    # The helper sees only the new frame's tokens; the caller compares frames.
    assert not worklist_copilot._contains_affirmed_phrase(
        _tokens(case["after"]), tuple(_tokens(case["phrase"]))
    )
