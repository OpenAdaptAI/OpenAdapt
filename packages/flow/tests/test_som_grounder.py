"""Unit tests for Set-of-Mark (SoM) candidate tagging and ZdrVlmGrounder SoM mode."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.runtime import som_grounder
from openadapt_flow.runtime.grounder import GrounderMatch
from openadapt_flow.runtime.som_grounder import (
    SomCandidate,
    parse_som_selection,
    propose_som_candidates,
    render_som_overlay,
)
from openadapt_flow.runtime.synthetic_twin_mask import (
    OcrTextBox,
    SyntheticTwinProjector,
)
from openadapt_flow.runtime.zdr_vlm_grounder import (
    ZdrVlmGrounder,
    zdr_grounder_from_env,
)


def _to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _render_form_fixture() -> tuple[bytes, tuple[int, int, int, int], list[OcrTextBox]]:
    """Render a synthetic form with PHI header, blank input, icon, and Submit button."""
    img = Image.new("RGB", (640, 380), (246, 248, 250))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()

    # Header with PHI
    draw.rectangle((0, 0, 640, 48), fill=(25, 65, 115))
    draw.text(
        (16, 16),
        "Patient: Ada Lovelace  MRN-482910  DOB: 1988-04-14",
        fill=(255, 255, 255),
        font=font,
    )

    # Blank input field
    draw.text((32, 92), "Date of Birth", fill=(30, 35, 45), font=font)
    draw.rectangle(
        (160, 84, 420, 118), fill=(255, 255, 255), outline=(120, 130, 145), width=2
    )

    # Compact toolbar icon button
    draw.rectangle(
        (560, 84, 598, 122), fill=(255, 255, 255), outline=(100, 110, 130), width=2
    )
    draw.line((572, 96, 586, 110), fill=(40, 50, 70), width=2)

    # Cancel and Submit buttons
    draw.rectangle(
        (300, 260, 420, 302), fill=(190, 55, 55), outline=(130, 30, 30), width=2
    )
    draw.text((336, 276), "Cancel", fill=(255, 255, 255), font=font)

    submit_box = (450, 260, 140, 42)
    sx, sy, sw, sh = submit_box
    draw.rectangle(
        (sx, sy, sx + sw, sy + sh), fill=(24, 128, 72), outline=(14, 92, 50), width=2
    )
    draw.text((sx + 44, sy + 16), "Submit", fill=(255, 255, 255), font=font)

    ocr_boxes = [
        OcrTextBox("Patient: Ada Lovelace", (14, 12, 200, 24)),
        OcrTextBox("MRN-482910", (220, 12, 110, 24)),
        OcrTextBox("DOB: 1988-04-14", (340, 12, 140, 24)),
        OcrTextBox("Date of Birth", (30, 88, 110, 20)),
        OcrTextBox("Cancel", (300, 260, 120, 42)),
        OcrTextBox("Submit", submit_box),
    ]
    return _to_png(img), submit_box, ocr_boxes


def _point_in_box(
    point: tuple[int, int], box: tuple[int, int, int, int], pad: int = 2
) -> bool:
    px, py = point
    x, y, w, h = box
    return (x - pad) <= px <= (x + w + pad) and (y - pad) <= py <= (y + h + pad)


def test_propose_som_candidates_detects_controls_and_merges_ocr() -> None:
    png, submit_box, ocr_boxes = _render_form_fixture()
    candidates = propose_som_candidates(png, ocr_boxes=ocr_boxes, max_candidates=48)

    assert len(candidates) >= 4
    assert [c.tag_id for c in candidates] == list(range(1, len(candidates) + 1))

    # Submit button, blank input box, and toolbar icon should all be proposed.
    assert any(_point_in_box(c.center, submit_box) for c in candidates)
    assert any(_point_in_box(c.center, (160, 84, 260, 34)) for c in candidates)
    assert any(_point_in_box(c.center, (560, 84, 38, 38)) for c in candidates)

    # Matching widget carries text from enclosed OCR box.
    submit_cands = [c for c in candidates if _point_in_box(c.center, submit_box)]
    assert submit_cands[0].text == "Submit"


def test_propose_som_candidates_pillow_numpy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png, submit_box, ocr_boxes = _render_form_fixture()
    monkeypatch.setattr(som_grounder, "_detect_widgets_cv2", lambda _b: None)

    candidates = propose_som_candidates(png, ocr_boxes=ocr_boxes, max_candidates=48)
    assert len(candidates) >= 4
    assert any(_point_in_box(c.center, submit_box) for c in candidates)
    assert any(_point_in_box(c.center, (160, 84, 260, 34)) for c in candidates)


def test_propose_som_candidates_respects_max_candidates_and_empty_inputs() -> None:
    png, _, ocr_boxes = _render_form_fixture()
    capped = propose_som_candidates(png, ocr_boxes=ocr_boxes, max_candidates=3)
    assert len(capped) == 3
    assert [c.tag_id for c in capped] == [1, 2, 3]

    assert propose_som_candidates(png, max_candidates=0) == []
    assert propose_som_candidates(b"") == []
    assert propose_som_candidates(b"not-a-png") == []


def test_render_som_overlay_draws_numbered_tags_and_preserves_size() -> None:
    png, submit_box, ocr_boxes = _render_form_fixture()
    candidates = propose_som_candidates(png, ocr_boxes=ocr_boxes)
    overlay_png = render_som_overlay(png, candidates)

    assert overlay_png != png
    with (
        Image.open(io.BytesIO(png)) as orig,
        Image.open(io.BytesIO(overlay_png)) as marked,
    ):
        assert marked.size == orig.size
        # Yellow badge color (255, 240, 60) must be present in the overlay.
        colors = marked.convert("RGB").getcolors(maxcolors=256 * 256)
        assert colors is not None
        assert any(rgb == (255, 240, 60) for _count, rgb in colors)


def test_parse_som_selection_valid_and_strict_rejections() -> None:
    candidates = [
        SomCandidate(tag_id=1, x=10, y=20, w=100, h=40, source="widget", text="Cancel"),
        SomCandidate(
            tag_id=2, x=200, y=20, w=120, h=40, source="widget", text="Submit"
        ),
    ]

    # Valid reply maps cleanly to candidate center and region.
    match = parse_som_selection('{"tag": 2, "confidence": 0.94}', candidates)
    assert isinstance(match, GrounderMatch)
    assert match.point == (260, 40)
    assert match.region == (200, 20, 120, 40)
    assert match.confidence == 0.94

    # Markdown code fence and exact-integer float tag are accepted.
    fenced = parse_som_selection(
        '```json\n{"tag": 1.0, "confidence": 0.80}\n```', candidates
    )
    assert fenced is not None
    assert fenced.point == (60, 40)

    # Abstain, out-of-range, low confidence, malformed, non-integer, boolean -> None.
    assert (
        parse_som_selection('{"abstain": true, "confidence": 0.0}', candidates) is None
    )
    assert parse_som_selection('{"tag": 0, "confidence": 0.95}', candidates) is None
    assert parse_som_selection('{"tag": 99, "confidence": 0.95}', candidates) is None
    assert (
        parse_som_selection(
            '{"tag": 2, "confidence": 0.49}', candidates, min_confidence=0.5
        )
        is None
    )
    assert parse_som_selection('{"tag": 2, "confidence": 1.5}', candidates) is None
    assert parse_som_selection('{"tag": 1.5, "confidence": 0.95}', candidates) is None
    assert parse_som_selection('{"tag": true, "confidence": 0.95}', candidates) is None
    assert parse_som_selection('{"tag": "2", "confidence": 0.95}', candidates) is None
    assert (
        parse_som_selection('{"x": 260, "y": 40, "confidence": 0.95}', candidates)
        is None
    )
    assert parse_som_selection("no json here", candidates) is None
    assert parse_som_selection('{"tag": 1, "confidence": 0.95}', []) is None


class _MockSomVlmServer:
    """Local OpenAI-compatible HTTP server for testing ZdrVlmGrounder SoM mode."""

    def __init__(self) -> None:
        self.reply_payload: dict[str, Any] = {"tag": 1, "confidence": 0.95}
        self.zdr_header: bool = True
        self.requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer
        self._thread: threading.Thread

    def __enter__(self) -> "_MockSomVlmServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                outer.requests.append(json.loads(raw.decode("utf-8")))
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps(outer.reply_payload),
                                }
                            }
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


def test_zdr_grounder_som_with_synthetic_twin_projector() -> None:
    png, submit_box, ocr_boxes = _render_form_fixture()
    dossier = {
        "patient_name": "Ada Lovelace",
        "mrn": "MRN-482910",
        "dob": "1988-04-14",
    }
    projector = SyntheticTwinProjector(dossier, seed=17)
    twin_name = projector.project("Ada Lovelace")

    # Pre-check which tag_id corresponds to the Submit button.
    preview_cands = propose_som_candidates(png, ocr_boxes=ocr_boxes)
    submit_cand = next(c for c in preview_cands if _point_in_box(c.center, submit_box))

    with _MockSomVlmServer() as srv:
        srv.reply_payload = {"tag": submit_cand.tag_id, "confidence": 0.96}
        grounder = ZdrVlmGrounder(
            endpoint_url=srv.url,
            model="test-som-vlm",
            projector=projector,
            ocr_provider=lambda _png: ocr_boxes,
            use_som=True,
        )

        match = grounder.locate(
            png,
            "Click Submit for Ada Lovelace (MRN-482910)",
            ocr_text="Submit",
        )
        assert isinstance(match, GrounderMatch)
        assert _point_in_box(match.point, submit_box)
        assert match.confidence == 0.96
        assert grounder.last_mask_report is not None
        assert grounder.last_mask_report.raw_dossier_leaks == 0
        assert grounder.last_mask_report.masked_box_count == 3
        assert len(grounder.last_som_candidates) >= 4

        # Zero raw PHI leaked into candidate texts or outbound prompt.
        for cand in grounder.last_som_candidates:
            assert "Ada Lovelace" not in cand.text
            assert "MRN-482910" not in cand.text
            assert "1988-04-14" not in cand.text

        content = srv.requests[0]["messages"][0]["content"]
        sent_text = content[1]["text"]
        assert "Ada Lovelace" not in sent_text
        assert "MRN-482910" not in sent_text
        assert twin_name in sent_text
        assert "numbered yellow tags" in sent_text

        # Outbound image has yellow SoM badges rendered after PHI masking.
        data_url = content[0]["image_url"]["url"]
        sent_png = base64.standard_b64decode(data_url.split(",", 1)[1])
        with Image.open(io.BytesIO(sent_png)) as sent_img:
            colors = sent_img.convert("RGB").getcolors(maxcolors=256 * 256)
            assert colors is not None
            assert any(rgb == (255, 240, 60) for _count, rgb in colors)

        # Abstain and invalid tag replies return None cleanly.
        srv.reply_payload = {"abstain": True, "confidence": 0.0}
        assert grounder.locate(png, "Click Submit", ocr_text="Submit") is None

        srv.reply_payload = {"tag": 999, "confidence": 0.99}
        assert grounder.locate(png, "Click Submit", ocr_text="Submit") is None


def test_zdr_grounder_from_env_som_flag() -> None:
    env_base = {"OPENADAPT_ZDR_VLM_URL": "https://zdr.example.internal/v1"}
    g_default = zdr_grounder_from_env(env=env_base)
    assert g_default is not None
    assert g_default._use_som is True

    g_env_off = zdr_grounder_from_env(
        env={**env_base, "OPENADAPT_ZDR_VLM_USE_SOM": "0"}
    )
    assert g_env_off is not None
    assert g_env_off._use_som is False

    g_arg_off = zdr_grounder_from_env(env=env_base, use_som=False)
    assert g_arg_off is not None
    assert g_arg_off._use_som is False


def test_som_grounder_imports_without_vision_stack() -> None:
    script = (
        "import sys\n"
        "class Refuse:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.partition('.')[0] in {'numpy', 'cv2', 'PIL'}:\n"
        "            raise ImportError('refused: ' + name)\n"
        "        return None\n"
        "sys.meta_path.insert(0, Refuse())\n"
        "import openadapt_flow.runtime.som_grounder\n"
        "import openadapt_flow.runtime.zdr_vlm_grounder\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
