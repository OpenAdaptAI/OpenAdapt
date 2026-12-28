# Inkscape: SVG Icon Alignment and Layer-Name Cleanup

**Maturity tier:** `Fixture tested`. Checks reset determinism, direct SVG XML DOM parsing, layer hygiene, and geometric centering offline without launching Inkscape.

## Task

Addresses [#3005](https://github.com/OpenAdaptAI/OpenAdapt/issues/3005). An isolated `TemporaryDirectory` contains a procedurally generated synthetic `icon_set.svg` on a `128x128` viewBox (`viewBox="0 0 128 128"`) alongside an immutable `grid_spec.json`:

- `layer1` (`bg_card` `<rect>`, `96x96`, `rx=16`): initially shifted away from `(64, 64)` by a seed-varying offset with a seed-varying synthetic palette fill.
- `layer2` (`badge_disc` `<circle>`, `r=30`): initially shifted away from `(64, 64)` by a seed-varying offset with a seed-varying synthetic accent fill.
- `layer3` (`glyph_diamond` `<polygon>`, 4-vertex diamond with half-extents `18x18`): initially shifted away from `(64, 64)` by a seed-varying offset.
- `layer_tmp`: empty unused scratch layer that must be removed.
- `<metadata id="doc_meta">`: synthetic document tag that must remain preserved intact.

The goal is to center all three shapes on `(64, 64)` without changing their dimensions or fills, rename the three active layers in stacking order to `background`, `badge`, and `glyph` (updating both `id` and `inkscape:label`), delete `layer_tmp`, and preserve valid XML, `<metadata>`, and `grid_spec.json`.

## What the verifier checks

- Directly parses the saved `icon_set.svg` XML DOM via `xml.etree.ElementTree`.
- Verifies exact canvas geometry (`width="128"`, `height="128"`, `viewBox="0 0 128 128"`), exact `<metadata id="doc_meta">` preservation, and untouched `grid_spec.json` SHA-256 and file inventory.
- Enforces exact bottom-to-top layer order and dual attribute renaming (`id` and `inkscape:label` equal to `["background", "badge", "glyph"]`), with zero empty or forbidden (`layer1`, `layer2`, `layer3`, `layer_tmp`) layers.
- Checks exact bounding-box center `(64.0, 64.0)` and dimensions for `bg_card`, `badge_disc`, and `glyph_diamond` while verifying original fill/stroke attributes remain unchanged.

## Planted wrong states

`fixture.py` plants 8 distinct mistakes in `WRONG_ACTIONS`:

1. Renames the layers and deletes `layer_tmp`, but leaves all three shapes misaligned.
2. Aligns all shapes and renames the layers, but leaves the empty `layer_tmp` layer in the DOM.
3. Aligns all shapes and deletes `layer_tmp`, but forgets to rename `layer1`/`layer2`/`layer3`.
4. Updates `inkscape:label` only while leaving layer `id` attributes unrenamed.
5. Completes alignment and renaming, but reverses layer stacking order (`glyph` beneath `background`).
6. Completes alignment and layer cleanup, but alters `bg_card`'s fill color and shrinks `badge_disc`'s radius.
7. Writes malformed XML to `icon_set.svg`.
8. Completes SVG cleanup, but removes `<metadata>` and tampers with `grid_spec.json`.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/inkscape-svg-icon-cleanup-v1
```
