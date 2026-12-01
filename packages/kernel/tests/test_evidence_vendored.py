"""The kernel's copy of the shared evidence matcher.

``openadapt_kernel._evidence`` is a byte-identical copy of
``openadapt_types/evidence.py`` (the kernel depends only on cryptography, so
it vendors the stdlib-only module instead of depending on openadapt-types and
pydantic). These tests run the shared adversarial corpus through the copy and
through ``token_boundary_check``, and fail when the copy drifts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from openadapt_kernel import _evidence
from openadapt_kernel.oracles import token_boundary_check

MONOREPO = Path(__file__).resolve().parents[3]
CANONICAL = MONOREPO / "packages" / "types" / "openadapt_types" / "evidence.py"
CORPUS_PATH = MONOREPO / "packages" / "types" / "tests" / "evidence_corpus.json"

if not CORPUS_PATH.exists():  # an sdist outside the monorepo
    pytest.skip("shared evidence corpus not available", allow_module_level=True)

CASES = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["cases"]
FIELD_CASES = [c for c in CASES if c["fn"] == "match_field"]


def test_vendored_copy_is_byte_identical() -> None:
    assert Path(_evidence.__file__).read_bytes() == CANONICAL.read_bytes(), (
        "copy packages/types/openadapt_types/evidence.py over openadapt_kernel/_evidence.py"
    )


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_corpus_through_the_vendored_copy(case: Dict[str, Any]) -> None:
    if case["fn"] == "phrase_affirmed":
        got = _evidence.phrase_affirmed(case["before"], case["after"], case["phrase"])
    else:
        got = _evidence.match_field(
            case["expected"], case["observed"], label=case["label"], kind=case["kind"]
        )
    assert got.value == case["verdict"]


@pytest.mark.parametrize(
    "case", [c for c in FIELD_CASES if c["label"]], ids=lambda c: c["id"]
)
def test_token_boundary_check_cites_only_corpus_matches(case: Dict[str, Any]) -> None:
    # The corpus label is the field key; the kernel guesses the kind.
    cited, missing = token_boundary_check({case["label"]: case["expected"]}, case["observed"])
    if not str(case["expected"]).strip():
        assert cited == [] and missing == []
        return
    if case["verdict"] != "match":
        assert cited == [] and missing == [case["label"]], case["id"]
