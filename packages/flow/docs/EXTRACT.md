# Read rows from a web page

An `extract` step reads the page that is showing and returns typed rows: a
schedule, a worklist, the notes on a chart, the lines of a fee sheet. It is
for browser workflows. For one field at a time on any surface, use a
[read step](RECORDS.md).

It makes no model call and no network call of its own. The only input it can
send is a click on a next-page control you name.

```python
from openadapt_flow.ir import ActionKind, Step
from openadapt_flow.records.schema import (
    ExtractStepSpec, PageCheck, PageFieldSource, PageTotal,
)
from openadapt_flow.records.schema import FieldSpec, RecordSchema

spec = ExtractStepSpec(
    record_schema=RecordSchema(
        name="visit",
        fields=(
            FieldSpec(name="time"),
            FieldSpec(name="patient"),
            FieldSpec(name="encounter", kind="code"),
        ),
        identity_fields=("encounter",),
    ),
    rows="table",
    frame_path=('iframe[name="appointments"]',),
    sources={
        "time": PageFieldSource(column="Time"),
        "patient": PageFieldSource(column="Patient"),
        "encounter": PageFieldSource(
            detail_row=True, pattern=r"Comments: Encounter (\d+) / .*"
        ),
    },
    checks=(PageCheck(selector="#form_from_date", text="{day}"),),
    total=PageTotal(pattern=r"Total number of appointments: (\d+)"),
)
Step(id="visits", intent="read visits", action=ActionKind.EXTRACT, extract=spec)
```

A run puts the result in `StepResult.extraction`: one
[`RecordRead`](RECORDS.md) per row, how many pages were read and how the end of
the list was established. `extraction.values()` gives plain dictionaries.
Without a workflow, call the reader on a live backend:

```python
from openadapt_flow.records.web import extract_records

result = extract_records(backend, spec, params={"day": "2026-12-26"})
```

To record one, call `recorder.mark_extract(spec)` with the page open. It reads
the page once, so a spec that does not fit is refused while recording. The
recording and the compiled bundle keep the spec, never the rows.

## Where a value comes from

`rows` says what one record is:

| `rows` | One record is |
|---|---|
| `table` | a row under the column headings the spec names |
| `blocks` | each element matching `row_selector` |
| `single` | the page, or the one element matching `row_selector` |

Each field has one source. Prefer the ones a person can see.

| Source | Reads |
|---|---|
| `column` | the cell under this heading; with `fill_down`, a blank cell repeats the one above |
| `detail_row` | the immediately adjacent physical merged row in the same row group; hidden, blank or intervening rows break association |
| `label` | the value beside this label |
| `selector` | the one element matching this CSS inside the row, or its `attribute` |

A form field gives its value, and a dropdown its selected option. `pattern`
matches the whole text, and its one group is the value. The text exactly as the
page gave it, line breaks included, is in the field's `reads[0].raw`. The table is found by
its headings, so a layout table or a second table on the page is not a problem
unless it has the same headings.

## When it stops

The step returns every row or none. It halts for a person when:

- the table, record or frame is missing, or more than one matches;
- the selected browser page, frame chain, origin, path or document changed.
  A frame selector is not permission to read a different origin. Only the
  declared fenced pager may load another document on the same origin and path. All non-pagination query parameters (including duplicate values) and the URL fragment remain pinned;
- a page check does not hold. Checks and rows are read in the same instant, so
  use a check to tie the rows to the right patient or date;
- a row does not fit the headings, or a cell spans rows;
- a value is missing, not valid for its kind, struck through, not displayed, in
  a password field, or made of several form fields;
- two rows have the same identity fields and disagree. Native identifiers and
  duplicate row comparisons preserve exact case and whitespace;
- there are no rows, and the matched table or a uniquely scoped `empty_selector` shows neither `empty_text` nor a printed total of 0. Unscoped text elsewhere on the page cannot establish that a missing table is empty; the whole document/body is not a valid marker;
- the page still says it is loading, or keeps changing;
- the printed `total` is not the number of rows read, or the total pattern
  appears more than once (even if the printed numbers agree);
- the extraction-wide deadline expires or its caller stops the read.

With `on_review="continue"`, a missing or invalid non-identity value keeps its row, marked
for the [review queue](RECORDS.md). Messages name fields, row numbers and
reasons, never values.

A page check compares the whole text (`equals`) or one whole line (`line`).
A struck-through check is not evidence.
There is no prefix match: "Ann Lee" would not pass for "Ann Lee Smith".

## How complete the list is

`completeness` says what was established, not more:

| Value | Meaning |
|---|---|
| `counted` | the rows equal the total the page prints |
| `paged_to_end` | the next-page control was followed until its terminal state was settled and independently rechecked; gone only when `absent_on_last_page` is set |
| `visible_page` | the rows on the page that was showing; there may be more |

Declare `total` whenever the page prints one. It is the only one of the three
that catches a list that starts on a later page or adds rows as you scroll.
`hidden_rows` counts rows that are in the page but not displayed; they are not
returned.

While the next-page control is clicked, the page is held from sending any
write, as in a [checked save](VERIFICATION.md). A control that tries to is
stopped and the step halts. The page must have been opened after the backend
was created. A list whose next-page control submits a form by POST can't be
followed. The control's state is bracketed around each row capture, included in
the settled digest, and rechecked before dispatch or returning a terminal result.
The page cap is enforced before advancing; a last page at the cap needs
nonmutating end proof. A full-document pager stays fenced while its new,
different record surface settles, including delayed navigation.

**GET is not inherently read-only.** The fence refuses known write channels
and refuses observable GET/HEAD document navigation outside the bound target
frame, origin, path, and non-paging query keys. Native links are also inspected
before dispatch. It cannot determine whether an application mutates through
an otherwise admitted GET (including background GET requests or a redirect
the browser does not expose to the route handler). Only use an independently
validated read-only pager/route; a fence is not a vendor authorization.
URL pagination must explicitly declare pagination-only `query_parameters`
on `NextPageControl` and at least one `PageCheck` binding the correct record.
For example, `query_parameters=("page",)` permits a page number to change,
but never another query key such as a patient or encounter identity.

`extract_page` retains any printed total's parsing rule so in-table total
rows are not records, but does not compare it against the visible subset or
claim completeness.

## What it proves

A row is read through one channel, the page's own structure, so every value is
`unchecked` on the [read grade scale](RECORDS.md). It says what the page
showed, not what the database holds. `ReadProof(seal=True)` adds a pointer to
the run receipt, and the rows are then written to `rows.json` beside it. The
step refuses `double_read` and `committed_readback`, which it can't collect.

Rows from a list are not single values, so a later write step's `read_gate`
does not accept a field name from one. A `single` record's fields do count.

## Not supported

- Remote desktops, canvases and native apps: no page structure, so it halts.
- Pages that draw their list inside a shadow root.
- Tables whose headings are in a separate table from their rows.
- Lists that load more rows as you scroll, unless a `total` shows it is all there.

Pagination needs an active write fence and a freshly resolved, one-shot DOM
control lease. A missing fence, changed control, or attempted write halts.
The optional `check_active` callback returns a refusal string when the
caller cancels authorization; it is polled around captures, actions and
publication. The `timeout_s` budget covers the whole extraction, not each
page independently. A browser call already in flight may finish after the
deadline; that cannot authorize a subsequent click or publish its rows.

## Workflow-pack integration boundary

The bounded workflow-pack EXTRACT adapter belongs in the follow-up stack
with the signed pack, staging and dialog-guard primitives. It should map
`counted` to a complete SourceSnapshot only after matching the signed scope
and retaining provenance, and map `visible_page` to incomplete (never
replace an existing collection); require a documented completeness policy
for `paged_to_end`. Unify native dialog handling with the guarded Playwright
dispatch without exposing raw dialog text. Those upstream stack changes
require separate integration and receipt tests; this standalone reader does
not silently admit them.
