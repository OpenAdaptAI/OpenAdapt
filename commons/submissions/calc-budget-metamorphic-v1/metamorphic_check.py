#!/usr/bin/env python3
"""Standalone metamorphic verifier check across 10 seeds, row order, locales, and mistakes.

Run:
    uv run --no-project commons/submissions/calc-budget-metamorphic-v1/metamorphic_check.py
"""

from __future__ import annotations

import copy
import importlib.util
import random
import sys
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent


def _load_pkg() -> tuple[ModuleType, ModuleType]:
    pkg_name = "_metamorphic_check_pkg"
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(HERE)]
    sys.modules[pkg_name] = pkg

    def _load(stem: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.{stem}", HERE / f"{stem}.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        setattr(pkg, stem, mod)
        spec.loader.exec_module(mod)
        return mod

    verify_mod = _load("verify")
    fixture_mod = _load("fixture")
    return fixture_mod, verify_mod


def main() -> int:
    fixture_mod, verify_mod = _load_pkg()
    verify = verify_mod.VERIFIERS["metamorphic_budget_reconcile"]
    parse_cents = verify_mod.parse_cents
    target_cls = fixture_mod.TARGETS["calc_budget_metamorphic_ledger"]

    # 1. Locale and currency parser invariance + corruption rejection.
    valid_1250_50 = (
        "$1,250.50",
        "1,250.50",
        "USD 1,250.50",
        " 1,250.50 ",
        "1.250,50 EUR",
        "€1.250,50",
        "1.250,50",
        "1 250,50 EUR",
        "1\u00a0250,50 €",
    )
    for text in valid_1250_50:
        assert parse_cents(text) == 125050, f"Failed to parse {text!r}"

    corrupted_inputs = (
        "1.25050",
        "1,250,50",
        "1.250.50",
        "1,25.50",
        "1.25,50",
        "1,250.500",
        "$1.250,50",
        "$1,250.50 EUR",
        "",
        "NaN",
    )
    for bad in corrupted_inputs:
        try:
            parse_cents(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"parse_cents unexpectedly accepted {bad!r}")

    goal = {
        "target_item": "Cloud Storage",
        "target_category": "Operations",
        "use_seed_assumptions": True,
        "require_exact_total": True,
    }
    styles = (
        "us_symbol",
        "us_plain",
        "us_padded",
        "eu_code",
        "eu_symbol",
        "eu_plain",
        "eu_space",
    )

    target = target_cls()
    try:
        seen_targets: set[int] = set()
        seen_taxes: set[int] = set()
        seen_discounts: set[int] = set()

        for seed in range(10):
            obs, _ = target.reset(seed)
            before = target.read()
            assert before is not None
            seen_targets.add(before["assumptions"]["target_amount_cents"])
            seen_taxes.add(before["assumptions"]["tax_bps"])
            seen_discounts.add(before["assumptions"]["discount_bps"])

            # Valid perturbed variants: every locale format + shuffled row order must pass.
            for idx, style in enumerate(styles):
                target.reset(seed)
                after, done, _ = target.act(
                    {
                        "format_style": style,
                        "shuffle_seed": seed * 31 + idx,
                    }
                )
                assert done and after is not None
                # Also test shuffling ALL rows including summary rows.
                shuffled_all = copy.deepcopy(after)
                random.Random(seed * 97 + idx).shuffle(shuffled_all["rows"])
                assert verify(before, after, goal) == ("verified", 1.0), (seed, style)
                assert verify(before, shuffled_all, goal) == ("verified", 1.0), (
                    seed,
                    style,
                    "shuffled_all",
                )

            # All 8 planted subtle wrong states must fail on every seed.
            for wrong_action in fixture_mod.WRONG_ACTIONS:
                target.reset(seed)
                wrong_after, done, _ = target.act(wrong_action)
                assert done and wrong_after is not None
                outcome, reward = verify(before, wrong_after, goal)
                assert outcome != "verified" and reward == 0.0, (
                    seed,
                    wrong_action,
                    outcome,
                    reward,
                )

        assert len(seen_targets) == 10, "Target amount must vary across all 10 seeds"
        assert len(seen_taxes) >= 5, "Tax assumptions must vary across seeds"
        assert len(seen_discounts) >= 5, "Discount assumptions must vary across seeds"
    finally:
        target.close()

    print(
        "PASS: 10/10 seeds x 7 locales x row-order permutations passed; "
        "8/8 planted subtle wrong states rejected on every seed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
