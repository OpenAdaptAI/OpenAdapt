"""Find a recorded crop on a screen drawn in another theme.

The grayscale matcher in :mod:`openadapt_flow.vision.match` correlates pixel
values. It accepts a uniform brightness or contrast change, but not a theme
change: in a dark theme the panel goes dark while a button keeps its colour,
and a white glyph on a blue button becomes a dark glyph on a lighter blue.
Some parts of the crop invert and some do not, so neither the crop nor its
negative correlates.

What survives is where the edges are and which way they run. This module
compares edge orientation with the sign removed (an angle and its opposite,
dark-to-light and light-to-dark, count as the same edge), so it ignores which
side of an edge is the lighter one. The score is the share of the crop's own
edge pixels that find an edge of the same orientation at the same place on
the screen.

A match is accepted only when all of these hold:

- the live pixels where the crop was recorded differ in mean brightness from
  the crop by at least :data:`LUMINANCE_SHIFT_MIN`, so the pass only runs on a
  screen whose theme changed;
- the whole crop scores at least :data:`EDGE_MATCH_THRESHOLD`;
- no other place on the screen scores within :data:`EDGE_UNIQUENESS_MARGIN`
  of it, so a row of look-alike icons is refused rather than guessed between;
- the match sits where the crop was recorded (within the same radius the
  grayscale matcher's locality check uses);
- a small window centred on the recorded click point (the control itself,
  not the context around it) scores at least :data:`CORE_MATCH_THRESHOLD`
  at the matched place, so a different icon in the same toolbar slot is
  refused even when its neighbours still match;
- for the whole crop and for the click window, the crop explains at least
  :data:`LIVE_EXPLAINED_MIN` of the live edge pixels under it, so a control
  that gained a lot of new marks is refused even though every recorded edge
  is still there. A small addition (one badge on an icon) can still pass.
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np

from openadapt_flow.ir import Point, Region
from openadapt_flow.vision import imgops
from openadapt_flow.vision.imgops import cv2
from openadapt_flow.vision.match import LOCALITY_MIN_PX, MAX_PEAKS, Match

# Mean grey-level difference between the crop and the live pixels at the
# recorded place below which the theme is taken as unchanged. Light themes
# here measure 200-240, dark ones 20-50; a crop of a dark toolbar over a light
# panel measured about 120 against about 30 in the dark theme.
LUMINANCE_SHIFT_MIN = 40.0
# Sobel magnitude (3x3 kernel on 0-255 grey) below which a pixel is not an
# edge.
EDGE_MAGNITUDE_MIN = 40.0
# A crop or click window with fewer edge pixels has no shape to match.
MIN_EDGE_PIXELS = 32
# Whole-crop score needed. Measured on the pixel_grounding fixture, recorded
# light and replayed dark: 0.80-0.98 on the true place; the best other place
# 0.27-0.52. The score drops below 1 because some edges vanish in the dark
# theme (a toolbar border against a panel of nearly the same grey).
EDGE_MATCH_THRESHOLD = 0.75
# The best other place must score at least this much lower.
EDGE_UNIQUENESS_MARGIN = 0.3
# Score the click window must reach at the matched place, and its size as a
# share of the crop's short side.
CORE_MATCH_THRESHOLD = 0.85
CORE_SHARE = 0.5
# Pixels the click window may sit from where the whole crop put it.
CORE_JITTER_PX = 2
# Share of the live edge pixels under the match that the crop must explain.
# Measured 0.76-0.99 on the true place, recorded light and replayed dark (a
# resampled 150% frame has the most extra edge pixels). Ten small marks added
# around a 20 px glyph measured 0.61. One small badge measured 0.80 to 0.84
# and is not caught by this check.
LIVE_EXPLAINED_MIN = 0.65


def _orientation_field(
    gray: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``cos 2θ`` and ``sin 2θ`` of each edge pixel's gradient, and the edge mask.

    Doubling the angle maps an edge and its reversed-polarity twin to the same
    vector. Non-edge pixels are zero in all three arrays.
    """
    g = gray.astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    mask = (cv2.magnitude(gx, gy) >= EDGE_MAGNITUDE_MIN).astype(np.float32)
    theta = np.arctan2(gy, gx)
    return np.cos(2 * theta) * mask, np.sin(2 * theta) * mask, mask


def _edge_score_map(
    screen_field: tuple[np.ndarray, np.ndarray, np.ndarray],
    template: np.ndarray,
) -> Optional[np.ndarray]:
    """Share of ``template``'s edge pixels matched at each screen offset.

    Each template edge pixel adds the cosine of the doubled-angle difference
    to the edge under it (1 for the same orientation, 0 at right angles, 0
    where the screen has no edge). None when the template has too few edges.
    """
    cos_t, sin_t, mask_t = _orientation_field(template)
    count = float(mask_t.sum())
    if count < MIN_EDGE_PIXELS:
        return None
    cos_s, sin_s, _mask_s = screen_field
    total = cv2.matchTemplate(cos_s, cos_t, cv2.TM_CCORR) + cv2.matchTemplate(
        sin_s, sin_t, cv2.TM_CCORR
    )
    return np.nan_to_num(total / count, nan=0.0)


def _live_explained(
    screen_field: tuple[np.ndarray, np.ndarray, np.ndarray],
    template: np.ndarray,
    x: int,
    y: int,
) -> float:
    """Share of the live edge pixels under ``template`` placed at ``(x, y)``
    that the template's edges explain (same scoring as the score map, divided
    by the live edge count instead of the template's)."""
    cos_t, sin_t, _mask_t = _orientation_field(template)
    th, tw = template.shape[:2]
    cos_s, sin_s, mask_s = (f[y : y + th, x : x + tw] for f in screen_field)
    if cos_s.shape != cos_t.shape:
        return 0.0
    live = float(mask_s.sum())
    if live == 0:
        return 0.0
    return float((cos_s * cos_t + sin_s * sin_t).sum()) / live


def _peaks(
    result: np.ndarray, floor: float, tw: int, th: int
) -> list[tuple[float, int, int]]:
    """Non-max-suppressed peaks ``(score, x, y)`` at or above ``floor``."""
    work = result.copy()
    sx, sy = max(1, tw // 2), max(1, th // 2)
    peaks: list[tuple[float, int, int]] = []
    while len(peaks) < MAX_PEAKS:
        _, value, _, loc = imgops.min_max_loc(work)
        if value < floor:
            break
        x, y = int(loc[0]), int(loc[1])
        peaks.append((float(value), x, y))
        work[max(0, y - sy) : y + sy + 1, max(0, x - sx) : x + sx + 1] = -1.0
    return peaks


def luminance_shifted(template: np.ndarray, live: np.ndarray) -> bool:
    """Whether the live pixels differ in mean brightness from the crop enough
    to count as a theme change."""
    if template.size == 0 or live.size == 0:
        return False
    return abs(float(template.mean()) - float(live.mean())) >= LUMINANCE_SHIFT_MIN


def find_template_across_theme(
    screen_png: bytes,
    template_png: bytes,
    *,
    expected_region: Region,
    click_offset: Point,
    scale: float = 1.0,
) -> Optional[Match]:
    """Locate a recorded crop on a screen whose theme changed, or None.

    Args:
        screen_png: The live frame.
        template_png: The recorded crop.
        expected_region: Where the crop is expected on the live frame, in
            live pixels (the recorded region times the display scale). The
            match must sit there. The search still covers the whole frame,
            so every look-alike is counted.
        click_offset: The recorded click point's offset inside the crop, in
            recorded pixels.
        scale: Live pixels per recorded pixel.

    Returns:
        The match, with the whole-crop score as its confidence. None when the
        theme did not change, the crop has too few edges, the score is low,
        another place scores close to it, the match is away from the
        expected place, or the click window does not match.
    """
    screen = imgops.decode_gray(screen_png)
    template = imgops.decode_gray(template_png)
    if screen is None or template is None or template.size == 0:
        return None
    # Bring the screen to the crop's scale rather than the crop to the
    # screen's: an enlarged crop has blurred, weaker edges.
    rescaled = abs(scale - 1.0) > 0.01
    if rescaled:
        screen = cv2.resize(
            screen,
            (
                max(1, int(round(screen.shape[1] / scale))),
                max(1, int(round(screen.shape[0] / scale))),
            ),
            interpolation=cv2.INTER_AREA if scale > 1.0 else cv2.INTER_CUBIC,
        )
    th, tw = template.shape[:2]
    sh, sw = screen.shape[:2]
    if th > sh or tw > sw:
        return None

    ex = max(0, int(round(expected_region[0] / scale)))
    ey = max(0, int(round(expected_region[1] / scale)))
    live = screen[ey : ey + th, ex : ex + tw]
    if not luminance_shifted(template, live):
        return None

    field = _orientation_field(screen)
    result = _edge_score_map(field, template)
    if result is None:
        return None
    floor = EDGE_MATCH_THRESHOLD - EDGE_UNIQUENESS_MARGIN
    peaks = _peaks(result, floor, tw, th)
    if not peaks or len(peaks) >= MAX_PEAKS:
        return None
    score, mx, my = peaks[0]
    if score < EDGE_MATCH_THRESHOLD:
        return None
    if any(other >= score - EDGE_UNIQUENESS_MARGIN for other, _x, _y in peaks[1:]):
        return None
    # A theme change repaints a control where it was; it does not move it.
    # A match away from the recorded place is refused, so this pass never
    # relocates a target on edge evidence alone.
    radius = max(LOCALITY_MIN_PX, min(tw, th))
    if math.hypot(mx - ex, my - ey) > radius:
        return None

    # The click window: the control itself, cut from the crop around the
    # recorded click point, must match where the whole crop put it.
    side = max(8, int(round(min(tw, th) * CORE_SHARE)))
    cx, cy = int(round(click_offset[0])), int(round(click_offset[1]))
    x0 = min(max(0, cx - side // 2), max(0, tw - side))
    y0 = min(max(0, cy - side // 2), max(0, th - side))
    core = template[y0 : y0 + side, x0 : x0 + side]
    j = CORE_JITTER_PX
    wx0, wy0 = max(0, mx + x0 - j), max(0, my + y0 - j)
    wx1 = min(sw, mx + x0 + core.shape[1] + j)
    wy1 = min(sh, my + y0 + core.shape[0] + j)
    cos_w, sin_w, mask_w = (f[wy0:wy1, wx0:wx1] for f in field)
    window = (cos_w, sin_w, mask_w)
    if window[0].shape[0] < core.shape[0] or window[0].shape[1] < core.shape[1]:
        return None
    core_result = _edge_score_map(window, core)
    if core_result is None or float(core_result.max()) < CORE_MATCH_THRESHOLD:
        return None
    _, _, _, core_loc = imgops.min_max_loc(core_result)
    if (
        _live_explained(field, template, mx, my) < LIVE_EXPLAINED_MIN
        or _live_explained(field, core, wx0 + core_loc[0], wy0 + core_loc[1])
        < LIVE_EXPLAINED_MIN
    ):
        return None

    if not math.isfinite(score):
        return None
    region: Region = (
        int(round(mx * scale)),
        int(round(my * scale)),
        max(1, int(round(tw * scale))),
        max(1, int(round(th * scale))),
    )
    point: Point = (region[0] + region[2] // 2, region[1] + region[3] // 2)
    return Match(point=point, region=region, confidence=min(1.0, score))
