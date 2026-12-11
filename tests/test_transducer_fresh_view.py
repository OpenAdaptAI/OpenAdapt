"""A save verifies only on a fresh view that shows every value asked to be written.

Two rules, tested together because each one alone lets a wrong VERIFIED out:

1. Only the values the instruction asks to be written or set (and the record
   they go to) are required. Facts mentioned in the instruction or in a
   document are not, so they neither block nor grant VERIFIED.
2. VERIFIED for a save needs a read-back of the saved record from a fresh
   view (a recorded server fetch or a separate session) on which the strict
   matcher proves every required value.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from openadapt.simplex_transducer import (
    AppCartridge,
    AtomicCartridgeStore,
    SimplexTransducer,
    SupervisorConfig,
)
from openadapt.transducer_fresh_view import (
    ObservedFetch,
    evaluate_reopened_record,
    evaluate_save_evidence,
    fresh_view_from_observed,
    readback_refusal,
)
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
    merge_obligations_from_document,
)
from openadapt.transducer_write_intents import compile_write_obligations

FRESH = {
    "kind": "server_reload",
    "fetches": [
        {
            "method": "GET",
            "url": "https://app.test/api/record/Delta%20Co",
            "status": 200,
        }
    ],
}
INSTRUCTION = "Open the record named 'Delta Co' and set Dose to '5'. Save it."
MATCH = "Name: Delta Co\nDose: 5\nStatus: Active"
MISMATCH = "Name: Delta Co\nDose: 50 mg\nStatus: Active"
WRONG_RECORD = "Name: Echo Co\nDose: 5\nStatus: Active"


def _writes(text: str) -> list[tuple[str, str, str]]:
    return [
        (o.kind, o.label, o.expected_value) for o in compile_write_obligations(text)
    ]


# -- rule 1: what the instruction asks to be written --------------------------


def test_letter_facts_compile_to_nothing() -> None:
    letter = (
        "Dear team,\n"
        "Invoice INV-3301 for $2,480.00 dated 2026-04-02 is still open; our previous "
        "number was AC-1192 and our new one is AC-2210. Call 555-0134 or write to "
        'billing@example.org. In the words of our founder, "service first".\n'
        "Please update our records to the new address.\nRegards, Lee"
    )
    assert _writes(letter) == []


def test_form_lines_without_a_write_request_compile_to_nothing() -> None:
    form = (
        "INTAKE FORM\nName: Kim Park\nPhone: +1-555-0109\nDate of birth: 1984-02-11\n"
        "Requested plan: Gold\nAmount due: $120.00\nReference: REF-77-1"
    )
    assert _writes(form) == []


def test_instruction_with_pasted_document_keeps_only_the_writes() -> None:
    text = (
        "Set the Plan of the member 'M-204' to 'Gold' as the form below requests.\n\n"
        "INTAKE FORM\nMember: M-204\nPhone: +1-555-0109\nRequested plan: Gold\n"
        "Previous plan: Silver\nSigned 2026-03-09, fee $45.00"
    )
    assert _writes(text) == [
        ("write", "Plan", "Gold"),
        ("record_identity", "record", "M-204"),
    ]


def test_old_value_in_from_to_is_not_a_write() -> None:
    assert _writes("Change the Status of ticket 'T-9' from 'Open' to 'Closed'.") == [
        ("write", "Status", "Closed")
    ]
    assert _writes("Move it from the 'Bulk' category to 'Retail'.") == [
        ("write", "category", "Retail")
    ]


def test_numbered_list_under_a_write_request_is_written() -> None:
    text = "Create a new vendor with these values:\n\n1. Vendor Name: Kestrel\n2. Region: North"
    assert _writes(text) == [
        ("write", "Vendor Name", "Kestrel"),
        ("write", "Region", "North"),
    ]


def test_apostrophe_does_not_open_a_quote() -> None:
    assert _writes("Set the vendor's Homepage to 'https://k.example'.") == [
        ("write", "Homepage", "https://k.example")
    ]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Type 'Lead' into the Role field.", ("write", "Role", "Lead")),
        ("Pick 'Gold' as the Tier.", ("write", "Tier", "Gold")),
        ("The Region should be 'North'.", ("write", "Region", "North")),
        ("Set Discount Percent to 12.", ("write", "Discount Percent", "12")),
        ("Tick the 'Priority' checkbox.", ("write", "Priority", "1")),
        ("Uncheck 'Active'.", ("write", "Active", "0")),
        (
            'Enter the comments exactly as: "CPT 29881; units 1" and the start '
            "date 2026-12-16.",
            ("write", "start date", "2026-12-16"),
        ),
        ("Enter the remarks as 'Call first'.", ("write", "remarks", "Call first")),
        ("Set the due date to 2026-12-01.", ("write", "due date", "2026-12-01")),
    ],
)
def test_write_phrasings(text: str, expected: tuple[str, str, str]) -> None:
    assert expected in _writes(text)


def test_natural_enter_phrasing_compiles_both_writes_and_no_identity_facts() -> None:
    assert _writes(
        "For Ada Quill, date of birth 1959-08-03, enter the comments exactly as: "
        '"CPT 29881; units 1" and the start date 2026-12-16. Save it.'
    ) == [
        ("write", "comments", "CPT 29881; units 1"),
        ("write", "start date", "2026-12-16"),
    ]
    # A label after "First entry:" is not a write; a date only mentioned is not.
    assert _writes(
        "Add two entries, each with the comments exactly as: 'A-1 note'. "
        "First entry: 'A-1 note'. Invoice dated 2026-04-02 is open."
    ) == [("write", "comments", "A-1 note")]
    # A later step with a number is not a field to write.
    assert _writes("Set Priority to 'High' and assign ticket 4421.") == [
        ("write", "Priority", "High")
    ]
    assert _writes("Set Status to 'Closed' and call extension 4421.") == [
        ("write", "Status", "Closed")
    ]
    assert _writes("Change the date from 2026-01-01 to 2026-12-16.") == [
        ("write", "date", "2026-12-16")
    ]


def test_a_comparison_after_a_write_is_not_a_field_to_write() -> None:
    for tail in (
        "the balance exceeds 500",
        "the total is greater than 100",
        "the status equals active",
    ):
        assert _writes(f"Set Status to 'Closed' and {tail}.") == [
            ("write", "Status", "Closed")
        ]
    assert _writes(
        'Enter the comments exactly as: "CPT 29881; units 1" and the start date '
        "2026-12-16."
    ) == [
        ("write", "comments", "CPT 29881; units 1"),
        ("write", "start date", "2026-12-16"),
    ]


def test_document_facts_are_tracked_but_never_required() -> None:
    merged = merge_obligations_from_document(
        compile_write_obligations(INSTRUCTION),
        "Fax cover: authorization AUTH-48213, 2026-05-01.",
    )
    facts = [o for o in merged if "document" in o.label]
    assert facts and not any(o.required for o in facts)
    assert [o.expected_value for o in merged if o.required] == ["5", "Delta Co"]


# -- the strict matcher on written values -------------------------------------


@pytest.mark.parametrize(
    "readback, ok",
    [
        ("Dose: 5", True),
        ("Dose: 5 mg", True),
        ("Dose: 50 mg", False),
        ("Dose: 0.5", False),
        ("Previous Dose: 5\nDose: 50 mg", False),
        ("Notes: dose 5 was entered", False),
    ],
)
def test_five_never_matches_fifty_mg(readback: str, ok: bool) -> None:
    obligations = [o for o in compile_write_obligations("Set Dose to '5'.")]
    assert diff_readback_against_obligations(obligations, readback).all_verified is ok


def test_a_free_text_value_with_a_semicolon_is_the_whole_line() -> None:
    [ob] = compile_write_obligations(
        'Set Remarks to: "Ships Monday; call first." Save.'
    )
    assert diff_readback_against_obligations(
        [ob], "Remarks: Ships Monday; call first."
    ).all_verified
    [ob] = compile_write_obligations(
        'Set Remarks to: "Ships Monday; call first." Save.'
    )
    assert not diff_readback_against_obligations(
        [ob], "Remarks: Ships Monday"
    ).all_verified
    [ob] = compile_write_obligations('Set Remarks to: "Ships Monday" Save.')
    assert not diff_readback_against_obligations(
        [ob], "Remarks: Ships Monday; call first."
    ).all_verified


def test_label_variant_must_share_a_word_and_be_the_whole_field() -> None:
    [ob] = compile_write_obligations("Set Default Currency to 'EUR'.")
    assert diff_readback_against_obligations([ob], "Billing Currency: EUR").all_verified
    [ob] = compile_write_obligations("Set Default Currency to 'EUR'.")
    assert not diff_readback_against_obligations([ob], "Price List: EUR").all_verified
    [ob] = compile_write_obligations("Set Default Currency to 'EUR'.")
    assert not diff_readback_against_obligations(
        [ob], "Billing Currency: EUR (pending)"
    ).all_verified


# -- rule 2: the fresh-view save check ------------------------------------------


def _obligations(text: str = INSTRUCTION) -> list[CompiledFieldObligation]:
    return compile_write_obligations(text)


URL = "https://app.test/api/record/Delta%20Co"


def _seen(
    *, session: str = "", method: str = "GET", status: int = 200, cached: bool = False
) -> list[ObservedFetch]:
    return [ObservedFetch(method, URL, status, time.time(), cached, session)]


@pytest.mark.parametrize(
    "result, observed, why",
    [
        (True, _seen(), "no read-back"),
        ({"verified": True, "readback_text": MATCH}, None, "not a fresh view"),
        # A caller-supplied fresh view, however well formed, is ignored.
        (
            {"verified": True, "readback_text": MATCH, "fresh_view": FRESH},
            None,
            "not a fresh view",
        ),
        (
            {
                "readback_text": MATCH,
                "fresh_view": {"kind": "separate_session", "session": "s"},
            },
            [],
            "not a fresh view",
        ),
        ({"readback_text": MATCH}, _seen(status=304), "not a fresh view"),
        ({"readback_text": MATCH}, _seen(method="POST"), "not a fresh view"),
        ({"readback_text": MATCH}, _seen(cached=True), "not a fresh view"),
        ({"verified": False, "readback_text": MATCH}, _seen(), "refused"),
        ({"readback_text": MATCH, "is_editable": True}, _seen(), "editable"),
        ({"readback_text": MATCH, "is_toast": True}, _seen(), "toast"),
        ({"readback_text": MISMATCH}, _seen(), "doesn't show"),
        ({"readback_text": WRONG_RECORD}, _seen(), "doesn't show"),
    ],
)
def test_save_evidence_refusals(result: Any, observed: Any, why: str) -> None:
    verdict = evaluate_save_evidence(_obligations(), result, observed)
    assert not verdict.ok and why in verdict.reason


def test_save_evidence_accepts_an_observed_reload_and_a_separate_session() -> None:
    verdict = evaluate_save_evidence(_obligations(), {"readback_text": MATCH}, _seen())
    assert verdict.ok and verdict.fresh_view.kind == "server_reload"
    verdict = evaluate_save_evidence(
        _obligations(),
        {"readback_text": MATCH},
        _seen(session="audit-7"),
        agent_session="agent",
    )
    assert verdict.ok and verdict.fresh_view.kind == "separate_session"
    assert fresh_view_from_observed(
        _seen(session="agent"), agent_session="agent"
    ).kind == ("server_reload")


def test_document_facts_alone_never_grant_verified() -> None:
    facts = merge_obligations_from_document(
        [], "Authorization AUTH-48213 approved 2026-05-01."
    )
    readback = "Authorization: AUTH-48213\nDate: 2026-05-01"
    verdict = evaluate_save_evidence(facts, {"readback_text": readback}, _seen())
    assert not verdict.ok and "names no value to write" in verdict.reason


def test_unsaved_document_fact_never_blocks() -> None:
    text = (
        INSTRUCTION + "\n\nLetter: our account AC-5521 owes $310.00 since 2026-01-09; "
        'our motto is "quality first".'
    )
    verdict = evaluate_save_evidence(
        _obligations(text), {"readback_text": MATCH}, _seen()
    )
    assert verdict.ok


# -- every entry point that can verify a save -------------------------------------

#: (verifier result, whether the runtime's observer sees a server read while
#: the check runs).
EVIDENCE = {
    "no_fresh_view": ({"verified": True, "readback_text": MATCH}, False),
    "fabricated_fresh_view": (
        {"verified": True, "readback_text": MATCH, "fresh_view": FRESH},
        False,
    ),
    "fresh_mismatch": ({"verified": True, "readback_text": MISMATCH}, True),
    "fresh_wrong_record": ({"verified": True, "readback_text": WRONG_RECORD}, True),
    "fresh_match": ({"verified": True, "readback_text": MATCH}, True),
}


class _Observer:
    """Stands in for the runtime's network observer."""

    agent_session = "agent"

    def __init__(self) -> None:
        self.fetches: list[ObservedFetch] = []

    def see(self, session: str = "") -> None:
        self.fetches.append(ObservedFetch("GET", URL, 200, time.time(), False, session))

    def fetches_between(self, start: float, end: float) -> list[ObservedFetch]:
        return [f for f in self.fetches if start <= f.at <= end]


def _observed(answer: Any, observer: _Observer, session: str = "") -> Any:
    """A check that the observer sees reload the record (in ``session``, or
    the agent's own when empty) and that answers ``answer``."""

    def check(*_args: Any) -> Any:
        observer.see(session)
        return dict(answer) if isinstance(answer, dict) else answer

    return check


class _Agent:
    def __init__(self, actions: list[dict[str, Any]]) -> None:
        self.actions = list(actions)

    def act(self, observation: Any, task: Any, history: Any = None) -> dict[str, Any]:
        return self.actions.pop(0) if self.actions else {"type": "done"}


def _commit() -> dict[str, Any]:
    return {"type": "click", "target_name": "Save", "is_commit": True}


def _task(name: str) -> dict[str, Any]:
    return {"run_id": "r", "task_id": name, "instruction": INSTRUCTION, "max_steps": 10}


def _frame(evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "is_editable": False,
        "is_toast": False,
        "has_delta": True,
        "record_status": "Saved",
        **evidence,
    }


def _run(entry: str, variant: str, tmp_path: Path) -> list[str]:
    result, observe = EVIDENCE[variant]
    observer = _Observer()
    calls = {"n": 0}

    def answer() -> Any:
        if observe:
            observer.see()
        return result

    def late(_o: Any, _t: Any, _s: Any) -> Any:
        # Refuses at the first (mid-episode) call, answers at DONE.
        calls["n"] += 1
        return answer() if calls["n"] > 1 else {"verified": False}

    def always(_o: Any, _t: Any, _s: Any) -> Any:
        return answer()

    options: dict[str, Any] = {"fetch_observer": observer}
    obs_done: dict[str, Any] = {"url": "https://app.test/record"}
    if entry == "rung2_done":
        options["rung2_verifier"] = late
    elif entry == "rung2_reconcile":
        options["rung2_verifier"] = always
    elif entry == "rung3_done":
        options["rung3_verifier"] = late
    elif entry == "verification_frame":
        if observe:
            observer.see()  # seen, but not during a check the runtime ran
        obs_done["verification_frame"] = _frame(result)
    elif entry == "reopen_executor":
        store = AtomicCartridgeStore(tmp_path / "cart.json")
        store.merge_cartridge(
            AppCartridge("default", reopen_paths={"rec": [{"op": "open"}]})
        )
        options["cartridge_store"] = store
        options["reopen_executor"] = lambda _steps, _o, _s: _frame(answer())
    elif entry == "step_cap_rung2":
        options["rung2_verifier"] = late
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "done"}, {"type": "done"}]), **options
    )
    task = _task(entry)
    tr.act({"url": "https://app.test/record"}, task)
    if entry.startswith("step_cap"):
        calls["n"] += 1
        tr.finalize_on_step_cap(obs_done, task)
    else:
        for _ in range(3):
            tr.act(dict(obs_done), task)
    return [str(r.outcome) for r in tr.get_state("r", entry).receipts]


CARRIED_FRAMES = ("verification_frame",)
ENTRIES = (
    "rung2_done",
    "rung2_reconcile",
    "rung3_done",
    "verification_frame",
    "reopen_executor",
    "step_cap_rung2",
    # No "step_cap_frame": since #2900 a verification frame never verifies at
    # the step cap; only an attached Rung 2 or Rung 3 verifier can.
)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("variant", sorted(EVIDENCE))
def test_every_entry_point_verifies_only_on_a_fresh_matching_read(
    entry: str, variant: str, tmp_path: Path
) -> None:
    outcomes = _run(entry, variant, tmp_path)
    # A frame carried in an observation was not produced by a check the
    # runtime ran, so no fetch can be tied to it: it never verifies a save.
    expected = variant == "fresh_match" and entry not in CARRIED_FRAMES
    assert ("VERIFIED" in outcomes) is expected, (
        entry,
        variant,
        outcomes,
    )


def test_facts_proven_across_views_do_not_verify_a_save() -> None:
    facts = {"saved": "record saved", "listed": "record listed"}

    def run(config: SupervisorConfig) -> list[str]:
        tr = SimplexTransducer(_Agent([_commit(), {"type": "done"}]), config=config)
        task = {
            "run_id": "r",
            "task_id": "facts",
            "instruction": INSTRUCTION,
            "required_facts": list(facts),
        }
        tr.act({"url": "https://app.test/form"}, task)
        tr.act(
            {
                "url": "https://app.test/list",
                "raw_observation": {"proven_facts": facts},
            },
            task,
        )
        return [str(r.outcome) for r in tr.get_state("r", "facts").receipts]

    assert "VERIFIED" not in run(SupervisorConfig())
    assert "VERIFIED" in run(SupervisorConfig(require_fresh_view_for_saves=False))


def test_a_verified_receipt_without_evidence_is_withheld() -> None:
    tr = SimplexTransducer(_Agent([_commit()]))
    tr.act({"url": "https://app.test/form"}, _task("backstop"))
    state = tr.get_state("r", "backstop")
    receipt = tr._emit_receipt(
        state=state, outcome="VERIFIED", oracle_tier=1,
        observed_effect_strength="independent_session", authorization_passed=True,
        identity_passed=True, postcondition_passed=True, effect_passed=True,
        delivery_uncertain=False, commit_index=1, reason="claimed",
    )  # fmt: skip
    assert receipt.outcome == "COMPLETED_UNVERIFIED"
    assert receipt.reason.startswith("VERIFIED withheld")


def _claim(tr: SimplexTransducer, state: Any) -> str:
    receipt = tr._emit_receipt(
        state=state, outcome="VERIFIED", oracle_tier=1,
        observed_effect_strength="independent_session", authorization_passed=True,
        identity_passed=True, postcondition_passed=True, effect_passed=True,
        delivery_uncertain=False, commit_index=max(1, state.next_commit_index - 1),
        reason="claimed",
    )  # fmt: skip
    return str(receipt.outcome)


def test_evidence_for_an_earlier_commit_does_not_cover_a_later_one() -> None:
    observer = _Observer()
    answers = [EVIDENCE["fresh_match"][0]]

    def rung2(_o: Any, _t: Any, _s: Any) -> Any:
        if answers:
            observer.see()
            return answers.pop(0)
        return {"verified": False}

    tr = SimplexTransducer(
        _Agent(
            [
                _commit(),
                {"type": "click"},
                {
                    "type": "click",
                    "target_name": "Save",
                    "is_commit": True,
                    "text": "second",
                },
            ]
        ),
        rung2_verifier=rung2,
        fetch_observer=observer,
    )
    task = _task("two-commits")
    tr.act({"url": "https://app.test/record"}, task)
    tr.act({"url": "https://app.test/record"}, task)  # reconcile admits commit 1
    state = tr.get_state("r", "two-commits")
    assert state.save_evidence_commit == 1
    assert _claim(tr, state) == "VERIFIED"
    tr.act({"url": "https://app.test/record"}, task)  # commit 2
    assert len(state.saga_commits) == 2
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_no_save_no_gate() -> None:
    tr = SimplexTransducer(_Agent([{"type": "click"}]))
    tr.act({"url": "https://app.test/form"}, _task("read-only"))
    assert not tr._save_gate_applies(tr.get_state("r", "read-only"))


def test_an_imperative_request_inside_a_document_compiles_and_can_only_block() -> None:
    # Known limit: a pasted document that itself asks for a write with a quoted
    # value is read as a write. It can hold a run (the record won't show it),
    # but it can't verify one on its own.
    text = (
        INSTRUCTION + "\n\nLetter: please change the Delivery Address to '9 Quay St'."
    )
    obligations = compile_write_obligations(text)
    assert ("write", "Delivery Address", "9 Quay St") in [
        (o.kind, o.label, o.expected_value) for o in obligations
    ]
    assert not evaluate_save_evidence(obligations, {"readback_text": MATCH}, _seen()).ok


def test_a_fabricated_fresh_view_is_refused_end_to_end() -> None:
    """A verifier that invents a well-formed fresh view, with a matching
    read-back, gets no VERIFIED: the runtime saw no server read."""

    fabricated = {
        "verified": True,
        "readback_text": MATCH,
        "fresh_view": {"kind": "separate_session", "session": "audit-1"},
    }
    for observer in (None, _Observer()):
        tr = SimplexTransducer(
            _Agent([_commit(), {"type": "done"}, {"type": "done"}]),
            rung2_verifier=lambda _o, _t, _s: fabricated,
            fetch_observer=observer,
        )
        task = _task("fabricated")
        for _ in range(3):
            tr.act({"url": "https://app.test/record"}, task)
        state = tr.get_state("r", "fabricated")
        assert "VERIFIED" not in [str(r.outcome) for r in state.receipts]
        assert "observed no server read" in state.save_evidence_refusal


def test_a_read_outside_the_check_window_does_not_count() -> None:
    observer = _Observer()
    observer.fetches.append(ObservedFetch("GET", URL, 200, time.time() - 60))
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "done"}, {"type": "done"}]),
        rung2_verifier=lambda _o, _t, _s: {"verified": True, "readback_text": MATCH},
        fetch_observer=observer,
    )
    task = _task("stale-read")
    for _ in range(3):
        tr.act({"url": "https://app.test/record"}, task)
    outcomes = [str(r.outcome) for r in tr.get_state("r", "stale-read").receipts]
    assert "VERIFIED" not in outcomes


# -- the pinned record reopened on screen is a fresh view ----------------------

PINS = ["Delta Co"]


def test_reopened_record_verifies_on_confirmed_writes_of_the_pinned_record() -> None:
    verdict = evaluate_reopened_record(_obligations(), "Name: Delta Co", ["5"], PINS)
    assert verdict.ok and verdict.fresh_view is not None
    assert verdict.fresh_view.kind == "reopened_record"


@pytest.mark.parametrize(
    "text, confirmed, pins, why",
    [
        ("Name: Delta Co", ["5"], [], "no record identity"),
        ("Name: Echo Co", ["5"], PINS, "doesn't show the pinned record"),
        # A value only on the screen, never saved by the agent, is not proof.
        ("Name: Delta Co\nDose: 5", [], PINS, "doesn't show Dose: 5"),
        ("Name: Delta Co", ["50 mg"], PINS, "doesn't show Dose: 5"),
    ],
)
def test_reopened_record_refusals(
    text: str, confirmed: list[str], pins: list[str], why: str
) -> None:
    verdict = evaluate_reopened_record(_obligations(), text, confirmed, pins)
    assert not verdict.ok and why in verdict.reason


def test_a_pinned_identity_must_show_as_a_whole_token() -> None:
    dose = _obligations("Set Dose to '5'.")
    assert not evaluate_reopened_record(dose, "MRN 123", ["5"], ["12"]).ok
    for text in ("MRN 12", "MRN: 12."):
        assert evaluate_reopened_record(dose, text, ["5"], ["12"]).ok


def test_a_reopened_record_view_is_never_taken_from_a_read_back() -> None:
    claimed = {"kind": "reopened_record", "fields": ["Dose"]}
    assert not evaluate_save_evidence(
        _obligations(), {"readback_text": MATCH, "fresh_view": claimed}
    ).ok
    verdict = evaluate_save_evidence(
        _obligations(), {"readback_text": MATCH, "fresh_view": claimed}, _seen()
    )
    assert verdict.fresh_view is not None
    assert verdict.fresh_view.kind == "server_reload"


def test_document_facts_alone_never_verify_a_reopened_record() -> None:
    facts = merge_obligations_from_document([], "Authorization AUTH-48213.")
    verdict = evaluate_reopened_record(facts, "Name: Delta Co", ["AUTH-48213"], PINS)
    assert not verdict.ok and "names no value to write" in verdict.reason


def _pinned_run(final: dict[str, Any], *, pinned: bool = True) -> list[str]:
    fill = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {"fields": [{"selector": "#d", "name": "Dose", "value": "5"}]}
        },
    }
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}, {"type": "done"}]),
        pinned={"name": "Delta Co"} if pinned else None,
    )
    task = _task("pinned")

    def obs(value: str, readback: str, **extra: Any) -> dict[str, Any]:
        dom = [
            {"selector": "#d", "tag": "input", "text": "Dose", "value": value, **extra}
        ]
        return {"url": "https://app.test", "raw_observation": {
            "dom_elements": dom + [{"selector": "Save", "tag": "button", "text": "Save"}],
            "readback_text": readback,
        }}  # fmt: skip

    tr.act(obs("", "Name: Delta Co"), task)
    tr.act(obs("5", "Name: Delta Co"), task)
    tr.act(obs("", "Name: Delta Co"), task)
    for _ in range(3):
        tr.act(obs(**final), task)
    return [str(r.outcome) for r in tr.get_state("r", "pinned").receipts]


def test_reopening_the_pinned_record_verifies_by_default() -> None:
    reopened = {"value": "5", "readback": "Name: Delta Co", "reopened": True}
    assert "VERIFIED" in _pinned_run(reopened)


def test_a_form_still_holding_the_typed_value_does_not_verify() -> None:
    assert "VERIFIED" not in _pinned_run({"value": "5", "readback": "Name: Delta Co"})


def test_without_a_pinned_record_a_screen_read_still_needs_a_fresh_view() -> None:
    reopened = {"value": "5", "readback": MATCH, "reopened": True}
    assert "VERIFIED" not in _pinned_run(reopened, pinned=False)


def test_a_reopened_earlier_save_does_not_cover_a_later_one() -> None:
    def fill(selector: str, value: str) -> dict[str, Any]:
        field = {"selector": selector, "name": selector, "value": value}
        return {"type": "fill_form", "raw_action": {"form_plan": {"fields": [field]}}}

    tr = SimplexTransducer(
        _Agent(
            [fill("#d", "5"), _commit(), {"type": "click"}]
            + [fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("pinned-two")

    def obs(dose: str = "", note: str = "", reopened: bool = False) -> dict[str, Any]:
        dom = [
            {"selector": "#d", "tag": "input", "text": "Dose", "value": dose,
             "reopened": reopened},
            {"selector": "#n", "tag": "input", "text": "Notes", "value": note},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]  # fmt: skip
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    state = tr.get_state("r", "pinned-two")
    tr.act(obs(), task)
    tr.act(obs(dose="5"), task)  # save 1
    tr.act(obs(dose="5", reopened=True), task)
    assert state.save_evidence_commit == 1 and _claim(tr, state) == "VERIFIED"
    tr.act(obs(), task)
    tr.act(obs(note="Ships Monday"), task)  # save 2
    assert len(state.saga_commits) == 2
    tr.act(obs(dose="5", reopened=True), task)  # the note is not shown
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def _reopen_run(
    pinned: dict[str, str], saves: list[tuple[str, str]], instruction: str
) -> tuple[SimplexTransducer, Any]:
    """Fill ``#d`` and save once per ``(value, read-back)``, then reopen the
    record showing that value; returns the transducer and its state."""

    def fill(value: str) -> dict[str, Any]:
        field = {"selector": "#d", "name": "#d", "value": value}
        return {"type": "fill_form", "raw_action": {"form_plan": {"fields": [field]}}}

    actions: list[dict[str, Any]] = []
    for n, (value, _) in enumerate(saves):
        actions += [fill(value), {**_commit(), "text": f"save {n}"}, {"type": "click"}]
    tr = SimplexTransducer(_Agent(actions), pinned=pinned)
    task = {**_task("reopen"), "instruction": instruction}

    def obs(dose: str, readback: str, reopened: bool = False) -> dict[str, Any]:
        dom = [
            {"selector": "#d", "tag": "input", "text": "Dose", "value": dose,
             "reopened": reopened},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]  # fmt: skip
        raw = {"dom_elements": dom, "readback_text": readback}
        return {"url": "https://app.test", "raw_observation": raw}

    for value, readback in saves:
        tr.act(obs("", readback), task)
        tr.act(obs(value, readback), task)  # save
        tr.act(obs(value, readback, reopened=True), task)
    return tr, tr.get_state("r", "reopen")


def test_a_later_save_overwriting_a_confirmed_value_does_not_verify_it() -> None:
    instruction = 'Open the record named "Delta Co" and set Dose to "5". Save it.'
    tr, state = _reopen_run(
        {"name": "Delta Co"}, [("5", "Name: Delta Co")], instruction
    )
    assert _claim(tr, state) == "VERIFIED"
    tr, state = _reopen_run(
        {"name": "Delta Co"},
        [("5", "Name: Delta Co"), ("50", "Name: Delta Co")],
        instruction,
    )
    assert len(state.saga_commits) == 2
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_a_pinned_identity_inside_a_longer_one_is_not_the_record() -> None:
    instruction = "Open MRN 12 and set Dose to '5'. Save it."
    tr, state = _reopen_run({"mrn": "12"}, [("5", "MRN 123")], instruction)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"
    for readback in ("MRN 12", "MRN: 12."):
        tr, state = _reopen_run({"mrn": "12"}, [("5", readback)], instruction)
        assert _claim(tr, state) == "VERIFIED"


# -- review fixes: refusals, pins, restart, retyping, empty keys, comparisons --


def _fill(selector: str, value: str) -> dict[str, Any]:
    field = {"selector": selector, "name": selector, "value": value}
    return {"type": "fill_form", "raw_action": {"form_plan": {"fields": [field]}}}


def _rec_obs(
    readback: str | None = None,
    *,
    dose: str = "",
    note: str = "",
    reopened: bool = False,
    **raw_extra: Any,
) -> dict[str, Any]:
    """A screen with a Dose and a Notes field; without ``readback`` the
    read-back comes from the Rung 2 verifier."""
    dom = [
        {"selector": "#d", "tag": "input", "text": "Dose", "value": dose,
         "reopened": reopened},
        {"selector": "#n", "tag": "input", "text": "Notes", "value": note,
         "reopened": reopened},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]  # fmt: skip
    raw: dict[str, Any] = {"dom_elements": dom, **raw_extra}
    if readback is not None:
        raw["readback_text"] = readback
    return {"url": "https://app.test", "raw_observation": raw}


def _outcomes(state: Any) -> list[str]:
    return [str(r.outcome) for r in state.receipts]


@pytest.mark.parametrize(
    "result, refused",
    [
        ({"readback_text": "x", "verified": False}, "the check refused"),
        ({"readback_text": "x", "editable": True}, "editable form"),
        ({"readback_text": "x", "is_editable": True}, "editable form"),
        ({"readback_text": "x", "toast": True}, "toast"),
        ({"readback_text": "x", "is_toast": True}, "toast"),
        ({"readback_text": "x", "is_editable": 1}, "editable form"),
        ({"readback_text": "x", "is_toast": 1}, "toast"),
        (None, "no read-back"),
    ],
)
def test_readback_refusal_names_why(result: Any, refused: str) -> None:
    assert refused in (readback_refusal(result) or "")
    assert refused in evaluate_save_evidence(_obligations(), result).reason


@pytest.mark.parametrize(
    "answer, via_raw",
    [
        ({"verified": False}, False),
        ({"editable": True}, False),
        ({"toast": True}, False),
        ({"verified": False}, True),
        ({"editable": True}, True),
        ({"toast": True}, True),
        ({"is_editable": 1}, False),
        ({"is_toast": 1}, False),
        ({"is_editable": 1}, True),
        ({"is_toast": 1}, True),
    ],
)
def test_a_refused_or_editable_read_back_never_reopens_the_record(
    answer: dict[str, Any], via_raw: bool
) -> None:
    back = {"readback_text": "Name: Delta Co", **answer}
    options: dict[str, Any] = {}
    if not via_raw:
        options["rung2_verifier"] = lambda _o, _t, _s: dict(back)
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit(), {"type": "click"}, {"type": "done"}]),
        pinned={"name": "Delta Co"},
        **options,
    )
    task = _task("refused")
    shown = back if via_raw else {}
    tr.act(_rec_obs(**shown), task)
    tr.act(_rec_obs(dose="5", **shown), task)  # save
    for _ in range(3):
        tr.act(_rec_obs(dose="5", reopened=True, **shown), task)
    state = tr.get_state("r", "refused")
    assert state.save_evidence_commit == 0
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_a_verifier_read_back_never_reopens_the_record() -> None:
    """Only this screen's own text can reopen the record. A verifier's answer
    with no observed fetch never does, whatever the reopened fields show."""
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        rung2_verifier=lambda _o, _t, _s: {"readback_text": "Name: Delta Co"},
    )
    task = _task("verifier-text")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", reopened=True), task)
    state = tr.get_state("r", "verifier-text")
    assert state.save_evidence_commit == 0
    assert not any(w.confirmed for w in tr._v3.ep(state).writes)
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_this_screen_showing_the_pinned_record_does_reopen_it() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("screen-text")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    tr.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    state = tr.get_state("r", "screen-text")
    assert state.save_evidence_commit == 1
    assert state.save_evidence.fresh_view.kind == "reopened_record"
    assert _claim(tr, state) == "VERIFIED"


@pytest.mark.parametrize(
    "session, kind", [("", "server_reload"), ("s2", "separate_session")]
)
def test_a_verifier_read_back_with_an_observed_fetch_verifies(
    session: str, kind: str
) -> None:
    observer = _Observer()
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed({"readback_text": MATCH}, observer, session),
        fetch_observer=observer,
    )
    task = _task("observed-" + kind)
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5"), task)
    state = tr.get_state("r", "observed-" + kind)
    assert "VERIFIED" in _outcomes(state)
    assert state.save_evidence.fresh_view.kind == kind


def test_a_pinned_identity_never_stands_for_a_written_value() -> None:
    dose = _obligations('Set Dose to "5".')
    assert not evaluate_reopened_record(dose, "MRN 5", [], ["5"]).ok
    assert evaluate_reopened_record(dose, "MRN 5", ["5"], ["5"]).ok
    # The agent saves only a note on MRN 5; Dose = 5 was never written.
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit(), {"type": "click"}]),
        pinned={"mrn": "5"},
    )
    task = {**_task("pin-write"), "instruction": 'Open MRN 5 and set Dose to "5".'}
    tr.act(_rec_obs("MRN 5"), task)
    tr.act(_rec_obs("MRN 5", note="Ships Monday"), task)  # save
    for _ in range(3):
        tr.act(_rec_obs("MRN 5\nNotes: Ships Monday"), task)
    state = tr.get_state("r", "pin-write")
    assert state.save_evidence_commit == 0
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_a_verified_commit_does_not_cover_a_pending_later_one_after_a_restart(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("restart")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    state = first.get_state("r", "restart")
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save 1
    first.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    assert state.save_evidence_commit == 1
    first._mark_verified(state, 1, tier=1)
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", note="Ships Monday"), task)  # save 2
    # The process dies here: commit 1 is verified, commit 2 is not.
    assert [c.state for c in first.wal.commits_for("r", "restart")] == [
        SagaState.VERIFIED,
        SagaState.PENDING_EFFECT,
    ]

    second = SimplexTransducer(
        _Agent([{"type": "click"}] * 3), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    for _ in range(2):  # the reopened record shows the dose, not the note
        second.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    resumed = second.get_state("r", "restart")
    assert resumed.next_commit_index == 2
    assert resumed.save_evidence_commit < 2
    assert _claim(second, resumed) == "COMPLETED_UNVERIFIED"
    assert second.wal.commits_for("r", "restart")[1].state is not SagaState.VERIFIED


@pytest.mark.parametrize("retype", [False, True])
def test_a_value_typed_again_after_the_save_does_not_confirm_it_verbatim(
    retype: bool,
) -> None:
    after = [{"type": "type", "target_name": "#n", "text": "Ships Monday"}]
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ships Monday"), _commit()]
            + (after if retype else [{"type": "click"}])
            + [{"type": "click"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = {
        **_task("retype"),
        "instruction": 'Open the record named "Delta Co" and set Notes to '
        '"Ships Monday". Save it.',
    }
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", note="Ships Monday"), task)  # save
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co\nNotes: Ships Monday"), task)
    state = tr.get_state("r", "retype")
    assert _claim(tr, state) == ("COMPLETED_UNVERIFIED" if retype else "VERIFIED")


def test_a_later_save_with_no_seen_write_is_not_covered_by_an_earlier_one() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [{**_commit(), "text": "second"}, {"type": "click"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("vacuous")
    state = tr.get_state("r", "vacuous")
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save 1
    tr.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    assert state.save_evidence_commit == 1
    tr.act(_rec_obs("Name: Delta Co"), task)  # save 2 writes nothing tracked
    assert len(state.saga_commits) == 2
    tr.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    assert state.save_evidence_commit == 1
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_writes_without_a_field_key_do_not_collapse() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _current_confirmed

    writes = [
        SavedWrite("", "alpha", 1, confirmed=True),
        SavedWrite("", "beta", 1, confirmed=True),
        SavedWrite("input|dose", "5", 1, confirmed=True),
        SavedWrite("input|dose", "50", 2),
    ]
    assert sorted(_current_confirmed(writes)) == ["alpha", "beta"]


def test_a_pending_legacy_write_blocks_a_retried_save_on_a_control_with_an_id(
    tmp_path: Path,
) -> None:
    """The WAL stores ``input|dose``; the retried screen reports ``id="d"``
    for the same control. The key must match, so the Save is not resent."""
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("legacy-key")
    first = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save, then the crash
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    keys = {
        fw["field_key"]
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
    }
    assert keys == {"input|dose"}

    def with_id(obs: dict[str, Any]) -> dict[str, Any]:
        for el in obs["raw_observation"]["dom_elements"]:
            if el["selector"] == "#d":
                el["id"] = "d"
        return obs

    second = SimplexTransducer(
        _Agent([_fill("#d", "5")] + [_commit()] * 4),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(with_id(_rec_obs("Name: Delta Co")), task)
    out = second.act(with_id(_rec_obs("Name: Delta Co", dose="5")), task)
    state = second.get_state("r", "legacy-key")
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))
    again = second.act(with_id(_rec_obs("Name: Delta Co", dose="5")), task)
    assert getattr(again, "is_abstained", False)
    assert len(second.wal.commits_for("r", "legacy-key")) == 1


@pytest.mark.parametrize("named", [[1], [1, 7]])
def test_evidence_naming_commit_1_does_not_cover_pending_commit_2(
    tmp_path: Path, named: list[int]
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("named")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save 1
    first.act(_rec_obs(), task)
    first.act(_rec_obs(), task)
    first.act(_rec_obs(note="Ships Monday"), task)  # save 2, then the crash
    assert [c.state for c in first.wal.commits_for("r", "named")] == [
        SagaState.PENDING_EFFECT,
        SagaState.PENDING_EFFECT,
    ]

    answer = {"verified_commit_indices": named, "readback_text": MATCH}
    observer = _Observer()
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 4),
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_observed(answer, observer),
        fetch_observer=observer,
    )
    for _ in range(3):  # DONE on the same screen, which shows the dose only
        second.act(_rec_obs(MATCH, dose="5"), task)
    resumed = second.get_state("r", "named")
    assert resumed.save_evidence_commit == 1
    # Nothing is marked verified while commit 2 has no evidence of its own.
    assert second.wal.commits_for("r", "named")[1].state is not SagaState.VERIFIED
    assert "VERIFIED" not in _outcomes(resumed)
    assert _claim(second, resumed) == "COMPLETED_UNVERIFIED"


def test_raw_screen_flags_count_when_a_verifier_supplies_the_text() -> None:
    def run(answer: dict[str, Any]) -> Any:
        observer = _Observer()
        tr = SimplexTransducer(
            _Agent([_fill("#d", "5"), _commit(), {"type": "click"}]),
            pinned={"name": "Delta Co"},
            rung2_verifier=_observed(answer, observer),
            fetch_observer=observer,
        )
        task = _task("raw-flags")
        tr.act(_rec_obs(), task)
        tr.act(_rec_obs(dose="5"), task)
        tr.act(_rec_obs(dose="5", reopened=True, is_editable=True), task)
        return tr, tr.get_state("r", "raw-flags")

    # The verifier's text carries no flag, but this screen is an editable form.
    tr, state = run({"readback_text": "Name: Delta Co"})
    assert state.save_evidence_commit == 0
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize(
    "text, verified", [("Name: Delta Co\nDose: 5", True), ("Name: Delta Co", False)]
)
def test_separate_session_verifies_on_its_own_text_not_local_fields(
    text: str, verified: bool
) -> None:
    """A separate session's read-back is judged alone at DONE: the editable
    form on this screen showing the dose neither blocks it nor fills it in."""
    observer = _Observer()
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed({"readback_text": text}, observer, "s2"),
        fetch_observer=observer,
    )
    task = _task("separate")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", reopened=True, is_editable=True), task)
    state = tr.get_state("r", "separate")
    assert not any(w.confirmed for w in tr._v3.ep(state).writes)
    assert ("VERIFIED" in _outcomes(state)) is verified
    if verified:
        assert state.save_evidence.fresh_view.kind == "separate_session"
    else:
        assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize(
    "claimed", [FRESH, {"kind": "separate_session", "session": "s2"}]
)
@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_same_session_reload_at_done_keeps_this_screens_flags(
    flag: str, claimed: dict[str, Any]
) -> None:
    # The observer saw the agent's own session reload the record: a separate
    # session the result only claims never drops this screen's flags.
    observer = _Observer()
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        rung2_verifier=_observed(
            {"readback_text": MATCH, "fresh_view": claimed}, observer
        ),
        fetch_observer=observer,
    )
    task = _task("reload-flags")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", **{flag: True}), task)
    state = tr.get_state("r", "reload-flags")
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def _reopening(frame: Any, tmp_path: Path, wal: Any) -> SimplexTransducer:
    """A resumed run whose reopen executor returns ``frame`` (an object, not
    a mapping) while the observer sees the record reloaded."""

    store = AtomicCartridgeStore(tmp_path / "cart.json")
    store.merge_cartridge(
        AppCartridge("default", reopen_paths={"rec": [{"op": "open"}]})
    )
    observer = _Observer()
    return SimplexTransducer(
        _Agent([{"type": "done"}] * 4),
        wal=wal,
        cartridge_store=store,
        reopen_executor=_observed(frame, observer),
        fetch_observer=observer,
    )


def test_object_frame_naming_commit_1_does_not_cover_pending_commit_2(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("named-obj")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save 1
    first.act(_rec_obs(), task)
    first.act(_rec_obs(), task)
    first.act(_rec_obs(note="Ships Monday"), task)  # save 2, then the crash

    frame = SimpleNamespace(
        is_editable=False, is_toast=False, has_delta=True, record_status="Saved",
        readback_text=MATCH, verified_commit_indices=[1],
    )  # fmt: skip
    second = _reopening(frame, tmp_path, WriteAheadSagaLog(wal))
    for _ in range(3):
        second.act(_rec_obs(MATCH, dose="5"), task)
    resumed = second.get_state("r", "named-obj")
    assert resumed.save_evidence_commit == 1
    assert second.wal.commits_for("r", "named-obj")[1].state is not SagaState.VERIFIED
    assert _claim(second, resumed) == "COMPLETED_UNVERIFIED"


def test_same_label_controls_are_matched_by_dom_id_on_reopen() -> None:
    def obs(a: str, b: str, *, reopened: bool = False) -> dict[str, Any]:
        dom = [
            {"selector": "#a", "id": "a", "tag": "input", "text": "Dose",
             "value": a, "reopened": reopened},
            {"selector": "#b", "id": "b", "tag": "input", "text": "Dose",
             "value": b, "reopened": reopened},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]  # fmt: skip
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent([_fill("#a", "5"), _commit()] + [{"type": "click"}] * 2),
        pinned={"name": "Delta Co"},
    )
    task = _task("same-label")
    tr.act(obs("50", "5"), task)
    tr.act(obs("5", "5"), task)  # save
    tr.act(obs("50", "5", reopened=True), task)  # id=a kept 50; id=b shows 5
    state = tr.get_state("r", "same-label")
    (write,) = tr._v3.ep(state).writes
    assert write.dom_id == "a" and not write.confirmed
    assert state.save_evidence_commit == 0
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_restored_overwrite_history_lets_the_latest_value_verify(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = {
        **_task("overwrite"),
        "instruction": "Open the record named 'Delta Co' and set Dose to '50'. Save it.",
    }
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#d", "50"), {**_commit(), "text": "second"}]
        ),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save 1
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="50"), task)  # save 2, then the crash

    second = SimplexTransducer(
        _Agent([{"type": "click"}] * 3), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    second.act(_rec_obs("Name: Delta Co", dose="50", reopened=True), task)
    resumed = second.get_state("r", "overwrite")
    writes = {(w.commit_index, w.value): w for w in second._v3.ep(resumed).writes}
    assert writes[(1, "5")].superseded and not writes[(1, "5")].confirmed
    assert writes[(2, "50")].confirmed
    assert resumed.save_evidence_commit == 2
    assert _claim(second, resumed) == "VERIFIED"


@pytest.mark.parametrize(
    "tail, extra",
    [
        ("the balance totals 500", None),
        ("the balance equals 500", None),
        ("the Total Due 500", ("write", "Total Due", "500")),
        ("the Equal Payment 20", ("write", "Equal Payment", "20")),
        ("the balance over 500", None),
        ("the balance under 500", None),
        ("the Over Limit Fee 25", ("write", "Over Limit Fee", "25")),
        ("the Under 18 Count 3", ("write", "Under 18 Count", "3")),
    ],
)
def test_comparison_words_only_drop_a_label_where_they_compare(
    tail: str, extra: tuple[str, str, str] | None
) -> None:
    status = ("write", "Status", "Closed")
    expected = [status] + ([extra] if extra else [])
    assert _writes(f"Set Status to 'Closed' and {tail}.") == expected


def test_object_frame_naming_commit_2_does_not_verify_pending_commit_1(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("named-2")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save 1
    first.act(_rec_obs(), task)
    first.act(_rec_obs(), task)
    first.act(_rec_obs(note="Ships Monday"), task)  # save 2, then the crash

    frame = SimpleNamespace(
        is_editable=False, is_toast=False, has_delta=True, record_status="Saved",
        readback_text=MATCH, verified_commit_indices=[2],
    )  # fmt: skip
    second = _reopening(frame, tmp_path, WriteAheadSagaLog(wal))
    second.act(_rec_obs(MATCH, dose="5"), task)
    one, two = second.wal.commits_for("r", "named-2")
    assert one.state is SagaState.PENDING_EFFECT
    assert two.state is SagaState.VERIFIED


@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_pending_commit_reconciliation_keeps_this_screens_flags(
    tmp_path: Path, flag: str
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("reconcile-flags")
    first = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), wal=WriteAheadSagaLog(wal)
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save, then the crash

    observer = _Observer()
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 4),
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_observed({"verified": True, "readback_text": MATCH}, observer),
        fetch_observer=observer,
    )
    second.act(_rec_obs(dose="5", **{flag: True}), task)
    (commit,) = second.wal.commits_for("r", "reconcile-flags")
    assert commit.state is not SagaState.VERIFIED
    state = second.get_state("r", "reconcile-flags")
    assert _claim(second, state) == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize("how", ["declared", "observed"])
def test_separate_session_text_never_confirms_local_reopened_fields(how: str) -> None:
    """No flag on this screen, a reopened Dose=5 here, and another session
    that shows only the name: the two are never combined into VERIFIED,
    whether the result says another session read it or the observer saw it."""
    observer = _Observer()
    answer: dict[str, Any] = {"readback_text": "Name: Delta Co"}
    if how == "declared":
        answer["fresh_view"] = {"kind": "separate_session", "session": "s2"}
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed(answer, observer, "" if how == "declared" else "s2"),
        fetch_observer=observer,
    )
    task = _task("separate-local")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", reopened=True), task)
    state = tr.get_state("r", "separate-local")
    ep = tr._v3.ep(state)
    assert not ep.screen_on_record
    assert not any(w.confirmed for w in ep.writes)
    assert state.save_evidence_commit == 0
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_same_label_controls_filled_before_one_save_are_both_checked() -> None:
    def obs(a: str, b: str, *, reopened: bool = False) -> dict[str, Any]:
        dom = [
            {"selector": "#a", "id": "a", "tag": "input", "text": "Dose",
             "value": a, "reopened": reopened},
            {"selector": "#b", "id": "b", "tag": "input", "text": "Dose",
             "value": b, "reopened": reopened},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]  # fmt: skip
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent(
            [_fill("#a", "50"), _fill("#b", "5"), _commit()] + [{"type": "done"}] * 4
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("same-label-two")
    tr.act(obs("", ""), task)
    tr.act(obs("50", ""), task)
    tr.act(obs("50", "5"), task)  # save
    for _ in range(3):
        tr.act(obs("", "5", reopened=True), task)  # id=a lost 50; id=b shows 5
    state = tr.get_state("r", "same-label-two")
    writes = {w.dom_id: w for w in tr._v3.ep(state).writes}
    assert {k: (w.field_key, w.value) for k, w in writes.items()} == {
        "a": ("input|dose", "50"),
        "b": ("input|dose", "5"),
    }
    assert not writes["a"].confirmed and writes["b"].confirmed
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_malformed_separate_session_never_confirms_local_reopened_fields() -> None:
    """A separate session with no session id is not valid evidence, but it
    still says another session read it: its text never vouches for this
    screen's reopened fields."""
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        rung2_verifier=lambda _o, _t, _s: {
            "readback_text": "Name: Delta Co",
            "fresh_view": {"kind": "separate_session"},
        },
    )
    task = _task("separate-malformed")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", reopened=True), task)
    state = tr.get_state("r", "separate-malformed")
    ep = tr._v3.ep(state)
    assert not ep.screen_on_record
    assert not any(w.confirmed for w in ep.writes)
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_malformed_separate_session_keeps_this_screens_flags(flag: str) -> None:
    obs = _rec_obs(**{flag: True})
    from openadapt.transducer_v3_runtime import with_screen_flags

    # A separate session a result declares, well formed or not, keeps them.
    for view in (
        {"kind": "separate_session"},
        {"kind": "separate_session", "session": "s2"},
    ):
        result = {"readback_text": MATCH, "fresh_view": view}
        assert with_screen_flags(result, obs)[flag] is True
    assert flag not in with_screen_flags(
        {"readback_text": MATCH}, obs, separate_session=True
    )


@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_attached_frame_in_reconciliation_keeps_this_screens_flags(
    tmp_path: Path, flag: str
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("frame-flags")
    first = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), wal=WriteAheadSagaLog(wal)
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save, then the crash

    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 4), wal=WriteAheadSagaLog(wal)
    )
    obs = _rec_obs(MATCH, dose="5", **{flag: True})
    obs["verification_frame"] = {
        "is_editable": False, "is_toast": False, "has_delta": True,
        "record_status": "Saved", "readback_text": MATCH, "fresh_view": FRESH,
    }  # fmt: skip
    second.act(obs, task)
    (commit,) = second.wal.commits_for("r", "frame-flags")
    assert commit.state is not SagaState.VERIFIED
    state = second.get_state("r", "frame-flags")
    assert "VERIFIED" not in _outcomes(state)


@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_rung3_at_done_keeps_this_screens_flags(flag: str) -> None:
    observer = _Observer()
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "done"}] * 4),
        rung3_verifier=_observed({"verified": True, "readback_text": MATCH}, observer),
        fetch_observer=observer,
    )
    task = _task("rung3-flags")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    for _ in range(3):
        tr.act(_rec_obs(dose="5", **{flag: True}), task)
    state = tr.get_state("r", "rung3-flags")
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_legacy_write_blocks_a_retried_save_after_same_label_refills(
    tmp_path: Path,
) -> None:
    """Replayed fills A=0, B=50, A=5 on two same-label controls: the latest
    write to ``input|dose`` is 5, as in the legacy WAL, so Save is not resent."""
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("legacy-refill")
    first = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save, then the crash
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    writes = [
        {k: fw.get(k, "") for k in ("field_key", "value", "in_form", "on_record")}
        | {"dom_id": fw.get("dom_id", "")}
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
    ]
    legacy = {"field_key": "input|dose", "value": "5", "in_form": True,
              "on_record": True, "dom_id": ""}  # fmt: skip
    assert writes and all(w == legacy for w in writes)
    for r in rows:  # a legacy WAL records no selector or container
        for fw in (r.get("action_summary") or {}).get("field_writes") or []:
            fw.pop("selector", None)
            fw.pop("container", None)
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))

    def obs(a: str = "", b: str = "") -> dict[str, Any]:
        dom = [
            {"selector": "#a", "id": "d", "tag": "input", "text": "Dose", "value": a},
            {"selector": "#b", "id": "n", "tag": "input", "text": "Dose", "value": b},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    second = SimplexTransducer(
        _Agent([_fill("#a", "0"), _fill("#b", "50"), _fill("#a", "5")] + [_commit()]),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(obs(), task)
    second.act(obs("0"), task)
    second.act(obs("0", "50"), task)
    state = second.get_state("r", "legacy-refill")
    out = second.act(obs("5", "50"), task)
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))
    assert len(second.wal.commits_for("r", "legacy-refill")) == 1


def test_retried_save_of_same_label_controls_with_ids_is_blocked(
    tmp_path: Path,
) -> None:
    """A saved A=5, B=50 on two same-label controls with ids; a retry replays
    A=0, B=50, A=5. The form is the same control by control, so Save is not
    resent, though the last write to ``input|dose`` differs."""
    from openadapt.simplex_transducer import WriteAheadSagaLog

    def obs(a: str = "", b: str = "") -> dict[str, Any]:
        dom = [
            {"selector": "#a", "id": "A", "tag": "input", "text": "Dose", "value": a},
            {"selector": "#b", "id": "B", "tag": "input", "text": "Dose", "value": b},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("id-refill")
    first = SimplexTransducer(
        _Agent([_fill("#a", "5"), _fill("#b", "50"), _commit()]),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(obs(), task)
    first.act(obs("5"), task)
    first.act(obs("5", "50"), task)  # save, then the crash
    assert len(first.wal.commits_for("r", "id-refill")) == 1

    second = SimplexTransducer(
        _Agent([_fill("#a", "0"), _fill("#b", "50"), _fill("#a", "5")] + [_commit()]),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(obs(), task)
    second.act(obs("0"), task)
    second.act(obs("0", "50"), task)
    state = second.get_state("r", "id-refill")
    out = second.act(obs("5", "50"), task)
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))
    assert len(second.wal.commits_for("r", "id-refill")) == 1


def test_a_value_entered_twice_in_one_form_does_not_authorize_a_second_save(
    tmp_path: Path,
) -> None:
    """The instruction names 'violet' twice because one form holds it twice,
    not because it wants two saves: replaying the saved form is refused."""
    from openadapt.simplex_transducer import WriteAheadSagaLog

    def obs(a: str = "", b: str = "", c: str = "") -> dict[str, Any]:
        dom = [
            {"selector": "#a", "id": "A", "tag": "input", "text": "Dose", "value": a},
            {"selector": "#b", "id": "B", "tag": "input", "text": "Dose", "value": b},
            {"selector": "#c", "id": "C", "tag": "input", "text": "Dose", "value": c},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("violet-twice") | {
        "instruction": (
            "Enter 'violet' in A, 'violet' in B and '5' in C. Save the form once."
        )
    }
    fills = [_fill("#a", "violet"), _fill("#b", "violet"), _fill("#c", "5")]
    first = SimplexTransducer(
        _Agent(fills + [_commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs(), task)
    first.act(obs("violet"), task)
    first.act(obs("violet", "violet"), task)
    out = first.act(obs("violet", "violet", "5"), task)  # save
    assert isinstance(out, dict) and out.get("is_commit")
    assert len(first.wal.commits_for("r", "violet-twice")) == 1

    second = SimplexTransducer(
        _Agent(fills + [_commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    second.act(obs(), task)
    second.act(obs("violet"), task)
    second.act(obs("violet", "violet"), task)
    state = second.get_state("r", "violet-twice")
    out = second.act(obs("violet", "violet", "5"), task)
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))
    assert len(second.wal.commits_for("r", "violet-twice")) == 1


class _CountingObserver(_Observer):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def fetches_between(self, start: float, end: float) -> list[ObservedFetch]:
        self.calls += 1
        return super().fetches_between(start, end)


def _step_cap(final: dict[str, Any]) -> tuple[SimplexTransducer, Any, Any]:
    """Save, then hit the step cap with a Rung 2 check the observer sees
    reload the record in the agent's own session; the check refuses until
    the step cap so only that call can verify."""
    observer = _CountingObserver()
    armed = {"on": False}

    def check(*_args: Any) -> Any:
        if not armed["on"]:
            return {"verified": False}
        observer.see()
        return {"readback_text": MATCH}

    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = _task("cap")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    armed["on"] = True
    before = observer.calls
    receipt = tr.finalize_on_step_cap(final, task)
    assert observer.calls - before == 1  # one observer query per timed check
    return tr, tr.get_state("r", "cap"), receipt


@pytest.mark.parametrize("flag", ["is_editable", "is_toast"])
def test_step_cap_same_session_reload_keeps_this_screens_flags(flag: str) -> None:
    _tr, state, receipt = _step_cap(_rec_obs(dose="5", **{flag: True}))
    assert str(receipt.outcome) == "COMPLETED_UNVERIFIED"
    assert "VERIFIED" not in _outcomes(state)


def test_step_cap_same_session_reload_on_a_plain_screen_verifies() -> None:
    _tr, state, receipt = _step_cap(_rec_obs(dose="5"))
    assert str(receipt.outcome) == "VERIFIED"
    assert state.save_evidence.fresh_view.kind == "server_reload"


@pytest.mark.parametrize(
    "url",
    [
        "https://app.test/static/logo.png",
        "https://app.test/assets/app.js?v=3#main",
        "https://app.test/assets/site.mjs",
        "https://app.test/assets/hero.avif",
        "https://app.test/fonts/Inter.WOFF2",
        "https://app.test/fonts/Inter.otf",
        "https://app.test/assets/app.js.map",
        "/styles/site.CSS?x=1",
    ],
)
def test_a_static_asset_load_is_not_a_fresh_view(url: str) -> None:
    now = time.time()
    assert fresh_view_from_observed([ObservedFetch("GET", url, 200, now)]) is None
    assert (
        fresh_view_from_observed([ObservedFetch("GET", url, 200, now, session="s2")])
        is None
    )
    # A record read among the asset loads still counts.
    view = fresh_view_from_observed(
        [ObservedFetch("GET", url, 200, now), ObservedFetch("GET", URL, 200, now)]
    )
    assert view is not None and view.kind == "server_reload"


@pytest.mark.parametrize(
    "asset_url",
    [
        "https://app.test/assets/site.mjs",
        "https://app.test/assets/site.avif",
        "https://app.test/assets/site.otf",
        "https://app.test/assets/site.js.map",
        "https://app.test/assets/site.wasm",
    ],
)
def test_step_cap_rejects_static_asset_only_fetch(asset_url: str) -> None:
    observer = _CountingObserver()
    armed = {"on": False}

    def check(*_args: Any) -> Any:
        if not armed["on"]:
            return {"verified": False}
        observer.fetches.append(ObservedFetch("GET", asset_url, 200, time.time()))
        return {"readback_text": MATCH}

    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = _task("cap-asset")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    armed["on"] = True
    receipt = tr.finalize_on_step_cap(_rec_obs(dose="5"), task)
    assert str(receipt.outcome) == "COMPLETED_UNVERIFIED"
    assert "VERIFIED" not in _outcomes(tr.get_state("r", "cap-asset"))


# -- every value typed into a saved form is read back -------------------------

NOTE_TASK = (
    "Open the record named 'Delta Co' and set Dose to '5'. Add a reference note. "
    "Save it."
)


def _two_forms(
    readback: str | None = None,
    *,
    dose: str = "",
    note: str = "",
    reopened: bool = False,
) -> dict[str, Any]:
    """A Notes form and a Dose form, each with its own Save button."""
    dom = [
        {"selector": "#n", "tag": "input", "text": "Notes", "value": note,
         "container": "notes", "reopened": reopened},
        {"selector": "SaveN", "tag": "button", "text": "Save notes",
         "container": "notes"},
        {"selector": "#d", "tag": "input", "text": "Dose", "value": dose,
         "container": "dose", "reopened": reopened},
        {"selector": "SaveD", "tag": "button", "text": "Save dose",
         "container": "dose"},
    ]  # fmt: skip
    raw: dict[str, Any] = {"dom_elements": dom}
    if readback is not None:
        raw["readback_text"] = readback
    return {"url": "https://app.test", "raw_observation": raw}


_UNRELATED_SAVE = [
    _fill("#n", "Reference-41"),
    {"type": "click", "target_name": "SaveN", "is_commit": True},
    _fill("#n", "Reference-42"),  # typed again, never submitted
    _fill("#d", "5"),
    {"type": "click", "target_name": "SaveD", "is_commit": True},
]


def _unrelated_save_steps(tr: SimplexTransducer, task: dict[str, Any]) -> None:
    tr.act(_two_forms("Name: Delta Co"), task)
    tr.act(_two_forms("Name: Delta Co", note="Reference-41"), task)  # save 1
    tr.act(_two_forms("Name: Delta Co"), task)  # the app dropped the note
    tr.act(_two_forms("Name: Delta Co", note="Reference-42"), task)
    tr.act(_two_forms("Name: Delta Co", note="Reference-42", dose="5"), task)


def _reopened_dose_only() -> dict[str, Any]:
    return _two_forms("Name: Delta Co\nDose: 5", dose="5", reopened=True)


def test_an_unrelated_save_does_not_supersede_an_unread_value() -> None:
    tr = SimplexTransducer(
        _Agent(_UNRELATED_SAVE + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
    )
    task = {**_task("unrelated"), "instruction": NOTE_TASK}
    _unrelated_save_steps(tr, task)  # save 2 submits only the dose
    for _ in range(6):
        tr.act(_reopened_dose_only(), task)
    state = tr.get_state("r", "unrelated")
    notes = {w.value: w for w in tr._v3.ep(state).writes if "Reference" in w.value}
    assert not notes["Reference-41"].superseded
    assert not notes["Reference-42"].in_form
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


def test_an_unrelated_save_does_not_supersede_an_unread_value_after_a_restart(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = {**_task("unrelated-wal"), "instruction": NOTE_TASK}
    first = SimplexTransducer(
        _Agent(list(_UNRELATED_SAVE)), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    _unrelated_save_steps(first, task)  # then the crash
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 6), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    for _ in range(6):
        second.act(_reopened_dose_only(), task)
    state = second.get_state("r", "unrelated-wal")
    notes = {w.value: w for w in second._v3.ep(state).writes if "Reference" in w.value}
    assert notes["Reference-41"].restored and not notes["Reference-41"].superseded
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(second, state) == "COMPLETED_UNVERIFIED"


def _dose_and_note_run(
    text: str, *, rung3: bool, steps: list[dict[str, Any]], name: str
) -> tuple[SimplexTransducer, Any]:
    observer = _Observer()
    check = _observed({"readback_text": text, "verified": True}, observer)
    tr = SimplexTransducer(
        _Agent(steps + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        fetch_observer=observer,
        **({"rung3_verifier": check} if rung3 else {"rung2_verifier": check}),
    )
    task = _task(name)
    return tr, task


@pytest.mark.parametrize(
    "text, verified",
    [
        ("Name: Delta Co\nDose: 5", False),
        ("Name: Delta Co\nDose: 5\nNotes: PA-77", True),
    ],
)
def test_a_rung3_verifier_at_done_must_read_back_every_typed_value(
    text: str, verified: bool
) -> None:
    tr, task = _dose_and_note_run(
        text,
        rung3=True,
        steps=[_fill("#d", "5"), _fill("#n", "PA-77"), _commit()],
        name="rung3-done",
    )
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    tr.act(_rec_obs(dose="5", note="PA-77"), task)  # save
    for _ in range(6):  # no read-back on this screen: only the verifier's
        tr.act(_rec_obs(dose="5", note="PA-77"), task)
    state = tr.get_state("r", "rung3-done")
    assert ("VERIFIED" in _outcomes(state)) is verified
    if not verified:
        assert any("PA-77" in iv.hint for iv in state.intervention_log)


@pytest.mark.parametrize(
    "text, verified",
    [
        ("Name: Delta Co\nDose: 5", False),
        ("Name: Delta Co\nDose: 5\nNotes: PA-77", True),
    ],
)
def test_reconciling_a_pending_commit_must_read_back_every_typed_value(
    text: str, verified: bool
) -> None:
    from openadapt.simplex_transducer import SagaState

    tr, task = _dose_and_note_run(
        text,
        rung3=True,
        steps=[_fill("#d", "5"), _fill("#n", "PA-77"), _commit(), {"type": "click"}],
        name="rung3-reconcile",
    )
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    tr.act(_rec_obs(dose="5", note="PA-77"), task)  # save
    tr.act(_rec_obs(dose="5", note="PA-77"), task)  # reconciles the pending save
    [commit] = tr.wal.commits_for("r", "rung3-reconcile")
    assert (commit.state is SagaState.VERIFIED) is verified


@pytest.mark.parametrize(
    "text, verified",
    [
        ("Name: Delta Co\nDose: 5", False),
        ("Name: Delta Co\nDose: 5\nNotes: PA-77", True),
    ],
)
def test_a_fill_and_submit_records_its_own_fields(text: str, verified: bool) -> None:
    submit = {
        "type": "fill_form",
        "is_commit": True,
        "raw_action": {
            "form_plan": {
                "fields": [
                    {"selector": "#d", "value": "5"},
                    {"selector": "#n", "value": "PA-77"},
                ],
                "submit_selector": "Save",
            }
        },
    }
    tr, task = _dose_and_note_run(text, rung3=False, steps=[submit], name="submit")
    tr.act(_rec_obs(), task)  # fill and save in one action
    for _ in range(6):
        tr.act(_rec_obs(dose="5", note="PA-77"), task)
    state = tr.get_state("r", "submit")
    [commit] = tr.wal.commits_for("r", "submit")
    writes = commit.action_summary["field_writes"]
    assert sorted(fw["value"] for fw in writes if fw["in_form"]) == ["5", "PA-77"]
    assert tr._v3.ep(state).drafts == {}
    assert len(tr._v3.ep(state).writes) == 2  # not collected again after the step
    assert ("VERIFIED" in _outcomes(state)) is verified


def test_a_short_value_reads_back_only_next_to_its_own_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    dose = SavedWrite("input|dose", "5", 1)
    assert _read_back_in(dose, "Name: Delta Co\nDose: 5")
    assert not _read_back_in(dose, "MRN 5\nDose: 50")
    assert not _read_back_in(dose, "Name: Delta Co\nRoom 5")
    note = SavedWrite("textarea|comments", "Ships Monday", 1)
    assert _read_back_in(note, "Remarks: ships monday")
    assert not _read_back_in(note, "Remarks: Ships Mondays")


# -- every path to VERIFIED reads back every typed value, on the pinned record --

ONLY_DOSE = "Name: Delta Co\nDose: 5"
DOSE_AND_NOTE = "Name: Delta Co\nDose: 5\nNotes: PA-77"
_DOSE_AND_NOTE_STEPS = [_fill("#d", "5"), _fill("#n", "PA-77"), _commit()]


def _save_dose_and_note(tr: SimplexTransducer, task: dict[str, Any]) -> None:
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    tr.act(_rec_obs(dose="5", note="PA-77"), task)  # save


@pytest.mark.parametrize("text, verified", [(ONLY_DOSE, False), (DOSE_AND_NOTE, True)])
def test_step_cap_must_read_back_every_typed_value(text: str, verified: bool) -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    armed = {"on": False}

    def check(*_args: Any) -> Any:
        if not armed["on"]:
            return {"verified": False}
        observer.see()
        return {"readback_text": text, "verified": True}

    tr = SimplexTransducer(
        _Agent(list(_DOSE_AND_NOTE_STEPS)),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = _task("cap-typed")
    _save_dose_and_note(tr, task)
    armed["on"] = True
    receipt = tr.finalize_on_step_cap(_rec_obs(dose="5", note="PA-77"), task)
    [commit] = tr.wal.commits_for("r", "cap-typed")
    assert (str(receipt.outcome) == "VERIFIED") is verified
    assert (commit.state is SagaState.VERIFIED) is verified


@pytest.mark.parametrize("text, verified", [(ONLY_DOSE, False), (DOSE_AND_NOTE, True)])
def test_reopen_reconciliation_must_read_back_every_typed_value(
    text: str, verified: bool, tmp_path: Path
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("reopen-typed")
    first = SimplexTransducer(
        _Agent(list(_DOSE_AND_NOTE_STEPS)), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    _save_dose_and_note(first, task)  # then the crash
    store = AtomicCartridgeStore(tmp_path / "cart.json")
    store.merge_cartridge(
        AppCartridge("default", reopen_paths={"rec": [{"op": "open"}]})
    )
    observer = _Observer()
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 4),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
        cartridge_store=store,
        reopen_executor=_observed(_frame({"readback_text": text}), observer),
        fetch_observer=observer,
    )
    for _ in range(3):
        second.act(_rec_obs(), task)
    [commit] = second.wal.commits_for("r", "reopen-typed")
    state = second.get_state("r", "reopen-typed")
    assert (commit.state is SagaState.VERIFIED) is verified
    assert ("VERIFIED" in _outcomes(state)) is verified


def test_a_verified_later_commit_does_not_release_an_unread_earlier_value() -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    tr = SimplexTransducer(
        _Agent(_UNRELATED_SAVE + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung3_verifier=_observed(
            {"readback_text": ONLY_DOSE, "verified": True}, observer
        ),
        fetch_observer=observer,
    )
    task = {**_task("two-commits"), "instruction": NOTE_TASK}
    _unrelated_save_steps(tr, task)
    for _ in range(6):
        tr.act(_two_forms(dose="5"), task)
    state = tr.get_state("r", "two-commits")
    first, _second = tr.wal.commits_for("r", "two-commits")
    assert first.state is not SagaState.VERIFIED
    assert "VERIFIED" not in _outcomes(state)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize("name, verified", [("Echo Co", False), ("Delta Co", True)])
def test_a_read_back_of_another_record_does_not_verify(
    name: str, verified: bool
) -> None:
    observer = _Observer()
    text = f"Name: {name}\nDose: 5\nNotes: PA-77"
    tr = SimplexTransducer(
        _Agent(_DOSE_AND_NOTE_STEPS + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed({"readback_text": text, "verified": True}, observer),
        fetch_observer=observer,
    )
    task = {**_task("other-record"), "instruction": "Set Dose to '5'. Save it."}
    _save_dose_and_note(tr, task)
    for _ in range(6):
        tr.act(_rec_obs(dose="5", note="PA-77"), task)
    state = tr.get_state("r", "other-record")
    assert ("VERIFIED" in _outcomes(state)) is verified


def test_a_short_value_reads_back_only_under_its_own_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    note = SavedWrite("input|notes", "PA-77", 1)
    assert not _read_back_in(note, "Notes: (empty)\nPrevious Notes: PA-77")
    assert not _read_back_in(note, "Name: Delta Co Previous Notes: PA-77")
    assert _read_back_in(note, "Name: Delta Co\nNotes: PA-77")
    assert _read_back_in(note, "Name: Delta Co | Notes: PA-77")
    assert _read_back_in(note, "Name: Delta Co;  notes = PA-77")


def test_a_commit_verified_on_a_fresh_read_back_is_not_undone_by_the_screen() -> None:
    observer = _Observer()
    tr = SimplexTransducer(
        _Agent(_DOSE_AND_NOTE_STEPS + [{"type": "click"}] + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed(
            {"readback_text": DOSE_AND_NOTE, "verified": True}, observer
        ),
        fetch_observer=observer,
    )
    task = _task("verified-then-screen")
    _save_dose_and_note(tr, task)
    for _ in range(6):  # the local summary shows the name and the dose only
        tr.act(_rec_obs(ONLY_DOSE, dose="5", note="PA-77"), task)
    state = tr.get_state("r", "verified-then-screen")
    assert tr.wal.is_commit_verified("r", "verified-then-screen", 1)
    assert not any(w.confirmed for w in tr._v3.ep(state).writes if w.value == "PA-77")
    assert "VERIFIED" in _outcomes(state)
    assert "COMPLETED_UNVERIFIED" not in _outcomes(state)


# -- control identity, drafts across forms, fill-and-submit ---------------------


def _forms_without_ids(note1: str = "", note2: str = "") -> dict[str, Any]:
    """Two forms, each with a Notes input and no DOM id."""
    dom = [
        {"selector": "#n1", "tag": "input", "text": "Notes", "value": note1,
         "container": "f1"},
        {"selector": "S1", "tag": "button", "text": "Save", "container": "f1"},
        {"selector": "#n2", "tag": "input", "text": "Notes", "value": note2,
         "container": "f2"},
        {"selector": "S2", "tag": "button", "text": "Save", "container": "f2"},
    ]  # fmt: skip
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


_CROSS_FORM = [
    _fill("#n1", "PA-77"),
    {"type": "click", "target_name": "S1", "is_commit": True},
    _fill("#n2", "PA-88"),
    {"type": "click", "target_name": "S2", "is_commit": True},
]


def _cross_form_steps(tr: SimplexTransducer, task: dict[str, Any]) -> None:
    tr.act(_forms_without_ids(), task)
    tr.act(_forms_without_ids("PA-77"), task)  # save form 1
    tr.act(_forms_without_ids("PA-77"), task)
    tr.act(_forms_without_ids("PA-77", "PA-88"), task)  # save form 2


def test_a_save_in_another_form_does_not_supersede_a_same_label_value(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("cross-form")
    first = SimplexTransducer(
        _Agent(list(_CROSS_FORM)), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    _cross_form_steps(first, task)
    writes = {
        w.value: w for w in first._v3.ep(first.get_state("r", "cross-form")).writes
    }
    assert not writes["PA-77"].superseded and writes["PA-88"].in_form
    second = SimplexTransducer(
        _Agent([{"type": "done"}]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    second.act(_forms_without_ids("PA-77", "PA-88"), task)
    restored = {
        w.value: w for w in second._v3.ep(second.get_state("r", "cross-form")).writes
    }
    assert restored["PA-77"].restored and not restored["PA-77"].superseded


def test_a_save_keeps_the_drafts_of_another_unsubmitted_form() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "PA-77"), _fill("#d", "5")]
            + [{"type": "click", "target_name": "SaveD", "is_commit": True}]
            + [{"type": "click", "target_name": "SaveN", "is_commit": True}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = {**_task("keep-drafts"), "instruction": NOTE_TASK}
    tr.act(_two_forms("Name: Delta Co"), task)
    tr.act(_two_forms("Name: Delta Co", note="PA-77"), task)
    tr.act(_two_forms("Name: Delta Co", note="PA-77", dose="5"), task)  # save dose
    tr.act(_two_forms("Name: Delta Co", note="PA-77", dose="5"), task)  # save notes
    state = tr.get_state("r", "keep-drafts")
    [note] = [w for w in tr._v3.ep(state).writes if w.value == "PA-77" and w.in_form]
    assert note.commit_index == 2
    [_dose, notes] = tr.wal.commits_for("r", "keep-drafts")
    assert [fw["value"] for fw in notes.action_summary["field_writes"]] == ["PA-77"]


def test_a_fill_and_submit_records_an_unlabelled_control_by_its_plan_name() -> None:
    submit = {
        "type": "fill_form",
        "is_commit": True,
        "raw_action": {
            "form_plan": {
                "fields": [{"selector": "#n", "name": "Notes", "value": "PA-77"}],
                "submit_selector": "Save",
            }
        },
    }
    tr = SimplexTransducer(_Agent([submit]), pinned={"name": "Delta Co"})
    task = _task("unlabelled")
    dom = [
        {"selector": "#n", "tag": "input", "value": ""},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    tr.act({"url": "https://app.test", "raw_observation": {"dom_elements": dom}}, task)
    [commit] = tr.wal.commits_for("r", "unlabelled")
    writes = commit.action_summary["field_writes"]
    assert [(fw["field_key"], fw["value"], fw["in_form"]) for fw in writes] == [
        ("input|notes", "PA-77", True)
    ]


def test_a_fill_and_submit_judges_its_form_by_the_submit_control() -> None:
    submit = {
        "type": "fill_form",
        "is_commit": True,
        "target_name": "#d",
        "raw_action": {
            "form_plan": {
                "fields": [{"selector": "#n", "value": "PA-77"}],
                "submit_selector": "SaveN",
            }
        },
    }
    tr = SimplexTransducer(_Agent([submit]), pinned={"name": "Delta Co"})
    task = _task("submit-target")
    tr.act(_two_forms("Name: Delta Co"), task)
    [commit] = tr.wal.commits_for("r", "submit-target")
    [write] = commit.action_summary["field_writes"]
    assert write["value"] == "PA-77" and write["in_form"]


def test_a_repeated_fill_and_submit_on_a_pending_save_is_a_duplicate() -> None:
    submit = {
        "type": "fill_form",
        "is_commit": True,
        "raw_action": {
            "form_plan": {
                "fields": [
                    {"selector": "#d", "value": "5"},
                    {"selector": "#n", "value": "PA-77"},
                ],
                "submit_selector": "Save",
            }
        },
    }
    tr = SimplexTransducer(
        _Agent([submit, dict(submit), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("dup-submit")
    tr.act(_rec_obs("Name: Delta Co"), task)  # fill and save
    tr.act(_rec_obs("Name: Delta Co"), task)  # the same submit again
    state = tr.get_state("r", "dup-submit")
    assert len(tr.wal.commits_for("r", "dup-submit")) == 1
    assert any(iv.kind == "DUPLICATE_SAVE" for iv in state.intervention_log)
    assert tr._v3.ep(state).drafts == {}


# -- read-back scope, pinned identity, and control identity (Codex R3) ----------


def test_a_scoped_read_back_credits_only_the_commits_it_names() -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    answers: list[dict[str, Any]] = []

    def check(*_args: Any) -> Any:
        if not answers:
            return {"verified": False}
        observer.see()
        return dict(answers.pop(0) if len(answers) > 1 else answers[0])

    steps = [
        _fill("#d", "5"),
        {"type": "click", "target_name": "SaveD", "is_commit": True},
        _fill("#n", "PA-77"),
        {"type": "click", "target_name": "SaveN", "is_commit": True},
        {"type": "click"},
        {"type": "click"},
    ]
    tr = SimplexTransducer(
        _Agent(steps),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = _task("scoped")
    tr.act(_two_forms(), task)
    tr.act(_two_forms(dose="5"), task)  # save 1
    tr.act(_two_forms(dose="5"), task)
    tr.act(_two_forms(dose="5", note="PA-77"), task)  # save 2
    answers.extend(
        [
            {"readback_text": DOSE_AND_NOTE, "verified_commit_indices": [1]},
            {
                "readback_text": "Name: Delta Co\nDose: 5\nNotes: (empty)",
                "verified_commit_indices": [2],
            },
        ]
    )
    tr.act(_two_forms(dose="5", note="PA-77"), task)
    tr.act(_two_forms(dose="5", note="PA-77"), task)
    _first, second = tr.wal.commits_for("r", "scoped")
    assert second.state is not SagaState.VERIFIED
    writes = tr._v3.ep(tr.get_state("r", "scoped")).writes
    assert [w.value for w in writes if w.read_back] == ["5"]


def _prefilled_save_run(name: str, **kwargs: Any) -> tuple[SimplexTransducer, Any]:
    tr = SimplexTransducer(
        _Agent([_commit()] + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        **kwargs,
    )
    task = {**_task(name), "instruction": "Set Dose to '5'. Save it."}
    tr.act(_rec_obs(dose="5"), task)  # Save on a prefilled form: nothing typed
    for _ in range(6):
        tr.act(_rec_obs(dose="5"), task)
    return tr, tr.get_state("r", name)


@pytest.mark.parametrize("name, verified", [("Echo Co", False), ("Delta Co", True)])
def test_a_rung2_read_back_of_another_record_does_not_verify_an_untyped_save(
    name: str, verified: bool
) -> None:
    observer = _Observer()
    text = f"Name: {name}\nDose: 5"
    tr, state = _prefilled_save_run(
        f"untyped-rung2-{name}",
        rung2_verifier=_observed({"readback_text": text, "verified": True}, observer),
        fetch_observer=observer,
    )
    assert ("VERIFIED" in _outcomes(state)) is verified


@pytest.mark.parametrize("name, verified", [("Echo Co", False), ("Delta Co", True)])
def test_a_reopen_frame_of_another_record_does_not_verify_an_untyped_save(
    name: str, verified: bool, tmp_path: Path
) -> None:
    store = AtomicCartridgeStore(tmp_path / "cart.json")
    store.merge_cartridge(
        AppCartridge("default", reopen_paths={"rec": [{"op": "open"}]})
    )
    observer = _Observer()
    text = f"Name: {name}\nDose: 5"
    tr, state = _prefilled_save_run(
        f"untyped-reopen-{name}",
        cartridge_store=store,
        reopen_executor=_observed(_frame({"readback_text": text}), observer),
        fetch_observer=observer,
    )
    assert ("VERIFIED" in _outcomes(state)) is verified


def test_a_pinned_value_under_another_label_does_not_override_its_own() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Delta Co"}
    other = "Name: Echo Co\nReferred by: Delta Co\nDose: 5\nNotes: PA-77"
    assert not _shows_pins(other, pins)
    assert not _shows_pins("Name: Delta Co\nName: Echo Co", pins)
    assert _shows_pins("Name: Delta Co\nReferred by: Echo Co\nDose: 5", pins)
    assert _shows_pins("Record: Delta Co\nDose: 5", pins)  # no Name label shown


def _submit(fields: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    plan = {"fields": fields, "submit_selector": "Save"}
    return {"type": "fill_form", "raw_action": {"form_plan": plan}, **extra}


def test_a_fill_and_submit_without_is_commit_is_a_commit() -> None:
    tr = SimplexTransducer(
        _Agent([_submit([{"selector": "#d", "value": "5"}])]),
        pinned={"name": "Delta Co"},
    )
    tr.act(_rec_obs("Name: Delta Co"), _task("implicit-commit"))
    [commit] = tr.wal.commits_for("r", "implicit-commit")
    assert [fw["value"] for fw in commit.action_summary["field_writes"]] == ["5"]


@pytest.mark.parametrize(
    "dom, field",
    [
        (  # the control has no label of its own
            [{"selector": "#n", "tag": "input", "value": ""}],
            {"selector": "#n", "field_name": "Notes", "value": "PA-77"},
        ),
        (  # the observation omits the control
            [],
            {"selector": "#n", "name": "Notes", "value": "PA-77"},
        ),
    ],
)
def test_a_fill_and_submit_records_a_plan_field_by_its_plan_name(
    dom: list[dict[str, Any]], field: dict[str, Any]
) -> None:
    tr = SimplexTransducer(
        _Agent([_submit([field], is_commit=True)]), pinned={"name": "Delta Co"}
    )
    dom = [*dom, {"selector": "Save", "tag": "button", "text": "Save"}]
    raw = {"dom_elements": dom}
    tr.act({"url": "https://app.test", "raw_observation": raw}, _task("plan-name"))
    [commit] = tr.wal.commits_for("r", "plan-name")
    writes = commit.action_summary["field_writes"]
    assert [(fw["field_key"], fw["value"], fw["in_form"]) for fw in writes] == [
        ("input|notes", "PA-77", True)
    ]


def test_two_same_label_controls_without_ids_keep_both_values() -> None:
    dom = [
        {"selector": "#n1", "tag": "input", "text": "Notes"},
        {"selector": "#n2", "tag": "input", "text": "Notes"},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": dom}}
    tr = SimplexTransducer(
        _Agent([_fill("#n1", "PA-77"), _fill("#n2", "PA-88"), _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("same-label")
    for _ in range(3):
        tr.act(obs, task)
    [commit] = tr.wal.commits_for("r", "same-label")
    writes = commit.action_summary["field_writes"]
    assert sorted((fw["selector"], fw["value"]) for fw in writes if fw["in_form"]) == [
        ("#n1", "PA-77"),
        ("#n2", "PA-88"),
    ]


def test_a_reopened_control_in_another_form_does_not_confirm_a_write() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n1", "PA-77"),
                {"type": "click", "target_name": "S1", "is_commit": True},
                {"type": "click"},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("reopen-other-form")
    tr.act(_forms_without_ids(), task)
    tr.act(_forms_without_ids("PA-77"), task)  # save form 1
    form2 = _forms_without_ids(note2="PA-77")
    form2["raw_observation"]["dom_elements"] = [
        {**el, "reopened": True}
        for el in form2["raw_observation"]["dom_elements"]
        if el["container"] == "f2"
    ]
    tr.act(form2, task)  # only form 2 is on screen, reopened
    state = tr.get_state("r", "reopen-other-form")
    [note] = [w for w in tr._v3.ep(state).writes if w.value == "PA-77"]
    assert note.selector == "#n1" and not note.confirmed


def _one_form(form: str, value: str = "") -> dict[str, Any]:
    """Only the Notes form or only the Dose form is on screen."""
    sel, label, save = {
        "notes": ("#n", "Notes", "SaveN"),
        "dose": ("#d", "Dose", "SaveD"),
    }[form]
    dom = [
        {"selector": sel, "tag": "input", "text": label, "value": value,
         "container": form},
        {"selector": save, "tag": "button", "text": "Save", "container": form},
    ]  # fmt: skip
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_a_save_keeps_the_draft_of_a_form_no_longer_on_screen() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n", "PA-77"),
                _fill("#d", "5"),
                {"type": "click", "target_name": "SaveD", "is_commit": True},
                {"type": "click", "target_name": "SaveN", "is_commit": True},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = {**_task("hidden-draft"), "instruction": NOTE_TASK}
    tr.act(_one_form("notes"), task)
    tr.act(_one_form("dose"), task)
    tr.act(_one_form("dose", "5"), task)  # save dose; the Notes form is hidden
    tr.act(_one_form("notes", "PA-77"), task)  # back on the Notes form, save
    _dose, notes = tr.wal.commits_for("r", "hidden-draft")
    assert [fw["value"] for fw in notes.action_summary["field_writes"]] == ["PA-77"]


def test_a_short_value_needs_a_separator_after_its_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    note = SavedWrite("input|notes", "2", 1)
    assert not _read_back_in(note, "Name: Delta Co\nNotes2: (empty)")
    assert not _read_back_in(note, "Name: Delta Co\nNotes 2: (empty)")
    assert _read_back_in(note, "Name: Delta Co\nNotes: 2")
    assert _read_back_in(note, "Name: Delta Co\nNotes = 2")


def test_the_same_value_saved_to_another_form_is_not_a_duplicate() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n1", "PA-77"),
                {"type": "click", "target_name": "S1", "is_commit": True},
                _fill("#n2", "PA-77"),
                {"type": "click", "target_name": "S2", "is_commit": True},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("other-form-same-value")
    tr.act(_forms_without_ids(), task)
    tr.act(_forms_without_ids("PA-77"), task)  # save form 1
    tr.act(_forms_without_ids("PA-77"), task)
    tr.act(_forms_without_ids("PA-77", "PA-77"), task)  # save form 2
    state = tr.get_state("r", "other-form-same-value")
    assert not any(iv.kind == "DUPLICATE_SAVE" for iv in state.intervention_log)
    assert len(tr.wal.commits_for("r", "other-form-same-value")) == 2


# -- commit scope, exact pins, wrong-record freshness, control identity (Codex R4)


def _two_saves(tr: SimplexTransducer, task: dict[str, Any]) -> None:
    tr.act(_two_forms(), task)
    tr.act(_two_forms(dose="5"), task)  # save 1: the dose
    tr.act(_two_forms(dose="5"), task)
    tr.act(_two_forms(dose="5", note="PA-77"), task)  # save 2: the notes


_TWO_SAVES = [
    _fill("#d", "5"),
    {"type": "click", "target_name": "SaveD", "is_commit": True},
    _fill("#n", "PA-77"),
    {"type": "click", "target_name": "SaveN", "is_commit": True},
]


def test_a_done_read_back_scoped_to_commit_2_does_not_read_back_commit_1() -> None:
    observer = _Observer()
    answer = {
        "readback_text": DOSE_AND_NOTE,
        "verified": True,
        "verified_commit_indices": [2],
    }
    tr = SimplexTransducer(
        _Agent(_TWO_SAVES + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung2_verifier=_observed(answer, observer),
        fetch_observer=observer,
    )
    task = _task("pre-done-scope")
    _two_saves(tr, task)
    for _ in range(6):
        tr.act(_two_forms(dose="5", note="PA-77"), task)
    writes = tr._v3.ep(tr.get_state("r", "pre-done-scope")).writes
    assert [w.value for w in writes if w.read_back] == ["PA-77"]


def test_verified_keys_scope_a_done_read_back_to_the_commits_they_name() -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    keys: list[str] = []

    def check(*_args: Any) -> Any:
        if not keys:
            return {"verified": False}
        observer.see()
        return {"readback_text": DOSE_AND_NOTE, "verified_keys": list(keys)}

    tr = SimplexTransducer(
        _Agent(_TWO_SAVES + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = _task("verified-keys")
    _two_saves(tr, task)
    first, _second = tr.wal.commits_for("r", "verified-keys")
    keys.append(first.idempotency_key)
    for _ in range(6):
        tr.act(_two_forms(dose="5", note="PA-77"), task)
    state = tr.get_state("r", "verified-keys")
    _first, second = tr.wal.commits_for("r", "verified-keys")
    assert second.state is not SagaState.VERIFIED
    assert state.save_evidence_commit == 1
    assert [w.value for w in tr._v3.ep(state).writes if w.read_back] == ["5"]


def test_a_longer_record_name_does_not_show_the_pinned_one() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Delta Co"}
    assert not _shows_pins("Name: Delta Co West\nDose: 5", pins)
    assert not _shows_pins("Name: Delta Co West | Dose: 5", pins)
    assert _shows_pins("Name: Delta Co, Dose: 5", pins)
    assert _shows_pins("Name: Delta Co | Dose: 5", pins)


def test_a_rejected_wrong_record_read_back_supplies_no_freshness() -> None:
    observer = _Observer()
    answers = [{"readback_text": "Name: Echo Co\nDose: 5", "verified": True,
                "verified_commit_indices": [1]}]  # fmt: skip

    def check(*_args: Any) -> Any:
        if not answers:
            return {"verified": False}
        observer.see()
        return answers.pop(0)

    tr = SimplexTransducer(
        _Agent([_commit()] + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = {**_task("wrong-record-fresh"), "instruction": "Set Dose to '5'. Save it."}
    tr.act(_rec_obs(dose="5"), task)  # save; then the verifier reads Echo Co
    for _ in range(6):  # an ordinary screen of Delta Co, no fetch seen
        tr.act(_rec_obs("Name: Delta Co\nDose: 5", dose="5"), task)
    state = tr.get_state("r", "wrong-record-fresh")
    assert not answers
    assert state.save_evidence_commit == 0
    assert "VERIFIED" not in _outcomes(state)


def test_a_reopened_control_with_another_id_does_not_confirm_a_located_write() -> None:
    from openadapt.transducer_v3_runtime import _same_control

    assert not _same_control(
        ("input|notes", "", "#n1", "f1"), ("input|notes", "n2", "", "")
    )
    assert _same_control(("input|notes", "", "", ""), ("input|notes", "n2", "", ""))
    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n1", "PA-77"),
                {"type": "click", "target_name": "S1", "is_commit": True},
                {"type": "click"},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("reopen-other-id")
    tr.act(_forms_without_ids(), task)
    tr.act(_forms_without_ids("PA-77"), task)  # save form 1
    other = {"id": "n2", "tag": "input", "text": "Notes", "value": "PA-77",
             "reopened": True}  # fmt: skip
    raw = {"dom_elements": [other], "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)
    state = tr.get_state("r", "reopen-other-id")
    [note] = [w for w in tr._v3.ep(state).writes if w.value == "PA-77"]
    assert note.selector == "#n1" and not note.confirmed


def test_a_fill_and_submit_records_a_selector_only_plan_field() -> None:
    field = {"selector": "#extra", "value": "PA-77"}
    tr = SimplexTransducer(
        _Agent([_submit([field], is_commit=True)]), pinned={"name": "Delta Co"}
    )
    dom = [{"selector": "Save", "tag": "button", "text": "Save"}]
    raw = {"dom_elements": dom}
    tr.act({"url": "https://app.test", "raw_observation": raw}, _task("sel-only"))
    [commit] = tr.wal.commits_for("r", "sel-only")
    writes = commit.action_summary["field_writes"]
    assert [(fw["selector"], fw["value"], fw["in_form"]) for fw in writes] == [
        ("#extra", "PA-77", True)
    ]


def test_a_save_control_known_by_its_value_keeps_another_forms_draft() -> None:
    def screen(form: str, value: str = "") -> dict[str, Any]:
        obs = _one_form(form, value)
        save = obs["raw_observation"]["dom_elements"][1]
        save.pop("text")
        save.update(tag="input", type="submit", value="Save")
        return obs

    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n", "PA-77"),
                _fill("#d", "5"),
                {"type": "click", "target_name": "SaveD", "is_commit": True},
                {"type": "click", "target_name": "SaveN", "is_commit": True},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = {**_task("value-save"), "instruction": NOTE_TASK}
    tr.act(screen("notes"), task)
    tr.act(screen("dose"), task)
    tr.act(screen("dose", "5"), task)  # save dose; the Notes form is hidden
    tr.act(screen("notes", "PA-77"), task)  # back on the Notes form, save
    _dose, notes = tr.wal.commits_for("r", "value-save")
    assert [fw["value"] for fw in notes.action_summary["field_writes"]] == ["PA-77"]


def test_a_selector_change_on_one_dom_control_is_one_write() -> None:
    def screen(selector: str, value: str = "", **extra: Any) -> dict[str, Any]:
        dom = [
            {"selector": selector, "id": "n1", "tag": "input", "text": "Notes",
             "value": value, "container": "f1", **extra},
            {"selector": "S1", "tag": "button", "text": "Save", "container": "f1"},
        ]  # fmt: skip
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent(
            [
                _fill("#n1", "PA-71"),
                _fill("[name=notes]", "PA-72"),
                {"type": "click", "target_name": "S1", "is_commit": True},
                {"type": "click"},
            ]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("selector-change")
    tr.act(screen("#n1"), task)
    tr.act(screen("[name=notes]", "PA-71"), task)
    tr.act(screen("[name=notes]", "PA-72"), task)  # save
    [commit] = tr.wal.commits_for("r", "selector-change")
    writes = commit.action_summary["field_writes"]
    assert [fw["value"] for fw in writes if fw["in_form"]] == ["PA-72"]
    tr.act(screen("[name=notes]", "PA-72", reopened=True), task)
    state = tr.get_state("r", "selector-change")
    [note] = [w for w in tr._v3.ep(state).writes if w.in_form]
    assert note.value == "PA-72" and note.confirmed


# -- object-frame keys, strict scope, comma pins, unlabeled controls (Codex R5)


def test_object_frame_naming_an_unlogged_key_covers_no_commit(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    task = _task("absent-key-obj")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs(), task)
    first.act(_rec_obs(dose="5"), task)  # save 1
    first.act(_rec_obs(), task)
    first.act(_rec_obs(), task)
    first.act(_rec_obs(note="Ships Monday"), task)  # save 2, then the crash

    frame = SimpleNamespace(
        is_editable=False, is_toast=False, has_delta=True, record_status="Saved",
        readback_text=MATCH, verified_keys=["absent"],
    )  # fmt: skip
    second = _reopening(frame, tmp_path, WriteAheadSagaLog(wal))
    for _ in range(3):
        second.act(_rec_obs(MATCH, dose="5"), task)
    resumed = second.get_state("r", "absent-key-obj")
    assert resumed.save_evidence_commit == 0
    commits = second.wal.commits_for("r", "absent-key-obj")
    assert all(c.state is not SagaState.VERIFIED for c in commits)


@pytest.mark.parametrize(
    "scope",
    [
        {"verified_keys": "absent"},
        {"verified_keys": [1]},
        {"verified_commit_indices": [1.9]},
        {"verified_commit_indices": [True]},
        {"verified_commit_indices": "1"},
    ],
)
def test_a_malformed_commit_scope_names_no_commit(scope: dict[str, Any]) -> None:
    from openadapt.simplex_transducer import SagaCommitRecord, SagaState, _named_commits

    commits = [
        SagaCommitRecord("r", "t", i, SagaState.PENDING_EFFECT, idempotency_key=f"k{i}")
        for i in (1, 2)
    ]
    assert _named_commits(scope, commits) == []
    assert (
        SimplexTransducer._extract_verified_indices(
            {**scope, "verified": True}, commits
        )
        == []
    )


@pytest.mark.parametrize(
    "scope", [{"verified_keys": "absent"}, {"verified_commit_indices": [1.9]}]
)
def test_a_malformed_scope_on_a_read_back_covers_no_commit(
    scope: dict[str, Any],
) -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    armed: list[bool] = []

    def check(*_args: Any) -> Any:
        if not armed:
            return {"verified": False}
        observer.see()
        return {"readback_text": DOSE_AND_NOTE, "verified": True, **scope}

    tr = SimplexTransducer(
        _Agent(_TWO_SAVES + [{"type": "done"}] * 6),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = _task("malformed-scope")
    _two_saves(tr, task)
    armed.append(True)
    for _ in range(6):
        tr.act(_two_forms(dose="5", note="PA-77"), task)
    state = tr.get_state("r", "malformed-scope")
    assert state.save_evidence_commit == 0
    commits = tr.wal.commits_for("r", "malformed-scope")
    assert all(c.state is not SagaState.VERIFIED for c in commits)


def test_a_comma_does_not_hide_another_record_name() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Delta Co"}
    assert not _shows_pins("Name: Delta Co, West\nDose: 5", pins)
    assert not _shows_pins("Name: Delta Co, Name: Echo Co\nDose: 5", pins)
    assert not _shows_pins("Name: Delta Co; Name: Echo Co", pins)
    assert _shows_pins("Name: Delta Co, Dose: 5", pins)
    assert _shows_pins("Name: Delta Co.\nDose: 5", pins)
    assert _shows_pins("Name: Smith, John\nDose: 5", {"name": "Smith, John"})


def test_a_reopened_control_without_a_locator_does_not_confirm_a_located_write() -> (
    None
):
    from openadapt.transducer_v3_runtime import _same_control

    located, bare = ("input|dose", "d", "#d", ""), ("input|dose", "", "", "")
    assert not _same_control(located, bare)
    assert _same_control(bare, located)  # a legacy write matches by key alone
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("reopen-no-locator")
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save
    dose = {"tag": "input", "text": "Dose", "value": "5", "reopened": True}
    raw = {"dom_elements": [dose], "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)
    state = tr.get_state("r", "reopen-no-locator")
    [write] = tr._v3.ep(state).writes
    assert write.selector == "#d" and not write.confirmed


def test_a_reopened_unlabeled_control_overrules_page_text() -> None:
    field = {"selector": "#n", "value": "Ships Monday"}
    tr = SimplexTransducer(
        _Agent([_submit([field], is_commit=True), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("reopen-unlabeled")
    dom = [
        {"selector": "#n", "tag": "input", "value": ""},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)  # save
    reopened = {"selector": "#n", "tag": "input", "value": "Other value",
                "reopened": True}  # fmt: skip
    text = "Name: Delta Co\nPrevious Notes: Ships Monday"
    raw = {"dom_elements": [reopened], "readback_text": text}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)
    state = tr.get_state("r", "reopen-unlabeled")
    [write] = tr._v3.ep(state).writes
    assert write.selector == "#n" and not write.confirmed


def test_a_standalone_fill_on_an_unlabeled_control_is_logged() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    dom = [
        {"selector": "#n", "tag": "input", "value": ""},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": dom}}
    task = _task("fill-unlabeled")
    tr.act(obs, task)
    tr.act(obs, task)  # save
    [commit] = tr.wal.commits_for("r", "fill-unlabeled")
    writes = commit.action_summary["field_writes"]
    assert [(fw["selector"], fw["value"]) for fw in writes] == [("#n", "PA-77")]
    assert all(fw["field_key"] for fw in writes)


def test_commit_verified_names_only_commits_the_log_marks_verified() -> None:
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    armed: list[bool] = []

    def check(*_args: Any) -> Any:
        if not armed:
            return {"verified": False}
        observer.see()
        return {"readback_text": DOSE_AND_NOTE, "verified_commit_indices": [1]}

    tr = SimplexTransducer(
        _Agent(list(_TWO_SAVES)),
        pinned={"name": "Delta Co"},
        rung3_verifier=check,
        fetch_observer=observer,
    )
    task = _task("hint-scope")
    _two_saves(tr, task)
    armed.append(True)
    state = tr.get_state("r", "hint-scope")
    reconciled = tr._reconcile_pending_commits(state, _two_forms(), task)
    verified = [
        c.commit_index
        for c in tr.wal.commits_for("r", "hint-scope")
        if c.state is SagaState.VERIFIED
    ]
    assert reconciled == verified


# -- monotonic commits, locator matching, null scope, pins, toast (Codex R6) --


def test_verifying_a_later_commit_first_does_not_reuse_an_earlier_index() -> None:
    from openadapt.simplex_transducer import SagaState

    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "C")
    ]
    tr = SimplexTransducer(
        _Agent(saves), config=SupervisorConfig(require_fresh_view_for_saves=False)
    )
    task = _task("out-of-order")
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    tr.act(obs, task)  # commit 1
    tr.act(obs, task)  # commit 2
    state = tr.get_state("r", "out-of-order")
    assert tr._mark_verified(state, 2, tier=1)
    assert state.next_commit_index == 3
    tr.act(obs, task)  # a third, distinct save
    commits = {c.commit_index: c for c in tr.wal.commits_for("r", "out-of-order")}
    assert sorted(commits) == [1, 2, 3]
    assert commits[1].state is SagaState.PENDING_EFFECT
    assert commits[2].state is SagaState.VERIFIED
    assert commits[3].state is SagaState.PENDING_EFFECT


def test_a_label_that_appears_on_reopen_still_finds_the_written_control() -> None:
    field = {"selector": "#n", "value": "Ships Monday"}
    tr = SimplexTransducer(
        _Agent([_submit([field], is_commit=True), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("reopen-labelled")
    dom = [
        {"selector": "#n", "id": "n", "tag": "input", "value": ""},
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)  # save
    reopened = {"selector": "#n", "id": "n", "tag": "input", "text": "Notes",
                "value": "Other value", "reopened": True}  # fmt: skip
    text = "Name: Delta Co\nPrevious Notes: Ships Monday"
    raw = {"dom_elements": [reopened], "readback_text": text}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)
    state = tr.get_state("r", "reopen-labelled")
    [write] = tr._v3.ep(state).writes
    assert write.selector == "#n" and not write.confirmed


def test_a_label_that_appears_before_save_keeps_the_write_in_the_form() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("label-before-save")

    def obs(label: str) -> dict[str, Any]:
        note = {"selector": "#n", "id": "n", "tag": "input", "value": "", "text": label}
        dom = [note, {"selector": "Save", "tag": "button", "text": "Save"}]
        return {"url": "https://app.test", "raw_observation": {"dom_elements": dom}}

    tr.act(obs(""), task)  # typed into an unlabelled control
    tr.act(obs("Notes"), task)  # save, the control now labelled
    [write] = tr._v3.ep(tr.get_state("r", "label-before-save")).writes
    assert write.selector == "#n" and write.in_form


@pytest.mark.parametrize("name", ["verified_keys", "verified_commit_indices"])
def test_an_explicit_null_scope_names_no_commit(name: str) -> None:
    from types import SimpleNamespace

    from openadapt.simplex_transducer import SagaCommitRecord, SagaState, _named_commits

    commits = [
        SagaCommitRecord("r", "t", i, SagaState.PENDING_EFFECT, idempotency_key=f"k{i}")
        for i in (1, 2)
    ]
    for scope in ({name: None}, SimpleNamespace(**{name: None})):
        assert _named_commits(scope, commits) == []
        assert SimplexTransducer._frame_indices(scope, commits) == []
    verified = {name: None, "verified": True}
    assert SimplexTransducer._extract_verified_indices(verified, commits) == []
    assert _named_commits({}, commits) is None  # absent: unscoped
    assert _named_commits(SimpleNamespace(), commits) is None


def test_a_bulleted_name_or_a_time_in_a_name_is_read_whole() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Delta Co"}
    assert not _shows_pins("• Name: Echo Co\nReferred by: Delta Co", pins)
    assert not _shows_pins("- Name: Echo Co\nReferred by: Delta Co", pins)
    assert _shows_pins("• Name: Delta Co\nDose: 5", pins)
    timed = {"name": "Delta Co, 24:7 Services"}
    assert _shows_pins("Name: Delta Co, 24:7 Services\nDose: 5", timed)
    assert not _shows_pins("Name: Delta Co, 24:7 Services", pins)
    assert _shows_pins("Name: Delta Co, Dose: 5", pins)


@pytest.mark.parametrize("as_object", [False, True])
def test_a_toast_frame_never_verifies(as_object: bool) -> None:
    from types import SimpleNamespace

    frame = {"is_editable": False, "toast": True, "has_delta": True,
             "record_status": "Saved"}  # fmt: skip
    tr = SimplexTransducer(_Agent([]))
    ok, reason, _ = tr._evaluate_verification_frame(
        SimpleNamespace(**frame) if as_object else frame
    )
    assert not ok and "Toast" in reason


def test_a_refused_restored_commit_is_not_announced_and_verifies_later(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("restored-refused")
    first = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}]
            + [_fill("#n", "Ships Monday"), {**_commit(), "text": "second"}]
        ),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save 1
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", note="Ships Monday"), task)  # save 2
    # The process dies here, both saves pending.

    second = SimplexTransducer(
        _Agent([{"type": "click"}] * 3), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    # Only the dose is on screen: commit 2's note is not read back, so commit 1
    # is refused and must not be announced as saved.
    second.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    resumed = second.get_state("r", "restored-refused")
    assert not second.wal.is_commit_verified("r", "restored-refused", 1)
    assert not any(iv.kind == "COMMIT_ALREADY_SAVED" for iv in resumed.intervention_log)
    both = _rec_obs("Name: Delta Co", dose="5", note="Ships Monday", reopened=True)
    second.act(both, task)
    states = [c.state for c in second.wal.commits_for("r", "restored-refused")]
    assert states == [SagaState.VERIFIED, SagaState.VERIFIED]
    notes = [iv.delta_note for iv in resumed.intervention_log
             if iv.kind == "COMMIT_ALREADY_SAVED"]  # fmt: skip
    assert "restored_commit_confirmed=1" in notes


def test_a_verified_reconciled_index_does_not_stall_the_next_save(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "C", "D")
    ]
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = _task("stall")
    first = SimplexTransducer(
        _Agent(saves[:2]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)
    first.act(obs, task)  # commits 1 and 2 pending, then the crash
    second = SimplexTransducer(
        _Agent(saves[2:]), config=config, wal=WriteAheadSagaLog(wal)
    )
    state = second.get_state("r", "stall")
    assert state.next_commit_index == 1
    second.act(obs, task)  # retried onto commit 1
    assert second._mark_verified(state, 2, tier=1)
    assert state.next_commit_index == 3
    second.act(obs, task)  # a new save
    commits = {c.commit_index: c for c in second.wal.commits_for("r", "stall")}
    assert sorted(commits) == [1, 2, 3]
    assert commits[2].state is SagaState.VERIFIED
    assert not any(iv.kind == "WAL_SKIP_VERIFIED" for iv in state.intervention_log)


def test_a_shifted_selector_keeps_a_labelled_write_in_the_form() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#a", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("selector-shift")

    def obs(selector: str) -> dict[str, Any]:
        note = {"selector": selector, "tag": "input", "value": "", "text": "Notes"}
        dom = [note, {"selector": "Save", "tag": "button", "text": "Save"}]
        return {"url": "https://app.test", "raw_observation": {"dom_elements": dom}}

    tr.act(obs("#a"), task)
    tr.act(obs("#b"), task)  # save: the same Notes control, a new selector
    [write] = tr._v3.ep(tr.get_state("r", "selector-shift")).writes
    assert write.in_form


# -- locator identity, scope at DONE, WAL cursor, read-back fields (Codex R7) --


def _screen(*els: dict[str, Any], text: str = "Name: Delta Co") -> dict[str, Any]:
    dom = [*els, {"selector": "Save", "tag": "button", "text": "Save"}]
    raw = {"dom_elements": dom, "readback_text": text}
    return {"url": "https://app.test", "raw_observation": raw}


def _input(selector: str, label: str = "", value: str = "", **extra: Any) -> dict:
    return {"selector": selector, "tag": "input", "text": label, "value": value,
            **extra}  # fmt: skip


def test_a_reused_selector_never_verifies_another_field() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#a", "text": "5"},
                _commit(),
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("reused-selector")
    tr.act(_screen(_input("#a", "Dose", id="dose")), task)
    # Save: Dose moved to #b; an unrelated Count now sits at #a.
    tr.act(_screen(_input("#b", "Dose", "5", id="dose"), _input("#a", "Count")), task)
    tr.act(
        _screen(
            _input("#b", "Dose", "50", reopened=True),
            _input("#a", "Count", "5", reopened=True),
        ),  # fmt: skip
        task,
    )
    [write] = tr._v3.ep(tr.get_state("r", "reused-selector")).writes
    assert write.selector == "#b" and not write.confirmed


def test_a_save_finds_its_field_by_dom_id_before_a_reused_selector() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("id-first")
    tr.act(_screen(_input("#n", "Notes", id="note")), task)
    save = _screen(
        _input("#n2", "Notes", "PA-77", id="note", form="f"),
        _input("#n", "Search", form="toolbar"),
    )
    save["raw_observation"]["dom_elements"][-1]["form"] = "f"
    tr.act(save, task)
    [write] = tr._v3.ep(tr.get_state("r", "id-first")).writes
    assert write.in_form and write.selector == "#n2"


def test_retyping_a_control_whose_label_appeared_blocks_its_confirmation() -> None:
    field = {"selector": "#n", "value": "Ships Monday"}
    tr = SimplexTransducer(
        _Agent(
            [
                _submit([field], is_commit=True),
                {"type": "fill", "target_name": "#n", "text": "Ships Monday"},
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("retype-labelled")
    tr.act(_screen(_input("#n", id="n")), task)  # save into an unlabelled control
    tr.act(_screen(_input("#n", "Notes", id="n")), task)  # typed again, now labelled
    tr.act(_screen(_input("#n", "Notes", "Ships Monday", id="n", reopened=True)), task)
    [write] = tr._v3.ep(tr.get_state("r", "retype-labelled")).writes
    assert write.field_key == "input|#n" and not write.confirmed


@pytest.mark.parametrize("label", ["", "Notes"])
def test_a_replayed_save_after_a_restart_is_a_duplicate_when_a_label_appears(
    label: str, tmp_path: Path
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("dup-label")
    submit = _submit([{"selector": "#n", "value": "PA-77"}], is_commit=True)
    first = SimplexTransducer(
        _Agent([submit]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(_screen(_input("#n", id="n")), task)  # save, then the crash
    second = SimplexTransducer(
        _Agent([dict(submit), {"type": "click"}]),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_screen(_input("#n", label, id="n")), task)
    state = second.get_state("r", "dup-label")
    assert any(iv.kind == "DUPLICATE_SAVE" for iv in state.intervention_log)
    assert len(second.wal.commits_for("r", "dup-label")) == 1


def test_a_numbered_identity_field_is_read_as_a_field() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    pins = {"name": "Delta Co"}
    assert not _shows_pins("1. Name: Echo Co\n2. Referred by: Delta Co", pins)
    assert not _shows_pins("1) Name: Echo Co\n2) Referred by: Delta Co", pins)
    assert not _shows_pins("Name: Delta Co, 2. Name: Echo Co", pins)
    assert _shows_pins("1. Name: Delta Co\n2. Dose: 5", pins)
    assert _shows_pins("Name: Delta Co, 2. Dose: 5", pins)
    assert _read_back_in(
        SavedWrite("input|dose", "5", 1), "1. Name: Delta Co\n2. Dose: 5"
    )


@pytest.mark.parametrize("name", ["verified_keys", "verified_commit_indices"])
@pytest.mark.parametrize("path", ["rung3", "rung2", "frame"])
def test_an_explicit_null_scope_verifies_no_commit_at_done(
    name: str, path: str
) -> None:
    result = {"verified": True, "readback_text": "Saved", name: None}
    kwargs: dict[str, Any] = {}
    if path in ("rung3", "rung2"):
        kwargs[f"{path}_verifier"] = lambda *_a: dict(result)
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "click", "target_name": "SaveA", "is_commit": True},
                {"type": "done"},
            ]
        ),  # fmt: skip
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        **kwargs,
    )
    task = _task("null-scope-done")
    obs: dict[str, Any] = {"url": "https://app.test", "raw_observation": {}}
    tr.act(obs, task)  # commit 1
    if path == "frame":
        obs = {**obs, "verification_frame": _frame({name: None})}
    tr.act(obs, task)  # DONE
    state = tr.get_state("r", "null-scope-done")
    assert not tr.wal.is_commit_verified("r", "null-scope-done", 1)
    assert "VERIFIED" not in _outcomes(state)


def test_a_retried_pending_commit_skips_past_a_verified_later_one(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A", "C")
    ]
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = _task("retry-cursor")
    first = SimplexTransducer(
        _Agent(saves[:2]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)
    first.act(obs, task)
    assert first._mark_verified(first.get_state("r", "retry-cursor"), 2, tier=1)
    # The crash: commit 1 pending, commit 2 verified.
    second = SimplexTransducer(
        _Agent(saves[2:]), config=config, wal=WriteAheadSagaLog(wal)
    )
    state = second.get_state("r", "retry-cursor")
    assert state.next_commit_index == 1
    second.act(obs, task)  # SaveA retried onto commit 1
    assert state.next_commit_index == 3
    second.act(obs, task)  # SaveC, a new save
    commits = {c.commit_index: c for c in second.wal.commits_for("r", "retry-cursor")}
    assert sorted(commits) == [1, 2, 3]
    assert commits[2].state is SagaState.VERIFIED
    assert not any(iv.kind == "WAL_SKIP_VERIFIED" for iv in state.intervention_log)


def test_page_text_never_verifies_a_value_its_own_field_contradicts() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|notes", "Ships Monday", 1)
    assert not _read_back_in(w, "Notes: Rejected\nPrevious Notes: Ships Monday")
    assert not _read_back_in(w, "- Notes: Rejected | Previous Notes: Ships Monday")
    # Its own field read twice, once another value: which is saved is unknown.
    assert not _read_back_in(w, "Notes: Rejected\nNotes: Ships Monday")
    # Its field's history is not its field (Codex R18).
    assert not _read_back_in(w, "Name: Delta Co\nPrevious Notes: Ships Monday")
    assert _read_back_in(w, "Notes:\nShips Monday")
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("own-field-contradicts")
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", note="Ships Monday"), task)  # save
    text = "Name: Delta Co\nNotes: Rejected\nPrevious Notes: Ships Monday"
    tr.act(_rec_obs(text), task)
    state = tr.get_state("r", "own-field-contradicts")
    assert not any(w.confirmed for w in tr._v3.ep(state).writes)


def test_a_later_reopened_view_contradicting_a_confirmed_value_unconfirms_it() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
    )
    task = _task("later-contradiction")
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save
    tr.act(_rec_obs("Name: Delta Co", dose="5", reopened=True), task)
    state = tr.get_state("r", "later-contradiction")
    [write] = tr._v3.ep(state).writes
    assert write.confirmed
    tr.act(_rec_obs("Name: Delta Co", dose="50", reopened=True), task)
    assert not write.confirmed
    assert tr._v3.unseen_writes(state) == [write]
    tr.act(_rec_obs("Name: Delta Co", dose="", reopened=False), task)
    assert not write.confirmed  # a screen that omits it does not restore it


# -- save-screen control, free-text fields, step cap, scope, record (Codex R8) --


def _r8_writes(tr: SimplexTransducer, name: str) -> list[Any]:
    return tr._v3.ep(tr.get_state("r", name)).writes


def test_r8_a_dom_id_shared_with_another_frame_keeps_the_field_in_the_form() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-dup-id")
    tr.act(_screen(_input("#n", "Notes", id="memo")), task)
    # Save: the toolbar frame, listed last, reuses the id ``memo``.
    save = _screen(
        _input("#n", "Notes", "PA-77", id="memo", form="record"),
        _input("#t", "Search", id="memo", form="toolbar"),
    )
    save["raw_observation"]["dom_elements"][-1]["form"] = "record"
    tr.act(save, task)
    [write] = _r8_writes(tr, "r8-dup-id")
    assert write.in_form and write.selector == "#n" and write.container == "record"


def test_r8_a_reused_selector_with_another_label_is_not_the_saved_field() -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#a", "text": "PA-77"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-reused-selector")
    tr.act(_screen(_input("#a", "Notes")), task)
    # Save: Notes moved to #b in the form; a toolbar Search now sits at #a.
    save = _screen(
        _input("#b", "Notes", "PA-77", form="f"), _input("#a", "Search", form="bar")
    )
    save["raw_observation"]["dom_elements"][-1]["form"] = "f"
    tr.act(save, task)
    [write] = _r8_writes(tr, "r8-reused-selector")
    assert write.in_form and write.selector == "#b"


def test_r8_a_save_records_the_label_and_form_its_screen_shows() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#x", "text": "5"},
                _commit(),
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-adopt-label")
    tr.act(_screen(_input("#x")), task)  # typed into an unlabelled control
    save = _screen(_input("#x", "Dose", "5", form="details"))
    save["raw_observation"]["dom_elements"][-1]["form"] = "details"
    tr.act(save, task)
    tr.act(_screen(_input("#x", "Count", "5", form="other", reopened=True)), task)
    [write] = _r8_writes(tr, "r8-adopt-label")
    assert (write.field_key, write.container) == ("input|dose", "details")
    assert not write.confirmed  # Count in another form is not the Dose field


def test_r8_a_resumed_save_is_compared_at_its_save_screen_locator(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("r8-dup-locator")
    submit = _submit([{"selector": "#b", "value": "PA-77"}], is_commit=True)
    first = SimplexTransducer(
        _Agent([submit]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(_screen(_input("#b", "Notes")), task)  # save at #b, then the crash
    second = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#a", "text": "PA-77"},
                _commit(),
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_screen(_input("#a", "Notes", id="n")), task)  # retyped at #a
    second.act(_screen(_input("#b", "Notes", "PA-77", id="n")), task)  # back at #b
    state = second.get_state("r", "r8-dup-locator")
    assert any(iv.kind == "DUPLICATE_SAVE" for iv in state.intervention_log)
    [commit] = second.wal.commits_for("r", "r8-dup-locator")
    assert commit.state is SagaState.PENDING_EFFECT  # never re-sent


def test_r8_a_draft_in_another_control_never_masks_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#d", "text": "5"},
                _commit(),
                {"type": "fill", "target_name": "#other", "text": "99"},
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-other-draft")

    def screen(dose: str = "", *, reopened: bool = False) -> dict[str, Any]:
        return _screen(
            _input("#d", "Dose", dose, form="f1", reopened=reopened),
            _input("#other", "Dose", form="f2"),
        )

    tr.act(screen(), task)
    tr.act(screen("5"), task)  # save
    tr.act(screen("5", reopened=True), task)  # confirmed; 99 typed into #other
    [write] = _r8_writes(tr, "r8-other-draft")
    assert write.confirmed
    tr.act(screen("50", reopened=True), task)  # #d reopened shows 50
    assert not write.confirmed


def test_r8_free_text_fields_end_at_a_line_or_the_next_label() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_values,
        _read_back_in,
        _shows_pins,
    )

    w = SavedWrite("input|notes", "Ships Monday", 1)
    assert not _read_back_in(w, "Notes:\nRejected\nPrevious Notes: Ships Monday")
    assert not _read_back_in(w, "Notes: Ships Monday; canceled")
    assert _read_back_in(w, "Notes: Ships Monday; Status: Active")
    assert _read_back_in(w, "Notes:\n\nShips Monday")
    whole = SavedWrite("input|notes", "Ships Monday; call first.", 1)
    assert _read_back_in(whole, "Notes: Ships Monday; call first.")
    assert _field_values("Name: Delta Co; Dose: 5", "dose") == ["5"]
    assert _field_values("Notes:\nStatus: Active", "notes") == [""]
    pins = {"name": "Delta Co"}
    assert _shows_pins("Name:\nDelta Co\nDose: 5", pins)
    assert not _shows_pins("Name:\nEcho Co\nReferred by: Delta Co", pins)


def test_r8_text_contradicting_a_confirmed_value_unconfirms_it() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-text-contradicts")
    tr.act(_rec_obs("Name: Delta Co"), task)
    tr.act(_rec_obs("Name: Delta Co", note="Ships Monday"), task)  # save
    tr.act(_rec_obs("Name: Delta Co", note="Ships Monday", reopened=True), task)
    [write] = _r8_writes(tr, "r8-text-contradicts")
    assert write.confirmed
    text_only = {"dom_elements": [], "readback_text": "Name: Delta Co\nNotes: Rejected"}
    tr.act({"url": "https://app.test", "raw_observation": text_only}, task)
    assert not write.confirmed


def test_r8_the_step_cap_verifies_the_retried_commit(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A")
    ]
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r8-cap-retry", "instruction": "Save it."}
    first = SimplexTransducer(
        _Agent(saves[:2]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)
    first.act(obs, task)
    assert first._mark_verified(first.get_state("r", "r8-cap-retry"), 2, tier=1)
    passing = {"on": False}
    second = SimplexTransducer(
        _Agent(saves[2:]),
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {"verified": passing["on"]},
    )
    second.act(obs, task)  # SaveA retried onto commit 1; the cursor moves to 3
    passing["on"] = True
    receipt = second._facts.finalize_on_step_cap(obs, task)
    assert receipt.commit_index == 1
    commits = {c.commit_index: c for c in second.wal.commits_for("r", "r8-cap-retry")}
    assert commits[1].state is SagaState.VERIFIED


def test_r8_the_step_cap_rechecks_its_final_reopened_screen() -> None:
    fields = [
        {"selector": "#d", "value": "5"},
        {"selector": "#n", "value": "Ships Monday"},
    ]
    passing = {"on": False}
    tr = SimplexTransducer(
        _Agent([_submit(fields, is_commit=True), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        rung2_verifier=lambda *_a: {
            "verified": passing["on"],
            "readback_text": "Name: Delta Co",
        },
    )
    task = {"run_id": "r", "task_id": "r8-cap-recheck", "instruction": "Update it."}
    tr.act(_rec_obs("Name: Delta Co"), task)  # fill and submit
    tr.act(
        _rec_obs("Name: Delta Co", dose="5", note="Ships Monday", reopened=True), task
    )
    assert all(w.confirmed for w in _r8_writes(tr, "r8-cap-recheck"))
    passing["on"] = True
    final = _rec_obs("Name: Delta Co", dose="5", note="Rejected", reopened=True)
    receipt = tr._facts.finalize_on_step_cap(final, task)
    assert str(receipt.outcome) != "VERIFIED"
    assert not tr.wal.is_commit_verified("r", "r8-cap-recheck", 1)


@pytest.mark.parametrize("name", ["verified_keys", "verified_commit_indices"])
@pytest.mark.parametrize("path", ["obligations", "step_cap"])
def test_r8_an_explicit_null_scope_verifies_nothing_on_any_path(
    name: str, path: str
) -> None:
    result = {"verified": True, "readback_text": "Name: Delta Co\nDose: 5", name: None}
    config = SupervisorConfig(
        require_fresh_view_for_saves=False, enable_obligation_compiler=True
    )
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#d", "text": "5"},
                _commit(),
                {"type": "done"},
            ]
        ),  # fmt: skip
        config=config,
        rung2_verifier=lambda *_a: dict(result),
    )
    task = _task("r8-null-scope")
    if path == "step_cap":
        task = {**task, "instruction": "Save it."}
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)  # commit 1
    if path == "step_cap":
        tr._facts.finalize_on_step_cap(_rec_obs(), task)
    else:
        tr.act(_rec_obs(), task)  # DONE
    state = tr.get_state("r", "r8-null-scope")
    assert not tr.wal.is_commit_verified("r", "r8-null-scope", 1)
    assert "VERIFIED" not in _outcomes(state)


@pytest.mark.parametrize("shown_in", ["control", "text"])
def test_r8_another_fields_value_never_meets_an_obligation(shown_in: str) -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-wrong-field")  # asks for Dose = 5
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count")), task)
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count", "5")), task)  # save
    count = _input("#c", "Count", "5", reopened=True)
    if shown_in == "control":
        reopen = _screen(_input("#d", "Dose", "50", reopened=True), count)
    else:
        reopen = _screen(count, text="Name: Delta Co\nDose: 50")
    for _ in range(4):
        tr.act(reopen, task)
    state = tr.get_state("r", "r8-wrong-field")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r8-wrong-field", 1)


def test_r8_a_save_on_another_record_never_verifies_on_the_pinned_one() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("r8-wrong-record")
    tr.act(_screen(_input("#d", "Dose"), text="Name: Echo Co"), task)
    tr.act(_screen(_input("#d", "Dose", "5"), text="Name: Echo Co"), task)  # save
    for _ in range(4):  # Delta Co, whose Dose already reads 5
        tr.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = tr.get_state("r", "r8-wrong-record")
    [write] = _r8_writes(tr, "r8-wrong-record")
    assert write.off_record and not write.confirmed
    assert [fw["off_record"] for fw in tr._v3.field_writes_for(state, 1)] == [True]
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r8-wrong-record", 1)


def test_r8_an_attached_verifier_refusal_is_never_overruled() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(attached_verifier_only=True),
        rung2_verifier=lambda *_a: {"verified": False, "readback_text": "x"},
    )
    task = _task("r8-attached-only")
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save
    for _ in range(4):
        tr.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = tr.get_state("r", "r8-attached-only")
    assert _outcomes(state) and "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r8-attached-only", 1)


def test_r8_a_refusal_naming_a_commit_never_reconciles_it(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r8-refused", "instruction": "Save it."}
    first = SimplexTransducer(
        _Agent([_commit()]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)  # commit 1 pending, then the crash
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung3_verifier=lambda *_a: {"verified": False, "verified_commit_indices": [1]},
    )
    second.act(obs, task)  # crash resume reconciles pending commits
    assert not second.wal.is_commit_verified("r", "r8-refused", 1)


# -- empty fields, restarts, retries, shared selectors, scope, records (Codex R9) --


def test_r9_an_empty_own_field_is_never_met_by_another_fields_value() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("r9-empty-dose")  # asks for Dose = 5
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count")), task)
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count", "5")), task)  # save
    reopen = _screen(
        _input("#d", "Dose", "", reopened=True),
        _input("#c", "Count", "5", reopened=True),
    )
    for _ in range(4):
        tr.act(reopen, task)
    state = tr.get_state("r", "r9-empty-dose")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r9-empty-dose", 1)


def test_r9_a_restart_never_verifies_from_the_screen_when_verifier_only(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("r9-restart-verifier-only")
    config = SupervisorConfig(
        attached_verifier_only=True, require_fresh_view_for_saves=False
    )
    first = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]),
        pinned=pinned,
        config=config,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_screen(_input("#d", "Dose")), task)
    first.act(_screen(_input("#d", "Dose", "5")), task)  # save, then the crash
    second = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned=pinned,
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {"verified": False},
    )
    for _ in range(2):
        second.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    assert not second.wal.is_commit_verified("r", "r9-restart-verifier-only", 1)


def test_r9_done_after_a_retry_verifies_the_retried_commit_only(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A")
    ]
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r9-done-retry", "instruction": "Save it."}
    first = SimplexTransducer(
        _Agent(saves[:2]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)
    first.act(obs, task)
    assert first._mark_verified(first.get_state("r", "r9-done-retry"), 2, tier=1)
    passing = {"on": False}
    second = SimplexTransducer(
        _Agent([saves[2], {"type": "done"}]),
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {
            "verified": passing["on"],
            "verified_commit_indices": [2],
        },
    )
    second.act(obs, task)  # SaveA retried onto commit 1
    passing["on"] = True
    second.act(obs, task)  # DONE: the verifier speaks only for commit 2
    state = second.get_state("r", "r9-done-retry")
    assert not any(
        str(r.outcome) == "VERIFIED" and r.commit_index == 2 for r in state.receipts
    )
    commits = {c.commit_index: c for c in second.wal.commits_for("r", "r9-done-retry")}
    assert commits[1].state is not SagaState.VERIFIED


def test_r9_a_shared_selector_never_relabels_the_saved_field() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#d", "text": "5"},
                {"type": "fill", "target_name": ".memo", "text": "PA-77"},
                _commit(),
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r9-shared-selector")
    form = [
        _input("#d", "Dose", form="record"),
        _input(".memo", "Notes", id="notes", form="record"),
    ]
    tr.act(_screen(*form), task)
    tr.act(_screen(*form), task)
    # Save: a toolbar Search, listed after Notes, shares its selector.
    save = _screen(
        _input("#d", "Dose", "5", form="record"),
        _input(".memo", "Notes", "PA-77", id="notes", form="record"),
        _input(".memo", "Search", id="search", form="toolbar"),
    )
    save["raw_observation"]["dom_elements"][-1]["form"] = "record"
    tr.act(save, task)
    notes = [w for w in _r8_writes(tr, "r9-shared-selector") if w.value == "PA-77"]
    assert [(w.field_key, w.in_form) for w in notes] == [("input|notes", True)]


def test_r9_a_dom_id_first_seen_at_save_is_kept_for_the_write() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": ".memo", "text": "Ships Monday"},
                _commit(),
                {"type": "click"},
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r9-save-dom-id")
    tr.act(_screen(_input(".memo", "Notes")), task)  # no id reported yet
    tr.act(_screen(_input(".memo", "Notes", "Ships Monday", id="current")), task)
    [write] = _r8_writes(tr, "r9-save-dom-id")
    state = tr.get_state("r", "r9-save-dom-id")
    assert write.dom_id == "current"
    assert [fw["dom_id"] for fw in tr._v3.field_writes_for(state, 1)] == ["current"]
    # Reopened: the saved control moved to .current; another Notes took .memo.
    tr.act(
        _screen(
            _input(".current", "Notes", "Rejected", id="current", reopened=True),
            _input(".memo", "Notes", "Ships Monday", id="other", reopened=True),
        ),
        task,
    )
    assert not write.confirmed


def test_r9_a_verifier_contradiction_unconfirms_a_confirmed_write() -> None:
    observer = _Observer()
    answer = {"verified": True, "readback_text": "Name: Delta Co"}
    tr = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _fill("#n", "Ships Monday"), _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 6
        ),
        pinned={"name": "Delta Co"},
        fetch_observer=observer,
        rung2_verifier=lambda *_a: (observer.see(), dict(answer))[1],
    )
    task = _task("r9-verifier-contradiction")
    tr.act(_rec_obs(), task)
    tr.act(_rec_obs(dose="5"), task)
    tr.act(_rec_obs(dose="5", note="Ships Monday"), task)  # save
    tr.act(
        _rec_obs("Name: Delta Co", dose="5", note="Ships Monday", reopened=True), task
    )
    writes = _r8_writes(tr, "r9-verifier-contradiction")
    assert all(w.confirmed for w in writes)
    # The observed server reload at DONE shows the record, Dose, and Notes
    # reading another value.
    answer["readback_text"] = "Name: Delta Co\nDose: 5\nNotes: Rejected"
    for _ in range(4):  # no read-back on this screen: only the verifier's
        tr.act(_rec_obs(dose="5", note="Ships Monday"), task)
    state = tr.get_state("r", "r9-verifier-contradiction")
    [note] = [w for w in writes if w.value == "Ships Monday"]
    assert "VERIFIED" not in _outcomes(state)
    assert not note.confirmed and not note.read_back


def test_r9_a_save_with_no_fill_on_another_record_never_verifies() -> None:
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}, {"type": "done"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        rung2_verifier=lambda *_a: {
            "verified": True,
            "readback_text": "Name: Delta Co\nDose: 5",
        },
    )
    task = _task("r9-off-record-commit")
    tr.act(_screen(_input("#d", "Dose", "5"), text="Name: Echo Co"), task)  # save
    for _ in range(3):
        tr.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = tr.get_state("r", "r9-off-record-commit")
    [commit] = tr.wal.commits_for("r", "r9-off-record-commit")
    assert commit.action_summary.get("off_record") is True
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r9-off-record-commit", 1)


def test_r9_an_on_record_write_never_supersedes_an_off_record_one() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "7"}, _commit()]
            + [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("r9-off-record-superseded")
    echo = "Name: Echo Co"
    tr.act(_screen(_input("#d", "Dose"), text=echo), task)
    tr.act(_screen(_input("#d", "Dose", "7"), text=echo), task)  # save on Echo
    tr.act(_screen(_input("#d", "Dose")), task)  # Delta: the same control again
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save on Delta
    for _ in range(4):
        tr.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = tr.get_state("r", "r9-off-record-superseded")
    assert "VERIFIED" not in _outcomes(state)
    echo_write = _r8_writes(tr, "r9-off-record-superseded")[0]
    assert echo_write.off_record and not echo_write.superseded
    assert not tr.wal.is_commit_verified("r", "r9-off-record-superseded", 1)


def test_r9_a_screens_explicit_empty_scope_verifies_nothing() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}, {"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
    )
    task = _task("r9-screen-scope")
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save
    reopen = _screen(_input("#d", "Dose", "5", reopened=True))
    reopen["raw_observation"]["verified_commit_indices"] = []
    for _ in range(4):
        tr.act(reopen, task)
    state = tr.get_state("r", "r9-screen-scope")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r9-screen-scope", 1)


def test_r9_a_refused_frame_never_reconciles_a_pending_commit(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r9-refused-frame", "instruction": "Save it."}
    first = SimplexTransducer(
        _Agent([_commit()]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)  # commit 1 pending, then the crash
    second = SimplexTransducer(
        _Agent([{"type": "click"}, {"type": "done"}]),
        config=config,
        wal=WriteAheadSagaLog(wal),
    )
    refused = _frame({"verified": False, "verified_commit_indices": [1]})
    for _ in range(2):
        second.act({**obs, "verification_frame": refused}, task)
    state = second.get_state("r", "r9-refused-frame")
    assert not second.wal.is_commit_verified("r", "r9-refused-frame", 1)
    assert "VERIFIED" not in _outcomes(state)


def test_r9_a_resumed_save_on_an_editable_form_of_the_record_is_not_resent(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    task = _task("r9-editable-dup")

    def editable(value: str = "") -> dict[str, Any]:
        obs = _screen(_input("#d", "Dose", value))
        obs["raw_observation"]["is_editable"] = True
        return obs

    fill = {"type": "fill", "target_name": "#d", "text": "5"}
    first = SimplexTransducer(
        _Agent([fill, _commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(editable(), task)
    first.act(editable("5"), task)  # save, then the crash
    second = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}]),
        pinned=pinned,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(editable(), task)
    second.act(editable("5"), task)  # the same save again
    state = second.get_state("r", "r9-editable-dup")
    assert any(iv.kind == "DUPLICATE_SAVE" for iv in state.intervention_log)
    [commit] = second.wal.commits_for("r", "r9-editable-dup")
    assert commit.state is SagaState.PENDING_EFFECT  # never re-sent


def test_r9_a_short_value_on_the_line_below_its_label_is_read_back() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|notes", "PA-77", 1)
    assert _read_back_in(w, "Name: Delta Co\nNotes:\nPA-77")
    assert not _read_back_in(w, "Name: Delta Co\nPrevious Notes:\nPA-77")


def test_r9_a_retried_commit_verifies_in_the_receipt_and_the_wal(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A")
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r9-retry-fresh", "instruction": INSTRUCTION}
    first = SimplexTransducer(_Agent(saves[:2]), wal=WriteAheadSagaLog(wal))
    first.act(obs, task)
    first.act(obs, task)
    first_state = first.get_state("r", "r9-retry-fresh")
    first_state.save_evidence_commit = 2  # a fresh view verified commit 2
    first_state.save_evidence_commits = {2}
    assert first._mark_verified(first_state, 2, tier=1)
    observer = _Observer()
    passing = {"on": False}
    second = SimplexTransducer(
        _Agent([saves[2], {"type": "done"}]),
        wal=WriteAheadSagaLog(wal),
        fetch_observer=observer,
        rung2_verifier=lambda *_a: (
            observer.see(),
            {
                "verified": passing["on"],
                "readback_text": MATCH,
                "verified_commit_indices": [1],
            },
        )[1],
    )
    second.act(obs, task)  # SaveA retried onto commit 1
    passing["on"] = True
    second.act(obs, task)  # DONE: a fresh view scoped to the retried commit
    state = second.get_state("r", "r9-retry-fresh")
    commits = {c.commit_index: c for c in second.wal.commits_for("r", "r9-retry-fresh")}
    verified = [r.commit_index for r in state.receipts if str(r.outcome) == "VERIFIED"]
    # The retried commit verifies, in the receipt and the WAL alike.
    assert verified == [1]
    assert commits[1].state is SagaState.VERIFIED


def test_r9_a_restart_never_verifies_a_commit_saved_on_another_record(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    pinned = {"name": "Delta Co"}
    task = _task("r9-off-record-restart")
    first = SimplexTransducer(
        _Agent([_commit()]), pinned=pinned, config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(_screen(_input("#d", "Dose", "5"), text="Name: Echo Co"), task)
    second = SimplexTransducer(
        _Agent([{"type": "click"}, {"type": "done"}]),
        pinned=pinned,
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {
            "verified": True,
            "readback_text": "Name: Delta Co\nDose: 5",
        },
    )
    for _ in range(3):
        second.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = second.get_state("r", "r9-off-record-restart")
    assert "VERIFIED" not in _outcomes(state)
    assert not second.wal.is_commit_verified("r", "r9-off-record-restart", 1)


# -- off-record SOP, screen scope, persisted fields, retry coverage (Codex R10) --


def test_r10_an_sop_pass_never_verifies_a_save_on_another_record() -> None:
    from openadapt.transducer_form_batch import DeclarativeSopContract, SopRule

    sop = DeclarativeSopContract(
        "s",
        "clinical",
        "1",
        [SopRule("R1", "Dose", "token", required_tokens=("dose",))],
    )
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        sop_contract=sop,
    )
    task = _task("r10-sop-off-record")
    tr.act(_screen(_input("#d", "Dose", "5"), text="Name: Echo Co"), task)  # save
    for _ in range(4):
        tr.act(_screen(_input("#d", "Dose", "5"), text="Name: Delta Co\nDose: 5"), task)
    state = tr.get_state("r", "r10-sop-off-record")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r10-sop-off-record", 1)


@pytest.mark.parametrize("scope", [[], None, [2]])
def test_r10_a_screen_scoped_away_from_a_commit_never_confirms_its_write(
    scope: Any,
) -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r10-scoped-confirm")
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save: commit 1
    reopen = _screen(_input("#d", "Dose", "5", reopened=True))
    reopen["raw_observation"]["verified_commit_indices"] = scope
    tr.act(reopen, task)
    [write] = _r8_writes(tr, "r10-scoped-confirm")
    assert not write.confirmed
    for _ in range(4):  # DONE on an unscoped screen showing only the identity
        tr.act(_screen(), task)
    state = tr.get_state("r", "r10-scoped-confirm")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r10-scoped-confirm", 1)


def test_r10_an_identity_only_screen_keeps_an_empty_fields_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r10-empty-dose-kept")  # asks for Dose = 5
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count")), task)
    tr.act(_screen(_input("#d", "Dose"), _input("#c", "Count", "5")), task)  # save
    tr.act(
        _screen(
            _input("#d", "Dose", "", reopened=True),
            _input("#c", "Count", "5", reopened=True),
        ),
        task,
    )
    for _ in range(4):  # DONE on a screen showing only the identity
        tr.act(_screen(), task)
    state = tr.get_state("r", "r10-empty-dose-kept")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r10-empty-dose-kept", 1)


def test_r10_a_fresh_view_of_a_later_commit_never_covers_a_retried_one(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A")
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r10-retry-cover", "instruction": INSTRUCTION}
    first = SimplexTransducer(_Agent(saves[:2]), wal=WriteAheadSagaLog(wal))
    first.act(obs, task)
    first.act(obs, task)
    first_state = first.get_state("r", "r10-retry-cover")
    first_state.save_evidence_commit = 2  # a fresh view verified commit 2
    first_state.save_evidence_commits = {2}
    assert first._mark_verified(first_state, 2, tier=1)
    observer = _Observer()
    second = SimplexTransducer(
        _Agent([saves[2]] + [{"type": "done"}] * 4),
        wal=WriteAheadSagaLog(wal),
        fetch_observer=observer,
        rung2_verifier=lambda *_a: (
            observer.see(),
            {"verified": True, "readback_text": MATCH, "verified_commit_indices": [2]},
        )[1],
    )
    second.act(obs, task)  # SaveA retried onto commit 1
    for _ in range(4):  # DONE: a fresh view scoped only to commit 2
        second.act(obs, task)
    state = second.get_state("r", "r10-retry-cover")
    assert not second._save_evidence_covers(state)
    commits = {
        c.commit_index: c for c in second.wal.commits_for("r", "r10-retry-cover")
    }
    assert commits[1].state is not SagaState.VERIFIED
    assert not any(
        str(r.outcome) == "VERIFIED" and r.commit_index == 1 for r in state.receipts
    )


def test_r10_a_retry_without_retyping_keeps_the_commits_writes_in_the_wal(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    task = {"run_id": "r", "task_id": "r10-retry-wal", "instruction": "Save it."}
    first = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "Ships Monday"}, _commit()]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    first.act(_screen(_input("#n", "Notes")), task)
    first.act(_screen(_input("#n", "Notes", "Ships Monday")), task)  # save, crash
    second = SimplexTransducer(
        _Agent([_commit()]), pinned=pinned, config=config, wal=WriteAheadSagaLog(wal)
    )
    second.act(_screen(_input("#n", "Notes", "Ships Monday")), task)  # retry, crash
    [commit] = second.wal.commits_for("r", "r10-retry-wal")
    saved = [fw["value"] for fw in commit.action_summary.get("field_writes") or []]
    assert saved == ["Ships Monday"]
    third = SimplexTransducer(
        _Agent([{"type": "done"}] * 3),
        pinned=pinned,
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {
            "verified": True,
            "readback_text": "Name: Delta Co\nNotes: Rejected",
        },
    )
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    for _ in range(3):
        third.act(obs, task)
    state = third.get_state("r", "r10-retry-wal")
    assert "VERIFIED" not in _outcomes(state)
    assert not third.wal.is_commit_verified("r", "r10-retry-wal", 1)


def test_r10_the_step_cap_after_a_restart_speaks_for_the_latest_commit(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B")
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r10-cap-restart", "instruction": "Save it."}
    first = SimplexTransducer(_Agent(saves), config=config, wal=WriteAheadSagaLog(wal))
    first.act(obs, task)
    first.act(obs, task)  # commits 1 and 2 pending, then the crash
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {"verified": True, "verified_commit_indices": [1]},
    )
    second.act(obs, task)  # one navigation step
    receipt = second.finalize_on_step_cap(obs, task)
    assert str(receipt.outcome) != "VERIFIED"
    assert receipt.commit_index == 2


def test_r10_a_shared_selector_at_fill_time_keeps_the_typed_field() -> None:
    def screen(dose: str = "", note: str = "") -> dict[str, Any]:
        dom = [
            _input("#d", "Dose", dose, id="dose", form="record"),
            _input(".memo", "Notes", note, id="notes", form="record"),
            _input(".memo", "Search", id="search", form="toolbar"),
            {"selector": "Save", "tag": "button", "text": "Save", "form": "record"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#d", "text": "5"},
                {"type": "fill", "target_name": ".memo", "text": "Ships Monday"},
                _commit(),
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r10-fill-shared-selector")
    tr.act(screen(), task)
    tr.act(screen("5"), task)
    tr.act(screen("5", "Ships Monday"), task)  # save
    notes = [
        (w.field_key, w.dom_id, w.in_form)
        for w in _r8_writes(tr, "r10-fill-shared-selector")
        if w.value == "Ships Monday"
    ]
    assert notes == [("input|notes", "notes", True)]


def test_r10_a_label_with_a_trailing_colon_is_contradicted_by_the_verifier() -> None:
    def screen(readback: str | None = None, note: str = "", **extra: Any) -> dict:
        dom = [
            _input("#d", "Dose", "5", **extra),
            _input("#n", "Notes:", note, **extra),
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]
        raw: dict[str, Any] = {"dom_elements": dom}
        if readback is not None:
            raw["readback_text"] = readback
        return {"url": "https://app.test", "raw_observation": raw}

    observer = _Observer()
    answer = {"verified": True, "readback_text": "Name: Delta Co"}
    tr = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _fill("#n", "Ships Monday"), _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 6
        ),
        pinned={"name": "Delta Co"},
        fetch_observer=observer,
        rung2_verifier=lambda *_a: (observer.see(), dict(answer))[1],
    )
    task = _task("r10-trailing-colon")
    tr.act(screen(), task)
    tr.act(screen(), task)
    tr.act(screen(note="Ships Monday"), task)  # save
    tr.act(screen("Name: Delta Co", note="Ships Monday", reopened=True), task)
    writes = _r8_writes(tr, "r10-trailing-colon")
    assert all(w.confirmed for w in writes)
    answer["readback_text"] = "Name: Delta Co\nDose: 5\nNotes: Rejected"
    for _ in range(4):
        tr.act(screen(note="Ships Monday"), task)
    state = tr.get_state("r", "r10-trailing-colon")
    [note] = [w for w in writes if w.value == "Ships Monday"]
    assert "VERIFIED" not in _outcomes(state)
    assert not note.confirmed and not note.read_back


def test_r10_screen_facts_never_verify_when_verifier_only(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    config = SupervisorConfig(
        attached_verifier_only=True, require_fresh_view_for_saves=False
    )
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {
        "run_id": "r",
        "task_id": "r10-facts-verifier-only",
        "instruction": "Save it.",
        "required_facts": ["saved"],
    }
    first = SimplexTransducer(
        _Agent([_commit()]), config=config, wal=WriteAheadSagaLog(wal)
    )
    first.act(obs, task)  # commit 1 pending, then the crash
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 3),
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=lambda *_a: {"verified": False},
    )
    done = {**obs, "proven_facts": ["saved"]}
    for _ in range(3):
        second.act(done, task)
    state = second.get_state("r", "r10-facts-verifier-only")
    assert "VERIFIED" not in _outcomes(state)
    assert not second.wal.is_commit_verified("r", "r10-facts-verifier-only", 1)


def test_r10_a_refused_verifier_never_certifies_compiled_obligations() -> None:
    tr = SimplexTransducer(
        _Agent([_commit()] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            enable_obligation_compiler=True, require_fresh_view_for_saves=False
        ),
        rung2_verifier=lambda *_a: {
            "verified": False,
            "reason": "record not found",
            "readback_text": "Name: Delta Co\nDose: 5",
        },
    )
    task = _task("r10-compiled-refusal")
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    for _ in range(4):
        tr.act(obs, task)
    state = tr.get_state("r", "r10-compiled-refusal")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r10-compiled-refusal", 1)


# -- WAL merge, retry order, plan identity, reopened fields, pins (Codex R11) --


def _r11_forms(note: str = "", qty: str = "") -> dict[str, Any]:
    """A Notes form (A) and a Qty form (B), each with its own Save button."""
    dom = [
        _input("#n", "Notes", note, form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#q", "Qty", qty, form="B"),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r11_a_retry_from_another_form_keeps_the_restored_write(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    task = {"run_id": "r", "task_id": "r11-wal-in-form", "instruction": "Save it."}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    first = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "Ships Monday"}, save_a]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    first.act(_r11_forms(), task)
    first.act(_r11_forms("Ships Monday"), task)  # save form A: commit 1, crash
    second = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#n", "text": "Ships Friday"}, save_b]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    second.act(_r11_forms("Ships Monday"), task)
    second.act(_r11_forms("Ships Friday"), task)  # submit form B: retry commit 1
    [commit] = second.wal.commits_for("r", "r11-wal-in-form")
    saved = [fw["value"] for fw in commit.action_summary.get("field_writes") or []]
    assert "Ships Monday" in saved


def test_r11_a_second_restart_knows_the_retried_commit_ran_last(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    saves = [
        {"type": "click", "target_name": f"Save{n}", "is_commit": True}
        for n in ("A", "B", "A")
    ]
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    task = {"run_id": "r", "task_id": "r11-retry-order", "instruction": INSTRUCTION}
    first = SimplexTransducer(_Agent(saves[:2]), wal=WriteAheadSagaLog(wal))
    first.act(obs, task)
    first.act(obs, task)
    first_state = first.get_state("r", "r11-retry-order")
    first_state.save_evidence_commit = 2  # a fresh view verified commit 2
    first_state.save_evidence_commits = {2}
    assert first._mark_verified(first_state, 2, tier=1)
    second = SimplexTransducer(_Agent([saves[2]]), wal=WriteAheadSagaLog(wal))
    second.act(obs, task)  # SaveA retried onto commit 1, then a second crash
    assert second.get_state("r", "r11-retry-order").last_executed_commit_index == 1
    third = SimplexTransducer(_Agent([]), wal=WriteAheadSagaLog(wal))
    state = third.get_state("r", "r11-retry-order")
    assert third._latest_commit_index(state) == 1


def test_r11_a_fill_form_field_names_its_control_at_a_shared_selector() -> None:
    def screen(note: str = "") -> dict[str, Any]:
        dom = [
            _input(".memo", "Search", id="search", form="toolbar"),
            _input(".memo", "Notes", note, id="notes", form="record"),
            {"selector": "Save", "tag": "button", "text": "Save", "form": "record"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    field = {
        "selector": ".memo",
        "field_name": "Notes",
        "dom_id": "notes",
        "value": "Ships Monday",
    }
    plan = {"type": "fill_form", "raw_action": {"form_plan": {"fields": [field]}}}
    tr = SimplexTransducer(_Agent([plan, _commit()]), pinned={"name": "Delta Co"})
    task = _task("r11-fill-form-identity")
    tr.act(screen(), task)
    tr.act(screen("Ships Monday"), task)  # save
    notes = [
        (w.field_key, w.dom_id, w.in_form)
        for w in _r8_writes(tr, "r11-fill-form-identity")
        if w.value == "Ships Monday"
    ]
    assert notes == [("input|notes", "notes", True)]


def _r11_empty_dose_run(name: str, filled: dict[str, Any]) -> list[str]:
    """Save only Count, reopen the record showing Dose empty, show ``filled``,
    then DONE on screens that show only the identity."""
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}] * 2
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task(name)  # asks for Dose = 5
    rec = {"form": "record"}
    tr.act(_screen(_input("#d", "Dose", **rec), _input("#c", "Count", **rec)), task)
    tr.act(
        _screen(_input("#d", "Dose", **rec), _input("#c", "Count", "5", **rec)), task
    )
    tr.act(
        _screen(
            _input("#d", "Dose", "", reopened=True, **rec),
            _input("#c", "Count", "5", reopened=True, **rec),
        ),
        task,
    )
    tr.act(filled, task)
    for _ in range(4):
        tr.act(_screen(), task)
    state = tr.get_state("r", name)
    assert not tr.wal.is_commit_verified("r", name, 1)
    return _outcomes(state)


def test_r11_a_scoped_out_screen_never_clears_an_empty_fields_contradiction() -> None:
    filled = _screen(_input("#d", "Dose", "5", reopened=True, form="record"))
    filled["raw_observation"]["verified_commit_indices"] = []
    assert "VERIFIED" not in _r11_empty_dose_run("r11-scoped-out-empty", filled)


def test_r11_another_forms_control_never_clears_an_empty_fields_contradiction() -> None:
    filled = _screen(_input("#x", "Dose", "5", reopened=True, form="other"))
    assert "VERIFIED" not in _r11_empty_dose_run("r11-other-form-empty", filled)


def test_r11_a_text_contradiction_survives_an_identity_only_screen() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r11-text-contradiction")  # asks for Dose = 5
    tr.act(_screen(_input("#c", "Count")), task)
    tr.act(_screen(_input("#c", "Count", "5")), task)  # save
    tr.act(
        _screen(
            _input("#c", "Count", "5", reopened=True),
            text="Name: Delta Co\nCount: 5\nDose: 50",
        ),
        task,
    )
    for _ in range(4):  # DONE on a screen showing only the identity
        tr.act(_screen(), task)
    state = tr.get_state("r", "r11-text-contradiction")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r11-text-contradiction", 1)


def test_r11_an_explicitly_empty_field_is_not_verified_from_its_history() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    text = "Name: Delta Co\nNotes:\nPrevious Notes: Ships Monday"
    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(w, text)
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#n", "text": "Ships Monday"}, _commit()]
            + [{"type": "done"}] * 3
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        rung2_verifier=lambda *_a: {"verified": True, "readback_text": text},
    )
    task = {"run_id": "r", "task_id": "r11-empty-history", "instruction": "Save it."}
    tr.act(_screen(_input("#n", "Notes"), text=""), task)
    tr.act(_screen(_input("#n", "Notes", "Ships Monday"), text=""), task)  # save
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    for _ in range(3):
        tr.act(obs, task)
    state = tr.get_state("r", "r11-empty-history")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r11-empty-history", 1)


def test_r11_a_save_on_a_screen_naming_two_records_is_off_record() -> None:
    from openadapt.transducer_v3_runtime import _names_other_record

    both = "Name: Echo Co\nName: Delta Co"
    assert _names_other_record(both, {"name": "Delta Co"})
    assert not _names_other_record("Name: Delta Co", {"name": "Delta Co"})
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    task = _task("r11-mixed-identity")
    tr.act(_screen(_input("#d", "Dose"), text=both), task)
    tr.act(_screen(_input("#d", "Dose", "5"), text=both), task)  # save
    state = tr.get_state("r", "r11-mixed-identity")
    assert tr._v3.off_record_commits(state) == {1}


def _r11_sop() -> Any:
    from openadapt.transducer_form_batch import DeclarativeSopContract, SopRule

    return DeclarativeSopContract(
        "s",
        "clinical",
        "1",
        [SopRule("R1", "Dose", "token", required_tokens=("dose",))],
    )


def test_r11_an_sop_pass_on_another_records_read_back_never_verifies() -> None:
    tr = SimplexTransducer(
        _Agent([_commit()] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        sop_contract=_r11_sop(),
    )
    task = _task("r11-sop-other-record")
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save on Delta Co
    for _ in range(4):
        tr.act(_screen(_input("#d", "Dose", "5"), text="Name: Echo Co\nDose: 5"), task)
    state = tr.get_state("r", "r11-sop-other-record")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r11-sop-other-record", 1)


@pytest.mark.parametrize("verified", ["false", 0, None])
@pytest.mark.parametrize("sop", [False, True])
def test_r11_a_malformed_verifier_refusal_never_certifies(
    verified: Any, sop: bool
) -> None:
    tr = SimplexTransducer(
        _Agent([_commit()] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            enable_obligation_compiler=not sop, require_fresh_view_for_saves=False
        ),
        sop_contract=_r11_sop() if sop else None,
        rung2_verifier=lambda *_a: {
            "verified": verified,
            "readback_text": "Name: Delta Co\nDose: 5",
        },
    )
    name = f"r11-malformed-{sop}-{verified}"
    task = _task(name)
    obs = {"url": "https://app.test", "raw_observation": {"dom_elements": []}}
    for _ in range(4):
        tr.act(obs, task)
    state = tr.get_state("r", name)
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r11_another_forms_control_never_clears_a_text_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}] * 2
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task("r11-text-other-form")  # asks for Dose = 5
    tr.act(_screen(_input("#c", "Count")), task)
    tr.act(_screen(_input("#c", "Count", "5")), task)  # save
    tr.act(
        _screen(
            _input("#c", "Count", "5", reopened=True),
            text="Name: Delta Co\nCount: 5\nDose: 50",
        ),
        task,
    )
    tr.act(_screen(_input("#x", "Dose", "5", reopened=True, form="other")), task)
    for _ in range(4):  # DONE on a screen showing only the identity
        tr.act(_screen(), task)
    state = tr.get_state("r", "r11-text-other-form")
    assert "VERIFIED" not in _outcomes(state)
    assert not tr.wal.is_commit_verified("r", "r11-text-other-form", 1)


# -- form ownership, WAL order, strict flags, empty text, bullets (Codex R12) --


def _r12_text_then(
    name: str, saved_form: str, reopen: list[dict[str, Any]], shown: str
) -> Any:
    """Save Count = 5 (in ``saved_form``), read ``shown`` on the record, show
    each screen of ``reopen`` controls twice, then DONE on identity-only screens."""
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}] * 5
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task(name)  # asks for Dose = 5
    form = {"form": saved_form} if saved_form else {}
    tr.act(_screen(_input("#c", "Count", **form)), task)
    tr.act(_screen(_input("#c", "Count", "5", **form)), task)  # save
    tr.act(_screen(_input("#c", "Count", "5", reopened=True, **form), text=shown), task)
    for _ in range(2):
        tr.act(_screen(*reopen), task)
    for _ in range(4):
        tr.act(_screen(), task)
    return tr


@pytest.mark.parametrize("saved_form", ["", "record"])
@pytest.mark.parametrize("other_form", ["other", ""])
def test_r12_an_unsaved_forms_control_seen_twice_keeps_a_text_contradiction(
    saved_form: str, other_form: str
) -> None:
    name = f"r12-twice-{saved_form}-{other_form}"
    form = {"form": other_form} if other_form else {}
    dose = _input("#x", "Dose", "5", reopened=True, **form)
    tr = _r12_text_then(name, saved_form, [dose], "Name: Delta Co\nDose: 50")
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r12_another_forms_text_never_erases_an_empty_record_control() -> None:
    filled = _screen(text="Name: Delta Co\nDose: 5")
    assert "VERIFIED" not in _r11_empty_dose_run("r12-text-erases-empty", filled)


def _r12_notes_run(name: str, screens: list[dict[str, Any]]) -> Any:
    """Save Notes = Ships Monday morning in the record form, show ``screens``,
    then DONE on identity-only screens."""
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#n", "text": "Ships Monday morning"}]
            + [_commit()]
            + [{"type": "click"}] * len(screens)
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = {
        "run_id": "r",
        "task_id": name,
        "instruction": "Open the record named 'Delta Co' and set Notes to "
        "'Ships Monday morning'. Save it.",
        "max_steps": 12,
    }
    tr.act(_screen(_input("#n", "Notes", form="record")), task)
    tr.act(_screen(_input("#n", "Notes", "Ships Monday morning", form="record")), task)
    for screen in screens:
        tr.act(screen, task)
    for _ in range(4):
        tr.act(_screen(), task)
    return tr


def test_r12_reopening_the_saved_control_clears_its_truncated_text_at_once() -> None:
    name = "r12-truncated-reopen"
    full = _input("#n", "Notes", "Ships Monday morning", reopened=True, form="record")
    tr = _r12_notes_run(
        name,
        [_screen(text="Name: Delta Co\nNotes: Ships Mon…"), _screen(full)],
    )
    assert "VERIFIED" in _outcomes(tr.get_state("r", name))


def test_r12_an_unrelated_forms_empty_control_never_vetoes_a_saved_one() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    name = "r12-unrelated-empty"
    task = _task(name)  # asks for Dose = 5
    tr.act(_screen(_input("#d", "Dose", form="record")), task)
    tr.act(_screen(_input("#d", "Dose", "5", form="record")), task)  # save
    tr.act(
        _screen(
            _input("#d", "Dose", "5", reopened=True, form="record"),
            _input("#o", "Dose", "", reopened=True, form="other"),
        ),
        task,
    )
    for _ in range(4):
        tr.act(_screen(), task)
    assert "VERIFIED" in _outcomes(tr.get_state("r", name))


def test_r12_a_restart_replays_writes_in_the_order_their_saves_ran() -> None:
    from openadapt.simplex_transducer import SagaCommitRecord, SagaState
    from openadapt.transducer_v3_runtime import _confirmed_fields

    def rec(index: int, seq: int, value: str) -> Any:
        fw = {"field_key": "input|notes", "value": value, "selector": "#n"}
        summary = {"field_writes": [fw], "executed_seq": seq}
        return SagaCommitRecord(
            "r", "r12-wal-order", index, SagaState.PENDING_EFFECT, summary
        )

    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", "r12-wal-order")
    # Commit 1 was retried (``Retried note``) after commit 2 ran.
    state.saga_commits = [rec(1, 3, "Retried note"), rec(2, 2, "Second note")]
    state.loaded_from_cold_wal = True
    ep = tr._v3.ep(state)
    tr._v3._restore_writes(state, ep)
    assert [w.value for w in ep.writes if not w.superseded] == ["Retried note"]
    for w in ep.writes:
        w.confirmed = True
    assert _confirmed_fields(ep.writes) == [("notes", "Retried note")]


@pytest.mark.parametrize("verified", ["false", 0, None])
def test_r12_a_malformed_flag_refuses_on_every_path(verified: Any) -> None:
    tr = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#d", "text": "5"}, _commit()]),
        pinned={"name": "Delta Co"},
    )
    name = f"r12-malformed-screen-{verified}"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save
    reopened = _screen(_input("#d", "Dose", "5", reopened=True), text=MATCH)
    reopened["raw_observation"]["verified"] = verified
    tr.act(reopened, task)
    assert not any(w.confirmed for w in _r8_writes(tr, name))
    result = {"verified": verified, "readback_text": MATCH}
    assert readback_refusal(result) is not None
    assert not evaluate_save_evidence(_obligations(), result, _seen()).ok


@pytest.mark.parametrize("done_text", ["Name: Delta Co", "empty"])
def test_r12_an_explicitly_empty_field_is_never_met_by_another_field(
    done_text: str,
) -> None:
    empty = "Name: Delta Co\nDose:\nPrevious Dose: 5"
    name = f"r12-empty-text-{done_text[:4]}"
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}]
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    task = _task(name)  # asks for Dose = 5
    tr.act(_screen(_input("#c", "Count")), task)
    tr.act(_screen(_input("#c", "Count", "5")), task)  # save
    tr.act(_screen(_input("#c", "Count", "5", reopened=True), text=empty), task)
    for _ in range(4):
        tr.act(_screen(text=empty if done_text == "empty" else done_text), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r12_an_unsubmitted_draft_never_hides_a_confirmed_write() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _confirmed_fields

    kept = SavedWrite("input|notes", "Ships Monday", 1, confirmed=True)
    draft = SavedWrite("input|notes", "Ships Friday", 1, in_form=False)
    assert _confirmed_fields([kept, draft]) == [("notes", "Ships Monday")]


def test_r12_fill_form_fields_sharing_a_selector_keep_their_own_names() -> None:
    def screen(dose: str = "", count: str = "") -> dict[str, Any]:
        dom = [
            _input(".inp", "", dose, id="dose", form="record"),
            _input(".inp", "", count, id="count", form="record"),
        ]
        return _screen(*dom)

    fields = [
        {"selector": ".inp", "field_name": "Dose", "dom_id": "dose", "value": "5"},
        {"selector": ".inp", "field_name": "Count", "dom_id": "count", "value": "7"},
    ]
    plan = {"type": "fill_form", "raw_action": {"form_plan": {"fields": fields}}}
    tr = SimplexTransducer(_Agent([plan, _commit()]), pinned={"name": "Delta Co"})
    task = _task("r12-fill-form-shared")
    tr.act(screen(), task)
    tr.act(screen("5", "7"), task)  # save
    writes = {
        (w.field_key, w.dom_id, w.value) for w in _r8_writes(tr, "r12-fill-form-shared")
    }
    assert writes == {("input|dose", "dose", "5"), ("input|count", "count", "7")}


def test_r12_a_bulleted_value_below_its_label_is_read_back() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _field_values, _read_back_in

    for bullet in "•▪◦-":
        assert _field_values(f"Notes:\n{bullet} Ships Monday", "notes") == [
            "ships monday"
        ]
    assert _field_values("Dose:\n5. ", "dose") == ["5."]  # a number, not a bullet
    assert _field_values("Notes:\n• Previous Notes: Ships Monday", "notes") == [""]
    assert _field_values("Notes:\nPrevious Notes: Ships Monday", "notes") == [""]
    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\nNotes:\n• Ships Monday")


# -- plan field identity, per-write WAL order, per-label forms (Codex R13) --


def _r13_plan(*fields: dict[str, Any], **extra: Any) -> dict[str, Any]:
    raw = {"form_plan": {"fields": list(fields)}, **extra}
    return {"type": "fill_form", "raw_action": raw, **extra}


def _r13_field(selector: str, name: str, dom_id: str, value: str) -> dict[str, Any]:
    return {"selector": selector, "field_name": name, "dom_id": dom_id, "value": value}


def _r13_writes(tr: SimplexTransducer, name: str) -> set[tuple[str, str, str, bool]]:
    return {(w.field_key, w.dom_id, w.value, w.in_form) for w in _r8_writes(tr, name)}


def test_r13_an_atomic_fill_form_keeps_every_shared_selector_field_in_the_form() -> (
    None
):
    def screen(notes: str = "", dose: str = "") -> dict[str, Any]:
        return _screen(
            _input(".inp", "", notes, id="n", form="record"),
            _input(".inp", "", dose, id="d", form="record"),
        )

    plan = _r13_plan(
        _r13_field(".inp", "Notes", "n", "Ships Monday"),
        _r13_field(".inp", "Dose", "d", "5"),
        is_commit=True,
    )
    tr = SimplexTransducer(_Agent([plan]), pinned={"name": "Delta Co"})
    name = "r13-atomic-shared"
    tr.act(screen(), _task(name))  # fill and submit at once
    assert _r13_writes(tr, name) == {
        ("input|notes", "n", "Ships Monday", True),
        ("input|dose", "d", "5", True),
    }


def test_r13_plan_fields_the_observation_omits_are_each_recorded() -> None:
    plan = _r13_plan(
        _r13_field(".inp", "Notes", "n", "Ships Monday"),
        _r13_field(".inp", "Count", "c", "7"),
        _r13_field("#d", "Dose", "d", "5"),
        is_commit=True,
    )
    tr = SimplexTransducer(_Agent([plan]), pinned={"name": "Delta Co"})
    name = "r13-omitted"
    tr.act(_screen(_input("#d", "", id="d")), _task(name))  # .inp not observed
    assert _r13_writes(tr, name) == {
        ("input|notes", "n", "Ships Monday", True),
        ("input|count", "c", "7", True),
        ("input|dose", "d", "5", True),
    }


def test_r13_a_dom_id_reused_across_frames_keeps_each_plan_name() -> None:
    def screen(dose: str = "", count: str = "") -> dict[str, Any]:
        return _screen(
            _input("#f1", "", dose, id="x", frame="f1"),
            _input("#f2", "", count, id="x", frame="f2"),
        )

    plan = _r13_plan(
        _r13_field("#f1", "Dose", "x", "5"), _r13_field("#f2", "Count", "x", "7")
    )
    tr = SimplexTransducer(_Agent([plan, _commit()]), pinned={"name": "Delta Co"})
    name = "r13-reused-id"
    tr.act(screen(), _task(name))
    tr.act(screen("5", "7"), _task(name))  # save
    assert {(k, v) for k, _i, v, _f in _r13_writes(tr, name)} == {
        ("input|dose", "5"),
        ("input|count", "7"),
    }


def _r13_forms(dose: str = "", qty: str = "") -> dict[str, Any]:
    """A Dose form (A) and a Qty form (B), each with its own Save button."""
    dom = [
        _input("#d", "Dose", dose, form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#q", "Qty", qty, form="B"),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r13_a_second_restart_never_resurrects_a_value_a_later_save_replaced(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    name = "r13-wal-seq"
    task = {"run_id": "r", "task_id": name, "instruction": "Save it."}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill = [{"type": "fill", "target_name": "#d", "text": v} for v in ("5", "50")]
    first = SimplexTransducer(
        _Agent([fill[0], save_a, fill[1], save_a]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    first.act(_r13_forms(), task)
    first.act(_r13_forms("5"), task)  # commit 1: Dose 5
    first.act(_r13_forms("5"), task)
    first.act(_r13_forms("50"), task)  # commit 2: Dose 50
    # Commit 2 was verified, so the next save retries commit 1.
    first.wal.record_outcome("r", name, 2, SagaState.VERIFIED, evidence={"tier": 1})
    second = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#q", "text": "7"}, save_b]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    second.act(_r13_forms("50"), task)
    second.act(_r13_forms("50", "7"), task)  # form B retries commit 1, crash
    assert second.get_state("r", name).last_executed_commit_index == 1
    third = SimplexTransducer(_Agent([]), pinned=pinned, wal=WriteAheadSagaLog(wal))
    state = third.get_state("r", name)
    third._v3.off_record_commits(state)  # replays the WAL
    current = [
        w.value
        for w in third._v3.ep(state).writes
        if w.field_key == "input|dose" and w.in_form and not w.superseded
    ]
    assert current == ["50"]


def test_r13_another_forms_empty_control_never_erases_a_text_contradiction() -> None:
    def forms(dose: str = "", notes: str = "", **extra: Any) -> list[dict[str, Any]]:
        return [
            _input("#d", "Dose", dose, form="A", **extra),
            {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
            _input("#n", "Notes", notes, form="B", **extra),
            {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
        ]

    tr = SimplexTransducer(
        _Agent(
            [
                {"type": "fill", "target_name": "#d", "text": "5"},
                {"type": "click", "target_name": "SaveA", "is_commit": True},
                {"type": "fill", "target_name": "#n", "text": "Ships Monday"},
                {"type": "click", "target_name": "SaveB", "is_commit": True},
            ]
            + [{"type": "click"}] * 3
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    name = "r13-per-label-forms"
    task = _task(name)  # asks for Dose = 5
    tr.act(_screen(*forms()), task)
    tr.act(_screen(*forms("5")), task)  # save A
    tr.act(_screen(*forms("5")), task)
    tr.act(_screen(*forms("5", "Ships Monday")), task)  # save B
    shown = "Name: Delta Co\nDose: 50"
    tr.act(_screen(*forms("5", "Ships Monday", reopened=True), text=shown), task)
    for _ in range(2):
        tr.act(_screen(_input("#bd", "Dose", "", reopened=True, form="B")), task)
    for _ in range(4):
        tr.act(_screen(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 2)


def test_r13_done_never_bypasses_a_retained_empty_control() -> None:
    tr = SimplexTransducer(
        _Agent(
            [{"type": "fill", "target_name": "#c", "text": "5"}, _commit()]
            + [{"type": "click"}] * 2
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    name = "r13-done-empty"
    task = _task(name)  # asks for Dose = 5
    shown = "Name: Delta Co\nDose: 5"
    tr.act(_screen(_input("#c", "Count")), task)
    tr.act(_screen(_input("#c", "Count", "5")), task)  # save
    tr.act(_screen(_input("#c", "Count", "5", reopened=True), text=shown), task)
    tr.act(_screen(_input("#d", "Dose", "", reopened=True)), task)
    for _ in range(4):
        tr.act(_screen(text=shown), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


@pytest.mark.parametrize("bullet", ["▪", "◦", "•", "-"])
def test_r13_every_supported_bullet_keeps_a_history_field_out(bullet: str) -> None:
    from openadapt.transducer_v3_runtime import _field_values

    assert _field_values(f"Dose:\n{bullet} Previous Dose: 5", "dose") == [""]
    assert _field_values(f"Dose:\n{bullet} Ships Monday", "dose") == ["ships monday"]
    # A dash before a number is its sign, never a bullet (Codex R35).
    assert _field_values(f"Dose:\n{bullet} 5", "dose") == [
        "- 5" if bullet == "-" else "5"
    ]


@pytest.mark.parametrize("label", ["", "Dose:"])
def test_r13_reopening_the_saved_control_clears_its_stale_text(label: str) -> None:
    fill: dict[str, Any] = (
        _r13_plan({"selector": "#d", "field_name": "Dose", "value": "5"})
        if not label
        else {"type": "fill", "target_name": "#d", "text": "5"}
    )
    tr = SimplexTransducer(
        _Agent([fill, _commit()] + [{"type": "click"}] * 2 + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
    )
    name = f"r13-saved-label-{label[:4]}"
    task = _task(name)  # asks for Dose = 5
    tr.act(_screen(_input("#d", label, form="record")), task)
    tr.act(_screen(_input("#d", label, "5", form="record")), task)  # save
    tr.act(_screen(text="Name: Delta Co\nDose: 50"), task)
    tr.act(_screen(_input("#d", label, "5", reopened=True, form="record")), task)
    for _ in range(4):
        tr.act(_screen(), task)
    assert "VERIFIED" in _outcomes(tr.get_state("r", name))


# -- plan field matching, legacy order, contradicted fields (Codex R14) --


def test_r14_an_omitted_id_never_lets_one_control_take_two_plan_fields() -> None:
    plan = _r13_plan(
        _r13_field(".inp", "Dose", "d", "5"),
        _r13_field(".inp", "Count", "c", "7"),
        is_commit=True,
    )
    tr = SimplexTransducer(_Agent([plan]), pinned={"name": "Delta Co"})
    name = "r14-omitted-id"
    tr.act(_screen(_input(".inp", "Count")), _task(name))  # no DOM id, no Dose
    assert {(k, v) for k, _i, v, _f in _r13_writes(tr, name)} == {
        ("input|dose", "5"),
        ("input|count", "7"),
    }


def test_r14_plan_fields_with_no_ids_or_controls_are_each_recorded() -> None:
    plan = _r13_plan(
        {"selector": ".inp", "field_name": "Dose", "value": "5"},
        {"selector": ".inp", "field_name": "Count", "value": "7"},
        is_commit=True,
    )
    tr = SimplexTransducer(_Agent([plan]), pinned={"name": "Delta Co"})
    name = "r14-no-ids"
    tr.act(_screen(), _task(name))
    assert {(k, v) for k, _i, v, _f in _r13_writes(tr, name)} == {
        ("input|dose", "5"),
        ("input|count", "7"),
    }


def test_r14_a_previous_plans_locator_never_names_the_current_forms_control() -> None:
    def screen(form: str, value: str = "") -> dict[str, Any]:
        dom = [
            _input("#x", "", value, id="x", form=form),
            {"selector": f"Save{form}", "tag": "button", "text": "Save", "form": form},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent(
            [
                _r13_plan(_r13_field("#x", "Dose", "x", "5")),
                {"type": "click", "target_name": "SaveA", "is_commit": True},
                _r13_plan(_r13_field(".new", "Count", "x", "7")),
                {"type": "click", "target_name": "SaveB", "is_commit": True},
            ]
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r14-stale-pair"
    for obs in (screen("A"), screen("A", "5"), screen("B"), screen("B", "7")):
        tr.act(obs, _task(name))
    count = [w for w in _r8_writes(tr, name) if w.value == "7"]
    assert [(w.field_key, w.in_form) for w in count] == [("input|count", True)]


def test_r14_a_second_restart_keeps_a_legacy_writes_order(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import SagaState, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    name = "r14-legacy-seq"
    task = {"run_id": "r", "task_id": name, "instruction": "Save it."}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill = [{"type": "fill", "target_name": "#d", "text": v} for v in ("5", "50")]
    first = SimplexTransducer(
        _Agent([fill[0], save_a, fill[1], save_a]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    first.act(_r13_forms(), task)
    first.act(_r13_forms("5"), task)  # commit 1: Dose 5
    first.act(_r13_forms("5"), task)
    first.act(_r13_forms("50"), task)  # commit 2: Dose 50
    first.wal.record_outcome("r", name, 2, SagaState.VERIFIED, evidence={"tier": 1})
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:  # a legacy WAL records no save order
        summary = r.get("action_summary") or {}
        summary.pop("executed_seq", None)
        for fw in summary.get("field_writes") or []:
            fw.pop("executed_seq", None)
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))
    second = SimplexTransducer(
        _Agent([{"type": "fill", "target_name": "#q", "text": "7"}, save_b]),
        pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    second.act(_r13_forms("50"), task)
    second.act(_r13_forms("50", "7"), task)  # form B retries commit 1, crash
    assert second.get_state("r", name).last_executed_commit_index == 1
    third = SimplexTransducer(_Agent([]), pinned=pinned, wal=WriteAheadSagaLog(wal))
    state = third.get_state("r", name)
    third._v3.off_record_commits(state)  # replays the WAL
    current = [
        w.value
        for w in third._v3.ep(state).writes
        if w.field_key == "input|dose" and w.in_form and not w.superseded
    ]
    assert current == ["50"]


R14_TWO = "Open the record named 'Delta Co' and set Dose to '5' and Notes to 'Ready'."


def test_r14_done_never_bypasses_an_empty_control_with_another_source() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ready"), _commit()]
            + [{"type": "click"}] * 2
            + [{"type": "done"}] * 4
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
    )
    name = "r14-done-combined"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Ready", reopened=True)), task)
    tr.act(_screen(_input("#d", "Dose", "", reopened=True)), task)
    for _ in range(4):
        tr.act(_screen(text="Name: Delta Co\nDose: 5"), task)
    state = tr.get_state("r", name)
    assert "VERIFIED" not in _outcomes(state)
    # Not even a VERIFIED claim the fresh-view rule then withholds.
    assert not any("Withheld claim" in r.reason for r in state.receipts)
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r14_another_frames_control_with_the_same_id_never_clears_the_text() -> None:
    from openadapt.transducer_v3_runtime import _TEXT

    def screen(dose: str = "", count: str = "") -> dict[str, Any]:
        return _screen(
            _input("#f1", "", dose, id="x", frame="f1"),
            _input("#f2", "", count, id="x", frame="f2"),
        )

    plan = _r13_plan(
        _r13_field("#f1", "Dose", "x", "5"), _r13_field("#f2", "Count", "x", "7")
    )
    tr = SimplexTransducer(
        _Agent([plan, _commit()] + [{"type": "click"}] * 2),
        pinned={"name": "Delta Co"},
    )
    name = "r14-frame-id"
    task = _task(name)  # asks for Dose = 5
    tr.act(screen(), task)
    tr.act(screen("5", "7"), task)  # save
    tr.act(_screen(text="Name: Delta Co\nDose: 50"), task)
    tr.act(_screen(_input("#f2", "", "7", id="x", reopened=True)), task)
    ep = tr._v3.ep(tr.get_state("r", name))
    assert ("dose", _TEXT, "50") in [f[:3] for f in ep.reopened_fields]


def _r14_late_verifier(ready: list[bool]) -> Any:
    """A passing verifier that reads ``Dose: 5`` once ``ready`` is set."""

    def verify(_o: Any, _t: Any, _s: Any) -> Any:
        if not ready:
            return None
        return {"verified": True, "readback_text": "Name: Delta Co\nDose: 5"}

    return verify


def _r14_blank() -> dict[str, Any]:
    return {"url": "https://app.test", "raw_observation": {"dom_elements": []}}


@pytest.mark.parametrize("form", ["", "A"])
def test_r14_an_empty_reopened_control_blocks_every_verification(form: str) -> None:
    ready: list[bool] = []
    tr = SimplexTransducer(
        _Agent(
            [_fill("#d", "5"), _commit(), {"type": "click"}] + [{"type": "done"}] * 4
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            require_fresh_view_for_saves=False, enable_obligation_compiler=True
        ),
        rung2_verifier=_r14_late_verifier(ready),
    )
    name = f"r14-empty-{form}"
    task = _task(name)  # asks for Dose = 5
    tr.act(_screen(_input("#d", "Dose", form="A")), task)
    tr.act(_screen(_input("#d", "Dose", "5", form="A")), task)  # save
    extra = {"form": form} if form else {}
    tr.act(_screen(_input("#d", "Dose", "", reopened=True, **extra)), task)
    ready.append(True)
    for _ in range(4):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r14_an_equivalent_date_is_never_a_contradiction() -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ob = _obligations(
        "Open the record named 'Delta Co' and set Start Date to '2026-12-16'."
    )
    writes = [o for o in ob if o.kind == "write"]
    assert writes
    ep = V3EpisodeState()
    text = "Name: Delta Co\nStart Date: 12/16/2026"
    assert not any(TransducerV3Hooks._field_contradicted(o, ep, text) for o in writes)
    assert TransducerV3Hooks._field_contradicted(
        writes[0], ep, "Name: Delta Co\nStart Date: 12/17/2026"
    )


def test_r14_a_separator_added_on_reopen_is_the_same_control() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), pinned={"name": "Delta Co"}
    )
    name = "r14-colon"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose", form="A")), task)
    tr.act(_screen(_input("#d", "Dose", "5", form="A")), task)  # save
    tr.act(_screen(_input("#d", "Dose:", "5", reopened=True, form="A")), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [True]


# -- plan labels, reopen matching, contradictions, dates, separators (Codex R15) --


def test_r15_a_plan_field_never_takes_another_labelled_control_at_its_selector() -> (
    None
):
    plan = _r13_plan({"selector": ".inp", "field_name": "Dose", "value": "5"})
    tr = SimplexTransducer(_Agent([plan, _commit()]), pinned={"name": "Delta Co"})
    name = "r15-search"

    def screen(dose: str = "") -> dict[str, Any]:
        return _screen(_input(".inp", "Search"), _input(".inp", "Dose:", dose))

    tr.act(screen(), _task(name))
    tr.act(screen("5"), _task(name))  # save
    keys = {w.field_key.rstrip(":") for w in _r8_writes(tr, name) if w.value == "5"}
    assert keys == {"input|dose"}


def test_r15_two_plan_ids_on_one_idless_control_keep_both_values() -> None:
    plan = _r13_plan(
        _r13_field(".amt", "Amount", "id1", "10"),
        _r13_field(".amt", "Amount", "id2", "20"),
        is_commit=True,
    )
    tr = SimplexTransducer(_Agent([plan]), pinned={"name": "Delta Co"})
    name = "r15-two-ids"
    tr.act(_screen(_input(".amt", "Amount")), _task(name))
    assert {(w.value, w.in_form) for w in _r8_writes(tr, name)} == {
        ("10", True),
        ("20", True),
    }


def test_r15_a_new_plan_drops_an_earlier_plans_name_for_a_dom_id() -> None:
    def screen(form: str, value: str = "") -> dict[str, Any]:
        dom = [
            _input("#x", "", value, id="x", form=form),
            {"selector": f"Save{form}", "tag": "button", "text": "Save", "form": form},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr = SimplexTransducer(
        _Agent(
            [
                _r13_plan(_r13_field("#x", "Dose", "x", "5")),
                {"type": "click", "target_name": "SaveA", "is_commit": True},
                _r13_plan({"selector": "#x", "field_name": "Count", "value": "7"}),
                {"type": "click", "target_name": "SaveB", "is_commit": True},
            ]
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r15-stale-id"
    for obs in (screen("A"), screen("A", "5"), screen("B"), screen("B", "7")):
        tr.act(obs, _task(name))
    count = [w for w in _r8_writes(tr, name) if w.value == "7"]
    assert [(w.field_key, w.in_form) for w in count] == [("input|count", True)]


def _r15_saved(plan: dict[str, Any], *els: dict[str, Any], name: str) -> Any:
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    tr.act(_screen(*els), _task(name))
    tr.act(_screen(*els), _task(name))  # save
    return tr


def test_r15_a_reopened_control_at_another_selector_never_confirms_the_write() -> None:
    plan = _r13_plan(_r13_field("#a", "Dose", "x", "5"))
    name = "r15-other-selector"
    tr = _r15_saved(plan, _input("#a", "Dose", "5", id="x"), name=name)
    tr.act(_screen(_input("#b", "", "5", id="x", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r15_one_unlabelled_control_never_confirms_two_fields() -> None:
    plan = _r13_plan(
        {"selector": ".inp", "field_name": "Dose", "value": "5"},
        {"selector": ".inp", "field_name": "Count", "value": "5"},
    )
    name = "r15-one-for-two"
    tr = _r15_saved(plan, name=name)
    assert len(_r8_writes(tr, name)) == 2
    tr.act(_screen(_input(".inp", "", "5", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


def test_r15_a_control_saved_in_two_forms_never_confirms_either_without_one() -> None:
    def screen(form: str, value: str = "") -> dict[str, Any]:
        dom = [
            _input(".amt", "Amount", value, form=form),
            {"selector": f"Save{form}", "tag": "button", "text": "Save", "form": form},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([_fill(".amt", "10"), save_a, _fill(".amt", "20"), save_b]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r15-two-forms"
    for obs in (screen("A"), screen("A", "10"), screen("B"), screen("B", "20")):
        tr.act(obs, _task(name))
    assert sorted(w.container for w in _r8_writes(tr, name)) == ["A", "B"]
    tr.act(_screen(_input(".amt", "Amount", "20", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


_R15_CONFIG = SupervisorConfig(
    require_fresh_view_for_saves=False, enable_obligation_compiler=True
)


def _r15_verifier(*texts: str) -> Any:
    """A passing verifier that reads each text in turn, then the last again."""
    queue = list(texts)

    def verify(_o: Any, _t: Any, _s: Any) -> Any:
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        return {"verified": True, "readback_text": text}

    return verify


@pytest.mark.parametrize("rung", ["rung3_verifier", "rung2_verifier"])
def test_r15_done_never_verifies_over_a_verifier_showing_another_value(
    rung: str,
) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit()] + [{"type": "done"}] * 4),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        **{rung: _r15_verifier("Name: Delta Co\nNotes: Ready\nDose: 50")},
    )
    name = f"r15-done-{rung}"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    for _ in range(4):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r15_done_never_verifies_over_an_empty_reopened_control() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ready"), _commit(), {"type": "click"}]
            + [{"type": "done"}] * 4
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Name: Delta Co\nNotes: Ready\nDose: 5"),
    )
    name = "r15-done-empty"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(
        _screen(
            _input("#n", "Notes", "Ready", reopened=True),
            _input("#d", "Dose", "", reopened=True),
        ),
        task,
    )
    for _ in range(4):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r15_a_later_identity_only_result_never_verifies_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit()] + [{"type": "click"}] * 4),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier(
            "Name: Delta Co\nNotes: Ready\nDose: 50", "Name: Delta Co"
        ),
    )
    name = "r15-reconcile"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    for _ in range(4):
        tr.act(_r14_blank(), task)
    assert not tr.wal.is_commit_verified("r", name, 1)


@pytest.mark.parametrize(
    "instruction, text, contradicted",
    [
        ("set Status to 'Active'", "Status: Previously Active", True),
        ("set Status to 'Active'", "Status: Active", False),
        ("set Dose to '5'", "Dose: 50\nDose: 5", True),
        ("set Dose to '5'", "Dose: 5.", False),
        ("set Dose to '10 mg'", "Dose: 10 mg", False),
        ("set Notes to 'Ships Monday'", "Notes: Ships Monday", False),
    ],
)
def test_r15_every_value_a_field_shows_must_be_the_expected_one(
    instruction: str, text: str, contradicted: bool
) -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ob = [
        o
        for o in _obligations(f"Open the record named 'Delta Co' and {instruction}.")
        if o.kind == "write"
    ]
    assert ob
    text = "Name: Delta Co\n" + text
    hit = TransducerV3Hooks._field_contradicted(ob[0], V3EpisodeState(), text)
    assert hit is contradicted


def test_r15_an_equivalent_date_reads_back_a_saved_write() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|start date", value="2026-12-16", commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\nStart Date: 12/16/2026")
    assert not _read_back_in(w, "Name: Delta Co\nStart Date: 12/17/2026")
    tr = SimplexTransducer(
        _Agent([_fill("#s", "2026-12-16"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    name = "r15-date"
    task = _task(name)
    tr.act(_screen(_input("#s", "Start Date")), task)
    tr.act(_screen(_input("#s", "Start Date", "2026-12-16")), task)  # save
    tr.act(_screen(_input("#s", "Start Date", "12/16/2026", reopened=True)), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [True]


@pytest.mark.parametrize("label", ["Dose", "Dose:"])
def test_r15_a_separator_never_lets_a_legacy_write_be_saved_again(
    tmp_path: Path, label: str
) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    pinned = {"name": "Delta Co"}
    name = "r15-legacy-colon"
    task = _task(name)
    first = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    first.act(_rec_obs("Name: Delta Co"), task)
    first.act(_rec_obs("Name: Delta Co", dose="5"), task)  # save, then the crash
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:  # a legacy WAL records no locator or container
        for fw in (r.get("action_summary") or {}).get("field_writes") or []:
            for k in ("dom_id", "selector", "container"):
                fw.pop(k, None)
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))

    def obs(dose: str = "") -> dict[str, Any]:
        return _screen(_input("#a", label, dose, id="d"))

    second = SimplexTransducer(
        _Agent([_fill("#a", "5"), _commit()]), pinned=pinned, wal=WriteAheadSagaLog(wal)
    )
    second.act(obs(), task)
    state = second.get_state("r", name)
    out = second.act(obs("5"), task)
    assert any("DUPLICATE_SAVE" in str(iv) for iv in state.intervention_log)
    assert not (isinstance(out, dict) and out.get("is_commit"))
    assert len(second.wal.commits_for("r", name)) == 1


# -- cached DONE, reopen ids, strict values, labels, WAL contradictions (Codex R16) --


def test_r16_a_cached_verification_never_outlives_a_new_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]
            + [{"type": "done"}]
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Name: Delta Co\nNotes: Ready\nDose: 5"),
    )
    name = "r16-cached-done"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_r14_blank(), task)  # DONE: verified
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(_input("#d", "Dose", "50", reopened=True)), task)
    assert tr._v3.has_contradicted_obligation(state)
    tr.act(_r14_blank(), task)  # DONE again: the record now shows Dose: 50
    assert _outcomes(state).count("VERIFIED") == 1


def test_r16_one_idless_control_never_confirms_two_plan_ids() -> None:
    plan = _r13_plan(
        _r13_field(".amt", "Amount", "left", "10"),
        _r13_field(".amt", "Amount", "right", "10"),
        is_commit=True,
    )
    tr = SimplexTransducer(
        _Agent([plan, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r16-two-ids"
    tr.act(_screen(_input(".amt", "Amount")), _task(name))
    assert len(_r8_writes(tr, name)) == 2
    tr.act(_screen(_input(".amt", "Amount", "10", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


@pytest.mark.parametrize(
    "key, value, text, ok",
    [
        ("input|dose (mg)", "5", "Dose (mg): 5 kg", False),
        ("input|dose (mg)", "5", "Dose (mg): 5", True),
        ("input|dose (mg)", "5", "Dose (mg): 5 mg", True),
        ("input|start date", "2026-12-16", "Start Date: 2026-12-16 10:30", False),
        ("input|status", "Active", 'Status: "Active" but expired', False),
        ("input|status", "Active", 'Status: "Active"', True),
        ("input|start date", "2026-12-16", "Start Date: 12/16/2026", True),
        ("input|start date", "2026-12-16", "Start Date: Dec 16, 2026", True),
        ("input|start date", "2026-12-16", "Start Date: 12/16/2026 or later", False),
        ("input|dose", "5", "Dose: 50\nDose: 5", False),
        ("input|dose", "5", "Dose: 5\nDose: 5", True),
    ],
)
def test_r16_a_read_back_value_is_the_whole_value_or_the_same_date(
    key: str, value: str, text: str, ok: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key=key, value=value, commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\n" + text) is ok


@pytest.mark.parametrize(
    "label, want, text, contradicted",
    [
        ("Dose (mg)", "5", "Dose (mg): 5 kg", True),
        ("Status", "Active", 'Status: "Active" but expired', True),
        ("Start Date", "2026-12-16", "Start Date: 12/16/2026", False),
        ("start_date", "2026-12-16", "Start Date: 12/17/2026", True),
        ("start_date", "2026-12-16", "Start Date: 12/16/2026", False),
    ],
)
def test_r16_a_field_shown_with_a_changed_unit_suffix_or_date_contradicts(
    label: str, want: str, text: str, contradicted: bool
) -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _text_fields,
    )

    ob = CompiledFieldObligation(f"write:{label}", "write", label, want)
    text = "Name: Delta Co\n" + text
    assert TransducerV3Hooks._field_contradicted(ob, V3EpisodeState(), text) is (
        contradicted
    )
    # Remembered from an earlier read-back, the field decides the same way.
    ep = V3EpisodeState(obligations=[ob])
    ep.reopened_fields = _text_fields(ep, text)
    assert ep.reopened_fields
    assert TransducerV3Hooks._field_contradicted(ob, ep, "") is contradicted


def test_r16_a_saved_control_showing_a_changed_unit_is_not_confirmed() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    name = "r16-unit"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose (mg)")), task)
    tr.act(_screen(_input("#d", "Dose (mg)", "5")), task)  # save
    tr.act(_screen(_input("#d", "Dose (mg)", "5 kg", reopened=True)), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r16_an_explicit_plan_name_equal_to_its_selector_is_kept() -> None:
    plan = _r13_plan(_r13_field("dose", "Dose", "d", "5"))
    tr = SimplexTransducer(_Agent([plan, _commit()]), pinned={"name": "Delta Co"})
    name = "r16-explicit-name"
    tr.act(_screen(_input("dose", "Search", id="d")), _task(name))
    tr.act(_screen(_input("dose", "Search", "5", id="d")), _task(name))  # save
    keys = {w.field_key for w in _r8_writes(tr, name)}
    assert keys and "input|search" not in keys


def test_r16_a_status_field_never_stands_for_order_status() -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _text_fields,
    )

    obs = [
        CompiledFieldObligation("write:status", "write", "Status", "Ready"),
        CompiledFieldObligation("write:order", "write", "Order Status", "Pending"),
    ]
    text = "Name: Delta Co\nStatus: Ready\nOrder Status: Pending"
    ep = V3EpisodeState(obligations=obs)
    ep.reopened_fields = _text_fields(ep, text)
    assert not any(TransducerV3Hooks._field_contradicted(o, ep, text) for o in obs)
    assert not any(TransducerV3Hooks._field_contradicted(o, ep, "") for o in obs)


def test_r16_an_identity_only_result_never_verifies_a_contradiction_without_pins() -> (
    None
):
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit()] + [{"type": "click"}] * 4),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier(
            "Name: Delta Co\nNotes: Ready\nDose: 50", "Name: Delta Co"
        ),
    )
    name = "r16-no-pins"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    for _ in range(4):
        tr.act(_r14_blank(), task)
    assert not tr.wal.is_commit_verified("r", name, 1)


def test_r16_a_contradiction_survives_a_cold_wal_restart(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r16-cold-wal"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    first = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nNotes: Ready\nDose: 50"),
    )
    first.act(_screen(_input("#n", "Notes")), task)
    first.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    first.act(_r14_blank(), task)  # the record shows Dose: 50, then the crash
    assert not first.wal.is_commit_verified("r", name, 1)
    second = SimplexTransducer(
        _Agent([{"type": "click"}] * 3 + [{"type": "done"}] * 2),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co"),
    )
    for _ in range(5):  # the saved Notes shows; Dose is not on screen
        second.act(_screen(_input("#n", "Notes", "Ready", reopened=True)), task)
    assert not second.wal.is_commit_verified("r", name, 1)
    assert "VERIFIED" not in _outcomes(second.get_state("r", name))


# -- facts path, pinless reopen, plan keys, read-back fields, WAL (Codex R17) --


def test_r17_facts_never_verify_over_a_contradicted_field() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ready"), _commit(), {"type": "click"}, {"type": "done"}]
            + [{"type": "click"}]
            + [{"type": "done"}] * 3
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r17-facts"
    task = {
        **_task(name),
        "instruction": R14_TWO + " Save it.",
        "required_facts": ["opened"],
    }
    done = {**_r14_blank(), "proven_facts": ["opened"]}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Ready", reopened=True)), task)
    tr.act(done, task)  # DONE: verified on the proven fact
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(_input("#d", "Dose", "50", reopened=True)), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(done, task)  # the record now shows Dose: 50
    assert _outcomes(state).count("VERIFIED") == 1


def test_r17_a_pinless_reopened_screen_is_checked_for_contradictions() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#n", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]
            + [{"type": "done"}] * 3
        ),
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Notes: Ready\nDose: 5"),
    )
    name = "r17-pinless"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_r14_blank(), task)  # DONE: verified
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(_input("#d", "Dose", "50", reopened=True)), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert _outcomes(state).count("VERIFIED") == 1


def test_r17_a_pinless_reopened_write_showing_another_value_is_contradicted() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r17-pinless-write"
    tr.act(_screen(_input("#n", "Notes")), _task(name))
    tr.act(_screen(_input("#n", "Notes", "Ready")), _task(name))  # save
    tr.act(_screen(_input("#n", "Notes", "Rejected", reopened=True)), _task(name))
    state = tr.get_state("r", name)
    assert tr._v3.has_contradiction(state)
    assert tr._verification_refused(state, 1)


def test_r17_an_explicit_plan_field_keeps_its_key_when_the_label_changes() -> None:
    plan = _r13_plan(_r13_field("dose", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r17-plan-key"
    tr.act(_screen(_input("dose", "Dose", id="d")), _task(name))
    tr.act(_screen(_input("dose", "Search", "5", id="d")), _task(name))  # save
    # Still the saved form's Dose, to be read back as Dose.
    writes = [(w.field_key, w.in_form, w.named) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", True, True)]
    tr.act(_screen(_input("dose", "Search", "5", id="d", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


@pytest.mark.parametrize(
    "key, value, text, ok",
    [
        # A label spelled with underscores in the text is its own field.
        ("input|start_date", "2026-12-16",
         "start_date: 2026-12-17\nPrevious date: 2026-12-16", False),
        ("input|start date", "2026-12-16",
         "start_date: 2026-12-17\nPrevious date: 2026-12-16", False),
        ("input|start date", "2026-12-16", "start_date: 2026-12-16", True),
        # A field shown without a separator is read whole, every time.
        ("input|dose", "5", "Dose 50\nDose 5", False),
        ("input|dose (mg)", "5", "Dose (mg) 5 kg", False),
        ("input|dose", "5", "Dose (mg) 5 kg", False),
        ("input|dose (mg)", "5", "Dose (mg) 5 mg", True),
        ("input|dose", "5", "Dose 5", True),
        ("input|dose", "5", "Dose 5\nDose 5", True),
        # A unit is a unit, in its own case, after a number.
        ("input|weight (mg)", "5", "Weight (mg): 5 Mg", False),
        ("input|status (required)", "Active",
         "Status (required): Active required", False),
        ("input|dose (mg)", "5", "Dose (mg): 5 mg", True),
        ("input|volume (ml)", "5", "Volume (mL): 5 mL", True),
        ("input|dose (estimated)", "5", "Dose (estimated): 5 estimated", False),
        # Quotes around the whole value, with an apostrophe inside.
        ("input|notes", "it's ready", "Notes: \"it's ready\"", True),
        ("input|status", "Active", 'Status: "Active" but expired', False),
        ("input|notes", "ready", "Notes: 'ready' or not 'ready'", False),
    ],
)  # fmt: skip
def test_r17_a_read_back_field_is_read_whole_under_its_own_label(
    key: str, value: str, text: str, ok: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key=key, value=value, commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\n" + text) is ok


@pytest.mark.parametrize(
    "label, want, text, contradicted",
    [
        ("start_date", "2026-12-16", "start_date: 2026-12-17", True),
        ("Start Date", "2026-12-16", "start_date: 2026-12-17", True),
        ("Weight (mg)", "5", "Weight (mg): 5 Mg", True),
        ("Status (required)", "Active", "Status (required): Active required", True),
        ("Dose (mg)", "5", "Dose (mg): 5 mg", False),
        ("Notes", "it's ready", 'Notes: "it\'s ready"', False),
    ],
)
def test_r17_a_field_read_whole_decides_a_contradiction(
    label: str, want: str, text: str, contradicted: bool
) -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ob = CompiledFieldObligation(f"write:{label}", "write", label, want)
    hit = TransducerV3Hooks._field_contradicted(
        ob, V3EpisodeState(), "Name: Delta Co\n" + text
    )
    assert hit is contradicted


def test_r17_a_reopened_control_with_another_units_case_is_not_confirmed() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#w", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
    )
    name = "r17-unit-case"
    task = _task(name)
    tr.act(_screen(_input("#w", "Weight (mg)")), task)
    tr.act(_screen(_input("#w", "Weight (mg)", "5")), task)  # save
    tr.act(_screen(_input("#w", "Weight (mg)", "5 Mg", reopened=True)), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r17_an_old_exact_label_never_hides_a_newer_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent(
            [_fill("#o", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]
            + [{"type": "done"}] * 3
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Name: Delta Co\nOrder Status: Ready"),
    )
    name = "r17-old-exact"
    task = {
        **_task(name),
        "instruction": "Open the record named 'Delta Co' and set Order Status to "
        "'Ready'. Save it.",
    }
    tr.act(_screen(_input("#o", "Order Status")), task)
    tr.act(_screen(_input("#o", "Order Status", "Ready")), task)  # save
    tr.act(_r14_blank(), task)  # DONE: verified
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(_input("#s", "Status", "Cancelled", reopened=True)), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert _outcomes(state).count("VERIFIED") == 1


def _r17_legacy(wal: Path) -> None:
    """Strip the save order from every WAL row, as a legacy WAL records none."""
    import json as _json

    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:
        summary = r.get("action_summary") or {}
        summary.pop("executed_seq", None)
        for fw in summary.get("field_writes") or []:
            fw.pop("executed_seq", None)
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))


def test_r17_a_cold_restart_never_revives_a_contradicted_write(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r17-cold"
    task = {**_task(name), "instruction": "Open the record named 'Delta Co'."}
    config = SupervisorConfig(require_fresh_view_for_saves=False)
    first = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nNotes: Ready"),
    )
    first.act(_screen(_input("#n", "Notes")), task)
    first.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    first.act(_r14_blank(), task)  # DONE: verified
    assert first.wal.is_commit_verified("r", name, 1)
    first.act(_screen(_input("#n", "Notes", "Rejected", reopened=True)), task)
    assert first._verification_refused(first.get_state("r", name), 1)
    second = SimplexTransducer(  # the crash, then a restart
        _Agent([{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=config,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co"),
    )
    for _ in range(3):
        second.act(_r14_blank(), task)
    state = second.get_state("r", name)
    assert "VERIFIED" not in _outcomes(state)
    notes = _r8_writes(second, name)
    assert notes and not any(w.read_back or w.confirmed for w in notes)
    assert second._v3.has_contradiction(state)


def test_r17_legacy_commits_restore_the_contradiction_they_logged(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r17-legacy"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill_d = {"type": "fill", "target_name": "#d", "text": "5"}
    fill_q = {"type": "fill", "target_name": "#q", "text": "7"}
    first = SimplexTransducer(
        _Agent([fill_d, save_a, fill_q, save_b, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_r13_forms(), task)
    first.act(_r13_forms("5"), task)  # commit 1: Dose 5
    first.act(_r13_forms("5"), task)
    first.act(_r13_forms("5", "7"), task)  # commit 2: Qty 7
    assert len(first.wal.commits_for("r", name)) == 2
    first.act(_screen(_input("#d", "Dose", "50", reopened=True, form="A")), task)
    assert first._v3.has_contradicted_obligation(first.get_state("r", name))
    _r17_legacy(wal)
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_r14_blank(), task)
    state = second.get_state("r", name)
    assert second._v3.has_contradicted_obligation(state)
    assert second._v3.has_contradiction(state)


def test_r17_the_wal_never_holds_reopened_values(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import OpaqueCredentialVault, WriteAheadSagaLog

    marker = "SynthVaultMARKER-Zq9"
    vault = OpaqueCredentialVault({"synthetic": marker})
    wal = tmp_path / "wal.jsonl"
    name = "r17-wal-privacy"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        vault=vault,
    )
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(
        _screen(
            _input("#n", "Notes", "Ready", reopened=True),
            _input("#d", "Dose", "50", reopened=True),
            _input("#x", "Other", marker, reopened=True, form="unrelated"),
            text=f"Name: Delta Co\nDose: 50\nOther: {marker}",
        ),
        task,
    )
    assert tr._v3.has_contradicted_obligation(tr.get_state("r", name))
    logged = wal.read_text()
    assert marker not in logged and marker.lower() not in logged
    summaries = [_json.loads(x)["action_summary"] for x in logged.splitlines() if x]
    assert not any("reopened_fields" in r for r in summaries)
    # What stands against the save is logged by field, never by value.
    assert summaries[-1]["contradicted_fields"] == [["dose", ""], ["dose", "\x00text"]]
    assert vault.redact(f"x {marker.lower()} y") == "x vault://synthetic y"


# -- same-screen text, save-only, history, scope, plan keys, parsing (Codex R18) --

R18_IDENTITY = "Open the record named 'Delta Co'."
_R18_DONE = {**_r14_blank(), "proven_facts": ["opened"]}


def _r18_task(name: str, instruction: str = R18_IDENTITY) -> dict[str, Any]:
    return {**_task(name), "instruction": instruction, "required_facts": ["opened"]}


def test_r18_a_matching_control_never_hides_the_screen_text_contradicting_it() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r18-same-screen"
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(
        _screen(
            _input("#n", "Notes", "Ready", reopened=True),
            text="Name: Delta Co\nNotes: Rejected",
        ),
        task,
    )
    state = tr.get_state("r", name)
    assert [(w.contradicted, w.confirmed) for w in _r8_writes(tr, name)] == [
        (True, False)
    ]
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


def test_r18_a_save_with_no_typed_value_still_observes_the_obligations() -> None:
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r18-save-only"
    task = _r18_task(name, "Open the record named 'Delta Co' and set Dose to '5'.")
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save, nothing typed
    tr.act(
        _screen(
            _input("#d", "Dose", "50", reopened=True), text="Name: Delta Co\nDose: 50"
        ),
        task,
    )
    state = tr.get_state("r", name)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


@pytest.mark.parametrize(
    "text",
    [
        "Name: Delta Co\nPrevious Notes: Ships Monday",
        "Name: Delta Co\nNotes history: Ships Monday",
        "Name: Delta Co\nShips Monday",
    ],
)
def test_r18_history_never_clears_a_contradicted_write(text: str) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier(text),
    )
    name = "r18-history"
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ships Monday")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Rejected", reopened=True)), task)
    state = tr.get_state("r", name)
    assert tr._v3.has_contradiction(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert tr._v3.has_contradiction(state)
    assert "VERIFIED" not in _outcomes(state)


def test_r18_a_previous_label_line_never_reads_back_a_write() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\nPrevious Notes: Ships Monday")
    assert _read_back_in(w, "Name: Delta Co\nNotes: Ships Monday")
    assert _read_back_in(w, "Name: Delta Co\nShips Monday")


def test_r18_an_empty_scope_without_text_never_clears_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}, {"type": "click"}]),
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r18-empty-scope"
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Rejected", reopened=True)), task)
    state = tr.get_state("r", name)
    assert tr._v3.has_contradiction(state)
    dom_only = {
        "url": "https://app.test",
        "raw_observation": {
            "dom_elements": [_input("#n", "Notes", "Ready", reopened=True)],
            "verified_commit_indices": [],
        },
    }
    tr.act(dom_only, task)
    assert tr._v3.has_contradiction(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


def test_r18_an_explicit_plan_field_without_a_dom_id_stays_in_the_form() -> None:
    plan = _r13_plan({"selector": "dose", "field_name": "Dose", "value": "5"})
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r18-plan-no-id"
    tr.act(_screen(_input("dose", "Dose")), _task(name))
    tr.act(_screen(_input("dose", "Search", "5")), _task(name))  # save
    writes = [(w.field_key, w.in_form, w.named) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", True, True)]
    tr.act(_screen(_input("dose", "Search", "5", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))
    assert tr._v3.unseen_writes(tr.get_state("r", name))


def test_r18_an_explicit_plan_field_keeps_its_key_when_its_selector_changes() -> None:
    plan = _r13_plan(_r13_field("dose", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r18-plan-selector"
    tr.act(_screen(_input("dose", "Dose", id="d")), _task(name))
    tr.act(_screen(_input("search", "Search", "5", id="d")), _task(name))  # save
    writes = [(w.field_key, w.in_form, w.named) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", True, True)]
    tr.act(_screen(_input("search", "Search", "5", id="d", reopened=True)), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


@pytest.mark.parametrize(
    "key, value, text, ok",
    [
        # A note inside a value never drops the value it is in.
        ("input|dose", "5", "Dose 50 (note: provisional)\nDose 5", False),
        ("input|dose", "5", "Dose 5 (note: provisional)", False),
        ("input|dose", "5", "Dose 5", True),
        # The unit is the saved label's, never the reopened label's case.
        ("input|weight (mg)", "5", "Weight (Mg): 5 Mg", False),
        ("input|weight (mg)", "5", "Weight (mg): 5 mg", True),
        ("input|volume (ml)", "5", "Volume (mL): 5 mL", True),
        # A number has at most one decimal point.
        ("input|dose (mg)", "1.2.3", "Dose (mg): 1.2.3 mg", False),
        ("input|dose (mg)", "1.5", "Dose (mg): 1.5 mg", True),
    ],
)  # fmt: skip
def test_r18_a_read_back_value_is_parsed_whole(
    key: str, value: str, text: str, ok: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key=key, value=value, commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\n" + text) is ok


@pytest.mark.parametrize(
    "label, want, text",
    [
        ("Dose", "5", "Dose 50 (note: provisional)\nDose 5"),
        ("Weight (mg)", "5", "Weight (Mg): 5 Mg"),
        ("Dose (mg)", "1.2.3", "Dose (mg): 1.2.3 mg"),
    ],
)
def test_r18_a_misparsed_value_is_a_contradiction(
    label: str, want: str, text: str
) -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ob = CompiledFieldObligation(f"write:{label}", "write", label, want)
    assert TransducerV3Hooks._field_contradicted(
        ob, V3EpisodeState(), "Name: Delta Co\n" + text
    )


def test_r18_a_pin_shown_without_a_separator_names_the_record() -> None:
    from openadapt.transducer_v3_runtime import _names_other_record, _shows_pins

    pins = {"name": "Delta Co"}
    text = "Name Echo Co\nPrevious Name: Delta Co"
    assert not _shows_pins(text, pins)
    assert _names_other_record(text, pins)
    assert _shows_pins("Name Delta Co", pins)
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        pinned=pins,
        config=_R15_CONFIG,
    )
    name = "r18-pin-bare"
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Ready", reopened=True), text=text), task)
    assert not any(w.confirmed for w in _r8_writes(tr, name))
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))


_R18_ORDER = (
    "Open the record named 'Delta Co' and set Order Status to 'Ready'. Save it."
)


def test_r18_a_shorter_label_in_the_text_contradicts_a_longer_obligation() -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _text_fields,
    )

    ob = CompiledFieldObligation("write:order", "write", "Order Status", "Ready")
    ep = V3EpisodeState(obligations=[ob])
    ep.reopened_fields = _text_fields(ep, "Name: Delta Co\nStatus: Cancelled", 1)
    assert TransducerV3Hooks._field_contradicted(ob, ep, "")
    tr = SimplexTransducer(
        _Agent(
            [_fill("#o", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]
            + [{"type": "done"}] * 3
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Name: Delta Co\nOrder Status: Ready"),
    )
    name = "r18-short-text"
    task = {**_task(name), "instruction": _R18_ORDER}
    tr.act(_screen(_input("#o", "Order Status")), task)
    tr.act(_screen(_input("#o", "Order Status", "Ready")), task)  # save
    tr.act(_r14_blank(), task)  # DONE: verified
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(text="Name: Delta Co\nStatus: Cancelled"), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert _outcomes(state).count("VERIFIED") == 1


@pytest.mark.parametrize("place", ["control", "text"])
def test_r18_a_later_view_never_strips_an_older_views_exact_label(place: str) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#o", "Ready"), _commit()] + [{"type": "click"}] * 2),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = f"r18-view-exact-{place}"
    task = {**_task(name), "instruction": _R18_ORDER}
    tr.act(_screen(_input("#o", "Order Status")), task)
    tr.act(_screen(_input("#o", "Order Status", "Ready")), task)  # save
    if place == "control":
        first = _screen(
            _input("#o", "Order Status", "Ready", reopened=True),
            _input("#s", "Status", "Cancelled", reopened=True),
        )
        second = _screen(_input("#o", "Order Status", "Ready", reopened=True))
    else:
        first = _screen(text="Name: Delta Co\nOrder Status: Ready\nStatus: Cancelled")
        second = _screen(text="Name: Delta Co\nOrder Status: Ready")
    state = tr.get_state("r", name)
    tr.act(first, task)
    assert not tr._v3.has_contradicted_obligation(state)
    tr.act(second, task)
    assert not tr._v3.has_contradicted_obligation(state)


def test_r18_an_unsubmitted_draft_never_vetoes_another_forms_save() -> None:
    fill_q = {"type": "fill", "target_name": "#q", "text": "7"}
    fill_d = {"type": "fill", "target_name": "#d", "text": "5"}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill_q, fill_d, save_a] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nQty: 9"),
    )
    name = "r18-other-form-draft"
    task = {
        **_task(name),
        "instruction": "Open the record named 'Delta Co' and set Dose to '5'.",
    }
    tr.act(_r13_forms(), task)
    tr.act(_r13_forms(qty="7"), task)
    tr.act(_r13_forms("5", "7"), task)  # save form A only
    qty = [w for w in _r8_writes(tr, name) if w.field_key == "input|qty"]
    assert qty and not any(w.in_form for w in qty)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    state = tr.get_state("r", name)
    assert not any(w.contradicted for w in _r8_writes(tr, name))
    assert not tr._v3.has_contradiction(state)
    assert "VERIFIED" in _outcomes(state)


def test_r18_a_legacy_wal_contradiction_is_migrated_never_copied(
    tmp_path: Path,
) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r18-legacy-reopened"
    task = _r18_task(name)
    first = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_screen(_input("#n", "Notes")), task)
    first.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    # An R17-era WAL logged what the record showed, values and all.
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:
        summary = r.get("action_summary") or {}
        summary.pop("contradicted_writes", None)
        summary.pop("contradicted_fields", None)
    rows[-1]["action_summary"]["reopened_fields"] = [["notes", "", "Rejected"]]
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))
    before = len(rows)
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co"),
    )
    for _ in range(3):
        second.act(_R18_DONE, task)
    state = second.get_state("r", name)
    assert second._v3.has_contradiction(state)
    assert [w.contradicted for w in _r8_writes(second, name)] == [True]
    assert not second.wal.is_commit_verified("r", name, 1)
    assert "VERIFIED" not in _outcomes(state)
    appended = [_json.loads(x) for x in wal.read_text().splitlines() if x][before:]
    assert appended
    assert not any("reopened_fields" in r["action_summary"] for r in appended)
    assert "Rejected" not in "".join(_json.dumps(r) for r in appended)


@pytest.mark.parametrize(
    "secret, shown",
    [
        ("Synthσ9", "SYNTHΣ9"),
        ("Synthσ9", "synthς9"),
        ("Straße9", "STRASSE9"),
        ("Synthſ9", "SYNTHS9"),
        ("SynthVault-7", "synthvault-7"),
    ],
)
def test_r18_vault_redaction_folds_unicode_case(secret: str, shown: str) -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"synthetic": secret})
    out = vault.redact({"k": [f"x {shown} y", (shown,)]})
    assert out == {"k": ["x vault://synthetic y", ("vault://synthetic",)]}


# -- selector labels, history, refusals, locators, units, forms (Codex R19) --


def test_r19_a_visible_label_equal_to_its_selector_is_its_own() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r19-label-is-selector"
    task = _r18_task(name)
    tr.act(_screen(_input("notes", "Notes")), task)
    tr.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    tr.act(
        _screen(
            _input("notes", "Notes", "Ready", reopened=True),
            text="Name: Delta Co\nNotes: Rejected",
        ),
        task,
    )
    state = tr.get_state("r", name)
    assert [(w.contradicted, w.confirmed) for w in _r8_writes(tr, name)] == [
        (True, False)
    ]
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


def test_r19_a_save_only_control_labelled_as_its_selector_names_its_field() -> None:
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r19-save-only-label-is-selector"
    task = _r18_task(name, "Open the record named 'Delta Co' and set Dose to '5'.")
    tr.act(_screen(_input("dose", "Dose", "5")), task)  # save, nothing typed
    tr.act(_screen(_input("dose", "Dose", "50", reopened=True)), task)
    state = tr.get_state("r", name)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


@pytest.mark.parametrize(
    "text",
    [
        "Previous Notes:\nShips Monday",
        "Notes history:\nShips Monday",
        "Previous_Notes: Ships Monday",
        "Previous Notes:\n  Ships Monday",
    ],
)
def test_r19_multiline_and_underscore_history_never_reads_back(text: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\n" + text)
    # A value after the history, past a blank line, is the page's own.
    assert _read_back_in(w, "Name: Delta Co\nPrevious Notes:\nOld\n\nShips Monday")
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit()] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\n" + text),
    )
    name = "r19-history-" + str(abs(hash(text)))
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ships Monday")), task)  # save
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))


def test_r19_a_refused_view_without_text_never_clears_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit(), {"type": "click"}, {"type": "click"}]),
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r19-refused-scope"
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ready")), task)  # save
    tr.act(_screen(_input("#n", "Notes", "Rejected", reopened=True)), task)
    state = tr.get_state("r", name)
    assert tr._v3.has_contradiction(state)
    refused = {
        "url": "https://app.test",
        "raw_observation": {
            "dom_elements": [_input("#n", "Notes", "Ready", reopened=True)],
            "verified": False,
            "verified_commit_indices": [1],
        },
    }
    tr.act(refused, task)
    assert tr._v3.has_contradiction(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


def test_r19_a_relabelled_plan_field_takes_the_save_screens_dom_id() -> None:
    plan = _r13_plan({"selector": "dose", "field_name": "Dose", "value": "5"})
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r19-relabel-id"
    tr.act(_screen(_input("dose", "Dose")), _task(name))
    tr.act(_screen(_input("dose", "Search", "5", id="saved")), _task(name))  # save
    writes = [(w.field_key, w.dom_id, w.in_form) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "saved", True)]
    replacement = _input("dose", "Dose", "5", id="replacement", reopened=True)
    tr.act(_screen(replacement), _task(name))
    assert not any(w.confirmed for w in _r8_writes(tr, name))


def test_r19_a_relabelled_plan_field_takes_the_save_screens_selector() -> None:
    plan = _r13_plan(_r13_field("#old", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r19-relabel-selector"
    tr.act(_screen(_input("#old", "Dose", id="d")), _task(name))
    tr.act(_screen(_input("#new", "Search", "5", id="d")), _task(name))  # save
    writes = [(w.field_key, w.selector, w.in_form) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", True)]
    tr.act(_screen(_input("#new", "Dose", "5", id="d", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [True]


@pytest.mark.parametrize("shown, ok", [("Weight (Mg)", False), ("Weight (mg)", True)])
def test_r19_a_reopened_control_keeps_its_units_case(shown: str, ok: bool) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#w", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r19-unit-{ok}"
    tr.act(_screen(_input("#w", "Weight (mg)")), _task(name))
    tr.act(_screen(_input("#w", "Weight (mg)", "5")), _task(name))  # save
    tr.act(_screen(_input("#w", shown, "5", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [ok]
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ob = CompiledFieldObligation("write:w", "write", "Weight (mg)", "5")
    ep = V3EpisodeState(obligations=[ob], reopened_fields=[(shown, "", "5", 1)])
    assert TransducerV3Hooks._field_contradicted(ob, ep, "") is not ok


@pytest.mark.parametrize(
    "shown", ["Status:Cancelled", "Status=Cancelled", "Status Cancelled"]
)
def test_r19_a_shorter_label_is_read_in_every_format(shown: str) -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _text_fields,
    )

    ob = CompiledFieldObligation("write:order", "write", "Order Status", "Ready")
    ep = V3EpisodeState(obligations=[ob])
    ep.reopened_fields = _text_fields(ep, "Name: Delta Co\n" + shown, 1)
    assert TransducerV3Hooks._field_contradicted(ob, ep, "")
    tr = SimplexTransducer(
        _Agent(
            [_fill("#o", "Ready"), _commit(), {"type": "done"}, {"type": "click"}]
            + [{"type": "done"}] * 3
        ),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung3_verifier=_r15_verifier("Name: Delta Co\nOrder Status: Ready"),
    )
    name = "r19-short-" + str(abs(hash(shown)))
    task = {**_task(name), "instruction": _R18_ORDER}
    tr.act(_screen(_input("#o", "Order Status")), task)
    tr.act(_screen(_input("#o", "Order Status", "Ready")), task)  # save
    tr.act(_r14_blank(), task)  # DONE: verified
    state = tr.get_state("r", name)
    assert _outcomes(state).count("VERIFIED") == 1
    tr.act(_screen(text="Name: Delta Co\n" + shown), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert _outcomes(state).count("VERIFIED") == 1


def test_r19_a_legacy_wal_unlabelled_contradiction_still_stands(
    tmp_path: Path,
) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r19-legacy-unlabelled"
    task = _r18_task(name)
    first = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_screen(_input("notes", "Notes")), task)
    first.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    # An R17-era WAL: the label equal to its selector was dropped, and the
    # field logged with no label and the value the record showed.
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:
        summary = r.get("action_summary") or {}
        summary.pop("contradicted_writes", None)
        summary.pop("contradicted_fields", None)
        for fw in summary.get("field_writes") or []:
            fw.pop("named", None)
            fw.pop("label", None)
    rows[-1]["action_summary"]["reopened_fields"] = [["", "", "rejected"]]
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co"),
    )
    for _ in range(3):
        second.act(_R18_DONE, task)
    state = second.get_state("r", name)
    assert second._v3.has_contradiction(state)
    assert [w.contradicted for w in _r8_writes(second, name)] == [True]
    assert "VERIFIED" not in _outcomes(state)


def test_r19_vault_redaction_matches_every_case_form() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    for secret, shown in [
        ("Synthı9", "Synthı9"),
        ("Synthı9", "SYNTHI9"),
        ("Synthσ9", "SYNTHΣ9"),
        ("Synthσ9", "synthς9"),
        ("Strasse9", "STRASSE9"),
        ("Straße9", "STRASSE9"),
    ]:
        vault = OpaqueCredentialVault({"synthetic": secret})
        assert vault.redact(f"x {shown} / {secret} y") == (
            "x vault://synthetic / vault://synthetic y"
        ), (secret, shown)


def test_r19_an_exact_label_in_another_form_never_hides_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#o", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r19-exact-other-form"
    task = {**_task(name), "instruction": _R18_ORDER}
    tr.act(_screen(_input("#o", "Order Status", form="A")), task)
    tr.act(_screen(_input("#o", "Order Status", "Ready", form="A")), task)  # save
    tr.act(
        _screen(
            _input("#s", "Status", "Cancelled", form="A", reopened=True),
            _input("#b", "Order Status", "Other", form="B", reopened=True),
        ),
        task,
    )
    assert tr._v3.has_contradicted_obligation(tr.get_state("r", name))


def _r19_forms(a: str, b: str, reopened: bool = False) -> dict[str, Any]:
    """A Dose control in each of two forms, each with its own Save button."""
    dom = [
        _input("#a", "Dose", a, form="A", reopened=reopened),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#b", "Dose", b, form="B", reopened=reopened),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r19_a_save_only_click_keeps_its_forms_scope() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([save_a, {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    name = "r19-save-only-form"
    task = {
        **_task(name),
        "instruction": "Open the record named 'Delta Co' and set Dose to '5'.",
    }
    tr.act(_r19_forms("5", ""), task)  # save form A, nothing typed
    tr.act(_r19_forms("5", "50", reopened=True), task)
    state = tr.get_state("r", name)
    assert not tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" in _outcomes(state)


# -- save-screen labels, history, refusals, units, buttons, forms, vault (Codex R20) --

_R20_DOSE = "Open the record named 'Delta Co' and set Dose to '5'."


def test_r20_a_label_first_shown_on_the_save_screen_names_its_field() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r20-save-screen-label"
    task = _r18_task(name)
    tr.act(_screen(_input("notes")), task)  # unlabelled while typing
    tr.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    assert [(w.label, w.named) for w in _r8_writes(tr, name)] == [("Notes", True)]
    tr.act(
        _screen(
            _input("notes", "Notes", "Ready", reopened=True),
            text="Name: Delta Co\nNotes: Rejected",
        ),
        task,
    )
    state = tr.get_state("r", name)
    assert [(w.contradicted, w.confirmed) for w in _r8_writes(tr, name)] == [
        (True, False)
    ]
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


@pytest.mark.parametrize(
    "text",
    [
        "Previous Notes: Prior entry\n  Ships Monday",
        "Notes history: Prior entry\n  Ships Monday",
        "Previous_Notes: Prior entry\nShips Monday",
    ],
)
def test_r20_history_continues_past_an_inline_value(text: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\n" + text)
    # Past a blank line, or under its own label, it is the page's own.
    assert _read_back_in(w, "Name: Delta Co\nPrevious Notes: Old\n\nShips Monday")
    assert _read_back_in(w, "Name: Delta Co\nPrevious Notes: Old\nNotes: Ships Monday")
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ships Monday"), _commit()] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\n" + text),
    )
    name = "r20-history-" + str(abs(hash(text)))
    task = _r18_task(name)
    tr.act(_screen(_input("#n", "Notes")), task)
    tr.act(_screen(_input("#n", "Notes", "Ships Monday")), task)  # save
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(tr.get_state("r", name))


def test_r20_a_refused_view_still_records_a_new_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}, {"type": "click"}]),
        config=_R15_CONFIG,
    )
    name = "r20-refused-new-value"
    task = _r18_task(name, _R20_DOSE)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # save, nothing typed
    tr.act(_screen(_input("#d", "Dose", "5", reopened=True)), task)
    state = tr.get_state("r", name)
    assert not tr._v3.has_contradicted_obligation(state)
    refused = {
        "url": "https://app.test",
        "raw_observation": {
            "dom_elements": [_input("#d", "Dose", "50", reopened=True)],
            "verified": False,
            "verified_commit_indices": [1],
        },
    }
    tr.act(refused, task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_R18_DONE, task)
    assert "VERIFIED" not in _outcomes(state)


def _r20_weights(a: str, shown_a: str = "Weight (mg)") -> dict[str, Any]:
    """Form A's ``Weight (mg)`` and, listed after it, form B's ``Weight (Mg)``."""
    dom = [
        _input("#a", shown_a, a, form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#b", "Weight (Mg)", "", form="B"),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


@pytest.mark.parametrize("save_shows", ["Weight (mg)", "Weight (Mg)"])
def test_r20_a_write_keeps_the_unit_of_the_control_typed_into(save_shows: str) -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([_fill("#a", "5"), save_a, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r20-unit-owner-" + save_shows
    tr.act(_r20_weights(""), _task(name))
    tr.act(_r20_weights("5", save_shows), _task(name))  # save form A
    assert [w.label for w in _r8_writes(tr, name)] == ["Weight (mg)"]
    reopened = _input("#a", "Weight (Mg)", "5", form="A", reopened=True)
    tr.act(_screen(reopened), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r20_a_unit_is_compared_in_the_case_its_label_was_saved() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        TransducerV3Hooks,
        V3EpisodeState,
        _read_back_in,
    )

    for saved, other in (
        ("Weight (Mg)", "Weight (mg)"),
        ("Weight (mg)", "Weight (Mg)"),
    ):
        w = SavedWrite(
            field_key="input|weight (mg)", value="5", commit_index=1, label=saved
        )
        assert _read_back_in(w, f"Name: Delta Co\n{saved}: 5"), saved
        assert not _read_back_in(w, f"Name: Delta Co\n{other}: 5"), saved
        ob = CompiledFieldObligation("write:w", "write", saved, "5")
        for shown, ok in ((saved, True), (other, False)):
            ep = V3EpisodeState(obligations=[ob], reopened_fields=[(shown, "", "5", 1)])
            assert TransducerV3Hooks._field_contradicted(ob, ep, "") is not ok
    tr = SimplexTransducer(
        _Agent([_fill("#w", "5"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r20-unit-case"
    tr.act(_screen(_input("#w", "Weight (Mg)")), _task(name))
    tr.act(_screen(_input("#w", "Weight (Mg)", "5")), _task(name))  # save
    tr.act(_screen(_input("#w", "Weight (mg)", "5", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r20_a_legacy_wal_empty_reopened_value_still_stands(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r20-legacy-empty"
    task = _r18_task(name)
    first = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit(), {"type": "done"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nNotes: Ready"),
    )
    first.act(_screen(_input("notes", "Notes")), task)
    first.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    first.act(_R18_DONE, task)  # DONE: verified
    assert first.wal.is_commit_verified("r", name, 1)
    # An R17-era WAL: the label equal to its selector dropped, and the empty
    # value the reopened record showed logged with no label.
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    for r in rows:
        summary = r.get("action_summary") or {}
        summary.pop("contradicted_writes", None)
        summary.pop("contradicted_fields", None)
        for fw in summary.get("field_writes") or []:
            fw.pop("named", None)
            fw.pop("label", None)
    rows[-1]["action_summary"]["reopened_fields"] = [["", "", ""]]
    wal.write_text("".join(_json.dumps(r) + "\n" for r in rows))
    second = SimplexTransducer(
        _Agent([{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co"),
    )
    for _ in range(3):
        second.act(_R18_DONE, task)
    state = second.get_state("r", name)
    assert second._v3.has_contradiction(state)
    assert [w.contradicted for w in _r8_writes(second, name)] == [True]
    assert "VERIFIED" not in _outcomes(state)


def _r20_buttons(a: str, b: str, reopened: bool = False) -> dict[str, Any]:
    """A Dose control in each of two forms, their Save buttons at one selector."""
    dom = [
        _input("#a", "Dose", a, form="A", reopened=reopened),
        {"selector": "Save", "tag": "button", "text": "Save", "form": "A", "id": "sa"},
        _input("#b", "Dose", b, form="B", reopened=reopened),
        {"selector": "Save", "tag": "button", "text": "Save", "form": "B", "id": "sb"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


@pytest.mark.parametrize("dom_id, form", [("sa", "A"), ("", "")])
def test_r20_a_save_button_is_found_by_its_dom_id(dom_id: str, form: str) -> None:
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    if dom_id:
        save["dom_id"] = dom_id
    tr = SimplexTransducer(
        _Agent([save, {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    name = f"r20-button-{form}"
    task = {**_task(name), "instruction": _R20_DOSE}
    tr.act(_r20_buttons("5", "5"), task)  # save, nothing typed
    state = tr.get_state("r", name)
    assert tr._v3.ep(state).submitted_form == form
    tr.act(_r20_buttons("50", "5", reopened=True), task)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)


def test_r20_a_reopened_control_without_a_form_is_still_judged() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([save_a, {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    name = "r20-no-form-attr"
    task = {**_task(name), "instruction": _R20_DOSE}
    tr.act(_r19_forms("5", ""), task)  # save form A, nothing typed
    tr.act(_screen(_input("#a", "Dose", "50", reopened=True)), task)
    state = tr.get_state("r", name)
    assert tr._v3.has_contradicted_obligation(state)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)


def _r20_notes(form: str, label: str, value: str = "") -> dict[str, Any]:
    dom = [
        _input("notes", label, value, form=form),
        {"selector": f"Save{form}", "tag": "button", "text": "Save", "form": form},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r20_a_label_seen_in_one_form_never_names_another_forms_control() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), save_a, _fill("notes", "Late"), save_b]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r20-own-label-form"
    for obs in (
        _r20_notes("A", "Notes"),
        _r20_notes("A", "Notes", "Ready"),  # save form A
        _r20_notes("B", ""),
        _r20_notes("B", "Comment", "Late"),  # save form B
    ):
        tr.act(obs, _task(name))
    writes = [(w.field_key, w.container, w.named) for w in _r8_writes(tr, name)]
    assert writes == [("input|notes", "A", True), ("input|comment", "B", True)]


def test_r20_a_relabelled_field_keeps_to_the_form_it_saves() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    plan = _r13_plan(_r13_field("#old", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, save_a, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r20-relabel-form"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
    ]
    saving = [
        _input("#bsel", "Other", id="d", form="B"),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.selector, w.container) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", "A")]


def test_r20_a_longer_colon_label_is_never_a_shorter_bare_one() -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _field_entries,
        _text_fields,
    )

    assert _field_entries("Order ID:12345", "order") == []
    assert _field_entries("Order ID=12345", "order") == []
    ob = CompiledFieldObligation("write:order", "write", "Order Status", "Ready")
    ep = V3EpisodeState(obligations=[ob])
    ep.reopened_fields = _text_fields(
        ep, "Name: Delta Co\nOrder ID:12345\nStatus Ready", 1
    )
    assert not TransducerV3Hooks._field_contradicted(ob, ep, "")
    # A bare value is still read (``Status Cancelled``).
    ep.reopened_fields = _text_fields(ep, "Name: Delta Co\nStatus Cancelled", 1)
    assert TransducerV3Hooks._field_contradicted(ob, ep, "")


def test_r20_vault_redaction_is_one_pass_over_the_original_text() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"demo-code": "code"})
    assert (
        vault.redact("x code / CODE y") == "x vault://demo-code / vault://demo-code y"
    )
    vault = OpaqueCredentialVault({"demo-code": "code", "code": "demo"})
    assert vault.redact("demo code") == "vault://code vault://demo-code"
    vault = OpaqueCredentialVault({"region\\west": "Synth9"})
    assert vault.redact("a SYNTH9 b") == "a vault://region\\west b"
    for secret, shown in [
        ("Synthı9", "SYNTHI9"),
        ("Synthσ9", "SYNTHΣ9"),
        ("Straße9", "STRASSE9"),
    ]:
        vault = OpaqueCredentialVault({"demo-code": secret, "code": "vault"})
        assert vault.redact(f"x {shown} / {secret} y") == (
            "x vault://demo-code / vault://demo-code y"
        ), (secret, shown)


def _r20_two_forms(dose_a: str, dose_b: str, note: str, reopened: bool = False) -> Any:
    """Form A holds a Dose; form B a prefilled Dose and the Notes."""
    dom = [
        _input("#d", "Dose", dose_a, form="A", reopened=reopened),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#bd", "Dose", dose_b, form="B", reopened=reopened),
        _input("#n", "Notes", note, form="B", reopened=reopened),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r20_a_later_save_in_another_form_never_scopes_a_typed_field() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill_d = {"type": "fill", "target_name": "#d", "text": "5"}
    fill_n = {"type": "fill", "target_name": "#n", "text": "Ready"}
    tr = SimplexTransducer(
        _Agent([fill_d, save_a, fill_n, save_b, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r20-later-form"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_r20_two_forms("", "50", ""), task)
    tr.act(_r20_two_forms("5", "50", ""), task)  # save A: Dose 5
    tr.act(_r20_two_forms("5", "50", ""), task)
    tr.act(_r20_two_forms("5", "50", "Ready"), task)  # save B: Notes
    state = tr.get_state("r", name)
    assert tr._v3.ep(state).submitted_form == "B"
    tr.act(_r20_two_forms("5", "50", "Ready", reopened=True), task)
    assert not tr._v3.has_contradicted_obligation(state)


def test_r20_a_cold_restart_keeps_a_save_only_commits_form(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r20-cold-save-only"
    task = {**_task(name), "instruction": _R20_DOSE}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    first = SimplexTransducer(
        _Agent([save_a]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_r19_forms("5", ""), task)  # save form A, nothing typed
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    assert rows[-1]["action_summary"]["submitted_form"] == "A"
    second = SimplexTransducer(
        _Agent([{"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5"),
    )
    second.act(_r19_forms("5", "50", reopened=True), task)
    state = second.get_state("r", name)
    assert second._v3.ep(state).submitted_form == "A"
    assert not second._v3.has_contradicted_obligation(state)


# -- vanished labels, URLs, ambiguous saves, dedup, forms, units, WAL, vault (Codex R21) --


def test_r21_a_vanished_label_still_contradicts_its_write() -> None:
    fill = {"type": "fill", "target_name": "field_7", "text": "Ready"}
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r21-vanished-label"
    task = _r18_task(name)
    tr.act(_screen(_input("field_7", "Notes", id="n7")), task)
    tr.act(_screen(_input("field_7", "Notes", "Ready", id="n7")), task)  # save
    assert [w.named for w in _r8_writes(tr, name)] == [True]
    # The same element, its label gone and its HTML name its selector.
    gone = {"id": "n7", "name": "field_7", "reopened": True}
    tr.act(_screen(_input("field_7", "", "Rejected", **gone)), task)
    state = tr.get_state("r", name)
    assert [w.contradicted for w in _r8_writes(tr, name)] == [True]
    assert tr._v3.has_contradiction(state)
    # Matching, it still confirms nothing: no label says it is the field.
    tr.act(_screen(_input("field_7", "", "Ready", **gone)), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r21_a_url_is_never_the_rest_of_a_longer_label() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    text = "Name: Delta Co\nWebsite https://wrong.test\nHistory: https://right.test"
    assert _field_entries(text, "website") == [("Website", "https://wrong.test")]
    w = SavedWrite(
        field_key="input|website", value="https://right.test", commit_index=1
    )
    assert not _read_back_in(w, text)
    for shown in ("mailto:a@b.test", "tel:5550100", "ftp://files.test"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]


def _r21_ambiguous(dose: str, note: str, reopened: bool = False) -> dict[str, Any]:
    """Form A's Dose and form B's Notes, their Save buttons at one selector
    and with no DOM id."""
    dom = [
        _input("#a", "Dose", dose, form="A", reopened=reopened),
        {"selector": "Save", "tag": "button", "text": "Save", "form": "A"},
        _input("#n", "Notes", note, form="B", reopened=reopened),
        {"selector": "Save", "tag": "button", "text": "Save", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r21_an_ambiguous_save_never_verifies_both_forms_drafts() -> None:
    fill_d = {"type": "fill", "target_name": "#a", "text": "5"}
    fill_n = {"type": "fill", "target_name": "#n", "text": "Ready"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill_d, fill_n, save, {"type": "click"}] + [{"type": "done"}] * 3),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nNotes: Ready"),
    )
    name = "r21-ambiguous-save"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_r21_ambiguous("", ""), task)
    tr.act(_r21_ambiguous("5", ""), task)
    tr.act(_r21_ambiguous("5", "Ready"), task)  # one click on an ambiguous Save
    state = tr.get_state("r", name)
    assert tr._v3.ep(state).submitted_form == ""
    tr.act(_r21_ambiguous("5", "Ready", reopened=True), task)
    assert {w.commit_index for w in tr._v3.unseen_writes(state)} == {1}
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)


def test_r21_a_refused_view_keeps_a_case_or_view_distinct_value() -> None:
    from openadapt.transducer_v3_runtime import _newly_shown

    kept = [("weight (Mg)", "", "5", 1)]
    assert _newly_shown(kept, [("weight (mg)", "", "5", 2)]) == [
        ("weight (mg)", "", "5", 2)
    ]
    kept = [("order status", "", "Ready", 1), ("status", "", "Cancelled", 1)]
    assert _newly_shown(kept, [("status", "", "Cancelled", 2)]) == [
        ("status", "", "Cancelled", 2)
    ]
    tr = SimplexTransducer(
        _Agent([_commit(), {"type": "click"}, {"type": "click"}]),
        config=_R15_CONFIG,
    )
    name = "r21-refused-view"
    task = _r18_task(name, _R18_ORDER)
    tr.act(_screen(_input("#o", "Order Status", "Ready")), task)  # save
    both = (
        _input("#o", "Order Status", "Ready", reopened=True),
        _input("#s", "Status", "Cancelled", reopened=True),
    )
    tr.act(_screen(*both), task)
    state = tr.get_state("r", name)
    assert not tr._v3.has_contradicted_obligation(state)
    alone = [_input("#s", "Status", "Cancelled", reopened=True)]
    refused = {"dom_elements": alone, "verified": False, "verified_commit_indices": [1]}
    tr.act({"url": "https://app.test", "raw_observation": refused}, task)
    assert tr._v3.has_contradicted_obligation(state)


def _r21_order_forms(
    status: str, note: str, text: str = "Name: Delta Co", reopened: bool = False
) -> dict[str, Any]:
    """Form A's Order Status; form B's Notes and a Status of its own."""
    dom = [
        _input("#os", "Order Status", status, form="A", reopened=reopened),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
        _input("#n", "Notes", note, form="B", reopened=reopened),
        _input("#bs", "Status", "Ready", form="B", reopened=reopened),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
    ]
    raw = {"dom_elements": dom, "readback_text": text}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r21_another_forms_control_never_clears_the_records_text() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill_s = {"type": "fill", "target_name": "#os", "text": "Ready"}
    fill_n = {"type": "fill", "target_name": "#n", "text": "Late"}
    tr = SimplexTransducer(
        _Agent([fill_s, save_a, fill_n, save_b, {"type": "click"}, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r21-text-owner"
    task = {
        **_task(name),
        "instruction": "Open the record named 'Delta Co' and set Order Status "
        "to 'Ready' and Notes to 'Late'. Save it.",
    }
    tr.act(_r21_order_forms("", ""), task)
    tr.act(_r21_order_forms("Ready", ""), task)  # save A
    tr.act(_r21_order_forms("Ready", ""), task)
    tr.act(_r21_order_forms("Ready", "Late"), task)  # save B
    state = tr.get_state("r", name)
    tr.act(_r21_order_forms("Ready", "Late", "Name: Delta Co\nStatus: Cancelled"), task)
    assert tr._v3.has_contradicted_obligation(state)
    only_b = [_input("#bs", "Status", "Ready", form="B", reopened=True)]
    tr.act(_screen(*only_b), task)
    assert tr._v3.has_contradicted_obligation(state)


def test_r21_a_plan_name_never_names_another_forms_control() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    plan = _r13_plan(_r13_field("notes", "Notes", "", "Ready"))
    fill = {"type": "fill", "target_name": "notes", "text": "Late"}
    tr = SimplexTransducer(
        _Agent([plan, save_a, fill, save_b]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r21-plan-form"
    for obs in (
        _r20_notes("A", ""),
        _r20_notes("A", "", "Ready"),  # save form A
        _r20_notes("B", ""),
        _r20_notes("B", "Comment", "Late"),  # save form B
    ):
        tr.act(obs, _task(name))
    writes = [(w.field_key, w.container, w.named) for w in _r8_writes(tr, name)]
    assert writes == [("input|notes", "A", True), ("input|comment", "B", True)]


def test_r21_an_id_less_sibling_never_lends_its_label() -> None:
    fill = {
        "type": "fill",
        "target_name": ".input",
        "label": "Weight (Mg)",
        "text": "5",
    }
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r21-sibling-label"

    def screen(weight: str, shown: str = "Weight (Mg)", reopened: bool = False) -> Any:
        return _screen(
            _input(".input", shown, weight, form="A", reopened=reopened),
            _input(".input", "Notes", "", form="A", reopened=reopened),
        )

    tr.act(screen(""), _task(name))
    tr.act(screen("5"), _task(name))  # save
    assert [w.label for w in _r8_writes(tr, name)] == ["Weight (Mg)"]
    tr.act(screen("5", "Weight (mg)", reopened=True), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r21_a_plan_names_its_unit_in_its_own_case() -> None:
    from openadapt.transducer_v3_runtime import _read_back_in

    plan = _r13_plan(_r13_field("#w", "Weight (Mg)", "", "5"))
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r21-plan-unit"
    tr.act(_screen(_input("#w")), _task(name))
    tr.act(_screen(_input("#w", "", "5")), _task(name))  # save
    (w,) = _r8_writes(tr, name)
    assert w.label == "Weight (Mg)"
    assert not _read_back_in(w, "Name: Delta Co\nWeight (mg): 5")
    tr.act(_screen(_input("#w", "Weight (mg)", "5", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r21_a_unit_inside_the_value_keeps_its_case() -> None:
    from openadapt.transducer_v3_runtime import (
        _all_are,
        _value_is,
        _values_equal_or_same_date,
    )

    for want, seen in (("5 Mg", "5 mg"), ("5 mL", "5 ML"), ("5 mm", "5 Mm")):
        assert not _value_is(seen, want), (want, seen)
        assert not _values_equal_or_same_date(want, seen), (want, seen)
        assert _value_is(want, want)
    assert not _value_is("5 ms.", "5 Ms")
    assert not _all_are([("Weight (Mg)", "5 mg")], "5 Mg", "Weight (Mg)")
    assert _value_is("ready", "Ready")


def test_r21_every_commit_logs_its_form_even_an_unknown_one(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r21-form-log"
    task = {**_task(name), "instruction": _R20_DOSE}
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    first = SimplexTransducer(
        _Agent([save_a, _commit()]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_r19_forms("5", ""), task)  # save form A
    first.act(_screen(_input("#x", "Dose", "5")), task)  # a save of no known form
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    assert rows[-1]["action_summary"]["submitted_form"] == ""
    # A retry's update with an unknown form overwrites a stale one.
    log = WriteAheadSagaLog(tmp_path / "merge.jsonl")
    log.record_intent("r", "t", 1, {"submitted_form": "A"})
    first_summary = {"submitted_form": ""}
    rec = log.record_pending_effect("r", "t", 1, first_summary)
    assert rec.action_summary["submitted_form"] == ""
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_r19_forms("5", "50", reopened=True), task)
    state = second.get_state("r", name)
    assert second._v3.ep(state).submitted_form == ""
    assert second._v3.has_contradicted_obligation(state)


def test_r21_a_redacted_form_id_keeps_its_scope_after_restart(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault, WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r21-redacted-form"
    task = {**_task(name), "instruction": _R20_DOSE}
    form = "form-S3CRETX"

    def forms(a: str, b: str, reopened: bool = False) -> dict[str, Any]:
        dom = [
            _input("#a", "Dose", a, form=form, reopened=reopened),
            {"selector": "SaveA", "tag": "button", "text": "Save A", "form": form},
            _input("#b", "Dose", b, form="B", reopened=reopened),
            {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    first = SimplexTransducer(
        _Agent([save_a]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        vault=OpaqueCredentialVault({"test": "S3CRETX"}),
    )
    first.act(forms("5", ""), task)  # save the secret-named form, nothing typed
    assert "S3CRETX" not in wal.read_text()
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
        vault=OpaqueCredentialVault({"test": "S3CRETX"}),
    )
    second.act(forms("50", "5", reopened=True), task)
    assert second._v3.has_contradicted_obligation(second.get_state("r", name))


def test_r21_overlapping_vault_spans_leave_no_secret_character() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"long": "cdefghij", "synthetic": "abc"})
    out = vault.redact("x abcdefghij y")
    assert out == "x vault://syntheticvault://long y"
    for secret in ("abc", "cdefghij", "defghij", "c"):
        assert secret not in out.replace("vault://synthetic", "").replace(
            "vault://long", ""
        )
    vault = OpaqueCredentialVault({"demo-code": "code", "code": "demo"})
    assert vault.redact("demo code") == "vault://code vault://demo-code"
    # One inside another is covered by the longer one alone.
    vault = OpaqueCredentialVault({"long": "abcdef", "short": "cd"})
    assert vault.redact("abcdef") == "vault://long"


def test_r21_another_relabelled_forms_control_never_stands_for_a_draft() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    plan = _r13_plan(_r13_field("#old", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, save_a, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r21-relabel-form"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
    ]
    saving = [
        _input("#b", "Dose", id="d", form="B"),
        {"selector": "SaveB", "tag": "button", "text": "Save B", "form": "B"},
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "SaveA", "tag": "button", "text": "Save A", "form": "A"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.selector, w.container) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", "A")]


def test_r21_a_compact_field_ends_inline_history() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(
        w, "Name: Delta Co\nPrevious Notes: Prior entry\n  Ships Monday"
    )
    assert _read_back_in(
        w, "Name: Delta Co\nPrevious Notes: Old\nDescription:Ships Monday"
    )
    assert _read_back_in(
        w, "Name: Delta Co\nPrevious Notes: Old\nDescription=Ships Monday"
    )
    # A time is never a label: it neither ends a value nor history.
    assert _field_entries("Notes: Ships Monday, call at 10:30", "notes") == [
        ("Notes", "Ships Monday, call at 10:30")
    ]
    assert not _read_back_in(
        w, "Name: Delta Co\nPrevious Notes: Old\nShips Monday at 10:30"
    )


def test_r21_a_compact_label_with_digits_or_a_note_is_never_bare() -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _field_entries,
        _text_fields,
    )

    assert _field_entries("Order ID (local):12345", "order") == []
    assert _field_entries("Order 2:12345", "order") == []
    assert _field_entries("Website https://wrong.test", "website") == [
        ("Website", "https://wrong.test")
    ]
    assert _field_entries("Dose 24:7 Services", "dose") == [("Dose", "24:7 Services")]
    ob = CompiledFieldObligation("write:order", "write", "Order Status", "Ready")
    ep = V3EpisodeState(obligations=[ob])
    for text in ("Order ID (local):12345", "Order 2:12345"):
        ep.reopened_fields = _text_fields(
            ep, f"Name: Delta Co\n{text}\nStatus Ready", 1
        )
        assert not TransducerV3Hooks._field_contradicted(ob, ep, ""), text


# -- vanished labels, URIs, ambiguous saves, owners, plan forms, units, vault (Codex R22) --


@pytest.mark.parametrize("extra", [{}, {"name": "notes"}])
def test_r22_a_vanished_label_at_its_selector_never_confirms(
    extra: dict[str, Any],
) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r22-vanished-label"
    task = _r18_task(name)
    tr.act(_screen(_input("notes", "Notes")), task)
    tr.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    assert [w.named for w in _r8_writes(tr, name)] == [True]
    tr.act(_screen(_input("notes", "", "Ready", reopened=True, **extra)), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r22_a_uri_in_a_value_is_never_a_label() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    for shown in ("sms:5550101", "urn:isbn:123", "geo:43.6,-79.4"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    w = SavedWrite(field_key="input|contact", value="sms:5550100", commit_index=1)
    assert not _read_back_in(
        w, "Name: Delta Co\nContact sms:5550101\nOther: sms:5550100"
    )
    text = "Notes: Ships Monday; contact mailto:team@example.test"
    assert _field_entries(text, "notes") == [
        ("Notes", "Ships Monday; contact mailto:team@example.test")
    ]
    # A label is still a label: capitalized, or ending in a digit.
    assert _field_entries("Dose: 5; Status:Cancelled", "dose") == [("Dose", "5")]


def test_r22_an_unpinned_ambiguous_save_never_verifies() -> None:
    fill_d = {"type": "fill", "target_name": "#a", "text": "5"}
    fill_n = {"type": "fill", "target_name": "#n", "text": "Ready"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill_d, fill_n, save, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nNotes: Ready"),
    )
    name = "r22-unpinned-ambiguous"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_r21_ambiguous("", ""), task)
    tr.act(_r21_ambiguous("5", ""), task)
    tr.act(_r21_ambiguous("5", "Ready"), task)  # one click on an ambiguous Save
    state = tr.get_state("r", name)
    assert {w.commit_index for w in tr._v3.unseen_writes(state)} == {1}
    tr.act(_r21_ambiguous("5", "Ready", reopened=True), task)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)


def _r22_dose_forms(a: str, b: str, form_b: str = "B", **flags: Any) -> Any:
    """Form A's and form B's Dose, their Save buttons at one selector."""
    dom = [
        _input("#a", "Dose", a, form="A", **flags),
        {"selector": "Save", "tag": "button", "text": "Save", "form": "A"},
        _input("#b", "Dose", b, form="B", **flags),
        {"selector": "Save", "tag": "button", "text": "Save", "form": form_b},
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    return {"url": "https://app.test", "raw_observation": raw}


def test_r22_an_ambiguous_write_never_scopes_its_obligation() -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "5"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r22-ambiguous-scope"
    task = {**_task(name), "instruction": _R20_DOSE}
    tr.act(_r22_dose_forms("", ""), task)
    tr.act(_r22_dose_forms("5", ""), task)  # an ambiguous save
    state = tr.get_state("r", name)
    assert [w.ambiguous for w in _r8_writes(tr, name)] == [True]
    tr.act(_r22_dose_forms("5", "50", reopened=True), task)
    assert tr._v3.has_contradicted_obligation(state)


def test_r22_a_save_button_with_no_form_beside_one_with_a_form_is_ambiguous() -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "5"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r22-formless-button"
    task = {**_task(name), "instruction": _R20_DOSE}
    tr.act(_r22_dose_forms("", "", form_b=""), task)
    tr.act(_r22_dose_forms("5", "", form_b=""), task)  # save
    assert [w.ambiguous for w in _r8_writes(tr, name)] == [True]
    tr.act(_r22_dose_forms("5", "", form_b="", reopened=True), task)
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r22_a_shorter_saved_label_owns_the_records_longer_text_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _text_read_again

    saved = [
        SavedWrite(
            field_key="input|status", value="Ready", commit_index=1, container="A"
        ),  # fmt: skip
    ]
    assert not _text_read_again("order status", saved, {("order status", "B")})
    assert _text_read_again("order status", saved, {("order status", "A")})


def test_r22_a_plan_name_never_names_another_forms_selector() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    plan = _r13_plan(_r13_field("notes", "Dose", "", "5"))
    fill = {"type": "fill", "target_name": "notes", "text": "Late"}
    tr = SimplexTransducer(
        _Agent([plan, save_a, fill, save_b]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r22-plan-labels-form"
    for obs in (
        _r20_notes("A", ""),
        _r20_notes("A", "", "5"),  # save form A
        _r20_notes("B", ""),
        _r20_notes("B", "Comment", "Late"),  # save form B
    ):
        tr.act(obs, _task(name))
    writes = [(w.field_key, w.container, w.in_form) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "A", True), ("input|comment", "B", True)]


def test_r22_a_label_targeted_fill_keeps_its_siblings_exact_case() -> None:
    fill = {"type": "fill", "target_name": ".input", "label": "Weight (Mg)",
            "text": "5"}  # fmt: skip
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r22-case-siblings"

    def screen(big: str, small: str, reopened: bool = False) -> Any:
        return _screen(
            _input(".input", "Weight (Mg)", big, form="A", reopened=reopened),
            _input(".input", "Weight (mg)", small, form="A", reopened=reopened),
        )

    tr.act(screen("", ""), _task(name))
    tr.act(screen("5", ""), _task(name))  # save
    assert [w.label for w in _r8_writes(tr, name)] == ["Weight (Mg)"]


def test_r22_an_ordinary_fill_keeps_a_plan_drafts_label() -> None:
    plan = _r13_plan(_r13_field("#w", "Weight (Mg)", "", "5"))
    fill = {"type": "fill", "target_name": "#w", "text": "5"}
    tr = SimplexTransducer(
        _Agent([plan, fill, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r22-plan-label-kept"
    tr.act(_screen(_input("#w")), _task(name))
    tr.act(_screen(_input("#w", "", "5")), _task(name))
    tr.act(_screen(_input("#w", "", "5")), _task(name))  # save
    (w,) = _r8_writes(tr, name)
    assert (w.named, w.label) == (True, "Weight (Mg)")
    tr.act(_screen(_input("#w", "Weight (mg)", "5", reopened=True)), _task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def test_r22_a_values_unit_case_is_kept_in_text_and_compact() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _read_back_in,
        _values_equal_or_same_date,
    )

    w = SavedWrite(field_key="input|dose", value="123 Mg", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\nDose: 123 mg")
    assert _read_back_in(w, "Name: Delta Co\nDose: 123 Mg")
    for want, seen in (("5Mg", "5mg"), ("5mL", "5ML"), ("5mm", "5Mm")):
        assert not _values_equal_or_same_date(want, seen), (want, seen)
        assert _values_equal_or_same_date(want, want)
    tr = SimplexTransducer(
        _Agent([_fill("#d", "123 Mg"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r22-text-unit"
    task = _r18_task(name)
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "123 Mg")), task)  # save
    tr.act(_screen(text="Name: Delta Co\nDose: 123 Mg"), task)
    assert [w.contradicted for w in _r8_writes(tr, name)] == [False]


def test_r22_vault_redaction_is_idempotent() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"demo-code": "S3CRETX", "other": "code"})
    once = vault.redact("form-S3CRETX")
    assert once == "form-vault://demo-code"
    assert vault.redact(once) == once
    assert vault.redact({"f": [once]}) == {"f": [once]}


def test_r22_self_overlapping_secrets_leave_nothing_behind() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"sample": "aba"})
    assert vault.redact("ababa") == "vault://sample"
    assert vault.redact("ABABA x") == "vault://sample x"


def test_r22_a_formless_save_finds_its_drafts_moved_control_first() -> None:
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    plan = _r13_plan(_r13_field("#old", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r22-relabel-own-form"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    saving = [
        _input("#old", "Search", id="d", form="B"),
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.selector, w.container) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", "A")]


def test_r22_a_compact_label_may_take_a_number() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    w = SavedWrite(field_key="input|notes", value="123456", commit_index=1)
    assert _read_back_in(w, "Name: Delta Co\nPrevious Notes: Old\nDescription:123456")
    assert _field_entries("Dose: 5; Order 2:12345", "dose") == [("Dose", "5")]
    # A time is still never a label.
    assert _field_entries("Notes: Ships Monday, call at 10:30", "notes") == [
        ("Notes", "Ships Monday, call at 10:30")
    ]
    assert _field_entries("Dose 24:7 Services", "dose") == [("Dose", "24:7 Services")]


def test_r22_a_compact_label_may_open_with_a_note() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    assert _field_entries("Order (local):12345", "order") == []
    assert _field_entries("Dose 50 (note: provisional)", "dose") == [
        ("Dose", "50 (note: provisional)")
    ]


def test_r22_a_submit_selector_narrows_a_shared_dom_id() -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ep = V3EpisodeState()
    controls = [("", "save", "#saveA", "A"), ("", "save", "#saveB", "B")]
    ep.screen_ids = TransducerV3Hooks._screen_index(controls, 1)
    ep.screen_selectors = TransducerV3Hooks._screen_index(controls, 2)
    click = {"type": "click", "target_name": "#saveA", "dom_id": "save"}
    assert TransducerV3Hooks._submit_forms(ep, click) == {"A"}
    shared = {"type": "click", "target_name": "", "dom_id": "save"}
    assert TransducerV3Hooks._submit_forms(ep, shared) == {"A", "B"}


def test_r22_a_unit_case_correction_is_no_duplicate() -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5 Mg"), _commit(), _fill("#d", "5 mg"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r22-unit-duplicate"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5 Mg")), task)  # save 1
    tr.act(_screen(_input("#d", "Dose", "5 Mg")), task)
    state = tr.get_state("r", name)
    obs = _screen(_input("#d", "Dose", "5 mg"))
    assert tr._v3.duplicate_of(state, task, _commit(), obs) is None


def test_r22_a_seen_label_survives_a_cold_restart(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r22-seen-restart"
    task = _r18_task(name)
    first = SimplexTransducer(
        _Agent([_fill("notes", "Ready"), _commit()]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_screen(_input("notes", "Notes")), task)
    first.act(_screen(_input("notes", "Notes", "Ready")), task)  # save
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_screen(_input("notes", "", "Ready", reopened=True)), task)
    assert [w.confirmed for w in _r8_writes(second, name)] == [False]


# -- save-screen labels, schemes, bare ambiguous saves, owners, units, vault (Codex R23) --


def _r23_plan_notes(save_label: str) -> tuple[SimplexTransducer, str]:
    """A plan names an unlabelled ``notes`` control ``Notes``; the save
    screen shows it with ``save_label``."""
    plan = _r13_plan(_r13_field("notes", "Notes", "", "Ready"))
    tr = SimplexTransducer(
        _Agent([plan, _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = f"r23-save-label-{save_label or 'none'}"
    task = _r18_task(name)
    tr.act(_screen(_input("notes")), task)
    tr.act(_screen(_input("notes", save_label, "Ready")), task)  # save
    return tr, name


def test_r23_a_label_first_shown_on_the_save_screen_is_seen() -> None:
    tr, name = _r23_plan_notes("Notes")
    assert [(w.named, w.seen) for w in _r8_writes(tr, name)] == [(True, True)]
    tr.act(_screen(_input("notes", "", "Ready", reopened=True)), _r18_task(name))
    assert [w.confirmed for w in _r8_writes(tr, name)] == [False]


def _r23_restart(tmp_path: Path, save_label: str, legacy: bool) -> list[bool]:
    """Save a plan's ``Notes`` (shown with ``save_label`` on the save
    screen), restart from the WAL (with its ``seen`` keys dropped, as an
    R22 WAL logged none for an unseen label, when ``legacy``), and reopen
    the control with no label."""
    import json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    name = "r23-seen-restart"
    task = _r18_task(name)
    plan = _r13_plan(_r13_field("notes", "Notes", "", "Ready"))
    first = SimplexTransducer(
        _Agent([plan, _commit()]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    first.act(_screen(_input("notes")), task)
    first.act(_screen(_input("notes", save_label, "Ready")), task)  # save
    if legacy:
        rows = [json.loads(line) for line in wal.read_text().splitlines() if line]
        for row in rows:
            for fw in (row.get("action_summary") or {}).get("field_writes") or []:
                fw.pop("seen", None)
        wal.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    second = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(wal),
    )
    second.act(_screen(_input("notes", "", "Ready", reopened=True)), task)
    return [w.confirmed for w in _r8_writes(second, name)]


def test_r23_a_legacy_named_label_restores_as_seen(tmp_path: Path) -> None:
    assert _r23_restart(tmp_path, "", legacy=True) == [False]


def test_r23_an_unseen_plan_label_stays_unseen_across_a_restart(
    tmp_path: Path,
) -> None:
    tr, name = _r23_plan_notes("")
    assert [w.seen for w in _r8_writes(tr, name)] == [False]
    tr.act(_screen(_input("notes", "", "Ready", reopened=True)), _r18_task(name))
    live = [w.confirmed for w in _r8_writes(tr, name)]
    assert _r23_restart(tmp_path, "", legacy=False) == live


def test_r23_a_uri_scheme_is_a_value_in_any_case() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    for shown in ("SMS:5550101", "Sms:5550101", "SIP:desk@example.test", "TEL:555"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    w = SavedWrite(field_key="input|contact", value="sms:5550100", commit_index=1)
    assert not _read_back_in(
        w, "Name: Delta Co\nContact SMS:5550101\nOther: sms:5550100"
    )


def test_r23_a_bare_ambiguous_save_never_verifies() -> None:
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([save, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nNotes: Ready"),
    )
    name = "r23-bare-ambiguous"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    tr.act(_r21_ambiguous("5", "Ready"), task)  # a Save two forms share, no draft
    state = tr.get_state("r", name)
    assert _r8_writes(tr, name) == []
    tr.act(_r21_ambiguous("5", "Ready", reopened=True), task)
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)


def test_r23_a_bare_ambiguous_save_survives_a_restart_until_a_clear_save(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    name = "r23-bare-ambiguous-wal"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    save = {"type": "click", "target_name": "Save", "is_commit": True}

    def run(wal: Path, actions: list[Any], *screens: Any) -> int:
        tr = SimplexTransducer(
            _Agent(actions), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
        )
        for obs in screens:
            tr.act(obs, task)
        state = tr.get_state("r", name)
        bare = tr._v3.ambiguous_save(state)
        assert {w.commit_index for w in tr._v3.unseen_writes(state)} == (
            {bare} if bare else set()
        )
        return bare

    wal = tmp_path / "wal.jsonl"
    assert run(wal, [save], _r21_ambiguous("5", "Ready")) == 1
    assert run(wal, [{"type": "click"}], _r14_blank()) == 1  # after a restart
    clear = tmp_path / "clear.jsonl"
    fill = {"type": "fill", "target_name": "#d", "text": "5"}

    def one_form(dose: str) -> Any:
        # A Save in no form names none (Codex R27): this one is form A's.
        obs = _screen(_input("#d", "Dose", dose, form="A"))
        obs["raw_observation"]["dom_elements"][-1]["form"] = "A"
        return obs

    screens = (
        _r21_ambiguous("5", "Ready"),
        one_form(""),
        one_form("5"),  # one form's own Save
    )
    assert run(clear, [save, fill, _commit()], *screens) == 0
    assert run(clear, [{"type": "click"}], _r14_blank()) == 0  # after a restart


def test_r23_another_obligations_exact_write_never_owns_a_longer_text_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _text_read_again

    saved = [
        SavedWrite(
            field_key="input|status", value="Ready", commit_index=1, container="A"
        ),
        SavedWrite(
            field_key="input|order", value="12345", commit_index=2, container="B"
        ),
    ]  # fmt: skip
    controls = {("order status", "B")}
    assert _text_read_again("order status", saved, controls)  # no obligations known
    assert not _text_read_again("order status", saved, controls, {"order"})
    assert _text_read_again("order status", saved, {("order status", "A")}, {"order"})


def test_r23_a_form_b_reopen_never_clears_form_as_text_contradiction() -> None:
    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    fill_s = {"type": "fill", "target_name": "#s", "text": "Ready"}
    fill_o = {"type": "fill", "target_name": "#o", "text": "12345"}
    tr = SimplexTransducer(
        _Agent([fill_s, save_a, fill_o, save_b, {"type": "click"}, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=_R15_CONFIG,
    )
    name = "r23-exact-owner"
    task = {
        **_task(name),
        "instruction": "Open the record named 'Delta Co' and set Order Status to "
        "'Ready' and Order to '12345'. Save it.",
    }

    def screen(status: str, order: str, text: str = "Name: Delta Co", **kw: Any) -> Any:
        dom = [
            _input("#s", "Status", status, form="A", **kw),
            {"selector": "SaveA", "tag": "button", "text": "Save", "form": "A"},
            _input("#o", "Order", order, form="B", **kw),
            {"selector": "SaveB", "tag": "button", "text": "Save", "form": "B"},
        ]
        raw = {"dom_elements": dom, "readback_text": text}
        return {"url": "https://app.test", "raw_observation": raw}

    tr.act(screen("", ""), task)
    tr.act(screen("Ready", ""), task)  # save form A
    tr.act(screen("Ready", ""), task)
    tr.act(screen("Ready", "12345"), task)  # save form B
    state = tr.get_state("r", name)
    tr.act(screen("Ready", "12345", "Name: Delta Co\nOrder Status: Cancelled"), task)
    assert tr._v3.has_contradiction(state)
    only_b = [
        _input("#os", "Order Status", "Ready", form="B", reopened=True),
        {"selector": "SaveB", "tag": "button", "text": "Save", "form": "B"},
    ]
    raw = {"dom_elements": only_b, "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)
    assert tr._v3.has_contradiction(state)


def test_r23_a_plan_name_at_a_shared_selector_stays_in_its_own_form() -> None:
    from openadapt.transducer_v3_runtime import _in_form

    save_a = {"type": "click", "target_name": "SaveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "SaveB", "is_commit": True}
    plan = _r13_plan(_r13_field("notes", "Dose", "", "5"))
    fill = {"type": "fill", "target_name": "notes", "dom_id": "nb", "text": "Late"}
    tr = SimplexTransducer(
        _Agent([plan, save_a, fill, save_b]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r23-plan-labels-shared"

    def screen(a: str, b: str) -> Any:
        dom = [
            _input("notes", "Dose", a, form="A"),
            {"selector": "SaveA", "tag": "button", "text": "Save", "form": "A"},
            _input("notes", "", b, id="nb", form="B"),
            {"selector": "SaveB", "tag": "button", "text": "Save", "form": "B"},
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr.act(screen("", ""), _task(name))
    labels = tr._v3.ep(tr.get_state("r", name)).plan_labels
    assert "notes" not in labels and labels.get(_in_form("A", "notes")) == "dose"
    for obs in (screen("5", ""), screen("5", ""), screen("5", "Late")):
        tr.act(obs, _task(name))
    keys = {w.container: w.field_key for w in _r8_writes(tr, name)}
    assert keys["A"] == "input|dose" and keys["B"] != "input|dose"


def _r23_siblings(big: str, small: str, reopened: bool = False) -> Any:
    return _screen(
        _input(".input", "Weight (Mg)", big, form="A", reopened=reopened),
        _input(".input", "Weight (mg)", small, form="A", reopened=reopened),
    )


def test_r23_two_case_siblings_each_keep_their_own_draft() -> None:
    fill_big = {"type": "fill", "target_name": ".input", "label": "Weight (Mg)",
                "text": "5"}  # fmt: skip
    fill_small = {"type": "fill", "target_name": ".input", "label": "Weight (mg)",
                  "text": "7"}  # fmt: skip
    tr = SimplexTransducer(
        _Agent([fill_big, fill_small, _commit(), {**fill_big, "text": "6"}, _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r23-case-sibling-drafts"
    tr.act(_r23_siblings("", ""), _task(name))
    tr.act(_r23_siblings("5", ""), _task(name))
    tr.act(_r23_siblings("5", "7"), _task(name))  # save
    writes = sorted((w.label, w.value) for w in _r8_writes(tr, name))
    assert writes == [("Weight (Mg)", "5"), ("Weight (mg)", "7")]
    # Saving one sibling again replaces its own value, never its twin's.
    tr.act(_r23_siblings("5", "7"), _task(name))
    tr.act(_r23_siblings("6", "7"), _task(name))  # save
    writes = sorted((w.label, w.value, w.superseded) for w in _r8_writes(tr, name))
    assert writes == [
        ("Weight (Mg)", "5", True),
        ("Weight (Mg)", "6", False),
        ("Weight (mg)", "7", False),
    ]


def test_r23_a_reopened_case_sibling_never_contradicts_its_twin() -> None:
    fill = {"type": "fill", "target_name": ".input", "label": "Weight (Mg)",
            "text": "5"}  # fmt: skip
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r23-case-sibling-reopen"
    tr.act(_r23_siblings("", ""), _task(name))
    tr.act(_r23_siblings("5", ""), _task(name))  # save
    tr.act(_r23_siblings("5", "7", reopened=True), _task(name))
    assert [(w.contradicted, w.confirmed) for w in _r8_writes(tr, name)] == [
        (False, True)
    ]
    # Reopened alone, the other unit's control still stands against it.
    alone = _screen(_input(".input", "Weight (mg)", "5", form="A", reopened=True))
    tr.act(alone, _task(name))
    assert [w.contradicted for w in _r8_writes(tr, name)] == [True]


def test_r23_a_whole_page_value_keeps_its_units_case() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|dose", value="123 Mg", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\n123 mg")
    assert not _read_back_in(w, "Name: Delta Co\n123mg")
    assert _read_back_in(w, "Name: Delta Co\n123 Mg")
    assert _read_back_in(w, "Name: Delta Co\n123Mg")
    w = SavedWrite(field_key="input|volume", value="12.5 mL", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\n12.5 ML")


def test_r23_a_secret_reaching_past_a_handle_leaves_nothing_behind() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"k": "kXYZ9"})
    out = vault.redact("vault://kXYZ9 end")
    assert "XYZ9" not in out and out.startswith("vault://k") and out.endswith(" end")
    assert vault.redact(out) == out
    vault = OpaqueCredentialVault({"demo-code": "S3CRETX", "other": "code"})
    assert vault.redact("form-vault://demo-code") == "form-vault://demo-code"


def test_r23_a_draft_finds_its_own_forms_relabelled_control_before_a_formless_one() -> (
    None
):
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    plan = _r13_plan(_r13_field("#old", "Dose", "d", "5"))
    tr = SimplexTransducer(
        _Agent([plan, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r23-own-form-before-formless"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    saving = [
        _input("#old", "Dose", id="d"),
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.selector, w.container) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", "A")]


def test_r23_an_absent_selector_never_narrows_a_shared_dom_id() -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ep = V3EpisodeState()
    controls = [("", "save", "#saveA", "A"), ("", "save", "", "B")]
    ep.screen_ids = TransducerV3Hooks._screen_index(controls, 1)
    ep.screen_selectors = TransducerV3Hooks._screen_index(controls, 2)
    click = {"type": "click", "target_name": "", "dom_id": "save"}
    assert TransducerV3Hooks._submit_forms(ep, click) == {"A", "B"}


@pytest.mark.parametrize("plan", [False, True])
def test_r23_a_unit_case_correction_is_never_a_latched_resubmit(plan: bool) -> None:
    def fill(value: str) -> dict[str, Any]:
        if plan:
            return _r13_plan(_r13_field("#d", "Dose", "", value))
        return {"type": "fill", "target_name": "#d", "text": value}

    tr = SimplexTransducer(
        _Agent([fill("5 Mg"), _commit(), fill("5 mg"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r23-latch-unit-{plan}"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5 Mg")), task)  # save 1
    tr.act(_screen(_input("#d", "Dose", "5 Mg"), text="Name: Delta Co\nSaved"), task)
    out = tr.act(_screen(_input("#d", "Dose", "5 mg")), task)  # save 2
    assert "FORM_ALREADY_SUBMITTED" not in repr(out)
    assert out.get("is_commit") is True or _get_commit(out)


def _get_commit(action: Any) -> bool:
    raw = action.get("raw_action") if isinstance(action, dict) else None
    return isinstance(raw, dict) and raw.get("is_commit") is True


def _r23_repeat(value: str, instruction: str) -> bool:
    tr = SimplexTransducer(
        _Agent([_fill("#d", value), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r23-repeat-{value}"
    task = {**_task(name), "instruction": instruction}
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", value)), task)  # save 1
    state = tr.get_state("r", name)
    obs = _screen(_input("#d", "Dose", value))
    return tr._v3.repeat_allowed(state, task, _fill("#d", value), obs)


def test_r23_a_repeat_counts_only_its_units_own_case() -> None:
    assert not _r23_repeat("123 Mg", "Save Dose 123 Mg and then Dose 123 mg.")
    assert _r23_repeat("123 Mg", "Save Dose 123 Mg and then Dose 123 Mg again.")


def test_r23_a_repeat_counts_a_compact_unit() -> None:
    assert _r23_repeat("12345 Mg", "Save Dose 12345Mg, then save Dose 12345Mg again.")
    assert _r23_repeat("12345Mg", "Save Dose 12345 Mg, then save Dose 12345Mg again.")


def test_r23_a_lowercase_compact_label_after_a_semicolon_is_a_field() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    assert _field_entries("Dose: 5; status:Cancelled", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; status:Cancelled", "status") == [
        ("status", "Cancelled")
    ]
    for text in (
        "Notes: Ships Monday; contact mailto:team@example.test",
        "Notes: Ships Monday; sms:5550101",
        "Notes: Ships Monday; call at 10:30",
        "Notes: Ships Monday; see https://x.test",
    ):
        assert _field_entries(text, "notes") == [("Notes", text.split(": ", 1)[1])]


# -- form-only ambiguity clear, sibling keys, URI/quantity bounds, vault (Codex R24) --


def test_r24_a_file_write_never_clears_an_ambiguous_save(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    save = {"type": "click", "target_name": "Save", "is_commit": True}
    write = {"type": "write_file", "is_commit": True,
             "raw_action": {"path": "notes.txt", "content": "x", "is_commit": True}}  # fmt: skip
    name = "r24-file-write-after-ambiguous"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([save, write, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nNotes: Ready"),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r21_ambiguous("5", "Ready"), task)  # a Save two forms share
    tr.act(_r14_blank(), task)  # an unrelated file write
    state = tr.get_state("r", name)
    assert state.next_commit_index > 2
    assert tr._v3.ambiguous_save(state) == 1
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)
    again = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    again.act(_r14_blank(), task)
    assert again._v3.ambiguous_save(again.get_state("r", name)) == 1


def test_r24_a_draft_in_a_case_sibling_never_hides_a_contradiction() -> None:
    fill_big = {"type": "fill", "target_name": ".input", "label": "Weight (Mg)",
                "text": "5"}  # fmt: skip
    fill_small = {"type": "fill", "target_name": ".input", "label": "Weight (mg)",
                  "text": "7"}  # fmt: skip
    tr = SimplexTransducer(
        _Agent([fill_big, _commit(), fill_small, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-case-sibling-draft"
    tr.act(_r23_siblings("", ""), _task(name))
    tr.act(_r23_siblings("5", ""), _task(name))  # save Weight (Mg)
    tr.act(_r23_siblings("5", ""), _task(name))  # draft 7 in Weight (mg)
    state = tr.get_state("r", name)
    assert any(d[0] == "input|weight (mg)" for d in tr._v3.ep(state).drafts)
    tr.act(_r23_siblings("99", "7", reopened=True), _task(name))
    assert [w.contradicted for w in _r8_writes(tr, name)] == [True]
    assert tr._v3.has_contradiction(state)


def test_r24_any_uri_scheme_is_a_value() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    for shown in ("XMPP:beta", "xmpp:beta", "Matrix:room", "SMS:5550101"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    text = "Notes: Ships Monday; contact xmpp:room"
    assert _field_entries(text, "notes") == [
        ("Notes", "Ships Monday; contact xmpp:room")
    ]
    text = "Notes: Ships Monday; contact XMPP:room"
    assert _field_entries(text, "notes") == [
        ("Notes", "Ships Monday; contact XMPP:room")
    ]
    # A label still ends the value before it.
    assert _field_entries("Order ID:12345", "order") == []
    assert _field_entries("Dose: 5; Order 2:12345", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; order 2:12345", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; order 12:345", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; Order ID (local):1", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; status:Cancelled", "dose") == [("Dose", "5")]


def test_r24_a_whole_page_quantity_ends_at_its_unit() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|dose", value="123 Mg", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\n123Mg/kg")
    assert not _read_back_in(w, "Name: Delta Co\n123 Mg/kg")
    assert not _read_back_in(w, "Name: Delta Co\n-123 Mg")
    assert not _read_back_in(w, "Name: Delta Co\n+123 Mg")
    assert not _read_back_in(w, "Name: Delta Co\n1/123 Mg")
    assert _read_back_in(w, "Name: Delta Co\n123 Mg.")
    assert _read_back_in(w, "Name: Delta Co\n(123Mg)")


def test_r24_a_repeat_never_counts_a_compound_or_signed_quantity() -> None:
    assert not _r23_repeat("12345 Mg", "Save Dose 12345Mg, then save Dose 12345Mg/kg.")
    assert not _r23_repeat("12345 Mg", "Save Dose 12345 Mg, then save Dose -12345 Mg.")
    assert _r23_repeat("12345 Mg", "Save Dose 12345 Mg, then Dose 12345 Mg again.")


def test_r24_a_plan_name_equal_to_a_shared_selector_finds_its_labelled_form() -> None:
    from openadapt.transducer_v3_runtime import _in_form

    plan = _r13_plan(_r13_field("notes", "Notes", "", "Ready"))
    tr = SimplexTransducer(
        _Agent([plan]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-plan-label-equal-selector"
    dom = [
        _input("notes", "", form="B"),
        _input("notes", "Notes", form="A"),
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    ep = tr._v3.ep(tr.get_state("r", name))
    assert "notes" not in ep.plan_labels
    assert ep.plan_labels.get(_in_form("A", "notes")) == "notes"
    assert [d[3] for d in ep.drafts] == ["A"]


def test_r24_an_ordinary_fill_finds_its_own_forms_moved_control_by_id() -> None:
    fill = {"type": "fill", "target_name": "#old", "text": "5"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-ordinary-known-form-moved"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    saving = [
        _input("#old", "Dose", id="d"),
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.selector, w.container) for w in _r8_writes(tr, name)]
    assert writes == [("input|dose", "#new", "A")]


def test_r24_an_explicit_selector_narrows_a_shared_dom_id_first() -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ep = V3EpisodeState()
    controls = [("", "save", "Save", "A"), ("", "save", "#saveB", "B")]
    ep.screen_ids = TransducerV3Hooks._screen_index(controls, 1)
    ep.screen_selectors = TransducerV3Hooks._screen_index(controls, 2)
    click = {"type": "click", "target_name": "Save", "selector": "#saveB",
             "dom_id": "save"}  # fmt: skip
    assert TransducerV3Hooks._submit_forms(ep, click) == {"B"}
    wrapped = {"type": "click", "target_name": "Save",
               "raw_action": {"selector": "#saveB", "dom_id": "save"}}  # fmt: skip
    assert TransducerV3Hooks._submit_forms(ep, wrapped) == {"B"}
    by_name = {"type": "click", "target_name": "Save", "dom_id": "save"}
    assert TransducerV3Hooks._submit_forms(ep, by_name) == {"A"}


def test_r24_vault_redaction_is_a_fixed_point() -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault

    vault = OpaqueCredentialVault({"key": "SYNTH111", "other": "keyZZ"})
    once = vault.redact("SYNTH111ZZ")
    assert "keyZZ" not in once.replace("vault://", "\x00")
    assert vault.redact(once) == once
    assert once == "vault://keyvault://other"
    nested = vault.redact({"a": ["x SYNTH111ZZ y"]})
    assert nested == {"a": ["x vault://keyvault://other y"]}


def test_r24_every_new_wal_write_logs_seen(tmp_path: Path) -> None:
    import json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([_fill("#n", "Ready"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    name = "r24-wal-seen"
    tr.act(_screen(_input("#n")), _task(name))
    tr.act(_screen(_input("#n", "", "Ready")), _task(name))  # save
    rows = [json.loads(line) for line in wal.read_text().splitlines() if line]
    fws = [
        fw
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
    ]
    assert fws and all(fw["seen"] is False for fw in fws)
    assert all(fw["named"] is False and fw["label"] == "" for fw in fws)


def test_r24_an_unambiguous_retry_clears_a_logged_ambiguous_save(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = WriteAheadSagaLog(tmp_path / "wal.jsonl")
    wal.record_intent("r", "t", 1, {"ambiguous_save": True}, idempotency_key="k")
    rec = wal.record_pending_effect("r", "t", 1, {"ambiguous_save": False})
    assert rec.action_summary["ambiguous_save"] is False
    name = "r24-wal-ambiguous-flag"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    fill = {"type": "fill", "target_name": "#d", "text": "5"}
    tr = SimplexTransducer(
        _Agent([fill, _commit()]),
        config=_R15_CONFIG,
        wal=WriteAheadSagaLog(tmp_path / "clear.jsonl"),
    )
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "5")), task)  # one form's own Save
    rows = (tmp_path / "clear.jsonl").read_text().splitlines()
    import json

    assert json.loads(rows[-1])["action_summary"]["ambiguous_save"] is False


def _r24_weights(big: str, small: str, ids: tuple[str, str] = ("", "")) -> Any:
    return _screen(
        _input(".input", "Weight (Mg)", big, form="A", id=ids[0]),
        _input(".input", "Weight (mg)", small, form="A", id=ids[1]),
    )


def _r24_sibling_fills(big: str, small: str) -> list[dict[str, Any]]:
    return [
        {"type": "fill", "target_name": ".input", "label": "Weight (Mg)", "text": big},
        {"type": "fill", "target_name": ".input", "label": "Weight (mg)",
         "text": small},
    ]  # fmt: skip


def test_r24_swapped_case_sibling_values_are_no_duplicate() -> None:
    tr = SimplexTransducer(
        _Agent(
            [
                *_r24_sibling_fills("5", "7"),
                _commit(),
                *_r24_sibling_fills("7", "5"),
                _commit(),
            ]
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-swapped-siblings"
    task = _task(name)
    tr.act(_r24_weights("", ""), task)
    tr.act(_r24_weights("5", ""), task)
    tr.act(_r24_weights("5", "7"), task)  # save 1
    tr.act(_r24_weights("5", "7"), task)
    tr.act(_r24_weights("7", "7"), task)
    state = tr.get_state("r", name)
    obs = _r24_weights("7", "5")
    assert tr._v3.duplicate_of(state, task, _commit(), obs) is None


def test_r24_case_siblings_each_take_their_own_save_dom_id() -> None:
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-sibling-save-ids"
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7", ids=("wbig", "wsmall")), _task(name))  # save
    got = sorted((w.label, w.dom_id) for w in _r8_writes(tr, name))
    assert got == [("Weight (Mg)", "wbig"), ("Weight (mg)", "wsmall")]


def test_r24_reopening_one_case_sibling_never_contradicts_its_twin() -> None:
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r24-sibling-partial-reopen"
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    alone = _screen(_input(".input", "Weight (Mg)", "5", form="A", reopened=True))
    tr.act(alone, _task(name))
    got = sorted((w.label, w.contradicted, w.confirmed) for w in _r8_writes(tr, name))
    assert got == [("Weight (Mg)", False, True), ("Weight (mg)", False, False)]


@pytest.mark.parametrize(
    ("first", "second", "wrapped"),
    [
        ("5 Mg", "5 mg", False),
        ("5 Mg", "5 mg", True),
        ("5 mg/dL", "5 mg/dl", True),
        ("5 mg/dL", "5 mg/dl", False),
    ],
)
def test_r24_a_unit_change_is_never_a_latched_resubmit(
    first: str, second: str, wrapped: bool
) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def plan(value: str) -> dict[str, Any]:
        fields = [{"selector": "#d", "value": value}]
        if wrapped:
            return {
                "type": "fill_form",
                "raw_action": {"form_plan": {"fields": fields}},
            }
        return {"type": "fill_form", "form_plan": {"fields": fields}}

    assert first in submit_text(plan(first))
    latch = FormCommitLatch()
    latch.latch_now("k", submit_text(plan(first)), step_index=1, commit_index=1)
    assert latch.match("k", submit_text(plan(second))) is None
    notes = " ".join(f"word{i}" for i in range(60))
    latch.latch_now("n", f"{notes} {first}", step_index=1, commit_index=1)
    assert latch.match("n", f"{notes} {second}") is None
    assert latch.match("n", f"{notes} {first}") is not None


def test_r24_a_click_with_scalar_fields_never_raises() -> None:
    from openadapt.transducer_fact_ledger import submit_text

    click = {"type": "click", "target_name": "Save", "raw_action": {"fields": 3}}
    assert submit_text(click) == ""
    assert submit_text({"type": "click", "raw_action": {"fields": ["a", 3]}}) == ""
    assert submit_text({"type": "fill_form", "form_plan": 3}) == ""


# -- form-save clear, vault bound, URI rule, signs, label/selector/id, siblings (Codex R25) --


@pytest.mark.parametrize("kind", ["archive", "api_call"])
def test_r25_only_a_form_save_clears_an_ambiguous_save(
    tmp_path: Path, kind: str
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    save = {"type": "click", "target_name": "Save", "is_commit": True}
    other = (
        {"type": "click", "target_name": "Archive", "is_commit": True}
        if kind == "archive"
        else {"type": "api_call", "raw_action": {"is_commit": True}}
    )
    name = f"r25-{kind}-after-ambiguous"
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([save, other, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 5\nNotes: Ready"),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r21_ambiguous("5", "Ready"), task)  # a Save two forms share
    tr.act(_r14_blank(), task)  # an unrelated commit, no form's own Save
    state = tr.get_state("r", name)
    assert state.next_commit_index > 2
    assert tr._v3.ambiguous_save(state) == 1
    for _ in range(3):
        tr.act(_r14_blank(), task)
    assert "VERIFIED" not in _outcomes(state)
    again = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    again.act(_r14_blank(), task)
    assert again._v3.ambiguous_save(again.get_state("r", name)) == 1


@pytest.mark.parametrize(
    ("secrets", "form"),
    [
        ({"key": "SYNTH111", "other": "keyZZ"}, "SYNTH111ZZ"),
        ({"a": "aZ"}, "aZZZZZZZZZZ"),
    ],
)
def test_r25_vault_redaction_converges_on_any_repeated_boundary(
    tmp_path: Path, secrets: dict[str, str], form: str
) -> None:
    from openadapt.simplex_transducer import OpaqueCredentialVault, WriteAheadSagaLog

    vault = OpaqueCredentialVault(secrets)
    once = vault.redact(form)
    assert vault.redact(once) == once

    def leaks(text: str) -> bool:
        bare = text.replace("vault://", "\x00").lower()
        return any(s.lower() in bare for s in secrets.values())

    assert not leaks(once)
    wal = tmp_path / "wal.jsonl"
    name = f"r25-vault-{len(form)}"
    tr = SimplexTransducer(
        _Agent([_fill("#d", "5"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
        vault=vault,
    )
    tr.act(_screen(_input("#d", "Dose", form=form)), _task(name))
    tr.act(_screen(_input("#d", "Dose", "5", form=form)), _task(name))  # save
    live = [w.container for w in _r8_writes(tr, name)]
    assert live == [once]
    assert not leaks(wal.read_text())
    again = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
        vault=vault,
    )
    again.act(_screen(_input("#d", "Dose", "5", form=form)), _task(name))
    assert [w.container for w in _r8_writes(again, name)] == [once]


def test_r25_one_uri_rule_tells_a_value_from_a_label() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    for shown in ("XMPP:12345", "XMPP:beta", "xmpp:12345", "SMS:5550101"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    w = SavedWrite(field_key="input|contact", value="XMPP:12300", commit_index=1)
    assert not _read_back_in(w, "Contact XMPP:12345\nOther: XMPP:12300")
    for text in (
        "Notes: Ships Monday; Contact XMPP:room",
        "Notes: Ships Monday; contact xmpp:room",
    ):
        assert _field_entries(text, "notes") == [("Notes", text.split(": ", 1)[1])]
    assert _field_entries("Order Status:Cancelled", "order") == []
    assert _field_entries("Order Status:Cancelled", "order status") == [
        ("Order Status", "Cancelled")
    ]
    assert _field_entries("Dose: 5; order status:Cancelled", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; order status:Cancelled", "order status") == [
        ("order status", "Cancelled")
    ]
    for value in ("12345", "Pending"):
        assert _field_entries(f"Order ID:{value}", "order") == []
        assert _field_entries(f"Order ID:{value}", "order id") == [("Order ID", value)]
    assert _field_entries("Dose: 5; status:Cancelled", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; Order 2:12345", "dose") == [("Dose", "5")]


def test_r25_a_quantity_never_follows_a_thousands_comma_or_unicode_sign() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|dose", value="123 Mg", commit_index=1)
    for shown in (
        "1,123 Mg", "−123 Mg", "–123 Mg", "—123 Mg", "±123 Mg",
        "-123 Mg", "1/123 Mg", "123Mg/kg",
    ):  # fmt: skip
        assert not _read_back_in(w, f"Name: Delta Co\n{shown}"), shown
    assert _read_back_in(w, "Name: Delta Co\n123 Mg")
    for shown in ("1,12345 Mg", "−12345 Mg"):
        assert not _r23_repeat(
            "12345 Mg", f"Save Dose 12345 Mg, then save Dose {shown}."
        ), shown


def test_r25_a_visible_label_beats_an_html_name_equal_to_the_selector() -> None:
    from openadapt.transducer_v3_runtime import _in_form

    plan = _r13_plan(_r13_field("notes", "Notes", "", "Ready"))
    tr = SimplexTransducer(
        _Agent([plan]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r25-plan-visible-label"
    dom = [
        {"selector": "notes", "tag": "input", "name": "notes", "form": "B"},
        _input("notes", "Notes", form="A"),
    ]
    raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
    tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    ep = tr._v3.ep(tr.get_state("r", name))
    assert ep.plan_labels.get(_in_form("A", "notes")) == "notes"
    assert [d[3] for d in ep.drafts] == ["A"]


def test_r25_an_explicit_selector_beats_an_accessible_name_without_a_dom_id() -> None:
    from openadapt.transducer_v3_runtime import TransducerV3Hooks, V3EpisodeState

    ep = V3EpisodeState()
    controls = [("", "", "Save", "A"), ("", "", "#saveB", "B")]
    ep.screen_ids = TransducerV3Hooks._screen_index(controls, 1)
    ep.screen_selectors = TransducerV3Hooks._screen_index(controls, 2)
    click = {"type": "click", "target_name": "Save", "selector": "#saveB"}
    assert TransducerV3Hooks._submit_forms(ep, click) == {"B"}
    wrapped = {"type": "click", "target_name": "Save",
               "raw_action": {"selector": "#saveB"}}  # fmt: skip
    assert TransducerV3Hooks._submit_forms(ep, wrapped) == {"B"}
    by_name = {"type": "click", "target_name": "Save"}
    assert TransducerV3Hooks._submit_forms(ep, by_name) == {"A"}


def test_r25_case_siblings_keep_their_ids_when_the_save_screen_upcases() -> None:
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r25-sibling-upcased-save"
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    upper = _screen(
        _input(".input", "WEIGHT (Mg)", "5", form="A", id="big"),
        _input(".input", "WEIGHT (mg)", "7", form="A", id="small"),
    )
    tr.act(upper, _task(name))  # save
    got = sorted((w.label, w.dom_id) for w in _r8_writes(tr, name))
    assert got == [("Weight (Mg)", "big"), ("Weight (mg)", "small")]


@pytest.mark.parametrize(
    "ids",
    [
        (("big", "small"), ("big", "small")),
        (("", ""), ("", "")),
        (("big", "small"), ("", "")),
        (("", ""), ("big", "small")),
    ],
)
@pytest.mark.parametrize("swapped", [False, True])
def test_r25_identical_sibling_saves_are_duplicates_whatever_their_dom_ids(
    ids: tuple[tuple[str, str], tuple[str, str]], swapped: bool
) -> None:
    again = ("7", "5") if swapped else ("5", "7")
    tr = SimplexTransducer(
        _Agent(
            [
                *_r24_sibling_fills("5", "7"),
                _commit(),
                *_r24_sibling_fills(*again),
            ]
        ),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r25-sibling-dup-{ids}-{swapped}"
    task = _task(name)
    first, second = ids
    tr.act(_r24_weights("", "", ids=first), task)
    tr.act(_r24_weights("5", "", ids=first), task)
    tr.act(_r24_weights("5", "7", ids=first), task)  # save 1
    tr.act(_r24_weights("5", "7", ids=second), task)
    tr.act(_r24_weights(again[0], "7", ids=second), task)
    state = tr.get_state("r", name)
    obs = _r24_weights(*again, ids=second)
    assert tr._v3.duplicate_of(state, task, _commit(), obs) == (None if swapped else 1)


def test_r25_a_moved_control_keeps_its_dom_id_over_an_id_less_replacement() -> None:
    fill = {"type": "fill", "target_name": "#old", "text": "5"}
    save = {"type": "click", "target_name": "Save", "is_commit": True}
    tr = SimplexTransducer(
        _Agent([fill, save, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r25-moved-same-form"
    typing = [
        _input("#old", "Dose", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    saving = [
        _input("#old", "Dose", form="A"),
        _input("#new", "Search", "5", id="d", form="A"),
        {"selector": "Save", "tag": "button", "text": "Save"},
    ]
    for dom in (typing, saving):
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        tr.act({"url": "https://app.test", "raw_observation": raw}, _task(name))
    writes = [(w.field_key, w.dom_id, w.selector, w.container)
              for w in _r8_writes(tr, name)]  # fmt: skip
    assert writes == [("input|dose", "d", "#new", "A")]


def test_r25_a_partial_reopen_text_never_contradicts_an_absent_sibling() -> None:
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit(), {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r25-sibling-partial-reopen-text"
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    alone = _screen(
        _input(".input", "Weight (Mg)", "5", form="A", reopened=True),
        text="Name: Delta Co\nWeight (Mg): 5",
    )
    tr.act(alone, _task(name))
    got = sorted((w.label, w.contradicted, w.confirmed) for w in _r8_writes(tr, name))
    assert got == [("Weight (Mg)", False, True), ("Weight (mg)", False, False)]
    assert not tr._v3.has_contradiction(tr.get_state("r", name))


@pytest.mark.parametrize(
    ("first", "second"),
    [("5 %", "50 %"), (".5 mg", ".6 mg"), ("37 °C", "39 °C"), ("5 µg", "6 µg")],
)
def test_r25_a_symbol_or_leading_dot_quantity_is_never_a_latched_resubmit(
    first: str, second: str
) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch

    latch = FormCommitLatch()
    notes = " ".join(f"word{i}" for i in range(60))
    latch.latch_now("n", f"{notes} {first}", step_index=1, commit_index=1)
    assert latch.match("n", f"{notes} {second}") is None
    assert latch.match("n", f"{notes} {first}") is not None


def test_r25_swapped_field_values_are_never_a_latched_resubmit() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def plan(big: str, small: str) -> dict[str, Any]:
        fields = [
            {"selector": ".input", "label": "Weight (Mg)", "value": big},
            {"selector": ".input", "label": "Weight (mg)", "value": small},
        ]
        return {"type": "fill_form", "form_plan": {"fields": fields}}

    latch = FormCommitLatch()
    latch.latch_now("k", submit_text(plan("5", "7")), step_index=1, commit_index=1)
    assert latch.match("k", submit_text(plan("7", "5"))) is None
    assert latch.match("k", submit_text(plan("5", "7"))) is not None
    tr = SimplexTransducer(
        _Agent(
            [
                *_r24_sibling_fills("5", "7"),
                _commit(),
                *_r24_sibling_fills("7", "5"),
                _commit(),
            ]
        ),  # fmt: skip
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    task = _task("r25-swapped-latch")
    tr.act(_r24_weights("", ""), task)
    tr.act(_r24_weights("5", ""), task)
    tr.act(_r24_weights("5", "7"), task)  # save 1
    saved = _screen(
        _input(".input", "Weight (Mg)", "5", form="A"),
        _input(".input", "Weight (mg)", "7", form="A"),
        text="Name: Delta Co\nSaved",
    )
    tr.act(saved, task)
    tr.act(_r24_weights("7", "7"), task)
    out = tr.act(_r24_weights("7", "5"), task)  # save 2, values swapped
    assert "FORM_ALREADY_SUBMITTED" not in repr(out)
    assert out.get("is_commit") is True or _get_commit(out)


# -- form-submit clear, URI/semicolon, sibling matcher, latch, bounds, vault (Codex R26) --


@pytest.mark.parametrize("kind", ["archive", "archive_on_screen", "api_call"])
def test_r26_a_visible_draft_never_lets_an_unrelated_commit_clear_ambiguity(
    tmp_path: Path, kind: str
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    save = {"type": "click", "target_name": "Save", "is_commit": True}
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    other = (
        {"type": "click", "target_name": "Archive", "is_commit": True}
        if kind.startswith("archive")
        else {"type": "api_call", "raw_action": {"is_commit": True}}
    )
    name = f"r26-{kind}-visible-draft"

    def screen(dose: str) -> dict[str, Any]:
        obs = _r21_ambiguous(dose, "Ready")
        if kind == "archive_on_screen":  # a toolbar button in no form
            archive = {"selector": "Archive", "tag": "button", "text": "Archive"}
            obs["raw_observation"]["dom_elements"].append(archive)
        return obs

    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([save, fill, other, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 6\nNotes: Ready"),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(screen("5"), task)  # a Save two forms share
    tr.act(screen("5"), task)  # type into form A
    tr.act(screen("6"), task)  # the draft on screen; no form's Save
    state = tr.get_state("r", name)
    assert state.next_commit_index > 2
    assert tr._v3.ambiguous_save(state) == 1
    for _ in range(3):
        tr.act(screen("6"), task)
    assert "VERIFIED" not in _outcomes(state)
    again = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    again.act(_r14_blank(), task)
    assert again._v3.ambiguous_save(again.get_state("r", name)) == 1


def test_r26_one_uri_rule_and_one_semicolon_rule() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    for shown in ("Matrix:room", "XMPP:12345", "XMPP:beta", "Sms:5550101"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    w = SavedWrite(field_key="input|contact", value="other-contact", commit_index=1)
    assert not _read_back_in(w, "Contact Matrix:room\nOther: other-contact")
    assert _field_entries("Order Status:Cancelled", "order status") == [
        ("Order Status", "Cancelled")
    ]
    assert _field_entries("Order ID:12345", "order id") == [("Order ID", "12345")]
    for text in (
        "Notes: Ships Monday; Contact XMPP:room",
        "Notes: Ships Monday; contact xmpp:room",
    ):
        assert _field_entries(text, "notes") == [("Notes", text.split(": ", 1)[1])]
    for rest, label, value in (
        ("priority:High", "priority", "High"),
        ("status:Cancelled", "status", "Cancelled"),
        ("route:oral", "route", "oral"),
        ("order status:Cancelled", "order status", "Cancelled"),
        ("Order 2:12345", "order 2", "12345"),
    ):
        text = f"Dose: 5; {rest}"
        assert _field_entries(text, "dose") == [("Dose", "5")], text
        assert [v for _l, v in _field_entries(text, label)] == [value], text
    dose = SavedWrite(field_key="input|dose", value="5; priority:High", commit_index=1)
    assert not _read_back_in(dose, "Name: Delta Co\nDose: 5; priority:High")


def _r26_saved_siblings(name: str) -> SimplexTransducer:
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    return tr


def test_r26_a_partial_reopen_never_clears_an_absent_siblings_contradiction() -> None:
    name = "r26-sibling-partial-clear"
    tr = _r26_saved_siblings(name)
    wrong = _screen(
        _input(".input", "Weight (mg)", "99", form="A", reopened=True),
        text="Name: Delta Co\nWeight (mg): 99",
    )
    tr.act(wrong, _task(name))
    state = tr.get_state("r", name)
    assert tr._v3.has_contradiction(state)
    alone = _screen(
        _input(".input", "Weight (Mg)", "5", form="A", reopened=True),
        text="Name: Delta Co\nWeight (Mg): 5",
    )
    tr.act(alone, _task(name))
    assert tr._v3.has_contradiction(state)
    got = {w.label: w.contradicted for w in _r8_writes(tr, name)}
    assert got == {"Weight (Mg)": False, "Weight (mg)": True}


def test_r26_a_read_back_of_both_siblings_reads_back_each() -> None:
    name = "r26-sibling-read-back"
    tr = _r26_saved_siblings(name)
    state = tr.get_state("r", name)
    tr._v3.mark_read_back(state, "Name: Delta Co\nWeight (Mg): 5\nWeight (mg): 7")
    got = sorted((w.label, w.read_back) for w in _r8_writes(tr, name))
    assert got == [("Weight (Mg)", True), ("Weight (mg)", True)]
    assert not tr._v3.unseen_writes(state, "Name: Delta Co")


def test_r26_a_reordered_note_still_latches_per_field() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def note(text: str) -> str:
        return submit_text({"type": "fill", "target_name": "#note", "text": text})

    latch = FormCommitLatch()
    latch.latch_now(
        "k", note("Package arrived yesterday."), step_index=1, commit_index=1
    )
    assert latch.match("k", note("Yesterday, package arrived.")) is not None
    assert latch.match("k", note("Yesterday, package arrived, 5 mg.")) is None
    dosed = FormCommitLatch()
    dosed.latch_now("k", note("Package arrived, 5 Mg."), step_index=1, commit_index=1)
    assert dosed.match("k", note("Arrived package, 5 mg.")) is None
    assert dosed.match("k", note("Arrived package, 5 Mg.")) is not None


def test_r26_swapped_dom_id_fields_under_one_selector_never_latch() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def plan(*values: tuple[str, str]) -> str:
        fields = [{"selector": ".input", "dom_id": i, "value": v} for i, v in values]
        return submit_text({"type": "fill_form", "form_plan": {"fields": fields}})

    latch = FormCommitLatch()
    latch.latch_now(
        "k", plan(("big", "5"), ("small", "7")), step_index=1, commit_index=1
    )
    assert latch.match("k", plan(("small", "5"), ("big", "7"))) is None
    assert latch.match("k", plan(("small", "7"), ("big", "5"))) is not None


@pytest.mark.parametrize(
    ("first", "second"),
    [("−123 Mg", "−123 mg"), ("1,123 Mg", "1,123 mg"),
     ("1,234,567.89 mg/dL", "1,234,567.89 mg/dl"), ("-1,123 Mg", "-1,123 mg")],
)  # fmt: skip
def test_r26_a_signed_or_grouped_unit_case_change_never_latches(
    first: str, second: str
) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch

    latch = FormCommitLatch()
    notes = " ".join(f"word{i}" for i in range(60))
    latch.latch_now("n", f"{notes} {first}", step_index=1, commit_index=1)
    assert latch.match("n", f"{notes} {second}") is None
    assert latch.match("n", f"{notes} {first}") is not None


def test_r26_read_back_and_repeat_share_one_quantity_boundary() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|dose", value="123 Mg", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\nTotal 123 Mg.m")
    assert _read_back_in(w, "Name: Delta Co\nTotal 123 Mg.")
    assert _read_back_in(w, "Name: Delta Co\nTotals 7 Mg,123 Mg")
    assert not _read_back_in(w, "Name: Delta Co\nTotal 1,123 Mg")
    assert not _r23_repeat("123 Mg", "Save Dose 123 Mg, then save Dose 123 Mg.m")
    assert _r23_repeat("123 Mg", "Save Dose 123 Mg, then save Dose 123 Mg.")
    assert _r23_repeat("123 Mg", "Save Dose 123 Mg twice: 123 Mg,123 Mg")
    assert not _r23_repeat("123 Mg", "Save Dose 123 Mg, then save Dose 1,123 Mg.")


def test_r26_an_ordinary_fill_goes_to_the_active_form_over_an_earlier_plan() -> None:
    plan = _r13_plan(_r13_field("notes", "Notes", "na", "Ready"))
    fill_b = {"type": "fill", "target_name": "#b", "text": "5"}
    fill_n = {"type": "fill", "target_name": "notes", "text": "Later"}
    tr = SimplexTransducer(
        _Agent([plan, fill_b, fill_n, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r26-active-over-plan"

    def screen(a_note: str = "", b_dose: str = "", b_note: str = "") -> Any:
        dom = [
            _input("notes", "Notes", a_note, id="na", form="A"),
            _input("#b", "Dose", b_dose, form="B"),
            _input("notes", "Notes", b_note, id="nb", form="B"),
        ]
        raw = {"dom_elements": dom, "readback_text": "Name: Delta Co"}
        return {"url": "https://app.test", "raw_observation": raw}

    tr.act(screen(), _task(name))  # plan: A's Notes
    tr.act(screen("Ready"), _task(name))  # B's Dose: B is the active form
    tr.act(screen("Ready", "5"), _task(name))  # the shared ``notes`` selector
    tr.act(screen("Ready", "5", "Later"), _task(name))
    ep = tr._v3.ep(tr.get_state("r", name))
    got = {(d[1], d[3]): v for d, v in ep.drafts.items()}
    assert got.get(("na", "A")) == "Ready"
    assert got.get(("nb", "B")) == "Later"


def test_r26_vault_redaction_is_linear_and_equals_the_fixed_point() -> None:
    import random

    from openadapt.simplex_transducer import OpaqueCredentialVault

    def fixed_point(vault: OpaqueCredentialVault, text: str) -> str:
        items = list(vault._secrets.items())
        while (out := vault._redact_once(text, items)) != text:
            text = out
        return text

    def leaks(text: str, secrets: dict[str, str]) -> bool:
        bare = text.replace("vault://", "\x00").lower()
        return any(s.lower() in bare for s in secrets.values())

    secrets = {"a": "aZ"}
    vault = OpaqueCredentialVault(secrets)
    form = "a" + "Z" * 2000
    start = time.process_time()  # this process's CPU, not the machine's load
    once = vault.redact(form)
    # Loose enough for a loaded host; a quadratic path takes seconds.
    assert time.process_time() - start < 0.5
    assert vault.redact(once) == once
    assert not leaks(once, secrets)
    assert once == "vault://a" * 2000
    fuzz = {"a": "aZ", "b": "Za", "k": "kv", "s": "Straße9"}
    vault = OpaqueCredentialVault(fuzz)
    rng = random.Random(26)
    for _ in range(400):
        text = "".join(
            rng.choice(["a", "Z", "b", "v", "k", "/", ":", "ß", "STRASSE9"])
            for _ in range(rng.randint(0, 24))
        )
        got = vault.redact(text)
        assert got == fixed_point(vault, text), text
        assert vault.redact(got) == got
        assert not leaks(got, fuzz)


# -- UI-submit clear, URI schemes, signed units, ordered latch, obligation
# siblings, linear vault (Codex R27) --


@pytest.mark.parametrize("kind", ["api_call_save", "formless_archive"])
def test_r27_only_a_named_forms_ui_submit_clears_ambiguity(
    tmp_path: Path, kind: str
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    save = {"type": "click", "target_name": "Save", "is_commit": True}
    if kind == "api_call_save":  # names form A's visible Save, clicks nothing
        fill = {"type": "fill", "target_name": "#a", "text": "6"}
        other = {"type": "api_call", "target_name": "Save", "is_commit": True}
    else:  # a toolbar button in no form, beside a draft in no form
        fill = {"type": "fill", "target_name": "#ref", "text": "R-1"}
        other = {"type": "click", "target_name": "Archive", "is_commit": True}
    name = f"r27-{kind}"

    def screen(dose: str, ref: str = "") -> dict[str, Any]:
        if kind == "api_call_save":
            obs = _r21_ambiguous(dose, "Ready")
            dom = obs["raw_observation"]["dom_elements"]
            dom[:] = [el for el in dom if el.get("form") == "A"]  # form A alone
            return obs
        obs = _r21_ambiguous(dose, "Ready")
        obs["raw_observation"]["dom_elements"] += [
            _input("#ref", "Ref", ref),
            {"selector": "Archive", "tag": "button", "text": "Archive"},
        ]
        return obs

    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([save, fill, other, {"type": "click"}] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 6\nNotes: Ready"),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r21_ambiguous("5", "Ready"), task)  # a Save two forms share
    tr.act(screen("5"), task)  # the draft
    after = screen("6") if kind == "api_call_save" else screen("5", "R-1")
    tr.act(after, task)  # the unrelated commit
    state = tr.get_state("r", name)
    assert state.next_commit_index > 2
    assert tr._v3.ambiguous_save(state) == 1
    for _ in range(3):
        tr.act(after, task)
    assert "VERIFIED" not in _outcomes(state)
    again = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    again.act(_r14_blank(), task)
    assert again._v3.ambiguous_save(again.get_state("r", name)) == 1


def test_r27_a_uri_is_a_known_scheme_or_a_double_slash() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    for rest in ("xmpp:room", "Contact XMPP:room", "contact xmpp:room", "sms:5550101"):
        text = f"Notes: Ships Monday; {rest}"
        assert _field_entries(text, "notes") == [("Notes", f"Ships Monday; {rest}")]
    for shown in ("XMPP:12345", "XMPP:beta", "Matrix:room", "Sms:5550101"):
        assert _field_entries(f"Contact {shown}", "contact") == [("Contact", shown)]
    assert _field_entries("Website custom://x.test", "website") == [
        ("Website", "custom://x.test")
    ]
    assert _field_entries("Order Number:12345", "order number") == [
        ("Order Number", "12345")
    ]
    assert _field_entries("Order Number:12345", "order") == []
    text = "Name: Delta Co, Order Number:12345"
    assert _field_entries(text, "name") == [("Name", "Delta Co")]
    assert _field_entries(text, "order number") == [("Order Number", "12345")]
    assert _field_entries("Order Status:Cancelled", "order status") == [
        ("Order Status", "Cancelled")
    ]
    for rest, label, value in (
        ("priority:High", "priority", "High"),
        ("order status:Cancelled", "order status", "Cancelled"),
        ("Order Number:12345", "order number", "12345"),
    ):
        text = f"Dose: 5; {rest}"
        assert _field_entries(text, "dose") == [("Dose", "5")], text
        assert [v for _l, v in _field_entries(text, label)] == [value], text


@pytest.mark.parametrize(
    ("first", "second"), [("−123 Mg", "−123 mg"), ("1,123 Mg", "1,123 mg")]
)
def test_r27_a_signed_or_grouped_value_keeps_its_units_case(
    first: str, second: str
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _norm_value, _read_back_in

    assert _norm_value(first) != _norm_value(second)
    w = SavedWrite(field_key="input|dose", value=first, commit_index=1)
    assert not _read_back_in(w, f"Name: Delta Co\nDose: {second}")
    assert _read_back_in(w, f"Name: Delta Co\nDose: {first}")
    tr = SimplexTransducer(
        _Agent([_fill("#d", first), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r27-unit-{first}"
    tr.act(_screen(_input("#d", "Dose")), _task(name))
    tr.act(_screen(_input("#d", "Dose", first)), _task(name))  # save
    state = tr.get_state("r", name)
    obs = _screen(_input("#d", "Dose", second))
    assert tr._v3.duplicate_of(state, _task(name), _commit(), obs) is None


@pytest.mark.parametrize(
    ("first", "second"),
    [("2026-12-09", "2026-09-12"), ("12/09/2026", "09/12/2026"), ("-5", "+5"),
     ("−5", "5"), ("5 Mg", "5 mg"), ("−123 Mg", "−123 mg"),
     ("1,123 Mg", "1,123 mg"), ("5 %", "50 %"), (".5 mg", ".6 mg"),
     ("37 °C", "39 °C")],
)  # fmt: skip
def test_r27_a_changed_date_sign_or_quantity_never_latches(
    first: str, second: str
) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def fill(text: str) -> str:
        return submit_text({"type": "fill", "target_name": "#d", "text": text})

    latch = FormCommitLatch()
    latch.latch_now("k", fill(first), step_index=1, commit_index=1)
    assert latch.match("k", fill(second)) is None
    assert latch.match("k", fill(first)) is not None
    prose = FormCommitLatch()
    prose.latch_now(
        "k", fill("Package arrived yesterday."), step_index=1, commit_index=1
    )
    assert prose.match("k", fill("Yesterday, package arrived.")) is not None


def test_r27_compiled_unit_case_siblings_each_read_their_own_field() -> None:
    from openadapt.transducer_v3_runtime import (
        TransducerV3Hooks,
        V3EpisodeState,
        _text_fields,
    )

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    small = CompiledFieldObligation("write:small", "write", "Weight (mg)", "7")
    for text, want in (
        ("Name: Delta Co\nWeight (Mg): 5\nWeight (mg): 7", (False, False)),
        ("Name: Delta Co\nWeight (Mg): 5\nWeight (mg): 9", (False, True)),
    ):
        ep = V3EpisodeState(obligations=[big, small])
        got = tuple(
            TransducerV3Hooks._field_contradicted(o, ep, text) for o in ep.obligations
        )
        assert got == want, text
        ep.reopened_fields = _text_fields(ep, text)
        got = tuple(
            TransducerV3Hooks._field_contradicted(o, ep, "") for o in ep.obligations
        )
        assert got == want, text


def test_r27_vault_redaction_scales_linearly_on_separated_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random

    from openadapt import simplex_transducer as st

    def fixed_point(vault: Any, text: str) -> str:
        items = list(vault._secrets.items())
        while (out := vault._redact_once(text, items)) != text:
            text = out
        return text

    def leaks(text: str, secrets: dict[str, str]) -> bool:
        bare = text.replace("vault://", "\x00").lower()
        return any(s.lower() in bare for s in secrets.values())

    work = [0]
    split, pass_ = st._Rope._split, st.OpaqueCredentialVault._redact_pass

    def counted_split(self: Any, t: Any, k: int) -> Any:
        work[0] += 1
        return split(self, t, k)

    def counted_pass(self: Any, value: str, items: Any) -> Any:
        work[0] += len(value)
        return pass_(self, value, items)

    monkeypatch.setattr(st._Rope, "_split", counted_split)
    monkeypatch.setattr(st.OpaqueCredentialVault, "_redact_pass", counted_pass)
    vault = st.OpaqueCredentialVault({"a": "aZ"})
    costs = []
    for k in (128, 256, 512, 1024):
        text = "a" + "Z" * k + " " + "a" + "Z" * k
        work[0] = 0
        once = vault.redact(text)
        costs.append(work[0])
        assert once == "vault://a" * k + " " + "vault://a" * k
        assert vault.redact(once) == once
        assert not leaks(once, {"a": "aZ"})
    # Twice the text, about twice the work, never four times.
    assert all(b < 2.6 * a for a, b in zip(costs, costs[1:])), costs
    monkeypatch.undo()
    # Many handles already in the text: each span reads only its own.
    vault = st.OpaqueCredentialVault({"a": "aZ", "h": "Qx"})
    text = " ".join(["vault://a Qx"] * 4000)
    start = time.process_time()
    assert vault.redact(text) == " ".join(["vault://a vault://h"] * 4000)
    assert time.process_time() - start < 0.5
    # Longer texts than one window, distant edits included, still give the
    # fixed point.
    fuzz = {"a": "aZ", "b": "Za", "k": "kv", "s": "Straße9"}
    vault = st.OpaqueCredentialVault(fuzz)
    rng = random.Random(27)
    for _ in range(300):
        text = "".join(
            rng.choice(["a", "Z", "Z", "b", "v", "k", " ", "vault://a", "STRASSE9"])
            for _ in range(rng.randint(0, 120))
        )
        got = vault.redact(text)
        assert got == fixed_point(vault, text), text
        assert vault.redact(got) == got
        assert not leaks(got, fuzz)


# -- strict UI-submit clear, real forms, current containers, historical and
# sibling labels, IANA schemes, embedded units, unkeyed latch (Codex R28) --


def _r28_ambiguity_after(
    tmp_path: Path, name: str, steps: list[Any], screens: list[Any]
) -> tuple[int, int]:
    """``ambiguous_save`` after a Save two forms share then ``steps`` on
    ``screens``, live and after a cold restart."""
    from openadapt.simplex_transducer import WriteAheadSagaLog

    save = {"type": "click", "target_name": "Save", "is_commit": True}
    task = {**_task(name), "instruction": R14_TWO + " Save it."}
    wal = tmp_path / "wal.jsonl"
    tr = SimplexTransducer(
        _Agent([save, *steps] + [{"type": "done"}] * 3),
        config=_R15_CONFIG,
        rung2_verifier=_r15_verifier("Name: Delta Co\nDose: 6\nNotes: Ready"),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r21_ambiguous("5", "Ready"), task)  # a Save two forms share
    for obs in screens:
        tr.act(obs, task)
    state = tr.get_state("r", name)
    assert state.next_commit_index > 2
    live = tr._v3.ambiguous_save(state)
    again = SimplexTransducer(
        _Agent([{"type": "click"}]), config=_R15_CONFIG, wal=WriteAheadSagaLog(wal)
    )
    again.act(_r14_blank(), task)
    return live, again._v3.ambiguous_save(again.get_state("r", name))


@pytest.mark.parametrize(
    "kind", ["api_call_plan", "tab_press", "fill_only_plan", "click", "submit_plan"]
)
def test_r28_only_a_ui_click_on_a_submit_control_clears_ambiguity(
    tmp_path: Path, kind: str
) -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    field = {"selector": "#a", "name": "Dose", "value": "6"}
    other = {
        "api_call_plan": {
            "type": "api_call",
            "raw_action": {"form_plan": {"submit_selector": "Save", "fields": []}},
            "is_commit": True,
        },
        "tab_press": {
            "type": "press", "key": "Tab", "target_name": "Save", "is_commit": True,
        },
        "fill_only_plan": {
            "type": "fill_form",
            "target_name": "Save",
            "raw_action": {"form_plan": {"fields": [field]}, "target_name": "Save"},
            "is_commit": True,
        },
        "click": {"type": "click", "target_name": "Save", "is_commit": True},
        "submit_plan": {
            "type": "fill_form",
            "raw_action": {"form_plan": {"fields": [field], "submit_selector": "Save"}},
            "is_commit": True,
        },
    }[kind]  # fmt: skip

    def form_a(dose: str) -> Any:
        obs = _r21_ambiguous(dose, "Ready")
        dom = obs["raw_observation"]["dom_elements"]
        dom[:] = [el for el in dom if el.get("form") == "A"]
        return obs

    plan = kind in ("fill_only_plan", "submit_plan")
    steps = [other] if plan else [fill, other]
    screens = [form_a("5"), form_a("6")][-len(steps) :]
    want = (0, 0) if kind in ("click", "submit_plan") else (1, 1)
    assert _r28_ambiguity_after(tmp_path, f"r28-{kind}", steps, screens) == want


@pytest.mark.parametrize(("form", "want"), [("", (1, 1)), ("F", (0, 0))])
def test_r28_a_shared_frame_is_no_form_to_clear_ambiguity(
    tmp_path: Path, form: str, want: tuple[int, int]
) -> None:
    fill = {"type": "fill", "target_name": "#ref", "text": "R-1"}
    archive = {"type": "click", "target_name": "Archive", "is_commit": True}

    def screen(ref: str) -> Any:
        obs = _r21_ambiguous("5", "Ready")
        obs["raw_observation"]["dom_elements"] += [
            _input("#ref", "Ref", ref, form=form, frame="frame:f1"),
            {"selector": "Archive", "tag": "button", "text": "Archive",
             "form": form, "frame": "frame:f1"},
        ]  # fmt: skip
        return obs

    got = _r28_ambiguity_after(
        tmp_path, f"r28-frame-{form}", [fill, archive], [screen(""), screen("R-1")]
    )
    assert got == want


@pytest.mark.parametrize(("moved_to", "want"), [("B", (1, 1)), ("A", (0, 0))])
def test_r28_a_draft_moved_to_another_form_is_not_submitted_by_the_first(
    tmp_path: Path, moved_to: str, want: tuple[int, int]
) -> None:
    fill = {"type": "fill", "target_name": "#x", "text": "R-1"}
    save_a = {"type": "click", "target_name": "#saveA", "is_commit": True}

    def screen(ref: str, form: str) -> Any:
        obs = _r21_ambiguous("5", "Ready")
        obs["raw_observation"]["dom_elements"] += [
            _input("#x", "Ref", ref, id="x", form=form),
            {"selector": "#saveA", "tag": "button", "text": "Save", "form": "A"},
        ]
        return obs

    got = _r28_ambiguity_after(
        tmp_path,
        f"r28-moved-{moved_to}",
        [fill, save_a],
        [screen("", "A"), screen("R-1", moved_to)],
    )
    assert got == want


def test_r28_a_historical_label_never_proves_a_unit_case_sibling() -> None:
    from openadapt.transducer_obligations import _write_value_proven

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    small = CompiledFieldObligation("write:small", "write", "Weight (mg)", "7")
    text = "Name: Delta Co\nWeight (mg): 7\nPrevious Weight (Mg): 5"
    assert not _write_value_proven(big, text)
    assert _write_value_proven(small, text)
    both = "Name: Delta Co\nWeight (Mg): 5\nWeight (mg): 7"
    assert _write_value_proven(big, both) and _write_value_proven(small, both)
    for old in ("Old", "Prior", "Original"):
        assert not _write_value_proven(big, f"Name: Delta Co\n{old} Weight (Mg): 5")
    weight = CompiledFieldObligation("write:w", "write", "Weight", "5")
    assert not _write_value_proven(weight, "Name: Delta Co\nPrevious Weight: 5")
    # Only history words: another label sharing a word is judged as before.
    name = CompiledFieldObligation("write:n", "write", "Name", "Smith")
    assert _write_value_proven(name, "Last Name: Smith")
    assert not _write_value_proven(big, "Name: Delta Co\nTotal Weight (mg): 5")


def test_r28_reopening_one_sibling_keeps_the_others_contradiction() -> None:
    from openadapt.transducer_v3_runtime import _CONTRADICTED, TransducerV3Hooks

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    small = CompiledFieldObligation("write:small", "write", "Weight (mg)", "7")
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r28-sibling-contradiction"
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    state = tr.get_state("r", name)
    ep = tr._v3.ep(state)
    ep.obligations = [big, small]
    tr.act(_screen(_input(".input", "Weight (Mg)", "99", form="A", reopened=True)),
           _task(name))  # fmt: skip
    assert tr._v3.has_contradicted_obligation(state)
    tr.act(_screen(_input(".input", "Weight (mg)", "7", form="A", reopened=True)),
           _task(name))  # fmt: skip
    assert tr._v3.has_contradicted_obligation(state)
    markers = tr._v3.contradiction_markers(state)["contradicted_fields"]
    assert markers == [["weight (Mg)", "A"]]
    # As a restart rebuilds them from the WAL (:meth:`_restore_writes`).
    ep.reopened_fields = [(str(m[0]), str(m[1]), _CONTRADICTED, 0) for m in markers]
    assert TransducerV3Hooks._field_contradicted(big, ep, "")
    assert not TransducerV3Hooks._field_contradicted(small, ep, "")


def test_r28_a_siblings_contradiction_survives_a_cold_restart(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    small = CompiledFieldObligation("write:small", "write", "Weight (mg)", "7")
    wal = tmp_path / "wal.jsonl"
    name = "r28-sibling-restart"
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    tr._v3.ep(tr.get_state("r", name)).obligations = [big, small]
    for shown, value in (("Weight (Mg)", "99"), ("Weight (mg)", "7")):
        obs = _screen(_input(".input", shown, value, form="A", reopened=True))
        tr.act(obs, _task(name))
    again = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    again.act(_r14_blank(), _task(name))
    state = again.get_state("r", name)
    again._v3.ep(state).obligations = [big, small]
    assert again._v3.contradiction_markers(state)["contradicted_fields"] == [
        ["weight (Mg)", "A"]
    ]
    assert again._v3.has_contradicted_obligation(state)


@pytest.mark.parametrize("scheme", ["im", "acct", "jabber", "xmlrpc.beep", "z39.50r"])
def test_r28_every_permanent_iana_scheme_stays_in_its_value(scheme: str) -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    text = f"Notes: Ships Monday; contact {scheme}:team@example.test"
    assert _field_entries(text, "notes") == [("Notes", text[len("Notes: ") :])]
    w = SavedWrite(field_key="input|notes", value="Ships Monday", commit_index=1)
    assert not _read_back_in(w, f"Name: Delta Co\n{text}")
    assert _field_entries("Order Number:12345", "order number") == [
        ("Order Number", "12345")
    ]
    assert _field_entries("Dose: 5; priority:High", "dose") == [("Dose", "5")]
    assert _field_entries("Dose: 5; priority:High", "priority") == [
        ("priority", "High")
    ]


@pytest.mark.parametrize(
    ("first", "second"),
    [("−123 Mg", "−123 mg"), ("1,123 Mg", "1,123 mg"),
     ("−123 Mg per shipment", "−123 mg per shipment"),
     ("1,123 Mg per shipment", "1,123 mg per shipment")],
)  # fmt: skip
def test_r28_an_embedded_quantity_keeps_its_units_case(first: str, second: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _norm_value, _read_back_in

    assert _norm_value(first) != _norm_value(second)
    assert _norm_value(first) == _norm_value(first.upper().replace("MG", "Mg"))
    for key in ("input|dose", "input|total"):
        w = SavedWrite(field_key=key, value=first, commit_index=1)
        assert not _read_back_in(w, f"Name: Delta Co\nDose: {second}")
        assert _read_back_in(w, f"Name: Delta Co\nDose: {first}")
    # A real second fill and Save: the other case is saved, the same held.
    held = {"DUPLICATE_SAVE", "FORM_COMMIT_LATCHED"}
    for again, saved in ((second, 2), (first, 1)):
        tr = SimplexTransducer(
            _Agent([_fill("#d", first), _commit(), _fill("#d", again), _commit()]
                   + [{"type": "click"}] * 2),
            pinned={"name": "Delta Co"},
            config=SupervisorConfig(require_fresh_view_for_saves=False),
        )  # fmt: skip
        name = f"r28-unit-{first}-{again}"
        tr.act(_screen(_input("#d", "Dose")), _task(name))
        tr.act(_screen(_input("#d", "Dose", first)), _task(name))  # save
        tr.act(_screen(_input("#d", "Dose", first)), _task(name))
        tr.act(_screen(_input("#d", "Dose", again)), _task(name))  # second save
        state = tr.get_state("r", name)
        assert len(tr.wal.commits_for("r", name)) == saved, again
        assert any(iv.kind in held for iv in state.intervention_log) is (saved == 1)


@pytest.mark.parametrize(
    ("first", "second"),
    [("-5", "+5"), ("−5", "5"), ("2026-12-09", "2026-09-12"),
     ("UTC-5", "UTC+5"), ("1e-5", "1e+5"), ("A-5", "A+5")],
)  # fmt: skip
@pytest.mark.parametrize("keyed", [False, True])
def test_r28_unkeyed_or_letter_signed_values_never_latch(
    first: str, second: str, keyed: bool
) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def typed(text: str) -> str:
        at = {"target_name": "#d"} if keyed else {}
        return submit_text({"type": "type", "text": text, **at})

    latch = FormCommitLatch()
    latch.latch_now("k", typed(first), step_index=1, commit_index=1)
    assert latch.match("k", typed(second)) is None
    assert latch.match("k", typed(first)) is not None
    prose = FormCommitLatch()
    prose.latch_now(
        "k", typed("Package arrived yesterday."), step_index=1, commit_index=1
    )
    assert prose.match("k", typed("Yesterday, package arrived.")) is not None


# -- button-only submit clear, plan kinds, own form, current container,
# obligation units and history, verifier unit case, IANA schemes, embedded
# quantities, unkeyed latch slots, prose words (Codex R29) --


def _r29_form_a(dose: str, *extra: dict[str, Any]) -> Any:
    """Form A of :func:`_r21_ambiguous` alone, with ``extra`` controls."""
    obs = _r21_ambiguous(dose, "Ready")
    dom = obs["raw_observation"]["dom_elements"]
    dom[:] = [el for el in dom if el.get("form") == "A"] + list(extra)
    return obs


_R29_SEARCH = _input("#q", "Search", "", form="A", type="search")


@pytest.mark.parametrize(
    ("kind", "want"),
    [("search_click", (1, 1)), ("search_textarea", (1, 1)),
     ("plan_missing_submit", (1, 1)), ("submit_input", (0, 0)),
     ("role_button", (0, 0))],
)  # fmt: skip
def test_r29_only_a_button_clears_ambiguity(
    tmp_path: Path, kind: str, want: tuple[int, int]
) -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    field = {"selector": "#a", "name": "Dose", "value": "6"}
    control = {
        "search_click": _R29_SEARCH,
        "search_textarea": {"selector": "#q", "tag": "textarea", "text": "Search",
                            "form": "A"},
        "plan_missing_submit": _R29_SEARCH,
        "submit_input": {"selector": "#q", "tag": "input", "type": "submit",
                         "value": "Save", "form": "A"},
        "role_button": {"selector": "#q", "tag": "div", "role": "button",
                        "text": "Save", "form": "A"},
    }[kind]  # fmt: skip
    if kind == "plan_missing_submit":
        steps: list[Any] = [
            {
                "type": "fill_form",
                "target_name": "#q",
                "raw_action": {
                    "form_plan": {"fields": [field], "submit_selector": "#gone"},
                    "target_name": "#q",
                    "selector": "#q",
                },
                "is_commit": True,
            }
        ]
        screens = [_r29_form_a("6", control)]
    else:
        click = {"type": "click", "target_name": "#q", "is_commit": True}
        steps = [fill, click]
        screens = [_r29_form_a("5", control), _r29_form_a("6", control)]
    assert _r28_ambiguity_after(tmp_path, f"r29-{kind}", steps, screens) == want


@pytest.mark.parametrize("kind", ["fill_form", "form_plan"])
def test_r29_a_form_plan_records_its_own_fields(tmp_path: Path, kind: str) -> None:
    import json as _json

    plan = {
        "type": kind,
        "raw_action": {
            "form_plan": {
                "fields": [{"selector": "#a", "name": "Dose", "value": "6"}],
                "submit_selector": "Save",
            }
        },
        "is_commit": True,
    }
    steps = [{"type": "fill", "target_name": "#a", "text": "11"}, plan]
    name = f"r29-plan-{kind}"
    got = _r28_ambiguity_after(
        tmp_path, name, steps, [_r29_form_a("5"), _r29_form_a("11")]
    )
    assert got == (0, 0)
    rows = [
        _json.loads(x) for x in (tmp_path / "wal.jsonl").read_text().splitlines() if x
    ]
    last = [
        fw
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
        if fw.get("field_key") == "input|dose" and fw.get("in_form")
    ][-1]
    assert last["value"] == "6"


def test_r29_a_flat_submit_selector_clears_ambiguity(tmp_path: Path) -> None:
    field = {"selector": "#a", "name": "Dose", "value": "6"}
    flat = {
        "type": "fill_form",
        "raw_action": {"fields": [field], "submit_selector": "Save"},
        "is_commit": True,
    }
    got = _r28_ambiguity_after(tmp_path, "r29-flat", [flat], [_r29_form_a("5")])
    assert got == (0, 0)


@pytest.mark.parametrize(
    ("ref_attrs", "save_form", "want"),
    [({"form": "frame:f1"}, "", (1, 1)),
     ({"container": "frame:f1"}, "", (1, 1)),
     ({"form": "frame:f1"}, "frame:f1", (0, 0))],
)  # fmt: skip
def test_r29_only_the_save_controls_own_form_clears_ambiguity(
    tmp_path: Path, ref_attrs: dict[str, str], save_form: str, want: tuple[int, int]
) -> None:
    fill = {"type": "fill", "target_name": "#ref", "text": "R-1"}
    archive = {"type": "click", "target_name": "Archive", "is_commit": True}

    def screen(ref: str) -> Any:
        obs = _r21_ambiguous("5", "Ready")
        obs["raw_observation"]["dom_elements"] += [
            _input("#ref", "Ref", ref, **ref_attrs),
            {"selector": "Archive", "tag": "button", "text": "Archive",
             "form": save_form, "frame": "frame:f1"},
        ]  # fmt: skip
        return obs

    got = _r28_ambiguity_after(
        tmp_path,
        f"r29-own-form-{sorted(ref_attrs)}-{save_form}",
        [fill, archive],
        [screen(""), screen("R-1")],
    )
    assert got == want


def test_r29_a_moved_draft_logs_its_current_form(tmp_path: Path) -> None:
    import json as _json

    from openadapt.simplex_transducer import WriteAheadSagaLog

    wal = tmp_path / "wal.jsonl"
    save_a = {"type": "click", "target_name": "#saveA", "is_commit": True}
    save_b = {"type": "click", "target_name": "#saveB", "is_commit": True}

    def screen(ref: str, form: str) -> Any:
        return _screen(
            _input("#x", "Ref", ref, id="x", form=form),
            {"selector": "#saveA", "tag": "button", "text": "Save", "form": "A"},
            {"selector": "#saveB", "tag": "button", "text": "Save", "form": "B"},
        )

    tr = SimplexTransducer(
        _Agent([_fill("#x", "R-1"), save_a, save_b, {"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    name = "r29-moved-container"
    tr.act(screen("", "A"), _task(name))
    tr.act(screen("R-1", "B"), _task(name))  # save A
    tr.act(screen("R-1", "B"), _task(name))  # save B
    rows = [_json.loads(x) for x in wal.read_text().splitlines() if x]
    got = [
        (fw["container"], fw["in_form"])
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
        if fw.get("value") == "R-1"
    ]
    assert got and all(c == "B" for c, _f in got), got
    assert (("B", True) in got) and all(f == (c == "B") or not f for c, f in got)


@pytest.mark.parametrize(
    "text",
    ["Name: Delta Co\nWeight (mg) per shipment: 5",
     "Name: Delta Co\nWeight (Mg) history: 5",
     "Name: Delta Co\nWeight (Mg) historical: 5",
     "Name: Delta Co\nArchived Weight (Mg): 5",
     "Name: Delta Co\nBaseline Weight (Mg): 5",
     "Name: Delta Co\nInitial Weight (Mg): 5",
     "Name: Delta Co\nWeight (Mg) before: 5"],
)  # fmt: skip
def test_r29_qualified_or_historical_labels_never_prove_a_unit_field(
    text: str,
) -> None:
    from openadapt.transducer_obligations import _write_value_proven

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    assert not _write_value_proven(big, text)
    verdict = evaluate_save_evidence([big], {"readback_text": text}, _seen())
    assert not verdict.ok
    assert _write_value_proven(big, "Name: Delta Co\nWeight (Mg): 5")
    name = CompiledFieldObligation("write:n", "write", "Name", "Smith")
    assert _write_value_proven(name, "Last Name: Smith")


def test_r29_a_verifier_sibling_read_back_keeps_the_others_contradiction(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    big = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    small = CompiledFieldObligation("write:small", "write", "Weight (mg)", "7")
    wal = tmp_path / "wal.jsonl"
    name = "r29-verifier-sibling"
    tr = SimplexTransducer(
        _Agent([*_r24_sibling_fills("5", "7"), _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(_r24_weights("", ""), _task(name))
    tr.act(_r24_weights("5", ""), _task(name))
    tr.act(_r24_weights("5", "7"), _task(name))  # save
    state = tr.get_state("r", name)
    tr._v3.ep(state).obligations = [big, small]
    tr._v3.mark_read_back(state, "Name: Delta Co\nWeight (Mg): 99")
    assert tr._v3.has_contradicted_obligation(state)
    tr._v3.mark_read_back(state, "Name: Delta Co\nWeight (mg): 7")
    assert tr._v3.has_contradicted_obligation(state)
    markers = tr._v3.contradiction_markers(state)["contradicted_fields"]
    assert any(m[0] == "weight (Mg)" for m in markers), markers
    again = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    again.act(_r14_blank(), _task(name))
    cold = again.get_state("r", name)
    again._v3.ep(cold).obligations = [big, small]
    assert again._v3.has_contradicted_obligation(cold)


#: Every permanent IANA URI scheme (iana.org/assignments/uri-schemes,
#: fetched 2026-12-09).
_R29_IANA_PERMANENT = (
    "aaa aaas about acap acct cap cid coap coap+tcp coap+ws coaps coaps+tcp "
    "coaps+ws crid data dav dict dns doi dtn example file ftp geo go gopher h323 "
    "http https iax icap im imap ipn ipp ipps iris iris.beep iris.lwz iris.xpc "
    "iris.xpcs jabber ldap leaptofrogans mailto mid msrp msrps mt mtqp mupdate "
    "news nfs ni nih nntp opaquelocktoken pkcs11 pop pres reload rtsp rtsps rtspu "
    "service session shttp sieve sip sips sms snmp soap.beep soap.beeps stun "
    "stuns tag tel telnet tftp thismessage tip tn3270 turn turns tv urn vemmi vnc "
    "ws wss xcon xcon-userid xmlrpc.beep xmlrpc.beeps xmpp z39.50r z39.50s"
).split()


@pytest.mark.parametrize("scheme", _R29_IANA_PERMANENT)
def test_r29_every_permanent_iana_scheme_stays_in_its_value(scheme: str) -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    text = f"Notes: Ships Monday; see {scheme}:10.1234/example"
    assert _field_entries(text, "notes") == [("Notes", text[len("Notes: ") :])]
    # A label spelled as a scheme, a space after its separator, is a label.
    assert _field_entries(f"Dose: 5; {scheme}: High", scheme) == [(scheme, "High")]
    assert _field_entries(f"Notes: Old; {scheme}: High", "notes") == [("Notes", "Old")]


def test_r29_an_embedded_quantity_is_read_back_whole_and_in_case() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    def back(key: str, value: str, text: str) -> bool:
        w = SavedWrite(field_key=key, value=value, commit_index=1)
        return _read_back_in(w, f"Name: Delta Co\n{text}")

    # The saved field absent: found elsewhere only whole and in its case.
    low, up = "−123 mg per shipment", "−123 Mg per shipment"
    assert not back("input|total", low, f"Other: {up}")
    assert back("input|total", low, f"Other: {low}")
    assert not back(
        "input|total", "123 Mg per shipment", "Other: 1,123 Mg per shipment"
    )
    assert back("input|total", "123 Mg per shipment", "Other: 123 Mg per shipment")
    # On its own line, quoted or ending a sentence, the unit's case still counts.
    for shown in (f'"{up}."', f"{up}.", f'"{up}"', f'"{up}".'):
        assert not back("input|notes", low, f"Notes: {shown}"), shown
    for shown in (f"{low}.", f'"{low}"'):
        assert back("input|notes", low, f"Notes: {shown}"), shown


def test_r29_save_evidence_keeps_an_embedded_units_case() -> None:
    notes = CompiledFieldObligation("write:n", "write", "Notes", "−123 mg per shipment")
    wrong = "Name: Delta Co\nNotes: −123 Mg per shipment"
    right = "Name: Delta Co\nNotes: −123 mg per shipment"
    assert not evaluate_save_evidence([notes], {"readback_text": wrong}, _seen()).ok
    assert evaluate_save_evidence([notes], {"readback_text": right}, _seen()).ok


def test_r29_task_mentions_count_an_embedded_unit_in_its_case() -> None:
    form = {("input|notes", "", "#n", ""): "−123 mg per shipment"}

    def times(instruction: str) -> int:
        tr = SimplexTransducer(_Agent([{"type": "click"}]), pinned={"name": "Delta Co"})
        task = {**_task("r29-mentions"), "instruction": instruction}
        tr.act(_screen(_input("#n", "Notes")), task)
        state = tr.get_state("r", "r29-mentions")
        return tr._v3._times_task_names(state, task, form)

    up, low = "'−123 Mg per shipment'", "'−123 mg per shipment'"
    assert times(f"Add Notes {up}, then add Notes {up} again.") == 1
    assert times(f"Add Notes {low}, then add Notes {low} again.") == 2
    assert times(f"Add Notes '1,123 mg per shipment' then {low}.") == 1


@pytest.mark.parametrize(
    ("first", "second", "duplicate"),
    [("−123 mg per shipment", "−123 Mg per shipment", False),
     ("−123 mg per shipment", "−123 mg per shipment", True),
     ("5 Mg", "5 mg", False),
     ("5 in stock", "5 IN STOCK", True),
     ("5 in stock", "5 in stock", True)],
)  # fmt: skip
def test_r29_a_real_second_save_is_judged_by_its_units_case(
    first: str, second: str, duplicate: bool
) -> None:
    tr = SimplexTransducer(
        _Agent([_fill("#d", first), _commit(), _fill("#d", second), _commit()]
               + [{"type": "click"}] * 2),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )  # fmt: skip
    name = f"r29-dup-{first}-{second}"
    tr.act(_screen(_input("#d", "Dose")), _task(name))
    tr.act(_screen(_input("#d", "Dose", first)), _task(name))  # save
    # The duplicate check itself, ahead of the form latch that may hold the
    # same content first.
    found = tr._v3.duplicate_of(
        tr.get_state("r", name),
        _task(name),
        _fill("#d", second),
        _screen(_input("#d", "Dose", second)),
    )
    assert (found is not None) is duplicate
    tr.act(_screen(_input("#d", "Dose", first)), _task(name))
    tr.act(_screen(_input("#d", "Dose", second)), _task(name))  # second save
    state = tr.get_state("r", name)
    # The second save is held back as the same content saved again.
    held = {"DUPLICATE_SAVE", "FORM_COMMIT_LATCHED"}
    assert any(iv.kind in held for iv in state.intervention_log) is duplicate
    assert len(tr.wal.commits_for("r", name)) == (1 if duplicate else 2)


def test_r29_prose_words_are_no_units() -> None:
    from openadapt.transducer_v3_runtime import _norm_value

    assert _norm_value("5 in stock") == _norm_value("5 IN STOCK")
    assert _norm_value("Ships 5 per box") == _norm_value("SHIPS 5 PER BOX")
    assert _norm_value("5 Mg") != _norm_value("5 mg")
    assert _norm_value("−123 Mg per shipment") != _norm_value("−123 mg per shipment")
    assert _norm_value("5 mL") != _norm_value("5 ML")


@pytest.mark.parametrize(
    ("first", "second"),
    [("UTC-5", "UTC+5"), ("2026-12-09", "2026-09-12"), ("−5", "5"),
     ("5 Mg", "5 mg")],
)  # fmt: skip
def test_r29_each_unkeyed_typing_keeps_its_own_slot(first: str, second: str) -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def typed(*texts: str) -> str:
        return " ".join(submit_text({"type": "type", "text": t}) for t in texts)

    latch = FormCommitLatch()
    latch.latch_now("k", typed(first, "unchanged"), step_index=1, commit_index=1)
    assert latch.match("k", typed(second, "unchanged")) is None
    assert latch.match("k", typed(first, "unchanged")) is not None


# -- every quantity's boundaries, reopened and fallback unit case, exponents
# and multi-part units, repeat spacing, plan-only submit, unambiguous
# buttons, form over container, DOM-id and outer plans, units anywhere in a
# label, exact fields, ``+`` scheme labels (Codex R30) --


def test_r30_a_prose_unit_quantity_is_read_whole() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite(field_key="input|total", value="123 min", commit_index=1)
    assert not _read_back_in(w, "Name: Delta Co\nOther: 1,123 min")
    assert not _read_back_in(w, "Name: Delta Co\nOther: −123 min")
    assert _read_back_in(w, "Name: Delta Co\nOther: 123 min")
    assert _read_back_in(w, "Name: Delta Co\nOther: 123 MIN")
    form = {("input|notes", "", "#n", ""): "123 min"}
    tr = SimplexTransducer(_Agent([{"type": "click"}]), pinned={"name": "Delta Co"})
    instruction = "Add Notes '1,123 min', then add Notes '1,123 min' again."
    task = {**_task("r30-min"), "instruction": instruction}
    tr.act(_screen(_input("#n", "Notes")), task)
    state = tr.get_state("r", "r30-min")
    assert tr._v3._times_task_names(state, task, form) == 1


def test_r30_a_reopened_record_keeps_a_quantitys_case_and_bounds() -> None:
    from openadapt.transducer_fresh_view import (
        evaluate_reopened_record,
        value_in_confirmed_writes,
    )

    low, up = "−123 mg per shipment", "−123 Mg per shipment"
    assert not value_in_confirmed_writes(low, [up])
    assert value_in_confirmed_writes(low, [low])
    grouped = "1,123 Mg per shipment"
    assert not value_in_confirmed_writes("123 Mg per shipment", [grouped])
    assert value_in_confirmed_writes("123 Mg per shipment", ["123 Mg per shipment"])
    ob = CompiledFieldObligation("write:d", "write", "Description", low)
    shown = f"Name: Delta Co\nDescription: {up}"
    assert not evaluate_reopened_record([ob], shown, [up], ["Delta Co"]).ok


@pytest.mark.parametrize(
    "line",
    ["Notes: −123 Mg per shipment | Tag: X",
     'Notes: "−123 Mg per shipment" but expired'],
)  # fmt: skip
def test_r30_save_evidence_checks_the_units_case_of_what_it_found(line: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    notes = CompiledFieldObligation("write:n", "write", "Notes", "−123 mg per shipment")
    text = f"Name: Delta Co\n{line}"
    assert not evaluate_save_evidence([notes], {"readback_text": text}, _seen()).ok
    assert not field_value_matches("−123 mg per shipment", line.split(": ", 1)[1])


@pytest.mark.parametrize(
    ("first", "second"),
    [("1.5e3 Mg per shipment", "1.5e3 mg per shipment"),
     ("123 Mg/kg/day", "123 mg/kg/day")],
)  # fmt: skip
def test_r30_exponents_and_multi_part_units_keep_their_case(
    first: str, second: str
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _norm_value, _read_back_in

    assert _norm_value(first) != _norm_value(second)
    w = SavedWrite(field_key="input|total", value=first, commit_index=1)
    assert not _read_back_in(w, f"Name: Delta Co\nOther: {second}")
    assert _read_back_in(w, f"Name: Delta Co\nOther: {first}")


def test_r30_task_mentions_read_a_quantity_with_or_without_a_space() -> None:
    form = {("input|notes", "", "#n", ""): "123 mg per shipment"}

    def times(instruction: str) -> int:
        tr = SimplexTransducer(_Agent([{"type": "click"}]), pinned={"name": "Delta Co"})
        task = {**_task("r30-spacing"), "instruction": instruction}
        tr.act(_screen(_input("#n", "Notes")), task)
        state = tr.get_state("r", "r30-spacing")
        return tr._v3._times_task_names(state, task, form)

    low, up = "'123mg per shipment'", "'123Mg per shipment'"
    assert times(f"Add Notes {low}, then add Notes {low} again.") == 2
    assert times(f"Add Notes {up}, then add Notes {up} again.") == 1
    assert times("Add Notes '1,123mg per shipment', then '1,123mg per shipment'.") == 1


def test_r30_a_click_never_reads_a_stray_submit_selector(tmp_path: Path) -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    click = {
        "type": "click",
        "target_name": "#q",
        "raw_action": {
            "target_name": "#q",
            "selector": "#q",
            "submit_selector": "Save",
        },
        "is_commit": True,
    }
    screens = [_r29_form_a("5", _R29_SEARCH), _r29_form_a("6", _R29_SEARCH)]
    got = _r28_ambiguity_after(tmp_path, "r30-stray", [fill, click], screens)
    assert got == (1, 1)


def test_r30_a_locator_shared_with_a_search_box_is_no_button(tmp_path: Path) -> None:
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    click = {"type": "click", "target_name": "#q", "is_commit": True}
    search = _input("#q", "Search", "", form="A", type="search")
    submit = {"selector": "#q", "tag": "input", "type": "submit", "text": "Search",
              "form": "A"}  # fmt: skip
    screens = [_r29_form_a("5", search, submit), _r29_form_a("6", search, submit)]
    got = _r28_ambiguity_after(tmp_path, "r30-shared", [fill, click], screens)
    assert got == (1, 1)


def test_r30_a_buttons_own_form_wins_over_its_container(tmp_path: Path) -> None:
    from openadapt.transducer_v3_runtime import _container_of

    button = {"selector": "#go", "tag": "button", "text": "Go", "form": "B",
              "container": "A"}  # fmt: skip
    assert _container_of(button) == "B"
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    click = {"type": "click", "target_name": "#go", "is_commit": True}
    screens = [_r29_form_a("5", button), _r29_form_a("6", button)]
    got = _r28_ambiguity_after(tmp_path, "r30-form-wins", [fill, click], screens)
    assert got == (1, 1)


@pytest.mark.parametrize(
    "plan",
    [{"type": "fill_form", "raw_action": {"form_plan": {
         "fields": [{"selector": "#a", "name": "Dose", "value": "6"}],
         "submit_dom_id": "save"}}, "is_commit": True},
     {"type": "fill_form", "raw_action": {}, "form_plan": {
         "fields": [{"selector": "#a", "name": "Dose", "value": "6"}],
         "submit_selector": "Save"}, "is_commit": True}],
    ids=["dom_id_only", "outer_plan"],
)  # fmt: skip
def test_r30_a_dom_id_or_outer_plan_is_one_plan(
    tmp_path: Path, plan: dict[str, Any]
) -> None:
    import json as _json

    bare = {k: v for k, v in plan.items() if k != "is_commit"}
    assert SimplexTransducer(_Agent([]))._is_commit_boundary(bare)
    save = {"selector": "Save", "tag": "button", "text": "Save", "form": "A",
            "id": "save"}  # fmt: skip
    screens = [_r29_form_a("5", save), _r29_form_a("6", save)]
    name = f"r30-plan-{sorted(plan)}"
    fill = {"type": "fill", "target_name": "#a", "text": "11"}
    assert _r28_ambiguity_after(tmp_path, name, [fill, plan], screens) == (0, 0)
    rows = [
        _json.loads(x) for x in (tmp_path / "wal.jsonl").read_text().splitlines() if x
    ]
    last = [
        fw
        for r in rows
        for fw in (r.get("action_summary") or {}).get("field_writes") or []
        if fw.get("field_key") == "input|dose" and fw.get("in_form")
    ][-1]
    assert last["value"] == "6"


def test_r30_a_unit_inside_a_label_keeps_its_case() -> None:
    from openadapt.transducer_obligations import _write_value_proven
    from openadapt.transducer_v3_runtime import _unit_case_sibling, _unit_label

    big, small = "Weight (Mg) per shipment", "Weight (mg) per shipment"
    assert _unit_label(big) != _unit_label(small)
    assert _unit_case_sibling(big, small)
    ob = CompiledFieldObligation("write:big", "write", big, "5")
    assert not _write_value_proven(ob, f"Name: Delta Co\n{small}: 5")
    assert not _write_value_proven(ob, f"Name: Delta Co\n{small}: 5\n{big}: 9")
    assert _write_value_proven(ob, f"Name: Delta Co\n{big}: 5")


def test_r30_a_qualified_siblings_contradiction_survives_a_restart(
    tmp_path: Path,
) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    big_label, small_label = "Weight (Mg) per shipment", "Weight (mg) per shipment"
    big = CompiledFieldObligation("write:big", "write", big_label, "5")
    small = CompiledFieldObligation("write:small", "write", small_label, "7")

    def screen(b: str, s: str) -> Any:
        return _screen(
            _input(".input", big_label, b, form="A"),
            _input(".input", small_label, s, form="A"),
        )

    fills = [
        {"type": "fill", "target_name": ".input", "label": big_label, "text": "5"},
        {"type": "fill", "target_name": ".input", "label": small_label, "text": "7"},
    ]
    wal = tmp_path / "wal.jsonl"
    name = "r30-qualified-sibling"
    tr = SimplexTransducer(
        _Agent([*fills, _commit()] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    tr.act(screen("", ""), _task(name))
    tr.act(screen("5", ""), _task(name))
    tr.act(screen("5", "7"), _task(name))  # save
    state = tr.get_state("r", name)
    tr._v3.ep(state).obligations = [big, small]
    tr._v3.mark_read_back(state, f"Name: Delta Co\n{big_label}: 99")
    tr._v3.mark_read_back(state, f"Name: Delta Co\n{small_label}: 7")
    assert tr._v3.has_contradicted_obligation(state)
    markers = tr._v3.contradiction_markers(state)["contradicted_fields"]
    assert [m[0] for m in markers] == ["weight (Mg) per shipment"], markers
    again = SimplexTransducer(
        _Agent([{"type": "click"}]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(wal),
    )
    again.act(_r14_blank(), _task(name))
    cold = again.get_state("r", name)
    again._v3.ep(cold).obligations = [big, small]
    assert again._v3.has_contradicted_obligation(cold)
    got = again._v3.contradiction_markers(cold)["contradicted_fields"]
    assert [m[0] for m in got] == ["weight (Mg) per shipment"], got


def test_r30_every_exact_field_must_match() -> None:
    from openadapt.transducer_obligations import _labels, _write_value_proven

    ob = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    assert "Weight (Mg)" in _labels(ob)
    assert not _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 9\nWeight (Mg): 5")
    assert not _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5\nWeight (Mg): 9")
    assert _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5")
    doc = CompiledFieldObligation("write:n", "write", "Notes (document)", "Ready")
    assert "Notes" in _labels(doc) and "Notes (document)" not in _labels(doc)


def test_r30_a_plus_scheme_label_ends_the_field_before_it() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    text = "Notes: Old; coap+tcp: High"
    assert _field_entries(text, "notes") == [("Notes", "Old")]
    assert _field_entries(text, "coap+tcp") == [("coap+tcp", "High")]


# -- a field's own unit case, currency and Unicode-minus quantities, compound
# unit prefixes, exponent letters, label units, every field on a line, ``=``
# fields, every unit in a label, empty plans on clicks, reset and shared
# buttons (Codex R31) --


@pytest.mark.parametrize("sep", [" | ", "; "])
def test_r31_save_evidence_checks_only_the_fields_own_unit_case(sep: str) -> None:
    from openadapt.transducer_quantity import unit_case_conflict

    want = "−123 mg per shipment"
    notes = CompiledFieldObligation("write:n", "write", "Notes", want)
    bad = f"Name: Delta Co\nNotes: −123 Mg per shipment{sep}Tag: 1 mg"
    assert not evaluate_save_evidence([notes], {"readback_text": bad}, _seen()).ok
    good = f"Name: Delta Co\nNotes: {want}{sep}Tag: 1 Mg"
    assert evaluate_save_evidence([notes], {"readback_text": good}, _seen()).ok
    assert unit_case_conflict(want, f"−123 Mg per shipment{sep}Tag: 1 mg")


@pytest.mark.parametrize("cur", ["€", "$", "£", "¥"])
def test_r31_a_currency_quantity_is_read_whole(cur: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    value = f"123 {cur} per shipment"
    w = SavedWrite(field_key="input|total", value=value, commit_index=1)
    assert not _read_back_in(w, f"Name: Delta Co\nOther: 1,{value}")
    assert not _read_back_in(w, f"Name: Delta Co\nOther: −{value}")
    assert _read_back_in(w, f"Name: Delta Co\nOther: {value}")
    assert not _r23_repeat(value, f"Save Dose {value}, then save Dose 1,{value}.")
    assert _r23_repeat(value, f"Save Dose {value}, then save Dose {value} again.")


@pytest.mark.parametrize(
    ("first", "second"),
    [("1.5e−3 Mg per shipment", "1.5e−3 mg per shipment"),
     ("123 mmol/L/day", "123 Mmol/L/day")],
)  # fmt: skip
def test_r31_unicode_minus_exponents_and_compound_prefixes_keep_their_case(
    first: str, second: str
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _norm_value, _read_back_in

    assert _norm_value(first) != _norm_value(second)
    w = SavedWrite(field_key="input|total", value=first, commit_index=1)
    assert not _read_back_in(w, f"Name: Delta Co\nOther: {second}")
    assert _read_back_in(w, f"Name: Delta Co\nOther: {first}")
    assert not value_in_confirmed_writes(first, [second])
    assert value_in_confirmed_writes(first, [first])


@pytest.mark.parametrize("again", ["1.5e3 Mg", "1.5E3 Mg"])
def test_r31_an_exponents_letter_case_is_no_new_value(again: str) -> None:
    from openadapt.transducer_v3_runtime import _norm_value

    assert _norm_value("1.5E3 Mg") == _norm_value("1.5e3 Mg") != _norm_value("1.5e3 mg")
    tr = SimplexTransducer(
        _Agent([_fill("#d", "1.5e3 Mg"), _commit(), _fill("#d", again), _commit()]),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = f"r31-exponent-{again}"
    task = _task(name)
    tr.act(_screen(_input("#d", "Dose")), task)
    tr.act(_screen(_input("#d", "Dose", "1.5e3 Mg")), task)  # save 1
    tr.act(_screen(_input("#d", "Dose", "1.5e3 Mg")), task)
    state = tr.get_state("r", name)
    obs = _screen(_input("#d", "Dose", again))
    assert tr._v3.duplicate_of(state, task, _commit(), obs) is not None


def test_r31_an_exact_label_reads_its_own_unit() -> None:
    from openadapt.transducer_obligations import _write_value_proven

    ob = CompiledFieldObligation("write:w", "write", "Weight (Mg)", "5")
    assert not _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5 mg")
    assert not _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5 kg")
    assert _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5 Mg")
    assert _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5")


def test_r31_every_field_on_a_line_must_match() -> None:
    from openadapt.transducer_obligations import _write_value_proven

    ob = CompiledFieldObligation("write:big", "write", "Weight (Mg)", "5")
    for line in ("Weight (Mg): 5 | Weight (Mg): 9", "Weight (Mg): 9 | Weight (Mg): 5",
                 "Weight (Mg): 5; Weight (Mg): 9"):  # fmt: skip
        assert not _write_value_proven(ob, f"Name: Delta Co\n{line}"), line
    assert _write_value_proven(ob, "Name: Delta Co\nWeight (Mg): 5 | Tag: 9")
    per = CompiledFieldObligation("write:per", "write", "Weight (Mg) per shipment", "5")
    assert _write_value_proven(per, "Name: Delta Co\nWeight (Mg) per shipment = 5")
    assert not _write_value_proven(per, "Name: Delta Co\nWeight (Mg) per shipment = 9")
    # A ``;`` with no field after it is part of the value.
    notes = CompiledFieldObligation("write:n", "write", "Notes", "Ships Monday")
    assert not _write_value_proven(
        notes, "Name: Delta Co\nNotes: Ships Monday; canceled"
    )


@pytest.mark.parametrize(
    ("saved", "shown"),
    [("Weight (Mg/kg/day) per shipment", "Weight (mg/kg/day) per shipment"),
     ("Weight (Mg) in bins (kg)", "Weight (mg) in bins (kg)")],
)  # fmt: skip
def test_r31_every_unit_in_a_label_keeps_its_case(saved: str, shown: str) -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _read_back_in,
        _unit_case_sibling,
        _unit_label,
    )

    assert _unit_label(saved) != _unit_label(shown)
    assert _unit_case_sibling(saved, shown)
    key = f"input|{saved.lower()}"
    w = SavedWrite(field_key=key, value="5", commit_index=1, label=saved)
    assert not _read_back_in(w, f"Name: Delta Co\n{shown}: 5")
    assert _read_back_in(w, f"Name: Delta Co\n{saved}: 5")


def test_r31_an_empty_plan_on_a_click_keeps_its_dom_id(tmp_path: Path) -> None:
    search = _input("#q", "Search", "", form="A", type="search", id="q")
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    click = {"type": "click", "target_name": "Save", "dom_id": "q", "form_plan": {},
             "is_commit": True}  # fmt: skip
    screens = [_r29_form_a("5", search), _r29_form_a("6", search)]
    got = _r28_ambiguity_after(tmp_path, "r31-empty-plan", [fill, click], screens)
    assert got == (1, 1)


@pytest.mark.parametrize("kind", ["reset", "shared"])
def test_r31_a_reset_or_shared_locator_is_no_submit_button(
    tmp_path: Path, kind: str
) -> None:
    controls = {
        "reset": [{"selector": "#go", "tag": "button", "type": "reset",
                   "text": "Reset", "form": "A"}],
        "shared": [{"selector": "#go", "tag": "button", "text": "Go", "form": "A"},
                   {"selector": "#go", "tag": "button", "text": "Go", "form": "",
                    "container": "A"}],
    }[kind]  # fmt: skip
    fill = {"type": "fill", "target_name": "#a", "text": "6"}
    click = {"type": "click", "target_name": "#go", "is_commit": True}
    screens = [_r29_form_a("5", *controls), _r29_form_a("6", *controls)]
    got = _r28_ambiguity_after(tmp_path, f"r31-{kind}", [fill, click], screens)
    assert got == (1, 1)


# -- one quantity reading (fractions, SI prefixes, currency signs before an
# amount, each quantity paired with its own), one field-line reading (times,
# URLs, ``,`` fields, history headers) and label units on every path (Codex
# R32) --


def _r32_proven(label: str, value: str, line: str) -> bool:
    from openadapt.transducer_obligations import _write_value_proven

    ob = CompiledFieldObligation("write:x", "write", label, value)
    return _write_value_proven(ob, f"Name: Delta Co\n{line}")


def _r32_read_back(label: str, value: str, line: str) -> bool:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    key = f"input|{label.lower()}"
    w = SavedWrite(field_key=key, value=value, commit_index=1, label=label)
    return _read_back_in(w, f"Name: Delta Co\n{line}")


@pytest.mark.parametrize(
    ("label", "value", "wrong"),
    [("Dose", "1/2 mg", "1/2 Mg"), ("Power", "5 mW", "5 MW"),
     ("Rate", "5 mmol/L/day", "5 Mmol/L/day"), ("Load", "5 kPa", "5 KPa")],
)  # fmt: skip
def test_r32_fractions_and_si_prefixes_keep_their_units_case(
    label: str, value: str, wrong: str
) -> None:
    from openadapt.transducer_quantity import _norm_value

    assert _norm_value(value) != _norm_value(wrong)
    assert not _r32_proven(label, value, f"{label}: {wrong}")
    assert _r32_proven(label, value, f"{label}: {value}")
    assert not _r32_read_back(label, value, f"{label}: {wrong}")
    assert _r32_read_back(label, value, f"{label}: {value}")
    long = f"{value} per shipment"  # long enough to be found off its label
    assert not _r32_read_back(label, long, f"Other: {wrong} per shipment")
    assert _r32_read_back(label, long, f"Other: {long}")


@pytest.mark.parametrize("shown", ["−€123.00", "-€123.00", "+€123.00", "€1,123.00",
                                   "€123.005", "- €123.00"])  # fmt: skip
def test_r32_a_currency_sign_before_an_amount_is_read_whole(shown: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("€123.00", [shown])
    assert not _r32_read_back("Total", "€123.00", f"Other: {shown}")
    assert not _r23_repeat("€123.00", f"Save Total €123.00, then save {shown}.")
    assert value_in_confirmed_writes("€123.00", ["€123.00"])
    assert _r32_read_back("Total", "€123.00", "Other: €123.00")
    assert _r23_repeat("€123.00", "Save Total €123.00, then save €123.00 again.")


def test_r32_a_unit_case_check_pairs_each_quantity_with_its_own() -> None:
    from openadapt.transducer_quantity import unit_case_conflict

    assert not _r32_proven("Dose", "5 mg", 'Dose: "5 Mg" instead of 1 mg')
    assert unit_case_conflict("5 mg", '"5 Mg" instead of 1 mg')
    note = "Load 5 Mg; unload 5 mg"
    assert not unit_case_conflict(note, note)
    assert unit_case_conflict(note, "Load 5 Mg; unload 5 Mg")
    assert _r32_proven("Notes", note, f"Notes: {note}")


@pytest.mark.parametrize("line", ["Weight (Mg): 5 mmol", "Weight: 5 kg",
                                  "Weight (Mg): 5 mW", "Weight: 5 Mg/kg/day"])  # fmt: skip
def test_r32_a_label_unit_holds_under_an_exact_or_bare_label(line: str) -> None:
    assert not _r32_proven("Weight (Mg)", "5", line)
    assert _r32_proven("Weight (Mg)", "5", "Weight (Mg): 5 Mg")
    assert _r32_proven("Weight (Mg)", "5", "Weight: 5 Mg")


def test_r32_a_compound_label_unit_reads_its_own_value() -> None:
    from openadapt.transducer_v3_runtime import _contradicts

    label = "Rate (Mg/kg/day)"
    good = f"Name: Delta Co\n{label}: 5 Mg/kg/day"
    assert _r32_read_back(label, "5", f"{label}: 5 Mg/kg/day")
    assert not _contradicts(good, label, "5")
    for shown in ("5 mg/kg/day", "5 kg"):
        assert not _r32_read_back(label, "5", f"{label}: {shown}")
        assert _contradicts(f"Name: Delta Co\n{label}: {shown}", label, "5")


def test_r32_a_compact_quantity_reads_back_on_its_own_label() -> None:
    assert _r32_read_back("Dose", "123 Mg", "Dose: 123Mg")
    assert _r32_read_back("Dose", "123 Mg", "Other: 123Mg")
    assert not _r32_read_back("Dose", "123 Mg", "Dose: 123mg")


@pytest.mark.parametrize("rest", ["call at 10:30", "see https://example.test",
                                  "mailto:team@example.test"])  # fmt: skip
def test_r32_a_time_or_url_never_ends_a_field(rest: str) -> None:
    from openadapt.transducer_obligations import _field_parts

    line = f"Notes: Ships Monday; {rest}"
    assert _field_parts(line) == [("Notes", f"Ships Monday; {rest}")]
    assert not _r32_proven("Notes", "Ships Monday", line)
    assert _r32_proven("Notes", "Ships Monday", "Notes: Ships Monday; Tag: X")


@pytest.mark.parametrize("header", ["Previous: | ", "Prior values | ", "History: | "])
def test_r32_a_history_header_never_verifies_current_state(header: str) -> None:
    assert not _r32_proven("Status", "Active", f"{header}Status: Active")
    assert _r32_proven("Status", "Active", "Status: Active | Previous Status: Old")


@pytest.mark.parametrize("line", ["Weight (Mg): 5 | Tag: X, Weight (Mg): 9",
                                  "Weight (Mg): 5, Weight (Mg): 9"])  # fmt: skip
def test_r32_a_comma_field_on_a_line_is_read_too(line: str) -> None:
    from openadapt.transducer_obligations import _field_parts

    assert ("Weight (Mg)", "9") in _field_parts(line)
    assert not _r32_proven("Weight (Mg)", "5", line)
    assert _r32_proven("Weight (Mg)", "5", "Weight (Mg): 5 | Tag: X, Note: 1,123")


@pytest.mark.parametrize(
    "label", ["Discount (%)", "Weight (Mg) per shipment in bins (kg)", "Bed #"]
)
def test_r32_a_field_after_a_bar_keeps_a_long_or_symbol_label(label: str) -> None:
    assert _r32_proven(label, "5", f"Dose: 7 | {label}: 5")
    assert not _r32_proven(label, "5", f"Dose: 7 | {label}: 9")


# -- case-kept ``mA``/``MA``, each wrong unit spelling a conflict, a currency
# sign as a unit, prefix-amount, separated-sign and unit-product boundaries,
# compact spacing on every path, one field-line reading (history headers, URL
# parameters, signed values, symbol labels, list marks, literal bars) and one
# plan, submit control and field reading for the WAL, latch and duplicate
# check (Codex R33) --


def test_r33_milliampere_and_megaampere_keep_their_case() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text
    from openadapt.transducer_quantity import _norm_value

    assert _norm_value("5 mA") != _norm_value("5 MA")
    assert not _r32_proven("Current", "5 mA", "Current: 5 MA")
    assert _r32_proven("Current", "5 mA", "Current: 5 mA")
    assert not _r32_read_back("Current", "5 mA", "Current: 5 MA")
    assert _r32_read_back("Current", "5 mA", "Current: 5 mA")

    def plan(value: str) -> str:
        field = {"selector": "#c", "name": "Current", "value": value}
        return submit_text({"type": "fill_form", "form_plan": {"fields": [field]}})

    latch = FormCommitLatch()
    latch.latch_now("k", plan("5 mA"), step_index=1, commit_index=1)
    assert latch.match("k", plan("5 MA")) is None
    assert latch.match("k", plan("5 mA")) is not None


def test_r33_any_wrong_unit_spelling_beside_the_value_conflicts() -> None:
    from openadapt.transducer_quantity import unit_case_conflict

    line = 'Dose: "5 Mg" instead of 5 mg'
    assert unit_case_conflict("5 mg", '"5 Mg" instead of 5 mg')
    assert not _r32_proven("Dose", "5 mg", line)
    note = "Load 5 Mg; unload 5 mg"
    assert not unit_case_conflict(note, note)
    assert unit_case_conflict(note, "Load 5 Mg; unload 5 Mg")
    assert _r32_proven("Dose", "5 mg", "Dose: 5 mg")


@pytest.mark.parametrize("shown", ["€5", "$5", "£5", "¥5"])
def test_r33_a_currency_amount_is_no_measurement(shown: str) -> None:
    from openadapt.transducer_quantity import _value_unit

    assert _value_unit(shown) == ("5", shown[0])
    assert not _r32_proven("Weight (Mg)", "5", f"Weight: {shown}")
    assert not _r32_proven("Weight (Mg)", "5", f"Weight (Mg): {shown}")
    assert _r32_proven("Weight (Mg)", "5", "Weight: 5 Mg")


@pytest.mark.parametrize("shown", ["€123.00k", "€123.00/kg", "€123.00M",
                                   "€123.00·kg", "€123.00%"])  # fmt: skip
def test_r33_a_prefix_amount_ends_at_its_number(shown: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("€123.00", [shown])
    assert not _r32_read_back("Total", "€123.00", f"Rate: {shown}")
    assert value_in_confirmed_writes("€123.00", ["€123.00."])
    assert _r32_read_back("Total", "€123.00", "Rate: €123.00")


@pytest.mark.parametrize("shown", ["− 123.00 €", "- 123.00 €", "+ 123.00 €"])
def test_r33_a_sign_apart_from_its_number_is_still_its_sign(shown: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("123.00 €", [shown])
    assert not _r32_read_back("Total", "123.00 €", f"Other: {shown}")
    assert value_in_confirmed_writes("123.00 €", ["123.00 €"])
    assert _r32_read_back("Total", "123.00 €", "Other: 123.00 €")


@pytest.mark.parametrize("product", ["N·m", "N⋅m", "N•m", "N*m", "N×m"])
def test_r33_a_unit_product_never_verifies_its_first_factor(product: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import _norm_value

    assert not value_in_confirmed_writes("125.0 N", [f"125.0 {product}"])
    assert not _r32_read_back("Torque", "125.0 N", f"Other: 125.0 {product}")
    assert not _r32_proven("Torque", "125.0 N", f"Torque: 125.0 {product}")
    assert value_in_confirmed_writes(f"125.0 {product}", [f"125.0 {product}"])
    assert _r32_read_back("Torque", "125.0 N", "Other: 125.0 N")
    assert _norm_value(f"125.0 {product}") != _norm_value(f"125.0 {product.lower()}")


def test_r33_a_compact_quantity_matches_on_every_path() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    assert _r32_proven("Dose", "123 Mg", "Dose: 123Mg")
    assert not _r32_proven("Dose", "123 Mg", "Dose: 123mg")
    assert _r32_read_back("Dose", "123 Mg", "Dose: 123Mg")

    def plan(value: str) -> str:
        field = {"selector": "#d", "name": "Dose", "value": value}
        return submit_text({"type": "fill_form", "form_plan": {"fields": [field]}})

    latch = FormCommitLatch()
    latch.latch_now("k", plan("123 Mg"), step_index=1, commit_index=1)
    assert latch.match("k", plan("123Mg")) is not None
    assert latch.match("k", plan("123mg")) is None


@pytest.mark.parametrize("header", ["Previous: | ", "Prior values | ", "History: | "])
def test_r33_the_runtime_reads_no_history_header_as_current(header: str) -> None:
    assert not _r32_read_back("Status", "Active", f"{header}Status: Active")
    assert _r32_read_back("Status", "Active", "Status: Active | Previous Status: Old")


def test_r33_a_urls_semicolon_parameter_stays_in_its_value() -> None:
    from openadapt.transducer_obligations import _field_parts

    url = "https://example.test/item;version=2"
    line = f"Notes: Open {url}"
    assert _field_parts(line) == [("Notes", f"Open {url}")]
    short = "Open https://example.test/item"
    assert not _r32_proven("Notes", short, line)
    assert not _r32_read_back("Notes", short, line)
    assert _r32_proven("Notes", f"Open {url}", line)
    assert _r32_read_back("Notes", f"Open {url}", line)
    assert _r32_proven("Notes", short, f"Notes: {short}; Tag: X")


@pytest.mark.parametrize(
    ("label", "line"),
    [("Total", "Total: 5 | Total:-1"), ("Total", "Total: 5 | Total:−1"),
     ("% Complete", "% Complete: 5 | % Complete: 9"),
     ("# Units", "# Units: 5 | # Units: 9")],
)  # fmt: skip
def test_r33_a_signed_value_or_symbol_label_is_another_field(
    label: str, line: str
) -> None:
    assert not _r32_proven(label, "5", line)
    assert not _r32_read_back(label, "5", line)
    assert _r32_proven(label, "5", f"{label}: 5 | Tag: call at 10:30")
    assert _r32_read_back(label, "5", f"{label}: 5")


@pytest.mark.parametrize("mark", ["1. ", "2) ", "- ", "• "])
def test_r33_a_list_mark_never_hides_a_field(mark: str) -> None:
    from openadapt.transducer_obligations import _field_parts

    line = f"Total: 5 | {mark}Total: 9"
    assert ("Total", "9") in _field_parts(line)
    assert not _r32_proven("Total", "5", line)
    assert not _r32_read_back("Total", "5", line)


def test_r33_a_literal_bar_stays_in_its_value() -> None:
    from openadapt.transducer_obligations import _field_parts

    line = "Notes: Ready | on hold"
    assert _field_parts(line) == [("Notes", "Ready | on hold")]
    assert not _r32_proven("Notes", "Ready", line)
    assert not _r32_read_back("Notes", "Ready", line)
    assert _r32_proven("Notes", "Ready | on hold", line)
    assert _r32_read_back("Notes", "Ready | on hold", line)
    assert _r32_proven("Notes", "Ready", "Notes: Ready | Tag: X")


def _r33_plan(where: str, submit: str = "Save", value: str = "5") -> dict[str, Any]:
    plan = {"fields": [{"selector": "#a", "name": "Dose", "value": value}],
            "submit_selector": submit}  # fmt: skip
    action: dict[str, Any] = {"type": "fill_form", "is_commit": True}
    if where == "flat":
        return {**action, "raw_action": {}, **plan}
    if where == "outer":
        return {**action, "raw_action": {}, "form_plan": plan}
    return {**action, "raw_action": {"form_plan": plan}}


def test_r33_one_plan_has_one_wal_fingerprint_however_given() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    prints = {_commit_fingerprint(_r33_plan(w)) for w in ("flat", "outer", "raw")}
    assert len(prints) == 1
    as_kind = {**_r33_plan("raw"), "type": "form_plan"}
    assert _commit_fingerprint(as_kind) in prints
    assert _commit_fingerprint(_r33_plan("raw", value="7")) not in prints
    assert _commit_fingerprint(_r33_plan("raw", submit="#publish")) not in prints


def test_r33_an_empty_raw_plan_on_a_click_keeps_its_point() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    def click(x: int) -> dict[str, Any]:
        return {"type": "click", "raw_action": {"is_commit": True, "form_plan": {}},
                "x": x, "y": 120}  # fmt: skip

    assert _commit_fingerprint(click(120)) != _commit_fingerprint(click(800))
    assert _commit_fingerprint(click(120)) == _commit_fingerprint(click(125))


def test_r33_a_draft_save_never_blocks_publishing() -> None:
    def plan(submit: str) -> dict[str, Any]:
        field = {"selector": "#d", "name": "A", "value": "5"}
        return {"type": "fill_form", "is_commit": True,
                "raw_action": {"form_plan": {"fields": [field],
                                             "submit_selector": submit}}}  # fmt: skip

    def screen(value: str) -> dict[str, Any]:
        buttons = [{"selector": s, "tag": "button", "text": t}
                   for s, t in (("#save-draft", "Save draft"), ("#publish", "Publish"))]  # fmt: skip
        return _screen(_input("#d", "A", value), *buttons)

    for second, duplicate in (("#publish", False), ("#save-draft", True)):
        tr = SimplexTransducer(
            _Agent([plan("#save-draft")] + [{"type": "click"}] * 3),
            pinned={"name": "Delta Co"},
            config=SupervisorConfig(require_fresh_view_for_saves=False),
        )
        name = f"r33-draft-{second}"
        tr.act(screen(""), _task(name))  # save to #save-draft
        tr.act(screen("5"), _task(name))
        found = tr._v3.duplicate_of(
            tr.get_state("r", name), _task(name), plan(second), screen("5")
        )
        assert (found is not None) is duplicate, second


def test_r33_a_submit_control_keeps_its_case_and_one_plan_kind() -> None:
    from openadapt.transducer_fact_ledger import submit_control_key

    def key(kind: str, submit: str) -> str:
        return submit_control_key({**_r33_plan("raw", submit=submit), "type": kind})

    assert key("fill_form", "#save") != key("fill_form", "#SAVE")
    assert key("fill_form", "#save") == key("form_plan", "#save")
    click = {"type": "click", "target_name": "#Save"}
    assert submit_control_key(click) != submit_control_key(
        {"type": "click", "target_name": "#save"}
    )


def test_r33_a_shadowed_flat_field_is_never_submitted_text() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    def plan(value: str) -> str:
        flat = [{"selector": "#a", "name": "A", "value": "0"}]
        nested = {"fields": [{"selector": "#a", "name": "A", "value": value}]}
        return submit_text({"type": "fill_form", "fields": flat,
                            "raw_action": {"form_plan": nested}})  # fmt: skip

    assert "0" not in plan("-5").split()
    latch = FormCommitLatch()
    latch.latch_now("k", plan("-5"), step_index=1, commit_index=1)
    assert latch.match("k", plan("+5")) is None
    assert latch.match("k", plan("-5")) is not None


# -- one submit control per DOM id, URLs never a field, a quantity's suffix and
# an empty field never proving its value, spaced unit operators, one WAL
# fingerprint and submit control for a plan however given and across a
# restart, history never contradicting, an en-dash sign and one signed
# currency amount (Codex R34) --


def _r34_plan(submit: str, dom_id: str = "", where: str = "raw") -> dict[str, Any]:
    plan = {"fields": [{"selector": "#s", "name": "Status", "value": "Active"}],
            "submit_selector": submit, "submit_dom_id": dom_id}  # fmt: skip
    if where == "outer":
        return {"type": "fill_form", "is_commit": True, "raw_action": {},
                "form_plan": plan}  # fmt: skip
    return {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}


def _r34_screen(value: str) -> dict[str, Any]:
    buttons = [{"selector": s, "tag": "button", "text": t, "id": s.strip("#")}
               for s, t in (("#save", "Save"), ("#save-draft", "Save draft"),
                            ("#publish", "Publish"))]  # fmt: skip
    return _screen(_input("#s", "Status", value), *buttons)


def test_r34_one_dom_id_is_one_submit_control_whatever_its_selector() -> None:
    from openadapt.transducer_fact_ledger import submit_control_key
    from openadapt.transducer_v3_runtime import _other_submit

    assert not _other_submit(("#save", "save"), ("[id=save]", "save"))
    assert _other_submit(("#save", "save"), ("#save", "publish"))
    assert _other_submit(("#save", ""), ("#publish", ""))
    assert not _other_submit(("#save", "save"), ("#save", ""))
    a = submit_control_key(_r34_plan("#save", "save"))
    assert a == submit_control_key(_r34_plan("[id=save]", "save"))
    assert a != submit_control_key(_r34_plan("#save", "publish"))
    assert submit_control_key(_r34_plan("#save")) != submit_control_key(
        _r34_plan("#publish")
    )
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save", "save")] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r34-dom-id"
    tr.act(_r34_screen(""), _task(name))  # save via #save
    tr.act(_r34_screen("Active"), _task(name))
    found = tr._v3.duplicate_of(
        tr.get_state("r", name),
        _task(name),
        _r34_plan("[id=save]", "save"),
        _r34_screen("Active"),
    )
    assert found is not None


def test_r34_a_urls_parameter_never_verifies_an_absent_field() -> None:
    line = "Link: https://example.test/item;version=2"
    assert not _r32_proven("Version", "2", line)
    assert not _r32_read_back("Version", "2", line)
    assert _r32_proven("Version", "2", f"Version: 2 | {line}")
    assert _r32_read_back("Version", "2", f"Version: 2 | {line}")
    url = "https://example.test/item;version=2"
    assert _r32_proven("Link", url, line)
    assert _r32_read_back("Link", url, line)


@pytest.mark.parametrize("shown", ["€123.00%", "€123.00k", "€123.00/kg",
                                   "€123.00 / kg"])  # fmt: skip
def test_r34_an_amount_with_a_suffix_never_proves_the_amount(shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not _r32_proven("Total", "€123.00", f"Total: {shown}")
    assert not field_value_matches("€123.00", shown)
    assert _r32_proven("Total", "€123.00", "Total: €123.00")


@pytest.mark.parametrize("expected", [".", "-", "/"])
def test_r34_an_empty_field_never_proves_a_punctuation_value(expected: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not _r32_proven("Delimiter", expected, "Delimiter:")
    assert not field_value_matches(expected, "")
    assert not field_value_matches(expected, "x")
    assert field_value_matches(expected, expected)
    assert _r32_proven("Delimiter", expected, f"Delimiter: {expected}")


@pytest.mark.parametrize(
    ("value", "shown"),
    [("125.0 N", "125.0 N · m"), ("€123.00", "€123.00 / kg"),
     ("125.0 N", "125.0 N * s"), ("5 mg", "5 mg / day"), ("€5", "€5 / month")],
)  # fmt: skip
def test_r34_a_spaced_unit_operator_still_joins_the_unit(
    value: str, shown: str
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes(value, [shown])
    assert not _r32_read_back("Other", value, f"Note: {shown}")
    assert value_in_confirmed_writes(value, [value])


@pytest.mark.parametrize("prose", ["125.0 N / next line", "125.0 N / other",
                                   "125.0 N · oral", "125.0 N • Route: x"])  # fmt: skip
def test_r34_a_spaced_slash_before_prose_ends_the_quantity(prose: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert value_in_confirmed_writes("125.0 N", [prose])


def test_r34_an_empty_raw_action_never_changes_a_plans_fingerprint() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    plan = {"fields": [{"selector": "#a", "name": "Dose", "value": "5"}],
            "submit_selector": "Save"}  # fmt: skip
    flat = {"type": "fill_form", "is_commit": True, **plan}
    assert _commit_fingerprint(flat) == _commit_fingerprint({**flat, "raw_action": {}})
    other = {**flat, "fields": [{"selector": "#a", "name": "Dose", "value": "7"}]}
    assert _commit_fingerprint(flat) != _commit_fingerprint(other)


def test_r34_a_raw_type_never_hides_a_clicks_point() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    def click(x: int) -> dict[str, Any]:
        raw = {"type": "click", "is_commit": True, "form_plan": {}}
        return {"type": "click", "raw_action": raw, "x": x, "y": 120}

    assert _commit_fingerprint(click(120)) != _commit_fingerprint(click(800))
    assert _commit_fingerprint(click(120)) == _commit_fingerprint(click(125))


def test_r34_a_restart_keeps_an_outer_plans_submit_control(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    for second, duplicate in (("#publish", False), ("#save-draft", True)):
        wal = tmp_path / f"wal-{second.strip('#')}.jsonl"
        pinned, name = {"name": "Delta Co"}, f"r34-restart-{second}"
        config = SupervisorConfig(require_fresh_view_for_saves=False)
        first = SimplexTransducer(
            _Agent([_r34_plan("#save-draft", where="outer")]),
            pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
        )  # fmt: skip
        first.act(_r34_screen(""), _task(name))  # save, then the crash
        again = SimplexTransducer(
            _Agent([{"type": "click"}] * 3),
            pinned=pinned, config=config, wal=WriteAheadSagaLog(wal),
        )  # fmt: skip
        again.act(_r34_screen("Active"), _task(name))
        found = again._v3.duplicate_of(
            again.get_state("r", name),
            _task(name),
            _r34_plan(second, where="outer"),
            _r34_screen("Active"),
        )
        assert (found is not None) is duplicate, second


def test_r34_history_never_contradicts_the_current_value() -> None:
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save")] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    name = "r34-history"
    tr.act(_r34_screen(""), _task(name))  # save
    state = tr.get_state("r", name)
    text = "Name: Delta Co\nStatus: Active | Previous: | Status: Inactive"
    tr._v3.mark_read_back(state, text)
    (w,) = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert w.read_back and not w.contradicted
    tr._v3.mark_read_back(state, "Name: Delta Co\nStatus: Inactive")
    assert w.contradicted and not w.read_back
    assert _r32_read_back("Status", "Active", "Status: Active | Previous: | Status: X")


def test_r34_an_en_dash_apart_from_its_number_is_its_sign() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("123.00 €", ["– 123.00 €"])
    assert not _r32_read_back("Total", "123.00 €", "Other: – 123.00 €")
    assert value_in_confirmed_writes("123.00 €", ["Total — 123.00 €"])


@pytest.mark.parametrize("shown", ["€-123.00", "−€123.00", "€−123.00",
                                   "–€123.00"])  # fmt: skip
def test_r34_a_signed_amount_reads_one_way(shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_quantity import _norm_value, quantity_count

    assert field_value_matches("-€123.00", shown)
    assert quantity_count("-€123.00", shown) == 1
    assert quantity_count(shown, "Total: -€123.00") == 1
    assert _norm_value(shown) == _norm_value("-€123.00")
    assert not field_value_matches("€123.00", shown)
    assert quantity_count("€123.00", shown) == 0


@pytest.mark.parametrize(("expected", "shown"), [("$5", "$5.00"), ("€123", "€123.00")])
def test_r34_an_amounts_own_decimals_still_match(expected: str, shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert field_value_matches(expected, shown)


def test_r34_entry_points_refuse_the_repros(tmp_path: Path) -> None:
    from openadapt.simplex_transducer import WriteAheadSagaLog

    def diff(label: str, value: str, line: str) -> bool:
        ob = CompiledFieldObligation("write:x", "write", label, value)
        text = f"Name: Delta Co\n{line}"
        return diff_readback_against_obligations([ob], text).all_verified

    assert not diff("Version", "2", "Link: https://example.test/item;version=2")
    assert not diff("Total", "€123.00", "Total: €123.00%")
    assert not diff("Delimiter", ".", "Delimiter:")
    assert diff("Total", "€123.00", "Total: €123.00")
    wal = WriteAheadSagaLog(tmp_path / "wal.jsonl")
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save", "save"), _r34_plan("[id=save]", "save")]
               + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=wal,
    )  # fmt: skip
    for value in ("", "Active", "Active", "Active"):
        tr.act(_r34_screen(value), _task("r34-act"))
    assert len(wal.commits_for("r", "r34-act")) == 1


# -- a spaced compound unit's case, a concentration's denominator, a suffix
# after an amount's own decimals, an em dash as prose, a signed amount below
# its label, URLs never read as fields and their paths' case kept, a click's
# point beside raw metadata, history never stored as a contradiction, two
# submit controls never duplicates, a punctuation value and an amount's
# decimals on the runtime path (Codex R35) --


@pytest.mark.parametrize(("value", "wrong"), [("5 mg / kg", "5 Mg / kg"),
                                              ("5 N · m", "5 n · m")])  # fmt: skip
def test_r35_a_spaced_compound_unit_keeps_its_case(value: str, wrong: str) -> None:
    assert not _r32_proven("Rate", value, f"Rate: {wrong}")
    assert not _r32_read_back("Rate", value, f"Rate: {wrong}")
    assert _r32_proven("Rate", value, f"Rate: {value}")
    assert _r32_read_back("Rate", value, f"Rate: {value}")


@pytest.mark.parametrize("shown", ["5 mg / 100 mL", "5 mg/100 mL", "5 mg / 2.5 L"])
def test_r35_a_concentration_never_proves_its_dose(shown: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("5 mg", [shown])
    assert value_in_confirmed_writes("5 mg", ["5 mg / 100 patients said x"])


@pytest.mark.parametrize("shown", ["$5.00%", "$5.00k", "$5.00/kg", "$5.00 / kg"])
def test_r35_a_suffix_after_an_amounts_decimals_refuses_it(shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not _r32_proven("Total", "$5", f"Total: {shown}")
    assert not field_value_matches("$5", shown)
    assert not _r32_read_back("Total", "$5", f"Total: {shown}")


def test_r35_an_em_dash_is_never_an_amounts_sign() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import _norm_value

    assert not value_in_confirmed_writes("-€123.00", ["Total — €123.00"])
    assert value_in_confirmed_writes("€123.00", ["Total — €123.00"])
    assert _norm_value("—€123.00") != _norm_value("-€123.00")
    assert value_in_confirmed_writes("-€123.00", ["Total – €123.00"])


@pytest.mark.parametrize("sign", ["–", "-", "−"])
def test_r35_a_signed_amount_below_its_label_keeps_its_sign(sign: str) -> None:
    assert not _r32_read_back("Total", "123.00 €", f"Total:\n{sign} 123.00 €")
    assert not _r32_proven("Total", "123.00 €", f"Total:\n{sign} 123.00 €")
    assert _r32_read_back("Notes", "Ships Monday", "Notes:\n- Ships Monday")


def test_r35_a_url_never_reads_as_a_field_when_a_url_is_expected() -> None:
    line = "Link: https://example.test/item;next=https://other.test"
    assert not _r32_proven("Next", "https://other.test", line)
    assert not _r32_read_back("Next", "https://other.test", line)
    url = "https://example.test/item;next=https://other.test"
    assert _r32_proven("Link", url, line)
    assert _r32_read_back("Link", url, line)
    assert _r32_proven(
        "Next", "https://other.test", f"Next: https://other.test | {line}"
    )


def test_r35_a_fallback_search_never_reads_inside_a_url() -> None:
    line = "Link: https://example.test/item?version=123456"
    assert not _r32_read_back("Version", "123456", line)
    assert not _r32_proven("Version", "123456", line)
    assert _r32_read_back("Version", "123456", f"Build 123456 | {line}")


def test_r35_a_urls_path_keeps_its_case() -> None:
    assert not _r32_proven("Link", "https://a.test/Case", "Link: https://a.test/case")
    assert not _r32_read_back(
        "Link", "https://a.test/Case", "Link: https://a.test/case"
    )
    assert _r32_proven("Link", "https://a.test/Case", "Link: HTTPS://A.TEST/Case")
    assert _r32_read_back("Link", "https://a.test/Case", "Link: HTTPS://A.TEST/Case")
    assert not _r32_proven("Link", "https://a.test/x?q=A", "Link: https://a.test/x?q=a")


def test_r35_raw_metadata_never_hides_a_clicks_point() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    raw = {"type": "click", "is_commit": True, "form_plan": {}, "button": "left",
           "modifiers": [], "click_count": 1}  # fmt: skip
    a = {"type": "click", "x": 120, "y": 120, "raw_action": raw}
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "x": 800})
    assert _commit_fingerprint(a) == _commit_fingerprint({**a, "x": 125})
    sel = {"type": "click", "x": 120, "y": 120,
           "raw_action": {**raw, "selector": "#save"}}  # fmt: skip
    assert _commit_fingerprint(sel) == _commit_fingerprint({**sel, "x": 800})


def test_r35_history_is_never_stored_as_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save")] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            require_fresh_view_for_saves=False, enable_obligation_compiler=True
        ),
    )
    name = "r35-history"
    task = {**_task(name), "instruction": "Open the record named 'Delta Co' and "
            "set Status to 'Active'. Save it."}  # fmt: skip
    tr.act(_r34_screen(""), task)  # save
    state = tr.get_state("r", name)
    assert any(ob.kind == "write" for ob in tr._v3.ep(state).obligations)
    text = "Name: Delta Co\nStatus: Active | Previous: | Status: Inactive"
    tr._v3.mark_read_back(state, text)
    (w,) = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert w.read_back
    assert not tr._v3.has_contradiction(state)
    tr._v3.mark_read_back(state, "Name: Delta Co\nStatus: Inactive")
    assert tr._v3.has_contradiction(state)


def test_r35_two_submit_controls_are_never_duplicate_commits() -> None:
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save-draft"), _r34_plan("#publish")]
               + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )  # fmt: skip
    name = "r35-two-controls"
    for value in ("", "Active", "Active"):
        tr.act(_r34_screen(value), _task(name))
    state = tr.get_state("r", name)
    assert len(tr._v3.ep(state).commit_submits) == 2
    assert not tr._v3.has_duplicate_commits(state, _task(name))


@pytest.mark.parametrize(("expected", "shown"), [(".", "!"), ("-", "/"), (".", "x")])
def test_r35_a_punctuation_value_reads_back_exactly(expected: str, shown: str) -> None:
    assert not _r32_read_back("Delimiter", expected, f"Delimiter: {shown}")
    assert not _r32_proven("Delimiter", expected, f"Delimiter: {shown}")
    assert _r32_read_back("Delimiter", expected, f"Delimiter: {expected}")


@pytest.mark.parametrize(("expected", "shown"), [("$5", "$5.00"), ("€123", "€123.00"),
                                                 ("$5.00", "$5")])  # fmt: skip
def test_r35_an_amounts_decimals_read_back_on_the_runtime(
    expected: str, shown: str
) -> None:
    from openadapt.transducer_v3_runtime import _contradicts

    assert _r32_proven("Total", expected, f"Total: {shown}")
    assert _r32_read_back("Total", expected, f"Total: {shown}")
    assert not _contradicts(f"Name: Delta Co\nTotal: {shown}", "Total", expected)
    assert not _r32_read_back("Total", expected, "Total: $5.01")
    assert not _r32_read_back("Total", expected, f"Total: {shown}%")


# -- a pin never read inside a URL, a concentration's every part in its own
# case and never a quantity alone, a suffix after an amount however its
# decimals are spelled, a leading-decimal amount's sign below its label, one
# URL reading (standalone, its path's case kept) on every path, history never
# stored by a saved screen, a bare role never a click's target, and
# punctuation read exactly (Codex R36) --


def test_r36_a_pin_inside_a_url_names_no_record() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"record_id": "123456"}
    assert not _shows_pins("Related link: https://records.test/view?id=123456", pins)
    assert _shows_pins("Record 123456 | https://records.test/view?id=123456", pins)
    url = "https://records.test/view?id=1"
    assert _shows_pins(f"Link: {url}", {"url": url})


def test_r36_a_concentrations_numerator_keeps_its_case() -> None:
    from openadapt.transducer_quantity import _norm_value

    value = "5 mg / 100 mL"
    assert _norm_value(value) != _norm_value("5 Mg / 100 mL")
    assert _norm_value(value) != _norm_value("5 mg / 100 ML")
    assert not _r32_read_back("Rate", value, "Rate: 5 Mg / 100 mL")
    assert not _r32_proven("Rate", value, "Rate: 5 Mg / 100 mL")
    assert _r32_read_back("Rate", value, f"Rate: {value}")
    assert _r32_proven("Rate", value, f"Rate: {value}")


@pytest.mark.parametrize(("value", "shown"), [("5 mg", "5 mg / .5 L"),
                                              ("100 mL", "5 mg / 100 mL"),
                                              ("100 mL", "5 mg/ 100 mL"),
                                              ("$5", "$5 / 2 kg")])  # fmt: skip
def test_r36_a_part_of_a_concentration_is_no_quantity_alone(
    value: str, shown: str
) -> None:
    from openadapt.transducer_quantity import quantity_count

    assert quantity_count(value, shown) == 0
    assert quantity_count(value, f"Volume {value} | Rate {shown}") == 1
    assert quantity_count("100 mL", "Notes / 100 mL") == 1


@pytest.mark.parametrize(("value", "shown"), [("$5.00", "$5%"), ("$5", "$5.00%"),
                                              ("$5", "$5.00 %"), ("$5", "$5 %"),
                                              ("$5.00", "$5 %")])  # fmt: skip
def test_r36_a_suffix_refuses_an_amount_however_its_decimals_read(
    value: str, shown: str
) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_quantity import quantity_count

    assert not field_value_matches(value, shown)
    assert quantity_count(value, shown) == 0
    assert not _r32_proven("Total", value, f"Total: {shown}")
    assert not _r32_read_back("Total", value, f"Total: {shown}")
    assert field_value_matches(value, "$5.00")
    assert quantity_count(value, "$5 per item") == 1


@pytest.mark.parametrize("sign", ["–", "-", "−"])
def test_r36_a_leading_decimal_amount_below_its_label_keeps_its_sign(
    sign: str,
) -> None:
    assert not _r32_read_back("Total", "$.50", f"Total:\n{sign} $.50")
    assert not _r32_proven("Total", "$.50", f"Total:\n{sign} $.50")
    assert _r32_read_back("Total", "$.50", "Total:\n$.50")


def test_r36_the_runtime_fallback_reads_a_url_standalone_and_cased() -> None:
    nested = "Link: https://example.test/item?next=https://other.test"
    assert not _r32_read_back("Next", "https://other.test", nested)
    assert not _r32_proven("Next", "https://other.test", nested)
    assert not _r32_read_back("Link", "https://a.test/Case", "Open https://a.test/case")
    assert not _r32_proven("Link", "https://a.test/Case", "Open https://a.test/case")
    assert _r32_read_back("Link", "https://a.test/Case", "Open HTTPS://A.TEST/Case")
    assert _r32_read_back("Link", "https://a.test/Case", "(see https://a.test/Case).")
    assert _r32_read_back(
        "Next", "https://other.test", f"Go https://other.test | {nested}"
    )


def test_r36_a_quantity_in_a_url_keeps_its_query_cased() -> None:
    from openadapt.transducer_quantity import _norm_value

    url = "https://a.test/x?size=5MB&Mode=A"
    assert _norm_value(url) != _norm_value("https://a.test/x?size=5MB&Mode=a")
    assert _norm_value(url) == _norm_value("HTTPS://A.TEST/x?size=5MB&Mode=A")
    assert _norm_value("Size 5 MB at " + url) != _norm_value("size 5 mb at " + url)


def test_r36_reopened_writes_and_the_latch_keep_a_urls_path_case() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    url = "https://a.test/Case"
    assert not value_in_confirmed_writes(url, ["https://a.test/case"])
    assert value_in_confirmed_writes(url, ["HTTPS://A.TEST/Case"])
    assert value_in_confirmed_writes(url, ["Saved: see https://a.test/Case."])
    assert not value_in_confirmed_writes(url, ["https://b.test/?next=" + url])
    act = {"type": "type", "text": url, "selector": "#link"}
    for text in (url, submit_text(act)):
        latch = FormCommitLatch()
        latch.latch_now("#link", text, step_index=1, commit_index=1)
        assert latch.match("#link", text.replace("/Case", "/case")) is None
        assert latch.match("#link", text.replace("https://a", "HTTPS://A"))


def test_r36_a_saved_screen_never_stores_history_as_a_contradiction() -> None:
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save")] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            require_fresh_view_for_saves=False, enable_obligation_compiler=True
        ),
    )
    name = "r36-history"
    task = {**_task(name), "instruction": "Open the record named 'Delta Co' and "
            "set Status to 'Active'. Save it."}  # fmt: skip
    tr.act(_r34_screen(""), task)  # save
    state = tr.get_state("r", name)
    assert any(ob.kind == "write" for ob in tr._v3.ep(state).obligations)
    text = "Name: Delta Co\nStatus: Active | Previous: | Status: Inactive"
    tr.act(_screen(text=text), task)
    assert not tr._v3.has_contradiction(state)
    tr.act(_screen(text="Name: Delta Co\nStatus: Inactive"), task)
    assert tr._v3.has_contradiction(state)


def test_r36_a_bare_role_never_hides_a_clicks_point() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "x": 120, "y": 120, "raw_action": {"role": "button"}}
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "x": 800})
    b = {**a, "raw_action": {"target_role": "button"}}
    assert _commit_fingerprint(b) != _commit_fingerprint({**b, "x": 800})
    named = {**a, "raw_action": {"role": "button", "name": "Save"}}
    assert _commit_fingerprint(named) == _commit_fingerprint({**named, "x": 800})


@pytest.mark.parametrize(("expected", "shown"), [("/", "/!"), ("--", "--."),
                                                 ("/", "!/")])  # fmt: skip
def test_r36_punctuation_with_more_punctuation_is_another_value(
    expected: str, shown: str
) -> None:
    assert not _r32_read_back("Delimiter", expected, f"Delimiter: {shown}")
    assert not _r32_proven("Delimiter", expected, f"Delimiter: {shown}")
    assert _r32_read_back("Delimiter", expected, f"Delimiter: {expected}")
    assert _r32_proven("Delimiter", expected, f"Delimiter: {expected}")


# -- a tight concentration's every unit in its own case, a fractional
# denominator and a compound numerator, a unit beside an amount's number, a
# URL pin read standalone and cased, URLs never spaced or folded for a
# repeat, a URL's query punctuation and in-place case, punctuation and URLs
# on reopened writes and the latch, an empty target name, an indented
# history block, and a value below its label (Codex R37) --


@pytest.mark.parametrize("wrong", ["5 Mg/100 mL", "5 mg/100 ML"])
def test_r37_a_tight_concentration_keeps_each_units_case(wrong: str) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_quantity import _norm_value

    assert not field_value_matches("5 mg/100 mL", wrong)
    assert _norm_value("5 mg/100 mL") != _norm_value(wrong)
    assert field_value_matches("5 mg/100 mL", "5 mg/100 mL")
    assert not _r32_proven("Rate", "5 mg/100 mL", f"Rate: {wrong}")
    assert _r32_proven("Rate", "5 mg/100 mL", "Rate: 5 mg/100 mL")


@pytest.mark.parametrize(("value", "shown"), [("123 mg", "123 mg / 1/2 L"),
                                              ("100 mL", "5 kg·m / 100 mL"),
                                              ("100 mL", "5 N * m / 100 mL")])  # fmt: skip
def test_r37_a_fraction_or_compound_part_is_no_quantity_alone(
    value: str, shown: str
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes(value, [shown])
    assert value_in_confirmed_writes(value, [f"{value} | Rate {shown}"])
    assert value_in_confirmed_writes("100 mL", ["Notes / 100 mL"])


@pytest.mark.parametrize("shown", ["5%", "5 %", "5 mg", "5 kg", "5 €", "€5.00"])
def test_r37_an_amount_never_reads_as_its_number_with_another_unit(
    shown: str,
) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches("$5.00", shown)
    assert not _r32_proven("Total", "$5.00", f"Total: {shown}")
    assert field_value_matches("$5.00", "$5")
    assert field_value_matches("$5.00", "$5.00")


def test_r37_a_url_pin_reads_standalone_and_cased() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pin = {"url": "https://a.test/Case"}
    assert not _shows_pins("URL: https://a.test/case", pin)
    assert not _shows_pins("https://b.test/?next=https://a.test/Case", pin)
    assert not _shows_pins("Link https://a.test/Case | URL: https://a.test/case", pin)
    assert _shows_pins("URL: HTTPS://A.TEST/Case", pin)
    assert _shows_pins("Saved (see https://a.test/Case).", pin)


def test_r37_a_quantity_inside_a_url_is_never_spaced() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text
    from openadapt.transducer_quantity import spaced_quantities

    url = "https://a.test/x?size=5MB&Mode=A"
    assert spaced_quantities(url) == url
    assert spaced_quantities(f"Dose 5mg at {url}") == f"Dose 5 mg at {url}"
    act = {"type": "type", "text": url, "selector": "#link"}
    latch = FormCommitLatch()
    latch.latch_now("#link", submit_text(act), step_index=1, commit_index=1)
    other = {**act, "text": url.replace("Mode=A", "Mode=a")}
    assert latch.match("#link", submit_text(other)) is None
    assert latch.match("#link", submit_text(act))


def test_r37_a_repeat_counts_a_urls_own_case() -> None:
    url = "https://a.test/Case"
    assert not _r23_repeat(url, f"Save {url} then https://a.test/case")
    assert not _r23_repeat(url, f"Save {url} then {url}s")
    assert _r23_repeat(url, f"Save {url} then {url} again.")


def test_r37_a_urls_query_punctuation_is_part_of_it() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_obligations import field_value_matches

    url = "https://a.test/filter?op=!"
    assert not value_in_confirmed_writes(url, ["https://a.test/filter?op="])
    assert not value_in_confirmed_writes("https://a.test/filter?op=", [url])
    assert value_in_confirmed_writes("https://a.test/", ["see https://a.test/."])
    assert not field_value_matches(url, "https://a.test/filter?op=")
    assert not _r32_proven("Link", url, "Link: https://a.test/filter?op=")
    assert not _r32_read_back("Link", url, "Link: https://a.test/filter?op=")
    assert value_in_confirmed_writes(url, [url])
    assert _r32_proven("Link", url, f"Link: {url}")
    assert value_in_confirmed_writes(
        "https://a.test/Case", ["See https://a.test/Case!"]
    )


def test_r37_text_around_a_url_compares_with_the_url_in_place() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    value = "Open https://a.test/Case"
    assert not value_in_confirmed_writes(
        value, ["Open https://a.test/case (see https://a.test/Case)"]
    )
    assert not value_in_confirmed_writes(value, ["Open https://a.test/Case/x"])
    assert value_in_confirmed_writes(value, ["OPEN HTTPS://A.TEST/Case."])
    assert value_in_confirmed_writes(value, ["Then open https://a.test/Case now"])


def test_r37_reopened_writes_read_punctuation_exactly_and_never_inside_a_url() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("/", ["/!"])
    assert value_in_confirmed_writes("/", [" / "])
    assert not value_in_confirmed_writes("123456", ["https://a.test/?id=123456"])
    assert value_in_confirmed_writes("123456", ["ID 123456 at https://a.test/?id=1"])


def test_r37_the_latch_reads_punctuation_exactly() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, submit_text

    act = {"type": "type", "text": "/", "dom_id": "delimiter"}
    latch = FormCommitLatch()
    latch.latch_now("k", submit_text(act), step_index=0, commit_index=0)
    assert latch.match("k", submit_text({**act, "text": "/!"})) is None
    assert latch.match("k", submit_text(act))


@pytest.mark.parametrize("field", ["target_name", "selector", "dom_id"])
def test_r37_an_empty_target_never_hides_a_clicks_point(field: str) -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "x": 120, "y": 120, field: " ",
         "raw_action": {"role": "button"}}  # fmt: skip
    a[field] = "" if field == "target_name" else " "
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "x": 800})
    named = {**a, "target_name": "Save"}
    assert _commit_fingerprint(named) == _commit_fingerprint({**named, "x": 800})


def test_r37_an_indented_history_block_is_never_the_field() -> None:
    from openadapt.transducer_fields import current_fields

    block = "Name: Delta Co\nStatus: Active\nHistory:\n  Status: Inactive"
    assert "Inactive" not in current_fields(block)
    assert _r32_proven("Status", "Active", block.split("\n", 1)[1])
    assert _r32_read_back("Status", "Active", block.split("\n", 1)[1])
    listed = "Status: Active\nAudit log:\n- Status: Inactive"
    assert _r32_proven("Status", "Active", listed)
    after = "Status: Active\nHistory:\n  Status: Inactive\n\nStatus: Pending"
    assert not _r32_proven("Status", "Active", after)
    tr = SimplexTransducer(
        _Agent([_r34_plan("#save")] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(
            require_fresh_view_for_saves=False, enable_obligation_compiler=True
        ),
    )
    name = "r37-history-block"
    task = {**_task(name), "instruction": "Open the record named 'Delta Co' and "
            "set Status to 'Active'. Save it."}  # fmt: skip
    tr.act(_r34_screen(""), task)  # save
    state = tr.get_state("r", name)
    tr.act(_screen(text=block), task)
    assert not tr._v3.has_contradiction(state)
    tr.act(_screen(text="Name: Delta Co\nStatus: Inactive"), task)
    assert tr._v3.has_contradiction(state)


def test_r37_a_value_below_its_label_is_the_fields() -> None:
    from openadapt.transducer_obligations import _field_parts

    assert ("Total", "– $.50") in _field_parts("Total:\n– $.50")
    assert _r32_proven("Total", "– $.50", "Total:\n– $.50")
    assert not _r32_proven("Total", "$.50", "Total:\n– $.50")
    assert _r32_proven("Notes", "Ships Monday", "Notes:\n• Ships Monday")
    assert ("Dose", "") in _field_parts("Dose:\nStatus: Active")
    assert not _r32_proven("Status", "Active", "Status:\nInactive")


# R38) --


def test_r38_a_history_block_alone_never_verifies_a_write() -> None:
    ob = CompiledFieldObligation("write:x", "write", "Status", "Inactive")
    old = "Name: Delta Co\nHistory:\n  Status: Inactive"
    assert not diff_readback_against_obligations([ob], old).all_verified
    assert not _r32_proven("Status", "Inactive", "History:\n  Status: Inactive")
    now = "Name: Delta Co\nStatus: Inactive"
    assert diff_readback_against_obligations([ob], now).all_verified


@pytest.mark.parametrize("wrong", ["5 Mg/100 mL", "5 mg/100 ML"])
def test_r38_a_tight_concentration_keeps_its_units_case(wrong: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import has_quantity

    assert has_quantity("5 mg/100 mL")
    assert not value_in_confirmed_writes("5 mg/100 mL", [wrong])
    assert value_in_confirmed_writes("5 mg/100 mL", ["5 mg/100 mL"])
    ob = CompiledFieldObligation("write:x", "write", "Dose", "5 mg/100 mL")
    seen = evaluate_reopened_record([ob], "Name: Delta Co", [wrong], ["Delta Co"])
    assert not seen.ok


@pytest.mark.parametrize("shown", ["EUR 5.00", "5.00 EUR", "CHF 5", "5.00 JPY"])
def test_r38_a_currency_code_is_another_currency(shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches("$5.00", shown)
    assert not _r32_proven("Total", "$5.00", f"Total: {shown}")
    assert not _r32_read_back("Total", "$5.00", f"Total: {shown}")
    assert field_value_matches(shown, shown)
    assert _r32_proven("Total", shown, f"Total: {shown}")
    assert field_value_matches("$5.00", "$5.00")


def test_r38_a_currency_code_amount_is_read_whole() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert value_in_confirmed_writes("EUR 5.00", ["Paid EUR 5.00 today"])
    assert not value_in_confirmed_writes("EUR 5.00", ["Paid $5.00 today"])
    assert not value_in_confirmed_writes("EUR 5.00", ["Paid EUR 15.00 today"])
    # A word in lowercase is prose, never a currency code.
    assert value_in_confirmed_writes("5 pens", ["Bought 5 pens"])


def test_r38_a_scientific_denominator_makes_a_concentration() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("123 mg", ["123 mg / 1e3 L"])
    assert not value_in_confirmed_writes("123 mg", ["123 mg / 1.5E-3 L"])
    assert not value_in_confirmed_writes("123 mg", ["123 mg / day noted"])
    assert value_in_confirmed_writes("123 mg", ["Gave 123 mg today"])


def test_r38_runtime_read_back_compares_urls_in_prose_in_place() -> None:
    value = "Open https://a.test/Case"
    wrong = "Other: Open https://a.test/case (see https://a.test/Case)"
    assert not _r32_read_back("Notes", value, wrong)
    assert _r32_read_back("Notes", value, "Other: Open https://a.test/Case now")


def test_r38_a_period_that_is_a_querys_value_is_kept() -> None:
    from openadapt.transducer_quantity import urls_shown
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/filter?op=."
    assert _shows_pins("URL: " + u, {"url": u})
    assert not _shows_pins("URL: " + u[:-1], {"url": u})
    assert urls_shown(u, f"see ({u})")
    # A sentence's period after a path still ends the sentence.
    assert _shows_pins("see https://a.test/.", {"url": "https://a.test/"})


def test_r38_a_nested_url_never_counts_as_a_repeat() -> None:
    u = "https://a.test/Case"
    assert not _r23_repeat(u, f"Save {u} and https://b.test/?next={u}")
    assert _r23_repeat(u, f"Save {u} and then {u} again.")


def test_r38_a_history_block_ends_where_its_bullet_list_resumes() -> None:
    from openadapt.transducer_fields import current_fields

    text = "- Status: Active\n  History:\n    Status: Closed\n- Status: Inactive"
    kept = current_fields(text)
    assert "Inactive" in kept and "Closed" not in kept
    assert not _r32_proven("Status", "Active", text)
    assert not _r32_read_back("Status", "Active", text)
    # A list at the heading's own indent is still its history.
    listed = "Status: Active\nAudit log:\n- Status: Inactive"
    assert "Inactive" not in current_fields(listed)


def test_r38_a_historical_url_never_pins_the_record() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/Case"
    assert not _shows_pins("History:\n  URL: " + u, {"url": u})
    assert _shows_pins("URL: " + u, {"url": u})


def test_r38_an_outer_selector_names_the_commit() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "is_commit": True, "raw_action": {}, "selector": "#save"}
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "selector": "#publish"})
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "dom_id": "save"})
    raw = {**a, "raw_action": {"selector": "#save"}}
    assert _commit_fingerprint(raw) == _commit_fingerprint({**raw, "selector": ""})


@pytest.mark.parametrize("field", ["target_name", "selector", "dom_id", "target_role"])
@pytest.mark.parametrize("empty", ["", "  ", None])
def test_r38_an_empty_target_is_one_never_given(field: str, empty: Any) -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "x": 120, "y": 120}
    assert _commit_fingerprint(a) == _commit_fingerprint({**a, field: empty})
    nested = {**a, "raw_action": {"role": "button"}}
    assert _commit_fingerprint(nested) == _commit_fingerprint({**nested, field: empty})


def test_r38_the_latch_reads_plain_punctuation_exactly() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch

    latch = FormCommitLatch()
    latch.latch_now("k", "/", step_index=0, commit_index=0)
    assert latch.match("k", "/!") is None
    assert latch.match("k", "") is None
    assert latch.match("k", " / ")
    words = FormCommitLatch()
    words.latch_now("k", "Ships Monday", step_index=0, commit_index=0)
    assert words.match("k", "/") is None
    assert words.match("k", "Ships Monday")


@pytest.mark.parametrize(
    "uri", ["mailto:help@example.test", "tel:123456", "urn:example:ABC"]
)
def test_r38_a_uri_value_is_found_whole(uri: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert value_in_confirmed_writes(uri, [uri])
    assert value_in_confirmed_writes(uri, [f"Contact {uri}."])
    assert not value_in_confirmed_writes(uri, [f"{uri}9"])
    assert not value_in_confirmed_writes(uri, ["https://a.test/?to=" + uri])
    assert not value_in_confirmed_writes("123456", ["Call tel:123456"])


# R39) --


def test_r39_a_blank_line_never_ends_an_indented_history_block() -> None:
    from openadapt.transducer_fields import current_fields

    old = "History:\n  - Event: Archived\n\n  - Status: Inactive"
    ob = CompiledFieldObligation("write:x", "write", "Status", "Inactive")
    assert not diff_readback_against_obligations(
        [ob], f"Name: Delta Co\n{old}"
    ).all_verified
    assert not _r32_proven("Status", "Inactive", old)
    assert not _r32_read_back("Status", "Inactive", old)
    assert "Inactive" not in current_fields(old)
    # A line back at the heading's indent, past a blank line, is the record's.
    now = "History:\n  - Event: Archived\n\nStatus: Inactive"
    assert _r32_proven("Status", "Inactive", now)
    assert _r32_read_back("Status", "Inactive", now)


@pytest.mark.parametrize(
    ("value", "wrong"),
    [("urn:example:ABC", "urn:example:abc"), ("doi:10.1000/ABC", "doi:10.1000/abc"),
     ("mailto:Help@example.test", "mailto:help@example.test")],
)  # fmt: skip
def test_r39_a_uri_keeps_its_case_after_its_scheme(value: str, wrong: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import _norm_value

    assert _norm_value(value) != _norm_value(wrong)
    assert not _r32_proven("Contact", value, f"Contact: {wrong}")
    assert not _r32_read_back("Contact", value, f"Contact: {wrong}")
    assert not value_in_confirmed_writes(value, [wrong])
    assert _r32_proven("Contact", value, f"Contact: {value}")
    # Its scheme compares in any case, and so does a mailto's domain.
    assert _norm_value(value.upper().split(":")[0] + ":" + value.split(":", 1)[1]) == (
        _norm_value(value)
    )
    assert _norm_value("mailto:Help@EXAMPLE.test") == _norm_value(
        "mailto:Help@example.test"
    )


def test_r39_a_tight_rate_after_a_currency_sign_keeps_its_units_case() -> None:
    assert not _r32_proven("Rate", "5 €/100 mL", "Rate: 5 €/100 ML")
    assert not _r32_read_back("Rate", "5 €/100 mL", "Rate: 5 €/100 ML")
    assert _r32_proven("Rate", "5 €/100 mL", "Rate: 5 €/100 mL")


@pytest.mark.parametrize(
    "uri", ["tel:123456", "mailto:help@example.test", "urn:example:ABC",
            "https://c.test/Case"],
)  # fmt: skip
def test_r39_a_uri_inside_a_link_neither_pins_nor_reads_back(uri: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    link = f"Link: https://a.test/?to={uri}"
    assert not _shows_pins(link, {"phone": uri})
    assert not _r32_read_back("Phone", uri, link)
    assert _shows_pins(f"Phone: {uri}", {"phone": uri})
    assert _r32_read_back("Phone", uri, f"Phone: {uri}")


@pytest.mark.parametrize("label", ["Previous", "Prior", "Old", "Former", "Original"])
def test_r39_a_historical_labeled_url_never_pins_the_record(label: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/Case"
    assert not _shows_pins(f"{label} URL: {u}", {"url": u})
    assert not _shows_pins(f"{label} Name: Delta Co", {"name": "Delta Co"})
    assert _shows_pins(f"{label} URL: https://a.test/Old\nURL: {u}", {"url": u})


def test_r39_a_url_is_counted_only_as_a_whole_standalone_token() -> None:
    from openadapt.transducer_quantity import url_text_count

    u = "https://a.test/Case"
    assert url_text_count(u, f"Save {u} and https://b.test/?refs=first,{u}") == 1
    q = "https://a.test/filter?op="
    assert url_text_count(q, f"Save {q} and {q}.") == 1
    assert url_text_count(u, f"Save {u} and then {u}.") == 2
    assert url_text_count(u, f"Save ({u}), then {u}") == 2


@pytest.mark.parametrize(
    ("value", "shown"),
    [("5.00 EUR", "USD 5.00"), ("EUR 5.00", "5.00 USD"), ("5.00 EUR", "$5.00"),
     ("€5.00", "5.00 GBP"), ("5.00 KWD", "5.00 BHD")],
)  # fmt: skip
def test_r39_currencies_that_disagree_never_match(value: str, shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches(value, shown)
    ob = CompiledFieldObligation("write:x", "write", "Total", value)
    verdict = evaluate_save_evidence(
        [ob], {"readback_text": f"Name: Delta Co\nTotal: {shown}"}, _seen()
    )
    assert not verdict.ok
    assert field_value_matches(value, value)


def test_r39_a_querys_period_is_part_of_a_named_fields_url() -> None:
    from openadapt.transducer_v3_runtime import _value_is

    u = "https://a.test/filter?op="
    assert not _value_is(u + ".", u)
    assert not _value_is(u, u + ".")
    assert not _r32_read_back("URL", u, f"URL: {u}.")
    assert _value_is(u + ".", u + ".")
    assert _value_is("https://a.test/Case.", "https://a.test/Case")


def test_r39_an_outer_selector_over_a_raw_one_names_the_commit() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint, _submit_control

    a = {"type": "click", "is_commit": True, "selector": "#draft",
         "raw_action": {"selector": "button.primary"}}  # fmt: skip
    b = {**a, "selector": "#publish"}
    assert _submit_control(a) != _submit_control(b)
    assert _commit_fingerprint(a) != _commit_fingerprint(b)
    c = {**a, "dom_id": "draft"}
    assert _commit_fingerprint(a) != _commit_fingerprint(c)
    assert _commit_fingerprint(a) == _commit_fingerprint(dict(a))


@pytest.mark.parametrize("code", ["KWD", "BHD", "OMR", "QAR", "JOD", "XAF", "XOF"])
def test_r39_every_iso_4217_code_is_a_currency(code: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_quantity import _value_unit

    assert _value_unit(f"{code} 5.000") == ("5.000", code)
    assert _value_unit(f"5.000 {code}") == ("5.000", code)
    assert not value_in_confirmed_writes("100 kg", [f"{code} 5 / 100 kg"])
    assert not field_value_matches("$5.00", f"{code} 5.00")
    assert not field_value_matches("$5.00", f"5.00 {code}")
    assert field_value_matches(f"{code} 5.00", f"{code} 5.00")


def test_r39_a_rate_with_a_currency_code_numerator_is_a_concentration() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("100 kg", ["EUR 5 / 100 kg"])
    assert not value_in_confirmed_writes("100 kg", ["Rate KWD 5 / 100 kg"])
    assert value_in_confirmed_writes("100 kg", ["Shipped 100 kg"])


def test_r39_a_multi_comma_denominator_makes_a_concentration() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("123 mg", ["123 mg / 1,000,000 L"])
    assert not value_in_confirmed_writes("123 mg", ["123 mg / 1,000 L"])
    assert value_in_confirmed_writes("123 mg", ["Gave 123 mg, then 1,000,000 L"])


def test_r40_an_outer_selector_shadows_any_raw_one_in_the_commit_key() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint, _submit_control

    a = {"type": "click", "is_commit": True, "selector": "#publish",
         "raw_action": {"selector": "button.primary"}}  # fmt: skip
    b = {**a, "raw_action": {"selector": "button.secondary"}}
    assert _submit_control(a) == _submit_control(b) == ("#publish", "")
    assert _commit_fingerprint(a) == _commit_fingerprint(b)
    c = {**a, "raw_action": {"dom_id": "x"}, "dom_id": "publish"}
    d = {**c, "raw_action": {"dom_id": "y"}}
    assert _commit_fingerprint(c) == _commit_fingerprint(d)
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "selector": "#draft"})


def test_r40_a_history_fields_value_on_the_next_line_is_history() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/Case"
    assert not _shows_pins(f"Previous URL:\n{u}", {"url": u})
    assert not _shows_pins(f"Previous URL:\n\n  {u}", {"url": u})
    assert _shows_pins(f"URL:\n{u}", {"url": u})
    assert _shows_pins(f"Previous URL:\nURL: {u}", {"url": u})


def test_r40_any_history_field_is_dropped_before_the_fallback_search() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    u = "https://a.test/Case"
    w = SavedWrite("input|destination", u, 1)
    assert not _read_back_in(w, f"Name: Delta Co\nPrevious URL: {u}")
    assert not _read_back_in(w, f"Name: Delta Co\nFormer Link:\n{u}")
    assert _read_back_in(w, f"Name: Delta Co\nLink: {u}")


def test_r40_a_uri_inside_another_after_commas_or_in_data_is_none() -> None:
    from openadapt.transducer_fields import uri_spans
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    t = "Link: https://a.test/?to=first,,tel:123456"
    assert uri_spans(t) == [(6, len(t))]
    assert not _shows_pins(t, {"phone": "tel:123456"})
    assert not _read_back_in(SavedWrite("input|phone", "tel:123456", 1), t)
    u = "https://a.test/Case"
    assert not _shows_pins(f"Link: data:text/plain,{u}", {"url": u})
    assert _shows_pins(f"Link: {u}", {"url": u})
    assert _shows_pins("Phone: tel:123456", {"phone": "tel:123456"})


def test_r40_a_pinned_urns_own_field_compares_its_nss_case() -> None:
    from openadapt.transducer_v3_runtime import _names_other_record, _shows_pins

    pin = {"url": "urn:example:ABC"}
    assert not _shows_pins("URL: urn:example:abc\nRef: urn:example:ABC", pin)
    assert _names_other_record("URL: urn:example:abc", pin)
    assert _shows_pins("URL: urn:example:ABC\nRef: urn:example:abc", pin)
    assert _shows_pins("URL: URN:EXAMPLE:ABC", pin)


@pytest.mark.parametrize("shown", ["5.00%", "5.00 %", "5.00 kg", "5.00 mg"])
def test_r40_a_percentage_or_unit_never_verifies_an_amount(shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches("5.00 EUR", shown)
    assert not field_value_matches("$5.00", shown)
    ob = CompiledFieldObligation("write:x", "write", "Total", "5.00 EUR")
    verdict = evaluate_save_evidence(
        [ob], {"readback_text": f"Name: Delta Co\nTotal: {shown}"}, _seen()
    )
    assert not verdict.ok
    assert field_value_matches("5.00 EUR", "EUR 5.00")


def test_r40_urns_in_another_nss_case_are_another_save() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch, _same_field_value

    assert not _r23_repeat(
        "urn:example:ABC", "Save urn:example:ABC then urn:example:abc"
    )
    assert _r23_repeat("urn:example:ABC", "Save urn:example:ABC then urn:example:ABC")
    assert not _same_field_value("urn:example:ABC", "urn:example:abc", 1.0)
    assert _same_field_value("urn:example:ABC", "URN:EXAMPLE:ABC", 1.0)
    latch = FormCommitLatch()
    latch.latch_now("k", "Ref: urn:example:ABC", step_index=1, commit_index=1)
    assert latch.match("k", "Ref: urn:example:abc") is None
    assert latch.match("k", "Ref: urn:example:ABC") is not None


@pytest.mark.parametrize("code", ["KWD", "XAD", "BHD"])
def test_r40_an_iso_4217_denominator_makes_a_rate(code: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("5 EUR", [f"5 EUR / 100 {code}"])
    assert value_in_confirmed_writes("5 EUR", [f"Paid 5 EUR, then 100 {code}"])


def test_r40_xad_is_a_currency() -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_quantity import _value_unit, currency_of

    assert _value_unit("XAD 5.00") == ("5.00", "XAD")
    assert currency_of("5.00 XAD") == "XAD"
    assert not field_value_matches("5.00 XAD", "5.00 EUR")


def test_r40_a_urns_namespace_compares_in_any_case() -> None:
    from openadapt.transducer_v3_runtime import _value_is

    assert _value_is("URN:EXAMPLE:ABC", "urn:example:ABC")
    assert _value_is("urn:Example:ABC", "URN:example:ABC")
    assert not _value_is("URN:EXAMPLE:abc", "urn:example:ABC")


def test_r40_a_quoted_empty_query_url_is_counted() -> None:
    from openadapt.transducer_quantity import url_text_count

    u = "https://a.test/?op="
    assert url_text_count(u, f'Save "{u}" then "{u}"') == 2
    assert url_text_count(u, f"Save ({u}) and [{u}], {u}; done") == 3
    q = "https://a.test/filter?op="
    assert url_text_count(q, f"Save {q} and {q}.") == 1
    assert url_text_count(q, f"Save {q}! and {q}?") == 0


def test_r41_a_flat_click_and_one_with_an_empty_raw_action_are_one_commit() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "is_commit": True, "selector": "#publish"}
    assert _commit_fingerprint(a) == _commit_fingerprint({**a, "raw_action": {}})
    b = {**a, "x": 412, "y": 96}
    assert _commit_fingerprint(b) == _commit_fingerprint({**b, "raw_action": {}})
    assert _commit_fingerprint(a) != _commit_fingerprint({**a, "selector": "#draft"})


def test_r41_a_history_labels_value_after_a_blank_line_is_history() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|notes", "Ships Monday", 1)
    assert not _read_back_in(w, "Previous Notes:\n\nShips Monday")
    assert not _read_back_in(w, "Previous Notes:\n\n  Ships Monday")
    assert _read_back_in(w, "Previous Notes:\n\nNotes: Ships Monday")
    assert _read_back_in(w, "Notes:\n\nShips Monday")


def test_r41_a_record_identity_urn_compares_its_nss_case() -> None:
    ref = CompiledFieldObligation(
        "record:x", "record_identity", "Ref", "urn:example:ABC"
    )
    ob = CompiledFieldObligation("write:x", "write", "Status", "Ready")
    for text in (
        "Ref:\nurn:example:abc\nStatus: Ready",
        "Ref: urn:example:abc\nStatus: Ready",
        "Status: Ready\nurn:example:abc",
        "Status: Ready\nSee urn:example:abc today",
    ):
        assert not evaluate_save_evidence(
            [ob, ref], {"readback_text": text}, _seen()
        ).ok
    for text in (
        "Ref:\nurn:example:ABC\nStatus: Ready",
        "Ref: URN:EXAMPLE:ABC\nStatus: Ready",
    ):
        assert evaluate_save_evidence([ob, ref], {"readback_text": text}, _seen()).ok


def test_r41_a_longer_query_after_a_semicolon_is_another_url() -> None:
    from openadapt.transducer_quantity import url_text_count

    u = "https://a.test/?op="
    assert url_text_count(u, f"Save {u} then {u};active=true") == 1
    assert url_text_count(u, f"Save {u} then {u},next=1") == 1
    assert url_text_count(u, f"Save {u}; then {u}, done") == 2
    assert url_text_count(u, f'Save "{u}";') == 1


@pytest.mark.parametrize("sign", ["$", "€", "£", "¥"])
def test_r41_a_currency_sign_denominator_makes_a_rate(sign: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert not value_in_confirmed_writes("12.00 EUR", [f"12.00 EUR / {sign}100"])
    assert not value_in_confirmed_writes("12.00 EUR", [f"12.00 EUR/{sign}100"])
    w = SavedWrite("input|price", "12.00 EUR", 1)
    assert not _read_back_in(w, f"Rate: 12.00 EUR / {sign}100")
    assert _read_back_in(w, f"Rate: 12.00 EUR, then {sign}100")
    assert value_in_confirmed_writes("12.00 EUR", [f"Paid 12.00 EUR, then {sign}100"])


@pytest.mark.parametrize("mark", ["!", "?"])
def test_r41_a_uris_own_bang_or_question_mark_is_part_of_it(mark: str) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    for uri in ("urn:example:ABC", "doi:10.1000/ABC", "mailto:help@example.test"):
        w = SavedWrite("input|ref", uri + mark, 1)
        assert not _read_back_in(w, f"Ref: {uri}")
        assert _read_back_in(w, f"Ref: {uri}{mark}")
        assert not field_value_matches(uri + mark, uri)
        ob = CompiledFieldObligation("write:x", "write", "Ref", uri + mark)
        verdict = evaluate_save_evidence(
            [ob], {"readback_text": f"Ref: {uri}"}, _seen()
        )
        assert not verdict.ok
    assert _read_back_in(
        SavedWrite("input|ref", "urn:example:ABC", 1), "Ref: urn:example:ABC."
    )


def test_r41_a_history_row_never_names_another_record() -> None:
    from openadapt.transducer_v3_runtime import _names_other_record, _shows_pins

    t = "History:\n  Ref: urn:example:abc\nRef: urn:example:ABC"
    p = {"ref": "urn:example:ABC"}
    assert _shows_pins(t, p)
    assert not _names_other_record(t, p)
    assert not _names_other_record(
        "Previous Ref: urn:example:abc\nRef: urn:example:ABC", p
    )
    assert _names_other_record("Ref: urn:example:abc\nRef: urn:example:ABC", p)


def test_r41_a_quantity_inside_a_urn_is_never_spaced() -> None:
    from openadapt.transducer_fact_ledger import FormCommitLatch
    from openadapt.transducer_quantity import spaced_quantities

    assert spaced_quantities("Ref urn:example:5MB:Alpha") == "Ref urn:example:5MB:Alpha"
    assert (
        spaced_quantities("Dose 5MB, urn:example:5MB") == "Dose 5 MB, urn:example:5MB"
    )
    latch = FormCommitLatch()
    latch.latch_now("k", "Ref: urn:example:5MB:Alpha", step_index=1, commit_index=1)
    assert latch.match("k", "Ref: urn:example:5MB:alpha") is None
    assert latch.match("k", "Ref: urn:example:5MB:Alpha") is not None


def test_r41_a_quoted_empty_query_url_is_shown_and_counted_alike() -> None:
    from openadapt.transducer_quantity import url_text_count, urls_shown
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/?op="
    for text in (f'URL: "{u}"', f"URL: '{u}'", f'See "{u}"'):
        assert urls_shown(u, text) and url_text_count(u, text) == 1
        assert _shows_pins(text, {"url": u})
    for text in (f"See ({u})", f"See {u}, then"):
        assert urls_shown(u, text) and url_text_count(u, text) == 1
    for text in (f"URL: {u}.", f"URL: {u};active=true"):
        assert not urls_shown(u, text) and url_text_count(u, text) == 0
        assert not _shows_pins(text, {"url": u})


def test_r41_a_data_uri_is_compared_whole() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    d = "data:text/plain,https://a.test/Case"
    assert value_in_confirmed_writes(d, [d])
    assert value_in_confirmed_writes(d, [f"Saved {d}"])
    assert not value_in_confirmed_writes(d, ["data:text/plain,https://a.test/case"])
    assert not value_in_confirmed_writes(d, ["https://a.test/Case"])
    assert not value_in_confirmed_writes("https://a.test/Case", [d])


@pytest.mark.parametrize(
    ("value", "shown"),
    [("5.00 EUR", "€5.00"), ("€5.00", "5.00 EUR"), ("EUR 5", "5.00 €"),
     ("5.00 GBP", "£5.00"), ("-5.00 EUR", "-€5.00")],
)  # fmt: skip
def test_r41_a_currency_sign_matches_its_own_code(value: str, shown: str) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert field_value_matches(value, shown)
    assert _read_back_in(SavedWrite("input|total", value, 1), f"Total: {shown}")
    ob = CompiledFieldObligation("write:x", "write", "Total", value)
    verdict = evaluate_save_evidence(
        [ob], {"readback_text": f"Name: Delta Co\nTotal: {shown}"}, _seen()
    )
    assert verdict.ok


@pytest.mark.parametrize(
    ("value", "shown"),
    [("5.00 EUR", "USD 5.00"), ("5.00 EUR", "$5.00"), ("5.00 USD", "$5.00"),
     ("5.00 JPY", "¥5.00"), ("5.00 EUR", "£5.00"), ("5.00 EUR", "€5.01")],
)  # fmt: skip
def test_r41_an_ambiguous_or_other_currency_never_matches(
    value: str, shown: str
) -> None:
    from openadapt.transducer_obligations import field_value_matches
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert not field_value_matches(value, shown)
    assert not _read_back_in(SavedWrite("input|total", value, 1), f"Total: {shown}")


def test_r42_a_located_flat_click_keys_no_point() -> None:
    from openadapt.simplex_transducer import _commit_fingerprint

    a = {"type": "click", "is_commit": True, "selector": "#publish",
         "raw_action": {}, "x": 120, "y": 96}  # fmt: skip
    assert _commit_fingerprint(a) == _commit_fingerprint(dict(a, x=800, y=500))
    assert _commit_fingerprint(a) != _commit_fingerprint(dict(a, selector="#draft"))
    bare = {"type": "click", "is_commit": True, "raw_action": {}, "x": 120, "y": 96}
    assert _commit_fingerprint(bare) != _commit_fingerprint(dict(bare, x=800))


def test_r42_a_past_field_never_proves_the_record_identity() -> None:
    ident = CompiledFieldObligation("id", "record_identity", "Ref", "urn:example:ABC")
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    for text in (
        "Ref: urn:example:abc\nPrevious Ref = urn:example:ABC\nStatus: Ready",
        "Previous Ref = urn:example:ABC\nStatus: Ready",
        "Ref: urn:example:abc | Status: Ready | Note: urn:example:ABC",
    ):
        assert not evaluate_save_evidence(
            [ident, write], {"readback_text": text}, _seen()
        ).ok
    text = "Ref: urn:example:ABC\nPrevious Ref = urn:example:abc\nStatus: Ready"
    assert evaluate_save_evidence([ident, write], {"readback_text": text}, _seen()).ok


def test_r42_a_reopened_pin_keeps_its_uri_case() -> None:
    ident = CompiledFieldObligation("id", "record_identity", "Ref", "urn:example:ABC")
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    for pin in ("urn:example:abc", "URN:example:abc"):
        assert not evaluate_reopened_record(
            [ident, write], f"Ref: {pin}\nStatus: Ready", ["Ready"], [pin]
        ).ok
    pin = "URN:EXAMPLE:ABC"
    assert evaluate_reopened_record(
        [ident, write], f"Ref: {pin}\nStatus: Ready", ["Ready"], [pin]
    ).ok


@pytest.mark.parametrize(
    ("value", "shown"),
    [("urn:example:ABC", "urn:example:ABC!"), ("urn:example:ABC!", "urn:example:ABC"),
     ("urn:example:ABC", "urn:example:ABC?"), ("urn:example:ABC?", "urn:example:ABC")],
)  # fmt: skip
def test_r42_a_uris_own_bang_or_question_mark_is_kept(value: str, shown: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes(value, [shown])
    assert value_in_confirmed_writes(value, [value])
    assert value_in_confirmed_writes("urn:example:ABC", ["urn:example:ABC."])


@pytest.mark.parametrize(
    ("value", "shown"),
    [("urn:example:ABC", '"urn:example:abc" (old)'),
     ("urn:example:ABC", '"urn:example:ABC" (old)'), ("Ready", '"Ready" (old)')],
)  # fmt: skip
def test_r42_a_quoted_part_before_a_qualifier_is_no_field(
    value: str, shown: str
) -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches(value, shown)
    assert field_value_matches(value, f'"{value}"')
    ob = CompiledFieldObligation("write:x", "write", "Ref", value)
    text = f"Name: Delta Co\nRef: {shown}"
    assert not evaluate_save_evidence([ob], {"readback_text": text}, _seen()).ok


def test_r42_a_did_is_a_uri() -> None:
    from openadapt.transducer_fields import uris_of
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import spaced_quantities

    d = "did:web:records.test:5MB:Alpha"
    assert spaced_quantities(d) == d
    assert uris_of(f"Ref: {d}") == {d}
    assert value_in_confirmed_writes(d, [d])
    assert not value_in_confirmed_writes(d, ["did:web:records.test:5MB:alpha"])


def test_r42_swapped_uris_are_another_value() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    a = "Move urn:example:ABC to urn:example:abc"
    b = "Move urn:example:abc to urn:example:ABC"
    assert not value_in_confirmed_writes(a, [b])
    assert not value_in_confirmed_writes(b, [a])
    assert value_in_confirmed_writes(a, [a])
    assert value_in_confirmed_writes(a, [f"MOVE{a[4:]}"])


@pytest.mark.parametrize("denominator", ["-$100", "$-100", "− $100", "– €5", "+£5"])
def test_r42_a_signed_currency_denominator_makes_a_rate(denominator: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_obligations import field_value_matches

    shown = f"12.00 EUR / {denominator}"
    assert not field_value_matches("12.00 EUR", shown)
    assert not value_in_confirmed_writes("12.00 EUR", [shown])


@pytest.mark.parametrize(
    ("value", "shown"),
    [("5.00 EUR", "€5.00"), ("€5.00", "5.00 EUR"), ("5.00 GBP", "£5.00")],
)  # fmt: skip
def test_r42_a_confirmed_write_reads_a_currency_sign_as_its_code(
    value: str, shown: str
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert value_in_confirmed_writes(value, [shown])
    assert not value_in_confirmed_writes(value, [shown.replace("5.00", "5.01")])
    assert not value_in_confirmed_writes("5.00 EUR", ["$5.00"])
    assert not value_in_confirmed_writes("5.00 EUR", ["+€5.00"])


def test_r42_a_data_uri_beside_a_url_reads_each_top_level() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    t = "Open data:text/plain,https://a.test/Case then https://b.test/Path"
    assert value_in_confirmed_writes(t, [t])
    assert not value_in_confirmed_writes(t, [t.replace("Case", "case")])
    assert not value_in_confirmed_writes(t, [t.replace("Path", "path")])
    nested = "Open data:text/plain,https://a.test/Case then data:,https://b.test/Path"
    assert not value_in_confirmed_writes(t, [nested])


def test_r42_a_sentence_end_outside_a_quote_is_not_the_query() -> None:
    from openadapt.transducer_quantity import url_text_count, urls_shown
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://a.test/?op="
    for text in (f'URL: "{u}".', f"URL: '{u}',", f"See ({u})."):
        assert urls_shown(u, text) and url_text_count(u, text) == 1
    assert _shows_pins(f'URL: "{u}".', {"url": u})
    for text in (f"URL: {u}.", f'URL: "{u}."', f"URL: {u}!"):
        assert not urls_shown(u, text) and url_text_count(u, text) == 0
        assert not _shows_pins(text, {"url": u})


R43_A, R43_B = "urn:example:ABC", "urn:example:abc"
R43_MOVE, R43_REVERSE = f"Move {R43_A} to {R43_B}", f"Move {R43_B} to {R43_A}"


def test_r43_a_named_identity_field_refutes_another_record() -> None:
    obs = compile_write_obligations(
        f"Open the record whose Ref is '{R43_A}'. Set Status to 'Ready'."
    )
    assert ("record_identity", "Ref", R43_A) in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    wrong = f"Ref: {R43_B}\nNote: {R43_A}\nStatus: Ready"
    assert not evaluate_save_evidence(obs, {"readback_text": wrong}, _seen()).ok
    right = f"Ref: {R43_A}\nStatus: Ready"
    assert evaluate_save_evidence(obs, {"readback_text": right}, _seen()).ok
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    for label in ("ID", "record"):
        ident = CompiledFieldObligation("id", "record_identity", label, R43_A)
        for text in (
            f"ID: {R43_B}\nNote: {R43_A}\nStatus: Ready",
            f"Ref: {R43_B}\nNote: {R43_A}\nStatus: Ready",
        ):
            assert not evaluate_save_evidence(
                [ident, write], {"readback_text": text}, _seen()
            ).ok
        text = f"ID: {R43_A}\nStatus: Ready"
        assert evaluate_save_evidence(
            [ident, write], {"readback_text": text}, _seen()
        ).ok


def test_r43_runtime_read_back_keeps_uri_order() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|route", R43_MOVE, 1)
    assert not _read_back_in(w, f"Summary: {R43_REVERSE}")
    assert _read_back_in(w, f"Summary: {R43_MOVE}")


def test_r43_a_quoted_uris_bang_is_its_own() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import url_text_count

    assert url_text_count(R43_A, f'Save "{R43_A}" then "{R43_A}!".') == 1
    assert not _r23_repeat(R43_A, f'Save "{R43_A}" then "{R43_A}!".')
    u = "https://a.test/?op=read"
    assert not value_in_confirmed_writes(u, [f'"{u}!"'])
    assert value_in_confirmed_writes(u, [f'"{u}"'])
    assert value_in_confirmed_writes(u, [f"See {u}!"])


def test_r43_a_confirmed_uri_ends_whole() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    want = f"Move {R43_A}! to {R43_A}"
    assert not value_in_confirmed_writes(want, [f"{want}! then see {R43_A}"])
    assert value_in_confirmed_writes(want, [f"{want} then see {R43_A}"])
    assert value_in_confirmed_writes(want, [f"{want}."])


@pytest.mark.parametrize("denominator", ["-100 USD", "−100 USD", "+100 USD"])
def test_r43_a_signed_coded_denominator_makes_a_rate(denominator: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_obligations import field_value_matches

    shown = f"12.00 EUR / {denominator}"
    assert not field_value_matches("12.00 EUR", shown)
    assert not value_in_confirmed_writes("12.00 EUR", [shown])


def test_r43_a_reopened_pin_in_history_is_no_record() -> None:
    ident = CompiledFieldObligation("id", "record_identity", "Ref", R43_A)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    for text in (
        f"Ref: {R43_B}\nPrevious Ref = {R43_A}\nStatus: Ready",
        f"Previous Ref = {R43_A}\nStatus: Ready",
        f"Ref: {R43_B}\nNote: {R43_A}\nStatus: Ready",
    ):
        assert not evaluate_reopened_record([ident, write], text, ["Ready"], [R43_A]).ok
    text = f"Ref: {R43_A}\nPrevious Ref = {R43_B}\nStatus: Ready"
    assert evaluate_reopened_record([ident, write], text, ["Ready"], [R43_A]).ok


def test_r43_latch_keeps_uri_order() -> None:
    from openadapt.transducer_fact_ledger import _same_field_value

    assert not _same_field_value(R43_MOVE, R43_REVERSE, 0.8)
    assert _same_field_value(R43_MOVE, R43_MOVE + ".", 0.8)


@pytest.mark.parametrize(
    ("value", "shown", "ok"),
    [("5.00 EUR", "Paid €5.00", True), ("5.00 GBP", "Paid £5", True),
     ("100 EUR", "€1e+2", True), ("+€100", "1e+2 EUR", False),
     ("+€100", "+1e2 EUR", True), ("5.00 EUR", "Paid $5.00", False),
     ("5.00 EUR", "Paid -€5.00", False), ("5.00 EUR", "12 mg / €5.00", False)],
)  # fmt: skip
def test_r43_embedded_and_exponent_currency(value: str, shown: str, ok: bool) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert value_in_confirmed_writes(value, [shown]) is ok


R44_A, R44_LOWER, R44_B = "urn:example:A", "urn:example:a", "urn:example:B"


def _r44_ok(obs: list[CompiledFieldObligation], text: str) -> bool:
    return evaluate_save_evidence(obs, {"readback_text": text}, _seen()).ok


@pytest.mark.parametrize("label", ["ID", "Ref"])
def test_r44_a_with_phrased_identity_binds_its_field(label: str) -> None:
    obs = compile_write_obligations(
        f"Open the record with {label} '{R44_A}'. Set Status to 'Ready'."
    )
    assert ("record_identity", label, R44_A) in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, f"{label}: {R44_B}\nNote: {R44_A}\nStatus: Ready")
    assert _r44_ok(obs, f"{label}: {R44_A}\nStatus: Ready")


def test_r44_a_written_uri_in_another_case_keeps_the_identity() -> None:
    obs = compile_write_obligations(
        f"Open the record whose Ref is '{R44_A}'. Set Link to '{R44_LOWER}'."
    )
    assert ("record_identity", "Ref", R44_A) in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, f"Ref: {R44_B}\nLink: {R44_LOWER}")
    assert _r44_ok(obs, f"Ref: {R44_A}\nLink: {R44_LOWER}")


def test_r44_a_named_record_field_refutes_another_record() -> None:
    obs = compile_write_obligations(
        "Open the record whose Record is 'Alpha'. Set Status to 'Ready'."
    )
    assert not _r44_ok(obs, "Record: Beta\nNote: Alpha\nStatus: Ready")
    assert _r44_ok(obs, "Record: Alpha\nStatus: Ready")


def test_r44_an_empty_own_field_refutes_the_identity() -> None:
    obs = compile_write_obligations(
        f"Open the record whose Ref is '{R44_A}'. Set Status to 'Ready'."
    )
    assert not _r44_ok(obs, f"Ref:\nNote: {R44_A}\nStatus: Ready")


def test_r44_an_own_field_showing_the_identity_outranks_a_related_one() -> None:
    obs = compile_write_obligations(
        f"Open the record whose Ref is '{R44_A}'. Set Status to 'Ready'."
    )
    assert _r44_ok(obs, f"Ref: {R44_A}\nParent ID: {R44_LOWER}\nStatus: Ready")
    assert not _r44_ok(obs, f"Ref: {R44_LOWER}\nParent ID: {R44_A}\nStatus: Ready")


def test_r44_runtime_read_back_ends_the_uri_whole() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    want = f"Move {R44_A}! to {R44_A}"
    w = SavedWrite("input|route", want, 1)
    wrong = f"Summary: {want}! then see {R44_A}"
    assert not _read_back_in(w, wrong)
    assert not value_in_confirmed_writes(want, [wrong])
    assert _read_back_in(w, f"Summary: {want} then see {R44_A}")


def test_r44_a_quoted_uri_with_a_longer_path_is_another() -> None:
    from openadapt.transducer_quantity import url_text_count

    text = f'Save "{R44_A}!" then "{R44_A}!/extra".'
    assert url_text_count(f"{R44_A}!", text) == 1
    assert url_text_count(f"{R44_A}!/extra", text) == 1


def test_r44_a_literal_urls_bang_is_its_own() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    u = "https://a.test/?op=read"
    assert not value_in_confirmed_writes(u, [f"{u}!"])
    assert value_in_confirmed_writes(f"{u}!", [f"{u}!"])
    assert value_in_confirmed_writes(
        "https://a.test/Case", ["See https://a.test/Case!"]
    )


def test_r44_latch_keeps_each_uris_bang_and_question_mark() -> None:
    from openadapt.transducer_fact_ledger import _same_field_value
    from openadapt.transducer_quantity import uri_list

    old, new = f"Move {R44_A}! to {R44_A}?", f"Move {R44_A}? to {R44_A}!"
    assert uri_list(old)[0] == f"{R44_A}!"
    assert not _same_field_value(old, new, 0.8)
    assert _same_field_value(old, old, 0.8)


def test_r44_an_amount_inside_a_url_is_no_amount() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("5 EUR", ["https://a.test/?price=€5"])
    assert value_in_confirmed_writes("5 EUR", ["Paid €5 at https://a.test/"])


@pytest.mark.parametrize(
    "denominator",
    ["-USD 100", "USD -100", "+EUR 50", "−USD 100", "-$100", "$-100", "-100 USD",
     "+€50", "-100 mL", "-10 kg"],
)  # fmt: skip
def test_r44_a_signed_prefix_code_denominator_makes_a_rate(denominator: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("12 EUR", [f"12 EUR / {denominator}"])


@pytest.mark.parametrize(
    ("value", "shown", "ok"),
    [("+€100", "1e+2 EUR", False), ("100 EUR", "€1e+2", True),
     ("+€100", "+1e+2 EUR", True), ("€100", "+1e2 EUR", False)],
)  # fmt: skip
def test_r44_same_money_keeps_a_leading_plus(value: str, shown: str, ok: bool) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_obligations import field_value_matches

    assert field_value_matches(value, shown) is ok
    assert value_in_confirmed_writes(value, [shown]) is ok
    obs = compile_write_obligations(f"Set Amount to '{value}'.")
    assert _r44_ok(obs, f"Amount: {shown}") is ok


R45_A, R45_LOWER = "urn:example:A", "urn:example:a"


def test_r45_a_multi_word_identity_field_keeps_its_qualifier() -> None:
    obs = compile_write_obligations(
        "Open the record with Record ID 'A'. Set Status to 'Ready'."
    )
    assert ("record_identity", "Record ID", "A") in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, "Record ID: B\nNote: A\nStatus: Ready")
    assert _r44_ok(obs, "Record ID: A\nStatus: Ready")


def test_r45_an_identity_written_to_another_field_is_kept() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'Alpha'. Set Note to 'Alpha'."
    )
    assert ("record_identity", "Ref", "Alpha") in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, "Ref: Beta\nNote: Alpha")
    assert _r44_ok(obs, "Ref: Alpha\nNote: Alpha")


def test_r45_two_fields_naming_one_value_are_two_identities() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'A' whose Key is 'A'. Set Status to 'Ready'."
    )
    idents = [(o.label, o.expected_value) for o in obs if o.kind == "record_identity"]
    assert idents == [("Ref", "A"), ("Key", "A")]
    assert not _r44_ok(obs, "Ref: A\nKey: B\nStatus: Ready")
    assert _r44_ok(obs, "Ref: A\nKey: A\nStatus: Ready")


def test_r45_a_fallback_identity_has_no_own_record_field() -> None:
    obs = compile_write_obligations(
        f"Open the record named '{R45_A}'. Set Status to 'Ready'."
    )
    assert not _r44_ok(obs, f"Name: {R45_LOWER}\nRecord: {R45_A}\nStatus: Ready")
    obs = compile_write_obligations(
        "Open the record named 'Alpha'. Set Status to 'Ready'."
    )
    assert _r44_ok(obs, "Record: 123\nName: Alpha\nStatus: Ready")
    explicit = compile_write_obligations(
        "Open the record whose Record is 'Alpha'. Set Status to 'Ready'."
    )
    assert not _r44_ok(explicit, "Record: 123\nName: Alpha\nStatus: Ready")


def test_r45_a_quantity_beside_a_url_is_matched_in_place() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    want = "Send 5 kg to https://a.test/Path"
    wrong = f"{want}?x=1 then see https://a.test/Path"
    assert not value_in_confirmed_writes(want, [wrong])
    assert value_in_confirmed_writes(want, [f"{want}."])
    assert value_in_confirmed_writes(want, ["Send 5kg to https://a.test/Path"])
    ident = CompiledFieldObligation("id", "record_identity", "Ref", R45_A)
    write = CompiledFieldObligation("w", "write", "Summary", want)
    text = f"Ref: {R45_A}\nSummary: {wrong}"
    assert not evaluate_reopened_record([ident, write], text, [wrong], [R45_A]).ok
    text = f"Ref: {R45_A}\nSummary: {want}"
    assert evaluate_reopened_record([ident, write], text, [want], [R45_A]).ok


def test_r45_punctuation_inside_a_uris_quotes_is_its_own() -> None:
    from openadapt.transducer_quantity import url_text_count

    text = f"Save '{R45_A}' and '{R45_A},!'"
    assert url_text_count(R45_A, text) == 1
    assert url_text_count(f"{R45_A},!", text) == 1
    assert not _r23_repeat(R45_A, text)
    assert _r23_repeat(R45_A, f"Save '{R45_A}' and '{R45_A}' again.")


def test_r45_a_url_alone_on_its_line_keeps_its_bang() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    u = "https://a.test/?op=read"
    assert not value_in_confirmed_writes(u, [f"URL\n{u}!"])
    assert value_in_confirmed_writes(f"{u}!", [f"URL\n{u}!"])
    assert value_in_confirmed_writes(u, [f"See {u}!"])


def test_r45_a_quote_after_a_uri_is_never_its_own() -> None:
    from openadapt.transducer_fact_ledger import _same_field_value
    from openadapt.transducer_quantity import uri_list

    assert uri_list(f'Save "{R45_A}"!') == [R45_A]
    assert uri_list(f'Save "{R45_A}!"') == [f"{R45_A}!"]
    assert _same_field_value(f'Save "{R45_A}"', f'Save "{R45_A}"!', 0.8)


def test_r45_an_amount_never_joins_across_a_masked_url() -> None:
    from openadapt.transducer_quantity import money_count, quantity_count

    assert money_count("5 EUR", "5 https://a.test/ EUR") == 0
    assert money_count("5 EUR", "Paid 5 EUR at https://a.test/") == 1
    assert quantity_count("5 kg", "5 https://a.test/ kg") == 0


def test_r45_an_amount_inside_a_url_authorizes_no_repeat() -> None:
    v = "€1234.00"
    assert not _r23_repeat(v, f"Save {v}. See https://a.test/?price={v}")
    assert _r23_repeat(v, f"Save {v}, then save {v} again.")


@pytest.mark.parametrize("denominator", ["±GBP 10", "GBP ±10", "±10 GBP", "±$10"])
def test_r45_a_plus_minus_denominator_makes_a_rate(denominator: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("12 EUR", [f"12 EUR / {denominator}"])


def test_r45_same_money_is_authoritative_for_two_amounts() -> None:
    from openadapt.transducer_obligations import field_value_matches

    assert not field_value_matches("5 EUR", "EUR +5")
    assert field_value_matches("5 EUR", "EUR 5")
    assert field_value_matches("5.00 EUR", "€5")
    obs = compile_write_obligations("Set Amount to '5 EUR'.")
    assert not _r44_ok(obs, "Amount: EUR +5")
    assert _r44_ok(obs, "Amount: €5.00")


R46_A, R46_LOWER = "urn:example:A", "urn:example:a"


@pytest.mark.parametrize(
    ("phrase", "label"),
    [
        ("whose Record ID field is", "Record ID"),
        ("whose Record Locator is", "Record Locator"),
    ],
)
def test_r46_an_identity_field_keeps_its_record_qualifier(
    phrase: str, label: str
) -> None:
    obs = compile_write_obligations(
        f"Open the record {phrase} 'A'. Set Status to 'Ready'."
    )
    assert ("record_identity", label, "A") in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, f"{label}: B\nNote: A\nStatus: Ready")
    assert _r44_ok(obs, f"{label}: A\nStatus: Ready")


def test_r46_another_field_never_proves_a_named_identity() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'A' whose Key is 'A'. Set Status to 'Ready'."
    )
    assert not _r44_ok(obs, "Note: A\nStatus: Ready")
    assert not _r44_ok(obs, "Note:\nA\nStatus: Ready")
    assert _r44_ok(obs, "Ref: A\nKey: A\nStatus: Ready")
    one = compile_write_obligations(
        "Open the record with ID 'A'. Set Status to 'Ready'."
    )
    assert _r44_ok(one, "Record ID: A\nStatus: Ready")
    assert not _r44_ok(one, "Note: A\nStatus: Ready")


def test_r46_a_write_never_erases_a_fallback_identity() -> None:
    obs = compile_write_obligations(
        f"Open the record named '{R46_A}'. Set Note to '{R46_A}'."
    )
    assert ("record_identity", "record", R46_A) in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, f"Name: {R46_LOWER}\nNote: {R46_A}")
    assert _r44_ok(obs, f"Name: {R46_A}\nNote: {R46_A}")


def test_r46_structured_labels_differing_in_unit_case_are_two_writes() -> None:
    obs = compile_write_obligations(
        "Save the form.", {"Weight (Mg)": "5", "Weight (mg)": "5"}
    )
    assert [(o.label, o.expected_value) for o in obs if o.kind == "write"] == [
        ("Weight (Mg)", "5"),
        ("Weight (mg)", "5"),
    ]
    assert not _r44_ok(obs, "Weight (Mg): 5\nWeight (mg): 9")
    assert _r44_ok(obs, "Weight (Mg): 5\nWeight (mg): 5")
    same = compile_write_obligations("Save.", {"status": "Ready", "Status": "Ready"})
    assert len([o for o in same if o.kind == "write"]) == 1


def test_r46_a_quoted_identity_keeps_its_trailing_period() -> None:
    url = "https://a.test/?op=."
    obs = compile_write_obligations(
        f"Open the record with Ref '{url}'. Set Status to 'Ready'."
    )
    assert ("record_identity", "Ref", url) in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, "Ref: https://a.test/?op=\nStatus: Ready")
    assert _r44_ok(obs, f"Ref: {url}\nStatus: Ready")


def test_r46_url_and_quantity_must_match_on_one_occurrence() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    want = "5 kg to https://a.test/P"
    wrong = "−5 kg to https://a.test/P and 5 kg to https://a.test/P?x=1"
    assert not value_in_confirmed_writes(want, [wrong])
    assert value_in_confirmed_writes(want, [f"Sent {want}."])
    ident = CompiledFieldObligation("id", "record_identity", "Ref", R46_A)
    write = CompiledFieldObligation("w", "write", "Summary", want)
    text = f"Ref: {R46_A}\nSummary: {wrong}"
    assert not evaluate_reopened_record([ident, write], text, [wrong], [R46_A]).ok
    text = f"Ref: {R46_A}\nSummary: {want}"
    assert evaluate_reopened_record([ident, write], text, [want], [R46_A]).ok


def test_r46_a_rate_authorizes_no_repeat_of_a_url_and_quantity() -> None:
    v = "https://a.test/P for 5 kg"
    assert not _r23_repeat(v, f"Save {v} then {v} / 10 mL")
    assert _r23_repeat(v, f"Save {v} then {v} again.")


def test_r46_punctuation_inside_quotes_is_the_uris_own() -> None:
    from openadapt.transducer_fields import uris_of

    assert uris_of(f"Save '{R46_A},'") == {f"{R46_A},"}
    assert not _r23_repeat(R46_A, f"Save '{R46_A}' then '{R46_A},'")
    assert _r23_repeat(R46_A, f"Save '{R46_A}' then '{R46_A}' again.")


def test_r46_quoted_data_inside_an_unquoted_uri_is_masked() -> None:
    from openadapt.transducer_fields import iter_uri_spans
    from openadapt.transducer_quantity import money_count, quantity_count

    text = "data:text/plain,'$1234.00'"
    assert iter_uri_spans(text) == [(0, len(text) - 1)]
    assert money_count("$1234.00", text) == 0
    assert quantity_count("$1234.00", text) == 0
    assert money_count("$1234.00", f"Paid $1234.00 via {text}") == 1


@pytest.mark.parametrize("brk", [" ", " ", "\x0b", "\x0c", "\x85", "\r"])
def test_r46_every_unicode_line_break_ends_a_line(brk: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    u = "https://a.test/P"
    assert not value_in_confirmed_writes(u, [f"URL{brk}{u}!"])
    assert value_in_confirmed_writes(f"{u}!", [f"URL{brk}{u}!"])


def test_r46_a_closing_quote_and_bang_are_never_a_uris_own() -> None:
    from openadapt.transducer_fields import uris_of
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert uris_of(f'Save "{R46_A}"!') == {R46_A}
    assert value_in_confirmed_writes(R46_A, [f'Save "{R46_A}"!'])
    assert not value_in_confirmed_writes(R46_A, [f'Save "{R46_A}!"'])


@pytest.mark.parametrize("shown", ["EUR + 5", "+ 5 EUR", "€ + 5", "+ €5", "EUR +5"])
def test_r46_a_spaced_plus_is_part_of_the_amount(shown: str) -> None:
    from openadapt.transducer_quantity import same_money

    assert not same_money(shown, "5 EUR")
    assert same_money(shown, "+5 EUR")
    obs = compile_write_obligations("Set Amount to '5 EUR'.")
    assert not _r44_ok(obs, f"Amount: {shown}")
    assert _r44_ok(obs, "Amount: EUR 5")


@pytest.mark.parametrize("shown", ["- 5 EUR", "USD - 10", "€ − 5"])
def test_r46_a_spaced_minus_is_part_of_the_amount(shown: str) -> None:
    from openadapt.transducer_quantity import same_money

    value = shown.replace(" - ", " ").replace("- ", "").replace(" − ", " ")
    assert not same_money(shown, value)


@pytest.mark.parametrize(
    ("label", "other"),
    [("Shipping Code", "Billing Code"), ("Record ID", "Parent ID")],
)
def test_r47_a_multi_word_identity_needs_every_word(label: str, other: str) -> None:
    obs = compile_write_obligations(
        f"Open the record whose {label} is 'A'. Set Status to 'Ready'."
    )
    assert ("record_identity", label, "A") in [
        (o.kind, o.label, o.expected_value) for o in obs
    ]
    assert not _r44_ok(obs, f"{other}: A\nStatus: Ready")
    assert _r44_ok(obs, f"{label}: A\nStatus: Ready")
    one = compile_write_obligations(
        "Open the record with ID 'A'. Set Status to 'Ready'."
    )
    assert _r44_ok(one, "Patient ID: A\nStatus: Ready")


def test_r47_a_pin_never_proves_a_named_identity_another_field_shows() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'A'. Set Status to 'Ready'."
    )
    text = "Note: A\nStatus: Ready"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Ready"], ["A"]).ok
    assert evaluate_reopened_record(obs, "Ref: A\nStatus: Ready", ["Ready"], ["A"]).ok
    assert evaluate_reopened_record(obs, "Record A\nStatus: Ready", ["Ready"], ["A"]).ok


def test_r47_a_written_field_never_proves_a_fallback_identity() -> None:
    obs = compile_write_obligations(
        "Open the record named 'Alpha'. Set Note to 'Alpha'."
    )
    text = "Name: Beta\nNote: Alpha"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Alpha"], ["Alpha"]).ok
    assert _r44_ok(obs, "Name: Alpha\nNote: Alpha")
    shown = "Name: Alpha\nNote: Alpha"
    assert evaluate_reopened_record(obs, shown, ["Alpha"], ["Alpha"]).ok


def test_r47_a_quoted_urls_punctuation_is_its_own_alone_too() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import url_text_count, urls_shown

    u, quoted = "https://a.test/P", '"https://a.test/P,"'
    assert url_text_count(u, quoted) == 0
    assert not urls_shown(u, quoted)
    assert not value_in_confirmed_writes(u, [quoted])
    assert value_in_confirmed_writes(u, [f'"{u}"'])
    ident = CompiledFieldObligation("id", "record_identity", "Ref", R46_A)
    write = CompiledFieldObligation("w", "write", "Link", u)
    text = f"Ref: {R46_A}\nLink: {quoted}"
    assert not evaluate_reopened_record([ident, write], text, [quoted], [R46_A]).ok


@pytest.mark.parametrize("sign", ["+", "-", "−"])
def test_r47_a_spaced_sign_suffix_amount_is_read_whole(sign: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import money_count, same_money

    spaced, tight = f"{sign} 5 EUR", f"{sign}5 EUR"
    assert same_money(tight, spaced)
    assert money_count(tight, spaced) == 1
    assert value_in_confirmed_writes(tight, [spaced])
    assert not value_in_confirmed_writes("5 EUR", [spaced])
    v = f"https://a.test/P for {spaced}"
    assert not value_in_confirmed_writes(v, [f"{v} / 10 kg"])
    assert value_in_confirmed_writes(v, [f"Sent {v}."])
    kg = f"https://a.test/P for {sign} 5 kg"
    assert not value_in_confirmed_writes(kg, [f"{kg} / 10 mL"])
    assert value_in_confirmed_writes(kg, [f"Sent {kg}."])


def test_r47_a_rate_after_a_spaced_sign_amount_authorizes_no_repeat() -> None:
    v = "https://a.test/P for + 5 EUR"
    assert not _r23_repeat(v, f"Save {v} then {v} / 10 kg")
    assert _r23_repeat(v, f"Save {v} then {v} again.")


def test_r47_folding_that_lengthens_text_keeps_a_codes_case() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    v = "https://a.test/P for EUR 5"
    assert not value_in_confirmed_writes(v, [f"İşlem {v} %"])
    assert value_in_confirmed_writes(v, [f"İşlem {v}"])


def test_r47_the_repeat_gate_reads_a_code_in_its_own_case() -> None:
    v = "https://a.test/P for EUR 5"
    assert not _r23_repeat(v, f"Save {v} then {v} / 10 kg")
    assert _r23_repeat(v, f"Save {v} then {v} again.")


def test_r47_a_bulleted_quoted_value_keeps_its_period() -> None:
    obs = compile_write_obligations(
        "Fill in these fields:\n- Link: 'https://a.test/P?op=.'"
    )
    assert [o.expected_value for o in obs if o.kind == "write"] == [
        "https://a.test/P?op=."
    ]
    obs = compile_write_obligations("Fill in these fields:\n- Note: Ready.")
    assert [o.expected_value for o in obs if o.kind == "write"] == ["Ready"]


def test_r47_a_quoted_uri_ending_in_a_comma_is_that_uri() -> None:
    from openadapt.transducer_fields import iter_uri_spans, uris_of

    url = "https://a.test/P,"
    assert iter_uri_spans(url) == [(0, len(url))]
    assert uris_of(f"See {url} now") == {"https://a.test/P"}
    obs = compile_write_obligations(f"Set Link to '{url}'.")
    assert ("write", "Link", url) in [(o.kind, o.label, o.expected_value) for o in obs]
    assert _r44_ok(obs, f"Link: '{url}'")
    assert not _r44_ok(obs, "Link: https://a.test/P")
    urn = compile_write_obligations("Set Ref to 'urn:example:A,'.")
    assert _r44_ok(urn, "Ref: 'urn:example:A,'")
    assert not _r44_ok(urn, "Ref: urn:example:A")


def test_r48_a_one_character_qualifier_names_another_identity() -> None:
    obs = compile_write_obligations(
        "Open the record whose Zone A Code is 'N7'. Set Status to 'Ready'."
    )
    other = "Zone B Code: N7\nStatus: Ready"
    assert not _r44_ok(obs, other)
    assert not evaluate_reopened_record(obs, other, ["Ready"], ["N7"]).ok
    own = "Zone A Code: N7\nStatus: Ready"
    assert _r44_ok(obs, own)
    assert evaluate_reopened_record(obs, own, ["Ready"], ["N7"]).ok


def test_r48_a_field_label_never_shows_a_pinned_value() -> None:
    obs = compile_write_obligations(
        "Open the record with ID 'Batch'. Set Status to 'Ready'."
    )
    text = "Batch ID: B\nStatus: Ready"
    assert not evaluate_reopened_record(obs, text, ["Ready"], ["Batch"]).ok
    assert not _r44_ok(obs, text)
    shown = "Batch ID: Batch\nStatus: Ready"
    assert evaluate_reopened_record(obs, shown, ["Ready"], ["Batch"]).ok


def test_r48_a_line_below_an_empty_field_is_its_value_before_a_bar() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'A'. Set Status to 'Ready'."
    )
    text = "Note:\nA | Status: Ready"
    assert not evaluate_reopened_record(obs, text, ["Ready"], ["A"]).ok
    assert not _r44_ok(obs, text)
    shown = "Ref:\nA | Status: Ready"
    assert evaluate_reopened_record(obs, shown, ["Ready"], ["A"]).ok


@pytest.mark.parametrize("label", ["Delivery Note", "ID"])
def test_r48_a_field_a_write_matches_never_proves_a_fallback_identity(
    label: str,
) -> None:
    obs = compile_write_obligations(
        f"Open the record named 'Alpha'. Set {label} to 'Alpha'."
    )
    shown = "Note" if label == "Delivery Note" else label
    text = f"Name: Beta\n{shown}: Alpha"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Alpha"], ["Alpha"]).ok
    both = f"Name: Alpha\n{shown}: Alpha"
    assert _r44_ok(obs, both)
    assert evaluate_reopened_record(obs, both, ["Alpha"], ["Alpha"]).ok


def test_r48_a_spaced_sign_keeps_its_units_case_and_refuses_a_rate() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import quantity_count

    v = "https://docs.test/Q for + 5 MW"
    assert not value_in_confirmed_writes(v, [v.replace("MW", "mW")])
    assert value_in_confirmed_writes(v, [f"Sent {v}."])
    assert quantity_count("Output + 5 MW", "Output + 5 MW / 10 kg") == 0
    assert not value_in_confirmed_writes("Output + 5 MW", ["Output + 5 MW / 10 kg"])
    assert not value_in_confirmed_writes("Output + 5 MW", ["Output + 5 mW"])
    assert value_in_confirmed_writes("Output + 5 MW", ["Output + 5 MW"])


def test_r48_a_spaced_percent_after_a_suffix_amount_makes_it_another() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    v = "https://w.test/J for + 8 CHF"
    assert not value_in_confirmed_writes(v, [v + " %"])
    assert value_in_confirmed_writes(v, [f"Sent {v}."])
    assert not _r23_repeat(v, f"Save {v} then {v} %")
    assert _r23_repeat(v, f"Save {v} then {v} again.")


def test_r48_a_spaced_sign_amount_said_twice_allows_its_repeat() -> None:
    from openadapt.transducer_quantity import money_count, quantity_count

    v, said = "+ 24 CHF", "Save + 24 CHF then save + 24 CHF again."
    assert money_count(v, said) == 2
    assert quantity_count(v, said) == 2
    assert _r23_repeat(v, said)
    assert not _r23_repeat(v, "Save + 24 CHF then save + 24 CHF % again.")


def test_r48_a_uris_literal_last_period_or_paren_is_its_own() -> None:
    from openadapt.transducer_fields import iter_uri_spans, uris_of
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    obs = compile_write_obligations(
        "Fill in these fields:\n- Link: 'https://kb.test/file.'"
    )
    assert [o.expected_value for o in obs if o.kind == "write"] == [
        "https://kb.test/file."
    ]
    assert not _r44_ok(obs, "Link: https://kb.test/file")
    assert not value_in_confirmed_writes(
        "https://kb.test/file.", ["https://kb.test/file"]
    )
    assert value_in_confirmed_writes("https://kb.test/file.", ["https://kb.test/file."])
    cut, whole = "https://kb.test/wiki/Item_(draft", "https://kb.test/wiki/Item_(draft)"
    assert uris_of(f"See {whole} now") == {whole}
    assert uris_of(f"(see {cut.replace('_(draft', '')})") == {
        "https://kb.test/wiki/Item"
    }
    assert iter_uri_spans("(https://a.test/P)") == [(1, 17)]
    assert not value_in_confirmed_writes(cut, [whole])
    assert not value_in_confirmed_writes(cut, [f"See {whole} now"])
    assert value_in_confirmed_writes(whole, [f"See {whole}."])
    cut_obs = compile_write_obligations(f"Set Link to '{cut}'.")
    assert not _r44_ok(cut_obs, f"Link: {whole}")
    assert _r44_ok(cut_obs, f"Link: '{cut}'")


def test_r48_a_field_value_uri_keeps_its_last_comma() -> None:
    from openadapt.transducer_fields import uris_of

    pin = "https://kb.test/p,"
    ident = CompiledFieldObligation("id", "record_identity", "Ref", pin)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    text = f"Ref: {pin}\nStatus: Ready"
    assert uris_of(f"Ref: {pin}") == {pin}
    assert _r44_ok([ident, write], text)
    assert evaluate_reopened_record([ident, write], text, ["Ready"], [pin]).ok
    assert uris_of(f"See {pin} now") == {"https://kb.test/p"}


def test_r48_a_value_is_keeps_a_uris_own_last_period() -> None:
    from openadapt.transducer_v3_runtime import _value_is

    assert not _value_is("https://kb.test/file", "https://kb.test/file.")
    assert _value_is("https://kb.test/file.", "https://kb.test/file.")
    assert _value_is("https://kb.test/Case.", "https://kb.test/Case")


@pytest.mark.parametrize("own, other", [("x", "Y"), ("Y", "x"), ("2", "3")])
def test_r49_a_lowercase_one_character_qualifier_names_another_identity(
    own: str, other: str
) -> None:
    obs = compile_write_obligations(
        f"Open the record whose Zone {own} Code is 'N7'. Set Status to 'Processed'."
    )
    wrong = f"Zone {other} Code: N7\nStatus: Processed"
    assert not _r44_ok(obs, wrong)
    assert not evaluate_reopened_record(obs, wrong, ["Processed"], ["N7"]).ok
    right = f"Zone {own} Code: N7\nStatus: Processed"
    assert _r44_ok(obs, right)
    assert evaluate_reopened_record(obs, right, ["Processed"], ["N7"]).ok


def test_r49_a_caller_pin_never_shows_in_a_field_label() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    write = CompiledFieldObligation("w", "write", "Status", "Processed")
    label = "Batch ID: B\nStatus: Processed"
    assert not evaluate_reopened_record([write], label, ["Processed"], ["Batch"]).ok
    assert not _shows_pins(label, {"id": "Batch"})
    for shown in ("ID: Batch\nStatus: Processed", "Batch\nStatus: Processed"):
        assert evaluate_reopened_record([write], shown, ["Processed"], ["Batch"]).ok
        assert _shows_pins(shown, {"id": "Batch"})
    # A heading before a label naming its pinned value's key is the
    # pinned record's own.
    header = "Ada Quill DOB: 1959-08-03\nStatus: Processed"
    pins = {"patient": "Ada Quill", "date_of_birth": "1959-08-03"}
    assert _shows_pins(header, pins)
    assert evaluate_reopened_record([write], header, ["Processed"], pins).ok


def test_r49_a_longer_field_value_never_proves_a_shorter_identity() -> None:
    ident = CompiledFieldObligation("id", "record_identity", "Ref", "N7")
    write = CompiledFieldObligation("w", "write", "Status", "Processed")
    longer = "Customer Ref: N7 West\nStatus: Processed"
    assert not _r44_ok([ident, write], longer)
    assert not evaluate_reopened_record(
        [ident, write], longer, ["Processed"], ["N7"]
    ).ok
    for whole in (
        "Customer Ref: N7\nStatus: Processed",
        "Record N7\nStatus: Processed",
    ):
        assert evaluate_reopened_record([ident, write], whole, ["Processed"], ["N7"]).ok


@pytest.mark.parametrize("layout", ["Note\tAlbion", "Note\nAlbion"])
def test_r49_a_tab_or_bare_label_write_never_proves_a_fallback_identity(
    layout: str,
) -> None:
    obs = compile_write_obligations(
        "Open the record named 'Albion'. Set Note to 'Albion'."
    )
    text = f"Name: Beta\n{layout}"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Albion"], ["Albion"]).ok
    both = f"Name: Albion\n{layout}"
    assert evaluate_reopened_record(obs, both, ["Albion"], ["Albion"]).ok


def test_r49_a_field_sharing_only_a_word_with_a_write_still_shows_identity() -> None:
    obs = compile_write_obligations(
        "Open the record named 'North'. Set Account Status to 'Processed'."
    )
    text = "Account Name: North\nAccount Status: Processed"
    assert _r44_ok(obs, text)
    assert evaluate_reopened_record(obs, text, ["Processed"], ["North"]).ok
    other = "Account Name: South\nAccount Status: Processed"
    assert not _r44_ok(obs, other)
    assert not evaluate_reopened_record(obs, other, ["Processed"], ["North"]).ok


def test_r49_two_urls_never_jointly_prove_a_literal_period() -> None:
    from openadapt.transducer_fields import shows_whole_uri
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    v = "https://kb.test/file."
    both = "See https://kb.test/file and https://kb.test/file.csv"
    assert not shows_whole_uri(v, both)
    assert not shows_whole_uri(v, "https://kb.test/file.csv")
    assert not value_in_confirmed_writes(v, [both])
    assert shows_whole_uri(v, "See https://kb.test/file.")
    assert shows_whole_uri(v, "Link: 'https://kb.test/file.'")
    assert value_in_confirmed_writes(v, ["See https://kb.test/file."])


def test_r49_runtime_read_back_keeps_a_literal_last_period() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _value_is

    url = SavedWrite("f|Link", "https://kb.test/file.", 0)
    assert not _read_back_in(url, "Resource: https://kb.test/file")
    assert _read_back_in(url, "Resource: https://kb.test/file.")
    urn = SavedWrite("f|Link", "urn:example:file.", 0)
    assert not _read_back_in(urn, "Link: urn:example:file")
    assert _read_back_in(urn, "Link: urn:example:file.")
    assert not _value_is("urn:example:file", "urn:example:file.")
    assert _value_is("urn:example:file.", "urn:example:file.")
    assert _value_is("https://kb.test/Case.", "https://kb.test/Case")


def test_r49_a_repeat_counts_only_mentions_with_a_literal_last_period() -> None:
    from openadapt.transducer_quantity import url_text_count

    v = "https://kb.test/file."
    cut = "Save https://kb.test/file then https://kb.test/file again"
    assert url_text_count(v, cut) == 0
    assert (
        url_text_count(v, "See https://kb.test/file. and https://kb.test/file.csv") == 1
    )
    assert (
        url_text_count(v, "Save https://kb.test/file. then https://kb.test/file. again")
        == 2
    )
    assert (
        url_text_count(
            "urn:example:file.", "Save urn:example:file then urn:example:file"
        )
        == 0
    )
    assert not _r23_repeat(v, cut)


@pytest.mark.parametrize(
    "text",
    [
        "Status: Processed | Customer Ref: https://kb.test/p,",
        "Customer Ref: https://kb.test/p, | Status: Processed",
    ],
)
def test_r49_a_bar_parted_field_uri_keeps_its_last_comma(text: str) -> None:
    from openadapt.transducer_fields import uris_of

    pin = "https://kb.test/p"
    ident = CompiledFieldObligation("id", "record_identity", "Ref", pin)
    write = CompiledFieldObligation("w", "write", "Status", "Processed")
    assert pin + "," in uris_of(text)
    assert not _r44_ok([ident, write], text)
    assert not evaluate_reopened_record([ident, write], text, ["Processed"], [pin]).ok
    exact = text.replace("p,", "p")
    assert evaluate_reopened_record([ident, write], exact, ["Processed"], [pin]).ok


def test_r49_a_quoted_literal_period_uri_verifies_fresh() -> None:
    from openadapt.transducer_obligations import field_value_matches

    v = "https://kb.test/file."
    obs = compile_write_obligations(f"Set Link to '{v}'.")
    assert ("write", "Link", v) in [(o.kind, o.label, o.expected_value) for o in obs]
    assert _r44_ok(obs, f"Link: '{v}'")
    assert _r44_ok(obs, f"Link: {v}")
    assert not _r44_ok(obs, "Link: https://kb.test/file")
    assert not _r44_ok(obs, "Link: https://kb.test/file.csv")
    assert field_value_matches(v, f"'{v}'")
    assert field_value_matches("urn:example:file.", "'urn:example:file.'")
    assert not field_value_matches("urn:example:file.", "urn:example:file")


def test_r49_a_following_field_line_keeps_a_urns_last_comma() -> None:
    from openadapt.transducer_fresh_view import has_whole_token

    pin = "urn:example:file,"
    assert has_whole_token(pin, "Ref: urn:example:file,\nStatus: Ready")
    assert has_whole_token(pin, "Ref: urn:example:file,")
    assert not has_whole_token(pin, "Ref: urn:example:file\nStatus: Ready")
    assert not has_whole_token(pin, "See urn:example:file, then go")


def test_r50_a_write_label_inside_a_longer_field_never_proves_a_fallback() -> None:
    obs = compile_write_obligations(
        "Open the record named 'Albion'. Set Note to 'Albion'."
    )
    text = "Name: Beta\nDelivery Note: Albion"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Albion"], ["Albion"]).ok
    both = "Name: Albion\nDelivery Note: Albion"
    assert _r44_ok(obs, both)
    assert evaluate_reopened_record(obs, both, ["Albion"], ["Albion"]).ok


def test_r50_two_fields_values_never_join_into_one_pin() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins("Carrier: Copper\nRegion: Bay", {"account": "Copper Bay"})
    assert _shows_pins("Account: Copper Bay", {"account": "Copper Bay"})
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    split = "Carrier: Copper\nRegion: Bay\nStatus: Ready"
    assert not evaluate_reopened_record([write], split, ["Ready"], ["Copper Bay"]).ok
    whole = "Account: Copper Bay\nStatus: Ready"
    assert evaluate_reopened_record([write], whole, ["Ready"], ["Copper Bay"]).ok


def test_r50_a_label_never_shows_a_pin_beside_another_pinned_value() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins("Batch ID\tB", {"record": "Batch"})
    assert _shows_pins("ID\tBatch", {"record": "Batch"})
    pins = {"name": "Batch", "code": "B"}
    assert not _shows_pins("Batch ID: B", pins)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    label = "Batch ID: B\nStatus: Ready"
    assert not evaluate_reopened_record([write], label, ["Ready"], pins).ok
    # The pin's own key labels its value after a heading naming the other.
    header = "Ada Quill DOB: 1959-08-03\nStatus: Ready"
    pinned = {"patient": "Ada Quill", "date_of_birth": "1959-08-03"}
    assert _shows_pins(header, pinned)
    assert evaluate_reopened_record([write], header, ["Ready"], pinned).ok
    assert not evaluate_reopened_record(
        [write], header, ["Ready"], list(pinned.values())
    ).ok


def test_r50_a_tab_field_is_a_field_fresh_and_reopened() -> None:
    from openadapt.transducer_fields import FIELD_BARRIER
    from openadapt.transducer_obligations import _field_parts, field_values_only

    obs = compile_write_obligations(
        "Open the record with Ref 'N7'. Set Status to 'Processed'."
    )
    for text in (
        "Customer Ref\tN7 West\nStatus: Processed",
        "Note\tN7\nStatus: Processed",
    ):
        assert not _r44_ok(obs, text)
        assert not evaluate_reopened_record(obs, text, ["Processed"], ["N7"]).ok
    whole = "Customer Ref\tN7\nStatus: Processed"
    assert _r44_ok(obs, whole)
    assert evaluate_reopened_record(obs, whole, ["Processed"], ["N7"]).ok
    assert _field_parts("Note\turn:example:AX") == [("Note", "urn:example:AX")]
    assert _field_parts("See urn:example:AX") == []
    values = field_values_only("Note\turn:example:AX")
    assert values.strip(" " + FIELD_BARRIER) == "urn:example:AX"


@pytest.mark.parametrize("own, other", [("α", "β"), ("β", "α"), ("é", "è")])
def test_r50_a_unicode_one_character_qualifier_names_another_identity(
    own: str, other: str
) -> None:
    obs = compile_write_obligations(
        f"Open the record whose Zone {own} Code is 'N7'. Set Status to 'Processed'."
    )
    wrong = f"Zone {other} Code: N7\nStatus: Processed"
    assert not _r44_ok(obs, wrong)
    assert not evaluate_reopened_record(obs, wrong, ["Processed"], ["N7"]).ok
    right = f"Zone {own} Code: N7\nStatus: Processed"
    assert _r44_ok(obs, right)
    assert evaluate_reopened_record(obs, right, ["Processed"], ["N7"]).ok


def test_r50_a_url_pin_keeps_its_literal_last_period() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pin = "https://q.test/AX."
    assert not _shows_pins("Ref: https://q.test/AX", {"ref": pin})
    assert not _shows_pins("https://q.test/AX\nRef: https://q.test/AX", {"ref": pin})
    assert _shows_pins(f"Ref: {pin}", {"ref": pin})
    assert _shows_pins("Ref: https://q.test/AX", {"ref": "https://q.test/AX"})


@pytest.mark.parametrize("uri", ["urn:example:AX", "https://q.test/AX"])
def test_r50_a_semicolon_parted_field_uri_keeps_its_last_comma(uri: str) -> None:
    from openadapt.transducer_fields import uris_of
    from openadapt.transducer_v3_runtime import _shows_pins

    text = f"Status: Done; Ref: {uri},"
    assert uri + "," in uris_of(text)
    assert not _shows_pins(text, {"record": uri})
    assert _shows_pins(text, {"record": uri + ","})
    assert _shows_pins(f"Status: Done; Ref: {uri}", {"record": uri})
    # A clause in a value is no field: its comma ends the sentence.
    assert uri in uris_of(f"Notes: Ships Monday; see {uri}, then call")


@pytest.mark.parametrize("close", ["'", ")"])
def test_r50_a_closing_quote_or_bracket_is_never_a_uris_own(close: str) -> None:
    from openadapt.transducer_fields import shows_whole_uri
    from openadapt.transducer_quantity import url_text_count

    open_ = "(" if close == ")" else close
    v = f"urn:example:AX{close}"
    wrapped = f"{open_}urn:example:AX{close}"
    assert not shows_whole_uri(v, f"See {wrapped}")
    assert url_text_count(v, f"See {wrapped} then {wrapped}") == 0
    assert not _r23_repeat(v, f"See {wrapped} then {wrapped}")
    url = "https://kb.test/file."
    assert shows_whole_uri(url, f"See {url}")
    assert url_text_count(url, f"Save {url} then {url} again") == 2


def test_r50_a_quoted_url_keeps_its_literal_last_period() -> None:
    from openadapt.transducer_fresh_view import (
        has_whole_token,
        value_in_confirmed_writes,
    )

    v = "https://q.test/File."
    assert has_whole_token(v, f"Ref: '{v}'")
    assert has_whole_token(v, f"Ref: {v}")
    assert not has_whole_token(v, "Ref: 'https://q.test/File'")
    assert value_in_confirmed_writes(
        "https://kb.test/file.", ["See 'https://kb.test/file.' ok"]
    )
    assert not value_in_confirmed_writes(
        "https://kb.test/file.", ["See 'https://kb.test/file' ok"]
    )


@pytest.mark.parametrize("brk", ["\r", "\r\n", "\u2028", "\x0b", "\x85"])
def test_r50_any_line_break_keeps_a_urns_last_comma(brk: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    pin = "urn:example:file,"
    assert value_in_confirmed_writes(pin, [f"Ref: {pin}{brk}Status: Ready"])
    assert not value_in_confirmed_writes(
        pin, [f"Ref: urn:example:file{brk}Status: Ready"]
    )


def test_r50_a_compact_bar_row_shows_each_url() -> None:
    from openadapt.transducer_quantity import urls_shown
    from openadapt.transducer_v3_runtime import _shows_pins

    row = "Site:https://left.test/P|Ref:https://right.test/A,"
    assert _shows_pins(row, {"ref": "https://right.test/A,"})
    assert urls_shown("https://left.test/P", row)
    assert not _shows_pins(row, {"ref": "https://right.test/A"})
    assert not urls_shown("https://other.test", "see /https://other.test")


@pytest.mark.parametrize(
    "layout",
    [
        "Delivery Note: Albion",
        "Delivery Note:\nAlbion",
        "Delivery Note\nAlbion",
        "Delivery Note\tAlbion",
    ],
)
def test_r51_a_field_holding_a_written_value_never_proves_a_fallback(
    layout: str,
) -> None:
    obs = compile_write_obligations(
        "Open the record named 'Albion'. Set Shipping Note to 'Albion'."
    )
    text = f"Name: Beta\n{layout}"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Albion"], ["Albion"]).ok
    obs = compile_write_obligations(
        "Open the record named 'North'. Set Account Status to 'Processed'."
    )
    kept = "Account Name: North\nAccount Status: Processed"
    assert _r44_ok(obs, kept)
    assert evaluate_reopened_record(obs, kept, ["Processed"], ["North"]).ok


@pytest.mark.parametrize("pin", ["Copper Bay", "Copper | Bay"])
def test_r51_a_blanked_label_leaves_no_printable_barrier(pin: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins("Carrier: Copper\nRegion: Bay", {"record": pin})
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    split = "Carrier: Copper\nRegion: Bay\nStatus: Ready"
    assert not evaluate_reopened_record([write], split, ["Ready"], [pin]).ok


def test_r51_a_heading_label_with_another_value_never_heads_the_record() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Batch", "id": "B"}
    text = "Batch ID: B\nBatch ID: C"
    assert not _shows_pins(text, pins)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    both = text + "\nStatus: Ready"
    assert not evaluate_reopened_record([write], both, ["Ready"], pins).ok
    one = "Batch ID: B\nStatus: Ready"
    assert _shows_pins(one, pins)
    assert evaluate_reopened_record([write], one, ["Ready"], pins).ok


def test_r51_a_tab_field_ends_at_the_next_bar_field() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins("Carrier\tCopper | Previous Ref: N7", {"record": "N7"})
    assert _shows_pins("Carrier\tCopper | Ref: N7", {"record": "N7"})


@pytest.mark.parametrize(
    "above", ["Previous Note:\nRef\tQ8", "State\tArchived\n  Ref: Q8"]
)
def test_r51_a_current_tab_field_is_never_history(above: str) -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'N7'. Set Status to 'Ready'."
    )
    text = f"{above}\nRef: N7\nStatus: Ready"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Ready"], ["N7"]).ok
    clean = "Ref: N7\nStatus: Ready"
    assert _r44_ok(obs, clean)
    assert evaluate_reopened_record(obs, clean, ["Ready"], ["N7"]).ok


def test_r51_a_decomposed_qualifier_compiles_like_a_precomposed_one() -> None:
    def ids(text: str) -> list[tuple[str, str]]:
        obs = compile_write_obligations(text)
        return [(o.label, o.expected_value) for o in obs if o.kind != "write"]

    task = "Open the record whose Zone {} Code is 'N7'. Set Status to 'Ready'."
    assert ids(task.format("e\u0301")) == ids(task.format("\u00e9")) != []
    for typed, shown in (("\u00e9", "e\u0301"), ("e\u0301", "\u00e9")):
        obs = compile_write_obligations(task.format(typed))
        text = f"Zone {shown} Code: N7\nStatus: Ready"
        assert _r44_ok(obs, text)
        assert evaluate_reopened_record(obs, text, ["Ready"], ["N7"]).ok
        other = f"Zone {shown} Code: Q8\nRef: N7\nStatus: Ready"
        assert not _r44_ok(obs, other)


def test_r51_a_period_url_pin_shows_on_one_standalone_occurrence() -> None:
    from openadapt.transducer_quantity import urls_shown
    from openadapt.transducer_v3_runtime import _shows_pins

    u = "https://inventory.test/Box"
    text = u + "\nNext: /" + u + "."
    assert not urls_shown(u + ".", text)
    assert not _shows_pins(text, {"record": u + "."})
    assert urls_shown(u + ".", f"Ref: '{u}.'")
    assert urls_shown(u + ".", f"See {u}.")


@pytest.mark.parametrize("uri", ["urn:example:A,", "https://a.test/A,"])
def test_r51_a_following_semicolon_field_keeps_a_uris_comma(uri: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    text = f"Status: OK; Ref: {uri}; Stage: Ready"
    assert value_in_confirmed_writes(uri, [text])
    assert not value_in_confirmed_writes(uri.rstrip(","), [text])


def test_r51_an_enclosing_bracket_never_ends_a_runtime_urn_pin() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins("See (urn:example:P)", {"record": "urn:example:P)"})
    assert _shows_pins("See (urn:example:P)", {"record": "urn:example:P"})


def test_r51_a_closing_bracket_after_punctuation_is_the_wrappers() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    text = "See (urn:example:part.)"
    assert not value_in_confirmed_writes("urn:example:part.)", [text])
    assert value_in_confirmed_writes("urn:example:part.", ["Ref: urn:example:part."])


def test_r51_a_tab_aligning_a_separator_keeps_the_field() -> None:
    obs = compile_write_obligations(
        "Open the record with Ref 'N7'. Set Status to 'Ready'."
    )
    text = "Ref\t: N7\nStatus: Ready"
    assert _r44_ok(obs, text)
    assert evaluate_reopened_record(obs, text, ["Ready"], ["N7"]).ok


def test_r52_a_nukta_letter_keeps_the_identity_obligation() -> None:
    obs = compile_write_obligations(
        "Open the record whose Zone क़ Code is 'K4'. Set Phase to 'Done'."
    )
    assert [o.expected_value for o in obs if o.kind != "write"] == ["K4"]
    other = "Zone क़ Code: X8\nRef: K4\nPhase: Done"
    assert not _r44_ok(obs, other)
    assert not evaluate_reopened_record(obs, other, ["Done"], ["K4"]).ok
    own = "Zone क़ Code: K4\nPhase: Done"
    assert _r44_ok(obs, own)
    assert evaluate_reopened_record(obs, own, ["Done"], ["K4"]).ok


def test_r52_a_quoted_value_is_never_respelled() -> None:
    url = "https://r.test/Café"
    obs = compile_write_obligations(f"Set Link to '{url}'.")
    assert [o.expected_value for o in obs] == [url]
    assert _r44_ok(obs, f"Link: {url}")
    assert not _r44_ok(obs, "Link: https://r.test/Café")


def test_r52_a_compact_uri_pair_is_no_uri_with_its_own_end() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    v = "https://a.test/A|https://b.test/B"
    assert not value_in_confirmed_writes(v, [v + "eta"])
    assert not _shows_pins(v + "eta", {"record": v})
    assert value_in_confirmed_writes(v, [v])
    assert _shows_pins(v, {"record": v})


def test_r52_a_decomposed_label_inside_a_line_is_a_field() -> None:
    obs = compile_write_obligations(
        "Open the record whose Zone é Code is 'N7'. Set Status to 'Ready'."
    )
    text = "Zone é Code: N7\nCarrier: Copper | Zone é Code: Q8\nStatus: Ready"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Ready"], ["N7"]).ok
    clean = "Zone é Code: N7\nCarrier: Copper\nStatus: Ready"
    assert _r44_ok(obs, clean)
    assert evaluate_reopened_record(obs, clean, ["Ready"], ["N7"]).ok


def test_r52_a_tab_field_after_a_bar_is_its_own_field() -> None:
    from openadapt.transducer_fields import split_fields
    from openadapt.transducer_v3_runtime import _shows_pins

    text = "Carrier\tCopper | Previous Ref\tN7"
    assert split_fields(text) == ["Carrier\tCopper", "Previous Ref\tN7"]
    assert not _shows_pins(text, {"record": "N7"})
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    both = text + "\nStatus: Ready"
    assert not evaluate_reopened_record([write], both, ["Ready"], ["N7"]).ok
    assert _shows_pins("Carrier\tCopper | Ref\tN7", {"record": "N7"})


@pytest.mark.parametrize("sep", ["", ":"])
def test_r52_a_bulleted_written_value_never_proves_a_fallback(sep: str) -> None:
    obs = compile_write_obligations(
        "Open the record named 'Albion'. Set Shipping Note to 'Albion'."
    )
    text = f"Name: Beta\nDelivery Note{sep}\n• Albion"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Albion"], ["Albion"]).ok


def test_r52_a_repeated_key_label_with_another_value_names_no_record() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Batch", "id": "B"}
    text = "Name: Batch\nBatch ID: B\nBatch ID: C"
    assert not _shows_pins(text, pins)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    both = text + "\nStatus: Ready"
    assert not evaluate_reopened_record([write], both, ["Ready"], pins).ok
    one = "Name: Batch\nBatch ID: B\nStatus: Ready"
    assert _shows_pins(one, pins)
    assert evaluate_reopened_record([write], one, ["Ready"], pins).ok


def test_r52_reopened_keeps_the_case_of_a_repeated_urn() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Batch", "id": "urn:demo:X"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "Batch ID: urn:demo:X\nBatch ID: urn:demo:x\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    same = "Batch ID: urn:demo:X\nBatch ID: URN:demo:X\nPhase: Done"
    assert evaluate_reopened_record([write], same, ["Done"], pins).ok


def test_r52_a_bracket_open_before_prose_wraps_the_uri() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:example:AX)"
    assert not value_in_confirmed_writes(uri, ["(see urn:example:AX)"])
    assert not _shows_pins("(see urn:example:AX)", {"record": uri})
    assert value_in_confirmed_writes(uri, ["Ref: urn:example:AX)"])
    assert value_in_confirmed_writes(uri, ["Note: (done) | Ref: urn:example:AX)"])


def test_r52_a_runtime_urn_pin_never_ends_a_path() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    for pin in ("urn:example:N7.", "urn:example:N7"):
        assert not _shows_pins(f"Details: /archive/{pin}", {"record": pin})
        assert _shows_pins(f"Ref: {pin}", {"record": pin})


@pytest.mark.parametrize("sep", [",", ";"])
def test_r52_a_comma_started_field_keeps_a_uris_comma(sep: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    row = f"Phase: Done{sep} Ref: https://r.test/K,"
    assert value_in_confirmed_writes("https://r.test/K,", [row])
    assert not value_in_confirmed_writes("https://r.test/K", [row])


def test_r53_a_decomposed_checkbox_label_keeps_its_write() -> None:
    obs = compile_write_obligations("Check the Café box. Set Phase to 'Done'.")
    assert len([o for o in obs if o.kind == "write"]) == 2
    text = "Name: Batch\nPhase: Done\nCafé: 0"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Done"], ["Batch"]).ok


def test_r53_a_compact_url_urn_pair_needs_both_uris() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    v = "https://a.test/A|urn:demo:N7"
    assert not value_in_confirmed_writes(v, ["https://a.test/A"])
    obs = compile_write_obligations(f"Set Link to '{v}'.")
    short = "Name: Batch\nLink: https://a.test/A"
    assert not evaluate_reopened_record(obs, short, ["https://a.test/A"], ["Batch"]).ok
    assert value_in_confirmed_writes(v, [v])
    assert evaluate_reopened_record(obs, f"Name: Batch\nLink: {v}", [v], ["Batch"]).ok


def test_r53_a_tab_field_beside_a_bulleted_write_proves_no_identity() -> None:
    obs = compile_write_obligations(
        "Open the record named 'Albion'. Set Note to 'Albion'."
    )
    text = "Name: Beta\nNote:\n• Albion | Ref\tN7"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Albion"], ["Albion"]).ok


def test_r53_an_accented_or_digit_inline_label_is_its_own_field() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    obs = compile_write_obligations(
        "Open the record whose Étage Code is 'K4'. Set Phase to 'Done'."
    )
    text = "Étage Code: K4\nCarrier: Copper | Étage Code: X8\nPhase: Done"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Done"], ["K4"]).ok
    clean = "Étage Code: K4\nCarrier: Copper\nPhase: Done"
    assert _r44_ok(obs, clean)
    assert not _shows_pins("Carrier\tCopper | 2nd Previous Ref\tN7", {"record": "N7"})
    assert _shows_pins("Carrier\tCopper | Ref\tN7", {"record": "N7"})


def test_r53_a_vowel_sign_on_a_word_qualifier_is_kept() -> None:
    obs = compile_write_obligations(
        "Open the record whose Zone कला Code is 'K4'. Set Phase to 'Done'."
    )
    other = "Zone कल Code: K4\nPhase: Done"
    assert not _r44_ok(obs, other)
    assert not evaluate_reopened_record(obs, other, ["Done"], ["K4"]).ok
    own = "Zone कला Code: K4\nPhase: Done"
    assert _r44_ok(obs, own)
    assert evaluate_reopened_record(obs, own, ["Done"], ["K4"]).ok


def test_r53_a_conflicting_key_label_is_not_rescued_by_another_field() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"name": "Batch", "id": "B"}
    text = "Name: Batch\nBatch ID: B\nBatch ID: C\nNote: B"
    assert not _shows_pins(text, pins)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    both = text + "\nStatus: Ready"
    assert not evaluate_reopened_record([write], both, ["Ready"], pins).ok


def test_r53_two_spellings_of_one_label_still_conflict() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    text = "Café ID: B\nCafé ID: C"
    assert not _shows_pins(text, pins)
    write = CompiledFieldObligation("w", "write", "Status", "Ready")
    both = text + "\nStatus: Ready"
    assert not evaluate_reopened_record([write], both, ["Ready"], pins).ok
    one = "Café ID: B\nStatus: Ready"
    assert _shows_pins(one, pins)
    assert evaluate_reopened_record([write], one, ["Ready"], pins).ok


def test_r53_a_list_marker_never_closes_a_later_opener() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    assert not value_in_confirmed_writes("urn:demo:AX)", ["1) (see urn:demo:AX)"])
    assert value_in_confirmed_writes("urn:demo:AX)", ["1) see urn:demo:AX)"])


def test_r53_runtime_uri_pin_comes_from_one_occurrence() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pin = {"record": "urn:demo:AX)"}
    assert not _shows_pins("(urn:demo:AX)\n/archive/urn:demo:AX)", pin)
    assert _shows_pins("Ref: urn:demo:AX)", pin)


def test_r53_a_comma_before_the_next_field_ends_the_uri() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    row = "Ref: https://r.test/K, Phase: Done"
    assert value_in_confirmed_writes("https://r.test/K", [row])
    assert not value_in_confirmed_writes("https://r.test/K,", [row])
    assert _shows_pins(row, {"record": "https://r.test/K"})
    assert not _shows_pins(row, {"record": "https://r.test/K,"})
    for want, ok in (("https://r.test/K", True), ("https://r.test/K,", False)):
        obs = compile_write_obligations(f"Set Ref to '{want}'.")
        shown = f"Name: Batch\n{row}"
        assert evaluate_reopened_record(obs, shown, [row], ["Batch"]).ok is ok
    tail = "Phase: Done, Ref: https://r.test/K,"
    assert value_in_confirmed_writes("https://r.test/K,", [tail])
    assert not value_in_confirmed_writes("https://r.test/K", [tail])


def test_r53_an_opener_in_an_earlier_field_never_wraps_the_uri() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    row = "Reaction: :(; Ref: urn:demo:AX)"
    assert value_in_confirmed_writes("urn:demo:AX)", [row])


def test_r54_separate_fields_never_prove_a_compact_uri_pair() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import url_key
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    v = "https://a.test/A|urn:demo:N7"
    assert url_key(v) == ""
    assert url_key("https://a.test/A") == "https://a.test/A"
    w = SavedWrite("input|link", v, 1, confirmed=True)
    split = "Source: https://a.test/A\nRef: urn:demo:N7"
    assert not _read_back_in(w, split)
    assert not value_in_confirmed_writes(v, [split])
    assert not value_in_confirmed_writes(v, ["urn:demo:N7|https://a.test/A"])
    assert value_in_confirmed_writes(v, [v])
    assert _read_back_in(w, f"Link: {v}")


def test_r54_a_multiline_write_never_borrows_the_next_field() -> None:
    from openadapt.transducer_v3_runtime import _field_entries

    text = "Name: Batch\nNote:\n• Albion | Ref\tN7"
    long = compile_write_obligations("Set Note to 'Albion | Ref N7'.")
    assert not _r44_ok(long, text)
    short = compile_write_obligations("Set Note to 'Albion'.")
    assert _r44_ok(short, text)
    assert evaluate_reopened_record(short, text, ["Albion"], ["Batch"]).ok
    assert _field_entries(text, "Note") == [("Note", "Albion")]


def test_r54_a_canonical_spelling_of_a_checkbox_label_still_contradicts() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Check the Café box. Set Phase to 'Done'.")
    text = "Name: Batch\nPhase: Done\nCafé: 1\nCafé: 0"
    assert not _r44_ok(obs, text)
    assert not evaluate_reopened_record(obs, text, ["Done"], ["Batch"]).ok
    assert _r44_ok(obs, "Name: Batch\nPhase: Done\nCafé: 1")
    for key in ("input|Café", "input|Cafe\u0301"):
        w = SavedWrite(key, "1", 1, confirmed=True)
        assert not _read_back_in(w, "Café: 1\nCafe\u0301: 0")
        assert _read_back_in(w, "Cafe\u0301: 1")


@pytest.mark.parametrize("label", ["2FA", "Option 1️⃣"])
def test_r54_a_digit_or_keycap_checkbox_label_keeps_its_write(label: str) -> None:
    obs = compile_write_obligations(f"Check the {label} box. Set Phase to 'Done'.")
    writes = [o.label for o in obs if o.kind == "write"]
    assert label in writes and "Phase" in writes


def test_r54_a_canonically_equal_pin_key_still_conflicts() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"Café": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "Café: B\nCafé: C\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    one = "Café: B\nPhase: Done"
    assert _shows_pins(one, pins)
    assert evaluate_reopened_record([write], one, ["Done"], pins).ok


def test_r54_an_inline_ampersand_label_is_its_own_field() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "R&D ID: B\nCarrier: Copper | R&D ID: C\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    clean = "R&D ID: B\nCarrier: Copper\nPhase: Done"
    assert _shows_pins(clean, pins)
    assert evaluate_reopened_record([write], clean, ["Done"], pins).ok


def test_r54_a_reopened_record_showing_another_id_is_rejected() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "ID: C\nNote: B\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    own = "ID: B\nPhase: Done"
    assert _shows_pins(own, pins)
    assert evaluate_reopened_record([write], own, ["Done"], pins).ok


def test_r54_runtime_pins_keep_a_units_case() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"capacity": "5 MW"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "Capacity: 5 MW\nCapacity: 5 mW"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record(
        [write], text + "\nPhase: Done", ["Done"], pins
    ).ok
    assert _shows_pins("Capacity: 5 MW", pins)


def test_r54_a_longer_path_never_shows_a_shorter_literal_end() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    short, long = "https://r.test/x/.", "https://r.test/x/.."
    row = f"Ref: {long}"
    assert not value_in_confirmed_writes(short, [row])
    assert not _shows_pins(row, {"record": short})
    assert value_in_confirmed_writes(long, [row])
    assert _shows_pins(row, {"record": long})
    for shown in (f"See {short}", f"Ref: {short}", f'"See {short}"'):
        assert value_in_confirmed_writes(short, [shown])
    assert _shows_pins(f"Ref: {short}", {"record": short})


def test_r54_a_tab_field_keeps_its_uri_apart_from_an_earlier_opener() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    for uri in ("https://r.test/AX)", "urn:demo:AX)"):
        row = f"Reaction: :( | Ref\t{uri}"
        assert value_in_confirmed_writes(uri, [row])
        assert _shows_pins(row, {"record": uri})
        assert _read_back_in(SavedWrite("input|ref", uri, 1, confirmed=True), row)
        assert not value_in_confirmed_writes(uri, [f"(see {uri}"])


def test_r55_a_url_key_never_drops_a_word_after_its_uri() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_quantity import url_key

    assert url_key("https://r.test/A|ready") == ""
    assert url_key("https://r.test/A.") == "https://r.test/A"
    assert not value_in_confirmed_writes("https://r.test/A|ready", ["https://r.test/A"])
    assert value_in_confirmed_writes("https://r.test/A", ["https://r.test/A"])


def test_r55_runtime_parts_a_tab_field_before_squashing_its_line() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    row = "Note: Albion | Ref\tN7"
    long = SavedWrite("input|note", "Albion | Ref N7", 1, confirmed=True)
    assert not _read_back_in(long, row)
    assert _read_back_in(SavedWrite("input|note", "Albion", 1, confirmed=True), row)
    assert _field_entries(row, "Note") == [("Note", "Albion")]
    assert not _r44_ok(compile_write_obligations("Set Note to 'Albion | Ref N7'."), row)


@pytest.mark.parametrize("spelling", ["Cấp", "Cấp"])
def test_r55_a_partly_decomposed_label_still_contradicts(spelling: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|Cấp", "1", 1, confirmed=True)
    assert not _read_back_in(w, f"Cấp: 1\n{spelling}: 0")
    assert _read_back_in(w, f"{spelling}: 1")
    obs = compile_write_obligations("Check the Cấp box. Set Phase to 'Done'.")
    assert not _r44_ok(obs, f"Name: Batch\nPhase: Done\nCấp: 1\n{spelling}: 0")


def test_r55_a_hyphenated_checkbox_label_keeps_its_write() -> None:
    obs = compile_write_obligations("Check the 2-Factor box. Set Phase to 'Done'.")
    writes = [o.label for o in obs if o.kind == "write"]
    assert "2-Factor" in writes and "Phase" in writes
    assert not _r44_ok(obs, "Name: Batch\nPhase: Done\n2-Factor: 1\n2-Factor: 0")


def test_r55_labels_fold_one_way_for_pins_and_writes() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    pins = {"Straße": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "Batch Straße: B\nBatch Straße: C"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record(
        [write], text + "\nPhase: Done", ["Done"], pins
    ).ok
    assert _shows_pins("Batch Straße: B", pins)
    w = SavedWrite("input|Straße", "1", 1, confirmed=True)
    assert not _read_back_in(w, "Straße: 1\nSTRASSE: 0")
    assert _read_back_in(w, "STRASSE: 1")


def test_r55_an_inline_field_with_a_quote_after_its_colon_is_its_own() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    for shown in ("'C'", '"C"'):
        text = f"R&D ID: B\nCarrier: Copper | R&D ID:{shown}\nPhase: Done"
        assert not _shows_pins(text, pins)
        assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    clean = "R&D ID: B\nCarrier: Copper\nPhase: Done"
    assert evaluate_reopened_record([write], clean, ["Done"], pins).ok


def test_r55_an_underscored_label_is_the_pinned_key() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"record_id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "Record_ID: C\nNote: B\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    own = "Record_ID: B\nPhase: Done"
    assert _shows_pins(own, pins)
    assert evaluate_reopened_record([write], own, ["Done"], pins).ok


def test_r55_a_uri_pin_asking_for_its_period_is_contradicted_by_more() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "https://r.test/x/."}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = "ID: https://r.test/x/..\nNote: https://r.test/x/.\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    own = "ID: https://r.test/x/.\nPhase: Done"
    assert evaluate_reopened_record([write], own, ["Done"], pins).ok
    urn = {"id": "urn:demo:A"}
    assert evaluate_reopened_record(
        [write], "ID: urn:demo:A.\nPhase: Done", ["Done"], urn
    ).ok


def test_r55_a_runtime_pin_found_off_its_label_keeps_its_units_case() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"capacity": "5 MW"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert not _shows_pins("Nameplate: 5 mW", pins)
    assert not evaluate_reopened_record(
        [write], "Nameplate: 5 mW\nPhase: Done", ["Done"], pins
    ).ok
    assert _shows_pins("Nameplate: 5 MW", pins)


def test_r55_a_comma_ending_a_field_is_the_uris_own() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    row = "Ref: https://r.test/X.,"
    assert not value_in_confirmed_writes("https://r.test/X.", [row])
    assert value_in_confirmed_writes("https://r.test/X.,", [row])
    assert not _shows_pins(row, {"record": "https://r.test/X."})
    assert value_in_confirmed_writes(
        "https://r.test/X.", ["See https://r.test/X., next"]
    )


def test_r55_a_prose_quote_around_a_uri_never_is_its_own() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    uri = "urn:demo:X'"
    row = "'See urn:demo:X'"
    assert not value_in_confirmed_writes(uri, [row])
    assert not _shows_pins(row, {"record": uri})
    assert not _read_back_in(SavedWrite("input|link", uri, 1, confirmed=True), row)
    apostrophe = "Bob's Ref: urn:demo:X'"
    assert value_in_confirmed_writes(uri, [apostrophe])
    line = '"Note: a | Ref: https://r.test/x/."'
    assert value_in_confirmed_writes("https://r.test/x/.", [line])
    assert _read_back_in(SavedWrite("input|link", uri, 1, confirmed=True), apostrophe)


def test_r55_a_tab_field_keeps_its_uris_final_comma() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    row = "Ref\turn:demo:Z,"
    assert value_in_confirmed_writes("urn:demo:Z,", [row])
    assert not value_in_confirmed_writes("urn:demo:Z", [row])
    assert _read_back_in(SavedWrite("input|ref", "urn:demo:Z,", 1, confirmed=True), row)
    assert not _read_back_in(
        SavedWrite("input|ref", "urn:demo:Z", 1, confirmed=True), row
    )


@pytest.mark.parametrize("rate", ["5 mg/kg", "5 mg / kg"])
def test_r55_a_spaced_quantity_never_shifts_where_a_uri_ends(rate: str) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    text = f"Rate: {rate} (pending\nurn:demo:A)B)"
    assert value_in_confirmed_writes("urn:demo:A)B)", [text])
    assert not value_in_confirmed_writes(
        "urn:demo:A)B)", [f"Rate: {rate} (urn:demo:A)B)"]
    )


def test_r56_a_tab_ends_a_label_in_runtime_and_obligations_alike() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    row = "Zone\tCode: 7"
    assert _field_entries(row, "Zone Code") == []
    assert _field_entries(row, "Zone") == [("Zone", "Code: 7")]
    assert not _read_back_in(SavedWrite("input|zone code", "7", 1, confirmed=True), row)
    assert _read_back_in(
        SavedWrite("input|zone code", "7", 1, confirmed=True), "Zone Code: 7"
    )
    obs = compile_write_obligations("Set Zone Code to '7'.")
    assert not _r44_ok(obs, row)
    assert _r44_ok(obs, "Zone Code: 7")


@pytest.mark.parametrize("shown", ["' C'", '" C"'])
def test_r56_an_inline_quoted_value_with_a_leading_space_is_its_own(
    shown: str,
) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = f"Batch ID: B\nCarrier: Copper | Batch ID:{shown}\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok
    clean = "Batch ID: B\nCarrier: Copper\nPhase: Done"
    assert evaluate_reopened_record([write], clean, ["Done"], pins).ok


@pytest.mark.parametrize("label", ["TLS 1.3", "v2.0", "Node.js"])
def test_r56_a_checkbox_label_keeps_its_inner_period(label: str) -> None:
    obs = compile_write_obligations(f"Check the {label} box. Set Phase to 'Done'.")
    writes = [o.label for o in obs if o.kind == "write"]
    assert label in writes and "Phase" in writes
    assert not _r44_ok(obs, f"{label}: 0\nPhase: Done")
    ends = compile_write_obligations("Check the Agree box. Set Phase to 'Done'.")
    assert {o.label for o in ends if o.kind == "write"} == {"Agree", "Phase"}


def test_r56_a_long_spelling_of_a_label_still_contradicts() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|a b", "1", 1, confirmed=True)
    assert not _read_back_in(w, "A B: 1\nA" + "_" * 16 + "B: 0")
    assert not _read_back_in(w, "A B: 1\nA" + " " * 40 + "B: 0")
    assert _read_back_in(w, "A B: 1")


def test_r56_a_plural_possessive_never_closes_a_prose_quote() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    row = "'See users' guide at urn:demo:X'"
    assert not value_in_confirmed_writes(uri, [row])
    assert not _shows_pins(row, {"record": uri})
    assert value_in_confirmed_writes(uri, ["Bob's Ref: urn:demo:X'"])
    assert value_in_confirmed_writes(uri, ["'tag' Ref: urn:demo:X'"])


def test_r56_a_composite_uri_pin_keeps_each_uris_case_and_order() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    text = "Route: urn:demo:a to urn:demo:A"
    assert not _shows_pins(text, {"record": "urn:demo:A to urn:demo:a"})
    assert _shows_pins(text, {"record": "urn:demo:a to urn:demo:A"})
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    pins = {"record": "urn:demo:A to urn:demo:a"}
    assert not evaluate_reopened_record(
        [write], text + "\nPhase: Done", ["Done"], pins
    ).ok


@pytest.mark.parametrize("sep", [",", ";"])
def test_r56_a_uri_pin_with_its_period_before_another_field(sep: str) -> None:
    pins = {"ref": "https://r.test/x/."}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = f"Ref: https://r.test/x/.{sep} Phase: Done"
    assert evaluate_reopened_record([write], text, ["Done"], pins).ok
    eol = f"Ref: https://r.test/x/.{sep}\nPhase: Done"
    assert not evaluate_reopened_record([write], eol, ["Done"], pins).ok


def _r56_reopen_relabelled(saved: str, reopened: str) -> list[str]:
    fill = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {"fields": [{"selector": "#w", "name": saved, "value": "5"}]}
        },
    }
    tr = SimplexTransducer(
        _Agent([fill, _commit(), {"type": "click"}, {"type": "done"}]),
        pinned={"name": "Delta Co"},
    )
    task = _task("relabelled")

    def obs(value: str, label: str, **extra: Any) -> dict[str, Any]:
        dom = [
            {"selector": "#w", "tag": "input", "text": label, "value": value, **extra}
        ]
        return {"url": "https://app.test", "raw_observation": {
            "dom_elements": dom + [{"selector": "Save", "tag": "button", "text": "Save"}],
            "readback_text": "Name: Delta Co",
        }}  # fmt: skip

    tr.act(obs("", saved), task)
    tr.act(obs("5", saved), task)
    tr.act(obs("", saved), task)
    for _ in range(3):
        tr.act(obs("5", reopened, reopened=True), task)
    return [str(r.outcome) for r in tr.get_state("r", "relabelled").receipts]


@pytest.mark.parametrize(
    "saved, reopened", [("Straße", "STRASSE"), ("Record ID", "Record_ID")]
)
def test_r56_a_reopened_control_matches_its_label_as_labels_compare(
    saved: str, reopened: str
) -> None:
    assert "VERIFIED" in _r56_reopen_relabelled(saved, saved)
    assert "VERIFIED" in _r56_reopen_relabelled(saved, reopened)
    assert "VERIFIED" not in _r56_reopen_relabelled(saved, "Other")


def test_r57_a_composite_uri_pin_never_prefixes_a_longer_uri() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"record": "urn:demo:A/1 to urn:demo:A"}
    assert not _shows_pins("Route: urn:demo:A/1 to urn:demo:A/1", pins)
    assert not _shows_pins("Route: urn:demo:A/1 to urn:demo:A?x", pins)
    assert not _shows_pins("Route: urn:demo:A/1/2 to urn:demo:A", pins)
    assert _shows_pins("Route: urn:demo:A/1 to urn:demo:A", pins)
    assert _shows_pins("Route: urn:demo:A/1 to urn:demo:A.", pins)


def test_r57_a_tab_inside_a_value_is_never_masked_into_it() -> None:
    obs = compile_write_obligations("Set Zone Code to 'Ready _________'.")
    assert not _r44_ok(obs, '"Zone Code": Ready Zone\tCode')
    assert _r44_ok(obs, '"Zone Code": Ready _________')


@pytest.mark.parametrize("row", ["Carrier\t\tZone ID: 7", "Carrier\tZone ID: 7"])
def test_r57_a_label_inside_a_tab_fields_value_binds_nothing(row: str) -> None:
    from openadapt.transducer_obligations import _value_in_text

    obs = compile_write_obligations("Set Zone ID to '7'.")
    assert not _r44_ok(obs, row)
    assert not _r44_ok(
        compile_write_obligations("Set Zone Code to '7'."), "Zone\tCode: 7"
    )
    assert _r44_ok(obs, "Zone ID: 7")
    assert _r44_ok(obs, "Zone ID\t7")
    assert _r44_ok(obs, "Carrier\tCopper | Zone ID\t7")
    for label in ("Claim #", "Claim"):
        ob = CompiledFieldObligation("i", "identifier", label, "CLM-1234")
        assert _value_in_text(ob, "Claim #\tCLM-1234")
        assert not _value_in_text(ob, "Carrier\t\tClaim #: CLM-1234")


def test_r57_an_empty_tab_field_is_its_own_empty_value() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    w = SavedWrite("input|zone", "abcdef", 1, confirmed=True)
    assert not _read_back_in(w, "Zone\t\nNote: abcdef")
    assert not _read_back_in(w, "Zone:\nNote: abcdef")
    assert _field_entries("Zone\t\nNote: abcdef", "Zone") == [("Zone", "")]
    assert _field_entries("Zone\t\nabcdef", "Zone") == [("Zone", "abcdef")]
    assert _read_back_in(w, "Zone\tabcdef")


@pytest.mark.parametrize(
    "label",
    ["TLS 1.3+", "C++", "2-Factor", "Option 100%", "A/B", "R&D", "Option (v2)"],
)
def test_r57_a_checkbox_label_keeps_any_symbol_inside_its_words(label: str) -> None:
    obs = compile_write_obligations(f"Check the {label} box. Set Phase to 'Done'.")
    writes = [o.label for o in obs if o.kind == "write"]
    assert label in writes and "Phase" in writes
    assert not _r44_ok(obs, f"{label}: 0\nPhase: Done")


def test_r57_a_long_inline_label_still_contradicts() -> None:
    obs = compile_write_obligations("Set Zone Code to '1'.")
    text = "Zone Code: 1\nCarrier: Copper | Zone" + " " * 36 + "Code: 0"
    assert not _r44_ok(obs, text)
    assert _r44_ok(obs, "Zone Code: 1\nCarrier: Copper")


@pytest.mark.parametrize("shown", ["'\"C\"'", '"[C]"', "(C)", "_C", "#C"])
def test_r57_any_inline_value_after_a_separator_parts_the_field(shown: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"id": "B"}
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    text = f"Batch ID: B\nCarrier: Copper | Batch ID:{shown}\nPhase: Done"
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record([write], text, ["Done"], pins).ok


def test_r57_a_plural_possessive_before_any_word_keeps_its_quote_open() -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    for row in ("'See the users' (revised) guide at urn:demo:X'",
                "'See users' guide at urn:demo:X'"):  # fmt: skip
        assert not value_in_confirmed_writes(uri, [row])
        assert not _shows_pins(row, {"record": uri})
    assert value_in_confirmed_writes(uri, ["Bob's Ref: urn:demo:X'"])
    assert value_in_confirmed_writes(uri, ["'tag' Ref: urn:demo:X'"])


def test_r57_a_reopened_control_label_holding_a_bar_stays_whole() -> None:
    from openadapt.transducer_v3_runtime import _norm_key

    assert _norm_key("input|Location | Code:") == "input|location | code"
    assert _norm_key("Record_ID") == "record id"
    assert "VERIFIED" in _r56_reopen_relabelled("Location | Code", "Location | Code")


def _r58_writes(prompt: str) -> list[tuple[str, str]]:
    obs = compile_write_obligations(prompt)
    return [(o.label, o.expected_value) for o in obs if o.kind == "write"]


def test_r58_two_checkbox_commands_never_merge_into_one_label() -> None:
    assert _r58_writes("Check Alerts and uncheck Sync box.") == [
        ("Alerts", "1"),
        ("Sync", "0"),
    ]
    assert _r58_writes("Check Alerts and uncheck Terms and Conditions box.") == [
        ("Alerts", "1"),
        ("Terms and Conditions", "0"),
    ]


@pytest.mark.parametrize("noun", ["field", "box", "checkbox", "check box"])
def test_r58_a_compound_checkbox_label_before_any_noun_stays_whole(noun: str) -> None:
    assert _r58_writes(f"Check the Terms and Conditions {noun}.") == [
        ("Terms and Conditions", "1")
    ]


def test_r58_a_label_inside_a_colon_fields_value_binds_nothing() -> None:
    zone = compile_write_obligations("Set Zone Code to 'Ready Zone'.")
    assert not _r44_ok(zone, '"Zone Code": Ready Zone\tCode')
    blank = compile_write_obligations("Set Zone Code to 'Ready _________'.")
    assert not _r44_ok(blank, '"Zone Code": Ready Zone\tCode')
    whole = compile_write_obligations("Set Zone Code to 'Ready Zone Code'.")
    assert _r44_ok(whole, '"Zone Code": Ready Zone\tCode')
    zid = compile_write_obligations("Set Zone ID to '7'.")
    assert not _r44_ok(zid, "Carrier: Copper\tZone ID: 7")
    assert not _r44_ok(zid, "Carrier\t\tZone ID: 7")
    assert _r44_ok(zid, "Carrier: Copper | Zone ID: 7")


def test_r58_an_empty_tab_field_before_a_bar_is_its_own_empty_value() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _field_entries,
        _read_back_in,
    )

    w = SavedWrite("input|zone", "abcdef", 1, confirmed=True)
    assert ("Zone", "") in _field_entries("Zone\t| Note: abcdef", "Zone")
    assert not _read_back_in(w, "Zone\t| Note: abcdef")
    assert _read_back_in(w, "Zone\tabcdef | Note: x")


def test_r58_a_label_of_any_length_still_contradicts() -> None:
    obs = compile_write_obligations("Set Zone Code to '1'.")
    text = "Zone Code: 1\nCarrier: Copper | Zone" + " " * 73 + "Code: 0"
    assert not _r44_ok(obs, text)
    tab = "Zone Code: 1\nCarrier: Copper | Zone" + " " * 90 + "Code\t0"
    assert not _r44_ok(obs, tab)


def test_r58_an_equals_value_starting_with_slashes_parts_the_field() -> None:
    obs = compile_write_obligations("Set Location to 'East'.")
    assert not _r44_ok(obs, "Location: East\nCarrier: Copper | Location=//other.test")
    assert _r44_ok(obs, "Location: East\nLink: https://other.test")


def test_r58_a_masked_uri_never_reads_as_underscores() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"ref": "urn:demo:A to __________"}
    text = "Note: urn:demo:A to urn:demo:B"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert not _shows_pins(text, pins)
    assert not evaluate_reopened_record(
        [write], f"{text}\nPhase: Done", ["Done"], pins
    ).ok
    assert _shows_pins("Note: urn:demo:A to __________", pins)


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ("'The MP3s' metadata lists urn:demo:X'", False),
        ("'See the users' (revised) guide at urn:demo:X'", False),
        ("'See users' guide at urn:demo:X'", False),
        ("Use 'Settings' (current) for urn:demo:X'", True),
        ("'tag' Ref: urn:demo:X'", True),
        ("Bob's Ref: urn:demo:X'", True),
    ],
)
def test_r58_a_possessive_keeps_only_a_multi_word_quote_open(
    row: str, shown: bool
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    assert value_in_confirmed_writes(uri, [row]) is shown
    assert _shows_pins(row, {"record": uri}) is shown


def test_r58_a_following_line_never_moves_a_uri_pins_own_comma() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    pins = {"ref": "urn:demo:A,"}
    assert _shows_pins("Ref: urn:demo:A,", pins)
    assert _shows_pins("Ref: urn:demo:A,\nPhase: Done", pins)
    assert not _shows_pins("Ref: urn:demo:A, Phase Done", pins)


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        ("Check Alerts then uncheck Sync field.", [("Alerts", "1"), ("Sync", "0")]),
        ("Check Alerts and uncheck Sync box.", [("Alerts", "1"), ("Sync", "0")]),
        ("Check the Track and Field Events box.", [("Track and Field Events", "1")]),
        ("Check the Search and Update box.", [("Search and Update", "1")]),
        ("Check the Terms and Conditions field.", [("Terms and Conditions", "1")]),
        (
            "Check Alerts and set Zone to 'Ready'.",
            [("Alerts", "1"), ("Zone", "Ready")],
        ),
    ],
)
def test_r59_a_checkbox_label_ends_at_its_clauses_noun_and_next_command(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


def test_r59_a_json_object_line_is_never_blanked_as_one_field() -> None:
    obs = compile_write_obligations("Set Zone to 'Ready'.")
    assert not _r44_ok(obs, '{"Zone":"Ready"}\n{"Tag":"Blue","Zone":"Wrong"}')
    assert _r44_ok(obs, '{"Zone":"Ready"}\n{"Tag":"Blue"}')


def test_r59_a_next_line_time_or_uri_value_is_no_field_of_its_own() -> None:
    start = compile_write_obligations("Set Start to '10:30'.")
    assert _r44_ok(start, "Start\n10:30")
    ref = compile_write_obligations("Set Ref to 'urn:demo:A'.")
    assert _r44_ok(ref, "Ref\nurn:demo:A")
    assert not _r44_ok(ref, "Ref\nurn:demo:B")


def test_r59_a_tabbed_colon_value_is_compared_whole() -> None:
    text = '"Zone": Ready\tState: Closed'
    assert not _r44_ok(compile_write_obligations("Set Zone to 'Ready'."), text)
    whole = compile_write_obligations("Set Zone to 'Ready State: Closed'.")
    assert _r44_ok(whole, text)


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ("Title: 'Drivers' guide to urn:demo:X'", False),
        ("Use 'Settings' (current) for urn:demo:X'", True),
        ("'See the users' (revised) guide at urn:demo:X'", False),
        ("'See users' guide at urn:demo:X'", False),
        ("'The MP3s' metadata lists urn:demo:X'", False),
        ("'tag' Ref: urn:demo:X'", True),
        ("Bob's Ref: urn:demo:X'", True),
    ],
)
def test_r59_a_first_word_possessive_before_a_lower_case_word_stays_open(
    row: str, shown: bool
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert value_in_confirmed_writes(uri, [row]) is shown
    assert _shows_pins(row, {"record": uri}) is shown
    verdict = evaluate_reopened_record(
        [write], f"{row}\nPhase: Done", ["Done"], {"record": uri}
    )
    assert verdict.ok is shown


def test_r59_a_quoted_form_of_the_label_still_contradicts() -> None:
    obs = compile_write_obligations("Set Zone to 'Ready'.")
    assert not _r44_ok(obs, 'Zone: Ready\n"Zone": Wrong')
    assert not _r44_ok(obs, 'Zone: Ready\n{"Tag":"Blue","Zone":"Wrong"}')
    assert _r44_ok(obs, 'Zone: Ready\n"Zone": Ready')


def test_r59_an_empty_fallback_label_occurrence_still_disagrees() -> None:
    obs = compile_write_obligations("Set Delivery Zone to 'East'.")
    assert not _r44_ok(obs, "Zone: East\nZone\t| Rack: x")
    assert _r44_ok(obs, "Zone: East\nRack: x")


def test_r59_a_longer_label_of_any_length_is_never_another_value() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    text = "Zone: Ready\nZone International Distribution Reference Number: Wrong"
    assert _read_back_in(w, text)
    assert not _read_back_in(w, "Zone: Ready\nZone: Wrong")


def test_r60_a_quoted_label_is_its_field_on_a_reopened_record() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    instruction = 'Open the record named "Delta Co" and set Dose to "5". Save it.'
    for shown, claim in [("9", "COMPLETED_UNVERIFIED"), ("5", "VERIFIED")]:
        readback = f'Name: Delta Co\nDose: 5\n"Dose": {shown}'
        tr, state = _reopen_run({"name": "Delta Co"}, [("5", readback)], instruction)
        assert _claim(tr, state) == claim
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    assert not _read_back_in(w, 'Dose: 5\n"Dose": 9')
    assert not _read_back_in(w, "Dose: 5\n'Dose': 9")
    assert _read_back_in(w, 'Dose: 5\n"Dose": 5')


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        ("Check Mail and Marketing box.", [("Mail and Marketing", "1")]),
        (
            "Check the Track and Field of Play box.",
            [("Track and Field of Play", "1")],
        ),
        (
            "Check the Search and Update box and set Mode to 'X'.",
            [("Search and Update", "1"), ("Mode", "X")],
        ),
        (
            "Check the Alerts box and the Sync box.",
            [("Alerts", "1"), ("Sync", "1")],
        ),
        ("Check the Terms and Conditions check box.", [("Terms and Conditions", "1")]),
    ],
)
def test_r60_a_checkbox_label_runs_to_its_last_noun_and_whole_verbs(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ('{"Note":"{Zone: Ready; extra"}', False),
        ('{"Link":"https://a.test/x","Note":"{Zone: Ready; extra"}', False),
        ('Zone: Ready\n{"Revision":2,"Zone":"Wrong"}', False),
        ('Zone: Ready\n{"Revision":2,"Zone":"Ready"}', True),
        ('{"Revision":2,"Zone":"Ready"}', True),
    ],
)
def test_r60_a_json_object_shows_only_its_own_top_level_keys(
    text: str, ok: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert _r44_ok(compile_write_obligations("Set Zone to 'Ready'."), text) is ok
    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    assert _read_back_in(w, text) is ok


@pytest.mark.parametrize("gap", [" ", "\t"])
def test_r60_a_quoted_labels_value_with_a_colon_is_compared_whole(gap: str) -> None:
    text = f'"Zone": Ready{gap}State: Closed'
    assert not _r44_ok(compile_write_obligations("Set Zone to 'Ready'."), text)
    whole = compile_write_obligations("Set Zone to 'Ready State: Closed'.")
    assert _r44_ok(whole, text)


@pytest.mark.parametrize(
    ("ob", "text", "ok"),
    [
        (("Dose", "5 mg"), 'Dose: 5 mg\n"Dose": 5 Mg', False),
        (("Dose", "5 mg"), 'Dose: 5 mg\n"Dose": 5 mg', True),
        (("Weight (Mg)", "5"), 'Weight (Mg): 5\n"Weight (Mg)": 9', False),
        (("Weight (Mg)", "5"), 'Weight (Mg): 5\n"Weight (Mg)": 5', True),
        (("Zone", "Ready"), 'Zone: Ready\n"Zone": ""', False),
        (("Zone", "Ready"), 'Zone: Ready\n"Zone": Ready', True),
    ],
)
def test_r60_a_quoted_label_is_the_same_field_for_every_value_rule(
    ob: tuple[str, str], text: str, ok: bool
) -> None:
    obs = [CompiledFieldObligation("w", "write", *ob)]
    assert _r44_ok(obs, text) is ok


def test_r60_a_fallback_label_reads_its_quoted_form_too() -> None:
    obs = compile_write_obligations("Set Delivery Zone to 'East'.")
    assert not _r44_ok(obs, 'Zone: East\n"Zone": West')
    assert _r44_ok(obs, 'Zone: East\n"Zone": East')


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ("Title: 'Drivers' Guide to urn:demo:X'", False),
        ("Title: 'Drivers' guide to urn:demo:X'", False),
        ("Use 'Settings' (current) for urn:demo:X'", True),
        ("'tag' Ref: urn:demo:X'", True),
        ("'tag' Customer Ref: urn:demo:X'", True),
    ],
)
def test_r60_a_possessive_before_a_capitalized_word_stays_open(
    row: str, shown: bool
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert value_in_confirmed_writes(uri, [row]) is shown
    assert _shows_pins(row, {"record": uri}) is shown
    verdict = evaluate_reopened_record(
        [write], f"{row}\nPhase: Done", ["Done"], {"record": uri}
    )
    assert verdict.ok is shown


def test_r60_a_next_line_iso_timestamp_is_no_field_of_its_own() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Set Start to '2026-12-10T08:45:00Z'.")
    assert _r44_ok(obs, "Start\n2026-12-10T08:45:00Z")
    assert not _r44_ok(obs, "Start\n2026-12-11T08:45:00Z")
    w = SavedWrite("input|start", "2026-12-10T08:45:00Z", 1, confirmed=True)
    assert _read_back_in(w, "Start\n2026-12-10T08:45:00Z")


@pytest.mark.parametrize("longer", ["Zone R&D", "Zone A/B", "Zone (v2)"])
def test_r60_a_longer_label_with_any_label_character_is_another_field(
    longer: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    assert _read_back_in(w, f"Zone: Ready\n{longer}: Wrong")
    assert not _read_back_in(w, "Zone: Ready\nZone: Wrong")


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        (
            "Check Alerts and set Mode field to 'X'. Set Stage to 'Ready'.",
            [("Alerts", "1"), ("Mode", "X"), ("Stage", "Ready")],
        ),
        (
            "Check the Search and Update field and the Sync box.",
            [("Search and Update", "1"), ("Sync", "1")],
        ),
        (
            "Check the Search and Update box and set Mode to 'X'.",
            [("Search and Update", "1"), ("Mode", "X")],
        ),
        ("Check Mail and Marketing box.", [("Mail and Marketing", "1")]),
        (
            "Check the Track and Field of Play box.",
            [("Track and Field of Play", "1")],
        ),
        ("Check Alerts then uncheck Sync field.", [("Alerts", "1"), ("Sync", "0")]),
    ],
)
def test_r61_a_value_command_after_a_checkbox_is_one_only_with_its_value(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


@pytest.mark.parametrize(
    "row",
    [
        'Tag: A | "Dose": 9',
        'Tag: A, "Dose": 9',
        'Tag: A; "Dose": 9',
        "Tag: A | “Dose”: 9",
        "Tag: A, ‘Dose’: 9",
    ],
)
def test_r61_a_quoted_label_after_a_field_separator_is_its_field(row: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Set Dose to '5'.")
    assert not _r44_ok(obs, f"Dose: 5\n{row}")
    assert _r44_ok(obs, f"Dose: 5\n{row.replace('9', '5')}")
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    assert not _read_back_in(w, f"Dose: 5\n{row}")


@pytest.mark.parametrize("quoted", ['" Dose ": 9', "' Dose': 9", '"Dose ": 9'])
def test_r61_a_quoted_label_padded_inside_its_quotes_is_its_field(
    quoted: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    instruction = 'Open the record named "Delta Co" and set Dose to "5". Save it.'
    readback = f"Name: Delta Co\nDose: 5\n{quoted}"
    tr, state = _reopen_run({"name": "Delta Co"}, [("5", readback)], instruction)
    assert _claim(tr, state) == "COMPLETED_UNVERIFIED"
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    assert not _read_back_in(w, f"Dose: 5\n{quoted}")
    assert _read_back_in(w, f"Dose: 5\n{quoted.replace('9', '5')}")
    assert not _r44_ok(compile_write_obligations("Set Dose to '5'."), readback)


@pytest.mark.parametrize("empty", ['""', "''", "“”"])
def test_r61_an_explicitly_empty_quoted_value_never_borrows_the_next_line(
    empty: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Set Zone to 'Ready'.")
    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    assert not _r44_ok(obs, f"Zone: {empty}\nReady")
    assert not _read_back_in(w, f"Zone: {empty}\nReady")
    assert _r44_ok(obs, "Zone:\nReady")
    assert _read_back_in(w, "Zone:\nReady")


@pytest.mark.parametrize(
    "text",
    [
        '{"Note":"x | Zone: Ready | History: | Tag: y"}',
        '{"Note":"x | Zone: Ready | Previous: | Tag: y"}',
        '{"Note":"x","Previous Zone":"Ready"}',
    ],
)
def test_r61_a_json_line_is_read_as_json_before_any_history_rule(text: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert not _r44_ok(compile_write_obligations("Set Zone to 'Ready'."), text)
    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    assert not _read_back_in(w, text)


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ('{"Note":"x","Beta":"y"}', False),
        ('{"Note":"x","Previous Name":"Beta"}', False),
        ('{"History":"Beta","Note":"x"}', False),
        ('{"Note":"Beta","Tag":"y"}', True),
    ],
)
def test_r61_a_json_key_or_history_key_never_shows_the_pinned_record(
    row: str, shown: bool
) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    write = CompiledFieldObligation("w", "write", "Dose", "5")
    text = f"{row}\nDose: 5"
    assert _shows_pins(text, {"name": "Beta"}) is shown
    assert evaluate_reopened_record([write], text, ["5"], {"name": "Beta"}).ok is shown
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert _r44_ok(named, text) is shown


@pytest.mark.parametrize(
    ("value", "text", "ok"),
    [
        ("1.0", '{"Data":1.0000000000000001}', False),
        ("1.0000000000000001", '{"Data":1.0000000000000001}', True),
        ("[]", '{"Data":[null]}', False),
        ("[null]", '{"Data":[null]}', True),
        ("See https://a.test/x", '{"Note":"See https://a.test/x"}', True),
        ("See https://a.test/x", '{"Note":"See https://a.test/y"}', False),
    ],
)
def test_r61_a_json_value_is_decoded_exactly_and_compared_whole(
    value: str, text: str, ok: bool
) -> None:
    from openadapt.transducer_fields import json_fields

    label = text[2:6]
    obs = [CompiledFieldObligation("w", "write", label, value)]
    assert _r44_ok(obs, text) is ok
    assert dict(json_fields(text) or [])[label] == text[8:-1].strip('"')


def test_r61_a_next_line_iso_timestamp_is_its_bare_labels_value() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    want = "2026-12-10T08:45:00Z"
    text = f"Start\n2026-12-11T08:45:00Z\nEnd: {want}"
    w = SavedWrite("input|start", want, 1, confirmed=True)
    assert not _read_back_in(w, text)
    assert not _r44_ok(compile_write_obligations(f"Set Start to '{want}'."), text)
    assert _read_back_in(w, f"Start\n{want}\nEnd: 2026-12-11T08:45:00Z")
    heading = f"Start\n\nIntro paragraph about starts.\nStart: {want}"
    assert _read_back_in(w, heading)
    assert _r44_ok(compile_write_obligations(f"Set Start to '{want}'."), heading)


@pytest.mark.parametrize(
    "longer", ["Zone (v2) ID", "Zone (v2) Old Code", "Zone (a) b (c)"]
)
def test_r61_a_longer_label_with_words_after_a_note_is_another_field(
    longer: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|zone", "Ready", 1, confirmed=True)
    assert _read_back_in(w, f"Zone: Ready\n{longer}: Wrong")
    assert not _read_back_in(w, "Zone: Ready\nZone 50 (note: provisional)")


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ("'Settings' Customer Order External Reference Code: urn:demo:X'", True),
        ("'Settings' Customer Order External Reference Code\turn:demo:X'", True),
        ("Title: 'Drivers' guide to urn:demo:X'", False),
    ],
)
def test_r61_a_possessive_quote_reads_a_label_of_any_length_ahead(
    row: str, shown: bool
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert value_in_confirmed_writes(uri, [row]) is shown
    assert _shows_pins(row, {"record": uri}) is shown
    verdict = evaluate_reopened_record(
        [write], f"{row}\nPhase: Done", ["Done"], {"record": uri}
    )
    assert verdict.ok is shown


@pytest.mark.parametrize("label", ["#", "%", "№"])
def test_r61_a_structured_field_with_no_letter_is_still_its_own_field(
    label: str,
) -> None:
    obs = compile_write_obligations("Save the form.", structured_fields={label: "5"})
    assert [(o.label, o.expected_value) for o in obs if o.kind == "write"] == [
        (label, "5")
    ]
    assert _r44_ok(obs, f"{label}: 5")
    assert not _r44_ok(obs, f"{label}: 9")
    assert not _r44_ok(obs, "Call at 10:30\nNote: 5")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ('{"RefToken42":"x"}', False),
        ("RefToken42: x", False),
        ("RefToken42\tx", False),
        ("Note: RefToken42", True),
        ('{"Note":"RefToken42"}', True),
        ("Saved RefToken42 today", True),
    ],
)
def test_r62_a_typed_value_shown_only_as_a_label_or_json_key_is_not_read_back(
    text: str, shown: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    assert _read_back_in(w, text) is shown


def test_r62_a_json_line_below_a_history_label_is_that_fields_value_whole() -> None:
    from openadapt.transducer_fields import without_history_fields
    from openadapt.transducer_v3_runtime import _shows_pins

    row = '{"Note":"x | Name: Beta | Tag: y"}'
    text = f"Previous Name:\n{row}\nDose: 5"
    assert not without_history_fields(text).split("\n")[1].strip()
    write = CompiledFieldObligation("w", "write", "Dose", "5")
    assert not _shows_pins(text, {"name": "Beta"})
    assert not evaluate_reopened_record([write], text, ["5"], {"name": "Beta"}).ok
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert not _r44_ok(named, text)


@pytest.mark.parametrize(
    ("row", "shown", "proven"),
    [
        ('{"Note":{"Beta":"x"}}', False, False),
        ('{"Note":[{"Beta":"x"}]}', False, False),
        ('{"Note":{"Tag":{"Beta":null}}}', False, False),
        # A nested field is a field (R64): ``Tag: Beta`` names it, as a
        # top-level ``Tag: Beta`` does.
        ('{"Note":{"Tag":"Beta"}}', True, True),
        ('{"Note":["x","Beta"]}', True, False),
    ],
)
def test_r62_a_nested_json_key_never_shows_the_pinned_record(
    row: str, shown: bool, proven: bool
) -> None:
    from openadapt.transducer_fields import json_fields
    from openadapt.transducer_v3_runtime import _shows_pins

    write = CompiledFieldObligation("w", "write", "Dose", "5")
    text = f"{row}\nDose: 5"
    assert _shows_pins(text, {"name": "Beta"}) is shown
    assert evaluate_reopened_record([write], text, ["5"], {"name": "Beta"}).ok is shown
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert _r44_ok(named, text) is proven
    # A value compared whole keeps its exact JSON spelling.
    assert json_fields('{"Data":[null]}') == [("Data", "[null]")]


@pytest.mark.parametrize("sep", [" ", " ", "\x85", "\x0c"])
def test_r62_a_line_break_inside_a_json_string_is_no_line_break(sep: str) -> None:
    import json

    from openadapt.transducer_fields import current_fields

    row = json.dumps({"Note": f"x{sep}Name: Beta{sep}y"}, ensure_ascii=False)
    text = f"{row}\nDose: 5"
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert not _r44_ok(named, text)
    assert current_fields(text).split("\n")[0] == row
    from openadapt.transducer_fields import split_lines

    assert split_lines(text) == [row, "Dose: 5"]
    # Any other line still ends at every line break.
    assert split_lines(f"Name: Beta{sep}Dose: 5") == ["Name: Beta", "Dose: 5"]


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        (
            "Check the Search and Update field and the Sync box.",
            [("Search and Update", "1"), ("Sync", "1")],
        ),
        (
            "Uncheck the Search and Update field and the Sync box.",
            [("Search and Update", "0"), ("Sync", "0")],
        ),
        ("Check the Alerts box and the Sync box.", [("Alerts", "1"), ("Sync", "1")]),
        (
            "Check the Alerts box and the Terms and Conditions box.",
            [("Alerts", "1"), ("Terms and Conditions", "1")],
        ),
    ],
)
def test_r62_each_coordinated_checkbox_target_is_written(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes
    obs = compile_write_obligations(prompt)
    if len(writes) == 2 and writes[1] == ("Sync", "1"):
        first = writes[0][0]
        assert not _r44_ok(obs, f"{first}: 1\nSync: 0")
        assert _r44_ok(obs, f"{first}: 1\nSync: 1")


@pytest.mark.parametrize(
    ("prompt", "label"),
    [
        ("Check the Track and Field box.", "Track and Field"),
        ("Check Track Field box.", "Track Field"),
        ("Check the 'Track and Field' box.", "Track and Field"),
        ("Uncheck the Track and Field checkbox.", "Track and Field"),
        ("Check the Sync field.", "Sync"),
    ],
)
def test_r62_only_one_control_noun_is_stripped_from_a_checkbox(
    prompt: str, label: str
) -> None:
    value = "0" if prompt.startswith("Uncheck") else "1"
    assert _r58_writes(prompt) == [(label, value)]


@pytest.mark.parametrize("label", ["#", "%", "№"])
def test_r62_an_inline_symbol_label_is_its_own_field(label: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Save the form.", structured_fields={label: "5"})
    for sep in (" | ", ", ", "; "):
        assert not _r44_ok(obs, f"{label}: 5\nTag: A{sep}{label}: 9")
        assert _r44_ok(obs, f"{label}: 5\nTag: A{sep}{label}: 5")
    w = SavedWrite(f"input|{label}", "5", 1, confirmed=True)
    assert not _read_back_in(w, f"{label}: 5\nTag: A | {label}: 9")
    assert not _r44_ok(obs, "Call at 10:30\nNote: 5")
    assert _r44_ok(
        compile_write_obligations("Set Note to 'Call at 10:30, then 11:15'."),
        "Note: Call at 10:30, then 11:15",
    )


@pytest.mark.parametrize(
    "quoted", ["“Dose”\t9", '"Dose"\t9', "'Dose'\t9", "‘ Dose ’\t9"]
)
def test_r62_an_inline_quoted_tab_label_is_its_own_field(quoted: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Set Dose to '5'.")
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    assert not _r44_ok(obs, f"Dose: 5\nTag: A | {quoted}")
    assert not _read_back_in(w, f"Dose: 5\nTag: A | {quoted}")
    assert _r44_ok(obs, f"Dose: 5\nTag: A | {quoted.replace('9', '5')}")
    # The unquoted label reads alike.
    assert not _r44_ok(obs, "Dose: 5\nTag: A | Dose\t9")


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-W50-5T08:45:00Z",
        "2026W505T08:45:00Z",
        "20261211T08:45:00Z",
        "2026-345T08:45:00Z",
        "2026345T08:45:00Z",
        "2026-12-11 08:45",
    ],
)
def test_r62_any_iso_8601_timestamp_is_a_next_line_value(stamp: str) -> None:
    from openadapt.transducer_fields import names_a_field
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    want = "2026-12-10T08:45:00Z"
    text = f"Start\n{stamp}\nEnd: {want}"
    w = SavedWrite("input|start", want, 1, confirmed=True)
    assert not _read_back_in(w, text)
    assert not _r44_ok(compile_write_obligations(f"Set Start to '{want}'."), text)
    own = SavedWrite("input|start", stamp, 1, confirmed=True)
    assert _read_back_in(own, f"Start\n{stamp}\nEnd: {want}")
    from openadapt.transducer_fields import iso_datetime

    assert iso_datetime(stamp)
    assert not names_a_field(stamp.rsplit(":", 2)[0])
    assert not iso_datetime("10:30") and not iso_datetime("2026-399T08:45")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Notes: Usual settings, Dose\n5", False),
        ("Tag: A | Dose\n5", False),
        ("Dose\n5", True),
        ("  - Dose\n5", True),
    ],
)
def test_r62_a_runtime_bare_label_borrows_the_next_line_only_alone_on_its_line(
    text: str, shown: bool
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _field_entries

    assert (("Dose", "5") in _field_entries(text, "dose")) is shown
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    from openadapt.transducer_v3_runtime import _read_back_in

    if not shown:
        assert not _read_back_in(w, text)
        assert not _r44_ok(compile_write_obligations("Set Dose to '5'."), text)


@pytest.mark.parametrize(
    "longer", ["Dose ((v2)) ID", "Dose ((a) b) Code", "Dose (x (y (z))) Ref"]
)
def test_r62_a_longer_label_with_nested_parentheses_is_another_field(
    longer: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    instruction = 'Open the record named "Beta" and set Dose to "5". Save it.'
    readback = f"Name: Beta\nDose: 5\n{longer}: Wrong"
    tr, state = _reopen_run({"name": "Beta"}, [("5", readback)], instruction)
    assert _claim(tr, state) == "VERIFIED"
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    assert _read_back_in(w, f"Dose: 5\n{longer}: Wrong")
    assert not _read_back_in(w, "Dose: 5\nDose 50 (note: (provisional))")


@pytest.mark.parametrize(
    "row",
    [
        "'Settings' Customer Order (Local) Reference Code: urn:demo:X'",
        "'Settings' Customer Order ((v2)) Reference Code: urn:demo:X'",
        "'Settings' Customer (Local) Order (EU) Code\turn:demo:X'",
    ],
)
def test_r62_a_possessive_quote_reads_a_label_with_parenthetical_notes_ahead(
    row: str,
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert value_in_confirmed_writes(uri, [row])
    assert _shows_pins(row, {"record": uri})
    verdict = evaluate_reopened_record(
        [write], f"{row}\nPhase: Done", ["Done"], {"record": uri}
    )
    assert verdict.ok
    assert not value_in_confirmed_writes(uri, ["Title: 'Drivers' guide to urn:demo:X'"])


def test_r63_a_nested_json_history_key_and_nested_identity_field_are_read() -> None:
    from openadapt.transducer_fields import without_history_fields
    from openadapt.transducer_v3_runtime import _shows_pins

    write = CompiledFieldObligation("w", "write", "Dose", "5")
    text = '{"Record":{"Name":"Gamma","Previous Name":"Beta"}}\nDose: 5'
    assert "Beta" not in without_history_fields(text)
    assert not _shows_pins(text, {"name": "Beta"})
    assert not evaluate_reopened_record([write], text, ["5"], {"name": "Beta"}).ok
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert not _r44_ok(named, text)
    deep = '{"A":[{"B":{"Old Name":"Beta","Tag":"x"}}]}\nDose: 5'
    assert "Beta" not in without_history_fields(deep)
    assert not _shows_pins(deep, {"name": "Beta"})
    # A nested field that shows the pin, beside no other, still names it.
    ok = '{"Record":{"Name":"Beta","Previous Name":"Gamma"}}\nDose: 5'
    assert _shows_pins(ok, {"name": "Beta"})
    assert evaluate_reopened_record([write], ok, ["5"], {"name": "Beta"}).ok


@pytest.mark.parametrize(
    "row",
    [
        '{"Note":{"RefToken42":"x"}}',
        '{"Note":{"RefToken42":"x","Other number":"x"}}',
        '{"Note":{"Other number":"x","RefToken42":"x"}}',
        '{"Other number":"x","Note":{"RefToken42":"x"}}',
    ],
)
def test_r63_a_json_row_loses_a_key_structurally_never_by_slicing(row: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    assert not _read_back_in(w, row)
    assert _read_back_in(w, '{"Other number":"x","Note":"RefToken42"}')


def test_r63_a_history_field_never_binds_a_named_write() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations(
        "Open the record named 'Alpha' and set Dose to '5'."
    )
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    past = 'Name: Alpha\nPrevious Entry:\n{"Dose":"5"}'
    assert not _r44_ok(obs, past)
    assert not _read_back_in(w, past)
    now = 'Name: Alpha\nDose: 5\nPrevious Entry:\n{"Dose":"50"}'
    assert _r44_ok(obs, now)
    assert _read_back_in(w, now)
    assert not _read_back_in(w, 'Name: Alpha\nDose: 5\n{"Dose":"50"}')


@pytest.mark.parametrize("sep", [" ", " "])
def test_r63_a_json_object_keeps_its_line_breaks_before_trailing_text(sep: str) -> None:
    import json

    from openadapt.transducer_fields import split_lines

    row = json.dumps({"Comment": f"x{sep}Name: Beta{sep}y"}, ensure_ascii=False)
    text = row + f"{sep}Dose: 5"
    assert split_lines(text) == [row, "Dose: 5"]
    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    assert not _r44_ok(named, text)
    assert _r44_ok(named, f"Name: Beta{sep}Dose: 5")
    assert split_lines("{not json" + sep + "Dose: 5") == ["{not json", "Dose: 5"]


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        (
            "Check the Alerts box and Terms and Conditions box.",
            [("Alerts", "1"), ("Terms and Conditions", "1")],
        ),
        (
            "Uncheck the Alerts box and the Sync check box.",
            [("Alerts", "0"), ("Sync", "0")],
        ),
        ("Check the Alerts box and Sync box.", [("Alerts", "1"), ("Sync", "1")]),
        ("Check the Alerts box and read the Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and open the Sync box.", [("Alerts", "1")]),
        ("Check the Alerts box and verify the Sync box.", [("Alerts", "1")]),
        (
            "Check Alerts box and set Mode field to 'X'.",
            [("Alerts", "1"), ("Mode", "X")],
        ),
    ],
)
def test_r63_checkbox_coordination_reads_each_target_and_no_other_verb(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


@pytest.mark.parametrize("sep", [" | ", ", ", "; "])
def test_r63_an_inline_tab_field_after_any_separator_is_its_own(sep: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    obs = compile_write_obligations("Set Dose to '5'.")
    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    for quoted in ("“Dose”\t9", "Dose\t9"):
        text = f"Dose: 5\nTag: A{sep}{quoted}"
        assert not _r44_ok(obs, text)
        assert not _read_back_in(w, text)
    assert _r44_ok(obs, f"Dose: 5\nTag: A{sep}“Dose”\t5")


@pytest.mark.parametrize("label", ["★ ☆", "# %"])
def test_r63_a_spaced_symbol_label_is_its_own_inline_field(label: str) -> None:
    obs = compile_write_obligations("Save the form.", structured_fields={label: "5"})
    for sep in (" | ", ", ", "; "):
        assert not _r44_ok(obs, f"{label}: 5\nTag: A{sep}{label}: 9")
        assert _r44_ok(obs, f"{label}: 5\nTag: A{sep}{label}: 5")


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-11T08:45:00Z",
        "2026-W50-5T08:45:00Z",
        "2026-345T08:45:00Z",
        "20261211T08:45:00Z",
    ],
)
def test_r63_a_standalone_iso_timestamp_is_read_whole(stamp: str) -> None:
    from openadapt.transducer_obligations import field_values_only
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    assert stamp in field_values_only(stamp)
    w = SavedWrite("input|number", stamp, 1, confirmed=True)
    assert _read_back_in(w, stamp)


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-11T08:45:00Z",
        "2026-W50-5T08:45:00Z",
        "2026-345T08:45:00Z",
        "20261211T08:45:00Z",
    ],
)
def test_r63_a_bulleted_iso_timestamp_below_its_label_is_read_alike(
    stamp: str,
) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    start = SavedWrite("input|start", stamp, 1, confirmed=True)
    obs = compile_write_obligations(f"Set Start to '{stamp}'.")
    for bullet in ("•", "-", "*"):
        text = f"Start\n{bullet} {stamp}"
        assert _read_back_in(start, text)
        assert _r44_ok(obs, text)


def test_r63_a_separator_inside_nested_parentheses_never_parts_a_label() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    for longer in (
        "Dose (Order (Billing; Type: A)) Reference",
        "Dose (Order (Billing, Type: A)) Reference",
        "Dose (Order (Billing | Type: A)) Reference",
    ):
        assert _read_back_in(w, f"Dose: 5\n{longer}: Wrong")
    assert not _read_back_in(w, "Dose: 5\nNote: x; Dose: 9")


@pytest.mark.parametrize(
    "row",
    [
        "'Board Settings' Customer Order (Local) Reference Code: urn:demo:X'",
        "'Board Settings' Customer Order Reference Code: urn:demo:X'",
        "'My Board Settings' Customer Ref\turn:demo:X'",
    ],
)
def test_r63_a_multiword_quoted_prefix_still_reads_the_label_after_it(
    row: str,
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    write = CompiledFieldObligation("w", "write", "Phase", "Done")
    assert value_in_confirmed_writes(uri, [row])
    assert _shows_pins(row, {"record": uri})
    assert evaluate_reopened_record(
        [write], f"{row}\nPhase: Done", ["Done"], {"record": uri}
    ).ok
    assert not value_in_confirmed_writes(uri, ["Title: 'See users' guide urn:demo:X"])


def test_r64_a_nested_json_field_is_read_by_every_write_check() -> None:
    instruction = "Open the record named 'Beta' and set Dose to '5'. Save it."
    named = compile_write_obligations(instruction)
    for bad in (
        'Name: Beta\nDose: 5\n{"Record":{"Dose":"50"}}',
        'Name: Beta\nDose: 5\n{"A":[{"Record":{"Dose":"50"}}]}',
    ):
        tr, state = _reopen_run({"name": "Beta"}, [("5", bad)], instruction)
        assert _claim(tr, state) != "VERIFIED"
        assert not _r44_ok(named, bad)
    for ok in (
        'Name: Beta\nDose: 5\n{"Record":{"Dose":"5"}}',
        'Name: Beta\nDose: 5\n{"Record":{"Previous Dose":"50"}}',
        'Name: Beta\nDose: 5\n{"History":{"Dose":"50"}}',
    ):
        tr, state = _reopen_run({"name": "Beta"}, [("5", ok)], instruction)
        assert _claim(tr, state) == "VERIFIED"
        assert _r44_ok(named, ok)


def test_r64_a_nested_json_identity_field_proves_and_contradicts() -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    obs = compile_write_obligations(
        "Open the record with Ref 'Beta' and set Dose to '5'."
    )
    write = CompiledFieldObligation("w", "write", "Dose", "5")
    text = '{"Entry":{"Ref":"Beta"}}\nDose: 5'
    assert _shows_pins(text, {"ref": "Beta"})
    assert _r44_ok(obs, text)
    assert evaluate_reopened_record(obs, text, ["5"], {"ref": "Beta"}).ok
    other = 'Ref: Beta\n{"Entry":{"Ref":"Gamma"}}\nDose: 5'
    assert not _r44_ok(obs, other)
    assert not evaluate_reopened_record(obs, other, ["5"], {"ref": "Beta"}).ok
    past = '{"Entry":{"Previous Ref":"Beta"}}\nDose: 5'
    assert not _r44_ok(obs, past)
    assert not evaluate_reopened_record([write], past, ["5"], {"ref": "Beta"}).ok


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        (
            "Check the Alerts box and Read Receipts box.",
            [("Alerts", "1"), ("Read Receipts", "1")],
        ),
        (
            "Check the Alerts box and Open Orders box.",
            [("Alerts", "1"), ("Open Orders", "1")],
        ),
        ("Check the Alerts box and compare the Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and Read the Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and Open the Orders box.", [("Alerts", "1")]),
        ("Check the Alerts box and Compare the Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and inspect the Sync box.", [("Alerts", "1")]),
        ("Check the Alerts box and read the Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and read Sync box.", [("Alerts", "1")]),
        ("Check the Alerts box and copy the Sync box.", [("Alerts", "1")]),
        ("Check the Alerts box and Sync box.", [("Alerts", "1"), ("Sync", "1")]),
    ],
)
def test_r64_a_coordinated_checkbox_is_told_from_another_verb(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


def test_r64_a_json_object_after_any_space_or_over_many_lines_is_read_whole() -> None:
    import json

    from openadapt.transducer_fields import split_lines

    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    nbsp = ' {"Comment":"x Name: Beta y"} Dose: 5'
    assert split_lines(nbsp) == [nbsp.split(" Dose")[0], "Dose: 5"]
    assert not _r44_ok(named, nbsp)
    pretty = json.dumps({"History": {"Dose": "5", "Name": "Beta"}}, indent=2)
    assert len(split_lines(pretty)) == 1
    assert not _r44_ok(named, pretty)
    assert not _r44_ok(named, f"Name: Beta\n{pretty}")
    assert not _r44_ok(
        compile_write_obligations("Set Dose to '5'."), f"Name: Beta\n{pretty}"
    )
    shown = json.dumps({"Record": {"Dose": "5", "Name": "Beta"}}, indent=2)
    assert _r44_ok(named, shown)
    assert _r44_ok(named, f"{shown}\nNote: x")


@pytest.mark.parametrize("key", ["Audit log", "Revisions", "Change log", "Versions"])
def test_r64_a_json_log_key_is_history_at_any_depth(key: str) -> None:
    from openadapt.transducer_fields import without_history_fields
    from openadapt.transducer_v3_runtime import _shows_pins

    named = compile_write_obligations(
        "Open the record named 'Beta' and set Dose to '5'."
    )
    write = CompiledFieldObligation("w", "write", "Dose", "5")
    for text in (
        f'{{"Record":{{"{key}":[{{"Name":"Beta"}}]}}}}\nDose: 5',
        f'{{"{key}":[{{"Name":"Beta"}}]}}\nDose: 5',
    ):
        assert "Beta" not in without_history_fields(text)
        assert not _shows_pins(text, {"name": "Beta"})
        assert not _r44_ok(named, text)
        assert not evaluate_reopened_record([write], text, ["5"], {"name": "Beta"}).ok


def test_r64_history_is_read_alike_by_every_reader() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_own

    w = SavedWrite("input|dose", "RefToken42", 1, confirmed=True)
    assert not _read_back_own(
        w, 'Previous Entry:\n{"Dose":"RefToken42"}\nNote: RefToken42'
    )
    instruction = "Open the record named 'Beta' and set Dose to '5'. Save it."
    now = 'Name: Beta\nDose: 5\nPrevious Entry:\n{"Dose":"50"}'
    tr, state = _reopen_run({"name": "Beta"}, [("5", now)], instruction)
    assert _claim(tr, state) == "VERIFIED"
    assert _r44_ok(compile_write_obligations(instruction), now)


def test_r64_a_history_named_target_never_reads_another_history_block() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|previous balance", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Previous Balance to '5'.")
    for past in (
        'Previous Entry:\n{"Previous Balance":"5"}',
        "Previous Entry:\n  Previous Balance: 5",
        'History:\n  {"Previous Balance":"5"}',
    ):
        assert not _read_back_in(w, past)
        assert not _r44_ok(obs, past)
    for shown in ("Previous Balance: 5", '{"Previous Balance":"5"}'):
        assert _read_back_in(w, shown)
        assert _r44_ok(obs, shown)


def test_r64_a_paren_guard_reads_a_tab_and_only_a_depth_zero_colon() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Dose to '5'.")
    bad = "Dose: 5\nReaction\trest (; Dose: 9)"
    assert not _read_back_in(w, bad)
    assert not _r44_ok(obs, bad)
    good = "Dose: 5\nNote (test: A) (inner; Dose: 9) Text: x"
    assert _read_back_in(w, good)
    assert _r44_ok(obs, good)


def test_r64_field_removal_never_takes_the_json_row_below() -> None:
    from openadapt.transducer_v3_runtime import _without_fields_naming

    row = '{"Note":"RefToken42"}'
    assert row in _without_fields_naming(f"Other number: stale\n{row}", "number")
    assert row in _without_fields_naming(
        f"Other number: stale\n  more\n{row}", "number"
    )
    assert "stale" not in _without_fields_naming(
        "Other number:\nstale\nNote: x", "number"
    )


@pytest.mark.parametrize(
    "line",
    [
        "1. 2026-W50-5T08:45:00Z",
        "2) 2026-W50-5T08:45:00Z",
        "• 2026-W50-5T08:45:00Z | Mode: Live",
        "1. 2026-W50-5T08:45:00Z | Mode: Live",
        "- 2026-W50-5T08:45:00Z; Mode: Live",
        "2026-W50-5T08:45:00Z, Mode: Live",
    ],
)
def test_r64_a_timestamp_below_its_label_is_read_alike(line: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    stamp = "2026-W50-5T08:45:00Z"
    start = SavedWrite("input|start", stamp, 1, confirmed=True)
    obs = compile_write_obligations(f"Set Start to '{stamp}'.")
    text = f"Start\n{line}"
    assert _read_back_in(start, text)
    assert _r44_ok(obs, text)
    other = text.replace("W50-5", "W50-4")
    assert not _read_back_in(start, other)
    assert not _r44_ok(obs, other)


@pytest.mark.parametrize("label", ["“Ref”", '"Ref"', "★ ☆", "#"])
def test_r64_a_possessive_lookahead_reads_quoted_and_symbol_labels(
    label: str,
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    row = f"'Board Settings' {label}: {uri}"
    assert _shows_pins(row, {"record": uri})
    assert value_in_confirmed_writes(uri, [row])


def test_r65_fields_of_separate_json_array_elements_never_make_one_record() -> None:
    instruction = "Open the record with Ref 'Beta' and set Dose to '5'. Save it."
    obs = compile_write_obligations(instruction)
    split = '{"records":[{"ID":"A01","Ref":"Beta"},{"ID":"B02","Dose":"5"}]}'
    assert not _r44_ok(obs, split)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", split)], instruction)
    assert _claim(tr, state) != "VERIFIED"
    one = '{"records":{"ID":"A01","Ref":"Beta","Dose":"5"}}'
    assert _r44_ok(obs, one)
    # An element's field still stands against the record's own (R64).
    other = 'Ref: Beta\nDose: 5\n{"records":[{"ID":"B02","Dose":"9"}]}'
    assert not _r44_ok(obs, other)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", other)], instruction)
    assert _claim(tr, state) != "VERIFIED"


def test_r65_a_stripped_history_heading_never_eats_the_json_row_below() -> None:
    from openadapt.transducer_fields import current_fields

    instruction = "Open the record with Ref 'Beta' and set Dose to '5'. Save it."
    obs = compile_write_obligations(instruction)
    text = 'Ref: Beta\nDose: 5\nHistory:\n  Dose: 2\n{"Dose":"9"}'
    once = current_fields(text)
    assert "History" not in once
    assert current_fields(once) == once
    assert '{"Dose":"9"}' in once
    assert not _r44_ok(obs, text)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", text)], instruction)
    assert _claim(tr, state) != "VERIFIED"


@pytest.mark.parametrize(
    "past",
    [
        "Audit log\n  Ref: Beta",
        "Revisions\n  Ref: Beta",
        'Audit log:\n{"Ref":"Beta"}',
        "History:\n Ref: Beta",
    ],
)
def test_r65_every_history_heading_shape_is_read_alike(past: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    instruction = "Open the record with Ref 'Beta' and set Dose to '5'. Save it."
    obs = compile_write_obligations(instruction)
    text = f"Dose: 5\n{past}"
    assert not _shows_pins(text, {"ref": "Beta"})
    assert not _r44_ok(obs, text)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", text)], instruction)
    assert _claim(tr, state) != "VERIFIED"


def test_r65_a_nested_history_named_target_is_kept_outside_history() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|previous balance", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Previous Balance to '5'.")
    bad = 'Previous Balance: 5\n{"Entry":{"Previous Balance":"9"}}'
    assert not _read_back_in(w, bad)
    assert not _r44_ok(obs, bad)
    good = '{"Entry":{"Previous Balance":"5"}}'
    assert _read_back_in(w, good)
    assert _r44_ok(obs, good)
    for past in (
        '{"History":{"Previous Balance":"5"}}',
        'Previous Entry:\n{"Previous Balance":"5"}',
    ):
        assert not _read_back_in(w, past)
        assert not _r44_ok(obs, past)


@pytest.mark.parametrize(
    ("prompt", "writes"),
    [
        (
            "Check the Alerts box and read-only mode box.",
            [("Alerts", "1"), ("read-only mode", "1")],
        ),
        ("Check the Alerts box and Read their Sync field.", [("Alerts", "1")]),
        ("Check the Alerts box and Open our Orders box.", [("Alerts", "1")]),
        ("Check the Alerts box and inspect those Sync boxes.", [("Alerts", "1")]),
    ],
)
def test_r65_a_hyphenated_label_or_any_determiner_is_told_from_a_verb(
    prompt: str, writes: list[tuple[str, str]]
) -> None:
    assert _r58_writes(prompt) == writes


def test_r65_field_removal_reads_a_tab_and_keeps_the_json_row_below() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _read_back_in,
        _without_fields_naming,
    )

    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    assert not _read_back_in(w, "Other number: RefToken42")
    assert not _read_back_in(w, "Other number\tRefToken42")
    row = '{"Note":"RefToken42"}'
    assert row in _without_fields_naming(f"Other number:\n{row}", "number")


def test_r65_a_leading_indent_tab_is_no_value_separator() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Dose to '5'.")
    for good in (
        "Dose: 5\n\tNote (test: A) (inner; Dose: 9) Text: x",
        "Dose: 5\n  Note (test: A) (inner; Dose: 9) Text: x",
    ):
        assert _read_back_in(w, good)
        assert _r44_ok(obs, good)


@pytest.mark.parametrize("label", ["“% Complete”", "# Units", "“Ref #”", "% Complete"])
def test_r65_a_possessive_lookahead_reads_mixed_symbol_word_labels(
    label: str,
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    row = f"'Board Settings' {label}: {uri}"
    assert _shows_pins(row, {"record": uri})
    assert value_in_confirmed_writes(uri, [row])


R66_PROMPT = "Open the record with Ref 'Beta' and set Dose to '5'. Save it."


def _r66_rejected(text: str) -> bool:
    obs = compile_write_obligations(R66_PROMPT)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", text)], R66_PROMPT)
    return not _r44_ok(obs, text) and _claim(tr, state) != "VERIFIED"


def _r66_verified(text: str) -> bool:
    obs = compile_write_obligations(R66_PROMPT)
    tr, state = _reopen_run({"ref": "Beta"}, [("5", text)], R66_PROMPT)
    return _r44_ok(obs, text) and _claim(tr, state) == "VERIFIED"


def test_r66_an_array_elements_object_shows_no_value_alone() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in, _shows_pins

    assert not _shows_pins('{"records":[{"Ref":"Beta"}]}', {"ref": "Beta"})
    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    assert not _read_back_in(w, '{"records":[{"ID":"B02","Note":"RefToken42"}]}')
    # A list of scalars is still its key's value (``{"Tags": ["x"]}``).
    assert _shows_pins('{"Ref":"Beta","Tags":["RefToken42"]}', {"ref": "Beta"})
    assert _read_back_in(w, '{"Ref":"Beta","Tags":["RefToken42"]}')


def test_r66_a_top_level_json_array_is_one_value_that_proves_nothing() -> None:
    from openadapt.transducer_fields import split_lines

    printed = '[\n{"Ref":"Beta","Dose":"5"}\n]'
    assert split_lines(printed) == [printed]
    assert _r66_rejected(printed)
    assert _r66_rejected('Ref: Beta\nDose: 5\n[{"Dose":"9"}]')
    assert _r66_verified('Ref: Beta\nDose: 5\n[{"Note":"x"}]')


@pytest.mark.parametrize(
    "split",
    [
        '{"a":{"ID":"A01","Ref":"Beta"},"b":{"ID":"B02","Dose":"5"}}',
        '{"ID":"A01","Ref":"Beta"}\n{"ID":"B02","Dose":"5"}',
    ],
)
def test_r66_identity_and_write_come_from_one_json_record(split: str) -> None:
    assert _r66_rejected(split)


@pytest.mark.parametrize(
    "one",
    [
        '{"Record":{"Ref":"Beta","Dose":"5"}}',
        "Ref: Beta\nDose: 5",
        '{"Entry":{"Ref":"Beta"}}\nDose: 5',
    ],
)
def test_r66_one_json_record_still_shows_identity_and_write(one: str) -> None:
    assert _r66_verified(one)


@pytest.mark.parametrize(
    "two",
    [
        '{"a":{"ID":"A01","Ref":"Beta","Dose":"5"},"b":{"ID":"B02","Note":"x"}}',
        '{"ID":"A01","Ref":"Beta","Dose":"5"}\n{"ID":"B02","Note":"x"}',
    ],
)
def test_r66_the_pinned_json_record_proves_its_own_write(two: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    # A fetched record's own fields prove its write beside another record;
    # a reopened screen showing another record names no one record.
    assert _r44_ok(compile_write_obligations(R66_PROMPT), two)
    assert not _shows_pins(two, {"ref": "Beta"})
    assert _shows_pins(
        two.replace("B02", "A01").replace('"x"}', '"x","Ref":"Beta"}'), {"ref": "Beta"}
    )


def test_r66_stacked_history_headings_all_go_with_their_block() -> None:
    from openadapt.transducer_fields import current_fields

    text = 'Ref: Beta\nDose: 5\nHistory:\nAudit log:\n  Dose: 2\n{"Dose":"9"}'
    once = current_fields(text)
    assert "History" not in once and "Audit" not in once
    assert '{"Dose":"9"}' in once
    assert _r66_rejected(text)


@pytest.mark.parametrize(
    "text", ['Dose: 5\nAudit log\n{"Ref":"Beta"}', "Dose: 5\nAudit log: | Ref: Beta"]
)
def test_r66_bare_and_inline_audit_headings_read_as_history(text: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins(text, {"ref": "Beta"})
    assert _r66_rejected(text)


def test_r66_a_heading_named_by_the_target_keeps_its_block() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|previous balance", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Previous Balance to '5'.")
    bad = "Previous Balance: 5\nPrevious Balance:\n  9"
    assert not _read_back_in(w, bad)
    assert not _r44_ok(obs, bad)
    good = "Previous Balance: 5\nPrevious Entry:\n  Previous Balance: 9"
    assert _read_back_in(w, good)
    assert _r44_ok(obs, good)


def test_r66_field_removal_finds_the_separator_outside_parentheses() -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    assert not _read_back_in(w, "Other (mode: A) number\tRefToken42")
    assert not _read_back_in(w, "Other (mode: A) number: RefToken42")


def test_r66_field_removal_stops_at_a_tab_field_below() -> None:
    from openadapt.transducer_v3_runtime import _without_fields_naming

    kept = _without_fields_naming("Other number:\nNote\tRefToken42", "number")
    assert "Note\tRefToken42" in kept


@pytest.mark.parametrize(
    "word",
    ["each", "every", "either", "neither", "another", "any", "some", "all", "both"],
)
def test_r66_a_quantifier_is_told_from_a_checkbox_label(word: str) -> None:
    prompt = f"Check the Alerts box and Read {word} Sync field."
    assert _r58_writes(prompt) == [("Alerts", "1")]


@pytest.mark.parametrize("mark", ["-", "*", "•", "1.", "1)"])
def test_r66_a_list_mark_tab_is_no_value_separator(mark: str) -> None:
    from openadapt.transducer_v3_runtime import SavedWrite, _read_back_in

    w = SavedWrite("input|dose", "5", 1, confirmed=True)
    obs = compile_write_obligations("Set Dose to '5'.")
    good = f"Dose: 5\n{mark}\tNote (test: A) (inner; Dose: 9) Text: x"
    assert _read_back_in(w, good)
    assert _r44_ok(obs, good)


@pytest.mark.parametrize("label", ["%Complete", "#Units", "Ref #1", "%Complete #2"])
def test_r66_a_possessive_lookahead_reads_adjacent_symbols_and_words(
    label: str,
) -> None:
    from openadapt.transducer_fresh_view import value_in_confirmed_writes
    from openadapt.transducer_v3_runtime import _shows_pins

    uri = "urn:demo:X'"
    row = f"'Board Settings' {label}: {uri}"
    assert _shows_pins(row, {"record": uri})
    assert value_in_confirmed_writes(uri, [row])


@pytest.mark.parametrize(
    "split",
    [
        '{"Request ID":"R01","a":{"ID":"A01","Ref":"Beta"},"b":{"ID":"B02","Dose":"5"}}',
        '{"Ref":"Beta"}\n{"Name":"Other","Dose":"5"}',
    ],
)
def test_r67_every_json_object_line_and_sibling_object_is_its_own_record(
    split: str,
) -> None:
    from openadapt.transducer_fields import json_records

    assert len(json_records(split)) == 2
    for alone in json_records(split):
        assert len(json_records(alone)) == 1
    assert _r66_rejected(split)


@pytest.mark.parametrize(
    ("prompt", "text"),
    [
        (
            "Set Dose to '5' and set Mode to 'Ready'. Save it.",
            '{"ID":"A01","Dose":"5"}\n{"ID":"B02","Mode":"Ready"}',
        ),
        (
            "Open the record with Ref 'Beta' and set Dose to '5' and set Mode to"
            " 'Ready'. Save it.",
            '{"ID":"A01","Ref":"Beta","Dose":"5"}\n'
            '{"ID":"B02","Ref":"Beta","Mode":"Ready"}',
        ),
    ],
)
def test_r67_one_json_record_satisfies_every_obligation(prompt: str, text: str) -> None:
    obs = compile_write_obligations(prompt)
    assert not _r44_ok(obs, text)
    whole = text.replace('"}\n{"ID":"B02"', '","Mode":"Ready"}\n{"ID":"B02"')
    assert _r44_ok(compile_write_obligations(prompt), whole)


def test_r67_field_removal_keeps_a_top_level_json_array_whole() -> None:
    from openadapt.transducer_v3_runtime import (
        SavedWrite,
        _read_back_in,
        _without_fields_naming,
    )

    w = SavedWrite("input|number", "RefToken42", 1, confirmed=True)
    text = '[{"Other number":"4","Note":"RefToken42"}]'
    assert not _read_back_in(w, text)
    assert _without_fields_naming(text, "number") == '[{"Note": "RefToken42"}]'


def test_r67_a_caption_after_a_json_value_is_a_line_of_its_own() -> None:
    from openadapt.transducer_fields import split_lines

    text = '[\n{"Ref":"Beta","Dose":"5"}\n] (1 result)'
    assert split_lines(text) == ['[\n{"Ref":"Beta","Dose":"5"}\n]', " (1 result)"]
    assert _r66_rejected(text)
    assert _r66_verified('{"Ref":"Beta","Dose":"5"} (1 result)')


def test_r67_an_array_element_stands_against_a_reopened_control() -> None:
    tr, state = _reopen_run(
        {"ref": "Beta"}, [("5", 'Ref: Beta\n[{"Dose":"9"}]')], R66_PROMPT
    )
    assert _claim(tr, state) != "VERIFIED"
    tr, state = _reopen_run(
        {"ref": "Beta"}, [("5", 'Ref: Beta\n[{"Dose":"5"}]')], R66_PROMPT
    )
    assert _claim(tr, state) == "VERIFIED"


@pytest.mark.parametrize(
    "text",
    [
        'Dose: 5\nHistory\nAudit log\n{"Ref":"Beta"}',
        'Dose: 5\nHistory\nAudit log:\n{"Ref":"Beta"}',
        'Dose: 5\nHistory:\nAudit log\nChange log\n{"Ref":"Beta"}',
    ],
)
def test_r67_stacked_bare_history_headings_keep_history_pending(text: str) -> None:
    from openadapt.transducer_v3_runtime import _shows_pins

    assert not _shows_pins(text, {"ref": "Beta"})
    assert _r66_rejected(text)


def _r67_balance_run(name: str) -> tuple[SimplexTransducer, Any]:
    plan = {"fields": [{"selector": "#b", "name": "Previous Balance", "value": "5"}],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 3),
        pinned={"name": "Delta Co"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    tr.act(_screen(_input("#b", "Previous Balance", ""), save), _task(name))
    return tr, tr.get_state("r", name)


@pytest.mark.parametrize(
    ("text", "contradicted"),
    [
        ("Name: Delta Co\nPrevious Balance:\n  9", True),
        ("Name: Delta Co\nPrevious Entry:\n  Previous Balance: 9", False),
    ],
)
def test_r67_mark_read_back_keeps_the_write_named_by_a_history_label(
    text: str, contradicted: bool
) -> None:
    tr, state = _r67_balance_run(f"r67-balance-{contradicted}")
    tr._v3.mark_read_back(state, "Name: Delta Co\nPrevious Balance: 5")
    (w,) = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert w.read_back and not w.contradicted
    tr._v3.mark_read_back(state, text)
    assert w.contradicted is contradicted
    assert w.read_back is not contradicted


def test_r67_possessive_lookahead_is_linear_on_prose() -> None:
    import time

    from openadapt.transducer_fresh_view import value_in_confirmed_writes

    prose = "'See users' configuration instructions at urn:demo:X'"
    start = time.perf_counter()
    value_in_confirmed_writes("urn:demo:X'", [prose])
    assert time.perf_counter() - start < 0.05
    longer = "'See users' " + "configuration " * 40 + "at urn:demo:X'"
    start = time.perf_counter()
    value_in_confirmed_writes("urn:demo:X'", [longer])
    assert time.perf_counter() - start < 0.05


@pytest.mark.parametrize(
    "clause",
    ["Read one Sync field", "Read more than one Sync field", "Open only the Sync box"],
)
def test_r67_an_action_verb_before_a_lowercase_word_starts_a_clause(
    clause: str,
) -> None:
    assert _r58_writes(f"Check the Alerts box and {clause}.") == [("Alerts", "1")]
    assert ("Read Receipts", "1") in _r58_writes(
        "Check the Alerts box and Read Receipts box."
    )


@pytest.mark.parametrize("label", ["€Amount", "#Units", "Note"])
def test_r67_field_removal_stops_at_any_field_field_match_reads(label: str) -> None:
    from openadapt.transducer_v3_runtime import _without_fields_naming

    kept = _without_fields_naming(f"Other number:\n{label}\tRefToken42", "number")
    assert f"{label}\tRefToken42" in kept


@pytest.mark.parametrize(
    ("text", "contradicted"),
    [
        ("Name: Delta Co\nPrevious Balance:\n  9", True),
        ("Name: Delta Co\nPrevious Entry:\n  Previous Balance: 9", False),
    ],
)
def test_r67_a_reopened_screen_keeps_the_write_named_by_a_history_label(
    text: str, contradicted: bool
) -> None:
    tr, state = _r67_balance_run(f"r67-reopen-{contradicted}")
    dom = [
        {"selector": "#b", "tag": "input", "text": "Previous Balance", "value": "5",
         "reopened": True},
        {"selector": "#save", "tag": "button", "text": "Save", "id": "save"},
    ]  # fmt: skip
    raw = {"dom_elements": dom, "readback_text": text}
    tr.act(
        {"url": "https://app.test", "raw_observation": raw},
        _task(f"r67-reopen-{contradicted}"),
    )
    (w,) = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert w.contradicted is contradicted


@pytest.mark.parametrize(
    "text",
    [
        '{"response":{"a":{"Ref":"Beta"},"b":{"Dose":"5"}}}',
        '{"response":{"data":{"a":{"Ref":"Beta"},"b":{"Dose":"5"}}}}',
    ],
)
def test_r68_single_object_wrappers_never_hide_sibling_records(text: str) -> None:
    from openadapt.transducer_fields import json_records

    assert len(json_records(text)) == 2
    assert _r66_rejected(text)
    assert _r66_verified(text.replace('{"Dose":"5"}', '{"Ref":"Beta","Dose":"5"}'))


def test_r68_a_dropped_sibling_record_takes_its_own_fields_with_it() -> None:
    from openadapt.transducer_fields import json_records

    text = '{"a":{"Ref":"Beta","r":{"X":"One"},"s":{"Y":"Two"}},"b":{"Dose":"5"}}'
    assert '{"b": {"Dose": "5"}}' in json_records(text)
    assert _r66_rejected(text)


def _r68_run(
    name: str, instruction: str, fields: list[tuple[str, str, str]]
) -> tuple[SimplexTransducer, Any, dict[str, Any]]:
    """Save each ``(selector, label, value)`` of ``fields`` on the record
    with Ref ``Beta``; returns the transducer, its state and its task."""
    plan = {"fields": [{"selector": s, "name": lb, "value": v} for s, lb, v in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 4),
        pinned={"ref": "Beta"},
    )
    task = {**_task(name), "instruction": instruction}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(s, lb, "") for s, lb, _v in fields]
    tr.act(_screen(*inputs, save, text="Ref: Beta"), task)
    return tr, tr.get_state("r", name), task


def _r68_view(
    tr: SimplexTransducer,
    task: dict[str, Any],
    text: str,
    reopened: list[tuple[str, str, str]] = (),  # type: ignore[assignment]
) -> None:
    dom = [_input(s, lb, v, reopened=True) for s, lb, v in reopened]
    dom.append({"selector": "#save", "tag": "button", "text": "Save", "id": "save"})
    raw = {"dom_elements": dom, "readback_text": text}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ('{"ID":"A01","Ref":"Beta","Mode":"Active"}\n'
         '{"ID":"B02","Ref":"Beta","Zone":"Copper7"}', False),
        ('{"ID":"A01","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
         '{"ID":"B02","Ref":"Beta"}', True),
    ],
)  # fmt: skip
def test_r68_a_reopened_screen_confirms_writes_on_one_json_record(
    text: str, verified: bool
) -> None:
    prompt = (
        "Open the record with Ref 'Beta' and set Mode to 'Active' and set Zone"
        " to 'Copper7'. Save it."
    )
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r68_run(f"r68-pool-{verified}", prompt, fields)
    _r68_view(tr, task, text)
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ('{"ID":"A01","Ref":"Beta","Mode":"Active"}\n'
         '{"ID":"B02","Ref":"Beta","Zone":"Copper7"}', False),
        ('{"ID":"A01","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
         '{"ID":"B02","Ref":"Beta"}', True),
    ],
)  # fmt: skip
def test_r68_a_read_back_reads_writes_back_on_one_json_record(
    text: str, read: bool
) -> None:
    prompt = (
        "Open the record with Ref 'Beta' and set Mode to 'Active' and set Zone"
        " to 'Copper7'. Save it."
    )
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, _task = _r68_run(f"r68-read-{read}", prompt, fields)
    assert (tr._v3.unseen_writes(state, text) == []) is read
    tr._v3.mark_read_back(state, text)
    writes = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert len(writes) == 2 and all(w.read_back is read for w in writes)


@pytest.mark.parametrize(
    "value", ['["Audit log"]', '{"Note":"Audit log"}', '["History"]']
)
def test_r68_a_json_value_below_a_history_heading_is_its_value(value: str) -> None:
    from openadapt.transducer_fields import without_history_fields

    text = f'Ref: Beta\nDose: 5\nHistory\n{value}\n{{"Dose":"9"}}'
    assert '{"Dose":"9"}' in without_history_fields(text)
    assert _r66_rejected(text)


@pytest.mark.parametrize(("shown", "verified"), [("9", False), ("5", True)])
def test_r68_an_array_element_stands_against_a_reopened_unsaved_control(
    shown: str, verified: bool
) -> None:
    tr, state, task = _r68_run(
        f"r68-array-{shown}", R66_PROMPT, [("#c", "Comment", "5")]
    )
    controls = [("#c", "Comment", "5"), ("#d", "Dose", "5")]
    _r68_view(tr, task, f'Ref: Beta\n[{{"Dose":"{shown}"}}]', controls)
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize("via", ["screen", "mark_read_back"])
def test_r68_an_obligation_named_by_a_history_label_stays_contradicted(
    via: str,
) -> None:
    prompt = "Open the record with Ref 'Beta' and set Previous Balance to '5'. Save it."
    tr, state, task = _r68_run(f"r68-balance-{via}", prompt, [("#c", "Comment", "5")])
    if via == "screen":
        _r68_view(tr, task, "Ref: Beta\nPrevious Balance:\n  9")
    else:
        tr._v3.mark_read_back(state, "Ref: Beta\nPrevious Balance:\n  9")
    _r68_view(tr, task, "Ref: Beta", [("#c", "Comment", "5")])
    assert _claim(tr, state) != "VERIFIED"


@pytest.mark.parametrize("sep", [": ", "=", "\t"])
@pytest.mark.parametrize("label", ["€Amount", "#Units", "Note"])
def test_r68_starts_field_reads_every_field_field_match_reads(
    label: str, sep: str
) -> None:
    from openadapt.transducer_fields import field_match, starts_field
    from openadapt.transducer_v3_runtime import _without_fields_naming

    line = f"{label}{sep}RefToken42"
    assert field_match(line) is not None and starts_field(line)
    kept = _without_fields_naming(f"Other number:\n{line}", "number")
    assert line in kept


def test_r68_possessive_lookahead_reads_each_word_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openadapt import transducer_fields

    token = transducer_fields._LABEL_TOKEN
    reads = [0]

    class _Counting:
        def match(self, text: str, pos: int = 0) -> Any:
            reads[0] += 1
            return token.match(text, pos)

    def cost(n: int) -> int:
        reads[0] = 0
        note = "'See " + " ".join(["users' guide"] * n) + " at urn:demo:X"
        assert transducer_fields._open_quotes(note) == {"'"}
        return reads[0]

    monkeypatch.setattr(transducer_fields, "_LABEL_TOKEN", _Counting())
    costs = [cost(n) for n in (4, 8, 16)]
    # Doubling the possessives at most doubles the words read: each word
    # ahead of one is read once, never again for every possessive before it.
    assert 0 < costs[0]
    assert costs[1] <= 2 * costs[0] + 2 and costs[2] <= 2 * costs[1] + 2


@pytest.mark.parametrize(
    ("note", "left_open"),
    [
        ("'See (the users' guide) at urn:demo:X", {"'"}),
        ("'See (users' notes) users' guide", {"'"}),
        ("'See (the users' guide)' Ref:", set()),
        ("'See (a) users' Ref: x", set()),
        ("'See users' (revised) guide", {"'"}),
    ],
)
def test_r68_a_possessive_inside_a_note_reads_its_own_line(
    note: str, left_open: set[str]
) -> None:
    from openadapt.transducer_fields import _open_quotes

    assert _open_quotes(note) == left_open


def test_r68_json_records_reads_each_line_once_per_record() -> None:
    from openadapt.transducer_fields import json_records

    n = 400
    text = "Ref: Beta\n" + "\n".join(f'{{"ID":"R{k}","Dose":"{k}"}}' for k in range(n))
    start = time.perf_counter()
    records = json_records(text)
    elapsed = time.perf_counter() - start
    assert len(records) == n
    # The siblings left out are one empty line, never one line each (R71).
    assert records[7].split("\n") == ["Ref: Beta", "", '{"ID":"R7","Dose":"7"}']
    assert elapsed < 1.5


@pytest.mark.parametrize("verb", ["Open", "Read", "Review"])
def test_r68_an_action_verb_before_a_unicode_lowercase_word_starts_a_clause(
    verb: str,
) -> None:
    assert _r58_writes(f"Check the Alerts box and {verb} über mode field.") == [
        ("Alerts", "1")
    ]
    assert _r58_writes("Check the Alerts box and Open émile the Sync box.") == [
        ("Alerts", "1")
    ]


def _r69_run(
    name: str, instruction: str, fields: list[tuple[str, ...]]
) -> tuple[SimplexTransducer, Any, dict[str, Any]]:
    """Save each ``(selector, label, value[, form])`` of ``fields`` on the
    record with Ref ``Beta``; returns the transducer, its state and its task."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
    )
    task = {**_task(name), "instruction": instruction}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [
        _input(f[0], f[1], "", **({"form": f[3]} if len(f) > 3 else {})) for f in fields
    ]
    tr.act(_screen(*inputs, save, text="Ref: Beta"), task)
    return tr, tr.get_state("r", name), task


def _r69_view(
    tr: SimplexTransducer,
    task: dict[str, Any],
    text: str,
    reopened: list[tuple[str, ...]] = (),  # type: ignore[assignment]
) -> None:
    dom = [
        _input(
            f[0], f[1], f[2], reopened=True, **({"form": f[3]} if len(f) > 3 else {})
        )
        for f in reopened
    ]
    dom.append({"selector": "#save", "tag": "button", "text": "Save", "id": "save"})
    raw = {"dom_elements": dom, "readback_text": text}
    tr.act({"url": "https://app.test", "raw_observation": raw}, task)


R69_MODE_ZONE = (
    "Open the record with Ref 'Beta' and set Mode to '{mode}' and set Zone"
    " to '{zone}'. Save it."
)


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ('{"ID":"A","Ref":"Beta","Mode":"Active"}\n'
         '{"ID":"B","Ref":"Beta","Zone":"Active"}', False),
        ('{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Active"}\n'
         '{"ID":"B","Ref":"Beta"}', True),
    ],
)  # fmt: skip
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r69_one_json_field_never_reads_back_two_writes_of_one_value(
    text: str, verified: bool, via: str
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Active")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Active")]
    tr, state, task = _r69_run(f"r69-same-{via}-{verified}", prompt, fields)
    if via == "screen":
        _r69_view(tr, task, text)
        assert (_claim(tr, state) == "VERIFIED") is verified
        return
    assert (tr._v3.unseen_writes(state, text) == []) is verified
    tr._v3.mark_read_back(state, text)
    writes = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert len(writes) == 2 and all(w.read_back is verified for w in writes)


R69_TWO_ROWS = (
    '{"ID":"A","Ref":"Beta","Mode":"Active"}\n{"ID":"B","Ref":"Beta","Zone":"Copper7"}'
)
R69_ONE_ROW = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'


@pytest.mark.parametrize(
    ("text", "verified"), [(R69_TWO_ROWS, False), (R69_ONE_ROW, True)]
)
def test_r69_an_already_confirmed_write_stands_in_the_one_record_check(
    text: str, verified: bool
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r69-confirmed-{verified}", prompt, fields)
    _r69_view(tr, task, '{"ID":"A","Ref":"Beta","Mode":"Active"}')
    _r69_view(tr, task, text)
    assert (_claim(tr, state) == "VERIFIED") is verified
    assert (tr._v3.unseen_writes(state, text) == []) is verified


@pytest.mark.parametrize(
    ("text", "verified"), [(R69_TWO_ROWS, False), (R69_ONE_ROW, True)]
)
def test_r69_a_control_confirmed_write_stands_in_the_one_record_check(
    text: str, verified: bool
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r69-control-{verified}", prompt, fields)
    _r69_view(tr, task, text, [("#m", "Mode", "Active")])
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ("Ref: Beta\nPrevious Notes:\nCall at 10:30 RefToken42", False),
        ("Ref: Beta\nNotes: RefToken42\nPrevious Notes:\nCall at 10:30 x", True),
    ],
)
def test_r69_a_clock_time_below_a_history_label_is_its_value(
    text: str, verified: bool
) -> None:
    from openadapt.transducer_fields import starts_field

    assert not starts_field("Call at 10:30 RefToken42")
    assert not starts_field("Call at 2026-12-10T08:45 RefToken42")
    assert starts_field("Room 10: Booked") and starts_field("Call at: 10:30")
    prompt = "Open the record with Ref 'Beta' and set Notes to 'RefToken42'. Save it."
    tr, state, task = _r69_run(
        f"r69-clock-{verified}", prompt, [("#n", "Notes", "RefToken42")]
    )
    _r69_view(tr, task, text)
    assert (_claim(tr, state) == "VERIFIED") is verified


R69_ORDER_PROMPT = (
    "Open the record with Ref 'Beta' and set Order Status to 'Ready'. Save it."
)


@pytest.mark.parametrize(
    ("control", "element", "shown", "verified"),
    [
        ("Status", "Order Status", "Failed", False),
        ("Order Status", "Status", "Failed", False),
        ("Status", "Order Status", "Ready", True),
        ("Order Status", "Status", "Ready", True),
    ],
)
def test_r69_an_array_element_stands_against_a_shorter_or_longer_control(
    control: str, element: str, shown: str, verified: bool
) -> None:
    tr, state, task = _r69_run(
        f"r69-order-{control}-{shown}", R69_ORDER_PROMPT, [("#c", "Comment", "Ready")]
    )
    controls = [("#c", "Comment", "Ready"), ("#s", control, "Ready")]
    _r69_view(tr, task, f'Ref: Beta\n[{{"{element}":"{shown}"}}]', controls)
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize(("shown", "verified"), [("9", False), ("5", True)])
@pytest.mark.parametrize("via", ["screen", "mark_read_back"])
def test_r69_an_array_element_stands_against_an_extra_write_s_control(
    shown: str, verified: bool, via: str
) -> None:
    prompt = "Open the record with Ref 'Beta' and set Mode to 'Active'. Save it."
    fields = [("#m", "Mode", "Active"), ("#d", "Dose", "5")]
    tr, state, task = _r69_run(f"r69-extra-{via}-{shown}", prompt, fields)
    _r69_view(tr, task, "Ref: Beta", fields)
    text = f'Ref: Beta\n[{{"Dose":"{shown}"}}]'
    if via == "screen":
        _r69_view(tr, task, text)
    else:
        tr._v3.mark_read_back(state, text)
    (dose,) = [w for w in tr._v3.ep(state).writes if w.value == "5"]
    assert dose.contradicted is not verified
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize("other", [[], [("#o", "Dose", "5", "b")]])
def test_r69_a_control_on_an_unrelated_form_never_scopes_an_array_element(
    other: list[tuple[str, ...]],
) -> None:
    tr, state, task = _r69_run(
        f"r69-form-{len(other)}", R66_PROMPT, [("#c", "Comment", "5", "a")]
    )
    controls = [("#c", "Comment", "5", "a"), *other]
    _r69_view(tr, task, 'Ref: Beta\n[{"Dose":"9"}]', controls)
    assert _claim(tr, state) == "VERIFIED"


def test_r69_a_dropped_record_takes_its_history_heading_with_it() -> None:
    from openadapt.transducer_fields import json_records

    text = 'Ref: Beta\nHistory\n{"Dose":"9"}\n{"Ref":"Beta","Dose":"5"}'
    current = json_records(text)[1]
    assert "History" not in current and '{"Ref":"Beta","Dose":"5"}' in current
    assert "History" in json_records(text)[0]
    assert _r66_verified(text)
    assert _r66_verified(text.replace("History", "Audit log:\nHistory:"))
    assert _r66_rejected('Ref: Beta\nHistory\n{"Ref":"Beta","Dose":"5"}\n{"Dose":"9"}')


def _r69_line_events(monkeypatch: pytest.MonkeyPatch, run: Any) -> int:
    """How many lines of :mod:`openadapt.transducer_fields` ``run()`` runs."""
    import sys

    from openadapt import transducer_fields

    source = transducer_fields.__file__
    events = [0]

    def trace(frame: Any, event: str, _arg: Any) -> Any:
        if frame.f_code.co_filename != source:
            return None
        if event == "line":
            events[0] += 1
        return trace

    sys.settrace(trace)
    try:
        run()
    finally:
        sys.settrace(None)
    return events[0]


def test_r69_a_single_line_envelope_projects_each_record_in_linear_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from openadapt.transducer_fields import json_records

    def cost(n: int) -> int:
        text = json.dumps({f"r{i}": {"Code": i} for i in range(n)})
        return _r69_line_events(monkeypatch, lambda: json_records(text))

    costs = [cost(n) for n in (8, 16, 32)]
    # n records of n siblings each: doubling n at most quadruples the work
    # (with slack), never the eightfold of reading every path per sibling.
    assert costs[1] <= 5 * costs[0] and costs[2] <= 5 * costs[1]


def test_r69_possessives_inside_parentheses_read_the_line_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openadapt import transducer_fields

    flat = transducer_fields.flat_parens
    read = [0]

    def counting(text: str) -> str:
        read[0] += len(text)
        return flat(text)

    monkeypatch.setattr(transducer_fields, "flat_parens", counting)

    def cost(n: int) -> tuple[int, int, int]:
        read[0] = 0
        note = "'See (" + " ".join(["users' guide"] * n) + ")"
        assert transducer_fields._open_quotes(note) == {"'"}
        lines = _r69_line_events(
            monkeypatch, lambda: transducer_fields._open_quotes(note)
        )
        return read[0], len(note), lines

    costs = [cost(n) for n in (4, 8, 16)]
    # The parentheses are flattened once over the line, never again for
    # each possessive inside them, and each word ahead is read once.
    assert all(chars <= 2 * size for chars, size, _l in costs)
    assert costs[1][2] <= 2 * costs[0][2] + 40 and costs[2][2] <= 2 * costs[1][2] + 40


@pytest.mark.parametrize(
    ("note", "left_open"),
    [
        ("'See (the users' guide (v2: x)) Ref:", {"'"}),
        ("'See (users' guide) more (v2: x) Ref:", set()),
        ("'See (users' (a) users' (b) guide)", {"'"}),
        ("'See (x users') (y users') guide", set()),
        ("'See (users' \"Ref (v2)\": x)", set()),
        ("'See (users' guide\u2028 Ref: x)", {"'"}),
        ("'See (users' (:x) guide)", {"'"}),
        ("'Ref(=x users' (:x)\tCode", set()),
    ],
)
def test_r69_a_possessive_inside_a_note_reads_as_before(
    note: str, left_open: set[str]
) -> None:
    from openadapt.transducer_fields import _open_quotes

    assert _open_quotes(note) == left_open


@pytest.mark.parametrize(("dose", "verified"), [("9", False), ("", False), ("5", True)])
def test_r69_another_form_s_control_still_stands_against_the_field_to_write(
    dose: str, verified: bool
) -> None:
    tr, state, task = _r69_run(
        f"r69-other-form-{dose}", R66_PROMPT, [("#c", "Comment", "5", "a")]
    )
    controls = [("#c", "Comment", "5", "a"), ("#o", "Dose", dose, "b")]
    _r69_view(tr, task, "Ref: Beta", controls)
    assert (_claim(tr, state) == "VERIFIED") is verified


R70_HISTORY_BLOCK = (
    "Ref: Beta\nHistory\n"
    '  {"ID":"Old1"}\n'
    '  {"ID":"Old2","Mode":"Active","Zone":"Copper7"}\n'
    '{"ID":"A","Mode":"Active"}\n'
    '{"ID":"B","Zone":"Copper7"}'
)


@pytest.mark.parametrize("via", ["screen", "read_back", "evaluator"])
def test_r70_a_history_heading_holds_every_row_of_its_block(via: str) -> None:
    from openadapt.transducer_fields import json_records

    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    old2 = '{"ID":"Old2","Mode":"Active","Zone":"Copper7"}'
    (own,) = [r for r in json_records(R70_HISTORY_BLOCK) if old2 in r]
    assert "History" in own
    if via == "evaluator":
        assert not _r44_ok(compile_write_obligations(prompt), R70_HISTORY_BLOCK)
        return
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r70-history-{via}", prompt, fields)
    if via == "screen":
        _r69_view(tr, task, R70_HISTORY_BLOCK)
        assert _claim(tr, state) != "VERIFIED"
    else:
        assert tr._v3.unseen_writes(state, R70_HISTORY_BLOCK) != []


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ("Ref: Beta\nHistory\n"
         '  {"ID":"Old1"}\n  Audit log:\n    {"ID":"Old2"}\n    {"ID":"Old3",'
         '"Mode":"Active","Zone":"Copper7"}\n{"ID":"A","Mode":"Active"}\n'
         '{"ID":"B","Zone":"Copper7"}',
         False),
        ("Ref: Beta\nHistory\n"
         '  {"ID":"Old1"}\n  {"ID":"Old2"}\n'
         '{"ID":"A","Mode":"Active","Zone":"Copper7"}\n{"ID":"B"}', True),
    ],
)  # fmt: skip
def test_r70_nested_and_current_rows_below_a_history_block(
    text: str, verified: bool
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r70-nested-{verified}", prompt, fields)
    _r69_view(tr, task, text)
    assert (_claim(tr, state) == "VERIFIED") is verified
    assert _r44_ok(compile_write_obligations(prompt), text) is verified


R70_STATUS_PROMPT = (
    "Open the record with Ref 'Beta' and set Shipping Status to 'Active' and set"
    " Billing Status to 'Active'. Save it."
)


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        ('{"ID":"A","Ref":"Beta","Shipping Status":"Active"}\n'
         '{"ID":"B","Ref":"Beta","Billing Status":"Active"}', False),
        ('{"ID":"A","Ref":"Beta","Shipping Status":"Active"}', False),
        ('{"ID":"A","Ref":"Beta","Shipping Status":"Active",'
         '"Billing Status":"Active"}\n{"ID":"B","Ref":"Beta"}', True),
    ],
)  # fmt: skip
def test_r70_one_field_never_satisfies_two_obligations(
    text: str, verified: bool
) -> None:
    obs = compile_write_obligations(R70_STATUS_PROMPT)
    assert _r44_ok(obs, text) is verified
    fields = [("#s", "Shipping Status", "Active")]
    if verified:
        fields.append(("#b", "Billing Status", "Active"))
    tr, state, task = _r69_run(f"r70-status-{verified}", R70_STATUS_PROMPT, fields)
    _r69_view(tr, task, text)
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize(
    ("second", "verified"),
    [
        ('{"ID":"B","Ref":"Beta","Zone":"Copper7"}', False),
        ('{"ID":"A","Ref":"Beta","Zone":"Copper7"}', True),
        ('{"Ref":"Beta","Zone":"Copper7"}', True),
    ],
)
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r70_separate_views_never_pool_two_record_ids(
    second: str, verified: bool, via: str
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r70-ids-{via}-{second}", prompt, fields)
    first = '{"ID":"A","Ref":"Beta","Mode":"Active"}'
    if via == "screen":
        _r69_view(tr, task, first)
        _r69_view(tr, task, second)
        assert (_claim(tr, state) == "VERIFIED") is verified
        return
    tr._v3.mark_read_back(state, first)
    tr._v3.mark_read_back(state, second)
    writes = [w for w in tr._v3.ep(state).writes if not w.superseded]
    assert all(w.read_back for w in writes) is verified


@pytest.mark.parametrize(("shown", "verified"), [("Failed", False), ("Ready", True)])
@pytest.mark.parametrize("via", ["screen", "mark_read_back"])
def test_r70_an_extra_write_s_reopened_label_reads_an_array_element(
    shown: str, verified: bool, via: str
) -> None:
    prompt = "Open the record with Ref 'Beta' and set Mode to 'Active'. Save it."
    fields = [("#m", "Mode", "Active", "a"), ("#o", "Order Status", "Ready", "a")]
    tr, state, task = _r69_run(f"r70-reopened-{via}-{shown}", prompt, fields)
    _r69_view(tr, task, "Ref: Beta", fields)
    _r69_view(tr, task, "Ref: Beta", [("#o", "Status", "Ready", "a")])
    text = f'Ref: Beta\n[{{"Status":"{shown}"}}]'
    if via == "screen":
        _r69_view(tr, task, text)
    else:
        tr._v3.mark_read_back(state, text)
    (order,) = [w for w in tr._v3.ep(state).writes if w.value == "Ready"]
    assert order.contradicted is not verified
    assert (_claim(tr, state) == "VERIFIED") is verified


@pytest.mark.parametrize(
    ("write", "control", "element"),
    [
        ("Status", "Previous Status", "Status"),
        ("Status", "Old Status", "Status"),
        ("Status", "Other", "Status"),
        ("Previous Balance", "Balance", "Balance"),
    ],
)
@pytest.mark.parametrize("via", ["screen", "mark_read_back"])
def test_r70_a_history_control_never_reads_a_current_write(
    write: str, control: str, element: str, via: str
) -> None:
    prompt = f"Open the record with Ref 'Beta' and set {write} to 'Approved'. Save it."
    fields = [("#s", write, "Approved", "a")]
    tr, state, task = _r69_run(f"r70-prior-{via}-{control}", prompt, fields)
    _r69_view(tr, task, f"Ref: Beta\n{write}: Approved")
    assert _claim(tr, state) == "VERIFIED"
    text = f'Ref: Beta\n[{{"{element}":"Failed"}}]'
    controls = [("#p", control, "Failed", "a")]
    if via == "screen":
        _r69_view(tr, task, text, controls)
    else:
        _r69_view(tr, task, "Ref: Beta", controls)
        tr._v3.mark_read_back(state, text)
    assert _claim(tr, state) == "VERIFIED"


def test_r70_possessives_in_one_note_scan_in_linear_wall_time() -> None:
    from openadapt.transducer_fields import _open_quotes

    def took(n: int, note: bool) -> float:
        words = " ".join(["users' guide"] * n)
        text = f"'See ({words})" if note else f"'See {words}"
        best = 9.0
        for _ in range(3):
            start = time.perf_counter()
            _open_quotes(text)
            best = min(best, time.perf_counter() - start)
        return best

    # Inside a note each quote reads its line's end once, as one outside
    # any note does: never the rest of the line searched again per quote.
    times = [took(n, True) for n in (2000, 4000, 8000)]
    assert times[2] <= 3 * times[1] and times[1] <= 3 * times[0]
    assert times[2] <= 2 * took(8000, False) + 0.05


def test_r70_a_wide_single_line_envelope_projects_in_linear_sibling_visits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from openadapt import transducer_fields

    visits = [0]
    projected = transducer_fields._projected

    def counting(pairs: Any, *args: Any) -> Any:
        visits[0] += len(pairs)
        return projected(pairs, *args)

    monkeypatch.setattr(transducer_fields, "_projected", counting)

    def cost(n: int) -> tuple[int, float]:
        visits[0] = 0
        text = json.dumps({f"r{i}": {"Code": i} for i in range(n)})
        start = time.perf_counter()
        records = transducer_fields.json_records(text)
        assert len(records) == n and '"r1": {"Code": 1}' in records[1]
        return visits[0], time.perf_counter() - start

    (v1, _t1), (v2, t2) = cost(2000), cost(4000)
    assert v2 <= 2 * v1 + 10 and v2 <= 8 * 4000
    assert t2 < 2.0


def test_r70_the_whole_response_owns_a_field_on_every_record() -> None:
    prompt = (
        "Open the record with Ref 'Beta' and set Billing Status to 'Active'. Save it."
    )
    obs = compile_write_obligations(prompt)
    split = '{"ID":"A","Ref":"Beta","Status":"Active"}\n{"ID":"B","Billing Status":"Active"}'
    assert not _r44_ok(obs, split)
    assert _r44_ok(obs, '{"ID":"A","Ref":"Beta","Status":"Active"}\n{"ID":"B"}')
    assert _r44_ok(obs, '{"ID":"A","Ref":"Beta","Billing Status":"Active"}\n{"ID":"B"}')


@pytest.mark.parametrize(
    ("second", "verified"),
    [("ID: B | Ref: Beta", False), ("ID: A | Ref: Beta", True), ("Ref: Beta", True)],
)
@pytest.mark.parametrize("first_by", ["control", "text"])
def test_r70_a_reopened_form_never_pools_two_record_ids(
    second: str, verified: bool, first_by: str
) -> None:
    prompt = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    tr, state, task = _r69_run(f"r70-ctl-{first_by}-{second}", prompt, fields)
    if first_by == "control":
        _r69_view(tr, task, "ID: A | Ref: Beta", [fields[0]])
        _r69_view(
            tr,
            task,
            second.replace("|", "| Zone: Copper7 |", 1)
            if "ID" in second
            else f"{second}\nZone: Copper7",
        )
    else:
        _r69_view(tr, task, "ID: A | Ref: Beta | Mode: Active")
        _r69_view(tr, task, second, [fields[1]])
    assert (_claim(tr, state) == "VERIFIED") is verified
