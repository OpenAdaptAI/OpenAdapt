"""Resettable Track 1A OpenEnv 1.0 fixture for Inkscape SVG icon cleanup (#3005)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"

BG_PALETTE = ("#0F172A", "#1E293B", "#172554", "#1E1B4B", "#064E3B")
BADGE_PALETTE = ("#0284C7", "#2563EB", "#0D9488", "#D97706", "#7C3AED")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _seed_offsets(seed: int) -> dict[str, tuple[int, int]]:
    """Deterministic non-zero initial offsets inside the 128x128 viewBox."""
    dx_bg = ((seed % 3) + 1) * (1 if seed % 2 == 0 else -1) * 3
    dy_bg = (((seed + 1) % 3) + 1) * (-1 if seed % 2 == 0 else 1) * 2
    dx_badge = (((seed + 2) % 4) + 2) * (1 if seed % 3 == 0 else -1) * 2
    dy_badge = ((seed % 4) + 2) * (-1 if seed % 3 == 0 else 1) * 2
    dx_glyph = (((seed + 1) % 5) + 3) * (1 if seed % 2 == 1 else -1)
    dy_glyph = (((seed + 3) % 4) + 3) * (-1 if seed % 2 == 1 else 1)
    return {
        "bg": (dx_bg, dy_bg),
        "badge": (dx_badge, dy_badge),
        "glyph": (dx_glyph, dy_glyph),
    }


def _diamond_points(cx: float, cy: float, hx: float = 18.0, hy: float = 18.0) -> str:
    pts = [
        (cx, cy - hy),
        (cx + hx, cy),
        (cx, cy + hy),
        (cx - hx, cy),
    ]
    return " ".join(f"{x:g},{y:g}" for x, y in pts)


def _square_points(cx: float, cy: float, hx: float = 18.0, hy: float = 18.0) -> str:
    """Axis-aligned square matching the diamond's exact bounding box and centroid."""
    pts = [
        (cx - hx, cy - hy),
        (cx + hx, cy - hy),
        (cx + hx, cy + hy),
        (cx - hx, cy + hy),
    ]
    return " ".join(f"{x:g},{y:g}" for x, y in pts)


def _bowtie_points(cx: float, cy: float, hx: float = 18.0, hy: float = 18.0) -> str:
    """Self-intersecting bowtie using the diamond's exact 4 vertices in invalid order."""
    pts = [
        (cx, cy - hy),
        (cx, cy + hy),
        (cx + hx, cy),
        (cx - hx, cy),
    ]
    return " ".join(f"{x:g},{y:g}" for x, y in pts)


def _build_svg(
    seed: int,
    *,
    align_bg: bool = False,
    align_badge: bool = False,
    align_glyph: bool = False,
    rename_layer_ids: bool = False,
    rename_layer_labels: bool = False,
    keep_tmp_layer: bool = True,
    reverse_layer_order: bool = False,
    mutate_fill: bool = False,
    shrink_radius: bool = False,
    drop_metadata: bool = False,
    square_glyph: bool = False,
    bowtie_glyph: bool = False,
    inject_stray_top_level: bool = False,
    hide_layer_display_none: bool = False,
    zero_opacity_shape: bool = False,
    hide_shape_visibility: bool = False,
    override_fill_via_style: bool = False,
) -> str:
    offsets = _seed_offsets(seed)
    dx_bg, dy_bg = (0, 0) if align_bg else offsets["bg"]
    dx_badge, dy_badge = (0, 0) if align_badge else offsets["badge"]
    dx_glyph, dy_glyph = (0, 0) if align_glyph else offsets["glyph"]

    bg_fill = "#DC2626" if mutate_fill else BG_PALETTE[seed % len(BG_PALETTE)]
    badge_fill = BADGE_PALETTE[(seed * 2 + 1) % len(BADGE_PALETTE)]
    glyph_fill = "#F8FAFC"
    badge_r = 22 if shrink_radius else 30

    rect_x = 16 + dx_bg
    rect_y = 16 + dy_bg
    circle_cx = 64 + dx_badge
    circle_cy = 64 + dy_badge

    if square_glyph:
        poly_pts = _square_points(64 + dx_glyph, 64 + dy_glyph)
    elif bowtie_glyph:
        poly_pts = _bowtie_points(64 + dx_glyph, 64 + dy_glyph)
    else:
        poly_pts = _diamond_points(64 + dx_glyph, 64 + dy_glyph)

    bg_style_attr = ' style="fill:#DC2626"' if override_fill_via_style else ""
    badge_opacity_attr = ' opacity="0"' if zero_opacity_shape else ""
    glyph_visibility_attr = ' visibility="hidden"' if hide_shape_visibility else ""
    glyph_layer_style = ' style="display:none"' if hide_layer_display_none else ""

    layer_defs = [
        (
            "background" if rename_layer_ids else "layer1",
            "background" if rename_layer_labels else "layer1",
            "",
            f'    <rect id="bg_card" x="{rect_x}" y="{rect_y}" width="96" height="96" '
            f'rx="16" fill="{bg_fill}" stroke="#334155" stroke-width="2"{bg_style_attr} />',
        ),
        (
            "badge" if rename_layer_ids else "layer2",
            "badge" if rename_layer_labels else "layer2",
            "",
            f'    <circle id="badge_disc" cx="{circle_cx}" cy="{circle_cy}" '
            f'r="{badge_r}" fill="{badge_fill}"{badge_opacity_attr} />',
        ),
        (
            "glyph" if rename_layer_ids else "layer3",
            "glyph" if rename_layer_labels else "layer3",
            glyph_layer_style,
            f'    <polygon id="glyph_diamond" points="{poly_pts}" '
            f'fill="{glyph_fill}"{glyph_visibility_attr} />',
        ),
    ]
    if reverse_layer_order:
        layer_defs = list(reversed(layer_defs))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="{SVG_NS}" xmlns:inkscape="{INKSCAPE_NS}" '
        'width="128" height="128" viewBox="0 0 128 128">',
    ]
    if not drop_metadata:
        lines.append(
            f'  <metadata id="doc_meta">synthetic-icon-spec-seed-{seed:02d}</metadata>'
        )
    for lid, label, layer_extra, shape_xml in layer_defs:
        lines.append(
            f'  <g id="{lid}" inkscape:groupmode="layer" '
            f'inkscape:label="{label}"{layer_extra}>'
        )
        lines.append(shape_xml)
        lines.append("  </g>")
    if keep_tmp_layer:
        lines.append(
            '  <g id="layer_tmp" inkscape:groupmode="layer" inkscape:label="layer_tmp" />'
        )
    if inject_stray_top_level:
        lines.append(
            '  <rect id="stray_cover" x="0" y="0" width="128" height="128" fill="#FFFFFF" />'
        )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _build_grid_spec(seed: int) -> dict[str, Any]:
    return {
        "schema": "synthetic.svg.grid/1.0",
        "seed": seed,
        "canvas": {"width": 128, "height": 128, "viewBox": "0 0 128 128"},
        "target_center": {"x": 64, "y": 64},
        "canonical_layers": ["background", "badge", "glyph"],
        "remove_layers": ["layer_tmp"],
    }


class InkscapeSVGIconCleanupTarget:
    """Isolated TemporaryDirectory holding synthetic icon_set.svg and grid_spec.json."""

    sandbox: TemporaryDirectory[str] | None = None
    seed: int = 0

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.seed = seed
        self.sandbox = TemporaryDirectory(prefix="oa_track1a_inkscape_svg_")
        self.root = Path(self.sandbox.name)

        svg_path = self.root / "icon_set.svg"
        spec_path = self.root / "grid_spec.json"

        svg_path.write_text(_build_svg(seed), encoding="utf-8")
        spec_path.write_text(
            json.dumps(_build_grid_spec(seed), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return (
            {
                "workspace_root": str(self.root),
                "svg_path": str(svg_path),
                "grid_spec_path": str(spec_path),
                "seed": seed,
            },
            {},
        )

    def read(self) -> dict[str, Any] | None:
        if self.sandbox is None:
            return None
        svg_path = self.root / "icon_set.svg"
        spec_path = self.root / "grid_spec.json"
        try:
            svg_text = svg_path.read_text(encoding="utf-8")
            spec_text = spec_path.read_text(encoding="utf-8")
            grid_spec = json.loads(spec_text)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(grid_spec, dict):
            return None
        files = sorted(
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file()
        )
        return {
            "svg_text": svg_text,
            "grid_spec": grid_spec,
            "grid_spec_sha256": _sha256_text(spec_text),
            "workspace_files": files,
        }

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict[str, Any]]:
        if not isinstance(action, dict):
            return self.read(), True, {"error": "action must be a dict"}

        svg_path = self.root / "icon_set.svg"
        spec_path = self.root / "grid_spec.json"

        if action.get("corrupt_xml"):
            svg_path.write_text("<svg><g id='background'><rect></svg>\n", encoding="utf-8")
        else:
            svg_text = _build_svg(
                self.seed,
                align_bg=bool(action.get("align_bg", False)),
                align_badge=bool(action.get("align_badge", False)),
                align_glyph=bool(action.get("align_glyph", False)),
                rename_layer_ids=bool(action.get("rename_layer_ids", False)),
                rename_layer_labels=bool(action.get("rename_layer_labels", False)),
                keep_tmp_layer=not bool(action.get("delete_tmp_layer", False)),
                reverse_layer_order=bool(action.get("reverse_layer_order", False)),
                mutate_fill=bool(action.get("mutate_fill", False)),
                shrink_radius=bool(action.get("shrink_radius", False)),
                drop_metadata=bool(action.get("drop_metadata", False)),
                square_glyph=bool(action.get("square_glyph", False)),
                bowtie_glyph=bool(action.get("bowtie_glyph", False)),
                inject_stray_top_level=bool(action.get("inject_stray_top_level", False)),
                hide_layer_display_none=bool(action.get("hide_layer_display_none", False)),
                zero_opacity_shape=bool(action.get("zero_opacity_shape", False)),
                hide_shape_visibility=bool(action.get("hide_shape_visibility", False)),
                override_fill_via_style=bool(action.get("override_fill_via_style", False)),
            )
            svg_path.write_text(svg_text, encoding="utf-8")

        if action.get("tamper_grid_spec"):
            tampered = _build_grid_spec(self.seed)
            tampered["target_center"] = {"x": 0, "y": 0}
            spec_path.write_text(
                json.dumps(tampered, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        return self.read(), True, {}


TARGETS = {"inkscape_svg_icon_cleanup": InkscapeSVGIconCleanupTarget}

WRONG_ACTIONS: list[dict[str, Any]] = [
    # 1. Renames layers and removes layer_tmp, but leaves all 3 shapes misaligned.
    {
        "align_bg": False,
        "align_badge": False,
        "align_glyph": False,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
    },
    # 2. Aligns all 3 shapes and renames layers, but leaves empty layer_tmp in the DOM.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": False,
    },
    # 3. Aligns shapes and deletes layer_tmp, but leaves layer1/layer2/layer3 unrenamed.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": False,
        "rename_layer_labels": False,
        "delete_tmp_layer": True,
    },
    # 4. Updates inkscape:label only while leaving layer id attributes as layer1..layer3.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": False,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
    },
    # 5. Aligns shapes and renames layers, but reverses z-stacking order (glyph under background).
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "reverse_layer_order": True,
    },
    # 6. Aligns shapes and cleans layers, but mutates bg_card fill color and badge radius.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "mutate_fill": True,
        "shrink_radius": True,
    },
    # 7. Writes malformed XML to icon_set.svg.
    {
        "corrupt_xml": True,
    },
    # 8. Completes SVG cleanup cleanly, but strips <metadata> and tampers with grid_spec.json.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "drop_metadata": True,
        "tamper_grid_spec": True,
    },
    # 9. Replaces glyph_diamond with a 4-point axis-aligned square matching its exact bbox.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "square_glyph": True,
    },
    # 10. Uses the diamond's 4 vertices in a self-intersecting bowtie winding order.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "bowtie_glyph": True,
    },
    # 11. Leaves a stray top-level non-<g> <rect> directly under <svg>.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "inject_stray_top_level": True,
    },
    # 12. Hides the glyph layer with inline CSS style="display:none".
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "hide_layer_display_none": True,
    },
    # 13. Makes badge_disc invisible with opacity="0".
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "zero_opacity_shape": True,
    },
    # 14. Hides glyph_diamond with visibility="hidden" and overrides bg_card fill via CSS style.
    {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
        "hide_shape_visibility": True,
        "override_fill_via_style": True,
    },
]
WRONG_ACTION = WRONG_ACTIONS[0]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Deterministic reference policy aligning all shapes and cleaning Inkscape layers."""
    return {
        "align_bg": True,
        "align_badge": True,
        "align_glyph": True,
        "rename_layer_ids": True,
        "rename_layer_labels": True,
        "delete_tmp_layer": True,
    }
