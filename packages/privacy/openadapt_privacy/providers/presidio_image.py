"""Presidio image redaction that reports what its text detection read.

Presidio's ``ImageRedactorEngine`` runs OCR, finds sensitive text in what the
OCR read, and fills those regions. When the OCR reads no words, it returns the
image unchanged with no regions, which looks the same as a screenshot that held
nothing sensitive. This module counts the words the OCR read (after Presidio
drops blank boxes and applies any confidence threshold) so the result can say
"needs review" instead of reporting zero redactions.

Importing this module does not import Presidio; :func:`redact_with_report`
does, when it runs.
"""

from __future__ import annotations

from typing import Any, List, Optional

from PIL import Image, ImageChops, ImageDraw

from openadapt_privacy.image_review import ImageScrubReport, from_detection


class _WordCountingOCR:
    """Wrap a Presidio OCR object and count the words its text came from.

    ``ImageAnalyzerEngine.analyze`` calls ``perform_ocr`` and then, on the
    filtered result, ``get_text_from_ocr_dict``. The count is taken there, so
    it is exactly the set of words Presidio searched for sensitive text.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.words_read: Optional[int] = None

    def perform_ocr(self, image: object, **kwargs: Any) -> dict:
        return self._inner.perform_ocr(image, **kwargs)

    def get_text_from_ocr_dict(self, ocr_result: dict, separator: str = " ") -> str:
        words = [
            word
            for word in (ocr_result or {}).get("text", [])
            if isinstance(word, str) and word.strip()
        ]
        self.words_read = (self.words_read or 0) + len(words)
        return self._inner.get_text_from_ocr_dict(ocr_result, separator)


def redact_with_report(
    image: Image.Image,
    *,
    analyzer: Any,
    entities: List[str],
    fill: int,
    ocr: Any = None,
) -> ImageScrubReport:
    """Redact ``image`` with Presidio and report whether OCR read any words.

    Args:
        image: The image to redact.
        analyzer: The provider's configured Presidio ``AnalyzerEngine``.
        entities: Entity types to redact.
        fill: Fill color for redacted regions.
        ocr: OCR object to use; defaults to Presidio's ``TesseractOCR``.

    Returns:
        The redacted image and its review status. If the OCR step was never
        reached, the word count is unknown and the image needs review.
    """
    from presidio_image_redactor import ImageAnalyzerEngine, TesseractOCR

    counter = _WordCountingOCR(ocr if ocr is not None else TesseractOCR())
    boxes = ImageAnalyzerEngine(analyzer, ocr=counter).analyze(image, entities=entities)
    # Fill the regions the way ImageRedactorEngine.redact does, on a copy.
    redacted = ImageChops.duplicate(image)
    draw = ImageDraw.Draw(redacted)
    for box in boxes:
        draw.rectangle(
            [box.left, box.top, box.left + box.width, box.top + box.height], fill=fill
        )
    return from_detection(
        redacted,
        regions_redacted=len(boxes),
        # Never observed: treat as nothing read, which needs review.
        words_read=counter.words_read or 0,
    )
