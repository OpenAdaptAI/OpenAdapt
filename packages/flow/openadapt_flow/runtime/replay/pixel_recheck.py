# mypy: disable-error-code="empty-body"
"""Pixel checks right before a pointer click.

``_check_regions``, ``_changed_regions`` and ``_pixel_recheck`` moved here from
``openadapt_flow.runtime.replayer.Replayer`` (docs/design/DECOMPOSITION.md).
The landing-zone methods look at the pixels under a point that a visual locator
proposed (:mod:`openadapt_flow.runtime.replay.landing_zone_witness`). Together
they cover every click the step's own action sends to such a point.
``_PointerChecksHost`` declares, for mypy only, what this code reads from the
Replayer it is mixed into.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence, Union

import numpy as np

from openadapt_flow.ir import ActionKind, CheckToClickRecheck
from openadapt_flow.runtime.replay._shared import (
    _PIXEL_RECHECK_LEVEL,
    _PIXEL_RECHECK_MIN_PIXELS,
    _PIXEL_RECHECK_REOBSERVES,
)
from openadapt_flow.runtime.replay.landing_zone_witness import (
    REASON_TEXT,
    LandingZoneWitnessEvidence,
    LandingZoneWitnessMode,
    _local_gradient,
    clamp_region,
    has_vertical_divider,
    is_label,
    largest_surface_component,
    surface_reachable,
    unavailable_evidence,
    usable_region,
    verify_landing_zone,
)
from openadapt_flow.verdict import Observed, observe
from openadapt_flow.vision import imgops

if TYPE_CHECKING:
    from pathlib import Path

    from openadapt_flow.backend import Backend
    from openadapt_flow.ir import (
        Anchor,
        IdentityCheck,
        Point,
        Region,
        Resolution,
        Step,
        StepResult,
        Workflow,
    )
    from openadapt_flow.runtime.authorization import RuntimeParamScalar

_CLICKS = (ActionKind.CLICK, ActionKind.DOUBLE_CLICK, ActionKind.RIGHT_CLICK)
#: Actions whose resolved point is clicked (TYPE and SELECT_OPTION focus it).
_POINTER_ACTIONS = (
    *_CLICKS,
    ActionKind.DRAG,
    ActionKind.TYPE,
    ActionKind.SELECT_OPTION,
)
#: The strip around the point that is read for a label: larger than the
#: witness's own crop, so a long label isn't cut. The taller one is only for a
#: wrapped label that the first may have cut.
_LABEL_REACH_X = 160
_LABEL_REACHES_Y = (72, 160)
#: Gray step from the background that a rule or gap between controls shows.
_RULE_STEP = 8.0


def _crop(png: bytes, region: Region) -> Optional[bytes]:
    """``region`` of a frame as PNG; None when unreadable or off screen."""
    frame = imgops.decode_bgr(png) if png else None
    if frame is None:
        return None
    where = clamp_region(region, int(frame.shape[1]), int(frame.shape[0]))
    if where is None:
        return None
    x, y, w, h = where
    return imgops.encode_png(frame[y : y + h, x : x + w])


def _identity_crop(png: bytes, region: Region) -> Optional[bytes]:
    """``region`` as PNG; None unless all of it is on screen with detail in it."""
    frame = imgops.decode_bgr(png) if png else None
    if frame is None or usable_region(frame, region) is None:
        return None
    return _crop(png, region)


def _control_vertical_span(
    pixels: np.ndarray,
    bx: int,
    by: int,
    bw: int,
    bh: int,
    box_main: np.ndarray,
    roi_x0: int,
    roi_y0: int,
) -> tuple[int, int]:
    """Actual vertical extent ``[surf_y0, surf_y1)`` of the control surface holding ``box_main``."""
    ph, pw = int(pixels.shape[0]), int(pixels.shape[1])
    pad_y = max(24, 2 * bh)
    sy0 = max(0, by - pad_y)
    sy1 = min(ph, by + bh + pad_y)
    sx0 = max(0, bx)
    sx1 = min(pw, bx + bw)
    if sy1 - sy0 < 2 or sx1 - sx0 < 2:
        return by, by + bh
    strip = pixels[sy0:sy1, sx0:sx1]
    seed = np.zeros(strip.shape[:2], dtype=bool)
    by_off = roi_y0 - sy0
    bx_off = roi_x0 - sx0
    mh, mw = int(box_main.shape[0]), int(box_main.shape[1])
    y_a, y_b = max(0, by_off), min(sy1 - sy0, by_off + mh)
    x_a, x_b = max(0, bx_off), min(sx1 - sx0, bx_off + mw)
    if y_b <= y_a or x_b <= x_a:
        return by, by + bh
    seed[y_a:y_b, x_a:x_b] = box_main[
        y_a - by_off : y_b - by_off, x_a - bx_off : x_b - bx_off
    ]
    if not seed.any():
        return by, by + bh
    reached = surface_reachable(strip, seed, max_step=_RULE_STEP)
    ys, _ = np.nonzero(reached)
    if ys.size == 0:
        return by, by + bh
    return sy0 + int(ys.min()), sy0 + int(ys.max()) + 1


def _same_label(a: Region, b: Region, pixels: np.ndarray) -> bool:
    """Whether two text boxes are pieces of one control's label.

    Pieces of one line sit a word space apart. Wrapped lines are stacked
    within a line height, with no sharp border, table rule, gap or direct
    background-color boundary between them. A smooth vertical gradient inside
    one button changes gently from row to row and stays joined; two stacked
    differently-colored buttons jump sharply across the seam row and stay
    separate. An underline stops at the text edges and does not cross the
    left and right margins.
    """
    if a[1] > b[1]:
        a, b = b, a
    height = max(a[3], b[3])
    left, right = min(a[0], b[0]), max(a[0] + a[2], b[0] + b[2])
    apart_x = max(a[0], b[0]) - min(a[0] + a[2], b[0] + b[2])
    apart_y = b[1] - (a[1] + a[3])
    if -apart_y > min(a[3], b[3]) / 2:  # side by side
        if apart_x > 0.6 * height:
            return False
        left_box, right_box = (a, b) if a[0] <= b[0] else (b, a)
        ph, pw = int(pixels.shape[0]), int(pixels.shape[1])
        rx0 = max(0, left_box[0])
        rx1 = min(pw, right_box[0] + right_box[2])
        # Pad by 2px vertically so a full-height letter (like 'l' in "Cancel")
        # inside a tight OCR box cannot block the control's own background from
        # flowing above/below the glyph, while differing outer page background
        # still blocks any path around separate buttons.
        ry0 = max(0, min(left_box[1], right_box[1]) - 2)
        ry1 = min(ph, max(left_box[1] + left_box[3], right_box[1] + right_box[3]) + 2)
        if rx1 - rx0 < 2 or ry1 - ry0 < 2 or pixels.ndim != 3:
            return True
        roi = pixels[ry0:ry1, rx0:rx1]
        grad = _local_gradient(roi)
        flat = grad < 10.0
        # Seed from flat background pixels of left_box (excludes antialiased
        # glyph edges) and verify 4-connected surface reachability into
        # right_box's flat background inside the exact button-height ROI.
        lx0, lx1 = (
            max(0, left_box[0] - rx0),
            min(rx1 - rx0, left_box[0] + left_box[2] - rx0),
        )
        ly0, ly1 = (
            max(0, left_box[1] - ry0),
            min(ry1 - ry0, left_box[1] + left_box[3] - ry0),
        )
        rx_a, rx_b = (
            max(0, right_box[0] - rx0),
            min(rx1 - rx0, right_box[0] + right_box[2] - rx0),
        )
        ry_a, ry_b = (
            max(0, right_box[1] - ry0),
            min(ry1 - ry0, right_box[1] + right_box[3] - ry0),
        )
        left_flat = flat[ly0:ly1, lx0:lx1]
        right_flat = flat[ry_a:ry_b, rx_a:rx_b]
        if not left_flat.any() or not right_flat.any():
            return True
        # Seed ONLY from the single largest flat component in left_box and test
        # reachability to the single largest flat component in right_box so OCR
        # padding that bleeds 1-2px into an adjacent button (e.g. Pay | Later)
        # cannot bridge separate surfaces while still preserving Delete 8.
        left_main = largest_surface_component(
            roi[ly0:ly1, lx0:lx1],
            left_flat,
            max_step=_RULE_STEP,
            prefer_perimeter=True,
        )
        right_main = largest_surface_component(
            roi[ry_a:ry_b, rx_a:rx_b],
            right_flat,
            max_step=_RULE_STEP,
            prefer_perimeter=True,
        )
        # Check for a vertical divider (flush or inset) in the horizontal gap
        # strictly between left_box and right_box BEFORE reachability so a 1-2px
        # toolbar margin above/below an inset divider cannot merge two controls
        # (e.g. '8' | 'Delete' or 'Delete' | '5').
        gap_x0 = left_box[0] + left_box[2]
        gap_x1 = right_box[0]
        if gap_x1 > gap_x0:
            # Prefer the wider box's surface when measuring toolbar height so
            # tight single-glyph boxes don't distort the vertical span.
            if right_box[2] >= left_box[2]:
                ref_box, ref_main, ref_x0, ref_y0 = (
                    right_box,
                    right_main,
                    rx0 + rx_a,
                    ry0 + ry_a,
                )
                ref_bg = np.median(
                    roi[ry_a:ry_b, rx_a:rx_b][right_main].astype(np.float32), axis=0
                )
            else:
                ref_box, ref_main, ref_x0, ref_y0 = (
                    left_box,
                    left_main,
                    rx0 + lx0,
                    ry0 + ly0,
                )
                ref_bg = np.median(
                    roi[ly0:ly1, lx0:lx1][left_main].astype(np.float32), axis=0
                )
            s_y0, s_y1 = _control_vertical_span(
                pixels,
                ref_box[0],
                ref_box[1],
                ref_box[2],
                ref_box[3],
                ref_main,
                ref_x0,
                ref_y0,
            )
            if has_vertical_divider(
                pixels,
                gap_x0,
                gap_x1,
                s_y0,
                s_y1,
                ref_bg,
                step_thresh=_RULE_STEP,
                ref_x_range=(left_box[0], right_box[0] + right_box[2]),
                in_inter_word_gap=True,
            ):
                return False
        seed = np.zeros(roi.shape[:2], dtype=bool)
        seed[ly0:ly1, lx0:lx1] = left_main
        reached = surface_reachable(roi, seed, max_step=_RULE_STEP)
        if bool((reached[ry_a:ry_b, rx_a:rx_b] & right_main).any()):
            return True

        def _tight_glyph_wrapped(
            reached_surface: np.ndarray,
            src_color: np.ndarray,
            tx0: int,
            tx1: int,
            ty0: int,
            ty1: int,
            t_flat: np.ndarray,
        ) -> bool:
            """True when a narrow single-glyph box sits on ``reached_surface``.

            Tight single-glyph boxes (e.g. 18px '8' or '5' next to 'Delete')
            can have all interior flat pixels trapped in enclosed loops or
            fragmented cavities. Accept when the peer box's surface flows
            immediately above AND below the tight glyph AND at least one flat
            pixel inside the tight box matches the peer surface color (blocking
            embedded differently-colored controls).
            """
            if tx1 - tx0 > 12 or not t_flat.any():
                return False
            sub_colors = roi[ty0:ty1, tx0:tx1][t_flat].astype(np.float32)
            color_match = bool(
                (np.abs(sub_colors - src_color).max(axis=1) < _RULE_STEP).any()
            )
            if not color_match:
                return False
            above_ok = (
                bool((reached_surface[ty0 - 1, tx0:tx1] & flat[ty0 - 1, tx0:tx1]).any())
                if ty0 > 0
                else True
            )
            below_ok = (
                bool((reached_surface[ty1, tx0:tx1] & flat[ty1, tx0:tx1]).any())
                if ty1 < roi.shape[0]
                else True
            )
            return above_ok and below_ok

        # Symmetric tight-glyph handling for BOTH right_box (Delete 8, Delete 5)
        # and left_box (8 Delete).
        if rx_b - rx_a <= 12:
            left_color = np.median(
                roi[ly0:ly1, lx0:lx1][left_main].astype(np.float32), axis=0
            )
            if _tight_glyph_wrapped(
                reached, left_color, rx_a, rx_b, ry_a, ry_b, right_flat
            ):
                return True
        if lx1 - lx0 <= 12:
            r_seed = np.zeros(roi.shape[:2], dtype=bool)
            r_seed[ry_a:ry_b, rx_a:rx_b] = right_main
            reached_r = surface_reachable(roi, r_seed, max_step=_RULE_STEP)
            right_color = np.median(
                roi[ry_a:ry_b, rx_a:rx_b][right_main].astype(np.float32), axis=0
            )
            if _tight_glyph_wrapped(
                reached_r, right_color, lx0, lx1, ly0, ly1, left_flat
            ):
                return True
        return False
    if apart_x > 0 or apart_y > height:
        return False
    pad = max(2, height // 2)
    if left - pad < 0 or right + pad > pixels.shape[1]:
        return True  # the ends of a rule would not be visible
    y0 = max(0, a[1] + a[3] // 2)
    y1 = min(int(pixels.shape[0]), b[1] + b[3] // 2 + 1)
    if y1 - y0 < 2:
        return True
    band = pixels[y0:y1, left - pad : right + pad].astype(np.float32)
    step = np.abs(np.diff(band, axis=0))
    if step.ndim == 3:
        step = step.max(axis=2)
    full_cross = (step >= _RULE_STEP).mean(axis=1) >= 0.90
    margin_cross = (
        np.concatenate([step[:, :pad], step[:, -pad:]], axis=1) >= _RULE_STEP
    ).mean(axis=1) >= 0.85
    return not bool((full_cross & margin_cross).any())


def _point_in_same_control(
    box: Region, point: tuple[int, int], pixels: np.ndarray
) -> bool:
    """Whether ``point`` sits on the same control as OCR ``box``.

    Returns False when a sharp border, rule, or background-color boundary
    separates ``point`` from ``box`` vertically or horizontally, so a click
    just inside an adjacent control (e.g. ``Delete``) cannot be seeded by a
    closer OCR box across the seam (e.g. ``Edit``).
    """
    bx, by, bw, bh = box
    px, py = point
    ph, pw = int(pixels.shape[0]), int(pixels.shape[1])
    pad = min(4, max(2, bh // 4))
    cy = by + bh // 2
    cx = bx + bw // 2
    if py != cy:
        y0 = max(0, min(cy, py))
        y1 = min(ph, max(cy, py) + 1)
        if y1 - y0 >= 2:
            left = max(0, min(bx, px))
            right = min(pw, max(bx + bw, px + 1))
            l_lo = max(0, left - pad)
            r_hi = min(pw, right + pad)
            band = pixels[y0:y1, l_lo:r_hi].astype(np.float32)
            step = np.abs(np.diff(band, axis=0))
            if step.ndim == 3:
                step = step.max(axis=2)
            l_off = left - l_lo
            r_off = right - l_lo
            core = step[:, l_off:r_off]
            if core.size > 0:
                full_cross = (core >= _RULE_STEP).mean(axis=1) >= 0.90
                l_mar = step[:, :l_off]
                r_mar = step[:, r_off:]
                has_margin = np.zeros(step.shape[0], dtype=bool)
                if l_mar.size > 0:
                    has_margin |= (l_mar >= _RULE_STEP).mean(axis=1) >= 0.85
                if r_mar.size > 0:
                    has_margin |= (r_mar >= _RULE_STEP).mean(axis=1) >= 0.85
                if l_mar.size == 0 and r_mar.size == 0:
                    has_margin[:] = True
                if bool((full_cross & has_margin).any()):
                    return False
    inside_box = bx <= px < bx + bw and by <= py < by + bh
    if (px != cx or not inside_box) and pixels.ndim == 3:
        # Central-band vertical divider check strictly outside the OCR box.
        if px >= bx + bw or px < bx:
            gap_x0 = max(0, bx + bw if px >= bx + bw else px)
            gap_x1 = min(pw, px + 1 if px >= bx + bw else bx)
            gap_top = max(0, min(by, py))
            gap_bot = min(ph, max(by + bh, py + 1))
            inset = max(0, (gap_bot - gap_top) // 4)
            mid_top, mid_bot = gap_top + inset, gap_bot - inset
            if mid_bot - mid_top < 4:
                mid_top, mid_bot = gap_top, gap_bot
            if gap_x1 - gap_x0 >= 2 and mid_bot - mid_top >= 4:
                gap_band = pixels[mid_top:mid_bot, gap_x0:gap_x1].astype(np.float32)
                gap_step = np.abs(np.diff(gap_band, axis=1))
                if gap_step.ndim == 3:
                    gap_step = gap_step.max(axis=2)
                if bool(((gap_step >= _RULE_STEP).mean(axis=0) >= 0.85).any()):
                    return False
        # 4-connected BGR surface reachability inside the control ROI.
        # Compute the tight ROI first; inset top and bottom independently by
        # 1px (never excluding `py`) on horizontal checks so an inset vertical
        # divider (1px short of top/bottom) cannot be bypassed around either end.
        horiz_pad = pad if (not inside_box and px == cx) else 0
        rx0 = max(0, min(bx, px) - horiz_pad)
        rx1 = min(pw, max(bx + bw, px + 1) + horiz_pad)
        ry0_orig = max(0, min(by, py))
        ry1_orig = min(ph, max(by + bh, py + 1))
        ry0, ry1 = ry0_orig, ry1_orig
        if (px != cx) and (ry1 - ry0 >= 8):
            if py > ry0:
                ry0 += 1
            if py < ry1 - 1:
                ry1 -= 1
        if rx1 - rx0 >= 2 and ry1 - ry0 >= 2:
            roi = pixels[ry0:ry1, rx0:rx1]
            grad = _local_gradient(roi)
            flat = grad < _RULE_STEP
            bl_x0 = max(0, bx - rx0)
            bl_x1 = min(rx1 - rx0, bx + bw - rx0)
            bl_y0 = max(0, by - ry0)
            bl_y1 = min(ry1 - ry0, by + bh - ry0)
            box_flat = flat[bl_y0:bl_y1, bl_x0:bl_x1]
            if not box_flat.any():
                # Missing surface evidence never authorizes a click outside box.
                if not inside_box:
                    return False
            else:
                # Seed ONLY from the single largest perimeter-touching flat
                # surface inside box so OCR padding bleeding into an adjacent
                # button never seeds it.
                box_main = largest_surface_component(
                    roi[bl_y0:bl_y1, bl_x0:bl_x1],
                    box_flat,
                    max_step=_RULE_STEP,
                    prefer_perimeter=True,
                )
                bg_color = np.median(
                    roi[bl_y0:bl_y1, bl_x0:bl_x1][box_main].astype(np.float32),
                    axis=0,
                )
                # Check for a vertical divider (1px, 2px, or wider; flush or
                # inset by 1-2px) between cx and px across the control's actual
                # vertical surface span. Normal glyph stems occupy <=69% of the
                # surface height and never trip this check, whereas real inset
                # dividers span >=78% even when toolbar height grows by 1-2px.
                if px != cx:
                    s_y0, s_y1 = _control_vertical_span(
                        pixels,
                        bx,
                        by,
                        bw,
                        bh,
                        box_main,
                        rx0 + bl_x0,
                        ry0 + bl_y0,
                    )
                    div_x0 = min(cx, px) + 1
                    div_x1 = max(cx, px)
                    if has_vertical_divider(
                        pixels,
                        div_x0,
                        div_x1,
                        s_y0,
                        s_y1,
                        bg_color,
                        step_thresh=_RULE_STEP,
                        ref_x_range=(bx, bx + bw),
                    ):
                        return False
                seed = np.zeros(roi.shape[:2], dtype=bool)
                seed[bl_y0:bl_y1, bl_x0:bl_x1] = box_main
                reached = surface_reachable(roi, seed, max_step=_RULE_STEP)
                pt_x, pt_y = px - rx0, py - ry0
                if not reached[pt_y, pt_x]:
                    if not inside_box:
                        return False
                    pt_color = roi[pt_y, pt_x].astype(np.float32)
                    color_diff = float(np.abs(pt_color - bg_color).max())
                    # When clicking a pixel whose color differs from `box_main`
                    # (either a thick zoomed glyph stroke at 150%/200% OR an
                    # adjacent differently-colored control like red rounded
                    # Delete), distinguish them topologically: a glyph stroke
                    # stays contained inside `box`, whereas an adjacent control
                    # extends past `box`'s left/right edges into neighboring UI.
                    if color_diff >= _RULE_STEP:
                        ex0 = max(0, bx - 6)
                        ex1 = min(pw, bx + bw + 6)
                        ext_roi = pixels[ry0:ry1, ex0:ex1]
                        ext_grad = _local_gradient(ext_roi)
                        ext_flat = ext_grad < _RULE_STEP
                        ext_seed = np.zeros(ext_roi.shape[:2], dtype=bool)
                        ep_x = px - ex0
                        ext_seed[pt_y, ep_x] = True
                        # On an antialiased control boundary (high gradient),
                        # also seed any immediate 4-neighbor that is a flat
                        # non-background surface pixel so antialiased red
                        # fringes connect into the adjacent Delete button.
                        if grad[pt_y, pt_x] >= _RULE_STEP:
                            for dy_n, dx_n in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                                ny, nx = pt_y + dy_n, ep_x + dx_n
                                if (
                                    0 <= ny < ext_roi.shape[0]
                                    and 0 <= nx < ext_roi.shape[1]
                                    and ext_flat[ny, nx]
                                    and float(
                                        np.abs(
                                            ext_roi[ny, nx].astype(np.float32)
                                            - bg_color
                                        ).max()
                                    )
                                    >= _RULE_STEP
                                ):
                                    ext_seed[ny, nx] = True
                        ext_comp = surface_reachable(
                            ext_roi, ext_seed, max_step=_RULE_STEP
                        )
                        left_escape = bx - ex0 - 1
                        right_escape = bx + bw - ex0 + 1
                        escapes_left = left_escape > 0 and bool(
                            ext_comp[:, :left_escape].any()
                        )
                        escapes_right = right_escape < ext_roi.shape[1] and bool(
                            ext_comp[:, right_escape:].any()
                        )
                        if escapes_left or escapes_right:
                            return False
                    enclosed_h = bool(
                        reached[pt_y, :pt_x].any() and reached[pt_y, pt_x + 1 :].any()
                    )
                    enclosed_v = bool(
                        reached[:pt_y, pt_x].any() and reached[pt_y + 1 :, pt_x].any()
                    )
                    if not (enclosed_h or enclosed_v):
                        # Re-check with a 2px-padded ROI for tight boxes where a
                        # full-height glyph (e.g. 'l' in 'Delete 8', 't' in
                        # 'Edit', or '1') severed the clipped interior ROI.
                        # Separators were already rejected by `_has_vertical_divider`
                        # and escaping adjacent controls by `ext_comp` above.
                        px0 = max(0, bx - 2)
                        px1 = min(pw, bx + bw + 2)
                        py0 = max(0, by - 2)
                        py1 = min(ph, by + bh + 2)
                        proi = pixels[py0:py1, px0:px1]
                        pseed = np.zeros(proi.shape[:2], dtype=bool)
                        pseed[
                            bl_y0 + (ry0 - py0) : bl_y1 + (ry0 - py0),
                            bl_x0 + (rx0 - px0) : bl_x1 + (rx0 - px0),
                        ] = box_main
                        preached = surface_reachable(proi, pseed, max_step=_RULE_STEP)
                        p_x, p_y = px - px0, py - py0
                        if preached[p_y, p_x]:
                            return True
                        enclosed_h = bool(
                            preached[p_y, :p_x].any() and preached[p_y, p_x + 1 :].any()
                        )
                        enclosed_v = bool(
                            preached[:p_y, p_x].any() and preached[p_y + 1 :, p_x].any()
                        )
                        if not (enclosed_h or enclosed_v):
                            return False
    return True


def _click_centred(template_png: Optional[bytes], anchor: Anchor) -> Optional[bytes]:
    """The recorded crop trimmed so the recorded click is at its centre.

    The compiler's crop is off-centre when the click was near a screen edge or
    a neighbouring value was cut away.
    """
    if template_png is None:
        return None
    dx = int(anchor.click_point[0] - anchor.region[0])
    dy = int(anchor.click_point[1] - anchor.region[1])
    half_w = min(dx, int(anchor.region[2]) - dx)
    half_h = min(dy, int(anchor.region[3]) - dy)
    if half_w <= 0 or half_h <= 0:
        return None
    return _crop(template_png, (dx - half_w, dy - half_h, 2 * half_w, 2 * half_h))


class _PointerChecksHost:
    _active_delivery_region: Optional[Region]
    backend: Backend
    vision: Any

    def _asset_bytes(
        self, bundle_dir: Path, rel: str, *, workflow: Optional[Workflow] = None
    ) -> Optional[bytes]: ...
    def _cancel_guarded_coordinate(self) -> None: ...
    def _cancel_guarded_keyboard(self) -> None: ...

    _identity_gate_error: Any
    _requires_atomic_identity_pointer: Any
    _resolve_step: Any
    _step_needs_consequential_revalidation: Any
    _step_requires_remote_guarded_actuation: Any


if TYPE_CHECKING:
    _Base = _PointerChecksHost
else:
    _Base = object


class PointerChecks(_Base):
    """Check-to-click guard and landing-zone witness."""

    #: Class default, so a replayer built without ``__init__`` has it too.
    landing_zone_witness_mode: LandingZoneWitnessMode = "off"
    _last_click_point: Optional[Point] = None
    _last_click_region: Optional[Region] = None
    #: The step and resolution of the click at ``_last_click_point``.
    _last_click_target: Optional[tuple[Step, Resolution]] = None

    def _text_at(self, png: bytes, point: tuple[int, int]) -> str:
        """The text at ``point``, not merely near it.

        Starts from the lines whose box, padded by its own height sideways and
        half of it up and down, contains the point, and adds the other pieces
        of the same label (:func:`_same_label`): "Do not" wrapped above "Save"
        is part of it. A neighbouring control's label or the next table row is
        left out. A label that runs up to where the strip was cut (vertically
        or horizontally) is read again in a taller or wider strip, and is no
        text at all if completeness still cannot be established.
        """
        frame = imgops.decode_bgr(png) if png else None
        if frame is None:
            return ""
        frame_width = int(frame.shape[1])
        reach_x = _LABEL_REACH_X
        reach_y_idx = 0
        for _ in range(len(_LABEL_REACHES_Y) + 4):
            reach_y = _LABEL_REACHES_Y[reach_y_idx]
            text, cut_x, cut_y = self._label_in_strip(frame, point, reach_x, reach_y)
            if not cut_x and not cut_y:
                return text
            expanded = False
            if cut_y and reach_y_idx + 1 < len(_LABEL_REACHES_Y):
                reach_y_idx += 1
                expanded = True
            if cut_x and reach_x < frame_width:
                reach_x = min(frame_width, reach_x * 3)
                expanded = True
            if not expanded:
                return ""
        return ""

    def _label_in_strip(
        self, frame: np.ndarray, point: tuple[int, int], reach_x: int, reach_y: int
    ) -> tuple[str, bool, bool]:
        """``(label, cut_x, cut_y)`` at ``point`` inside a ``(2*reach_x, 2*reach_y)`` strip."""
        px, py = point
        frame_width = int(frame.shape[1])
        frame_height = int(frame.shape[0])
        strip = clamp_region(
            (px - reach_x, py - reach_y, 2 * reach_x, 2 * reach_y),
            frame_width,
            frame_height,
        )
        if strip is None:
            return "", False, False
        left, top, width, height = strip
        pixels = frame[top : top + height, left : left + width]
        # The OCR engine enlarges its input until the short side reaches a fixed
        # length, so a thin strip costs two to three times what a >=320px-tall
        # canvas does. Pad short dimensions up to 2*_LABEL_REACH_X without
        # blowing up height on wide horizontal-retry strips.
        min_side = 2 * _LABEL_REACH_X
        pad_w = max(width, min_side)
        pad_h = max(height, min_side)
        canvas = np.empty((pad_h, pad_w, 3), dtype=np.uint8)
        canvas[:] = np.median(pixels.reshape(-1, 3), axis=0).astype(np.uint8)
        canvas[:height, :width] = pixels
        encoded = imgops.encode_png(canvas)
        if encoded is None:
            return "", False, False
        px, py = px - left, py - top
        candidates: list[tuple[Region, str]] = []
        others: list[tuple[Region, str]] = []
        for found in self.vision.ocr(encoded):
            x, y, w, h = (int(v) for v in found.region)
            box = (x, y, w, h)
            at_point = (
                x - h <= px <= x + w + h
                and y - h / 2 <= py <= y + h * 1.5
                and _point_in_same_control(box, (px, py), pixels)
            )
            (candidates if at_point else others).append((box, str(found.text)))
        if not candidates:
            return "", False, False

        def _dist_to_point(item: tuple[Region, str]) -> tuple[int, float]:
            bx, by, bw, bh = item[0]
            inside = 0 if (bx <= px < bx + bw and by <= py < by + bh) else 1
            dx = max(bx - px, 0, px - (bx + bw))
            dy = max(by - py, 0, py - (by + bh))
            return (inside, float(dx * dx + dy * dy))

        # Seed with ONLY the single closest box to the click point so two
        # separate controls near the point must still pass _same_label().
        candidates.sort(key=_dist_to_point)
        label: list[tuple[Region, str]] = [candidates[0]]
        others.extend(candidates[1:])
        for piece in label:  # grows while pieces of the label are found
            joined = [o for o in others if _same_label(piece[0], o[0], pixels)]
            label.extend(joined)
            others = [o for o in others if o not in joined]
        above, below = top > 0, top + height < frame_height
        has_left, has_right = left > 0, left + width < frame_width
        cut_x = False
        cut_y = False
        for (x, y, w, h), _text in label:
            if (above and y < 2 * h) or (below and y + 3 * h > height):
                cut_y = True
            if (has_left and x < 2 * h) or (has_right and x + w + 2 * h > width):
                cut_x = True
            # Also detect a clipped word or wide control continuing past the
            # left/right strip border: only widen when the label's OWN surface
            # reaches the cut edge (never because of an unrelated control across
            # page background) AND either the control itself is cut off or
            # foreground ink is sliced at the cut edge.
            if not cut_x and (has_left or has_right) and pixels.ndim == 3:
                ry_a, ry_b = max(0, y), min(height, y + h)
                rx_a, rx_b = max(0, x), min(width, x + w)
                if ry_b - ry_a >= 2 and rx_b - rx_a >= 2:
                    row_band = pixels[ry_a:ry_b, :]
                    row_grad = _local_gradient(row_band)
                    row_flat = row_grad < _RULE_STEP
                    b_flat = row_flat[:, rx_a:rx_b]
                    if b_flat.any():
                        b_main = largest_surface_component(
                            row_band[:, rx_a:rx_b],
                            b_flat,
                            max_step=_RULE_STEP,
                            prefer_perimeter=True,
                        )
                        r_seed = np.zeros(row_band.shape[:2], dtype=bool)
                        r_seed[:, rx_a:rx_b] = b_main
                        r_reached = surface_reachable(
                            row_band, r_seed, max_step=_RULE_STEP
                        )
                        left_ink = (
                            float(
                                row_band[:, : min(2, width)]
                                .astype(np.float32)
                                .std(axis=0)
                                .max()
                            )
                            >= _RULE_STEP
                        )
                        right_ink = (
                            float(
                                row_band[:, max(0, width - 2) : width]
                                .astype(np.float32)
                                .std(axis=0)
                                .max()
                            )
                            >= _RULE_STEP
                        )
                        if (has_left and bool(r_reached[:, 0].any()) and left_ink) or (
                            has_right and bool(r_reached[:, -1].any()) and right_ink
                        ):
                            cut_x = True
                        elif (has_left and bool(r_reached[:, 0].any())) or (
                            has_right and bool(r_reached[:, -1].any())
                        ):
                            # Colored control extending past the strip edge (differs
                            # from the strip's top/bottom outer page background).
                            ctrl_bg = np.median(
                                row_band[:, rx_a:rx_b][b_main].astype(np.float32),
                                axis=0,
                            )
                            outer_bg = np.median(
                                np.vstack([pixels[0, :], pixels[height - 1, :]]).astype(
                                    np.float32
                                ),
                                axis=0,
                            )
                            if float(np.abs(ctrl_bg - outer_bg).max()) >= _RULE_STEP:
                                cut_x = True
        if cut_x or cut_y:
            return "", cut_x, cut_y
        rows = [(y + h / 2, h, x, text) for (x, y, _, h), text in label]
        lines: list[list[tuple[float, int, int, str]]] = []
        for row in sorted(rows):
            # Boxes at about the same height are pieces of one line.
            if lines and row[0] - lines[-1][0][0] < row[1] / 2:
                lines[-1].append(row)
            else:
                lines.append([row])
        return (
            "\n".join(
                " ".join(text for _, text in sorted((r[2], r[3]) for r in line))
                for line in lines
            ),
            False,
            False,
        )

    def _pin_identity(
        self, step: Step, resolution: Resolution, checked_png: bytes, end: str = ""
    ) -> None:
        """Keep the identity pixels ``step`` was first checked on.

        Set once, when the step's identity is first confirmed; looking again
        later never replaces it. Otherwise a banner that changed in between
        would be compared with itself. ``None`` is kept when any of the region
        is off screen or it is blank, and the witness then refuses. ``end``
        names a drag's drop point. A drag is pinned whatever located it, since
        its other end may turn out to need the witness.
        """
        if self.landing_zone_witness_mode == "off" or (
            resolution.rung != "grounder" and step.action is not ActionKind.DRAG
        ):
            return
        pinned = observe(
            lambda: _identity_crop(
                checked_png, self._check_regions(step, resolution, None)["identity"]
            )
        )
        crop = pinned.value if isinstance(pinned, Observed) else None
        self._identity_pins()[(step.id, end)] = crop

    def _identity_pins(self) -> dict[tuple[str, str], Any]:
        pins: dict[tuple[str, str], Any] = self.__dict__.setdefault(
            "_landing_identity_pins", {}
        )
        return pins

    def _remember_click(
        self, step: Optional[Step] = None, resolution: Optional[Resolution] = None
    ) -> None:
        """Keep what the last click was aimed at, beside ``_last_click_point``.

        A later step may click that point again to refocus it. No arguments
        forgets it, with everything else seen on that surface.
        """
        if step is None or resolution is None:
            self._last_click_point = None
            self._last_click_region = None
            self._last_click_target = None
            self._identity_pins().clear()
        else:
            x, y = resolution.point
            self._last_click_point = (x, y)
            self._last_click_target = (step, resolution)

    def _delivery_is_bound(self, step: Step, workflow: Workflow) -> bool:
        """Whether the pointer edge is tied to the exact frame already checked."""
        return bool(
            self._step_requires_remote_guarded_actuation(step, workflow)
            or self._requires_atomic_identity_pointer(step, workflow)
            or (
                step.action not in _CLICKS
                and self._step_needs_consequential_revalidation(step, workflow)
            )
        )

    def _landing_zone_gate(
        self,
        step: Step,
        resolution: Optional[Resolution],
        checked_png: bytes,
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
    ) -> Optional[str]:
        """Witness a point that no later fresh-frame check will look at.

        A plain click is left to :meth:`_pixel_recheck`, which takes the last
        frame before it, and a drag to :meth:`_drag_landing_gate`, once both
        ends are known. A delivery bound to ``checked_png`` (a remote or
        identity lease) is checked on that frame, since another capture could
        disturb the lease. Anything else gets a fresh frame here.
        """
        if (
            self.landing_zone_witness_mode == "off"
            or resolution is None
            or resolution.rung != "grounder"
            or step.action not in _POINTER_ACTIONS
        ):
            return None
        bound = self._delivery_is_bound(step, workflow)
        if step.action in _CLICKS and not bound:
            return None
        if (step.id, "") not in self._identity_pins():
            self._pin_identity(step, resolution, checked_png)
        return self._landing_zone_refusal(
            step,
            [(step, resolution, "")],
            checked_png if bound else None,
            workflow,
            bundle_dir,
            result,
        )

    def _refocus_landing_gate(
        self,
        step: Step,
        resolution: Optional[Resolution],
        checked_png: bytes,
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
    ) -> Optional[str]:
        """Witness the click that refocuses a field before retyping.

        A TYPE step with no target of its own refocuses where the step before
        it clicked, so that click's target is what must still be there.
        """
        if resolution is not None:
            return self._landing_zone_gate(
                step, resolution, checked_png, workflow, bundle_dir, result
            )
        clicked = self._last_click_target
        if clicked is None:
            return None
        return self._landing_zone_refusal(
            step, [(*clicked, "")], None, workflow, bundle_dir, result
        )

    def _drag_landing_gate(
        self,
        step: Step,
        start: Resolution,
        drop: Resolution,
        checked_png: bytes,
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
    ) -> Optional[str]:
        """Witness both ends of a drag on one frame, the last before it.

        One end from a grounder is enough for both to be looked at: the other
        may have gone stale while the grounder was working.
        """
        end_step = step.model_copy(update={"anchor": step.drag_end_anchor})
        if (step.id, "") not in self._identity_pins():
            self._pin_identity(step, start, checked_png)
        self._pin_identity(end_step, drop, checked_png, "drop")
        return self._landing_zone_refusal(
            step,
            [(step, start, ""), (end_step, drop, "drop")],
            checked_png if self._delivery_is_bound(step, workflow) else None,
            workflow,
            bundle_dir,
            result,
        )

    def _landing_zone_refusal(
        self,
        step: Step,
        points: Sequence[tuple[Step, Resolution, str]],
        live_png: Optional[bytes],
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
    ) -> Optional[str]:
        """Look under all ``points`` on one frame; the refusal in ``enforce``.

        Does nothing unless a grounder proposed at least one of them.

        ``points`` holds, for each, the step whose target it is, its resolution
        and its pin name (:meth:`_pin_identity`). Without ``live_png`` a frame
        is taken here. A failure of the witness itself is recorded as
        unavailable evidence: ``observe`` goes on as if it had not looked, and
        ``enforce`` refuses. The evidence is kept on the step in both modes.
        """
        mode = self.landing_zone_witness_mode
        if mode == "off" or all(res.rung != "grounder" for _, res, _ in points):
            return None
        frame = Observed(live_png)
        if live_png is None:
            taken = observe(self.backend.screenshot)
            frame = taken if isinstance(taken, Observed) else Observed(None)
        refused: Optional[LandingZoneWitnessEvidence] = None
        for target, resolution, end in points:
            seen = observe(
                lambda: self._witness(
                    target, resolution, end, frame.value, workflow, bundle_dir
                )
            )
            if isinstance(seen, Observed) and isinstance(
                seen.value, LandingZoneWitnessEvidence
            ):
                evidence = seen.value
            else:
                evidence = unavailable_evidence(
                    mode, (int(resolution.point[0]), int(resolution.point[1]))
                )
            result.landing_zone_witness.append(evidence.to_dict())
            if not evidence.corroborated and refused is None:
                refused = evidence
        if mode == "observe" or refused is None:
            return None
        self._cancel_guarded_coordinate()
        self._cancel_guarded_keyboard()
        result.safety_halt = True
        result.failure_category = "safety_halt"
        sent = (
            "this click was not sent, but the step had already sent input"
            if result.delivery_attempted
            else "no click was sent"
        )
        return (
            f"Step '{step.id}' ({step.intent}): stopped before clicking because "
            f"{REASON_TEXT[refused.reason]} ({refused.reason}); {sent}; run aborted"
        )

    def _witness(
        self,
        step: Step,
        resolution: Resolution,
        end: str,
        live_png: object,
        workflow: Workflow,
        bundle_dir: Path,
    ) -> LandingZoneWitnessEvidence:
        """What is under one point on ``live_png``."""
        mode = self.landing_zone_witness_mode
        point = (int(resolution.point[0]), int(resolution.point[1]))
        anchor = step.anchor
        label = anchor.ocr_text if anchor is not None else None
        if not isinstance(live_png, bytes):
            return unavailable_evidence(mode, point, label)
        reference: Optional[bytes] = None
        if anchor is not None and not is_label(label):
            reference = _click_centred(
                self._asset_bytes(bundle_dir, anchor.template, workflow=workflow),
                anchor,
            )
        identity_region = self._check_regions(step, resolution, None).get("identity")
        return verify_landing_zone(
            live_png,
            point,
            reference_crop_png=reference,
            expected_text=label if is_label(label) else None,
            ocr_fn=lambda _crop_png: self._text_at(live_png, point),
            identity_region=identity_region,
            reference_identity_png=(
                self._identity_pins().get((step.id, end))
                if identity_region is not None
                else None
            ),
            mode=mode,
        )

    def _check_regions(
        self, step: Step, resolution: Resolution, matched_region: Optional[Region]
    ) -> dict[str, Region]:
        """The regions a pixel step was checked on, at ``resolution``.

        ``target``: where the target matched (or a box of the recorded
        target's size at the point). ``identity``: the identifier region, or
        the identity band's row, when the step has identity evidence.
        ``hover``: the recorded hover response, when there is one.
        """
        anchor = step.anchor
        px, py = int(resolution.point[0]), int(resolution.point[1])
        regions: dict[str, Region] = {}
        if matched_region is not None:
            regions["target"] = matched_region
        elif anchor is not None:
            w, h = int(anchor.region[2]), int(anchor.region[3])
            regions["target"] = (px - w // 2, py - h // 2, w, h)
        else:
            regions["target"] = (px - 8, py - 8, 16, 16)
        if anchor is not None:
            if anchor.identifier_region is not None:
                rx, ry, rw, rh = anchor.identifier_region
                regions["identity"] = (
                    rx + px - anchor.click_point[0],
                    ry + py - anchor.click_point[1],
                    rw,
                    rh,
                )
            elif anchor.context_text or anchor.identity_template:
                h = int(anchor.region[3])
                regions["identity"] = (
                    0,
                    py - h // 2 - 4,
                    int(self.backend.viewport[0]),
                    h + 8,
                )
        if step.hover is not None and step.hover.region is not None:
            dx, dy, w, h = step.hover.region
            regions["hover"] = (px + dx, py + dy, w, h)
        return regions

    @staticmethod
    def _changed_regions(
        before_png: bytes, fresh_png: bytes, regions: Mapping[str, Region]
    ) -> list[str]:
        """Names of ``regions`` whose pixels differ between two frames."""
        import numpy as np
        from PIL import Image

        try:
            with (
                Image.open(io.BytesIO(before_png)) as a_img,
                Image.open(io.BytesIO(fresh_png)) as b_img,
            ):
                a = np.asarray(a_img.convert("RGB"), dtype=np.int16)
                b = np.asarray(b_img.convert("RGB"), dtype=np.int16)
        except Exception:  # noqa: BLE001 - an unreadable frame is a change
            return ["frame_size"]
        if a.shape != b.shape:
            return ["frame_size"]
        height, width = a.shape[:2]
        changed: list[str] = []
        for name, (x, y, w, h) in regions.items():
            x0, y0 = max(0, int(x)), max(0, int(y))
            x1, y1 = min(width, int(x + w)), min(height, int(y + h))
            if x1 <= x0 or y1 <= y0:
                continue
            diff = np.abs(a[y0:y1, x0:x1] - b[y0:y1, x0:x1]).max(axis=2)
            if int((diff > _PIXEL_RECHECK_LEVEL).sum()) >= _PIXEL_RECHECK_MIN_PIXELS:
                changed.append(name)
        return changed

    def _pixel_recheck(
        self,
        step: Step,
        resolution: Resolution,
        checked_png: bytes,
        params: Mapping[str, RuntimeParamScalar],
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
        run_dir: Path,
    ) -> Union[Resolution, str]:
        """Guard the gap between a pixel step's check and its click.

        Right before the click, take a fresh frame and compare the target,
        identity and hover regions with the frame the step was checked on (the
        hover frame when the step took a hover look). When one changed (a
        dialog opened over the target, the list re-sorted), do not click:
        re-resolve the target and re-run the identity check on the fresh
        frame, with no input, and compare again on the next frame. After
        :data:`_PIXEL_RECHECK_REOBSERVES` re-observations that still see
        changes, or when the target or its identity cannot be confirmed again,
        refuse the click. Structured (DOM / accessibility) targets are bound
        by element tokens instead and are not rechecked here.

        Returns the resolution to click, or the refusal.
        """
        if resolution.rung == "structural":
            return resolution
        if (step.id, "") not in self._identity_pins():
            self._pin_identity(step, resolution, checked_png)
        baseline = self.__dict__.get("_hover_frames", {}).get(step.id) or checked_png
        current = resolution
        region = self._active_delivery_region
        # Every frame the target and identity were confirmed on, with that
        # check. A screen that flips between confirmed states of one layout (a
        # blinking caret inside the identity band) settles on one of them. An
        # older frame counts only when its target is where the latest check
        # put it: a list that keeps swapping two rows never settles.
        confirmed: list[
            tuple[bytes, Resolution, Optional[Region], Optional[IdentityCheck]]
        ] = [(baseline, current, region, result.identity)]
        for attempt in range(_PIXEL_RECHECK_REOBSERVES + 1):
            fresh = self.backend.screenshot()
            latest = confirmed[-1]
            eligible = [latest] + [
                entry
                for entry in reversed(confirmed[:-1])
                if entry[1].point == latest[1].point and entry[2] == latest[2]
            ]
            # Against the latest confirmed frame first; its changes are the ones
            # reported if no confirmed frame matches.
            changes = [
                self._changed_regions(
                    known, fresh, self._check_regions(step, known_res, known_region)
                )
                for known, known_res, known_region, _ in eligible
            ]
            for back, (
                (_, known_res, _, known_identity),
                known_changed,
            ) in enumerate(zip(eligible, changes)):
                if not known_changed:
                    if back:
                        # Matched an earlier confirmed frame, not the latest.
                        result.check_to_click.append(
                            CheckToClickRecheck(
                                changed=[], outcome="settled", settled_on=back
                            )
                        )
                    if known_res is not resolution:
                        result.resolution = known_res
                    # The step's identity evidence is the check on this frame.
                    result.identity = known_identity
                    refusal = self._landing_zone_refusal(
                        step,
                        [(step, known_res, "")],
                        fresh,
                        workflow,
                        bundle_dir,
                        result,
                    )
                    return known_res if refusal is None else refusal
            changed = changes[0]
            what = ", ".join(changed)
            if attempt == _PIXEL_RECHECK_REOBSERVES:
                result.check_to_click.append(
                    CheckToClickRecheck(changed=changed, outcome="aborted")  # type: ignore[arg-type]
                )
                break
            fresh_resolution, fresh_region, error = self._resolve_step(
                step, fresh, bundle_dir, workflow
            )
            if error is None and fresh_resolution is not None:
                error = self._identity_gate_error(
                    step,
                    fresh_resolution,
                    fresh,
                    params,
                    workflow,
                    bundle_dir,
                    result,
                    evidence_run_dir=run_dir,
                )
            if error is not None or fresh_resolution is None:
                result.check_to_click.append(
                    CheckToClickRecheck(changed=changed, outcome="aborted")  # type: ignore[arg-type]
                )
                result.safety_halt = True
                result.failure_category = "safety_halt"
                return (
                    f"Step '{step.id}' ({step.intent}): the screen changed at the "
                    f"{what} region between the check and the click, and the "
                    "target could not be confirmed again on a fresh frame "
                    f"({error or 'target not found'}) — click not delivered"
                )
            result.check_to_click.append(
                CheckToClickRecheck(changed=changed, outcome="reobserved")  # type: ignore[arg-type]
            )
            current, region, baseline = fresh_resolution, fresh_region, fresh
            confirmed.append((fresh, current, region, result.identity))
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            f"Step '{step.id}' ({step.intent}): the screen kept changing at the "
            f"{what} region between the check and the click — click not "
            "delivered; run aborted"
        )
