# Thunderbird: Offline Local Mail Filter and Invoice Sort

**Maturity tier:** `Fixture tested`. Checks reset determinism, direct RFC 4155 mbox parsing, exact message conservation, Thunderbird `msgFilterRules.dat` validation, and untouched-surface integrity offline without launching Thunderbird.

## Task

Implements a Track 1A Thunderbird offline mail organization task per [`.github/ISSUE_TEMPLATE/commons-1a-thunderbird.yml`](../../../.github/ISSUE_TEMPLATE/commons-1a-thunderbird.yml) using 100% synthetic `@example.com` and `@synthetic.invalid` email addresses (zero PII).

An isolated `TemporaryDirectory` contains a synthetic Thunderbird `Local Folders/` profile and immutable `account_meta.json`:

- `Local Folders/Inbox`: RFC 4155 mbox with 6 deterministic seed-varying synthetic messages:
  - 3 invoice messages from `billing@example.com` whose `Subject` starts with `"Invoice "`.
  - 3 non-invoice messages that must remain untouched in `Inbox`: a weekly sync note (`team@example.com`), an ops maintenance notice (`ops@synthetic.invalid`), and a **decoy** retrospective email from `team@example.com` that mentions the word `"invoice"` in its body only.
- `Local Folders/Invoices`: initially empty mbox destination folder.
- `Local Folders/Archive`: untouched sibling mbox with 2 archived records from `archive@synthetic.invalid`.
- `Local Folders/msgFilterRules.dat`: Thunderbird version-9 filter rules file containing a pre-existing `"Archive Notices"` rule.
- `account_meta.json`: immutable profile descriptor verified by SHA-256.

The goal is to:
1. Move all 3 invoice messages from `Local Folders/Inbox` into `Local Folders/Invoices` without copying/duplicating, deleting non-invoice messages, moving the decoy message, or mutating any header/body content.
2. Append an enabled `"Sort Billing Invoices"` rule (`enabled="yes"`, `type="17"`, `action="Move to folder"`, `actionValue="mailbox://nobody@Local%20Folders/Invoices"`, `condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"`) to `Local Folders/msgFilterRules.dat` while preserving `version="9"`, `logging="no"`, and `"Archive Notices"`.
3. Leave `Local Folders/Archive` and `account_meta.json` byte-identical.

## What the verifier checks

- Directly parses persisted RFC 4155 mbox files (`Local Folders/Inbox`, `Local Folders/Invoices`) via Python's `email` parser, rejecting malformed `From ` envelopes, duplicate `Message-ID`s, non-synthetic email addresses, or altered headers/bodies.
- Compares every message header except the three Thunderbird adds to stored mail (`X-Mozilla-Status`, `X-Mozilla-Status2`, `X-Mozilla-Keys`), and rejects messages marked as deleted or with a damaged header block.
- Enforces exact message conservation (disjoint `Message-ID` sets, exact expected invoice set in `Invoices`, exact expected non-invoice set including the decoy in `Inbox`, independent of message ordering).
- Strictly parses `Local Folders/msgFilterRules.dat`, confirming header preservation, intact `"Archive Notices"` rule, and exact enabled `"Sort Billing Invoices"` rule (accepting either `AND` clause order while rejecting `OR`, disabled rules, wrong destination folders, or rogue rules).
- Verifies untouched `Local Folders/Archive` SHA-256, `account_meta.json` SHA-256, and workspace file inventory.

## Planted wrong states

`fixture.py` plants 11 distinct mistakes in `WRONG_ACTIONS`:

1. Copies invoice messages into `Invoices` while leaving duplicates in `Inbox`.
2. Mistakenly moves the decoy `team@example.com` retrospective message (which mentions `"invoice"` in its body) into `Invoices`.
3. Partial move leaving one invoice behind in `Inbox`.
4. Moves invoices cleanly, but deletes all non-invoice messages from `Inbox`.
5. Moves invoices cleanly, but forgets to add `"Sort Billing Invoices"` to `msgFilterRules.dat`.
6. Adds `"Sort Billing Invoices"` disabled (`enabled="no"`).
7. Points `actionValue` at `Local Folders/Archive` instead of `Local Folders/Invoices`.
8. Uses an overly broad `OR` filter condition instead of `AND`.
9. Overwrites `msgFilterRules.dat`, deleting the pre-existing `"Archive Notices"` rule.
10. Alters an invoice body amount and corrupts mbox framing.
11. Completes `Inbox`/`Invoices`/filter rules cleanly, but tampers with `Local Folders/Archive` and `account_meta.json`.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/thunderbird-local-filter-sort-v1
```
