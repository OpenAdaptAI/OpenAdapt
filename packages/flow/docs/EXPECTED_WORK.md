# Expected-work reconciliation

Did everything that arrived get done? This command starts from the list of
what arrived, not from a worker's log, so work that never started shows up
too. It only reads.

```bash
openadapt-flow expected-reconcile \
  --spec intake.yaml --arrivals arrivals.jsonl --destination export.json \
  --worker-log agent-log.jsonl \
  --out-json report.json --out-html report.html
```

Every arrival gets exactly one result, and the results always add up to the
number received:

| Result | Meaning |
|---|---|
| `newly_confirmed` | One record, and every required field matches. |
| `already_satisfied` | The same, but the record was there before the item arrived. |
| `validly_closed_or_repeat` | Closed at intake, or linked as a repeat of another arrival. |
| `open_within_deadline` | No record yet, and not late. |
| `overdue_unconfirmed` | No record, and the deadline has passed. |
| `needs_review` | A field differs, or the evidence is unclear. |

Destination records that belong to no arrival are listed separately. So are
records that may belong to one, but not for certain. If the
destination can't be listed in full, the report says they were not looked for.

## The spec

The spec is data. A new kind of work needs a new spec, not new code.

```yaml
schema_version: openadapt.expected-work/v1
title: Request intake
id_field: request_id
match_keys:                    # all must match to find the record
  - {name: request_id, kind: code, destination_field: external_ref}
fields:                        # kinds: text, code, date, amount
  - {name: full_name, kind: text, destination_field: name}
  - {name: start_date, kind: date, destination_date_order: mdy}
  - {name: comment, required: false}
destination:
  record_id_field: record_no
  created_at_field: entered_at # optional; tells "already there" from "new"
received_at_field: received_at
deadline_field: due_at         # or deadline_hours, counted from received_at
status_field: status
closed_values: [cancelled]
repeat_of_field: repeat_of
owner_field: owner
timezone: UTC                  # for times written without a zone
```

A spec that gives the same name twice at any level is refused, and so is a YAML
merge key (`<<`): either could drop a check without a word.
`ExpectedWorkSpec.model_validate_json` refuses repeated names too.

Files are a JSON list, JSON Lines (`.jsonl`), or an object with the list under
`arrivals`, `records` or `claims`. A destination object may add `observed_at`,
and `"complete": false` when the export was cut off: a missing record then
means "couldn't be read", never "not done". A worker log entry has
`obligation_id`, `claimed_status` and optionally `worker_kind` and
`claimed_at`.

## When it isn't sure

These go to `needs_review`: an id used by two arrivals with no repeat link, a
repeat link that leads nowhere, one record that two arrivals both point to, a
record with a blank id or an id another record also has, a record missing from
the destination's own full list, times that contradict
each other (a record made after the destination was looked at, or after the time
the report is judged at; an item that arrived after that time), a
date that reads two ways, no readable deadline, and any failed read.

## The worker log

The accounting is finished before the log is opened. An item a worker called
`done`, `completed` or `success` that isn't confirmed is flagged as a false
completion claim. Its result doesn't change.

## Spot checks

The report picks confirmed items at random for a person to look up. Until
someone does, it says "unmeasured" and gives no error rate. Add the
answers from Python: `with_spot_checks(report, {"REF-1": "correct"})`
adds the measured miss rate and its 95% upper limit. An item found wrong then
needs attention, though its result stays as it was. While any sampled item has no
answer, the report counts what was checked and gives no limit for all items.

Answers can be added in parts: earlier ones are kept. An answer that contradicts
an earlier one is refused. To correct one, pass `replace=True` with every answer;
the earlier ones are then dropped.

The sample is split between newly confirmed and already present items, and each
group has its own limit. The limit is exact for a random sample from a known
number of items (hypergeometric): with one group of 300, 22 checked and none
wrong give 12%. When every item was checked, it is the share found wrong. With
two groups, the combined limit takes each group's limit at 97.5% and weighs it
by the group's size. That holds however the sample was split, and can differ
from a single-group limit depending on each group's size and sampling rate. It covers that report's confirmed items only. A sample too small
to reach both groups gives no combined limit.

## Exit codes

- `0`: nothing overdue, nothing to review, no false completion claim
- `1`: at least one of those
- `3`: the spec or an input can't be used, or the arrival list is empty

Records with no arrival are reported but don't change the exit code. A missing
or unknown flag exits `2`.

Both report files are written in full before either replaces an old one. If the
second can't be put in place, the first is put back as it was. If even that
fails, the message says which file is new and where the old one is.

## Reading the destination from Python

`build_report` takes any reader with `read` and `list_record_ids`:

- `SnapshotDestinationReader`: an export file. The command uses this one.
- `ScreenReopenReader`: a function you supply reopens the record on screen. The
  screen must show the arrival's own keys, and your function must return the
  record's id in `record_ids`, or nothing is confirmed. Your function must only
  navigate and read; the reader can't check that.
- `ReadOnlyHttpReader`: sends `GET` or `HEAD` to hosts you list, and refuses
  anything else before sending.

The report contains the field values it compared. The command writes it
readable by its owner only.
