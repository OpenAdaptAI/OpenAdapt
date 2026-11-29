"""Semantic-gate, constellation-grounder, and affine-projection helpers for Replayer.

Keeps scale- and theme-invariant replay gating out of ``replayer.py`` so the
core replayer stays within its file-size budget while preserving strict
wrong-record, session-profile, and duplicate-row safety checks.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from openadapt_flow.ir import Anchor, Region, Resolution, Step, Workflow
from openadapt_flow.runtime import identity as identity_mod
from openadapt_flow.runtime import identity_census as census_mod


def has_semantic_grounder(grounder: Any) -> bool:
    """Return True when a local scale/theme-invariant grounder is configured."""
    if grounder is None:
        return False
    inner = getattr(grounder, "_inner", grounder)
    for obj in (grounder, inner):
        if callable(getattr(obj, "locate_anchor", None)) or callable(
            getattr(obj, "has_constellation", None)
        ):
            return True
        if callable(getattr(obj, "locate_constellation", None)):
            return True
        children = getattr(obj, "_grounders", None)
        if isinstance(children, (list, tuple)) and any(
            callable(getattr(g, "locate_anchor", None))
            or callable(getattr(g, "has_constellation", None))
            for g in children
        ):
            return True
    return False


def affine_scale(live_affine: Any) -> Optional[float]:
    """Extract the numeric scale from a live affine estimate when present."""
    if live_affine is not None and getattr(live_affine, "scale", None):
        return float(live_affine.scale)
    return None


def is_zoomed_affine(live_affine: Any, *, tol: float = 0.03) -> bool:
    """Return True when the step's live affine scale differs materially from 1.0."""
    scale = affine_scale(live_affine)
    return scale is not None and abs(scale - 1.0) > tol


def resolve_effective_grounder(
    replayer: Any, bundle_dir: Optional[Path], workflow: Workflow
) -> Optional[Any]:
    """Pair the caller's grounder with bundle constellations when available."""
    grounder = replayer.grounder
    if grounder is None or bundle_dir is None:
        return grounder
    bdir = Path(bundle_dir)
    cached = replayer.__dict__.get("_cached_effective_grounder")
    if cached is not None and cached[0] == bdir:
        return cached[1]
    if callable(getattr(grounder, "has_constellation", None)):
        replayer._cached_effective_grounder = (bdir, grounder)
        return grounder
    children = getattr(grounder, "_grounders", None)
    if isinstance(children, (list, tuple)) and any(
        callable(getattr(g, "has_constellation", None)) for g in children
    ):
        replayer._cached_effective_grounder = (bdir, grounder)
        return grounder

    from openadapt_flow.runtime import constellation_grounder as cg_mod
    from openadapt_flow.runtime.grounder import FallbackGrounder

    if replayer._bundle_constellations is None:
        replayer._bundle_constellations = cg_mod.load_bundle_constellations(
            replayer._asset_bytes(bdir, cg_mod.CONSTELLATION_ASSET, workflow=workflow)
        )
    if not replayer._bundle_constellations:
        replayer._cached_effective_grounder = (bdir, grounder)
        return grounder
    cg = cg_mod.ConstellationGrounder(
        replayer._bundle_constellations,
        ocr_fn=lambda png: replayer.vision.ocr(png),
    )
    effective = FallbackGrounder([grounder, cg])
    replayer._cached_effective_grounder = (bdir, effective)
    return effective


def project_live_identifier_region(
    anchor: Anchor, resolution: Resolution, live_affine: Any
) -> Optional[Region]:
    """Project ``anchor.identifier_region`` onto the live frame.

    Applies the step's affine layout scale (default 1.0) to the recorded
    offset from ``anchor.click_point`` and box dimensions so zoomed and
    reflowed screens still read the exact banner or row band.
    """
    if anchor.identifier_region is None:
        return None
    rx, ry, rw, rh = anchor.identifier_region
    raw_scale = affine_scale(live_affine)
    scale = raw_scale if raw_scale is not None and 0.5 <= raw_scale <= 2.5 else 1.0
    dx = (rx - anchor.click_point[0]) * scale
    dy = (ry - anchor.click_point[1]) * scale
    return (
        int(round(resolution.point[0] + dx)),
        int(round(resolution.point[1] + dy)),
        max(1, int(round(rw * scale))),
        max(1, int(round(rh * scale))),
    )


def check_semantic_layout_drift(
    *,
    step: Step,
    recorded: Any,
    lines: Sequence[Any],
    tolerances: Any,
    session_profile_changed: bool,
    load_fingerprint_bytes: Callable[[], Optional[bytes]],
) -> tuple[bool, Optional[str], Optional[Any]]:
    """Run semantic screen-identity and affine layout checks before a step.

    Returns ``(handled, error_message, live_affine)``. When ``handled`` is
    True, the caller should return ``error_message`` (which is ``None`` when
    the screen matched) and store ``live_affine``. When ``handled`` is False,
    the caller falls back to the standard layout-drift checks.
    """
    if session_profile_changed:
        return (
            True,
            f"Layout drift before step '{step.id}' ({step.intent}): "
            "session_profile_changed: remote session profile differs; "
            "the screen no longer matches the recording; refusing to act.",
            None,
        )
    usable = [ln for ln in lines if len(identity_mod.comparison_squash(ln.text)) >= 3]
    if recorded.lines >= tolerances.min_lines and len(usable) < tolerances.min_lines:
        return (
            True,
            f"Layout drift before step '{step.id}' ({step.intent}): "
            f"too_little_text: read {len(usable)} text lines, recorded "
            f"{recorded.lines}; the screen no longer matches the "
            "recording; refusing to act.",
            None,
        )

    from openadapt_flow.runtime import layout_drift as drift_mod
    from openadapt_flow.runtime import render_scale as scale_mod

    salt, hashed = drift_mod.load_scale_landmarks(load_fingerprint_bytes())
    if salt is not None and hashed.get(step.id):
        affine = scale_mod.estimate_live_affine(
            hashed.get(step.id, []), lines, salt_hex=salt
        )
        if affine is not None:
            min_matched = max(
                scale_mod.MIN_LANDMARKS, int(math.ceil(0.4 * affine.total))
            )
            if affine.matched < min_matched:
                return (
                    True,
                    f"Layout drift before step '{step.id}' ({step.intent}): "
                    f"landmark_missing: matched {affine.matched} of "
                    f"{affine.total} recorded screen labels; the screen "
                    "no longer matches the recording; refusing to act.",
                    None,
                )
            return (True, None, affine)
    return (False, None, None)


def ocr_census_decision(
    *,
    anchor: Anchor,
    resolution: Resolution,
    lines: Sequence[Any],
    viewport: tuple[int, int],
    live_affine: Any,
    tmpl: Any,
    run_params: dict[str, str],
    param_examples: Any,
    today: Optional[date],
) -> census_mod.CensusDecision:
    """Count matching OCR rows for candidate-census ambiguity checks."""
    px, py = int(resolution.point[0]), int(resolution.point[1])
    live_id_region = project_live_identifier_region(anchor, resolution, live_affine)
    ex = anchor.region[0] - anchor.click_point[0]
    ey = anchor.region[1] - anchor.click_point[1]

    if live_id_region is not None:
        ix, _iy, iw, _ih = live_id_region
        other_lines = [
            line
            for line in lines
            if line.region[0] < ix + iw
            and ix < line.region[0] + line.region[2]
            and not identity_mod.regions_intersect(line.region, live_id_region)
        ]
    else:
        other_lines = list(lines)

    def row_text(y: int) -> str:
        if live_id_region is not None:
            # Scope each candidate row to the identifier region's own column
            # span and height, excluding lines already inside the target's own
            # live identifier region so a nearby row center cannot re-read the
            # target's own banner as a second match.
            ix, _iy, iw, ih = live_id_region
            row_box = (ix, y - ih // 2, iw, ih)
            return (
                identity_mod.identifier_text_from_lines(
                    other_lines, region=row_box, reference_date=today
                )
                or ""
            )
        band = identity_mod.band_region((px, y), anchor.region[3], viewport)
        exclude = (px + ex, y + ey, anchor.region[2], anchor.region[3])
        kept = [
            line
            for line in lines
            if identity_mod.regions_intersect(line.region, band)
            and not identity_mod.regions_intersect(line.region, exclude)
        ]
        return " ".join(
            line.text.strip() for line in identity_mod.lines_near_point(kept, y)
        )

    def verifies(text: str) -> bool:
        if tmpl is not None and tmpl.tokens:
            from openadapt_flow.runtime import identity_template as itmpl

            verdict = itmpl.verify_template_identity(
                tmpl, text, params=run_params, param_examples=param_examples
            )
        else:
            assert anchor.context_text is not None
            verdict = identity_mod.verify_target_identity(
                anchor.context_text,
                text,
                params=run_params,
                param_examples=param_examples,
            )
        return verdict.status == "verified"

    target_y = (
        live_id_region[1] + live_id_region[3] // 2 if live_id_region is not None else py
    )
    target_lines = identity_mod.lines_near_point(lines, target_y)
    heights = sorted(line.region[3] for line in target_lines) or [16]
    same_row_px = max(4, heights[len(heights) // 2])
    if live_id_region is not None:
        same_row_px = max(same_row_px, live_id_region[3] // 2)
    centers: list[int] = []
    for line in sorted(other_lines, key=lambda item: item.region[1]):
        center = line.region[1] + line.region[3] // 2
        if not centers or center - centers[-1] > 3:
            centers.append(center)
    rows = [(y, row_text(y)) for y in centers]
    count = census_mod.count_matching_rows(
        rows, target_y=target_y, verifies=verifies, same_row_px=same_row_px
    )
    if count > 1:
        return census_mod.CensusDecision("ambiguous", count)
    return census_mod.CensusDecision("unique", count)
