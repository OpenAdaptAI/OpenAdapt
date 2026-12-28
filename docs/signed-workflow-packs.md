# Universal Signed Workstation Runner & Declarative Workflow Packs

OpenAdapt separates **endpoint execution** from **vertical workflow logic**.
Instead of shipping custom desktop agents, unsigned scripts, or browser
extensions to customer workstations, vertical SaaS vendors and enterprise IT
teams deploy the unchanged, MIT-licensed, code-signed **OpenAdapt Runner** and
deliver domain workflows as signed, data-only **Workflow Packs**
(`openadapt.workflow-pack/v1`).

## The 5-Object Trust Model

Every workstation action is governed by five cryptographically linked objects:

| Object | Schema / Binding | Role |
| --- | --- | --- |
| **Workstation Profile** | `openadapt.workstation-profile/v1` (Ed25519) | Pins operator identity, allowed server origins, trusted pack-signing keys, update channel, and monotonic guard policy (`build ∩ admin ∩ signed_profile ∩ server_grant`). |
| **Signed Workflow Pack** | `openadapt.workflow-pack/v1` (Ed25519) | Immutable, versioned, data-only workflow definition authored by the operator or vendor—no executable code. |
| **Job** | Bound to `pack_id`, `pack_version`, `entity_id`, inputs | Server-dispatched work item validated against the active profile and pack parameter schema before any step runs. |
| **Single-Use Human Approval** | `openadapt.approval.v1\|` (Ed25519, expiring nonce) | Binds an explicit human sign-off to `sha256(canonical_json(intent))`, `entity_id`, and `principal_id`. Consumed once; tampering or replay fails closed. |
| **Signed Receipt** | Ed25519 runner signature | Tamper-evident audit record capturing pack digest, step trace, verification results, and terminal status (`confirmed`, `blocked`, or `needs_reconciliation`). |

## Zero Vendor Code on the Workstation

The OpenAdapt Runner executes declarative packs inside a strict, fail-closed
boundary so vendors never need to install custom executables or plugins on
customer machines:

- **Data-only bounded declarative steps:** Packs contain only typed step
  primitives (focus/locate, read, assert, hold, write, read-back) with explicit
  step-count limits and per-step timeouts. Arbitrary shell execution, `eval`,
  and dynamic code loading are structurally absent from the schema.
- **Explicit mutation boundary (`first_mutation_step_index`):** Every pack
  declares the exact step index where external state mutation begins. Steps
  before `first_mutation_step_index` are strictly read-only and precondition
  checks. Crossing the mutation boundary requires all prior checks to pass and
  a valid, unconsumed Single-Use Human Approval whenever policy demands one.
- **App, window, and origin allowlists:** `WorkstationGuard` enforces the
  intersection of the Workstation Profile and the Workflow Pack's allowed
  applications, window titles/identifiers, and URL origins. Focus drift,
  unexpected modals, or out-of-scope origins abort execution before mutation.

## The 4 Verification Primitives

Workflow Packs verify state before, during, and after mutation using four
built-in primitives:

1. **`assert_field_digest`** — Hashes one or more live target fields (canonical
   SHA-256) and compares against the pre-approval snapshot digest. Blocks
   stale-record writes if another user modified the record while approval was
   pending.
2. **`assert_field_state`** — Asserts live structural preconditions (for
   example, record status is `Draft`, target field is editable, or expected
   entity identifier is visible) prior to entering the mutation phase.
3. **Confirmation-bound pre-dispatch `reserve_hold`** — Acquires a per-entity
   serialization hold bound to the approval nonce and `intent_sha256`
   immediately before `first_mutation_step_index`. Prevents duplicate dispatch
   and transitions uncertain outcomes into `needs_reconciliation` until an
   authorized operator clears the lock.
4. **`readback_field_equals`** — Independently reads back persisted target
   values after the write completes (verifying committed state rather than an
   uncommitted UI buffer) and requires equality with the approved intent before
   emitting a `confirmed` Signed Receipt.

## Two-Tier Signing Model

Organizations can adopt the signed runner through either of two trust tiers:

- **Tier 1 — Official OpenAdapt Runner (MIT):** Built from this repository's
  MIT source by GitHub Actions and code-signed for Windows via the
  [SignPath Foundation](../CODE_SIGNING_POLICY.md) (and Apple Developer ID
  notarization for macOS releases where enabled). Vendors deploy the unmodified
  runner alongside their own signed Workstation Profile and Signed Workflow
  Packs—inheriting established binary provenance without maintaining custom
  installers.
- **Tier 2 — Reproducible White-Label OEM Build Kit:** Enterprises or ISVs
  that require their own publisher identity, corporate branding, or internal
  PKI can build the identical MIT runner source reproducibly and sign the
  resulting MSI/PKG with their own code-signing certificate while retaining
  full `openadapt.workstation-profile/v1` and `openadapt.workflow-pack/v1`
  compatibility.

## Quickstart: Sign and Execute a Declarative Workflow Pack

```python
from openadapt.workflow_pack import (
    WorkflowPack,
    WorkflowPackExecutor,
    WorkflowStep,
    sign_workflow_pack,
)
from openadapt.workstation_profile import generate_ed25519_keypair

priv_key, pub_key_b64 = generate_ed25519_keypair()

pack = WorkflowPack(
    schema="openadapt.workflow-pack/v1",
    pack_id="ap.stage_invoice_draft",
    version="1.0.0",
    allowed_origins=["https://erp.example.com"],
    first_mutation_step_index=3,
    steps=[
        WorkflowStep(kind="assert_field_state", field="status", expected="Draft"),
        WorkflowStep(kind="assert_field_digest", field="amount", expected_sha256="..."),
        WorkflowStep(kind="reserve_hold", entity_field="invoice_id"),
        WorkflowStep(kind="write_field", field="amount", value_ref="intent.amount"),
        WorkflowStep(kind="readback_field_equals", field="amount", value_ref="intent.amount"),
    ],
)

signed_pack = sign_workflow_pack(pack, signing_key=priv_key, key_id="vendor-2026")
executor = WorkflowPackExecutor(trusted_public_keys={"vendor-2026": pub_key_b64})
receipt = executor.execute(signed_pack, job=job, signed_approval=approval, adapter=adapter)
assert receipt.status == "confirmed"
```

## Related Documentation

- [Code Signing Policy](../CODE_SIGNING_POLICY.md) — SignPath Foundation
  signing scope, team roles, and Workstation Profile privacy disclosures.
- [Verified Capability Runtime](./verified-capability-runtime.md) — Approval
  cryptography, reconciliation locks, and the 8-fault certification harness.
