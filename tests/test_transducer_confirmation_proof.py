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
    effects_to_prove,
    evaluate_confirmation_proof,
    evaluate_list_clearance,
    normalize_route,
    proof_refusal,
)
from openadapt.transducer_fresh_view import ObservedFetch, evaluate_save_evidence
from openadapt.transducer_write_intents import compile_write_obligations

QUEUE = "https://app.test/work/queue"
INSTRUCTION = (
    "Open item ITEM-1042, send packet ITEM-1042 to the reviewer, then clear "
    "ITEM-1042 from the queue."
)
ROWS = ["ITEM-1040", "ITEM-1041", "ITEM-1042", "ITEM-1043"]
AFTER_ROWS = ["ITEM-1040", "ITEM-1041", "ITEM-1043"]


def _view(url: str = QUEUE, ids: list[str] | None = None, present: bool = True) -> dict:
    return {
        "url": url,
        "item_ids": list(ROWS if ids is None else ids),
        "list_present": present,
    }


def _reload(**after: Any) -> dict[str, Any]:
    return {
        "pinned_id": "ITEM-1042",
        "session": "verifier",
        "before": _view(),
        "after": {**_view(ids=AFTER_ROWS), **after},
        "error_banners": 0,
    }


def _proof(effect: str, conf_id: str, commit: int = 1, **reload: Any) -> dict:
    return {
        "effect": effect,
        "commit_index": commit,
        "confirmation": {"text": f"{effect} confirmed", "id": conf_id},
        "reload": {**_reload(), **reload},
    }


GOOD = [_proof("send", "TX-88"), _proof("clear", "CL-12", 2)]


def _fetch(url: str = QUEUE, session: str = "verifier") -> list[ObservedFetch]:
    return [ObservedFetch("GET", url, 200, time.time(), session=session)]


def _judge(
    effects: list[EffectObligation],
    proofs: Any,
    instruction: str = INSTRUCTION,
    observed: list[ObservedFetch] | None = None,
    commits: tuple[int, ...] = (1, 2),
) -> Any:
    """Judge ``proofs`` with the reload observed and commits 1 and 2 recorded."""
    return evaluate_confirmation_proof(
        effects,
        {"confirmation_proof": proofs},
        instruction,
        observed=_fetch() if observed is None else observed,
        commit_indices=commits,
    )


# -- rule 1: the same list, the pinned item gone, the list still there --------


def test_route_normalization_ignores_slash_and_query_order_keeps_fragment() -> None:
    assert normalize_route("HTTPS://App.test/work/queue/?b=2&a=1#top") == (
        "https://app.test/work/queue?a=1&b=2#top"
    )
    assert normalize_route("https://app.test/q/#x", keep_fragment=False) == (
        "https://app.test/q"
    )
    assert normalize_route("") == ""
    assert normalize_route("not a url") == ""


def test_hash_routes_are_different_views() -> None:
    # A single-page app names the view in the fragment: two hash routes on
    # the same path are two lists, so a row missing from the second is not
    # a clearance.
    before = _view(url="https://app.test/#/queue/a")
    after = _view(url="https://app.test/#/queue/b", ids=AFTER_ROWS)
    verdict = evaluate_list_clearance(before, after, ["ITEM-1042"])
    assert not verdict.ok and "different pages" in verdict.reason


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
    before = _view(ids=["ITEM-1042"])
    assert evaluate_list_clearance(before, _view(ids=[]), ["ITEM-1042"]).ok


def test_pinned_row_still_listed_or_never_listed_is_not_a_clearance() -> None:
    still = evaluate_list_clearance(_view(), _view(), ["ITEM-1042"])
    assert not still.ok and "still on the list" in still.reason
    never = evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), ["ITEM-9999"])
    assert not never.ok and "not on the list before" in never.reason
    assert not evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), []).ok


def test_pinned_id_must_match_a_row_exactly() -> None:
    before = _view(ids=["ITEM-10421", "ITEM-1043"])
    after = _view(ids=["ITEM-1043"])
    # ITEM-1042 is a prefix of ITEM-10421, not that row.
    assert not evaluate_list_clearance(before, after, ["ITEM-1042"]).ok
    # Nor is a row whose key merely contains the ID.
    before = _view(ids=["ITEM-1042-B", "ITEM-1043"])
    assert not evaluate_list_clearance(before, after, ["ITEM-1042"]).ok
    # Case and surrounding quotes don't matter.
    assert evaluate_list_clearance(_view(), _view(ids=AFTER_ROWS), ["'item-1042'"]).ok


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
    verdict = _judge(compile_effect_obligations(INSTRUCTION), GOOD)
    assert verdict.ok, verdict.reason
    assert verdict.commits == (1, 2)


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
    verdict = _judge(compile_effect_obligations(INSTRUCTION), proofs)
    assert not verdict.ok
    assert why in verdict.reason


# -- each action, its own target, its own proof --------------------------------


def test_each_action_compiles_with_its_own_targets() -> None:
    effects = compile_effect_obligations("Clear A-1, then clear B-2.")
    assert [(e.effect, e.targets) for e in effects] == [
        ("clear", ("A-1",)),
        ("clear", ("B-2",)),
    ]
    listed = compile_effect_obligations("Clear A-1, B-2 and C-3 from the queue.")
    assert [e.targets for e in listed] == [("A-1", "B-2", "C-3")]
    # The same action on the same item is one obligation.
    assert len(compile_effect_obligations("Clear A-1, then clear A-1.")) == 1


def test_one_proof_cannot_cover_two_actions_of_the_same_kind() -> None:
    text = "Clear A-1, then clear B-2."
    effects = compile_effect_obligations(text)
    rows = ["A-1", "B-2", "C-3"]

    def proof(pinned: str, conf: str) -> dict[str, Any]:
        return {
            **_proof(
                "clear",
                conf,
                pinned_id=pinned,
                before=_view(ids=rows),
                after=_view(ids=[r for r in rows if r != pinned]),
            ),
            "confirmation": {"text": f"Cleared {pinned}", "id": conf},
        }

    only_a = _judge(effects, [proof("A-1", "CL-1")], text)
    assert not only_a.ok and "no confirmation proof for: clear" in only_a.reason
    b_2 = {**proof("B-2", "CL-2"), "commit_index": 2}
    both = _judge(effects, [proof("A-1", "CL-1"), b_2], text)
    assert both.ok, both.reason
    # One click can't be both actions.
    same = _judge(effects, [proof("A-1", "CL-1"), proof("B-2", "CL-2")], text)
    assert not same.ok and "same commit" in same.reason


def test_proof_for_another_item_does_not_cover_the_action() -> None:
    # "Read A-1, then clear B-2": a proof that A-1 left the list says nothing
    # about B-2, though A-1 is named in the instruction.
    text = "Read A-1, then clear B-2."
    effects = compile_effect_obligations(text)
    assert [(e.effect, e.targets) for e in effects] == [("clear", ("B-2",))]
    wrong = _proof(
        "clear",
        "CL-1",
        pinned_id="A-1",
        before=_view(ids=["A-1", "B-2", "C-3"]),
        after=_view(ids=["B-2", "C-3"]),
    )
    assert not _judge(effects, [wrong], text).ok


def test_proof_must_be_observed_and_tied_to_a_recorded_commit() -> None:
    effects = compile_effect_obligations(INSTRUCTION)
    # An unrelated read the runtime saw is not a reload of the list.
    other = _judge(effects, GOOD, observed=_fetch("https://app.test/api/ping"))
    assert not other.ok and "did not observe the reload" in other.reason
    assert not _judge(effects, GOOD, observed=[]).ok
    no_commit = _judge(effects, GOOD, commits=())
    assert not no_commit.ok and "no commit was recorded" in no_commit.reason
    stray = _judge(effects, GOOD, commits=(2,))
    assert not stray.ok and "not tied to a commit" in stray.reason
    # A reload from another session than the one the proof names is not it,
    # and a proof that names no session can't be matched to any.
    assert not _judge(effects, GOOD, observed=_fetch(session="agent")).ok
    unnamed = [{**p, "reload": {**p["reload"], "session": ""}} for p in GOOD]
    assert not _judge(effects, unnamed).ok
    # The fragment never reaches the server: a GET of the page shell can't
    # show which hash-routed list rendered.
    hashed = "https://app.test/#/queue"
    spa = [
        _proof(
            p["effect"],
            p["confirmation"]["id"],
            p["commit_index"],
            before=_view(url=hashed),
            after=_view(url=hashed, ids=AFTER_ROWS),
        )
        for p in GOOD
    ]
    shell = _judge(effects, spa, observed=_fetch("https://app.test/"))
    assert not shell.ok and "fragment" in shell.reason


def test_refusal_reasons_quote_no_url_or_item_id() -> None:
    secret = "https://app.test/partner/login?session=S3CR3T-TOKEN"
    effects = compile_effect_obligations(INSTRUCTION)
    for bad in (
        [_proof("send", "TX-88"), _proof("clear", "CL-12", after=_view(url=secret))],
        [_proof("send", "TX-88"), _proof("clear", "CL-12", pinned_id="ITEM-1043")],
        [_proof("send", "TX-88"), _proof("clear", "CL-12", after=_view())],
    ):
        verdict = _judge(effects, bad)
        assert not verdict.ok
        for leak in ("S3CR3T", "session=", "http", "ITEM-104"):
            assert leak not in verdict.reason
        assert all("ITEM" not in m for m in verdict.missing)
        why = proof_refusal({"confirmation_proof": bad}, INSTRUCTION) or ""
        assert "S3CR3T" not in why and "http" not in why
    assert "http" not in _judge(effects, GOOD).reason


def test_save_evidence_accepts_a_proof_when_no_value_is_written() -> None:
    obligations = compile_write_obligations(INSTRUCTION)
    effects = compile_effect_obligations(INSTRUCTION)
    ok = evaluate_save_evidence(
        obligations,
        {"confirmation_proof": GOOD},
        _fetch(),
        effects=effects,
        instruction=INSTRUCTION,
        commit_indices={1, 2},
    )
    assert ok.ok, ok.reason
    # Without the runtime seeing a reload, the proof alone is not enough.
    assert not evaluate_save_evidence(
        obligations, {"confirmation_proof": GOOD}, [], effects=effects,
        instruction=INSTRUCTION, commit_indices={1, 2},
    ).ok  # fmt: skip
    # Nor is an unrelated read the runtime saw while the check ran.
    assert not evaluate_save_evidence(
        obligations, {"confirmation_proof": GOOD},
        _fetch("https://app.test/api/ping"), effects=effects,
        instruction=INSTRUCTION, commit_indices={1, 2},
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


def test_save_evidence_for_submitting_the_written_form_needs_no_proof() -> None:
    text = "Set the Dose of the record named 'Delta Co' to '5', then submit the form."
    obligations = compile_write_obligations(text)
    effects = compile_effect_obligations(text)
    assert [(e.effect, e.on_form) for e in effects] == [("submit", True)]
    ok = evaluate_save_evidence(
        obligations,
        {"readback_text": "Name: Delta Co\nDose: 5"},
        _fetch(),
        effects=effects,
        instruction=text,
    )
    assert ok.ok, ok.reason


def test_written_values_do_not_prove_a_separate_action() -> None:
    # "Set Priority to 3, then send the packet": the saved priority shows
    # the write, never the send.
    text = (
        "Set the Priority of the record named 'ITEM-1042' to '3', then send "
        "packet ITEM-1042 to the reviewer."
    )
    obligations = compile_write_obligations(text)
    assert any(o.kind == "write" for o in obligations if o.required)
    effects = compile_effect_obligations(text)
    readback = "Name: ITEM-1042\nPriority: 3"
    alone = evaluate_save_evidence(
        obligations, {"readback_text": readback}, _fetch(), effects=effects,
        instruction=text, commit_indices={1},
    )  # fmt: skip
    assert not alone.ok and "no confirmation proof for: send" in alone.reason
    proved = evaluate_save_evidence(
        obligations,
        {"readback_text": readback, "confirmation_proof": [_proof("send", "TX-1")]},
        _fetch(),
        effects=effects,
        instruction=text,
        commit_indices={1},
    )
    assert proved.ok, proved.reason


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
        self.fetches.append(
            ObservedFetch("GET", QUEUE, 200, time.time(), session="verifier")
        )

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


# Two actions, two clicks: each proof names its own commit.
SEND_THEN_CLEAR = [
    {"type": "click", "target_name": "Send", "is_commit": True},
    {"type": "click", "target_name": "Clear", "is_commit": True},
]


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
        _Agent(SEND_THEN_CLEAR),
        config=SupervisorConfig(require_fresh_view_for_saves=fresh_view_rule),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = {"run_id": "r", "task_id": "t", "instruction": INSTRUCTION, "max_steps": 5}
    tr.act(_obs(), task)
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
        _Agent(SEND_THEN_CLEAR), rung2_verifier=check, fetch_observer=observer
    )
    task = {"run_id": "r", "task_id": "d", "instruction": INSTRUCTION, "max_steps": 10}
    for _ in range(3):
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


# -- every path that verifies goes through the same effect check ---------------


def test_done_with_no_commit_is_not_verified_by_a_bare_or_proven_answer() -> None:
    # The agent returns DONE at once: the WAL is empty, so nothing was sent,
    # whatever the check says.
    for answer in ({"verified": True}, {"verified": True, "confirmation_proof": GOOD}):
        observer = _Observer()

        def check(*_args: Any, answer: dict[str, Any] = answer) -> Any:
            observer.see()
            return dict(answer)

        tr = SimplexTransducer(
            _Agent([]), rung2_verifier=check, fetch_observer=observer
        )
        task = {"run_id": "r", "task_id": "e", "instruction": INSTRUCTION}
        tr.act(_obs(), task)
        outcomes = [str(r.outcome) for r in tr.get_state("r", "e").receipts]
        assert "VERIFIED" not in outcomes


def test_done_proof_must_name_the_latest_commit() -> None:
    stale = [{**p, "commit_index": 7} for p in GOOD]
    assert "VERIFIED" not in _run_to_done({"confirmation_proof": stale})


def test_wal_reconciliation_needs_the_proof_too() -> None:
    # With the fresh-view rule off, a check naming the pending commit used to
    # mark it verified before DONE ever reached the proof check.
    for answer, verified in (
        ({"verified": True, "verified_commit_indices": [1, 2]}, False),
        ({"verified": True, "verified_commit_indices": [1, 2], "confirmation_proof": GOOD}, True),
    ):  # fmt: skip
        observer = _Observer()

        def check(*_args: Any, answer: dict[str, Any] = answer) -> Any:
            observer.see()
            return dict(answer)

        tr = SimplexTransducer(
            _Agent([*SEND_THEN_CLEAR, {"type": "click", "target_name": "Send"}]),
            config=SupervisorConfig(require_fresh_view_for_saves=False),
            rung2_verifier=check,
            fetch_observer=observer,
        )
        task = {"run_id": "r", "task_id": "w", "instruction": INSTRUCTION}
        tr.act(_obs(), task)
        tr.act(_obs(), task)
        state = tr.get_state("r", "w")
        state.pending_verification = True
        reconciled = tr._reconcile_pending_commits(state, _obs(), task)
        record = tr.wal.get("r", "w", 1)
        assert (reconciled == [1, 2]) is verified
        assert (record is not None and record.state.name == "VERIFIED") is verified


def _done_with_readback(
    instruction: str, readback: str, answer: dict, *, fresh_view_rule: bool = True
) -> list[str]:
    """Click one commit button, then call DONE on a screen showing
    ``readback`` with a Rung 2 check that answers ``answer``."""
    observer = _Observer()

    def check(*_args: Any) -> Any:
        observer.see()
        return dict(answer)

    tr = SimplexTransducer(
        _Agent([{"type": "click", "target_name": "Send", "is_commit": True}]),
        config=SupervisorConfig(require_fresh_view_for_saves=fresh_view_rule),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = {"run_id": "r", "task_id": "f", "instruction": instruction, "max_steps": 10}
    tr.act(_obs(), task)
    obs = _obs()
    obs["raw_observation"]["readback_text"] = readback
    tr.act(obs, task)
    return [str(r.outcome) for r in tr.get_state("r", "f").receipts]


def test_identity_only_read_back_reaches_the_proof() -> None:
    # The screen shows the item's ID; that is not a reason to stop short of
    # the attached check that carries a valid proof.
    text = "Clear the item 'ITEM-1042' from the queue."
    proof = [_proof("clear", "CL-12")]
    outcomes = _done_with_readback(
        text, "Item ITEM-1042", {"verified": True, "confirmation_proof": proof}
    )
    assert "VERIFIED" in outcomes, outcomes


def test_saved_field_values_do_not_verify_a_separate_send() -> None:
    text = (
        "Set the Priority of the record named 'ITEM-1042' to '3', then send "
        "packet ITEM-1042 to the reviewer."
    )
    readback = "Name: ITEM-1042\nPriority: 3"
    bare = _done_with_readback(
        text, readback, {"verified": True, "readback_text": readback}
    )
    assert "VERIFIED" not in bare, bare
    proved = _done_with_readback(
        text,
        readback,
        {
            "verified": True,
            "readback_text": readback,
            "confirmation_proof": [_proof("send", "TX-1")],
        },
    )
    assert "VERIFIED" in proved, proved


def test_repair_message_and_log_carry_no_url() -> None:
    secret = "https://app.test/partner/login?session=S3CR3T-TOKEN"
    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", "u")
    tr._deliver_intervention(
        state,
        kind="HOLD_DONE_REPAIR",
        hint=f"HOLD_DONE: the check refused: rows vanished at {secret}",
        delta_note=f"opened {secret}",
    )
    note = state.intervention_log[-1]
    assert "S3CR3T" not in note.hint + note.delta_note
    assert "<url>" in note.hint


def test_route_mismatch_frame_does_not_leak_the_url_into_the_repair() -> None:
    secret = "https://app.test/partner/login?session=S3CR3T-TOKEN"
    frame = {
        "status": "sent",
        "confirmation_proof": [
            _proof("send", "TX-88"),
            _proof("clear", "CL-12", after=_view(url=secret, ids=[])),
        ],
    }
    tr = SimplexTransducer(
        _Agent([{"type": "click", "target_name": "Send", "is_commit": True}]),
        fetch_observer=_Observer(),
    )
    task = {"run_id": "r", "task_id": "m", "instruction": INSTRUCTION, "max_steps": 20}
    tr.act(_obs(), task)
    obs = {**_obs(), "verification_frame": frame}
    tr.act(obs, task)
    state = tr.get_state("r", "m")
    assert "VERIFIED" not in [str(r.outcome) for r in state.receipts]
    logged = " ".join(n.hint + n.delta_note for n in state.intervention_log)
    logged += " ".join(str(r.reason) for r in state.receipts)
    assert "S3CR3T" not in logged and "session=" not in logged


def test_submitting_the_written_record_is_shown_by_its_values() -> None:
    text = "File claim CLM-1234 with amount $1,250.00."
    obligations = compile_write_obligations(text, {"claim": "CLM-1234"})
    effects = compile_effect_obligations(text)
    assert [(e.effect, e.targets) for e in effects] == [("submit", ("CLM-1234",))]
    assert effects_to_prove(effects, True, ["CLM-1234", "$1,250.00"]) == []
    # Clearing the written record is not shown by its values.
    clear = compile_effect_obligations(
        "Set Priority of ITEM-1 to 3, then clear ITEM-1."
    )
    assert effects_to_prove(clear, True, ["ITEM-1", "3"]) == clear
    ok = evaluate_save_evidence(
        obligations,
        {"readback_text": "Claim: CLM-1234\nTotal: $1,250.00"},
        _fetch(),
        effects=effects,
        instruction=text,
    )
    assert ok.ok, ok.reason


def test_a_verifier_refusal_quoting_a_url_never_reaches_the_receipt() -> None:
    secret = "https://app.test/partner/login?session=S3CR3T-TOKEN"
    outcomes = _run_to_done({"verified": False, "reason": f"rows vanished at {secret}"})
    assert "VERIFIED" not in outcomes
    observer = _Observer()

    def check(*_args: Any) -> Any:
        observer.see()
        return {"verified": False, "reason": f"rows vanished at {secret}"}

    tr = SimplexTransducer(
        _Agent([{"type": "click", "target_name": "Send", "is_commit": True}]),
        rung2_verifier=check,
        fetch_observer=observer,
    )
    task = {"run_id": "r", "task_id": "q", "instruction": INSTRUCTION, "max_steps": 10}
    tr.act(_obs(), task)
    tr.act(_obs(), task)
    state = tr.get_state("r", "q")
    logged = " ".join(str(r.reason) for r in state.receipts)
    logged += " ".join(n.hint + n.delta_note for n in state.intervention_log)
    assert "S3CR3T" not in logged


# -- round 2: each action its own words, item, commit and evidence --------------


def test_send_and_resend_of_one_packet_are_two_actions() -> None:
    text = (
        "Send packet A-1 to the primary recipient, then resend packet A-1 to the "
        "backup recipient."
    )
    effects = compile_effect_obligations(text)
    assert [(e.effect, e.targets) for e in effects] == [
        ("send", ("A-1",)),
        ("send", ("A-1",)),
    ]
    one = _proof("send", "TX-1", pinned_id="A-1", before=_view(ids=["A-1", "B-2"]),
                 after=_view(ids=["B-2"]))  # fmt: skip
    assert not _judge(effects, [one], text).ok
    two = {**one, "commit_index": 2, "confirmation": {"text": "resent", "id": "TX-2"}}
    assert _judge(effects, [one, two], text).ok


def test_an_action_that_names_no_item_takes_no_proof_for_another() -> None:
    # "Read A-1, then clear the old entry": A-1 leaving the list says nothing
    # about which entry the action meant.
    text = "Read A-1, then clear the old entry."
    effects = compile_effect_obligations(text)
    assert [(e.effect, e.targets) for e in effects] == [("clear", ())]
    proof = _proof("clear", "CL-1", pinned_id="A-1", before=_view(ids=["A-1", "B-2"]),
                   after=_view(ids=["B-2"]))  # fmt: skip
    verdict = _judge(effects, [proof], text)
    assert not verdict.ok and "names no item" in verdict.reason


@pytest.mark.parametrize(
    "tail", ["then send it.", "then approve the record.", "then submit the record."]
)
def test_only_submitting_the_form_is_shown_by_written_values(tail: str) -> None:
    text = f"Set the Priority of the record named 'ITEM-1042' to '3', {tail}"
    effects = compile_effect_obligations(text)
    assert effects and effects_to_prove(effects, True, ["ITEM-1042", "3"]) == effects
    form = compile_effect_obligations("Set Dose to '5', then submit the form.")
    assert effects_to_prove(form, True, ["5"]) == []


MIXED = (
    "Set the Priority of the record named 'ITEM-1042' to '3', then send packet "
    "ITEM-1042 to the reviewer."
)
MIXED_READBACK = "Name: ITEM-1042\nPriority: 3"


def test_mixed_task_needs_both_read_back_and_proof_without_the_fresh_view_rule() -> (
    None
):
    proof = [_proof("send", "TX-1")]
    proof_only = _done_with_readback(
        MIXED, "Open work queue", {"verified": True, "confirmation_proof": proof},
        fresh_view_rule=False,
    )  # fmt: skip
    assert "VERIFIED" not in proof_only, proof_only
    both = _done_with_readback(
        MIXED,
        "Open work queue",
        {
            "verified": True,
            "readback_text": MIXED_READBACK,
            "confirmation_proof": proof,
        },
        fresh_view_rule=False,
    )
    assert "VERIFIED" in both, both


def test_queue_screen_does_not_block_a_mixed_task_check() -> None:
    # After the send the agent is back on the queue, which shows none of the
    # written values; the attached check carries both kinds of evidence.
    answer = {
        "verified": True,
        "readback_text": MIXED_READBACK,
        "confirmation_proof": [_proof("send", "TX-1")],
    }
    outcomes = _done_with_readback(MIXED, "Open work queue", answer)
    assert "VERIFIED" in outcomes, outcomes


@pytest.mark.parametrize(
    "leak",
    [
        "/partner/login?session=S3CR3T-TOKEN",
        "(see https://app.test/a_(b)?session=S3CR3T-TOKEN)",
        "https://app.test/a?x=(S3CR3T-TOKEN)",
    ],
)
def test_relative_and_parenthesized_urls_never_reach_the_agent(leak: str) -> None:
    tr = SimplexTransducer(_Agent([]))
    state = tr.get_state("r", "p")
    tr._deliver_intervention(
        state, kind="HOLD_DONE_REPAIR", hint=f"redirected to {leak}", delta_note=leak
    )
    note = state.intervention_log[-1]
    assert "S3CR3T" not in note.hint + note.delta_note
    # The verifier's own refusal text is never repeated at all.
    outcomes = _run_to_done({"verified": False, "reason": f"redirected to {leak}"})
    assert "VERIFIED" not in outcomes
