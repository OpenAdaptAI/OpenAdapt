#!/usr/bin/env python3
"""Render the Apex Gate app icons and the macOS DMG background.

Requires Pillow and macOS iconutil. With rsvg-convert installed, regenerate
the PNG master from openadapt-mark.svg. Otherwise use the committed PNG.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "src-tauri" / "icons"
MARK = ICONS / "brand" / "openadapt-mark.png"
MARK_SVG = ICONS / "brand" / "openadapt-mark.svg"
DMG_BG = ROOT / "src-tauri" / "dmg" / "background.png"

OBSIDIAN = (5, 8, 13, 255)  # Apex Gate ground, #05080d
INSET_TEXT = (226, 232, 240, 255)  # --inset-text #E2E8F0
INSET_MUTED = (226, 232, 240, 170)
FORBIDDEN_PNG_SHA256 = "bfe0288bd6f672e2883e771ae509769f25e704bb"

ICONSET_MAP = {
    "icon_16x16.png": 16,
    "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32,
    "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128,
    "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256,
    "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512,
    "icon_512x512@2x.png": 1024,
}

# Tauri DMG defaults (bundle.macOS.dmg).
DMG_SIZE = (660, 400)
APP_POSITION = (180, 170)
APPLICATION_FOLDER_POSITION = (480, 170)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def refresh_mark() -> None:
    """Keep the fallback PNG in sync with the full-colour SVG."""
    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        subprocess.run(
            [rsvg, "-w", "1024", "-h", "1024", "-o", str(MARK), str(MARK_SVG)],
            check=True,
        )
    elif not MARK.is_file():
        raise SystemExit(f"missing brand mark: {MARK}")


def render_app_icon(size: int) -> Image.Image:
    """Use the brand kit's 340px mark on a 512px square. The OS masks the corners."""
    img = Image.new("RGBA", (size, size), OBSIDIAN)
    offset = round(size * 86 / 512)
    side = size - 2 * offset
    with Image.open(MARK) as mark:
        glyph = mark.convert("RGBA").resize((side, side), Image.Resampling.LANCZOS)
    img.alpha_composite(glyph, (offset, offset))
    return img


def write_png(path: Path, image: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG")


def render_icns() -> None:
    iconutil = shutil.which("iconutil")
    if not iconutil:
        raise SystemExit("iconutil is required on macOS to write icon.icns")
    with tempfile.TemporaryDirectory(prefix="oa-iconset-") as raw:
        iconset = Path(raw) / "OpenAdapt.iconset"
        iconset.mkdir()
        for name, size in ICONSET_MAP.items():
            render_app_icon(size).save(iconset / name, "PNG")
        out = ICONS / "icon.icns"
        subprocess.run(
            [iconutil, "-c", "icns", "-o", str(out), str(iconset)],
            check=True,
        )


def render_ico() -> None:
    # PIL writes one ICO image per `sizes` entry by downsampling this master.
    # Saving a 16px image with append_images produced a 16px-only ICO.
    sizes = ((16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256))
    ICONS.mkdir(parents=True, exist_ok=True)
    render_app_icon(256).save(ICONS / "icon.ico", format="ICO", sizes=sizes)


def _font(size: int) -> ImageFont.ImageFont:
    candidates: list[tuple[str, int | None]] = [
        ("/System/Library/Fonts/Avenir Next.ttc", 0),
        ("/System/Library/Fonts/SFNS.ttf", None),
        ("/System/Library/Fonts/Helvetica.ttc", 0),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", None),
    ]
    for path, index in candidates:
        try:
            if index is None:
                return ImageFont.truetype(path, size=size)
            return ImageFont.truetype(path, size=size, index=index)
        except OSError:
            continue
    return ImageFont.load_default()


def dmg_background() -> Image.Image:
    """Leave room for the Finder icons between the drag hint and the mark."""
    width, height = DMG_SIZE
    img = Image.new("RGBA", (width, height), OBSIDIAN)
    draw = ImageDraw.Draw(img)
    font = _font(22)
    small = _font(13)
    draw.text((330, 40), "OpenAdapt Desktop", fill=INSET_TEXT, font=font, anchor="mt")
    draw.text((330, 68), "Drag to Applications", fill=INSET_MUTED, font=small, anchor="mt")
    left_x, y = APP_POSITION
    right_x, _ = APPLICATION_FOLDER_POSITION
    # Leave room for the ~128px Finder icons centered on those points.
    start = (left_x + 72, y)
    end = (right_x - 72, y)
    draw.line((start, end), fill=INSET_MUTED, width=3)
    draw.polygon(
        [
            (end[0], end[1]),
            (end[0] - 14, end[1] - 8),
            (end[0] - 14, end[1] + 8),
        ],
        fill=INSET_MUTED,
    )
    img.alpha_composite(render_app_icon(36), (330 - 18, height - 56))
    return img.convert("RGB")


def main() -> None:
    refresh_mark()
    master = render_app_icon(1024)
    write_png(ICONS / "icon.png", master)
    digest = sha256_file(ICONS / "icon.png")
    if digest.startswith(FORBIDDEN_PNG_SHA256):
        raise SystemExit("icon.png is still the minus-bar placeholder")
    write_png(ICONS / "32x32.png", render_app_icon(32))
    write_png(ICONS / "64x64.png", render_app_icon(64))
    write_png(ICONS / "128x128.png", render_app_icon(128))
    write_png(ICONS / "128x128@2x.png", render_app_icon(256))
    write_png(ICONS / "icon-512.png", render_app_icon(512))
    write_png(ICONS / "icon-1024.png", master)
    render_ico()
    render_icns()
    write_png(DMG_BG, dmg_background())
    print("wrote", ICONS / "icon.icns")
    print("wrote", DMG_BG)
    print("icon.png sha256", digest)


if __name__ == "__main__":
    main()
