"""The post-save screen check earns VERIFIED, with its evidence in the basis.

The baseline is what a careful person does after a save: the form closed, no
error is shown, and every value they meant to enter is on the screen. That
check is ``VERIFIED`` with basis ``post_save_screen``; stronger evidence is a
stronger basis on the same word. ``vectors/screen-check/cases.json`` is shared
with the Flow, kernel and launcher tests, so every path gives each check the
same word.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt_types.check_level import (
    LEGACY_WORDS,
    SCREEN_BASES,
    CheckLevel,
    ScreenCheck,
    outcome_word,
    post_save_screen_basis,
)
from openadapt_types.evidence_scope import (
    build_evidence_scope,
    evidence_scope_problem,
    legacy_word,
    predicate_evidence_scope_problem,
)

CASES = json.loads(
    (Path(__file__).parent / "vectors" / "screen-check" / "cases.json").read_text()
)["cases"]
T = "2026-11-30T12:00:00Z"
COMPLETE = ScreenCheck(2, 2, 2, left_edit_mode=True, error_shown=False)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_each_case_gets_its_word_and_basis(case) -> None:
    check = ScreenCheck.from_mapping(case["check"])
    basis = post_save_screen_basis(check)
    level = CheckLevel.from_label(case["level"])
    assert basis == case["basis"]
    assert outcome_word(level, basis) == case["word"]
    block = build_evidence_scope(
        level,
        basis=basis,
        read_back_at=T,
        screen_checks=[check] if basis else (),
    )
    assert (block["word"], block.get("basis")) == (case["word"], case["basis"])
    # Every receipt still lists what no read-back sees.
    assert block["not_covered"][:2] == ["server_side_async_effects", "outbound_effects"]


def test_a_banner_alone_never_qualifies() -> None:
    banner = ScreenCheck(
        1, 1, 1, left_edit_mode=True, error_shown=False, banner_only=True
    )
    assert not banner.complete
    assert post_save_screen_basis(banner) is None


def test_an_unread_field_says_so() -> None:
    check = ScreenCheck(3, 2, 2, left_edit_mode=True, error_shown=False)
    assert check.fields_not_read
    assert not ScreenCheck(
        3, 3, 2, left_edit_mode=True, error_shown=False
    ).fields_not_read


def test_only_the_predicate_hands_out_screen_bases() -> None:
    assert SCREEN_BASES == ("post_save_screen", "reopened_record")
    assert post_save_screen_basis(None) is None
    # A screen basis can't be claimed at another level.
    with pytest.raises(ValueError):
        outcome_word(CheckLevel.SEPARATE_SESSION, "post_save_screen")
    with pytest.raises(ValueError):
        outcome_word(CheckLevel.SAME_SCREEN, "reopened_record")


@pytest.mark.parametrize(
    ("level", "basis"),
    [
        (CheckLevel.SAME_SCREEN, "post_save_screen"),
        (CheckLevel.REOPENED, "reopened_record"),
        (CheckLevel.SEPARATE_SESSION, "separate_session"),
        (CheckLevel.SYSTEM_OF_RECORD, "system_api"),
    ],
)
def test_one_word_every_basis(level, basis) -> None:
    # Stronger evidence is a stronger basis on the same word.
    assert outcome_word(level, basis) == "VERIFIED"


def test_a_policy_floor_keeps_the_screen_check_from_verified() -> None:
    # A regulated policy requires a separate session or the system of record.
    regulated = CheckLevel.SEPARATE_SESSION
    assert (
        outcome_word(CheckLevel.SAME_SCREEN, "post_save_screen", minimum=regulated)
        == "RECORDED"
    )
    assert (
        outcome_word(CheckLevel.REOPENED, "reopened_record", minimum=regulated)
        == "RECORDED"
    )
    assert (
        outcome_word(CheckLevel.SEPARATE_SESSION, "separate_session", minimum=regulated)
        == "VERIFIED"
    )
    assert (
        outcome_word(CheckLevel.SYSTEM_OF_RECORD, "db_frame", minimum=regulated)
        == "VERIFIED"
    )


def test_shown_is_never_written() -> None:
    for level in CheckLevel:
        for confirmed in (True, False):
            assert outcome_word(level, None, confirmed=confirmed) != "SHOWN"


def test_an_older_shown_block_still_verifies_and_is_labelled() -> None:
    older = {
        "schema": "openadapt.evidence-scope/v1",
        "check_level": "same_screen",
        "word": "SHOWN",
        "wire": {"channel": "none", "protocols_parsed": []},
        "not_covered": [
            "server_side_async_effects",
            "outbound_effects",
            "read_back_time",
        ],
    }
    assert "SHOWN" in LEGACY_WORDS
    assert evidence_scope_problem(older) is None
    assert (
        predicate_evidence_scope_problem(
            {"outcome": "UNKNOWN", "evidence_scope": older}
        )
        is None
    )
    assert legacy_word(older) == "SHOWN"
    # SHOWN never meant VERIFIED and never names a basis.
    assert predicate_evidence_scope_problem(
        {"outcome": "VERIFIED", "evidence_scope": older}
    )
    assert (
        evidence_scope_problem(dict(older, basis="post_save_screen"))
        == "evidence_scope"
    )
    current = build_evidence_scope(
        CheckLevel.SAME_SCREEN,
        basis="post_save_screen",
        read_back_at=T,
        screen_checks=[COMPLETE],
    )
    assert legacy_word(current) is None


def test_a_screen_basis_is_never_named_without_its_record() -> None:
    with pytest.raises(ValueError):
        build_evidence_scope(
            CheckLevel.SAME_SCREEN, basis="post_save_screen", read_back_at=T
        )
    unread = ScreenCheck(2, 1, 1, left_edit_mode=True, error_shown=False)
    with pytest.raises(ValueError):
        build_evidence_scope(
            CheckLevel.SAME_SCREEN,
            basis="post_save_screen",
            read_back_at=T,
            screen_checks=[COMPLETE, unread],
        )


def test_a_screen_basis_with_unread_fields_does_not_validate() -> None:
    block = build_evidence_scope(
        CheckLevel.SAME_SCREEN,
        basis="post_save_screen",
        read_back_at=T,
        screen_checks=[COMPLETE],
    )
    assert evidence_scope_problem(block) is None
    contradicts = dict(block, not_covered=[*block["not_covered"], "fields_not_read"])
    assert evidence_scope_problem(contradicts) == "evidence_scope"
    unread_line = [{"check": "confirmed", "not_checked": ["field_values"]}]
    assert (
        predicate_evidence_scope_problem(
            {"outcome": "VERIFIED", "lines": unread_line, "evidence_scope": block}
        )
        == "evidence_scope_lines"
    )
    read_line = [{"check": "confirmed", "not_checked": []}]
    assert (
        predicate_evidence_scope_problem(
            {"outcome": "VERIFIED", "lines": read_line, "evidence_scope": block}
        )
        is None
    )
    # Every write the screen check covers must be confirmed.
    unchecked = [*read_line, {"check": "not_checked", "not_checked": ["uncertain"]}]
    assert (
        predicate_evidence_scope_problem(
            {"outcome": "VERIFIED", "lines": unchecked, "evidence_scope": block}
        )
        == "evidence_scope_lines"
    )
    # Even a RECORDED block may not name a screen basis and unread fields.
    recorded = dict(contradicts, word="RECORDED")
    assert evidence_scope_problem(recorded) == "evidence_scope"


_BASE = dict(
    fields_intended=1,
    fields_read=1,
    fields_matched=1,
    left_edit_mode=True,
    error_shown=False,
)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fields_read": True},
        {"fields_matched": True},
        {"fields_intended": -1},
        {"left_edit_mode": "yes"},
        {"error_shown": 0},
        {"reopened": "false"},
        {"banner_only": None},
    ],
)
def test_a_screen_check_refuses_values_that_are_not_counts_or_flags(kwargs) -> None:
    with pytest.raises(ValueError):
        ScreenCheck(**{**_BASE, **kwargs})
    assert ScreenCheck.from_mapping({**_BASE, **kwargs}) is None


def test_a_screen_check_mapping_with_other_keys_is_refused() -> None:
    assert ScreenCheck.from_mapping(_BASE) is not None
    assert ScreenCheck.from_mapping({**_BASE, "value": "Jane Doe"}) is None
