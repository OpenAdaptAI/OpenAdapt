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
    evaluate_save_evidence,
    fresh_view_from_observed,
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
    ],
)
def test_write_phrasings(text: str, expected: tuple[str, str, str]) -> None:
    assert expected in _writes(text)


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

    def see(self) -> None:
        self.fetches.append(ObservedFetch("GET", URL, 200, time.time()))

    def fetches_between(self, start: float, end: float) -> list[ObservedFetch]:
        return [f for f in self.fetches if start <= f.at <= end]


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
    elif entry == "step_cap_frame":
        if observe:
            observer.see()
        obs_done["verification_frame"] = _frame(result)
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


CARRIED_FRAMES = ("verification_frame", "step_cap_frame")
ENTRIES = (
    "rung2_done",
    "rung2_reconcile",
    "rung3_done",
    "verification_frame",
    "reopen_executor",
    "step_cap_rung2",
    "step_cap_frame",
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
