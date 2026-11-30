"""Image scrub results that say whether a clean result can be trusted.

``scrub_image`` returns only pixels. When text detection reads nothing from a
screenshot, the returned image is unchanged, and a caller cannot tell "the
image held no sensitive text" from "OCR could not read the image at all".
Counting the regions in such a result reports zero redactions for an image
that may still show a name or a record number.

``ScrubbingProvider.scrub_image_report`` returns an :class:`ImageScrubReport`
instead. ``needs_review`` is true whenever the provider cannot vouch for the
result: text detection read no words, or the provider does not report what
its detection found. A person must look at such an image before it is treated
as scrubbed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from PIL import Image

#: Text detection ran and read no words, so a missed name cannot be ruled out.
NO_TEXT_READ = "no_text_read"
#: The provider returns pixels only and does not say what detection found.
NOT_REPORTED = "provider_does_not_report_text_detection"


@dataclass(frozen=True)
class ImageScrubReport:
    """A scrubbed image and what the scrub can vouch for.

    Attributes:
        image: The scrubbed image.
        needs_review: True when a person must check the image before it is
            treated as scrubbed. A report never claims a clean result it
            cannot support.
        regions_redacted: Regions filled over, or None when unknown.
        words_read: Words text detection read, or None when unknown.
        reason: Why the image needs review (``NO_TEXT_READ`` or
            ``NOT_REPORTED``), or None.
    """

    image: Image.Image
    needs_review: bool
    regions_redacted: Optional[int] = None
    words_read: Optional[int] = None
    reason: Optional[str] = None


def unreported(image: Image.Image) -> ImageScrubReport:
    """Report for a provider that returns pixels only: needs review."""
    return ImageScrubReport(image=image, needs_review=True, reason=NOT_REPORTED)


def from_detection(
    image: Image.Image, *, regions_redacted: int, words_read: int
) -> ImageScrubReport:
    """Report for a scrub whose text detection read ``words_read`` words."""
    if words_read <= 0:
        return ImageScrubReport(
            image=image,
            needs_review=True,
            regions_redacted=regions_redacted,
            words_read=0,
            reason=NO_TEXT_READ,
        )
    return ImageScrubReport(
        image=image,
        needs_review=False,
        regions_redacted=regions_redacted,
        words_read=words_read,
    )
