# Inkscape: SVG icon alignment and layer cleanup

**Maturity tier:** `Fixture tested`. It checks the reset and verifier logic offline and does not launch Inkscape.

## Task

A temporary folder holds one generated file, `icon_set.svg`, on a 128x128 page. Its three shapes are out of place on layers with leftover names, and there is one empty layer, `layer_tmp`.

| Layer | New name | Shape | Centre (x, y) |
|---|---|---|---|
| `layer1` | `background` | 96x96 rectangle | 64, 64 |
| `layer2` | `badge` | circle, radius 14 | 96, 32 |
| `layer3` | `glyph` | regular hexagon | 56, 72 |

Rename the three layers, move each shape's centre to its position, and delete `layer_tmp`. Positions are in px from the top left of the page.

The seed chooses the colours and the starting positions. The same seed always gives the same file.

## What the verifier checks

- The layers are exactly `background`, `badge` and `glyph`, in that order. The name is the layer's label, which is what Inkscape shows and renames.
- Each layer holds exactly one shape, and it is the same shape as at the start: type, size, outline, colour and opacity.
- Each shape's centre is within 0.1 px of its position.
- Nothing else is drawn, the page is the same size, and no other file was added.

One drawing can be saved in several ways, so `fixture.py` measures the result instead of comparing text. A shape may be moved by its coordinates or by a transform on the shape or its layer, and a colour may be in `fill` or in `style`. Settings that Inkscape adds to the file are ignored.

Rejected even if they look the same: a shape converted to a path or put in a group, a drawing that uses a stylesheet, and a file saved as Plain SVG, which loses the layer names.

The verifier was also tried by hand on files that Inkscape 1.4.4 edited and saved through its command line. It accepted the finished task done four ways on all 10 seeds, and rejected ten kinds of wrong or unfinished edit on 4 seeds. That check is not part of this folder.

## Planted wrong results

`fixture.py` plants 15: layers renamed but shapes not moved, `layer_tmp` left in, two names swapped, only the layer ids renamed, a corner placed at the position instead of the centre, a shape 1 px off, a resized circle, a rotated hexagon, a changed colour, a hidden shape, a shape moved twice, an extra shape, a deleted shape, layers in reverse order, and an extra file.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/inkscape-svg-icon-cleanup-v1
```
