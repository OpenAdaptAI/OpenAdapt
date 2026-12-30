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

Destination records that belong to no arrival are listed separately. If the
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

Files are a JSON list, JSON Lines (`.jsonl`), or an object with the list under
`arrivals`, `records` or `claims`. A destination object may add `observed_at`,
and `"complete": false` when the export was cut off: a missing record then
means "couldn't be read", never "not done". A worker log entry has
`obligation_id`, `claimed_status` and optionally `worker_kind` and
`claimed_at`.

## When it isn't sure

These go to `needs_review`: an id used by two arrivals with no repeat link, a
repeat link that leads nowhere, one record that two arrivals both point to, a
date that reads two ways, no readable deadline, and any failed read.

## The worker log

The accounting is finished before the log is opened. An item a worker called
`done`, `completed` or `success` that isn't confirmed is flagged as a false
completion claim. Its result doesn't change.

## Spot checks

The report picks confirmed items at random for a person to look up. Until
someone does, it says "unmeasured" and gives no error rate. Add the
answers from Python: `with_spot_checks(report, {"REF-1": "correct"})`
adds the measured miss rate and its 95% upper limit (Clopper-Pearson). With 22
checked and none wrong, the limit is 12.7%. It covers that report's confirmed
items only.

The sample is split between newly confirmed and already present items. When one
group is very small it gets one item more than its share, so the combined limit
is approximate then; each group also has its own.

## Exit codes

- `0`: nothing overdue, nothing to review, no false completion claim
- `1`: at least one of those
- `3`: the spec or an input can't be used, or the arrival list is empty

Records with no arrival are reported but don't change the exit code. A missing
or unknown flag exits `2`.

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
