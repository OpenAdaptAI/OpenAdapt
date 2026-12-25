"""Track 1A fixture: tidy up the layers and shapes of a synthetic SVG icon.

The same drawing can be saved in several ways. Inkscape may move a shape by changing its
coordinates or by adding a transform, and may keep a colour in `fill` or in `style`. So
read() reports where each shape ends up on the page and how it looks, not the SVG text.
"""

from __future__ import annotations

import hashlib
import math
import random
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

FILE = "icon_set.svg"
SIZE = 128
SVG = "{http://www.w3.org/2000/svg}"
INK = "{http://www.inkscape.org/namespaces/inkscape}"
MAX_BYTES = 1_000_000

ET.register_namespace("", SVG[1:-1])
ET.register_namespace("inkscape", INK[1:-1])

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
# Elements that draw nothing themselves.
SILENT = {SVG + tag for tag in ("defs", "metadata", "title", "desc")}
# Not modelled below, so any other value than these makes the shape count as changed.
EFFECTS = {
    "clip-path": "none",
    "mask": "none",
    "filter": "none",
    "mix-blend-mode": "normal",
    "marker": "none",
    "marker-start": "none",
    "marker-mid": "none",
    "marker-end": "none",
}
# As CSS, these would override the attributes that read() measures.
CSS_GEOMETRY = (
    "transform translate rotate scale x y cx cy r rx ry width height points d".split()
)
CONDITIONS = ("systemLanguage", "requiredFeatures", "requiredExtensions")


class _PlainTree(ET.TreeBuilder):
    """Refuse documents whose look depends on entities or on an outside stylesheet."""

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("a document type is not allowed")

    def pi(self, target: str, text: str | None = None) -> None:
        if target.split()[0] == "xml-stylesheet":
            raise ValueError("an outside stylesheet is not allowed")


def _number(text: str) -> float:
    match = re.fullmatch(rf"\s*({NUMBER})(?:px)?\s*", text)
    if not match or not math.isfinite(value := float(match[1])):
        raise ValueError(f"unsupported number {text!r}")
    return value


def _numbers(text: str) -> list[float]:
    if re.sub(NUMBER, "", text).strip(" ,\t\r\n"):
        raise ValueError(f"unsupported number list {text!r}")
    return [_number(part) for part in re.findall(NUMBER, text)]


def _multiply(m: Matrix, n: Matrix) -> Matrix:
    a, b, c, d, e, f = m
    g, h, i, j, k, l_ = n
    return (
        a * g + c * h,
        b * g + d * h,
        a * i + c * j,
        b * i + d * j,
        a * k + c * l_ + e,
        b * k + d * l_ + f,
    )


def _transform(text: str) -> Matrix:
    """Read an SVG transform list (SVG 1.1, section 7.6)."""
    step = r"(\w+)\s*\(([^()]*)\)"
    if re.sub(step, "", text).strip(" ,\t\r\n"):
        raise ValueError(f"unsupported transform {text!r}")
    result = IDENTITY
    for kind, inside in re.findall(step, text):
        v = _numbers(inside)
        if kind == "matrix" and len(v) == 6:
            part = (v[0], v[1], v[2], v[3], v[4], v[5])
        elif kind == "translate" and len(v) in (1, 2):
            part = (1.0, 0.0, 0.0, 1.0, v[0], v[1] if len(v) == 2 else 0.0)
        elif kind == "scale" and len(v) in (1, 2):
            part = (v[0], 0.0, 0.0, v[-1], 0.0, 0.0)
        elif kind == "rotate" and len(v) in (1, 3):
            cos, sin = math.cos(math.radians(v[0])), math.sin(math.radians(v[0]))
            x, y = v[1:] if len(v) == 3 else (0.0, 0.0)
            part = (
                cos,
                sin,
                -sin,
                cos,
                x - cos * x + sin * y,
                y - sin * x - cos * y,
            )
        elif kind == "skewX" and len(v) == 1:
            part = (1.0, 0.0, math.tan(math.radians(v[0])), 1.0, 0.0, 0.0)
        elif kind == "skewY" and len(v) == 1:
            part = (1.0, math.tan(math.radians(v[0])), 0.0, 1.0, 0.0, 0.0)
        else:
            raise ValueError(f"unsupported transform {kind}")
        result = _multiply(result, part)
    return result


def _color(text: str) -> str:
    """Write #abc, #aabbcc and rgb(170, 187, 204) the same way. Keep anything else."""
    text = text.strip().lower()
    if match := re.fullmatch(r"#([0-9a-f])([0-9a-f])([0-9a-f])", text):
        return "#" + "".join(c * 2 for c in match.groups())
    if match := re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", text):
        return "#" + "".join(f"{min(int(v), 255):02x}" for v in match.groups())
    return text


def _style(element: ET.Element) -> dict[str, str]:
    """The properties set on one element. `style` wins over plain attributes."""
    names = ("fill", "stroke", "opacity", "fill-opacity", "display", "visibility")
    found = {n: element.attrib[n] for n in (*names, *EFFECTS) if n in element.attrib}
    for part in element.get("style", "").split(";"):
        name, colon, value = part.partition(":")
        if colon:
            found[name.strip().lower()] = value.strip()
    return found


def _look(chain: list[ET.Element]) -> dict[str, object]:
    """How a shape is painted, from the page down to the shape itself."""
    inherited = {"fill": "#000000", "stroke": "none", "fill-opacity": "1"}
    inherited["visibility"] = "visible"
    opacity, shown, effects = 1.0, True, []
    for element in chain:
        style = _style(element)
        inherited.update({k: v for k, v in style.items() if k in inherited})
        opacity *= _number(style.get("opacity", "1"))
        shown = shown and style.get("display") != "none"
        effects += [k for k, v in EFFECTS.items() if style.get(k, v) != v]
        effects += [k for k in CSS_GEOMETRY if k in style]
        effects += [k for k in CONDITIONS if k in element.attrib]
    return {
        "fill": _color(inherited["fill"]),
        "stroke": _color(inherited["stroke"]),
        "opacity": round(opacity * _number(inherited["fill-opacity"]), 3),
        "shown": shown and inherited["visibility"] == "visible",
        "effects": sorted(set(effects)),
    }


def _describe_shape(chain: list[ET.Element]) -> dict[str, object]:
    """Facts about one shape, in page coordinates."""
    shape = chain[-1]
    matrix = IDENTITY
    for element in chain[1:]:
        matrix = _multiply(matrix, _transform(element.get("transform", "")))
    a, b, c, d, e, f = matrix

    def get(name: str) -> float:
        return _number(shape.get(name, "0"))

    kind = shape.tag.removeprefix(SVG)
    radius = corner_radius = 0.0
    if kind in ("circle", "ellipse"):
        rx, ry = (get("r"),) * 2 if kind == "circle" else (get("rx"), get("ry"))
        # Still a round circle after the transform, or squashed into an ellipse?
        u, v = (a * rx, b * rx), (c * ry, d * ry)
        radius = math.hypot(*u)
        round_enough = abs(radius - math.hypot(*v)) < 0.01 and abs(
            u[0] * v[0] + u[1] * v[1]
        ) < 0.01 * max(radius, 1.0)
        kind = "circle" if round_enough else "ellipse"
        points = [(get("cx"), get("cy"))]
    elif kind == "rect":
        x, y, w, h = get("x"), get("y"), get("width"), get("height")
        points = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        corner_radius = max(get("rx"), get("ry"))
    else:
        flat = _numbers(shape.get("points", ""))
        if not flat or len(flat) % 2:
            raise ValueError("unsupported polygon points")
        points = list(zip(flat[::2], flat[1::2], strict=True))

    page = [(a * x + c * y + e, b * x + d * y + f) for x, y in points]
    xs, ys = [p[0] for p in page], [p[1] for p in page]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    return {
        "kind": kind,
        "center": [round(cx, 3), round(cy, 3)],
        "radius": round(radius, 3),
        "corner_radius": round(corner_radius, 3),
        "outline": []
        if kind in ("circle", "ellipse")
        else [[round(x - cx, 3), round(y - cy, 3)] for x, y in page],
        **_look(chain),
    }


def _describe_svg(data: bytes) -> dict[str, object]:
    """Facts about the drawing. `extra` lists everything the task does not expect."""
    if len(data) > MAX_BYTES:
        raise ValueError("the file is too large")
    root = ET.fromstring(data, parser=ET.XMLParser(target=_PlainTree()))
    if root.tag != SVG + "svg":
        raise ValueError("not an SVG file")
    width = _number(root.get("width", ""))
    height = _number(root.get("height", ""))
    view = _numbers(root.get("viewBox", f"0 0 {width} {height}"))

    extra = []
    if "transform" in root.attrib:
        extra.append("page transform")
    for element in root.iter():
        name = str(element.tag).removeprefix(SVG)
        if name == "style" and (element.text or "").strip():
            extra.append("stylesheet")
        if name == "script":
            extra.append("script")

    layers = []
    for child in root:
        if not child.tag.startswith(SVG) or child.tag in SILENT:
            continue  # Inkscape's own settings, or nothing that is drawn.
        if child.tag == SVG + "style":
            continue
        if child.tag != SVG + "g" or child.get(INK + "groupmode") != "layer":
            extra.append("not on a layer: " + child.tag.removeprefix(SVG))
            continue
        shapes = []
        for item in child:
            if not item.tag.startswith(SVG) or item.tag in SILENT:
                continue
            kind = item.tag.removeprefix(SVG)
            if kind not in ("circle", "ellipse", "rect", "polygon"):
                extra.append(f"unexpected {kind}")
                continue
            shapes.append(_describe_shape([root, child, item]))
            for inner in item:  # An animation, for example.
                if inner.tag.startswith(SVG) and inner.tag not in SILENT:
                    extra.append(f"inside a shape: {inner.tag.removeprefix(SVG)}")
        layers.append({"name": child.get(INK + "label", ""), "shapes": shapes})
    return {"canvas": [width, height, *view], "layers": layers, "extra": extra}


def _hexagon(cx: float, cy: float, radius: float) -> str:
    corners = (
        (
            cx + radius * math.cos(math.radians(60 * i)),
            cy + radius * math.sin(math.radians(60 * i)),
        )
        for i in range(6)
    )
    return " ".join(f"{x:.3f},{y:.3f}" for x, y in corners)


def _draw_icon(seed: int) -> str:
    """Three shapes away from their goals, on layers with leftover names."""
    rng = random.Random(f"icon:{seed}")

    def off(goal: int) -> int:
        return goal + rng.choice((-1, 1)) * rng.randint(4, 14)

    def color(low: int, high: int) -> str:
        return "#" + "".join(f"{rng.randint(low, high):02x}" for _ in range(3))

    shapes = (
        f'<rect x="{off(64) - 48}" y="{off(64) - 48}" width="96" height="96" '
        f'fill="{color(190, 245)}"/>',
        f'<circle cx="{off(96)}" cy="{off(32)}" r="14" fill="{color(90, 160)}"/>',
        f'<polygon points="{_hexagon(off(56), off(72), 24)}" fill="{color(10, 70)}"/>',
    )
    layers = [
        f'  <g inkscape:groupmode="layer" id="layer{i}" inkscape:label="layer{i}">\n'
        f"    {shape}\n  </g>\n"
        for i, shape in enumerate(shapes, start=1)
    ]
    layers.append(
        '  <g inkscape:groupmode="layer" id="layer_tmp" inkscape:label="layer_tmp"/>\n'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="{SVG[1:-1]}" xmlns:inkscape="{INK[1:-1]}" '
        f'width="{SIZE}" height="{SIZE}" viewBox="0 0 {SIZE} {SIZE}">\n'
        + "".join(layers)
        + "</svg>\n"
    )


def _move_to(shape: ET.Element, x: float, y: float) -> None:
    """Move a shape's centre by changing its own coordinates."""
    if shape.tag == SVG + "circle":
        shape.set("cx", f"{x:g}")
        shape.set("cy", f"{y:g}")
    elif shape.tag == SVG + "rect":
        shape.set("x", f"{x - float(shape.attrib['width']) / 2:g}")
        shape.set("y", f"{y - float(shape.attrib['height']) / 2:g}")
    else:
        flat = _numbers(shape.attrib["points"])
        xs, ys = flat[::2], flat[1::2]
        dx, dy = x - (min(xs) + max(xs)) / 2, y - (min(ys) + max(ys)) / 2
        moved = zip(xs, ys, strict=True)
        shape.set("points", " ".join(f"{a + dx:.3f},{b + dy:.3f}" for a, b in moved))


class InkscapeIconFile:
    """A temporary folder holding one icon file."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_inkscape_icon_")
        self.root = Path(self.sandbox.name)
        (self.root / FILE).write_text(_draw_icon(seed), encoding="utf-8", newline="\n")
        return {"file": str(self.root / FILE), "seed": seed}, {}

    def read(self) -> dict | None:
        """Describe every file in the folder, so an extra file is visible too."""
        files: dict[str, dict] = {}
        try:
            for path in sorted(self.root.rglob("*")):
                name = path.relative_to(self.root).as_posix()
                if path.is_dir():
                    files[name + "/"] = {}
                    continue
                data = path.read_bytes()
                if name != FILE:
                    files[name] = {"sha256": hashlib.sha256(data).hexdigest()}
                    continue
                try:
                    files[name] = _describe_svg(data)
                except (ValueError, ET.ParseError, LookupError) as exc:
                    files[name] = {"error": str(exc)}
        except OSError:
            return None
        return {"files": files}

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        """Edit the icon. Wrong actions ask for a wrong edit, or plant a `mistake`."""
        path, mistake = self.root / FILE, action.get("mistake")
        tree = ET.parse(path)
        root = tree.getroot()
        by_id = {layer.get("id"): layer for layer in root}
        for layer_id, edit in action["layers"].items():
            layer = by_id[layer_id]
            layer.set(
                "id" if mistake == "only_ids_renamed" else INK + "label", edit["name"]
            )
            if "center" in edit:
                _move_to(layer[0], *edit["center"])
            for name, value in edit.get("set", {}).items():
                layer[0].set(name, value)
            if mistake == "extra_shape" and layer_id == "layer2":
                copy = ET.SubElement(layer, SVG + "circle", layer[0].attrib)
                copy.set("r", "4")
            if mistake == "shape_deleted" and layer_id == "layer3":
                layer.remove(layer[0])
        for layer_id in action["delete"]:
            root.remove(by_id[layer_id])
        if mistake == "layers_reordered":
            root[:] = reversed(root)
        tree.write(path, encoding="utf-8", xml_declaration=True)
        if mistake == "extra_file":
            (self.root / "icon_set_copy.svg").write_bytes(path.read_bytes())
        return self.read(), True, {}


TARGETS = {"inkscape_icon_file": InkscapeIconFile}

SOLUTION = {
    "layers": {
        "layer1": {"name": "background", "center": [64, 64]},
        "layer2": {"name": "badge", "center": [96, 32]},
        "layer3": {"name": "glyph", "center": [56, 72]},
    },
    "delete": ["layer_tmp"],
}


def _but(layer_id: str, **changes: object) -> dict:
    """The solution with one layer's edit changed."""
    layers = {**SOLUTION["layers"]}
    layers[layer_id] = {**layers[layer_id], **changes}
    return {**SOLUTION, "layers": layers}


# Every one of these must be rejected by verify.py.
WRONG_ACTIONS = [
    # Renamed and deleted, but no shape was moved.
    {
        **SOLUTION,
        "layers": {k: {"name": v["name"]} for k, v in SOLUTION["layers"].items()},
    },
    {**SOLUTION, "delete": []},
    # Two layer names swapped.
    {
        **SOLUTION,
        "layers": {
            **SOLUTION["layers"],
            "layer2": {"name": "glyph", "center": [96, 32]},
            "layer3": {"name": "badge", "center": [56, 72]},
        },
    },
    {**SOLUTION, "mistake": "only_ids_renamed"},
    # The badge's corner, not its centre, is at the goal.
    _but("layer2", center=[110, 46]),
    _but("layer3", center=[57, 72]),
    _but("layer2", set={"r": "15"}),
    _but("layer3", set={"transform": "rotate(30 56 72)"}),
    _but("layer1", set={"fill": "#ffffff"}),
    _but("layer3", set={"style": "display:none"}),
    # Right coordinates, then moved a second time by a transform.
    _but("layer1", set={"transform": "translate(6,0)"}),
    {**SOLUTION, "mistake": "extra_shape"},
    {**SOLUTION, "mistake": "shape_deleted"},
    {**SOLUTION, "mistake": "layers_reordered"},
    {**SOLUTION, "mistake": "extra_file"},
]


def policy(observation: dict, info: dict) -> dict:
    """Reference solution used by the gate."""
    return SOLUTION
