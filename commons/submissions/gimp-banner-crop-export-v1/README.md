# GIMP: banner crop and PNG export

**Maturity tier:** `App tested`. When GIMP 3 is on `PATH`, each edit is made and exported by headless GIMP. The saved files are then read in a second process. Without GIMP, the same edit is made in Python and checked the same way.

## Task

A temporary folder holds `banner.png`, a generated 640x480 image, and an empty `output` folder. Crop the 320x240 region whose top-left corner is at x=160, y=120, and export it as `output/banner.png`. Do not scale the image or change the original.

The banner is a grid of coloured squares. The seed chooses the colours, and the same seed always gives the same banner.

## What the verifier checks

- The folder holds exactly the original and the exported file.
- The original is unchanged, byte for byte.
- The export is exactly 320x240.
- Every pixel of the export matches the requested region of the original.

Pixels are compared instead of file bytes, because GIMP stores the save time in each PNG. The reader accepts only complete, undamaged, 8-bit, non-interlaced RGB files without transparency. It also rejects unknown critical chunks, a misplaced, repeated or wrongly sized palette, and an `IEND` chunk that holds data.

## Planted wrong results

`fixture.py` plants five: the whole banner scaled to 320x240, a crop from the top-left corner, a crop one pixel too far to the right, a crop of the wrong size, and the original overwritten.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/gimp-banner-crop-export-v1
```

Tested with GIMP 3.2.8 on Windows 11. The first GIMP start can take about a minute.