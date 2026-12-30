"""Check the pixels under a proposed click, right before the click.

A visual locator (a grounding model, or any other proposer of coordinates) can
return a point that was right on another frame, zoom or layout. This module
looks at the live frame at that exact point and asks one narrow question: is
there evidence here for the intended target? It makes no model calls and never
asks the proposer to agree with itself.

It rejects by default. A point counts as corroborated only when a readable
label or a recorded crop was supplied and matched. The refusal reasons are in
:data:`LandingZoneWitnessReason`.

Limits, by design of the inputs:

- ``ocr_fn`` returns plain text, so this function cannot tell where in the crop
  a label sits. A caller that can locate text should return only the text at
  the point; ``Replayer`` does (``pixel_recheck.PointerChecks``).
- The crop comparison tells a target from background or a shifted layout. Two
  buttons of the same shape with different words score alike, so give the
  label whenever there is one.
- Whole-region identity similarity catches a swapped tab or record. It does
  not notice one changed digit in a wide banner; the identity gate does that.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Literal, Optional, get_args

import numpy as np

from openadapt_flow.vision import imgops

LandingZoneWitnessMode = Literal["off", "observe", "enforce"]
LandingZoneWitnessReason = Literal[
    "corroborated",
    "out_of_bounds",
    "blank_landing_zone",
    "identity_changed",
    "label_mismatch",
    "patch_mismatch",
    "no_corroboration_signal",
    "invalid_frame",
]

#: What each refusal reason means, for the message a person reads.
REASON_TEXT: dict[LandingZoneWitnessReason, str] = {
    "corroborated": "the target was found at the point",
    "out_of_bounds": "the point is outside the screen",
    "blank_landing_zone": "there is only empty background at the point",
    "identity_changed": "the record shown on screen changed since it was checked",
    "label_mismatch": "the expected label is not at the point",
    "patch_mismatch": "the point does not look like the recorded target",
    "no_corroboration_signal": "there is no label or recorded image to check against",
    "invalid_frame": "the screen image could not be read",
}

#: A pixel is on an edge when its gray level steps by at least this much.
_EDGE_STEP = 16.0
#: How far, in pixels, the recorded crop may sit from the proposed point. A
#: wider search would accept a click that lands beside the target.
_PATCH_SLACK_PX = 8
#: Smallest side of a scaled reference worth comparing.
_MIN_PATCH_SIDE_PX = 8
#: What an OCR engine raises when it can't read a crop. Anything else stops the
#: step as an ordinary error, still before the click.
_READ_ERRORS = (
    ArithmeticError,
    AttributeError,
    ImportError,
    LookupError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)
#: Regions with less gray deviation than this have no pattern to correlate.
_FLAT_STD = 0.5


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


def _decode(png: bytes) -> Optional[np.ndarray]:
    """The image, or None. OpenCV raises on empty bytes instead."""
    return imgops.decode_bgr(png) if png else None


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def label_present(expected: str, observed: str) -> bool:
    """Whether ``expected`` appears in ``observed`` as whole words, in order.

    Whole words, so "Save" is not found in "Unsaved". OCR often drops the space
    inside a label, so a line with the same letters and digits also counts.
    """
    want = _tokens(expected)
    if not want:
        return False
    seen = _tokens(observed)
    for start in range(len(seen) - len(want) + 1):
        if seen[start : start + len(want)] == want:
            return True
    joined = "".join(want)
    return joined in {"".join(_tokens(row)) for row in observed.splitlines()}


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


def _patch_similarity(
    frame: np.ndarray,
    point: tuple[int, int],
    reference: np.ndarray,
    scales: tuple[float, ...],
) -> float:
    """Best correlation of ``reference``, centred on ``point``, over ``scales``.

    The reference stays centred on the point, give or take a few pixels, so a
    target that is merely nearby does not match.
    """
    height, width = int(frame.shape[0]), int(frame.shape[1])
    px, py = point
    best = 0.0
    for scale in scales:
        w = int(round(reference.shape[1] * scale))
        h = int(round(reference.shape[0] * scale))
        if min(w, h) < _MIN_PATCH_SIDE_PX:
            continue
        left, top = px - w // 2, py - h // 2
        visible = clamp_region((left, top, w, h), width, height)
        if visible is None or visible[2] * visible[3] * 2 < w * h:
            continue  # most of the target would be off screen at this scale
        x, y, vw, vh = visible
        scaled = imgops.resize_area(reference, w, h)
        template = scaled[y - top : y - top + vh, x - left : x - left + vw]
        if float(template.std()) < _FLAT_STD:
            continue  # a flat reference matches nothing
        slack_x = min(_PATCH_SLACK_PX, w // 4)
        slack_y = min(_PATCH_SLACK_PX, h // 4)
        x0, y0 = max(0, x - slack_x), max(0, y - slack_y)
        x1, y1 = min(width, x + vw + slack_x), min(height, y + vh + slack_y)
        window = imgops.bgr_to_gray(frame[y0:y1, x0:x1])
        scores = imgops.match_template_ccoeff_normed(window, template)
        best = max(best, float(scores.max()))
    return best


def verify_landing_zone(
    live_png: bytes,
    proposed_point: tuple[int, int],
    *,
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
) -> LandingZoneWitnessEvidence:
    """Look at ``proposed_point`` on ``live_png`` and say what is there.

    Args:
        live_png: The frame taken immediately before the click.
        proposed_point: The point about to be clicked, in frame pixels.
        reference_crop_png: The recorded target, centred on its click point.
        expected_text: The target's label.
        ocr_fn: Reads the text of a PNG crop. If it raises, no text was read.
        identity_region: Where the record's identity shows on the live frame.
        reference_identity_png: That region on the frame that was checked.
            Compared only when ``identity_region`` is given too.
        mode: Recorded on the evidence; the caller decides what to do with it.
        crop_radius_px: Half the side of the square looked at.
        min_background_std: Below this gray deviation, and below
            ``min_edge_density``, the square is empty background.
        min_edge_density: Share of edge pixels; see ``min_background_std``.
        min_patch_similarity: Lowest accepted score for the recorded crop.
        min_identity_similarity: Lowest accepted score for the identity region.
        scales: Display scales the recorded crop is tried at.

    Returns:
        The evidence. A label, when there is one to check, decides alone: a
        good-looking crop never outvotes a wrong label.
    """
    started = time.perf_counter()
    point = (int(proposed_point[0]), int(proposed_point[1]))
    crop_region: Optional[tuple[int, int, int, int]] = None
    observed: Optional[str] = None
    patch: Optional[float] = None
    std: Optional[float] = None
    density: Optional[float] = None
    identity: Optional[float] = None

    def seen(reason: LandingZoneWitnessReason) -> LandingZoneWitnessEvidence:
        return LandingZoneWitnessEvidence(
            mode=mode,
            corroborated=reason == "corroborated",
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
        )

    frame = _decode(live_png)
    if frame is None:
        return seen("invalid_frame")
    height, width = int(frame.shape[0]), int(frame.shape[1])
    if not (0 <= point[0] < width and 0 <= point[1] < height):
        return seen("out_of_bounds")

    if identity_region is not None and reference_identity_png is not None:
        recorded = _decode(reference_identity_png)
        if recorded is None:
            return seen("invalid_frame")
        where = clamp_region(identity_region, width, height)
        identity = 0.0
        if where is not None:
            ix, iy, iw, ih = where
            identity = _ncc(
                imgops.bgr_to_gray(frame[iy : iy + ih, ix : ix + iw]),
                imgops.bgr_to_gray(recorded),
            )
        if identity < min_identity_similarity:
            return seen("identity_changed")

    side = 2 * crop_radius_px
    crop_region = clamp_region(
        (point[0] - crop_radius_px, point[1] - crop_radius_px, side, side),
        width,
        height,
    )
    if crop_region is None:
        return seen("out_of_bounds")
    cx, cy, cw, ch = crop_region
    crop = frame[cy : cy + ch, cx : cx + cw]
    crop_gray = imgops.bgr_to_gray(crop)
    std = float(crop_gray.std())
    density = _edge_density(crop_gray)
    if std < min_background_std and density < min_edge_density:
        return seen("blank_landing_zone")

    if ocr_fn is not None and expected_text and _tokens(expected_text):
        crop_png = imgops.encode_png(crop)
        try:
            observed = ocr_fn(crop_png) if crop_png is not None else None
        except _READ_ERRORS:  # text that can't be read isn't a match
            observed = None
        if not label_present(expected_text, observed or ""):
            return seen("label_mismatch")
        return seen("corroborated")

    if reference_crop_png is not None:
        reference = _decode(reference_crop_png)
        if reference is None:
            return seen("invalid_frame")
        patch = _patch_similarity(frame, point, imgops.bgr_to_gray(reference), scales)
        if patch < min_patch_similarity:
            return seen("patch_mismatch")
        return seen("corroborated")

    return seen("no_corroboration_signal")
