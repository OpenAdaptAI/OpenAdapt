"""Low-Power Workstation Thin Client + Differential-Frame Delta Streamer for Local-LAN VLM.

Enables a zero-GPU workstation to perform fluid, offline computer use against
a local-LAN Apple Silicon / GPU VLM server:
1. Enforces ``assert_local_lan_only()`` on every outbound request (fail-closed).
2. Performs forward-secret X25519 handshake authenticated by a one-time pairing code.
3. Computes Skydive/DeskDive-style **differential dirty-rectangle crops** between
   consecutive frames (typically >80–95% bandwidth reduction over full-screen PNGs)
   and translates crop-local coordinates back into full-screen coordinates.
4. Verifies the server's **Ed25519 ``WrapReceipt``** against the caller-pinned
   public key before returning any coordinates to the action executor.
"""

from __future__ import annotations

import base64
import io
import os
import threading
from dataclasses import dataclass
from typing import Any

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
from openadapt.wrap_sdk import WrapBlockedError, WrapReceipt, verify_wrap_receipt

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
    cloud_bytes_sent: int
    ed25519_verified: bool
    receipt: dict[str, Any]


def _encode_jpeg(img: Image.Image, quality: int = 75) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


class DifferentialFrameEncoder:
    """Computes dirty-rectangle JPEG crops between consecutive frames for low-latency LAN streaming."""

    def __init__(self, *, padding_px: int = 16, jpeg_quality: int = 75) -> None:
        self.padding_px = padding_px
        self.jpeg_quality = jpeg_quality
        self._prev_rgb: Image.Image | None = None

    def reset(self) -> None:
        self._prev_rgb = None

    def encode(self, image: Image.Image) -> EncodedFramePacket:
        rgb = image.convert("RGB")
        full_bytes = _encode_jpeg(rgb, quality=self.jpeg_quality)

        if self._prev_rgb is None or self._prev_rgb.size != rgb.size:
            self._prev_rgb = rgb.copy()
            return EncodedFramePacket(
                image_b64=base64.b64encode(full_bytes).decode("ascii"),
                width=rgb.width,
                height=rgb.height,
                is_delta=False,
                offset_x=0,
                offset_y=0,
                encoded_bytes=len(full_bytes),
                full_frame_bytes=len(full_bytes),
            )

        diff = ImageChops.difference(self._prev_rgb, rgb)
        bbox = diff.getbbox()
        self._prev_rgb = rgb.copy()

        if bbox is None:
            # Identical frame — send tiny 16x16 top-left keepalive crop
            crop = rgb.crop((0, 0, min(16, rgb.width), min(16, rgb.height)))
            crop_bytes = _encode_jpeg(crop, quality=self.jpeg_quality)
            return EncodedFramePacket(
                image_b64=base64.b64encode(crop_bytes).decode("ascii"),
                width=crop.width,
                height=crop.height,
                is_delta=True,
                offset_x=0,
                offset_y=0,
                encoded_bytes=len(crop_bytes),
                full_frame_bytes=len(full_bytes),
            )

        x0 = max(0, bbox[0] - self.padding_px)
        y0 = max(0, bbox[1] - self.padding_px)
        x1 = min(rgb.width, bbox[2] + self.padding_px)
        y1 = min(rgb.height, bbox[3] + self.padding_px)
        crop = rgb.crop((x0, y0, x1, y1))
        crop_bytes = _encode_jpeg(crop, quality=self.jpeg_quality)

        return EncodedFramePacket(
            image_b64=base64.b64encode(crop_bytes).decode("ascii"),
            width=crop.width,
            height=crop.height,
            is_delta=True,
            offset_x=x0,
            offset_y=y0,
            encoded_bytes=len(crop_bytes),
            full_frame_bytes=len(full_bytes),
        )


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
    ) -> None:
        # Fail closed immediately if caller supplies a non-LAN public URL
        assert_local_lan_only(server_url, allow_tailscale=allow_tailscale)
        self.server_url = server_url.rstrip("/")
        self._allow_tailscale = allow_tailscale
        self._http = http_client or httpx.Client(timeout=30.0)
        self._trusted_pub_key = trusted_server_pub_key
        self._abort_event = abort_event or threading.Event()
        self._cipher: SessionCipher | None = None
        self._encoder = DifferentialFrameEncoder()

    def abort(self) -> None:
        """Instant human-takeover kill switch."""
        self._abort_event.set()

    def pair(self, pairing_code: str) -> str:
        """Execute forward-secret X25519 handshake authenticated by one-time pairing code."""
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
        server_mac_b64 = str(data["server_mac_b64"])
        if not verify_pairing_mac(pairing_code, salt, server_pub_b64, "server", server_mac_b64):
            raise WrapBlockedError("LAN VLM server failed pairing-code MAC verification", code="server_mac_invalid")

        session_id = str(data["session_id"])
        session_key = derive_x25519_session_key(client_priv, server_pub_b64, salt)
        self._cipher = SessionCipher(session_key, session_id)

        if self._trusted_pub_key is None:
            raw_ed = base64.b64decode(str(data["server_ed25519_pub_b64"]))
            self._trusted_pub_key = Ed25519PublicKey.from_public_bytes(raw_ed)
        return session_id

    def ground_frame(
        self,
        image: Image.Image,
        instruction: str,
        *,
        use_delta: bool = True,
    ) -> LANGroundingResult:
        """Encrypt frame (or differential crop), ground on LAN VLM, verify Ed25519 receipt, and map coordinates."""
        if self._abort_event.is_set():
            raise WrapBlockedError("Human takeover / abort switch active", code="human_takeover_abort")
        if self._cipher is None or self._trusted_pub_key is None:
            raise WrapBlockedError("LANEncryptedGrounder must call pair() before ground_frame()", code="not_paired")

        assert_local_lan_only(self.server_url, allow_tailscale=self._allow_tailscale)
        if not use_delta:
            self._encoder.reset()
        packet = self._encoder.encode(image)

        enc_req = self._cipher.encrypt(
            {
                "image_b64": packet.image_b64,
                "width": packet.width,
                "height": packet.height,
                "instruction": instruction,
                "is_delta": packet.is_delta,
            },
            direction="c2s",
        )
        resp = self._http.post(
            f"{self.server_url}/v1/lan/ground",
            json={"session_id": self._cipher.session_id, "envelope": enc_req.to_dict()},
        )
        resp.raise_for_status()
        enc_resp = EncryptedEnvelope.from_dict(resp.json()["envelope"])
        dec = self._cipher.decrypt(enc_resp, expected_direction="s2c")

        receipt_dict = dict(dec["receipt"])
        sig_ok = bool(verify_wrap_receipt(receipt_dict, trusted_keys=[self._trusted_pub_key]))
        if not sig_ok:
            raise WrapBlockedError("LAN VLM response failed Ed25519 receipt verification", code="receipt_sig_invalid")

        # Translate delta-crop coordinates back to full-screen coordinates
        abs_x = int(dec["x"]) + packet.offset_x
        abs_y = int(dec["y"]) + packet.offset_y
        return LANGroundingResult(
            x=abs_x,
            y=abs_y,
            confidence=float(dec["confidence"]),
            extracted_text=str(dec.get("extracted_text", "")),
            is_delta=packet.is_delta,
            bandwidth_savings_pct=packet.bandwidth_savings_pct,
            cloud_bytes_sent=int(dec.get("cloud_bytes_sent", 0)),
            ed25519_verified=sig_ok,
            receipt=receipt_dict,
        )
