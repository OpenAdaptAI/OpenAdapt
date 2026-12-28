# Inkscape: SVG Icon Alignment and Layer-Name Cleanup

**Maturity tier:** `Fixture tested`. Checks reset determinism, direct SVG XML DOM parsing, layer hygiene, visibility/CSS-style integrity, and exact geometric centering offline without launching Inkscape.

## Task

Addresses [#3005](https://github.com/OpenAdaptAI/OpenAdapt/issues/3005) (hardened per maintainer review on [#3046](https://github.com/OpenAdaptAI/OpenAdapt/pull/3046)). An isolated `TemporaryDirectory` contains a procedurally generated synthetic `icon_set.svg` on a `128x128` viewBox (`viewBox="0 0 128 128"`) alongside an immutable `grid_spec.json`:

- `layer1` (`bg_card` `<rect>`, `96x96`, `rx=16`): initially shifted away from `(64, 64)` by a seed-varying offset with a seed-varying synthetic palette fill.
- `layer2` (`badge_disc` `<circle>`, `r=30`): initially shifted away from `(64, 64)` by a seed-varying offset with a seed-varying synthetic accent fill.
- `layer3` (`glyph_diamond` `<polygon>`, 4-vertex diamond with half-extents `18x18`): initially shifted away from `(64, 64)` by a seed-varying offset.
- `layer_tmp`: empty unused scratch layer that must be removed.
- `<metadata id="doc_meta">`: synthetic document tag that must remain preserved intact.

The goal is to center all three shapes on `(64, 64)` without changing their dimensions or fills, rename the three active layers in stacking order to `background`, `badge`, and `glyph` (updating both `id` and `inkscape:label`), delete `layer_tmp`, and preserve valid XML, `<metadata>`, and `grid_spec.json`.

## What the verifier checks

- Directly parses the saved `icon_set.svg` XML DOM via `xml.etree.ElementTree`.
- Verifies exact canvas geometry (`width="128"`, `height="128"`, `viewBox="0 0 128 128"`), exact `<metadata id="doc_meta">` preservation, unique DOM IDs, and untouched `grid_spec.json` SHA-256 and file inventory.
- Enforces strict root structure: `<svg>` may contain only the single `<metadata id="doc_meta">` element and the 3 canonical `<g inkscape:groupmode="layer">` layers in exact bottom-to-top stacking order (`["background", "badge", "glyph"]`), rejecting any stray top-level non-`<g>` elements (`<rect>`, `<circle>`, filled `<defs>`, `<style>`, duplicate `<metadata>`, etc.), empty or forbidden layers (`layer1`, `layer2`, `layer3`, `layer_tmp`), or nested elements inside shapes. The empty `<defs>` and `<sodipodi:namedview>` that Inkscape writes on every save are allowed, because they draw nothing.
- Enforces visibility and CSS-style integrity on `<svg>`, every layer `<g>`, and every shape: rejects `transform` attributes or CSS `transform`, `display:none` (while allowing Inkscape's default `style="display:inline"`), `visibility:hidden`/`collapse`, `opacity`/`fill-opacity`/`stroke-opacity` below `1.0`, `clip-path`/`mask`/`filter` suppression, and inline CSS `style="fill:..."` overrides.
- Checks exact bounding-box center `(64.0, 64.0)` and dimensions for `bg_card` (`96x96`, `rx=16`) and `badge_disc` (`r=30`), and verifies exact 4-vertex perimeter geometry for `glyph_diamond` (accepting any CW/CCW cyclic rotation of the diamond vertices while rejecting 4-point axis-aligned squares matching the diamond's bounding box and self-intersecting bowties).

## Planted wrong states

`fixture.py` plants 14 distinct mistakes in `WRONG_ACTIONS`:

1. Renames the layers and deletes `layer_tmp`, but leaves all three shapes misaligned.
2. Aligns all shapes and renames the layers, but leaves the empty `layer_tmp` layer in the DOM.
3. Aligns all shapes and deletes `layer_tmp`, but forgets to rename `layer1`/`layer2`/`layer3`.
4. Updates `inkscape:label` only while leaving layer `id` attributes unrenamed.
5. Completes alignment and renaming, but reverses layer stacking order (`glyph` beneath `background`).
6. Completes alignment and layer cleanup, but alters `bg_card`'s fill color and shrinks `badge_disc`'s radius.
7. Writes malformed XML to `icon_set.svg`.
8. Completes SVG cleanup, but removes `<metadata>` and tampers with `grid_spec.json`.
9. Replaces `glyph_diamond` with a 4-point axis-aligned square matching the diamond's exact bounding box and centroid.
10. Reorders the diamond's 4 vertices into a self-intersecting bowtie.
11. Injects a stray top-level non-`<g>` `<rect>` directly under `<svg>`.
12. Hides the `glyph` layer with inline CSS `style="display:none"`.
13. Makes `badge_disc` invisible with `opacity="0"`.
14. Hides `glyph_diamond` with `visibility="hidden"` and overrides `bg_card`'s fill via inline CSS `style="fill:#DC2626"`.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/inkscape-svg-icon-cleanup-v1
```
