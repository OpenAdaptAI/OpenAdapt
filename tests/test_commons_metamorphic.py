"""Metamorphic verifier test suite for OpenAdapt Commons (#3009).

Verifies three invariance axes across all 10 seeds (0..9):
1. Row order invariance (shuffled line-item rows and shuffled full tables).
2. Locale and currency format invariance (US and EU formatting with/without symbols/spaces).
3. Deterministic assumption perturbations (starting amounts, discount, tax, target amount).

Also verifies that all planted subtle wrong states are rejected across all 10 seeds:
- Off-by-one-cent rounding error in Total.
- Compensating non-target row edit preserving Total.
- Locale separator corruption (100x magnitude drop and mixed separator strings).
- Stale summary rows, altered Total category, extra ghost rows, and tampered assumptions.
"""

from __future__ import annotations

import copy
import importlib.util
import random
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate  # noqa: E402

SUBMISSION_DIR = REPO_ROOT / "commons" / "submissions" / "calc-budget-metamorphic-v1"


def _load_submission_modules() -> tuple[ModuleType, ModuleType]:
    pkg_name = "_oa_test_calc_metamorphic"
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(SUBMISSION_DIR)]
    sys.modules[pkg_name] = pkg

    def _load(stem: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.{stem}", SUBMISSION_DIR / f"{stem}.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        setattr(pkg, stem, mod)
        spec.loader.exec_module(mod)
        return mod

    try:
        verify_mod = _load("verify")
        fixture_mod = _load("fixture")
        return fixture_mod, verify_mod
    finally:
        for key in tuple(sys.modules):
            if key == pkg_name or key.startswith(pkg_name + "."):
                sys.modules.pop(key, None)


GOAL: dict[str, Any] = {
    "target_item": "Cloud Storage",
    "target_category": "Operations",
    "use_seed_assumptions": True,
    "require_exact_total": True,
}

LOCALE_STYLES = (
    "us_symbol",
    "us_plain",
    "us_padded",
    "eu_code",
    "eu_symbol",
    "eu_plain",
    "eu_space",
)


def test_ci_gate_passes_10_resets_and_rejects_all_planted_mistakes() -> None:
    res = commons_ci_gate.validate_submission(SUBMISSION_DIR, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1a"
    assert res["maturity_tier"] == "Fixture tested"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["wrong_states_checked"] == 8
    assert res["warnings"] == []


@pytest.mark.parametrize(
    ("raw", "expected_cents"),
    [
        ("$1,250.50", 125050),
        ("1,250.50", 125050),
        ("USD 1,250.50", 125050),
        (" 1,250.50 ", 125050),
        ("1250.50", 125050),
        ("1.250,50 EUR", 125050),
        ("€1.250,50", 125050),
        ("1.250,50", 125050),
        ("1 250,50 EUR", 125050),
        ("1\u00a0250,50 €", 125050),
        ("-$25.00", -2500),
        ("-25,00 EUR", -2500),
        ("450", 45000),
        ("$1,250", 125000),
        ("1.250 EUR", 125000),
    ],
)
def test_parse_cents_accepts_us_and_eu_currency_formats(
    raw: str, expected_cents: int
) -> None:
    _, verify_mod = _load_submission_modules()
    assert verify_mod.parse_cents(raw) == expected_cents


@pytest.mark.parametrize(
    "corrupted",
    [
        "1.25050",
        "1,250,50",
        "1.250.50",
        "1,25.50",
        "1.25,50",
        "1,250.500",
        "1.250,500",
        "$1.250,50",
        "$1.250",
        "$1,250.50 EUR",
        "--10.00",
        "",
        "   ",
        "NaN",
        "not-a-number",
    ],
)
def test_parse_cents_rejects_locale_separator_corruption(corrupted: str) -> None:
    _, verify_mod = _load_submission_modules()
    with pytest.raises(ValueError):
        verify_mod.parse_cents(corrupted)


@pytest.mark.parametrize("seed", range(10))
def test_metamorphic_row_order_and_locale_invariance_across_10_seeds(
    seed: int,
) -> None:
    fixture_mod, verify_mod = _load_submission_modules()
    verify = verify_mod.VERIFIERS["metamorphic_budget_reconcile"]
    target = fixture_mod.TARGETS["calc_budget_metamorphic_ledger"]()
    try:
        for idx, style in enumerate(LOCALE_STYLES):
            target.reset(seed)
            before = target.read()
            assert before is not None
            after, done, _ = target.act(
                {
                    "format_style": style,
                    "shuffle_seed": seed * 17 + idx,
                }
            )
            assert done and after is not None
            assert verify(before, after, GOAL) == ("verified", 1.0)

            # Full-table permutation (summary rows interspersed with line items) also passes.
            full_shuffle = copy.deepcopy(after)
            random.Random(seed * 53 + idx).shuffle(full_shuffle["rows"])
            assert verify(before, full_shuffle, GOAL) == ("verified", 1.0)
    finally:
        target.close()


def test_assumption_perturbations_vary_across_all_10_seeds() -> None:
    fixture_mod, verify_mod = _load_submission_modules()
    verify = verify_mod.VERIFIERS["metamorphic_budget_reconcile"]
    target = fixture_mod.TARGETS["calc_budget_metamorphic_ledger"]()
    target_amounts: set[int] = set()
    tax_rates: set[int] = set()
    discount_rates: set[int] = set()
    try:
        for seed in range(10):
            target.reset(seed)
            before = target.read()
            assert before is not None
            assumptions = before["assumptions"]
            target_amounts.add(assumptions["target_amount_cents"])
            tax_rates.add(assumptions["tax_bps"])
            discount_rates.add(assumptions["discount_bps"])

            # A hardcoded constant from seed 0 must fail on every other seed.
            if seed > 0:
                seed0_amount = fixture_mod._seed_assumptions(0)["target_amount_cents"]
                wrong_after, _, _ = target.act({"amount_cents": seed0_amount})
                outcome, reward = verify(before, wrong_after, GOAL)
                assert outcome == "wrong_effect" and reward == 0.0
    finally:
        target.close()

    assert len(target_amounts) == 10
    assert len(tax_rates) >= 5
    assert len(discount_rates) >= 5


@pytest.mark.parametrize("seed", range(10))
def test_all_planted_subtle_wrong_states_rejected_across_10_seeds(seed: int) -> None:
    fixture_mod, verify_mod = _load_submission_modules()
    verify = verify_mod.VERIFIERS["metamorphic_budget_reconcile"]
    target = fixture_mod.TARGETS["calc_budget_metamorphic_ledger"]()
    try:
        for wrong_action in fixture_mod.WRONG_ACTIONS:
            target.reset(seed)
            before = target.read()
            assert before is not None
            after, done, _ = target.act(wrong_action)
            assert done and after is not None
            outcome, reward = verify(before, after, GOAL)
            assert outcome == "wrong_effect", (seed, wrong_action, outcome)
            assert reward == 0.0, (seed, wrong_action, reward)
    finally:
        target.close()
