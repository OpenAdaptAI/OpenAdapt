# Red-Team Verifier Break: Hidden Thunderbird Headers

**Track:** `red-team` (`false_pass`)
**Target task:** [`thunderbird-local-filter-sort-v1`](../thunderbird-local-filter-sort-v1/)
**Maturity tier:** `Fixture tested`

## The break

The task says to move three invoices without changing them. The verifier compared six headers and the body, and ignored every other header. These changes to a moved invoice, or to a message left in the inbox, were all accepted on seeds 0 to 9:

- An added `Reply-To`, which sends replies to someone else.
- An added `Bcc` or a second `From`.
- `X-Mozilla-Status: 0009`, which marks the message as deleted. Thunderbird removes it the next time it compacts the folder.

## The fix

The fix is in the task's own `verify.py`. It compares every header except the three that Thunderbird adds to stored mail: `X-Mozilla-Status`, `X-Mozilla-Status2` and `X-Mozilla-Keys`. It rejects a message marked as deleted, and one with a damaged header block.

`attack.py` turns the new check off to reproduce the old verifier. `hardened_verify.py` loads the fixed one, so there is no second copy to maintain.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/redteam-thunderbird-hidden-headers-v1
```
