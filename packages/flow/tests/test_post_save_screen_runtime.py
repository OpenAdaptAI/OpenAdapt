"""The runtime's post-save screen check (runtime/post_save_screen.py).

Views are the shape :meth:`PlaywrightBackend.post_save_view` returns. The
check records counts and flags only, and fails closed on every gap. Several
cases are reproductions from the independent review.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from openadapt_flow.evidence_basis import evidence_scope_for_run
from openadapt_flow.ir import ActionKind
from openadapt_flow.readback_ladder import summarize_report
from openadapt_flow.runtime.post_save_screen import PostSaveScreenEvidence, observe
from openadapt_flow.verification import VerificationTier

NOTE = "Follow-up in two weeks"
INTENDED = [("Note", NOTE)]


def _line(text):
    return {"kind": "line", "text": text}


def _view(records=(), status=(), errors=(), invalid=0, editables=()):
    return {
        "records": list(records),
        "status_texts": list(status),
        "error_texts": list(errors),
        "invalid_controls": invalid,
        "editables": list(editables),
    }


FORM = _view(
    records=[_line("New Encounter"), _line("Note"), _line("Save Encounter")],
    editables=[{"key": "main:FORM:0/TEXTAREA#note:0", "value": NOTE, "rich": False}],
)
SAVED = _view(records=[_line("Encounters"), _line(f"Type: Triage | Note: {NOTE}")])


def _check(after, before=FORM, intended=INTENDED):
    return observe(before, after, intended)


def test_a_careful_check_is_complete() -> None:
    assert _check(SAVED) == PostSaveScreenEvidence(
        fields_intended=1,
        fields_read=1,
        fields_matched=1,
        left_edit_mode=True,
        error_shown=False,
    )


def test_a_labelled_table_row_is_a_field_read() -> None:
    row = {"kind": "row", "pairs": [["Type", "Triage"], ["Note", NOTE]]}
    check = _check(_view(records=[row]))
    assert (check.fields_read, check.fields_matched) == (1, 1)


def test_every_field_must_come_from_one_record() -> None:
    intended = [("Type", "Triage"), ("Note", NOTE)]
    split = _view(records=[_line("Type: Triage"), _line(f"Note: {NOTE}")])
    check = _check(split, intended=intended)
    assert (check.fields_read, check.fields_matched) == (1, 1)
    together = _check(SAVED, intended=intended)
    assert (together.fields_read, together.fields_matched) == (2, 2)


def test_a_banner_alone_is_not_a_field_read() -> None:
    check = _check(
        _view(records=[_line("Encounters")], status=[f"Encounter saved — {NOTE}"])
    )
    assert (check.fields_read, check.banner_only) == (0, True)


def test_a_value_without_its_label_is_not_a_field_read() -> None:
    # A whole line "green" or a value inside longer text is not the field.
    for text in (NOTE, f"Triage — {NOTE}", f"Encounter saved — {NOTE}"):
        check = _check(_view(records=[_line(text)]))
        assert check.fields_read == 0, text
    # An intended value typed into a field with no label can't be read.
    check = _check(_view(records=[_line(NOTE)]), intended=[(None, NOTE)])
    assert check.fields_read == 0


def test_another_value_under_the_label_is_read_not_matched() -> None:
    check = _check(_view(records=[_line("Note: Something else")]))
    assert (check.fields_read, check.fields_matched) == (1, 0)
    # ...and an unrelated line with the value doesn't rescue it.
    check = _check(_view(records=[_line("Note: Something else"), _line(NOTE)]))
    assert check.fields_matched == 0


def test_a_record_already_on_screen_before_the_save_is_not_new() -> None:
    before = _view(
        records=[*FORM["records"], _line(f"Type: Triage | Note: {NOTE}")],
        editables=FORM["editables"],
    )
    check = _check(SAVED, before=before)
    assert check.fields_matched == 0


def test_a_form_that_is_still_showing_has_not_left_edit_mode() -> None:
    # The same control is still there, even cleared.
    cleared = dict(
        SAVED,
        editables=[{"key": "main:FORM:0/TEXTAREA#note:0", "value": "", "rich": False}],
    )
    assert _check(cleared).left_edit_mode is False
    # Any control still holding the value.
    other = dict(SAVED, editables=[{"key": "main:X", "value": NOTE, "rich": False}])
    assert _check(other).left_edit_mode is False
    # Editable content that contains the value.
    rich = dict(
        SAVED, editables=[{"key": "main:Y", "value": f"Note: {NOTE}", "rich": True}]
    )
    assert _check(rich).left_edit_mode is False


def test_errors_are_seen_by_region_aria_invalid_status_and_words() -> None:
    assert _check(dict(SAVED, error_texts=["Fehler"])).error_shown
    assert _check(dict(SAVED, invalid_controls=1)).error_shown
    assert _check(dict(SAVED, status_texts=["Save unsuccessful"])).error_shown
    timed_out = _view(
        records=[*SAVED["records"], _line("Save timed out — may not be saved")]
    )
    assert _check(timed_out).error_shown
    # An error region that was already showing still counts after the save.
    before = dict(FORM, error_texts=["Save failed"])
    assert _check(dict(SAVED, error_texts=["Save failed"]), before=before).error_shown


def test_no_view_or_no_intended_value_means_no_check() -> None:
    assert observe(None, SAVED, INTENDED) is None
    assert observe(FORM, None, INTENDED) is None
    assert observe(FORM, SAVED, []) is None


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


def _result(ok=True, skipped=False):
    return SimpleNamespace(ok=ok, skipped=skipped)


def test_intended_values_are_the_edits_delivered_since_the_last_executed_save() -> None:
    from openadapt_flow.runtime.post_save_screen import track_edit

    params = {"note": NOTE, "pw": "secret"}
    state = None

    def track(step, result=None, index=1):
        nonlocal state
        state = track_edit(state, "run-1", step, result or _result(), params, index)
        return state["edits"]

    assert track(_step("a", ActionKind.TYPE, text="old", label="Old"), index=0) == [
        ("Old", "old")
    ]
    assert track(_step("save1", ActionKind.CLICK, effects=["e"])) == []
    track(_step("b", ActionKind.TYPE, param="note", label="Note"))
    track(_step("pw", ActionKind.TYPE, param="pw", label="Password", secret=True))
    track(_step("x", ActionKind.TYPE, text="nope", label="X"), _result(ok=False))
    track(_step("g", ActionKind.TYPE, text="skipped", label="G"), _result(skipped=True))
    # A save skipped by its guard doesn't cut the edits.
    edits = track(
        _step("save-skipped", ActionKind.CLICK, effects=["e"]), _result(skipped=True)
    )
    assert edits == [("Note", NOTE)]
    # A select makes the edits unknown: no screen check for that save.
    assert (
        track(_step("c", ActionKind.SELECT_OPTION, text="Triage", label="Type")) is None
    )
    assert track(_step("d", ActionKind.TYPE, text="more", label="M")) is None
    # A save that failed doesn't reset; one that succeeded does.
    assert (
        track(_step("save2", ActionKind.CLICK, effects=["e"]), _result(ok=False))
        is None
    )
    assert track(_step("save3", ActionKind.CLICK, effects=["e"])) == []
    # A new run starts a new list; a run whose first tracked step isn't its
    # first (a resumed run) doesn't know the earlier edits.
    state = track_edit(
        state,
        "run-2",
        _step("e", ActionKind.TYPE, text="x", label="X"),
        _result(),
        params,
        0,
    )
    assert state["edits"] == [("X", "x")]
    state = track_edit(
        state,
        "run-3",
        _step("f", ActionKind.TYPE, text="y", label="Y"),
        _result(),
        params,
        4,
    )
    assert state["edits"] is None


def test_a_save_made_by_a_choice_gets_no_check() -> None:
    from openadapt_flow.runtime.post_save_screen import track_edit

    result = SimpleNamespace(ok=True, skipped=False, post_save_screen={"x": 1})
    track_edit(
        None, "r", _step("s", ActionKind.SELECT_OPTION, effects=["e"]), result, {}, 0
    )
    assert result.post_save_screen is None


def _report(screen, tier=4):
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
    complete = _check(SAVED)
    readback = summarize_report(_report(complete), VerificationTier.IMMEDIATE_SCREEN)
    assert readback["saves"][0]["screen_check"]["left_edit_mode"] is True
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    scope = evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "post_save_screen")
    open_form = _check(
        dict(SAVED, editables=[{"key": "k", "value": NOTE, "rich": False}])
    )
    readback = summarize_report(_report(open_form), VerificationTier.IMMEDIATE_SCREEN)
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    assert (
        evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)["word"]
        == "RECORDED"
    )


def test_a_stronger_check_keeps_its_basis() -> None:
    readback = summarize_report(
        _report(_check(SAVED), tier=1), VerificationTier.IMMEDIATE_SCREEN
    )
    checks = {s["step_id"]: s["screen_check"] for s in readback["saves"]}
    scope = evidence_scope_for_run(readback, "VERIFIED", screen_checks=checks)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "owned_connection")


def test_no_check_leaves_the_report_unchanged() -> None:
    readback = summarize_report(_report(None), VerificationTier.IMMEDIATE_SCREEN)
    assert "screen_check" not in json.dumps(readback)


def _write(step_id, screen=None, field_checks=True):
    result = {
        "step_id": step_id,
        "ok": True,
        "effect_contract_hashes": ["sha256:" + "0" * 64],
        "effect_verified": True,
        "effect_evidence": [
            {
                "verification_tier": 4,
                "final_verdict": "confirmed",
                "observed_effect": "present",
            }
        ],
    }
    if screen is not None:
        result["post_save_screen"] = screen.model_dump(mode="json")
    if field_checks:
        result["effect_field_checks"] = [{"field": "note"}]
    return result


def test_the_receipt_takes_each_check_from_its_own_write() -> None:
    from openadapt_flow.receipt_record import _evidence_scope

    complete = _check(SAVED)
    saves = [
        {"step_id": s, "checked_how": "same_screen", "flow_tier": 4} for s in ("a", "b")
    ]
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": saves,
    }
    lines = [{"check": "confirmed", "not_checked": []}] * 2
    # A summary that claims a check proves nothing: the writes carry none.
    summary_only = dict(
        readback, saves=[dict(saves[0], screen_check=complete.model_dump()), saves[1]]
    )
    report = {"readback": summary_only, "results": [_write("a"), _write("b")]}
    assert _evidence_scope(report, "VERIFIED", lines) is None
    # Each write carries its own complete check.
    report = {
        "readback": readback,
        "results": [_write("a", complete), _write("b", complete)],
    }
    scope = _evidence_scope(report, "VERIFIED", lines)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "post_save_screen")
    # A step that saved twice (a loop) earns nothing.
    looped = {
        "readback": dict(readback, saves=[saves[0]]),
        "results": [_write("a", complete), _write("a", complete)],
    }
    assert _evidence_scope(looped, "VERIFIED", lines[:1]) is None


def test_a_saved_value_is_not_read_as_error_text() -> None:
    intended = [("Note", "No problem")]
    after = _view(records=[_line("Type: Triage | Note: No problem")])
    check = observe(_view(records=[_line("Note")]), after, intended)
    assert (check.fields_matched, check.error_shown) == (1, False)


def _db_write(step_id, screen=None):
    result = _write(step_id, screen)
    result["effect_evidence"] = [
        {
            "verification_tier": 1,
            "final_verdict": "confirmed",
            "observed_effect": "present",
        }
    ]
    return result


def test_the_summary_cannot_excuse_a_write_without_a_check() -> None:
    from openadapt_flow.receipt_record import _evidence_scope

    complete = _check(SAVED)
    lines = [{"check": "confirmed", "not_checked": []}] * 2
    # The summary leaves write b out; b is a screen-level write with no check.
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": [{"step_id": "a", "checked_how": "same_screen"}],
    }
    report = {"readback": readback, "results": [_write("a", complete), _write("b")]}
    assert _evidence_scope(report, "VERIFIED", lines) is None


def test_a_check_on_a_stronger_save_is_ignored() -> None:
    from openadapt_flow.receipt_record import _evidence_scope

    complete = _check(SAVED)
    incomplete = _check(dict(SAVED, error_texts=["oops"]))
    lines = [{"check": "confirmed", "not_checked": []}] * 2
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": [],
    }
    report = {
        "readback": readback,
        "results": [_write("a", complete), _db_write("b", incomplete)],
    }
    scope = _evidence_scope(report, "VERIFIED", lines)
    assert (scope["word"], scope["basis"]) == ("VERIFIED", "post_save_screen")


def test_a_short_saved_value_does_not_hide_a_failure_message() -> None:
    intended = [("Note", "A")]
    after = _view(records=[_line("Note: A")], status=["Save failed"])
    assert observe(_view(records=[_line("Note")]), after, intended).error_shown


def test_a_value_shared_with_an_older_record_still_reads_in_the_new_one() -> None:
    intended = [("Type", "Triage"), ("Note", "green")]
    before = _view(records=[_line("Type: Triage | Note: red")])
    after = _view(
        records=[_line("Type: Triage | Note: red"), _line("Type: Triage | Note: green")]
    )
    check = observe(before, after, intended)
    assert (check.fields_read, check.fields_matched) == (2, 2)
    # An older record that already showed every value proves nothing.
    old = _view(records=[_line("Type: Triage | Note: green")])
    moved = _view(
        records=[{"kind": "row", "pairs": [["Type", "Triage"], ["Note", "green"]]}]
    )
    assert observe(old, moved, intended).fields_matched == 0


def test_a_mixed_run_takes_its_level_from_the_writes() -> None:
    from openadapt_flow.receipt_record import _evidence_scope

    lines = [{"check": "confirmed", "not_checked": []}] * 2
    # The summary was made from the database write alone.
    readback = {
        "minimum": "same_screen",
        "checked_how": "system_of_record",
        "label": "x",
        "below_minimum": False,
        "saves": [{"step_id": "a", "checked_how": "system_of_record"}],
    }
    report = {"readback": readback, "results": [_db_write("a"), _write("b")]}
    assert _evidence_scope(report, "VERIFIED", lines) is None


def test_reopening_is_safe_only_when_it_cannot_repeat_the_save() -> None:
    from openadapt_flow.runtime.post_save_screen import reopen_is_safe

    page = "http://app.test/?fault=ok#patient/p1"
    same = {"origin": 1.0, "url": page}
    assert reopen_is_safe(
        {"origin": 1.0, "url": "http://app.test/?fault=ok#form"}, same
    )
    # The save loaded a new document: only a plain address is reloaded.
    assert reopen_is_safe(
        {"origin": 1.0}, {"origin": 2.0, "url": "http://app.test/records/7"}
    )
    assert not reopen_is_safe(
        {"origin": 1.0}, {"origin": 2.0, "url": "http://app.test/save?id=7"}
    )
    assert not reopen_is_safe(None, same)
    assert not reopen_is_safe({"origin": 1.0}, {"origin": 1.0, "url": "file:///x"})


def test_a_reopen_marks_the_check_or_replaces_it() -> None:
    from openadapt_flow.runtime.post_save_screen import with_reopen

    complete = _check(SAVED)
    assert with_reopen(complete, None) == complete
    assert with_reopen(complete, complete).reopened is True
    # The reopened record doesn't show the value the server dropped.
    dropped = _check(_view(records=[_line("Type: Triage | Note:")]))
    after = with_reopen(complete, dropped)
    assert after.reopened is True and after.fields_matched == 0


def test_a_complete_reopened_check_reaches_level_2_on_the_receipt() -> None:
    from openadapt_flow.receipt_record import _evidence_scope
    from openadapt_flow.runtime.post_save_screen import with_reopen

    reopened = with_reopen(_check(SAVED), _check(SAVED))
    lines = [{"check": "confirmed", "not_checked": []}]
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": [],
    }
    scope = _evidence_scope(
        {"readback": readback, "results": [_write("a", reopened)]}, "VERIFIED", lines
    )
    assert (scope["check_level"], scope["word"], scope["basis"]) == (
        "reopened",
        "VERIFIED",
        "reopened_record",
    )
    readback_summary = summarize_report(
        _report(reopened), VerificationTier.IMMEDIATE_SCREEN
    )
    assert readback_summary["checked_how"] == "reopened"


def _reopened_scope(reopen_view):
    """The receipt scope for one save whose post-save check was complete and
    whose reopened page showed ``reopen_view``."""

    from openadapt_flow.receipt_record import _evidence_scope
    from openadapt_flow.runtime.post_save_screen import with_reopen

    check = with_reopen(_check(SAVED), _check(reopen_view))
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": [],
    }
    lines = [{"check": "confirmed", "not_checked": []}]
    scope = _evidence_scope(
        {"readback": readback, "results": [_write("a", check)]}, "VERIFIED", lines
    )
    return check, scope


def test_a_reopen_that_still_shows_the_form_earns_no_reopened_record() -> None:
    # Review case: the reopened page reads the value but still shows the
    # editable holding it.
    still_editing = dict(
        SAVED, editables=[{"key": "main:TEXTAREA#note", "value": NOTE, "rich": False}]
    )
    check, scope = _reopened_scope(still_editing)
    assert check.reopened is True and check.left_edit_mode is False
    assert scope is None or scope.get("basis") != "reopened_record"


def test_a_banner_only_reopen_earns_no_reopened_record() -> None:
    banner = _view(records=[_line("Encounters")], status=[f"Encounter saved — {NOTE}"])
    check, scope = _reopened_scope(banner)
    assert check.banner_only is True and check.fields_read == 0
    assert scope is None or scope.get("basis") != "reopened_record"


def test_a_reopen_that_reads_fewer_fields_earns_no_reopened_record() -> None:
    from openadapt_flow.receipt_record import _evidence_scope
    from openadapt_flow.runtime.post_save_screen import with_reopen

    intended = [("Type", "Triage"), ("Note", NOTE)]
    after = observe(FORM, SAVED, intended)
    assert (after.fields_read, after.fields_matched) == (2, 2)
    fewer = observe(FORM, _view(records=[_line(f"Note: {NOTE}")]), intended)
    check = with_reopen(after, fewer)
    assert (check.reopened, check.fields_read, check.fields_matched) == (True, 1, 1)
    readback = {
        "minimum": "same_screen",
        "checked_how": "same_screen",
        "label": "x",
        "below_minimum": False,
        "saves": [],
    }
    lines = [{"check": "confirmed", "not_checked": []}]
    scope = _evidence_scope(
        {"readback": readback, "results": [_write("a", check)]}, "VERIFIED", lines
    )
    assert scope is None or scope.get("basis") != "reopened_record"


def test_the_receipt_carries_the_reopens_own_flags() -> None:
    from openadapt_flow.runtime.post_save_screen import with_reopen

    # The reopen showed an error the post-save page didn't.
    reopened = _check(dict(SAVED, error_texts=["Record locked"]))
    check = with_reopen(_check(SAVED), reopened)
    assert (check.reopened, check.error_shown) == (True, True)


def test_a_flag_the_view_did_not_observe_is_none() -> None:
    bare = {"records": SAVED["records"], "status_texts": []}
    check = observe(FORM, bare, INTENDED)
    assert (check.left_edit_mode, check.error_shown) == (None, None)
    # Only the error signals missing.
    partial = dict(bare, editables=[])
    check = observe(FORM, partial, INTENDED)
    assert (check.left_edit_mode, check.error_shown) == (True, None)
