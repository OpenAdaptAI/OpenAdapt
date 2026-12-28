# Raw No-Code Task Drops (`commons/raw/`)

Domain experts do not need to write Python to propose a Commons task. Drop a folder of synthetic example files here and use `scripts/commons_compile_raw.py` to generate a draft `cu.env/1.0` task scaffold, run the baseline CI checks (`scripts/commons_ci_gate.py`) against your example files, and prepare a draft PR commit crediting you via `Co-authored-by:`.

> **Human review is required before merge.** `commons_compile_raw.py` is a scaffolding helper, not an automated zero-human verifier generator. Every generated verifier must be read, tested against additional edge cases and untouched surfaces, and approved by a human maintainer before it is merged into OpenAdapt Commons.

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

A pull request may add only this folder. The gate checks that all four files are there, that the three data files differ, and that there are no installers or programs, and that the text files hold no real email addresses. A person still has to look inside `.xlsx` and `.docx` files. The gate does not check the task itself, because there is no verifier yet.

## Generate a draft task scaffold from a raw drop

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

Inspect the generated `verify.py` and `env.yaml` manually, add any missing untouched-surface or negative checks, and confirm everything passes `uv run scripts/commons_ci_gate.py --submission commons/submissions/<task-slug>` before opening a pull request. To stage a draft PR commit with the `Co-authored-by:` trailer, pass `--commit`.
