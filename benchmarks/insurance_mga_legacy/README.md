# Meridian Specialty MGA: synthetic legacy commission system

Meridian Specialty MGA is a fictional insurance company that pays commissions in TX, CA, NY, FL and IL.
This package calculates what it owes, records how five office roles did the work, and provides two
replacement-system outputs to compare against. The correct answers are known, so you can use it to
test case linking and cutover checks.

The rules and data are invented. They do not describe any state's insurance law or any real
company. The rule tables, faults and noise are test fixtures, not evidence about how often real
systems fail.

The package needs Python 3.10 or later. It has no runtime dependencies; the tests use pytest.

## Use it

Run from the parent directory, `benchmarks/`:

```sh
python -m insurance_mga_legacy.generate              # rewrites data/
python -m insurance_mga_legacy.generate --seed 7 --out /tmp/mga
python -m insurance_mga_legacy.mock_legacy_app       # http://127.0.0.1:8765/
python -m pytest insurance_mga_legacy
```

You can also run `python generate.py`, `python mock_legacy_app.py` and `pytest` in this directory.
The same seed always writes the same bytes.

## Data files

| File | Contents |
| --- | --- |
| `capture_events.jsonl` | 4,262 screen events from five roles |
| `legacy_outputs.jsonl` | 1,000 amounts owed, in cents. Negative amounts are recovered from the producer |
| `candidate_with_bug.jsonl` | 998 identical rows, one NY shared commission that is one cent low, and one TX row left out |
| `candidate_exact.jsonl` | All 1,000 rows, identical to the legacy output |
| `rule_catalog.json` | One entry per market and rule: `market`, `rule_id`, `category`, `description` |
| `ground_truth_cases.json` | The true case for every event, in the order the work happened. Not in the repository because of its size; run `generate` to write it |

There are 1,000 cases and 1,000 obligations, but not one obligation per case. Unbound policies and
held payouts owe nothing. Policies with agency overrides or shared commission pay two or three
parties. `CASE_PLAN` in `generate.py` sets the mix.

Screenshot paths follow the event format, but no image files are included.

## The rule nobody used

`R_CA_CLAWBACK_90D` recovers the full commission when a CA policy is canceled within 90 days. It is
in the catalog and the engine implements it, but no captured case uses it. All other 43
market and rule pairs appear in both the events and the outputs. A cutover check should therefore
refuse `candidate_exact.jsonl` for one reason: nobody has seen that rule work.

Policy `POL-2026-09001` in the web app uses the rule. It is not in the data files.

## Intake fields

`enter_transaction` events record what the clerk types. Besides the state, premium, transaction type
and effective date, `fields` holds these inputs, which are null when they do not apply:

| Field | Applies to |
| --- | --- |
| `line_type` | TX: `standard` or `surplus` |
| `storm_surcharge_cents` | FL new business. Zero means no surcharge. The gross premium includes it |
| `renewal_year` | Renewals |
| `co_producer_id`, `lead_share_bps` | NY new business shared by two producers |
| `cancellation_date` | Cancellations. A weekend cancellation is entered on the next working day |

Later steps do not repeat them.

## Noise in the events

At most one event per case is damaged, and never the first one. `noise_events` in the ground truth
lists each one with its true case.

| Kind | What changed |
| --- | --- |
| `missing_policy_id` | `policy_id` is null. Other identifiers remain |
| `missing_all_ids` | All four identifiers are null |
| `timestamp_collision` | Same time as the previous step |
| `clock_skew` | One to 15 minutes before the previous step |

`flagged_ambiguous_events` lists events whose remaining identifiers do not point to exactly one
case. A linker that also uses times and sessions can correctly place some of them, so score links
against the true case and use this list to see which ones needed more than identifiers. Event IDs
follow recorded time, so they do not reveal the true order.

## Calculation choices

- Amounts are integer cents. Each rate is applied once and rounded half-up.
- The upline comes from the sponsor links active on the policy's effective date.
- Only new business pays overrides. Cancellations and returned payments recover the writing
  producer's commission and leave overrides in place.
- A missing, terminated, expired or circular sponsor link holds the whole payout with
  `BAD_SPONSOR_LINK`.

## Web app

The app has screens for policy lookup, the producer upline and commission calculation. The start
screen links to a sample policy for each scenario, including a bad sponsor link that you can
repair. The app listens on 127.0.0.1 only, has no login, and forgets all changes when it stops.

## License

MIT
