"""End-to-end tests for Offline Local-LAN Computer Use (X25519 PFS + LAN VLM Server + Delta Thin Client)."""

from __future__ import annotations

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from openadapt.lan_thin_client import DifferentialFrameEncoder, LANEncryptedGrounder
from openadapt.lan_vlm_server import (
    DeterministicTestVLMBackend,
    OllamaLocalVLMBackend,
    OpenAICompatLocalVLMBackend,
    create_lan_vlm_app,
)
from openadapt.wrap_sdk import WrapBlockedError


def _make_synthetic_screen(button_box: tuple[int, int, int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", (1280, 720), color=(245, 247, 250))
    draw = ImageDraw.Draw(img)
    # Static header bar
    draw.rectangle((0, 0, 1280, 56), fill=(30, 58, 95))
    if button_box is not None:
        draw.rectangle(button_box, fill=(43, 108, 176))
    return img


def test_local_vlm_backends_reject_public_cloud_urls() -> None:
    with pytest.raises(WrapBlockedError):
        OllamaLocalVLMBackend(base_url="https://api.openai.com")
    with pytest.raises(WrapBlockedError):
        OpenAICompatLocalVLMBackend(base_url="https://api.anthropic.com")
    with pytest.raises(WrapBlockedError):
        LANEncryptedGrounder("https://cloud.example.com")


def test_full_x25519_pairing_delta_streaming_and_ed25519_verification() -> None:
    app, pairing_code, server_key = create_lan_vlm_app(backend=DeterministicTestVLMBackend(target_ratio=(0.5, 0.5)))
    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        # 1. Wrong pairing code rejected (HTTP 401)
        bad_grounder = LANEncryptedGrounder("http://127.0.0.1:8443", http_client=client)
        with pytest.raises(Exception) as exc_info:
            bad_grounder.pair("99-wrong-code")
        assert exc_info.value.response.status_code == 401

        # 2. Valid one-time pairing succeeds with pinned Ed25519 server key
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
        )
        session_id = grounder.pair(pairing_code)
        assert len(session_id) == 32

        # 3. Consumed pairing code cannot be reused (HTTP 403)
        replay_grounder = LANEncryptedGrounder("http://127.0.0.1:8443", http_client=client)
        with pytest.raises(Exception) as replay_exc:
            replay_grounder.pair(pairing_code)
        assert replay_exc.value.response.status_code == 403

        # 4. Step 1: Full frame grounding
        frame1 = _make_synthetic_screen(button_box=None)
        res1 = grounder.ground_frame(frame1, "Click Save button")
        assert res1.is_delta is False
        assert res1.cloud_bytes_sent == 0
        assert res1.ed25519_verified is True
        assert (res1.x, res1.y) == (640, 360)

        # 5. Step 2: Only a small button appears at (900, 500, 1020, 540) -> differential delta crop!
        frame2 = _make_synthetic_screen(button_box=(900, 500, 1020, 540))
        res2 = grounder.ground_frame(frame2, "Click newly appeared Save button")
        assert res2.is_delta is True
        assert res2.bandwidth_savings_pct > 50.0
        assert res2.cloud_bytes_sent == 0
        assert res2.ed25519_verified is True
        # Grounded center of the delta crop translates back inside the button box!
        assert 900 <= res2.x <= 1020
        assert 500 <= res2.y <= 540

        # 6. Human takeover kill switch halts immediately
        grounder.abort()
        with pytest.raises(WrapBlockedError):
            grounder.ground_frame(frame2, "Should halt immediately")


def test_wrong_pinned_ed25519_key_fails_closed() -> None:
    app, pairing_code, _ = create_lan_vlm_app(backend=DeterministicTestVLMBackend())
    wrong_key = Ed25519PrivateKey.generate().public_key()
    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=wrong_key,
        )
        grounder.pair(pairing_code)
        with pytest.raises(WrapBlockedError):
            grounder.ground_frame(_make_synthetic_screen(), "Click button")


def test_differential_frame_encoder_bandwidth_reduction() -> None:
    enc = DifferentialFrameEncoder()
    f1 = _make_synthetic_screen(None)
    f2 = _make_synthetic_screen((900, 500, 1020, 540))
    p1 = enc.encode(f1)
    p2 = enc.encode(f2)
    assert p1.is_delta is False
    assert p2.is_delta is True
    assert p2.offset_x == 900 - 16
    assert p2.offset_y == 500 - 16
    assert p2.encoded_bytes < p2.full_frame_bytes


def test_webcrypto_browser_lan_phi_scrub_and_tls_generation(tmp_path) -> None:
    import base64
    import json
    import os
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from openadapt.lan_vlm_server import _derive_webcrypto_key, generate_self_signed_lan_tls
    from openadapt.wrap_sdk import verify_wrap_receipt

    # 1. Verify auto-TLS self-signed cert generation & SHA-256 fingerprint
    cert_path, key_path, fp = generate_self_signed_lan_tls("127.0.0.1", tmp_path)
    assert cert_path.exists() and key_path.exists()
    assert len(fp) == 64

    # 2. Verify WebCrypto-compatible AES-256-GCM browser -> LAN appliance PHI scrubbing
    app, pairing_code, server_key = create_lan_vlm_app(backend=DeterministicTestVLMBackend())
    salt = os.urandom(16)
    nonce = os.urandom(12)
    aad = "openadapt.webcrypto_scrub/v1"
    key = _derive_webcrypto_key(pairing_code, salt)
    raw_note = "Patient: SYNTHETIC, MARCUS CHEN\nMRN: MRN-8841209\nDOB: 04/18/1958\nHFrEF LVEF 28%."
    ct = AESGCM(key).encrypt(nonce, json.dumps({"text": raw_note}).encode("utf-8"), aad.encode("utf-8"))

    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        resp = client.post(
            "/v1/lan/scrub-browser",
            json={
                "salt_b64": base64.b64encode(salt).decode("ascii"),
                "nonce_b64": base64.b64encode(nonce).decode("ascii"),
                "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
                "aad": aad,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        dec_bytes = AESGCM(key).decrypt(
            base64.b64decode(body["nonce_b64"]),
            base64.b64decode(body["ciphertext_b64"]),
            aad.encode("utf-8"),
        )
        dec = json.loads(dec_bytes.decode("utf-8"))
        assert "MARCUS CHEN" not in dec["scrubbed_text"]
        assert "MRN-8841209" not in dec["scrubbed_text"]
        assert "HFrEF LVEF 28%" in dec["scrubbed_text"]
        assert dec["cloud_bytes_sent"] == 0
        assert verify_wrap_receipt(dec["receipt"], trusted_keys=[server_key.public_key()]) is True
