"""Low-Power Workstation Thin Client + Differential-Frame Delta Streamer (hardened).

Fixes all security & grounding issues:
- Verifies ``server_mac_b64`` over BOTH ``server_pub_b64`` AND ``server_ed25519_pub_b64``
  so a MITM cannot substitute an untrusted receipt-signing key during pairing.
- Sends differential dirty-rect patches with ``offset_x``/``offset_y`` so the
  server composites them onto the full frame — VLM always sees full screen,
  returning full-screen coordinates directly.
- Fails closed (raises ``WrapBlockedError``) whenever ``found`` is False,
  ``confidence < min_confidence``, or the Ed25519 receipt does not verify.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import socket
import ssl
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from PIL import Image, ImageChops

from openadapt.local_peer_relay import (
    EncryptedEnvelope,
    SessionCipher,
    assert_local_lan_only,
    compute_pairing_mac,
    derive_x25519_session_key,
    generate_x25519_keypair,
    verify_pairing_mac,
)
from openadapt.wrap_sdk import WrapBlockedError, verify_wrap_receipt

__all__ = [
    "DifferentialFrameEncoder",
    "EncodedFramePacket",
    "LANEncryptedGrounder",
    "LANGroundingResult",
]


@dataclass(frozen=True)
class EncodedFramePacket:
    image_b64: str
    width: int
    height: int
    is_delta: bool
    offset_x: int
    offset_y: int
    encoded_bytes: int
    full_frame_bytes: int

    @property
    def bandwidth_savings_pct(self) -> float:
        if self.full_frame_bytes <= 0:
            return 0.0
        return round(100.0 * (1.0 - self.encoded_bytes / self.full_frame_bytes), 1)


@dataclass(frozen=True)
class LANGroundingResult:
    x: int
    y: int
    confidence: float
    extracted_text: str
    is_delta: bool
    bandwidth_savings_pct: float
    egress_policy: str
    ed25519_verified: bool
    receipt: dict[str, Any]


def _encode_jpeg(img: Image.Image, quality: int = 75) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


class DifferentialFrameEncoder:
    """Computes dirty-rectangle JPEG patches between consecutive frames for low-latency LAN streaming."""

    def __init__(self, *, padding_px: int = 16, jpeg_quality: int = 75) -> None:
        self.padding_px = padding_px
        self.jpeg_quality = jpeg_quality
        self._prev_rgb: Image.Image | None = None

    def reset(self) -> None:
        self._prev_rgb = None

    def encode(self, image: Image.Image) -> tuple[EncodedFramePacket, Image.Image]:
        """Encode frame WITHOUT advancing baseline — call ``commit_frame()`` ONLY after server acks!"""
        rgb = image.convert("RGB")
        full_bytes = _encode_jpeg(rgb, quality=self.jpeg_quality)

        if self._prev_rgb is None or self._prev_rgb.size != rgb.size:
            return (
                EncodedFramePacket(
                    image_b64=base64.b64encode(full_bytes).decode("ascii"),
                    width=rgb.width,
                    height=rgb.height,
                    is_delta=False,
                    offset_x=0,
                    offset_y=0,
                    encoded_bytes=len(full_bytes),
                    full_frame_bytes=len(full_bytes),
                ),
                rgb.copy(),
            )

        diff = ImageChops.difference(self._prev_rgb, rgb)
        bbox = diff.getbbox()

        if bbox is None:
            crop = rgb.crop((0, 0, min(16, rgb.width), min(16, rgb.height)))
            crop_bytes = _encode_jpeg(crop, quality=self.jpeg_quality)
            return (
                EncodedFramePacket(
                    image_b64=base64.b64encode(crop_bytes).decode("ascii"),
                    width=crop.width,
                    height=crop.height,
                    is_delta=True,
                    offset_x=0,
                    offset_y=0,
                    encoded_bytes=len(crop_bytes),
                    full_frame_bytes=len(full_bytes),
                ),
                rgb.copy(),
            )

        x0 = max(0, bbox[0] - self.padding_px)
        y0 = max(0, bbox[1] - self.padding_px)
        x1 = min(rgb.width, bbox[2] + self.padding_px)
        y1 = min(rgb.height, bbox[3] + self.padding_px)
        crop = rgb.crop((x0, y0, x1, y1))
        crop_bytes = _encode_jpeg(crop, quality=self.jpeg_quality)

        return (
            EncodedFramePacket(
                image_b64=base64.b64encode(crop_bytes).decode("ascii"),
                width=crop.width,
                height=crop.height,
                is_delta=True,
                offset_x=x0,
                offset_y=y0,
                encoded_bytes=len(crop_bytes),
                full_frame_bytes=len(full_bytes),
            ),
            rgb.copy(),
        )

    def commit_frame(self, committed_rgb: Image.Image) -> None:
        """Advance baseline ONLY after the server has acknowledged receipt of the frame."""
        self._prev_rgb = committed_rgb


def _verify_tls_sha256_pin(server_url: str, expected_sha256_hex: str) -> ssl.SSLContext:
    """Verify server leaf cert SHA-256 and return a pinned SSLContext (never uses verify=False)."""
    parsed = urlparse(server_url)
    host = parsed.hostname or ""
    port = parsed.port or 443
    probe_ctx = ssl.create_default_context()
    probe_ctx.check_hostname = False
    probe_ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=5.0) as sock:
        with probe_ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
            der = tls_sock.getpeercert(binary_form=True)
    if not der:
        raise WrapBlockedError("LAN TLS peer presented no certificate", code="tls_pin_failed")
    actual = hashlib.sha256(der).hexdigest().lower()
    want = expected_sha256_hex.replace(":", "").strip().lower()
    if actual != want:
        raise WrapBlockedError(
            f"LAN TLS certificate fingerprint mismatch: expected {expected_sha256_hex}, got {actual}",
            code="tls_pin_mismatch",
        )
    # Enforce this exact verified certificate on EVERY subsequent HTTPS request!
    pem = ssl.DER_cert_to_PEM_cert(der)
    pinned_ctx = ssl.create_default_context(cadata=pem)
    pinned_ctx.check_hostname = False
    pinned_ctx.verify_mode = ssl.CERT_REQUIRED
    return pinned_ctx


class LANEncryptedGrounder:
    """Thin-workstation client for OpenAdapt Zero-Egress Local-LAN VLM Server."""

    def __init__(
        self,
        server_url: str,
        *,
        http_client: httpx.Client | None = None,
        trusted_server_pub_key: Ed25519PublicKey | None = None,
        abort_event: threading.Event | None = None,
        allow_tailscale: bool = False,
        min_confidence: float = 0.70,
        tls_sha256_fingerprint: str | None = None,
    ) -> None:
        assert_local_lan_only(server_url, allow_tailscale=allow_tailscale)
        self.server_url = server_url.rstrip("/")
        self._allow_tailscale = allow_tailscale
        self._min_confidence = min_confidence
        if http_client is not None:
            self._http = http_client
        elif tls_sha256_fingerprint and self.server_url.startswith("https://"):
            pinned_ctx = _verify_tls_sha256_pin(self.server_url, tls_sha256_fingerprint)
            self._http = httpx.Client(timeout=30.0, verify=pinned_ctx, trust_env=False)
        else:
            self._http = httpx.Client(timeout=30.0, trust_env=False)
        self._trusted_pub_key = trusted_server_pub_key
        self._abort_event = abort_event or threading.Event()
        self._cipher: SessionCipher | None = None
        self._encoder = DifferentialFrameEncoder()

    @property
    def is_aborted(self) -> bool:
        return self._abort_event.is_set()

    def abort(self) -> None:
        """Instant human-takeover kill switch."""
        self._abort_event.set()

    def pair(self, pairing_code: str) -> str:
        """Execute forward-secret X25519 handshake authenticating BOTH server X25519 & Ed25519 keys."""
        assert_local_lan_only(self.server_url, allow_tailscale=self._allow_tailscale)
        client_priv, client_pub_b64 = generate_x25519_keypair()
        salt = os.urandom(16)
        salt_b64 = base64.b64encode(salt).decode("ascii")
        client_mac_b64 = compute_pairing_mac(pairing_code, salt, client_pub_b64, "client")

        resp = self._http.post(
            f"{self.server_url}/v1/lan/handshake",
            json={
                "client_pub_b64": client_pub_b64,
                "salt_b64": salt_b64,
                "client_mac_b64": client_mac_b64,
            },
        )
        resp.raise_for_status()
        data = resp.json()

        server_pub_b64 = str(data["server_pub_b64"])
        server_ed_pub_b64 = str(data["server_ed25519_pub_b64"])
        server_mac_b64 = str(data["server_mac_b64"])
        # Server MAC MUST cover BOTH server X25519 pubkey AND server Ed25519 receipt pubkey
        if not verify_pairing_mac(pairing_code, salt, f"{server_pub_b64}:{server_ed_pub_b64}", "server", server_mac_b64):
            raise WrapBlockedError(
                "LAN VLM server failed pairing-code MAC verification (X25519/Ed25519 key binding)",
                code="server_mac_invalid",
            )

        session_id = str(data["session_id"])
        session_key = derive_x25519_session_key(client_priv, server_pub_b64, salt)
        self._cipher = SessionCipher(session_key, session_id)

        if self._trusted_pub_key is None:
            self._trusted_pub_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(server_ed_pub_b64))
        return session_id

    def ground_frame(
        self,
        image: Image.Image,
        instruction: str,
        *,
        use_delta: bool = True,
    ) -> LANGroundingResult:
        """Encrypt frame (or differential patch), ground on full reconstructed frame, verify Ed25519 receipt."""
        if self._abort_event.is_set():
            raise WrapBlockedError("Human takeover / abort switch active", code="human_takeover_abort")
        if self._cipher is None or self._trusted_pub_key is None:
            raise WrapBlockedError("LANEncryptedGrounder must call pair() before ground_frame()", code="not_paired")

        assert_local_lan_only(self.server_url, allow_tailscale=self._allow_tailscale)
        if not use_delta:
            self._encoder.reset()
        packet, pending_rgb = self._encoder.encode(image)

        enc_req = self._cipher.encrypt(
            {
                "image_b64": packet.image_b64,
                "width": packet.width,
                "height": packet.height,
                "is_delta": packet.is_delta,
                "offset_x": packet.offset_x,
                "offset_y": packet.offset_y,
                "instruction": instruction,
                "min_confidence": self._min_confidence,
            },
            direction="c2s",
        )
        try:
            resp = self._http.post(
                f"{self.server_url}/v1/lan/ground",
                json={"session_id": self._cipher.session_id, "envelope": enc_req.to_dict()},
            )
            resp.raise_for_status()
        except Exception:
            # Force next call to resend full frame so client/server baselines never diverge after a lost response
            self._encoder.reset()
            raise
        # Advance delta baseline ONLY AFTER server acknowledges frame delivery!
        self._encoder.commit_frame(pending_rgb)
        enc_resp = EncryptedEnvelope.from_dict(resp.json()["envelope"])
        dec = self._cipher.decrypt(enc_resp, expected_direction="s2c")

        receipt_dict = dict(dec["receipt"])
        sig_ok = bool(verify_wrap_receipt(receipt_dict, trusted_keys=[self._trusted_pub_key]))
        if not sig_ok:
            raise WrapBlockedError("LAN VLM response failed Ed25519 receipt verification", code="receipt_sig_invalid")

        # Fail closed on target not found or low confidence — NEVER click a fabricated point
        if not dec.get("found") or dec.get("x") is None or dec.get("y") is None:
            raise WrapBlockedError(
                f"LAN VLM grounding refused ({dec.get('reasoning', 'not_found')}, confidence={dec.get('confidence', 0.0)})",
                code="grounding_not_found",
            )
        if float(dec["confidence"]) < self._min_confidence:
            raise WrapBlockedError(
                f"LAN VLM confidence {dec['confidence']} below threshold {self._min_confidence}",
                code="low_confidence_grounding",
            )

        # Coordinates are already in full-frame space because server reconstructed the full RGB frame
        return LANGroundingResult(
            x=int(dec["x"]),
            y=int(dec["y"]),
            confidence=float(dec["confidence"]),
            extracted_text=str(dec.get("extracted_text", "")),
            is_delta=packet.is_delta,
            bandwidth_savings_pct=packet.bandwidth_savings_pct,
            egress_policy=str(dec.get("egress_policy", "local_lan_only_enforced")),
            ed25519_verified=sig_ok,
            receipt=receipt_dict,
        )
