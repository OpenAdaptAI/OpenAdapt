"""Tests for openadapt.local_peer_relay (Magic-Wormhole-style local-LAN encryption + egress guard)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.local_peer_relay import (
    EncryptedEnvelope,
    assert_local_lan_only,
    decrypt_from_local_peer,
    encrypt_for_local_peer,
    generate_pairing_code,
)
from openadapt.wrap_sdk import WrapBlockedError, WrapLedger, verify_wrap_receipt, wrap


def test_generate_pairing_code_format() -> None:
    code = generate_pairing_code()
    # 128-bit base32 secret grouped into chunks (26 alphanumeric chars + hyphens)
    raw = code.replace("-", "")
    assert len(raw) >= 26
    assert re.fullmatch(r"[A-Z2-7-]+", code)


def test_encrypt_decrypt_roundtrip_and_tamper_rejection() -> None:
    code = generate_pairing_code()
    payload = {"doc_id": "SYN-101", "text": "Redacted synthetic text"}
    env = encrypt_for_local_peer(payload, code)

    assert "SYN-101" not in env.ciphertext_b64
    assert decrypt_from_local_peer(EncryptedEnvelope.from_dict(env.to_dict()), code) == payload

    with pytest.raises(InvalidTag):
        decrypt_from_local_peer(env, "99-wrong-code")

    tampered = EncryptedEnvelope(
        salt_b64=env.salt_b64,
        nonce_b64=env.nonce_b64,
        ciphertext_b64=env.ciphertext_b64,
        aad="tampered-aad",
    )
    with pytest.raises(InvalidTag):
        decrypt_from_local_peer(tampered, code)


@pytest.mark.parametrize(
    "url,expected_host",
    [
        ("https://127.0.0.1:8443/v1", "127.0.0.1"),
        ("http://localhost:8000", "localhost"),
        ("https://192.168.1.42:8443/v1", "192.168.1.42"),
        ("https://10.0.4.15:8443/v1", "10.0.4.15"),
        ("https://mac-studio.local:8443/v1", "mac-studio.local"),
    ],
)
def test_assert_local_lan_only_allows_private_hosts(url: str, expected_host: str) -> None:
    assert assert_local_lan_only(url) == expected_host


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1/chat/completions",
        "https://8.8.8.8:443/v1",
        "https://example.com/ingest",
        "",
    ],
)
def test_assert_local_lan_only_blocks_public_hosts(url: str) -> None:
    with pytest.raises(WrapBlockedError):
        assert_local_lan_only(url)


def test_end_to_end_wrapped_local_peer_with_ed25519_receipt(tmp_path: Path) -> None:
    host = assert_local_lan_only("https://192.168.1.42:8443/v1/local")
    code = generate_pairing_code()
    env = encrypt_for_local_peer({"text": "synthetic"}, code)
    dec = decrypt_from_local_peer(env, code)

    digest = hashlib.sha256(dec["text"].encode("utf-8")).hexdigest()[:16]
    priv = Ed25519PrivateKey.generate()
    ledger = WrapLedger(tmp_path / "ledger.sqlite3")

    wrapped = wrap(
        lambda *, endpoint_host, payload_sha256: {
            "endpoint_host": endpoint_host,
            "payload_sha256": payload_sha256,
            "cloud_bytes_sent": 0,
        },
        name="local_peer_test",
        pinned={"endpoint_host": host, "payload_sha256": digest},
        identity_keys=("endpoint_host", "payload_sha256"),
        check=lambda out, *a, **kw: out["cloud_bytes_sent"] == 0,
        checked_how="caller_check",
        ledger=ledger,
        return_receipt=True,
        signing_key=priv,
    )
    res = wrapped(endpoint_host=host, payload_sha256=digest)
    assert str(res.receipt.outcome) == "confirmed"
    assert verify_wrap_receipt(res.receipt, trusted_keys=[priv.public_key()]) is True


def test_assert_local_lan_only_tailscale_opt_in() -> None:
    # Tailscale CGNAT and *.ts.net are BLOCKED by default
    with pytest.raises(WrapBlockedError):
        assert_local_lan_only("https://100.64.1.20:8443/v1")
    with pytest.raises(WrapBlockedError):
        assert_local_lan_only("https://macbook-pro.tail1234.ts.net:8443/v1")

    # Explicitly opting in permits authorized Tailscale tailnet hosts
    assert assert_local_lan_only("https://100.64.1.20:8443/v1", allow_tailscale=True) == "100.64.1.20"
    assert (
        assert_local_lan_only("https://macbook-pro.tail1234.ts.net:8443/v1", allow_tailscale=True)
        == "macbook-pro.tail1234.ts.net"
    )

    # Public hosts remain BLOCKED even with allow_tailscale=True
    with pytest.raises(WrapBlockedError):
        assert_local_lan_only("https://api.openai.com/v1", allow_tailscale=True)
    with pytest.raises(WrapBlockedError):
        assert_local_lan_only("https://8.8.8.8:443/v1", allow_tailscale=True)
