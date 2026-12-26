"""Hardened end-to-end tests for Offline Local-LAN Computer Use & CapturedDayBundle."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from openadapt.captured_day import CaptureStatus, CapturedDayBundle, CapturedEncounter, CapturedField
from openadapt.lan_thin_client import DifferentialFrameEncoder, LANEncryptedGrounder
from openadapt.lan_vlm_server import (
    MAX_FAILED_HANDSHAKES,
    DeterministicTestVLMBackend,
    OllamaLocalVLMBackend,
    OpenAICompatLocalVLMBackend,
    _parse_xy_json,
    create_lan_vlm_app,
)
from openadapt.wrap_sdk import WrapBlockedError


def _make_synthetic_screen(button_box: tuple[int, int, int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", (1280, 720), color=(245, 247, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 1280, 56), fill=(30, 58, 95))
    if button_box is not None:
        draw.rectangle(button_box, fill=(43, 108, 176))
    return img


def test_parse_xy_json_fails_closed_on_garbage_or_not_found() -> None:
    res1 = _parse_xy_json("I cannot see the button anywhere.", 1280, 720)
    assert res1.found is False and res1.x is None and res1.y is None

    res2 = _parse_xy_json('{"found": false, "x": null, "y": null, "confidence": 0.0}', 1280, 720)
    assert res2.found is False and res2.x is None

    res3 = _parse_xy_json('{"found": true, "x": 9999, "y": 50, "confidence": 0.9}', 1280, 720)
    assert res3.found is False  # out-of-bounds rejected


def test_local_vlm_backends_reject_public_cloud_urls() -> None:
    with pytest.raises(WrapBlockedError):
        OllamaLocalVLMBackend(base_url="https://api.openai.com")
    with pytest.raises(WrapBlockedError):
        OpenAICompatLocalVLMBackend(base_url="https://api.anthropic.com")
    with pytest.raises(WrapBlockedError):
        LANEncryptedGrounder("https://cloud.example.com")


def test_brute_force_lockout_after_5_wrong_pairing_codes() -> None:
    app, pairing_code, _ = create_lan_vlm_app(backend=DeterministicTestVLMBackend())
    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        for _ in range(MAX_FAILED_HANDSHAKES):
            g = LANEncryptedGrounder("http://127.0.0.1:8443", http_client=client)
            with pytest.raises(Exception) as exc_info:
                g.pair("WRONG-SECRET-CODE")
            assert exc_info.value.response.status_code == 401

        # Even the VALID code is now locked out (HTTP 429)
        g_valid = LANEncryptedGrounder("http://127.0.0.1:8443", http_client=client)
        with pytest.raises(Exception) as lock_exc:
            g_valid.pair(pairing_code)
        assert lock_exc.value.response.status_code == 429


def test_full_x25519_pairing_full_frame_reconstruction_and_ed25519_verification() -> None:
    backend = DeterministicTestVLMBackend(target_ratio=(0.25, 0.75))
    app, pairing_code, server_key = create_lan_vlm_app(backend=backend)
    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
        )
        session_id = grounder.pair(pairing_code)
        assert len(session_id) == 32

        # Consumed pairing secret cannot be reused (HTTP 403)
        replay = LANEncryptedGrounder("http://127.0.0.1:8443", http_client=client)
        with pytest.raises(Exception) as replay_exc:
            replay.pair(pairing_code)
        assert replay_exc.value.response.status_code == 403

        # Step 1: Full frame
        f1 = _make_synthetic_screen(None)
        res1 = grounder.ground_frame(f1, "Click bottom-left menu")
        assert res1.is_delta is False
        assert res1.ed25519_verified is True
        assert backend.last_seen_size == (1280, 720)
        assert (res1.x, res1.y) == (320, 540)

        # Step 2: Identical frame -> tiny delta patch sent over wire,
        # BUT server reconstructs full 1280x720 frame so VLM NEVER sees a 16x16 corner!
        res_same = grounder.ground_frame(f1, "Click bottom-left menu again")
        assert res_same.is_delta is True
        assert res_same.bandwidth_savings_pct > 70.0
        assert backend.last_seen_size == (1280, 720)
        assert (res_same.x, res_same.y) == (320, 540)

        # Step 3: Small change at top-right -> VLM STILL sees full 1280x720 frame and finds bottom-left target!
        f3 = _make_synthetic_screen((1100, 10, 1250, 45))
        res3 = grounder.ground_frame(f3, "Click bottom-left menu")
        assert res3.is_delta is True
        assert backend.last_seen_size == (1280, 720)
        assert (res3.x, res3.y) == (320, 540)

        # Human takeover kill switch halts immediately
        grounder.abort()
        with pytest.raises(WrapBlockedError):
            grounder.ground_frame(f3, "Should halt immediately")


def test_low_confidence_or_not_found_refuses_to_return_click_point() -> None:
    app, pairing_code, server_key = create_lan_vlm_app(
        backend=DeterministicTestVLMBackend(found=True, confidence=0.25),
        min_confidence=0.70,
    )
    with TestClient(app, base_url="http://127.0.0.1:8443") as client:
        grounder = LANEncryptedGrounder(
            "http://127.0.0.1:8443",
            http_client=client,
            trusted_server_pub_key=server_key.public_key(),
        )
        grounder.pair(pairing_code)
        with pytest.raises(WrapBlockedError):
            grounder.ground_frame(_make_synthetic_screen(), "Click invisible button")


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


def test_captured_day_bundle_marks_unread_domains_not_checked() -> None:
    enc = CapturedEncounter(
        encounter_id="ENC-1",
        patient_id="PT-1",
        patient_name="SYNTHETIC, JANE",
        dob="1960-01-01",
        visit_date="2026-12-26",
        note=CapturedField(status=CaptureStatus.CAPTURED, content="HPI: Stable HTN."),
        labs=CapturedField(status=CaptureStatus.NOT_CHECKED),
    )
    bundle = CapturedDayBundle(service_date="2026-12-26", source_ehr="synthetic", encounters=[enc])
    assert "labs" in enc.unchecked_domains()
    assert "note" not in enc.unchecked_domains()
    assert enc.note.clinician_confirmed_reviewed is False
    assert bundle.to_dict()["encounters"][0]["labs"]["status"] == "not_checked"


def test_opus_findings_confidence_range_and_ambiguous_pixel_lookalikes() -> None:
    from openadapt.lan_teach_compile import _crop_anchor_b64, _match_pixel_anchor

    # 1. Confidence > 1.0 or NaN MUST be rejected (not clamped to 1.0!)
    assert _parse_xy_json('{"found": true, "x": 100, "y": 100, "confidence": 30}', 1280, 720).found is False
    assert _parse_xy_json('{"found": true, "x": 100, "y": 100, "confidence": -0.5}', 1280, 720).found is False

    # 2. Ambiguous sibling buttons (3 identical buttons) MUST fail closed (return None)!
    img = Image.new("RGB", (400, 320), color=(240, 244, 248))
    d = ImageDraw.Draw(img)
    for y in (60, 140, 220):
        d.rectangle((100, y - 15, 160, y + 15), fill=(22, 163, 74), outline=(15, 23, 42), width=2)
        d.line((115, y, 145, y), fill=(255, 255, 255), width=3)
    anchor_b64, _, _, ox, oy = _crop_anchor_b64(img, 130, 220)
    assert _match_pixel_anchor(img, anchor_b64, click_offset_x=ox, click_offset_y=oy) is None
