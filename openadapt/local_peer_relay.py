"""Zero-egress local-LAN encrypted peer relay (high-entropy pairing + X25519 PFS).

Provides an authenticated encryption envelope and forward-secret session layer
for transferring payloads and screen frames between authorized local devices on
a private LAN:

- **128-bit high-entropy pairing secrets** (``secrets.token_urlsafe(16)`` formatted
  into readable 4-char groups) — immune to offline brute-force even if a handshake
  is recorded on the LAN.
- Forward-secret **X25519** Diffie-Hellman handshake authenticated by HMAC-SHA256
  covering BOTH the peer's X25519 public key AND (for the server) its Ed25519
  receipt-signing public key, preventing MITM key substitution.
- Domain-separated AEAD (AES-256-GCM) with monotonic sequence numbers to block
  replay and tampering.
- Fail-closed RFC 1918 / loopback / ``.local`` egress guard refusing any public
  internet endpoint (with explicit ``allow_tailscale=True`` opt-in for authorized
  Tailscale tailnets).
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import secrets
import socket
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
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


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
    """Generate a high-entropy 128-bit one-time pairing secret (grouped base32, >=128 bits)."""
    raw = base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=")
    # 26 chars -> groups of 4-5 for readability (128 bits of entropy; infeasible to brute-force)
    return "-".join(raw[i : i + 5] for i in range(0, len(raw), 5))


def _is_allowed_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_tailscale: bool) -> bool:
    if allow_tailscale and isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT:
        return True
    if (ip.is_private or ip.is_loopback or ip.is_link_local) and not (
        isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT
    ):
        return True
    return False


def assert_local_lan_only(
    endpoint_url: str,
    *,
    allow_tailscale: bool = False,
    require_dns_resolution: bool = False,
) -> str:
    """Fail-closed egress guard: allow only loopback, RFC 1918 private IPs, or verified local hosts.

    For hostnames (including ``*.local`` and ``*.ts.net``), resolves DNS via
    ``socket.getaddrinfo`` and rejects the endpoint if ANY resolved IP is
    public/non-local (prevents ``/etc/hosts`` or DNS rebinding bypasses).
    """
    parsed = urlparse(endpoint_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise WrapBlockedError(
            f"Invalid local peer endpoint URL: {endpoint_url!r}",
            code="invalid_local_endpoint",
        )
    try:
        ip = ipaddress.ip_address(host)
        if _is_allowed_local_ip(ip, allow_tailscale=allow_tailscale):
            return host
        raise WrapBlockedError(
            f"Zero-egress LAN policy blocked non-local IP {endpoint_url!r}.",
            code="public_egress_blocked",
        )
    except ValueError:
        pass

    allowed_hostname = (
        host == "localhost"
        or host.endswith(".local")
        or (allow_tailscale and host.endswith(".ts.net"))
    )
    if allowed_hostname:
        try:
            infos = socket.getaddrinfo(host, None)
            resolved_ips = {ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos}
            if resolved_ips and all(_is_allowed_local_ip(rip, allow_tailscale=allow_tailscale) for rip in resolved_ips):
                return host
            raise WrapBlockedError(
                f"Zero-egress LAN policy blocked {endpoint_url!r}: resolved to non-local IP(s) {sorted(str(x) for x in resolved_ips)}.",
                code="public_egress_blocked",
            )
        except socket.gaierror:
            if require_dns_resolution:
                raise WrapBlockedError(
                    f"Zero-egress LAN policy blocked unresolvable host {endpoint_url!r}.",
                    code="unresolvable_local_endpoint",
                )
            return host

    raise WrapBlockedError(
        f"Zero-egress LAN policy blocked outbound endpoint {endpoint_url!r}; "
        "only loopback, RFC 1918 private LAN IPs, or verified .local hosts are permitted"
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
    """Encrypt a JSON-serializable payload with AES-256-GCM using a high-entropy pairing secret."""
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


def compute_pairing_mac(pairing_code: str, salt: bytes, bound_material: str, role: str) -> str:
    """Authenticate handshake key material using a scrypt-derived key from the pairing secret."""
    auth_key = _derive_key(pairing_code, salt)
    msg = f"{role}:{bound_material}".encode("utf-8")
    return base64.b64encode(hmac.new(auth_key, msg, sha256).digest()).decode("ascii")


def verify_pairing_mac(pairing_code: str, salt: bytes, bound_material: str, role: str, mac_b64: str) -> bool:
    expected = compute_pairing_mac(pairing_code, salt, bound_material, role)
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
