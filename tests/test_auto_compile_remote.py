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

import hashlib
import hmac
import json
import re
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_auto_compile import FAST_SETTLE, FakeApp, FakeDriver, StepAgent

from openadapt.auto_compile import (
    AutoRunOutcome,
    ProgramStep,
    StagedCard,
    auto_compile,
    cloud_prepare_gate,
    zero_phi_prepare_card,
)
from openadapt.transducer_concurrency import (
    ClaimDecision,
    LeaseClaim,
    LeaseConfigurationError,
    LeaseState,
    LeaseUnavailable,
    RemoteWorkLease,
    SharedWorkLease,
    lease_note,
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

# The request shapes openadapt-cloud's lease routes accept
# (``src/lib/workLeaseStore.ts``: ITEM_KEY_RE, APP_RE, HOLDER_RE, NOTE_RE,
# MIN_TTL_S..MAX_TTL_S). The fake server refuses anything else the way the
# real one does, so a client that drifts from the contract fails here.
ITEM_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
APP_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,99}$")
HOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
NOTE_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
HMAC_KEY = "test-lease-hmac-key-0123456789ab"


def _iso(epoch: float | None) -> str | None:
    """Like JavaScript's ``Date.prototype.toISOString``."""
    if epoch is None:
        return None
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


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
        "claimed_at": _iso(rec.claimed_at),
        "expires_at": _iso(rec.expires_at),
        "committed_at": _iso(rec.committed_at),
        "note": rec.note,
    }


def _contract_error(verb: str, body: dict[str, Any]) -> tuple[int, str] | None:
    """The status and message openadapt-cloud gives a body it refuses."""
    app, key = body.get("app"), body.get("item_key")
    if not isinstance(app, str) or not APP_RE.fullmatch(app):
        return 400, "app must be a lowercase code"
    if not isinstance(key, str) or not ITEM_KEY_RE.fullmatch(key):
        return 422, "item_key must be a 64-character lowercase hex digest"
    if verb == "status":
        return None
    holder = body.get("holder")
    if not isinstance(holder, str) or not HOLDER_RE.fullmatch(holder):
        return 400, "holder must be a worker id"
    if verb != "claim":
        fence = body.get("fence")
        if not isinstance(fence, int) or isinstance(fence, bool) or fence < 1:
            return 400, "fence must be a positive integer"
    ttl = body.get("ttl_s")
    if ttl is not None and (
        not isinstance(ttl, (int, float))
        or isinstance(ttl, bool)
        or not 1 <= ttl <= 3600
    ):
        return 400, "ttl_s must be a number from 1 to 3600"
    note = body.get("note")
    if note is not None and (not isinstance(note, str) or not NOTE_RE.fullmatch(note)):
        return 422, "note must be a short reason code"
    return None


@pytest.fixture
def lease_server(tmp_path: Path) -> Iterator[tuple[str, Path, list[str]]]:
    path = tmp_path / "server-lease.sqlite3"
    SharedWorkLease(path)
    calls: list[str] = []
    seen: list[str] = []  # every raw request line and body, to look for leaks
    faults: dict[str, Any] = {"cut_off": set(), "refused": []}

    class Handler(_JsonHandler):
        def _refuse(self, verb: str, body: dict[str, Any]) -> bool:
            err = _contract_error(verb, body)
            if err is None:
                return False
            faults["refused"].append((verb, err[1]))
            self._send(err[0], {"error": err[1]})
            return True

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            calls.append(f"GET {url.path}")
            seen.append(self.path)
            if not self._authorized():
                return
            if url.path != "/api/v1/leases/status":
                self._send(404, {"error": "not found"})
                return
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if self._refuse("status", q):
                return
            rec = SharedWorkLease(path).status(q["app"], q["item_key"])
            self._send(
                200,
                {
                    "app": q["app"],
                    "item_key": q["item_key"],
                    "record": _record_json(rec),
                },
            )

        def do_POST(self) -> None:
            verb = urlsplit(self.path).path.rsplit("/", 1)[-1]
            calls.append(f"POST {verb}")
            if not self._authorized():
                return
            b = self._body()
            seen.append(self.path + " " + json.dumps(b))
            if self._refuse(verb, b):
                return
            ttl = b.get("ttl_s")
            lease = SharedWorkLease(
                path, worker_id=b["holder"], ttl_s=float(ttl or 60.0)
            )
            if verb == "claim":
                c = lease.claim(b["app"], b["item_key"])
                self._send(
                    200,
                    {
                        "app": c.app,
                        "item_key": c.item_key,
                        "holder": c.holder,
                        "decision": c.decision.value,
                        "granted": c.granted,
                        "fence": c.fence,
                        "expires_at": _iso(c.expires_at) if c.granted else None,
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
            record = _record_json(lease.status(b["app"], b["item_key"]))
            if verb in faults["cut_off"]:
                # Promise more bytes than are sent: the client sees IncompleteRead.
                body = json.dumps({"ok": ok, "record": record}).encode()
                self.send_response(200 if ok else 409)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body) + 50))
                self.end_headers()
                self.wfile.write(body[:10])
                self.wfile.flush()
                self.close_connection = True
                return
            if ok:
                self._send(200, {"ok": True, "record": record})
            else:
                self._send(
                    409, {"ok": False, "error": "lease_refused", "record": record}
                )

    for url in _serve(Handler):
        _SERVERS[url] = (seen, faults)
        yield url, path, calls


#: Per running lease server: (raw requests seen, faults to inject).
_SERVERS: dict[str, tuple[list[str], dict[str, Any]]] = {}


def _remote(url: str, worker_id: str | None = None, **kw: Any) -> RemoteWorkLease:
    kw.setdefault("hmac_key", HMAC_KEY)
    return RemoteWorkLease(url, API_KEY, worker_id=worker_id, **kw)


def test_remote_lease_follows_the_shared_lease_rules(lease_server):
    url, path, _calls = lease_server
    a = _remote(url, "worker-a", ttl_s=1)
    b = _remote(url, "worker-b", ttl_s=1)

    first = a.claim("crm", "m-1")
    assert first.decision is ClaimDecision.GRANTED and first.fence == 1
    assert a.heartbeat(first)

    blocked = b.claim("crm", "m-1")
    assert blocked.decision is ClaimDecision.WAIT and not blocked.granted
    assert blocked.record is not None and blocked.record.holder == "worker-a"
    # ISO-8601 timestamps from the server read back as epoch seconds.
    assert abs(blocked.record.expires_at - (time.time() + 1)) < 1.0

    time.sleep(1.1)  # a's TTL passes without a heartbeat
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
    assert rec.committed_at is not None and rec.committed_at <= time.time()
    assert a.claim("crm", "m-1").decision is ClaimDecision.SKIP_COMMITTED
    # The server's own file agrees, and holds only the digest of the key.
    local = SharedWorkLease(path).status("crm", a.item_key_digest("m-1"))
    assert local is not None and local.state is LeaseState.COMMITTED
    assert [r.item_key for r in SharedWorkLease(path).records()] == [
        a.item_key_digest("m-1")
    ]


def test_remote_uncertain_save_holds_the_item(lease_server):
    url, _path, _calls = lease_server
    a = _remote(url, "worker-a", ttl_s=1)
    b = _remote(url, "worker-b", ttl_s=1)
    claim = a.claim("crm", "m-2")
    assert a.mark_uncertain(claim, note="submit_in_flight")
    assert not a.release(claim)  # refused while uncertain
    time.sleep(1.1)
    held = b.claim("crm", "m-2")
    assert held.decision is ClaimDecision.HELD_UNCERTAIN
    # wait() runs over the remote status and gives up while it stays uncertain.
    rec = b.wait("crm", "m-2", timeout_s=0.2, poll_s=0.05)
    assert rec is not None and rec.uncertain and rec.note == "submit_in_flight"
    assert a.release(claim, even_if_uncertain=True)
    assert b.claim("crm", "m-2").decision is ClaimDecision.GRANTED


def test_remote_lease_keep_alive_renews_over_http(lease_server):
    url, _path, calls = lease_server
    a = _remote(url, "worker-a", ttl_s=1)
    b = _remote(url, "worker-b", ttl_s=1)
    claim = a.claim("crm", "m-3")
    with a.keep_alive(claim, interval_s=0.2) as lost:
        time.sleep(1.5)
        assert b.claim("crm", "m-3").decision is ClaimDecision.WAIT
    assert not lost.is_set()
    assert calls.count("POST heartbeat") >= 3


def test_remote_lease_without_key_or_server_never_grants(lease_server):
    url, _path, _calls = lease_server
    with pytest.raises(LeaseUnavailable, match="401"):
        RemoteWorkLease(url, None, hmac_key=HMAC_KEY).claim("crm", "m-4")
    gone = RemoteWorkLease(
        "http://127.0.0.1:9", API_KEY, timeout_s=1.0, hmac_key=HMAC_KEY
    )
    with pytest.raises(LeaseUnavailable):
        gone.claim("crm", "m-4")
    fake = LeaseClaim("crm", "0" * 64, gone.worker_id, ClaimDecision.GRANTED, fence=1)
    assert not gone.commit(fake) and not gone.heartbeat(fake)


def test_remote_lease_needs_an_hmac_key(monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_HMAC_KEY", raising=False)
    with pytest.raises(LeaseConfigurationError, match="HMAC"):
        RemoteWorkLease("http://127.0.0.1:9", API_KEY)
    with pytest.raises(LeaseConfigurationError, match="16 bytes"):
        RemoteWorkLease("http://127.0.0.1:9", API_KEY, hmac_key="short")
    monkeypatch.setenv("OPENADAPT_LEASE_HMAC_KEY", HMAC_KEY)
    from_env = RemoteWorkLease("http://127.0.0.1:9", API_KEY)
    explicit = RemoteWorkLease(
        "http://127.0.0.1:9", API_KEY, hmac_key=HMAC_KEY.encode()
    )
    expected = hmac.new(HMAC_KEY.encode(), b"m 1", hashlib.sha256).hexdigest()
    # The digest is of the canonical key, so case and spacing don't matter.
    assert from_env.item_key_digest("  M   1 ") == expected
    assert explicit.item_key_digest("m 1") == expected


def test_remote_lease_refuses_shapes_the_server_refuses():
    with pytest.raises(LeaseConfigurationError, match="ttl_s"):
        RemoteWorkLease("http://h", API_KEY, ttl_s=0.5, hmac_key=HMAC_KEY)
    with pytest.raises(LeaseConfigurationError, match="ttl_s"):
        RemoteWorkLease("http://h", API_KEY, ttl_s=3601, hmac_key=HMAC_KEY)
    with pytest.raises(LeaseConfigurationError, match="worker_id"):
        RemoteWorkLease(
            "http://h", API_KEY, worker_id="ada lovelace", hmac_key=HMAC_KEY
        )
    assert RemoteWorkLease.wire_app("  Members ") == "members"
    with pytest.raises(LeaseConfigurationError, match="lease code"):
        RemoteWorkLease.wire_app("My App!")
    assert lease_note("submit_in_flight") == "submit_in_flight"
    assert lease_note("settling after ACKED submit") == "other"
    assert lease_note("x" * 65) == "other"
    assert lease_note("Ada\n") == "other"


def test_wire_contract_every_request_matches_the_cloud_routes(lease_server):
    """Every body the client sends passes openadapt-cloud's validators, and
    no raw item key appears anywhere on the wire."""
    url, _path, calls = lease_server
    seen, faults = _SERVERS[url]
    a = _remote(url, "worker-a", ttl_s=1)
    raw_key = "Ada Lovelace|1815-12-10"
    claim = a.claim(" CRM ", raw_key)
    assert claim.granted and claim.app == "crm"
    assert ITEM_KEY_RE.fullmatch(claim.item_key)
    assert a.heartbeat(claim, ttl_s=1)
    assert a.mark_uncertain(claim, note="the save of Ada Lovelace is in flight")
    assert a.status("crm", raw_key).note == "other"
    assert a.commit(claim, note="save_verified")
    assert a.status("CRM", raw_key).state is LeaseState.COMMITTED
    assert faults["refused"] == []
    assert {"POST claim", "POST heartbeat", "POST uncertain", "POST commit"} <= set(
        calls
    )
    wire = "\n".join(seen).lower()
    for word in ("ada", "lovelace", "1815"):
        assert word not in wire, word
    # The server's validators do refuse a raw key or a sentence note.
    assert _contract_error("claim", {"app": "crm", "item_key": raw_key, "holder": "w"})
    assert _contract_error(
        "commit",
        {"app": "crm", "item_key": "0" * 64, "holder": "w", "fence": 1, "note": "a b"},
    ) == (422, "note must be a short reason code")
    assert _contract_error(
        "claim", {"app": "crm", "item_key": "0" * 64, "holder": "w", "ttl_s": 0.5}
    )
    assert ISO_RE.fullmatch(_iso(time.time()))


def test_remote_lease_reads_epoch_or_iso_timestamps():
    row = {
        "app": "crm",
        "item_key": "0" * 64,
        "holder": "w",
        "fence": 1,
        "state": "PENDING",
        "uncertain": False,
        "claimed_at": "2026-12-04T15:00:00.000Z",
        "expires_at": 1796396460.5,
        "committed_at": None,
        "note": "",
    }
    rec = RemoteWorkLease._record(row)
    assert rec.claimed_at == datetime(2026, 12, 4, 15, tzinfo=timezone.utc).timestamp()
    assert rec.expires_at == 1796396460.5 and rec.committed_at is None


def test_cut_off_answer_is_unavailable_not_a_crash(lease_server):
    url, _path, _calls = lease_server
    _seen, faults = _SERVERS[url]
    a = _remote(url, "worker-a", ttl_s=5)
    claim = a.claim("crm", "m-5")
    faults["cut_off"].add("commit")
    assert a.commit(claim) is False  # IncompleteRead is caught, not raised


def test_lease_client_never_follows_a_redirect():
    hits: list[str | None] = []

    class Elsewhere(_JsonHandler):
        def do_POST(self) -> None:
            hits.append(self.headers.get("Authorization"))
            self._send(200, {"ok": True})

    for other in _serve(Elsewhere):

        class Redirect(_JsonHandler):
            def do_POST(self) -> None:
                self.send_response(307)
                # A fixed target: no request text goes into a response header.
                self.send_header("Location", other + "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

        for url in _serve(Redirect):
            with pytest.raises(LeaseUnavailable, match="307"):
                _remote(url, "worker-a").claim("crm", "m-6")
            gate = cloud_prepare_gate(url, API_KEY, poll_s=0.01, timeout_s=1.0)
            card = StagedCard("w", "a", "k", "#save", {}, {}, ())
            assert gate(card) is False
    assert hits == []  # the API key never reached the other origin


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
    kw.setdefault("safe_clicks", ("#new",))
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
    monkeypatch.setenv("OPENADAPT_LEASE_HMAC_KEY", HMAC_KEY)
    app = FakeApp()
    compiler = _compiler(tmp_path)

    first = compiler.run(FakeDriver(app), {**_params(1), "name": "Rowan Lovelace 1"})
    assert first.outcome is AutoRunOutcome.VERIFIED and first.agent_calls == 6
    second = compiler.run(FakeDriver(app), {**_params(2), "name": "Rowan Lovelace 2"})
    assert second.outcome is AutoRunOutcome.VERIFIED and second.agent_calls == 0
    again = compiler.run(FakeDriver(app), {**_params(2), "name": "Rowan Lovelace 2"})
    assert again.outcome is AutoRunOutcome.DUPLICATE_SKIPPED
    assert app.save_clicks == 2

    # The claims live on the server; no local lease file was made.
    assert not (tmp_path / "cache" / "lease.sqlite3").exists()
    server = SharedWorkLease(path)
    digest = _remote(url).item_key_digest
    assert {r.item_key for r in server.records()} == {
        digest("m-0001"),
        digest("m-0002"),
    }
    assert all(r.app == "members" for r in server.records())
    assert all(r.state is LeaseState.COMMITTED for r in server.records())
    assert {r.note for r in server.records()} <= {"save_verified", ""}
    assert "POST uncertain" in calls and "POST commit" in calls
    seen, faults = _SERVERS[url]
    assert faults["refused"] == []
    wire = "\n".join(seen).lower()
    # Check non-hex personal strings (given name, surname, record IDs, domain).
    assert all(
        w not in wire for w in ("m-0001", "m-0002", "rowan", "lovelace", "example.org")
    )


def test_explicit_lease_wins_over_the_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_LEASE_URL", "http://127.0.0.1:9")
    local = SharedWorkLease(tmp_path / "mine.sqlite3")
    compiler = _compiler(tmp_path, lease=local)
    assert compiler.run(FakeDriver(FakeApp()), _params(1)).verified
    rec = local.status("members", "m-0001")
    assert rec is not None and rec.state is LeaseState.COMMITTED


def test_unreachable_lease_server_stops_before_the_form(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_LEASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("OPENADAPT_LEASE_HMAC_KEY", HMAC_KEY)
    app = FakeApp()
    result = _compiler(tmp_path).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED
    assert "could not be reached" in result.reason
    assert result.agent_calls == 0 and app.save_clicks == 0


def test_lease_url_without_hmac_key_stops_before_the_form(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_LEASE_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("OPENADAPT_LEASE_HMAC_KEY", raising=False)
    app = FakeApp()
    result = _compiler(tmp_path).run(FakeDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and "HMAC" in result.reason
    assert result.agent_calls == 0 and app.save_clicks == 0


@pytest.mark.parametrize("warm", [False, True])
def test_cut_off_commit_answer_still_reports_the_save(
    tmp_path, lease_server, monkeypatch, warm
):
    """One real save and a commit answer cut off mid-body: the receipt says
    a save was sent and its outcome is unknown, and the record stays held."""
    url, path, _calls = lease_server
    monkeypatch.setenv("OPENADAPT_LEASE_URL", url)
    monkeypatch.setenv("OPENADAPT_API_KEY", API_KEY)
    monkeypatch.setenv("OPENADAPT_LEASE_HMAC_KEY", HMAC_KEY)
    app = FakeApp()
    compiler = _compiler(tmp_path)
    if warm:
        assert compiler.run(FakeDriver(app), _params(1)).compiled
    _SERVERS[url][1]["cut_off"].add("commit")
    result = compiler.run(FakeDriver(app), _params(2))
    assert result.outcome is AutoRunOutcome.STOPPED
    assert app.commits_for("M-0002") == 1
    assert result.submits == 1
    assert result.receipt.dispatched is True
    assert result.receipt.outcome == "uncertain"
    # The server applied the commit; only its answer was cut off. Either way
    # the record is never freed for a second save.
    rec = SharedWorkLease(path).status(
        "members", _remote(url).item_key_digest("m-0002")
    )
    assert rec is not None and rec.state is not LeaseState.RELEASED
    _SERVERS[url][1]["cut_off"].clear()
    again = compiler.run(FakeDriver(app), _params(2))
    assert again.submits == 0 and app.commits_for("M-0002") == 1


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
    # Local identifiers and form words only: never the page's selectors.
    assert out["control_selectors"] == {
        "0": "control_0",
        "1": "control_1",
        "2": "control_2",
    }
    assert out["control_labels"] == {"0": "field 0", "1": "field 1", "2": "field 2"}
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
    clock = iter(range(1000))
    gate = cloud_prepare_gate(
        url, API_KEY, timeout_s=10, sleep=lambda _s: None, clock=lambda: next(clock)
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


def test_gate_refuses_an_approval_after_the_deadline(prepare_server):
    """A one-second deadline, and the approval only arrives at two seconds."""
    url, state = prepare_server
    state["decide"] = "approve"
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += 2.0  # the poll takes longer than the deadline allows

    gate = cloud_prepare_gate(
        url, API_KEY, timeout_s=1.0, poll_s=5.0, sleep=sleep, clock=lambda: now[0]
    )
    card = StagedCard("w", "a", "k", "#save", {}, {}, ())
    assert gate(card) is False
    assert gate.last_status == "timed out while pending"
    assert slept and max(slept) <= 1.0  # the wait is bounded by the time left


def test_card_never_carries_a_typed_literal_or_url_credentials():
    params = {"name": "Ada Lovelace"}
    card = StagedCard(
        workflow_id="new-member",
        app="members",
        item_key="ada lovelace",
        commit_target="#save",
        fields={"#name": "Ada Lovelace", "#plan-platinum": "platinum"},
        params=params,
        steps=(
            ProgramStep("goto", "https://ops:hunter2@crm.example:8443/new"),
            ProgramStep("fill", "#plan-platinum", value="platinum"),
        ),
    )
    out = zero_phi_prepare_card(card, card_id="ac_test")
    blob = json.dumps(out)
    assert "platinum" not in blob and "Ada" not in blob
    assert "hunter2" not in blob and "ops" not in blob
    assert out["portal_origin"] == "https://crm.example:8443"
    assert out["control_labels"]["1"] == "field 1"


def test_gate_does_not_queue_a_card_that_still_shows_a_value(prepare_server):
    url, state = prepare_server
    # The workflow id itself holds the typed value; it is scrubbed, and the
    # final check would refuse the card if anything were left.
    card = StagedCard("ada-lovelace", "a", "k", "#save", {"#n": "Ada"}, {}, ())
    # A fixed card id: a random hex id can hold "ada" by chance.
    out = zero_phi_prepare_card(card, card_id="ac_test")
    assert "ada" not in json.dumps(out).lower().replace("(not sent)", "")
    from openadapt.auto_compile import _card_leaks

    assert _card_leaks({**out, "workflow_summary": "for Ada"}, ["Ada"])
    assert state["bodies"] == []


def test_gate_checks_the_budget_before_the_enqueue(prepare_server):
    """A zero-second gate sends no request at all, and the enqueue's own
    timeout is bounded by the time left."""
    url, state = prepare_server
    card = StagedCard("w", "a", "k", "#save", {}, {}, ())
    gate = cloud_prepare_gate(url, API_KEY, timeout_s=0.0, request_timeout_s=10.0)
    assert gate(card) is False
    assert gate.last_status.startswith("not queued: timed out")
    assert state["bodies"] == []

    timeouts: list[float] = []
    bounded = cloud_prepare_gate(
        url, API_KEY, timeout_s=0.5, request_timeout_s=10.0, poll_s=0.01
    )
    real_call = bounded._call

    def call(u: str, body: Any = None, *, timeout_s: float) -> Any:
        timeouts.append(timeout_s)
        return real_call(u, body, timeout_s=timeout_s)

    bounded._call = call
    bounded(card)
    assert timeouts and max(timeouts) <= 0.5


def test_gate_never_waits_longer_than_the_budget_left():
    """With 0.4 ms left, neither request may wait 1 ms."""
    card = StagedCard("w", "a", "k", "#save", {}, {}, ())
    times = iter([0.0])
    gate = cloud_prepare_gate(
        "http://127.0.0.1:9", API_KEY, timeout_s=1.0, clock=lambda: next(times, 0.9996)
    )
    timeouts: list[float] = []

    def call(u: str, body: Any = None, *, timeout_s: float) -> Any:
        timeouts.append(timeout_s)
        if body is not None:
            return {"accepted": True}
        return {"card_id": gate.last_card_id, "status": "rejected"}

    gate._call = call
    assert gate(card) is False
    assert len(timeouts) == 2 and max(timeouts) <= 0.0004 + 1e-9


def test_fenced_calls_send_nothing_for_a_claim_this_client_did_not_grant(tmp_path):
    """A ``SharedWorkLease`` claim has the same type as a remote one but holds
    the plain item key; it must not reach the wire."""
    sent: list[Any] = []
    remote = RemoteWorkLease("http://127.0.0.1:9", API_KEY, hmac_key=HMAC_KEY)
    remote._request = lambda *a, **k: sent.append((a, k)) or (200, {"ok": True})
    local = SharedWorkLease(tmp_path / "lease.sqlite3", worker_id=remote.worker_id)
    claim = local.claim("crm", "ada lovelace m-0001")
    assert claim.granted and claim.item_key == "ada lovelace m-0001"

    assert remote.heartbeat(claim) is False
    assert remote.commit(claim) is False
    assert remote.release(claim) is False
    assert remote.mark_uncertain(claim) is False
    # A digest-shaped key this client never granted is refused too.
    forged = LeaseClaim(
        "crm", "a" * 64, remote.worker_id, ClaimDecision.GRANTED, fence=1
    )
    assert remote.heartbeat(forged) is False
    assert sent == []


def test_fenced_calls_work_for_a_claim_this_client_granted(lease_server):
    url, _path, calls = lease_server
    remote = RemoteWorkLease(url, API_KEY, hmac_key=HMAC_KEY)
    claim = remote.claim("crm", "m-9")
    assert claim.granted and remote.heartbeat(claim) and remote.commit(claim)
    # The ended claim is forgotten: nothing more is sent for it.
    before = len(calls)
    assert remote.heartbeat(claim) is False and len(calls) == before
