"""Use the task's own verifier, which now contains the fix."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

TASK = Path(__file__).resolve().parents[1] / "thunderbird-local-filter-sort-v1"
_spec = spec_from_file_location("thunderbird_verify_fixed", TASK / "verify.py")
_verify = module_from_spec(_spec)
_spec.loader.exec_module(_verify)

VERIFIERS = _verify.VERIFIERS
