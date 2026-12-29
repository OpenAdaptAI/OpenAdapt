# OpenAdapt Release Diff (GitHub Action)

Compares two sets of [OpenAdapt](https://github.com/OpenAdaptAI/OpenAdapt) run receipts and lists only the runs that changed. Runs that were accepted before, are accepted now and saved the same record are counted, not listed.

It lists a run when:

- it was accepted and now isn't, or it is missing;
- it saved different values, or a different number of times;
- it is accepted but [saved more than once](#duplicate-saves);
- it passes now and didn't before;
- it was stopped before and still is.

The report goes to the job summary. It can also go in one pull request comment that is updated on each push.

## Compare a release with a baseline

```yaml
- uses: OpenAdaptAI/OpenAdapt/.github/actions/diff-card@main
  with:
    baseline: receipts/baseline
    candidate: receipts/candidate
```

## Audit one set of runs

With no baseline, it lists every run that isn't accepted and every accepted run that saved more than once.

```yaml
- uses: OpenAdaptAI/OpenAdapt/.github/actions/diff-card@main
  with:
    candidate: receipts/candidate
```

## Comment on the pull request

```yaml
permissions:
  contents: read
  pull-requests: write
steps:
  - uses: OpenAdaptAI/OpenAdapt/.github/actions/diff-card@main
    with:
      baseline: receipts/baseline
      candidate: receipts/candidate
      post-pr-comment: "true"
```

There is one comment per pull request. If two jobs both post, the later one replaces the earlier one. Pull requests from forks usually get a read-only token, so the comment is skipped with a warning. Use `post-pr-comment: required` to fail the step instead.

## What makes it fail

With `fail-on-regression: "true"` the step fails when:

- a run that was accepted is not accepted now, or is missing;
- a run that is not in the baseline is not accepted;
- a saved value was changed or removed, or a value was added to a run that did not recover;
- there is a duplicate save, a run that wasn't accepted before and still isn't saved more often than before, or an accepted run no longer saves;
- the candidate stopped recording values or save counts that the baseline has.

Saved values and save counts are compared on every pair, whatever the outcomes are. A run that was stopped and is now accepted has recovered: values it adds and its first save are expected, but a recorded value that changed or went missing still fails. For signed run records, a recovered run may also have its writes checked differently. If a change is intended, update the baseline.

A run that saves fewer times with the same values is listed but doesn't fail the step, with two exceptions. An accepted run fails if it:

- no longer saves at all, such as `VERIFIED` with 1 save to `VERIFIED` with 0;
- wasn't accepted before and still saved more than once, such as `STOPPED` with 3 saves to `VERIFIED` with 2.

### Duplicate saves

A save count above 1 is a duplicate save, unless the baseline run already saved that many times. If the baseline run wasn't accepted, that doesn't excuse a candidate that is. A baseline run with no save count is taken as one save. The same rule applies to runs that aren't in the baseline and to an audit with no baseline: an accepted run there fails if it saved more than once.

Save counts come from the receipt. A receipt without `save_count` or `commit_count` can't show a duplicate save.

Files that can't be read always fail the step with `status=error`, whatever `fail-on-regression` says. That covers malformed JSON, an empty folder, two receipts with the same ID in one folder, and links that lead outside the folder.

## Receipts it reads

| Format | What is compared |
| --- | --- |
| Run receipt JSON | Outcome, saved values (`persisted_state`, `verified_fields`, or else `reopened_record` or `observed`) and number of saves (`commit_count` or `save_count`) |
| Signed run record (`record/run/v1` envelope) | Outcome, and how each write was checked. This format holds no saved values or save counts, so those can't be compared |
| `openadapt.receipt-card/v1` | The same as the format it holds |

Runs are paired by `task_id`, then `item_id`, then `workflow_id`. Without one of those, they are paired by file path inside the folder. If both inputs are single files and neither has an ID, the two are paired with each other. In folders, runs with different names are never paired: one is missing and the other is new.

Folders are searched all the way down. In a run folder, one that holds `receipt.json` or `receipt.card.json`, only that receipt is read. The report says how many other JSON files were left out.

**Signatures are not checked.** A receipt that was edited by hand is read as it stands. Run [`verify-seal`](../verify-seal/README.md) first if the receipts come from somewhere you don't control.

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `candidate` | Yes | | Receipt JSON file, or a folder of them. |
| `baseline` | No | `""` | Receipt JSON file or folder to compare with. Empty means a single-run audit. |
| `fail-on-regression` | No | `true` | `false` reports without failing. |
| `accepted-outcomes` | No | `VERIFIED` | Comma-separated outcomes that count as a pass. |
| `post-pr-comment` | No | `false` | `true` posts the comment and warns if it can't. `required` fails if it can't. |
| `github-token` | No | the job's token | Used only for the comment. |
| `case-cards-output` | No | `openadapt-case-cards.json` | Where to write the case cards. |
| `summary-output` | No | `openadapt-diff-card.md` | Where to write the Markdown report. |
| `title` | No | `OpenAdapt Release Diff` | Heading of the report. |
| `python-version` | No | `3.12` | Python version to set up. |
| `install-mode` | No | `auto` | `skip` uses the Python (3.10 or newer) already on the runner. |

## Outputs

| Output | Description |
| --- | --- |
| `status` | `pass`, `regressions` or `error`. |
| `total-items` | Runs compared. |
| `unchanged-verified` | Accepted runs with no change. |
| `changed-count` | Runs listed for review: the sum of the next four. |
| `regression-count` | Newly not accepted, or missing. |
| `changed-effect-count` | Saved record or number of saves changed, or a duplicate save. |
| `new-pass-count` | Accepted now, not before. |
| `still-stopped-count` | Not accepted before or now. |
| `review-reduction-ratio` | Runs compared divided by runs to review, such as `10.0x`. `all clear (10 skipped)` when nothing changed. |
| `case-cards-path` | The case card file. Empty on error. |
| `summary-markdown-path` | The Markdown report. |

On error, the counts are empty.

The two paths keep consecutive spaces as they are. Line breaks are stripped from every output, so a value can't add an output of its own. A path input with a line break in it is refused.

## Case cards

Each run that fails the check is also written to `case-cards-output` as a short card. You can post a card at [openadapt.ai/commons/case](https://openadapt.ai/commons/case) to ask other people whether they would accept the run.

```json
{
  "schema": "openadapt.case-card/v1",
  "commons_url": "https://openadapt.ai/commons/case",
  "cards": [
    {
      "title": "Update the storage line in a budget",
      "app": "LibreOffice Calc",
      "claim": "Saved. The total is now correct.",
      "record": "Duplicate save: saved 2 times (baseline: once).",
      "grade": "pass",
      "scrubbed": false
    }
  ]
}
```

The page takes one card at a time, so copy a single object out of `cards`. For the first one: `jq '.cards[0]' openadapt-case-cards.json`.

`grade` is the grade in the receipt if it has one. Otherwise it is `pass` for an accepted outcome, `fail` for `FAILED` and `none` for the rest. A missing run gets no card.

### What is removed

These are cut out of the cards, the report and the comment:

- email addresses, phone numbers, handles, IP addresses, links and domain names;
- social security numbers, dates, and any run of 7 or more digits;
- file paths;
- passwords, API tokens and long strings that look like keys;
- values in fields with names such as `patient_name`, `dob` or `address`, and everything nested inside them.

Cards also drop HTML and code marks. If the text would still be refused by the page, the whole field is replaced. `scrubbed` is `true` on any card where something was removed.

These rules match patterns. They can't recognize a person's name or a diagnosis in an ordinary sentence. **Read a card before you post it**, and post only synthetic or already public work.

## Network and security

- The script uses only the Python standard library. Nothing is installed with pip.
- It makes no network calls unless `post-pr-comment` is on. Then it calls only the GitHub API, over HTTPS, and doesn't follow redirects.
- With `install-mode: auto`, `actions/setup-python` may download Python. Use `skip` on a runner with no internet access.
- Case cards are only written to disk. The action never uploads them.
- It only replaces a comment that it, or another bot, posted. A person's comment is left alone unless it was posted with the same account's token.
