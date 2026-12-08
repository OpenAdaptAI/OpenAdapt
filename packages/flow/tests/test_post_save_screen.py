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


def _scope(
    level: str,
    checks,
    minimum: str = "same_screen",
    outcome: str = "VERIFIED",
    saves=None,
):
    """A run scope for saves ``s0``, ``s1``, ... with ``checks`` keyed to them."""

    keyed = (
        {f"s{i}": c for i, c in enumerate(checks)}
        if isinstance(checks, list)
        else checks
    )
    if saves is None:
        saves = [{"step_id": step, "checked_how": level} for step in keyed]
    readback = {"checked_how": level, "minimum": minimum, "saves": saves}
    return evidence_scope_for_run(
        readback, outcome, read_back_at=T, screen_checks=keyed
    )


def _saves(*levels: str) -> list:
    return [{"step_id": f"s{i}", "checked_how": lv} for i, lv in enumerate(levels)]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_run_scope_matches_the_shared_cases(case) -> None:
    scope = _scope(case["level"], [case["check"]])
    assert (scope["word"], scope.get("basis")) == (case["word"], case["basis"])
    level = CheckLevel.from_label(case["level"])
    assert scope["word"] == outcome_word(level, case["basis"])


def test_every_save_needs_its_own_complete_check() -> None:
    good = CASES[0]["check"]
    unread = next(c["check"] for c in CASES if c["name"] == "one_field_not_read")
    reopened = next(c["check"] for c in CASES if c["name"] == "complete_after_reopen")
    assert _scope("same_screen", [good, good])["word"] == "VERIFIED"
    mixed = _scope("same_screen", [good, unread])
    assert mixed["word"] == "RECORDED"
    assert "fields_not_read" in mixed["not_covered"]
    # No record at all: the tier alone earns nothing.
    assert _scope("same_screen", [])["word"] == "RECORDED"
    assert _scope("same_screen", {}, saves=_saves("same_screen"))["word"] == "RECORDED"
    # One check per save, bound by step_id.
    two = _saves("same_screen", "same_screen")
    assert _scope("same_screen", {"s0": good}, saves=two)["word"] == "RECORDED"
    assert (
        _scope("same_screen", {"s0": good, "s9": good}, saves=two)["word"] == "RECORDED"
    )
    # A check for a save that was not confirmed earns nothing.
    unchecked = _saves("same_screen", "unchecked")
    assert (
        _scope("same_screen", {"s0": good, "s1": good}, saves=unchecked)["word"]
        == "RECORDED"
    )
    # A repeated step_id earns nothing.
    repeated = [{"step_id": "s0", "checked_how": "same_screen"}] * 2
    assert _scope("same_screen", {"s0": good}, saves=repeated)["word"] == "RECORDED"
    # A report without its saves list earns nothing either.
    no_saves = evidence_scope_for_run(
        {"checked_how": "same_screen", "minimum": "same_screen"},
        "VERIFIED",
        read_back_at=T,
        screen_checks={"s0": good},
    )
    assert no_saves["word"] == "RECORDED"
    # The weakest save decides: a reopened save and a same-screen save earn
    # post_save_screen; a level 3 save needs no screen check.
    mixed_ok = _scope(
        "same_screen",
        {"s0": good, "s1": reopened},
        saves=_saves("same_screen", "reopened"),
    )
    assert (mixed_ok["word"], mixed_ok["basis"]) == ("VERIFIED", "post_save_screen")
    with_session = _scope(
        "same_screen", {"s0": good}, saves=_saves("same_screen", "separate_session")
    )
    assert (with_session["word"], with_session["basis"]) == (
        "VERIFIED",
        "post_save_screen",
    )
    # A save the report calls reopened needs a reopen check.
    assert (
        _scope("reopened", {"s0": good}, saves=_saves("reopened"))["word"] == "RECORDED"
    )
    assert screen_basis(CheckLevel.REOPENED, {"s0": reopened}, _saves("reopened")) == (
        "reopened_record"
    )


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


def test_checks_not_keyed_by_step_earn_nothing() -> None:
    readback = {
        "checked_how": "same_screen",
        "minimum": "same_screen",
        "saves": _saves("same_screen"),
    }
    scope = evidence_scope_for_run(
        readback, "VERIFIED", read_back_at=T, screen_checks=[CASES[0]["check"]]
    )
    assert scope["word"] == "RECORDED"
