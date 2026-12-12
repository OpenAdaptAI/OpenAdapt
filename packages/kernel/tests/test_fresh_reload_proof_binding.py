"""A ``fresh_reload`` proof only when a reload ran on the page that supplied the values (#2857).

The receipt bridge grades ``fresh_reload`` as level 3, so it must never be
minted for a read that wasn't fresh: the runner's pre-commit check (no
reload), values pooled from a sibling tab, or values the caller copied in.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from openadapt_kernel import (
    DossierVariableSchema,
    ObligationLedger,
    PrepareCard,
    PrepareResolution,
    ReadBackFieldSpec,
    ReadBackLens,
    execute_prepare_resolution,
    reconcile_pending_submission,
    verify_cross_tab_dom,
)
from openadapt_kernel.prepare import PendingReconciliationRecord

ORIGIN = "https://portal.example.test"


class _Page:
    def __init__(self, text: str, url: str = f"{ORIGIN}/record") -> None:
        # "Label Value" text renders as one label/value binding.
        self.text = text
        label, _, value = text.partition(" ")
        self.bindings = [{"key": label, "val": value}] if value else []
        self.url = url
        self.reloads = 0
        self.context: Any = None

    def reload(self, **_: Any) -> None:
        self.reloads += 1

    def wait_for_timeout(self, _: int) -> None:
        pass

    def is_closed(self) -> bool:
        return False

    def evaluate(self, _: str) -> Dict[str, Any]:
        return {"text": self.text, "bindings": self.bindings}


class _Context:
    def __init__(self, pages: List[_Page]) -> None:
        self.pages = pages
        for page in pages:
            page.context = self


def test_no_reload_never_yields_a_fresh_reload_channel() -> None:
    page = _Page("Policy POL-901")
    verdict = verify_cross_tab_dom(page, {"policy": "POL-901"}, reload_active=False)
    assert page.reloads == 0
    assert verdict.verified is True
    assert verdict.channel != "fresh_reload"
    with pytest.raises(ValueError):
        verdict.to_proof()


def test_a_reloaded_page_is_a_fresh_reload_proof() -> None:
    page = _Page("Policy POL-901")
    verdict = verify_cross_tab_dom(page, {"policy": "POL-901"}, reload_active=True)
    assert page.reloads == 1
    assert verdict.verified is True
    assert verdict.channel == "fresh_reload"
    assert verdict.to_proof().is_valid()


def test_an_untouched_sibling_tab_cannot_supply_the_values() -> None:
    active = _Page("Saved", url=f"{ORIGIN}/record")
    sibling = _Page("Policy POL-901", url=f"{ORIGIN}/draft")
    _Context([active, sibling])
    verdict = verify_cross_tab_dom(active, {"policy": "POL-901"}, reload_active=True)
    assert verdict.verified is False
    assert verdict.missing_fields == ["policy"]
    assert verdict.locator == active.url


def test_caller_supplied_bindings_never_become_a_proof() -> None:
    page = _Page("Saved")
    verdict = verify_cross_tab_dom(
        page,
        {"policy": "POL-901"},
        structured_bindings={"policy": "POL-901"},
    )
    assert verdict.channel not in ("fresh_reload", "cross_tab")
    if verdict.verified:
        with pytest.raises(ValueError):
            verdict.to_proof()


def _card() -> PrepareCard:
    return PrepareCard(
        card_id="card-2857",
        portal_origin=ORIGIN,
        staged_bindings={0: "$policy"},
        control_labels={0: "Policy"},
        control_selectors={0: "#policy"},
    )


def _lens() -> ReadBackLens:
    return ReadBackLens(
        readback_url_pattern=f"{ORIGIN}/record",
        fields=(ReadBackFieldSpec("#policy", "Policy", "exact"),),
    )


def _execute(**extra: Any):
    return execute_prepare_resolution(
        card=_card(),
        resolution=PrepareResolution(card_id="card-2857", operator_id="op-1"),
        variable_schemas=[DossierVariableSchema("$policy", "exact", {"policy"})],
        dossier_values={"$policy": "POL-901"},
        observed_readback={"Policy": "POL-901"},
        lens=_lens(),
        **extra,
    )


def test_prepare_with_a_ledger_requires_a_stated_channel() -> None:
    ledger = ObligationLedger("ep-2857")
    with pytest.raises(ValueError, match="readback_channel"):
        _execute(ledger=ledger)
    assert not ledger.obligations


def test_prepare_claims_only_the_stated_channel() -> None:
    ledger = ObligationLedger("ep-2857")
    result = _execute(ledger=ledger, readback_channel="api_read")
    assert result.outcome == "VERIFIED"
    proof = ledger.obligations["commit:card-2857"].readback_proof
    assert proof is not None and proof.channel == "api_read"


def test_prepare_without_a_ledger_needs_no_channel() -> None:
    assert _execute().outcome == "VERIFIED"


def test_reconciliation_with_a_ledger_requires_a_stated_channel() -> None:
    pending = PendingReconciliationRecord(
        obligation_id="reconcile:card-2857",
        card_id="card-2857",
        portal_origin=ORIGIN,
        receipt_ref="TRK-1",
        expected_by_readback_key={"Policy": ("POL-901", "exact", 4)},
    )
    ledger = ObligationLedger("ep-2857")
    with pytest.raises(ValueError, match="readback_channel"):
        reconcile_pending_submission(pending, {"Policy": "POL-901"}, ledger=ledger)
    assert not ledger.obligations
    with pytest.raises(ValueError, match="unknown readback_channel"):
        reconcile_pending_submission(
            pending, {"Policy": "POL-901"}, readback_channel="screen_copy"
        )
