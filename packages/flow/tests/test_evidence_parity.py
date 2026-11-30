"""Flow's read-back matcher against the shared evidence corpus.

``openadapt_types.evidence`` is the strict matcher every verifier shares; its
semantics come from :func:`openadapt_flow.runtime.effects.readback_values.compare_value`.
This module runs the shared adversarial corpus through ``compare_value`` and
checks that Flow never passes a case the shared module refuses. The cases where
the two disagree are listed here and in
``packages/types/docs/evidence-migration.md``; a new disagreement fails.
It also holds Hypothesis properties of the shared module.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from openadapt_types import evidence
from openadapt_types.evidence import Verdict, match_field, phrase_affirmed

from openadapt_flow.runtime.effects.readback_values import compare_value

CORPUS_PATH = (
    Path(__file__).resolve().parents[2] / "types" / "tests" / "evidence_corpus.json"
)
if not CORPUS_PATH.exists():  # an sdist outside the monorepo
    pytest.skip("shared evidence corpus not available", allow_module_level=True)
CASES = [
    c
    for c in json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["cases"]
    if c["fn"] == "match_field"
]

#: Flow passes, the shared module refuses. Each is a Flow follow-up, listed in
#: packages/types/docs/evidence-migration.md.
FLOW_LOOSER = {
    "two-numbers-in-one-field": "compare_label_bound_value compares only the "
    "first token of a value of three characters or fewer, so 'Dose: 5 mg then "
    "10 mg' passes 5",
    "bound-dose-not-saved": "the same first-token rule passes 'Dose: 5 mg was "
    "not saved' for 5",
    "bound-dose-rejected": "the same first-token rule passes 'Dose: 5 mg "
    "(rejected)' for 5",
    "label-after-previous": "Flow's label extraction binds a label after a "
    "modifier word ('Previous Patient ID:')",
    "label-after-former": "Flow binds 'Name' in 'Former Name:'",
    "label-after-previous-name": "Flow binds 'Name' in 'Previous Name:'",
    "label-after-error": "Flow binds 'Claim ID' in 'Error: Claim ID:'",
    "label-after-error-dash": "Flow binds 'Claim ID' in 'Error - Claim ID:'",
    **dict.fromkeys(
        (
            "label-after-another-field",
            "modifier-after-field-mrn",
            "modifier-after-field-claim",
            "modifier-after-field-name",
            "mother-name-after-field",
            "status-before-label",
            "modifier-two-spaces",
            "modifier-cell-pipe",
            "modifier-cell-tab",
            "modifier-cell-semicolon",
            "heading-two-spaces",
            "heading-cell-pipe",
        ),
        "Flow binds a label after other words in its field or in the cell "
        "before it ('Name: Jane Doe Previous MRN:', 'Previous | MRN:')",
    ),
}

#: The shared module passes, Flow refuses (Flow is stricter here).
SHARED_LOOSER = {
    "labelled-name-then-next-label": "Flow's label extraction runs to the end of "
    "the line, so a second label on it makes a mismatch",
    "json-second-key": "Flow's label extraction doesn't read a quoted JSON key",
    "labelled-total-by-value": "Flow's label extraction stops at the thousands comma",
    "labelled-currency": "Flow's label extraction stops at the thousands comma",
    "labelled-month-name-date": "Flow's label extraction stops at the comma",
    "accounting-negative-match": "Flow's number kind needs a plain number",
    "same-date-string-reads-two-ways": "Flow calls the same date string ambiguous "
    "when it reads two ways",
}


def _flow_kind(case: dict) -> str:
    kind = case["kind"]
    if kind == "auto":
        kind = evidence.infer_kind(case["expected"])
    return "text" if kind == "name" else kind


def _flow(case: dict) -> str:
    return compare_value(
        case["observed"],
        case["expected"],
        kind=_flow_kind(case),  # type: ignore[arg-type]
        source="structure",
        exact=False,
        label=case["label"],
    )


def _shared(case: dict) -> Verdict:
    return match_field(
        case["expected"], case["observed"], label=case["label"], kind=case["kind"]
    )


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_flow_never_passes_what_the_shared_module_refuses(case: dict) -> None:
    flow, shared = _flow(case), _shared(case)
    if flow == "match" and shared is not Verdict.MATCH:
        assert case["id"] in FLOW_LOOSER, (
            f"Flow passes {case['id']!r}, the shared module says {shared.value}"
        )
    if case["verdict"] != "match" and case["id"] not in FLOW_LOOSER:
        assert flow != "match"


def test_the_listed_disagreements_are_exactly_the_real_ones() -> None:
    looser = {c["id"] for c in CASES if _flow(c) == "match" and not _shared(c).passes}
    stricter = {c["id"] for c in CASES if _flow(c) != "match" and _shared(c).passes}
    assert looser == set(FLOW_LOOSER)
    assert stricter == set(SHARED_LOOSER)


# --- properties of the shared module -----------------------------------------

_word = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=8)
_code = st.from_regex(r"[A-Z]{2,4}-[0-9]{1,5}", fullmatch=True)


@settings(max_examples=200, deadline=None)
@given(st.integers(0, 10**7), st.integers(0, 10**7))
def test_labelled_numbers_match_only_by_value(x: int, y: int) -> None:
    verdict = match_field(str(x), f"Amount: ${y:,}.00", label="Amount", kind="number")
    assert verdict.passes is (x == y)


@settings(max_examples=200, deadline=None)
@given(st.integers(1, 999), st.integers(1, 9999))
def test_a_number_is_never_found_inside_a_larger_number(x: int, high: int) -> None:
    bigger = int(f"{high}{x:03d}")  # x is the low three digits of a larger number
    for text in (f"Total ${bigger:,}.00", f"Total: {bigger}", f"Ref {bigger}"):
        assert match_field(str(x), text).value == "mismatch", text


@settings(max_examples=200, deadline=None)
@given(_code, st.sampled_from("-./,"), st.text(alphabet="AZ09", min_size=1, max_size=4))
def test_joining_punctuation_never_ends_a_token(
    value: str, joiner: str, tail: str
) -> None:
    joined = f"{value}{joiner}{tail}"
    assert match_field(value, joined).value == "mismatch"
    assert match_field(value, f"ID: {joined}", label="ID").value == "mismatch"


@settings(max_examples=200, deadline=None)
@given(_code, _word, _word)
def test_a_value_found_in_longer_text_is_never_proof(
    value: str, before: str, after: str
) -> None:
    assert match_field(value, f"{before} {value} {after}") is Verdict.AMBIGUOUS


@settings(max_examples=200, deadline=None)
@given(_word, _code, _code)
def test_one_label_two_values_is_ambiguous(label: str, a: str, b: str) -> None:
    text = f"{label}: {a}\n{label}: {b}"
    verdict = match_field(a, text, label=label, kind="code")
    assert verdict is (Verdict.MATCH if a.lower() == b.lower() else Verdict.AMBIGUOUS)


@settings(max_examples=200, deadline=None)
@given(_word, _word)
def test_a_phrase_already_on_screen_is_never_affirmed(phrase: str, extra: str) -> None:
    before = f"{extra} {phrase}"
    assert not phrase_affirmed(before, f"{before}\n{phrase}", phrase).passes


@settings(max_examples=300, deadline=None)
@given(
    st.text(alphabet="aB1-. ", max_size=8),
    st.text(alphabet="aB1-. ", max_size=8),
    st.sampled_from(["text", "code"]),
)
def test_whole_field_flow_match_implies_shared_match(
    observed: str, expected: str, kind: str
) -> None:
    flow = compare_value(observed, expected, kind=kind, source="structure", exact=True)  # type: ignore[arg-type]
    if flow == "match":
        assert match_field(expected, observed, kind=kind) is Verdict.MATCH  # type: ignore[arg-type]
