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

    def act(self, action):
        mistake = action.get("mistake")
        plan = json.loads((self.root / "figure_plan.json").read_text())
        calibration = json.loads(
            (self.root / "acquisition_calibration.json").read_text()
        )
        width = W + 1 if mistake == "dimensions" else W
        canvas = [bytearray(WHITE * width) for _ in range(H)]

        def paste(name, x, y):
            iw, _, source_rows = decode_png((self.root / name).read_bytes())
            for iy, row in enumerate(source_rows):
                canvas[y + iy][x * 3 : (x + iw) * 3] = row

        for i, panel in enumerate(plan["panels"]):
            x, y = panel["x"], panel["y"]
            source = panel["source"]
            wrong_source = plan["panels"][(i + 1) % 4]["source"]
            paste(
                wrong_source if mistake == "swap_panel" else source,
                x + 1 if mistake == "shift_panel" and i == 0 else x,
                y,
            )
            paste(
                plan["panels"][(i + 1) % 4]["label"]
                if mistake == "wrong_label"
                else panel["label"],
                x,
                y - 16,
            )
            if mistake != "missing_caption" or i != 0:
                paste(plan["caption"], x + 60, y + 90)
            bar = int(
                Fraction(plan["scale_um"])
                / Fraction(calibration[source]["micrometres_per_pixel"])
            )
            if mistake == "uniform_bar":
                bar = 40
            bar_y = y + 82 if mistake == "bar_over_image" else y + 92
            thickness = 3 if mistake == "bar_thickness" else 4
            for row in canvas[bar_y : bar_y + thickness]:
                row[x * 3 : (x + bar) * 3] = BLACK * bar
        if mistake == "alter_pixel":
            canvas[30][15 * 3] ^= 1
        if mistake == "dirty_margin":
            canvas[0][0:3] = BLACK
        data = encode_png(width, H, [bytes(row) for row in canvas])
        if mistake == "transparent":
            rgba = []
            for row in canvas:
                line = bytearray()
                for i in range(0, len(row), 3):
                    line.extend(row[i : i + 3])
                    line.append(254)
                rgba.append(bytes(line))
            data = encode_png(width, H, rgba, channels=4)
        if mistake == "not_png":
            data = b"not a png"
        output = self.root / "exports" / "figure.png"
        output.write_bytes(data)
        if mistake == "extra_file":
            (self.root / "exports" / "figure-copy.png").write_bytes(data)
        if mistake == "mutate_original":
            path = self.root / plan["panels"][0]["source"]
            first = path.read_bytes()
            path.write_bytes(first + b"altered")
        if mistake == "mutate_calibration":
            path = self.root / "acquisition_calibration.json"
            path.write_text("{}")
        return self.read(), True, {}


TARGETS = {"figure_workspace": FigureTarget}
WRONG_ACTIONS = [
    {"mistake": mistake}
    for mistake in (
        "swap_panel",
        "shift_panel",
        "wrong_label",
        "missing_caption",
        "uniform_bar",
        "bar_over_image",
        "bar_thickness",
        "alter_pixel",
        "dirty_margin",
        "dimensions",
        "transparent",
        "not_png",
        "extra_file",
        "mutate_original",
        "mutate_calibration",
    )
]


def policy(observation, info):
    return {}
