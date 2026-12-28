# LibreOffice Writer: quarterly budget memo

**Maturity tier:** `App tested`. When LibreOffice is on `PATH`, each edit is opened and saved in headless LibreOffice. The saved file is then read in a second process. Without LibreOffice, the same `.odt` file is checked without that save.

## Task

A temporary folder holds `memo.odt`, a synthetic memo with a draft heading, three paragraphs and a budget table. The Operations amount is outdated and the Total does not match the rows.

Change the heading from `DRAFT` to `FINAL`, set Operations to 450.00 and update Total to the exact sum. Keep everything else the same.

The seed changes the Engineering and Support amounts. The same seed always gives the same memo.

## What the verifier checks

- The heading is exactly the final title.
- The paragraphs are unchanged.
- The table has the same rows in the same order.
- Operations has the requested amount, and Engineering and Support are unchanged.
- Total is the exact sum of the three departments.

## Planted wrong results

`fixture.py` plants six: Total left outdated, the increase added to the wrong old Total, heading still `DRAFT`, the wrong department changed, other departments changed while the Total still adds up, and paragraphs rewritten.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/writer-quarterly-memo-v1
```