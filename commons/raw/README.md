# Raw No-Code Task Drops (`commons/raw/`)

Domain experts do not need to write Python to contribute a Commons task. Drop a folder of synthetic example files here and let `scripts/commons_compile_raw.py` compile the runnable `cu.env/1.0` task package, verify 10 clean resets and 3 wrong-state controls through `scripts/commons_ci_gate.py`, and prepare a draft PR commit crediting you via `Co-authored-by:`.

## Folder layout

Create `commons/raw/<task-slug>/` with four files:

- `spec.md`: Plain-English task metadata (`app`, `instruction`, and post-save checks).
- `s_0.<ext>`: Synthetic starting file (for example `s_0.csv` or `s_0.json`).
- `expected_output.<ext>`: Exact saved file after completing the task properly.
- `wrong_output.<ext>`: Plausible partial or wrong saved file that the verifier must reject.

Example `spec.md`:

```markdown
# calc-invoice-subtotal-v1
app: libreoffice-calc
instruction: Update Cloud Storage to 450 in Operations and update Total to match the exact sum.

## Post-save checks
- Cloud Storage category is Operations and amount is 450.
- Non-target rows stay unchanged.
- Total equals the exact sum of all non-Total rows.
```

## Compile a raw drop into a validated submission

With local Claude Code (zero paid API spend; paid API keys are stripped automatically):

```bash
uv run scripts/commons_compile_raw.py commons/raw/<task-slug> \
  --out commons/submissions/<task-slug> \
  --contributor "Jane Doe <jane@example.com>"
```

Deterministic offline mode (no LLM needed for `.csv` or `.json` packs):

```bash
uv run scripts/commons_compile_raw.py commons/raw/<task-slug> \
  --out commons/submissions/<task-slug> \
  --dry-run \
  --contributor "Jane Doe <jane@example.com>"
```

To stage a draft PR commit with the `Co-authored-by:` trailer automatically, pass `--commit`.
