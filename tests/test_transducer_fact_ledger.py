"""Tests for ``openadapt.transducer_fact_ledger`` and its ``SimplexTransducer`` hooks."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from openadapt.simplex_transducer import (
    Obligation,
    ObligationKind,
    SimplexTransducer,
    SupervisorConfig,
    TransducerAction,
    WriteAheadSagaLog,
)
from openadapt.transducer_fact_ledger import (
    FormCommitLatch,
    MonotoneFactLedger,
    frame_digest,
    is_non_gui_modality,
)

#: These tests exercise WAL, reconcile, ledger and cartridge mechanics with
#: bare-boolean verifiers. Under the default rule a save verifies only on a
#: fresh-view read-back that shows every written value (tested in
#: test_transducer_fresh_view.py), so they opt out of it.
_LEGACY_SAVE_RULE = SupervisorConfig(require_fresh_view_for_saves=False)


@dataclass
class _Action:
    type: str
    raw_action: dict[str, Any] = field(default_factory=dict)
    is_commit: bool = False
    target_name: str | None = None
    text: str | None = None


class _Agent:
    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)
        self.interventions: list[dict[str, Any]] = []
        self.calls = 0

    def on_supervisor_intervention(
        self, *, hint: str, delta_note: str, fast_forward_obs: Any = None
    ) -> None:
        self.interventions.append({"hint": hint, "delta_note": delta_note})

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        self.calls += 1
        if not self._script:
            return _Action(type="done")
        return self._script.pop(0)


def _kinds(wrapped: SimplexTransducer, run_id: str, task_id: str) -> list[str]:
    return [n.kind for n in wrapped.get_state(run_id, task_id).intervention_log]


def _explorer(view: str, items: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "window_title": f"File Explorer - {view}",
        "accessibility_tree": {"role": "list", "name": view, "children": items},
        "remaining_steps": 10,
        **extra,
    }


_FACTS = {
    "in_archive": "report.txt is listed in Documents\\Archive",
    "gone_from_documents": "report.txt is no longer listed in Documents",
}


# -- MonotoneFactLedger ---------------------------------------------------


def test_ledger_locks_facts_and_mutation_clears_them() -> None:
    ledger = MonotoneFactLedger()
    assert ledger.record_fact("a", "fact a", 2, "/x#111")
    assert ledger.record_fact("b", "fact b", 3, "/y#222")
    assert ledger.unproven_facts(["a", "b", "c"]) == ["c"]
    assert ledger.record_fact(
        "ref", "reference data", 3, "/z#333", invalidated_on_mutation=False
    )
    cleared = ledger.invalidate_on_mutation(4, commit_index=2, frame_digest="/x#444")
    assert sorted(cleared) == ["a", "b"]
    assert ledger.unproven_facts(["a", "b", "ref"]) == ["a", "b"]


def test_ledger_refuses_proof_from_the_screen_the_change_ran_on() -> None:
    ledger = MonotoneFactLedger()
    ledger.invalidate_on_mutation(1, commit_index=1, frame_digest="/form#abc")
    assert not ledger.record_fact("saved", "saved", 1, "/form#abc")
    assert ledger.record_fact("saved", "saved", 2, "/record#def")


def test_ledger_request_unproven_never_repeats_the_same_ask() -> None:
    ledger = MonotoneFactLedger()
    assert ledger.request_unproven(["a", "b"]) == ["a", "b"]
    assert ledger.request_unproven(["a", "b"]) == []
    ledger.record_fact("a", "a", 2, "/v1#1")
    assert ledger.request_unproven(["a", "b"]) == ["b"]
    assert ledger.request_unproven(["a", "b"]) == []


def test_ledger_verified_commit_is_dropped_by_a_later_mutation() -> None:
    ledger = MonotoneFactLedger()
    ledger.invalidate_on_mutation(1, commit_index=1)
    assert ledger.record_commit_verified(1, 2, tier=1)
    assert ledger.has_verified_commit_without_subsequent_mutation()
    ledger.invalidate_on_mutation(3, commit_index=2)
    assert not ledger.has_verified_commit_without_subsequent_mutation()
    # Verifying an older commit does not vouch for the newer change.
    assert not ledger.record_commit_verified(1, 4, tier=2)
    assert not ledger.has_verified_commit_without_subsequent_mutation()


# -- Two-view File Explorer Catch-22 ----------------------------------------


def test_two_view_check_locks_each_fact_once_and_verifies_without_ping_pong() -> None:
    agent = _Agent(
        [
            _Action(type="drag", is_commit=True, target_name="report.txt"),
            # DONE on the Archive view: only fact 2 is still asked for.
            _Action(type="done"),
            _Action(type="click", target_name="Documents"),
            # DONE on the refreshed Documents view: both facts held.
            _Action(type="done"),
        ]
    )
    wrapped = SimplexTransducer(agent, config=_LEGACY_SAVE_RULE)
    task = {"run_id": "r", "task_id": "explorer", "required_facts": _FACTS}

    a1 = wrapped.act(_explorer("Documents", ["report.txt", "Archive"]), task)
    assert a1.type == "drag"
    a2 = wrapped.act(
        _explorer("Documents\\Archive", ["report.txt"], proven_facts=["in_archive"]),
        task,
    )
    assert a2.type == "click"
    a3 = wrapped.act(
        _explorer("Documents", ["Archive"], proven_facts=["gone_from_documents"]),
        task,
    )
    assert a3.type == "done"
    receipt = wrapped.last_receipt
    assert receipt is not None and receipt.outcome == "VERIFIED"
    assert receipt.oracle_tier == 0
    pending = [i for i in agent.interventions if "facts_pending" in i["delta_note"]]
    assert len(pending) == 1
    assert "gone_from_documents" in pending[0]["hint"]
    assert "still unproven: in_archive" not in pending[0]["hint"]
    assert "VERIFICATION_SUBGOAL" not in _kinds(wrapped, "r", "explorer")


def test_two_view_fact_is_invalidated_by_a_later_mutation() -> None:
    agent = _Agent(
        [
            _Action(type="drag", is_commit=True, target_name="report.txt"),
            # A second move after fact 1 was proven clears it.
            _Action(type="drag", is_commit=True, target_name="notes.txt"),
            _Action(type="done"),
            _Action(type="click", target_name="Archive"),
        ]
    )
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "explorer2", "required_facts": _FACTS}
    wrapped.act(_explorer("Documents", ["report.txt", "notes.txt"]), task)
    wrapped.act(
        _explorer("Documents\\Archive", ["report.txt"], proven_facts=["in_archive"]),
        task,
    )
    ledger = wrapped.get_state("r", "explorer2").fact_ledger
    assert ledger.unproven_facts(_FACTS) == ["in_archive", "gone_from_documents"]
    a3 = wrapped.act(
        _explorer("Documents", ["Archive"], proven_facts=["gone_from_documents"]),
        task,
    )
    assert a3.type == "click"
    pending = [i for i in agent.interventions if "facts_pending" in i["delta_note"]]
    assert pending[-1]["delta_note"] == "facts_pending=in_archive"


# -- A verified commit is not downgraded by a second DONE --------------------


def test_done_does_not_overwrite_an_already_verified_commit() -> None:
    answers = iter([True])

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        return next(answers, False)

    agent = _Agent(
        [
            _Action(type="click", is_commit=True, target_name="Save"),
            _Action(type="click", target_name="Home"),
            _Action(type="done"),
        ]
    )
    wrapped = SimplexTransducer(agent, config=_LEGACY_SAVE_RULE, rung2_verifier=rung2)
    task = {"run_id": "r", "task_id": "flip"}
    wrapped.act({"url": "https://app/form", "remaining_steps": 2}, task)
    wrapped.act({"url": "https://app/record/1", "remaining_steps": 1}, task)
    assert "COMMIT_VERIFIED" in _kinds(wrapped, "r", "flip")
    wrapped.act({"url": "https://app/home", "remaining_steps": 1}, task)
    receipt = wrapped.last_receipt
    assert receipt is not None and receipt.outcome == "VERIFIED"
    assert receipt.oracle_tier == 1
    # A second, memoryless DONE still cannot downgrade the verified commit.
    wrapped.act({"url": "https://app/home", "remaining_steps": 1}, task)
    receipt = wrapped.last_receipt
    assert receipt is not None and receipt.outcome == "VERIFIED"
    outcomes = [r.outcome for r in wrapped.get_state("r", "flip").receipts]
    assert "COMPLETED_UNVERIFIED" not in outcomes


def test_done_after_a_new_mutation_is_not_vouched_by_the_old_verification() -> None:
    answers = iter([True])

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        return next(answers, False)

    agent = _Agent(
        [
            _Action(type="click", is_commit=True, target_name="Save"),
            _Action(type="click", is_commit=True, target_name="Delete"),
            _Action(type="done"),
        ]
    )
    wrapped = SimplexTransducer(agent, rung2_verifier=rung2)
    task = {"run_id": "r", "task_id": "flip2"}
    wrapped.act({"url": "https://app/form", "remaining_steps": 1}, task)
    wrapped.act({"url": "https://app/record/1", "remaining_steps": 1}, task)
    wrapped.act({"url": "https://app/home", "remaining_steps": 1}, task)
    receipt = wrapped.last_receipt
    assert receipt is not None and receipt.outcome == "COMPLETED_UNVERIFIED"


# -- FormCommitLatch ------------------------------------------------------


def test_form_latch_matches_paraphrase_fast_and_ignores_new_content() -> None:
    latch = FormCommitLatch()
    latch.observe_submit(
        "target_name=save note|role=",
        "Patient reports mild headache.",
        step_index=2,
        commit_index=1,
        frame_digest="/note/new#aaa",
    )
    assert latch.match("target_name=save note|role=", "patient reports") is None
    assert latch.confirm("/note/new#aaa") == []
    assert len(latch.confirm("/note/12#bbb")) == 1
    start = time.perf_counter()
    hit = latch.match("target_name=save note|role=", "Mild headache, patient reports")
    assert time.perf_counter() - start < 0.001
    assert hit is not None and hit.commit_index == 1
    assert latch.match("target_name=save note|role=", "Follow up in two weeks") is None
    assert (
        latch.match("target_name=other|role=", "Patient reports mild headache") is None
    )


def test_form_latch_never_arms_without_a_screen_identity() -> None:
    latch = FormCommitLatch()
    latch.observe_submit("k", "note", step_index=1, commit_index=1, frame_digest="")
    assert latch.confirm("/after#1") == []
    assert latch.match("k", "note") is None


def test_five_resubmits_are_intercepted_after_the_first_commit() -> None:
    note = "Patient reports mild headache."
    submit = _Action(type="click", is_commit=True, target_name="Save note")
    agent = _Agent(
        [
            _Action(type="type", text=note),
            submit,
            _Action(type="type", text="Mild headache, patient reports"),
            submit,
            submit,
            submit,
            submit,
        ]
    )
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "thrash", "max_steps": 30}

    def obs(path: str, dom: str) -> dict[str, Any]:
        return {"url": f"https://emr/{path}", "dom_elements": [{"text": dom}]}

    wrapped.act(obs("note/new", "empty form"), task)
    first = wrapped.act(obs("note/new", "form filled"), task)
    assert first.is_commit is True
    wrapped.act(obs("note/12", "saved note"), task)
    calls_before = agent.calls
    blocked = wrapped.act(obs("note/12", "form filled again"), task)
    assert isinstance(blocked, TransducerAction) and blocked.is_abstained
    assert blocked.raw_action["trap_code"] == "FORM_ALREADY_SUBMITTED"
    # One step: the re-submit plus two redirected retries, not five steps.
    assert agent.calls - calls_before == 3
    latched = [k for k in _kinds(wrapped, "r", "thrash") if k == "FORM_COMMIT_LATCHED"]
    assert len(latched) == 2
    assert "Do not submit it again" in agent.interventions[-1]["hint"]


def test_redirected_agent_that_moves_on_is_released() -> None:
    submit = _Action(type="click", is_commit=True, target_name="Save")
    agent = _Agent(
        [
            _Action(type="type", text="first note"),
            submit,
            _Action(type="type", text="first note"),
            submit,
            _Action(type="click", target_name="Next patient"),
        ]
    )
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "moveon"}
    wrapped.act({"url": "https://a/n", "dom_elements": [1]}, task)
    wrapped.act({"url": "https://a/n", "dom_elements": [2]}, task)
    wrapped.act({"url": "https://a/n/1", "dom_elements": [3]}, task)
    out = wrapped.act({"url": "https://a/n/1", "dom_elements": [4]}, task)
    assert out.target_name == "Next patient"


# -- Step-cap grace audit -------------------------------------------------


def test_step_cap_audit_recovers_a_completed_task() -> None:
    agent = _Agent(
        [
            _Action(type="click", is_commit=True, target_name="Submit"),
            _Action(type="scroll"),
        ]
    )
    calls: list[int] = []

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        calls.append(state.step_count)
        return bool(observation.get("saved"))

    wrapped = SimplexTransducer(agent, config=_LEGACY_SAVE_RULE, rung2_verifier=rung2)
    task = {"run_id": "r", "task_id": "cap", "max_steps": 2}
    wrapped.act({"url": "https://a/form"}, task)
    wrapped.act({"url": "https://a/form"}, task)
    agent_calls = agent.calls
    receipt = wrapped.finalize_on_step_cap({"url": "https://a/form", "saved": 1}, task)
    assert receipt.outcome == "VERIFIED"
    assert receipt.commit_index == 1
    assert agent.calls == agent_calls
    state = wrapped.get_state("r", "cap")
    assert wrapped.wal.is_commit_verified("r", "cap", 1)
    assert state.fact_ledger.has_verified_commit_without_subsequent_mutation()


def test_step_cap_audit_defaults_to_uncertain_when_nothing_holds() -> None:
    agent = _Agent([_Action(type="click", is_commit=True, target_name="Submit")])
    wrapped = SimplexTransducer(agent, rung2_verifier=lambda o, t, s: False)
    task = {"run_id": "r", "task_id": "cap2", "required_facts": ["saved"]}
    wrapped.act({"url": "https://a/form"}, task)
    receipt = wrapped.finalize_on_step_cap({"url": "https://a/form"}, task)
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True
    assert "unproven facts: saved" in receipt.reason
    assert agent.calls == 1


def test_step_cap_verifies_when_rung2_holds_and_all_facts_are_proven() -> None:
    agent = _Agent([_Action(type="click", is_commit=True, target_name="Move")])
    calls: list[int] = []

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        calls.append(state.step_count)
        return True

    wrapped = SimplexTransducer(agent, config=_LEGACY_SAVE_RULE, rung2_verifier=rung2)
    task = {"run_id": "r", "task_id": "cap3", "required_facts": ["moved"]}
    wrapped.act(_explorer("Documents", ["a.txt"]), task)
    receipt = wrapped.finalize_on_step_cap(
        _explorer("Archive", ["a.txt"], proven_facts=["moved"]), task
    )
    assert receipt.outcome == "VERIFIED"
    assert receipt.oracle_tier == 1
    assert len(calls) == 1
    assert wrapped.wal.is_commit_verified("r", "cap3", 1)


def test_step_cap_verifies_when_rung3_holds_and_all_facts_are_proven() -> None:
    agent = _Agent([_Action(type="click", is_commit=True, target_name="Move")])
    wrapped = SimplexTransducer(
        agent,
        config=_LEGACY_SAVE_RULE,
        rung3_verifier=lambda o, t, s: {"verified": True},
        rung2_verifier=lambda o, t, s: False,
    )
    task = {"run_id": "r", "task_id": "cap3-r3", "required_facts": ["moved"]}
    wrapped.act(_explorer("Documents", ["a.txt"]), task)
    receipt = wrapped.finalize_on_step_cap(
        _explorer("Archive", ["a.txt"], proven_facts=["moved"]), task
    )
    assert receipt.outcome == "VERIFIED"
    assert receipt.oracle_tier == 2


def test_step_cap_facts_proven_without_an_end_state_verifier_are_not_verified() -> None:
    """Facts seen along the way do not prove the end state of an unfinished run."""
    agent = _Agent([_Action(type="click", is_commit=True, target_name="Move")])
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "cap3-noverifier", "required_facts": ["moved"]}
    wrapped.act(_explorer("Documents", ["a.txt"]), task)
    receipt = wrapped.finalize_on_step_cap(
        _explorer("Archive", ["a.txt"], proven_facts=["moved"]), task
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True
    assert "no Rung 2 or Rung 3 verifier attached" in receipt.reason
    assert not wrapped.wal.is_commit_verified("r", "cap3-noverifier", 1)


def test_step_cap_ignores_a_passing_verification_frame_without_a_verifier() -> None:
    agent = _Agent([_Action(type="click", is_commit=True, target_name="Submit")])
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "cap-frame"}
    wrapped.act({"url": "https://a/form"}, task)
    receipt = wrapped.finalize_on_step_cap(
        {
            "url": "https://a/form",
            "verification_frame": {
                "is_editable": False,
                "is_toast": False,
                "has_delta": True,
                "record_status": "Submitted",
                "separate_session": True,
            },
        },
        task,
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True
    assert not wrapped.wal.is_commit_verified("r", "cap-frame", 1)


def test_step_cap_after_earlier_saves_with_unproven_facts_is_not_verified() -> None:
    """HealthAdminBench Wave 2.1 shape: the agent saved twice and each save was
    verified mid-run, then it ran out of steps before DONE. A required fact is
    still unproven, so the step-cap receipt must not be VERIFIED, and the
    end-state check is not consulted again."""
    agent = _Agent(
        [
            _Action(type="type", text="CO-50 triage note"),
            _Action(type="click", is_commit=True, target_name="Submit disposition"),
            _Action(type="click", target_name="Next denial"),
            _Action(type="click", is_commit=True, target_name="Save note"),
            _Action(type="click", target_name="Fax queue"),
        ]
    )
    calls: list[int] = []

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        calls.append(state.step_count)
        return True

    wrapped = SimplexTransducer(agent, config=_LEGACY_SAVE_RULE, rung2_verifier=rung2)
    task = {
        "run_id": "r",
        "task_id": "hab-stepcap",
        "max_steps": 5,
        "required_facts": ["disposition_saved", "fax_sent"],
    }
    for i in range(5):
        wrapped.act({"url": f"https://emr/denied/{i}", "dom_elements": [i]}, task)
    state = wrapped.get_state("r", "hab-stepcap")
    assert state.next_commit_index > 2, "the agent made two saves"
    assert wrapped.wal.is_commit_verified("r", "hab-stepcap", 1)
    calls.clear()
    receipt = wrapped.finalize_on_step_cap(
        {"url": "https://emr/fax", "proven_facts": ["disposition_saved"]}, task
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True
    assert "unproven facts: fax_sent" in receipt.reason
    assert calls == []


# -- Non-GUI modality -----------------------------------------------------


def test_is_non_gui_modality_needs_positive_evidence() -> None:
    assert is_non_gui_modality({"modality": "cli"})
    assert is_non_gui_modality({"stdout": "200 OK"})
    assert is_non_gui_modality({"raw_observation": {"tool_result": {"id": 1}}})
    assert not is_non_gui_modality({"stdout": "x", "screenshot": b"png"})
    assert not is_non_gui_modality({"tool_result": "x", "accessibility_tree": {"a": 1}})
    assert not is_non_gui_modality({"modality": "web", "stdout": "x"})
    # No channel at all is unknown, so supervision stays on.
    assert not is_non_gui_modality({"surface": "s1"})
    assert not is_non_gui_modality(None)


def test_cli_task_gets_no_gui_nudges_but_receipt_stays_honest() -> None:
    agent = _Agent(
        [
            _Action(
                type="tool_call",
                raw_action={"http_method": "POST", "resource": "Observation"},
            ),
            _Action(type="done"),
        ]
    )
    wrapped = SimplexTransducer(agent)
    task = {
        "run_id": "r",
        "task_id": "cli",
        "obligations": [
            Obligation(obligation_id="ob", kind=ObligationKind.RECORD, target="x")
        ],
    }
    wrapped.act({"modality": "cli", "remaining_steps": 10}, task)
    out = wrapped.act({"stdout": "201 Created", "remaining_steps": 9}, task)
    assert out.type == "done"
    assert agent.interventions == []
    receipt = wrapped.last_receipt
    assert receipt is not None and receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.effect_passed is False and receipt.delivery_uncertain is True


def test_cli_stall_stays_quiet_while_gui_stall_nudges() -> None:
    def run(observation: dict[str, Any]) -> list[str]:
        step = _Action(type="click", raw_action={"selector": "#same"})
        agent = _Agent([step] * 10)
        wrapped = SimplexTransducer(agent)
        task = {"run_id": "r", "task_id": "stall"}
        for _ in range(8):
            wrapped.act(dict(observation), task)
        return _kinds(wrapped, "r", "stall")

    assert "NO_PROGRESS_LOOP" in run({"raw_observation": {"dom_elements": []}})
    assert "NO_PROGRESS_LOOP" not in run(
        {"raw_observation": {"terminal_output": "same"}}
    )


# -- VERIFICATION_SUBGOAL wording -------------------------------------------


def test_verification_subgoal_hint_has_no_toast_wording() -> None:
    agent = _Agent(
        [
            _Action(type="click", is_commit=True, target_name="Save"),
            _Action(type="done"),
            _Action(type="click", target_name="Open record"),
        ]
    )
    wrapped = SimplexTransducer(agent, config=SupervisorConfig())
    task = {
        "run_id": "r",
        "task_id": "toast",
        "obligations": [
            Obligation(obligation_id="ob", kind=ObligationKind.RECORD, target="x")
        ],
    }
    wrapped.act({"surface": "s1", "remaining_steps": 10}, task)
    wrapped.act({"surface": "s1", "remaining_steps": 9}, task)
    notes = [
        n
        for n in wrapped.get_state("r", "toast").intervention_log
        if n.kind == "VERIFICATION_SUBGOAL"
    ]
    assert len(notes) == 1
    assert "toast" not in notes[0].hint.lower()
    assert "confirm the saved state in the relevant view before finishing" in (
        notes[0].hint
    )


def test_frame_digest_hashes_desktop_trees_and_changes_with_content() -> None:
    a = frame_digest(_explorer("Documents", ["a.txt"]))
    b = frame_digest(_explorer("Documents", []))
    assert a and b and a != b and "#" in a
    assert frame_digest({"url": "https://x/y?z=1"}) == "/y"
    assert frame_digest({}) == ""


def test_finalize_on_step_cap_does_not_promote_intermediate_commit_without_end_verifier():
    """Hitting max_steps after an intermediate verified commit must not stamp VERIFIED."""
    from openadapt.simplex_transducer import SimplexTransducer

    class _StubAgent:
        def act(self, obs, task, history=None):
            return {"type": "click", "target": "save", "is_commit": True}

    def _rung2(obs, task, state):
        # End-state check returns False when task is still unfinished.
        return "finished" in str(obs.get("dom", ""))

    tr = SimplexTransducer(_StubAgent(), rung2_verifier=_rung2)
    task = {"task_id": "stepcap-intermediate-1"}
    tr.act({"dom": "<div>step 1</div>", "run_id": "r1"}, task)
    state = tr.get_state("r1", "stepcap-intermediate-1")
    tr._mark_verified(state, 1, tier=1)
    # Now agent hits max_steps without calling done; end-state rung2 returns False.
    receipt = tr.finalize_on_step_cap(
        {"dom": "<div>still working</div>", "run_id": "r1"}, task
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True


# -- Step cap with no save ------------------------------------------------


def test_step_cap_without_any_commit_is_not_verified_by_rung2() -> None:
    """An end-state check cannot vouch for a save the episode never made."""
    agent = _Agent([_Action(type="click", target_name="Open chart")])
    calls: list[int] = []

    def rung2(observation: Any, task: Any, state: Any) -> bool:
        calls.append(state.step_count)
        return True

    wrapped = SimplexTransducer(agent, rung2_verifier=rung2)
    task = {"run_id": "r", "task_id": "cap-nocommit", "max_steps": 1}
    wrapped.act({"url": "https://a/list"}, task)
    receipt = wrapped.finalize_on_step_cap({"url": "https://a/list"}, task)
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.delivery_uncertain is True
    assert receipt.commit_index == 0
    assert "before any save" in receipt.reason
    assert calls == []
    assert not wrapped.wal.is_commit_verified("r", "cap-nocommit", 1)


def test_step_cap_without_any_commit_ignores_proven_facts() -> None:
    agent = _Agent([_Action(type="click", target_name="Archive")])
    wrapped = SimplexTransducer(agent)
    task = {"run_id": "r", "task_id": "cap-nocommit-facts", "required_facts": ["moved"]}
    wrapped.act(_explorer("Documents", ["a.txt"]), task)
    receipt = wrapped.finalize_on_step_cap(
        _explorer("Archive", ["a.txt"], proven_facts=["moved"]), task
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"


def test_step_cap_after_resumed_commit_can_still_verify(tmp_path: Any) -> None:
    """A commit written by an earlier process counts as a save to verify."""
    wal_path = tmp_path / "session.wal"
    first = SimplexTransducer(
        _Agent([_Action(type="click", is_commit=True, target_name="Submit")]),
        wal=WriteAheadSagaLog(wal_path),
        config=_LEGACY_SAVE_RULE,
    )
    task = {"run_id": "r", "task_id": "cap-resume", "max_steps": 1}
    first.act({"url": "https://a/form"}, task)

    resumed = SimplexTransducer(
        _Agent([_Action(type="scroll")]),
        wal=WriteAheadSagaLog(wal_path),
        config=_LEGACY_SAVE_RULE,
        rung2_verifier=lambda o, t, s: bool(o.get("saved")),
    )
    receipt = resumed.finalize_on_step_cap({"url": "https://a/form", "saved": 1}, task)
    assert receipt.outcome == "VERIFIED"
    assert receipt.commit_index == 1


def test_step_cap_is_not_verified_while_compiled_obligations_are_open() -> None:
    """A passing end-state check at the step cap must not stamp VERIFIED while
    obligations compiled from the instruction are still unverified."""
    from openadapt.simplex_transducer import SupervisorConfig

    class _StubAgent:
        def act(self, obs, task, history=None):
            return {"type": "click", "target": "save", "is_commit": True}

    calls: list[int] = []

    def _rung2(obs, task, state):
        calls.append(state.step_count)
        return True

    tr = SimplexTransducer(
        _StubAgent(),
        # The fresh-view rule refuses this bare-boolean check on its own (see
        # test_transducer_fresh_view.py); this test covers the guard without it.
        config=SupervisorConfig(
            enable_obligation_compiler=True, require_fresh_view_for_saves=False
        ),
        rung2_verifier=_rung2,
    )
    task = {
        "run_id": "r1",
        "task_id": "stepcap-open-obligations",
        "instruction": "Set the Status of request 'REF-4471-09' to 'Closed'.",
    }
    tr.act({"dom": "<div>worklist</div>", "run_id": "r1"}, task)
    state = tr.get_state("r1", "stepcap-open-obligations")
    assert tr._v3.ep(state).obligations, "the instruction compiles obligations"
    receipt = tr.finalize_on_step_cap(
        {"dom": "<div>worklist</div>", "run_id": "r1"}, task
    )
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert "unverified obligation" in receipt.reason
    assert calls == []


def _r32_plan(submit: str, value: str) -> dict[str, Any]:
    field = {"selector": "#r", "name": "Rate", "value": value}
    plan = {"fields": [field], "submit_selector": submit}
    return {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}


def _r32_latched(first: dict[str, Any], again: dict[str, Any]) -> bool:
    from openadapt.transducer_fact_ledger import submit_control_key, submit_text

    latch = FormCommitLatch()
    latch.observe_submit(
        submit_control_key(first),
        submit_text(first),
        step_index=1,
        commit_index=1,
        frame_digest="/form#1",
    )
    assert len(latch.confirm("/saved#2")) == 1
    return latch.match(submit_control_key(again), submit_text(again)) is not None


@pytest.mark.parametrize(
    ("first", "again"),
    [("123 mmol/L/day", "123 Mmol/L/day"), ("123 €", "123 £"), ("€123", "£123"),
     ("1/2 mg", "1/2 Mg"), ("5 mW", "5 MW")],
)  # fmt: skip
def test_r32_the_form_latch_reads_quantities_as_every_check_does(
    first: str, again: str
) -> None:
    assert not _r32_latched(_r32_plan("#save", first), _r32_plan("#save", again))
    assert _r32_latched(_r32_plan("#save", first), _r32_plan("#save", first))


def test_r32_a_plans_submit_control_is_part_of_its_key() -> None:
    from openadapt.transducer_fact_ledger import submit_control_key

    draft, publish = _r32_plan("#save-draft", "5"), _r32_plan("#publish", "5")
    assert submit_control_key(draft) != submit_control_key(publish)
    assert not _r32_latched(draft, publish)
    assert _r32_latched(_r32_plan("#save", "5"), _r32_plan("#save", "5"))
    by_id = {"type": "fill_form", "submit_dom_id": "publish", "fields": []}
    assert "publish" in submit_control_key(by_id)
