"""Landing-zone witness boundary, divider, and topological empty-box tests."""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.runtime.replay.landing_zone_witness import verify_landing_zone
from openadapt_flow.runtime.replay.pixel_recheck import (
    _point_in_same_control,
    _same_label,
)
from tests.test_landing_zone_witness import (
    OPEN,
    _act,
    _centre,
    _crop,
    _form,
    _png,
    _refused,
)


def test_four_pixel_outline_and_side_clipped_aa_empty_buttons_return_zero():
    """4px-bordered radius-6 and 50x36 side-clipped 2x AA empty buttons return 0.0."""
    cx, cy = 195, 222
    im4 = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(im4).rounded_rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10),
        radius=6,
        fill=(37, 99, 235),
        outline=(20, 60, 170),
        width=4,
    )
    lv4 = im4.copy()
    ImageDraw.Draw(lv4).text(
        (cx, cy),
        "Delete",
        fill=(64, 126, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    g4 = verify_landing_zone(
        _png(lv4.resize((500, 400), resample=Image.Resampling.LANCZOS)),
        (244, 278),
        reference_crop_png=_crop(_png(im4), (cx - 32, cy - 18, 64, 36)),
    )
    assert not g4.corroborated and g4.patch_similarity == 0.0

    hi = Image.new("RGB", (800, 640), (245, 245, 245))
    ImageDraw.Draw(hi).rounded_rectangle(
        ((cx - 25) * 2, (cy - 11) * 2, (cx + 24) * 2 + 1, (cy + 10) * 2 + 1),
        radius=12,
        fill=(37, 99, 235),
    )
    ref_aa = hi.resize((400, 320), resample=Image.Resampling.LANCZOS)
    lv_aa = ref_aa.copy()
    ImageDraw.Draw(lv_aa).text(
        (cx, cy),
        "Delete",
        fill=(64, 126, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    g50 = verify_landing_zone(
        _png(lv_aa.resize((500, 400), resample=Image.Resampling.LANCZOS)),
        (244, 278),
        reference_crop_png=_crop(_png(ref_aa), (cx - 25, cy - 18, 50, 36)),
    )
    assert not g50.corroborated and g50.patch_similarity == 0.0


def test_extended_toolbar_and_lowered_inset_dividers_still_refuse_delete(tmp_path):
    """Toolbar extended to y=218 at (210,218) and 14px divider at y=204..216 both refuse."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((181, 202, 288, 218), fill=(37, 99, 235))
    d.line((209, 203, 209, 216), fill=(255, 255, 255), width=1)
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(13),
        anchor="mm",
    )
    d.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(13),
        anchor="mm",
    )
    p = _png(img)
    err, res, b = _act(
        tmp_path, (210, 218), checked=p, label="Edit", crop=_crop(p, (181, 202, 28, 17))
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")

    im14 = Image.new("RGB", (400, 320), (245, 245, 245))
    d14 = ImageDraw.Draw(im14)
    d14.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d14.line((208, 204, 208, 216), fill=(255, 255, 255), width=1)
    d14.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    d14.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    p14 = _png(im14)
    err14, res14, b14 = _act(
        tmp_path,
        (209, 210),
        checked=p14,
        label="Edit",
        crop=_crop(p14, (181, 202, 28, 16)),
    )
    assert b14.events == []
    _refused(err14, res14, "label_mismatch")


@pytest.mark.parametrize(
    ("label", "dx", "b1", "b2"),
    [
        ("8 Delete", 73, (61, 52, 9, 13), (76, 52, 52, 13)),
        ("Delete 5", 116, (62, 52, 52, 13), (119, 52, 9, 13)),
    ],
)
def test_tight_18px_single_digit_controls_split_across_inset_divider(label, dx, b1, b2):
    """Inset white divider y=51..65 inside toolbar y=50..66 splits 8|Delete and Delete|5."""
    img = Image.new("RGB", (320, 120), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 50, 260, 66), fill=(37, 99, 235))
    d.line((dx, 51, dx, 65), fill=(255, 255, 255), width=1)
    d.text(
        (60, 58),
        label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="lm",
    )
    arr = np.array(img)[:, :, ::-1]
    assert _same_label(b1, b2, arr) is False


@pytest.mark.parametrize(
    ("label", "zoom", "pt"),
    [("Edit", 1.5, (296, 331)), ("OK", 1.5, (297, 335)), ("Save", 2.0, (388, 444))],
)
def test_zoomed_thick_glyph_interiors_still_click(tmp_path, label, zoom, pt):
    """Positive controls: zoomed thick glyph interiors (150%/200%) still click."""
    p = _form(zoom, label=label)
    err, _res, b = _act(
        tmp_path, pt, checked=p, label=label, crop=_crop(_form(label=label), OPEN)
    )
    assert err is None and b.events == [("click", *pt)]


def test_delete_8_tight_label_interior_and_zoomed_crops_corroborate():
    """Positive controls: Delete 8 at (86,58) and zoomed No/Pay/Save/Next crops corroborate."""
    im = Image.new("RGB", (320, 120), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 40, 260, 76), fill=(37, 99, 235))
    d.text(
        (60, 58),
        "Delete 8",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="lm",
    )
    assert (
        _point_in_same_control((62, 52, 51, 13), (86, 58), np.array(im)[:, :, ::-1])
        is True
    )

    for label, zoom in (("No", 1.25), ("Pay", 1.1), ("Save", 0.9), ("Next", 1.25)):
        got = verify_landing_zone(
            _form(zoom, label=label),
            _centre(OPEN, zoom),
            reference_crop_png=_crop(_form(label=label), OPEN),
        )
        assert got.corroborated, (label, zoom, got)


def test_75_percent_plus_delete_112x46_and_aa_rounded_delete_refuse(tmp_path):
    """75% +/Delete 112x46 crop and 2x antialiased rounded Delete (209,208) both refuse."""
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
    p = _png(img)
    lv75 = _png(img.resize((300, 240), resample=Image.Resampling.LANCZOS))
    got = verify_landing_zone(
        lv75, (150, 158), reference_crop_png=_crop(p, (143, 187, 112, 46))
    )
    assert not got.corroborated

    hi = Image.new("RGB", (800, 640), (245, 245, 245))
    dh = ImageDraw.Draw(hi)
    dh.rectangle((362, 404, 577, 435), fill=(37, 99, 235))
    dh.text(
        (390, 420),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(28),
        anchor="mm",
    )
    dh.rounded_rectangle((418, 408, 577, 431), radius=10, fill=(220, 38, 38))
    dh.text(
        (496, 420),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(26),
        anchor="mm",
    )
    p_aa = _png(hi.resize((400, 320), resample=Image.Resampling.LANCZOS))
    err, res, b = _act(
        tmp_path,
        (209, 208),
        checked=p_aa,
        label="Edit",
        crop=_crop(p_aa, (181, 202, 28, 16)),
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")


def test_offcentre_4px_and_centred_6px_outline_empty_buttons_return_zero():
    """Off-centre click on 4px outline and centred 6px outline empty buttons return 0.0."""
    cx, cy = 195, 222
    for width, ref_box, pt_125 in (
        (4, (163, 211, 64, 36), (244, 286)),
        (6, (cx - 32, cy - 18, 64, 36), (244, 278)),
    ):
        im = Image.new("RGB", (400, 320), (245, 245, 245))
        ImageDraw.Draw(im).rounded_rectangle(
            (cx - 25, cy - 11, cx + 24, cy + 10),
            radius=6,
            fill=(37, 99, 235),
            outline=(20, 60, 170),
            width=width,
        )
        lv = im.copy()
        ImageDraw.Draw(lv).text(
            (cx, cy),
            "Delete",
            fill=(64, 126, 255),
            font=ImageFont.load_default(14),
            anchor="mm",
        )
        got = verify_landing_zone(
            _png(lv.resize((500, 400), resample=Image.Resampling.LANCZOS)),
            pt_125,
            reference_crop_png=_crop(_png(im), ref_box),
        )
        assert not got.corroborated and got.patch_similarity == 0.0, width


def test_crop_only_inset_divider_and_18px_toolbar_divider_refuse(tmp_path):
    """Crop-only 14px inset divider y=204..216 and 18px toolbar divider y=203..216 both refuse."""
    im1 = Image.new("RGB", (400, 320), (245, 245, 245))
    d1 = ImageDraw.Draw(im1)
    d1.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d1.line((208, 204, 208, 216), fill=(255, 255, 255), width=1)
    d1.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    d1.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    p1 = _png(im1)
    got1 = verify_landing_zone(
        p1, (209, 210), reference_crop_png=_crop(p1, (172, 192, 64, 36))
    )
    assert not got1.corroborated and got1.patch_similarity == 0.0

    im2 = Image.new("RGB", (400, 320), (245, 245, 245))
    d2 = ImageDraw.Draw(im2)
    d2.rectangle((181, 202, 288, 219), fill=(37, 99, 235))
    d2.line((208, 203, 208, 216), fill=(255, 255, 255), width=1)
    d2.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    d2.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    p2 = _png(im2)
    err2, res2, b2 = _act(
        tmp_path,
        (209, 210),
        checked=p2,
        label="Edit",
        crop=_crop(p2, (181, 202, 28, 18)),
    )
    assert b2.events == []
    _refused(err2, res2, "label_mismatch")


@pytest.mark.parametrize("shape", ["play_triangle", "stop_square"])
def test_side_clipped_50x36_convex_icons_corroborate(shape):
    """Positive control: side-clipped 50x36 Play triangle and Stop square crops corroborate."""
    cx, cy = 195, 222
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((cx - 25, cy - 11, cx + 24, cy + 10), fill=(37, 99, 235))
    if shape == "play_triangle":
        d.polygon(
            [(cx - 5, cy - 6), (cx - 5, cy + 6), (cx + 7, cy)], fill=(255, 255, 255)
        )
    else:
        d.rectangle((cx - 5, cy - 5, cx + 5, cy + 5), fill=(255, 255, 255))
    p = _png(img)
    got = verify_landing_zone(
        p, (cx, cy), reference_crop_png=_crop(p, (170, 204, 50, 36))
    )
    assert got.corroborated and (got.patch_similarity or 0.0) > 0.95, got


def test_18px_edit_inside_16px_single_button_is_not_mistaken_for_divider(tmp_path):
    """Positive control: 18px Edit inside 16px blue button (140,202..250,217) clicks at (208,210)."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((140, 202, 250, 217), fill=(37, 99, 235))
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    p = _png(img)
    err, _res, b = _act(
        tmp_path,
        (208, 210),
        checked=p,
        label="Edit",
        crop=_crop(p, (140, 202, 111, 16)),
    )
    assert err is None and b.events == [("click", 208, 210)]


def test_empty_4px_outline_with_nearby_rule_and_adjacent_divider_x207_refuse(tmp_path):
    """Nearby gray rule at x=224 must not break empty-box check; divider at x=207 must refuse."""
    cx, cy = 195, 222
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(
        (cx - 25, cy - 11, cx + 24, cy + 10),
        radius=6,
        fill=(37, 99, 235),
        outline=(20, 60, 170),
        width=4,
    )
    d.line((224, 180, 224, 260), fill=(160, 160, 160), width=1)
    lv = im.copy()
    ImageDraw.Draw(lv).text(
        (cx, cy),
        "Delete",
        fill=(64, 126, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    got = verify_landing_zone(
        _png(lv.resize((500, 400), resample=Image.Resampling.LANCZOS)),
        (244, 278),
        reference_crop_png=_crop(_png(im), (163, 204, 64, 36)),
    )
    assert not got.corroborated and got.patch_similarity == 0.0

    im2 = Image.new("RGB", (400, 320), (245, 245, 245))
    d2 = ImageDraw.Draw(im2)
    d2.rectangle((181, 202, 288, 217), fill=(37, 99, 235))
    d2.line((207, 204, 207, 216), fill=(255, 255, 255), width=1)
    d2.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    d2.text(
        (248, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    p2 = _png(im2)
    err2, res2, b2 = _act(
        tmp_path,
        (208, 210),
        checked=p2,
        label="Edit",
        crop=_crop(p2, (181, 202, 27, 16)),
    )
    assert b2.events == []
    _refused(err2, res2, "label_mismatch")


def test_20px_hold_ok_and_tight_pause_play_icons_corroborate(tmp_path):
    """Positive controls: 20px Hold/OK, 24x24 Pause in 24x36, and 17x17 Play in 46x18 corroborate."""
    im_h = Image.new("RGB", (400, 320), (245, 245, 245))
    dh = ImageDraw.Draw(im_h)
    dh.rectangle((140, 202, 250, 221), fill=(37, 99, 235))
    dh.text(
        (195, 212),
        "Hold",
        fill=(255, 255, 255),
        font=ImageFont.load_default(20),
        anchor="mm",
    )
    ph = _png(im_h)
    err_h, _res_h, bh = _act(
        tmp_path,
        (181, 212),
        checked=ph,
        label="Hold",
        crop=_crop(ph, (140, 202, 111, 20)),
    )
    assert err_h is None and bh.events == [("click", 181, 212)]

    im_ok = Image.new("RGB", (400, 320), (245, 245, 245))
    dok = ImageDraw.Draw(im_ok)
    dok.rectangle((140, 202, 250, 221), fill=(37, 99, 235))
    dok.text(
        (195, 212),
        "OK",
        fill=(255, 255, 255),
        font=ImageFont.load_default(20),
        anchor="mm",
    )
    pok = _png(im_ok)
    g_ok = verify_landing_zone(
        pok, (200, 212), reference_crop_png=_crop(pok, (161, 194, 64, 36))
    )
    assert g_ok.corroborated and (g_ok.patch_similarity or 0.0) > 0.95, g_ok

    im_pause = Image.new("RGB", (400, 320), (245, 245, 245))
    dp = ImageDraw.Draw(im_pause)
    dp.rectangle((183, 210, 206, 233), fill=(37, 99, 235))
    dp.rectangle((187, 214, 192, 228), fill=(255, 255, 255))
    dp.rectangle((197, 214, 202, 228), fill=(255, 255, 255))
    pp = _png(im_pause)
    g_p = verify_landing_zone(
        pp, (195, 222), reference_crop_png=_crop(pp, (183, 204, 24, 36))
    )
    assert g_p.corroborated and (g_p.patch_similarity or 0.0) > 0.95, g_p

    im_play = Image.new("RGB", (400, 320), (245, 245, 245))
    dpl = ImageDraw.Draw(im_play)
    dpl.rectangle((170, 211, 219, 232), fill=(37, 99, 235))
    dpl.polygon([(187, 214), (187, 230), (203, 222)], fill=(255, 255, 255))
    ppl = _png(im_play)
    g_pl = verify_landing_zone(
        ppl, (195, 222), reference_crop_png=_crop(ppl, (172, 213, 46, 18))
    )
    assert g_pl.corroborated and (g_pl.patch_similarity or 0.0) > 0.95, g_pl


def test_text_height_divider_and_tight_32x18_empty_outline_refuse(tmp_path):
    """Divider matching 16px text height (y=204..215) and tight 32x18 4px outline + X both refuse."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((176, 202, 288, 217), fill=(37, 99, 235))
    d.line((212, 204, 212, 215), fill=(105, 150, 250), width=1)
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    d.text(
        (260, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    p = _png(im)
    err, res, b = _act(
        tmp_path, (213, 210), checked=p, label="Edit", crop=_crop(p, (176, 192, 64, 36))
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")
    g_crop = verify_landing_zone(
        p, (213, 210), reference_crop_png=_crop(p, (176, 192, 64, 36))
    )
    assert not g_crop.corroborated and g_crop.patch_similarity == 0.0

    # Shortened divider y=52..64 splits 8|Delete and Delete|5
    for lbl, dx, b1, b2 in (
        ("8 Delete", 73, (61, 52, 9, 13), (76, 52, 52, 13)),
        ("Delete 5", 116, (62, 52, 52, 13), (119, 52, 9, 13)),
    ):
        im_s = Image.new("RGB", (320, 120), (245, 245, 245))
        ds = ImageDraw.Draw(im_s)
        ds.rectangle((40, 50, 260, 66), fill=(37, 99, 235))
        ds.line((dx, 52, dx, 64), fill=(255, 255, 255), width=1)
        ds.text(
            (60, 58),
            lbl,
            fill=(255, 255, 255),
            font=ImageFont.load_default(18),
            anchor="lm",
        )
        assert _same_label(b1, b2, np.array(im_s)[:, :, ::-1]) is False

    # Tight 32x18 4px-outline empty button + 12px X at 90%
    im_e = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(im_e).rounded_rectangle(
        (179, 213, 210, 230),
        radius=6,
        fill=(37, 99, 235),
        outline=(20, 60, 170),
        width=4,
    )
    lv_e = im_e.copy()
    ImageDraw.Draw(lv_e).text(
        (195, 222),
        "X",
        fill=(64, 126, 255),
        font=ImageFont.load_default(12),
        anchor="mm",
    )
    g_e = verify_landing_zone(
        _png(lv_e.resize((360, 288), resample=Image.Resampling.LANCZOS)),
        (176, 200),
        reference_crop_png=_crop(_png(im_e), (179, 213, 32, 18)),
    )
    assert not g_e.corroborated and g_e.patch_similarity == 0.0


def test_21px_open_14x14_stop_and_side_clipped_next_corroborate(tmp_path):
    """Positive controls: 21px Open (178,212), 14x14 Stop in 24x24, and side-clipped Next corroborate."""
    im_o = Image.new("RGB", (400, 320), (245, 245, 245))
    do = ImageDraw.Draw(im_o)
    do.rectangle((140, 202, 250, 223), fill=(37, 99, 235))
    do.text(
        (195, 211),
        "Open",
        fill=(255, 255, 255),
        font=ImageFont.load_default(21),
        anchor="mm",
    )
    po = _png(im_o)
    err_o, _res_o, bo = _act(
        tmp_path,
        (178, 212),
        checked=po,
        label="Open",
        crop=_crop(po, (140, 202, 111, 22)),
    )
    assert err_o is None and bo.events == [("click", 178, 212)]

    im_st = Image.new("RGB", (400, 320), (245, 245, 245))
    dst = ImageDraw.Draw(im_st)
    dst.rectangle((183, 210, 206, 233), fill=(37, 99, 235))
    dst.rectangle((188, 215, 201, 228), fill=(255, 255, 255))
    pst = _png(im_st)
    g_st = verify_landing_zone(
        pst, (195, 222), reference_crop_png=_crop(pst, (163, 204, 64, 36))
    )
    assert g_st.corroborated and (g_st.patch_similarity or 0.0) > 0.95, g_st

    im_nx = Image.new("RGB", (400, 320), (245, 245, 245))
    dnx = ImageDraw.Draw(im_nx)
    dnx.rectangle((140, 202, 250, 225), fill=(37, 99, 235))
    dnx.text(
        (195, 214),
        "Next",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    pnx = _png(im_nx)
    g_nx = verify_landing_zone(
        pnx, (195, 214), reference_crop_png=_crop(pnx, (183, 196, 24, 36))
    )
    assert g_nx.corroborated and (g_nx.patch_similarity or 0.0) > 0.95, g_nx


def test_top_extending_divider_x209_and_padded_small_empty_outlines_refuse(tmp_path):
    """Divider x=209 y=203..214 and 64x36-padded 32x18/40x18/36x20 empty outlines all refuse."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((176, 202, 288, 217), fill=(37, 99, 235))
    d.line((209, 203, 209, 214), fill=(105, 150, 250), width=1)
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    d.text(
        (260, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    p = _png(im)
    err, res, b = _act(
        tmp_path, (213, 210), checked=p, label="Edit", crop=_crop(p, (176, 192, 64, 36))
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")
    g_c = verify_landing_zone(
        p, (213, 210), reference_crop_png=_crop(p, (176, 192, 64, 36))
    )
    assert not g_c.corroborated and g_c.patch_similarity == 0.0

    cx, cy = 195, 222
    for bw, bh, ow, txt, z, pt in (
        (32, 18, 4, "X", 0.9, (176, 200)),
        (40, 18, 4, "Delete", 0.9, (176, 200)),
        (36, 20, 6, "X", 1.25, (244, 278)),
    ):
        im_e = Image.new("RGB", (400, 320), (245, 245, 245))
        ImageDraw.Draw(im_e).rounded_rectangle(
            (cx - bw // 2, cy - bh // 2, cx + bw - bw // 2 - 1, cy + bh - bh // 2 - 1),
            radius=6,
            fill=(37, 99, 235),
            outline=(20, 60, 170),
            width=ow,
        )
        lv_e = im_e.copy()
        ImageDraw.Draw(lv_e).text(
            (cx, cy),
            txt,
            fill=(64, 126, 255),
            font=ImageFont.load_default(12),
            anchor="mm",
        )
        lv_z = lv_e.resize(
            (int(round(400 * z)), int(round(320 * z))),
            resample=Image.Resampling.LANCZOS,
        )
        g_e = verify_landing_zone(
            _png(lv_z), pt, reference_crop_png=_crop(_png(im_e), (163, 204, 64, 36))
        )
        assert not g_e.corroborated and g_e.patch_similarity == 0.0, (
            bw,
            bh,
            ow,
            txt,
            z,
        )


@pytest.mark.parametrize(
    ("label", "pt"),
    [
        ("EDIT", (215, 212)),
        ("FILE", (177, 212)),
        ("LOGIN", (222, 212)),
        ("Sign In", (222, 212)),
    ],
)
def test_uppercase_i_in_20px_buttons_is_not_mistaken_for_divider(tmp_path, label, pt):
    """Positive controls: 20px EDIT, FILE, LOGIN, and Sign In click cleanly across 'I'."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((140, 202, 250, 221), fill=(37, 99, 235))
    d.text(
        (195, 212),
        label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(20),
        anchor="mm",
    )
    p = _png(im)
    err, _res, b = _act(
        tmp_path, pt, checked=p, label=label, crop=_crop(p, (140, 202, 111, 20))
    )
    assert err is None and b.events == [("click", *pt)]


@pytest.mark.parametrize("zoom", [0.75, 0.9, 1.1])
def test_lanczos_resampled_form_open_crop_corroborates(zoom):
    """Positive control: Lanczos-resampled _form() OPEN crop corroborates at 75%, 90%, 110%."""
    import io

    base = _form()
    base_img = Image.open(io.BytesIO(base))
    lv = _png(
        base_img.resize(
            (int(round(base_img.width * zoom)), int(round(base_img.height * zoom))),
            resample=Image.Resampling.LANCZOS,
        )
    )
    got = verify_landing_zone(
        lv, _centre(OPEN, zoom), reference_crop_png=_crop(base, OPEN)
    )
    assert got.corroborated and (got.patch_similarity or 0.0) > 0.85, (zoom, got)


def test_muted_divider_x211_refuses_ocr_and_crop(tmp_path):
    """Divider x=211 y=204..215 in muted blue (70,125,240) refuses both OCR and crop."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((176, 202, 288, 217), fill=(37, 99, 235))
    d.line((211, 204, 211, 215), fill=(70, 125, 240), width=1)
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    d.text(
        (260, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    p = _png(im)
    err, res, b = _act(
        tmp_path, (216, 210), checked=p, label="Edit", crop=_crop(p, (176, 192, 64, 36))
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")
    g_c = verify_landing_zone(
        p, (216, 210), reference_crop_png=_crop(p, (176, 192, 64, 36))
    )
    assert not g_c.corroborated and g_c.patch_similarity == 0.0


def test_zoomed_stop_and_pause_icons_corroborate_at_90_and_110_percent():
    """Positive controls: 14x14 Stop (90%, 110%) and 50x22 Pause (110%) corroborate."""
    im_st = Image.new("RGB", (400, 320), (245, 245, 245))
    dst = ImageDraw.Draw(im_st)
    dst.rectangle((183, 210, 206, 233), fill=(37, 99, 235))
    dst.rectangle((188, 215, 201, 228), fill=(255, 255, 255))
    ref_st = _crop(_png(im_st), (163, 204, 64, 36))
    for z, pt in ((0.9, (176, 200)), (1.1, (215, 244))):
        lv = _png(
            im_st.resize(
                (int(round(400 * z)), int(round(320 * z))),
                resample=Image.Resampling.LANCZOS,
            )
        )
        g = verify_landing_zone(lv, pt, reference_crop_png=ref_st)
        assert g.corroborated and (g.patch_similarity or 0.0) > 0.85, (z, g)

    im_pa = Image.new("RGB", (400, 320), (245, 245, 245))
    dpa = ImageDraw.Draw(im_pa)
    dpa.rectangle((170, 211, 219, 232), fill=(37, 99, 235))
    dpa.rectangle((187, 215, 192, 228), fill=(255, 255, 255))
    dpa.rectangle((197, 215, 202, 228), fill=(255, 255, 255))
    ref_pa = _crop(_png(im_pa), (163, 204, 64, 36))
    lv_pa = _png(im_pa.resize((440, 352), resample=Image.Resampling.LANCZOS))
    g_pa = verify_landing_zone(lv_pa, (215, 244), reference_crop_png=ref_pa)
    assert g_pa.corroborated and (g_pa.patch_similarity or 0.0) > 0.85, g_pa


@pytest.mark.parametrize(
    ("label", "pt"),
    [("Logs", (173, 212)), ("Layers", (166, 212)), ("Language", (149, 212))],
)
def test_leading_capital_l_in_20px_buttons_is_not_mistaken_for_divider(
    tmp_path, label, pt
):
    """Positive controls: 20px Logs, Layers, Language click cleanly on left padding beside 'L'."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((140, 202, 250, 221), fill=(37, 99, 235))
    d.text(
        (195, 212),
        label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(20),
        anchor="mm",
    )
    p = _png(im)
    err, _res, b = _act(
        tmp_path, pt, checked=p, label=label, crop=_crop(p, (140, 202, 111, 20))
    )
    assert err is None and b.events == [("click", *pt)]


def test_white_divider_x209_and_75_percent_padded_empty_outlines_refuse(tmp_path):
    """White divider x=209 y=203..214 and 75% Lanczos 32x18/40x18 empty outlines + 10px X refuse."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((176, 202, 288, 217), fill=(37, 99, 235))
    d.line((209, 203, 209, 214), fill=(255, 255, 255), width=1)
    d.text(
        (195, 210),
        "Edit",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    d.text(
        (260, 210),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(16),
        anchor="mm",
    )
    p = _png(im)
    for pt in ((213, 210), (216, 210)):
        err, res, b = _act(
            tmp_path, pt, checked=p, label="Edit", crop=_crop(p, (176, 192, 64, 36))
        )
        assert b.events == []
        _refused(err, res, "label_mismatch")
        g_c = verify_landing_zone(
            p, pt, reference_crop_png=_crop(p, (176, 192, 64, 36))
        )
        assert not g_c.corroborated and g_c.patch_similarity == 0.0

    cx, cy = 195, 222
    for bw in (32, 40):
        im_e = Image.new("RGB", (400, 320), (245, 245, 245))
        ImageDraw.Draw(im_e).rounded_rectangle(
            (cx - bw // 2, cy - 9, cx + bw - bw // 2 - 1, cy + 8),
            radius=6,
            fill=(37, 99, 235),
            outline=(20, 60, 170),
            width=4,
        )
        lv_e = im_e.copy()
        ImageDraw.Draw(lv_e).text(
            (cx, cy),
            "X",
            fill=(64, 126, 255),
            font=ImageFont.load_default(10),
            anchor="mm",
        )
        lv75 = lv_e.resize((300, 240), resample=Image.Resampling.LANCZOS)
        g_e = verify_landing_zone(
            _png(lv75),
            (146, 166),
            reference_crop_png=_crop(_png(im_e), (163, 204, 64, 36)),
        )
        assert not g_e.corroborated and g_e.patch_similarity == 0.0, bw


@pytest.mark.parametrize(
    ("label", "pt"),
    [
        ("Inbox", (171, 212)),
        ("Info", (177, 212)),
        ("Invoice", (164, 212)),
        ("API", (210, 212)),
    ],
)
def test_18px_capital_i_buttons_click_cleanly(tmp_path, label, pt):
    """Positive controls: 18px Inbox, Info, Invoice, and API click cleanly across antialiased 'I'."""
    im = Image.new("RGB", (400, 320), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((140, 203, 250, 220), fill=(37, 99, 235))
    d.text(
        (195, 212),
        label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(18),
        anchor="mm",
    )
    p = _png(im)
    err, _res, b = _act(
        tmp_path, pt, checked=p, label=label, crop=_crop(p, (140, 203, 111, 18))
    )
    assert err is None and b.events == [("click", *pt)]


@pytest.mark.parametrize(
    ("full_label", "expected_partial", "click_pt"),
    [
        # Suffix truncation: clicking left prefix must still read "to everyone" / "to all"
        ("Send notification to everyone", "Send notification", (365, 200)),
        ("Send notification to everyone", "Send notification", (375, 200)),
        ("Send message to all", "Send message", (375, 200)),
        # Prefix truncation: clicking right suffix must still read "Do not" / "Never"
        ("Do not send notification now", "notification now", (630, 200)),
        ("Never send message to all", "message to all", (615, 200)),
    ],
)
def test_horizontally_wide_label_truncation_refuses_prefix_and_suffix_clicks(
    tmp_path, full_label, expected_partial, click_pt
):
    """Wide labels at 150% zoom must widen OCR horizontally instead of matching a truncated slice."""
    im = Image.new("RGB", (1200, 400), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((260, 175, 760, 225), fill=(37, 99, 235))
    d.text(
        (510, 200),
        full_label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(24),
        anchor="mm",
    )
    p = _png(im)
    err, res, b = _act(
        tmp_path,
        click_pt,
        checked=p,
        label=expected_partial,
        crop=_crop(p, (260, 175, 500, 50)),
    )
    assert b.events == []
    _refused(err, res, "label_mismatch")


def test_horizontally_wide_label_full_match_still_clicks(tmp_path):
    """Positive control: clicking off-centre on a wide 150% button corroborates the full label."""
    full_label = "Send notification to everyone"
    im = Image.new("RGB", (1200, 400), (245, 245, 245))
    d = ImageDraw.Draw(im)
    d.rectangle((260, 175, 760, 225), fill=(37, 99, 235))
    d.text(
        (510, 200),
        full_label,
        fill=(255, 255, 255),
        font=ImageFont.load_default(24),
        anchor="mm",
    )
    p = _png(im)
    err, _res, b = _act(
        tmp_path,
        (365, 200),
        checked=p,
        label=full_label,
        crop=_crop(p, (260, 175, 500, 50)),
    )
    assert err is None and b.events == [("click", 365, 200)]
