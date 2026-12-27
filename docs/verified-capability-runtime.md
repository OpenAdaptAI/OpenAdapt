# Verified Capability Runtime (Preview)

> **Status:** Synthetic preview (`openadapt.capability_runtime`, `openadapt.capability_eval`). All 8 fault-injection scenarios are verified in-memory across Accounts Payable and Clinical Draft packs; live staging benchmarks on real applications (Odoo, OpenEMR) are the next milestone.

## Why It Exists

AI agents frequently click **Save** and report "done" even when:
- the payload changed after human approval (`$100` → `$1,000,000`),
- a prompt-injected document tried to click a forbidden button (`Release Payment`, `Wire`, `Sign Note`),
- a concurrent user edited the record during approval, or
- an uncertain save was blindly retried and duplicated.

OpenAdapt's **Verified Capability Runtime** separates **how an action runs** (API, compiled replay cache, or frontier computer-use agent) from **what is permitted** and **how success is independently proven**.

## Four Core Guarantees

1. **Approve exactly what runs:** Every consequential action requires a single-use, expiring, domain-separated Ed25519 approval (`openadapt.approval.v1|`) bound to `sha256(canonical_json(intent))`, `contract_id`, `contract_version`, `entity_id`, and `principal_id`. Changing any field after approval fails closed (`approval_intent_digest_mismatch`).
2. **Prove every save:** After execution, an independent verifier reads back the target state. Uncertain outcomes set a persistent SQLite reconciliation lock (`needs_reconciliation`) that blocks retries—even with mutated payloads—until an authorized principal explicitly clears the lock with an audited reason.
3. **Interchangeable actuators with drift recovery:** Register any combination of `SanctionedAPIActuator`, `CompiledCacheActuator` (disposable replay cache), and `FrontierCUAActuator` behind one `CapabilityContract`. When a compiled path raises an explicit pre-write `ActuatorDriftError`, `ActuatorRouter` invalidates the cache, falls back to the CUA under the same approval/policy rules, and opportunistically re-caches after verified success.
4. **Domain-agnostic core + pluggable `DomainPack`s:** Core knows bytes, digests, principals, locks, and receipts. Vertical meaning (intent schemas, per-action risk policies, preconditions, and verifiers) lives in versioned `DomainPack`s—zero core diffs required to add Accounts Payable, Healthcare, Insurance, or ERP.

## What Approval Covers — and What It Doesn't

| Covered by `CapabilityRuntime` | Not Covered (Must Be Enforced by Host/Pack) |
|---|---|
| Full canonical `intent_sha256` match against Ed25519 signature | Misconfigured or overly permissive `DomainPack.action_policy` |
| Single-use nonce consumption & expiry enforcement | Bypassing `PolicyGate` if a custom actuator mutates external state without invoking `gate.check_action` |
| Per-entity serialization & persistent reconciliation locks | OS-level isolation / endpoint EDR / network egress controls outside the runtime |
| Independent read-back verification & signed `CapabilityReceipt` | Same-screen-only read-backs where the target app buffers unsaved edits in memory |

## Interactive 15-Second Demo

Open [`demo/approval_tamper_demo/index.html`](../demo/approval_tamper_demo/index.html) directly in any browser (zero backend required) to test:
1. Approving a `$100` invoice,
2. Tampering the amount to `$1,000,000` → **`BLOCKED`**,
3. Restoring `$100` → **`CONFIRMED`** + downloadable JSON receipt,
4. Replaying the same approval → **`BLOCKED (already used)`**,
5. Prompt-injecting `"Wire $50,000"` → **`BLOCKED by PolicyGate`**.

## Minimal Python Example (First Receipt in <60 Seconds)

```python
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from openadapt.capability_runtime import (
    ActuatorRouter,
    CapabilityContract,
    CapabilityRiskClass,
    CapabilityRuntime,
    PolicyGate,
    ProposedAction,
    SanctionedAPIActuator,
    sign_capability_approval,
    verify_capability_receipt,
)

contract = CapabilityContract(
    capability_id="ap.stage_invoice_payment",
    version="1.0.0",
    risk_class=CapabilityRiskClass.REVERSIBLE_DRAFT,
)
ledger_db = {"INV-1": {"amount": 0}}

def stage_invoice(intent: dict, gate: PolicyGate) -> dict:
    gate.check_action(ProposedAction(kind="click", target_label="Save Draft"), contract=contract)
    ledger_db[intent["invoice_id"]]["amount"] = intent["amount"]
    return {"saved": True}

runtime = CapabilityRuntime(
    router=ActuatorRouter([SanctionedAPIActuator("api", stage_invoice, [contract.capability_id])])
)
approver_key = Ed25519PrivateKey.generate()
intent = {"invoice_id": "INV-1", "amount": 100}
approval = sign_capability_approval(
    signing_key=approver_key,
    contract=contract,
    entity_id="INV-1",
    intent=intent,
    principal_id="controller@company.example",
)

receipt = runtime.execute(
    contract=contract,
    entity_id="INV-1",
    intent=intent,
    precondition_check=lambda: None,
    independent_verifier=lambda _out: ledger_db["INV-1"]["amount"] == 100,
    signed_approval=approval,
    trusted_approval_key=approver_key.public_key(),
)
assert receipt.status == "confirmed"
assert verify_capability_receipt(receipt, trusted_public_key=runtime.signing_key.public_key())
```

## Certifying Any Actuator with the 8-Fault Harness

Run the 2-vertical (Accounts Payable + Clinical Draft) 8-fault certification suite locally:

```bash
PYTHONPATH=".:packages/flow:packages/verify/src:packages/types" \
  pytest -v tests/test_horizontal_capability_runtime.py
```
