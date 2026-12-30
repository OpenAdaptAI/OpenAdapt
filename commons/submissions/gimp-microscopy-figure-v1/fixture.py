"""Synthetic microscopy PNGs and offline GIMP-style composition fixture.

The standard-library PNG codec follows the approach used by OpenAdapt's
gimp-batch-thumbnail-export-v1 fixture (MIT). No real biological images.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import struct
import zlib
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

SIGNATURE = b"\x89PNG\r\n\x1a\n"
PANEL_W, PANEL_H = 112, 88
W, H = 264, 280
WHITE, BLACK = b"\xff\xff\xff", b"\x00\x00\x00"


def encode_png(width, height, rows, channels=3):
    def chunk(kind, body):
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(
        ">IIBBBBB", width, height, 8, 2 if channels == 3 else 6, 0, 0, 0
    )
    return (
        SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + r for r in rows)))
        + chunk(b"IEND", b"")
    )


def decode_png(data):
    """Decode ordinary 8-bit RGB/opaque RGBA, validating chunks and filters."""
    if not data.startswith(SIGNATURE):
        raise ValueError("Not PNG")
    at, header, packed, ended = 8, None, [], False
    while at + 12 <= len(data):
        size = struct.unpack_from(">I", data, at)[0]
        kind = data[at + 4 : at + 8]
        end = at + 8 + size
        if end + 4 > len(data):
            raise ValueError("Truncated chunk")
        body = data[at + 8 : end]
        if struct.unpack_from(">I", data, end)[0] != zlib.crc32(kind + body):
            raise ValueError("Chunk CRC")
        if kind == b"IHDR":
            if header is not None or at != 8 or size != 13:
                raise ValueError("Invalid header")
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            packed.append(body)
        elif kind == b"IEND":
            if size or end + 4 != len(data):
                raise ValueError("Invalid end")
            ended = True
            break
        elif kind == b"tRNS":
            raise ValueError("Transparent figure")
        elif kind not in {b"PLTE"} and kind[:1].isupper():
            raise ValueError("Unknown critical chunk")
        at = end + 4
    if not ended or header is None or not packed:
        raise ValueError("Incomplete PNG")
    width, height, depth, color, compression, filter_method, interlace = header
    if (
        depth != 8
        or color not in (2, 6)
        or compression
        or filter_method
        or interlace
        or not (0 < width <= 1024 and 0 < height <= 1024)
    ):
        raise ValueError("Unsupported PNG")
    channels = 3 if color == 2 else 4
    stride = width * channels
    expected = height * (stride + 1)
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(b"".join(packed), expected + 1)
    except zlib.error as exc:
        raise ValueError("Invalid PNG data") from exc
    if len(raw) != expected or not decompressor.eof or decompressor.unused_data:
        raise ValueError("Length mismatch")
    rows = []
    above = bytes(stride)
    for offset in range(0, expected, stride + 1):
        kind = raw[offset]
        line = bytearray(raw[offset + 1 : offset + 1 + stride])
        if kind > 4:
            raise ValueError("Invalid filter")
        if kind:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = above[i]
                corner = above[i - channels] if i >= channels else 0
                if kind == 1:
                    estimate = left
                elif kind == 2:
                    estimate = up
                elif kind == 3:
                    estimate = (left + up) // 2
                else:
                    p = left + up - corner
                    estimate = min((left, up, corner), key=lambda v: abs(p - v))
                line[i] = (line[i] + estimate) & 255
        above = bytes(line)
        if channels == 4:
            if any(a != 255 for a in line[3::4]):
                raise ValueError("Transparent figure")
            rgb = bytearray(width * 3)
            for c in range(3):
                rgb[c::3] = line[c::4]
            rows.append(bytes(rgb))
        else:
            rows.append(above)
    return width, height, rows


def description(path):
    data = path.read_bytes()
    result = {"sha256": hashlib.sha256(data).hexdigest()}
    try:
        width, height, rows = decode_png(data)
        result.update(width=width, height=height, rows=[row.hex() for row in rows])
    except ValueError:
        result["invalid"] = True
    return result


# Small supplied bitmap label assets. They avoid platform-font dependencies.
GLYPHS = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    " ": ("00000",) * 7,
    "µ": ("00000", "00000", "10001", "10001", "10011", "11101", "10000"),
    "m": ("00000", "00000", "11010", "10101", "10101", "10101", "10101"),
}


def glyph_image(text):
    width, height = len(text) * 6 + 2, 9
    rows = [bytearray(WHITE * width) for _ in range(height)]
    for i, char in enumerate(text):
        for y, line in enumerate(GLYPHS[char], 1):
            for x, bit in enumerate(line, 1 + i * 6):
                if bit == "1":
                    rows[y][x * 3 : x * 3 + 3] = BLACK
    return encode_png(width, height, [bytes(row) for row in rows])


def microscopy(seed, name):
    """Procedurally generated fluorescent-looking cells, not empirical data."""
    rng = random.Random(f"{seed}:{name}")
    spots = [
        (
            rng.uniform(8, PANEL_W - 8),
            rng.uniform(8, PANEL_H - 8),
            rng.uniform(3.0, 9.0),
            rng.uniform(30, 140),
        )
        for _ in range(12)
    ]
    channel = rng.randrange(3)
    rows = []
    for y in range(PANEL_H):
        row = bytearray()
        for x in range(PANEL_W):
            signal = sum(
                strength * math.exp(-((x - cx) ** 2 + (y - cy) ** 2) / (2 * radius**2))
                for cx, cy, radius, strength in spots
            )
            intensity = min(245, round(8 + signal + rng.randrange(12)))
            rgb = [intensity // 3] * 3
            rgb[channel] = intensity
            row.extend(rgb)
        rows.append(bytes(row))
    return encode_png(PANEL_W, PANEL_H, rows)


def figure_inputs(seed):
    rng = random.Random(seed)
    images = [f"field-{n}.png" for n in range(1, 5)]
    rng.shuffle(images)
    positions = [(12, 28), (140, 28), (12, 160), (140, 160)]
    panels = [
        {
            "panel": label,
            "source": source,
            "label": f"label-{label}.png",
            "x": x,
            "y": y,
        }
        for label, source, (x, y) in zip("ABCD", images, positions, strict=True)
    ]
    calibrations = ["0.5", "0.4", "0.8", "1.0"]
    rng.shuffle(calibrations)
    plan = {"panels": panels, "caption": "scale-20um.png", "scale_um": 20}
    calibration = {
        name: {"micrometres_per_pixel": factor}
        for name, factor in zip(images, calibrations, strict=True)
    }
    return plan, calibration


class FigureTarget:
    sandbox = None

    def close(self):
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed):
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_microscopy_")
        self.root = Path(self.sandbox.name)
        (self.root / "exports").mkdir()
        plan, calibration = figure_inputs(seed)
        for name in calibration:
            (self.root / name).write_bytes(microscopy(seed, name))
        for label in "ABCD":
            (self.root / f"label-{label}.png").write_bytes(glyph_image(label))
        (self.root / "scale-20um.png").write_bytes(glyph_image("20 µm"))
        (self.root / "figure_plan.json").write_text(json.dumps(plan), encoding="utf-8")
        (self.root / "acquisition_calibration.json").write_text(
            json.dumps(calibration), encoding="utf-8"
        )
        return {"folder": str(self.root), "plan": plan, "calibration": calibration}, {}

    def read(self):
        try:
            facts = {}
            for path in sorted(self.root.rglob("*")):
                if path.is_symlink():
                    return None
                if not path.is_file():
                    continue
                key = path.relative_to(self.root).as_posix()
                if path.suffix == ".png":
                    facts[key] = description(path)
                else:
                    data = path.read_bytes()
                    record = {"sha256": hashlib.sha256(data).hexdigest()}
                    if path.suffix == ".json":
                        record["data"] = json.loads(data)
                    facts[key] = record
            return {"files": facts}
        except (OSError, ValueError, UnicodeError):
            return None

    def _workspace_path(self, name, *, export=False):
        """Resolve only flat fixture inputs or files in the exports folder."""
        if not isinstance(name, str) or "\\" in name:
            raise ValueError("Invalid workspace filename")
        relative = Path(name)
        parts = relative.parts
        if (
            relative.is_absolute()
            or name != relative.as_posix()
            or any(part in (".", "..") for part in parts)
            or (export and (len(parts) != 2 or parts[0] != "exports"))
            or (not export and len(parts) != 1)
        ):
            raise ValueError("Filename outside the requested workspace area")
        root = self.root.resolve()
        path = root / relative
        if (
            not path.resolve().is_relative_to(root)
            or path.is_symlink()
            or (export and path.parent.is_symlink())
            or (not export and not path.is_file())
        ):
            raise ValueError("Invalid workspace path")
        return path

    @staticmethod
    def _integer(value, lower, upper):
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError("Integer outside permitted bounds")
        return value

    @classmethod
    def _rgb(cls, value):
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("Expected a three-channel RGB color")
        return bytes(cls._integer(item, 0, 255) for item in value)

    @classmethod
    def _box(cls, op, canvas_width, canvas_height, width, height):
        x = cls._integer(op["x"], 0, canvas_width - 1)
        y = cls._integer(op["y"], 0, canvas_height - 1)
        if x + width > canvas_width or y + height > canvas_height:
            raise ValueError("Drawing operation outside canvas")
        return x, y

    @staticmethod
    def _list(value, upper, *, nonempty=False):
        if (
            not isinstance(value, list)
            or len(value) > upper
            or (nonempty and not value)
        ):
            raise ValueError("Invalid operation list")
        return value

    @staticmethod
    def _keys(value, keys):
        if not isinstance(value, dict) or set(value) != set(keys):
            raise ValueError("Missing or unexpected action fields")

    @staticmethod
    def _hex_bytes(value):
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError("Invalid fixture byte payload")
        return bytes.fromhex(value)

    def _prepare_writes(self, action):
        """Render explicit commands in memory; never infer a layout or scale."""
        self._keys(action, ("canvas", "commands", "exports", "input_edits"))
        spec = action["canvas"]
        self._keys(spec, ("width", "height", "background"))
        width = self._integer(spec["width"], 1, 1024)
        height = self._integer(spec["height"], 1, 1024)
        background = self._rgb(spec["background"])
        canvas = [bytearray(background * width) for _ in range(height)]

        for op in self._list(action["commands"], 64, nonempty=True):
            if not isinstance(op, dict):
                raise ValueError("Invalid drawing command")
            if op.get("op") == "paste":
                self._keys(op, ("op", "source", "x", "y"))
                source = self._workspace_path(op["source"])
                if source.suffix != ".png":
                    raise ValueError("Paste source must be PNG")
                iw, ih, rows = decode_png(source.read_bytes())
                x, y = self._box(op, width, height, iw, ih)
                for iy, row in enumerate(rows):
                    canvas[y + iy][x * 3 : (x + iw) * 3] = row
            elif op.get("op") == "rectangle":
                self._keys(op, ("op", "x", "y", "width", "height", "color"))
                iw = self._integer(op["width"], 1, width)
                ih = self._integer(op["height"], 1, height)
                x, y = self._box(op, width, height, iw, ih)
                color = self._rgb(op["color"])
                for row in canvas[y : y + ih]:
                    row[x * 3 : (x + iw) * 3] = color * iw
            else:
                raise ValueError("Unknown drawing operation")

        # Explicit file edits are available to exercise source-preservation
        # failures. The successful policy never edits inputs.
        writes = {}
        for edit in self._list(action["input_edits"], 12):
            self._keys(edit, ("path", "mode", "data_hex"))
            path = self._workspace_path(edit["path"])
            if path.suffix not in {".png", ".json"} or path in writes:
                raise ValueError("Invalid or duplicate input edit")
            data = self._hex_bytes(edit["data_hex"])
            if edit["mode"] == "append":
                data = path.read_bytes() + data
            elif edit["mode"] != "replace":
                raise ValueError("Unknown input edit mode")
            writes[path] = data

        for spec in self._list(action["exports"], 4, nonempty=True):
            if not isinstance(spec, dict):
                raise ValueError("Invalid export specification")
            path = self._workspace_path(spec["path"], export=True)
            if path in writes:
                raise ValueError("Duplicate export")
            if spec.get("format") == "png":
                self._keys(spec, ("path", "format", "channels", "alpha"))
                channels = spec["channels"]
                if type(channels) is not int or channels not in (3, 4):
                    raise ValueError("Unsupported export channels")
                if channels == 3:
                    if spec["alpha"] is not None:
                        raise ValueError("RGB export has no alpha channel")
                    rows = [bytes(row) for row in canvas]
                else:
                    alpha = self._integer(spec["alpha"], 0, 255)
                    rows = []
                    for row in canvas:
                        line = bytearray(width * 4)
                        for c in range(3):
                            line[c::4] = row[c::3]
                        line[3::4] = bytes([alpha]) * width
                        rows.append(bytes(line))
                data = encode_png(width, height, rows, channels=channels)
            elif spec.get("format") == "raw":
                # A non-PNG export is a genuine persisted wrong state.
                self._keys(spec, ("path", "format", "data_hex"))
                data = self._hex_bytes(spec["data_hex"])
            else:
                raise ValueError("Unsupported export format")
            writes[path] = data
        return writes

    def act(self, action):
        try:
            writes = self._prepare_writes(action)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            # A malformed request creates no files and does not repair itself.
            return self.read(), True, {"action_error": str(exc)}
        try:
            for path, data in writes.items():
                path.write_bytes(data)
        except OSError as exc:
            return self.read(), False, {"action_error": str(exc)}
        return self.read(), True, {}


TARGETS = {"figure_workspace": FigureTarget}


def _paste(source, x, y):
    return {"op": "paste", "source": source, "x": x, "y": y}


def _rectangle(x, y, width, height):
    return {
        "op": "rectangle",
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "color": [0, 0, 0],
    }


def policy(observation, info):
    """Plan the complete figure from the visible plan and calibration."""
    plan, calibration = observation["plan"], observation["calibration"]
    commands = []
    for panel in plan["panels"]:
        source, x, y = panel["source"], panel["x"], panel["y"]
        bar = Fraction(plan["scale_um"]) / Fraction(
            calibration[source]["micrometres_per_pixel"]
        )
        if bar.denominator != 1 or bar <= 0:
            raise ValueError("Expected a positive integer bar width")
        commands.extend(
            [
                _paste(source, x, y),
                _paste(panel["label"], x, y - 16),
                _paste(plan["caption"], x + 60, y + 90),
                _rectangle(x, y + 92, int(bar), 4),
            ]
        )
    return {
        "canvas": {"width": W, "height": H, "background": [255, 255, 255]},
        "commands": commands,
        "exports": [
            {
                "path": "exports/figure.png",
                "format": "png",
                "channels": 3,
                "alpha": None,
            }
        ],
        "input_edits": [],
    }


def _wrong_actions():
    """Each control is a complete seed-0 action, not a flag or a delta."""
    plan, calibration = figure_inputs(0)
    baseline = policy({"plan": plan, "calibration": calibration}, {})
    cases = []
    action = deepcopy(baseline)
    for i in range(4):
        action["commands"][i * 4]["source"] = plan["panels"][(i + 1) % 4]["source"]
    cases.append(action)  # swapped panels

    action = deepcopy(baseline)
    action["commands"][0]["x"] += 1
    cases.append(action)

    action = deepcopy(baseline)
    for i in range(4):
        action["commands"][i * 4 + 1]["source"] = plan["panels"][(i + 1) % 4]["label"]
    cases.append(action)

    action = deepcopy(baseline)
    del action["commands"][2]
    cases.append(action)

    action = deepcopy(baseline)
    for i in range(4):
        action["commands"][i * 4 + 3]["width"] = 40
    cases.append(action)

    action = deepcopy(baseline)
    for i in range(4):
        action["commands"][i * 4 + 3]["y"] -= 10
    cases.append(action)

    action = deepcopy(baseline)
    for i in range(4):
        action["commands"][i * 4 + 3]["height"] = 3
    cases.append(action)

    action = deepcopy(baseline)
    action["commands"].append(_rectangle(15, 30, 1, 1))
    cases.append(action)

    action = deepcopy(baseline)
    action["commands"].append(_rectangle(0, 0, 1, 1))
    cases.append(action)

    action = deepcopy(baseline)
    action["canvas"]["width"] += 1
    cases.append(action)

    action = deepcopy(baseline)
    action["exports"][0].update(channels=4, alpha=254)
    cases.append(action)

    action = deepcopy(baseline)
    action["exports"] = [
        {"path": "exports/figure.png", "format": "raw", "data_hex": b"not a png".hex()}
    ]
    cases.append(action)

    action = deepcopy(baseline)
    action["exports"].append(
        {**action["exports"][0], "path": "exports/figure-copy.png"}
    )
    cases.append(action)

    action = deepcopy(baseline)
    action["input_edits"].append(
        {
            "path": plan["panels"][0]["source"],
            "mode": "append",
            "data_hex": b"altered".hex(),
        }
    )
    cases.append(action)

    action = deepcopy(baseline)
    action["input_edits"].append(
        {
            "path": "acquisition_calibration.json",
            "mode": "replace",
            "data_hex": b"{}".hex(),
        }
    )
    cases.append(action)
    return cases


WRONG_ACTIONS = _wrong_actions()
