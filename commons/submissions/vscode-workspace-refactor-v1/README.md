# VS Code: Python Workspace Settings and Symbol Rename

**Maturity tier:** `Fixture tested`. Checks reset determinism, JSON settings preservation, Python AST refactor parity, and runtime behavior offline without launching VS Code.

## Task

Addresses [#3001](https://github.com/OpenAdaptAI/OpenAdapt/issues/3001). An isolated `TemporaryDirectory` models a synthetic VS Code Python workspace containing:

- `.vscode/settings.json`: starts with `editor.formatOnSave: false` and `editor.tabSize` alternating between `2` and `8`, plus seed-varying non-target workspace settings (`editor.rulers`, `files.trimTrailingWhitespace`, `python.analysis.typeCheckingMode`, `workbench.colorTheme`) that must stay intact.
- `.vscode/unsaved_buffers.json`: tracks unsaved editor buffers that must be empty (`{}`) once saved cleanly to disk.
- `helpers.py`: defines `compute_legacy_subtotal(unit_cents, quantity, discount_bps=<seed-varying>)`, an untouched sibling `format_currency_usd`, and a seed-varying constant `DEFAULT_HANDLING_CENTS`.
- `app.py`: imports `compute_legacy_subtotal` from `helpers`, calls it in `build_order_summary` and `preview_line_item`, and preserves seed-varying `BASE_QTY` and `get_workspace_tag()`.
- `pyproject.toml`: immutable workspace configuration whose SHA-256 must stay invariant.

The goal is to rename `compute_legacy_subtotal` to `compute_order_subtotal` consistently across `helpers.py` and `app.py` (preserving valid syntax, seed defaults, and runtime outputs), set `editor.formatOnSave: true` and `editor.tabSize: 4` in `.vscode/settings.json` without touching non-target settings, flush all dirty buffers, and keep `pyproject.toml` and sibling helpers untouched.

## What the verifier checks

- Parses `.vscode/settings.json` and enforces exact types (`editor.formatOnSave is True`, `type(editor.tabSize) is int and editor.tabSize == 4`) and exact preservation of every non-target setting key/value.
- Parses both `helpers.py` and `app.py` via `ast.parse`, confirming valid Python syntax, zero remaining references to `compute_legacy_subtotal`, identical function signature/body modulo the rename, exact import and call-site count (`2`) in `app.py`, and untouched sibling functions/constants.
- Confirms `.vscode/unsaved_buffers.json` is empty, the workspace file inventory is unchanged, `pyproject.toml` SHA-256 is unchanged, and cross-module runtime outputs remain identical to `s_0`.

## Planted wrong states

`fixture.py` plants 8 distinct mistakes in `WRONG_ACTIONS`:

1. Renames the helper only in `helpers.py`, leaving an undefined reference in `app.py`.
2. Renames imports/calls only in `app.py`, leaving `helpers.py` with the old name.
3. Completes the rename in both files and enables `formatOnSave`, but leaves `editor.tabSize` at `2`.
4. Updates `.vscode/settings.json` completely while forgetting to rename the Python symbol.
5. Overwrites `.vscode/settings.json` from scratch, dropping non-target settings (`editor.rulers`, `workbench.colorTheme`, etc.).
6. Introduces a syntax error in `app.py` during refactoring.
7. Leaves dirty edits in `.vscode/unsaved_buffers.json` instead of cleanly saving.
8. Completes the target edits while silently mutating `format_currency_usd` and `pyproject.toml`.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/vscode-workspace-refactor-v1
```
