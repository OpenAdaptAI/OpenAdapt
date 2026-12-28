#!/usr/bin/env python3
"""Sync Capture's extension icons with the brand kit PNGs in the Flow extension."""

from pathlib import Path
from shutil import copyfile

ICONS = Path(__file__).resolve().parent
FLOW_ICONS = ICONS.parents[3] / "flow" / "chrome_extension" / "icons"


def main() -> None:
    for size in (16, 48, 128):
        name = f"icon{size}.png"
        copyfile(FLOW_ICONS / name, ICONS / name)


if __name__ == "__main__":
    main()
