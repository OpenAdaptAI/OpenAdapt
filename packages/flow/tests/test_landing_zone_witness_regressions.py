"""Landing-zone witness edge-case and adversarial regression tests."""

from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.ir import ActionKind, Anchor, Step
from openadapt_flow.runtime.replay.landing_zone_witness import verify_landing_zone
from tests.test_landing_zone_witness import (
    _act,
    _Backend,
    _crop,
    _png,
    _refused,
    _row_point,
    _run_grounded,
    _table,
    _table_without,
)


def test_empty_small_button_reference_refuses_live_delete_button(tmp_path):
    """Empty 60x24 button with outer border must never authorize live 'Delete'."""
    x, y, w, h = 165, 210, 60, 24
    cx, cy = x + w // 2, y + h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).rectangle(
        (x + 3, y + 3, x + w - 4, y + h - 4), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ImageDraw.Draw(live_img).text(
        (cx, cy),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    [evidence] = result.landing_zone_witness
    assert evidence["patch_similarity"] == 0.0
    _refused(result.error, result, "patch_mismatch")


def test_stacked_edit_delete_buttons_refuse_click_across_seam(tmp_path):
    """Clicking inside adjacent 'Delete' (y=219) must not be seeded by 'Edit' across the seam."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    # Two adjacent 28px-tall buttons: Edit [190..217] and Delete [218..245].
    font = ImageFont.load_default(16)
    draw.rectangle((140, 190, 250, 217), fill=(37, 99, 235))
    draw.text((195, 204), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rectangle((140, 218, 250, 245), fill=(220, 38, 38))
    draw.text((195, 232), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (140, 190, 110, 28))

    # Proposed click at (195, 219) lies inside Delete, 1px across the seam.
    error, result, backend = _act(
        tmp_path, (195, 219), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    [evidence] = result.landing_zone_witness
    assert evidence["observed_text"] == "Delete"
    _refused(error, result, "label_mismatch")

    # Proposed click inside Edit at (195, 204) still clicks cleanly.
    ok_err, _ok_res, ok_backend = _act(
        tmp_path, (195, 204), checked=png, label="Edit", crop=edit_crop
    )
    assert ok_err is None and ok_backend.events == [("click", 195, 204)]


@pytest.mark.parametrize(
    ("size", "off_centre"),
    [
        ((60, 32), (20, -10)),
        ((60, 32), (24, -10)),
        ((96, 96), (37, 0)),
    ],
)
def test_intact_off_centre_table_crops_still_match(size, off_centre):
    """Intact off-centre crops must corroborate while erased crops refuse."""
    x, y = _row_point(5)
    dx, dy = off_centre
    x += dx
    y += dy
    w, h = size
    crop = _crop(_table(), (x - w // 2, y - h // 2, w, h))
    intact = verify_landing_zone(_table(), (x, y), reference_crop_png=crop)
    assert intact.corroborated and intact.patch_similarity > 0.95
    erased = verify_landing_zone(_table_without(5), (x, y), reference_crop_png=crop)
    assert not erased.corroborated and erased.patch_similarity < 0.2


def test_off_centre_crop_refuses_click_across_table_row_rule(tmp_path):
    """Template alignment slack must never accept a click across a row boundary."""
    rx, ry = _row_point(5)
    x, y = rx + 20, ry - 10  # inside Ship row
    w, h = 60, 32
    box = (x - w // 2, y - h // 2, w, h)
    crop = _crop(_table(), box)
    # 5px higher lands above the horizontal row rule inside Hold.
    wrong_row = verify_landing_zone(_table(), (x, y - 5), reference_crop_png=crop)
    assert not wrong_row.corroborated and wrong_row.reason == "patch_mismatch"

    # Also verified end-to-end at 125% zoom through the real resolver.
    base = Image.open(io.BytesIO(_table()))
    zoomed = _png(
        base.resize(
            (int(round(base.width * 1.25)), int(round(base.height * 1.25))),
            resample=Image.Resampling.LANCZOS,
        )
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "t.png").write_bytes(crop)
    step = Step(
        id="s",
        intent="ship row",
        action=ActionKind.CLICK,
        anchor=Anchor(template="templates/t.png", region=box, click_point=(x, y)),
    )
    zx, zy = int(round(x * 1.25)), int(round((y - 5) * 1.25))
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([zoomed]), {"s": (zx, zy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_compact_16px_stacked_buttons_refuse_click_at_seam(tmp_path):
    """On compact 16px buttons where Edit's OCR box touches y=218, clicking y=218 must refuse."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rectangle((140, 202, 250, 217), fill=(37, 99, 235))
    draw.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rectangle((140, 218, 250, 233), fill=(220, 38, 38))
    draw.text((195, 226), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (140, 202, 110, 16))

    error, result, backend = _act(
        tmp_path, (195, 218), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")

    ok_err, _ok_res, ok_backend = _act(
        tmp_path, (195, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert ok_err is None and ok_backend.events == [("click", 195, 210)]


def test_empty_button_reference_refuses_newly_drawn_off_centre_icon(tmp_path):
    """Empty 64x36 blue button with 7px background must refuse a newly drawn white 'x' 19px left of centre."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).rectangle(
        (x + 7, y + 7, x + w - 8, y + h - 8), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ld = ImageDraw.Draw(live_img)
    ix, iy = cx - 19, cy
    ld.line((ix - 4, iy - 4, ix + 4, iy + 4), fill=(255, 255, 255), width=2)
    ld.line((ix - 4, iy + 4, ix + 4, iy - 4), fill=(255, 255, 255), width=2)

    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_centred_empty_32x18_button_in_64x36_crop_refuses_newly_drawn_x(tmp_path):
    """Centered 32x18 empty blue button in 64x36 crop must refuse a white x 8px left of center."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    # Page title ensures the clinical modal guard observes the screen.
    ImageDraw.Draw(ref_img).text(
        (70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28)
    )
    # Centered 32x18 blue button (16px horizontal margin, 9px vertical margin).
    ImageDraw.Draw(ref_img).rectangle(
        (cx - 16, cy - 9, cx + 15, cy + 8), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ld = ImageDraw.Draw(live_img)
    ix, iy = cx - 8, cy
    ld.line((ix - 3, iy - 3, ix + 3, iy + 3), fill=(255, 255, 255), width=2)
    ld.line((ix - 3, iy + 3, ix + 3, iy - 3), fill=(255, 255, 255), width=2)

    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "small_empty.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/small_empty.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_cross_boundary_stronger_alignment_blocks_weaker_wrong_row_fallback(tmp_path):
    """At 110% zoom on Ship crop, clicking inside Hold must not fall back to a weaker 0-shift match."""
    rx, ry = _row_point(5)
    x, y = rx + 24, ry - 11  # (1524, 221) inside Ship row
    w, h = 60, 32
    box = (x - w // 2, y - h // 2, w, h)
    crop = _crop(_table(), box)
    base = Image.open(io.BytesIO(_table()))
    zoomed = _png(
        base.resize(
            (int(round(base.width * 1.1)), int(round(base.height * 1.1))),
            resample=Image.Resampling.LANCZOS,
        )
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "t.png").write_bytes(crop)
    step = Step(
        id="s",
        intent="ship row",
        action=ActionKind.CLICK,
        anchor=Anchor(template="templates/t.png", region=box, click_point=(x, y)),
    )
    # (1676, 241) is inside Hold at 110% zoom.
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([zoomed]), {"s": (1676, 241)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_compact_16px_side_by_side_buttons_refuse_click_in_delete(tmp_path):
    """Adjacent 16px-tall horizontal Edit (28px wide) and Delete buttons must separate at x=212."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rectangle((181, 202, 208, 217), fill=(37, 99, 235))
    draw.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rectangle((209, 202, 265, 217), fill=(220, 38, 38))
    draw.text((237, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (181, 202, 28, 16))

    # (212, 210) is 3px inside Delete, horizontally adjacent to Edit.
    error, result, backend = _act(
        tmp_path, (212, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")

    ok_err, _ok_res, ok_backend = _act(
        tmp_path, (195, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert ok_err is None and ok_backend.events == [("click", 195, 210)]


def test_intact_60x32_ship_crop_matches_at_150_percent_zoom():
    """Intact 60x32 Ship crop at 150% zoom must still corroborate cleanly."""
    rx, ry = _row_point(5)
    x, y = rx + 20, ry - 10  # (1520, 222)
    w, h = 60, 32
    crop = _crop(_table(), (x - w // 2, y - h // 2, w, h))
    base = Image.open(io.BytesIO(_table()))
    zoomed = _png(
        base.resize(
            (int(round(base.width * 1.5)), int(round(base.height * 1.5))),
            resample=Image.Resampling.LANCZOS,
        )
    )
    zx, zy = int(round(x * 1.5)), int(round(y * 1.5))  # (2280, 333)
    got = verify_landing_zone(zoomed, (zx, zy), reference_crop_png=crop)
    assert got.corroborated and got.patch_similarity > 0.75


def test_cross_boundary_rejection_persists_across_scales(tmp_path):
    """A stronger cross-boundary match at 100% must prevent a 125% fallback click in Delete."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.text((70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28))
    # 36x32 blue '+' button [164..199] beside red 'Delete' button [200..290].
    draw.rectangle((164, 194, 199, 225), fill=(37, 99, 235))
    draw.text(
        (182, 210),
        "+",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    draw.rectangle((200, 194, 290, 225), fill=(220, 38, 38))
    draw.text(
        (245, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    png = _png(img)
    ref_box = (197 - 28, 210 - 12, 56, 24)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "plus.png").write_bytes(_crop(png, ref_box))
    step = Step(
        id="s",
        intent="add item",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/plus.png", region=ref_box, click_point=(197, 210)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([png]), {"s": (202, 210)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_empty_50x22_button_refuses_newly_drawn_5x5_corner_x(tmp_path):
    """Empty 50x22 blue button in 64x36 crop must refuse a 5x5 1px white x at (-22, -8)."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).text(
        (70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28)
    )
    ImageDraw.Draw(ref_img).rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ld = ImageDraw.Draw(live_img)
    ix, iy = cx - 22, cy - 8
    ld.line((ix - 2, iy - 2, ix + 2, iy + 2), fill=(255, 255, 255), width=1)
    ld.line((ix - 2, iy + 2, ix + 2, iy - 2), fill=(255, 255, 255), width=1)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty50.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty50.png", region=(x, y, w, h), click_point=(cx, cy)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_rounded_compact_horizontal_buttons_refuse_click_in_delete(tmp_path):
    """4px rounded compact horizontal Edit/Delete buttons must still refuse clicking Delete at (212, 210)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rounded_rectangle((181, 202, 208, 217), radius=4, fill=(37, 99, 235))
    draw.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rounded_rectangle((209, 202, 288, 217), radius=4, fill=(220, 38, 38))
    draw.text((248, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (181, 202, 28, 16))
    error, result, backend = _act(
        tmp_path, (212, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")


def test_tight_glyph_edges_do_not_truncate_cancel_all():
    """Tight OCR boxes on 'Cancel all' inside one blue button must stay joined."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    img = Image.new("RGB", (320, 120), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    font = ImageFont.load_default(14)
    draw.text((60, 58), "Cancel all", fill=(255, 255, 255), font=font, anchor="lm")
    arr = np.array(img)[:, :, ::-1]  # BGR
    # Find tight bounding columns of "Cancel" and "all" inside the button.
    inside = arr[40:76, 40:260]
    mask = (inside[:, :, 0] > 200) & (inside[:, :, 1] > 200) & (inside[:, :, 2] > 200)
    cols = np.where(mask.any(axis=0))[0] + 40
    rows = np.where(mask.any(axis=1))[0] + 40
    # Split at the widest word space between "Cancel" and "all".
    diffs = np.diff(cols)
    split = int(np.argmax(diffs))
    assert diffs[split] > 2
    box_left = (
        int(cols[0]),
        int(rows[0]),
        int(cols[split] - cols[0] + 1),
        int(rows[-1] - rows[0] + 1),
    )
    box_right = (
        int(cols[split + 1]),
        int(rows[0]),
        int(cols[-1] - cols[split + 1] + 1),
        int(rows[-1] - rows[0] + 1),
    )
    assert _same_label(box_left, box_right, arr) is True


def test_identical_low_contrast_1px_border_still_matches():
    """Identical button with a low-contrast 1px border (step=14) must score 1.000."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle(
        (120, 200, 270, 244), fill=(37, 99, 235), outline=(23, 85, 221), width=1
    )
    draw.text(
        (195, 222),
        "Open chart",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    png = _png(img)
    crop = _crop(png, (115, 195, 160, 54))
    got = verify_landing_zone(png, (195, 222), reference_crop_png=crop)
    assert got.corroborated and got.patch_similarity > 0.99


def test_same_color_blue_buttons_with_1px_gap_refuse_click_in_delete(tmp_path):
    """Two blue buttons separated by a 1px white gap at x=207 must refuse clicking Delete at (212, 210)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rectangle((181, 202, 206, 217), fill=(37, 99, 235))
    draw.text((194, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    # 1px white gap at x=207; Delete starts at x=208.
    draw.rectangle((208, 202, 288, 217), fill=(37, 99, 235))
    draw.text((248, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (181, 202, 26, 16))
    error, result, backend = _act(
        tmp_path, (212, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")


def test_empty_blue_button_refuses_isoluminant_orange_delete_text(tmp_path):
    """Empty 50x22 blue button must refuse newly drawn orange RGB(255,57,0) 'Delete'."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).text(
        (70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28)
    )
    ImageDraw.Draw(ref_img).rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ImageDraw.Draw(live_img).text(
        (cx, cy),
        "Delete",
        fill=(255, 57, 0),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty_blue.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty_blue.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_delete_all_padded_and_delete_now_tight_stay_joined():
    """Single-button multi-word labels ('Delete all' at 12px padded, 'Delete now' at 14px tight) stay joined."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    for text, size, pad in (("Delete all", 12, 2), ("Delete now", 14, 0)):
        img = Image.new("RGB", (320, 120), (245, 245, 245))
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
        draw.text(
            (60, 58),
            text,
            fill=(255, 255, 255),
            font=ImageFont.load_default(size),
            anchor="lm",
        )
        arr = np.array(img)[:, :, ::-1]
        inside = arr[40:76, 40:260]
        mask = (
            (inside[:, :, 0] > 200) & (inside[:, :, 1] > 200) & (inside[:, :, 2] > 200)
        )
        cols = np.where(mask.any(axis=0))[0] + 40
        rows = np.where(mask.any(axis=1))[0] + 40
        diffs = np.diff(cols)
        split = int(np.argmax(diffs))
        assert diffs[split] > 2
        box_a = (
            int(cols[0]) - pad,
            int(rows[0]) - pad,
            int(cols[split] - cols[0] + 1) + 2 * pad,
            int(rows[-1] - rows[0] + 1) + 2 * pad,
        )
        box_b = (
            int(cols[split + 1]) - pad,
            int(rows[0]) - pad,
            int(cols[-1] - cols[split + 1] + 1) + 2 * pad,
            int(rows[-1] - rows[0] + 1) + 2 * pad,
        )
        assert _same_label(box_a, box_b, arr) is True, text


def test_12px_rounded_plus_delete_refuses_cross_boundary_click(tmp_path):
    """12px rounded '+' beside 'Delete' must still block clicking Delete at (202, 210)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.text((70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28))
    draw.rounded_rectangle((164, 194, 199, 225), radius=12, fill=(37, 99, 235))
    draw.text(
        (182, 210),
        "+",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    draw.rounded_rectangle((200, 194, 290, 225), radius=12, fill=(220, 38, 38))
    draw.text(
        (245, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    png = _png(img)
    ref_box = (197 - 28, 210 - 12, 56, 24)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "plus12.png").write_bytes(_crop(png, ref_box))
    step = Step(
        id="s",
        intent="add item",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/plus12.png", region=ref_box, click_point=(197, 210)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([png]), {"s": (202, 210)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_110_percent_zoomed_empty_50x22_button_refuses_5x5_corner_x(tmp_path):
    """At 110% Lanczos zoom, a newly drawn 5x5 corner x on an empty 50x22 button must refuse."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).text(
        (70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28)
    )
    ImageDraw.Draw(ref_img).rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ld = ImageDraw.Draw(live_img)
    ix, iy = cx - 22, cy - 8
    ld.line((ix - 2, iy - 2, ix + 2, iy + 2), fill=(255, 255, 255), width=1)
    ld.line((ix - 2, iy + 2, ix + 2, iy - 2), fill=(255, 255, 255), width=1)
    live_zoomed = live_img.resize((440, 352), resample=Image.Resampling.LANCZOS)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty50z.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty50z.png", region=(x, y, w, h), click_point=(cx, cy)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_zoomed)]), {"s": (215, 244)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


@pytest.mark.parametrize("divider_kind", ["step10", "inset_white"])
def test_compact_buttons_with_subtle_or_inset_divider_refuse_click_in_delete(
    tmp_path, divider_kind
):
    """Both a step-10 full-height divider and an inset white divider at x=209 must refuse Delete."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    if divider_kind == "step10":
        draw.line((209, 202, 209, 217), fill=(27, 89, 225), width=1)
    else:
        draw.line((209, 203, 209, 216), fill=(255, 255, 255), width=1)
    draw.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.text((248, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (181, 202, 28, 16))
    error, result, backend = _act(
        tmp_path, (212, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")


def test_tight_glyph_with_zero_flat_pixels_refuses_click_outside_box():
    """Missing surface evidence inside tight '8' must refuse clicks outside vertically (px==cx) and horizontally."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _point_in_same_control

    img = Image.new("RGB", (320, 120), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    # Rounded blue button around tight '8' + rounded red button directly below
    # at (196, 69, 250, 84) exercises the missing-flat-pixel branch directly.
    draw.rounded_rectangle((194, 52, 206, 67), radius=4, fill=(37, 99, 235))
    draw.text(
        (201, 60),
        "8",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    draw.rounded_rectangle((196, 69, 250, 84), radius=4, fill=(220, 38, 38))
    arr = np.array(img)[:, :, ::-1]
    assert _point_in_same_control((198, 55, 6, 10), (201, 70), arr) is False
    draw.rectangle((209, 52, 265, 67), fill=(220, 38, 38))
    arr2 = np.array(img)[:, :, ::-1]
    assert _point_in_same_control((198, 55, 6, 10), (211, 60), arr2) is False


def test_delete_8_stays_joined_with_1px_padding_and_tight_16px_boxes():
    """'Delete 8' must not be truncated by either 1px padding (10px) or tight 16px boxes (enclosed loop)."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    img = Image.new("RGB", (320, 120), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    draw.text(
        (60, 58),
        "Delete 8",
        fill=(255, 255, 255),
        font=ImageFont.load_default(10),
        anchor="lm",
    )
    arr = np.array(img)[:, :, ::-1]
    assert _same_label((60, 53, 31, 10), (92, 53, 7, 10), arr) is True

    # 16px tight boxes where the interior loop of '8' has 2 flat pixels vs 1 exterior flat pixel.
    img16 = Image.new("RGB", (320, 120), (245, 245, 245))
    d16 = ImageDraw.Draw(img16)
    d16.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    d16.text(
        (60, 58),
        "Delete 8",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="lm",
    )
    arr16 = np.array(img16)[:, :, ::-1]
    assert _same_label((62, 52, 46, 12), (113, 52, 7, 12), arr16) is True


def test_empty_and_banded_buttons_are_never_evidence(tmp_path):
    """Empty solid or striped rectangles carry no target identity at any size, scale, or mutation."""
    cx, cy, w, h = 195, 222, 64, 36
    x, y = cx - w // 2, cy - h // 2

    # 1. Banded 4px blue (235/215 and 235/155) + orange 'Delete'
    for alt_b in (215, 155):
        ref_b = Image.new("RGB", (400, 320), (245, 245, 245))
        db = ImageDraw.Draw(ref_b)
        for row in range(cy - 11, cy + 11):
            col = (
                (37, 99, 235) if ((row - (cy - 11)) // 4) % 2 == 0 else (37, 99, alt_b)
            )
            db.line((cx - 25, row, cx + 24, row), fill=col)
        live_b = ref_b.copy()
        ImageDraw.Draw(live_b).text(
            (cx, cy),
            "Delete",
            fill=(255, 104, 0),
            font=ImageFont.load_default(14),
            anchor="mm",
        )
        crop_b = _crop(_png(ref_b), (x, y, w, h))
        assert (
            verify_landing_zone(
                _png(live_b), (cx, cy), reference_crop_png=crop_b
            ).patch_similarity
            == 0.0
        )

    # 2. Small empty 32x18 (75% Lanczos + corner x) and 32x16 (100% + corner x)
    for bh_i, scale_sz, pt_i, x_pt in (
        (18, (300, 240), (146, 166), (182, 215)),
        (16, (400, 320), (cx, cy), (182, 216)),
    ):
        ref_s = Image.new("RGB", (400, 320), (245, 245, 245))
        ImageDraw.Draw(ref_s).rectangle(
            (cx - 16, cy - bh_i // 2, cx + 15, cy + bh_i // 2 - 1), fill=(37, 99, 235)
        )
        live_s = ref_s.copy()
        ls = ImageDraw.Draw(live_s)
        ls.line(
            (x_pt[0] - 2, x_pt[1] - 2, x_pt[0] + 2, x_pt[1] + 2),
            fill=(255, 255, 255),
            width=1,
        )
        ls.line(
            (x_pt[0] - 2, x_pt[1] + 2, x_pt[0] + 2, x_pt[1] - 2),
            fill=(255, 255, 255),
            width=1,
        )
        if scale_sz != (400, 320):
            live_s = live_s.resize(scale_sz, resample=Image.Resampling.LANCZOS)
        got = verify_landing_zone(
            _png(live_s), pt_i, reference_crop_png=_crop(_png(ref_s), (x, y, w, h))
        )
        assert not got.corroborated and got.patch_similarity == 0.0

    # 3. Empty 50x22 + low-contrast (64,126,255) Delete at 125% Lanczos, and 150% corner x at (257,318)
    ref_50 = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_50).rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235)
    )
    crop_50 = _crop(_png(ref_50), (x, y, w, h))
    live_lc = ref_50.copy()
    ImageDraw.Draw(live_lc).text(
        (cx, cy),
        "Delete",
        fill=(64, 126, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    live_lc_125 = live_lc.resize((500, 400), resample=Image.Resampling.LANCZOS)
    assert not verify_landing_zone(
        _png(live_lc_125), (244, 278), reference_crop_png=crop_50
    ).corroborated

    live_150 = ref_50.resize((600, 480), resample=Image.Resampling.LANCZOS)
    ld150 = ImageDraw.Draw(live_150)
    ld150.line((255, 316, 259, 320), fill=(255, 255, 255), width=1)
    ld150.line((255, 320, 259, 316), fill=(255, 255, 255), width=1)
    assert not verify_landing_zone(
        _png(live_150), (292, 333), reference_crop_png=crop_50
    ).corroborated


@pytest.mark.parametrize("zoom", [0.75, 1.0, 1.1, 1.25, 1.5])
def test_intact_icon_50x22_button_corroborates_at_every_lanczos_zoom(zoom):
    """Positive control: a real 50x22 button with an interior '+' icon matches at every zoom."""
    cx, cy, w, h = 195, 222, 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(ref_img)
    d.rectangle((cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235))
    d.line((cx - 5, cy, cx + 5, cy), fill=(255, 255, 255), width=2)
    d.line((cx, cy - 5, cx, cy + 5), fill=(255, 255, 255), width=2)
    zoomed = ref_img.resize(
        (int(round(400 * zoom)), int(round(320 * zoom))),
        resample=Image.Resampling.LANCZOS,
    )
    got = verify_landing_zone(
        _png(zoomed),
        (int(round(cx * zoom)), int(round(cy * zoom))),
        reference_crop_png=_crop(_png(ref_img), (x, y, w, h)),
    )
    assert got.corroborated and got.patch_similarity > 0.70


@pytest.mark.parametrize(("label", "pt"), [("Save", (192, 222)), ("Pay", (196, 222))])
def test_ordinary_glyph_clicks_on_form_buttons_keep_their_label(tmp_path, label, pt):
    """Clicking directly on an antialiased glyph stroke inside 'Save' or 'Pay' must corroborate."""
    from tests.test_landing_zone_witness import OPEN, _form

    png = _form(label=label)
    err, _res, backend = _act(
        tmp_path, pt, checked=png, label=label, crop=_crop(png, OPEN)
    )
    assert err is None and backend.events == [("click", *pt)]


def test_ocr_padding_bleeding_into_adjacent_button_never_authorizes_delete(tmp_path):
    """14px Edit/Delete touching at x=209 and 10px touching at x=204 must both refuse clicking Delete."""
    # Case 1: 14px Edit/Delete touching at x=209, click (210, 210)
    img1 = Image.new("RGB", (400, 320), (245, 245, 245))
    d1 = ImageDraw.Draw(img1)
    f14 = ImageFont.load_default(14)
    d1.rectangle((181, 202, 208, 217), fill=(37, 99, 235))
    d1.text((195, 210), "Edit", fill=(255, 255, 255), font=f14, anchor="mm")
    d1.rectangle((209, 202, 288, 217), fill=(220, 38, 38))
    d1.text((248, 210), "Delete", fill=(255, 255, 255), font=f14, anchor="mm")
    png1 = _png(img1)
    err1, res1, b1 = _act(
        tmp_path,
        (210, 210),
        checked=png1,
        label="Edit",
        crop=_crop(png1, (181, 202, 28, 16)),
    )
    assert b1.events == []
    _refused(err1, res1, "label_mismatch")

    # Case 2: 10px Edit/Delete touching at x=204 (anchor at x=195 so OCR reads 'Edit'), click (204, 209)
    img2 = Image.new("RGB", (400, 320), (245, 245, 245))
    d2 = ImageDraw.Draw(img2)
    f10 = ImageFont.load_default(10)
    d2.rectangle((184, 202, 203, 217), fill=(37, 99, 235))
    d2.text((195, 210), "Edit", fill=(255, 255, 255), font=f10, anchor="mm")
    d2.rectangle((204, 202, 265, 217), fill=(220, 38, 38))
    d2.text((234, 210), "Delete", fill=(255, 255, 255), font=f10, anchor="mm")
    png2 = _png(img2)
    err2, res2, b2 = _act(
        tmp_path,
        (204, 209),
        checked=png2,
        label="Edit",
        crop=_crop(png2, (184, 202, 20, 16)),
    )
    assert b2.events == []
    _refused(err2, res2, "label_mismatch")


def test_separate_pay_and_later_buttons_do_not_merge_into_pay_later(tmp_path):
    """Adjacent 18px blue Pay (anchor x=184) and red Later buttons at x=200 must never observe 'Pay Later'."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    f18 = ImageFont.load_default(18)
    d.rectangle((164, 198, 199, 224), fill=(37, 99, 235))
    d.text((184, 211), "Pay", fill=(255, 255, 255), font=f18, anchor="mm")
    d.rectangle((200, 198, 260, 224), fill=(220, 38, 38))
    d.text((230, 211), "Later", fill=(255, 255, 255), font=f18, anchor="mm")
    png = _png(img)
    err, res, backend = _act(
        tmp_path,
        (185, 207),
        checked=png,
        label="Pay Later",
        crop=_crop(png, (164, 198, 96, 27)),
    )
    assert backend.events == []
    _refused(err, res, "label_mismatch")


def test_inset_white_divider_refuses_clicks_at_top_row_and_14px_overlap(tmp_path):
    """Inset white divider (y=203..216) must refuse clicking Delete at (210,210), (210,203), and 14px (209,210)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    d.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d.line((209, 203, 209, 216), fill=(255, 255, 255), width=1)
    d.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    d.text((248, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    for pt in ((210, 210), (210, 203), (210, 217)):
        err, res, backend = _act(
            tmp_path, pt, checked=png, label="Edit", crop=_crop(png, (181, 202, 28, 16))
        )
        assert backend.events == []
        _refused(err, res, "label_mismatch")

    img14 = Image.new("RGB", (400, 320), (245, 245, 245))
    d14 = ImageDraw.Draw(img14)
    f14 = ImageFont.load_default(14)
    d14.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d14.line((208, 203, 208, 216), fill=(255, 255, 255), width=1)
    d14.text((195, 210), "Edit", fill=(255, 255, 255), font=f14, anchor="mm")
    d14.text((248, 210), "Delete", fill=(255, 255, 255), font=f14, anchor="mm")
    png14 = _png(img14)
    err14, res14, b14 = _act(
        tmp_path,
        (209, 210),
        checked=png14,
        label="Edit",
        crop=_crop(png14, (181, 202, 28, 16)),
    )
    assert b14.events == []
    _refused(err14, res14, "label_mismatch")


def test_part_verified_cross_boundary_block_refuses_201_on_plus_delete(tmp_path):
    """100x60 crop recorded at (199,210) on '+' must refuse (201,210) inside Delete."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.text((70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28))
    d.rectangle((164, 194, 199, 225), fill=(37, 99, 235))
    d.text(
        (182, 210),
        "+",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    d.rectangle((200, 194, 290, 225), fill=(220, 38, 38))
    d.text(
        (245, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    png = _png(img)
    ref_box = (149, 180, 100, 60)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "p100.png").write_bytes(_crop(png, ref_box))
    step = Step(
        id="s",
        intent="add item",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/p100.png", region=ref_box, click_point=(199, 210)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([png]), {"s": (201, 210)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_rounded_and_thick_bordered_empty_buttons_refuse_low_contrast_delete():
    """Radius-6 rounded and 2px-bordered empty 50x22 buttons are empty outlines and must return 0.0."""
    cx, cy, w, h = 195, 222, 64, 36
    x, y = cx - w // 2, cy - h // 2
    for style in ("radius6", "border2"):
        ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
        d = ImageDraw.Draw(ref_img)
        if style == "radius6":
            d.rounded_rectangle(
                (cx - 25, cy - 11, cx + 24, cy + 10), radius=6, fill=(37, 99, 235)
            )
        else:
            d.rectangle(
                (cx - 25, cy - 11, cx + 24, cy + 10),
                fill=(37, 99, 235),
                outline=(20, 60, 170),
                width=2,
            )
        live_img = ref_img.copy()
        ImageDraw.Draw(live_img).text(
            (cx, cy),
            "Delete",
            fill=(64, 126, 255),
            font=ImageFont.load_default(14),
            anchor="mm",
        )
        live_125 = live_img.resize((500, 400), resample=Image.Resampling.LANCZOS)
        got = verify_landing_zone(
            _png(live_125),
            (244, 278),
            reference_crop_png=_crop(_png(ref_img), (x, y, w, h)),
        )
        assert not got.corroborated and got.patch_similarity == 0.0, style


def test_tight_18px_delete_8_stays_joined_despite_enclosed_loops():
    """18px tight 'Delete 8' where all 6 flat pixels of '8' sit inside loops must stay joined."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    img = Image.new("RGB", (320, 120), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    d.text(
        (60, 58),
        "Delete 8",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="lm",
    )
    arr = np.array(img)[:, :, ::-1]
    assert _same_label((62, 52, 51, 13), (119, 52, 8, 13), arr) is True


@pytest.mark.parametrize(
    ("label", "pt"), [("OK", (190, 222)), ("No", (200, 222)), ("Close", (194, 222))]
)
def test_clicks_inside_enclosed_letter_counters_corroborate(tmp_path, label, pt):
    """Positive control: clicks inside enclosed 'O'/'o' counters of OK, No, Close must click."""
    from tests.test_landing_zone_witness import OPEN, _form

    png = _form(label=label)
    err, _res, backend = _act(
        tmp_path, pt, checked=png, label=label, crop=_crop(png, OPEN)
    )
    assert err is None and backend.events == [("click", *pt)]


@pytest.mark.parametrize(("label", "zoom"), [("Save", 1.25), ("OK", 1.5), ("No", 1.5)])
def test_intact_zoomed_short_form_buttons_without_ocr_still_match(label, zoom):
    """Positive control: intact Save 125%, OK 150%, No 150% must corroborate via crop alone."""
    from tests.test_landing_zone_witness import OPEN, _centre, _form

    ref = _crop(_form(label=label), OPEN)
    got = verify_landing_zone(
        _form(zoom, label=label), _centre(OPEN, zoom), reference_crop_png=ref
    )
    assert got.corroborated, got


def test_red_rounded_delete_inside_blue_toolbar_refuses_210_210(tmp_path):
    """Red rounded Delete inside blue toolbar must not pass vertical enclosure of Edit."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    d.rounded_rectangle((209, 204, 288, 215), radius=5, fill=(220, 38, 38))
    d.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(13),
        anchor="mm",
    )
    png = _png(img)
    for pt in ((210, 210), (209, 210)):
        err, res, backend = _act(
            tmp_path,
            pt,
            checked=png,
            label="Edit",
            crop=_crop(png, (181, 202, 28, 16)),
        )
        assert backend.events == []
        _refused(err, res, "label_mismatch")


def test_antialiased_2x_lanczos_radius12_empty_button_returns_zero():
    """2x Lanczos-downsampled radius-12 empty button is an empty outline and must return 0.0."""
    cx, cy, w, h = 195, 222, 64, 36
    x, y = cx - w // 2, cy - h // 2
    hi = Image.new("RGB", (800, 640), (245, 245, 245))
    ImageDraw.Draw(hi).rounded_rectangle(
        ((cx - 25) * 2, (cy - 11) * 2, (cx + 24) * 2 + 1, (cy + 10) * 2 + 1),
        radius=12,
        fill=(37, 99, 235),
    )
    ref_img = hi.resize((400, 320), resample=Image.Resampling.LANCZOS)
    live_img = ref_img.copy()
    ImageDraw.Draw(live_img).text(
        (cx, cy),
        "Delete",
        fill=(64, 126, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    live_125 = live_img.resize((500, 400), resample=Image.Resampling.LANCZOS)
    got = verify_landing_zone(
        _png(live_125),
        (244, 278),
        reference_crop_png=_crop(_png(ref_img), (x, y, w, h)),
    )
    assert not got.corroborated and got.patch_similarity == 0.0


@pytest.mark.parametrize("shape", ["play_triangle", "stop_square"])
def test_centered_convex_icons_inside_blue_button_corroborate(shape):
    """Positive control: centered white Play triangle and Stop square in 50x22 button corroborate."""
    cx, cy, w, h = 195, 222, 64, 36
    x, y = cx - w // 2, cy - h // 2
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235))
    if shape == "play_triangle":
        d.polygon(
            [(cx - 5, cy - 6), (cx - 5, cy + 6), (cx + 7, cy)], fill=(255, 255, 255)
        )
    else:
        d.rectangle((cx - 5, cy - 5, cx + 5, cy + 5), fill=(255, 255, 255))
    png = _png(img)
    got = verify_landing_zone(
        png, (cx, cy), reference_crop_png=_crop(png, (x, y, w, h))
    )
    assert got.corroborated and (got.patch_similarity or 0.0) > 0.95, got


def test_two_pixel_inset_white_divider_refuses_click_at_bottom_row(tmp_path):
    """2px inset white divider (209..210, 203..216) must refuse clicking Delete at (211, 217)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    d.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d.rectangle((209, 203, 210, 216), fill=(255, 255, 255))
    d.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    d.text((248, 210), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    err, res, backend = _act(
        tmp_path,
        (211, 217),
        checked=png,
        label="Edit",
        crop=_crop(png, (181, 202, 28, 16)),
    )
    assert backend.events == []
    _refused(err, res, "label_mismatch")


def test_cross_boundary_75_percent_zoom_plus_delete_refuses_150_158(tmp_path):
    """75% Lanczos '+'/'Delete' (112x48 crop, click (199,210)) must refuse (150,158) in Delete."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.text((70, 30), "Orders", fill=(0, 0, 0), font=ImageFont.load_default(28))
    d.rectangle((164, 194, 199, 225), fill=(37, 99, 235))
    d.text(
        (182, 210),
        "+",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    d.rectangle((200, 194, 290, 225), fill=(220, 38, 38))
    d.text(
        (245, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    png = _png(img)
    live75 = _png(img.resize((300, 240), resample=Image.Resampling.LANCZOS))
    ref_box = (143, 186, 112, 48)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "p112.png").write_bytes(_crop(png, ref_box))
    step = Step(
        id="s",
        intent="add item",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/p112.png", region=ref_box, click_point=(199, 210)
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([live75]), {"s": (150, 158)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


@pytest.mark.parametrize(
    ("label", "b1", "b2"),
    [
        ("8 Delete", (61, 52, 9, 13), (76, 52, 52, 13)),
        ("Delete 5", (62, 52, 52, 13), (119, 52, 9, 13)),
    ],
)
def test_symmetric_tight_18px_single_digit_labels_stay_joined(label, b1, b2):
    """Tight 18px single-digit tokens ('8 Delete', 'Delete 5') stay joined on the same surface."""
    import numpy as np

    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    img = Image.new("RGB", (320, 120), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    d.text(
        (60, 58),
        label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="lm",
    )
    arr = np.array(img)[:, :, ::-1]
    assert _same_label(b1, b2, arr) is True


@pytest.mark.parametrize(
    ("label", "box", "pt"),
    [
        ("Edit", (182, 216, 27, 12), (206, 222)),
        ("OK", (185, 217, 22, 11), (204, 222)),
    ],
)
def test_tight_form_glyph_stems_are_not_mistaken_for_dividers(label, box, pt):
    """Positive control: glyph stems in tight Edit and OK OCR boxes must not reject valid clicks."""
    from openadapt_flow.runtime.replay.pixel_recheck import _point_in_same_control
    from openadapt_flow.vision import imgops
    from tests.test_landing_zone_witness import _form

    arr = imgops.decode_bgr(_form(label=label))
    assert _point_in_same_control(box, pt, arr) is True
