# GIMP: scientific microscopy figure assembly and pixel integrity

**Maturity:** Fixture tested. Uses real PNG assets and persistent output
files; does not launch the GIMP GUI.

## Workflow

An imaginary research group needs a four-panel figure assembled from
synthetic fluorescence-like microscopy fields. Each acquisition has its own
physical pixel calibration. The figure plan fixes panel placement; panel
labels and the 20 µm caption are supplied as PNG assets to avoid platform
font differences. Operators create one 264 × 280 white canvas, import the
unscaled source images and label assets, draw the correctly calibrated black
scale bars in the margin, and export exactly one PNG.

Every panel's native RGB pixel values must remain unchanged; no empirical
microscopy, identifying information, biological measurement, patient data,
or scientific claim is involved. Source images are generated deterministically
with simulated colored spots, for this benchmark only.

## Fixture action contract

The baseline policy reads the visible plan and calibration and returns one
explicit action. The action supplies the canvas dimensions and RGB background,
an ordered list of native-resolution PNG paste commands and filled rectangles
(including positions and bar widths), plus the requested export path and
format. The renderer applies those commands without reading the acquisition
plan or deriving the calibration itself. A missing or malformed action makes
no changes; an incomplete but well-formed action produces only the requested
operations, which the independent verifier can reject.

All input paths are local fixture files, export paths are confined to the
exports folder, and drawing bounds are validated before any files are written.
The fifteen negative controls are complete seed-0 action payloads producing
distinct persisted wrong states, rather than flags that instruct the target to
generate a precomputed solution or failure.

## Verification

The verifier reads the persisted PNG pixels, checks every source rectangle
against its original, and independently calculates bar dimensions using
Decimal arithmetic. It verifies the label and caption regions, exact white
margins, output dimensions, source hashes and output inventory. RGB and fully
opaque RGBA exports with lossless PNG compression are accepted. The task
checks decoded channel values rather than color-management metadata.

The standard-library PNG codec was adapted from the repository's
`gimp-batch-thumbnail-export-v1` fixture (MIT); it accepts standard PNG
row filters. Fifteen planted wrong states test swapped panels, shifted
panels, wrong labels, missing captions, one common scale for all panels,
bars drawn over source images, incorrect thickness, a one-pixel change,
dirty margins, wrong dimensions, transparency, invalid PNG, extra export,
altered raw source, and altered calibration.

Run from repository root:

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/gimp-microscopy-figure-v1
ruff check commons/submissions/gimp-microscopy-figure-v1
python commons/submissions/gimp-microscopy-figure-v1/test_submission.py -v
```

