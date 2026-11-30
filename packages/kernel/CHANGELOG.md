# Changelog

## Unreleased

- `token_boundary_check`, and through it `verify_sqlite_ro`,
  `verify_pdf_readback`, `verify_cross_tab_dom` and the non-DOM adapter, uses
  the shared strict evidence matcher (`openadapt_kernel._evidence`, a copy of
  `openadapt_types.evidence`). A value is cited only when it equals a
  structured binding, is bound to its key or an alias, or is the whole text.
  A value merely present in the text (`Member MEM-442`), inside a longer token
  (`250` in `$1,250.00`), or under a key with two values is now missing. Only
  the DOM bindings that name a key best count, and a select's option text is
  a separate candidate. SQLite rows bind by column. A binding key names a
  key only when it starts with the key's words, so `Previous Member ID` is
  not `member_id`; an input's name, id, test id and label are scored apart.

## v0.1.0 (2026-11-25)

- Initial release of `openadapt-kernel` with zero `openadapt-flow` dependencies and zero per-app engine code.
- Added default-deny `ObligationLedger`, typed `<MANDATORY_CONSTRAINTS>` + `<VERIFIED_CAPABILITIES>`, SSA opaque-ID provenance, and durable Saga checkpointing.
- Added wire/DOM-effect `CommitInterceptor`, full-DOM `observe_schema` + transactional `stage_form`, and `StepwiseHealer` for live-mounted modal re-grounding.
- Added cross-rail read-back oracles (`verify_sqlite_ro`, FlateDecode PDF `3 Tr`/`7 Tr`-filtered `verify_pdf_readback`, and `verify_cross_tab_dom`).
- Added `ShadowObserver` multi-trace `PortalPack` induction, 4-mutant offline qualification, `MicroHandoffSession`, `probe_before_click` occlusion/hover check, `OnlineACICalibrator`, Ed25519 receipts, live CDP/Playwright `runner`, CLI (`openadapt-kernel`), and stdio JSON-RPC 2.0 MCP server.
