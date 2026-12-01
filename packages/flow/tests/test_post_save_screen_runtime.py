"""The runtime's post-save screen check (runtime/post_save_screen.py).

Views are the shape :meth:`PlaywrightBackend.post_save_view` returns. The
check records counts and flags only, and fails closed on every gap.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from openadapt_flow.evidence_basis import evidence_scope_for_run
from openadapt_flow.ir import ActionKind, PostSaveScreenEvidence
from openadapt_flow.readback_ladder import summarize_report
from openadapt_flow.runtime.post_save_screen import intended_values, observe
from openadapt_flow.verification import VerificationTier

NOTE = "Follow-up in two weeks"
FORM = {
    "lines": ["New Encounter", "Note", "Save Encounter"],
    "status_lines": [],
    "error_texts": [],
    "invalid_controls": 0,
    "editable_values": [NOTE],
    "pairs": [],
}


def _after(**changes):
    view = {
        "lines": ["Encounters", f"Note: {NOTE}"],
        "status_lines": [],
        "error_texts": [],
        "invalid_controls": 0,
        "editable_values": [],
        "pairs": [],
    }
    view.update(changes)
    return view


def test_a_careful_check_is_complete() -> None:
    check = observe(FORM, _after(), [("Note", NOTE)])
    assert check == PostSaveScreenEvidence(
        fields_intended=1,
        fields_read=1,
        fields_matched=1,
        left_edit_mode=True,
        error_shown=False,
    )


def test_a_labelled_table_cell_is_a_field_read() -> None:
    after = _after(lines=["Encounters"], pairs=[["Type", "Triage"], ["Note", NOTE]])
    check = observe(FORM, after, [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched) == (1, 1)


def test_a_banner_alone_is_not_a_field_read() -> None:
    after = _after(lines=["Encounters"], status_lines=[f"Encounter saved — {NOTE}"])
    check = observe(FORM, after, [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched, check.banner_only) == (0, 0, True)


def test_a_value_inside_longer_text_is_not_a_field_read() -> None:
    after = _after(lines=["Encounters", f"Triage — {NOTE}"])
    check = observe(FORM, after, [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched) == (0, 0)


def test_another_value_under_the_label_is_read_not_matched() -> None:
    after = _after(lines=["Encounters", "Note: Something else"])
    check = observe(FORM, after, [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched) == (1, 0)


def test_unrelated_lines_are_not_reads() -> None:
    after = _after(lines=["Encounters", "New Encounter"])
    check = observe(FORM, after, [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched) == (0, 0)


def test_a_value_already_on_screen_before_the_save_is_not_new() -> None:
    before = dict(FORM, lines=[*FORM["lines"], f"Note: {NOTE}"])
    check = observe(before, _after(), [("Note", NOTE)])
    assert (check.fields_read, check.fields_matched) == (1, 0)


def test_a_form_still_holding_the_value_has_not_left_edit_mode() -> None:
    check = observe(FORM, _after(editable_values=[NOTE]), [("Note", NOTE)])
    assert check.left_edit_mode is False


def test_errors_are_seen_by_region_by_aria_invalid_and_by_words() -> None:
    assert observe(FORM, _after(error_texts=["Fehler"]), [("Note", NOTE)]).error_shown
    assert observe(FORM, _after(invalid_controls=1), [("Note", NOTE)]).error_shown
    timed_out = _after(lines=["Save timed out — the encounter may not be saved"])
    assert observe(FORM, timed_out, [("Note", NOTE)]).error_shown
    # An error already on screen before the save is not a new error.
    before = dict(FORM, error_texts=["Old warning"])
    assert (
        observe(
            before, _after(error_texts=["Old warning"]), [("Note", NOTE)]
        ).error_shown
        is False
    )


def test_no_view_or_no_intended_value_means_no_check() -> None:
    assert observe(None, _after(), [("Note", NOTE)]) is None
    assert observe(FORM, None, [("Note", NOTE)]) is None
    assert observe(FORM, _after(), []) is None


def _step(id_, action, *, param=None, text=None, label=None, secret=False, effects=()):
    return SimpleNamespace(
        id=id_,
        action=action,
        param=param,
        text=text,
        field_label=label,
        secret=secret,
        effects=list(effects),
    )


def test_intended_values_are_what_the_run_typed_since_the_last_save() -> None:
    steps = [
        _step("a", ActionKind.TYPE, text="old", label="Old"),
        _step("save1", ActionKind.CLICK, effects=["e"]),
        _step("b", ActionKind.TYPE, param="note", label="Note"),
        _step("pw", ActionKind.TYPE, param="pw", label="Password", secret=True),
        _step("c", ActionKind.SELECT_OPTION, text="Triage", label="Type"),
        _step("d", ActionKind.CLICK),
        _step("save2", ActionKind.CLICK, effects=["e"]),
    ]
    got = intended_values(steps, 6, {"note": NOTE, "pw": "secret"})
    assert got == [("Note", NOTE), ("Type", "Triage")]
    assert intended_values(steps, 1, {}) == [("Old", "old")]


def _report(screen: PostSaveScreenEvidence | None, tier: int = 4):
    evidence = SimpleNamespace(
        verification_tier=tier, final_verdict="confirmed", observed_effect="present"
    )
    result = SimpleNamespace(
        step_id="save",
        effect_evidence=[evidence],
        effect_contract_hashes=["sha256:" + "0" * 64],
        post_save_screen=screen,
    )
    return SimpleNamespace(results=[result])


def test_the_report_carries_the_check_and_the_receipt_earns_its_basis() -> None:
    complete = observe(FORM, _after(), [("Note", NOTE)])
    readback = summarize_report(_report(complete), VerificationTier.IMMEDIATE_SCREEN)
    assert readback["saves"][0]["screen_check"]["left_edit_mode"] is True
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    scope = evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "post_save_screen")
    # A form that stayed open earns nothing.
    open_form = observe(FORM, _after(editable_values=[NOTE]), [("Note", NOTE)])
    readback = summarize_report(_report(open_form), VerificationTier.IMMEDIATE_SCREEN)
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    assert (
        evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)["word"]
        == "RECORDED"
    )


def test_a_stronger_check_keeps_its_basis() -> None:
    complete = observe(FORM, _after(), [("Note", NOTE)])
    readback = summarize_report(
        _report(complete, tier=1), VerificationTier.IMMEDIATE_SCREEN
    )
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    scope = evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "owned_connection")


def test_no_check_leaves_the_report_unchanged() -> None:
    readback = summarize_report(_report(None), VerificationTier.IMMEDIATE_SCREEN)
    assert "screen_check" not in json.dumps(readback)
