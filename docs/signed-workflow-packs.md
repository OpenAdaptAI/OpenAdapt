# Signed Workflow Packs Over Flow IR

OpenAdapt separates **endpoint execution** from **vertical workflow logic**.
Instead of shipping custom desktop agents, unsigned scripts, or browser
extensions to customer workstations, operators deploy OpenAdapt alongside a
signed **Workstation Profile** (`openadapt.workstation-profile/v1`) and deliver
domain workflows as signed **Workflow Packs** (`openadapt.workflow-pack/v1`)
that cryptographically wrap OpenAdapt Flow IR (`packages/flow`) bundles.

## The 5-Object Trust Model

Every workstation action is governed by five cryptographically linked objects:

| Object | Schema / Binding | Role |
| --- | --- | --- |
| **Workstation Profile** | `openadapt.workstation-profile/v1` (Ed25519) | Pins operator identity, control-plane origin, `trusted_pack_signing_keys`, `allowed_operations`, update channel, and monotonic guard policy (`build ∩ admin ∩ signed_profile ∩ server_grant`). |
| **Signed Workflow Pack** | `openadapt.workflow-pack/v1` (Ed25519) | Immutable, serial-numbered envelope of `FlowOperationContract` entries. Each operation pins an exact Flow IR bundle via `flow_bundle_sha256`, `flow_ir_version`, and `entry_workflow_id`. |
| **Job / Request** | Bound to `pack_id`, `pack_serial`, `operation_name`, `entity_id`, `params` | Dispatched work item checked against `WorkstationProfile.allowed_operations`, `PackWatermarkStore`, and the contract's surface, origin, path, and app allowlists. |
| **Single-Use Human Approval** | `openadapt.approval.v1\|` (Ed25519, expiring nonce) | Binds an explicit human sign-off to `sha256(canonical_json(intent))`, `entity_id`, and `principal_id`. Consumed once; tampering or replay fails closed. |
| **Signed Receipt** | `CapabilityReceipt` (Ed25519) | Tamper-evident audit record capturing pack digest, operation trace, independent readback result, and terminal status (`completed`, `blocked`, `paused`, or `needs_reconciliation`). |

## Flow-Native Envelope (Zero Parallel IR)

`WorkflowPack` does not define a second workflow language. Instead, every
`FlowOperationContract` binds an existing Flow IR bundle to strict workstation
execution invariants:

- **Cryptographic bundle binding:** `flow_bundle_sha256` (computed with
  `compute_flow_bundle_sha256`) pins the canonical JSON of the Flow IR bundle
  identified by `flow_ir_version` and `entry_workflow_id`.
- **Multi-surface scope allowlists:** Each contract declares `target_surfaces`
  (`web`, `windows_uia`, `macos_ax`, `citrix`, `rdp`, `api`),
  `allowed_origins`, `allowed_path_prefixes`, and `allowed_apps`, enforced
  alongside `WorkstationGuard` before every step.
- **Explicit mutation boundary (`first_mutation_step_id`):** Mutation contracts
  require `identity_selector`, `first_mutation_step_id`, allowlisted
  `safe_action_labels`, and a `ReadbackContract` with `mode != "none"`.
- **Durable anti-downgrade watermarks:** `PackWatermarkStore` persists the
  highest verified `pack` serial and `profile` revision in SQLite
  (`pack_watermarks(kind, item_id, max_serial)`) so rollback attempts fail
  closed across restarts.

## Precondition & Independent Readback Verification

Before and after crossing `first_mutation_step_id`, the runtime enforces four
verification controls:

1. **On-screen identity check (`identity_selector`)** — Required on every
   mutation contract so `entity_id` is verified live on the target surface
   before any write begins.
2. **Stale-record & state checks (`prior_digest_selector`, `prior_state_selector`)** —
   Verifies canonical SHA-256 digests (`compute_text_sha256`) and expected or
   forbidden state literals (`expected_prior_state`, `forbidden_prior_state`)
   while holding the per-entity serialization lock.
3. **Policy-gated action labels (`safe_action_labels`)** — Every mutating UI
   action is checked against `PolicyGate` and the contract's explicit
   non-attestation button allowlist.
4. **Independent readback (`ReadbackContract`)** — Mutations require
   `mode="fresh_get_separate_context"` (with an explicit `readback_path`) or
   `mode="independent_api"`. In-page reload is structurally rejected by the
   schema.

## Quickstart: Sign and Configure a Flow-Backed Workflow Pack

```python
from openadapt.workflow_pack import (
    FlowOperationContract, ReadbackContract, WorkflowPack,
    compute_flow_bundle_sha256, sign_workflow_pack,
)
from openadapt.workflow_pack_executor import WorkflowPackExecutor
from openadapt.workstation_profile import (
    generate_ed25519_keypair, reference_accounts_payable_profile, sign_workstation_profile,
)

prof_key, prof_pub = generate_ed25519_keypair()
pack_key, pack_pub = generate_ed25519_keypair()
profile = reference_accounts_payable_profile(prof_pub).model_copy(
    update={"trusted_pack_signing_keys": {"pack-2026": pack_pub}, "allowed_operations": ("invoice.stage_draft",)}
)
signed_profile = sign_workstation_profile(profile, prof_key, key_id="prof-1")
op = FlowOperationContract(
    operation_name="invoice.stage_draft", action_kind="mutation",
    flow_bundle_sha256=compute_flow_bundle_sha256(flow_bundle),
    entry_workflow_id="stage_invoice_draft",
    allowed_origins=("https://erp.acme-finance.example",),
    identity_selector="#invoice-id", first_mutation_step_id="fill_amount",
    safe_action_labels=("Save Draft",),
    readback=ReadbackContract(mode="fresh_get_separate_context", readback_path="/ap/invoices/view"),
)
pack = WorkflowPack(
    pack_id="ap-invoice-pack", serial=1,
    issued_at="2026-01-01T00:00:00Z", expires_at="2027-01-01T00:00:00Z",
    operations=(op,),
)
signed_pack = sign_workflow_pack(pack, pack_key, key_id="pack-2026")
executor = WorkflowPackExecutor(
    signed_profile=signed_profile, profile_trusted_keys={"prof-1": prof_pub},
    pack_trusted_keys=profile.trusted_pack_signing_keys, capability_runtime=runtime, guard=guard, driver=driver,
)
```

Execute reads with `executor.execute_read(signed_pack, "invoice.read", ...)` and
mutations with `executor.execute_confirmed_write(signed_pack, "invoice.stage_draft", ...)`,
persisting minimum accepted serials and profile revisions in `PackWatermarkStore`.

## Related Documentation

- [Code Signing Policy](../CODE_SIGNING_POLICY.md) — SignPath Foundation
  signing scope, team roles, and privacy disclosures.
- [Verified Capability Runtime](./verified-capability-runtime.md) — Approval
  cryptography, reconciliation locks, and the 8-fault certification harness.
