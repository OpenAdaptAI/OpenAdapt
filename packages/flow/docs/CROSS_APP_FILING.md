# File an artifact in another app

Use `openadapt_flow.cross_app_transfer` when one app exports a file and a
second app holds the record it belongs to. The default is to stage a draft
after a person clicks to approve it. The contract is
`openadapt.cross-app-transfer/v1`.

| Source → target | Primary and secondary IDs | Where the runner stops |
| --- | --- | --- |
| Desktop diagnostic viewer → web EMR | Record number and date of birth | Save with Pend, then reopen the draft |
| Desktop diagnostic viewer → legacy desktop EMR | Same pair | Fill the form and leave Sign to the user |
| Bank statement → cloud ERP | Account and invoice numbers | Post only with policy permission and a click |
| Carrier portal → agency management system over VDI | Policy and claim numbers | Save and reopen the draft |

## Build the plan

Capture the source banner and export together. Use the export time and the
digest of the original bytes. Recomputing either when you upload would hide
a stale or replaced export.

```python
from hashlib import sha256

from openadapt_flow.cross_app_transfer import (
    CrossAppTransferPlan, CrossAppTransferRunner, EntityIdentity,
    SourceArtifact, TargetFilingSpec, verify_receipt,
)


def plan_export(record_id, name, second_id, banner, exported, captured_at):
    source = EntityIdentity(
        primary_id=record_id,
        display_name=name,
        secondary_id=second_id,
        source_surface="desktop",
        captured_at_utc=captured_at,
        banner_sha256=sha256(banner).hexdigest(),
    )
    return CrossAppTransferPlan(
        artifact=SourceArtifact(
            artifact_id="export-01",
            artifact_kind="pdf",
            content_sha256=sha256(exported).hexdigest(),
            byte_size=len(exported),
            captured_at_utc=captured_at,
            max_age_seconds=300,
            source_app="Report viewer",
            source_entity=source,
            metadata={"page_count": 1},
        ),
        filing_spec=TargetFilingSpec(
            target_app="Record manager",
            target_surface="browser",
            supports_native_draft=True,
            required_fields={"category": "Report"},
            route_to="review",
        ),
    )
```

Use UTC datetimes. The only metadata keys are `page_count` and `item_count`.
Both take whole numbers from 0 through 1,000,000. Keep plans private. They
contain the actual identifiers, field values and routing.

## Connect the target and review card

```python
def file_export(plan, path_or_bytes, target, reopen, show_card,
                receipt_key, approval_public_key, spent_directory):
    runner = CrossAppTransferRunner(
        target=target,
        receipt_key=receipt_key,
        reopen_verifier=reopen,
        approval_key=approval_public_key,
        used_approvals=spent_directory,
    )
    return runner.run(plan, path_or_bytes, request_approval=show_card)
```

The application supplies the following adapters.

1. `target.read_active_entity(spec)` reads the active banner in the specified
   app and surface on every call. Return `None` if the app, window or record
   is uncertain. The runner compares the banner before showing the card,
   after review and immediately before filling. It checks again before saving
   because focus can change during entry.
2. `show_card(plan)` displays the record, artifact, destination, fields, route
   and authority. Return `None` on cancellation. Only a trusted click handler
   may call `ClickApprovalToken.issue(plan, expires_at_utc, approval_private_key)`.
   Keep that key separate from the receipt signer and the automation.
   The runner checks the signature, plan digest, expiry and `explicit_click`
   method. All workers must share the same protected, persistent directory
   for spent nonces. A failed attempt also consumes its click.
3. `target.fill_form(plan, content)` attaches the verified bytes and fills every
   required field and route. Leave the form open. Return `True` only when
   complete. Bind each action to the checked window and record. If the app
   auto-submits on entry, refuse the operation.
4. `target.save_draft()` can only pend a draft. `target.commit_final()` can
   sign or submit. Each returns `True` on acknowledgment.
5. `reopen(entity, artifact_sha256, spec)` opens the saved record in a fresh
   view or session. Return a `FilingReadback` with the observed entity, the
   digest of the downloaded attachment and its filing status (`draft` or
   `final`). Return `None` if you cannot identify this save. Never echo the
   expected values or reuse the edit form. The adapter owns session isolation.

Both banners must have the same primary ID and name. Omit the secondary ID
on both sides only if the workflow has none. IDs use Unicode NFC and trim
outer whitespace. Case and leading zeros matter. Names ignore case, commas,
spacing and token order. Initials, repeated tokens and suffixes still count.
An unreadable or conflicting banner stops the run with `blocked_entity_mismatch`.

## Choose the stopping point

- `READ_ONLY` checks the banner and export without asking for a click or
  touching the form.
- `STAGE_DRAFT` returns `staged_pending_human_sign`. With a native draft,
  require `readback == "matched"`. With `supports_native_draft=False`, the
  form stays unsaved and readback is `not_attempted`. Only draft staging
  can waive the click with `require_click_approval=False`.
- `COMMIT_FINAL` requires both `policy_allow_commit_final=True` on the
  runner and a fresh click. Only a matching readback yields `committed_final`.

For `failed_write` or `failed_readback`, inspect the target before retrying.
A save may have taken effect. A block at `pre_save` can leave a filled form.

## Verify a receipt offline

Store `receipt.to_json()` exactly as returned. Call
`verify_receipt(serialized, trusted_receipt_public_key)` before using the
status. A valid signature can also describe a blocked or failed run.

The receipt contains the version, outcome, tier, SHA-256 hashes of the
source and last observed target primary IDs, export digest, checkpoint
verdicts, readback verdict and Ed25519 signature. Missing IDs produce
`null`. Treat hashes as sensitive because short IDs can be guessed.

To verify in another implementation, remove `signature`, sort JSON object
keys recursively and encode compact UTF-8 with no extra whitespace. Prefix
the bytes with `openadapt.cross-app-transfer/v1/receipt` and one zero byte.
Verify the hex-decoded signature with the trusted Ed25519 public key.
