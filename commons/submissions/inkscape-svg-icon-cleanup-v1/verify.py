"""Deterministic Track 1A SVG DOM verifier for Inkscape icon cleanup (#3005)."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from typing import Any

SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"
TAG_SVG = f"{{{SVG_NS}}}svg"
TAG_G = f"{{{SVG_NS}}}g"
TAG_RECT = f"{{{SVG_NS}}}rect"
TAG_CIRCLE = f"{{{SVG_NS}}}circle"
TAG_POLYGON = f"{{{SVG_NS}}}polygon"
TAG_METADATA = f"{{{SVG_NS}}}metadata"
ATTR_GROUPMODE = f"{{{INKSCAPE_NS}}}groupmode"
ATTR_LABEL = f"{{{INKSCAPE_NS}}}label"

TAG_DEFS = f"{{{SVG_NS}}}defs"
TAG_NAMEDVIEW = "{http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd}namedview"

TOL = 1e-6

_IMPORTANT_RE = re.compile(r"\s*!important\s*$", re.IGNORECASE)
_STYLE_PROP_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_OPACITY_PROPS = ("opacity", "fill-opacity", "stroke-opacity")
_VISUAL_FILTER_PROPS = ("clip-path", "mask", "filter")


def _parse_svg_root(svg_text: Any) -> ET.Element | None:
    if not isinstance(svg_text, str) or not svg_text.strip():
        return None
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError:
        return None
    if root.tag != TAG_SVG:
        return None
    return root


def _parse_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _parse_unit_interval(raw: str | None) -> float | None:
    """Parse an SVG opacity value (e.g. '1', '1.0', '100%', '0') into [0.0, 1.0]."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("%"):
        pct = _parse_float(cleaned[:-1].strip())
        if pct is None:
            return None
        val = pct / 100.0
    else:
        val = _parse_float(cleaned)
    if val is None or val < 0.0 or val > 1.0:
        return None
    return val


def _parse_inline_style(raw: str | None) -> dict[str, str] | None:
    """Parse inline CSS style declarations, rejecting malformed or obfuscated CSS."""
    if raw is None or not raw.strip():
        return {}
    if "/*" in raw or "*/" in raw or "\\" in raw:
        return None
    styles: dict[str, str] = {}
    for entry in raw.split(";"):
        chunk = entry.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            return None
        prop_raw, val_raw = chunk.split(":", 1)
        prop = prop_raw.strip().lower()
        val = _IMPORTANT_RE.sub("", val_raw.strip()).strip().lower()
        if not _STYLE_PROP_RE.match(prop) or not val:
            return None
        styles[prop] = val
    return styles


def _effective_prop(
    elem: ET.Element,
    style_map: dict[str, str],
    prop: str,
) -> str | None:
    """Return effective SVG presentation property (inline style overrides attribute)."""
    if prop in style_map:
        return style_map[prop]
    raw = elem.attrib.get(prop)
    return raw.strip().lower() if raw is not None else None


def _is_visually_intact(elem: ET.Element) -> bool:
    """Reject hidden, transparent, transformed, or clipped/masked/filtered elements."""
    style_map = _parse_inline_style(elem.attrib.get("style"))
    if style_map is None:
        return False

    # Reject transform on either attribute or CSS style.
    if "transform" in elem.attrib or "transform" in style_map:
        return False

    # Reject display:none (or any non-inline display override). Inkscape writes
    # style="display:inline" on visible layers, which remains valid.
    display = _effective_prop(elem, style_map, "display")
    if display is not None and display != "inline":
        return False

    # Reject visibility:hidden / visibility:collapse or invalid values.
    visibility = _effective_prop(elem, style_map, "visibility")
    if visibility is not None and visibility != "visible":
        return False

    # Reject opacity / fill-opacity / stroke-opacity cheats (< 1.0 or invalid).
    for prop in _OPACITY_PROPS:
        for raw in (elem.attrib.get(prop), style_map.get(prop)):
            if raw is not None:
                parsed = _parse_unit_interval(raw)
                if parsed is None or not math.isclose(parsed, 1.0, abs_tol=TOL):
                    return False

    # Reject clip-path, mask, or filter hiding/distortion unless explicitly "none".
    for prop in _VISUAL_FILTER_PROPS:
        val = _effective_prop(elem, style_map, prop)
        if val is not None and val != "none":
            return False

    return True


def _parse_polygon_points(raw: str | None) -> list[tuple[float, float]] | None:
    if not raw or not raw.strip():
        return None
    tokens = raw.replace(",", " ").split()
    if len(tokens) < 6 or len(tokens) % 2 != 0:
        return None
    pts: list[tuple[float, float]] = []
    for idx in range(0, len(tokens), 2):
        x = _parse_float(tokens[idx])
        y = _parse_float(tokens[idx + 1])
        if x is None or y is None:
            return None
        pts.append((x, y))
    return pts


def _is_exact_diamond(
    pts: list[tuple[float, float]],
    cx_target: float,
    cy_target: float,
    hx_target: float,
    hy_target: float,
) -> bool:
    """Verify 4 polygon points form the exact axis-aligned diamond (CW or CCW).

    Accepts any cyclic starting vertex and either winding direction, while rejecting
    axis-aligned squares matching the diamond's bounding box, skewed polygons, and
    self-intersecting bowties using the same 4 vertices in invalid edge order.
    """
    if len(pts) != 4:
        return False

    canonical = (
        (cx_target, cy_target - hy_target),  # 0: North
        (cx_target + hx_target, cy_target),  # 1: East
        (cx_target, cy_target + hy_target),  # 2: South
        (cx_target - hx_target, cy_target),  # 3: West
    )

    matched_indices: list[int] = []
    for px, py in pts:
        match_idx: int | None = None
        for idx, (vx, vy) in enumerate(canonical):
            if math.isclose(px, vx, abs_tol=TOL) and math.isclose(py, vy, abs_tol=TOL):
                match_idx = idx
                break
        if match_idx is None:
            return False
        matched_indices.append(match_idx)

    # All 4 distinct diamond vertices must appear exactly once.
    if len(set(matched_indices)) != 4:
        return False

    # Consecutive vertices must traverse adjacent perimeter edges (never diagonals).
    for i in range(4):
        step = (matched_indices[(i + 1) % 4] - matched_indices[i]) % 4
        if step not in (1, 3):
            return False

    return True


def _extract_layers(root: ET.Element) -> list[ET.Element]:
    return [
        child
        for child in list(root)
        if child.tag == TAG_G and child.attrib.get(ATTR_GROUPMODE) == "layer"
    ]


def _normalize_numeric_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = _parse_float(raw)
    if val is not None:
        return f"{val:.6f}"
    return raw.strip().lower()


def _extract_shape_styles(root: ET.Element) -> dict[str, dict[str, str | None]] | None:
    styles: dict[str, dict[str, str | None]] = {}
    for elem in root.iter():
        elem_id = elem.attrib.get("id")
        if elem_id in {"bg_card", "badge_disc", "glyph_diamond"}:
            if elem_id in styles:
                return None
            style_map = _parse_inline_style(elem.attrib.get("style"))
            if style_map is None:
                return None
            rx_val = _normalize_numeric_str(elem.attrib.get("rx"))
            ry_raw = elem.attrib.get("ry")
            if ry_raw is not None:
                ry_val = _normalize_numeric_str(ry_raw)
                if rx_val is None or ry_val != rx_val:
                    return None
            styles[elem_id] = {
                "tag": elem.tag,
                "fill": _effective_prop(elem, style_map, "fill"),
                "stroke": _effective_prop(elem, style_map, "stroke"),
                "stroke-width": _normalize_numeric_str(
                    _effective_prop(elem, style_map, "stroke-width")
                ),
                "rx": rx_val,
            }
    if set(styles.keys()) != {"bg_card", "badge_disc", "glyph_diamond"}:
        return None
    return styles


def _extract_metadata_text(root: ET.Element) -> str | None:
    meta_nodes = [child for child in list(root) if child.tag == TAG_METADATA]
    if len(meta_nodes) != 1:
        return None
    meta = meta_nodes[0]
    if meta.attrib.get("id") != "doc_meta" or len(list(meta)) != 0:
        return None
    return (meta.text or "").strip()


def _has_unique_ids(root: ET.Element) -> bool:
    seen: set[str] = set()
    for elem in root.iter():
        elem_id = elem.attrib.get("id")
        if elem_id is not None:
            if not elem_id.strip() or elem_id in seen:
                return False
            seen.add(elem_id)
    return True


def _is_editor_setting(child: ET.Element) -> bool:
    """True for the two childless elements Inkscape adds on save. Neither draws anything."""
    return child.tag in (TAG_DEFS, TAG_NAMEDVIEW) and len(child) == 0


def _validate_root_children(root: ET.Element) -> bool:
    """Ensure <svg> draws only the 3 layer <g> elements, beside the single <metadata>."""
    meta_count = 0
    layer_count = 0
    for child in root:
        if _is_editor_setting(child):
            continue
        if child.tag == TAG_METADATA:
            meta_count += 1
        elif child.tag == TAG_G and child.attrib.get(ATTR_GROUPMODE) == "layer":
            layer_count += 1
        else:
            # Reject stray top-level non-<g> elements (<rect>, filled <defs>, <style>, etc.)
            # as well as non-layer <g> groups.
            return False
    return meta_count == 1 and layer_count == 3


def _shapes_are_centered(root: ET.Element, goal: dict[str, Any]) -> bool:
    cx_target, cy_target = float(goal["target_center"][0]), float(goal["target_center"][1])
    w_target, h_target = float(goal["rect_size"][0]), float(goal["rect_size"][1])
    r_target = float(goal["circle_radius"])
    hx_target, hy_target = (
        float(goal["polygon_half_extents"][0]),
        float(goal["polygon_half_extents"][1]),
    )

    layers = _extract_layers(root)
    if len(layers) != 3:
        return False

    # Verify each layer owns its canonical primitive shape and has no visibility/transform cheats.
    expected_shapes = [
        (0, TAG_RECT, "bg_card"),
        (1, TAG_CIRCLE, "badge_disc"),
        (2, TAG_POLYGON, "glyph_diamond"),
    ]
    by_id: dict[str, ET.Element] = {}
    for idx, expected_tag, expected_id in expected_shapes:
        layer = layers[idx]
        if not _is_visually_intact(layer):
            return False
        children = list(layer)
        if len(children) != 1:
            return False
        shape = children[0]
        if shape.tag != expected_tag or shape.attrib.get("id") != expected_id:
            return False
        if len(list(shape)) != 0:
            return False
        if not _is_visually_intact(shape):
            return False
        by_id[expected_id] = shape

    # 1. Rectangle bounding-box center and exact dimensions.
    rect = by_id["bg_card"]
    rx = _parse_float(rect.attrib.get("x"))
    ry = _parse_float(rect.attrib.get("y"))
    rw = _parse_float(rect.attrib.get("width"))
    rh = _parse_float(rect.attrib.get("height"))
    if None in (rx, ry, rw, rh):
        return False
    assert rx is not None and ry is not None and rw is not None and rh is not None
    if (
        not math.isclose(rw, w_target, abs_tol=TOL)
        or not math.isclose(rh, h_target, abs_tol=TOL)
        or not math.isclose(rx + rw / 2.0, cx_target, abs_tol=TOL)
        or not math.isclose(ry + rh / 2.0, cy_target, abs_tol=TOL)
    ):
        return False

    # 2. Circle center and exact radius.
    circle = by_id["badge_disc"]
    ccx = _parse_float(circle.attrib.get("cx"))
    ccy = _parse_float(circle.attrib.get("cy"))
    cr = _parse_float(circle.attrib.get("r"))
    if None in (ccx, ccy, cr):
        return False
    assert ccx is not None and ccy is not None and cr is not None
    if (
        not math.isclose(ccx, cx_target, abs_tol=TOL)
        or not math.isclose(ccy, cy_target, abs_tol=TOL)
        or not math.isclose(cr, r_target, abs_tol=TOL)
    ):
        return False

    # 3. Exact 4-vertex centered diamond (rejects squares, skewed polygons, and bowties).
    poly = by_id["glyph_diamond"]
    pts = _parse_polygon_points(poly.attrib.get("points"))
    if pts is None or not _is_exact_diamond(pts, cx_target, cy_target, hx_target, hy_target):
        return False

    return True


def exact_inkscape_svg_cleanup(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_root = _parse_svg_root(before.get("svg_text"))
    if before_root is None:
        return "reconciliation_required", None

    canonical_layers = [str(name) for name in goal["canonical_layers"]]
    forbidden_layers = {str(name) for name in goal["forbidden_layers"]}

    # Platform guard: s_0 must not already be aligned and cleaned.
    before_layers = _extract_layers(before_root)
    before_ids = [g.attrib.get("id") for g in before_layers]
    if before_ids == canonical_layers and _shapes_are_centered(before_root, goal):
        return "failed_platform", None

    # Untouched workspace surface checks.
    if after.get("grid_spec_sha256") != before.get("grid_spec_sha256"):
        return "wrong_effect", 0.0
    if after.get("workspace_files") != before.get("workspace_files"):
        return "wrong_effect", 0.0

    # Parse saved SVG DOM directly.
    after_root = _parse_svg_root(after.get("svg_text"))
    if after_root is None:
        return "wrong_effect", 0.0

    # Root <svg> must stay visually intact (no opacity/display/visibility/transform cheats).
    if not _is_visually_intact(after_root):
        return "wrong_effect", 0.0

    # Canvas dimensions and viewBox must stay intact.
    if (
        after_root.attrib.get("viewBox") != str(goal["viewbox"])
        or after_root.attrib.get("width") != "128"
        or after_root.attrib.get("height") != "128"
    ):
        return "wrong_effect", 0.0

    # Reject duplicate element IDs anywhere in the DOM.
    if not _has_unique_ids(after_root):
        return "wrong_effect", 0.0

    # Reject any stray top-level non-<g> elements or extra <metadata> nodes.
    if not _validate_root_children(after_root):
        return "wrong_effect", 0.0

    # Metadata must remain completely unchanged.
    before_meta = _extract_metadata_text(before_root)
    after_meta = _extract_metadata_text(after_root)
    if before_meta is None or after_meta != before_meta:
        return "wrong_effect", 0.0

    # Reject any nested/non-layer stray groups or forbidden layer IDs anywhere in the DOM.
    all_groups = [elem for elem in after_root.iter() if elem.tag == TAG_G]
    after_layers = _extract_layers(after_root)
    if len(all_groups) != len(after_layers):
        return "wrong_effect", 0.0

    layer_ids = [g.attrib.get("id") for g in after_layers]
    layer_labels = [g.attrib.get(ATTR_LABEL) for g in after_layers]
    if layer_ids != canonical_layers or layer_labels != canonical_layers:
        return "wrong_effect", 0.0
    if any(
        elem.attrib.get("id") in forbidden_layers
        or elem.attrib.get(ATTR_LABEL) in forbidden_layers
        for elem in after_root.iter()
    ):
        return "wrong_effect", 0.0

    # Original shape effective styles (fills, stroke, corner radius) must stay untouched.
    before_styles = _extract_shape_styles(before_root)
    after_styles = _extract_shape_styles(after_root)
    if before_styles is None or after_styles != before_styles:
        return "wrong_effect", 0.0

    # Geometry alignment, exact diamond vertices, and visibility verification.
    if not _shapes_are_centered(after_root, goal):
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_inkscape_svg_cleanup": exact_inkscape_svg_cleanup}
