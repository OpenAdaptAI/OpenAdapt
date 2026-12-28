"""Deterministic Track 1A SVG DOM verifier for Inkscape icon cleanup (#3005)."""

from __future__ import annotations

import math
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

TOL = 1e-6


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


def _extract_layers(root: ET.Element) -> list[ET.Element]:
    return [
        child
        for child in list(root)
        if child.tag == TAG_G and child.attrib.get(ATTR_GROUPMODE) == "layer"
    ]


def _extract_shape_styles(root: ET.Element) -> dict[str, dict[str, str | None]] | None:
    styles: dict[str, dict[str, str | None]] = {}
    for elem in root.iter():
        elem_id = elem.attrib.get("id")
        if elem_id in {"bg_card", "badge_disc", "glyph_diamond"}:
            styles[elem_id] = {
                "tag": elem.tag,
                "fill": elem.attrib.get("fill"),
                "stroke": elem.attrib.get("stroke"),
                "stroke-width": elem.attrib.get("stroke-width"),
                "rx": elem.attrib.get("rx"),
            }
    if set(styles.keys()) != {"bg_card", "badge_disc", "glyph_diamond"}:
        return None
    return styles


def _extract_metadata_text(root: ET.Element) -> str | None:
    meta = root.find(TAG_METADATA)
    if meta is None or meta.attrib.get("id") != "doc_meta":
        return None
    return (meta.text or "").strip()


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

    # Verify each layer owns its canonical primitive shape and has no transform trickery.
    expected_shapes = [
        (0, TAG_RECT, "bg_card"),
        (1, TAG_CIRCLE, "badge_disc"),
        (2, TAG_POLYGON, "glyph_diamond"),
    ]
    by_id: dict[str, ET.Element] = {}
    for idx, expected_tag, expected_id in expected_shapes:
        layer = layers[idx]
        if "transform" in layer.attrib:
            return False
        children = list(layer)
        if len(children) != 1:
            return False
        shape = children[0]
        if shape.tag != expected_tag or shape.attrib.get("id") != expected_id:
            return False
        if "transform" in shape.attrib:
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

    # 3. Polygon bounding-box center, centroid, and half-extents.
    poly = by_id["glyph_diamond"]
    pts = _parse_polygon_points(poly.attrib.get("points"))
    if pts is None or len(pts) != 4:
        return False
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    bbox_cx = (min(xs) + max(xs)) / 2.0
    bbox_cy = (min(ys) + max(ys)) / 2.0
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    hx = (max(xs) - min(xs)) / 2.0
    hy = (max(ys) - min(ys)) / 2.0
    if (
        not math.isclose(bbox_cx, cx_target, abs_tol=TOL)
        or not math.isclose(bbox_cy, cy_target, abs_tol=TOL)
        or not math.isclose(mean_x, cx_target, abs_tol=TOL)
        or not math.isclose(mean_y, cy_target, abs_tol=TOL)
        or not math.isclose(hx, hx_target, abs_tol=TOL)
        or not math.isclose(hy, hy_target, abs_tol=TOL)
    ):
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

    # Canvas dimensions and viewBox must stay intact.
    if (
        after_root.attrib.get("viewBox") != str(goal["viewbox"])
        or after_root.attrib.get("width") != "128"
        or after_root.attrib.get("height") != "128"
    ):
        return "wrong_effect", 0.0

    # Metadata must remain completely unchanged.
    before_meta = _extract_metadata_text(before_root)
    after_meta = _extract_metadata_text(after_root)
    if before_meta is None or after_meta != before_meta:
        return "wrong_effect", 0.0

    # Reject any non-layer stray groups or forbidden layer IDs anywhere in the DOM.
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

    # Original shape styles (fills, stroke, corner radius) must stay untouched.
    before_styles = _extract_shape_styles(before_root)
    after_styles = _extract_shape_styles(after_root)
    if before_styles is None or after_styles != before_styles:
        return "wrong_effect", 0.0

    # Geometry alignment and shape-dimension verification.
    if not _shapes_are_centered(after_root, goal):
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_inkscape_svg_cleanup": exact_inkscape_svg_cleanup}
