"""Thin, vertical-agnostic Commons contract adapter onto openadapt-flow's real verifiers.

Instead of duplicating browser automation, read-only network guards, date/currency
normalization, or verdict judging, this module compiles strict Pydantic v2 Commons
contracts (``commons.operation_contract/2.0``) directly into:

1. Validated :class:`openadapt_flow.runtime.effects.ui_readback.UiReadbackSpec`
   objects (inheriting Flow's separate-session Chromium context, post-login
   ``GET/HEAD/OPTIONS`` read-only network guard, ``empty_selector`` /
   ``not_found_selector`` / ``index_lag_s`` polling, and env-var sign-in).
2. Typed :class:`openadapt_flow.runtime.effects.effect.Effect` contracts
   (``RECORD_WRITTEN`` with ``expected_count`` duplicate protection + per-field
   ``FIELD_EQUALS`` checks) that run on ANY Flow substrate (``ui_readback``,
   ``desktop_readback`` over RDP/Citrix, ``rest``, ``fhir``, ``sql``).
3. Draft contracts compiled from :mod:`openadapt_flow.compiler.lookup_detect`
   teach-by-demonstration proposals (zero hand-written selectors required).

Import-light by design: ``openadapt_flow`` runtime modules are imported lazily
inside compiler/builder functions so ``openadapt_verify`` keeps its slim install
boundary (verified by ``test_import_boundary.py``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTRACT_SCHEMA = "commons.operation_contract/2.0"
VERDICT_SCHEMA = "commons.operation_verdict/2.0"

CommonsOperation = Literal[
    "create_record",
    "update_field",
    "approve_or_transition",
    "send_or_submit",
]


class CommonsSignInSpec(BaseModel):
    """Separate-session sign-in using environment-variable credential names only."""

    model_config = ConfigDict(extra="forbid")

    url: str
    post_url: Optional[str] = None
    username_selector: str
    password_selector: str
    submit_selector: str
    signed_in_selector: str
    username_env: str
    password_env: str


class CommonsFieldSpec(BaseModel):
    """Declarative field reader + expected value (vertical-agnostic)."""

    model_config = ConfigDict(extra="forbid")

    selector: str = ""
    attribute: Optional[str] = None
    date_format: Optional[str] = None
    casefold: bool = False
    expected: str


class CommonsIdentitySpec(BaseModel):
    """Record identity confirmation on the reopened page (prevents wrong-record reads)."""

    model_config = ConfigDict(extra="forbid")

    selector: str = ""
    attribute: Optional[str] = None
    date_format: Optional[str] = None
    casefold: bool = False
    value: str
    field: str = "record_id"


class CommonsWebSurfaceSpec(BaseModel):
    """Web portal reopen surface compiled into Flow's UiReadbackSpec."""

    model_config = ConfigDict(extra="forbid")

    record_url: str
    url_params: dict[str, str] = Field(default_factory=dict)
    sign_in: CommonsSignInSpec
    ready_selector: str
    row_selector: str
    empty_selector: Optional[str] = None
    not_found_selector: Optional[str] = None
    read_post_paths: list[str] = Field(default_factory=list)
    index_lag_s: Optional[float] = Field(default=None, ge=0.0, le=300.0)
    navigation_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    browser: Literal["chromium", "firefox", "webkit"] = "chromium"
    headless: bool = True


class CommonsContract(BaseModel):
    """Strict vertical-agnostic Commons verification contract (v2.0).

    Works identically for Healthcare (OpenEMR), Finance/ERP (Odoo/ERPNext),
    Insurance Claims, Logistics, or HR workflows. Unknown keys are rejected.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["commons.operation_contract/2.0"] = CONTRACT_SCHEMA
    contract_id: str = Field(min_length=1, max_length=128)
    vertical: str = Field(default="general", min_length=1, max_length=64)
    operation: CommonsOperation
    description: str = ""
    expected_count: int = Field(default=1, ge=1, le=100)
    identity: CommonsIdentitySpec
    fields: dict[str, CommonsFieldSpec] = Field(min_length=1)
    web: Optional[CommonsWebSurfaceSpec] = None
    needs_operator_confirmation: bool = False

    @model_validator(mode="after")
    def _validate_non_empty_expected(self) -> "CommonsContract":
        if not self.fields:
            raise ValueError("CommonsContract requires at least one field check")
        return self

    def sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def validate_commons_contract(raw: Any) -> CommonsContract:
    """Validate and return a strict CommonsContract (raises ValidationError on bad input)."""
    if isinstance(raw, CommonsContract):
        return raw
    return CommonsContract.model_validate(raw)


def compile_to_ui_readback_spec(contract: CommonsContract | dict[str, Any]) -> Any:
    """Compile a CommonsContract into a REAL validated Flow ``UiReadbackSpec``.

    Passes through ``UiReadbackSpec.model_validate(...)`` with ``extra='forbid'``.
    Raises ``ValueError`` if the contract has no ``web`` surface configured.
    """
    c = validate_commons_contract(contract)
    if c.web is None:
        raise ValueError(
            f"Contract {c.contract_id!r} has no 'web' surface; cannot compile to UiReadbackSpec"
        )

    from openadapt_flow.runtime.effects.effect import ValueExpr
    from openadapt_flow.runtime.effects.ui_readback import (
        FieldReader,
        RecordIdentity,
        SignInSpec,
        UiReadbackSpec,
    )

    spec = UiReadbackSpec(
        record_url=c.web.record_url,
        url_params={k: ValueExpr(literal=v) for k, v in c.web.url_params.items()},
        sign_in=SignInSpec(
            url=c.web.sign_in.url,
            post_url=c.web.sign_in.post_url,
            username_selector=c.web.sign_in.username_selector,
            password_selector=c.web.sign_in.password_selector,
            submit_selector=c.web.sign_in.submit_selector,
            signed_in_selector=c.web.sign_in.signed_in_selector,
            username_env=c.web.sign_in.username_env,
            password_env=c.web.sign_in.password_env,
        ),
        ready_selector=c.web.ready_selector,
        not_found_selector=c.web.not_found_selector,
        empty_selector=c.web.empty_selector,
        row_selector=c.web.row_selector,
        fields={
            name: FieldReader(
                selector=fspec.selector,
                attribute=fspec.attribute,
                date_format=fspec.date_format,
                casefold=fspec.casefold,
            )
            for name, fspec in c.fields.items()
        },
        identity=RecordIdentity(
            reader=FieldReader(
                selector=c.identity.selector,
                attribute=c.identity.attribute,
                date_format=c.identity.date_format,
                casefold=c.identity.casefold,
            ),
            value=ValueExpr(literal=c.identity.value),
            field=c.identity.field,
        ),
        read_post_paths=list(c.web.read_post_paths),
        navigation_timeout_s=c.web.navigation_timeout_s,
        index_lag_s=c.web.index_lag_s,
        browser=c.web.browser,
        headless=c.web.headless,
    )
    return spec


def compile_to_effects(contract: CommonsContract | dict[str, Any]) -> list[Any]:
    """Compile a CommonsContract into substrate-neutral Flow ``Effect`` objects.

    Produces:
      1. One ``RECORD_WRITTEN`` effect matching ``{identity.field: identity.value}``
         with ``expected_count=contract.expected_count`` (catches missing and
         duplicate saves).
      2. One ``FIELD_EQUALS`` effect per declared field in ``contract.fields``.

    The exact same ``Effect`` list runs against ``ui_readback``,
    ``desktop_readback`` (RDP/Citrix/native), ``rest``, ``fhir``, or ``sql``.
    """
    c = validate_commons_contract(contract)
    from openadapt_flow.runtime.effects.effect import Effect, EffectKind, ValueExpr

    id_match = {c.identity.field: ValueExpr(literal=c.identity.value)}
    effects: list[Any] = [
        Effect(
            kind=EffectKind.RECORD_WRITTEN,
            match=id_match,
            expected_count=c.expected_count,
        )
    ]
    for fname, fspec in c.fields.items():
        effects.append(
            Effect(
                kind=EffectKind.FIELD_EQUALS,
                match=id_match,
                field=fname,
                value=ValueExpr(literal=fspec.expected),
            )
        )
    return effects


def build_commons_verifier(
    contract: CommonsContract | dict[str, Any],
    *,
    environ: Optional[dict[str, str]] = None,
) -> Any:
    """Build Flow's real ``SeparateSessionReadbackVerifier`` for a CommonsContract."""
    from openadapt_flow.runtime.effects.ui_readback import build_ui_readback_verifier

    spec = compile_to_ui_readback_spec(contract)
    return build_ui_readback_verifier(spec, environ=environ)


def map_flow_verdict_to_commons(
    flow_verdicts: list[Any],
    *,
    contract: CommonsContract | dict[str, Any],
) -> dict[str, Any]:
    """Map Flow ``EffectVerdict`` outcomes into the canonical Commons 3-way verdict.

    - Any ``REFUTED`` -> ``"wrong"`` (needs_second_opinion=False unless disputed by agent claim)
    - Else any ``INDETERMINATE`` -> ``"undecided"`` (needs_second_opinion=True)
    - Else all ``CONFIRMED`` (and non-empty) -> ``"verified"``
    """
    c = validate_commons_contract(contract)
    outcomes = [
        str(
            getattr(getattr(v, "verdict", v), "value", getattr(v, "verdict", v))
        ).lower()
        for v in flow_verdicts
    ]
    reasons = [
        str(getattr(v, "reason", "")) for v in flow_verdicts if getattr(v, "reason", "")
    ]
    if not outcomes:
        verdict = "undecided"
        needs_so = True
        reasons.append("No Flow effect verdicts were returned.")
    elif "refuted" in outcomes:
        verdict = "wrong"
        needs_so = False
    elif "indeterminate" in outcomes or any(o != "confirmed" for o in outcomes):
        verdict = "undecided"
        needs_so = True
    else:
        verdict = "verified"
        needs_so = False

    return {
        "schema_version": VERDICT_SCHEMA,
        "contract_id": c.contract_id,
        "contract_sha256": c.sha256(),
        "vertical": c.vertical,
        "operation": c.operation,
        "verdict": verdict,
        "needs_second_opinion": needs_so,
        "effect_outcomes": outcomes,
        "reasons": reasons,
    }


def compile_from_lookup_proposal(
    proposal: dict[str, Any] | str | Path,
    *,
    contract_id: str,
    vertical: str = "general",
    operation: CommonsOperation = "create_record",
) -> CommonsContract:
    """Compile a ``lookup_detect`` teach-by-demonstration proposal into a draft CommonsContract.

    Accepts a ``check.proposed.json`` dict/path emitted by
    :mod:`openadapt_flow.compiler.lookup_detect` (from a non-engineer simply
    recording themselves looking up a saved record) and produces a validated
    substrate-neutral ``CommonsContract`` marked ``needs_operator_confirmation=True``.
    """
    data = (
        json.loads(Path(proposal).read_text(encoding="utf-8"))
        if isinstance(proposal, (str, Path))
        else proposal
    )
    if not isinstance(data, dict):
        raise ValueError("lookup_detect proposal must be a JSON object")

    search_text = str(data.get("search_text") or data.get("query") or "").strip()
    raw_checks = data.get("checks") or data.get("fields") or []
    fields: dict[str, CommonsFieldSpec] = {}
    if isinstance(raw_checks, list):
        for idx, item in enumerate(raw_checks):
            if not isinstance(item, dict):
                continue
            name = str(
                item.get("param")
                or item.get("field")
                or item.get("label")
                or f"field_{idx + 1}"
            )
            expected = str(item.get("expected") or item.get("value") or "")
            if expected:
                fields[name] = CommonsFieldSpec(
                    selector=str(item.get("selector") or ""),
                    expected=expected,
                    casefold=True,
                )
    elif isinstance(raw_checks, dict):
        for name, val in raw_checks.items():
            fields[str(name)] = CommonsFieldSpec(expected=str(val), casefold=True)

    if not fields:
        raise ValueError("lookup_detect proposal contained no verifiable field checks")

    id_value = search_text or next(iter(fields.values())).expected
    return CommonsContract(
        contract_id=contract_id,
        vertical=vertical,
        operation=operation,
        description="Draft contract compiled from lookup_detect demonstration (pending operator review).",
        identity=CommonsIdentitySpec(value=id_value, field="lookup_key", casefold=True),
        fields=fields,
        needs_operator_confirmation=True,
    )
