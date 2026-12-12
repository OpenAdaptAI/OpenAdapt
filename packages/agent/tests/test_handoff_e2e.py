"""End to end: a program run hands its receipt to another agent over MCP and A2A.

The run goes through the governed runner with Flow's ``openadapt-flow run``
process stubbed (as everywhere in this suite), and then Flow's real receipt
writer (``write_receipt_record``) signs the run's report.json with a
throwaway key, exactly as Flow's run hook does after every run. The A2A side
uses the official ``a2a-sdk`` client against our server over real HTTP on
127.0.0.1.

Covered: a real run's receipt in the A2A artifact and the MCP tool result;
verification of a good, a tampered, an unknown-signer and a swapped-payload
handoff; the A2A and MCP gates refusing the same things; no browser Origin
or foreign Host; the extensions header echo; a follow-up message that
can't approve a run waiting for a person; and the signed Agent Card.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import socket
import threading
import time
import uuid
from pathlib import Path

import pytest
from conftest import FlowCliStub

pytest.importorskip("a2a.server.routes")
pytest.importorskip("uvicorn")
pytest.importorskip("cryptography")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402

import openadapt_agent.runner as runner_mod  # noqa: E402
from openadapt_flow import handoff as h  # noqa: E402
from openadapt_flow.agent import a2a_server  # noqa: E402
from openadapt_flow.agent.bridge import AgentBridge  # noqa: E402
from openadapt_flow.agent.handoff_tools import HandoffTools  # noqa: E402
from openadapt_flow.agent.mcp import build_server  # noqa: E402
from openadapt_flow.agent.runner import RunnerConfig  # noqa: E402
from openadapt_flow.receipt_record import readback_block, write_receipt_record  # noqa: E402
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

WRITE_REPORT_RESULTS = [
    {"step_id": "s1", "intent": "Open the patient chart", "ok": True},
    {
        "step_id": "s2",
        "intent": "Type the triage note",
        "ok": True,
        "effect_verified": True,
        "postconditions_ok": True,
        # A write is confirmed only with a declared effect contract and its
        # evidence (as in Flow's tests/test_handoff.py); without them the
        # receipt says UNKNOWN (effect_not_declared).
        "effect_contract_hashes": ["sha256:" + "a" * 64],
        "effect_evidence": [
            {
                "effect_contract_hash": "sha256:" + "a" * 64,
                "substrate": "api",
                "initial_verdict": "confirmed",
                "final_verdict": "confirmed",
                "observed_effect": "present",
                "verification_tier": 1,
            }
        ],
    },
]
# The replayer writes a run's readback block into its report; a stubbed
# report with a write carries it too, or its receipt can't say VERIFIED (#2855).
WRITE_REPORT_READBACK = readback_block({"results": WRITE_REPORT_RESULTS})


class ReceiptWritingStub(FlowCliStub):
    """`openadapt-flow run`, stubbed; then Flow's real receipt writer runs."""

    def __init__(self, signer, **kwargs):
        super().__init__(**kwargs)
        self.signer = signer

    def __call__(self, cmd, *args, **kwargs):
        done = super().__call__(cmd, *args, **kwargs)
        run_dir = Path(cmd[cmd.index("--run-dir") + 1])
        if (run_dir / "report.json").is_file():
            write_receipt_record(run_dir, signer=self.signer, flow_version="3.4.0")
        return done


def _registry(*signers):
    return r.parse_registry(
        {
            "schema": r.REGISTRY_SCHEMA,
            "keys": [{**s.registry_entry(), "role": "this_computer"} for s in signers],
        }
    )


@pytest.fixture()
def signer():
    return SoftwareSigner(Ed25519PrivateKey.generate(), "generated")


@pytest.fixture()
def bridge(monkeypatch, bundles_root, runner_config, success_report, signer):
    report = dict(
        success_report,
        results=WRITE_REPORT_RESULTS,
        readback=WRITE_REPORT_READBACK,
        started_at="2026-11-21T01:02:03Z",
        # No change ledger means unknown write coverage: the receipt says UNKNOWN.
        change_ledger=[],
    )
    monkeypatch.setattr(
        runner_mod, "_run_flow_process", ReceiptWritingStub(signer, exit_code=0, report=report)
    )
    bridge = AgentBridge(bundles_root, runner_config, allow_run=True, mode="production")
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)
    return bridge


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture()
def a2a_url(bridge):
    with _serve_a2a(bridge) as url:
        yield url


@contextlib.contextmanager
def _serve_a2a(bridge):
    """Serve ``bridge`` over A2A on a free local port; yield its base URL."""
    config = a2a_server.A2AConfig(port=_free_port())
    server = uvicorn.Server(
        uvicorn.Config(
            a2a_server.build_app(bridge, config),
            host=config.host,
            port=config.port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("the A2A server did not start")
        time.sleep(0.05)
    try:
        yield config.base_url
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _message(data, *, task_id=None, context_id=None):
    from a2a.helpers.proto_helpers import new_data_part
    from a2a.types import Message, Role

    message = Message(
        role=Role.ROLE_USER, message_id=str(uuid.uuid4()), parts=[new_data_part(data)]
    )
    if task_id:
        message.task_id = task_id
    if context_id:
        message.context_id = context_id
    return message


async def _send(url, data, **ids):
    """Send one message with the official SDK client; return the final task."""
    from a2a.client import ClientConfig, create_client
    from a2a.types import SendMessageRequest

    client = await create_client(url, client_config=ClientConfig(streaming=False))
    try:
        task = None
        async for event in client.send_message(SendMessageRequest(message=_message(data, **ids))):
            if event.HasField("task"):
                task = event.task
        assert task is not None
        return task
    finally:
        await client.close()


def _handoff_from(task):
    from google.protobuf.json_format import MessageToDict

    for artifact in task.artifacts:
        for part in artifact.parts:
            if part.HasField("raw") and part.media_type == h.MEDIA_TYPE:
                assert h.EXTENSION_URI in artifact.extensions
                return json.loads(part.raw.decode("utf-8"))
    raise AssertionError(f"no handoff part in {MessageToDict(task)}")


def _result_from(task):
    from google.protobuf.json_format import MessageToDict

    for artifact in task.artifacts:
        for part in artifact.parts:
            if part.HasField("data"):
                return MessageToDict(part.data)
    raise AssertionError("no data part")


def _verdict_from(task):
    return _result_from(task)


def _tampered(doc):
    bad = json.loads(json.dumps(doc))
    statement = json.loads(base64.b64decode(bad["receipt"]["payload"]))
    statement["predicate"]["model_calls"] = 9
    bad["receipt"]["payload"] = base64.b64encode(r.canonical_json(statement).encode()).decode()
    return bad


def test_a2a_agent_card_declares_skills_interfaces_and_the_extension(a2a_url, bridge):
    card = httpx.get(a2a_url + "/.well-known/agent-card.json").json()
    assert card["name"] == "OpenAdapt"
    skills = {s["id"] for s in card["skills"]}
    assert "verify_handoff" in skills and next(iter(bridge.catalog)) in skills
    bindings = {(i["protocolBinding"], i["protocolVersion"]) for i in card["supportedInterfaces"]}
    assert bindings == {("JSONRPC", "1.0"), ("HTTP+JSON", "1.0")}
    (extension,) = card["capabilities"]["extensions"]
    assert extension["uri"] == h.EXTENSION_URI
    assert extension.get("required", False) is False
    assert extension["params"]["handoff_schema"] == h.SCHEMA
    # The card is built from the public projection: no step text, no paths.
    text = json.dumps(card)
    assert "Type the triage note" not in text and str(bridge.bundles_dir) not in text


def test_a2a_run_carries_its_receipt_and_verifies_good_tampered_unknown_and_swapped(
    a2a_url, bridge, signer
):
    workflow = next(iter(bridge.catalog))

    async def scenario():
        task = await _send(
            a2a_url,
            {"skill": workflow, "inputs": {"note": "x"}, "request_id": "ref-a2a-0001"},
        )
        from a2a.types import TaskState

        assert task.status.state == TaskState.TASK_STATE_COMPLETED
        result = _result_from(task)
        assert result["outcome"] == "done"
        handoff = _handoff_from(task)
        assert handoff["schema"] == h.SCHEMA
        assert r.is_receipt_envelope(handoff["receipt"])
        assert "openings" not in json.dumps(handoff["receipt"])

        good = await _send(a2a_url, {"skill": "verify_handoff", "handoff": handoff})
        tampered = await _send(a2a_url, {"skill": "verify_handoff", "handoff": _tampered(handoff)})
        # The receipt is bound to the run result; stapled to other bytes it fails.
        restapled = h.make_handoff({"outcome": "done", "amount": 10**6}, handoff["receipt"])
        swapped = await _send(a2a_url, {"skill": "verify_handoff", "handoff": restapled})
        return handoff, _verdict_from(good), _verdict_from(tampered), _verdict_from(swapped)

    handoff, good, tampered, swapped = asyncio.run(scenario())
    assert good["integrity"] == "intact"
    assert good["signer_roles"] == ["this_computer"]
    assert good["outcome"] == "VERIFIED"
    assert good["what_this_proves"][0] == h.WHAT_A_SIGNATURE_PROVES
    assert tampered["integrity"] == "refused" and tampered["reason"] == "bad_signature"
    assert good["payload"]["bound"] is True
    assert swapped["integrity"] == "refused" and swapped["reason"] == "payload_mismatch"
    # Unknown signer: a receiver that pins other keys refuses the same handoff.
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    assert h.verify_handoff(handoff, _registry(other)).reason == "unknown_signer"
    # And the receiver's own check agrees with the server's.
    assert h.verify_handoff(handoff, _registry(signer)).ok


def test_a2a_unknown_signer_through_the_server(a2a_url, bridge, tmp_path):
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    run = tmp_path / "elsewhere"
    run.mkdir()
    (run / "report.json").write_text(
        json.dumps(
            {
                "execution_outcome": "VERIFIED",
                "results": WRITE_REPORT_RESULTS,
                "readback": WRITE_REPORT_READBACK,
            }
        )
    )
    write_receipt_record(run, signer=other, flow_version="3.4.0")
    doc = h.make_handoff({"outcome": "done"}, h.receipt_for_run(run), signer=other)

    async def scenario():
        return _verdict_from(await _send(a2a_url, {"skill": "verify_handoff", "handoff": doc}))

    verdict = asyncio.run(scenario())
    assert verdict["integrity"] == "refused" and verdict["reason"] == "unknown_signer"
    assert verdict["signer_lines"] == [r.UNKNOWN_SIGNER_LINE]


def test_a2a_refuses_what_mcp_refuses(a2a_url, bridge):
    workflow = next(iter(bridge.catalog))

    async def scenario():
        from a2a.types import TaskState

        no_id = await _send(a2a_url, {"skill": workflow, "inputs": {"note": "x"}})
        attended = await _send(a2a_url, {"skill": "continue_attention", "attention_id": "a" * 24})
        approve = await _send(
            a2a_url,
            {"skill": "answer_approval_request", "request_id": "x", "approve": True},
        )
        for task in (no_id, attended, approve):
            assert task.status.state == TaskState.TASK_STATE_FAILED
        return [t.status.message.parts[0].text for t in (no_id, attended, approve)]

    no_id, attended, approve = asyncio.run(scenario())
    # The same schema refusal text MCP returns; nothing ran.
    assert "request_id" in no_id and "Nothing ran" in no_id
    # Attended and approval tools are never workflow names, so they are
    # refused as unknown workflows by the same run_workflow schema.
    assert "Nothing ran" in attended and "Nothing ran" in approve
    records = list((Path(bridge.runner_config.runs_dir) / "openadapt-agent").rglob("*.json"))
    assert not [p for p in records if "run-" in p.name]


def test_a2a_refuses_browsers_and_foreign_hosts_and_echoes_extensions(a2a_url):
    card = a2a_url + "/.well-known/agent-card.json"
    assert httpx.get(card, headers={"Origin": "https://evil.example"}).status_code == 403
    assert httpx.get(card, headers={"Host": "evil.example"}).status_code == 421
    echoed = httpx.get(card, headers={"A2A-Extensions": h.EXTENSION_URI})
    assert echoed.headers.get("a2a-extensions") == h.EXTENSION_URI
    assert "a2a-extensions" not in httpx.get(card).headers


def test_a2a_off_loopback_needs_a_token_and_hides_workflows(bridge, signer, tmp_path):
    with pytest.raises(ValueError, match="needs --a2a-token-file"):
        a2a_server.A2AConfig(host="0.0.0.0")
    config = a2a_server.A2AConfig(host="0.0.0.0", port=_free_port(), token="t" * 40)
    public = a2a_server.build_agent_card(bridge, config)
    assert [s.id for s in public.skills] == ["verify_handoff"]
    assert public.capabilities.extended_agent_card is True
    assert "bearer" in public.security_schemes
    extended = a2a_server.build_agent_card(bridge, config, extended=True)
    assert next(iter(bridge.catalog)) in {s.id for s in extended.skills}

    from starlette.testclient import TestClient

    client = TestClient(
        a2a_server.build_app(bridge, config), base_url=f"http://0.0.0.0:{config.port}"
    )
    body = {"jsonrpc": "2.0", "id": 1, "method": "GetExtendedAgentCard", "params": {}}
    assert client.post("/a2a/jsonrpc", json=body).status_code == 401
    wrong = client.post("/a2a/jsonrpc", json=body, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    ok = client.post(
        "/a2a/jsonrpc",
        json=body,
        headers={"Authorization": "Bearer " + "t" * 40, "A2A-Version": "1.0"},
    )
    assert ok.status_code == 200
    # Both cards carry a signature by this computer's receipt key.
    keys = {signer.key_id: signer.public_raw()}
    served = client.get("/.well-known/agent-card.json").json()
    assert a2a_server.verify_agent_card(served, keys) == signer.key_id
    assert a2a_server.verify_agent_card(ok.json()["result"], keys) == signer.key_id


def test_a2a_follow_up_cannot_approve_a_run_waiting_for_a_person(
    monkeypatch, bundles_root, runner_config, halt_report, signer
):
    monkeypatch.setattr(
        runner_mod, "_run_flow_process", ReceiptWritingStub(signer, exit_code=1, report=halt_report)
    )
    bridge = AgentBridge(bundles_root, runner_config, allow_run=True, mode="production")
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)
    executor = a2a_server.OpenAdaptExecutor(bridge)
    result = a2a_server.call_remote_tool(
        bridge,
        "run_workflow",
        {
            "workflow": next(iter(bridge.catalog)),
            "inputs": {"note": "x"},
            "request_id": "ref-hold-1",
        },
    )
    assert result["outcome"] == "needs_review"
    assert a2a_server.task_state_for(result["outcome"]) == "TASK_STATE_INPUT_REQUIRED"
    # A message on that task is mapped to get_run, whatever it says.
    executor.runs["task-1"] = result["run_id"]
    calls = []
    monkeypatch.setattr(
        a2a_server, "call_remote_tool", lambda b, name, args: calls.append((name, args)) or result
    )

    class Queue:
        events: list = []

        async def enqueue_event(self, event):
            self.events.append(event)

    class Context:
        task_id, context_id = "task-1", "ctx-1"
        current_task = object()
        message = _message({"skill": "answer_approval_request", "approve": True})

    asyncio.run(executor.execute(Context(), Queue()))
    assert [name for name, _ in calls if name != "get_handoff"] == ["get_run"]
    assert calls[0][1] == {"run_id": result["run_id"]}


def test_only_done_is_completed():
    assert a2a_server.task_state_for("done") == "TASK_STATE_COMPLETED"
    for outcome in ("not_sure_if_saved", "did_not_run", None, "anything"):
        assert a2a_server.task_state_for(outcome) == "TASK_STATE_FAILED"


def test_mcp_run_get_handoff_and_verify(bridge, signer, mcp_client):
    server = build_server(bridge)
    workflow = next(iter(bridge.catalog))

    async def scenario():
        async with mcp_client(server) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"get_handoff", "verify_handoff"} <= tools
            run = await client.call_tool(
                "run_workflow",
                {"workflow": workflow, "inputs": {"note": "x"}, "request_id": "ref-mcp-0001"},
            )
            run_id = json.loads(run.content[0].text)["run_id"]
            got = await client.call_tool("get_handoff", {"run_id": run_id})
            handoff = json.loads(got.content[0].text)
            good = await client.call_tool("verify_handoff", {"handoff": handoff})
            bad = await client.call_tool("verify_handoff", {"handoff": _tampered(handoff)})
            return handoff, json.loads(good.content[0].text), json.loads(bad.content[0].text)

    handoff, good, bad = asyncio.run(scenario())
    assert handoff["payload"]["content"]["outcome"] == "done"
    assert good["integrity"] == "intact" and good["signer_roles"] == ["this_computer"]
    assert bad["reason"] == "bad_signature"
    # The same handoff verifies the same way outside the server.
    assert h.verify_handoff(handoff, _registry(signer)).ok


def test_a2a_refuses_flags_that_need_a_person_or_export_protected_data(bundles_root, capsys):
    from openadapt_flow.agent.cli import main

    for flag in (["--allow-protected-export"], ["--authoring"]):
        assert main(["serve", "--bundles", str(bundles_root), "--a2a", *flag]) == 2
    err = capsys.readouterr().err
    assert "--allow-protected-export stays on local MCP stdio" in err
    assert "--authoring needs a person" in err
    assert main(["serve", "--a2a-token-file", "x"]) == 2


def test_handoff_tools_are_off_unless_asked(bundles_root, runner_config):
    bridge = AgentBridge(bundles_root, runner_config, allow_run=True, mode="production")
    names = {s.name for s in bridge.list_tool_specs()}
    assert not names & {"get_handoff", "verify_handoff"}


def test_two_party_twenty_handoffs_receiver_reads_its_own_record(a2a_url, bridge, signer):
    """The memo's kill criterion, measured.

    Party A (OpenAdapt over A2A) runs a program 20 times and hands party B a
    claim about each record with the run's receipt, POSTed to B's inbox. B
    pins A's key and reads its own record store (SQLite here) for every
    claim. 10 claims are true, 5 are fabricated (no such record) and 5
    differ from B's record; all 20 carry a valid receipt from a trusted
    signer, so the signature alone can't tell them apart. Pass: B accepts
    zero fabricated or differing handoffs, rejects zero true ones, and its
    check adds at most 2 s per handoff.
    """
    import sqlite3
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from openadapt_flow.cli_handoff import post_handoff

    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("create table referral (ref text primary key, note text)")
    # Every handoff but "unbound" binds its claim as the receipt's payload.
    # "swapped" changes the claim after binding (mismatched); "unbound"
    # carries a receipt that names no payload (missing).
    kinds = ["true"] * 10 + ["fabricated"] * 4 + ["differing"] * 4 + ["swapped", "unbound"]
    workflow = next(iter(bridge.catalog))

    def own_record(claim):
        row = db.execute("select note from referral where ref = ?", (claim["ref"],)).fetchone()
        if row is None:
            return h.ReceiverRecord("not_found")
        if row[0] != claim["fields"]["note"]:
            return h.ReceiverRecord("recorded_differently", ("note",))
        return h.ReceiverRecord("recorded_as_intended")

    # B pins A's key under A's name, never as "this computer".
    registry = r.parse_registry(
        {
            "schema": r.REGISTRY_SCHEMA,
            "keys": [{**signer.registry_entry(), "role": "customer_key", "org": "Party A"}],
        }
    )
    signer_lines: set[tuple[str, ...]] = set()
    reasons: dict[str, set] = {
        kind: set() for kind in ("true", "fabricated", "differing", "swapped", "unbound")
    }
    decisions: list[tuple[str, str, float]] = []

    class Inbox(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            started = time.perf_counter()
            verdict = h.decide(body, registry, own_record)
            spent = time.perf_counter() - started
            kind = json.loads(body)["payload"]["content"]["kind"]
            decisions.append((kind, verdict.decision, spent))
            reasons[kind].add(verdict.reason)
            if verdict.ok:
                signer_lines.add(tuple(verdict.signer_lines))
            self.send_response(202)
            self.end_headers()

    inbox = HTTPServer(("127.0.0.1", 0), Inbox)
    thread = threading.Thread(target=inbox.serve_forever, daemon=True)
    thread.start()

    async def runs():
        out = []
        for i, kind in enumerate(kinds):
            task = await _send(
                a2a_url,
                {"skill": workflow, "inputs": {"note": f"n{i}"}, "request_id": f"ref-2p-{i:04d}"},
            )
            out.append((_handoff_from(task)["receipt"], _result_from(task)["run_id"]))
        return out

    try:
        receipts = asyncio.run(runs())
        for i, (kind, (receipt, run_id)) in enumerate(zip(kinds, receipts)):
            ref, note = f"ref-2p-{i:04d}", f"n{i}"
            # Stands in for the record party A's program wrote in B's system.
            if kind == "true":
                db.execute("insert into referral values (?, ?)", (ref, note))
            elif kind == "differing":
                db.execute("insert into referral values (?, ?)", (ref, note + "-changed"))
            claim = {"kind": kind, "ref": ref, "fields": {"note": note}}
            if kind == "unbound":
                # The run's own receipt.json, which names no payload.
                run_dir = Path(bridge.runner_config.runs_dir) / run_id
                doc = h.make_handoff(claim, h.receipt_for_run(run_dir))
            else:
                doc = h.make_handoff(claim, receipt, signer=signer)
            if kind == "swapped":
                db.execute("insert into referral values (?, ?)", (ref, note + "-other"))
                swapped = {**claim, "fields": {"note": note + "-other"}}
                doc["payload"]["content"] = swapped
                doc["payload"]["sha256"] = hashlib.sha256(h.payload_bytes(swapped)[0]).hexdigest()
            status = post_handoff(f"http://127.0.0.1:{inbox.server_address[1]}/inbox", doc)
            assert status == 202
    finally:
        inbox.shutdown()

    assert len(decisions) == 20
    accepted_false = [d for d in decisions if d[0] != "true" and d[1] == "accept"]
    rejected_true = [d for d in decisions if d[0] == "true" and d[1] != "accept"]
    slowest = max(d[2] for d in decisions)
    print(
        f"two-party: 20 handoffs, accepted fabricated/differing {len(accepted_false)}, "
        f"rejected true {len(rejected_true)}, slowest check {slowest * 1000:.1f} ms"
    )
    assert accepted_false == [] and rejected_true == []
    assert signer_lines == {("Signed by Party A's key",)}
    # Bound and true: accepted. Fabricated or differing: the receipt is
    # intact, and the receiver's own record rejects them. Mismatched and
    # missing payloads: the receipt itself refuses them.
    assert reasons["true"] == {None}
    assert reasons["fabricated"] == {None} and reasons["differing"] == {None}
    assert reasons["swapped"] == {"payload_mismatch"}
    assert reasons["unbound"] == {"payload_not_bound"}
    assert slowest <= 2.0
    # Without its own read, the receiver never accepts on the signature.
    unchecked = h.decide(h.make_handoff({"ref": "x"}, receipts[0][0], signer=signer), registry)
    assert unchecked.ok and unchecked.decision == "unchecked"


# -- the signed Agent Card --------------------------------------------------------


def _jws_header(signature: dict) -> dict:
    protected = signature["protected"]
    return json.loads(base64.urlsafe_b64decode(protected + "=" * (-len(protected) % 4)))


def test_a2a_agent_card_is_signed_by_the_receipt_key(a2a_url, bridge, signer):
    """The served card verifies against the key a receiver pins for receipts."""
    card = httpx.get(a2a_url + "/.well-known/agent-card.json").json()
    (signature,) = card["signatures"]
    header = _jws_header(signature)
    assert header == {"alg": "EdDSA", "kid": signer.key_id, "typ": "JOSE"}
    # The kid is the receipt registry's key id, so one pinned key covers both.
    assert header["kid"] == bridge.handoffs.registry()[0].key_id
    assert a2a_server.verify_agent_card(card, {signer.key_id: signer.public_raw()}) == signer.key_id


def test_a2a_agent_card_signature_verifies_with_the_official_sdk(a2a_url, signer):
    """Interop: a2a-sdk's own verifier (PyJWT, RFC 8785) accepts the card."""
    pytest.importorskip("jwt")
    from a2a.types import AgentCard
    from a2a.utils.signing import InvalidSignaturesError, create_signature_verifier
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from google.protobuf.json_format import ParseDict

    data = httpx.get(a2a_url + "/.well-known/agent-card.json").json()
    public = Ed25519PublicKey.from_public_bytes(signer.public_raw())

    def key_for(kid, jku):
        assert jku is None
        if kid != signer.key_id:
            raise KeyError(kid)
        return public

    verify = create_signature_verifier(key_for, ["EdDSA"])
    verify(ParseDict(data, AgentCard(), ignore_unknown_fields=True))
    changed = dict(data, description=data["description"] + " (changed)")
    with pytest.raises(InvalidSignaturesError):
        verify(ParseDict(changed, AgentCard(), ignore_unknown_fields=True))


def test_a2a_agent_card_refuses_tampered_unknown_unsigned_and_wrong_alg(a2a_url, signer):
    card = httpx.get(a2a_url + "/.well-known/agent-card.json").json()
    keys = {signer.key_id: signer.public_raw()}
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")

    tampered = json.loads(json.dumps(card))
    tampered["supportedInterfaces"][0]["url"] = "http://evil.example/a2a/jsonrpc"
    with pytest.raises(a2a_server.CardSignatureError):
        a2a_server.verify_agent_card(tampered, keys)
    # A receiver that pins another key refuses the same card, even though the
    # card's own jwk header names the real signer's public key.
    with pytest.raises(a2a_server.CardSignatureError):
        a2a_server.verify_agent_card(card, {other.key_id: other.public_raw()})
    with pytest.raises(a2a_server.CardSignatureError, match="not signed"):
        a2a_server.verify_agent_card({k: v for k, v in card.items() if k != "signatures"}, keys)
    # Re-label the signature as another algorithm: refused, never downgraded.
    forged = json.loads(json.dumps(card))
    header = dict(_jws_header(forged["signatures"][0]), alg="none")
    forged["signatures"][0]["protected"] = (
        base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
    )
    with pytest.raises(a2a_server.CardSignatureError):
        a2a_server.verify_agent_card(forged, keys)
    # A signature by an untrusted key beside a valid one doesn't stop the valid one.
    extra = a2a_server.sign_agent_card(_card_message(card), other)
    from google.protobuf.json_format import MessageToDict

    both = MessageToDict(extra)
    assert len(both["signatures"]) == 2
    assert a2a_server.verify_agent_card(both, keys) == signer.key_id


def _card_message(card: dict):
    from a2a.types import AgentCard
    from google.protobuf.json_format import ParseDict

    return ParseDict(card, AgentCard(), ignore_unknown_fields=True)


def test_a2a_will_not_serve_an_unsigned_card_when_the_key_is_unavailable(bridge):
    class BrokenHandoffs:
        def signer(self):
            raise RuntimeError("key_unavailable: the configured Seal key can't be opened")

    bridge.handoffs = BrokenHandoffs()
    with pytest.raises(RuntimeError, match="key_unavailable"):
        a2a_server.build_app(bridge, a2a_server.A2AConfig(port=_free_port()))


def test_a2a_rest_errors_use_the_a2a_media_type(a2a_url):
    """TCK HTTP_JSON-SVC-001: HTTP+JSON errors are application/a2a+json (1.0.1)."""
    missing = httpx.get(a2a_url + "/a2a/rest/tasks/no-such-task", headers={"A2A-Version": "1.0"})
    assert missing.status_code >= 400
    assert missing.headers["content-type"].split(";")[0] == "application/a2a+json"
    assert "error" in missing.json()
    # JSON-RPC keeps application/json, and the card is plain JSON.
    card = httpx.get(a2a_url + "/.well-known/agent-card.json")
    assert card.headers["content-type"].split(";")[0] == "application/json"


# -- the A2A TCK's scripted scenarios ---------------------------------------------


def test_tck_scenarios_need_sandbox_and_loopback(bridge, monkeypatch):
    with pytest.raises(ValueError, match="loopback"):
        a2a_server.A2AConfig(host="0.0.0.0", token="t" * 40, tck_scenarios=True)
    # Loopback listener, but the card would advertise a public URL: refused.
    with pytest.raises(ValueError, match="advertised URL is not loopback"):
        a2a_server.A2AConfig(tck_scenarios=True, public_url="https://agent.example.com")
    a2a_server.A2AConfig(tck_scenarios=True, public_url="http://localhost:9999")
    # The fixture's bridge runs real workflows (production): refused.
    with pytest.raises(ValueError, match="--mode sandbox"):
        a2a_server.build_app(bridge, a2a_server.A2AConfig(port=_free_port(), tck_scenarios=True))
    # Relabelling that bridge as sandbox is not enough: it is not sandbox-backed.
    monkeypatch.setattr(bridge, "mode", "sandbox")
    with pytest.raises(ValueError, match="--mode sandbox"):
        a2a_server.build_app(bridge, a2a_server.A2AConfig(port=_free_port(), tck_scenarios=True))


@pytest.fixture()
def sandbox_bridge(tmp_path, signer):
    from openadapt_flow.agent.sandbox import SandboxEngine

    runs = tmp_path / "sandbox-runs"
    runs.mkdir()
    bridge = AgentBridge(
        None,
        RunnerConfig(runs_dir=runs),
        sandbox=SandboxEngine(runs, engine="simulated"),
        mode="sandbox",
    )
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)
    return bridge


def _jsonrpc_send(client, message_id):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {
            "message": {"messageId": message_id, "role": "ROLE_USER", "parts": [{"text": "x"}]}
        },
    }
    response = client.post("/a2a/jsonrpc", json=body, headers={"A2A-Version": "1.0"})
    assert response.status_code == 200
    return response.json()["result"]


def test_tck_scenarios_answer_only_when_turned_on(sandbox_bridge):
    from starlette.testclient import TestClient

    bridge = sandbox_bridge
    config = a2a_server.A2AConfig(port=_free_port(), tck_scenarios=True)
    client = TestClient(a2a_server.build_app(bridge, config), base_url=config.base_url)
    task = _jsonrpc_send(client, "tck-artifact-text-001")["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"][0]["parts"][0]["text"] == "Generated text content"
    url = _jsonrpc_send(client, "tck-artifact-file-url-001")["task"]["artifacts"][0]["parts"][0]
    assert url["url"] == "https://example.com/output.txt" and url["filename"] == "output.txt"
    data = _jsonrpc_send(client, "tck-artifact-data-001")["task"]["artifacts"][0]["parts"][0]
    assert data["data"] == {"key": "value", "count": 42}
    message = _jsonrpc_send(client, "tck-message-response-001")
    assert "task" not in message
    assert message["message"]["parts"][0]["text"] == "Direct message response"

    # Off by default: the same message is an ordinary request, not a script.
    off = a2a_server.A2AConfig(port=_free_port())
    plain = TestClient(a2a_server.build_app(bridge, off), base_url=off.base_url)
    task = _jsonrpc_send(plain, "tck-artifact-text-001")["task"]
    assert "Generated text content" not in json.dumps(task)


# -- canonical card bytes (A2A 1.0 section 8.4.1) ---------------------------------


def test_canonical_card_follows_the_spec_presence_rules():
    """The spec's worked example: REQUIRED fields stay even when empty, an
    explicitly set optional field stays at its default, and an empty repeated
    field that isn't REQUIRED goes. The expected bytes are written out by hand;
    the other REQUIRED fields the example leaves out appear at their defaults."""
    example = {
        "name": "Example Agent",
        "description": "",
        "capabilities": {"streaming": False, "pushNotifications": False, "extensions": []},
        "skills": [],
    }
    assert a2a_server.canonical_card_bytes(example) == (
        b'{"capabilities":{"pushNotifications":false,"streaming":false},'
        b'"defaultInputModes":[],"defaultOutputModes":[],"description":"",'
        b'"name":"Example Agent","skills":[],"supportedInterfaces":[],"version":""}'
    )
    with pytest.raises(ValueError, match="schema"):
        a2a_server.canonical_card_bytes(dict(example, notAField=1))


def test_a_token_cards_bearer_requirement_is_signed(bridge, signer):
    config = a2a_server.A2AConfig(host="0.0.0.0", port=_free_port(), token="t" * 40)
    card = a2a_server.sign_agent_card(a2a_server.build_agent_card(bridge, config), signer)
    from google.protobuf.json_format import MessageToDict

    served = MessageToDict(card)
    assert served["securityRequirements"]
    assert b'"securityRequirements":[{"schemes":{"bearer":{}}}]' in a2a_server.canonical_card_bytes(
        served
    )
    keys = {signer.key_id: signer.public_raw()}
    assert a2a_server.verify_agent_card(served, keys) == signer.key_id
    # Dropping the bearer requirement changes the signed bytes.
    stripped = {k: v for k, v in served.items() if k != "securityRequirements"}
    with pytest.raises(a2a_server.CardSignatureError):
        a2a_server.verify_agent_card(stripped, keys)


def _signed_with_header(card: dict, signer, header: dict, unprotected=None) -> dict:
    protected = base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(a2a_server.canonical_card_bytes(card)).rstrip(b"=").decode()
    signature = (
        base64.urlsafe_b64encode(signer.sign(f"{protected}.{payload}".encode("ascii")))
        .rstrip(b"=")
        .decode()
    )
    item = {"protected": protected, "signature": signature}
    if unprotected is not None:
        item["header"] = unprotected
    return dict(card, signatures=[item])


def test_card_verifier_checks_the_whole_jose_header(a2a_url, signer):
    """RFC 7515 section 5.2: a genuine signature by a pinned key is still
    refused when its header carries a parameter this verifier doesn't support."""
    card = {
        k: v
        for k, v in httpx.get(a2a_url + "/.well-known/agent-card.json").json().items()
        if k != "signatures"
    }
    keys = {signer.key_id: signer.public_raw()}
    base = {"alg": "EdDSA", "kid": signer.key_id, "typ": "JOSE"}
    assert (
        a2a_server.verify_agent_card(_signed_with_header(card, signer, base), keys) == signer.key_id
    )
    assert (
        a2a_server.verify_agent_card(
            _signed_with_header(card, signer, {"alg": "EdDSA", "kid": signer.key_id}), keys
        )
        == signer.key_id
    )
    for header, unprotected in (
        (dict(base, crit=["exp"], exp=1), None),
        (dict(base, crit=["b64"], b64=False), None),
        (dict(base, jku="https://evil.example/jwks.json"), None),
        (dict(base, typ="JWT"), None),
        (base, {"kid": "someone-else"}),
        (base, {"crit": ["exp"]}),
        (base, {"alg": "none"}),
    ):
        with pytest.raises(a2a_server.CardSignatureError):
            a2a_server.verify_agent_card(
                _signed_with_header(card, signer, header, unprotected), keys
            )


def test_guard_errors_use_the_a2a_media_type_on_rest(a2a_url):
    rest = httpx.get(a2a_url + "/a2a/rest/tasks/x", headers={"Origin": "https://evil.example"})
    assert rest.status_code == 403
    assert rest.headers["content-type"].split(";")[0] == "application/a2a+json"
    foreign = httpx.get(a2a_url + "/a2a/rest/tasks/x", headers={"Host": "evil.example"})
    assert foreign.status_code == 421
    assert foreign.headers["content-type"].split(";")[0] == "application/a2a+json"
    rpc = httpx.post(a2a_url + "/a2a/jsonrpc", json={}, headers={"Origin": "https://evil.example"})
    assert rpc.headers["content-type"].split(";")[0] == "application/json"
