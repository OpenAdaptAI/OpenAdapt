"""The launcher's copy of the shared evidence matcher.

``openadapt/_evidence.py`` is a byte-identical copy of
``packages/types/openadapt_types/evidence.py``. The launcher installs
openadapt-types from PyPI, and only below Python 3.13, so it carries the
stdlib-only module itself. These tests fail when the copy drifts, and run the
shared corpus through it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt import _evidence

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "packages" / "types" / "openadapt_types" / "evidence.py"
CORPUS_PATH = ROOT / "packages" / "types" / "tests" / "evidence_corpus.json"

if not CORPUS_PATH.exists():  # an sdist outside the monorepo
    pytest.skip("shared evidence corpus not available", allow_module_level=True)

CASES = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["cases"]


def test_vendored_copy_is_byte_identical() -> None:
    assert Path(_evidence.__file__).read_bytes() == CANONICAL.read_bytes(), (
        "copy packages/types/openadapt_types/evidence.py over openadapt/_evidence.py"
    )


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_corpus_through_the_launcher_copy(case: dict) -> None:
    if case["fn"] == "phrase_affirmed":
        got = _evidence.phrase_affirmed(case["before"], case["after"], case["phrase"])
    else:
        got = _evidence.match_field(
            case["expected"], case["observed"], label=case["label"], kind=case["kind"]
        )
    assert got.value == case["verdict"]
