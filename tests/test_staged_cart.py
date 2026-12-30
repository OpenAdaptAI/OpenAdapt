"""Unit tests for openadapt.staged_cart (openadapt.staged-cart/v1)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from openadapt.staged_cart import (
    CartPolicy,
    DeclaredVariable,
    ItemRiskTier,
    StagedCartRequest,
    StagedCartValidationError,
    TemplateDefinition,
    TemplateItem,
    stage_cart,
    verify_staged_cart_readback,
)

_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _sample_template(
    *, last_reviewed_iso: str = "2026-05-01T00:00:00Z"
) -> TemplateDefinition:
    return TemplateDefinition(
        template_id="tpl-po-standard",
        name="Standard Purchase Order Bundle",
        version="1.2.0",
        last_reviewed_iso=last_reviewed_iso,
        expiry_days=180,
        handoff_token="handoff-po-review",
        variables=[
            DeclaredVariable(
                name="cost_center",
                prompt="Enter target cost center code",
                required=True,
                allowed_values=["CC-100", "CC-200"],
                value_type="string",
            ),
            DeclaredVariable(
                name="delivery_date",
                prompt="Requested delivery date (YYYY-MM-DD)",
                required=True,
                value_type="date",
            ),
            DeclaredVariable(
                name="expedite",
                prompt="Expedite shipping?",
                required=False,
                value_type="boolean",
            ),
        ],
        items=[
            TemplateItem(
                item_id="line-std-1",
                label="Standard Office Supplies",
                category="supplies",
                risk_tier=ItemRiskTier.STANDARD,
                consumed_variables=["cost_center"],
            ),
            TemplateItem(
                item_id="line-std-prechecked",
                label="Default Maintenance Add-on",
                category="services",
                risk_tier=ItemRiskTier.STANDARD,
                pre_checked_by_default=True,
            ),
            TemplateItem(
                item_id="line-constrained-1",
                label="Pre-approved Hardware Tier",
                category="hardware",
                risk_tier=ItemRiskTier.CONSTRAINED_PREAPPROVED,
            ),
            TemplateItem(
                item_id="line-prohibited-1",
                label="Restricted Capital Wire Transfer",
                category="treasury",
                risk_tier=ItemRiskTier.PROHIBITED_AUTO_STAGE,
            ),
        ],
    )


def test_cart_policy_forbids_allow_prohibited_auto_stage() -> None:
    with pytest.raises(ValidationError, match="permanently disabled"):
        CartPolicy(allow_prohibited_auto_stage=True)


def test_stage_cart_rejects_missing_required_variables() -> None:
    tpl = _sample_template()
    req = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-100"},  # missing delivery_date
        selected_item_ids=["line-std-1"],
        window_key="2026-06-15",
    )
    with pytest.raises(StagedCartValidationError) as exc_info:
        stage_cart(tpl, req, now=_NOW)
    assert exc_info.value.code == "missing_required_variable"


def test_stage_cart_rejects_invalid_variable_values_and_undeclared_vars() -> None:
    tpl = _sample_template()

    # Disallowed enum value
    req_bad_val = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-999", "delivery_date": "2026-07-01"},
        selected_item_ids=["line-std-1"],
        window_key="2026-06-15",
    )
    with pytest.raises(StagedCartValidationError) as exc_info:
        stage_cart(tpl, req_bad_val, now=_NOW)
    assert exc_info.value.code == "disallowed_variable_value"

    # Undeclared variable
    req_extra = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={
            "cost_center": "CC-100",
            "delivery_date": "2026-07-01",
            "surprise_var": "x",
        },
        selected_item_ids=["line-std-1"],
        window_key="2026-06-15",
    )
    with pytest.raises(StagedCartValidationError) as exc_info2:
        stage_cart(tpl, req_extra, now=_NOW)
    assert exc_info2.value.code == "undeclared_variables"


def test_stage_cart_rejects_exact_entity_identity_mismatch() -> None:
    tpl = _sample_template()
    req = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="123",
        secondary_entity_id="ACCT-99",
        expected_entity_id="12345",
        filled_variables={"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        selected_item_ids=["line-std-1"],
        window_key="2026-06-15",
    )
    with pytest.raises(StagedCartValidationError) as exc_info:
        stage_cart(tpl, req, now=_NOW)
    assert exc_info.value.code == "entity_id_mismatch"


def test_stage_cart_never_silently_omits_prohibited_or_unapproved_items() -> None:
    """Safety invariant: PROHIBITED, unapproved CONSTRAINED, and unapproved pre-checked
    items are NEVER staged and NEVER silently dropped from StagedCartPlan."""
    tpl = _sample_template()
    req = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        expected_entity_id="PO-123",
        expected_secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        selected_item_ids=[
            "line-std-1",
            "line-std-prechecked",
            "line-constrained-1",
            "line-prohibited-1",
        ],
        explicitly_approved_item_ids=set(),  # pre-checked default NOT explicitly approved
        window_key="2026-06-15",
    )
    plan = stage_cart(tpl, req, policy=CartPolicy(), now=_NOW)

    # Only the standard non-prechecked item is staged.
    assert [i.item_id for i in plan.staged_items] == ["line-std-1"]

    # All three blocked items MUST be explicitly surfaced in excluded_requiring_manual_decision.
    excluded_by_id = {e.item_id: e for e in plan.excluded_requiring_manual_decision}
    assert set(excluded_by_id) == {
        "line-std-prechecked",
        "line-constrained-1",
        "line-prohibited-1",
    }
    for excluded in excluded_by_id.values():
        assert excluded.manual_decision_required is True
        assert "NOT STAGED" in excluded.display_notice

    assert excluded_by_id["line-prohibited-1"].reason == "prohibited_auto_stage"
    assert (
        excluded_by_id["line-constrained-1"].reason
        == "constrained_preapproved_not_allowed"
    )
    assert (
        excluded_by_id["line-std-prechecked"].reason
        == "default_prechecked_requires_explicit_approval"
    )


def test_stage_cart_allows_constrained_and_prechecked_when_explicitly_permitted() -> (
    None
):
    tpl = _sample_template()
    policy = CartPolicy(
        allow_constrained_preapproved=True,
        allowed_constrained_item_ids={"line-constrained-1"},
        require_explicit_selection_for_defaults=True,
    )
    req = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        selected_item_ids=[
            "line-std-1",
            "line-std-prechecked",
            "line-constrained-1",
            "line-prohibited-1",
        ],
        explicitly_approved_item_ids={"line-std-prechecked"},
        window_key="2026-06-15",
    )
    plan = stage_cart(tpl, req, policy=policy, now=_NOW)
    assert [i.item_id for i in plan.staged_items] == [
        "line-std-1",
        "line-std-prechecked",
        "line-constrained-1",
    ]
    # Prohibited item is STILL blocked and surfaced for manual decision.
    assert [e.item_id for e in plan.excluded_requiring_manual_decision] == [
        "line-prohibited-1"
    ]
    assert plan.excluded_requiring_manual_decision[0].manual_decision_required is True


def test_stage_cart_deterministic_idempotency_key_and_expiry_warning() -> None:
    tpl_expired = _sample_template(last_reviewed_iso="2025-01-01T00:00:00Z")
    policy = CartPolicy(
        allow_constrained_preapproved=True,
        allowed_constrained_item_ids={"line-constrained-1"},
    )
    req_a = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        selected_item_ids=["line-std-1", "line-constrained-1"],
        window_key="2026-06-15",
    )
    req_b = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"delivery_date": "2026-07-01", "cost_center": "CC-100"},
        selected_item_ids=["line-constrained-1", "line-std-1"],
        window_key="2026-06-15",
    )
    plan_a = stage_cart(tpl_expired, req_a, policy=policy, now=_NOW)
    plan_b = stage_cart(tpl_expired, req_b, policy=policy, now=_NOW)

    assert len(plan_a.idempotency_key) == 64
    assert plan_a.idempotency_key == plan_b.idempotency_key
    assert plan_a.template_expired is True
    assert any(w.code == "template_review_expired" for w in plan_a.warnings)


def test_verify_staged_cart_readback_n_of_n_and_escalation() -> None:
    tpl = _sample_template()
    policy = CartPolicy(
        allow_constrained_preapproved=True,
        allowed_constrained_item_ids={"line-constrained-1"},
    )
    req = StagedCartRequest(
        tenant_id="tenant-acme",
        entity_id="PO-123",
        secondary_entity_id="ACCT-99",
        filled_variables={"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        selected_item_ids=["line-std-1", "line-std-prechecked", "line-constrained-1"],
        explicitly_approved_item_ids={"line-std-prechecked"},
        window_key="2026-06-15",
    )
    plan = stage_cart(tpl, req, policy=policy, now=_NOW)

    # Exact 3-of-3 in allowed inactive status succeeds.
    ok = verify_staged_cart_readback(
        plan,
        observed_items=["line-constrained-1", "line-std-1", "line-std-prechecked"],
        observed_cart_status="staged",
    )
    assert ok.status == "verified"
    assert ok.verified is True
    assert ok.hold_required is False

    # Partial 2-of-3 fails.
    partial = verify_staged_cart_readback(
        plan,
        observed_items=["line-std-1", "line-constrained-1"],
        observed_cart_status="draft",
    )
    assert partial.status == "mismatch"
    assert partial.verified is False
    assert partial.reason_code == "missing_items"
    assert partial.missing_item_ids == ["line-std-prechecked"]
    assert partial.hold_required is True

    # Extra auto-checked item fails.
    extra = verify_staged_cart_readback(
        plan,
        observed_items=[
            "line-std-1",
            "line-std-prechecked",
            "line-constrained-1",
            "line-prohibited-1",
        ],
        observed_cart_status="pended",
    )
    assert extra.status == "mismatch"
    assert extra.reason_code == "extra_items"
    assert extra.extra_item_ids == ["line-prohibited-1"]

    # Substituted item fails.
    sub = verify_staged_cart_readback(
        plan,
        observed_items=["line-std-1", "line-std-prechecked", "line-other-9"],
        observed_cart_status="unsigned",
    )
    assert sub.status == "mismatch"
    assert sub.reason_code == "substituted_items"
    assert sub.missing_item_ids == ["line-constrained-1"]
    assert sub.extra_item_ids == ["line-other-9"]

    # Active / released / signed / submitted status escalates immediately with no retry.
    for bad_status in ("released", "signed", "submitted", "active"):
        esc = verify_staged_cart_readback(
            plan,
            observed_items=["line-std-1", "line-std-prechecked", "line-constrained-1"],
            observed_cart_status=bad_status,
        )
        assert esc.status == "incident_escalation"
        assert esc.verified is False
        assert esc.hold_required is True
        assert esc.retry_allowed is False


def test_idempotency_key_distinguishes_secondary_entity_id() -> None:
    tpl = _sample_template()
    base_kwargs = {
        "tenant_id": "tenant-acme",
        "entity_id": "PO-123",
        "filled_variables": {"cost_center": "CC-100", "delivery_date": "2026-07-01"},
        "selected_item_ids": ["line-std-1"],
        "window_key": "2026-06-15",
    }
    plan_sub_a = stage_cart(
        tpl,
        StagedCartRequest(secondary_entity_id="SUB-001", **base_kwargs),
        now=_NOW,
    )
    plan_sub_b = stage_cart(
        tpl,
        StagedCartRequest(secondary_entity_id="SUB-002", **base_kwargs),
        now=_NOW,
    )
    plan_sub_a_norm = stage_cart(
        tpl,
        StagedCartRequest(secondary_entity_id="  sub-001  ", **base_kwargs),
        now=_NOW,
    )

    assert plan_sub_a.idempotency_key != plan_sub_b.idempotency_key
    assert plan_sub_a.idempotency_key == plan_sub_a_norm.idempotency_key


def test_verify_staged_cart_readback_parameter_verification() -> None:
    tpl = TemplateDefinition(
        template_id="tpl-param-check",
        name="Parameterized Staging Bundle",
        version="1.0.0",
        last_reviewed_iso="2026-05-01T00:00:00Z",
        variables=[
            DeclaredVariable(
                name="cost_center",
                prompt="Cost center code",
                required=True,
                allowed_values=["CC-100", "CC-200"],
            ),
            DeclaredVariable(
                name="unit_count",
                prompt="Unit count",
                required=True,
                value_type="integer",
            ),
        ],
        items=[
            TemplateItem(
                item_id="line-1",
                label="Configured Hardware Kit",
                category="hardware",
                risk_tier=ItemRiskTier.STANDARD,
                parameters={
                    "cost_center": "{cost_center}",
                    "quantity": "{unit_count}",
                    "tier": "standard",
                },
                consumed_variables=["cost_center", "unit_count"],
            ),
        ],
    )
    plan = stage_cart(
        tpl,
        StagedCartRequest(
            tenant_id="tenant-acme",
            entity_id="PO-555",
            secondary_entity_id="SUB-10",
            filled_variables={"cost_center": "CC-100", "unit_count": 5},
            selected_item_ids=["line-1"],
            window_key="2026-06-15",
        ),
        now=_NOW,
    )

    # Matching parameters (including substituted variables) pass.
    ok = verify_staged_cart_readback(
        plan,
        observed_items=[
            {
                "item_id": "line-1",
                "parameters": {
                    "cost_center": "CC-100",
                    "quantity": 5,
                    "tier": "standard",
                },
            }
        ],
        observed_cart_status="staged",
    )
    assert ok.status == "verified"
    assert ok.verified is True
    assert ok.parameter_mismatches == []

    # Failing closed: approved TemplateItem has non-empty parameters, so omitting
    # 'parameters', passing None, passing {}, or passing a bare string ID MUST fail closed
    # with reason_code="missing_observed_parameters", hold_required=True, retry_allowed=False.
    for missing_obs in (
        [{"item_id": "line-1"}],
        [{"item_id": "line-1", "parameters": None}],
        [{"item_id": "line-1", "parameters": {}}],
        ["line-1"],
    ):
        missing_params = verify_staged_cart_readback(
            plan,
            observed_items=missing_obs,
            observed_cart_status="staged",
        )
        assert missing_params.status == "mismatch"
        assert missing_params.verified is False
        assert missing_params.reason_code == "missing_observed_parameters"
        assert missing_params.hold_required is True
        assert missing_params.retry_allowed is False
        assert len(missing_params.parameter_mismatches) == 1
        assert "line-1" in missing_params.parameter_mismatches[0]

    # Mismatched parameter fails closed with hold_required=True and retry_allowed=False.
    bad = verify_staged_cart_readback(
        plan,
        observed_items=[
            {
                "item_id": "line-1",
                "parameters": {
                    "cost_center": "CC-100",
                    "quantity": 50,
                    "tier": "standard",
                },
            }
        ],
        observed_cart_status="staged",
    )
    assert bad.status == "mismatch"
    assert bad.verified is False
    assert bad.reason_code == "parameter_mismatch"
    assert bad.hold_required is True
    assert bad.retry_allowed is False
    assert len(bad.parameter_mismatches) == 1
    assert "line-1.quantity" in bad.parameter_mismatches[0]
