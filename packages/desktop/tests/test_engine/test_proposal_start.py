"""Starting a proposal: the last check, and exactly one run.

``_replay_or_run`` is replaced by a recorder, so these tests see precisely
what would reach Flow without running anything.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_flow.voice_intent")

from openadapt_flow.ir import ActionKind, ParamSpec, Step, Workflow  # noqa: E402

from openadapt_desktop import voice_intent_service as module  # noqa: E402
from openadapt_desktop.bundle_keys import load_bundle_key  # noqa: E402
from openadapt_desktop.check_setup import SetupStore  # noqa: E402
from openadapt_desktop.dispatch import EngineDispatcher  # noqa: E402
from tests.test_engine.test_voice_intent_service import Desk  # noqa: E402


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    desk = Desk(tmp_path, monkeypatch)
    desk.runs = []

    def record(self: Any, params: dict, **kwargs: Any) -> dict:
        desk.runs.append(params["_item_inputs"])
        return {"ok": True, "outcome": "VERIFIED", "transaction_outcome": "VERIFIED", "run_id": "r"}

    monkeypatch.setattr(EngineDispatcher, "_replay_or_run", record)
    desk.add(
        "wf-1",
        Step(id="read", intent="View items", action=ActionKind.WAIT),
        specs=[
            ParamSpec(name="region"),
            ParamSpec(name="count", type="number", voice={"minimum": 1, "maximum": 10}),
        ],
        name="look up",
    )
    fix(desk, region="East")
    desk.approve("wf-1")
    yield desk
    desk.db.close()


def fix(desk: Desk, **values: str) -> None:
    store = SetupStore(desk.config.data_dir)
    store.save("wf-1", {**store.load("wf-1"), "fixed_values": values})


def propose(desk: Desk, **request: Any) -> dict:
    answer = desk.ask(
        "invoke_workflow",
        **{"workflow_id": "wf-1", "params": {"count": 3}, "authority": "read_only", **request},
    )
    assert answer["status"] == "ready_for_confirmation", answer
    return next(p for p in desk.waiting() if p["proposal_id"] == answer["proposal_id"])


def start(desk: Desk, proposal: dict, **change: Any) -> dict:
    """What the window sends when the person presses Run."""

    return desk.ask(
        "run_item",
        **{
            "workflow_id": proposal["workflow_id"],
            "proposal_id": proposal["proposal_id"],
            "inputs": {name: str(value) for name, value in proposal["params"].items()},
            **change,
        },
    )


def test_run_uses_the_reviewed_values_once(desk: Desk) -> None:
    proposal = propose(desk)
    assert proposal["params"] == {"region": "East", "count": 3}
    desk.events.clear()
    started = start(desk, proposal)
    assert started["ok"] is True, started
    assert desk.runs == [{"region": "East", "count": "3"}]
    # It is gone from Tasks, the window hears about it, and it can't run twice.
    assert desk.waiting() == []
    assert ("intent_proposals_changed", {"proposal_id": proposal["proposal_id"]}) in desk.events
    again = start(desk, proposal, allow_repeat=True)
    assert again["pre_action_refusal"] is True and "already used" in again["error"]
    assert len(desk.runs) == 1


def test_two_starts_at_once_give_one_run(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = propose(desk)
    service = desk.dispatcher.voice_intents
    both = threading.Barrier(2)
    outcomes: list[str] = []

    def claim() -> None:
        both.wait()
        try:
            service.claim(
                proposal["proposal_id"],
                workflow_id="wf-1",
                values=proposal["params"],
                open_record=None,
            )
            outcomes.append("started")
        except module.IntentRefused:
            outcomes.append("refused")

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(outcomes) == ["refused", "started"]


def test_an_expired_proposal_starts_nothing(desk: Desk) -> None:
    now = [1_000_000.0]
    desk.dispatcher.voice_intents._clock = lambda: now[0]
    proposal = propose(desk)
    now[0] += module.PROPOSAL_TTL_S
    refused = start(desk, proposal)
    assert refused["pre_action_refusal"] is True and "expired" in refused["error"]
    assert desk.runs == []


def _edit_workflow(desk: Desk) -> None:
    path = desk.config.data_dir / "bundles" / "wf-1"
    key = load_bundle_key("wf-1")
    workflow = Workflow.load(path, key=key)
    workflow.steps[0].intent = "Something else"
    workflow.save(path, encrypt=True, key=key)


def _edit_and_approve_again(desk: Desk) -> None:
    from openadapt_flow import qualification

    _edit_workflow(desk)
    path = desk.config.data_dir / "bundles" / "wf-1"
    workflow = Workflow.load(path, key=load_bundle_key("wf-1"))
    desk.approved.add(qualification.workflow_contract_sha256(workflow))


@pytest.mark.parametrize(
    "change",
    [
        _edit_workflow,
        _edit_and_approve_again,
        lambda desk: desk.db.update_bundle("wf-1", status="qualification_pending"),
        lambda desk: fix(desk, region="West"),
    ],
    ids=["edited", "edited_and_approved_again", "approval_ended", "fixed_value_changed"],
)
def test_a_change_after_the_review_needs_a_new_request(desk: Desk, change: Any) -> None:
    proposal = propose(desk)
    change(desk)
    refused = start(desk, proposal)
    assert refused["pre_action_refusal"] is True and "changed after" in refused["error"], refused
    assert desk.runs == [] and desk.waiting() == []


def test_what_it_may_do_is_checked_again(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = propose(desk)
    monkeypatch.setattr(module.VoiceIntentService, "_needed_now", lambda *a: "commit_final")
    assert "changed after" in start(desk, proposal)["error"]
    assert desk.runs == []


@pytest.mark.parametrize(
    "inputs", [{"count": "4"}, {"count": "3", "region": "West"}], ids=["variable", "fixed"]
)
def test_values_other_than_the_reviewed_ones_start_nothing(desk: Desk, inputs: dict) -> None:
    assert "changed after" in start(desk, propose(desk), inputs=inputs)["error"]
    assert desk.runs == []


def test_a_number_the_window_rounded_is_a_different_value() -> None:
    def same(one: Any, other: Any) -> bool:
        return module._same_value(one, other, "number")

    assert same(3, "3") and same(3.0, "3")
    assert not same(12345678901234567890, "12345678901234567000")
    assert not same("007", "7") and not same(3, "x")


@pytest.mark.parametrize("kind", ["string", "enum", "date", "boolean", "entity_ref", None])
def test_only_a_number_field_compares_as_a_number(kind: str | None) -> None:
    assert module._same_value(7, "007", "number")
    assert not module._same_value(7, "007", kind) and not module._same_value("007", 7, kind)
    assert module._same_value(7, "7", kind)


def test_a_number_is_not_a_fixed_text_code_when_proposed(desk: Desk) -> None:
    fix(desk, region="007")
    refused = desk.ask(
        "invoke_workflow",
        workflow_id="wf-1",
        params={"count": 3, "region": 7},
        authority="read_only",
    )
    assert refused["status"] == "refused" and "one fixed value for region" in refused["error"]
    assert "007" not in json.dumps(refused) and desk.waiting() == []
    assert propose(desk, params={"count": 3, "region": "007"})["params"]["region"] == "007"


@pytest.mark.parametrize("fixed", [True, False], ids=["fixed", "open"])
def test_a_number_is_not_a_reviewed_text_code_at_the_start(desk: Desk, fixed: bool) -> None:
    fix(desk, **({"region": "007"} if fixed else {}))
    proposal = propose(desk, params={"count": 3, "region": "007"})
    refused = start(desk, proposal, inputs={"count": "3", "region": 7})
    assert refused["pre_action_refusal"] is True and "changed after" in refused["error"], refused
    assert desk.runs == []


def test_a_number_given_for_a_text_field_is_reviewed_and_run_as_text(desk: Desk) -> None:
    fix(desk)
    proposal = propose(desk, params={"count": 3, "region": 7.0})
    # The window would show the number 7.0 as 7.
    assert proposal["params"] == {"region": "7.0", "count": 3}
    assert start(desk, proposal)["ok"] is True
    assert desk.runs == [{"region": "7.0", "count": "3"}]


def test_the_person_confirms_the_record_that_is_open(desk: Desk) -> None:
    proposal = propose(desk, surface_context={"record_text": "Order 1042"})
    for typed, words in ((None, "Type the name"), ("  ", "Type the name"), ("Order 7", "isn't")):
        refused = start(desk, proposal, open_record=typed)
        assert refused["proposal_open"] is True and words in refused["error"], refused
        # Nothing ran, and the person can still open the right record.
        assert desk.runs == [] and len(desk.waiting()) == 1
    assert start(desk, proposal, open_record=" order  1042 ")["ok"] is True
    assert len(desk.runs) == 1 and desk.waiting() == []


def test_two_records_can_be_told_apart(desk: Desk) -> None:
    first, second = (
        propose(desk, surface_context={"record_text": text}) for text in ("Order 1", "Order 2")
    )
    assert first["params"] == second["params"]
    assert first["record_sha256"] != second["record_sha256"]


def test_a_workflow_that_only_reads_can_be_proposed_again(desk: Desk) -> None:
    for _ in range(2):
        assert start(desk, propose(desk))["ok"] is True
    assert len(desk.runs) == 2


def test_a_refusal_before_the_last_check_keeps_the_proposal(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As for a workflow that saves: an item that is done is never entered again.
    monkeypatch.setattr(module.VoiceIntentService, "only_reads", lambda *args: False)
    assert start(desk, propose(desk))["ok"] is True
    repeat = propose(desk)
    assert "already done" in start(desk, repeat)["error"]
    assert [item["proposal_id"] for item in desk.waiting()] == [repeat["proposal_id"]]


def test_a_failed_check_never_logs_a_value(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    from loguru import logger

    proposal = propose(desk)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("value-that-must-not-leak")

    monkeypatch.setattr(module.VoiceIntentService, "_recheck", broken)
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")
    try:
        refused = start(desk, proposal)
    finally:
        logger.remove(sink)
    assert refused["pre_action_refusal"] is True and desk.runs == []
    assert "RuntimeError" in "".join(logged)
    assert "must-not-leak" not in json.dumps([logged, refused])
