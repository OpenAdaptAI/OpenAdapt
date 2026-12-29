# VS Code: Multi-omics sample identity and QC reconciliation

**Maturity:** Fixture tested. The task uses actual UTF-8 TSV manifests and a
persisted JSON analysis configuration editable in VS Code. It does not launch
VS Code, run an omics pipeline, or claim application-tested maturity.

## Workflow

A fictional research project received separately exported proteomics and
metabolomics acquisition manifests. The incomplete analysis configuration
must be reconciled against biological sample identity and a stated QC rule.
The operator joins modality-specific aliquot identifiers to the authoritative
sample manifest, selects one valid technical injection per biological sample
and modality, records complete pairs, and documents why others are excluded.

The seeds change opaque aliquot IDs, row ordering, and a replicate's QC
metric. Pooled controls and blanks remain present but are never biological
samples. The task uses synthetic labels only: no patient, human participant,
clinical, employer, or customer data. No raw measurements are changed.

## Verification and planted wrong states

The independent verifier enumerates acquisition rows with exact rational
arithmetic, rather than reusing the baseline's per-sample Decimal selection.
It checks the reopened configuration, complete exclusions, source file
digests and inventory, and preservation of unrelated analysis settings.
Controls include cross-sample joins, inferior or tied replicates, QC failures,
negative missingness, pooled QC inclusion, above-threshold inclusion,
duplicate or unsorted samples, missing exclusions, overwritten settings and type drift,
source alteration, and added files. Invalid or nonfinite values are ineligible.

Run from repository root:

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/vscode-omics-manifest-v1
ruff check commons/submissions/vscode-omics-manifest-v1
python commons/submissions/vscode-omics-manifest-v1/test_submission.py -v
```

