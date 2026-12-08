"""An image scrub that read no text is reported as needing review, not as clean.

When text detection reads no words from a screenshot, the scrubbed image is
unchanged and has zero redacted regions, exactly like a screenshot that held
nothing sensitive. These tests pin that such a result, and any result from a
provider that returns pixels only, is flagged for a person to check.
"""

from __future__ import annotations

import pytest
from PIL import Image

from openadapt_privacy.base import Modality, ScrubbingProvider
from openadapt_privacy.image_review import (
    NO_TEXT_READ,
    NOT_REPORTED,
    ImageScrubReport,
    from_detection,
)
from openadapt_privacy.loaders import Recording, Screenshot


class _PixelsOnlyScrubber(ScrubbingProvider):
    """Returns pixels and says nothing about what its detection read."""

    name: str = "pixels-only"
    capabilities: list[str] = [Modality.TEXT, Modality.PIL_IMAGE]

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        return text

    def scrub_dict(self, input_dict: dict) -> dict:
        return input_dict.copy()

    def scrub_image(self, image: Image.Image, fill_color: int | None = None) -> Image.Image:
        return image.copy()


class _ReportingScrubber(_PixelsOnlyScrubber):
    """Reports a fixed number of words read for every image."""

    name: str = "reporting"
    words: int = 0

    def scrub_image_report(
        self, image: Image.Image, fill_color: int | None = None
    ) -> ImageScrubReport:
        return from_detection(image.copy(), regions_redacted=0, words_read=self.words)


def _recording() -> Recording:
    return Recording(
        task_description="synthetic",
        screenshots=[
            Screenshot(id=1, action_id=1, timestamp=0.0, image=Image.new("RGB", (8, 8))),
            Screenshot(id=2, action_id=2, timestamp=1.0, image=Image.new("RGB", (8, 8))),
        ],
    )


def test_no_words_read_needs_review_not_a_clean_zero() -> None:
    report = from_detection(Image.new("RGB", (4, 4)), regions_redacted=0, words_read=0)
    assert report.needs_review is True
    assert report.reason == NO_TEXT_READ
    assert report.regions_redacted == 0

    read = from_detection(Image.new("RGB", (4, 4)), regions_redacted=0, words_read=12)
    assert read.needs_review is False
    assert read.reason is None


def test_pixels_only_provider_is_never_reported_clean() -> None:
    report = _PixelsOnlyScrubber().scrub_image_report(Image.new("RGB", (4, 4)))
    assert report.needs_review is True
    assert report.reason == NOT_REPORTED
    assert report.regions_redacted is None


def test_recording_scrub_flags_images_ocr_could_not_read() -> None:
    scrubbed = _recording().scrub(_ReportingScrubber(words=0))
    evidence = scrubbed.metadata["_openadapt_privacy"]
    assert evidence["status"] == "needs_review"
    assert evidence["screenshots_needing_review"] == [0, 1]
    assert all(s.image is not None and s.path is None for s in scrubbed.screenshots)


def test_recording_scrub_flags_pixels_only_providers() -> None:
    evidence = _recording().scrub(_PixelsOnlyScrubber()).metadata["_openadapt_privacy"]
    assert evidence["status"] == "needs_review"
    assert evidence["screenshots_needing_review"] == [0, 1]


def test_recording_scrub_is_completed_when_text_was_read() -> None:
    evidence = _recording().scrub(_ReportingScrubber(words=5)).metadata["_openadapt_privacy"]
    assert evidence["status"] == "completed"
    assert evidence["screenshots_needing_review"] == []


def test_review_list_holds_positions_not_imported_ids() -> None:
    from openadapt_privacy.loaders import DictRecordingLoader

    label = "jane-doe-chart-4471"
    recording = DictRecordingLoader().load_from_dict(
        {
            "task_description": "synthetic",
            "screenshots": [
                {"id": label, "action_id": 1, "timestamp": 0.0},
                {"id": "second", "action_id": 2, "timestamp": 1.0},
            ],
        }
    )
    for screenshot in recording.screenshots:
        screenshot.image = Image.new("RGB", (8, 8))
    scrubbed = recording.scrub(_ReportingScrubber(words=0))
    evidence = scrubbed.metadata["_openadapt_privacy"]
    assert evidence["screenshots_needing_review"] == [0, 1]
    assert label not in repr(scrubbed.metadata)


def test_screenshot_scrub_keeps_its_contract() -> None:
    shot = Screenshot(id=3, action_id=3, timestamp=0.0, image=Image.new("RGB", (8, 8)))
    scrubbed = shot.scrub(_ReportingScrubber(words=0))
    assert isinstance(scrubbed, Screenshot) and scrubbed.path is None


# --- Presidio: the word count comes from the OCR step itself -----------------


class _FakeOCR:
    """Stands in for Tesseract; returns fixed words with boxes."""

    def __init__(self, words: list[str]) -> None:
        self.words = words

    def perform_ocr(self, image: object, **kwargs) -> dict:
        n = len(self.words)
        return {
            "text": list(self.words),
            "left": [i * 10 for i in range(n)],
            "top": [0] * n,
            "width": [8] * n,
            "height": [8] * n,
            "conf": [95.0] * n,
        }

    @staticmethod
    def get_text_from_ocr_dict(ocr_result: dict, separator: str = " ") -> str:
        return separator.join(ocr_result["text"])


class _FakeAnalyzer:
    """Flags the word "Smith" as a PERSON, like a real recognizer would."""

    def analyze(self, text: str, **kwargs):
        from presidio_analyzer import RecognizerResult

        start = text.find("Smith")
        if start < 0:
            return []
        return [RecognizerResult("PERSON", start, start + len("Smith"), 0.9)]


@pytest.fixture
def presidio_image():
    pytest.importorskip("presidio_image_redactor")
    from openadapt_privacy.providers import presidio_image

    return presidio_image


@pytest.mark.parametrize("words", [[], ["", " ", "\t"]])
def test_presidio_report_needs_review_when_ocr_reads_nothing(presidio_image, words) -> None:
    image = Image.new("RGB", (40, 10), (255, 255, 255))
    report = presidio_image.redact_with_report(
        image, analyzer=_FakeAnalyzer(), entities=["PERSON"], fill=0, ocr=_FakeOCR(words)
    )
    assert report.needs_review is True
    assert report.reason == NO_TEXT_READ
    assert report.regions_redacted == 0
    assert report.words_read == 0


def test_presidio_report_redacts_and_vouches_when_ocr_reads_text(presidio_image) -> None:
    image = Image.new("RGB", (40, 10), (255, 255, 255))
    report = presidio_image.redact_with_report(
        image,
        analyzer=_FakeAnalyzer(),
        entities=["PERSON"],
        fill=0,
        ocr=_FakeOCR(["Patient", "Smith"]),
    )
    assert report.needs_review is False
    assert report.words_read == 2
    assert report.regions_redacted == 1
    # The second word's box (x 10..18) is filled; the first is untouched.
    assert report.image.getpixel((12, 4)) == (0, 0, 0)
    assert report.image.getpixel((2, 4)) == (255, 255, 255)
    # The caller's image is not modified.
    assert image.getpixel((12, 4)) == (255, 255, 255)


def test_presidio_report_pixels_match_presidio_redact(presidio_image) -> None:
    from presidio_image_redactor import ImageAnalyzerEngine, ImageRedactorEngine

    image = Image.new("RGB", (60, 10), (255, 255, 255))
    words = ["Dr", "Smith", "today"]
    expected = ImageRedactorEngine(
        ImageAnalyzerEngine(_FakeAnalyzer(), ocr=_FakeOCR(words))
    ).redact(image, fill=0, entities=["PERSON"])
    report = presidio_image.redact_with_report(
        image, analyzer=_FakeAnalyzer(), entities=["PERSON"], fill=0, ocr=_FakeOCR(words)
    )
    assert report.image.tobytes() == expected.tobytes()
    assert report.image.tobytes() != image.tobytes()


@pytest.mark.parametrize(("words", "needs_review"), [([], True), (["Smith"], False)])
def test_presidio_provider_scrub_image_report(
    presidio_image, monkeypatch, words, needs_review
) -> None:
    import presidio_image_redactor

    from openadapt_privacy.providers import presidio

    monkeypatch.setattr(presidio, "_get_analyzer_engine", lambda: _FakeAnalyzer())
    monkeypatch.setattr(presidio, "_get_scrubbing_entities", lambda: ["PERSON"])
    monkeypatch.setattr(presidio_image_redactor, "TesseractOCR", lambda: _FakeOCR(words))

    report = presidio.PresidioScrubbingProvider().scrub_image_report(
        Image.new("RGB", (20, 10), (255, 255, 255))
    )
    assert report.needs_review is needs_review
    assert report.regions_redacted == (0 if needs_review else 1)
