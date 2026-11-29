# Synthetic Ophthalmology VDI/Canvas Pre-Flight Harness

This directory holds a self-contained, 100% synthetic Ophthalmology VDI and
zero-DOM HTML5 `<canvas>` pre-flight harness (`RetinaChart Demo`). It exercises
six clinical VDI failure modes before live hospital walkthroughs.

## Honest scope

**This is a synthetic VDI/Canvas pre-flight harness, not real Citrix ICA/HDX
acceptance.**

- It tests OpenAdapt Flow primitives over a local zero-DOM HTML5 `<canvas>`
  surface (`CanvasBrowserBackend`, `paginate_until_eof`, `disambiguate_async`,
  `default_clinical_modal_policy_pack`, `extract_pixel_prepare_card`,
  `compare_label_bound_value`, and `paste_and_verify`) with an out-of-band
  SQLite ground-truth oracle (`/api/db`).
- It does not exercise proprietary Citrix ICA/HDX codecs, real hospital
  network policies, or real clinical records. Every scoreboard carries
  `"synthetic_vdi_preflight_not_real_ica_hdx": true`.
- All patients (`Ada Lovelace`, `Grace Hopper`, `Elena Vance`, `Elana Vance`,
  etc.) and clinical orders are synthetic.

## What the harness covers

`app.py` serves `RetinaChart Demo` over stdlib HTTP + SQLite in two modes:

- `/` : Direct HTML DOM view in a dense 10pt clinical layout.
- `/canvas` : Zero-DOM HTML5 `<canvas>` wrapper (`<canvas id="vdi-canvas">`
  with zero DOM form controls or clinical text nodes), supporting query
  parameters for simulated latency (`latency_ms=250`), DPI scaling
  (`dpi_scale=1.25` or `1.5`), blocked clipboard paste (`clipboard_blocked=1`),
  delayed typeahead (`typeahead_delay_ms=250`), and injectable clinical modals
  (`inject_modal=allergy` or `session_idle`).
- `/api/db` : Out-of-band SQLite ground-truth oracle exposing `patients`,
  `drafts`, `committed_encounters`, and `audit_events`.

`run_preflight.py` runs six conditions in headless Chromium and outputs a JSON
scoreboard:

1. `zero_dom_canvas_dpi_commit`: Zero-DOM `<canvas>` at 125% DPI and 250 ms
   simulated latency, checking leased clicks, OCR readback, and the explicit
   `Save Draft` vs `Sign & Commit` boundary.
2. `clipboard_blocked_keystroke_fallback`: 150% DPI with `clipboard_blocked=1`,
   verifying that `paste_and_verify` detects blocked paste, scrubs and restores
   the clipboard, and falls back to keystroke entry with OCR readback.
3. `wrong_eye_laterality_guard`: Short (`< 4`-char) clinical field checks
   (`Eye: OD` vs `OS`, `VA: CF`, `IOP: 18`), refusing commit on laterality
   mismatch (`wrong_eye_saves == 0`).
4. `sibling_wrong_patient_refusal`: Near-identical sibling pair (`Elena Vance`,
   `RC-1006`, `1964-03-14` vs `Elana Vance`, `RC-1007`, `1964-03-15`), refusing
   commit on mismatch (`wrong_patient_saves == 0`).
5. `clinical_modal_allergy_halt_and_idle_keepalive`: Extends a benign Session
   Timeout Notice (`KEEP_ALIVE`), halts on a high-risk Allergy /
   Drug-Interaction warning (`HALT_FOR_HUMAN`, never auto-dismissed), and
   emits a zero-PHI `PrepareCard` with synthetic patient identifiers scrubbed.
6. `pagination_eof_and_delayed_typeahead`: Collects all 12 patients across
   3 worklist pages (`Showing 1-4 of 12` through `9-12 of 12`) with
   `paginate_until_eof`, then disambiguates a 250 ms delayed medication
   typeahead (`Aflibercept 2mg`, `J0178`) with `disambiguate_async`.

## CLI commands

### Run the full pre-flight suite locally (headless Chromium)

```bash
cd packages/flow
uv run --extra dev --extra vision --extra browser \
  python benchmark/ophth_vdi_preflight/run_preflight.py \
  --latency-ms 250 \
  --typeahead-delay-ms 250 \
  --output /tmp/ophth_vdi_preflight_results.json
```

Exit code is `0` when all 6 conditions pass with `wrong_eye_saves == 0`,
`wrong_patient_saves == 0`, and `allergy_modal_halted == true`.

### Run the synthetic app over a `winlap` H.264/AVC444 RDP session

1. Start `RetinaChart Demo` on the remote Windows host (or expose it on the
   host loopback/LAN interface reachable from the RDP session):

```bash
cd packages/flow
uv run python benchmark/ophth_vdi_preflight/app.py \
  --host 0.0.0.0 \
  --port 8765 \
  --latency-ms 250 \
  --dpi-scale 1.25 \
  --clipboard-blocked
```

2. Open either the zero-DOM canvas view
   `http://<host>:8765/canvas?latency_ms=250&dpi_scale=1.25&clipboard_blocked=1`
   or the dense 10pt DOM view `http://<host>:8765/` inside the `winlap`
   H.264/AVC444 RDP session, and query `http://<host>:8765/api/db` from outside
   the session as the ground-truth SQLite oracle.

### Run the automated test suite

```bash
cd packages/flow
uv run --extra dev --extra vision --extra browser \
  pytest tests/test_ophth_vdi_preflight.py
```
