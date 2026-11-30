"""Template matching across a light/dark theme change.

Scenes are drawn here: a primary button (filled, glyph in the opposite
colour) beside a secondary button with the same glyph, on a panel with a few
text-like bars for context. Recorded in the light theme, replayed in the dark
one, where the panel goes dark, the button fill gets lighter and the glyph
flips from white to near-black.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw

from openadapt_flow import vision
from openadapt_flow.ir import Anchor
from openadapt_flow.runtime.resolver import resolve
from openadapt_flow.vision.polarity_match import find_template_across_theme

LIGHT = {
    "bg": (238, 241, 245),
    "ink": (29, 39, 51),
    "primary": (45, 111, 216),
    "primary_ink": (255, 255, 255),
    "secondary": (123, 135, 148),
    "secondary_ink": (255, 255, 255),
}
DARK = {
    "bg": (21, 25, 31),
    "ink": (227, 232, 238),
    "primary": (91, 155, 255),
    "primary_ink": (13, 21, 32),
    "secondary": (141, 153, 166),
    "secondary_ink": (13, 21, 32),
}
PRIMARY = (100, 92, 48, 40)
SECONDARY = (160, 92, 48, 40)
# The recorded crop: both buttons and the labels around them.
CROP = (80, 64, 160, 64)
CLICK = (124, 112)


def _disk(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], ink: Any) -> None:
    x, y, w, h = box
    cx, cy = x + w // 2, y + h // 2
    draw.rectangle((cx - 10, cy - 10, cx + 10, cy + 10), outline=ink, width=2)
    draw.rectangle((cx - 5, cy - 10, cx + 5, cy - 4), fill=ink)
    draw.rectangle((cx - 6, cy + 2, cx + 6, cy + 8), outline=ink, width=2)


def _cross(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], ink: Any) -> None:
    x, y, w, h = box
    cx, cy = x + w // 2, y + h // 2
    draw.line((cx - 9, cy - 9, cx + 9, cy + 9), fill=ink, width=3)
    draw.line((cx - 9, cy + 9, cx + 9, cy - 9), fill=ink, width=3)


def _button(
    draw: ImageDraw.ImageDraw, box: Any, fill: Any, ink: Any, glyph: Any
) -> None:
    x, y, w, h = box
    draw.rounded_rectangle((x, y, x + w, y + h), radius=4, fill=fill)
    glyph(draw, box, ink)


def _scene(
    theme: dict[str, Any],
    *,
    primary_glyph: Any = _disk,
    shift: tuple[int, int] = (0, 0),
    extra_copy_at: tuple[int, int] | None = None,
) -> Image.Image:
    image = Image.new("RGB", (480, 260), theme["bg"])
    draw = ImageDraw.Draw(image)
    dx, dy = shift
    # Text-like bars give the crop context of its own.
    for i, (bx, by, bw) in enumerate(((84, 70, 60), (150, 70, 40), (84, 138, 120))):
        draw.rectangle(
            (bx + dx, by + dy, bx + dx + bw, by + dy + 6 + i), fill=theme["ink"]
        )
    px, py, pw, ph = PRIMARY
    _button(
        draw,
        (px + dx, py + dy, pw, ph),
        theme["primary"],
        theme["primary_ink"],
        primary_glyph,
    )
    sx, sy, sw, sh = SECONDARY
    _button(
        draw,
        (sx + dx, sy + dy, sw, sh),
        theme["secondary"],
        theme["secondary_ink"],
        _disk,
    )
    if extra_copy_at is not None:
        crop = image.crop((CROP[0], CROP[1], CROP[0] + CROP[2], CROP[1] + CROP[3]))
        image.paste(crop, extra_copy_at)
    return image


def _png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _crop(image: Image.Image, region: tuple[int, int, int, int]) -> bytes:
    x, y, w, h = region
    return _png(image.crop((x, y, x + w, y + h)))


RECORDED = _crop(_scene(LIGHT), CROP)
CLICK_OFFSET = (CLICK[0] - CROP[0], CLICK[1] - CROP[1])


def _find(screen: Image.Image, template: bytes = RECORDED, **kw: Any) -> Any:
    return find_template_across_theme(
        _png(screen),
        template,
        expected_region=kw.pop("expected_region", CROP),
        click_offset=kw.pop("click_offset", CLICK_OFFSET),
        **kw,
    )


def test_light_recording_found_on_dark_screen() -> None:
    match = _find(_scene(DARK))
    assert match is not None
    assert tuple(match.region) == CROP
    assert match.confidence >= 0.9


def test_dark_recording_found_on_light_screen() -> None:
    match = _find(_scene(LIGHT), template=_crop(_scene(DARK), CROP))
    assert match is not None
    assert tuple(match.region) == CROP


def test_found_on_dark_screen_at_display_scale() -> None:
    dark = _scene(DARK)
    big = dark.resize((dark.width * 3 // 2, dark.height * 3 // 2), Image.BICUBIC)
    expected = tuple(int(round(v * 1.5)) for v in CROP)
    match = _find(big, expected_region=expected, scale=1.5)
    assert match is not None
    assert abs(match.region[0] - expected[0]) <= 3
    assert abs(match.region[1] - expected[1]) <= 3


def test_plain_grayscale_matcher_misses_the_dark_screen() -> None:
    # The case this pass exists for: the shipped matcher at its threshold.
    assert vision.find_template(_png(_scene(DARK)), RECORDED, threshold=0.985) is None


def test_same_theme_screen_is_left_to_the_grayscale_matcher() -> None:
    assert _find(_scene(LIGHT)) is None


def test_look_alike_icons_refused() -> None:
    """A crop of the primary button alone also fits the secondary button
    (same glyph, other colour). Edge orientation cannot tell them apart, so
    the pass must refuse rather than pick one."""
    px, py, pw, ph = PRIMARY
    tight = (px - 4, py - 4, pw + 8, ph + 8)
    assert (
        _find(
            _scene(DARK),
            template=_crop(_scene(LIGHT), tight),
            expected_region=tight,
            click_offset=(pw // 2 + 4, ph // 2 + 4),
        )
        is None
    )


def test_second_copy_of_the_whole_crop_refused() -> None:
    screen = _scene(DARK, extra_copy_at=(260, 170))
    assert _find(screen) is None


def test_different_icon_in_the_clicked_slot_refused() -> None:
    """The context still matches but the control under the click point is a
    different glyph: the click window check refuses it."""
    assert _find(_scene(DARK, primary_glyph=_cross)) is None


def _disk_with_marks(draw: ImageDraw.ImageDraw, box: Any, ink: Any) -> None:
    _disk(draw, box, ink)
    x, y, w, h = box
    cx, cy = x + w // 2, y + h // 2
    for dx in (-14, 14):
        for dy in (-14, -7, 0, 7, 14):
            draw.rectangle(
                (cx + dx - 2, cy + dy - 2, cx + dx + 2, cy + dy + 2), fill=ink
            )


def test_control_with_added_marks_refused() -> None:
    """Every recorded edge is still there (the click window scores about 0.9)
    but the control gained marks the recording did not have: the crop explains
    too few of the live edges, so it is refused."""
    assert _find(_scene(DARK, primary_glyph=_disk_with_marks)) is None


def test_moved_target_refused() -> None:
    assert _find(_scene(DARK, shift=(150, 60))) is None


def test_featureless_crop_refused() -> None:
    blank = _png(Image.new("RGB", CROP[2:], LIGHT["bg"]))
    assert _find(_scene(DARK), template=blank) is None


def _vision_without_text(**extra: Any) -> Any:
    return SimpleNamespace(
        find_template=vision.find_template,
        find_text=lambda *a, **k: None,
        **extra,
    )


def test_resolver_takes_the_theme_match_as_the_template_rung() -> None:
    anchor = Anchor(template="t.png", region=CROP, click_point=CLICK)
    resolved = resolve(
        anchor,
        _png(_scene(DARK)),
        _vision_without_text(find_template_across_theme=find_template_across_theme),
        None,
        "click save",
        template_png=RECORDED,
        viewport=(480, 260),
    )
    assert resolved is not None
    resolution, region = resolved
    assert resolution.rung == "template"
    assert resolution.point == CLICK
    assert tuple(region) == CROP


def test_resolver_leaves_a_labeled_target_to_ocr() -> None:
    calls: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return find_template_across_theme(*args, **kwargs)

    anchor = Anchor(
        template="t.png", region=CROP, click_point=CLICK, ocr_text="Save appointment"
    )
    resolved = resolve(
        anchor,
        _png(_scene(DARK)),
        _vision_without_text(find_template_across_theme=spy),
        None,
        "click save",
        template_png=RECORDED,
        viewport=(480, 260),
    )
    assert calls == []
    assert resolved is None or resolved[0].rung not in ("template", "template_global")


def test_resolver_without_the_pass_is_unchanged() -> None:
    anchor = Anchor(template="t.png", region=CROP, click_point=CLICK)
    resolved = resolve(
        anchor,
        _png(_scene(DARK)),
        _vision_without_text(),
        None,
        "click save",
        template_png=RECORDED,
        viewport=(480, 260),
    )
    assert resolved is None or resolved[0].rung not in ("template", "template_global")
