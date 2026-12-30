# CHANGELOG

## v0.1.0 (2026-12-29)

First release.

- `openadapt-parity link` groups captured work events from several roles into
  one case per policy, order, claim or other unit of work. Events it cannot
  place are listed with a reason, and `--resolutions` takes a person's answer.
- `openadapt-parity graph` finds the repeated workflows, estimates the labor in
  each step, and writes JSON, JSON-LD, GraphML, Cypher and one HTML file.
- `openadapt-parity compare` compares old and new outputs, both amounts and
  relationships, and blocks cutover on any difference in amount, status or
  relationship, or on any catalog rule with no comparison. The report holds the hash of each input file
  and compared row.
- No runtime dependencies and no network requests. Python 3.10 or later.
