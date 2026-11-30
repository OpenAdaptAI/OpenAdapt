"""The 2x crop re-read of a scoped identity strip.

When the full-frame read of a step's identifier region (an active-record
banner) does not verify and does not name another record, the OCR identity
tier reads a 2x bicubic upscale of that region once more. These tests pin
both sides: a strip too small to read at native size verifies from the 2x
read, and a 2x read of another record still mismatches. A native read that
names another record is final and is never re-read.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from PIL import Image

from openadapt_flow.ir import ActionKind, Anchor, Resolution, Step, Workflow
from openadapt_flow.runtime import identity_template as itmpl
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.vision.ocr import OcrLine

FRAME = (1120, 400)
BANNER = (600, 100, 400, 20)
RECORDED = "Active record: Ada Lovelace MRN 36428"


class _Vision:
    """OCR that answers the full frame with ``native`` (None reads nothing)
    and any other image with ``upscaled``."""

    def __init__(self, native: Optional[str], upscaled: Optional[str]) -> None:
        self.native = native
        self.upscaled = upscaled
        self.sizes: list[tuple[int, int]] = []

    def ocr(self, png: bytes, region: Any = None) -> list[OcrLine]:
        with Image.open(io.BytesIO(png)) as image:
            size = image.size
        self.sizes.append(size)
        if size == FRAME:
            if self.native is None:
                return []
            x, y, w, h = BANNER
            return [
                OcrLine(
                    text=self.native,
                    region=(x + 4, y + 3, w - 8, h - 6),
                    confidence=0.99,
                )
            ]
        if self.upscaled is None:
            return []
        w, h = size
        return [
            OcrLine(text=self.upscaled, region=(8, 6, w - 16, h - 12), confidence=0.99)
        ]


def _check(
    native: Optional[str],
    upscaled: Optional[str],
    *,
    hashed: bool,
    recorded: str = RECORDED,
) -> Any:
    buf = io.BytesIO()
    Image.new("RGB", FRAME, "white").save(buf, format="PNG")
    anchor = Anchor(
        region=(20, 88, 160, 64),
        click_point=(100, 120),
        template="templates/open.png",
        identifier_region=BANNER,
        context_text=None if hashed else recorded,
        identity_template=itmpl.build_identity_template(recorded) if hashed else None,
    )
    step = Step(id="open", intent="Open chart", action=ActionKind.CLICK, anchor=anchor)
    workflow = Workflow(name="banner", viewport=FRAME, steps=[step])
    vision = _Vision(native, upscaled)
    replayer = Replayer(SimpleNamespace(viewport=FRAME), vision=vision)
    check = replayer._verify_identity_ocr(
        step,
        Resolution(rung="template", point=(100, 120), confidence=1.0, elapsed_ms=0.0),
        buf.getvalue(),
        {},
        workflow,
    )
    return check, vision.sizes


@pytest.mark.parametrize("hashed", [False, True])
def test_unreadable_strip_verifies_from_the_2x_read(hashed: bool) -> None:
    check, sizes = _check(None, RECORDED, hashed=hashed)
    assert check.status == "verified"
    assert sizes[0] == FRAME
    assert sizes[1] == (BANNER[2] * 2, BANNER[3] * 2)


WRONG_RECORDS = [
    "Active record: Ida Lovelace MRN 36428",
    "Active record: Ada Lovelace MRN 36429",
    "Active record: Grace Hopper MRN 48213",
]


@pytest.mark.parametrize("hashed", [False, True])
@pytest.mark.parametrize("wrong", WRONG_RECORDS)
def test_2x_read_of_another_record_still_refuses(wrong: str, hashed: bool) -> None:
    check, sizes = _check(None, wrong, hashed=hashed)
    assert check.status != "verified"
    assert len(sizes) >= 2  # the 2x read happened and did not rescue it


@pytest.mark.parametrize("hashed", [False, True])
@pytest.mark.parametrize("wrong", WRONG_RECORDS)
def test_native_read_of_another_record_is_final(wrong: str, hashed: bool) -> None:
    """A 2x read that would show the recorded record must not overrule a
    native read naming another one."""
    check, sizes = _check(wrong, RECORDED, hashed=hashed)
    assert check.status == "mismatch"
    assert (BANNER[2] * 2, BANNER[3] * 2) not in sizes


NEAR_MISSES = [
    ("Ada Lovelace DOB 1947-03-14", "Ada Lovelace DOB 1947-03-15"),
    ("Last Name Nam DOB 1961-03-14", "Last Name Na DOB 1961-03-14"),
    ("Last Name Dae DOB 1961-03-14", "Last Name Da DOB 1961-03-14"),
    ("Last Name Ada DOB 1961-03-14", "Last Name Ida DOB 1961-03-14"),
]


@pytest.mark.parametrize(("recorded", "observed"), NEAR_MISSES)
def test_2x_read_of_a_near_miss_still_refuses(recorded: str, observed: str) -> None:
    for hashed in (False, True):
        check, _sizes = _check(None, observed, hashed=hashed, recorded=recorded)
        assert check.status != "verified", (hashed, observed)
        positive, _ = _check(None, recorded, hashed=hashed, recorded=recorded)
        assert positive.status == "verified", (hashed, recorded)
