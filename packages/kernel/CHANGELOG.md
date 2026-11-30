# Changelog

## v0.2.0 (2026-11-29)

Breaking: autopilot now fails closed on any pack that is not signed and promoted.

- `run_portal_pack(mode="autopilot")` and `openadapt-kernel run --mode autopilot` load the pack through the registry's Ed25519 signature, digest and zero-PII check against a pinned key (`trusted_pack_public_key` / `--trusted-pack-pub`). A missing key, unsigned file, foreign key, edited envelope, or a signed stage other than `VERIFIED_AUTOPILOT` returns `ESCALATED` with zero submissions. Draft mode still loads flat or signed packs.
- `NonDomKernelExecutor.execute(autonomy_stage=...)` can only lower the pack's stage; unknown stages resolve to `SHADOW`.
- Self-healing no longer promotes or publishes the healed pack. It used to qualify the pack against its own written values. `auto_publish_on_heal` and `registry_dir` are kept for compatibility but publish nothing.
- Autopilot no longer repairs and commits in the same run. When staging fails or the commit control is blocked, `coding_agent_fn` may propose a repair inside the zero-PHI twin. The run then returns `ESCALATED` with `heal_proposed=True` and the reason suffix `self_heal_proposed_not_applied`, and clicks nothing on the live page. Before this change, the unqualified repair was replayed live and could click Save.
- When read-back refutes persistence after the commit click, the run returns `ESCALATED` with `readback_refuted_after_commit` and adds a pending `uncertain_write_reconcile` obligation to the ledger and receipt. It never heals, re-clicks or re-submits. Before this change, a heal could re-submit and report `VERIFIED` after a duplicate write. The old reason `readback_refuted_persistence` is replaced.
- `RunResult.heal_proposed` is new. In autopilot, `RunResult.healed` is now always `False`.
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
