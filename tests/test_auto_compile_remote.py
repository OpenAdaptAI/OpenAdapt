"""``RemoteWorkLease`` and ``cloud_prepare_gate`` against local HTTP servers.

The lease server answers the ``/api/v1/leases/*`` contract by running each
request through a ``SharedWorkLease`` SQLite file, so the claim rules on the
server are the local ones. The sign-off server keeps the ``/api/prepare``
shape: ``POST {"type": "enqueue", "card"}`` answers 201 ``{accepted, card}``
and ``GET ?card_id=`` answers ``{card_id, status, card, resolution}``. It
refuses a card with an email or phone number in it (422), as the hosted queue
does.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_auto_compile import FAST_SETTLE, FakeApp, FakeDriver, StepAgent

from openadapt.auto_compile import (
    AutoRunOutcome,
    StagedCard,
    auto_compile,
    cloud_prepare_gate,
    zero_phi_prepare_card,
)
from openadapt.transducer_concurrency import (
    ClaimDecision,
    LeaseClaim,
    LeaseState,
    LeaseUnavailable,
    RemoteWorkLease,
    SharedWorkLease,
)

API_KEY = "test-key-123"


def _serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class _JsonHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        pass

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> Any:
        size = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(size) or b"null")

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {API_KEY}":
            return True
        self._send(401, {"error": "unauthorized"})
        return False


# ---------------------------------------------------------------------------
# lease server
# ---------------------------------------------------------------------------


def _record_json(rec: Any) -> Any:
    if rec is None:
        return None
    return {
        "app": rec.app,
        "item_key": rec.item_key,
        "holder": rec.holder,
        "fence": rec.fence,
        "state": rec.state.value,
        "uncertain": rec.uncertain,
        "claimed_at": rec.claimed_at,
        "expires_at": rec.expires_at,
        "committed_at": rec.committed_at,
        "note": rec.note,
    }


@pytest.fixture
def lease_server(tmp_path: Path) -> Iterator[tuple[str, Path, list[str]]]:
    path = tmp_path / "server-lease.sqlite3"
    SharedWorkLease(path)
    calls: list[str] = []

    class Handler(_JsonHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            calls.append(f"GET {url.path}")
            if not self._authorized():
                return
            if url.path != "/api/v1/leases/status":
                self._send(404, {"error": "not found"})
                return
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            rec = SharedWorkLease(path).status(q["app"], q["item_key"])
            self._send(200, {"record": _record_json(rec)})

        def do_POST(self) -> None:
            verb = urlsplit(self.path).path.rsplit("/", 1)[-1]
            calls.append(f"POST {verb}")
            if not self._authorized():
                return
            b = self._body()
            ttl = b.get("ttl_s")
            lease = SharedWorkLease(
                path, worker_id=b["holder"], ttl_s=float(ttl or 60.0)
            )
            if verb == "claim":
                c = lease.claim(b["app"], b["item_key"])
                self._send(
                    200,
                    {
                        "decision": c.decision.value,
                        "fence": c.fence,
                        "expires_at": c.expires_at,
                        "previous_holder": c.previous_holder,
                        "record": _record_json(c.record),
                    },
                )
                return
            held = LeaseClaim(
                b["app"],
                b["item_key"],
                b["holder"],
                ClaimDecision.GRANTED,
                fence=int(b["fence"]),
            )
            note = b.get("note", "")
            if verb == "heartbeat":
                ok = lease.heartbeat(held, ttl_s=ttl)
            elif verb == "commit":
                ok = lease.commit(held, note=note)
            elif verb == "uncertain":
                ok = lease.mark_uncertain(held, note=note)
            elif verb == "release":
                ok = lease.release(
                    held,
                    note=note,
                    even_if_uncertain=bool(b.get("even_if_uncertain")),
                )
            else:
                self._send(404, {"error": "not found"})
                return
            if ok:
                self._send(200, {"ok": True})
            else:
                self._send(409, {"ok": False, "error": "fence conflict"})

    for url in _serve(Handler):
        yield url, path, calls


def test_remote_lease_follows_the_shared_lease_rules(lease_server):
    url, path, _calls = lease_server
    a = RemoteWorkLease(url, API_KEY, worker_id="worker-a", ttl_s=0.3)
    b = RemoteWorkLease(url, API_KEY, worker_id="worker-b", ttl_s=0.3)

    first = a.claim("crm", "m-1")
    assert first.decision is ClaimDecision.GRANTED and first.fence == 1
    assert a.heartbeat(first)

    blocked = b.claim("crm", "m-1")
    assert blocked.decision is ClaimDecision.WAIT and not blocked.granted
    assert blocked.record is not None and blocked.record.holder == "worker-a"

    time.sleep(0.4)  # a's TTL passes without a heartbeat
    second = b.claim("crm", "m-1")
    assert second.decision is ClaimDecision.TAKEOVER and second.fence == 2
    assert second.previous_holder == "worker-a"

    # a wakes up after the takeover: every fenced call is a 409, so False.
    assert not a.heartbeat(first)
    assert not a.commit(first)
    assert not a.release(first)
    assert not a.mark_uncertain(first)

    assert b.commit(second, note="saved")
    rec = a.status("crm", "m-1")
    assert rec is not None and rec.state is LeaseState.COMMITTED
    assert rec.holder == "worker-b" and rec.note == "saved"
    assert a.claim("crm", "m-1").decision is ClaimDecision.SKIP_COMMITTED
    # The server's own file agrees.
    local = SharedWorkLease(path).status("crm", "m-1")
    assert local is not None and local.state is LeaseState.COMMITTED


def test_remote_uncertain_save_holds_the_item(lease_server):
    url, _path, _calls = lease_server
    a = RemoteWorkLease(url, API_KEY, worker_id="worker-a", ttl_s=0.2)
    b = RemoteWorkLease(url, API_KEY, worker_id="worker-b", ttl_s=0.2)
    claim = a.claim("crm", "m-2")
    assert a.mark_uncertain(claim, note="submit in flight")
    assert not a.release(claim)  # refused while uncertain
    time.sleep(0.3)
    held = b.claim("crm", "m-2")
    assert held.decision is ClaimDecision.HELD_UNCERTAIN
    # wait() runs over the remote status and gives up while it stays uncertain.
    rec = b.wait("crm", "m-2", timeout_s=0.2, poll_s=0.05)
    assert rec is not None and rec.uncertain
    assert a.release(claim, even_if_uncertain=True)
    assert b.claim("crm", "m-2").decision is ClaimDecision.GRANTED


def test_remote_lease_keep_alive_renews_over_http(lease_server):
    url, _path, calls = lease_server
    a = RemoteWorkLease(url, API_KEY, worker_id="worker-a", ttl_s=0.3)
    b = RemoteWorkLease(url, API_KEY, worker_id="worker-b", ttl_s=0.3)
    claim = a.claim("crm", "m-3")
    with a.keep_alive(claim, interval_s=0.05) as lost:
        time.sleep(0.5)
        assert b.claim("crm", "m-3").decision is ClaimDecision.WAIT
    assert not lost.is_set()
    assert calls.count("POST heartbeat") >= 3


def test_remote_lease_without_key_or_server_never_grants(lease_server):
    url, _path, _calls = lease_server
    with pytest.raises(LeaseUnavailable, match="401"):
        RemoteWorkLease(url, None).claim("crm", "m-4")
    gone = RemoteWorkLease("http://127.0.0.1:9", API_KEY, timeout_s=1.0)
    with pytest.raises(LeaseUnavailable):
        gone.claim("crm", "m-4")
    fake = LeaseClaim("crm", "m-4", gone.worker_id, ClaimDecision.GRANTED, fence=1)
    assert not gone.commit(fake) and not gone.heartbeat(fake)


# ---------------------------------------------------------------------------
# auto_compile over the remote lease
# ---------------------------------------------------------------------------


def _params(n: int) -> dict[str, str]:
    return {
        "name": f"Ada Lovelace {n}",
        "email": f"ada{n}@example.org",
        "member_id": f"M-{n:04d}",
    }


def _compiler(tmp_path: Path, **kw: Any) -> Any:
    return auto_compile(
        StepAgent(),
        workflow_id="new-member",
        app="members",
        cache_dir=tmp_path / "cache",
        signing_key=Ed25519PrivateKey.generate(),
        settle_options=FAST_SETTLE,
        lease_poll_s=0.01,
        lease_wait_s=0.5,
        **kw,
    )


def test_auto_compile_picks_up_the_lease_url(tmp_path, lease_server, monkeypatch):
    url, path, calls = lease_server
    monkeypatch.setenv("OPENADAPT_LEASE_URL", url)
    monkeypatch.setenv("OPENADAPT_API_KEY", API_KEY)
    app = FakeApp()
    compiler = _compiler(tmp_path)

    first = compiler.run(FakeDriver(app), _params(1))
    assert first.outcome is AutoRunOutcome.VERIFIED and first.agent_calls == 6
    second = compiler.run(FakeDriver(app), _params(2))
    assert second.outcome is AutoRunOutcome.VERIFIED and second.agent_calls == 0
    again = compiler.run(FakeDriver(app), _params(2))
    assert again.outcome is AutoRunOutcome.DUPLICATE_SKIPPED
    assert app.save_clicks == 2

    # The claims live on the server; no local lease file was made.
    assert not (tmp_path / "cache" / "lease.sqlite3").exists()
    server = SharedWorkLease(path)
    assert {r.item_key for r in server.records()} == {"m-0001", "m-0002"}
    assert all(r.state is LeaseState.COMMITTED for r in server.records())
    assert "POST uncertain" in calls and "POST commit" in calls


def test_explicit_lease_wins_over_the_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_LEASE_URL", "http://127.0.0.1:9")
    local = SharedWorkLease(tmp_path / "mine.sqlite3")
    compiler = _compiler(tmp_path, lease=local)
    assert compiler.run(FakeDriver(FakeApp()), _params(1)).verified
    rec = local.status("members", "m-0001")
    assert rec is not None and rec.state is LeaseState.COMMITTED


def test_unreachable_lease_server_stops_before_the_form(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_LEASE_URL", "http://127.0.0.1:9")
    app = FakeApp()
    result = _compiler(tmp_path).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED
    assert "could not be reached" in result.reason
    assert result.agent_calls == 0 and app.save_clicks == 0


def test_without_env_the_local_sqlite_lease_is_used(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    assert _compiler(tmp_path).run(FakeDriver(FakeApp()), _params(1)).verified
    rec = SharedWorkLease(tmp_path / "cache" / "lease.sqlite3").status(
        "members", "m-0001"
    )
    assert rec is not None and rec.state is LeaseState.COMMITTED


# ---------------------------------------------------------------------------
# sign-off gate
# ---------------------------------------------------------------------------

RAW_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
RAW_PHONE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")


@pytest.fixture
def prepare_server() -> Iterator[tuple[str, dict[str, Any]]]:
    """``decide`` sets what a reviewer does: approve, reject, or nothing."""
    state: dict[str, Any] = {"decide": None, "cards": {}, "bodies": [], "polls": 0}

    class Handler(_JsonHandler):
        def do_POST(self) -> None:
            if urlsplit(self.path).path != "/api/prepare" or not self._authorized():
                return
            raw = self._body()
            state["bodies"].append(json.dumps(raw))
            card = raw.get("card") if raw.get("type") == "enqueue" else None
            if not isinstance(card, dict) or not str(card.get("card_id", "")).strip():
                self._send(400, {"error": "Invalid PrepareCard payload."})
                return
            text = [card["card_id"], card.get("workflow_summary", "")]
            text += [str(v) for v in card["staged_bindings"].values()]
            text += [str(v) for v in card["control_labels"].values()]
            if any(RAW_EMAIL.search(t) or RAW_PHONE.search(t) for t in text):
                self._send(422, {"error": "Refused raw email address"})
                return
            state["cards"][card["card_id"]] = card
            self._send(201, {"accepted": True, "card": card})

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path != "/api/prepare" or not self._authorized():
                return
            card_id = parse_qs(url.query)["card_id"][0]
            state["polls"] += 1
            card = state["cards"].get(card_id)
            decide = state["decide"]
            if card is None:
                status = "not_found"
            elif decide is None or state["polls"] < 2:
                status = "pending"
            else:
                status = "approved" if decide == "approve" else "rejected"
            self._send(
                200,
                {
                    "card_id": card_id,
                    "status": status,
                    "card": card,
                    "resolution": None,
                },
            )

    for url in _serve(Handler):
        yield url, state


def _gate(url: str, **kw: Any) -> Any:
    return cloud_prepare_gate(url, API_KEY, poll_s=0.01, timeout_s=1.0, **kw)


def test_zero_phi_card_names_parameters_not_values():
    params = _params(7)
    card = StagedCard(
        workflow_id="new-member",
        app="members",
        item_key="m-0007",
        commit_target="#save",
        fields={"#name": params["name"], "#email": params["email"], "#plan": "gold"},
        params=params,
        steps=(),
    )
    out = zero_phi_prepare_card(card)
    assert out["staged_bindings"] == {"0": "$name", "1": "$email", "2": "(not sent)"}
    assert out["control_selectors"] == {"0": "#name", "1": "#email", "2": "#plan"}
    blob = json.dumps(out)
    assert all(v not in blob for v in params.values())
    assert "gold" not in blob and "m-0007" not in blob


def test_gate_approve_lets_the_save_through(tmp_path, prepare_server, monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    url, state = prepare_server
    state["decide"] = "approve"
    gate = _gate(url)
    app = FakeApp()
    result = _compiler(tmp_path, on_before_commit=gate).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.VERIFIED and app.save_clicks == 1
    assert gate.last_status == "approved" and gate.last_card_id in state["cards"]
    # What left this computer has none of the typed values.
    assert all(v not in b for b in state["bodies"] for v in _params(1).values())


def test_gate_reject_sends_nothing(tmp_path, prepare_server, monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    url, state = prepare_server
    state["decide"] = "reject"
    gate = _gate(url)
    app = FakeApp()
    result = _compiler(tmp_path, on_before_commit=gate).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 0
    assert gate.last_status == "rejected"
    assert result.receipt.outcome == "blocked"


def test_gate_timeout_sends_nothing(tmp_path, prepare_server, monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    url, state = prepare_server
    state["decide"] = None  # nobody answers
    clock = iter(range(100))
    gate = cloud_prepare_gate(
        url, API_KEY, timeout_s=3, sleep=lambda _s: None, clock=lambda: next(clock)
    )
    app = FakeApp()
    result = _compiler(tmp_path, on_before_commit=gate).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 0
    assert gate.last_status == "timed out while pending"
    assert state["polls"] >= 3


def test_gate_refuses_on_auth_error_or_no_server(prepare_server):
    url, state = prepare_server
    state["decide"] = "approve"
    card = StagedCard("w", "a", "k", "#save", {}, {}, ())
    assert cloud_prepare_gate(url, None, poll_s=0.01)(card) is False
    no_server = cloud_prepare_gate("http://127.0.0.1:9", API_KEY, request_timeout_s=1)
    assert no_server(card) is False
    assert no_server.last_status.startswith("not queued")
