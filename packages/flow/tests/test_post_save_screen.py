"""The post-save screen check on Flow's paths.

A level 1 or 2 run earns ``post_save_screen`` (or ``reopened_record``) only
from a complete screen check per save, never from its tier. The execution
profile's floor decides whether that counts: ``Standard`` accepts it,
``Regulated`` requires a separate session or the system of record. The cases
are shared with the types, kernel and launcher tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openadapt_types.check_level import CheckLevel, outcome_word

from openadapt_flow.evidence_basis import evidence_scope_for_run, screen_basis
from openadapt_flow.execution_profiles import ExecutionProfile, verified_tier_floor
from openadapt_flow.verification import VerificationTier

CASES = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "types"
        / "tests"
        / "vectors"
        / "screen-check"
        / "cases.json"
    ).read_text()
)["cases"]
T = "2026-11-30T12:00:00Z"


def _floor(profile: ExecutionProfile) -> str:
    return VerificationTier(int(verified_tier_floor(None, profile))).check_level.label


def _scope(level: str, checks, minimum: str = "same_screen", outcome: str = "VERIFIED"):
    readback = {"checked_how": level, "minimum": minimum}
    return evidence_scope_for_run(
        readback, outcome, read_back_at=T, screen_checks=checks
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_run_scope_matches_the_shared_cases(case) -> None:
    scope = _scope(case["level"], [case["check"]])
    assert (scope["word"], scope.get("basis")) == (case["word"], case["basis"])
    level = CheckLevel.from_label(case["level"])
    assert scope["word"] == outcome_word(level, case["basis"])


def test_every_save_needs_a_complete_check() -> None:
    good = CASES[0]["check"]
    unread = next(c["check"] for c in CASES if c["name"] == "one_field_not_read")
    assert _scope("same_screen", [good, good])["word"] == "VERIFIED"
    mixed = _scope("same_screen", [good, unread])
    assert mixed["word"] == "RECORDED"
    assert "fields_not_read" in mixed["not_covered"]
    # No record at all: the tier alone earns nothing.
    assert _scope("same_screen", [])["word"] == "RECORDED"
    # A reopen check can't stand in for a same-screen level, or the reverse.
    reopened = next(c["check"] for c in CASES if c["name"] == "complete_after_reopen")
    assert screen_basis(CheckLevel.SAME_SCREEN, [reopened]) is None
    assert screen_basis(CheckLevel.REOPENED, [good]) is None


def test_a_run_that_did_not_verify_names_no_basis() -> None:
    scope = _scope("same_screen", [CASES[0]["check"]], outcome="COMPLETED_UNVERIFIED")
    assert scope["word"] == "RECORDED" and "basis" not in scope


def test_standard_accepts_the_screen_check_and_regulated_does_not() -> None:
    complete = [CASES[0]["check"]]
    standard = _floor(ExecutionProfile.STANDARD)
    regulated = _floor(ExecutionProfile.REGULATED)
    assert standard == "same_screen"
    assert regulated == "separate_session"
    assert _scope("same_screen", complete, minimum=standard)["word"] == "VERIFIED"
    assert _scope("same_screen", complete, minimum=regulated)["word"] == "RECORDED"
    # Under Regulated, a separate-session read still verifies.
    stronger = _scope("separate_session", [], minimum=regulated)
    assert (stronger["word"], stronger["basis"]) == ("VERIFIED", "separate_session")
