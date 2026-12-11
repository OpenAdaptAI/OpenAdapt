"""``openadapt prepare serve``: loopback only, and only the decision leaves.

The live tests run the real server on 127.0.0.1 with an ephemeral port and
talk to it with ``http.client`` (no proxy). The patient data is made up.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt import local_prepare as lp

PATIENT = "Jane Q. Testpatient"
MRN = "MRN-48213377"
SSN = "123-45-6789"
NOTE = "Hx of type 2 diabetes; metformin 500 mg BID"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-unredacted-screenshot-" * 8


class _Signer:
    def __init__(self) -> None:
        self._key = Ed25519PrivateKey.generate()
        self.key_id = "test-key"

    def sign(self, payload: bytes) -> bytes:
        return self._key.sign(payload)

    def verify(self, signature: bytes, payload: bytes) -> None:
        self._key.public_key().verify(signature, payload)


def _card(root: Path) -> str:
    return lp.add_card(
        root,
        title=f"Update allergies for {PATIENT}",
        summary=f"{MRN}; SSN {SSN}",
        fields=[
            {"label": "Patient", "before": PATIENT, "after": PATIENT},
            {"label": "Clinical note", "before": "", "after": NOTE},
        ],
        screenshot_png=PNG,
    )


def _phi_markers() -> list[bytes]:
    return [
        PATIENT.encode(),
        MRN.encode(),
        SSN.encode(),
        NOTE.encode(),
        b"Testpatient",
        PNG,
        base64.b64encode(PNG),
        b"synthetic-unredacted-screenshot",
    ]


def _assert_no_phi(data: bytes) -> None:
    for marker in _phi_markers():
        assert marker not in data, marker


# --- binding ------------------------------------------------------------------


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "192.168.1.5", "::", "10.0.0.2", "localhost", "example.com"]
)
def test_non_loopback_bind_is_refused(tmp_path: Path, host: str) -> None:
    with pytest.raises(ValueError, match="refusing to serve"):
        lp.validate_loopback_host(host)
    with pytest.raises(ValueError, match="refusing to serve"):
        lp.LocalPrepareServer(tmp_path, host=host, port=0, signer=_Signer())
    assert not (tmp_path / "cards").exists()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "127.0.0.2"])
def test_loopback_hosts_are_accepted(host: str) -> None:
    assert lp.validate_loopback_host(host)


def test_cli_refuses_a_lan_address(tmp_path: Path) -> None:
    from openadapt.cli import main

    result = CliRunner().invoke(
        main, ["prepare", "serve", "--dir", str(tmp_path), "--host", "0.0.0.0"]
    )
    assert result.exit_code != 0
    assert "refusing to serve" in result.output


# --- the store and the payload --------------------------------------------------


def test_cards_and_directories_are_private(tmp_path: Path) -> None:
    root = tmp_path / "prepare"
    card_id = _card(root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for name in (f"{card_id}.json", f"{card_id}.png"):
        assert stat.S_IMODE((root / "cards" / name).stat().st_mode) == 0o600


def test_a_card_readable_by_others_is_skipped(tmp_path: Path) -> None:
    card_id = _card(tmp_path)
    os.chmod(tmp_path / "cards" / f"{card_id}.json", 0o644)
    assert lp.PrepareStore(tmp_path).pending() == []


def test_a_symlinked_card_is_skipped(tmp_path: Path) -> None:
    card_id = _card(tmp_path / "elsewhere")
    cards = tmp_path / "root" / "cards"
    cards.mkdir(parents=True)
    (cards / f"{card_id}.json").symlink_to(
        tmp_path / "elsewhere" / "cards" / f"{card_id}.json"
    )
    assert lp.PrepareStore(tmp_path / "root").pending() == []


def test_sync_payload_has_exactly_the_allowed_fields(tmp_path: Path) -> None:
    card_id = _card(tmp_path)
    store = lp.PrepareStore(tmp_path)
    resolution, payload = store.resolve(
        card_id, "approved", "clinic_staff", signer=_Signer()
    )
    assert set(payload) == lp.SYNC_KEYS
    assert payload["zero_phi"] is True
    assert payload["card_id"] == card_id
    _assert_no_phi(json.dumps(payload).encode())
    _assert_no_phi(json.dumps(resolution).encode())
    outbox = (tmp_path / "outbox" / f"{card_id}.json").read_bytes()
    assert json.loads(outbox) == payload
    _assert_no_phi(outbox)


@pytest.mark.parametrize(
    "extra",
    [
        {"patient_name": PATIENT},
        {"screenshot": base64.b64encode(PNG).decode()},
        {"fields": [{"label": "MRN", "after": MRN}]},
    ],
)
def test_payload_check_refuses_any_extra_key(extra: dict[str, Any]) -> None:
    payload = lp.build_sync_payload(
        card_id="0b8f6a3e-6f39-4a4b-9a1e-2f1d1c3b4a5d",
        decision="approved",
        actor_role="clinic_staff",
        decided_at="2026-12-12T10:00:00Z",
        evidence_sha256="a" * 64,
    )
    with pytest.raises(lp.ZeroPhiPayloadError):
        lp.assert_zero_phi_sync_payload({**payload, **extra})


@pytest.mark.parametrize(
    "key,value",
    [
        ("actor_role", PATIENT),
        ("actor_role", "Dr Smith"),
        ("decision", "maybe"),
        ("card_id", MRN),
        ("decided_at", f"2026-12-12 {SSN}"),
        ("evidence_sha256", NOTE),
        ("zero_phi", "true"),
    ],
)
def test_payload_check_refuses_free_text_values(key: str, value: Any) -> None:
    payload = {
        "card_id": "0b8f6a3e-6f39-4a4b-9a1e-2f1d1c3b4a5d",
        "decision": "approved",
        "actor_role": "clinic_staff",
        "decided_at": "2026-12-12T10:00:00Z",
        "evidence_sha256": "a" * 64,
        "zero_phi": True,
        key: value,
    }
    with pytest.raises(lp.ZeroPhiPayloadError):
        lp.assert_zero_phi_sync_payload(payload)


def test_resolution_is_signed_and_bound_to_the_evidence(tmp_path: Path) -> None:
    card_id = _card(tmp_path)
    signer = _Signer()
    resolution, payload = lp.PrepareStore(tmp_path).resolve(
        card_id, "rejected", "nurse", signer=signer
    )
    body = {
        k: v for k, v in resolution.items() if k not in ("signature", "signer_key_id")
    }
    signer.verify(
        base64.b64decode(resolution["signature"]),
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
    )
    raw = (tmp_path / "cards" / f"{card_id}.json").read_bytes()
    assert payload["evidence_sha256"] == lp.evidence_sha256(raw, PNG)
    assert lp.evidence_sha256(raw, PNG + b"x") != payload["evidence_sha256"]
    path = tmp_path / "resolutions" / f"{card_id}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_card_resolves_once(tmp_path: Path) -> None:
    card_id = _card(tmp_path)
    store = lp.PrepareStore(tmp_path)
    store.resolve(card_id, "approved", "clinic_staff", signer=_Signer())
    with pytest.raises(lp.PrepareError) as info:
        store.resolve(card_id, "rejected", "clinic_staff", signer=_Signer())
    assert info.value.status == 409
    assert store.pending() == []


def test_unknown_or_path_like_card_ids_are_refused(tmp_path: Path) -> None:
    store = lp.PrepareStore(tmp_path)
    for card_id in ("../../etc/passwd", "not-a-uuid", "0" * 36):
        with pytest.raises(lp.PrepareError):
            store.resolve(card_id, "approved", "clinic_staff", signer=_Signer())


# --- the live server -------------------------------------------------------------


class _Cloud:
    """A loopback stand-in for the cloud; it keeps every request body."""

    def __init__(self) -> None:
        bodies: list[bytes] = []
        self.bodies = bodies

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def cloud() -> Iterator[_Cloud]:
    server = _Cloud()
    yield server
    server.close()


@pytest.fixture
def served(tmp_path: Path, cloud: _Cloud) -> Iterator[lp.LocalPrepareServer]:
    server = lp.LocalPrepareServer(
        tmp_path, host="127.0.0.1", port=0, signer=_Signer(), cloud_url=cloud.url
    ).start()
    yield server
    server.close()


def _request(
    server: lp.LocalPrepareServer,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    data = None if body is None else json.dumps(body).encode()
    sent = {"Content-Type": "application/json"} if data is not None else {}
    sent.update(headers or {})
    try:
        conn.request(method, path, body=data, headers=sent)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def _token(server: lp.LocalPrepareServer) -> dict[str, str]:
    return {"X-CSRF-Token": server.csrf_token}


def test_page_renders_self_contained_with_csp(served: lp.LocalPrepareServer) -> None:
    status, headers, body = _request(
        served, "GET", f"/prepare?session={served.csrf_token}"
    )
    assert status == 200
    csp = headers["Content-Security-Policy"]
    assert csp.startswith("default-src 'self' 'unsafe-inline'; img-src 'self' data:")
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Cache-Control"] == "no-store"
    page = body.decode()
    assert "<title>Prepare cards on this computer</title>" in page
    assert served.csrf_token in page
    for outside in ("http://", "https://", "//cdn", "<link", 'src="http'):
        assert outside not in page


def test_page_needs_the_session_token(served: lp.LocalPrepareServer) -> None:
    status, _, body = _request(served, "GET", "/prepare")
    assert status == 403
    assert served.csrf_token.encode() not in body
    status, _, _ = _request(served, "GET", "/prepare?session=wrong")
    assert status == 403


def test_api_cards_lists_full_detail_locally(
    served: lp.LocalPrepareServer, tmp_path: Path
) -> None:
    card_id = _card(tmp_path)
    status, _, body = _request(served, "GET", "/api/cards", headers=_token(served))
    assert status == 200
    (card,) = json.loads(body)["cards"]
    assert card["card_id"] == card_id
    assert PATIENT in card["title"]
    assert (
        card["screenshot"] == "data:image/png;base64," + base64.b64encode(PNG).decode()
    )
    status, _, _ = _request(served, "GET", "/api/cards")
    assert status == 403


def test_a_foreign_host_header_is_refused(served: lp.LocalPrepareServer) -> None:
    # A DNS-rebinding page reaches the port under its own host name.
    for host in ("attacker.example:%d" % served.port, "192.168.1.5:%d" % served.port):
        status, _, _ = _request(
            served, "GET", "/api/cards", headers={**_token(served), "Host": host}
        )
        assert status == 403


def test_post_needs_a_valid_csrf_token(
    served: lp.LocalPrepareServer, tmp_path: Path
) -> None:
    card_id = _card(tmp_path)
    path = f"/api/cards/{card_id}/resolve"
    for headers in ({}, {"X-CSRF-Token": "forged"}):
        status, _, _ = _request(
            served, "POST", path, body={"decision": "approved"}, headers=headers
        )
        assert status == 403
    status, _, _ = _request(
        served,
        "POST",
        path,
        body={"decision": "approved"},
        headers={**_token(served), "Origin": "https://attacker.example"},
    )
    assert status == 403
    assert not (tmp_path / "resolutions" / f"{card_id}.json").exists()


def test_approve_records_locally_and_syncs_zero_phi(
    served: lp.LocalPrepareServer, tmp_path: Path, cloud: _Cloud
) -> None:
    card_id = _card(tmp_path)
    status, _, body = _request(
        served,
        "POST",
        f"/api/cards/{card_id}/resolve",
        body={"decision": "approved"},
        headers={**_token(served), "Origin": f"http://127.0.0.1:{served.port}"},
    )
    assert status == 200, body
    result = json.loads(body)
    assert result["synced"] == {"posted": True, "status": 202}
    payload = result["sync_payload"]
    assert set(payload) == lp.SYNC_KEYS
    assert payload["decision"] == "approved"
    assert payload["actor_role"] == "clinic_staff"

    local = json.loads((tmp_path / "resolutions" / f"{card_id}.json").read_bytes())
    assert local["decision"] == "approved"
    assert local["signature"]

    (sent,) = cloud.bodies
    assert json.loads(sent) == payload
    _assert_no_phi(sent)

    status, _, body = _request(served, "GET", "/api/cards", headers=_token(served))
    assert json.loads(body)["cards"] == []
    status, _, _ = _request(
        served,
        "POST",
        f"/api/cards/{card_id}/resolve",
        body={"decision": "rejected"},
        headers=_token(served),
    )
    assert status == 409


def test_reject_with_a_free_text_role_is_refused(
    served: lp.LocalPrepareServer, tmp_path: Path, cloud: _Cloud
) -> None:
    card_id = _card(tmp_path)
    status, _, _ = _request(
        served,
        "POST",
        f"/api/cards/{card_id}/resolve",
        body={"decision": "rejected", "actor_role": PATIENT},
        headers=_token(served),
    )
    assert status == 400
    assert cloud.bodies == []


def test_a_failed_post_keeps_the_local_record(tmp_path: Path) -> None:
    def down(payload: Any) -> int:
        raise ConnectionError("cloud unreachable")

    server = lp.LocalPrepareServer(
        tmp_path, port=0, signer=_Signer(), poster=down
    ).start()
    try:
        card_id = _card(tmp_path)
        status, _, body = _request(
            server,
            "POST",
            f"/api/cards/{card_id}/resolve",
            body={"decision": "rejected"},
            headers=_token(server),
        )
    finally:
        server.close()
    assert status == 200
    assert json.loads(body)["synced"] == {
        "posted": False,
        "reason": "ConnectionError",
    }
    assert (tmp_path / "resolutions" / f"{card_id}.json").exists()


def test_no_cloud_means_no_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(lp.CLOUD_URL_ENV, raising=False)
    server = lp.LocalPrepareServer(tmp_path, port=0, signer=_Signer())
    try:
        assert server.sync({}) == {"posted": False, "reason": "no cloud configured"}
    finally:
        server.close()


def test_post_refuses_plain_http_to_a_remote_host() -> None:
    payload = lp.build_sync_payload(
        card_id="0b8f6a3e-6f39-4a4b-9a1e-2f1d1c3b4a5d",
        decision="approved",
        actor_role="clinic_staff",
        decided_at="2026-12-12T10:00:00Z",
        evidence_sha256="a" * 64,
    )
    with pytest.raises(ValueError, match="https"):
        lp.post_sync_payload(payload, "http://cloud.example")


def test_ipv6_loopback_serves(tmp_path: Path) -> None:
    try:
        server = lp.LocalPrepareServer(tmp_path, host="::1", port=0, signer=_Signer())
    except OSError:
        pytest.skip("no IPv6 loopback here")
    server.start()
    try:
        conn = http.client.HTTPConnection("::1", server.port, timeout=10)
        conn.request("GET", f"/prepare?session={server.csrf_token}")
        assert conn.getresponse().status == 200
        conn.close()
    finally:
        server.close()
