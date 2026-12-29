"""Requests from the person's agent: a proposal, a question or a refusal.

A real certification needs a signed test campaign, so ``Desk.approve`` stands
in for one: it locks the workflow and makes Flow's certification check accept
exactly those contents. Any other contents get Flow's real check, which is
what refuses the unapproved and edited workflows here.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

voice_intent = pytest.importorskip("openadapt_flow.voice_intent")

from openadapt_flow import qualification as flow_qualification  # noqa: E402
from openadapt_flow.ir import ActionKind, Anchor, ParamSpec, Step, Workflow  # noqa: E402

from openadapt_desktop import agent_mcp  # noqa: E402
from openadapt_desktop.bundle_keys import generate_bundle_key  # noqa: E402
from openadapt_desktop.config import EngineConfig  # noqa: E402
from openadapt_desktop.db import IndexDB  # noqa: E402
from openadapt_desktop.dispatch import EngineDispatcher, EngineServices  # noqa: E402
from openadapt_desktop.qualification import initialize_qualification  # noqa: E402
from openadapt_desktop.socket_server import _SOCKET_COMMANDS, DesktopSocketServer  # noqa: E402

RECORD = {"record_text": "Order 1042"}
COUNT = ParamSpec(name="count", type="number", voice={"minimum": 1, "maximum": 10})


def _click(label: str) -> Step:
    return Step(
        id="save",
        intent=f"Click {label}",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/a.png", region=(0, 0, 9, 9), click_point=(4, 4), ocr_text=label
        ),
    )


class Desk:
    """A real dispatcher and database holding a few recorded workflows."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.approved: set[str] = set()
        real = flow_qualification.current_certification_matches

        def matches(workflow: Workflow, *, policy: Any) -> bool:
            contract = flow_qualification.workflow_contract_sha256(workflow)
            return contract in self.approved or real(workflow, policy=policy)

        monkeypatch.setattr(flow_qualification, "current_certification_matches", matches)
        monkeypatch.setattr(voice_intent, "current_certification_matches", matches)
        self.config = EngineConfig(data_dir=root / ".openadapt", log_level="WARNING")
        self.db = IndexDB(root / "index.db")
        self.db.initialize()
        self.events: list[tuple[str, dict]] = []
        self.dispatcher = EngineDispatcher(
            self.config,
            services=EngineServices(self.config, db=self.db),
            emit=lambda event, data: self.events.append((event, data)),
        )

    def add(self, workflow_id: str, *steps: Step, specs: list[ParamSpec], name: str) -> Path:
        path = self.config.data_dir / "bundles" / workflow_id
        Workflow(
            name=name, steps=list(steps), param_specs={spec.name: spec for spec in specs}
        ).save(path)
        initialize_qualification(
            path,
            workflow_id=workflow_id,
            target_kind="web",
            application="Sample app",
            application_version="1.0",
            environment_label="local-test",
        )
        self.db.insert_bundle(workflow_id, str(path))
        self.db.update_bundle(workflow_id, workflow_name=name)
        return path

    def lock(self, workflow_id: str) -> Workflow:
        """Encrypt a workflow and mark it certified, without any approval."""

        path = self.config.data_dir / "bundles" / workflow_id
        key = generate_bundle_key(workflow_id)
        Workflow.load(path).save(path, encrypt=True, key=key)
        self.db.update_bundle(workflow_id, status="certified")
        return Workflow.load(path, key=key)

    def approve(self, workflow_id: str) -> str:
        self.approved.add(flow_qualification.workflow_contract_sha256(self.lock(workflow_id)))
        return workflow_id

    def ask(self, cmd: str, **params: Any) -> dict:
        return self.dispatcher.dispatch(cmd, params)

    def waiting(self) -> list[dict]:
        return self.ask("list_intent_proposals")["proposals"]


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    desk = Desk(tmp_path, monkeypatch)
    yield desk
    desk.db.close()


@pytest.fixture
def report(desk: Desk) -> str:
    """An approved workflow that only reads."""

    desk.add(
        "wf-report",
        Step(id="read", intent="View reports", action=ActionKind.WAIT),
        specs=[COUNT],
        name="show reports",
    )
    return desk.approve("wf-report")


@pytest.fixture
def saving(desk: Desk) -> Desk:
    """One workflow that saves a draft and one that makes the final save."""

    desk.add(
        "wf-draft",
        _click("Keep draft"),
        specs=[
            ParamSpec(
                name="priority",
                type="enum",
                choices=["routine", "urgent"],
                voice={"stop_at": "keep draft"},
            )
        ],
        name="draft request",
    )
    desk.add("wf-final", _click("Save"), specs=[ParamSpec(name="note")], name="update note")
    desk.approve("wf-draft")
    desk.approve("wf-final")
    return desk


@pytest.fixture(autouse=True)
def nothing_ever_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def ran(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a proposal must never start a run or approve a save")

    for name in ("_replay_or_run", "run_item", "answer_item_approval"):
        monkeypatch.setattr(EngineDispatcher, name, ran)


# ------------------------------------------------------------ structured intent


def test_a_structured_request_becomes_a_waiting_proposal(desk: Desk, report: str) -> None:
    answer = desk.ask(
        "invoke_workflow",
        schema="openadapt.intent/v1",
        workflow_id=report,
        params={"count": 3},
        authority="read_only",
        surface_context=RECORD,
    )
    assert answer["status"] == "ready_for_confirmation" and answer["ok"] is True
    assert answer["authority"] == "read_only" and answer["requires_human_click"] is True
    assert "Nothing has run" in answer["summary"]

    (waiting,) = desk.waiting()
    assert waiting["params"] == {"count": 3} and waiting["saves"] is False
    # The record's text is hashed, never kept.
    assert len(waiting["record_sha256"]) == 64 and "1042" not in json.dumps([answer, waiting])
    assert waiting["proposal_id"] == answer["proposal_id"] and waiting["requested_by"] == "person"
    assert ("intent_proposals_changed", {"proposal_id": answer["proposal_id"]}) in desk.events

    gone = desk.ask("dismiss_intent_proposal", proposal_id=answer["proposal_id"])
    assert gone == {"ok": True, "proposals": []}
    assert desk.ask("dismiss_intent_proposal", proposal_id=answer["proposal_id"])["ok"] is False


@pytest.mark.parametrize(
    ("params", "status", "words"),
    [
        ({}, "clarify", "What should I use for count?"),
        ({"count": 50}, "clarify", "from 1 to 10"),
        ({"count": "several"}, "clarify", "Which number"),
        ({"count": "nan"}, "clarify", "Which number"),
        ({"count": 3, "extra": "x"}, "refused", "no input named"),
        ({"extra": "x"}, "refused", "no input named"),
        ({"count": None}, "refused", "text or number"),
        ({"count": {"a": 1}}, "refused", "text or number"),
        ([1], "refused", "named values"),
    ],
)
def test_values_must_match_the_declared_inputs(
    desk: Desk, report: str, params: Any, status: str, words: str
) -> None:
    answer = desk.ask("invoke_workflow", workflow_id=report, params=params, authority="read_only")
    assert answer["status"] == status and words in answer["summary"], answer
    assert answer["proposal_id"] is None and desk.waiting() == []


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"workflow_id": "nope"}, "no workflow with that id"),
        ({"workflow_id": None}, "no workflow with that id"),
        ({"workflow_id": ["wf"]}, "no workflow with that id"),
        ({"schema": "openadapt.intent/v9"}, "openadapt.intent/v1"),
        ({"authority": "admin"}, "authority must be"),
        ({"authority": ["read_only"]}, "authority must be"),
        ({"authority": None}, "Say what the request may do"),
        ({"approved": True}, "Unknown field"),
        ({"surface_context": {"window": "x"}}, "surface_context can hold only"),
        ({"surface_context": {"record_sha256": "A" * 64}}, "64 lowercase hex"),
        ({"surface_context": {"record_text": "a", "record_sha256": "a" * 64}}, "not both"),
    ],
)
def test_a_malformed_request_is_refused(desk: Desk, report: str, change: dict, words: str) -> None:
    request = {"workflow_id": report, "params": {"count": 3}, "authority": "read_only", **change}
    answer = desk.ask("invoke_workflow", **request)
    assert answer["status"] == "refused" and answer["ok"] is False
    assert words in answer["error"], answer
    assert desk.waiting() == []


def test_a_request_never_gets_more_authority_than_it_asked_for(saving: Desk) -> None:
    def ask(workflow_id: str, authority: str, **params: Any) -> dict:
        return saving.ask(
            "invoke_workflow", workflow_id=workflow_id, params=params, authority=authority
        )

    for workflow_id, authority, params in (
        ("wf-draft", "read_only", {"priority": "urgent"}),
        ("wf-final", "read_only", {"note": "x"}),
        ("wf-final", "stage_draft", {"note": "x"}),
    ):
        answer = ask(workflow_id, authority, **params)
        assert answer["status"] == "refused" and "allows only" in answer["error"], answer
    assert saving.waiting() == []

    draft = ask("wf-draft", "stage_draft", priority="urgent")
    assert draft["status"] == "ready_for_confirmation"
    assert draft["authority"] == "stage_draft" and saving.waiting()[0]["saves"] is True
    # Asking for more than the workflow does doesn't raise what it may do.
    assert ask("wf-draft", "commit_final", priority="urgent")["authority"] == "stage_draft"

    final = ask("wf-final", "commit_final", note="x")
    assert final["authority"] == "commit_final" and final["requires_human_click"] is True
    assert ask("wf-draft", "stage_draft", priority="rush")["status"] == "clarify"


def test_without_the_voice_module_a_save_counts_as_final(
    saving: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_desktop import voice_intent_service as module

    def unavailable(name: str) -> None:
        raise module.FlowFeatureUnavailable("Update OpenAdapt Desktop")

    monkeypatch.setattr(module, "flow_feature", unavailable)
    request = {"workflow_id": "wf-draft", "params": {"priority": "urgent"}}
    assert saving.ask("invoke_workflow", **request, authority="stage_draft")["status"] == "refused"
    spoken = saving.ask("propose_voice_command", transcript="run draft request priority urgent")
    assert spoken["status"] == "refused" and "Update OpenAdapt Desktop" in spoken["error"]


def test_an_unapproved_workflow_is_refused(desk: Desk, report: str) -> None:
    desk.add(
        "wf-new",
        Step(id="read", intent="View orders", action=ActionKind.WAIT),
        specs=[],
        name="show orders",
    )
    request = {"workflow_id": "wf-new", "params": {}, "authority": "commit_final"}
    assert "hasn't approved" in desk.ask("invoke_workflow", **request)["error"]
    # A status word in the database is not an approval. Flow checks the workflow.
    desk.lock("wf-new")
    assert "hasn't approved" in desk.ask("invoke_workflow", **request)["error"]
    # Approved but never locked can't run, so it can't be proposed.
    path = desk.add(
        "wf-open",
        Step(id="read", intent="View notes", action=ActionKind.WAIT),
        specs=[],
        name="show notes",
    )
    desk.approved.add(flow_qualification.workflow_contract_sha256(Workflow.load(path)))
    desk.db.update_bundle("wf-open", status="certified")
    request["workflow_id"] = "wf-open"
    assert "hasn't approved" in desk.ask("invoke_workflow", **request)["error"]

    spoken = desk.ask("propose_voice_command", transcript="run show orders", surface_context=RECORD)
    assert spoken["status"] == "clarify" and desk.waiting() == []


def test_an_edit_after_approval_ends_it(desk: Desk, report: str) -> None:
    from openadapt_desktop.bundle_keys import load_bundle_key

    path = desk.config.data_dir / "bundles" / report
    key = load_bundle_key(report)
    workflow = Workflow.load(path, key=key)
    workflow.steps[0].intent = "Something else"
    workflow.save(path, encrypt=True, key=key)
    answer = desk.ask(
        "invoke_workflow", workflow_id=report, params={"count": 3}, authority="read_only"
    )
    assert "hasn't approved" in answer["error"]


def test_a_protected_or_trusted_input_never_comes_from_a_request(desk: Desk) -> None:
    path = desk.add(
        "wf-in",
        Step(id="read", intent="View", action=ActionKind.WAIT),
        specs=[ParamSpec(name="invoice", intake_field="invoice"), ParamSpec(name="pin")],
        name="look up",
    )
    workflow = Workflow.load(path)
    workflow.secret_params = ["pin"]
    workflow.save(path)
    desk.approve("wf-in")
    for params, words in (({"invoice": "7"}, "trusted source"), ({"pin": "1"}, "protected input")):
        answer = desk.ask(
            "invoke_workflow", workflow_id="wf-in", params=params, authority="read_only"
        )
        assert answer["status"] == "refused" and words in answer["error"], answer


# ------------------------------------------------------------------ raw speech


def say(desk: Desk, transcript: Any, **params: Any) -> dict:
    return desk.ask(
        "propose_voice_command",
        **{"transcript": transcript, "surface_context": RECORD, **params},
    )


def test_speech_becomes_the_same_kind_of_proposal(desk: Desk, report: str) -> None:
    answer = say(desk, "Show reports count three.")
    assert answer["status"] == "ready_for_confirmation", answer
    assert answer["workflow_id"] == report and answer["requires_human_click"] is True
    (waiting,) = desk.waiting()
    assert waiting["params"] == {"count": 3} and waiting["source"] == "voice"


def test_spoken_saves_wait_for_a_person_and_need_authority(saving: Desk) -> None:
    words = "run draft request priority urgent"
    # Without authority a spoken command may only read.
    assert say(saving, words)["status"] == "refused"
    answer = say(saving, words, authority="stage_draft")
    assert answer["status"] == "ready_for_confirmation", answer
    assert answer["authority"] == "stage_draft" and saving.waiting()[0]["saves"] is True
    assert [item["proposal_id"] for item in saving.waiting()] == [answer["proposal_id"]]


@pytest.mark.parametrize(
    "words",
    [
        "don't show reports count three",
        "show reports count three, no stop",
        "never show reports count three",
        "cancel show reports count three",
    ],
)
def test_a_negated_command_proposes_nothing(desk: Desk, report: str, words: str) -> None:
    answer = say(desk, words)
    assert answer["status"] == "refused" and "proposed nothing" in answer["error"]
    assert desk.waiting() == []


@pytest.mark.parametrize(
    "words",
    [
        "send the invoices",
        "show reports",
        "show reports count fifty",
        "show reports count three and email them",
        "show reports count three?",
        "sign show reports count three",
        "",
        "   ",
        "show " * 200,
    ],
)
def test_unknown_or_extra_words_get_a_question(desk: Desk, report: str, words: str) -> None:
    answer = say(desk, words)
    assert answer["status"] == "clarify" and answer["question"].endswith("?"), answer
    assert answer["proposal_id"] is None and desk.waiting() == []


def test_two_matching_workflows_get_a_question(desk: Desk, report: str) -> None:
    desk.add(
        "wf-twin",
        Step(id="other", intent="View other reports", action=ActionKind.WAIT),
        specs=[COUNT],
        name="show reports",
    )
    desk.approve("wf-twin")
    answer = say(desk, "show reports count three")
    assert answer["status"] == "clarify" and "Which of the matching" in answer["question"]


def test_an_older_version_of_the_same_recording_is_not_a_second_match(desk: Desk) -> None:
    desk.db.insert_capture("cap-1", str(desk.config.data_dir / "cap-1"), "2026-01-01T00:00:00Z")
    desk.add(
        "wf-a", Step(id="read", intent="View", action=ActionKind.WAIT), specs=[COUNT], name="look"
    )
    desk.db.update_bundle("wf-a", capture_id="cap-1")
    first = desk.approve("wf-a")
    newer = desk.ask("version_qualification_workflow", workflow_id=first)["workflow_id"]
    assert say(desk, "look count two")["workflow_id"] == newer


def test_speech_needs_the_open_record(desk: Desk, report: str) -> None:
    for context in (None, {}, {"record_text": "  "}):
        answer = say(desk, "show reports count three", surface_context=context)
        assert answer["status"] == "clarify" and "intended record" in answer["question"]


def test_no_approved_workflow_is_a_refusal(desk: Desk) -> None:
    assert "No approved workflow" in say(desk, "show reports count three")["error"]


def test_the_spoken_words_are_never_kept_or_logged(
    desk: Desk, report: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loguru import logger

    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")
    try:
        say(desk, "show reports count three")
        unclear = say(desk, "zebra umbrella")

        def broken(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("zebra umbrella")

        monkeypatch.setattr(voice_intent, "parse_voice_intent", broken)
        failed = say(desk, "zebra umbrella")
    finally:
        logger.remove(sink)
    assert failed["status"] == "refused" and "RuntimeError" in "".join(logged)
    kept = json.dumps([unclear, failed, desk.waiting(), desk.events, logged])
    assert "zebra" not in kept and "Order 1042" not in kept


def test_proposals_expire_and_the_list_is_bounded(desk: Desk, report: str) -> None:
    from openadapt_desktop import voice_intent_service as module

    now = [1_000_000.0]
    desk.dispatcher.voice_intents._clock = lambda: now[0]
    for _ in range(module.MAX_PROPOSALS + 3):
        say(desk, "show reports count three")
    assert len(desk.waiting()) == module.MAX_PROPOSALS
    now[0] += module.PROPOSAL_TTL_S + 1
    assert desk.waiting() == []


# ----------------------------------------------------------------- fixed values


@pytest.fixture
def fixed(desk: Desk) -> str:
    """An approved workflow whose region Check it keeps the same on every item."""

    from openadapt_desktop.check_setup import SetupStore

    desk.add(
        "wf-fixed",
        Step(id="read", intent="View items", action=ActionKind.WAIT),
        specs=[ParamSpec(name="region"), ParamSpec(name="item")],
        name="look up item",
    )
    store = SetupStore(desk.config.data_dir)
    setup = store.load("wf-fixed")
    setup["fixed_values"] = {"region": "Region-Secret-East"}
    store.save("wf-fixed", setup)
    return desk.approve("wf-fixed")


def test_a_different_fixed_value_is_refused_without_saying_the_saved_one(
    desk: Desk, fixed: str
) -> None:
    def ask(**params: Any) -> dict:
        return desk.ask("invoke_workflow", workflow_id=fixed, params=params, authority="read_only")

    refused = ask(item="report", region="West")
    assert refused["status"] == "refused" and "one fixed value for region" in refused["error"]
    assert "Secret-East" not in json.dumps(refused) and desk.waiting() == []

    # Leaving it out, or giving the same value, shows the saved value for review.
    for params in ({"item": "report"}, {"item": "report", "region": "Region-Secret-East"}):
        answer = ask(**params)
        assert answer["status"] == "ready_for_confirmation"
        assert desk.waiting()[0]["params"] == {"item": "report", "region": "Region-Secret-East"}


# ------------------------------------------------------------- socket and MCP


REPLY_FIELDS = {
    "ok",
    "status",
    "proposal_id",
    "workflow_id",
    "authority",
    "requires_human_click",
    "expires_at",
    "summary",
}


def test_no_value_goes_back_to_the_agent(desk: Desk, fixed: str, running: str) -> None:
    request = {
        "workflow_id": fixed,
        "params": {"item": "Item-Secret-77"},
        "authority": "read_only",
        "surface_context": RECORD,
    }
    raw = agent_mcp.call_desktop("invoke_workflow", request)
    replied = agent_mcp.handle("invoke_workflow", request)
    for answer in (raw, replied):
        assert set(answer) == REPLY_FIELDS and answer["status"] == "ready_for_confirmation"
        assert "Secret" not in json.dumps(answer)
    # The person still sees every value that will be used.
    assert desk.waiting()[0]["params"] == {
        "item": "Item-Secret-77",
        "region": "Region-Secret-East",
    }


@pytest.mark.parametrize("status", ["ready_for_confirmation", "something_new"])
@pytest.mark.parametrize("command", ["invoke_workflow", "propose_voice_command"])
def test_an_older_desktop_reply_never_passes_on_a_value(
    monkeypatch: pytest.MonkeyPatch, command: str, status: str
) -> None:
    """An earlier engine put every value in ``summary`` as well."""

    older = {
        "ok": True,
        "status": status,
        "proposal_id": "proposal-1",
        "workflow_id": "wf-1",
        "workflow_name": "look up item",
        "authority": "read_only",
        "requires_human_click": True,
        "expires_at": "2026-12-29T12:00:00+00:00",
        "params": {"item": "Item-Secret-77", "region": "Region-Secret-East"},
        "summary": "look up item (item: Item-Secret-77, region: Region-Secret-East). "
        "This workflow only reads. Nothing has run.",
    }
    monkeypatch.setattr(agent_mcp, "call_desktop", lambda *args: older)
    reply = agent_mcp.handle(command, {})
    assert "Item-Secret-77" not in json.dumps(reply)
    assert "Region-Secret-East" not in json.dumps(reply)
    assert set(reply) == REPLY_FIELDS and "Nothing has run." in reply["summary"]
    if status == "ready_for_confirmation":
        assert "only reads" in reply["summary"] and reply["proposal_id"] == "proposal-1"


def test_a_refusal_or_question_still_reaches_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    for status, name in (("refused", "error"), ("clarify", "question")):
        answer = {"ok": status != "refused", "status": status, name: "Why.", "summary": "Raw."}
        monkeypatch.setattr(agent_mcp, "call_desktop", lambda *args, answer=answer: answer)
        reply = agent_mcp.handle("invoke_workflow", {})
        assert reply[name] == "Why." and "Raw." not in json.dumps(reply)


@pytest.fixture
def running(desk: Desk, report: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    discovery = tmp_path / "desktop_ipc.json"
    server = DesktopSocketServer(
        desk.config,
        discovery_path=discovery,
        dispatcher=desk.dispatcher,
        dispatch_lock=threading.RLock(),
    )
    server.start()
    monkeypatch.setenv(agent_mcp.DISCOVERY_ENV, str(discovery))
    yield report
    server.stop()


def test_the_agent_proposes_through_the_running_desktop(desk: Desk, running: str) -> None:
    listed = agent_mcp.handle("list_workflows", {})
    assert {"workflow_id": running, "name": "show reports", "status": "ready"} in listed

    named = agent_mcp.handle(
        "invoke_workflow",
        {
            "workflow_id": running,
            "params": {"count": 2},
            "authority": "read_only",
            # A caller can't pass itself off as the person at the window.
            "requested_by": "person",
        },
    )
    spoken = agent_mcp.handle(
        "propose_voice_command",
        {"transcript": "show reports count four", "surface_context": RECORD},
    )
    assert named["status"] == spoken["status"] == "ready_for_confirmation"
    assert [item["requested_by"] for item in desk.waiting()] == ["agent", "agent"]


def test_the_socket_can_only_propose() -> None:
    assert {"invoke_workflow", "propose_voice_command"} <= _SOCKET_COMMANDS
    for command in (
        "list_intent_proposals",
        "dismiss_intent_proposal",
        "propose_workflow_cleanup",
        "apply_workflow_patch",
        "run_item",
        "run_workflow",
        "answer_item_approval",
    ):
        assert command not in _SOCKET_COMMANDS
    assert "never say it ran" in " ".join(agent_mcp.INSTRUCTIONS.split())
