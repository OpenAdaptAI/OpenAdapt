"""Unit tests for Synthetic-Twin visual masking and ZdrVlmGrounder."""

from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.runtime.grounder import (
    Grounder,
    GrounderMatch,
    component_may_egress,
)
from openadapt_flow.runtime.phi_dates import parse_date
from openadapt_flow.runtime.synthetic_twin_mask import (
    OcrTextBox,
    SyntheticTwinProjector,
    mask_screenshot_png,
    unmask_text,
)
from openadapt_flow.runtime.zdr_vlm_grounder import (
    HealedAnchorCache,
    ZdrVlmGrounder,
    _extract_json_object,
)


def _make_png(
    width: int, height: int, bg: tuple[int, int, int] = (255, 255, 255)
) -> bytes:
    img = Image.new("RGB", (width, height), bg)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_screen(width: int, height: int, labels: list[tuple[int, int, str]]) -> bytes:
    """Light screen with dark-outlined buttons labelled at ``(x, y)`` centers."""
    img = Image.new("RGB", (width, height), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    for cx, cy, label in labels:
        draw.rectangle((cx - 36, cy - 12, cx + 36, cy + 12), outline=(20, 20, 20))
        draw.text((cx - 30, cy - 6), label, fill=(20, 20, 20), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_bijective_format_preserving_round_trip() -> None:
    dossier = {
        "patient_name": "Ada Lovelace",
        "dob": "1988-04-14",
        "us_date": "04/14/1988",
        "ssn": "123-45-6789",
        "phone": "(415) 555-0194",
        "email": "ada.lovelace@clinic.example",
        "mrn": "MRN-482910",
        "copay": "$1,245.50",
    }
    projector = SyntheticTwinProjector(dossier, seed=7)

    # Check format preservation for each field
    twin_dob = projector.project("1988-04-14")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", twin_dob)
    assert twin_dob != "1988-04-14"

    twin_us = projector.project("04/14/1988")
    assert re.fullmatch(r"\d{2}/\d{2}/\d{4}", twin_us)
    assert twin_us != "04/14/1988"

    twin_ssn = projector.project("123-45-6789")
    assert re.fullmatch(r"\d{3}-\d{2}-\d{4}", twin_ssn)
    assert twin_ssn != "123-45-6789"

    twin_phone = projector.project("(415) 555-0194")
    assert re.fullmatch(r"\(\d{3}\) \d{3}-\d{4}", twin_phone)
    assert twin_phone != "(415) 555-0194"

    twin_email = projector.project("ada.lovelace@clinic.example")
    assert "@" in twin_email and twin_email.endswith("@example.test")
    assert twin_email != "ada.lovelace@clinic.example"

    twin_mrn = projector.project("MRN-482910")
    assert re.fullmatch(r"MRN-\d{6}", twin_mrn)
    assert twin_mrn != "MRN-482910"

    twin_copay = projector.project("$1,245.50")
    assert re.fullmatch(r"\$\d,\d{3}\.\d{2}", twin_copay)
    assert twin_copay != "$1,245.50"

    twin_name = projector.project("Ada Lovelace")
    assert len(twin_name.split()) == 2
    assert twin_name != "Ada Lovelace"

    # Full sentence round-trip including inline detected PHI not in dossier
    raw_sentence = (
        "Patient Ada Lovelace (MRN-482910, DOB 1988-04-14, 04/14/1988, "
        "SSN 123-45-6789, tel (415) 555-0194, ada.lovelace@clinic.example) "
        "owes $1,245.50; secondary claim CLM-904412 on 2026-03-19 for $85.00."
    )
    masked, count = projector.mask_text(raw_sentence)
    assert count == 11
    for raw_val in dossier.values():
        assert raw_val not in masked
    assert "CLM-904412" not in masked
    assert "2026-03-19" not in masked
    assert "$85.00" not in masked

    restored = unmask_text(masked, projector)
    assert restored == raw_sentence


def test_projector_bijection_uniqueness() -> None:
    projector = SyntheticTwinProjector(seed=11)
    raws = [f"1988-04-{day:02d}" for day in range(1, 20)]
    twins = [projector.project(r) for r in raws]
    assert len(set(twins)) == len(raws)
    for r, t in zip(raws, twins):
        assert projector.unproject(t) == r


def test_mask_screenshot_png_modifies_phi_and_preserves_static_labels() -> None:
    img = Image.new("RGB", (480, 200), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    draw.text((20, 20), "Patient Name:", fill=(20, 20, 20), font=font)
    draw.text((150, 20), "Ada Lovelace", fill=(20, 20, 20), font=font)
    draw.text((20, 70), "DOB:", fill=(20, 20, 20), font=font)
    draw.text((150, 70), "1988-04-14", fill=(20, 20, 20), font=font)
    draw.rectangle((20, 130, 120, 165), fill=(30, 120, 70))
    draw.text((42, 142), "Submit", fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    orig_png = buf.getvalue()

    static_label_box = (18, 18, 100, 20)
    phi_name_box = (148, 18, 120, 20)
    phi_dob_box = (148, 68, 110, 20)
    submit_btn_box = (20, 130, 100, 35)

    ocr_boxes = [
        OcrTextBox("Patient Name:", static_label_box),
        OcrTextBox("Ada Lovelace", phi_name_box),
        OcrTextBox("DOB:", (18, 68, 50, 20)),
        OcrTextBox("1988-04-14", phi_dob_box),
        OcrTextBox("Submit", submit_btn_box),
    ]
    projector = SyntheticTwinProjector(
        {"patient_name": "Ada Lovelace", "dob": "1988-04-14"}, seed=3
    )

    masked_png, report = mask_screenshot_png(orig_png, ocr_boxes, projector)
    assert report.total_boxes == 5
    assert report.masked_box_count == 2
    assert report.unmasked_box_count == 3
    assert report.masked_token_count == 2
    assert report.raw_dossier_leaks == 0
    assert report.leaked_keys == ()

    orig_img = Image.open(io.BytesIO(orig_png)).convert("RGB")
    masked_img = Image.open(io.BytesIO(masked_png)).convert("RGB")

    def _crop_bytes(im: Image.Image, box: tuple[int, int, int, int]) -> bytes:
        x, y, w, h = box
        return im.crop((x, y, x + w, y + h)).tobytes()

    # Static label and Submit button pixels must be completely untouched.
    assert _crop_bytes(orig_img, static_label_box) == _crop_bytes(
        masked_img, static_label_box
    )
    assert _crop_bytes(orig_img, submit_btn_box) == _crop_bytes(
        masked_img, submit_btn_box
    )

    # PHI boxes must have modified pixels.
    assert _crop_bytes(orig_img, phi_name_box) != _crop_bytes(masked_img, phi_name_box)
    assert _crop_bytes(orig_img, phi_dob_box) != _crop_bytes(masked_img, phi_dob_box)


class _MockVlmServer:
    """Local HTTP server for exercising ZdrVlmGrounder end-to-end."""

    def __init__(self) -> None:
        self.mode: str = "ok"
        self.reply_payload: dict[str, Any] = {"x": 200, "y": 150, "confidence": 0.91}
        self.zdr_header: bool = True
        self.delay_s: float = 0.0
        self.requests: list[dict[str, Any]] = []
        self.request_headers: list[dict[str, str]] = []
        self._server: ThreadingHTTPServer
        self._thread: threading.Thread

    def __enter__(self) -> "_MockVlmServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    outer.requests.append(json.loads(raw.decode("utf-8")))
                except ValueError:
                    outer.requests.append({})
                outer.request_headers.append(
                    {k.lower(): v for k, v in self.headers.items()}
                )

                if outer.delay_s > 0:
                    time.sleep(outer.delay_s)

                if outer.mode == "500":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"internal error")
                    return

                if outer.mode == "malformed_http_json":
                    self.send_response(200)
                    if outer.zdr_header:
                        self.send_header("X-Zero-Data-Retention", "true")
                    self.end_headers()
                    self.wfile.write(b"not-json-at-all")
                    return

                if outer.mode == "malformed_content":
                    content = "I cannot find JSON here"
                else:
                    content = json.dumps(outer.reply_payload)

                body = json.dumps(
                    {
                        "choices": [
                            {"message": {"role": "assistant", "content": content}}
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if outer.zdr_header:
                    self.send_header("X-Zero-Data-Retention", "true")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"


def test_zdr_grounder_valid_and_anchor_cache_hit(tmp_path: Path) -> None:
    png = _make_screen(800, 600, [(320, 240, "Submit")])
    cache_file = tmp_path / "anchors.json"
    cache = HealedAnchorCache(cache_path=cache_file)

    with _MockVlmServer() as srv:
        srv.reply_payload = {"x": 320, "y": 240, "confidence": 0.93}
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-vision-model",
            api_key="test-key",
            healed_anchor_cache=cache,
            use_som=False,
        )
        assert isinstance(grounder, Grounder)
        assert component_may_egress(grounder) is True

        # 1st call hits mock HTTP server; unverified return is NOT cached by default.
        match1 = grounder.locate(png, "Click Submit", ocr_text="Submit")
        assert isinstance(match1, GrounderMatch)
        assert match1.point == (320, 240)
        assert match1.confidence == 0.93
        assert len(srv.requests) == 1
        assert srv.request_headers[0]["x-zero-data-retention"] == "true"
        assert srv.request_headers[0]["authorization"] == "Bearer test-key"
        assert len(cache) == 0

        # 2nd call without verification still hits HTTP server (no blind caching).
        match2 = grounder.locate(png, "Click Submit", ocr_text="Submit")
        assert match2 == match1
        assert len(srv.requests) == 2
        assert grounder.stats.http_calls == 2
        assert grounder.stats.cache_hits == 0
        assert len(cache) == 0

        # Commit anchor after post-action verification succeeds.
        assert (
            grounder.record_verified_anchor(
                png, "Click Submit", match1, ocr_text="Submit"
            )
            is True
        )
        assert len(cache) == 1

        # 3rd call hits HealedAnchorCache with 0 additional HTTP calls.
        match3 = grounder.locate(png, "Click Submit", ocr_text="Submit")
        assert match3 == match1
        assert len(srv.requests) == 2
        assert grounder.stats.http_calls == 2
        assert grounder.stats.cache_hits == 1

        # Reloading cache from disk also hits with 0 HTTP calls.
        reloaded = HealedAnchorCache(cache_path=cache_file)
        grounder2 = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-vision-model",
            healed_anchor_cache=reloaded,
            use_som=False,
        )
        match4 = grounder2.locate(png, "Click Submit", ocr_text="Submit")
        assert match4 == match1
        assert len(srv.requests) == 2


def test_zdr_grounder_auto_cache_unverified_opt_in() -> None:
    png = _make_screen(800, 600, [(320, 240, "Submit")])
    cache = HealedAnchorCache()

    with _MockVlmServer() as srv:
        srv.reply_payload = {"x": 320, "y": 240, "confidence": 0.93}
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-vision-model",
            healed_anchor_cache=cache,
            auto_cache_unverified=True,
            use_som=False,
        )
        match1 = grounder.locate(png, "Click Submit", ocr_text="Submit")
        assert match1 is not None
        assert len(srv.requests) == 1
        assert len(cache) == 1

        match2 = grounder.locate(png, "Click Submit", ocr_text="Submit")
        assert match2 == match1
        assert len(srv.requests) == 1
        assert grounder.stats.http_calls == 1
        assert grounder.stats.cache_hits == 1
        assert cache.hit_rate == 0.5


def test_zdr_grounder_downscales_large_png_and_maps_coordinates() -> None:
    # 3200x1600 -> downscaled by 0.5 to 1600x800
    large_png = _make_png(3200, 1600)
    with _MockVlmServer() as srv:
        srv.reply_payload = {"x": 800, "y": 400, "confidence": 0.88}
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url, model="test-vision", max_image_dim=1600, use_som=False
        )
        match = grounder.locate(large_png, "Click Submit")
        assert match is not None
        assert match.point == (1600, 800)


def test_zdr_grounder_with_synthetic_twin_masking_scrubs_request() -> None:
    png = _make_png(640, 400)
    dossier = {"patient_name": "Ada Lovelace", "dob": "1988-04-14", "mrn": "MRN-482910"}
    projector = SyntheticTwinProjector(dossier, seed=5)
    boxes = [
        OcrTextBox("Ada Lovelace", (20, 20, 140, 24)),
        OcrTextBox("1988-04-14", (180, 20, 110, 24)),
        OcrTextBox("MRN-482910", (310, 20, 110, 24)),
    ]
    twin_name = projector.project("Ada Lovelace")

    with _MockVlmServer() as srv:
        srv.reply_payload = {
            "x": 220,
            "y": 140,
            "confidence": 0.90,
            "note": f"Found row for {twin_name}",
        }
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-vision",
            projector=projector,
            ocr_provider=lambda _png: boxes,
            use_som=False,
        )
        match = grounder.locate(
            png,
            "Click Open in the row for Ada Lovelace (MRN-482910)",
            ocr_text="Open",
        )
        assert match is not None
        assert match.point == (220, 140)
        assert grounder.last_mask_report is not None
        assert grounder.last_mask_report.raw_dossier_leaks == 0

        # Ensure raw PHI never appeared in the prompt sent to the server.
        sent_text = srv.requests[0]["messages"][0]["content"][1]["text"]
        assert "Ada Lovelace" not in sent_text
        assert "MRN-482910" not in sent_text
        assert twin_name in sent_text

        # Unmasked reply restores original patient name locally.
        assert grounder.last_unmasked_reply is not None
        assert "Ada Lovelace" in grounder.last_unmasked_reply


def test_zdr_grounder_fail_safe_abstentions() -> None:
    png = _make_png(640, 400)
    with _MockVlmServer() as srv:
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-vision",
            require_zdr_header=True,
            timeout=0.3,
            min_confidence=0.6,
            use_som=False,
        )

        # 1. Missing ZDR confirmation header -> abstain
        srv.mode = "ok"
        srv.zdr_header = False
        srv.reply_payload = {"x": 100, "y": 100, "confidence": 0.95}
        assert grounder.locate(png, "Click Submit") is None
        srv.zdr_header = True

        # 2. HTTP 500 -> abstain
        srv.mode = "500"
        assert grounder.locate(png, "Click Submit") is None

        # 3. Malformed HTTP JSON -> abstain
        srv.mode = "malformed_http_json"
        assert grounder.locate(png, "Click Submit") is None

        # 4. Malformed assistant content -> abstain
        srv.mode = "malformed_content"
        assert grounder.locate(png, "Click Submit") is None

        # 5. Low confidence -> abstain
        srv.mode = "ok"
        srv.reply_payload = {"x": 100, "y": 100, "confidence": 0.35}
        assert grounder.locate(png, "Click Submit") is None

        # 6. Null coordinates -> abstain
        srv.reply_payload = {"x": None, "y": None, "confidence": 0.0}
        assert grounder.locate(png, "Click Submit") is None

        # 7. Out-of-bounds coordinates -> abstain
        srv.reply_payload = {"x": 9999, "y": 100, "confidence": 0.95}
        assert grounder.locate(png, "Click Submit") is None

        # 8. Timeout -> abstain
        srv.delay_s = 0.6
        srv.reply_payload = {"x": 100, "y": 100, "confidence": 0.95}
        assert grounder.locate(png, "Click Submit") is None
        srv.delay_s = 0.0


# Regression cases from the #2747 review: dossier values in display formats the
# exact-string masker missed, which the old audit also missed.
_REVIEW_DOSSIER = {"patient_name": "Ada Lovelace", "mrn": "MRN-448812"}

_REVIEW_SCREENS: dict[str, list[tuple[str, tuple[int, int, int, int]]]] = {
    "exact": [("Patient: Ada Lovelace", (10, 10, 220, 20))],
    "upper_reordered": [("LOVELACE, ADA", (10, 10, 220, 20))],
    "title_reordered": [("Lovelace, Ada", (10, 10, 220, 20))],
    "split_boxes": [("Ada", (10, 10, 40, 20)), ("Lovelace", (60, 10, 90, 20))],
    "lower_case": [("ada lovelace", (10, 10, 220, 20))],
    "bare_mrn_digits": [("Chart # 448812", (10, 10, 220, 20))],
    "mrn_digits_split_boxes": [
        ("Chart # 448", (10, 10, 100, 20)),
        ("812", (115, 10, 40, 20)),
    ],
}


def _screen_with_text(boxes: list[tuple[str, tuple[int, int, int, int]]]) -> bytes:
    img = Image.new("RGB", (400, 120), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    for text, (x, y, _w, _h) in boxes:
        draw.text((x + 2, y + 4), text, fill=(20, 20, 20), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _region_pixels(png: bytes, region: tuple[int, int, int, int]) -> bytes:
    x, y, w, h = region
    img = Image.open(io.BytesIO(png)).convert("RGB")
    return img.crop((x, y, x + w, y + h)).tobytes()


@pytest.mark.parametrize("case", sorted(_REVIEW_SCREENS))
def test_mask_matches_normalized_dossier_tokens(case: str) -> None:
    spec = _REVIEW_SCREENS[case]
    boxes = [OcrTextBox(text, region) for text, region in spec]
    projector = SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42)
    raw_png = _screen_with_text(spec)

    masked_png, report = mask_screenshot_png(raw_png, boxes, projector)

    assert report.masked_box_count == len(boxes)
    assert report.raw_dossier_leaks == 0
    assert report.leaked_box_indices == ()
    for box in boxes:
        assert _region_pixels(raw_png, box.region) != _region_pixels(
            masked_png, box.region
        )
        masked_text, _ = projector.mask_text(box.text)
        assert not projector.dossier_hits(masked_text)
        for token in ("ada", "lovelace", "448812", "448", "812"):
            assert token not in masked_text.casefold()


@pytest.mark.parametrize(
    "text",
    ["LOVELACE, ADA", "Lovelace, Ada", "ada lovelace", "Chart # 448812"],
)
def test_component_twins_unmask_to_on_screen_spelling(text: str) -> None:
    projector = SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42)
    masked, count = projector.mask_text(text)
    assert count > 0
    assert masked != text
    assert unmask_text(masked, projector) == text


def test_dossier_hits_ignores_labels_and_substrings() -> None:
    projector = SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42)
    # ID prefixes are labels, and a name component only hits as a whole token.
    assert projector.dossier_hits("MRN:") == set()
    assert projector.dossier_hits("Canada Adapter") == set()
    assert projector.dossier_hits("MRN448812") == {"mrn"}
    assert projector.dossier_hits("Dr. ADA") == {"patient_name"}


@pytest.mark.parametrize("seed", range(40))
def test_twins_never_carry_a_dossier_token(seed: int) -> None:
    # Common names share the twin pools; no twin may reuse any dossier token.
    dossier = {
        "patient_name": "Marcus Patel",
        "provider": "Hannah Brooks",
        "mrn": "MRN-448812",
    }
    projector = SyntheticTwinProjector(dossier, seed=seed)
    for value in dossier.values():
        assert not projector.dossier_hits(projector.project(value))
        for variant in (value.upper(), value.lower(), *value.split()):
            masked, count = projector.mask_text(variant)
            assert count > 0
            assert not projector.dossier_hits(masked), (variant, masked)


def test_honorifics_are_not_name_needles() -> None:
    projector = SyntheticTwinProjector({"provider": "Dr. Chen"}, seed=1)
    assert projector.dossier_hits("Dr. Smith") == set()
    assert projector.dossier_hits("CHEN") == {"provider"}


def test_leak_audit_flags_text_painted_back_over_a_box(monkeypatch: Any) -> None:
    """A repainted box whose new text still holds a dossier token is a leak."""
    projector = SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42)
    monkeypatch.setattr(
        projector, "mask_text", lambda text, force_fragments=False: (text, 1)
    )
    boxes = [OcrTextBox("LOVELACE, ADA", (10, 10, 200, 20))]
    _png, report = mask_screenshot_png(
        _screen_with_text([("LOVELACE, ADA", (10, 10, 200, 20))]), boxes, projector
    )
    assert report.masked_box_count == 1
    assert report.raw_dossier_leaks == 1
    assert report.leaked_box_indices == (0,)


def test_leak_audit_reads_raw_ocr_not_masked_text() -> None:
    """A dossier token in a box that cannot be repainted is a leak."""
    projector = SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42)
    boxes = [
        OcrTextBox("Patient", (10, 10, 60, 20)),
        OcrTextBox("LOVELACE, ADA", (80, 10, 0, 20)),
    ]
    _png, report = mask_screenshot_png(
        _screen_with_text([("Patient LOVELACE, ADA", (10, 10, 200, 20))]),
        boxes,
        projector,
    )
    assert report.masked_box_count == 0
    assert report.raw_dossier_leaks == 1
    assert report.leaked_keys == ("patient_name",)
    assert report.leaked_box_indices == (1,)


class _FakeClient:
    """Records POSTed bodies and answers like a ZDR-confirming VLM endpoint."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.bodies: list[dict[str, Any]] = []

    def post(self, url: str, *, json: dict[str, Any], **_: Any) -> Any:
        self.bodies.append(json)
        content = self.content

        class _Resp:
            status_code = 200
            headers = {"x-zero-data-retention": "true"}

            def json(self) -> dict[str, Any]:
                return {"choices": [{"message": {"content": content}}]}

        return _Resp()


def _sent_png(body: dict[str, Any]) -> bytes:
    url = body["messages"][0]["content"][0]["image_url"]["url"]
    return base64.standard_b64decode(url.split(",", 1)[1])


@pytest.mark.parametrize("case", sorted(_REVIEW_SCREENS))
def test_grounder_sends_repainted_pixels_for_review_cases(case: str) -> None:
    spec = _REVIEW_SCREENS[case]
    boxes = [OcrTextBox(text, region) for text, region in spec]
    raw_png = _screen_with_text(spec)
    client = _FakeClient('{"x": 200, "y": 60, "confidence": 0.9}')
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        projector=SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42),
        ocr_provider=lambda _png: boxes,
        client=client,
        use_som=False,
    )

    match = grounder.locate(raw_png, "Open the chart for lovelace", ocr_text="Open")

    assert match is not None
    assert len(client.bodies) == 1
    sent = _sent_png(client.bodies[0])
    for box in boxes:
        assert _region_pixels(sent, box.region) != _region_pixels(raw_png, box.region)
    prompt = client.bodies[0]["messages"][0]["content"][1]["text"]
    assert "lovelace" not in prompt.casefold()


def test_grounder_abstains_without_egress_when_a_dossier_box_is_unrepainted() -> None:
    boxes = [OcrTextBox("LOVELACE, ADA", (10, 10, 0, 20))]
    client = _FakeClient('{"x": 200, "y": 60, "confidence": 0.9}')
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        projector=SyntheticTwinProjector(_REVIEW_DOSSIER, seed=42),
        ocr_provider=lambda _png: boxes,
        client=client,
        use_som=False,
    )

    assert grounder.locate(_make_png(400, 120), "Click Save") is None
    assert client.bodies == []
    assert grounder.stats.http_calls == 0
    assert grounder.last_mask_report is not None
    assert grounder.last_mask_report.raw_dossier_leaks == 1


def test_healed_anchor_is_not_replayed_on_a_different_screen() -> None:
    save_at = (710, 155)
    screen_a = _make_screen(800, 200, [(80, 40, "Cancel"), (*save_at, "Save")])
    # Same size; the cached point now holds "Delete record", Save moved.
    screen_b = _make_screen(800, 200, [(80, 40, "Save"), (*save_at, "Delete")])
    cache = HealedAnchorCache()
    client = _FakeClient('{"x": 80, "y": 40, "confidence": 0.9}')
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        healed_anchor_cache=cache,
        client=client,
        use_som=False,
    )
    verified = GrounderMatch(point=save_at, region=(670, 145, 80, 20), confidence=0.95)
    assert grounder.record_verified_anchor(
        screen_a, "click Save", verified, ocr_text="Save"
    )

    # Same screen: the fingerprint re-matches, zero HTTP calls.
    assert grounder.locate(screen_a, "click Save", ocr_text="Save") == verified
    assert grounder.stats.http_calls == 0

    # Different screen: the fingerprint misses and the VLM is asked instead.
    match = grounder.locate(screen_b, "click Save", ocr_text="Save")
    assert match is not None
    assert match.point == (80, 40)
    assert grounder.stats.http_calls == 1
    assert cache.fingerprint_rejects == 1


def test_featureless_anchor_is_not_cached() -> None:
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        healed_anchor_cache=HealedAnchorCache(),
        client=_FakeClient("{}"),
    )
    blank = GrounderMatch(point=(100, 100), region=(80, 90, 40, 20), confidence=0.9)
    assert not grounder.record_verified_anchor(_make_png(400, 300), "click", blank)


def test_cache_entry_without_fingerprint_never_hits(tmp_path: Path) -> None:
    png = _make_screen(400, 300, [(100, 100, "Save")])
    key = HealedAnchorCache.make_key("click Save", None, (400, 300))
    cache_file = tmp_path / "anchors.json"
    cache_file.write_text(
        json.dumps(
            {key: {"point": [100, 100], "region": [80, 90, 40, 20], "confidence": 0.9}}
        ),
        encoding="utf-8",
    )
    assert HealedAnchorCache(cache_path=cache_file).get("click Save", None, png) is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            '{"x": 10, "y": 20, "confidence": 0.9}',
            {"x": 10, "y": 20, "confidence": 0.9},
        ),
        ('```json\n{"x": 10, "y": 20}\n```', {"x": 10, "y": 20}),
        ('The target is at {"x": 10, "y": 20}.', {"x": 10, "y": 20}),
        (
            'Per the example {"x": 123, "y": 45, "confidence": 0.92}, '
            'my answer is {"x": 10, "y": 20, "confidence": 0.9}',
            None,
        ),
        ('[{"x": 10, "y": 20}]', None),
        ("no json here", None),
    ],
)
def test_extract_json_object_is_strict(
    reply: str, expected: dict[str, Any] | None
) -> None:
    assert _extract_json_object(reply) == expected


def test_grounder_abstains_on_echoed_example_reply() -> None:
    client = _FakeClient(
        'Example: {"x": 123, "y": 45, "confidence": 0.92}\n'
        'Answer: {"x": 300, "y": 200, "confidence": 0.9}'
    )
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1", model="test-vision", client=client
    )
    assert grounder.locate(_make_png(640, 400), "Click Submit") is None
    assert len(client.bodies) == 1


_DOB_DOSSIER = {**_REVIEW_DOSSIER, "dob": "1988-04-14"}


@pytest.mark.parametrize(
    "text",
    [
        "DOB Apr 14, 1988",
        "DOB 14-Apr-1988",
        "DOB 14 Apr 1988",
        "DOB: Apr 14 1988",
        "DOB April 14th 1988",
        "DOB 1988 Apr 14",
        "DOB 14.04.1988",
        "DOB 14/04/1988",
        "DOB 04/14/1988",
        "DOB 4/14/1988",
        "DOB 4/14/88",
        "DOB 1988.4.14",
    ],
)
def test_dossier_date_matches_every_rendering(text: str) -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    assert projector.dossier_hits(text) == {"dob"}

    masked, count = projector.mask_text(text)
    assert count > 0
    assert not projector.dossier_hits(masked)
    assert unmask_text(masked, projector) == text

    spec = [(text, (10, 10, 220, 20))]
    raw_png = _screen_with_text(spec)
    masked_png, report = mask_screenshot_png(
        raw_png, [OcrTextBox(text, spec[0][1])], projector
    )
    assert report.masked_box_count == 1
    assert report.raw_dossier_leaks == 0
    assert _region_pixels(raw_png, spec[0][1]) != _region_pixels(masked_png, spec[0][1])


def test_dossier_date_twin_is_one_day_in_every_rendering() -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    twin_iso = projector.project("1988-04-14")
    for text in ("Apr 14, 1988", "14.04.1988", "04/14/1988"):
        masked, _ = projector.mask_text(text)
        assert parse_date(masked) & parse_date(twin_iso), (text, masked, twin_iso)


def test_dossier_date_in_us_form_matches_other_forms() -> None:
    projector = SyntheticTwinProjector({"dob": "04/14/1988"}, seed=3)
    for text in ("DOB: Apr 14 1988", "1988-04-14", "14.04.1988"):
        assert projector.dossier_hits(text) == {"dob"}, text


@pytest.mark.parametrize(
    "text", ["DOB Apr 15, 1988", "Visit 2024-01-05", "v1.2.3 build 10.0.19045"]
)
def test_other_dates_are_not_dossier_hits(text: str) -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    assert projector.dossier_hits(text) == set()


def test_leak_audit_flags_an_unrepainted_month_name_date() -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    boxes = [OcrTextBox("DOB Apr 14, 1988", (10, 10, 0, 20))]
    _png, report = mask_screenshot_png(_make_png(400, 120), boxes, projector)
    assert report.raw_dossier_leaks == 1
    assert report.leaked_keys == ("dob",)


def test_date_split_across_boxes_is_masked() -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    spec = [
        ("DOB", (10, 10, 30, 20)),
        ("Apr", (45, 10, 30, 20)),
        ("14,", (80, 10, 25, 20)),
        ("1988", (110, 10, 40, 20)),
    ]
    boxes = [OcrTextBox(text, region) for text, region in spec]
    assert projector.split_hits([b.text for b in boxes]) == {"dob": {1, 2, 3}}
    _png, report = mask_screenshot_png(_screen_with_text(spec), boxes, projector)
    assert report.raw_dossier_leaks == 0
    assert report.masked_box_count == 3


@pytest.mark.parametrize(
    "spec",
    [
        [("DOB04/14/1988", (10, 10, 160, 20))],
        [("04141988", (10, 10, 120, 20))],
        [("04 / 14 / 1988", (10, 10, 160, 20))],
        [("04/14/", (10, 10, 70, 20)), ("1988", (85, 10, 50, 20))],
    ],
)
def test_dates_without_word_boundaries_are_masked(
    spec: list[tuple[str, tuple[int, int, int, int]]],
) -> None:
    projector = SyntheticTwinProjector(_DOB_DOSSIER, seed=42)
    boxes = [OcrTextBox(text, region) for text, region in spec]
    raw_png = _screen_with_text(spec)
    masked_png, report = mask_screenshot_png(raw_png, boxes, projector)
    assert report.masked_box_count == len(spec)
    assert report.raw_dossier_leaks == 0
    for _text, region in spec:
        assert _region_pixels(raw_png, region) != _region_pixels(masked_png, region)

    # Left unrepainted, the same boxes are reported as a leak.
    bare = [OcrTextBox(text, (x, y, 0, h)) for text, (x, y, _w, h) in spec]
    _png, unrepainted = mask_screenshot_png(_make_png(400, 120), bare, projector)
    assert unrepainted.leaked_keys == ("dob",)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Mary O'Brien", "OBRIEN"),
        ("Mary O'Brien", "MARY OBRIEN"),
        ("Mary O'Brien", "O'BRIEN, MARY"),
        ("Mary O'Brien", "O’Brien"),
        ("Anne Smith-Jones", "SMITHJONES, ANNE"),
        ("Anne Smith-Jones", "Smith Jones"),
        ("Mary OBrien", "O'Brien, Mary"),
    ],
)
def test_punctuation_joined_names_are_masked_and_audited(name: str, text: str) -> None:
    projector = SyntheticTwinProjector({"patient_name": name}, seed=7)
    assert projector.dossier_hits(text) == {"patient_name"}

    masked, count = projector.mask_text(text)
    assert count > 0
    assert not projector.dossier_hits(masked), masked
    for joined in ("obrien", "smithjones", "brien", "smith", "jones"):
        assert joined not in masked.casefold().replace("'", "")
    assert unmask_text(masked, projector) == text

    spec = [(text, (10, 10, 220, 20))]
    _png, report = mask_screenshot_png(
        _screen_with_text(spec), [OcrTextBox(text, spec[0][1])], projector
    )
    assert report.masked_box_count == 1
    assert report.raw_dossier_leaks == 0

    _png, unrepainted = mask_screenshot_png(
        _make_png(400, 120), [OcrTextBox(text, (10, 10, 0, 20))], projector
    )
    assert unrepainted.leaked_keys == ("patient_name",)


@pytest.mark.parametrize("text", ["DOB Apr 14, 1988", "OBRIEN"])
def test_grounder_repaints_dates_and_joined_names(text: str) -> None:
    spec = [(text, (10, 10, 220, 20))]
    raw_png = _screen_with_text(spec)
    client = _FakeClient('{"x": 200, "y": 60, "confidence": 0.9}')
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        projector=SyntheticTwinProjector(
            {**_DOB_DOSSIER, "patient_name": "Mary O'Brien"}, seed=42
        ),
        ocr_provider=lambda _png: [OcrTextBox(text, spec[0][1])],
        client=client,
        use_som=False,
    )

    assert grounder.locate(raw_png, "Click Save") is not None
    assert len(client.bodies) == 1
    sent = _sent_png(client.bodies[0])
    assert _region_pixels(sent, spec[0][1]) != _region_pixels(raw_png, spec[0][1])


_OPEN_X = 710


def _patient_list(rows: list[str]) -> bytes:
    """One row per patient, 50 px apart from y=40, each ending in ``Open``."""
    img = Image.new("RGB", (800, 200), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    for i, label in enumerate(rows):
        cy = 40 + 50 * i
        draw.text((40, cy - 6), label, fill=(20, 20, 20), font=font)
        draw.text((420, cy - 6), "Active", fill=(20, 20, 20), font=font)
        draw.rectangle(
            (_OPEN_X - 36, cy - 12, _OPEN_X + 36, cy + 12), outline=(20, 20, 20)
        )
        draw.text((_OPEN_X - 14, cy - 6), "Open", fill=(20, 20, 20), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_ADA = "Ada Lovelace   MRN-448812"
_BYRON = "Byron Keats   MRN-551203"
_GRACE = "Grace Hopper   MRN-660917"


def _list_grounder(cache: HealedAnchorCache) -> tuple[ZdrVlmGrounder, _FakeClient]:
    client = _FakeClient('{"x": null, "y": null, "confidence": 0.0}')
    grounder = ZdrVlmGrounder(
        endpoint_url="http://vlm.invalid/v1",
        model="test-vision",
        healed_anchor_cache=cache,
        client=client,
        use_som=False,
    )
    return grounder, client


def test_healed_anchor_is_not_replayed_onto_another_row() -> None:
    """Grok's probe: identical ``Open`` buttons, one per patient row."""
    intent = "open the chart for Ada Lovelace"
    recorded = _patient_list([_ADA, _BYRON, _GRACE])
    cache = HealedAnchorCache()
    grounder, client = _list_grounder(cache)
    verified = GrounderMatch(
        point=(_OPEN_X, 40), region=(_OPEN_X - 36, 28, 72, 24), confidence=0.95
    )
    assert grounder.record_verified_anchor(recorded, intent, verified)

    # Same screen: hit with zero HTTP calls.
    assert grounder.locate(recorded, intent) == verified
    assert grounder.stats.http_calls == 0

    # Rows reordered, Ada now on row 2 (y=90): the cache misses and the VLM
    # is asked; the recorded point (Byron's row) is not returned.
    client.content = f'{{"x": {_OPEN_X}, "y": 90, "confidence": 0.9}}'
    reordered = grounder.locate(_patient_list([_BYRON, _ADA, _GRACE]), intent)
    assert reordered is not None
    assert reordered.point == (_OPEN_X, 90)
    assert grounder.stats.http_calls == 1
    assert cache.fingerprint_rejects == 1

    # Ada absent: the cache misses, the VLM abstains, nothing is clicked.
    client.content = '{"x": null, "y": null, "confidence": 0.0}'
    absent = grounder.locate(_patient_list([_BYRON, _GRACE]), intent)
    assert absent is None
    assert grounder.stats.http_calls == 2
    assert cache.fingerprint_rejects == 2
    assert grounder.stats.cache_hits == 1


def test_healed_anchor_misses_when_the_row_is_not_unique() -> None:
    """Two rows with the same control and content make the cached point ambiguous."""
    intent = "open the chart for Ada Lovelace"
    screen = _patient_list([_ADA, _BYRON, _ADA])
    cache = HealedAnchorCache()
    grounder, client = _list_grounder(cache)
    verified = GrounderMatch(
        point=(_OPEN_X, 40), region=(_OPEN_X - 36, 28, 72, 24), confidence=0.95
    )
    assert grounder.record_verified_anchor(screen, intent, verified)

    assert grounder.locate(screen, intent) is None
    assert len(client.bodies) == 1
    assert cache.fingerprint_rejects == 1


def _patient_cards(cards: list[tuple[str, str]]) -> bytes:
    """Two-line ``(name, button)`` cards: the name 28 px above the button."""
    img = Image.new("RGB", (800, 240), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    for i, (name, button) in enumerate(cards):
        cy = 70 + 110 * i
        draw.text((40, cy - 28 - 6), name, fill=(20, 20, 20), font=font)
        draw.rectangle(
            (_OPEN_X - 36, cy - 12, _OPEN_X + 36, cy + 12), outline=(20, 20, 20)
        )
        draw.text((_OPEN_X - 14, cy - 6), button, fill=(20, 20, 20), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_healed_anchor_misses_when_the_card_above_the_button_changes() -> None:
    """The button's row is unique; only the name line 28 px above identifies it."""
    intent = "open the chart for Ada Lovelace"
    recorded = _patient_cards([(_ADA, "Open"), (_GRACE, "Resume")])
    cache = HealedAnchorCache()
    grounder, client = _list_grounder(cache)
    verified = GrounderMatch(
        point=(_OPEN_X, 70), region=(_OPEN_X - 36, 58, 72, 24), confidence=0.95
    )
    assert grounder.record_verified_anchor(recorded, intent, verified)

    assert grounder.locate(recorded, intent) == verified
    assert grounder.stats.http_calls == 0

    # Ada's card now shows Byron; the button and its row are unchanged.
    replaced = _patient_cards([(_BYRON, "Open"), (_GRACE, "Resume")])
    assert grounder.locate(replaced, intent) is None
    assert len(client.bodies) == 1
    assert cache.fingerprint_rejects == 1


def test_cache_entry_without_row_band_never_hits(tmp_path: Path) -> None:
    screen = _patient_list([_ADA, _BYRON])
    cache_file = tmp_path / "anchors.json"
    cache = HealedAnchorCache(cache_path=cache_file)
    verified = GrounderMatch(
        point=(_OPEN_X, 40), region=(_OPEN_X - 36, 28, 72, 24), confidence=0.95
    )
    assert cache.put("open Ada", None, screen, verified)
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    for entry in data.values():
        del entry["fingerprint"]["band"]
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    assert (
        HealedAnchorCache(cache_path=cache_file).get("open Ada", None, screen) is None
    )
