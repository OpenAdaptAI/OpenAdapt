"""Track 1A fixture: resize four synthetic images and export them as PNG thumbnails.

Standard library only, because the Commons gate installs no image package. The small PNG
reader below accepts what GIMP writes for these images: 8-bit RGB or RGBA, not interlaced.
"""

from __future__ import annotations

import hashlib
import random
import struct
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

SOURCE_SIZE = 1024
GRID = 16  # Each image is summarised as GRID x GRID average colours.
EXPORT_DIR = "exports"
CHANNELS = {"asset_01.png": 3, "asset_02.png": 4, "asset_03.png": 3, "asset_04.png": 4}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def encode_png(width: int, height: int, channels: int, rows: list[bytes]) -> bytes:
    """Write an 8-bit RGB or RGBA PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(
        ">IIBBBBB", width, height, 8, 2 if channels == 3 else 6, 0, 0, 0
    )
    pixels = zlib.compress(b"".join(b"\0" + row for row in rows), 6)
    return (
        PNG_SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )


def _unfilter(kind: int, line: bytearray, above: bytes, step: int) -> bytes:
    """Undo one PNG row filter (PNG specification, section 9)."""
    if kind > 4:
        raise ValueError(f"unknown PNG filter {kind}")
    if kind == 0:
        return bytes(line)
    for i in range(len(line)):
        left = line[i - step] if i >= step else 0
        up = above[i]
        if kind == 1:
            guess = left
        elif kind == 2:
            guess = up
        elif kind == 3:
            guess = (left + up) // 2
        else:
            corner = above[i - step] if i >= step else 0
            estimate = left + up - corner
            guess = min((left, up, corner), key=lambda value: abs(estimate - value))
        line[i] = (line[i] + guess) & 255
    return bytes(line)


def decode_png(data: bytes) -> tuple[int, int, int, list[bytes]]:
    """Return width, height, channels and rows. Raise ValueError for anything else."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG file")
    header = None
    packed = b""
    ended = False
    at = len(PNG_SIGNATURE)
    while at + 12 <= len(data) and not ended:
        length = struct.unpack(">I", data[at : at + 4])[0]
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        checksum = data[at + 8 + length : at + 12 + length]
        if checksum != struct.pack(">I", zlib.crc32(kind + body)):
            raise ValueError("damaged PNG chunk")
        if kind == b"IHDR" and length == 13:
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            packed += body
        ended = kind == b"IEND"
        at += 12 + length
    if header is None or not ended:
        raise ValueError("incomplete PNG")
    width, height, depth, color, _, _, interlace = header
    if depth != 8 or color not in (2, 6) or interlace:
        raise ValueError("not an 8-bit, non-interlaced RGB or RGBA PNG")
    if not 0 < width <= 4096 or not 0 < height <= 4096:
        raise ValueError("unexpected image size")
    channels = 3 if color == 2 else 4
    stride = width * channels
    expected = height * (stride + 1)
    unpacker = zlib.decompressobj()
    try:
        raw = unpacker.decompress(packed, expected + 1)
    except zlib.error as exc:
        raise ValueError("damaged PNG pixels") from exc
    if len(raw) != expected:
        raise ValueError("wrong amount of PNG pixel data")
    rows: list[bytes] = []
    above = bytes(stride)
    for start in range(0, expected, stride + 1):
        line = bytearray(raw[start + 1 : start + 1 + stride])
        above = _unfilter(raw[start], line, above, channels)
        rows.append(above)
    return width, height, channels, rows


def _average_colors(
    width: int, height: int, channels: int, rows: list[bytes]
) -> list[list[int]]:
    """Average colour of each cell, row by row. Resizing barely changes these numbers."""
    cells = []
    for gy in range(GRID):
        band = rows[gy * height // GRID : (gy + 1) * height // GRID]
        for gx in range(GRID):
            first = gx * width // GRID * channels
            last = (gx + 1) * width // GRID * channels
            joined = b"".join(row[first:last] for row in band)
            count = max(1, len(joined) // channels)
            cells.append(
                [round(sum(joined[c::channels]) / count) for c in range(channels)]
            )
    return cells


def _describe(path: Path) -> dict[str, object]:
    """Facts about one file, read from its bytes and never from its name."""
    data = path.read_bytes()
    facts: dict[str, object] = {"sha256": hashlib.sha256(data).hexdigest()}
    try:
        width, height, channels, rows = decode_png(data)
    except ValueError as exc:
        facts["error"] = str(exc)
        return facts
    facts.update(width=width, height=height, channels=channels)
    if width >= GRID and height >= GRID:
        facts["colors"] = _average_colors(width, height, channels, rows)
    return facts


def _draw_source(seed: int, name: str) -> bytes:
    """Draw a solid background, two rectangles and a disc, all chosen by the seed."""
    rng = random.Random(f"{seed}:{name}")
    channels = CHANNELS[name]

    def color(low: int, high: int, alpha: int) -> bytes:
        return bytes([rng.randint(low, high) for _ in range(3)] + [alpha])[:channels]

    background = color(170, 245, 128)
    shapes = []
    for _ in range(2):
        x, y = rng.randint(40, 560), rng.randint(40, 560)
        shapes.append(
            (
                x,
                y,
                x + rng.randint(150, 400),
                y + rng.randint(150, 400),
                color(10, 140, 255),
            )
        )
    cx, cy, radius = rng.randint(300, 724), rng.randint(300, 724), rng.randint(90, 220)
    disc = color(10, 140, 255)
    rows = []
    for y in range(SOURCE_SIZE):
        row = bytearray(background * SOURCE_SIZE)
        for x0, y0, x1, y1, fill in shapes:
            if y0 <= y < y1:
                row[x0 * channels : x1 * channels] = fill * (x1 - x0)
        if abs(y - cy) <= radius:
            half = int((radius**2 - (y - cy) ** 2) ** 0.5)
            row[(cx - half) * channels : (cx + half) * channels] = disc * (2 * half)
        rows.append(bytes(row))
    return encode_png(SOURCE_SIZE, SOURCE_SIZE, channels, rows)


def _shrink(rows: list[bytes], channels: int, size: int) -> list[bytes]:
    """Resize a source image by averaging square blocks of pixels."""
    block = SOURCE_SIZE // size
    area = block * block
    out = []
    for y in range(0, SOURCE_SIZE, block):
        line = bytearray(size * channels)
        for c in range(channels):
            parts = [
                row[c + channels * k :: channels * block]
                for row in rows[y : y + block]
                for k in range(block)
            ]
            line[c::channels] = bytes(
                total // area for total in map(sum, zip(*parts, strict=True))
            )
        out.append(bytes(line))
    return out


class GimpThumbnailFolder:
    """A temporary folder holding the source images and an empty exports folder."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_gimp_thumbs_")
        self.root = Path(self.sandbox.name)
        (self.root / EXPORT_DIR).mkdir()
        for name in CHANNELS:
            (self.root / name).write_bytes(_draw_source(seed, name))
        return {"folder": str(self.root), "sources": sorted(CHANNELS), "seed": seed}, {}

    def read(self) -> dict | None:
        """Describe every file in the folder, so an unrequested change is visible too."""
        try:
            files = {
                path.relative_to(self.root).as_posix(): _describe(path)
                for path in sorted(self.root.rglob("*"))
                if path.is_file()
            }
        except OSError:
            return None
        return {"files": files}

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        """Export thumbnails. `mistake` plants one deliberate error for the gate."""
        size, mistake = action["size"], action.get("mistake")
        exports = self.root / EXPORT_DIR
        names = sorted(CHANNELS)
        for name in names[:-1] if mistake == "missing_file" else names:
            source = name
            if mistake == "wrong_picture":
                # The other image with the same channels, so only the colours can tell.
                source = names[(names.index(name) + 2) % len(names)]
            _, _, channels, rows = decode_png((self.root / source).read_bytes())
            small = _shrink(rows, channels, size)
            if mistake == "blank":
                small = [bytes(len(row)) for row in small]
            if mistake == "drop_alpha" and channels == 4:
                small = [
                    bytes(v for i, v in enumerate(row) if i % 4 != 3) for row in small
                ]
                channels = 3
            data = encode_png(size, size, channels, small)
            if mistake == "jpeg_as_png":
                # Only the JPEG file signature matters here: the content is not a PNG.
                data = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + data
            folder = self.root if mistake == "overwrite_originals" else exports
            (folder / name).write_bytes(data)
            if mistake == "also_change_original":
                (self.root / name).write_bytes(data)
        if mistake == "extra_file":
            (exports / "asset_01_copy.png").write_bytes(
                (exports / names[0]).read_bytes()
            )
        return self.read(), True, {}


TARGETS = {"gimp_thumbnail_folder": GimpThumbnailFolder}

# Every one of these must be rejected by verify.py.
WRONG_ACTIONS = [
    {"size": 512},
    {"size": 256, "mistake": "jpeg_as_png"},
    {"size": 256, "mistake": "missing_file"},
    {"size": 256, "mistake": "overwrite_originals"},
    {"size": 256, "mistake": "also_change_original"},
    {"size": 256, "mistake": "drop_alpha"},
    {"size": 256, "mistake": "blank"},
    {"size": 256, "mistake": "wrong_picture"},
    {"size": 256, "mistake": "extra_file"},
]


def policy(observation: dict, info: dict) -> dict:
    """Reference solution used by the gate."""
    return {"size": 256}
