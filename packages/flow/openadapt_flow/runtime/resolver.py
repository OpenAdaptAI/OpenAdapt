"""Resolution ladder: locate a step's target on the live screen.

The ladder walks from the STRONGEST, most drift-tolerant evidence down to
progressively weaker (but more widely available) evidence. The full capability
hierarchy is API -> tool/MCP -> DOM/UIA -> geometry -> OCR -> template -> VLM
-> human; the API and tool/MCP rungs are future placeholders, so the rungs
implemented here are:

0. ``structural``       — DETERMINISTIC. Re-find the recorded target as a
   DOM/UIA *element* via ``backend.locate_structural`` (a stable selector /
   role+name / AutomationId the compiler captured) and act on its center. Tried
   FIRST, and only when the backend exposes the capability AND the anchor
   carries a structural locator. Pixel-only substrates (RDP/Citrix/canvas) and
   failed locates fall through to the visual rungs UNCHANGED.
1. ``template``         — template match inside ``anchor.region`` padded by
   ``anchor.search_pad`` (clamped to the viewport).
2. ``template_global``  — template match over the full frame.
3. ``ocr``              — uniquely established fuzzy text match on
   ``anchor.ocr_text`` in the anchor's padded local region, then globally only
   after a local miss. Repeated labels require independent retained locality
   or landmark evidence; candidate order is never used. When both miss, a
   font-tolerant match compares the label under OCR's glyph-confusion classes
   (``1``/``l``, ``0``/``O``, ``rn``/``m``), and only inside the padded local
   region, where it must be the single candidate.
   On a pixel surface with the local grounding model installed
   (:mod:`openadapt_flow.runtime.local_grounder`), the model runs here, under
   the ``grounder`` rung name: it lists every place that looks like the
   recorded crop at any scale or theme, and the resolver keeps one only when
   it is the sole look-alike or the retained landmarks single it out. Any
   other count is a typed refusal.
4. ``geometry``         — locate landmark text and offset by
   relation/distance to estimate the target point.
5. ``grounder``         — optional injected model-backed grounding.

Rungs 1-5 are the VISUAL FALLBACK floor: the runtime remains able to operate a
pure-pixel surface where no structure exists. Structural resolution is
ADDITIVE — it is preferred where present, never a replacement.

The ``vision`` argument is a namespace-like object (the real
``openadapt_flow.vision`` module or a test fake) exposing ``find_template``
and ``find_text``. The ``structural`` argument is an optional object exposing
``locate_structural`` (a Backend implementing
:class:`openadapt_flow.backend.StructuralActionBackend`).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import struct
import time
from typing import Any, Optional

from openadapt_flow.backend import StructuralResolutionRefused
from openadapt_flow.ir import (
    Anchor,
    Landmark,
    Point,
    Region,
    Resolution,
    Rung,
    StructuralHandle,
    StructuralLocator,
)
from openadapt_flow.vision.match import EXPECTED_SPOT_JITTER_PX, Match
from openadapt_flow.vision.ocr import (
    AmbiguousOcrMatchError,
    ContradictoryOcrEvidenceError,
    OcrResolutionRefused,
)

RUNG_ORDER: tuple[Rung, ...] = (
    "structural",
    "template",
    "template_global",
    "ocr",
    "geometry",
    "grounder",
)

_GEOMETRY_CONFIDENCE_SCALE = 0.9  # geometry is indirect evidence

# Minimum TM_CCOEFF_NORMED score for the template rungs. Deliberately
# stricter than vision.find_template's general-purpose default: an exact
# same-theme re-render scores >= 0.999 while a same-position button whose
# LABEL changed (rename drift) still scores ~0.95-0.97, and such a step must
# fall through to the ocr/geometry rungs (and be healed) rather than be
# treated as template-stable.
TEMPLATE_THRESHOLD = 0.985

# The OCR rung locates the anchor's own label. 0.8 (the vision default) is
# loose enough to accept a *different but similar* label — e.g. a form
# heading "New Encounter" for a button labeled "Save Encounter" (difflib
# ratio ≈ 0.81) — which clicks the wrong element and turns recoverable
# rename drift into a postcondition abort. 0.9 rejects near-miss labels
# (they fall through to the geometry rung) while true labels, which OCR
# reads near-verbatim, still match at ≈ 1.0.
OCR_MIN_RATIO = 0.9
EXACT_LANDMARK_MIN_OCR_CONFIDENCE = 0.5

# The global template rung must not accept a match that contradicts the
# anchor's landmarks by more than this many pixels. Repeated-widget UIs (an
# identical glyph or LABEL per card/row — e.g. an edit pencil per dashboard
# card, a "Delete" per list item) make a full-frame template match ambiguous:
# when mutable content near the true target changes, a look-alike elsewhere can
# outscore it. This applies to labeled and unlabeled anchors alike — a baked-in
# label is NOT discriminative when the same label repeats — so any global match
# whose position all located landmarks contradict falls through to ocr/geometry.
GLOBAL_LANDMARK_TOLERANCE_PX = 40


def _landmark_min_ratio(landmark: Landmark) -> float:
    """Use exact normalized OCR for compiler-qualified field labels."""

    return 1.0 if landmark.match_mode == "exact" else OCR_MIN_RATIO


def _find_landmark_text(
    vision: Any,
    screen_png: bytes,
    landmark: Landmark,
) -> Optional[Match]:
    """Locate a landmark with the compiler's exact-label confidence floor."""

    kwargs: dict[str, Any] = {
        "min_ratio": _landmark_min_ratio(landmark),
        "raise_on_ambiguity": True,
    }
    if landmark.match_mode == "exact":
        kwargs["min_ocr_confidence"] = EXACT_LANDMARK_MIN_OCR_CONFIDENCE
    return vision.find_text(screen_png, landmark.ocr_text, **kwargs)


def visual_resolution_evaluator_contract_sha256() -> str:
    """Return the stable contract digest for retained visual-resolution proof.

    Qualification re-runs the resolver over exact retained inputs.  This digest
    prevents evidence produced under a different rung order or threshold set
    from being accepted as if the current evaluator produced it.
    """

    from openadapt_flow.vision import polarity_match
    from openadapt_flow.vision.match import (
        AMBIGUITY_SUSPICION_SCORE,
        DEFAULT_TEMPLATE_SCALES,
        LOCALITY_MIN_PX,
        MAX_PEAKS,
    )

    payload = {
        "contract": "openadapt.visual-resolution-evaluator.v1",
        "rung_order": list(RUNG_ORDER),
        "template_threshold": TEMPLATE_THRESHOLD,
        "ocr_min_ratio": OCR_MIN_RATIO,
        "exact_landmark_min_ratio": 1.0,
        "exact_landmark_min_ocr_confidence": (EXACT_LANDMARK_MIN_OCR_CONFIDENCE),
        "geometry_confidence_scale": _GEOMETRY_CONFIDENCE_SCALE,
        "global_landmark_tolerance_px": GLOBAL_LANDMARK_TOLERANCE_PX,
        "template_locality_min_px": LOCALITY_MIN_PX,
        "template_max_peaks": MAX_PEAKS,
        "template_ambiguity_suspicion_score": AMBIGUITY_SUSPICION_SCORE,
        "template_scales": list(DEFAULT_TEMPLATE_SCALES),
        "ambiguity": "unique-or-independent-retained-evidence",
        "ocr_candidates": "full-frame-enumeration-then-local-region-filter",
        "identity_armed_template_landmark_binding": "corroborate-and-snap",
        "ocr_font_tolerant": "glyph-confusion-canonical-unique-in-local-region",
        "ocr_click_point": "row-locator-offset-scaled-by-text-width",
        "template_across_theme": {
            "applies_to": "unlabeled-anchor-after-grayscale-template-miss",
            "locality_min_px": LOCALITY_MIN_PX,
            "luminance_shift_min": polarity_match.LUMINANCE_SHIFT_MIN,
            "edge_magnitude_min": polarity_match.EDGE_MAGNITUDE_MIN,
            "edge_match_threshold": polarity_match.EDGE_MATCH_THRESHOLD,
            "edge_uniqueness_margin": polarity_match.EDGE_UNIQUENESS_MARGIN,
            "core_match_threshold": polarity_match.CORE_MATCH_THRESHOLD,
            "core_share": polarity_match.CORE_SHARE,
            "live_explained_min": polarity_match.LIVE_EXPLAINED_MIN,
        },
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def visual_resolution_anchor_contract_sha256(
    anchor: Anchor,
    *,
    template_sha256: str,
    allow_target_ocr: bool,
) -> str:
    """Bind one visual proof to the exact compiled resolver inputs."""

    payload = {
        "contract": "openadapt.visual-resolution-input.v1",
        "anchor": anchor.model_dump(mode="json"),
        "template_sha256": template_sha256,
        "allow_target_ocr": allow_target_ocr,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def visual_resolution_point_fingerprint(frame_sha256: str, point: Point) -> str:
    """Bind a pixel-only resolved point to one exact frame."""

    payload = (
        f"openadapt.visual-resolution-point.v1\0{frame_sha256}:{point[0]}:{point[1]}"
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def structural_resolution_fingerprint(
    locator: StructuralLocator,
    handle: StructuralHandle,
) -> str:
    """Bind a structural receipt to its compiled locator and full observation."""

    payload = {
        "contract": "openadapt.structural-resolution.v1",
        "locator": locator.model_dump(mode="json"),
        "handle": handle.model_dump(mode="json"),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def is_below_ocr(rung: Rung) -> bool:
    """Return True if ``rung`` is weaker evidence than the ``ocr`` rung.

    Used by the risk gate: irreversible steps must not act on a resolution
    from a rung below ``ocr`` (i.e. ``geometry`` or ``grounder``).

    Args:
        rung: The resolution rung to classify.

    Returns:
        True for ``geometry`` and ``grounder``, False otherwise.
    """
    return RUNG_ORDER.index(rung) > RUNG_ORDER.index("ocr")


def png_size(png: bytes) -> tuple[int, int]:
    """Read (width, height) from a PNG header without decoding the image.

    Args:
        png: PNG file bytes.

    Returns:
        (width, height) in pixels.

    Raises:
        ValueError: If the bytes are not a valid PNG.
    """
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", png[16:24])
    return int(width), int(height)


def pad_region(region: Region, pad: int, viewport: tuple[int, int]) -> Region:
    """Pad ``region`` by ``pad`` pixels on all sides, clamped to the viewport.

    Args:
        region: (x, y, w, h) region to pad.
        pad: Padding in pixels.
        viewport: (width, height) of the frame.

    Returns:
        The padded, clamped (x, y, w, h) region.
    """
    x, y, w, h = region
    vw, vh = viewport
    x0 = max(0, x - pad)
    y0 = max(0, y - pad)
    x1 = min(vw, x + w + pad)
    y1 = min(vh, y + h + pad)
    return (x0, y0, max(0, x1 - x0), max(0, y1 - y0))


def _clamp_region_of_size(
    center: Point, size: tuple[int, int], viewport: tuple[int, int]
) -> Region:
    """Build a region of ``size`` centered at ``center``, clamped in-bounds."""
    vw, vh = viewport
    w = min(size[0], vw)
    h = min(size[1], vh)
    x = min(max(0, center[0] - w // 2), max(0, vw - w))
    y = min(max(0, center[1] - h // 2), max(0, vh - h))
    return (x, y, w, h)


def _scaled_click_point(anchor: Anchor, matched: Region) -> Point:
    """Map the recorded click point into a matched region.

    Click point = matched region origin + (anchor.click_point - anchor.region
    origin) scaled by the matched/anchor region size ratio.
    """
    ax, ay, aw, ah = anchor.region
    mx, my, mw, mh = matched
    sx = mw / aw if aw else 1.0
    sy = mh / ah if ah else 1.0
    dx = anchor.click_point[0] - ax
    dy = anchor.click_point[1] - ay
    return (int(round(mx + dx * sx)), int(round(my + dy * sy)))


def _estimate_from_landmark(
    relation: str,
    landmark_point: Point,
    distance_px: int,
    dx_px: Optional[int] = None,
    dy_px: Optional[int] = None,
) -> Point:
    """Estimate the target point from one located landmark.

    When exact ``dx_px``/``dy_px`` offsets are available (compiler output),
    the target is ``landmark_point + (dx_px, dy_px)``. Otherwise ``relation``
    is interpreted as the landmark's position relative to the target: a
    landmark that is ``left_of`` the target implies the target sits
    ``distance_px`` to the landmark's right, and so on.
    """
    x, y = landmark_point
    if dx_px is not None and dy_px is not None:
        return (x + dx_px, y + dy_px)
    if relation == "left_of":
        return (x + distance_px, y)
    if relation == "right_of":
        return (x - distance_px, y)
    if relation == "above":
        return (x, y + distance_px)
    if relation == "below":
        return (x, y - distance_px)
    raise ValueError(f"unknown landmark relation: {relation!r}")


def _landmarks_contradict(
    anchor: Anchor,
    point: Point,
    screen_png: bytes,
    vision: Any,
) -> bool:
    """True when every locatable landmark places the target far from ``point``.

    Guards the global template rung (for labeled and unlabeled anchors alike):
    landmarks corroborate the match's POSITION independently of the template's
    appearance, which is what a repeated identical widget defeats. Landmarks
    that cannot be located (or carry no exact offsets) abstain; with no located
    landmark the match is accepted unchallenged.

    Args:
        anchor: The anchor whose landmarks corroborate or contradict.
        point: Candidate click point from the global template match.
        screen_png: The live frame.
        vision: Namespace exposing ``find_text``.

    Returns:
        True when at least one landmark was located and ALL located
        landmarks put the target more than GLOBAL_LANDMARK_TOLERANCE_PX
        away from ``point``.
    """
    estimates: list[Point] = []
    for landmark in anchor.landmarks:
        if landmark.dx_px is None or landmark.dy_px is None:
            continue
        try:
            match = _find_landmark_text(vision, screen_png, landmark)
        except AmbiguousOcrMatchError:
            # A repeated/generic landmark cannot corroborate or contradict a
            # candidate.  It abstains while any independent unique landmark
            # remains available.  Treating one ambiguous landmark as a veto
            # makes the outcome depend on irrelevant repeated labels and
            # over-halts otherwise uniquely established targets.
            continue
        if match is None:
            continue
        estimates.append(
            (
                int(match.point[0]) + landmark.dx_px,
                int(match.point[1]) + landmark.dy_px,
            )
        )
    if not estimates:
        return False
    if _estimates_conflict(estimates):
        # Conflicting fixed-offset context cannot safely corroborate a global
        # template candidate, but it also cannot prove that a uniquely
        # observed target label is wrong after legitimate layout reflow.
        # Reject this template rung and let target OCR attempt an independent
        # uniqueness proof. If OCR cannot do so, the geometry rung below keeps
        # the same disagreement as a typed terminal refusal.
        return True
    return all(
        math.hypot(ex - point[0], ey - point[1]) > GLOBAL_LANDMARK_TOLERANCE_PX
        for ex, ey in estimates
    )


def _estimates_conflict(estimates: list[Point]) -> bool:
    """Whether retained unique landmarks disagree beyond the target tolerance."""
    return any(
        math.hypot(ax - bx, ay - by) > GLOBAL_LANDMARK_TOLERANCE_PX
        for index, (ax, ay) in enumerate(estimates)
        for bx, by in estimates[index + 1 :]
    )


def _point_in_region(point: Point, region: Region) -> bool:
    """Whether ``point`` lies inside ``region`` (inclusive at the far edge)."""
    x, y, width, height = region
    return x <= point[0] <= x + width and y <= point[1] <= y + height


def _select_ocr_candidate(
    anchor: Anchor,
    candidates: list[Any],
    screen_png: bytes,
    vision: Any,
) -> Any:
    """Select one OCR target only when independent retained evidence does so.

    A sole qualifying OCR line is already unique textual evidence. Repeated
    labels require either exactly one candidate in the recorded target region
    or unique support from retained landmark relations. If those independent
    sources select different observed candidates, resolution terminates as a
    contradiction. Candidate enumeration order and fuzzy-score arg-max are
    intentionally never used.
    """
    if len(candidates) == 1:
        return candidates[0]

    locality = [
        candidate
        for candidate in candidates
        if _point_in_region(
            (int(candidate.point[0]), int(candidate.point[1])),
            anchor.region,
        )
    ]
    locality_choice = locality[0] if len(locality) == 1 else None

    supported_indices: set[int] = set()
    for landmark in anchor.landmarks:
        if landmark.dx_px is None or landmark.dy_px is None:
            continue
        try:
            match = _find_landmark_text(vision, screen_png, landmark)
        except AmbiguousOcrMatchError:
            # A repeated context label supplies no unique relation.
            continue
        if match is None:
            continue
        estimate = (
            int(match.point[0]) + landmark.dx_px,
            int(match.point[1]) + landmark.dy_px,
        )
        near = [
            index
            for index, candidate in enumerate(candidates)
            if math.hypot(
                int(candidate.point[0]) - estimate[0],
                int(candidate.point[1]) - estimate[1],
            )
            <= GLOBAL_LANDMARK_TOLERANCE_PX
        ]
        if len(near) == 1:
            supported_indices.add(near[0])

    if len(supported_indices) > 1:
        raise ContradictoryOcrEvidenceError(
            "independent OCR landmark relations select different target candidates"
        )
    landmark_choice = (
        candidates[next(iter(supported_indices))] if supported_indices else None
    )

    if locality_choice is not None and landmark_choice is not None:
        if locality_choice is not landmark_choice:
            raise ContradictoryOcrEvidenceError(
                "recorded target region and OCR landmark relations select "
                "different candidates"
            )
        return locality_choice
    if locality_choice is not None:
        return locality_choice
    if landmark_choice is not None:
        return landmark_choice

    raise AmbiguousOcrMatchError(
        f"{len(candidates)} OCR target candidates remain after retained-evidence "
        "disambiguation"
    )


def _ocr_click_point(
    anchor: Anchor,
    match: Any,
    *,
    layout_scale: Optional[float] = None,
) -> Point:
    """Where to act after OCR found the anchor's text.

    Usually the text is the control's own label and the click lands on it.
    A marked-row anchor is different: the compiler keeps a unique line of the
    row (the record key) as the locator and records the click elsewhere in
    the row, outside the locator's region (an edit icon at the row's end).
    The template rungs apply that offset; OCR must too, or it clicks the key
    text instead of the control. When a screen-level affine ``layout_scale``
    is known (from unique screen landmarks), scale the offset by that layout
    scale rather than a single word's text width (a larger font widens words
    inside a fixed-width table without scaling the table columns). Otherwise
    fall back to the matched text's width ratio.
    """
    point = (int(match.point[0]), int(match.point[1]))
    if _point_in_region(anchor.click_point, anchor.region):
        return point
    ax, ay, aw, ah = anchor.region
    region = tuple(getattr(match, "region", ()) or ())
    if layout_scale is not None and 0.5 <= layout_scale <= 2.5:
        scale = float(layout_scale)
    else:
        scale = 1.0
        if len(region) == 4 and aw > _LOCATOR_PAD * 2:
            scale = float(region[2]) / float(aw - _LOCATOR_PAD * 2)
            scale = min(max(scale, 0.5), 2.5)
    dx = anchor.click_point[0] - (ax + aw / 2.0)
    dy = anchor.click_point[1] - (ay + ah / 2.0)
    return (int(round(point[0] + dx * scale)), int(round(point[1] + dy * scale)))


# The compiler pads a marked-row locator's OCR box by this much on each side.
_LOCATOR_PAD = 4


def _font_tolerant_ocr_match(
    anchor: Anchor,
    screen_png: bytes,
    vision: Any,
    viewport: tuple[int, int],
) -> Optional[Match]:
    """The one OCR line in the local region that reads ``anchor.ocr_text``
    under the glyph-confusion classes, or None.

    Raises:
        AmbiguousOcrMatchError: More than one local line qualifies.
    """
    ocr = getattr(vision, "ocr", None)
    if ocr is None or not anchor.ocr_text:
        return None
    from openadapt_flow.runtime.identity import ocr_canonical
    from openadapt_flow.vision.ocr import normalize_text

    target = ocr_canonical(normalize_text(anchor.ocr_text))
    if not target:
        return None
    local = pad_region(anchor.region, anchor.search_pad, viewport)
    hits: list[tuple[float, Any]] = []
    for line in ocr(screen_png):
        x, y, w, h = line.region
        if not _point_in_region((x + w // 2, y + h // 2), local):
            continue
        ratio = difflib.SequenceMatcher(
            None, ocr_canonical(normalize_text(line.text)), target
        ).ratio()
        if ratio >= OCR_MIN_RATIO:
            hits.append((ratio, line))
    if not hits:
        return None
    if len(hits) > 1:
        raise AmbiguousOcrMatchError(
            f"{len(hits)} local OCR lines match the target under glyph confusion"
        )
    ratio, line = hits[0]
    x, y, w, h = line.region
    return Match(point=(x + w // 2, y + h // 2), region=line.region, confidence=ratio)


def _select_geometry_estimates(
    anchor: Anchor,
    estimates: list[Point],
    confidences: list[float],
) -> tuple[Point, float]:
    """Resolve landmark estimates without averaging incompatible coordinates.

    Coherent estimates may be averaged. When layout drift leaves a stale
    landmark far away, exactly one estimate inside the recorded target region
    is independently supported by retained locality and can win. With three or
    more estimates, a unique largest pairwise-coherent cluster can win. If that
    cluster conflicts with an in-region estimate, neither silently outranks the
    other: the independent disagreement remains a typed terminal refusal.
    """
    selected = list(range(len(estimates)))
    if _estimates_conflict(estimates):
        in_region = [
            index
            for index, estimate in enumerate(estimates)
            if _point_in_region(estimate, anchor.region)
        ]
        clusters: set[frozenset[int]] = set()
        for index, estimate in enumerate(estimates):
            cluster = frozenset(
                other
                for other, candidate in enumerate(estimates)
                if math.hypot(
                    estimate[0] - candidate[0],
                    estimate[1] - candidate[1],
                )
                <= GLOBAL_LANDMARK_TOLERANCE_PX
            )
            points = [estimates[item] for item in cluster]
            if len(cluster) >= 2 and not _estimates_conflict(points):
                clusters.add(cluster)
        largest: list[frozenset[int]] = []
        if clusters:
            largest_size = max(len(cluster) for cluster in clusters)
            largest = [cluster for cluster in clusters if len(cluster) == largest_size]

        if len(largest) == 1:
            cluster = largest[0]
            if any(index not in cluster for index in in_region):
                raise ContradictoryOcrEvidenceError(
                    "recorded target region and coherent OCR landmark cluster disagree"
                )
            selected = sorted(cluster)
        elif len(largest) > 1:
            locality_clusters = [
                cluster
                for cluster in largest
                if in_region and all(index in cluster for index in in_region)
            ]
            if len(locality_clusters) == 1:
                selected = sorted(locality_clusters[0])
            else:
                raise ContradictoryOcrEvidenceError(
                    "OCR landmark estimates form tied target clusters"
                )
        elif len(in_region) == 1:
            selected = in_region
        elif in_region and not _estimates_conflict(
            [estimates[index] for index in in_region]
        ):
            selected = in_region
        else:
            raise ContradictoryOcrEvidenceError(
                "unique OCR landmark estimates disagree beyond tolerance"
            )

    px = int(round(sum(estimates[index][0] for index in selected) / len(selected)))
    py = int(round(sum(estimates[index][1] for index in selected) / len(selected)))
    confidence = sum(confidences[index] for index in selected) / len(selected)
    return (px, py), confidence


def _landmark_target_evidence(
    anchor: Anchor,
    screen_png: bytes,
    vision: Any,
    *,
    layout_scale: float = 1.0,
) -> tuple[Optional[tuple[Point, float]], bool]:
    """Return the target point established by retained landmark relations.

    A template for an empty field can match at several horizontal offsets
    inside the same control.  Moving an independently marked identity region
    by that arbitrary template offset creates a false identity mismatch.  For
    an identity-armed target, use unique retained labels to corroborate the
    template and to recover the exact demonstrated action point.  Ambiguous
    labels remain a typed refusal signal; absence remains an abstention.
    """

    estimates: list[Point] = []
    confidences: list[float] = []
    ambiguous = False
    for landmark in anchor.landmarks:
        try:
            match = _find_landmark_text(vision, screen_png, landmark)
        except AmbiguousOcrMatchError:
            ambiguous = True
            continue
        if match is None:
            continue
        dx_px = (
            int(round(landmark.dx_px * layout_scale))
            if landmark.dx_px is not None
            else None
        )
        dy_px = (
            int(round(landmark.dy_px * layout_scale))
            if landmark.dy_px is not None
            else None
        )
        estimates.append(
            _estimate_from_landmark(
                landmark.relation,
                (int(match.point[0]), int(match.point[1])),
                int(round(landmark.distance_px * layout_scale)),
                dx_px,
                dy_px,
            )
        )
        confidences.append(float(match.confidence))
    if not estimates:
        return None, ambiguous
    return _select_geometry_estimates(anchor, estimates, confidences), ambiguous


class LookAlikeTargetsRefused(OcrResolutionRefused):
    """The grounding model saw several look-alikes of the target and the
    retained landmarks did not single one out. A halt, never a pick."""


_LATIN_ALNUM = re.compile(r"[A-Za-z0-9]")


def _is_text_label(text: Optional[str]) -> bool:
    """Whether the recorded OCR text reads like a label rather than OCR's
    rendering of an icon glyph (``"日 日"`` for two floppy-disk icons)."""
    return bool(text) and len(_LATIN_ALNUM.findall(text or "")) >= 2


def _overlap(a: Region, b: Region) -> float:
    """Intersection area over the smaller box's area."""
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    smaller = min(a[2] * a[3], b[2] * b[3])
    return (ix * iy) / smaller if smaller > 0 else 0.0


#: Look-alikes that overlap each other by more than this share the same
#: pixels: the crop is self-similar (a stretch of blank input box) and
#: cannot be located by its look.
_SELF_SIMILAR_OVERLAP = 0.25
#: A landmark supports a candidate when it puts the click within this share
#: of the candidate's short side (8 px at least).
_LANDMARK_TOLERANCE_SHARE = 0.3


def _model_grounded(
    anchor: Anchor,
    screen_png: bytes,
    vision: Any,
    locate_anchor: Any,
    template_png: bytes,
) -> Optional[tuple[Point, Region, float]]:
    """Resolve a pixel target with the local grounding model, or refuse.

    The model returns every look-alike of the recorded crop. The rung
    abstains (returns None, and the ladder goes on as without it) when:

    - the target has a text label: the OCR rungs above already looked for it
      and missed, so a model candidate could not be corroborated;
    - nothing looks like the crop;
    - the look-alikes overlap each other: the crop is self-similar (most of
      it is blank input box) and its look cannot say where it is.

    Otherwise each landmark the compiler kept is located by OCR and predicts
    the click, with its recorded offset scaled by the candidate's size. A
    landmark supports a candidate when the prediction is within 30% of the
    candidate's short side.

    - One look-alike: kept unless a located landmark disagrees with it
      (:class:`ContradictoryOcrEvidenceError`).
    - Several: kept only when exactly one is supported by every located
      landmark (at least one located); else :class:`LookAlikeTargetsRefused`.

    Returns ``(click_point, matched_region, score)`` or None (abstain).
    """
    if _is_text_label(anchor.ocr_text):
        return None
    candidates = list(locate_anchor(screen_png, template_png))
    if not candidates:
        return None
    for index, first in enumerate(candidates):
        for second in candidates[index + 1 :]:
            if (
                _overlap(tuple(first.region), tuple(second.region))
                > _SELF_SIMILAR_OVERLAP
            ):
                return None

    located: list[tuple[Point, Landmark]] = []
    for landmark in anchor.landmarks:
        if landmark.dx_px is None or landmark.dy_px is None:
            continue
        try:
            match = _find_landmark_text(vision, screen_png, landmark)
        except AmbiguousOcrMatchError:
            continue
        if match is not None:
            located.append(((int(match.point[0]), int(match.point[1])), landmark))

    def click(candidate: Any) -> Point:
        return _scaled_click_point(anchor, tuple(candidate.region))

    def supported_by(candidate: Any, landmark_point: Point, landmark: Landmark) -> bool:
        assert landmark.dx_px is not None and landmark.dy_px is not None
        scale = float(candidate.scale)
        cx, cy = click(candidate)
        ex = landmark_point[0] + landmark.dx_px * scale
        ey = landmark_point[1] + landmark.dy_px * scale
        _x, _y, width, height = candidate.region
        tolerance = max(8.0, _LANDMARK_TOLERANCE_SHARE * min(width, height))
        return math.hypot(ex - cx, ey - cy) <= tolerance

    if len(candidates) == 1:
        only = candidates[0]
        if not all(supported_by(only, point, landmark) for point, landmark in located):
            raise ContradictoryOcrEvidenceError(
                "a located landmark places the model-grounded target elsewhere"
            )
        return click(only), tuple(only.region), float(only.score)

    supported = (
        [
            candidate
            for candidate in candidates
            if all(
                supported_by(candidate, point, landmark) for point, landmark in located
            )
        ]
        if located
        else []
    )
    if len(supported) == 1:
        chosen = supported[0]
        return click(chosen), tuple(chosen.region), float(chosen.score)
    raise LookAlikeTargetsRefused(
        f"the grounding model found {len(candidates)} look-alikes of the target "
        f"and retained landmarks single out {len(supported)}"
    )


def _identity_row_point(
    anchor: Anchor,
    screen_png: bytes,
    vision: Any,
    *,
    template_png: Optional[bytes] = None,
    viewport: Optional[tuple[int, int]] = None,
) -> Optional[tuple[Point, Region]]:
    """Corroborate a unique identity row with independent target evidence.

    A list that gained, lost or reordered rows moves the recorded record to
    another row, and a different record can take its place (a search that
    now also finds a patient with the same first name, sorted above). The
    target's position then proves nothing, and its own label may repeat in
    every row. What still names it is the identity band recorded beside it
    (``identifier_region``, e.g. the last name and date of birth).

    Every OCR line that overlaps the band's columns is grouped into rows by
    vertical position, and each row's text is checked against the recorded
    identity template. The click moves vertically with the band only when
    exactly one row verifies; any other count is no proposal. The point is
    only a proposal, and requires a fresh target-template match in that row's
    projected crop. Missing/occluded target evidence never borrows identity
    as proof of target presence. The unchanged identity check reads the band
    at the new point and admits or refuses the click, and the rung is ranked
    with geometry, below OCR, so an irreversible step still refuses it.
    """

    template = anchor.identity_template
    band = anchor.identifier_region
    if template is None or band is None or template_png is None:
        return None
    from openadapt_flow.runtime.identity_template import verify_template_identity

    bx, by, bw, bh = band
    try:
        lines = list(vision.ocr(screen_png) or [])
    except Exception:  # noqa: BLE001 - unreadable frame: no proposal
        return None
    columns = []
    for line in lines:
        lx, ly, lw, lh = (int(v) for v in line.region)
        if lx < bx + bw and bx < lx + lw and str(line.text).strip():
            columns.append((ly + lh / 2.0, lx, str(line.text)))
    columns.sort()
    rows: list[list[tuple[float, int, str]]] = []
    for entry in columns:
        if rows and abs(entry[0] - rows[-1][0][0]) <= max(4.0, bh / 2.0):
            rows[-1].append(entry)
        else:
            rows.append([entry])
    verified: list[float] = []
    for row in rows:
        text = " ".join(t for _cy, _x, t in sorted(row, key=lambda e: e[1]))
        try:
            check = verify_template_identity(template, text)
        except Exception:  # noqa: BLE001 - an unverifiable row is not a match
            continue
        if check.status == "verified":
            verified.append(sum(e[0] for e in row) / len(row))
    if len(verified) != 1:
        return None
    dy = int(round(verified[0] - (by + bh / 2.0)))
    point = (int(anchor.click_point[0]), int(anchor.click_point[1]) + dy)
    region = (
        anchor.region[0],
        anchor.region[1] + dy,
        anchor.region[2],
        anchor.region[3],
    )
    # Identity locates a candidate row; it does not prove that its action
    # target survived. Reuse the existing matcher, threshold and expected-spot
    # jitter only within this row's projected target crop, on the SAME frame.
    try:
        frame_size = viewport if viewport is not None else png_size(screen_png)
        scope = pad_region(region, EXPECTED_SPOT_JITTER_PX, frame_size)
        match = vision.find_template(
            screen_png,
            template_png,
            search_region=scope,
            threshold=TEMPLATE_THRESHOLD,
            prefer_near=(region[0], region[1]),
        )
        if (
            match is None
            or not math.isfinite(match.confidence)
            or match.confidence < TEMPLATE_THRESHOLD
        ):
            return None
        mx, my, mw, mh = match.region
        matched_region = (mx, my, mw, mh)
        sx, sy, sw, sh = scope
        if (
            mw <= 0
            or mh <= 0
            or not (sx <= mx and sy <= my and mx + mw <= sx + sw and my + mh <= sy + sh)
        ):
            return None
        point = _scaled_click_point(anchor, matched_region)
        if not _point_in_region(point, matched_region) or not _point_in_region(
            match.point, matched_region
        ):
            return None
    except Exception:  # noqa: BLE001 - unknown/ambiguous target evidence: no proposal
        return None
    return point, matched_region


def resolve(
    anchor: Anchor,
    screen_png: bytes,
    vision: Any,
    grounder: Optional[Any] = None,
    intent: str = "",
    *,
    template_png: Optional[bytes] = None,
    viewport: Optional[tuple[int, int]] = None,
    structural: Optional[Any] = None,
    allow_target_ocr: bool = True,
    step_id: Optional[str] = None,
    layout_scale: Optional[float] = None,
) -> Optional[tuple[Resolution, Region]]:
    """Walk the resolution ladder for ``anchor`` against a live frame.

    Args:
        anchor: The step's anchor (structural locator, template path/region,
            ocr text, landmarks).
        screen_png: Current frame as PNG bytes.
        vision: Namespace-like object exposing ``find_template(screen, tmpl,
            *, search_region=None)`` and ``find_text(screen, text)``, each
            returning a Match-like object (``point``/``region``/
            ``confidence``) or None.
        grounder: Optional Grounder; its ``locate`` rung runs last.
        intent: Human-readable step intent, forwarded to the grounder.
        template_png: The anchor's template crop bytes, if available. When
            None the two template rungs are skipped.
        viewport: (width, height) of the frame; parsed from ``screen_png``'s
            PNG header when omitted.
        structural: Optional backend exposing ``locate_structural(locator)``
            (:class:`openadapt_flow.backend.StructuralActionBackend`). When
            provided AND ``anchor.structural`` is set, the DETERMINISTIC
            structural rung runs FIRST; a successful locate short-circuits the
            visual rungs. None (pixel-only substrate) or a failed locate falls
            through to the visual ladder unchanged.
        allow_target_ocr: Whether the target's own OCR text can resolve this
            observation. A focused option control can render the current value
            both in the field and in its open menu. Its post-focus observation
            sets this false and requires a template or independent landmarks
            instead of treating that expected duplicate as a target ambiguity.

    Returns:
        ``(resolution, matched_region)`` on success, where ``matched_region``
        is the screen region the evidence matched (used for healing), or None
        when every rung fails. ``resolution.elapsed_ms`` is the total time
        spent across all rungs attempted.

    Raises:
        OcrResolutionRefused: When OCR target/context evidence is ambiguous or
            contradictory. This is deliberately distinct from absence so the
            runtime halts without retrying or downgrading to weaker evidence.
    """
    t0 = time.monotonic()
    if viewport is None:
        viewport = png_size(screen_png)
    full_frame_region: Region = (0, 0, int(viewport[0]), int(viewport[1]))

    def elapsed_ms() -> float:
        return (time.monotonic() - t0) * 1000.0

    landmark_evidence_loaded = False
    landmark_evidence: Optional[tuple[Point, float]] = None
    ambiguous_landmark = False

    effective_scale = (
        float(layout_scale)
        if layout_scale is not None and 0.5 <= layout_scale <= 2.5
        else 1.0
    )

    def identity_landmark_evidence() -> Optional[tuple[Point, float]]:
        """Load landmark evidence once for this exact observed frame."""

        nonlocal landmark_evidence_loaded, landmark_evidence, ambiguous_landmark
        if not landmark_evidence_loaded:
            landmark_evidence, ambiguous_landmark = _landmark_target_evidence(
                anchor, screen_png, vision, layout_scale=effective_scale
            )
            landmark_evidence_loaded = True
        return landmark_evidence

    def identity_bound_template_point(
        candidate: Point, candidate_region: Region
    ) -> Optional[Point]:
        """Corroborate and stabilize an identity-armed template candidate."""

        if anchor.identifier_region is None or not anchor.landmarks:
            return candidate
        try:
            evidence = identity_landmark_evidence()
        except ContradictoryOcrEvidenceError:
            # When one landmark moved (e.g. a reordered worklist row) while a
            # high-confidence template matched in place, let the template
            # candidate stand only if it sits near the expected scaled point.
            if math.hypot(
                candidate[0] - anchor.click_point[0] * effective_scale,
                candidate[1] - anchor.click_point[1] * effective_scale,
            ) <= GLOBAL_LANDMARK_TOLERANCE_PX * max(1.0, effective_scale):
                return candidate
            raise
        if evidence is None:
            if ambiguous_landmark:
                # An exact local template at the demonstrated action point
                # does not translate the separate identifier region. A
                # repeated nearby label is therefore irrelevant to that
                # unchanged binding. Once the template point moves, however,
                # those ambiguous relations are the only evidence that could
                # justify moving the identity window, so refuse.
                if candidate == anchor.click_point:
                    return candidate
                raise AmbiguousOcrMatchError(
                    "OCR landmark evidence did not uniquely establish an "
                    "identity-armed template target"
                )
            return candidate
        landmark_point, _confidence = evidence
        if math.hypot(
            landmark_point[0] - candidate[0],
            landmark_point[1] - candidate[1],
        ) > GLOBAL_LANDMARK_TOLERANCE_PX * max(1.0, effective_scale):
            return None
        if not _point_in_region(landmark_point, candidate_region):
            return None
        return landmark_point

    # Rung 0: structural (DOM / UIA) — the strongest, deterministic evidence.
    # Tried FIRST, and only when a structural-capable backend is injected AND
    # the anchor carries a recorded structural locator. On a pixel-only
    # substrate (RDP/Citrix/canvas), a backend without the capability, or a
    # failed/ambiguous locate, ``locate_structural`` yields None and we fall
    # through to the visual ladder UNCHANGED. The resolved point flows through
    # the SAME click path as any visual rung, so the identity and risk gates
    # still fire on it; structural sits ABOVE ``ocr`` in RUNG_ORDER, so an
    # irreversible step MAY act on it (it is the strongest evidence, not the
    # weakest). Future API and tool/MCP rungs sit above this one.
    if structural is not None and anchor.structural is not None:
        locate = getattr(structural, "locate_structural", None)
        if locate is not None:
            try:
                handle = locate(anchor.structural)
            except StructuralResolutionRefused:
                # Ambiguity is a safety refusal, not a miss. Falling through
                # to pixels could choose one of the same indistinguishable
                # candidates and silently defeat the uniqueness contract. A
                # unique candidate that is covered or off-viewport
                # (StructuralElementNotActionable, a subclass) must not fall
                # through either: a pixel click would land on the cover.
                raise
            except Exception:
                handle = None
            if handle is not None:
                point = (int(handle.point[0]), int(handle.point[1]))
                region = _clamp_region_of_size(
                    point, (anchor.region[2], anchor.region[3]), viewport
                )
                resolution = Resolution(
                    rung="structural",
                    point=point,
                    confidence=float(getattr(handle, "confidence", 1.0)),
                    elapsed_ms=elapsed_ms(),
                    structural_handle=handle,
                    resolution_evidence_regions=(region,),
                )
                return resolution, region

    # Rung 1: template within the padded local search region.
    if template_png is not None:
        search_region = pad_region(anchor.region, anchor.search_pad, viewport)
        match = vision.find_template(
            screen_png,
            template_png,
            search_region=search_region,
            threshold=TEMPLATE_THRESHOLD,
            prefer_near=(anchor.region[0], anchor.region[1]),
        )
        if match is None and abs(effective_scale - 1.0) > 0.03:
            ax, ay, aw, ah = anchor.region
            scaled_region = (
                int(round(ax * effective_scale)),
                int(round(ay * effective_scale)),
                max(1, int(round(aw * effective_scale))),
                max(1, int(round(ah * effective_scale))),
            )
            scaled_search = pad_region(
                scaled_region,
                int(round(anchor.search_pad * effective_scale)),
                viewport,
            )
            try:
                scale_band = tuple(
                    round(effective_scale * f, 4)
                    for f in (0.99, 0.995, 1.0, 1.005, 1.01)
                )
                match = vision.find_template(
                    screen_png,
                    template_png,
                    search_region=scaled_search,
                    scales=scale_band,
                    threshold=TEMPLATE_THRESHOLD,
                    prefer_near=(scaled_region[0], scaled_region[1]),
                )
                if match is not None:
                    search_region = scaled_search
            except TypeError:
                match = None
        if match is not None:
            bound_point = identity_bound_template_point(
                _scaled_click_point(anchor, tuple(match.region)),
                tuple(match.region),
            )
            if bound_point is None:
                match = None
        if match is not None:
            assert bound_point is not None
            resolution = Resolution(
                rung="template",
                point=bound_point,
                confidence=float(match.confidence),
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(
                    full_frame_region
                    if anchor.identifier_region is not None and anchor.landmarks
                    else search_region,
                ),
            )
            return resolution, tuple(match.region)

        # Rung 2: template over the full frame. The match must not contradict
        # the anchor's LOCATABLE landmarks, whether or not the anchor is
        # labeled: repeated-widget UIs (an identical glyph/label per row or
        # card) make a full-frame match ambiguous, and an identical LABELED
        # look-alike elsewhere can outscore the true target when mutable content
        # near it changed. A labeled anchor was previously EXEMT from this check
        # on the theory that its template's baked-in label is discriminative --
        # but that assumption fails precisely on repeated labeled widgets, so a
        # global match whose position is contradicted by located landmarks (all
        # placing the target > GLOBAL_LANDMARK_TOLERANCE_PX away) now falls
        # through to the ocr/geometry rungs for ALL anchors. Anchors with no
        # locatable landmark are unaffected (``_landmarks_contradict`` abstains).
        match = vision.find_template(
            screen_png,
            template_png,
            threshold=TEMPLATE_THRESHOLD,
            prefer_near=(anchor.region[0], anchor.region[1]),
        )
        if match is not None:
            bound_point = identity_bound_template_point(
                _scaled_click_point(anchor, tuple(match.region)),
                tuple(match.region),
            )
            if bound_point is None:
                match = None
        if match is not None:
            assert bound_point is not None
            point = bound_point
            contradicted = _landmarks_contradict(anchor, point, screen_png, vision)
            if not contradicted:
                resolution = Resolution(
                    rung="template_global",
                    point=point,
                    confidence=float(match.confidence),
                    elapsed_ms=elapsed_ms(),
                    resolution_evidence_regions=(full_frame_region,),
                )
                return resolution, tuple(match.region)

        # Rung 2b: the same crop on a screen drawn in another theme (recorded
        # light, replayed dark, or the reverse), matched by edge orientation
        # with the sign removed. Unlabeled anchors only: a labeled target is
        # left to OCR, which reads text in either theme, and a renamed label
        # must still fall through to be healed. The matcher refuses unless
        # the crop is the one strong match on the whole frame, sits where it
        # was recorded, and the control under the click point matches too.
        # Like rung 1 it is a match in place, so it takes rung 1's name and
        # its identity binding.
        across_theme = getattr(vision, "find_template_across_theme", None)
        if across_theme is not None and not _is_text_label(anchor.ocr_text):
            ax, ay, aw, ah = anchor.region
            expected_region = (
                int(round(ax * effective_scale)),
                int(round(ay * effective_scale)),
                max(1, int(round(aw * effective_scale))),
                max(1, int(round(ah * effective_scale))),
            )
            match = across_theme(
                screen_png,
                template_png,
                expected_region=expected_region,
                click_offset=(anchor.click_point[0] - ax, anchor.click_point[1] - ay),
                scale=effective_scale,
            )
            if match is not None:
                bound_point = identity_bound_template_point(
                    _scaled_click_point(anchor, tuple(match.region)),
                    tuple(match.region),
                )
                if bound_point is not None:
                    resolution = Resolution(
                        rung="template",
                        point=bound_point,
                        confidence=float(match.confidence),
                        elapsed_ms=elapsed_ms(),
                        resolution_evidence_regions=(full_frame_region,),
                    )
                    return resolution, tuple(match.region)

    # Rung 3: OCR text match. Recognize the full frame once: cropped OCR can
    # omit a competing label that the same engine sees in full-frame context.
    # Filter those candidates to the local template rung's padded region first;
    # only a local miss may select from the full list. Repeated labels require
    # independent retained locality/landmark evidence. Older injected vision
    # namespaces retain the strict ``raise_on_ambiguity`` contract for API
    # compatibility.
    #
    # A sole target label remains valid under legitimate layout reflow even
    # when old fixed-offset landmark geometry has gone stale. Landmarks are
    # therefore used to disambiguate observed repeated target candidates, not
    # to veto a uniquely observed target merely for moving independently.
    if anchor.ocr_text and allow_target_ocr:
        search_region = pad_region(anchor.region, anchor.search_pad, viewport)
        ocr_regions: tuple[Region | None, ...] = (search_region, None)
        find_candidates = getattr(vision, "find_text_candidates", None)
        full_frame_candidates = (
            list(
                find_candidates(
                    screen_png,
                    anchor.ocr_text,
                    region=None,
                    min_ratio=OCR_MIN_RATIO,
                )
            )
            if find_candidates is not None
            else []
        )
        for ocr_region in ocr_regions:
            if find_candidates is not None:
                candidates = (
                    full_frame_candidates
                    if ocr_region is None
                    else [
                        candidate
                        for candidate in full_frame_candidates
                        if _point_in_region(
                            (int(candidate.point[0]), int(candidate.point[1])),
                            ocr_region,
                        )
                    ]
                )
                if not candidates:
                    continue
                match = _select_ocr_candidate(
                    anchor,
                    list(candidates),
                    screen_png,
                    vision,
                )
                point = _ocr_click_point(anchor, match, layout_scale=layout_scale)
                resolution = Resolution(
                    rung="ocr",
                    point=point,
                    confidence=float(match.confidence),
                    elapsed_ms=elapsed_ms(),
                    # Full-frame pixels influenced OCR segmentation even
                    # when the selected candidate belongs to the local scope.
                    resolution_evidence_regions=(full_frame_region,),
                )
                return resolution, tuple(match.region)
            try:
                match = vision.find_text(
                    screen_png,
                    anchor.ocr_text,
                    region=ocr_region,
                    min_ratio=OCR_MIN_RATIO,
                    raise_on_ambiguity=True,
                )
            except AmbiguousOcrMatchError:
                # Ambiguity is not absence.  Preserve the typed refusal so the
                # runtime does not retry it as a miss or downgrade to geometry,
                # model grounding, healing, or coordinate actuation.
                raise
            if match is None:
                continue
            point = _ocr_click_point(anchor, match, layout_scale=layout_scale)
            resolution = Resolution(
                rung="ocr",
                point=point,
                confidence=float(match.confidence),
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(
                    full_frame_region
                    if ocr_region is None or anchor.landmarks
                    else ocr_region,
                ),
            )
            return resolution, tuple(match.region)

        # A different rasterizer (ClearType off, another display scale) can
        # make OCR read the same label with confusable glyphs: "MRN A1001"
        # as "MRN Al001" scores 0.89 and misses. Compare under the
        # glyph-confusion classes, but only where the target was recorded and
        # only when exactly one line there qualifies. The identity check
        # still judges the record; this only finds the control.
        tolerant = _font_tolerant_ocr_match(anchor, screen_png, vision, viewport)
        if tolerant is not None:
            resolution = Resolution(
                rung="ocr",
                point=_ocr_click_point(anchor, tolerant, layout_scale=layout_scale),
                confidence=float(tolerant.confidence),
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(full_frame_region,),
            )
            return resolution, tolerant.region

    # Rung 3b: the local grounding model, on pixel surfaces only. It runs
    # before the landmark geometry estimate, which assumes the recorded
    # scale and so lands short or long of the target when the session draws
    # larger or smaller. It keeps the ``grounder`` rung name: below OCR, so
    # an irreversible step it resolves still stops at the risk gate.
    locate_anchor = (
        getattr(grounder, "locate_anchor", None) if grounder is not None else None
    )
    blank_checker = (
        getattr(grounder, "is_blank_target", None) if grounder is not None else None
    )
    is_blank = bool(
        callable(blank_checker) and blank_checker(step_id or intent, anchor.ocr_text)
    )
    if (
        locate_anchor is not None
        and structural is None
        and template_png is not None
        and not is_blank
    ):
        grounded = _model_grounded(
            anchor, screen_png, vision, locate_anchor, template_png
        )
        if grounded is not None:
            point, region, score = grounded
            resolution = Resolution(
                rung="grounder",
                point=point,
                confidence=score,
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(full_frame_region,),
                grounder_model="local",
            )
            return resolution, region

    # Rung 3c: the one row whose recorded identity band verifies, on pixel
    # surfaces only (see _identity_row_point). It runs before the landmark
    # geometry estimate, which can only repeat the recorded position: when
    # rows moved, that position may now hold a different record. It only
    # proposes after independent target evidence; the unchanged identity
    # check at the new point decides. Named
    # ``geometry``: a positional estimate below OCR, so an irreversible step
    # still refuses it.
    if structural is None:
        found = _identity_row_point(
            anchor, screen_png, vision, template_png=template_png, viewport=viewport
        )
        if found is not None:
            point, region = found
            resolution = Resolution(
                rung="geometry",
                point=point,
                confidence=_GEOMETRY_CONFIDENCE_SCALE * 0.9,
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(full_frame_region,),
            )
            return resolution, _clamp_region_of_size(
                point, (region[2], region[3]), viewport
            )

    # Rung 3d: scale-normalized OCR-word constellation grounder, on pixel
    # surfaces only. Runs before unscaled Rung 4 geometry so blank inputs and
    # icon-only controls under zoom, font reflow, or dark theme resolve in
    # scale-normalized coordinates instead of tripping fixed-pixel landmark
    # offsets. Keeps the ``grounder`` rung name (below OCR), so irreversible
    # steps still stop at the risk gate.
    if structural is None and grounder is not None:
        constellation_key = step_id or intent
        constellation_label = (
            anchor.ocr_text if _is_text_label(anchor.ocr_text) else None
        )
        locate_constellation = getattr(grounder, "locate_constellation", None)
        has_constellation = getattr(grounder, "has_constellation", None)
        cmatch = None
        if callable(locate_constellation):
            cmatch = locate_constellation(
                screen_png, constellation_key, constellation_label
            )
        elif callable(has_constellation) and has_constellation(
            constellation_key, constellation_label
        ):
            cmatch = grounder.locate(screen_png, constellation_key, constellation_label)
        if cmatch is not None:
            resolution = Resolution(
                rung="grounder",
                point=(int(cmatch.point[0]), int(cmatch.point[1])),
                confidence=float(cmatch.confidence),
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(full_frame_region,),
                grounder_model="local",
            )
            return resolution, tuple(cmatch.region)

    # Rung 4: geometry from landmarks.
    evidence = identity_landmark_evidence()
    if evidence is not None:
        (px, py), geometry_confidence = evidence
        region = _clamp_region_of_size(
            (px, py), (anchor.region[2], anchor.region[3]), viewport
        )
        resolution = Resolution(
            rung="geometry",
            point=(px, py),
            confidence=geometry_confidence * _GEOMETRY_CONFIDENCE_SCALE,
            elapsed_ms=elapsed_ms(),
            resolution_evidence_regions=(full_frame_region,),
        )
        return resolution, region

    if ambiguous_landmark:
        # Every locatable landmark was ambiguous.  This is a terminal typed
        # refusal, not a miss: a grounder or healer must not guess beneath the
        # unresolved repeated-row evidence.
        raise AmbiguousOcrMatchError(
            "OCR landmark evidence did not uniquely establish a target"
        )

    # Rung 5: optional grounder.
    if grounder is not None:
        match = grounder.locate(screen_png, intent, anchor.ocr_text)
        if match is not None:
            resolution = Resolution(
                rung="grounder",
                point=(int(match.point[0]), int(match.point[1])),
                confidence=float(match.confidence),
                elapsed_ms=elapsed_ms(),
                resolution_evidence_regions=(full_frame_region,),
            )
            return resolution, tuple(match.region)

    return None
