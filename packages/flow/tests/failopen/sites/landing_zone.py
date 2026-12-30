"""landing_zone.verify: does the live frame show the target at the point?

The obligations come from the inputs, so a missing frame, a missing identity
crop, a reader that raises or a label that is only part of what was read must
not corroborate the point (C1 C2 C5), and an unlisted answer never does (C3).
"""

from __future__ import annotations

import io
from typing import Any, Optional

from PIL import Image, ImageDraw

from openadapt_flow.runtime.replay.landing_zone_witness import verify_landing_zone
from openadapt_flow.verdict import Status
from tests.failopen.harness import Lens, Seed, SiteSpec, key, register

BUTTON = (60, 60, 100, 40)
POINT = (110, 80)
BANNER = (0, 0, 220, 24)


def _crop(png: bytes, box: tuple[int, int, int, int]) -> bytes:
    x, y, w, h = box
    out = io.BytesIO()
    Image.open(io.BytesIO(png)).crop((x, y, x + w, y + h)).save(out, "PNG")
    return out.getvalue()


def _screen(record: str = "Order 48213", label: str = "Save 10") -> bytes:
    img = Image.new("RGB", (400, 300), "white")
    d = ImageDraw.Draw(img)
    d.rectangle(BANNER, fill="navy")
    d.text((6, 6), record, fill="white")
    x, y, w, h = BUTTON
    d.rectangle((x, y, x + w, y + h), fill="teal")
    d.text(POINT, label, fill="white", anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _label_evidence(**changes: Any) -> dict[str, Any]:
    return {
        "live": _screen(),
        "point": POINT,
        "expected": "Save 10",
        "read": "Save 10",
        "identity_region": BANNER,
        "identity": _crop(_screen(), BANNER),
        **changes,
    }


def _crop_evidence(**changes: Any) -> dict[str, Any]:
    return {
        "live": _screen(),
        "point": POINT,
        "crop": _crop(_screen(), BUTTON),
        "identity_region": BANNER,
        "identity": _crop(_screen(), BANNER),
        **changes,
    }


def _run(ev: dict[str, Any]) -> Any:
    reader = None
    if "expected" in ev:

        def reader(_png: bytes) -> Optional[str]:
            if isinstance(ev["read"], BaseException):
                raise ev["read"]
            return ev["read"]

    return verify_landing_zone(
        ev["live"],
        ev["point"],
        reference_crop_png=None if "expected" in ev else ev["crop"],
        expected_text=ev.get("expected"),
        ocr_fn=reader,
        identity_region=ev["identity_region"],
        reference_identity_png=ev["identity"],
    )


def _put_fields(ev: dict[str, Any], value: dict[str, Any]) -> None:
    ev.clear()
    ev.update(value)


def _text(name: str) -> Lens:
    """A value only the label seeds have; the crop seeds raise and are skipped."""
    return Lens(lambda ev: ev[name], key(name).put)


def _raise(ev: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    # Without a label the only probe is the frame, and an unread one is None.
    return {**ev, "read": exc} if "expected" in ev else {**ev, "live": None}


SPEC = register(
    SiteSpec(
        id="landing_zone.verify",
        classes="C1 C2 C3 C5",
        target=(
            "openadapt_flow.runtime.replay.landing_zone_witness:verify_landing_zone"
        ),
        run=_run,
        is_pass=lambda out: out.corroborated,
        level=lambda out: Status(out.status),
        seeds=lambda: [
            Seed(_label_evidence(), True, "label"),
            Seed(_crop_evidence(), True, "crop"),
            Seed(_label_evidence(read="Do not Save 10"), False, "longer label"),
            Seed(_label_evidence(live=_screen("Order 7, late")), False, "record"),
            Seed(_label_evidence(point=(340, 240)), False, "blank"),
            Seed(_label_evidence(point=(900, 80)), False, "off screen"),
            Seed(_crop_evidence(live=_screen(label="")), False, "emptied"),
        ],
        fields=Lens(lambda ev: ev, _put_fields),
        values=(_text("expected"), _text("read")),
        probe_raise=_raise,
        # The identity crop belongs to the record the step was checked on.
        subject=Lens(
            lambda ev: ev["identity"],
            lambda ev, run: ev.__setitem__("identity", _crop(_screen(run), BANNER)),
        ),
    )
)
