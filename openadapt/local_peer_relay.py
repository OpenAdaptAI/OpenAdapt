"""Zero-egress local-LAN encrypted peer relay (Magic-Wormhole-style pairing).

Provides a lightweight, authenticated encryption envelope for transferring
payloads between authorized local devices on a private LAN (e.g., a workstation
and a local Apple Silicon / on-prem VLM appliance) with:

- Ephemeral human-readable pairing codes (e.g., ``42-anchor-pulse``) stretched
  via ``scrypt`` into a 256-bit AES-GCM key.
- Domain-separated AEAD (AES-256-GCM) so wrong pairing codes or tampered
  envelopes fail closed.
- Fail-closed RFC 1918 / loopback / ``.local`` egress guard refusing any public
  internet endpoint.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from openadapt.wrap_sdk import WrapBlockedError

__all__ = [
    "DEFAULT_AAD",
    "EncryptedEnvelope",
    "assert_local_lan_only",
    "decrypt_from_local_peer",
    "encrypt_for_local_peer",
    "generate_pairing_code",
]

DEFAULT_AAD = "openadapt.local_peer_relay/v1"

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
    """Authenticated AES-256-GCM envelope derived from a one-time pairing code."""

    salt_b64: str
    nonce_b64: str
    ciphertext_b64: str
    aad: str = DEFAULT_AAD

    def to_dict(self) -> dict[str, str]:
        return {
            "salt_b64": self.salt_b64,
            "nonce_b64": self.nonce_b64,
            "ciphertext_b64": self.ciphertext_b64,
            "aad": self.aad,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EncryptedEnvelope:
        return cls(
            salt_b64=str(data["salt_b64"]),
            nonce_b64=str(data["nonce_b64"]),
            ciphertext_b64=str(data["ciphertext_b64"]),
            aad=str(data.get("aad", DEFAULT_AAD)),
        )


def generate_pairing_code() -> str:
    """Generate a Magic-Wormhole-style one-time pairing code (e.g. ``42-anchor-pulse``)."""
    num = secrets.randbelow(90) + 10
    w1 = secrets.choice(_PAIRING_WORDS)
    w2 = secrets.choice(_PAIRING_WORDS)
    return f"{num}-{w1}-{w2}"


def assert_local_lan_only(endpoint_url: str) -> str:
    """Fail-closed egress guard: allow only loopback, RFC 1918 private IPs, or ``.local`` mDNS hosts."""
    parsed = urlparse(endpoint_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise WrapBlockedError(
            f"Invalid local peer endpoint URL: {endpoint_url!r}",
            code="invalid_local_endpoint",
        )
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return host
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return host
    except ValueError:
        pass
    raise WrapBlockedError(
        f"Zero-egress LAN policy blocked outbound public endpoint {endpoint_url!r}; "
        "only loopback, RFC 1918 private LAN IPs, or .local hosts are permitted.",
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
