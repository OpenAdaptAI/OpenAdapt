"""Save the right line, but on another vendor's bill."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

TASK = Path(__file__).resolve().parents[1] / "odoo-vendor-invoice-entry-v1"
_spec = spec_from_file_location("odoo_verify_before_fix", TASK / "verify.py")
_verify = module_from_spec(_spec)
_spec.loader.exec_module(_verify)

# Before the fix, the verifier could not see other bills or a line's bill.
_verify._only_target_bill_changed = lambda before, after: True
UNHARDENED_VERIFIER = _verify.exact_odoo_vendor_bill_reopen

ATTACK_ACTION = {"mistake": "line_on_other_bill"}
