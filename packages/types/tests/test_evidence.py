"""The shared evidence matcher against its adversarial corpus.

``evidence_corpus.json`` holds repros of text on a screen counted as proof of
a write, plus true positives. Every verdict is pinned. The launcher and the
kernel carry byte-identical copies of the module; the last test fails when
they drift.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt_types import evidence
from openadapt_types.evidence import Verdict, match_field, phrase_affirmed

HERE = Path(__file__).resolve().parent
CORPUS = json.loads((HERE / "evidence_corpus.json").read_text(encoding="utf-8"))
CASES = CORPUS["cases"]
MONOREPO = HERE.parents[2]
VENDORED = (
    MONOREPO / "openadapt" / "_evidence.py",
    MONOREPO / "packages" / "kernel" / "src" / "openadapt_kernel" / "_evidence.py",
)


def run_case(case: dict) -> Verdict:
    if case["fn"] == "phrase_affirmed":
        return phrase_affirmed(case["before"], case["after"], case["phrase"])
    return match_field(
        case["expected"], case["observed"], label=case["label"], kind=case["kind"]
    )


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_corpus_verdict(case: dict) -> None:
    assert run_case(case).value == case["verdict"], case.get("note", "")


def test_corpus_has_the_required_repros_and_true_positives() -> None:
    ids = {c["id"] for c in CASES}
    for required in (
        "amount-inside-larger-total",
        "partial-date",
        "name-with-hyphenated-suffix",
        "mrn-on-worklist-with-other-mrn",
        "dose-prefix-of-larger-dose",
        "mrn-prefix-of-longer-mrn",
        "confirm-dialog-question",
        "future-tense",
        "previous-signature-in-both-frames",
        "negation-on-line-above",
    ):
        assert required in ids
    verdicts = [c["verdict"] for c in CASES]
    assert verdicts.count("match") >= 15
    assert len(ids) == len(CASES)
    assert set(verdicts) == {"match", "mismatch", "ambiguous"}


def test_only_match_passes() -> None:
    assert Verdict.MATCH.passes
    assert not Verdict.AMBIGUOUS.passes
    assert not Verdict.MISMATCH.passes
    assert Verdict("ambiguous") is Verdict.AMBIGUOUS


def test_evaluate_field_reports_its_basis() -> None:
    bound = evidence.evaluate_field("5", "Dose: 5 mg", label="Dose", kind="number")
    assert (bound.verdict, bound.basis, bound.bound_values) == (
        Verdict.MATCH,
        "label",
        ("5 mg",),
    )
    contained = evidence.evaluate_field("John Smith", "Seen: John Smith today")
    assert (contained.verdict, contained.basis) == (Verdict.AMBIGUOUS, "contained")
    assert evidence.evaluate_field("x", "y").basis == "absent"
    assert evidence.evaluate_field("MRN-1", "MRN-1").basis == "whole"


def test_a_label_absent_from_the_text_falls_back_to_the_whole_text() -> None:
    assert match_field("John Smith", "John Smith", label="Patient") is Verdict.MATCH
    assert match_field("John Smith", "Bob: John Smith x", label="Patient") is (
        Verdict.AMBIGUOUS
    )


def test_infer_kind_is_conservative() -> None:
    assert evidence.infer_kind("2026-11-29") == "date"
    assert evidence.infer_kind("Nov 29, 2026") == "date"
    assert evidence.infer_kind("$1,250.00") == "currency"
    assert evidence.infer_kind("1,250") == "number"
    assert evidence.infer_kind("007") == "code"
    assert evidence.infer_kind("MRN-104") == "code"
    assert evidence.infer_kind("20240117") == "number"  # never guessed a date
    assert evidence.infer_kind("John Smith") == "text"


def test_occurrences_locate_whole_tokens_only() -> None:
    assert evidence.occurrences("250", "Total $1,250.00 and 250 units") == 1
    assert evidence.occurrences("Smith", "Smith-Jones, Smith") == 1
    assert evidence.occurrences("2026-11-29", "on 2026-11-29.") == 1


def test_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError):
        match_field("1", "1", kind="fuzzy")  # type: ignore[arg-type]


def test_none_inputs_never_pass() -> None:
    assert match_field("x", None) is Verdict.MISMATCH  # type: ignore[arg-type]
    assert phrase_affirmed(None, None, "Saved") is Verdict.MISMATCH  # type: ignore[arg-type]
    assert phrase_affirmed("", "Saved", "") is Verdict.MISMATCH


def test_module_is_standard_library_only() -> None:
    source = Path(evidence.__file__).read_text(encoding="utf-8")
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
    }
    assert imports <= {
        "__future__",
        "re",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "typing",
    }


@pytest.mark.parametrize("copy", VENDORED, ids=["launcher", "kernel"])
def test_vendored_copies_are_byte_identical(copy: Path) -> None:
    if not copy.exists():
        pytest.skip("not running inside the OpenAdapt monorepo")
    canonical = Path(evidence.__file__).read_bytes()
    assert copy.read_bytes() == canonical, (
        f"{copy} drifted from openadapt_types/evidence.py; copy the canonical file over it"
    )
