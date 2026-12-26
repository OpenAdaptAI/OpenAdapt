"""Zero-egress local-LAN encrypted peer relay (Magic-Wormhole-style pairing + X25519 PFS).

Provides a lightweight, authenticated encryption envelope and forward-secret
session layer for transferring payloads and screen frames between authorized
local devices on a private LAN (e.g., a low-power workstation and a local
Apple Silicon / on-prem VLM appliance) with:

- Ephemeral human-readable pairing codes (e.g., ``42-anchor-pulse``).
- Forward-secret **X25519** Diffie-Hellman handshake authenticated by an
  HMAC-SHA256 proof derived from the pairing code (``scrypt`` + ``HKDF-SHA256``),
  so a passive LAN observer cannot decrypt sessions even if the pairing code
  is later compromised.
- Domain-separated AEAD (AES-256-GCM) with monotonic sequence numbers to block
  replay and tampering.
- Fail-closed RFC 1918 / loopback / ``.local`` egress guard refusing any public
  internet endpoint.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import secrets
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from openadapt.wrap_sdk import WrapBlockedError

__all__ = [
    "DEFAULT_AAD",
    "EncryptedEnvelope",
    "SessionCipher",
    "assert_local_lan_only",
    "compute_pairing_mac",
    "decrypt_from_local_peer",
    "derive_x25519_session_key",
    "encrypt_for_local_peer",
    "generate_pairing_code",
    "generate_x25519_keypair",
    "verify_pairing_mac",
]

DEFAULT_AAD = "openadapt.local_peer_relay/v1"
HANDSHAKE_INFO = b"openadapt.local_peer_relay.x25519/v1"

_PAIRING_WORDS: tuple[str, ...] = (
    "anchor",
    "beacon",
    "cipher",
    "delta",
    "ember",
    "falcon",
    "harbor",
    "ledger",
    "matrix",
    "orbit",
    "pulse",
    "quartz",
    "relay",
    "signal",
    "vector",
    "zenith",
)


@dataclass(frozen=True)
class EncryptedEnvelope:
    """Authenticated AES-256-GCM envelope."""

    salt_b64: str
    nonce_b64: str
    ciphertext_b64: str
    aad: str = DEFAULT_AAD
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "salt_b64": self.salt_b64,
            "nonce_b64": self.nonce_b64,
            "ciphertext_b64": self.ciphertext_b64,
            "aad": self.aad,
            "seq": self.seq,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EncryptedEnvelope:
        return cls(
            salt_b64=str(data["salt_b64"]),
            nonce_b64=str(data["nonce_b64"]),
            ciphertext_b64=str(data["ciphertext_b64"]),
            aad=str(data.get("aad", DEFAULT_AAD)),
            seq=int(data.get("seq", 0)),
        )


def generate_pairing_code() -> str:
    """Generate a Magic-Wormhole-style one-time pairing code (e.g. ``42-anchor-pulse``)."""
    num = secrets.randbelow(90) + 10
    w1 = secrets.choice(_PAIRING_WORDS)
    w2 = secrets.choice(_PAIRING_WORDS)
    return f"{num}-{w1}-{w2}"


_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def assert_local_lan_only(endpoint_url: str, *, allow_tailscale: bool = False) -> str:
    """Fail-closed egress guard: allow only loopback, RFC 1918 private IPs, or ``.local`` mDNS hosts.

    When ``allow_tailscale=True`` is explicitly enabled for an authorized
    Tailscale tailnet, also permits RFC 6598 CGNAT (``100.64.0.0/10``) and
    ``*.ts.net`` MagicDNS hostnames while continuing to block public hosts.
    """
    parsed = urlparse(endpoint_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise WrapBlockedError(
            f"Invalid local peer endpoint URL: {endpoint_url!r}",
            code="invalid_local_endpoint",
        )
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return host
    if allow_tailscale and host.endswith(".ts.net"):
        return host
    try:
        ip = ipaddress.ip_address(host)
        if allow_tailscale and isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT:
            return host
        if (ip.is_private or ip.is_loopback or ip.is_link_local) and not (
            isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT
        ):
            return host
    except ValueError:
        pass
    raise WrapBlockedError(
        f"Zero-egress LAN policy blocked outbound endpoint {endpoint_url!r}; "
        "only loopback, RFC 1918 private LAN IPs, or .local hosts are permitted"
        + (" (or authorized Tailscale 100.64.0.0/10 / *.ts.net)" if allow_tailscale else "")
        + ".",
        code="public_egress_blocked",
    )


def _derive_key(pairing_code: str, salt: bytes) -> bytes:
    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    return kdf.derive(pairing_code.encode("utf-8"))


def encrypt_for_local_peer(
    payload: dict[str, Any],
    pairing_code: str,
    *,
    aad: str = DEFAULT_AAD,
) -> EncryptedEnvelope:
    """Encrypt a JSON-serializable payload with AES-256-GCM using a one-time pairing code."""
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(pairing_code, salt)
    plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad.encode("utf-8"))
    return EncryptedEnvelope(
        salt_b64=base64.b64encode(salt).decode("ascii"),
        nonce_b64=base64.b64encode(nonce).decode("ascii"),
        ciphertext_b64=base64.b64encode(ciphertext).decode("ascii"),
        aad=aad,
    )


def decrypt_from_local_peer(envelope: EncryptedEnvelope, pairing_code: str) -> dict[str, Any]:
    """Decrypt and authenticate an ``EncryptedEnvelope``; raises ``InvalidTag`` on mismatch/tampering."""
    salt = base64.b64decode(envelope.salt_b64)
    nonce = base64.b64decode(envelope.nonce_b64)
    ciphertext = base64.b64decode(envelope.ciphertext_b64)
    key = _derive_key(pairing_code, salt)
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, envelope.aad.encode("utf-8"))
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Decrypted peer payload must be a JSON object")
    return data


# --- Forward-Secret X25519 Handshake & Replay-Protected Session Cipher ---


def generate_x25519_keypair() -> tuple[X25519PrivateKey, str]:
    """Return an ephemeral X25519 private key and its base64-encoded 32-byte raw public key."""
    priv = X25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, base64.b64encode(pub_raw).decode("ascii")


def compute_pairing_mac(pairing_code: str, salt: bytes, pub_b64: str, role: str) -> str:
    """Authenticate an X25519 public key using a scrypt-derived key from the one-time pairing code."""
    auth_key = _derive_key(pairing_code, salt)
    msg = f"{role}:{pub_b64}".encode("utf-8")
    return base64.b64encode(hmac.new(auth_key, msg, sha256).digest()).decode("ascii")


def verify_pairing_mac(pairing_code: str, salt: bytes, pub_b64: str, role: str, mac_b64: str) -> bool:
    expected = compute_pairing_mac(pairing_code, salt, pub_b64, role)
    return hmac.compare_digest(expected, mac_b64)


def derive_x25519_session_key(
    my_private_key: X25519PrivateKey,
    peer_pub_b64: str,
    salt: bytes,
) -> bytes:
    """Derive a forward-secret 256-bit AES-GCM session key via X25519 + HKDF-SHA256."""
    peer_pub = X25519PublicKey.from_public_bytes(base64.b64decode(peer_pub_b64))
    shared_secret = my_private_key.exchange(peer_pub)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=HANDSHAKE_INFO,
    ).derive(shared_secret)


class SessionCipher:
    """Replay-protected AES-256-GCM session cipher bound to a forward-secret X25519 session key."""

    def __init__(self, session_key: bytes, session_id: str) -> None:
        self._aead = AESGCM(session_key)
        self.session_id = session_id
        self._send_seq = 0
        self._recv_high_water = 0

    def encrypt(self, payload: dict[str, Any], *, direction: str) -> EncryptedEnvelope:
        self._send_seq += 1
        seq = self._send_seq
        nonce = os.urandom(12)
        aad = f"{DEFAULT_AAD}:{self.session_id}:{direction}:{seq}"
        pt = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ct = self._aead.encrypt(nonce, pt, aad.encode("utf-8"))
        return EncryptedEnvelope(
            salt_b64="",
            nonce_b64=base64.b64encode(nonce).decode("ascii"),
            ciphertext_b64=base64.b64encode(ct).decode("ascii"),
            aad=aad,
            seq=seq,
        )

    def decrypt(self, envelope: EncryptedEnvelope, *, expected_direction: str) -> dict[str, Any]:
        if envelope.seq <= self._recv_high_water:
            raise WrapBlockedError(
                f"Replay detected on session {self.session_id}: seq={envelope.seq} <= {self._recv_high_water}",
                code="session_replay_blocked",
            )
        expected_aad = f"{DEFAULT_AAD}:{self.session_id}:{expected_direction}:{envelope.seq}"
        if envelope.aad != expected_aad:
            raise WrapBlockedError("Session AAD mismatch", code="session_aad_mismatch")
        nonce = base64.b64decode(envelope.nonce_b64)
        ct = base64.b64decode(envelope.ciphertext_b64)
        pt = self._aead.decrypt(nonce, ct, expected_aad.encode("utf-8"))
        self._recv_high_water = envelope.seq
        data = json.loads(pt.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Decrypted session payload must be a JSON object")
        return data
