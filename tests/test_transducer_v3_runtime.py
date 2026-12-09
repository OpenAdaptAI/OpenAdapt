from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from openadapt.simplex_transducer import (
    ReceiptOutcome,
    SimplexTransducer,
    SupervisorConfig,
)
from openadapt.transducer_obligations import ObligationStatus


def _wrap(*actions, **options):
    agent = Mock()
    agent.act.side_effect = actions
    return SimplexTransducer(agent, **options), agent


def _observation(**raw):
    return {"url": "https://example.test/records", "raw_observation": raw}


def test_intermediate_form_drafts_each_field_and_done_checks_missing_obligations():
    form = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {
                "fields": [
                    {"selector": "#title", "name": "Title", "value": "Update CLM-17"},
                    {"selector": "#note", "name": "Note", "value": "See REF-20."},
                ]
            }
        },
    }
    repair = {"type": "click", "target_name": "Open record"}
    wrapped, agent = _wrap(
        form,
        {"type": "done"},
        repair,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    task = {
        "instruction": "Set Claim to 'CLM-17', Reference to 'REF-20' and Order to 'ORD-42'."
    }

    assert wrapped.act(_observation(), task) is form
    state = wrapped.get_state("default-run", "default-task")
    assert {ob.expected_value: ob.status for ob in state.v3_ep.obligations} == {
        "CLM-17": ObligationStatus.DRAFTED,
        "REF-20": ObligationStatus.DRAFTED,
        "ORD-42": ObligationStatus.PENDING,
    }
    agent.on_supervisor_intervention.assert_not_called()

    assert (
        wrapped.act(_observation(readback_text="Saved CLM-17, REF-20."), task) is repair
    )
    hint = agent.on_supervisor_intervention.call_args.kwargs["hint"]
    assert "HOLD_DONE" in hint and "ORD-42" in hint


@pytest.mark.parametrize(
    "field, problem",
    [
        ({"selector": None, "name": "Note", "value": "REF-20"}, "empty selector"),
        ({"selector": "#title", "name": "Title", "value": None}, "blank value"),
        (
            {"selector": "#title", "name": "Title", "value": "sample"},
            "expected exactly",
        ),
        (None, "plan has no fields"),
    ],
)
def test_invalid_form_repairs_are_validated_and_do_not_draft(field, problem):
    fields = (
        []
        if field is None
        else [
            {"selector": "#note", "name": "Details", "value": "REF-20"},
            field,
        ]
    )
    form = {
        "type": "fill_form",
        "raw_action": {"fields": fields, "submit_selector": "#save"},
    }
    wrapped, agent = _wrap(
        form,
        form,
        pinned={"Title": "Sample"},
        config=SupervisorConfig(enable_obligation_compiler=True),
    )

    action = wrapped.act(_observation(), {"instruction": "Set Reference to 'REF-20'."})
    assert action.is_abstained and action.raw_action["trap_code"] == "FORM_PLAN_INVALID"
    assert problem in action.raw_action["reason"]
    assert agent.act.call_count == 2
    state = wrapped.get_state("default-run", "default-task")
    assert state.v3_ep.obligations[0].status is ObligationStatus.PENDING


def test_fill_that_clears_a_field_without_saving_is_released():
    # Clearing a search box and typing a date of birth in one fill saves nothing,
    # so a blank value there must not halt the run.
    form = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {
                "fields": [
                    {"selector": "#name", "name": "Search by name", "value": ""},
                    {
                        "selector": "#dob",
                        "name": "Search by DOB",
                        "value": "1959-08-03",
                    },
                ]
            }
        },
    }
    wrapped, agent = _wrap(
        form, config=SupervisorConfig(enable_obligation_compiler=True)
    )

    assert wrapped.act(_observation(), {"instruction": "Find the chart."}) is form
    assert agent.act.call_count == 1
    agent.on_supervisor_intervention.assert_not_called()


def test_done_audits_entity_documents_and_uses_task_prompt_to_scope_worklists():
    worklist = "CLM-1 | CLM-2 | CLM-3 | CLM-4"
    document = "Record CLM-3 has supporting reference REF-20."
    instruction = "Open CLM-3 and record its supporting reference."
    task = {"instruction": "Open CLM-4", "raw_config": {"task_prompt": instruction}}
    auditor = Mock(return_value={"complete": True, "missing": []})
    wrapped, _ = _wrap(
        {"type": "click"},
        {"type": "click"},
        {"type": "done"},
        completeness_auditor=auditor,
    )
    state = wrapped.get_state("default-run", "default-task")

    wrapped.act(_observation(document_text=worklist), task)
    assert [ob.expected_value for ob in state.v3_ep.obligations] == ["CLM-3"]
    assert state.v3_ep.intake_docs == []
    wrapped.act(_observation(document_text=document), task)
    # A record view: each value is a field's value, not just text on the page.
    readback = "Claim: CLM-3\nReference: REF-20"
    wrapped.act(_observation(document_text=document, readback_text=readback), task)

    assert state.v3_ep.intake_docs == [document]
    assert [ob.expected_value for ob in state.v3_ep.obligations] == ["CLM-3", "REF-20"]
    auditor.assert_called_once_with(f"{instruction}\n\n{document}", readback)
    # Both values come from documents, not from the instruction, so neither is
    # required: a document fact can't verify a run, even when it is on screen.
    assert not any(ob.required for ob in state.v3_ep.obligations)
    assert wrapped.last_receipt.outcome != ReceiptOutcome.VERIFIED
    assert "names no value to write" in wrapped.last_receipt.reason


def test_sentence_readback_of_a_save_does_not_verify():
    # "Saved CLM-3 and REF-20." says a save was claimed; it doesn't show the
    # saved record, so the run ends unverified.
    worklist = "CLM-1 | CLM-2 | CLM-3 | CLM-4"
    document = "Record CLM-3 has supporting reference REF-20."
    instruction = "Open CLM-3 and record its supporting reference."
    task = {"instruction": "Open CLM-4", "raw_config": {"task_prompt": instruction}}
    auditor = Mock(return_value={"complete": True, "missing": []})
    wrapped, _ = _wrap(
        {"type": "click"},
        {"type": "click"},
        {"type": "done"},
        {"type": "done"},
        {"type": "done"},
        completeness_auditor=auditor,
    )
    wrapped.act(_observation(document_text=worklist), task)
    wrapped.act(_observation(document_text=document), task)
    readback = "Saved CLM-3 and REF-20."
    wrapped.act(_observation(document_text=document, readback_text=readback), task)

    receipt = wrapped.last_receipt
    assert receipt is None or receipt.outcome != ReceiptOutcome.VERIFIED


def test_modal_focus_hint_lists_controls_once_per_step():
    wrapped, agent = _wrap({"type": "click"}, {"type": "click"})
    observation = _observation(
        open_modal_with_inputs=True, modal_controls=["#note", "Save note"]
    )
    task = {"instruction": "Write a note."}
    wrapped.act(observation, task)
    state = wrapped.get_state("default-run", "default-task")
    wrapped._v3.on_context(state, observation, task)

    agent.on_supervisor_intervention.assert_called_once()
    intervention = state.intervention_log[0]
    assert intervention.kind == "MODAL_FOCUS_HINT"
    assert "modal dialog is open" in intervention.hint
    assert "background elements are occluded" in intervention.hint
    assert "#note, Save note" in intervention.hint
    assert (
        agent.on_supervisor_intervention.call_args.kwargs["fast_forward_obs"]
        is observation
    )

    wrapped.act(observation, task)
    assert [note.step_index for note in state.intervention_log] == [1, 2]


@pytest.mark.parametrize(
    "observation, expected",
    [
        (_observation(last_error="Modal backdrop intercepts pointer-events"), True),
        (_observation(modal_open=True, last_error="Click timed out"), True),
        (dict(_observation(), last_error="Timeout while a dialog is open"), True),
        (_observation(last_error="Header intercepts pointer events"), False),
        (_observation(last_error="Navigation timeout"), False),
        (_observation(modal_open=True, last_error="Unexpected navigation"), False),
    ],
)
def test_modal_focus_hint_handles_interception_and_timeout(observation, expected):
    wrapped, _ = _wrap({"type": "click"})
    wrapped.act(observation, {"instruction": "Write a note."})
    state = wrapped.get_state("default-run", "default-task")
    assert [note.kind for note in state.intervention_log] == (
        ["MODAL_FOCUS_HINT"] if expected else []
    )


@pytest.mark.parametrize(
    "signature, expected",
    [
        ("legacy", {}),
        ("terminal_only", {"terminal_output": "saved file"}),
        ("extended", {"terminal_output": "saved file", "text_digest": "page-a"}),
        ("kwargs", {"terminal_output": "saved file", "text_digest": "page-a"}),
    ],
)
def test_stall_detector_receives_only_supported_optional_inputs(signature, expected):
    captured = Mock(return_value=None)

    def legacy(url, dom, shot, action):
        return captured(url, dom, shot, action)

    def terminal_only(url, dom, shot, action, *, terminal_output):
        return captured(url, dom, shot, action, terminal_output=terminal_output)

    def extended(url, dom, shot, action, *, terminal_output, text_digest):
        return captured(
            url,
            dom,
            shot,
            action,
            terminal_output=terminal_output,
            text_digest=text_digest,
        )

    def kwargs(url, dom, shot, action, **options):
        return captured(url, dom, shot, action, **options)

    observe_step = {
        "legacy": legacy,
        "terminal_only": terminal_only,
        "extended": extended,
        "kwargs": kwargs,
    }[signature]
    wrapped, _ = _wrap(
        {"type": "click", "target_name": "Open"},
        {"type": "click", "target_name": "Next"},
    )
    state = wrapped.get_state("default-run", "default-task")
    wrapped._v3.ep(state).detector = SimpleNamespace(observe_step=observe_step)
    dom = [{"tag": "button", "selector": "#open"}]
    observation = _observation(dom_elements=dom, terminal_output="saved file")
    observation.update(screenshot=b"frame", text_digest="page-a")

    wrapped.act(observation, {"instruction": "Open the record."})
    wrapped.act(observation, {"instruction": "Open the record."})

    # Each screen is credited to the action that produced it: none for the
    # first screen, the "Open" click for the second. The action chosen on a
    # screen has not run yet when that screen is observed.
    first, second = captured.call_args_list
    assert first == call(observation["url"], dom, b"frame", None, **expected)
    assert second == call(
        observation["url"],
        dom,
        b"frame",
        {"action": "click", "selector": "Open", "value": ""},
        **expected,
    )


# -- field-bound read-back: a save confirmed where its values reappear ----------

_FB_TASK = {
    "instruction": (
        "For Ada Quill, date of birth 1959-08-03, enter the comments exactly as: "
        '"CPT 29881; units 1" and the start date 2026-12-16. Save it.'
    )
}
_FB_PINNED = {"patient": "Ada Quill", "date_of_birth": "1959-08-03"}


def _fb_dom(comments="", start="", *, reopened=False):
    return [
        {"selector": "[f.c]", "tag": "input", "text": "Comments", "value": comments,
         "reopened": reopened},
        {"selector": "[f.s]", "tag": "input", "text": "From:", "value": start,
         "reopened": reopened},
        {"selector": "[f.save]", "tag": "button", "text": "Save", "value": ""},
    ]  # fmt: skip


def _fb_obs(dom, readback):
    return _observation(dom_elements=dom, readback_text=readback)


_FB_FILL = {
    "type": "fill_form",
    "raw_action": {
        "form_plan": {
            "fields": [
                {
                    "selector": "[f.c]",
                    "name": "Comments",
                    "value": "CPT 29881; units 1",
                },
                {"selector": "[f.s]", "name": "From", "value": "2026-12-16"},
            ]
        }
    },
}
_FB_SAVE = {"type": "click", "target_name": "[f.save]", "is_commit": True}
_FB_EDIT = {"type": "click", "target_name": "[f.edit]"}
_HEADER = "Ada Quill DOB: 1959-08-03"
# The record view after the save cuts each value short, as some apps do.
_TRUNCATED = f"{_HEADER}\nComments: CPT 29881;\nFrom: 2026-12-16"


def _fb_run(after_save_dom, after_save_readback, *before_reopen):
    # before_reopen actions run on the record view right after the save.
    actions = [_FB_FILL, _FB_SAVE, *before_reopen, _FB_EDIT, {"type": "done"}]
    wrapped, _ = _wrap(
        *actions,
        *([{"type": "done"}] * 4),
        pinned=_FB_PINNED,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    wrapped.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(_fb_dom("CPT 29881; units 1", "2026-12-16"), _HEADER), _FB_TASK)
    for _ in range(len(before_reopen) + 1):
        wrapped.act(_fb_obs(_fb_dom(), _TRUNCATED), _FB_TASK)
    for _ in range(5):
        wrapped.act(_fb_obs(after_save_dom, after_save_readback), _FB_TASK)
        receipt = wrapped.last_receipt
        if receipt is not None:
            break
    return wrapped.last_receipt


def test_save_confirmed_in_reopened_untouched_form_verifies():
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    receipt = _fb_run(reopened, _HEADER)
    assert receipt is not None and receipt.outcome == ReceiptOutcome.VERIFIED


def test_reopened_form_on_another_record_does_not_verify():
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    receipt = _fb_run(reopened, "Ada Quill DOB: 1966-04-24")
    assert receipt is None or receipt.outcome != ReceiptOutcome.VERIFIED


def test_form_without_reload_evidence_does_not_verify():
    # A failed save that leaves the typed values in the form.
    echoed = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=False)
    receipt = _fb_run(echoed, _HEADER)
    assert receipt is None or receipt.outcome != ReceiptOutcome.VERIFIED


def test_longer_saved_value_does_not_meet_a_shorter_one():
    reopened = _fb_dom("CPT 29881; units 12", "2026-12-16", reopened=True)
    receipt = _fb_run(reopened, _HEADER)
    assert receipt is None or receipt.outcome != ReceiptOutcome.VERIFIED


def test_value_typed_after_the_save_does_not_confirm_it():
    retype = {"type": "type", "target_name": "[f.c]", "text": "CPT 29881; units 1"}
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    receipt = _fb_run(reopened, _HEADER, retype)
    assert receipt is None or receipt.outcome != ReceiptOutcome.VERIFIED


# -- crash resume: confirm pre-crash saves from the WAL, refuse a duplicate -------


def _crash_wrap(tmp_path, *actions):
    from openadapt.simplex_transducer import WriteAheadSagaLog

    agent = Mock()
    agent.act.side_effect = list(actions) + [{"type": "done"}] * 6
    wrapped = SimplexTransducer(
        agent,
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
        pinned=_FB_PINNED,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    return wrapped, agent


def _first_session(tmp_path):
    wrapped, _ = _crash_wrap(tmp_path, _FB_FILL, _FB_SAVE)
    wrapped.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(_fb_dom("CPT 29881; units 1", "2026-12-16"), _HEADER), _FB_TASK)
    # the process dies here, after the save was sent


def test_commit_persists_the_values_it_saved(tmp_path):
    import json as _json

    _first_session(tmp_path)
    rows = [
        _json.loads(x) for x in (tmp_path / "wal.jsonl").read_text().splitlines() if x
    ]
    writes = [
        fw
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
    ]
    assert {fw["value"] for fw in writes if fw["in_form"]} == {
        "CPT 29881; units 1",
        "2026-12-16",
    }


def test_restart_confirms_the_pre_crash_save_on_screen(tmp_path):
    _first_session(tmp_path)
    wrapped, agent = _crash_wrap(tmp_path, _FB_EDIT)
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    wrapped.act(_fb_obs(reopened, _HEADER), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    hints = [str(iv) for iv in state.intervention_log]
    assert any("COMMIT_ALREADY_SAVED" in h for h in hints)
    from openadapt.simplex_transducer import SagaState

    assert any(
        c.state is SagaState.VERIFIED
        for c in wrapped.wal.commits_for("default-run", "default-task")
    )


def test_restart_refuses_to_save_the_same_values_again(tmp_path):
    _first_session(tmp_path)
    # the fresh session repeats the whole item without checking first
    wrapped, agent = _crash_wrap(tmp_path, _FB_FILL, _FB_SAVE, _FB_SAVE, _FB_SAVE)
    wrapped.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    first = wrapped.act(_fb_obs(filled, _HEADER), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(first, dict) and first.get("is_commit"))
    second = wrapped.act(_fb_obs(filled, _HEADER), _FB_TASK)
    assert getattr(second, "is_abstained", False)
    assert second.raw_action["trap_code"] == "DUPLICATE_SAVE"


def test_identical_re_save_in_one_session_is_not_released(tmp_path):
    # In one process the in-memory form latch already stops this; the WAL-based
    # duplicate check is what covers it after a restart.
    wrapped, _ = _crash_wrap(tmp_path, _FB_FILL, _FB_SAVE, _FB_FILL, _FB_SAVE, _FB_SAVE)
    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    for dom in (_fb_dom(), filled, _fb_dom(), filled):
        out = wrapped.act(_fb_obs(dom, _HEADER), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    hints = " ".join(str(iv) for iv in state.intervention_log)
    assert "DUPLICATE_SAVE" in hints or "FORM_COMMIT_LATCHED" in hints
    assert not (isinstance(out, dict) and out.get("is_commit"))


def test_hold_hint_names_confirmed_missing_and_where_it_looked():
    # The record view cuts the comments short; the agent says done there.
    wrapped, agent = _wrap(
        _FB_FILL,
        _FB_SAVE,
        {"type": "done"},
        _FB_EDIT,
        *([{"type": "done"}] * 4),
        pinned=_FB_PINNED,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    wrapped.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(_fb_dom("CPT 29881; units 1", "2026-12-16"), _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(_fb_dom(), _TRUNCATED), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    hint = next(
        iv.hint for iv in state.intervention_log if iv.kind == "HOLD_DONE_REPAIR"
    )
    assert "Already confirmed as saved: 2026-12-16" in hint
    assert "CPT 29881; units 1" in hint.split("Not seen as saved yet")[1]
    assert "which shows this record" in hint
    assert "then finish" in hint and "Do not cancel or redo" in hint
    assert "Enter or correct exactly" not in hint


@pytest.mark.parametrize("click_before_save", [False, True])
def test_typed_value_not_read_back_blocks_verified(click_before_save):
    # The task names only the comments; the agent also typed a reference number,
    # and the app dropped it on save. Obligations alone would verify.
    fill = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {
                "fields": [
                    {
                        "selector": "[f.c]",
                        "name": "Comments",
                        "value": "CPT 29881; units 1",
                    },
                    {"selector": "[f.s]", "name": "From", "value": "2026-12-16"},
                    {"selector": "[f.n]", "name": "Number", "value": "PA14689226"},
                ]
            }
        },
    }
    dom_blank = _fb_dom() + [
        {"selector": "[f.n]", "tag": "input", "text": "Number:", "value": ""}
    ]
    dom_filled = _fb_dom("CPT 29881; units 1", "2026-12-16") + [
        {"selector": "[f.n]", "tag": "input", "text": "Number:", "value": "PA14689226"}
    ]
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True) + [
        {
            "selector": "[f.n]",
            "tag": "input",
            "text": "Number:",
            "value": "",
            "reopened": True,
        }
    ]
    before_save = (
        [{"type": "click", "target_name": "[f.s]"}] if click_before_save else []
    )
    wrapped, _ = _wrap(
        fill, *before_save, _FB_SAVE, _FB_EDIT, *([{"type": "done"}] * 6),
        pinned=_FB_PINNED, config=SupervisorConfig(enable_obligation_compiler=True),
    )  # fmt: skip
    wrapped.act(_fb_obs(dom_blank, _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(dom_filled, _HEADER), _FB_TASK)
    if click_before_save:
        wrapped.act(_fb_obs(dom_filled, _HEADER), _FB_TASK)
    wrapped.act(_fb_obs(_fb_dom(), _TRUNCATED), _FB_TASK)
    for _ in range(8):
        wrapped.act(_fb_obs(reopened, _HEADER), _FB_TASK)
        if wrapped.last_receipt is not None:
            break
    receipt = wrapped.last_receipt
    assert receipt is not None  # the run finished
    assert receipt.outcome != ReceiptOutcome.VERIFIED
    state = wrapped.get_state("default-run", "default-task")
    assert any("PA14689226" in iv.hint and "typed into a saved form" in iv.hint
               for iv in state.intervention_log)  # fmt: skip


def _item_run(tmp_path, pinned, header, task):
    from openadapt.simplex_transducer import WriteAheadSagaLog

    agent = Mock()
    agent.act.side_effect = [_FB_FILL, _FB_SAVE, _FB_EDIT] + [{"type": "done"}] * 5
    wrapped = SimplexTransducer(
        agent,
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),  # one WAL for the whole batch
        pinned=pinned,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    wrapped.act(_fb_obs(_fb_dom(), header), task)
    wrapped.act(_fb_obs(filled, header), task)
    for _ in range(6):
        wrapped.act(_fb_obs(reopened, header), task)
        if wrapped.last_receipt is not None:
            break
    return wrapped.last_receipt


def test_same_values_on_two_records_both_verify(tmp_path):
    # The same note on two patients, one task item per patient, one batch WAL.
    a = {"task_id": "item-a", **_FB_TASK}
    b = {
        "task_id": "item-b",
        "instruction": _FB_TASK["instruction"].replace(
            "Ada Quill, date of birth 1959-08-03", "Bo Reyes, date of birth 1970-02-11"
        ),
    }
    ra = _item_run(tmp_path, _FB_PINNED, _HEADER, a)
    rb = _item_run(
        tmp_path,
        {"patient": "Bo Reyes", "date_of_birth": "1970-02-11"},
        "Bo Reyes DOB: 1970-02-11",
        b,
    )
    assert ra is not None and ra.outcome == ReceiptOutcome.VERIFIED
    assert rb is not None and rb.outcome == ReceiptOutcome.VERIFIED


def test_task_that_names_two_identical_entries_verifies(tmp_path):
    from openadapt.simplex_transducer import WriteAheadSagaLog

    task = {
        "instruction": (
            "For Ada Quill, date of birth 1959-08-03, add two entries, each with the "
            'comments exactly as: "CPT 29881; units 1" and the start date 2026-12-16. '
            'First entry: "CPT 29881; units 1". Second entry: "CPT 29881; units 1".'
        )
    }
    agent = Mock()
    agent.act.side_effect = [_FB_FILL, _FB_SAVE, _FB_FILL, _FB_SAVE, _FB_EDIT] + [
        {"type": "done"}
    ] * 5
    wrapped = SimplexTransducer(
        agent,
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
        pinned=_FB_PINNED,
        config=SupervisorConfig(enable_obligation_compiler=True),
    )
    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    reopened = _fb_dom("CPT 29881; units 1", "2026-12-16", reopened=True)
    released = []
    for dom in (_fb_dom(), filled, _fb_dom(), filled):
        released.append(wrapped.act(_fb_obs(dom, _HEADER), task))
    assert sum(1 for x in released if isinstance(x, dict) and x.get("is_commit")) == 2
    for _ in range(6):
        wrapped.act(_fb_obs(reopened, _HEADER), task)
        if wrapped.last_receipt is not None:
            break
    state = wrapped.get_state("default-run", "default-task")
    assert not any("DUPLICATE_SAVE" in str(iv) or "FORM_COMMIT_LATCHED" in str(iv)
                   for iv in state.intervention_log)  # fmt: skip
    assert wrapped.last_receipt is not None
    assert wrapped.last_receipt.outcome == ReceiptOutcome.VERIFIED


_FB_CLICK_IN_FORM = {
    "type": "click",
    "target_name": "[f.s]",
}  # e.g. opens a date picker


def test_click_inside_the_form_keeps_fields_in_the_save_after_a_restart(tmp_path):
    # fill, a non-save click on a form field, save; crash; the fresh session does the same
    first, _ = _crash_wrap(tmp_path, _FB_FILL, _FB_CLICK_IN_FORM, _FB_SAVE)
    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    for dom in (_fb_dom(), filled, filled):
        first.act(_fb_obs(dom, _HEADER), _FB_TASK)
    state = first.get_state("default-run", "default-task")
    assert {w.value for w in first._v3.ep(state).writes if w.in_form} == {
        "CPT 29881; units 1",
        "2026-12-16",
    }
    again, _ = _crash_wrap(
        tmp_path, _FB_FILL, _FB_CLICK_IN_FORM, _FB_SAVE, _FB_SAVE, _FB_SAVE
    )
    for dom in (_fb_dom(), filled, filled):
        out = again.act(_fb_obs(dom, _HEADER), _FB_TASK)
    state = again.get_state("default-run", "default-task")
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))


def test_type_a_click_b_type_b_keeps_both_fields(tmp_path):
    type_a = {"type": "type", "target_name": "[f.c]", "text": "CPT 29881; units 1"}
    type_b = {"type": "type", "target_name": "[f.s]", "text": "2026-12-16"}
    wrapped, _ = _crash_wrap(tmp_path, type_a, _FB_CLICK_IN_FORM, type_b, _FB_SAVE)
    for dom in (
        _fb_dom(),
        _fb_dom("CPT 29881; units 1"),
        _fb_dom("CPT 29881; units 1"),
        _fb_dom("CPT 29881; units 1", "2026-12-16"),
    ):
        wrapped.act(_fb_obs(dom, _HEADER), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    assert {w.value for w in wrapped._v3.ep(state).writes if w.in_form} == {
        "CPT 29881; units 1",
        "2026-12-16",
    }


def test_search_box_in_another_container_is_not_part_of_the_save(tmp_path):
    search = {"type": "type", "target_name": "[m.q]", "text": "Quill"}
    wrapped, _ = _crash_wrap(tmp_path, search, _FB_FILL, _FB_SAVE)

    def dom(c="", s=""):
        rows = [dict(e, container="form") for e in _fb_dom(c, s)]
        return rows + [{"selector": "[m.q]", "tag": "input", "text": "Search",
                        "value": "Quill", "container": "main"}]  # fmt: skip

    for d in (dom(), dom(), dom("CPT 29881; units 1", "2026-12-16")):
        wrapped.act(_fb_obs(d, _HEADER), _FB_TASK)
    state = wrapped.get_state("default-run", "default-task")
    in_form = {w.value for w in wrapped._v3.ep(state).writes if w.in_form}
    assert in_form == {"CPT 29881; units 1", "2026-12-16"}


def test_unpinned_resumed_save_with_pre_crash_values_goes_to_a_person(tmp_path):
    from openadapt.simplex_transducer import WriteAheadSagaLog

    def unpinned(*actions):
        agent = Mock()
        agent.act.side_effect = list(actions) + [{"type": "done"}] * 6
        return SimplexTransducer(
            agent,
            wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
            config=SupervisorConfig(enable_obligation_compiler=True),
        )

    filled = _fb_dom("CPT 29881; units 1", "2026-12-16")
    first = unpinned(_FB_FILL, _FB_SAVE)
    first.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    first.act(_fb_obs(filled, _HEADER), _FB_TASK)
    # crash; the fresh session repeats the item with no record identity to scope to
    again = unpinned(_FB_FILL, _FB_SAVE)
    again.act(_fb_obs(_fb_dom(), _HEADER), _FB_TASK)
    out = again.act(_fb_obs(filled, _HEADER), _FB_TASK)
    assert getattr(out, "is_abstained", False)
    assert out.raw_action["trap_code"] == "RESUME_DUPLICATE_UNCERTAIN"


@pytest.mark.parametrize("reopened", [False, True])
def test_longer_saved_value_on_screen_does_not_confirm_a_shorter_typed_one(reopened):
    # Grok's case: the screen actually shows "units 12" where "units 1" was typed.
    shown = "Comments: CPT 29881; units 12\nFrom: 2026-12-16"
    dom = _fb_dom("CPT 29881; units 12", "2026-12-16", reopened=reopened)
    receipt = _fb_run(dom, f"{_HEADER}\n{shown}")
    assert receipt is not None  # the run finished
    assert receipt.outcome != ReceiptOutcome.VERIFIED


@pytest.mark.parametrize(
    "form",
    [{"type": "fill_form", "raw_action": {"form_plan": {
         "fields": [{"selector": "#note", "name": "Details", "value": ""}],
         "submit_dom_id": "save"}}},
     {"type": "fill_form", "raw_action": {}, "form_plan": {
         "fields": [{"selector": "#note", "name": "Details", "value": ""}],
         "submit_selector": "#save"}}],
    ids=["dom_id_only", "outer_plan"],
)  # fmt: skip
def test_r30_a_dom_id_or_outer_plan_refuses_a_blank_field(form):
    wrapped, _agent = _wrap(
        form, form, config=SupervisorConfig(enable_obligation_compiler=True)
    )
    action = wrapped.act(_observation(), {"instruction": "Set Details to 'REF-20'."})
    assert action.is_abstained and action.raw_action["trap_code"] == "FORM_PLAN_INVALID"
    assert "blank value" in action.raw_action["reason"]


@pytest.mark.parametrize(
    "form",
    [{"type": "fill_form", "raw_action": {
         "fields": [{"selector": "#note", "name": "Details", "value": "REF-20"}],
         "form_plan": {"fields": [], "submit_selector": "#save"}}},
     {"type": "fill_form", "raw_action": {
         "fields": [{"selector": "#note", "name": "Details", "value": "REF-20"}]},
      "form_plan": {"fields": [], "submit_selector": "#save"}}],
    ids=["raw_plan", "outer_plan"],
)  # fmt: skip
def test_r31_an_empty_nested_plan_never_reads_flat_fields(form):
    wrapped, _agent = _wrap(
        form, form, config=SupervisorConfig(enable_obligation_compiler=True)
    )
    action = wrapped.act(_observation(), {"instruction": "Set Details to 'REF-20'."})
    assert action.is_abstained and action.raw_action["trap_code"] == "FORM_PLAN_INVALID"
    assert "plan has no fields" in action.raw_action["reason"]
