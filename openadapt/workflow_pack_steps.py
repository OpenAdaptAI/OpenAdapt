"""Flow IR step decoding, parameter validation, entity matching, and state digests."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from typing import Any

from openadapt.staged_cart import StagedCartPlan
from openadapt.surface_drivers import SurfaceDriver, SurfaceDriverError, _call_driver
from openadapt.workflow_pack import (
    DEFAULT_MAX_READ_CHARS,
    FlowOperationContract,
    ReadbackContract,
    compute_flow_bundle_sha256,
)
from openadapt.workstation_guard import _validate_target_path
from openadapt.workstation_profile import canonical_json_bytes
from openadapt.wrap_sdk import WrapBlockedError

_MUTATING_ACTIONS: frozenset[str] = frozenset({"fill", "click"})
_SUPPORTED_ACTIONS: frozenset[str] = frozenset(
    {
        "navigate",
        "assert_origin",
        "assert_text",
        "assert_digest",
        "assert_state",
        "read_fields",
        "fill",
        "click",
    }
)


def _decode_and_extract_steps(
    bundle_payload: Mapping[str, Any] | str | bytes, op: FlowOperationContract
) -> tuple[dict[str, Any], ...]:
    if isinstance(bundle_payload, bytes):
        parsed = json.loads(bundle_payload.decode("utf-8"))
    elif isinstance(bundle_payload, str):
        parsed = json.loads(bundle_payload)
    elif isinstance(bundle_payload, Mapping):
        parsed = dict(bundle_payload)
    else:
        raise WrapBlockedError(
            "Invalid Flow IR bundle type", code="invalid_flow_bundle"
        )
    if not isinstance(parsed, dict):
        raise WrapBlockedError(
            "Flow IR bundle must be a JSON object", code="invalid_flow_bundle"
        )
    actual_sha = compute_flow_bundle_sha256(parsed)
    if not hmac.compare_digest(actual_sha, op.flow_bundle_sha256):
        raise WrapBlockedError(
            "Flow IR bundle SHA-256 mismatch", code="flow_bundle_sha256_mismatch"
        )
    if (
        parsed.get("ir_version") is not None
        and str(parsed["ir_version"]) != op.flow_ir_version
    ):
        raise WrapBlockedError(
            "Flow IR version mismatch", code="flow_ir_version_mismatch"
        )
    workflows = parsed.get("workflows")
    if isinstance(workflows, Mapping):
        entry = workflows.get(op.entry_workflow_id)
        raw_steps = entry.get("steps") if isinstance(entry, Mapping) else None
    else:
        raw_steps = (
            parsed.get("steps")
            if parsed.get("workflow_id") == op.entry_workflow_id
            else None
        )
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WrapBlockedError(
            "Entry workflow missing non-empty steps", code="entry_workflow_not_found"
        )
    validated, seen = [], set()
    for raw in raw_steps:
        if not isinstance(raw, Mapping):
            raise WrapBlockedError(
                "Flow IR step must be an object", code="invalid_flow_step"
            )
        sid, act = raw.get("id"), raw.get("action")
        if not isinstance(sid, str) or not sid.strip() or sid in seen:
            raise WrapBlockedError(
                "Flow IR step id invalid or duplicate", code="invalid_flow_step"
            )
        if not isinstance(act, str) or act not in _SUPPORTED_ACTIONS:
            raise WrapBlockedError(
                f"Unsupported Flow IR action: {act!r}", code="unsupported_flow_action"
            )
        seen.add(sid)
        validated.append(dict(raw))
    return tuple(validated)


def _is_json_value(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, (list, tuple)):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, Mapping):
        return all(isinstance(k, str) and _is_json_value(v) for k, v in value.items())
    return False


def _validate_json_params(params: Mapping[str, Any]) -> dict[str, Any]:
    validated: dict[str, Any] = {}
    for key, value in params.items():
        if not isinstance(key, str) or not _is_json_value(value):
            raise WrapBlockedError(
                f"Parameter {key!r} must be JSON-serializable",
                code="invalid_param_type",
            )
        validated[key] = value
    return validated


def _param_str(params: Mapping[str, Any], name: str) -> str:
    if name not in params:
        raise WrapBlockedError(f"Missing parameter: {name!r}", code="missing_param")
    val = params[name]
    if isinstance(val, str):
        return val
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise WrapBlockedError(
                f"Parameter {name!r} must be a finite number",
                code="invalid_param_type",
            )
        return str(val)
    if isinstance(val, (list, tuple, Mapping)) and _is_json_value(val):
        return json.dumps(
            val, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    raise WrapBlockedError(
        f"Parameter {name!r} must be a JSON-serializable value",
        code="invalid_param_type",
    )


def _step_val(
    step: Mapping[str, Any], params: Mapping[str, Any], pk: str, lk: str
) -> str:
    if step.get(pk) is not None:
        return _param_str(params, str(step[pk]))
    if step.get(lk) is not None:
        return str(step[lk])
    raise WrapBlockedError(
        f"Flow step {step.get('id')!r} missing {pk}/{lk}", code="invalid_step_config"
    )


def _resolve_readback_path(
    rb: ReadbackContract, params: Mapping[str, Any], driver: SurfaceDriver
) -> str:
    tmpl = rb.readback_path or ""
    if "{" in tmpl and "}" in tmpl:
        try:
            resolved = tmpl.format(**params)
        except KeyError as exc:
            raise WrapBlockedError(
                f"Missing readback path param: {exc}", code="missing_param"
            ) from exc
    else:
        resolved = tmpl or _call_driver(driver.current_path)
    ok, norm = _validate_target_path(resolved)
    if not ok:
        raise WrapBlockedError(norm, code="path_traversal_rejected")
    return norm


def _entity_id_matches(expected: str, actual: str) -> bool:
    """Return True iff *expected* matches *actual* as an exact normalized value or token.

    Prevents partial substring matches such as ``"123"`` matching ``"12345"``,
    ``"123.45"``, ``"123-45"``, or ``"Ann"`` matching ``"Anne"``.
    """
    expected_norm = expected.strip().casefold()
    actual_norm = actual.strip().casefold()
    if not expected_norm or not actual_norm:
        return False
    if expected_norm == actual_norm:
        return True
    prefix_guard = r"(?<!\d\.)" if expected_norm[0].isdigit() else ""
    suffix_guard = r"(?!\.\d)" if expected_norm[-1].isdigit() else ""
    pattern = (
        rf"(?<![\w-]){prefix_guard}{re.escape(expected_norm)}{suffix_guard}(?![\w-])"
    )
    return re.search(pattern, actual_norm) is not None


def _compute_real_pre_state_sha256(
    driver: SurfaceDriver,
    op: FlowOperationContract,
    params: Mapping[str, Any],
    explicit_pre_state_sha256: str | None,
) -> str:
    """Compute a real pre-state digest from caller digest or live pre-read snapshot."""
    if explicit_pre_state_sha256 and explicit_pre_state_sha256.strip():
        return explicit_pre_state_sha256.strip().lower()
    prior_param = params.get("prior_state_sha256")
    if isinstance(prior_param, str) and prior_param.strip():
        return prior_param.strip().lower()
    snapshot: dict[str, Any] = {
        "origin": _call_driver(driver.current_origin),
        "path": _call_driver(driver.current_path),
        "fields": {},
    }
    selectors: list[str] = []
    for sel in (
        op.identity_selector,
        op.prior_state_selector,
        op.prior_digest_selector,
        op.readback.target_selector if op.readback else None,
        op.readback.expected_state_selector if op.readback else None,
    ):
        if sel and sel not in selectors:
            selectors.append(sel)
    mc = op.readback.max_chars if op.readback else DEFAULT_MAX_READ_CHARS
    for sel in selectors:
        try:
            snapshot["fields"][sel] = _call_driver(driver.read_text, sel, max_chars=mc)
        except SurfaceDriverError:
            continue
    return hashlib.sha256(canonical_json_bytes(snapshot)).hexdigest()


def _compute_real_expected_post_state_sha256(
    op: FlowOperationContract,
    params: Mapping[str, Any],
    staged_cart_plan: StagedCartPlan | None,
    explicit_post_state_sha256: str | None,
) -> str:
    """Compute a real expected post-state digest from the approved payload."""
    if explicit_post_state_sha256 and explicit_post_state_sha256.strip():
        return explicit_post_state_sha256.strip().lower()
    post_param = params.get("expected_post_state_sha256")
    if isinstance(post_param, str) and post_param.strip():
        return post_param.strip().lower()
    rb = op.readback
    expected_payload: dict[str, Any] = {
        "operation_name": op.operation_name,
        "approved_params": dict(params),
    }
    if rb is not None:
        if (
            rb.target_selector
            and rb.expected_value_param
            and rb.expected_value_param in params
        ):
            expected_payload["expected_target_selector"] = rb.target_selector
            expected_payload["expected_target_value"] = params[rb.expected_value_param]
        if rb.expected_state_selector and rb.expected_state_literal is not None:
            expected_payload["expected_state_selector"] = rb.expected_state_selector
            expected_payload["expected_state_literal"] = rb.expected_state_literal
    if staged_cart_plan is not None:
        expected_payload["staged_cart_idempotency_key"] = (
            staged_cart_plan.idempotency_key
        )
        expected_payload["staged_item_ids"] = sorted(
            item.item_id for item in staged_cart_plan.staged_items
        )
    return hashlib.sha256(canonical_json_bytes(expected_payload)).hexdigest()


__all__ = [
    "_MUTATING_ACTIONS",
    "_SUPPORTED_ACTIONS",
    "_compute_real_expected_post_state_sha256",
    "_compute_real_pre_state_sha256",
    "_decode_and_extract_steps",
    "_entity_id_matches",
    "_is_json_value",
    "_param_str",
    "_resolve_readback_path",
    "_step_val",
    "_validate_json_params",
]
