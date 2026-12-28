# GIMP: batch thumbnail resize and PNG export

**Maturity tier:** `Fixture tested`. It checks the reset and verifier logic offline and does not launch GIMP.

## Task

A temporary folder holds four generated 1024x1024 images, `asset_01.png` to `asset_04.png`, and an empty `exports` folder. Export a 256x256 PNG of each image into `exports` with the same filename. Images 1 and 3 are RGB. Images 2 and 4 are RGBA.

The seed chooses the colours and the position of every shape. The same seed always gives the same files.

## What the verifier checks

- `exports` holds exactly the four expected files.
- Each export is a real PNG, read from its bytes, at exactly 256x256.
- Each export keeps its image's RGB or RGBA channels.
- Each export shows the right picture. Average colours are compared on a 16x16 grid with a small tolerance, so the task does not depend on one resize filter.
- The originals are unchanged, byte for byte, and no other file was added.

PNGs must be 8-bit and not interlaced.

## Planted wrong results

`fixture.py` plants nine: wrong size, JPEG signature under a `.png` name, missing file, originals overwritten, originals changed as well as exported, alpha channel dropped, blank images, pictures exported under each other's names, and an extra file.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/gimp-batch-thumbnail-export-v1
```
