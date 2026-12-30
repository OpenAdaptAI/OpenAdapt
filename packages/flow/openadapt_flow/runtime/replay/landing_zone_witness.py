"""Check the pixels under a proposed click, right before the click.

A visual locator (a grounding model, or any other proposer of coordinates) can
return a point that was right on another frame, zoom or layout. This module
looks at the live frame at that exact point and asks one narrow question: is
there evidence here for the intended target? It makes no model calls and never
asks the proposer to agree with itself.

It rejects by default. A point counts as corroborated only when a readable
label or a recorded crop was supplied and matched. What must hold is fixed from
the inputs before anything is looked at, and settled on the verdict kernel
(docs/FAIL_CLOSED.md). The refusal reasons are in
:data:`LandingZoneWitnessReason`.

Limits, by design of the inputs:

- ``ocr_fn`` returns plain text, so this function cannot tell where in the crop
  a label sits. A caller that can locate text should return only the text at
  the point; ``Replayer`` does (``pixel_recheck.PointerChecks``). All of that
  text must be the label, so a neighbour's text in it refuses the point.
- The crop comparison tells a target from background or a shifted layout. Two
  buttons of the same shape with different words score alike, so give the
  label whenever there is one.
- Whole-region identity similarity catches a swapped tab or record. It does
  not notice one changed digit in a wide banner; the identity gate does that.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any, Callable, Literal, Optional, get_args

import numpy as np

from openadapt_flow.verdict import (
    Obligations,
    Observed,
    Result,
    Status,
    Subject,
    observe,
    settle,
)
from openadapt_flow.verdict_sites import verdict_site
from openadapt_flow.vision import imgops

LandingZoneWitnessMode = Literal["off", "observe", "enforce"]
LandingZoneWitnessReason = Literal[
    "corroborated",
    "out_of_bounds",
    "blank_landing_zone",
    "identity_changed",
    "identity_unavailable",
    "label_mismatch",
    "patch_mismatch",
    "no_corroboration_signal",
    "invalid_frame",
    "evidence_unavailable",
]

#: What each refusal reason means, for the message a person reads.
REASON_TEXT: dict[LandingZoneWitnessReason, str] = {
    "corroborated": "the target was found at the point",
    "out_of_bounds": "the point is outside the screen",
    "blank_landing_zone": "there is only empty background at the point",
    "identity_changed": "the record shown on screen changed since it was checked",
    "identity_unavailable": "the record checked earlier can't be compared with the "
    "screen",
    "label_mismatch": "the expected label is not at the point",
    "patch_mismatch": "the point does not look like the recorded target",
    "no_corroboration_signal": "there is no label or recorded image that can be checked",
    "invalid_frame": "the screen image could not be read",
    "evidence_unavailable": "the screen or its text could not be read",
}
#: Reasons that mean the check could not be made, not that it found a miss.
_NOT_CHECKED: frozenset[LandingZoneWitnessReason] = frozenset(
    {
        "identity_unavailable",
        "no_corroboration_signal",
        "invalid_frame",
        "evidence_unavailable",
    }
)

#: A pixel is on an edge when its gray level steps by at least this much.
_EDGE_STEP = 16.0
#: How far, in pixels, the recorded crop may sit from the proposed point. A
#: wider search would accept a click that lands beside the target.
_PATCH_SLACK_PX = 8
#: Smallest side of a scaled reference worth comparing.
_MIN_PATCH_SIDE_PX = 8
#: Regions with less gray deviation than this have no pattern to correlate.
_FLAT_STD = 0.5
#: Half sides of the squares around the click searched, smallest first, for
#: detail in the recorded crop. The first one with any must match the screen.
_CORE_RADII = (12, 16, 24, 32)
#: Gray deviation, with lines that cross the crop removed, that counts as detail.
_DETAIL_STD = 6.0
#: Best offsets of the whole crop at which the detail at the click is compared.
_CORE_OFFSETS = 16
#: Lowest score at which a crop with light and dark swapped may match.
_MIN_INVERTED = 0.6
#: A score this good ends the search over scales.
_CLEAR_MATCH = 0.9


@dataclass(frozen=True)
class LandingZoneWitnessEvidence:
    """What the witness saw at one proposed point."""

    mode: LandingZoneWitnessMode
    corroborated: bool
    reason: LandingZoneWitnessReason
    proposed_point: tuple[int, int]
    crop_region: Optional[tuple[int, int, int, int]]
    expected_text: Optional[str]
    observed_text: Optional[str]
    patch_similarity: Optional[float]
    background_std: Optional[float]
    edge_density: Optional[float]
    identity_similarity: Optional[float]
    latency_ms: float
    #: ``held``, ``refuted``, or ``not_checked`` when evidence was unavailable.
    status: str = Status.NOT_CHECKED.value

    def to_dict(self) -> dict[str, Any]:
        """The evidence as JSON-ready values."""
        data = asdict(self)
        data["proposed_point"] = list(self.proposed_point)
        if self.crop_region is not None:
            data["crop_region"] = list(self.crop_region)
        return data


def checked_mode(mode: str) -> LandingZoneWitnessMode:
    """``mode``, or ``ValueError``: a misspelt mode must not turn the check off."""
    for known in get_args(LandingZoneWitnessMode):
        if mode == known:
            return known
    raise ValueError(
        f"landing_zone_witness_mode must be off, observe or enforce, not {mode!r}"
    )


def unavailable_evidence(
    mode: LandingZoneWitnessMode,
    point: tuple[int, int],
    expected_text: Optional[str] = None,
) -> LandingZoneWitnessEvidence:
    """The evidence when the witness itself failed (no frame, a broken reader)."""
    return LandingZoneWitnessEvidence(
        mode=mode,
        corroborated=False,
        reason="evidence_unavailable",
        proposed_point=point,
        crop_region=None,
        expected_text=expected_text,
        observed_text=None,
        patch_similarity=None,
        background_std=None,
        edge_density=None,
        identity_similarity=None,
        latency_ms=0.0,
    )


def clamp_region(
    region: tuple[int, int, int, int], width: int, height: int
) -> Optional[tuple[int, int, int, int]]:
    """``region`` cut to the frame, or None when nothing of it is inside."""
    x, y, w, h = (int(v) for v in region)
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def usable_region(
    frame: np.ndarray, region: tuple[int, int, int, int]
) -> Optional[tuple[int, int, int, int]]:
    """``region`` if it can show whose record this is, else None.

    All of it must be on the frame, and it must not be plain background: a
    clipped banner can be reduced to a strip that looks the same for any record.
    """
    whole = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
    if clamp_region(whole, int(frame.shape[1]), int(frame.shape[0])) != whole:
        return None
    x, y, w, h = whole
    gray = imgops.bgr_to_gray(frame[y : y + h, x : x + w])
    return whole if float(gray.std()) >= _FLAT_STD else None


def _decode(png: bytes) -> Optional[np.ndarray]:
    """The image, or None. OpenCV raises on empty bytes instead."""
    return imgops.decode_bgr(png) if png else None


def is_label(text: Optional[str]) -> bool:
    """Whether ``text`` has any visible character, so it can be checked.

    One is enough: "1" and "2" are different buttons, and so are "+" and "-".
    """
    return any(
        not ch.isspace() and unicodedata.category(ch)[0] != "C" for ch in text or ""
    )


def _label_key(text: str) -> str:
    """``text`` as compared: case, width, spacing and a trailing colon ignored.

    A space between two digits stays, and so does every symbol: "1 2" is not
    "12", and "1.5" is not "15". A label that is only punctuation is kept whole.
    """
    folded = unicodedata.normalize("NFKC", text).casefold()
    folded = re.sub("[\u2010-\u2015\u2212]", "-", folded)
    folded = re.sub(r"(?<=\d)\s+(?=\d)", "\0", folded.strip())
    folded = re.sub(r"\s+", "", folded).replace("\0", " ")
    return folded.rstrip(".:*") or folded


def label_present(expected: str, observed: str) -> bool:
    """Whether ``observed``, all of it, is the label ``expected``.

    Never part of it: "Save" is not "Do not Save", on one line or wrapped onto
    two. OCR often drops the space inside a label, so spacing is ignored.
    """
    return is_label(expected) and _label_key(expected) == _label_key(observed)


def _ncc(a: np.ndarray, b: np.ndarray) -> float:
    """Normalized cross-correlation of two gray images; 0.0 if sizes differ."""
    if a.shape != b.shape:
        return 0.0
    x, y = a.astype(np.float64), b.astype(np.float64)
    if x.std() < _FLAT_STD and y.std() < _FLAT_STD:
        # Neither has a pattern to correlate: equal only if equally bright.
        return 1.0 if abs(float(x.mean() - y.mean())) < 2.0 else 0.0
    x -= x.mean()
    y -= y.mean()
    scale = float(np.sqrt((x * x).sum() * (y * y).sum()))
    return float((x * y).sum()) / scale if scale > 0 else 0.0


def _edge_density(gray: np.ndarray) -> float:
    """Share of pixels where the gray level steps to a neighbour."""
    g = gray.astype(np.float32)
    edges = np.zeros(g.shape, dtype=bool)
    edges[:, 1:] |= np.abs(np.diff(g, axis=1)) >= _EDGE_STEP
    edges[1:, :] |= np.abs(np.diff(g, axis=0)) >= _EDGE_STEP
    return float(edges.mean())


def _identity_similarity(
    frame: np.ndarray, region: tuple[int, int, int, int], recorded: np.ndarray
) -> float:
    """How alike the live identity region and ``recorded`` are.

    The region is placed from the click point, which can come back a few pixels
    off when the target is found again, so it may sit that much elsewhere.
    """
    height, width = int(frame.shape[0]), int(frame.shape[1])
    x, y, w, h = region
    exact = _ncc(imgops.bgr_to_gray(frame[y : y + h, x : x + w]), recorded)
    if exact >= _CLEAR_MATCH or recorded.shape != (h, w):
        return exact
    slack = _PATCH_SLACK_PX
    window = frame[
        max(0, y - slack) : min(height, y + h + slack),
        max(0, x - slack) : min(width, x + w + slack),
    ]
    scores = imgops.match_template_ccoeff_normed(imgops.bgr_to_gray(window), recorded)
    return max(exact, float(scores.max()))


def _detail(gray: np.ndarray) -> np.ndarray:
    """``gray`` without its background, and without lines that cross it.

    A table's rules and a button's border run through most of a crop and look
    the same with or without the target between them.
    """
    g = gray.astype(np.float32)
    g = g - np.median(g, axis=1, keepdims=True)
    out: np.ndarray = g - np.median(g, axis=0, keepdims=True)
    return out


def _mask_reachable(mask: np.ndarray, seed: np.ndarray) -> np.ndarray:
    """4-connected flood-fill strictly within boolean ``mask`` starting from ``seed``."""
    h, w = int(mask.shape[0]), int(mask.shape[1])
    visited = (mask & seed).copy()
    ys, xs = np.nonzero(visited)
    if ys.size == 0:
        return visited
    q_y = ys.tolist()
    q_x = xs.tolist()
    head = 0
    while head < len(q_y):
        r, c = q_y[head], q_x[head]
        head += 1
        if r > 0 and mask[r - 1, c] and not visited[r - 1, c]:
            visited[r - 1, c] = True
            q_y.append(r - 1)
            q_x.append(c)
        if r + 1 < h and mask[r + 1, c] and not visited[r + 1, c]:
            visited[r + 1, c] = True
            q_y.append(r + 1)
            q_x.append(c)
        if c > 0 and mask[r, c - 1] and not visited[r, c - 1]:
            visited[r, c - 1] = True
            q_y.append(r)
            q_x.append(c - 1)
        if c + 1 < w and mask[r, c + 1] and not visited[r, c + 1]:
            visited[r, c + 1] = True
            q_y.append(r)
            q_x.append(c + 1)
    return visited


def _is_empty_box(reference: np.ndarray) -> bool:
    """True when ``reference`` is only a solid or 1D-striped shape with no interior content.

    Checks both 1D-striped boxes (no interior horizontal/vertical strokes) and
    topological holes inside the center surface component: an empty box of any
    border thickness (1px, 2px, 4px, ...), corner radius, antialiasing, or
    side-clipping has a large hole-free center component filling most of the
    enclosing control, whereas buttons with text have interior holes and
    buttons with centered convex icons (e.g. Play/Stop) occupy only a small
    fraction of the enclosing button's width or height.
    """
    arr = reference.astype(np.float32)
    hx = np.abs(np.diff(arr, axis=1))
    vy = np.abs(np.diff(arr, axis=0))
    if hx.ndim == 3:
        hx = hx.max(axis=2)
    if vy.ndim == 3:
        vy = vy.max(axis=2)
    h_edges = hx >= _EDGE_STEP / 2
    v_edges = vy >= _EDGE_STEP / 2
    edge_mask = np.zeros(arr.shape[:2], dtype=bool)
    edge_mask[:, :-1] |= h_edges
    edge_mask[:, 1:] |= h_edges
    edge_mask[:-1, :] |= v_edges
    edge_mask[1:, :] |= v_edges
    ys, xs = np.nonzero(edge_mask)
    if ys.size == 0:
        return True
    y0, y1 = int(ys.min()), int(ys.max())
    x0, x1 = int(xs.min()), int(xs.max())
    iy0, iy1 = y0 + 3, y1 - 2
    ix0, ix1 = x0 + 3, x1 - 2
    if iy1 > iy0 and ix1 > ix0:
        inner_h = h_edges[iy0:iy1, ix0 : min(h_edges.shape[1], ix1)]
        inner_v = v_edges[iy0 : min(v_edges.shape[0], iy1), ix0:ix1]
        if not (bool(inner_h.any()) and bool(inner_v.any())):
            return True
    if reference.ndim == 3:
        h_img, w_img = int(arr.shape[0]), int(arr.shape[1])
        border_seed = np.zeros((h_img, w_img), dtype=bool)
        border_seed[0, :] = True
        border_seed[-1, :] = True
        border_seed[:, 0] = True
        border_seed[:, -1] = True
        # Flood outer background from the 4 corners so side-clipped buttons
        # (e.g. 50x36 or 24x36 where the button touches left/right edges while
        # the outer page fills top/bottom corners) stay cleanly enclosed.
        corner_seed = np.zeros((h_img, w_img), dtype=bool)
        corner_seed[0, 0] = True
        corner_seed[0, -1] = True
        corner_seed[-1, 0] = True
        corner_seed[-1, -1] = True
        outer_bg = surface_reachable(reference, corner_seed, max_step=_EDGE_STEP / 2)
        enclosed = ~outer_bg
        grad = _local_gradient(reference)
        flat = grad < _EDGE_STEP / 2
        fill: Optional[np.ndarray] = None
        enclosed_flat = enclosed & flat
        if enclosed_flat.any():
            cand = largest_surface_component(
                reference, enclosed_flat, max_step=_EDGE_STEP / 2
            )
            if int(cand.sum()) >= 64:
                fill = surface_reachable(reference, cand, max_step=_EDGE_STEP / 2)
        if fill is None:
            cy, cx = h_img // 2, w_img // 2
            c_seed = np.zeros((h_img, w_img), dtype=bool)
            c_seed[cy, cx] = True
            cand = surface_reachable(reference, c_seed, max_step=_EDGE_STEP / 2)
            if int(cand.sum()) >= 64:
                fill = cand
        if fill is not None:
            bounded_h = not bool(fill[:, 0].any() or fill[:, -1].any())
            bounded_v = not bool(fill[0, :].any() or fill[-1, :].any())
            if bounded_h or bounded_v:
                # Measure the enclosing control's OWN connected component in
                # `~outer_bg` so unrelated page rules/borders elsewhere in the
                # crop cannot distort (ew, eh).
                enc_seed = fill & enclosed
                if enc_seed.any():
                    enc_comp = _mask_reachable(enclosed, enc_seed)
                    eys, exs = np.nonzero(enc_comp)
                    ew = max(1, int(exs.max() - exs.min() + 1))
                    eh = max(1, int(eys.max() - eys.min() + 1))
                else:
                    ew = max(1, x1 - x0 + 1)
                    eh = max(1, y1 - y0 + 1)
                not_fill = ~fill
                outside = _mask_reachable(not_fill, border_seed)
                holes = not_fill & ~outside
                if not bool(holes.any()):
                    fys, fxs = np.nonzero(fill)
                    fw = int(fxs.max() - fxs.min() + 1)
                    fh = int(fys.max() - fys.min() + 1)
                    solidity = float(fill.sum()) / max(1, fw * fh)
                    if solidity >= 0.75 and fw / ew >= 0.55 and fh / eh >= 0.40:
                        return True
                elif int(holes.sum()) >= 64:
                    # A thick outline (e.g. 6px border) can have more flat
                    # border pixels than interior fill pixels; accept ONLY when
                    # `holes` is a SINGLE connected uniform solid fill (never
                    # multi-bar icons like Pause or text).
                    hys, hxs = np.nonzero(holes)
                    h_seed = np.zeros((h_img, w_img), dtype=bool)
                    h_seed[int(hys[0]), int(hxs[0])] = True
                    single_hole = bool(
                        np.array_equal(_mask_reachable(holes, h_seed), holes)
                    )
                    if (
                        single_hole
                        and float(arr[holes].std(axis=0).max()) < _DETAIL_STD
                    ):
                        hw = int(hxs.max() - hxs.min() + 1)
                        hh = int(hys.max() - hys.min() + 1)
                        h_solidity = float(holes.sum()) / max(1, hw * hh)
                        if h_solidity >= 0.75 and hw / ew >= 0.55 and hh / eh >= 0.40:
                            return True
    return False


def _core_radius(reference: np.ndarray) -> Optional[int]:
    """Half side of the smallest square at the click with detail in it."""
    detail = _detail(reference)
    h, w = int(detail.shape[0]), int(detail.shape[1])
    cy, cx = h // 2, w // 2
    for radius in _CORE_RADII:
        core = detail[
            max(0, cy - radius) : cy + radius, max(0, cx - radius) : cx + radius
        ]
        if float(core.std()) >= _DETAIL_STD:
            return radius
    if min(h, w) <= 28 and float(detail.std()) >= _DETAIL_STD / 2:
        return min(h, w) // 2
    return None


def _parts_at_click(
    template: np.ndarray, centre: tuple[int, int], size: tuple[int, int], reach: int
) -> list[tuple[int, int, int, int]]:
    """The parts of ``template``, a crop of ``size``, the screen must each show.

    Covers the central half, the square at the click, AND every non-blank tile
    across a uniform grid spanning the entire reference crop (so erasing a
    target label anywhere in the cell is always caught, even when the click
    point is off-center horizontally and vertically).
    """
    (w, h), (x, y) = size, centre
    th, tw = int(template.shape[0]), int(template.shape[1])
    detail = _detail(template)
    parts: list[tuple[int, int, int, int]] = []
    seen: set[tuple[int, int, int, int]] = set()

    def _add(part: tuple[int, int, int, int], *, required: bool) -> None:
        where = clamp_region(part, tw, th)
        if where is None or where in seen:
            return
        px, py, pw, ph = where
        if pw < 4 or ph < 4:
            return
        drawn = float(detail[py : py + ph, px : px + pw].std()) >= _DETAIL_STD / 2
        if drawn or (required and False):
            seen.add(where)
            parts.append(where)

    for part, required in (
        ((x - w // 4, y - h // 4, w // 2, h // 2), True),
        ((x - reach, y - reach, 2 * reach, 2 * reach), True),
        ((x - reach, y - reach, 2 * reach, reach), False),
        ((x - reach, y, 2 * reach, reach), False),
        ((x - reach, y - reach, reach, 2 * reach), False),
        ((x, y - reach, reach, 2 * reach), False),
    ):
        _add(part, required=required)

    # Uniform fine grid (~24x16 px tiles) covering the entire reference crop so
    # an erased target cell occupies its own tile(s) separate from neighboring
    # table rows, catching erased content at any horizontal or vertical offset.
    cols = max(2, tw // 24) if tw >= 24 else 1
    rows = max(2, th // 16) if th >= 16 else 1
    for r in range(rows):
        ry0 = (r * th) // rows
        ry1 = ((r + 1) * th) // rows
        for c in range(cols):
            rx0 = (c * tw) // cols
            rx1 = ((c + 1) * tw) // cols
            _add((rx0, ry0, rx1 - rx0, ry1 - ry0), required=False)
    return parts


def surface_reachable(
    roi_bgr: np.ndarray, seed_mask: np.ndarray, max_step: float = 12.0
) -> np.ndarray:
    """4-connected pixels reachable from ``seed_mask`` via smooth BGR steps.

    Smooth gradients (2-3 levels per pixel) stay connected; sharp borders,
    1px background gaps, and color boundaries between adjacent controls block
    propagation regardless of corner radius.
    """
    arr = roi_bgr.astype(np.float32)
    v_ok = np.abs(arr[1:] - arr[:-1]).max(axis=2) < max_step
    h_ok = np.abs(arr[:, 1:] - arr[:, :-1]).max(axis=2) < max_step
    reached = seed_mask.copy()
    while True:
        nxt = reached.copy()
        nxt[1:] |= reached[:-1] & v_ok
        nxt[:-1] |= reached[1:] & v_ok
        nxt[:, 1:] |= reached[:, :-1] & h_ok
        nxt[:, :-1] |= reached[:, 1:] & h_ok
        if np.array_equal(nxt, reached):
            return reached
        reached = nxt


def largest_surface_component(
    roi_bgr: np.ndarray,
    candidate_mask: np.ndarray,
    max_step: float = 8.0,
    *,
    prefer_perimeter: bool = False,
) -> np.ndarray:
    """Largest 4-connected smooth-BGR component inside ``candidate_mask``.

    When ``prefer_perimeter`` is True, prefers components that touch the outer
    perimeter of ``candidate_mask`` so enclosed glyph holes (such as the inner
    loops of ``8`` or ``0``) never displace the surrounding control background.
    """
    remaining = candidate_mask.copy()
    best = np.zeros_like(remaining)
    best_key = (-1, 0)
    perim = np.zeros_like(remaining)
    if prefer_perimeter and remaining.size > 0:
        perim[0, :] = True
        perim[-1, :] = True
        perim[:, 0] = True
        perim[:, -1] = True
    while remaining.any():
        ys, xs = np.nonzero(remaining)
        seed = np.zeros_like(remaining)
        seed[int(ys[0]), int(xs[0])] = True
        comp = surface_reachable(roi_bgr, seed, max_step=max_step) & candidate_mask
        remaining &= ~comp
        size = int(comp.sum())
        touches = 1 if (prefer_perimeter and bool((comp & perim).any())) else 0
        key = (touches, size)
        if key > best_key:
            best = comp
            best_key = key
            if (not prefer_perimeter or touches == 1) and size >= int(remaining.sum()):
                break
    return best


def has_vertical_divider(
    pixels: np.ndarray,
    x0: int,
    x1: int,
    surf_y0: int,
    surf_y1: int,
    bg_color: np.ndarray,
    step_thresh: float = _EDGE_STEP,
    ref_x_range: Optional[tuple[int, int]] = None,
) -> bool:
    """True when ``[x0, x1)`` contains a uniform vertical divider across ``[surf_y0, surf_y1)``.

    Groups consecutive uniform-color vertical-bar columns (1px, 2px, or wider)
    spanning >=70% of the control's actual vertical surface height. To separate
    genuine dividers (even when 1px beside an antialiased glyph like 't') from
    tall glyph stems (e.g. 'l' in 20px 'Hold' or 'K' in 20px 'OK'), compares the
    bar's vertical span against the adjacent text in ``ref_x_range``:
    - If the bar extends strictly above or below the adjacent text glyphs AND
      at least one flank is >=90% background, it is a divider.
    - If it spans 100% of the surface height with >=95% background on both
      flanks, it is a full-height divider.
    """
    surf_h = surf_y1 - surf_y0
    pw = int(pixels.shape[1])
    if x1 <= x0 or surf_h < 10 or pixels.ndim != 3:
        return False
    min_run = max(10, int(np.ceil(0.70 * surf_h)))
    band = pixels[surf_y0:surf_y1, x0:x1].astype(np.float32)
    diff = np.abs(band - bg_color).max(axis=2) >= step_thresh
    col_runs: list[Optional[tuple[int, int]]] = []
    for col in range(x1 - x0):
        col_diff = diff[:, col]
        if int(col_diff.sum()) < min_run:
            col_runs.append(None)
            continue
        run = best = best_end = 0
        for row_i, is_diff in enumerate(col_diff):
            if is_diff:
                run += 1
                if run > best:
                    best = run
                    best_end = row_i + 1
            else:
                run = 0
        if best >= min_run:
            run_pixels = band[best_end - best : best_end, col, :]
            if float(run_pixels.std(axis=0).max()) < step_thresh:
                col_runs.append((best_end - best, best_end))
                continue
        col_runs.append(None)
    # Precompute reference non-background mask for comparing divider height
    # against adjacent text glyphs.
    rx0, rx1 = (
        (max(0, ref_x_range[0]), min(pw, ref_x_range[1]))
        if ref_x_range is not None
        else (max(0, x0 - 24), min(pw, x1 + 24))
    )
    ref_diff: Optional[np.ndarray] = None
    if rx1 > rx0:
        ref_band = pixels[surf_y0:surf_y1, rx0:rx1].astype(np.float32)
        ref_diff = np.abs(ref_band - bg_color).max(axis=2) >= step_thresh
    idx = 0
    ncols = len(col_runs)
    while idx < ncols:
        if col_runs[idx] is None:
            idx += 1
            continue
        start = idx
        y_top, y_bot = col_runs[idx]  # type: ignore[misc]
        while idx + 1 < ncols and col_runs[idx + 1] is not None:
            idx += 1
            r_top, r_bot = col_runs[idx]  # type: ignore[misc]
            y_top = min(y_top, r_top)
            y_bot = max(y_bot, r_bot)
        end = idx
        idx += 1
        left_x = x0 + start - 1
        right_x = x0 + end + 1
        if left_x < 0 or right_x >= pw:
            continue
        flank_l = pixels[surf_y0 + y_top : surf_y0 + y_bot, left_x].astype(np.float32)
        flank_r = pixels[surf_y0 + y_top : surf_y0 + y_bot, right_x].astype(np.float32)
        l_bg = float((np.abs(flank_l - bg_color).max(axis=1) < step_thresh).mean())
        r_bg = float((np.abs(flank_r - bg_color).max(axis=1) < step_thresh).mean())
        # Full-height flush divider with clean background on both sides.
        if y_top == 0 and y_bot == surf_h and l_bg >= 0.95 and r_bg >= 0.95:
            return True
        if max(l_bg, r_bg) < 0.90:
            continue
        # Compare bar vertical extent against other foreground glyphs in the
        # reference horizontal window (excluding the candidate bar itself).
        if ref_diff is not None:
            other = ref_diff.copy()
            b_lo = max(0, x0 + start - rx0)
            b_hi = min(rx1 - rx0, x0 + end + 1 - rx0)
            if b_hi > b_lo:
                other[:, b_lo:b_hi] = False
            # Exclude columns outside the control's horizontal bounds (e.g.
            # outer page background when OCR padding starts 1px before the
            # toolbar edge) where every row differs from bg_color.
            other[:, other.all(axis=0)] = False
            other_ys = np.nonzero(other.any(axis=1))[0]
            if other_ys.size > 0:
                text_y0 = int(other_ys.min())
                text_y1 = int(other_ys.max()) + 1
                if y_top < text_y0 or y_bot > text_y1:
                    return True
                continue
        if min(l_bg, r_bg) >= 0.90:
            return True
    return False


def _crosses_boundary(
    frame: np.ndarray, p0: tuple[int, int], p1: tuple[int, int], size: tuple[int, int]
) -> bool:
    """Whether moving from ``p0`` to ``p1`` crosses a control or row boundary.

    Checks both straight horizontal/vertical rules and 4-connected BGR surface
    reachability inside the local neighborhood, so alignment slack cannot
    accept a click across a table rule or rounded button seam.
    """
    x0, y0 = p0
    x1, y1 = p1
    if x0 == x1 and y0 == y1:
        return False
    h, w = int(frame.shape[0]), int(frame.shape[1])
    vw, vh = size
    if y0 != y1:
        lo_y = max(0, min(y0, y1))
        hi_y = min(h, max(y0, y1) + 1)
        if hi_y - lo_y >= 2:
            half_x = min(20, max(12, vw // 3))
            cx = (x0 + x1) // 2
            lo_x = max(0, cx - half_x)
            hi_x = min(w, cx + half_x)
            if hi_x - lo_x >= 6:
                band = frame[lo_y:hi_y, lo_x:hi_x].astype(np.float32)
                step = np.abs(np.diff(band, axis=0))
                if step.ndim == 3:
                    step = step.max(axis=2)
                if bool(((step >= _EDGE_STEP).mean(axis=1) >= 0.90).any()):
                    return True
    if x0 != x1:
        lo_x = max(0, min(x0, x1))
        hi_x = min(w, max(x0, x1) + 1)
        if hi_x - lo_x >= 2:
            half_y = min(20, max(10, vh // 3))
            cy = (y0 + y1) // 2
            lo_y = max(0, cy - half_y)
            hi_y = min(h, cy + half_y)
            if hi_y - lo_y >= 6:
                band = frame[lo_y:hi_y, lo_x:hi_x].astype(np.float32)
                step = np.abs(np.diff(band, axis=1))
                if step.ndim == 3:
                    step = step.max(axis=2)
                if bool(((step >= _EDGE_STEP).mean(axis=0) >= 0.90).any()):
                    return True
    # Connected-surface check catches rounded control boundaries where corner
    # cutouts reduce the straight-line seam fraction below 90%. Use pad=12 so
    # letters/glyphs (12-18px tall) inside the same button do not sever the ROI,
    # while true control seams (e.g. '+' | 'Delete', row rules) still separate.
    pad = 12
    rx0 = max(0, min(x0, x1) - pad)
    rx1 = min(w, max(x0, x1) + pad + 1)
    ry0 = max(0, min(y0, y1) - pad)
    ry1 = min(h, max(y0, y1) + pad + 1)
    if rx1 - rx0 >= 2 and ry1 - ry0 >= 2 and frame.ndim == 3:
        roi = frame[ry0:ry1, rx0:rx1]
        grad = _local_gradient(roi)
        rh, rw = int(roi.shape[0]), int(roi.shape[1])

        def _seed_near(px_l: int, py_l: int) -> np.ndarray:
            mask = np.zeros((rh, rw), dtype=bool)
            mask[py_l, px_l] = True
            comp = surface_reachable(roi, mask, max_step=16.0)
            touches_edge = bool(
                comp[0, :].any()
                or comp[-1, :].any()
                or comp[:, 0].any()
                or comp[:, -1].any()
            )
            # If the point's own surface reaches the 25x25 ROI border (a real
            # button or background surface, e.g. red Delete or blue '+'), keep
            # it strictly on that surface without stepping across any seam.
            if touches_edge:
                return comp
            # Otherwise it sits on a small glyph stroke or enclosed letter
            # counter inside a button: step out onto the surrounding flat
            # button background within radius 4 so glyphs never mimic seams.
            if int(comp.sum()) <= 128:
                cys, cxs = np.nonzero(comp)
                y_a = max(0, int(cys.min()) - 4)
                y_b = min(rh, int(cys.max()) + 5)
                x_a = max(0, int(cxs.min()) - 4)
                x_b = min(rw, int(cxs.max()) + 5)
                flat_nb = (grad[y_a:y_b, x_a:x_b] < _EDGE_STEP) & ~comp[
                    y_a:y_b, x_a:x_b
                ]
                if flat_nb.any():
                    mask[y_a:y_b, x_a:x_b] |= flat_nb
            return mask

        s0 = _seed_near(x0 - rx0, y0 - ry0)
        s1 = _seed_near(x1 - rx0, y1 - ry0)
        reached = surface_reachable(roi, s0, max_step=12.0)
        if not bool((reached & s1).any()):
            return True
        # Catch inset vertical dividers (e.g. 1-2px short of toolbar top/bottom)
        # that pad=12 reachability can route around vertically.
        if x0 != x1:
            r_ys, _ = np.nonzero(reached)
            if r_ys.size > 0:
                surf_y0 = ry0 + int(r_ys.min())
                surf_y1 = ry0 + int(r_ys.max()) + 1
                bg_color = np.median(roi[reached].astype(np.float32), axis=0)
                if has_vertical_divider(
                    frame,
                    min(x0, x1) + 1,
                    max(x0, x1),
                    surf_y0,
                    surf_y1,
                    bg_color,
                    ref_x_range=(rx0, rx1),
                ):
                    return True
    return False


def _dilate_gray(img: np.ndarray, radius: int) -> np.ndarray:
    """Separable 2D box grayscale max-dilation of a 2D float array by ``radius`` pixels."""
    horiz = img.copy()
    for dx in range(1, radius + 1):
        np.maximum(horiz[:, dx:], img[:, :-dx], out=horiz[:, dx:])
        np.maximum(horiz[:, :-dx], img[:, dx:], out=horiz[:, :-dx])
    out = horiz.copy()
    for dy in range(1, radius + 1):
        np.maximum(out[dy:, :], horiz[:-dy, :], out=out[dy:, :])
        np.maximum(out[:-dy, :], horiz[dy:, :], out=out[:-dy, :])
    return out


def _local_gradient(img: np.ndarray) -> np.ndarray:
    """Maximum 1-pixel neighbor step at each pixel (supports 2D gray or 3D BGR).

    Zero across any uniform button interior regardless of button size or
    background ratio, catches isoluminant colored text in BGR, and is
    invariant to intensity inversion.
    """
    g = img.astype(np.float32)
    grad = np.zeros(g.shape[:2], dtype=np.float32)
    if g.shape[1] > 1:
        dx = np.abs(np.diff(g, axis=1))
        if dx.ndim == 3:
            dx = dx.max(axis=2)
        grad[:, 1:] = np.maximum(grad[:, 1:], dx)
        grad[:, :-1] = np.maximum(grad[:, :-1], dx)
    if g.shape[0] > 1:
        dy = np.abs(np.diff(g, axis=0))
        if dy.ndim == 3:
            dy = dy.max(axis=2)
        grad[1:, :] = np.maximum(grad[1:, :], dy)
        grad[:-1, :] = np.maximum(grad[:-1, :], dy)
    return grad


def _resize_area_bgr(img: np.ndarray, width: int, height: int) -> np.ndarray:
    """Area-resize a 3-channel BGR uint8 image on both OpenCV and NumPy backends."""
    if img.shape[1] == width and img.shape[0] == height:
        return img
    if img.ndim == 2:
        return imgops.resize_area(img, width, height)
    return np.stack(
        [imgops.resize_area(img[:, :, c], width, height) for c in range(img.shape[2])],
        axis=2,
    )


def _patch_similarity(
    frame: np.ndarray,
    point: tuple[int, int],
    reference: np.ndarray,
    scales: tuple[float, ...],
    allow_inverted: bool = False,
) -> float:
    """Best score of ``reference`` (BGR or gray), centred on ``point``, over ``scales``.

    The reference stays centred on the point, give or take a few pixels, so a
    target that is merely nearby does not match. At each position the score is
    the lowest of several correlations: the whole crop, and the detail in each
    part near the click (:func:`_parts_at_click`). Rows and rules around an
    emptied cell match the first, not the others.
    """
    if _is_empty_box(reference):
        return 0.0  # an empty/striped box outline carries no target identity
    ref_gray = imgops.bgr_to_gray(reference) if reference.ndim == 3 else reference
    radius = _core_radius(ref_gray)
    if radius is None:
        return 0.0  # nothing at the click tells the target from its background
    height, width = int(frame.shape[0]), int(frame.shape[1])
    px, py = point
    best = 0.0
    best_raw = 0.0
    blocked_cross_boundary = 0.0
    blocked_cross_raw = 0.0
    for scale in sorted(scales, key=lambda s: abs(s - 1.0)):
        w = int(round(ref_gray.shape[1] * scale))
        h = int(round(ref_gray.shape[0] * scale))
        if min(w, h) < _MIN_PATCH_SIDE_PX:
            continue
        left, top = px - w // 2, py - h // 2
        visible = clamp_region((left, top, w, h), width, height)
        if visible is None or visible[2] * visible[3] * 2 < w * h:
            continue  # most of the target would be off screen at this scale
        x, y, vw, vh = visible
        scaled_gray = (
            ref_gray
            if (ref_gray.shape[1] == w and ref_gray.shape[0] == h)
            else imgops.resize_area(ref_gray, w, h)
        )
        template = scaled_gray[y - top : y - top + vh, x - left : x - left + vw]
        if float(template.std()) < _FLAT_STD:
            continue  # a flat reference matches nothing
        scaled_color = _resize_area_bgr(reference, w, h)
        template_color = scaled_color[y - top : y - top + vh, x - left : x - left + vw]
        slack_x = min(_PATCH_SLACK_PX, w // 4)
        slack_y = min(_PATCH_SLACK_PX, h // 4)
        x0, y0 = max(0, x - slack_x), max(0, y - slack_y)
        x1, y1 = min(width, x + vw + slack_x), min(height, y + vh + slack_y)
        window_bgr = frame[y0:y1, x0:x1]
        window = imgops.bgr_to_gray(window_bgr)
        scores = imgops.match_template_ccoeff_normed(window, template)

        # What is at the click, in the template's own coordinates.
        reach = max(_MIN_PATCH_SIDE_PX // 2, int(round(radius * scale)))
        parts = _parts_at_click(template, (px - x, py - y), (w, h), reach)
        if not parts:
            continue
        want = _detail(template)
        # Per-channel BGR local-gradient envelope: keeping channels separate
        # ensures banding in one channel (e.g. blue 235/155) cannot mask new
        # colored text in another channel (e.g. orange red=255). Empty/banded
        # interiors (zero _detail std in central half) use a tight halo (1 at
        # <=1.15x, 2 at >1.15x) so newly drawn 5x5 corner icons are caught at
        # every scale; references with existing interior text/icons widen their
        # halo at resampled scales to accommodate font hinting (e.g. No/OK 150%).
        inner_detail = want[vh // 4 : vh - vh // 4, vw // 4 : vw - vw // 4]
        empty_interior = (
            inner_detail.size > 0 and float(inner_detail.std()) < _DETAIL_STD / 2
        )
        if abs(scale - 1.0) <= 0.01:
            halo = 1
            base_thresh = 10.0
        elif empty_interior:
            halo = 1 if scale <= 1.15 else 2
            base_thresh = 30.0
        else:
            halo = max(2, int(round(3.0 * scale)))
            base_thresh = 30.0
        if template_color.ndim == 3:
            ref_envs = [
                _dilate_gray(_local_gradient(template_color[:, :, ch]), halo)
                for ch in range(template_color.shape[2])
            ]
        else:
            ref_envs = [_dilate_gray(_local_gradient(template_color), halo)]
        excess_threshs = [
            np.where(
                env < 45.0,
                np.maximum(base_thresh, 0.75 * env),
                2.0 * env,
            )
            for env in ref_envs
        ]
        if template_color.ndim == 3:
            # Blend grayscale template scores with BGR channel scores when not
            # inverted so isoluminant adjacent controls (e.g. blue '+' next to
            # red 'Delete') peak cleanly at the true seam alignment instead of
            # tying with a 1px-shifted cross-seam alignment.
            ch_scores = [
                imgops.match_template_ccoeff_normed(
                    window_bgr[:, :, ch], template_color[:, :, ch]
                )
                for ch in range(3)
                if float(template_color[:, :, ch].std()) >= _DETAIL_STD
            ]
            scores_pos = (
                np.minimum(scores, np.min(ch_scores, axis=0)) if ch_scores else scores
            )
        else:
            scores_pos = scores
        for sign in (1, -1) if allow_inverted else (1,):
            signed = scores_pos if sign == 1 else (-1 * scores)
            for flat in np.argsort(signed, axis=None)[: -_CORE_OFFSETS - 1 : -1]:
                oy, ox = divmod(int(flat), int(signed.shape[1]))
                raw_score = float(signed[oy, ox])
                if raw_score <= best:
                    break
                aligned_point = (px + (x0 + ox) - x, py + (y0 + oy) - y)
                crossed = _crosses_boundary(frame, (px, py), aligned_point, (vw, vh))
                if not crossed and blocked_cross_boundary > raw_score:
                    break
                score = raw_score
                cand_gray = window[oy : oy + vh, ox : ox + vw]
                candidate_detail = _detail(cand_gray)
                for cx, cy, cw, ch in parts:
                    if score <= best and not crossed:
                        break
                    got = candidate_detail[cy : cy + ch, cx : cx + cw]
                    if float(got.std()) < _DETAIL_STD / 2:
                        score = 0.0  # nothing is drawn there
                        break
                    shown = want[cy : cy + ch, cx : cx + cw]
                    score = min(score, sign * _ncc(shown, got))
                if crossed:
                    # Compare apples-to-apples: record both the part-verified
                    # score and (when the cross-boundary alignment genuinely
                    # matches all parts) its whole-crop raw score so a true
                    # target across a boundary blocks weaker shifted fallbacks.
                    blocked_cross_boundary = max(blocked_cross_boundary, score)
                    if score >= 0.45:
                        blocked_cross_raw = max(blocked_cross_raw, raw_score)
                    continue
                if score > best:
                    cand_color = (
                        window_bgr[oy : oy + vh, ox : ox + vw]
                        if template_color.ndim == 3
                        else cand_gray
                    )
                    if cand_color.ndim == 3:
                        flagged = np.zeros(cand_gray.shape, dtype=bool)
                        strong = np.zeros(cand_gray.shape, dtype=bool)
                        for ch_i, (env, thr) in enumerate(
                            zip(ref_envs, excess_threshs)
                        ):
                            ex_ch = _local_gradient(cand_color[:, :, ch_i]) - env
                            flagged |= ex_ch >= thr
                            if empty_interior:
                                strong |= (ex_ch >= 50.0) & (env < 45.0)
                    else:
                        ex_g = _local_gradient(cand_color) - ref_envs[0]
                        flagged = ex_g >= excess_threshs[0]
                        strong = (
                            (ex_g >= 50.0) & (ref_envs[0] < 45.0)
                            if empty_interior
                            else np.zeros(cand_gray.shape, dtype=bool)
                        )
                    if int(flagged.sum()) >= 4 or (
                        empty_interior and int(strong.sum()) >= 1
                    ):
                        score = (
                            0.0  # new text/icon appeared where reference was uniform
                        )
                if blocked_cross_boundary > score:
                    continue
                if sign == 1 or score >= _MIN_INVERTED:
                    if score > best:
                        best = score
                        best_raw = max(best_raw, raw_score)
                    elif score >= 0.45:
                        best_raw = max(best_raw, raw_score)
        if (
            best >= _CLEAR_MATCH
            and blocked_cross_boundary <= best
            and blocked_cross_raw <= best_raw
        ):
            break
    if blocked_cross_boundary > best or blocked_cross_raw > best_raw:
        return 0.0
    return best


@verdict_site("landing_zone.verify", classes="C1 C2 C3 C5")
def verify_landing_zone(
    live_png: bytes,
    proposed_point: tuple[int, int],
    reference_crop_png: Optional[bytes] = None,
    expected_text: Optional[str] = None,
    ocr_fn: Optional[Callable[[bytes], str]] = None,
    identity_region: Optional[tuple[int, int, int, int]] = None,
    reference_identity_png: Optional[bytes] = None,
    mode: LandingZoneWitnessMode = "enforce",
    crop_radius_px: int = 48,
    min_background_std: float = 4.0,
    min_edge_density: float = 0.005,
    min_patch_similarity: float = 0.45,
    min_identity_similarity: float = 0.85,
    scales: tuple[float, ...] = (0.75, 0.9, 1.0, 1.1, 1.25, 1.5),
    allow_inverted: bool = False,
) -> LandingZoneWitnessEvidence:
    """Look at ``proposed_point`` on ``live_png`` and say what is there.

    Args:
        live_png: The frame taken immediately before the click.
        proposed_point: The point about to be clicked, in frame pixels.
        reference_crop_png: The recorded target, centred on its click point.
        expected_text: The target's label.
        ocr_fn: Reads the text of a PNG crop. If it raises, no text was read.
        identity_region: Where the record's identity shows on the live frame.
            When given, it must match ``reference_identity_png``.
        reference_identity_png: That region on the frame that was checked.
        mode: Recorded on the evidence; the caller decides what to do with it.
        crop_radius_px: Half the side of the square looked at.
        min_background_std: Below this gray deviation, and below
            ``min_edge_density``, the square is empty background.
        min_edge_density: Share of edge pixels; see ``min_background_std``.
        min_patch_similarity: Lowest accepted score for the recorded crop.
        min_identity_similarity: Lowest accepted score for the identity region.
        scales: Display scales the recorded crop is tried at.
        allow_inverted: Also accept the crop with light and dark swapped (a
            dark theme), at a stricter score. Off by default.

    Returns:
        The evidence. A label, when there is one to check, decides alone: a
        good-looking crop never outvotes a wrong label or stands in for one
        that could not be read.
    """
    started = time.perf_counter()
    point = (int(proposed_point[0]), int(proposed_point[1]))
    crop_region: Optional[tuple[int, int, int, int]] = None
    observed: Optional[str] = None
    patch: Optional[float] = None
    std: Optional[float] = None
    density: Optional[float] = None
    identity: Optional[float] = None

    # What must hold, fixed from the inputs before looking at anything.
    has_label = is_label(expected_text)
    names = ["frame", "on_screen", "not_blank"]
    if identity_region is not None or reference_identity_png is not None:
        names.append("identity")
    names.append("label" if has_label else "patch")
    obligations = Obligations.fix(
        (Subject(surface="landing_zone", key=name) for name in names),
        source="landing_zone",
    )
    results: list[Result] = []

    def held(name: str, value: object) -> None:
        subject = Subject(surface="landing_zone", key=name)
        results.append(Result.held(subject, Observed(value)))

    def seen(
        name: str, reason: LandingZoneWitnessReason, value: object = None
    ) -> LandingZoneWitnessEvidence:
        """Settle with ``name`` as the last check made; the rest are missing."""
        subject = Subject(surface="landing_zone", key=name)
        if reason == "corroborated":
            held(name, value)
        elif reason in _NOT_CHECKED:
            results.append(Result.not_checked(subject, reason))
        else:
            results.append(Result.refuted(subject, Observed(value), reason))
        settled = settle(obligations, results)
        return LandingZoneWitnessEvidence(
            mode=mode,
            corroborated=settled.passes,
            reason=reason,
            proposed_point=point,
            crop_region=crop_region,
            expected_text=expected_text,
            observed_text=observed,
            patch_similarity=patch,
            background_std=std,
            edge_density=density,
            identity_similarity=identity,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            status=settled.label(precedence=(Status.REFUTED, Status.NOT_CHECKED)).value,
        )

    frame = _decode(live_png)
    if frame is None:
        return seen("frame", "invalid_frame")
    held("frame", True)
    height, width = int(frame.shape[0]), int(frame.shape[1])
    if not (0 <= point[0] < width and 0 <= point[1] < height):
        return seen("on_screen", "out_of_bounds", point)
    held("on_screen", point)

    if "identity" in names:
        if identity_region is None or reference_identity_png is None:
            return seen("identity", "identity_unavailable")
        recorded = _decode(reference_identity_png)
        if recorded is None:
            return seen("identity", "invalid_frame")
        where = usable_region(frame, identity_region)
        recorded_gray = imgops.bgr_to_gray(recorded)
        if where is None or float(recorded_gray.std()) < _FLAT_STD:
            return seen("identity", "identity_unavailable")
        identity = _identity_similarity(frame, where, recorded_gray)
        if not identity >= min_identity_similarity:
            return seen("identity", "identity_changed", identity)
        held("identity", identity)

    side = 2 * crop_radius_px
    crop_region = clamp_region(
        (point[0] - crop_radius_px, point[1] - crop_radius_px, side, side),
        width,
        height,
    )
    if crop_region is None:
        return seen("not_blank", "out_of_bounds", point)
    cx, cy, cw, ch = crop_region
    crop = frame[cy : cy + ch, cx : cx + cw]
    crop_gray = imgops.bgr_to_gray(crop)
    std = float(crop_gray.std())
    density = _edge_density(crop_gray)
    if std < min_background_std and density < min_edge_density:
        return seen("not_blank", "blank_landing_zone", std)
    held("not_blank", std)

    if has_label:
        crop_png = imgops.encode_png(crop)
        if ocr_fn is None or crop_png is None:
            return seen("label", "no_corroboration_signal")
        reader = ocr_fn
        read = observe(lambda: reader(crop_png))
        if not isinstance(read, Observed) or not isinstance(read.value, str):
            return seen("label", "evidence_unavailable")
        observed = read.value
        if not label_present(expected_text or "", observed):
            return seen("label", "label_mismatch", observed)
        return seen("label", "corroborated", observed)

    if reference_crop_png is not None:
        reference = _decode(reference_crop_png)
        if reference is None:
            return seen("patch", "invalid_frame")
        patch = _patch_similarity(frame, point, reference, scales, allow_inverted)
        if not patch >= min_patch_similarity:
            return seen("patch", "patch_mismatch", patch)
        return seen("patch", "corroborated", patch)

    return seen("patch", "no_corroboration_signal")
