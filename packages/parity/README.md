# openadapt-parity

Use `openadapt-parity` when you replace an old system and need to show that the
new one produces the same results. It does three things:

1. Groups captured work events from several roles into one case per policy,
   order, claim, patient or other unit of work.
2. Finds the repeated workflows, estimates the work in each step, and writes the
   result as JSON, JSON-LD, GraphML, Cypher and one HTML file that opens in any
   browser.
3. Compares old and new outputs, both the amounts and the relationships behind
   them, and reports every rule that had no comparison.

It needs Python 3.10 or later and has no other runtime dependencies. It makes
no network requests.

## Use it

```console
pip install .
openadapt-parity link capture_events.jsonl -o linked_cases.json
openadapt-parity graph linked_cases.json -o library/
openadapt-parity compare --legacy legacy_outputs.jsonl \
  --candidate candidate_outputs.jsonl --catalog rule_catalog.json \
  --cases linked_cases.json -o parity_report.json
```

`compare` exits with 0 if cutover is approved, 1 if it is blocked, and 2 if an
input or the command itself is invalid. An invalid input file also writes a
blocked report, so an earlier approval does not stay in place. If the output path
names one of the inputs, nothing is written.

The HTML file and `operational_graph.json` contain case identifiers. Share them as
you would share the source data. The other three graph files hold no case
identifiers, but role, app, rule and exception names come from your data.

## How events are linked

Identifiers can have any names, in `identifiers` or `entity_ids`. The linker gives
each key one of these uses, and `link` prints the ones that name cases:

| Use | Chosen when `--primary-key` is not given |
| --- | --- |
| Names a case | A known unit of work, such as `policy_id`, `order_id`, `claim_id` or `ticket_id`. If there is none, the key with the most values that also repeats across events. `patient_id`, `customer_id` and `account_id` name a case only if nothing finer does |
| Reference | `case_ref`, any other key that could name a case, and any key whose values stay within one case |
| Shared | `producer_id`, `agent_id`, `batch_id` and similar. These never name a case or merge two |

If the choice is wrong, set it with `--primary-key` and `--secondary-key`. Both can
be repeated. An unfamiliar shared key, such as `rep_code`, is ignored until you
name it with `--secondary-key`. If the data has several units of work, such as two
claims on one policy, the key listed first in `CASE_STEMS` names the case, here the
policy. Use `--primary-key claim_id` to get one case per claim.

- An event with a primary key joins that key's case, with confidence 0.99.
- An event whose references lead to exactly one case joins it, with confidence
  0.95. References can go through other events: a ticket can reach an order by way
  of an invoice. A reference shared by several cases never merges them.
- Any other event is scored against cases that share a key with it.
  Shared producer, shared batch, shared session and time apart all count. It is
  linked only if the score is at least 0.80 and leads the next case by 0.20.
- A case is ruled out if its details contradict the event. The linker checks only
  fields that keep one value in at least 99% of cases, such as a premium, and
  needs 20 cases before it treats a field that way.
- Inference looks only at cases that have an event with a primary key within 7
  days of the event. Change that with `--window-days`. A case outside the window
  can't be chosen or outrank one inside it, but it still counts as another case
  the identifiers fit.
- Linking time grows with the number of events, except where many cases share a key
  in one window. An event with a batch and no producer is compared with every case
  in that batch, so batches of many thousands of cases are slow.
- Everything else goes to `flagged_ambiguous_events` with a reason and the
  possible cases.

In `link`, a line that is not valid JSON, or has an object that repeats a key, is set aside: it is listed in
`flagged_ambiguous_events` as `malformed_json`, and `malformed_line_count` gives the
total. A line that is valid JSON but not a valid event still stops the run. `compare`
stops at any invalid line. It also blocks cutover if the linked cases record a line or
an event that could not be read: `malformed_json`, `invalid_timestamp` or
`conflicting_duplicate_event_id`. Correct the capture file and link it again.

To place the flagged events, write one line for each and link again:

```console
echo '{"event_id": "evt_00042", "case_id": "CASE-POL-7"}' >> resolutions.jsonl
openadapt-parity link capture_events.jsonl --resolutions resolutions.jsonl \
  -o linked_cases.json
```

Resolutions are applied before anything is inferred, with confidence 0.99 and the
basis `human_resolution`. They are not used as evidence for other events. `link`
exits with 2 if two lines disagree, if the case does not exist, or if the event's
own primary key names another case. It counts, and otherwise ignores, resolutions
for events that are not in the file.

If an event's identifiers fit more than one case, a link chosen by time or
details has its confidence cut by 10%. A case needs review if its weakest link is
below 0.90 or if one case appears in
several markets. The weights are hand-set defaults, not calibrated
probabilities. Change them with `LinkerConfig`, and check a sample of links from
your own data. The test suite requires 95% precision on inferred links in
generated data, which does not predict precision on yours.

Fields named `*_amount` count as money at risk, once for each producer, agent or similar payee on the case, `rule_id` and `*_rule_id` as
rules, and `market` or `state` as the market. If `state` means a workflow status in
your data, rename it first, or every case will seem to change markets.

## Workflows and labor

A case's path is its sequence of steps: role, app and action. Cases with the same
path form a variant. Variants form one workflow if the longer path contains half of
the shorter one's steps, or a third of them and all of its roles. The most frequent
variant is the `common_path`. Another is an `exception_variant` if most of its cases
recorded an exception, and an `alternate_path` otherwise.

`workflow_id` is `wf_` and the first 10 hex digits of the SHA-256 of the common
path's steps, and `variant_id` is `wfv_` and the same for the variant's own path. New
cases or workflows do not change them. A workflow gets a new `workflow_id` if
a different path becomes its most common one, so delete the old nodes before you
import the Cypher file again in that case.

Capture records when a step was saved, not how long it took, so labor is an
estimate. Each step is timed from the previous event in the same session and role,
or else from the previous step in its case. Gaps over 15 minutes count as 15; change
that with `--idle-cap-minutes`. `labor_estimate.steps_at_cap` says how many did. If
most steps are at the cap, the total mostly reflects the cap, not the work. Compare
it with a few observed cases before you use it for staffing.

Automation candidates are ranked by the plain average of up to four numbers from 0
to 1: frequency, estimated labor, amount at risk, and the share of cases without an
exception. Steps with many exceptions rank lower because exceptions still need a
person. A number the data does not support is left out, and `factors` lists the ones
used.

## Graph files

| File | Opens in |
| --- | --- |
| `operational_graph.json` | Anything. This is the full summary |
| `operational_graph.jsonld` | JSON-LD 1.1 and RDF tools |
| `operational_graph.graphml` | Gephi, yEd, NetworkX |
| `operational_graph.cypher` | Neo4j: `cypher-shell -f operational_graph.cypher` |
| `workflow_library.html` | Any browser |

## When cutover is approved

All of these must hold:

- Every legacy obligation has one candidate obligation with the same
  `obligation_id`, and there are no extras or repeated IDs.
- Amount, currency, status, policy, producer, market and rule are equal.
- Critical fields are equal, even if the amounts agree. These are `upline_chain`,
  `upline_id`, `override_chain`, `sponsor_id`, `parent_id`, `genealogy_path`,
  `entity_links`, `account_id` and `routing_code`, any other field with a word such
  as upline, sponsor, parent, hierarchy, account or routing in its name, and any you
  add with `--critical-field`. They are found at any depth in the record or its `metadata`. A
  field that only one side has is a difference. Adding a field that no record has
  blocks cutover. In a list, each value is compared at its position, so an account that
  moves from one payee to another is a difference. `--critical-field producer_id` also
  compares `producer_id` inside `metadata`. To name one place, give a path, such as
  `metadata.producer_id`.
- Every catalog rule was compared at least once in each of its markets.
- Every rule in the data is in the catalog.
- Every linked case that shows a rule has a legacy record for that rule, and every case
  that shows an amount has a legacy record. A record belongs to a case if it has the
  case's identifier under the same field name, such as `order_id`, or as its
  `obligation_id`. If your outputs lack that field, add it, or link with a
  `--primary-key` that they have. A case that shows neither, such as a declined
  application, needs no record; `details.cases_without_rules_or_records` counts them.
- No case ID is repeated, and no captured event was unreadable.
- The legacy file, the catalog and the list of cases are not empty.

| Coverage status | Meaning |
| --- | --- |
| `tested` | At least one legacy and candidate pair was compared, and all matched |
| `mismatched` | At least one compared pair differs |
| `seen` | The rule appears in legacy outputs or cases, but no pair was compared |
| `never_observed` | No legacy output or case shows the rule |

`observed_count` is the number of legacy obligations, or the number of linked
cases if there are none. `total_delta_cents` is candidate minus legacy over
mismatched pairs. It is null if they are in several currencies, because those amounts
have no sum; `delta_by_currency` has one total for each.
`details.net_delta_cents_by_currency` also includes missing and extra obligations. `details.missing_in_candidate` and `details.extra_in_candidate` hold each
such record in full, with its `metadata`. Differences in other fields and in `metadata` are counted but do
not block.

Only `obligation_id`, `rule_id` and `status` are required. A record may leave out
`amount_cents`, for example a referral or an account link; then every top-level field
it has must match. `amount_cents` needs a `currency` and is counted in that
currency's smallest unit. The report counts the legacy records that lack each
optional field, so an export that lost a column is visible. A record without a
market counts toward catalog rules for `"ALL"`.

Approval covers the records and rules you supply. It says nothing about rules
missing from both the catalog and the data. If one case owes several payouts under the
same rule, `compare` can't tell that one of them is missing from both files.

## Which rows were compared

`details` in the report ties the decision to the exact inputs. Before you act on
an approval, check that the file or rows you are about to use are the ones that were
compared.

- `input_hashes` has the SHA-256 of each file's bytes: `legacy_sha256`,
  `candidate_sha256`, `catalog_sha256` and `cases_sha256`. It is null for a file that
  was not read, and when `compare()` is called from Python without `input_hashes`.
- `compared_hashes` maps each `obligation_id` to the hash of its candidate row, with
  every field and `metadata`. IDs that are missing, extra or repeated on either side
  have no entry. A row that was compared and differed has one, so check
  `mismatches` too.

`row_sha256(row)` computes a row's hash. To repeat it elsewhere, take the SHA-256 of
this UTF-8 text, where `row` is the parsed line:

```python
json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
```

A decimal number with more digits than a 64-bit float can hold is compared exactly. In
this text it is written with all its digits, without trailing zeros, so parse it as a
decimal. Every other number is written as Python writes it.

The report is not signed. Anyone who can edit it can change the hashes, so store it
where they cannot.

## Rule catalog

A list of rules, or an object with a `rules` list:

```json
{"rules": [
  {"rule_id": "R_TX_STD_12", "market": "TX"},
  {"rule_id": "R_RENEWAL", "markets": ["TX", "CA"]},
  {"rule_id": "R_REVERSAL", "market": "ALL"}
]}
```

Give each rule only one of `market`, `markets`, `state` or `states`. Each listed market
must be tested separately. With `"ALL"`, evidence from any one
market is enough.

## Additions to the shared formats

Extra data is kept under one `details` key, on each case and on the parity
report. `graph` and `compare` also accept linked cases without it. The graph then
has no apps or amounts, and ranks handoffs by frequency alone. A rule that has
several markets in the catalog then gets no credit from cases, because the file
does not say where the rule applied.

## Develop

```console
pip install -e '.[dev]'
pytest
mypy
```

MIT license.
