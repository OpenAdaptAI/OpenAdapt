"""Run with pytest, either next to the server or from OpenAdapt's tests/."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE if (HERE / "commons_env_server.py").exists() else HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from commons_env_server import TASK_ID, BudgetLedger, EnvServer
finally:
    sys.path.pop(0)

SESSIONS = "/v1/sessions"
ACTION = {
    "item": "Cloud Storage",
    "category": "Operations",
    "amount_cents": 45000,
    "recompute_total": True,
}


class Client:
    def __init__(self, address):
        self.address = address

    def exchange(self, method, path, body=None, headers=None):
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        conn = HTTPConnection(*self.address, timeout=5)
        try:
            conn.request(
                method,
                path,
                body,
                {"Content-Type": "application/json", **(headers or {})},
            )
            response = conn.getresponse()
            data = response.read()
            return response.status, json.loads(data) if data else None
        finally:
            conn.close()

    def request(self, method, path, body=None, *, status=200, headers=None):
        actual, data = self.exchange(method, path, body, headers)
        assert actual == status, (actual, data)
        return data

    def reset(self, seed=0):
        return self.request(
            "POST", SESSIONS, {"task_id": TASK_ID, "seed": seed}, status=201
        )

    def health(self):
        return self.request("GET", "/healthz")

    def rpc(self, method, params, request_id=1):
        msg = {"jsonrpc": "2.0", "method": method, "params": params, "id": request_id}
        reply = self.request("POST", "/mcp", msg)
        assert reply["jsonrpc"] == "2.0" and reply["id"] == request_id
        return reply

    def call(self, name, *, error=False, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        assert result["isError"] is error
        assert result["content"][0]["type"] == "text"
        payload = json.loads(result["content"][0]["text"])
        assert payload == result["structuredContent"]
        return payload


@contextmanager
def running(tmp_path, **options):
    with EnvServer(("127.0.0.1", 0), workspace_root=tmp_path, **options) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield Client(server.server_address)
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert not server.reaper.is_alive()
    assert not list(tmp_path.iterdir())


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, "Timed out waiting for server"
        time.sleep(0.01)


def test_http_lifecycle(tmp_path):
    with running(tmp_path, max_concurrent_sessions=2) as client:
        start = time.time()
        session = client.reset(seed=7)
        assert session["task_id"] == TASK_ID and session["seed"] == 7
        assert session["expires_at"] > start
        assert session["observation"]["rows"]["Cloud Storage"]["amount_cents"] == 30000
        path = f"{SESSIONS}/{session['lease_id']}"
        assert client.health() == {
            "active_sessions": 1,
            "max_sessions": 2,
            "total_completed": 0,
            "total_abstained": 0,
        }
        step = client.request("POST", path + "/step", {"action": ACTION})
        assert step["done"] is True and step["reward"] == 1.0
        assert step["abstain_reason"] is None
        assert step["observation"]["Total"]["amount_cents"] == 84500
        client.request("POST", path + "/step", {"action": ACTION}, status=409)
        state = json.dumps(
            step["observation"], sort_keys=True, separators=(",", ":")
        ).encode()
        grade = client.request("POST", path + "/reopen")
        assert grade == {
            "verdict": "verified",
            "score": 1.0,
            "abstain_reason": None,
            "end_state_digest": hashlib.sha256(state).hexdigest(),
        }
        assert client.request("POST", path + "/reopen", {}) == grade
        assert client.request("DELETE", path) == {"released": True}
        assert not list(tmp_path.iterdir())
        client.request("POST", path + "/reopen", status=404)
        assert client.health() == {
            "active_sessions": 0,
            "max_sessions": 2,
            "total_completed": 1,
            "total_abstained": 0,
        }


def test_reopen_reads_saved_state_independently(tmp_path):
    with running(tmp_path) as client:
        path = f"{SESSIONS}/{client.reset()['lease_id']}"
        step = client.request("POST", path + "/step", {"action": ACTION})
        assert step["reward"] == 1
        (ledger,) = tmp_path.glob("*/budget.csv")
        ledger.write_bytes(ledger.read_bytes().replace(b"45000", b"46000"))
        grade = client.request("POST", path + "/reopen")
        assert grade["verdict"] == "wrong_effect"
        assert grade["score"] == 0.0 and grade["abstain_reason"] is None
        assert client.health()["total_abstained"] == 0


def test_concurrent_reset_limit_cleanup_and_recovery(tmp_path):
    with running(tmp_path, max_concurrent_sessions=2) as client:
        barrier = threading.Barrier(8, timeout=5)

        def contend(_):
            barrier.wait()
            return client.exchange("POST", SESSIONS, {"task_id": TASK_ID})

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(contend, range(8)))
        assert sorted(code for code, _ in replies) == [201] * 2 + [429] * 6
        winners = [body for code, body in replies if code == 201]
        assert len(winners) == client.health()["active_sessions"] == 2
        first, second = winners
        assert first["lease_id"] != second["lease_id"]
        assert first["observation"] == second["observation"]
        assert len(list(tmp_path.iterdir())) == 2
        client.request("DELETE", f"{SESSIONS}/{first['lease_id']}")
        assert client.reset()["lease_id"] != first["lease_id"]
        assert client.health()["active_sessions"] == 2


def test_background_reaper_reclaims_idle_workspace(tmp_path):
    with running(
        tmp_path, max_concurrent_sessions=1, lease_seconds=0.12, reap_interval=0.01
    ) as client:
        lease = client.reset()["lease_id"]
        assert list(tmp_path.iterdir())
        # Do not send any request until the reaper has removed the directory.
        wait_until(lambda: not list(tmp_path.iterdir()))
        wait_until(lambda: client.health()["active_sessions"] == 0)
        client.request(
            "POST", f"{SESSIONS}/{lease}/step", {"action": ACTION}, status=404
        )
        assert client.reset()["lease_id"] != lease


def test_busy_lease_isolated_from_other_work_and_reaper(tmp_path):
    entered, resume = threading.Event(), threading.Event()

    class Slow(BudgetLedger):
        def step(self, action):
            entered.set()
            assert resume.wait(5)
            return super().step(action)

    with running(
        tmp_path, lease_seconds=0.4, reap_interval=0.01, backends={TASK_ID: Slow}
    ) as client:
        path = f"{SESSIONS}/{client.reset()['lease_id']}"
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.request, "POST", path + "/step", {"action": ACTION}
            )
            try:
                assert entered.wait(3)
                client.request("DELETE", path, status=409)
                client.request("POST", path + "/reopen", status=409)
                client.reset()
                assert client.health()["active_sessions"] == 2
                wait_until(lambda: client.health()["active_sessions"] == 1)
                assert len(list(tmp_path.glob("*/budget.csv"))) == 1
            finally:
                resume.set()
            assert future.result()["reward"] == 1
        wait_until(lambda: client.health()["active_sessions"] == 0)


def test_worker_limit_and_recovery(tmp_path):
    entered, resume = threading.Event(), threading.Event()

    class SlowReset(BudgetLedger):
        def reset(self, seed):
            entered.set()
            assert resume.wait(5)
            return super().reset(seed)

    with running(tmp_path, max_workers=1, backends={TASK_ID: SlowReset}) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(client.reset)
            try:
                assert entered.wait(3)
                client.request("GET", "/healthz", status=503)
            finally:
                resume.set()
            assert future.result()["lease_id"]
        assert client.health()["active_sessions"] == 1


def assert_abstained(result):
    assert result["done"] is True
    assert result["reward"] is None and result["score"] is None
    assert result["abstain_reason"]
    assert result["end_state_digest"] is None


def test_transport_error_never_becomes_a_negative_example(tmp_path):
    class Broken(BudgetLedger):
        def step(self, action):
            super().step(action)  # The write can succeed before the connection fails.
            raise ConnectionError("private backend details")

    with running(tmp_path, backends={TASK_ID: Broken}) as client:
        path = f"{SESSIONS}/{client.reset()['lease_id']}"
        result = client.request("POST", path + "/step", {"action": ACTION})
        assert_abstained(result)
        assert "private backend details" not in json.dumps(result)
        assert client.request("POST", path + "/reopen") == result
        assert client.request("POST", path + "/step", {"action": ACTION}) == result
        client.request("DELETE", path)
        assert client.health()["total_abstained"] == 1
        assert client.health()["total_completed"] == 0


def test_nonfinite_backend_reward_is_an_abstention(tmp_path):
    class BadReward(BudgetLedger):
        def step(self, action):
            return {}, float("nan"), True

    with running(tmp_path, backends={TASK_ID: BadReward}) as client:
        lease = client.reset()["lease_id"]
        result = client.call("commons_step", lease_id=lease, action=ACTION, error=True)
        assert_abstained(result)
        assert client.health()["total_abstained"] == 1


def test_multistep_backend_can_decline_to_grade(tmp_path):
    class Uncertain(BudgetLedger):
        def step(self, action):
            if action.get("inspect"):
                return self._read(), 0.0, False
            return super().step(action)

        def reopen(self):
            return "reconciliation_required", self._read()

    with running(tmp_path, backends={TASK_ID: Uncertain}) as client:
        lease = client.reset()["lease_id"]
        first = client.call("commons_step", lease_id=lease, action={"inspect": True})
        assert first["done"] is False and first["abstain_reason"] is None
        assert client.call("commons_step", lease_id=lease, action=ACTION)["done"]
        grade = client.request("POST", f"{SESSIONS}/{lease}/reopen")
        assert grade["verdict"] == "reconciliation_required"
        assert_abstained(grade)
        assert client.health()["total_completed"] == 0


def test_reset_failure_releases_workspace_and_slot(tmp_path):
    class Flaky(BudgetLedger):
        def reset(self, seed):
            if seed == 0:
                raise TimeoutError
            return super().reset(seed)

    with running(
        tmp_path, max_concurrent_sessions=1, backends={TASK_ID: Flaky}
    ) as client:
        result = client.request("POST", SESSIONS, {"task_id": TASK_ID}, status=503)
        assert_abstained(result)
        assert client.health()["active_sessions"] == 0
        assert not list(tmp_path.iterdir())
        assert client.reset(seed=1)["lease_id"]


def test_close_error_still_cleans_workspace_and_frees_slot(tmp_path):
    class BrokenClose(BudgetLedger):
        def close(self):
            raise OSError

    with running(
        tmp_path, max_concurrent_sessions=1, backends={TASK_ID: BrokenClose}
    ) as client:
        lease = client.reset()["lease_id"]
        client.request("DELETE", f"{SESSIONS}/{lease}", status=503)
        assert not list(tmp_path.iterdir())
        assert client.reset()["lease_id"] != lease


def test_missing_reopen_evidence_abstains(tmp_path):
    with running(tmp_path) as client:
        lease = client.reset()["lease_id"]
        client.call("commons_step", lease_id=lease, action=ACTION)
        (ledger,) = tmp_path.glob("*/budget.csv")
        ledger.unlink()
        result = client.call("commons_reopen", lease_id=lease, error=True)
        assert_abstained(result)
        assert client.health()["total_abstained"] == 1


def test_mcp_initialize_list_call_and_release(tmp_path):
    with running(tmp_path, max_concurrent_sessions=1) as client:
        init = client.rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        assert "tools" in init["result"]["capabilities"]
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert client.request("POST", "/mcp", notification, status=202) is None
        tools = client.rpc("tools/list", {}, request_id="list")["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "commons_reset",
            "commons_step",
            "commons_reopen",
            "commons_release",
        }
        assert all(t["inputSchema"]["type"] == "object" for t in tools)
        reset = next(t for t in tools if t["name"] == "commons_reset")
        assert reset["inputSchema"]["properties"]["task_id"]["enum"] == [TASK_ID]
        session = client.call("commons_reset", task_id=TASK_ID, seed=5)
        lease = session["lease_id"]
        assert session["seed"] == 5 and client.health()["active_sessions"] == 1
        assert (
            client.call("commons_reset", task_id=TASK_ID, error=True)["status"] == 429
        )
        wrong = dict(ACTION, recompute_total=False)
        step = client.call("commons_step", lease_id=lease, action=wrong)
        assert step["reward"] == 0.0 and step["abstain_reason"] is None
        grade = client.call("commons_reopen", lease_id=lease)
        assert grade["verdict"] == "wrong_effect" and grade["score"] == 0
        assert client.call("commons_release", lease_id=lease)["released"]
        assert client.health()["active_sessions"] == 0


def test_protocol_errors_do_not_mutate_sessions(tmp_path):
    with running(tmp_path) as client:
        assert (
            client.request("POST", "/mcp", b"{", status=400)["error"]["code"] == -32700
        )
        assert client.request("POST", "/mcp", [], status=400)["error"]["code"] == -32600
        assert client.rpc("unknown", {}, request_id=0)["error"]["code"] == -32601
        for params in ({"name": "unknown"}, {"name": "commons_step", "arguments": {}}):
            assert client.rpc("tools/call", params)["error"]["code"] == -32602
        client.request("GET", "/mcp", status=405)
        client.request("POST", SESSIONS, {"task_id": TASK_ID, "seed": True}, status=400)
        client.request("POST", SESSIONS, {"task_id": "../unregistered"}, status=404)
        client.request("POST", SESSIONS, b'{"seed":NaN}', status=400)
        client.request(
            "POST", SESSIONS, b"", headers={"Content-Length": "2000000"}, status=413
        )
        assert client.health()["active_sessions"] == 0
        path = f"{SESSIONS}/{client.reset()['lease_id']}"
        client.request("POST", path + "/step", {"action": {}}, status=400)
        client.request(
            "POST", path + "/step", {"action": ACTION, "lease_id": "other"}, status=400
        )
        assert client.request("POST", path + "/step", {"action": ACTION})["reward"] == 1
        assert client.health()["total_abstained"] == 0


def test_auth_and_origin_checks(tmp_path):
    with running(tmp_path, token="local-test") as client:
        client.request("GET", "/healthz", status=401)
        headers = {"Authorization": "Bearer local-test"}
        client.request("GET", "/healthz", headers=headers)
        headers["Origin"] = "https://untrusted.invalid"
        client.request("POST", "/mcp", {}, headers=headers, status=403)
