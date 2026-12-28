"""Resettable banner crop task that edits a real PNG in GIMP."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import random
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

WIDTH = 640
HEIGHT = 480
BLOCK = 40  # The banner is a grid of coloured squares with 40-pixel sides.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def draw_banner(seed: int) -> list[bytes]:
    """Return the banner as rows of RGB bytes. The seed chooses the colours."""
    rng = random.Random(seed)
    rows: list[bytes] = []
    for _ in range(HEIGHT // BLOCK):
        line = b""
        for _ in range(WIDTH // BLOCK):
            line += bytes(rng.randrange(256) for _ in range(3)) * BLOCK
        rows.extend([line] * BLOCK)
    return rows


def _chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind + data)
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def write_png(path: Path, rows: list[bytes]) -> None:
    """Write rows of RGB bytes as an 8-bit PNG."""
    header = struct.pack(">IIBBBBB", len(rows[0]) // 3, len(rows), 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"".join(b"\0" + row for row in rows))
    path.write_bytes(
        PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", pixels)
        + _chunk(b"IEND", b"")
    )


def _unfilter(kind: int, line: bytearray, above: bytes) -> bytes:
    """Undo one PNG row filter, so the row holds plain RGB bytes again."""
    for i in range(len(line)):
        left = line[i - 3] if i >= 3 else 0
        up = above[i]
        corner = above[i - 3] if i >= 3 else 0
        if kind == 1:
            guess = left
        elif kind == 2:
            guess = up
        elif kind == 3:
            guess = (left + up) // 2
        else:
            estimate = left + up - corner
            guess = min((left, up, corner), key=lambda value: abs(estimate - value))
        line[i] = (line[i] + guess) % 256
    return bytes(line)


def read_png(path: Path) -> dict:
    """Return the size and pixels of an 8-bit RGB PNG. Raise ValueError otherwise."""
    data = path.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG file")
    header, packed, at = b"", b"", len(PNG_SIGNATURE)
    while at < len(data):
        length = int.from_bytes(data[at : at + 4], "big")
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            packed += body
        at += length + 12
    if len(header) != 13:
        raise ValueError("incomplete PNG")
    width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", header)
    if (depth, color, interlace) != (8, 2, 0):
        raise ValueError("not an 8-bit, non-interlaced RGB PNG")
    try:
        raw = zlib.decompress(packed)
    except zlib.error as exc:
        raise ValueError("damaged PNG pixels") from exc
    size = width * 3 + 1  # One filter byte, then three bytes per pixel.
    if len(raw) != size * height:
        raise ValueError("wrong amount of PNG pixel data")
    rows: list[bytes] = []
    above = bytes(width * 3)
    for start in range(0, len(raw), size):
        kind, line = raw[start], raw[start + 1 : start + size]
        if kind > 4:
            raise ValueError("unknown PNG row filter")
        above = line if kind == 0 else _unfilter(kind, bytearray(line), above)
        rows.append(above)
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": width,
        "height": height,
        "rows": [row.hex() for row in rows],
    }


@functools.cache
def _gimp_profile() -> TemporaryDirectory[str]:
    """One temporary GIMP profile per run, because its first start is slow."""
    return TemporaryDirectory(prefix="oa_gimp_profile_")


def edit_in_gimp(source: Path, output: Path, action: dict) -> str:
    """Open the banner in GIMP, crop or scale it and export it, if GIMP is installed."""
    gimp = shutil.which("gimp-console-3") or shutil.which("gimp-console")
    if gimp is None:
        return "png-only"
    size = f"{action['width']} {action['height']}"
    if action["mode"] == "crop":
        edit = f"(gimp-image-crop image {size} {action['x']} {action['y']})"
    else:
        edit = f"(gimp-image-scale image {size})"
    script = (
        "(let* ((image (car (gimp-file-load RUN-NONINTERACTIVE"
        f' "{source.as_posix()}")))) {edit}'
        f' (gimp-file-save RUN-NONINTERACTIVE image "{output.as_posix()}"))'
    )
    command = [
        gimp,
        "--new-instance",
        "--no-interface",
        "--no-data",
        "--no-fonts",
        "--batch-interpreter=plug-in-script-fu-eval",
        f"--batch={script}",
        "--quit",
    ]
    env = {**os.environ, "GIMP3_DIRECTORY": _gimp_profile().name}
    subprocess.run(
        command,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=300,
        env=env,
    )
    return "gimp"


def edit_without_gimp(source: Path, output: Path, action: dict) -> None:
    """Make the same edit in Python, for computers without GIMP."""
    rows = [bytes.fromhex(row) for row in read_png(source)["rows"]]
    width, height = action["width"], action["height"]
    if action["mode"] == "crop":
        left, top = action["x"], action["y"]
        edited = [
            row[left * 3 : (left + width) * 3] for row in rows[top : top + height]
        ]
    else:
        edited = []
        for y in range(height):
            row = rows[y * HEIGHT // height]
            columns = [x * WIDTH // width * 3 for x in range(width)]
            edited.append(b"".join(row[at : at + 3] for at in columns))
    write_png(output, edited)


def read_folder(folder: Path) -> dict:
    """Describe every file in the folder, so an unwanted change is visible."""
    return {
        path.relative_to(folder).as_posix(): read_png(path)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def read_in_second_process(folder: Path) -> dict | None:
    """Read the saved images in a separate Python process."""
    command = [sys.executable, __file__, str(folder)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


class GimpBannerTarget:
    """A banner and an empty output folder in their own temporary folder."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_gimp_banner_")
        self.root = Path(self.sandbox.name)
        (self.root / "output").mkdir()
        write_png(self.root / "banner.png", draw_banner(seed))
        return {"folder": str(self.root), "seed": seed}, {}

    def read(self) -> dict | None:
        return read_in_second_process(self.root)

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        source = self.root / "banner.png"
        output = self.root / action.get("output", "output/banner.png")
        try:
            backend = edit_in_gimp(source, output, action)
        except (OSError, subprocess.SubprocessError):
            return None, True, {"backend": "gimp-failed"}
        if backend == "png-only":
            edit_without_gimp(source, output, action)
        return self.read(), True, {"backend": backend}


TARGETS = {"gimp_banner": GimpBannerTarget}

CROP = {"mode": "crop", "x": 160, "y": 120, "width": 320, "height": 240}

# Plausible mistakes. Every one must be rejected by verify.py.
WRONG_ACTIONS = [
    # The whole banner is shrunk to the right size instead of being cropped.
    {**CROP, "mode": "scale"},
    # The crop starts at the top-left corner of the banner.
    {**CROP, "x": 0, "y": 0},
    # The crop is one pixel too far to the right.
    {**CROP, "x": 161},
    # The crop has the wrong size.
    {**CROP, "width": 300},
    # The result is saved over the original.
    {**CROP, "output": "banner.png"},
]


def policy(observation: dict, info: dict) -> dict:
    """Return the correct edit for the banner."""
    return CROP


if __name__ == "__main__":
    print(json.dumps(read_folder(Path(sys.argv[1]))))
