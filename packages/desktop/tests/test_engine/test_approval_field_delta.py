"""The E2 field-delta check and the opt-in approval evidence block.

Desktop's check compares two reads of a record with the values an item meant
to change. It can only send an item to a person. All values are made up.
"""

from __future__ import annotations

import json

import pytest

from openadapt_desktop.approval_mode import (
    APPROVAL_EVIDENCE_SCHEMA,
    FIELD_DELTA_DETAILS,
    UNCONFIRMED_REASONS,
    approval_evidence,
    blockers,
    confirm_no_person,
    field_delta_check,
    item_approval,
    saved_without_person,
)
from openadapt_desktop.work_items import DONE, DONE_CHECKED, OPEN, status_after_run
from tests.test_engine.test_approval_mode import no_person_block

BEFORE = {"plan": "Standard", "start": "2026-01-01", "notes": "", "tier": "2"}
INTENDED = {"plan": "Premium", "notes": "renewed"}
AFTER = {**BEFORE, **INTENDED}
SWITCH = {
    "state": "on",
    "switch_id": "sw-1",
    "evidence": {"record_sha256": "sha256:" + "e" * 64},
}


def _detail(**reads) -> str:
    result = field_delta_check(
        before=reads.get("before", BEFORE),
        after=reads.get("after", AFTER),
        intended=reads.get("intended", INTENDED),
    )
    assert result["detail"] in FIELD_DELTA_DETAILS
    assert result["passed"] is (result["detail"] == "ok")
    assert result["code"] == "field_delta"
    return result["detail"]


def test_exactly_the_intended_fields_changed_passes() -> None:
    result = field_delta_check(before=BEFORE, after=AFTER, intended=INTENDED)
    assert result["passed"] is True
    assert result["detail"] == "ok"
    assert result["fields_intended"] == 2
    assert result["fields_changed"] == 2
    assert result["unintended_changes"] == 0


def test_a_value_that_was_already_there_proves_nothing() -> None:
    # The record already read "Premium": a save that did nothing would read
    # back the same, so the read-back can't confirm the update.
    already = {**BEFORE, "plan": "Premium"}
    assert _detail(before=already) == "value_already_present"
    assert _detail(before=AFTER, after=AFTER) == "value_already_present"


def test_a_value_that_did_not_land_fails() -> None:
    assert _detail(after=BEFORE) == "value_not_written"
    assert _detail(after={**AFTER, "plan": "premium"}) == "value_not_written"
    assert _detail(after={**AFTER, "notes": "renewed "}) == "value_not_written"


@pytest.mark.parametrize(
    "after",
    [
        {**AFTER, "tier": "3"},
        {**AFTER, "start": "2026-02-01"},
        {**AFTER, "new_flag": "yes"},
        {k: v for k, v in AFTER.items() if k != "tier"},
    ],
)
def test_any_other_field_that_changed_appeared_or_vanished_fails(after) -> None:
    result = field_delta_check(before=BEFORE, after=after, intended=INTENDED)
    assert result["detail"] == "other_field_changed"
    assert result["unintended_changes"] == 1
    assert result["passed"] is False


def test_a_missing_observation_is_never_a_pass() -> None:
    assert _detail(before=None) == "before_not_observed"
    assert _detail(after=None) == "after_not_observed"
    assert _detail(before="Standard") == "before_not_observed"
    assert _detail(after=[("plan", "Premium")]) == "after_not_observed"
    # A read holding something other than text was not a read of text.
    assert _detail(before={**BEFORE, "plan": None}) == "before_not_observed"
    assert _detail(after={**AFTER, "tier": 2}) == "after_not_observed"
    # An intended field neither read names was not observed.
    no_notes = {k: v for k, v in BEFORE.items() if k != "notes"}
    assert _detail(before=no_notes) == "field_not_observed"
    assert _detail(after={k: v for k, v in AFTER.items() if k != "plan"}) == (
        "field_not_observed"
    )
    assert _detail(intended={}) == "no_intended_fields"
    assert _detail(intended=None) == "no_intended_fields"
    assert _detail(intended={"plan": 5}) == "no_intended_fields"


def test_the_result_holds_no_field_name_or_value() -> None:
    before = {"Member name": "Ada Lovelace", "Policy": "POL-448812"}
    intended = {"Policy": "POL-990011"}
    for after in ({**before, **intended}, before, {**before, "Policy": "x", "Z": "q"}):
        text = json.dumps(
            field_delta_check(before=before, after=after, intended=intended)
        )
        for private in ("Ada", "Lovelace", "POL-", "Member", "Policy"):
            assert private not in text


def _confirmed(field_delta=None, **changes):
    approval = item_approval(no_person_block())
    options = {
        "consistent_tx": "VERIFIED",
        "local_switch": SWITCH,
        "retry_or_repeat": False,
        "caller_configuration": False,
    }
    options.update(changes)
    if field_delta is not None:
        options["field_delta"] = field_delta
    return confirm_no_person(approval, **options)


def test_without_a_field_delta_result_nothing_changes() -> None:
    confirmed = _confirmed()
    assert confirmed == item_approval(no_person_block())
    assert saved_without_person(confirmed, "VERIFIED") is True
    assert status_after_run(DONE_CHECKED, confirmed, "VERIFIED") == DONE


def test_a_passing_field_delta_keeps_flows_decision() -> None:
    passing = field_delta_check(before=BEFORE, after=AFTER, intended=INTENDED)
    confirmed = _confirmed(passing)
    assert confirmed["decision"] == "no_person"
    assert saved_without_person(confirmed, "VERIFIED") is True


@pytest.mark.parametrize(
    "reads",
    [
        {"before": {**BEFORE, "plan": "Premium"}},
        {"after": BEFORE},
        {"after": {**AFTER, "tier": "3"}},
        {"before": None},
        {"after": None},
    ],
)
def test_a_failing_field_delta_sends_the_item_to_a_person(reads) -> None:
    failing = field_delta_check(
        before=reads.get("before", BEFORE),
        after=reads.get("after", AFTER),
        intended=INTENDED,
    )
    confirmed = _confirmed(failing)
    assert "field_delta_failed" in UNCONFIRMED_REASONS
    assert confirmed["unconfirmed"] == "field_delta_failed"
    assert confirmed["decision"] == "unverified"
    assert confirmed["needs_person"] is True
    assert saved_without_person(confirmed, "VERIFIED") is False
    assert status_after_run(DONE_CHECKED, confirmed, "VERIFIED") == OPEN


def test_a_field_delta_result_can_never_upgrade_an_item() -> None:
    passing = field_delta_check(before=BEFORE, after=AFTER, intended=INTENDED)
    # Every other reason to send the item to a person still wins.
    assert _confirmed(passing, consistent_tx=None)["unconfirmed"] == "not_verified"
    assert _confirmed(passing, retry_or_repeat=True)["unconfirmed"] == "retry_or_repeat"
    assert _confirmed(passing, local_switch=None)["unconfirmed"] == "switch_not_on_here"
    # A forged or malformed result is not a pass.
    for forged in ({}, {"passed": "yes"}, {"passed": 1}, {"detail": "ok"}):
        assert _confirmed(forged)["unconfirmed"] == "field_delta_failed"
    # A block that isn't no_person is returned as it was.
    declined = dict(item_approval(no_person_block()), decision="approved")
    assert (
        confirm_no_person(
            declined,
            consistent_tx="VERIFIED",
            local_switch=SWITCH,
            retry_or_repeat=False,
            caller_configuration=False,
            field_delta=passing,
        )
        == declined
    )


def test_the_check_does_not_make_the_switch_usable_here() -> None:
    # The field-delta helper exists; the switch still can't take effect.
    assert blockers(flow_has_switch=True)


def test_approval_evidence_is_none_without_a_gate() -> None:
    assert approval_evidence(None, consistent_tx="VERIFIED") is None


def test_approval_evidence_for_an_item_saved_without_a_person() -> None:
    passing = field_delta_check(before=BEFORE, after=AFTER, intended=INTENDED)
    block = approval_evidence(
        _confirmed(passing), consistent_tx="VERIFIED", field_delta=passing
    )
    assert block["schema"] == APPROVAL_EVIDENCE_SCHEMA
    assert block["decision"] == "no_person"
    assert block["saved_without_person"] is True
    assert block["needs_person"] is False
    assert block["transaction_outcome"] == "VERIFIED"
    assert block["switch_id"] == "sw-1"
    assert block["post_checks"] == {"verified": True, "whole_run_clean": True}
    assert block["field_delta"]["passed"] is True
    assert block["field_delta"]["detail"] == "ok"
    assert block["approver_count"] == 0
    json.dumps(block)

    # Without a field-delta result the block says so and still reports the item.
    plain = approval_evidence(_confirmed(), consistent_tx="VERIFIED")
    assert plain["field_delta"] is None
    assert plain["saved_without_person"] is True


def test_approval_evidence_never_claims_more_than_the_checks_show() -> None:
    failing = field_delta_check(before=BEFORE, after=BEFORE, intended=INTENDED)
    downgraded = approval_evidence(
        _confirmed(failing), consistent_tx="VERIFIED", field_delta=failing
    )
    assert downgraded["saved_without_person"] is False
    assert downgraded["needs_person"] is True
    assert downgraded["unconfirmed"] == "field_delta_failed"
    assert downgraded["field_delta"]["detail"] == "value_not_written"

    # A caller that skipped confirm_no_person still can't get a clean block
    # out of a failed check, a missing transaction outcome or a forged result.
    raw = item_approval(no_person_block())
    skipped = approval_evidence(raw, consistent_tx="VERIFIED", field_delta=failing)
    assert skipped["saved_without_person"] is False
    assert skipped["needs_person"] is True
    no_tx = approval_evidence(raw, consistent_tx=None)
    assert no_tx["saved_without_person"] is False
    assert no_tx["needs_person"] is True
    assert no_tx["transaction_outcome"] is None
    forged = approval_evidence(
        raw,
        consistent_tx="VERIFIED",
        field_delta={"passed": True, "detail": "made_up", "fields_changed": "9"},
    )
    assert forged["field_delta"] == {
        "code": "field_delta",
        "passed": False,
        "detail": "unknown",
        "fields_intended": 0,
        "fields_changed": 0,
        "unintended_changes": 0,
    }
    assert forged["saved_without_person"] is False
