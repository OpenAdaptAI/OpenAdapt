# Changelog

## Unreleased

- `verify_cross_tab_dom` binds its proof to the reloaded target page. Other
  open tabs no longer supply values, a check with `reload_active=False` (the
  runner's pre-commit check) gets channel `active_dom`, and values passed in
  `structured_bindings` get `caller_supplied`. Neither channel converts to a
  read-back proof, so neither can sign a `fresh_reload` level 3 line (#2857).
- `execute_prepare_resolution` and `reconcile_pending_submission` take
  `readback_channel`, how the caller read the observed values. It is
  required with a `ledger`, and the proof claims only that channel; neither
  path writes `fresh_reload` on its own any more (#2857).
- Receipt bridge: a `post_save_screen` proof channel. Its line is confirmed,
  and the evidence scope says `VERIFIED` with basis `post_save_screen`
  (level 1, or `reopened_record` at level 2 after a reopen), only when the
  proof's `screen_check` says every intended value was read on the screen
  and matched, the form left edit mode, no error is shown, and the sign of
  the save is not only a banner. Otherwise the line is not checked and the
  receipt is not `VERIFIED`. The same rule as
  `openadapt_types.check_level.post_save_screen_basis`, tested on the shared
  cases. `ReadBackProof` gains an optional `screen_check`, and `is_valid`
  refuses a `post_save_screen` proof whose check is incomplete.
- Receipt bridge: a proof channel the bridge does not know no longer counts
  as a level 3 `fresh_reload` read. Its line is not checked, so the receipt
  is not `VERIFIED`. `ReadBackProof.is_valid()` refuses such a channel too,
  so the native kernel receipt and the bridge agree.
- Receipt bridge: `minimum_level` (default 1) sets the weakest check level
  the caller's policy accepts. A regulated caller passes 3; a run whose
  weakest read is below it is `UNKNOWN` (`below_verified_level`).
- A redacted receipt carries only the screen check's counts and flags. A
  check with any other key does not count, and `mint_receipt` refuses to
  sign a result whose accepted proof no longer validates.
- `verify_unified_dsse_receipt` refuses a receipt with a screen basis
  unless every line is confirmed, no line lists `field_values` and the block
  does not list `fields_not_read`, the same rule as the types and JavaScript
  verifiers (checked on the shared signed vectors). With `minimum_level`
  above 1, a run with no proof is not `VERIFIED`.
- Fix: the non-DOM executor no longer signs `VERIFIED` without a reload.
  Its read-back proof names a reload channel (`fresh_reload` or
  `cross_tab`), which the receipt bridge grades as level 3, but it used that
  channel by default even when no `post_commit_refresh` ran. Then OCR read
  the editor the commit left on screen, so a save that never persisted could
  get a `VERIFIED` receipt with basis `fresh_reload`. Now a commit with no
  `post_commit_refresh` ends `ESCALATED` (`readback_without_reload`) and a
  person checks it. Callers that reload after the commit pass the reload as
  `post_commit_refresh`. An async `post_commit_refresh` (which the executor
  can't await) counts as no reload.

- `token_boundary_check`, and through it `verify_sqlite_ro`,
  `verify_pdf_readback`, `verify_cross_tab_dom` and the non-DOM adapter, uses
  the shared strict evidence matcher (`openadapt_kernel._evidence`, a copy of
  `openadapt_types.evidence`). A value is cited only when it equals a
  structured binding, is bound to its key or an alias, or is the whole text.
  A value merely present in the text (`Member MEM-442`), inside a longer token
  (`250` in `$1,250.00`), or under a key with two values is now missing. Only
  the DOM bindings that name a key best count, and a select's option text is
  a separate candidate. SQLite rows bind by column. A binding key names a
  key only when its words are the key's words, so `Previous Member ID`,
  `member_id_old` and `Member ID (previous)` are not `member_id`; an input's
  name, id, test id and label are scored apart. Fields on one line need a
  `|`, `;` or tab between them to bind.

## v0.2.0 (2026-11-29)

Breaking: autopilot now fails closed on any pack that is not signed and promoted.

- `run_portal_pack(mode="autopilot")` and `openadapt-kernel run --mode autopilot` load the pack through the registry's Ed25519 signature, digest and zero-PII check against a pinned key (`trusted_pack_public_key` / `--trusted-pack-pub`). A missing key, unsigned file, foreign key, edited envelope, or a signed stage other than `VERIFIED_AUTOPILOT` returns `ESCALATED` with zero submissions. Draft mode still loads flat or signed packs.
- The signature also binds autopilot to the signed `portal_origin`. Unless the page has exactly that scheme, host and port (default ports 80 and 443), the run returns `ESCALATED` with `autopilot_origin_not_signed`. The check runs before the browser opens when `url` is elsewhere, after navigation, redirects or CDP attach, on any popup before it is staged, and again right before the commit click. A pack with no valid http(s) origin cannot run autopilot. Before this change, a pack signed for one site could submit a form on any other.
- `NonDomKernelExecutor.execute(autonomy_stage=...)` can only lower the pack's stage; unknown stages resolve to `SHADOW`.
- Self-healing no longer promotes or publishes the healed pack. It used to qualify the pack against its own written values. `auto_publish_on_heal` and `registry_dir` are kept for compatibility but publish nothing.
- Autopilot no longer repairs and commits in the same run. When staging fails or the commit control is blocked, `coding_agent_fn` may propose a repair inside the zero-PHI twin. The run then returns `ESCALATED` with `heal_proposed=True` and the reason suffix `self_heal_proposed_not_applied`, and clicks nothing on the live page. Before this change, the unqualified repair was replayed live and could click Save.
- When read-back refutes persistence after the commit click, the run returns `ESCALATED` with `readback_refuted_after_commit`. It never heals, re-clicks or re-submits. Before this change, a heal could re-submit and report `VERIFIED` after a duplicate write. The old reason `readback_refuted_persistence` is replaced.
- Every exit after the commit click that does not end `VERIFIED` adds a pending `uncertain_write_reconcile` obligation to the ledger and the signed receipt and sets `RunResult.uncertain_write`. That covers `commit_not_observed`, `readback_refuted_after_commit`, a completion-closure failure, and an exception after the click, which now returns `ESCALATED` with `post_commit_error:<type>` instead of raising.
- `RunResult.heal_proposed` and `RunResult.uncertain_write` are new. In autopilot, `RunResult.healed` is now always `False`.
- MCP server: mode ceiling, trusted pack key, receipt key and output root are server configuration (`McpServerConfig`, `serve-mcp --allow-autopilot --trusted-pack-pub --priv --output-root`). Tool calls default to draft, cannot request autopilot unless the server allows it, cannot pass `private_key_path` or any other undeclared argument, and write only under the output root.
- `pull_verified_pack` raises `ValueError` for non-envelope files, non-Ed25519 keys and bad signatures instead of relying on `assert`.
- New `openadapt-kernel publish-pack` command signs a pack into a registry directory.
- README: removed the stale line-count claim.

## v0.1.0 (2026-11-25)

- Initial release of `openadapt-kernel` with zero `openadapt-flow` dependencies and zero per-app engine code.
- Added default-deny `ObligationLedger`, typed `<MANDATORY_CONSTRAINTS>` + `<VERIFIED_CAPABILITIES>`, SSA opaque-ID provenance, and durable Saga checkpointing.
- Added wire/DOM-effect `CommitInterceptor`, full-DOM `observe_schema` + transactional `stage_form`, and `StepwiseHealer` for live-mounted modal re-grounding.
- Added cross-rail read-back oracles (`verify_sqlite_ro`, FlateDecode PDF `3 Tr`/`7 Tr`-filtered `verify_pdf_readback`, and `verify_cross_tab_dom`).
- Added `ShadowObserver` multi-trace `PortalPack` induction, 4-mutant offline qualification, `MicroHandoffSession`, `probe_before_click` occlusion/hover check, `OnlineACICalibrator`, Ed25519 receipts, live CDP/Playwright `runner`, CLI (`openadapt-kernel`), and stdio JSON-RPC 2.0 MCP server.
