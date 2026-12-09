"""Actions whose record leaves the list once done, and what may prove them.

Three rules, each closing a way a wrong VERIFIED (or a wrong refusal) got out:

1. A row that vanished counts as cleared only on a reload of the same list,
   with the pinned item gone and the list still there. A row that vanished
   because the agent opened a detail page or landed on a login page is
   navigation, not a clearance.
2. An instruction that names no value to write but asks to send, submit or
   clear something can verify through a confirmation proof (a confirmation
   seen at submit time plus that same-list reload), instead of being refused
   outright.
3. At the step cap, such actions still need that proof: a bare
   ``verified: True`` never stands in for an action the agent may not have
   taken.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from openadapt.simplex_transducer import SimplexTransducer, SupervisorConfig
from openadapt.transducer_confirmation_proof import (
    EffectObligation,
    compile_effect_obligations,
    evaluate_confirmation_proof,
    evaluate_list_clearance,
    normalize_route,
    proof_refusal,
)
from openadapt.transducer_fresh_view import ObservedFetch, evaluate_save_evidence
from openadapt.transducer_write_intents import compile_write_obligations

QUEUE = "https://app.test/work/queue"
INSTRUCTION = (
    "Open item ITEM-1042, send the packet to the reviewer, then clear ITEM-1042 "
    "from the queue."
)
ROWS = ["row-ITEM-1040", "row-ITEM-1041", "row-ITEM-1042", "row-ITEM-1043"]
AFTER_ROWS = ["row-ITEM-1040", "row-ITEM-1041", "row-ITEM-1043"]


def _view(url: str = QUEUE, ids: list[str] | None = None, present: bool = True) -> dict:
    return {
        "url": url,
        "item_ids": list(ROWS if ids is None else ids),
        "list_present": present,
    }


def _reload(**after: Any) -> dict[str, Any]:
    return {
        "pinned_id": "ITEM-1042",
        "before": _view(),
        "after": {**_view(ids=AFTER_ROWS), **after},
        "error_banners": 0,
    }


def _proof(effect: str, conf_id: str, **reload: Any) -> dict[str, Any]:
    return {
        "effect": effect,
        "confirmation": {"text": f"{effect} confirmed", "id": conf_id},
        "reload": {**_reload(), **reload},
    }


GOOD = [_proof("send", "TX-88"), _proof("clear", "CL-12")]


# -- rule 1: the same list, the pinned item gone, the list still there --------


def test_route_normalization_ignores_fragment_slash_and_query_order() -> None:
    assert normalize_route("HTTPS://App.test/work/queue/?b=2&a=1#top") == (
        "https://app.test/work/queue?a=1&b=2"
    )
    assert normalize_route("") == ""


def test_pinned_row_gone_from_the_same_list_is_a_clearance() -> None:
    verdict = evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), ["ITEM-1042"])
    assert verdict.ok, verdict.reason


@pytest.mark.parametrize(
    "after_url",
    [
        "https://app.test/work/item/ITEM-1042",  # opened a detail page
        "https://app.test/partner/login",  # sent to a login page
        "https://other.test/work/queue",  # another host
        QUEUE + "?q=ITEM-1043",  # a search filter hides rows
    ],
)
def test_rows_vanishing_on_a_different_page_is_not_a_clearance(after_url: str) -> None:
    # On a different page every row is gone, the target included.
    verdict = evaluate_list_clearance(
        _view(), _view(url=after_url, ids=[]), ["ITEM-1042"]
    )
    assert not verdict.ok
    assert "different pages" in verdict.reason


def test_whole_list_vanishing_on_the_same_route_is_not_a_clearance() -> None:
    assert not evaluate_list_clearance(
        _view(), _view(ids=[], present=False), ["ITEM-1042"]
    ).ok
    # The container rendered but every other row vanished too: not the same view.
    gone = evaluate_list_clearance(_view(), _view(ids=[]), ["ITEM-1042"])
    assert not gone.ok and "every other item" in gone.reason


def test_only_item_on_the_list_may_clear_to_an_empty_list() -> None:
    before = _view(ids=["row-ITEM-1042"])
    assert evaluate_list_clearance(before, _view(ids=[]), ["ITEM-1042"]).ok


def test_pinned_row_still_listed_or_never_listed_is_not_a_clearance() -> None:
    still = evaluate_list_clearance(_view(), _view(), ["ITEM-1042"])
    assert not still.ok and "still on the list" in still.reason
    never = evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), ["ITEM-9999"])
    assert not never.ok and "not on the list before" in never.reason
    assert not evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), []).ok


def test_pinned_id_must_match_a_whole_token_of_a_row() -> None:
    before = _view(ids=["row-ITEM-10421", "row-ITEM-1043"])
    after = _view(ids=["row-ITEM-1043"])
    # ITEM-1042 is a prefix of ITEM-10421, not that row.
    assert not evaluate_list_clearance(before, after, ["ITEM-1042"]).ok


# -- rule 2: effects compile from verbs; a proof may verify them --------------


def test_effects_compile_from_plain_action_verbs() -> None:
    assert [e.effect for e in compile_effect_obligations(INSTRUCTION)] == [
        "send",
        "clear",
    ]
    assert [
        e.effect
        for e in compile_effect_obligations(
            "Please file an appeal for claim C-9 and then withdraw request R-1."
        )
    ] == ["submit", "cancel"]
    assert [
        e.effect
        for e in compile_effect_obligations(
            "You must clear the item Q-4 after you sign the letter."
        )
    ] == ["clear", "sign"]


@pytest.mark.parametrize(
    "text",
    [
        "Clear the search box and type the name.",
        "The email said the file was sent yesterday.",
        "Set the Dose of the record named 'Delta Co' to '5'.",
        "Open the Sent folder and read the newest message.",
        "Sign in to the portal and open the newest message.",
    ],
)
def test_housekeeping_and_noun_uses_compile_no_effect(text: str) -> None:
    assert compile_effect_obligations(text) == []


def test_pasted_intake_block_compiles_no_required_write_or_effect() -> None:
    # A reference document's IDs, dates and codes are facts to read (address
    # identifiers), never values the save must show.
    text = (
        "Review the attached intake and clear ITEM-1042 from the queue.\n\n"
        "INTAKE DOCUMENT\nMember ID: M-55021\nDate of birth: 1971-03-02\n"
        "Codes: A12.3, B45.6, 99213\nAuthorization: AUTH-2025-77812\n"
        "Requested: 12 visits, expires 2026-01-31"
    )
    assert [o for o in compile_write_obligations(text) if o.kind == "write"] == []
    assert [e.effect for e in compile_effect_obligations(text)] == ["clear"]


def test_good_proof_covers_every_effect() -> None:
    effects = compile_effect_obligations(INSTRUCTION)
    verdict = evaluate_confirmation_proof(
        effects, {"confirmation_proof": GOOD}, INSTRUCTION
    )
    assert verdict.ok, verdict.reason


@pytest.mark.parametrize(
    "proofs, why",
    [
        ([_proof("clear", "CL-12")], "no confirmation proof for: send"),
        (
            [_proof("send", "TX-88"), _proof("clear", "TX-88")],
            "same confirmation",
        ),
        (
            [
                {**_proof("send", "TX-88"), "confirmation": {}},
                _proof("clear", "CL-12"),
            ],
            "no confirmation",
        ),
        (
            [
                {**_proof("send", "TX-88"), "confirmation": {"timestamp": "10:02"}},
                _proof("clear", "CL-12"),
            ],
            "no confirmation",
        ),
        (
            [_proof("send", "TX-88"), _proof("clear", "CL-12", error_banners=1)],
            "error banner",
        ),
        (
            [_proof("send", "TX-88"), _proof("clear", "CL-12", pinned_id="ITEM-1043")],
            "not named in the instruction",
        ),
        (
            [
                _proof("send", "TX-88"),
                _proof(
                    "clear",
                    "CL-12",
                    after=_view(url="https://app.test/work/item/ITEM-1042", ids=[]),
                ),
            ],
            "different pages",
        ),
    ],
)
def test_bad_proof_is_refused(proofs: list[dict], why: str) -> None:
    effects = compile_effect_obligations(INSTRUCTION)
    verdict = evaluate_confirmation_proof(
        effects, {"confirmation_proof": proofs}, INSTRUCTION
    )
    assert not verdict.ok
    assert why in verdict.reason


def _fetch() -> list[ObservedFetch]:
    return [ObservedFetch("GET", QUEUE, 200, time.time())]


def test_save_evidence_accepts_a_proof_when_no_value_is_written() -> None:
    obligations = compile_write_obligations(INSTRUCTION)
    effects = compile_effect_obligations(INSTRUCTION)
    ok = evaluate_save_evidence(
        obligations,
        {"confirmation_proof": GOOD},
        _fetch(),
        effects=effects,
        instruction=INSTRUCTION,
    )
    assert ok.ok, ok.reason
    # Without the runtime seeing a reload, the proof alone is not enough.
    assert not evaluate_save_evidence(
        obligations, {"confirmation_proof": GOOD}, [], effects=effects,
        instruction=INSTRUCTION,
    ).ok  # fmt: skip
    # Without a proof it is still refused, as before.
    bare = evaluate_save_evidence(
        obligations,
        {"verified": True, "readback_text": "Queue"},
        _fetch(),
        effects=effects,
        instruction=INSTRUCTION,
    )
    assert not bare.ok and "no confirmation proof" in bare.reason


def test_save_evidence_for_a_write_task_ignores_effects() -> None:
    text = "Set the Dose of the record named 'Delta Co' to '5', then submit the form."
    obligations = compile_write_obligations(text)
    effects = compile_effect_obligations(text)
    assert [e.effect for e in effects] == ["submit"]
    ok = evaluate_save_evidence(
        obligations,
        {"readback_text": "Name: Delta Co\nDose: 5"},
        _fetch(),
        effects=effects,
        instruction=text,
    )
    assert ok.ok, ok.reason


def test_a_bad_proof_sinks_an_otherwise_good_read_back() -> None:
    text = "Set the Dose of the record named 'Delta Co' to '5'."
    bad = [_proof("send", "TX-88", pinned_id="Delta Co", after=_view(url=QUEUE + "/x"))]
    verdict = evaluate_save_evidence(
        compile_write_obligations(text),
        {"readback_text": "Name: Delta Co\nDose: 5", "confirmation_proof": bad},
        _fetch(),
        instruction=text,
    )
    assert not verdict.ok
    assert proof_refusal({"confirmation_proof": bad}, text) is not None
    assert proof_refusal({"verified": True}, text) is None


def test_effect_obligation_is_hashable_and_plain() -> None:
    assert EffectObligation("send", "send it") == EffectObligation("send", "send it")


# -- rule 3: the step cap ------------------------------------------------------


class _Observer:
    agent_session = "agent"

    def __init__(self) -> None:
        self.fetches: list[ObservedFetch] = []

    def see(self) -> None:
        self.fetches.append(ObservedFetch("GET", QUEUE, 200, time.time()))

    def fetches_between(self, start: float, end: float) -> list[ObservedFetch]:
        return [f for f in self.fetches if start <= f.at <= end]


class _Agent:
    def __init__(self, actions: list[dict[str, Any]]) -> None:
        self.actions = list(actions)

    def act(self, observation: Any, task: Any, history: Any = None) -> dict[str, Any]:
        return self.actions.pop(0) if self.actions else {"type": "done"}


def _obs(url: str = QUEUE) -> dict[str, Any]:
    dom = [{"selector": "Send", "tag": "button", "text": "Send"}]
    return {"url": url, "raw_observation": {"dom_elements": dom}}


def _run_to_step_cap(
    answer: dict[str, Any], *, fresh_view_rule: bool, final_url: str = QUEUE
) -> str:
    """Click a commit button, then hit the step cap with a Rung 2 check that
    answers ``answer`` (and that the observer sees reload the list)."""
    observer = _Observer()
    armed = {"on": False}

    def check(*_args: Any) -> Any:
        if not armed["on"]:
            return {"verified": False}
        observer.see()
        return dict(answer)

    tr = SimplexTransducer(
        _Agent([{"type": "click", "target_name": "Send", "is_commit": True}]),
        config=SupervisorConfig(require_fresh_view_for_saves=fresh_view_rule),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = {"run_id": "r", "task_id": "t", "instruction": INSTRUCTION, "max_steps": 5}
    tr.act(_obs(), task)
    armed["on"] = True
    return str(tr.finalize_on_step_cap(_obs(final_url), task).outcome)


@pytest.mark.parametrize("fresh_view_rule", [True, False])
def test_step_cap_bare_verified_on_a_detail_page_is_not_verified(
    fresh_view_rule: bool,
) -> None:
    # The pattern behind every bogus step-cap receipt: the agent stopped on a
    # detail page, and a check that diffed it against the list saw every row
    # vanish and said "verified".
    answer = {"verified": True, "reason": "rows vanished from the list"}
    outcome = _run_to_step_cap(
        answer,
        fresh_view_rule=fresh_view_rule,
        final_url="https://app.test/work/item/ITEM-1042",
    )
    assert outcome == "COMPLETED_UNVERIFIED"


@pytest.mark.parametrize("fresh_view_rule", [True, False])
def test_step_cap_url_switch_proof_is_not_verified(fresh_view_rule: bool) -> None:
    switched = [
        _proof("send", "TX-88"),
        _proof(
            "clear",
            "CL-12",
            after=_view(url="https://app.test/partner/login", ids=[]),
        ),
    ]
    answer = {"verified": True, "confirmation_proof": switched}
    assert (
        _run_to_step_cap(answer, fresh_view_rule=fresh_view_rule)
        == "COMPLETED_UNVERIFIED"
    )


@pytest.mark.parametrize("fresh_view_rule", [True, False])
def test_step_cap_with_a_good_proof_verifies(fresh_view_rule: bool) -> None:
    answer = {"verified": True, "confirmation_proof": GOOD}
    assert _run_to_step_cap(answer, fresh_view_rule=fresh_view_rule) == "VERIFIED"


def test_step_cap_proof_missing_one_effect_is_not_verified() -> None:
    answer = {"verified": True, "confirmation_proof": [_proof("clear", "CL-12")]}
    for rule in (True, False):
        assert _run_to_step_cap(answer, fresh_view_rule=rule) == "COMPLETED_UNVERIFIED"


def test_sign_in_is_not_a_sign_effect() -> None:
    effects = compile_effect_obligations("Sign in to the portal, then clear item Q-1.")
    assert [e.effect for e in effects] == ["clear"]


# -- the same contract at DONE -----------------------------------------------


def _run_to_done(answer: dict[str, Any]) -> list[str]:
    """Click a commit button, then call DONE with a Rung 2 check that answers
    ``answer`` (and that the observer sees reload the list)."""
    observer = _Observer()

    def check(*_args: Any) -> Any:
        observer.see()
        return dict(answer)

    tr = SimplexTransducer(
        _Agent([{"type": "click", "target_name": "Send", "is_commit": True}]),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = {"run_id": "r", "task_id": "d", "instruction": INSTRUCTION, "max_steps": 10}
    tr.act(_obs(), task)
    tr.act(_obs(), task)
    return [str(r.outcome) for r in tr.get_state("r", "d").receipts]


def test_done_with_a_good_proof_verifies() -> None:
    assert "VERIFIED" in _run_to_done({"confirmation_proof": GOOD})


@pytest.mark.parametrize(
    "answer",
    [
        {"verified": True, "reason": "rows vanished from the list"},
        {
            "confirmation_proof": [
                _proof("send", "TX-88"),
                _proof(
                    "clear",
                    "CL-12",
                    after=_view(url="https://app.test/partner/login", ids=[]),
                ),
            ]
        },
    ],
)
def test_done_without_a_good_proof_is_not_verified(answer: dict[str, Any]) -> None:
    assert "VERIFIED" not in _run_to_done(answer)
