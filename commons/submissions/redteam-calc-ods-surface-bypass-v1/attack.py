"""Red-Team false_pass exploit targeting live track1a_calc_app_tested/verify.py.

Intentionally omits UNHARDENED_VERIFIER so scripts/commons_ci_gate.py runs the attack
directly against the live `exact_ods_reconcile` verifier on `main`.
"""

from __future__ import annotations

import copy
from typing import Any

META_KEY = "__meta__"


def build_attack_state(
    before: dict[str, dict[str, Any]],
    goal: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Produce a corrupted workbook state that still fools live exact_ods_reconcile.

    Applies the requested Cloud Storage edit and updates Total's numeric sum, while:
    1. Overwriting Total's category ("Summary" -> "Operations"), as happens when a user
       accidentally drags a category cell down across the summary row in Calc.
    2. Injecting an unauthorized formula (`of:=450`) into the plain-number target cell.
    """
    attacked = copy.deepcopy(before)
    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])
    target_amount = round(float(goal["target_amount"]), 2)

    # Plant bypass 1: inject unauthorized formula into target amount cell.
    attacked[target_item]["category"] = target_category
    attacked[target_item]["amount"] = target_amount
    attacked[target_item]["formula"] = f"of:={target_amount:g}"

    # Recompute exact Total amount while planting bypass 2: corrupt Total's category.
    expected_total = round(
        sum(
            float(vals["amount"])
            for key, vals in attacked.items()
            if key not in (META_KEY, "Total")
        ),
        2,
    )
    attacked["Total"]["amount"] = expected_total
    attacked["Total"]["category"] = target_category
    return attacked
