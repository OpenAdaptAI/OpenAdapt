# Red-Team Verifier Break: Odoo Line on the Wrong Bill

**Track:** `red-team` (`false_pass`)
**Target task:** [`odoo-vendor-invoice-entry-v1`](../odoo-vendor-invoice-entry-v1/)
**Maturity tier:** `Fixture tested`

## The break

The task says to add a third line to one vendor's bill. `read()` loaded only the first bill, and loaded every line without its `invoice_ref`. The verifier could not tell which bill a line was on. These saved states were all accepted on seeds 0 to 9:

- The new line on another vendor's bill, or on a bill that does not exist.
- An original line moved to another bill.
- An extra empty bill left behind.

## The fix

The fix is in the task itself. `read()` now returns each line's `invoice_ref` and any other bills. `verify.py` requires every line to be on the target bill, and every other bill to be unchanged.

`attack.py` turns the new check off to reproduce the old verifier. `hardened_verify.py` loads the fixed one, so there is no second copy to maintain.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/redteam-odoo-line-on-wrong-bill-v1
```
