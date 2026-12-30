# `openadapt drift` Demo Walkthrough

This 60–90 second walkthrough reproduces OpenAdapt's real December 29, 2026 Pydantic `2.11.2` vs `2.12.5` contract digest regression (`5d795e7a`), retrieves the verbatim Pydantic `2.12` `exclude_if` release note via Exa (with Snapshot cutoff + graceful fallback), verifies the fix locally across both Pydantic versions, and prints exact USD spend from the local ledger.

## Run Manually

```bash
# Load EXA_API_KEY
source ~/.config/openadapt/exa.env

# 1. List DriftBench cases
openadapt drift list

# 2. Diagnose with standard Exa Auto Search (add --snapshot-as-of YYYY-MM-DD when Snapshot is enabled)
openadapt drift diagnose \
  --case pydantic-2.12-contract-digest \
  --web

# 3. Verify locally across Pydantic 2.11.2 and 2.12.5
openadapt drift verify --case pydantic-2.12-contract-digest

# 4. Check exact spend recorded in ~/.openadapt/exa_spend_ledger.jsonl
openadapt drift spend
```

## Record Terminal GIF / MP4 with VHS

```bash
vhs examples/drift_demo/demo.tape
```
