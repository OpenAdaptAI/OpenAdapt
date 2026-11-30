# Evidence matcher: migration status

`openadapt_types.evidence` decides whether text on a screen or page proves a
value or a commit. Only a `MATCH` verdict may pass. A value found inside
longer text is `AMBIGUOUS`, never proof. So is a bound value with anything
but unit words beside it (`CLM-1 not found`, `<5`, `250.00 CR`). A label
binds only at the start of a line or after `|`, `;` or a tab, with only
punctuation between, so a label with any word before it doesn't bind
(`Previous Patient ID:`, `Error: Claim ID:`, `Name: Jane Doe Previous MRN:`).
A single-line `Patient: X DOB: Y` therefore doesn't bind `DOB`, which fails
closed. The rules are in the module
docstring. `packages/types/tests/evidence_corpus.json` pins the verdicts on
adversarial cases and true positives.

Several verifiers each had their own text matcher. This page lists every
caller, whether it uses the shared rules yet, and which corpus cases it gets
wrong today.

## Where the module lives

| Copy | Used by | Why a copy |
| --- | --- | --- |
| `packages/types/openadapt_types/evidence.py` | Flow, anyone who depends on openadapt-types | The canonical copy |
| `openadapt/_evidence.py` | The launcher | The launcher installs openadapt-types from PyPI, and only on Python below 3.13. A copy works on every Python and doesn't wait for a types release. |
| `packages/kernel/src/openadapt_kernel/_evidence.py` | The kernel | The kernel depends only on `cryptography`. Depending on openadapt-types would add pydantic to it. |

All three files are byte-identical. `packages/types/tests/test_evidence.py`
and `packages/kernel/tests/test_evidence_vendored.py` fail when a copy drifts.
To change the matcher, edit the canonical file and copy it over the other two.

## Migrated

| Caller | Change |
| --- | --- |
| `openadapt/transducer_obligations.py` `_value_in_text`, used by `diff_readback_against_obligations` and `evaluate_readback_with_completeness` | Read-back now needs `MATCH`. The value must be bound to the obligation's label or be the whole read-back. An obligation whose label came from the prompt (`date`, `CPT code`, an ID's own prefix) must be the whole value of a `Label: value` field on the page, and three things must hold. Every word of that page label must name the obligation's kind (`Charge`, `Total`, `Amount` for an amount; `Visit date`, `Date of service` for a date; `Diagnosis`, `ICD-10 code` for a diagnosis), or, for an ID, be its prefix or a listed name for it (`Claim ID` or `Claim No.` for `CLM-…`, `Medical Record Number` for `MRN-…`). Sharing letters or initials isn't enough: `Claimant ID:`, `Maternal MRN:` and `Mother Record Number:` name another record. The label's line must hold no negation, failure or modal word (`Error`, `not found`, `Unable`, `pending`, `if`). And an ID whose only label is its prefix must be the value of the one field on the page that holds an ID with that prefix; with two such fields, as on a worklist, it isn't verified. So `Copay:`, `Balance due:`, `Requested:`, `Filter:`, `Expected:`, `Due:`, `Today:`, `Prev claim:` and `Superseded by:` don't verify. The label list is small on purpose: a true label it doesn't list (`Supporting reference`, `Submitted`) leaves the value unverified, not verified. A sentence or toast read-back such as `Saved CLM-3 and REF-20.` reports a claimed save, not the saved record, and no longer verifies. `mark_drafted_from_action` only locates values, now on whole tokens. |
| `openadapt/transducer_form_batch.py:257` `_rule_satisfied` | SOP tokens match whole tokens, so `signed` no longer matches `unsigned`. |
| `packages/kernel/src/openadapt_kernel/oracles.py` `token_boundary_check`, used by `verify_sqlite_ro`, `verify_pdf_readback`, `verify_cross_tab_dom` and `nondom_adapter` | A value is cited only on `MATCH`. It must equal a structured binding (DOM field, table row, SQLite column), be bound to its key or an alias in the text, or be the whole text. Of the DOM bindings, only those that name the key best count, and a binding key names the key only when its words are the key's words: `Previous Member ID`, `member_id_old` and `Member ID (previous)` are not `member_id`, while `State` still names `state_code`. An input's name, id, test id and label are scored apart. A select's option text is a separate candidate, not glued to its value. |

## Flow's `compare_value`

`packages/flow/tests/test_evidence_parity.py` runs the corpus through
`readback_values.compare_value` (with `exact=False` and the case's label). It
fails when Flow passes a case the shared module refuses, unless the case is
listed there.

- **Flow is looser on 20 cases.**
  - For a value of three characters or fewer, `compare_label_bound_value`
    (`readback_values.py`) compares only the first token of the bound value.
    So `Dose: 5 mg then 10 mg`, `Dose: 5 mg was not saved` and `Dose: 5 mg
    (rejected)` pass `5`.
  - Flow's label extraction binds a label after other words in its field or
    in the cell before it: `Previous Patient ID:`, `Former Name:`, `Error:
    Claim ID:`, `Name: Jane Doe Previous MRN:`, `Status: superseded Claim
    ID:`, `Previous | MRN:` and `Previous:  MRN:`, among others.

  These need a Flow follow-up.
- **Flow is stricter on seven cases.** Its label extraction stops at the
  first comma (`Total: $1,250.00`, `DOB: Nov 29, 2026`), runs to the end of
  the line (`Patient: John Smith DOB: …`), and doesn't read a quoted JSON
  key. Its number kind needs a plain number (`(250.00)`). And it calls an
  ambiguous date ambiguous even when both strings are identical. These are false refusals,
  not false passes. The test lists each one.

## Not migrated yet

`packages/flow/tests/test_evidence_pending_callers.py` and
`tests/test_evidence_pending_callers.py` run the corpus's refusal cases
against these callers. A case the caller passes today is marked
`xfail(strict=True)`, with a reason naming the change that fixes it. When
that change lands, the case starts passing and the strict marker turns it
into a failure. Delete the marker then.

### `packages/flow/openadapt_flow/guard.py:187` `check_identity`

A pre-write identity gate. It searches the whole screen with a `\w` boundary,
so `-`, `,`, `.` and `/` end a token. It verifies 57 of the 68 field refusal
cases.

The field-bound identity guard (PR #2786, merged) refuses 21 of them: the larger-total, partial-date, hyphenated-name,
worklist, negative-number, two-values, time, email and
label-bound-to-another-value cases, `name-with-suffix-word`, and the
`<`, `>`, `~`, `≤` and `≥` comparators.

Their markers are deleted. It still verifies the other 36, which have no fix yet:

- Words beside the value in its field: `bound-dose-not-saved`,
  `bound-dose-rejected`, `bound-amount-failed`, `bound-amount-pending`,
  `bound-claim-not-found`, `bound-claim-void`, `bound-diagnosis-ruled-out`,
  `labelled-code-first-token`, `labelled-name-with-aside`,
  `name-aside-another-patient`
- Signs and suffixes: `comparator-plus-suffix`, `trailing-minus`,
  `credit-suffix`, `debit-suffix`
- A label after a modifier word: `label-after-previous`,
  `label-after-former`, `label-after-previous-name`, `label-after-error`,
  `label-after-error-dash`
- A label after an earlier field or a cell: `label-after-another-field`,
  `modifier-after-field-mrn`, `modifier-after-field-claim`,
  `modifier-after-field-name`, `mother-name-after-field`,
  `status-before-label`, `modifier-two-spaces`, `modifier-cell-pipe`,
  `modifier-cell-tab`, `modifier-cell-semicolon`, `heading-two-spaces`,
  `heading-cell-pipe`
- `code-then-second-code`, `mrn-then-second-mrn`, `two-numbers-in-one-field`,
  `name-inside-page-text`, `short-code-in-prose`

### `packages/flow/openadapt_flow/runtime/worklist_copilot.py:1010` `_contains_affirmed_phrase`

Used by `make_pixel_commit_observer` (line 1026). It checks only for negating
words in the two tokens before the phrase. Questions, modal, future and
conditional forms, control labels, and text already on the draft frame all
pass. It affirms 23 of the 31 phrase refusal cases:

- `confirm-dialog-question`, `future-tense`, `to-be-signed`
- `must-be-signed`, `can-be-signed`, `conditional-if`, `conditional-once`
- `toast-with-ok-button`, `menu-item-in-both-frames`
- `previous-signature-in-both-frames`
- `negation-line-below`, `nothing-saved`, `none-saved`, `saved-zero-of-three`,
  `saved-zero-records`, `saved-then-rolled-back`, `saved-then-reverted`,
  `saved-as-draft`, `saved-by-another-user`, `saved-then-undo`,
  `saved-to-outbox`, `saved-previously`, `saved-before`

There is no fix yet. PR #2778 changes the pixel observer so it reads only new
text in the changed region, which addresses the cases where the phrase was
already on the draft frame. It doesn't change this helper's verdicts.

`make_dom_commit_observer` (line 915) also treats a plain substring of the
URL as a commit (`expected_url_substring`). The corpus has no URL cases, so
the tests don't cover it.

### `openadapt/simplex_transducer.py:2989` `_evaluate_verification_frame`

It accepts any non-empty status string that isn't on its denylist, so `Not
saved`, `Saving...` and `Note will be signed by Dr A` all verify. It verifies
all 31 phrase refusal cases.

There is no fix yet. PR #2776 edits this file but leaves this check as it is.

### Not covered by the pending tests

These need a browser or OCR, or they aren't proof checks. They're listed so
nobody counts them as migrated.

- **`packages/flow/openadapt_flow/runtime/replay/confirming.py:1453` `_dom_text_visible`.** It calls `backends/playwright_backend.py:5689` `visible_text_present`, which removes everything but letters and digits and then does a substring test on one element's `innerText`. So `250` is found in `$1,250.00` and `John Smith` in `John Smith-Jones`. This needs a headless browser to test. No PR yet.
- **`packages/flow/openadapt_flow/runtime/program_predicates.py:269` `evaluate_program_predicate`.** Its `text_present` predicate uses the vision tier's fuzzy OCR match (80% contiguous). No PR yet.
- **`openadapt/simplex_transducer.py:785` `_normalize_anchor_for_match`.** Used as a plain substring test at lines 2285, 2758 and 2823, for task scope and leak checks rather than for proof of a write. 62 of the 68 field refusal cases count as present there. It is left for PR #2776's area.
