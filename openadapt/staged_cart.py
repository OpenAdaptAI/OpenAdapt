"""Domain-agnostic staged cart planning and independent N-of-N readback verification.

Provides the ``openadapt.staged-cart/v1`` horizontal primitive for safely staging
multi-item drafts (such as purchase orders, invoice batches, or configuration
bundles) before human review and release:

- Strict variable declaration and validation (never silently defaults required
  variables).
- Explicit risk-tier policy enforcement:
  * ``PROHIBITED_AUTO_STAGE`` items are ALWAYS blocked from automated staging.
  * ``CONSTRAINED_PREAPPROVED`` items are blocked by default and require both a
    tenant opt-in and an explicit per-item allowlist.
  * Pre-checked template defaults NEVER count as operator approval when
    ``require_explicit_selection_for_defaults=True`` (default).
- Transparent exclusion reporting: high-risk or unapproved items are NEVER
  silently omitted from ``StagedCartPlan``; they are always surfaced in
  ``excluded_requiring_manual_decision`` with ``manual_decision_required=True``.
- Deterministic SHA-256 idempotency key derivation.
- Independent N-of-N readback verification that fails closed on partial staging,
  extra/auto-checked items, substituted items, or unexpected active/released
  cart states.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openadapt.workstation_profile import canonical_json_bytes, parse_iso8601_utc

STAGED_CART_SCHEMA = "openadapt.staged-cart/v1"

DEFAULT_ALLOWED_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"draft", "pended", "staged", "unsigned"}
)

ACTIVE_ESCALATION_STATUSES: frozenset[str] = frozenset(
    {"released", "signed", "submitted", "active", "committed", "finalized"}
)

_SUPPORTED_VARIABLE_TYPES: frozenset[str] = frozenset(
    {"string", "integer", "number", "boolean", "date"}
)

_MANUAL_DECISION_NOTICE = "NOT STAGED — requires manual decision"


class ItemRiskTier(str, Enum):
    """Risk classification governing whether an item may be auto-staged."""

    STANDARD = "standard"
    CONSTRAINED_PREAPPROVED = "constrained_preapproved"
    PROHIBITED_AUTO_STAGE = "prohibited_auto_stage"


class StagedCartValidationError(ValueError):
    """Raised when a staged cart request fails identity, variable, or schema checks."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class DeclaredVariable(BaseModel):
    """A template variable that must be explicitly supplied before staging."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    prompt: str
    required: bool = True
    allowed_values: list[str] | None = None
    value_type: str = "string"

    @field_validator("name", "prompt")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("value_type")
    @classmethod
    def _validate_value_type(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in _SUPPORTED_VARIABLE_TYPES:
            raise ValueError(
                f"unsupported value_type {value!r}; expected one of "
                f"{sorted(_SUPPORTED_VARIABLE_TYPES)}"
            )
        return normalized

    @field_validator("allowed_values")
    @classmethod
    def _validate_allowed_values(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(value) == 0:
            raise ValueError("allowed_values must be None or a non-empty list")
        return value


class TemplateItem(BaseModel):
    """A single line item inside a reusable staging template."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str
    label: str
    category: str
    risk_tier: ItemRiskTier
    pre_checked_by_default: bool = False
    parameters: dict[str, Any] = Field(default_factory=dict)
    consumed_variables: list[str] = Field(default_factory=list)

    @field_validator("item_id", "label", "category")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped


class TemplateDefinition(BaseModel):
    """Versioned, reviewed template describing items and required variables."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = STAGED_CART_SCHEMA
    template_id: str
    name: str
    version: str
    last_reviewed_iso: str
    expiry_days: int = 180
    variables: list[DeclaredVariable] = Field(default_factory=list)
    items: list[TemplateItem] = Field(default_factory=list)
    handoff_token: str | None = None

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: str) -> str:
        if value != STAGED_CART_SCHEMA:
            raise ValueError(f"unsupported schema_version {value!r}")
        return value

    @field_validator("template_id", "name", "version")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("last_reviewed_iso")
    @classmethod
    def _validate_last_reviewed(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @field_validator("expiry_days")
    @classmethod
    def _validate_expiry_days(cls, value: int) -> int:
        if value < 1:
            raise ValueError("expiry_days must be >= 1")
        return value

    @model_validator(mode="after")
    def _validate_references(self) -> TemplateDefinition:
        var_names: set[str] = set()
        for var in self.variables:
            if var.name in var_names:
                raise ValueError(f"duplicate declared variable {var.name!r}")
            var_names.add(var.name)

        item_ids: set[str] = set()
        for item in self.items:
            if item.item_id in item_ids:
                raise ValueError(f"duplicate template item_id {item.item_id!r}")
            item_ids.add(item.item_id)
            for consumed in item.consumed_variables:
                if consumed not in var_names:
                    raise ValueError(
                        f"item {item.item_id!r} references undeclared variable {consumed!r}"
                    )
        return self


class CartPolicy(BaseModel):
    """Per-tenant policy controlling automated staging eligibility."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allow_constrained_preapproved: bool = False
    allowed_constrained_item_ids: set[str] = Field(default_factory=set)
    require_explicit_selection_for_defaults: bool = True
    allow_prohibited_auto_stage: bool = False

    @field_validator("allow_prohibited_auto_stage")
    @classmethod
    def _forbid_prohibited_auto_stage(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "allow_prohibited_auto_stage is permanently disabled and must be False"
            )
        return False


class ExcludedCartItem(BaseModel):
    """Explicit record for any template item not auto-staged due to policy or risk."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str
    label: str
    risk_tier: ItemRiskTier
    reason: str
    display_notice: str = _MANUAL_DECISION_NOTICE
    manual_decision_required: Literal[True] = True


class PlanWarning(BaseModel):
    """Structured non-fatal warning attached to a StagedCartPlan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class StagedCartRequest(BaseModel):
    """Operator request to materialize a StagedCartPlan from a TemplateDefinition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    entity_id: str
    secondary_entity_id: str
    expected_entity_id: str | None = None
    expected_secondary_entity_id: str | None = None
    filled_variables: dict[str, Any] = Field(default_factory=dict)
    selected_item_ids: list[str] = Field(default_factory=list)
    explicitly_approved_item_ids: set[str] = Field(default_factory=set)
    window_key: str

    @field_validator("tenant_id", "entity_id", "secondary_entity_id", "window_key")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped


class StagedCartPlan(BaseModel):
    """Deterministic, auditable staging plan produced by ``stage_cart``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = STAGED_CART_SCHEMA
    tenant_id: str
    entity_id: str
    secondary_entity_id: str
    template_id: str
    template_version: str
    window_key: str
    idempotency_key: str
    filled_variables: dict[str, Any]
    staged_items: list[TemplateItem]
    excluded_requiring_manual_decision: list[ExcludedCartItem]
    warnings: list[PlanWarning] = Field(default_factory=list)
    template_expired: bool = False
    handoff_token: str | None = None


class CartReadbackResult(BaseModel):
    """Outcome of independent N-of-N staged cart readback verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["verified", "mismatch", "incident_escalation"]
    verified: bool
    hold_required: bool
    retry_allowed: bool
    reason_code: str
    detail: str
    observed_cart_status: str
    expected_item_ids: list[str]
    observed_item_ids: list[str]
    missing_item_ids: list[str] = Field(default_factory=list)
    extra_item_ids: list[str] = Field(default_factory=list)
    duplicate_item_ids: list[str] = Field(default_factory=list)
    parameter_mismatches: list[str] = Field(default_factory=list)


def _exact_normalized_equal(left: str, right: str) -> bool:
    return left.strip().casefold() == right.strip().casefold()


def _validate_variable_value(var: DeclaredVariable, value: Any) -> Any:
    if var.value_type == "string":
        if not isinstance(value, str):
            raise StagedCartValidationError(
                "invalid_variable_type",
                f"variable {var.name!r} expects string, got {type(value).__name__}",
            )
        if var.required and not value.strip():
            raise StagedCartValidationError(
                "empty_required_variable",
                f"required variable {var.name!r} must be a non-empty string",
            )
    elif var.value_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise StagedCartValidationError(
                "invalid_variable_type",
                f"variable {var.name!r} expects integer, got {type(value).__name__}",
            )
    elif var.value_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StagedCartValidationError(
                "invalid_variable_type",
                f"variable {var.name!r} expects number, got {type(value).__name__}",
            )
    elif var.value_type == "boolean":
        if not isinstance(value, bool):
            raise StagedCartValidationError(
                "invalid_variable_type",
                f"variable {var.name!r} expects boolean, got {type(value).__name__}",
            )
    elif var.value_type == "date":
        if not isinstance(value, str):
            raise StagedCartValidationError(
                "invalid_variable_type",
                f"variable {var.name!r} expects ISO date string, got {type(value).__name__}",
            )
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise StagedCartValidationError(
                "invalid_variable_value",
                f"variable {var.name!r} is not a valid ISO YYYY-MM-DD date: {value!r}",
            ) from exc

    if var.allowed_values is not None:
        comparable = str(value) if not isinstance(value, str) else value
        if comparable not in var.allowed_values:
            raise StagedCartValidationError(
                "disallowed_variable_value",
                f"variable {var.name!r} value {value!r} not in allowed_values {var.allowed_values!r}",
            )
    return value


def _compute_idempotency_key(
    *,
    tenant_id: str,
    entity_id: str,
    secondary_entity_id: str,
    template_id: str,
    template_version: str,
    filled_variables: Mapping[str, Any],
    selected_item_ids: Sequence[str],
    window_key: str,
) -> str:
    payload = {
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "secondary_entity_id": secondary_entity_id.strip().casefold(),
        "template_id": template_id,
        "template_version": template_version,
        "filled_variables": dict(filled_variables),
        "selected_item_ids": sorted(set(selected_item_ids)),
        "window_key": window_key,
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def stage_cart(
    template: TemplateDefinition,
    request: StagedCartRequest,
    policy: CartPolicy | None = None,
    *,
    now: datetime | None = None,
) -> StagedCartPlan:
    """Validate inputs and produce a deterministic, policy-enforced ``StagedCartPlan``."""
    active_policy = policy if policy is not None else CartPolicy()
    current_time = (
        now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    )

    # 1. Exact typed entity identity validation (never substring matching).
    if request.expected_entity_id is not None and not _exact_normalized_equal(
        request.entity_id, request.expected_entity_id
    ):
        raise StagedCartValidationError(
            "entity_id_mismatch",
            f"entity_id {request.entity_id!r} does not exactly match "
            f"expected_entity_id {request.expected_entity_id!r}",
        )
    if request.expected_secondary_entity_id is not None and not _exact_normalized_equal(
        request.secondary_entity_id, request.expected_secondary_entity_id
    ):
        raise StagedCartValidationError(
            "secondary_entity_id_mismatch",
            f"secondary_entity_id {request.secondary_entity_id!r} does not exactly match "
            f"expected_secondary_entity_id {request.expected_secondary_entity_id!r}",
        )

    # 2. Strict declared variable validation (never silently defaults required variables).
    declared_by_name = {var.name: var for var in template.variables}
    undeclared = sorted(set(request.filled_variables) - set(declared_by_name))
    if undeclared:
        raise StagedCartValidationError(
            "undeclared_variables",
            f"undeclared variable(s) supplied: {undeclared!r}",
        )

    validated_variables: dict[str, Any] = {}
    for var in template.variables:
        if (
            var.name not in request.filled_variables
            or request.filled_variables[var.name] is None
        ):
            if var.required:
                raise StagedCartValidationError(
                    "missing_required_variable",
                    f"required variable {var.name!r} must be provided explicitly",
                )
            continue
        validated_variables[var.name] = _validate_variable_value(
            var, request.filled_variables[var.name]
        )

    # 3. Validate requested item IDs belong to the template.
    template_item_ids = {item.item_id for item in template.items}
    unknown_selected = sorted(set(request.selected_item_ids) - template_item_ids)
    if unknown_selected:
        raise StagedCartValidationError(
            "unknown_item_id",
            f"selected_item_ids contain unknown item(s): {unknown_selected!r}",
        )

    selected_set = set(request.selected_item_ids)
    approved_set = set(request.explicitly_approved_item_ids)

    staged_items: list[TemplateItem] = []
    excluded: list[ExcludedCartItem] = []
    warnings: list[PlanWarning] = []

    # 4. Evaluate every template item under CartPolicy; never silently omit high-risk items.
    for item in template.items:
        if item.risk_tier == ItemRiskTier.PROHIBITED_AUTO_STAGE:
            excluded.append(
                ExcludedCartItem(
                    item_id=item.item_id,
                    label=item.label,
                    risk_tier=item.risk_tier,
                    reason="prohibited_auto_stage",
                    display_notice=_MANUAL_DECISION_NOTICE,
                    manual_decision_required=True,
                )
            )
            warnings.append(
                PlanWarning(
                    code="prohibited_item_excluded",
                    message=(
                        f"Item {item.item_id!r} ({item.label}) is prohibited from automated "
                        f"staging and requires manual decision."
                    ),
                    details={
                        "item_id": item.item_id,
                        "risk_tier": item.risk_tier.value,
                    },
                )
            )
            continue

        if item.risk_tier == ItemRiskTier.CONSTRAINED_PREAPPROVED:
            policy_allows = (
                active_policy.allow_constrained_preapproved
                and item.item_id in active_policy.allowed_constrained_item_ids
            )
            if not policy_allows:
                excluded.append(
                    ExcludedCartItem(
                        item_id=item.item_id,
                        label=item.label,
                        risk_tier=item.risk_tier,
                        reason="constrained_preapproved_not_allowed",
                        display_notice=_MANUAL_DECISION_NOTICE,
                        manual_decision_required=True,
                    )
                )
                warnings.append(
                    PlanWarning(
                        code="constrained_item_excluded",
                        message=(
                            f"Constrained item {item.item_id!r} ({item.label}) is not "
                            f"allowlisted by tenant CartPolicy and requires manual decision."
                        ),
                        details={
                            "item_id": item.item_id,
                            "risk_tier": item.risk_tier.value,
                        },
                    )
                )
                continue

            if item.item_id not in selected_set:
                excluded.append(
                    ExcludedCartItem(
                        item_id=item.item_id,
                        label=item.label,
                        risk_tier=item.risk_tier,
                        reason="not_selected",
                        display_notice=_MANUAL_DECISION_NOTICE,
                        manual_decision_required=True,
                    )
                )
                continue

            if (
                item.pre_checked_by_default
                and active_policy.require_explicit_selection_for_defaults
                and item.item_id not in approved_set
            ):
                excluded.append(
                    ExcludedCartItem(
                        item_id=item.item_id,
                        label=item.label,
                        risk_tier=item.risk_tier,
                        reason="default_prechecked_requires_explicit_approval",
                        display_notice=_MANUAL_DECISION_NOTICE,
                        manual_decision_required=True,
                    )
                )
                warnings.append(
                    PlanWarning(
                        code="default_prechecked_item_excluded",
                        message=(
                            f"Pre-checked item {item.item_id!r} ({item.label}) requires "
                            f"explicit operator approval before staging."
                        ),
                        details={"item_id": item.item_id},
                    )
                )
                continue

            staged_items.append(item)
            continue

        # ItemRiskTier.STANDARD
        if (
            item.pre_checked_by_default
            and active_policy.require_explicit_selection_for_defaults
            and item.item_id not in approved_set
        ):
            excluded.append(
                ExcludedCartItem(
                    item_id=item.item_id,
                    label=item.label,
                    risk_tier=item.risk_tier,
                    reason="default_prechecked_requires_explicit_approval",
                    display_notice=_MANUAL_DECISION_NOTICE,
                    manual_decision_required=True,
                )
            )
            warnings.append(
                PlanWarning(
                    code="default_prechecked_item_excluded",
                    message=(
                        f"Pre-checked item {item.item_id!r} ({item.label}) cannot rely on "
                        f"template default selection and requires explicit approval."
                    ),
                    details={"item_id": item.item_id},
                )
            )
            continue

        if item.item_id in selected_set:
            staged_items.append(item)

    # 5. Template freshness / expiry check.
    last_reviewed = parse_iso8601_utc(template.last_reviewed_iso)
    age_seconds = (current_time - last_reviewed).total_seconds()
    template_expired = age_seconds > template.expiry_days * 86400
    if template_expired:
        warnings.append(
            PlanWarning(
                code="template_review_expired",
                message=(
                    f"Template {template.template_id!r} v{template.version} exceeded its "
                    f"{template.expiry_days}-day review window (last reviewed "
                    f"{template.last_reviewed_iso})."
                ),
                details={
                    "template_id": template.template_id,
                    "last_reviewed_iso": template.last_reviewed_iso,
                    "expiry_days": template.expiry_days,
                },
            )
        )

    # 6. Deterministic SHA-256 idempotency key.
    idempotency_key = _compute_idempotency_key(
        tenant_id=request.tenant_id,
        entity_id=request.entity_id,
        secondary_entity_id=request.secondary_entity_id,
        template_id=template.template_id,
        template_version=template.version,
        filled_variables=validated_variables,
        selected_item_ids=[item.item_id for item in staged_items],
        window_key=request.window_key,
    )

    return StagedCartPlan(
        tenant_id=request.tenant_id,
        entity_id=request.entity_id,
        secondary_entity_id=request.secondary_entity_id,
        template_id=template.template_id,
        template_version=template.version,
        window_key=request.window_key,
        idempotency_key=idempotency_key,
        filled_variables=validated_variables,
        staged_items=staged_items,
        excluded_requiring_manual_decision=excluded,
        warnings=warnings,
        template_expired=template_expired,
        handoff_token=template.handoff_token,
    )


def _resolve_template_value(value: Any, filled_variables: Mapping[str, Any]) -> Any:
    """Substitute ``{var}`` / ``{{var}}`` placeholders using ``filled_variables``."""
    if isinstance(value, str):
        for var_name, var_val in filled_variables.items():
            if value == f"{{{var_name}}}" or value == f"{{{{{var_name}}}}}":
                return var_val
        resolved = value
        for var_name, var_val in filled_variables.items():
            resolved = resolved.replace(f"{{{{{var_name}}}}}", str(var_val))
            resolved = resolved.replace(f"{{{var_name}}}", str(var_val))
        return resolved
    if isinstance(value, Mapping):
        return {
            k: _resolve_template_value(v, filled_variables) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_resolve_template_value(elem, filled_variables) for elem in value]
    return value


def _strict_param_equal(expected: Any, observed: Any) -> bool:
    """Compare parameter values strictly without Python ``True == 1`` conflation."""
    if isinstance(expected, bool) or isinstance(observed, bool):
        return type(expected) is type(observed) and expected == observed
    if isinstance(expected, Mapping) and isinstance(observed, Mapping):
        if set(expected.keys()) != set(observed.keys()):
            return False
        return all(
            _strict_param_equal(expected[k], observed[k]) for k in expected.keys()
        )
    if isinstance(expected, list) and isinstance(observed, list):
        if len(expected) != len(observed):
            return False
        return all(_strict_param_equal(e, o) for e, o in zip(expected, observed))
    return bool(expected == observed)


def _extract_observed_items(
    observed_items: Sequence[str | Mapping[str, Any]],
) -> tuple[list[str], list[tuple[str, Mapping[str, Any]]], list[str]]:
    item_ids: list[str] = []
    items_with_params: list[tuple[str, Mapping[str, Any]]] = []
    items_missing_params: list[str] = []
    for entry in observed_items:
        if isinstance(entry, str):
            item_id = entry.strip()
            has_non_empty_params = False
        elif isinstance(entry, Mapping) and isinstance(entry.get("item_id"), str):
            item_id = entry["item_id"].strip()
            raw_params = entry.get("parameters")
            if raw_params is None:
                has_non_empty_params = False
            elif not isinstance(raw_params, Mapping):
                raise StagedCartValidationError(
                    "invalid_observed_parameters",
                    f"observed item {item_id!r} parameters must be a mapping",
                )
            elif len(raw_params) == 0:
                has_non_empty_params = False
            else:
                has_non_empty_params = True
                items_with_params.append((item_id, raw_params))
        else:
            raise StagedCartValidationError(
                "invalid_observed_item",
                f"observed item must be a string ID or mapping with 'item_id': {entry!r}",
            )
        if not item_id:
            raise StagedCartValidationError(
                "empty_observed_item_id",
                "observed item_id must be non-empty",
            )
        item_ids.append(item_id)
        if not has_non_empty_params:
            items_missing_params.append(item_id)
    return item_ids, items_with_params, items_missing_params


def _find_missing_required_observed_parameters(
    expected_plan: StagedCartPlan,
    items_missing_params: Sequence[str],
) -> list[str]:
    expected_with_params = {
        item.item_id for item in expected_plan.staged_items if bool(item.parameters)
    }
    return sorted(
        {item_id for item_id in items_missing_params if item_id in expected_with_params}
    )


def _compare_item_parameters(
    expected_plan: StagedCartPlan,
    items_with_params: Sequence[tuple[str, Mapping[str, Any]]],
) -> list[str]:
    expected_by_id = {item.item_id: item for item in expected_plan.staged_items}
    mismatches: list[str] = []
    for item_id, observed_params in items_with_params:
        expected_item = expected_by_id.get(item_id)
        if expected_item is None:
            continue
        expected_params = _resolve_template_value(
            expected_item.parameters, expected_plan.filled_variables
        )
        all_keys = sorted(set(expected_params.keys()) | set(observed_params.keys()))
        for key in all_keys:
            if key not in observed_params:
                mismatches.append(
                    f"{item_id}.{key}: missing (expected={expected_params[key]!r})"
                )
            elif key not in expected_params:
                mismatches.append(
                    f"{item_id}.{key}: unexpected (observed={observed_params[key]!r})"
                )
            elif not _strict_param_equal(expected_params[key], observed_params[key]):
                mismatches.append(
                    f"{item_id}.{key}: expected={expected_params[key]!r}, "
                    f"observed={observed_params[key]!r}"
                )
    return mismatches


def verify_staged_cart_readback(
    expected_plan: StagedCartPlan,
    observed_items: Sequence[str | Mapping[str, Any]],
    observed_cart_status: str,
    allowed_inactive_statuses: AbstractSet[str] = DEFAULT_ALLOWED_INACTIVE_STATUSES,
) -> CartReadbackResult:
    """Perform independent N-of-N readback verification of a staged cart.

    Fails closed on:
    - Any cart status outside ``allowed_inactive_statuses`` (e.g. ``released``,
      ``signed``, ``submitted``, ``active``) -> ``status="incident_escalation"``,
      ``hold_required=True``, ``retry_allowed=False``.
    - Partial staging (missing expected items).
    - Extra / unexpectedly auto-checked items.
    - Substituted items (both missing and extra).
    - Duplicate observed items.
    - Any parameter mismatch when ``observed_items`` entries include ``parameters``.
    """
    expected_ids = sorted(item.item_id for item in expected_plan.staged_items)
    expected_set = set(expected_ids)

    observed_list, items_with_params, items_missing_params = _extract_observed_items(
        observed_items
    )
    observed_counts = Counter(observed_list)
    observed_set = set(observed_counts)
    duplicate_ids = sorted(k for k, count in observed_counts.items() if count > 1)
    missing_ids = sorted(expected_set - observed_set)
    extra_ids = sorted(observed_set - expected_set)
    missing_param_items = _find_missing_required_observed_parameters(
        expected_plan, items_missing_params
    )
    param_mismatches = _compare_item_parameters(expected_plan, items_with_params)

    normalized_status = observed_cart_status.strip().casefold()
    allowed_normalized = {s.strip().casefold() for s in allowed_inactive_statuses}

    if not normalized_status or normalized_status not in allowed_normalized:
        reason_code = (
            "unexpected_active_cart_status"
            if normalized_status in ACTIVE_ESCALATION_STATUSES
            else "disallowed_cart_status"
        )
        return CartReadbackResult(
            status="incident_escalation",
            verified=False,
            hold_required=True,
            retry_allowed=False,
            reason_code=reason_code,
            detail=(
                f"Observed cart status {observed_cart_status!r} is not in allowed "
                f"inactive statuses {sorted(allowed_normalized)!r}; incident escalation required."
            ),
            observed_cart_status=observed_cart_status,
            expected_item_ids=expected_ids,
            observed_item_ids=observed_list,
            missing_item_ids=missing_ids,
            extra_item_ids=extra_ids,
            duplicate_item_ids=duplicate_ids,
            parameter_mismatches=param_mismatches,
        )

    if missing_ids or extra_ids or duplicate_ids:
        if missing_ids and extra_ids:
            reason_code = "substituted_items"
            detail = (
                f"Cart item substitution detected: missing={missing_ids!r}, "
                f"extra={extra_ids!r}."
            )
        elif missing_ids:
            reason_code = "missing_items"
            detail = (
                f"Partial staging detected: missing expected item(s) {missing_ids!r}."
            )
        elif extra_ids:
            reason_code = "extra_items"
            detail = f"Unexpected extra item(s) detected in cart: {extra_ids!r}."
        else:
            reason_code = "duplicate_items"
            detail = f"Duplicate item(s) detected in cart: {duplicate_ids!r}."

        return CartReadbackResult(
            status="mismatch",
            verified=False,
            hold_required=True,
            retry_allowed=False,
            reason_code=reason_code,
            detail=detail,
            observed_cart_status=observed_cart_status,
            expected_item_ids=expected_ids,
            observed_item_ids=observed_list,
            missing_item_ids=missing_ids,
            extra_item_ids=extra_ids,
            duplicate_item_ids=duplicate_ids,
            parameter_mismatches=param_mismatches,
        )

    if missing_param_items:
        missing_param_details = [
            f"{item_id}: observed parameters missing or empty"
            for item_id in missing_param_items
        ]
        return CartReadbackResult(
            status="mismatch",
            verified=False,
            hold_required=True,
            retry_allowed=False,
            reason_code="missing_observed_parameters",
            detail=(
                f"Approved template item(s) with non-empty parameters omitted "
                f"observed parameters during readback: {missing_param_items!r}."
            ),
            observed_cart_status=observed_cart_status,
            expected_item_ids=expected_ids,
            observed_item_ids=observed_list,
            parameter_mismatches=missing_param_details + param_mismatches,
        )

    if param_mismatches:
        return CartReadbackResult(
            status="mismatch",
            verified=False,
            hold_required=True,
            retry_allowed=False,
            reason_code="parameter_mismatch",
            detail=(
                f"Staged item parameter mismatch(es) detected: {param_mismatches!r}."
            ),
            observed_cart_status=observed_cart_status,
            expected_item_ids=expected_ids,
            observed_item_ids=observed_list,
            parameter_mismatches=param_mismatches,
        )

    return CartReadbackResult(
        status="verified",
        verified=True,
        hold_required=False,
        retry_allowed=False,
        reason_code="ok",
        detail=(
            f"Verified {len(expected_ids)} of {len(expected_ids)} staged item(s) "
            f"in inactive status {observed_cart_status!r}."
        ),
        observed_cart_status=observed_cart_status,
        expected_item_ids=expected_ids,
        observed_item_ids=observed_list,
    )
