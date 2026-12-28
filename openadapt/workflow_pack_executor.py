"""Domain-agnostic runtime executor for Signed WorkflowPacks.

Executes bounded reads and confirmed writes defined by signed declarative
``WorkflowPack`` bundles on top of OpenAdapt's ``WorkstationProfile``,
``WorkstationGuard``, ``PolicyGate``, and ``CapabilityRuntime`` without any
vertical-specific workstation code.

Key guarantees:
- Cryptographic verification of both ``SignedWorkstationProfile`` and
  ``SignedWorkflowPack`` before every operation.
- Pre-step ``WorkstationGuard.check_pre_action`` enforcement (unlocked screen,
  human-takeover pause, origin/path/app/window allowlists).
- Confirmed writes require BOTH a verified device grant AND a single-use
  Ed25519 human approval envelope bound to the exact write intent.
- All pre-mutation steps (`0 .. first_mutation_step_index - 1`) run inside
  ``CapabilityRuntime``'s ``precondition_check()`` while holding the durable
  SQLite entity hold, stopping before any mutation on mismatch.
- Every mutating step passes through ``PolicyGate.check_action(...)``.
- Post-write ``READBACK_FIELD_EQUALS`` steps run inside ``CapabilityRuntime``'s
  ``independent_verifier`` after ``driver.reopen_for_readback()``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from openadapt.capability_actuators import (
    ActuatorKind,
    ActuatorOutcome,
    CapabilityReceipt,
)
from openadapt.capability_runtime import (
    CapabilityContract,
    CapabilityRiskClass,
    CapabilityRuntime,
    PolicyGate,
    ProposedAction,
)
from openadapt.workflow_pack import (
    MUTATING_STEP_KINDS,
    SignedWorkflowPack,
    WorkflowOperation,
    WorkflowPack,
    WorkflowPackVerificationError,
    WorkflowStep,
    WorkflowStepKind,
    compute_pack_sha256,
    compute_text_sha256,
    verify_workflow_pack,
)
from openadapt.workstation_guard import (
    WorkstationGuard,
    _normalize_origin,
    _path_matches_prefix,
    _validate_target_path,
)
from openadapt.workstation_profile import (
    ProfileVerificationError,
    SignedWorkstationProfile,
    WorkstationProfile,
    verify_workstation_profile,
)
from openadapt.wrap_sdk import WrapBlockedError

if TYPE_CHECKING:
    from playwright.sync_api import Page

ExecutionStatus = Literal[
    "completed",
    "paused",
    "blocked",
    "failed",
    "needs_reconciliation",
]

_PAUSE_GUARD_CODES: frozenset[str] = frozenset(
    {
        "human_takeover_hold",
        "human_takeover_abort",
        "screen_locked",
        "screen_lock_probe_missing",
        "screen_lock_probe_error",
        "clock_jump_hold",
        "outside_work_window",
        "microphone_active",
        "microphone_probe_missing",
        "microphone_probe_error",
        "microphone_probe_invalid",
    }
)

_RECEIPT_STATUS_MAP: dict[str, ExecutionStatus] = {
    "confirmed": "completed",
    "blocked_policy": "blocked",
    "blocked_precondition": "blocked",
    "needs_reconciliation": "needs_reconciliation",
}

_ACTUATOR_ID = "workflow_pack_surface_driver"


@runtime_checkable
class SurfaceDriver(Protocol):
    """Pluggable UI surface driver for declarative workflow pack execution."""

    def current_origin(self) -> str: ...
    def current_path(self) -> str: ...
    def current_app(self) -> str | None: ...
    def current_window_title(self) -> str | None: ...
    def navigate(self, path: str) -> None: ...
    def read_text(self, selector: str, *, max_chars: int = 32768) -> str: ...
    def fill_text(self, selector: str, value: str) -> None: ...
    def click(self, selector: str, *, label: str) -> None: ...
    def reopen_for_readback(self) -> None: ...


class InMemorySurfaceDriver:
    """Deterministic in-memory SurfaceDriver with crash and takeover test hooks."""

    def __init__(
        self,
        *,
        origin: str,
        path: str = "/",
        app: str | None = None,
        window_title: str | None = None,
        fields: Mapping[str, str] | None = None,
        pages: Mapping[str, Mapping[str, str]] | None = None,
        on_step_hook: Callable[[str, str], None] | None = None,
        on_save_hook: Callable[[InMemorySurfaceDriver, str, str], None] | None = None,
        crash_after_save: bool = False,
        crash_on_reopen: bool = False,
    ) -> None:
        self._origin = origin.rstrip("/")
        self._path = path
        self._app = app
        self._window_title = window_title
        self._pages: dict[str, dict[str, str]] = {}
        self._saved_pages: dict[str, dict[str, str]] = {}
        if pages is not None:
            for page_path, page_fields in pages.items():
                self._pages[page_path] = dict(page_fields)
                self._saved_pages[page_path] = dict(page_fields)
        if fields is not None:
            self._pages[self._path] = dict(fields)
            self._saved_pages[self._path] = dict(fields)
        elif self._path not in self._pages:
            self._pages[self._path] = {}
            self._saved_pages[self._path] = {}

        self.on_step_hook = on_step_hook
        self.on_save_hook = on_save_hook
        self.crash_after_save = crash_after_save
        self.crash_on_reopen = crash_on_reopen
        self.write_count = 0
        self.save_count = 0
        self.reopen_count = 0
        self.action_log: list[dict[str, Any]] = []

    def _active_fields(self) -> dict[str, str]:
        return self._pages.setdefault(self._path, {})

    def set_field(
        self, selector: str, value: str, *, path: str | None = None, saved: bool = True
    ) -> None:
        target_path = self._path if path is None else path
        self._pages.setdefault(target_path, {})[selector] = value
        if saved:
            self._saved_pages.setdefault(target_path, {})[selector] = value

    def get_saved_field(self, selector: str, *, path: str | None = None) -> str:
        target_path = self._path if path is None else path
        return self._saved_pages.get(target_path, {}).get(selector, "")

    def current_origin(self) -> str:
        return self._origin

    def current_path(self) -> str:
        return self._path

    def current_app(self) -> str | None:
        return self._app

    def current_window_title(self) -> str | None:
        return self._window_title

    def navigate(self, path: str) -> None:
        if self.on_step_hook is not None:
            self.on_step_hook("navigate", path)
        self._path = path
        self._pages.setdefault(path, dict(self._saved_pages.get(path, {})))
        self.action_log.append({"action": "navigate", "path": path})

    def read_text(self, selector: str, *, max_chars: int = 32768) -> str:
        if self.on_step_hook is not None:
            self.on_step_hook("read_text", selector)
        active = self._active_fields()
        if selector not in active:
            raise KeyError(f"selector not found: {selector}")
        text = active[selector]
        return text[:max_chars]

    def fill_text(self, selector: str, value: str) -> None:
        if self.on_step_hook is not None:
            self.on_step_hook("fill_text", selector)
        self._active_fields()[selector] = value
        self.write_count += 1
        self.action_log.append(
            {"action": "fill_text", "selector": selector, "length": len(value)}
        )

    def click(self, selector: str, *, label: str) -> None:
        if self.on_step_hook is not None:
            self.on_step_hook("click", selector)
        self._saved_pages[self._path] = dict(self._active_fields())
        self.save_count += 1
        self.action_log.append(
            {"action": "click", "selector": selector, "label": label}
        )
        if self.on_save_hook is not None:
            self.on_save_hook(self, selector, label)
        if self.crash_after_save:
            raise RuntimeError("simulated_crash_between_save_and_readback")

    def reopen_for_readback(self) -> None:
        self.reopen_count += 1
        self.action_log.append({"action": "reopen_for_readback", "path": self._path})
        if self.crash_on_reopen:
            raise RuntimeError("simulated_crash_during_readback_reopen")
        self._pages[self._path] = dict(self._saved_pages.get(self._path, {}))


class PlaywrightSurfaceDriver:
    """Thin optional SurfaceDriver wrapping a live Playwright ``Page``."""

    def __init__(
        self,
        page: Page,
        *,
        app_name: str = "chromium",
        timeout_ms: int = 10000,
    ) -> None:
        self._page = page
        self._app_name = app_name
        self._timeout_ms = timeout_ms

    def current_origin(self) -> str:
        parsed = urlsplit(self._page.url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        return f"{parsed.scheme}://{parsed.netloc}"

    def current_path(self) -> str:
        parsed = urlsplit(self._page.url)
        return parsed.path or "/"

    def current_app(self) -> str | None:
        return self._app_name

    def current_window_title(self) -> str | None:
        return self._page.title()

    def navigate(self, path: str) -> None:
        origin = self.current_origin()
        target_url = path if "://" in path else f"{origin}{path}"
        self._page.goto(
            target_url, wait_until="domcontentloaded", timeout=self._timeout_ms
        )

    def read_text(self, selector: str, *, max_chars: int = 32768) -> str:
        locator = self._page.locator(selector).first
        tag = locator.evaluate(
            "el => el.tagName.toLowerCase()", timeout=self._timeout_ms
        )
        if tag in ("input", "textarea", "select"):
            text = locator.input_value(timeout=self._timeout_ms)
        else:
            text = locator.inner_text(timeout=self._timeout_ms)
        return text[:max_chars]

    def fill_text(self, selector: str, value: str) -> None:
        self._page.locator(selector).first.fill(value, timeout=self._timeout_ms)

    def click(self, selector: str, *, label: str) -> None:
        _ = label
        self._page.locator(selector).first.click(timeout=self._timeout_ms)

    def reopen_for_readback(self) -> None:
        self._page.reload(wait_until="domcontentloaded", timeout=self._timeout_ms)


@dataclass(frozen=True)
class PackExecutionResult:
    """Structured outcome of a WorkflowPack read or confirmed-write execution."""

    status: ExecutionStatus
    reason_code: str
    detail: str = ""
    operation_name: str = ""
    pack_id: str = ""
    pack_sha256: str = ""
    reads: dict[str, str] = field(default_factory=dict)
    receipt: CapabilityReceipt | None = None
    steps_executed: tuple[str, ...] = ()


def build_workflow_contract(
    pack: WorkflowPack,
    operation: WorkflowOperation,
) -> CapabilityContract:
    """Build the deterministic CapabilityContract for a WorkflowPack operation."""
    is_mutation = operation.action_kind == "mutation"
    return CapabilityContract(
        capability_id=f"workflow_pack:{pack.pack_id}:{operation.operation_name}",
        version=f"serial-{pack.serial}",
        risk_class=(
            CapabilityRiskClass.HIGH_RISK_WRITE
            if is_mutation
            else CapabilityRiskClass.READ_ONLY
        ),
        require_signed_approval=is_mutation,
        require_independent_verification=is_mutation,
    )


def build_workflow_intent(
    *,
    pack_id: str,
    pack_serial: int,
    operation_name: str,
    request_id: str,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the canonical intent dict bound to a human approval envelope."""
    return {
        "pack_id": pack_id,
        "pack_serial": int(pack_serial),
        "operation_name": operation_name,
        "request_id": request_id,
        "params": dict(params),
    }


@dataclass
class _WriteDispatchContext:
    operation: WorkflowOperation
    params: Mapping[str, Any]
    driver: SurfaceDriver
    guard: WorkstationGuard
    steps_executed: list[str]
    reads: dict[str, str]
    mutating_steps: tuple[WorkflowStep, ...]


class _WorkflowPackActuator:
    """Internal Actuator adapter routing WorkflowPack mutations through CapabilityRuntime."""

    actuator_id: str = _ACTUATOR_ID
    kind: ActuatorKind = ActuatorKind.SANCTIONED_API

    def __init__(self) -> None:
        self._local = threading.local()

    def set_context(self, ctx: _WriteDispatchContext | None) -> None:
        self._local.ctx = ctx

    def supports(self, contract_id: str) -> bool:
        return contract_id.startswith("workflow_pack:")

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome:
        _ = contract
        _ = intent
        ctx: _WriteDispatchContext | None = getattr(self._local, "ctx", None)
        if ctx is None:
            raise WrapBlockedError(
                "No active workflow pack execution context.",
                code="missing_execution_context",
            )
        for step in ctx.mutating_steps:
            _enforce_guard_and_scope(
                guard=ctx.guard,
                driver=ctx.driver,
                operation=ctx.operation,
                action_kind="mutation",
            )
            if step.kind == WorkflowStepKind.FILL_FIELD:
                assert step.selector is not None and step.value_param is not None
                value = _resolve_param_str(ctx.params, step.value_param)
                label = step.action_label or "Save Draft"
                policy_gate.check_action(
                    ProposedAction(
                        kind="write_text",
                        target_label=label,
                        payload={"selector": step.selector},
                    )
                )
                ctx.driver.fill_text(step.selector, value)
                ctx.steps_executed.append(step.step_id)
            elif step.kind == WorkflowStepKind.CLICK_ACTION:
                assert step.selector is not None and step.action_label is not None
                policy_gate.check_action(
                    ProposedAction(
                        kind="click",
                        target_label=step.action_label,
                        payload={"selector": step.selector},
                    )
                )
                ctx.driver.click(step.selector, label=step.action_label)
                ctx.steps_executed.append(step.step_id)
            else:
                _run_non_mutating_step(
                    step=step,
                    params=ctx.params,
                    driver=ctx.driver,
                    reads=ctx.reads,
                )
                ctx.steps_executed.append(step.step_id)
        return ActuatorOutcome(
            actuator_id=self.actuator_id,
            kind=self.kind,
            output={"steps_executed": list(ctx.steps_executed)},
        )


def _resolve_param_str(params: Mapping[str, Any], param_name: str) -> str:
    if param_name not in params:
        raise WrapBlockedError(
            f"Missing required workflow parameter: {param_name!r}",
            code="missing_param",
        )
    value = params[param_name]
    if not isinstance(value, str):
        raise WrapBlockedError(
            f"Workflow parameter {param_name!r} must be a string",
            code="invalid_param_type",
        )
    return value


def _resolve_expected_value(step: WorkflowStep, params: Mapping[str, Any]) -> str:
    if step.expected_param is not None:
        return _resolve_param_str(params, step.expected_param)
    if step.expected_literal is not None:
        return step.expected_literal
    raise WrapBlockedError(
        f"Step {step.step_id!r} missing expected_param or expected_literal",
        code="invalid_step_config",
    )


def _enforce_guard_and_scope(
    *,
    guard: WorkstationGuard,
    driver: SurfaceDriver,
    operation: WorkflowOperation,
    action_kind: str,
    target_path_override: str | None = None,
) -> None:
    origin = driver.current_origin()
    path = (
        driver.current_path() if target_path_override is None else target_path_override
    )
    app = driver.current_app()
    window_title = driver.current_window_title()

    decision = guard.check_pre_action(
        target_origin=origin,
        target_path=path,
        target_app=app,
        target_window_title=window_title,
        action_kind=action_kind,
    )
    if not decision.allowed:
        code = (
            "human_takeover_abort"
            if decision.reason_code == "human_takeover_hold"
            else decision.reason_code
        )
        raise WrapBlockedError(decision.detail, code=code)

    if operation.allowed_origins:
        norm_origin = _normalize_origin(origin)
        allowed_norm = {
            norm
            for raw in operation.allowed_origins
            if (norm := _normalize_origin(raw)) is not None
        }
        if norm_origin is None or norm_origin not in allowed_norm:
            raise WrapBlockedError(
                f"Origin {origin!r} not in operation allowed_origins",
                code="operation_origin_not_allowed",
            )

    if operation.allowed_path_prefixes:
        ok, norm_path_or_err = _validate_target_path(path)
        if not ok:
            raise WrapBlockedError(norm_path_or_err, code="path_traversal_rejected")
        if not any(
            _path_matches_prefix(norm_path_or_err, prefix)
            for prefix in operation.allowed_path_prefixes
        ):
            raise WrapBlockedError(
                f"Path {path!r} outside operation allowed_path_prefixes",
                code="operation_path_not_allowed",
            )

    if operation.allowed_apps:
        if app is None or app.strip().casefold() not in {
            entry.strip().casefold() for entry in operation.allowed_apps
        }:
            raise WrapBlockedError(
                f"App {app!r} not in operation allowed_apps",
                code="operation_app_not_allowed",
            )


def _run_non_mutating_step(
    *,
    step: WorkflowStep,
    params: Mapping[str, Any],
    driver: SurfaceDriver,
    reads: dict[str, str],
) -> None:
    kind = step.kind
    if kind == WorkflowStepKind.NAVIGATE:
        target_path = (
            _resolve_param_str(params, step.value_param)
            if step.value_param is not None
            else (step.expected_literal or "")
        )
        ok, err_or_path = _validate_target_path(target_path)
        if not ok:
            raise WrapBlockedError(err_or_path, code="path_traversal_rejected")
        driver.navigate(err_or_path)
    elif kind == WorkflowStepKind.ASSERT_ORIGIN:
        expected_origin = _normalize_origin(_resolve_expected_value(step, params))
        actual_origin = _normalize_origin(driver.current_origin())
        if expected_origin is None or actual_origin != expected_origin:
            raise WrapBlockedError(
                f"Expected origin {expected_origin!r}, observed {actual_origin!r}",
                code="origin_mismatch",
            )
    elif kind == WorkflowStepKind.ASSERT_TEXT_EQUALS:
        assert step.selector is not None
        expected_text = _resolve_expected_value(step, params)
        actual_text = driver.read_text(step.selector, max_chars=step.max_chars)
        if actual_text != expected_text:
            raise WrapBlockedError(
                f"Identity/text mismatch at selector {step.selector!r}",
                code="identity_mismatch",
            )
    elif kind == WorkflowStepKind.ASSERT_FIELD_DIGEST:
        assert step.selector is not None
        expected_digest = _resolve_expected_value(step, params).strip().lower()
        live_text = driver.read_text(step.selector, max_chars=step.max_chars)
        actual_digest = compute_text_sha256(live_text)
        if actual_digest != expected_digest:
            raise WrapBlockedError(
                f"Field digest mismatch at selector {step.selector!r}",
                code="prior_state_digest_mismatch",
            )
    elif kind == WorkflowStepKind.ASSERT_FIELD_STATE:
        assert step.selector is not None
        live_state = driver.read_text(step.selector, max_chars=step.max_chars).strip()
        if step.forbidden_literal is not None and live_state == step.forbidden_literal:
            raise WrapBlockedError(
                f"Field at {step.selector!r} is in forbidden state {live_state!r}",
                code="forbidden_field_state",
            )
        if step.expected_param is not None or step.expected_literal is not None:
            expected_state = _resolve_expected_value(step, params).strip()
            if live_state != expected_state:
                raise WrapBlockedError(
                    f"Field state at {step.selector!r} was {live_state!r}, expected {expected_state!r}",
                    code="field_state_mismatch",
                )
    elif kind == WorkflowStepKind.READ_FIELDS:
        assert step.selectors is not None
        for field_key, selector in step.selectors.items():
            reads[field_key] = driver.read_text(selector, max_chars=step.max_chars)
    else:
        raise WrapBlockedError(
            f"Unsupported non-mutating step kind: {kind.value}",
            code="unsupported_step_kind",
        )


def _run_readback_step(
    *,
    step: WorkflowStep,
    params: Mapping[str, Any],
    driver: SurfaceDriver,
) -> bool:
    if step.kind == WorkflowStepKind.READBACK_FIELD_EQUALS:
        assert step.selector is not None
        expected_text = _resolve_expected_value(step, params)
        actual_text = driver.read_text(step.selector, max_chars=step.max_chars)
        if actual_text != expected_text:
            return False
        if step.post_state_selector is not None:
            post_state = driver.read_text(
                step.post_state_selector, max_chars=step.max_chars
            ).strip()
            if (
                step.post_state_forbidden_literal is not None
                and post_state == step.post_state_forbidden_literal
            ):
                return False
            if (
                step.post_state_expected_literal is not None
                and post_state != step.post_state_expected_literal
            ):
                return False
        return True
    if step.kind == WorkflowStepKind.ASSERT_FIELD_STATE:
        try:
            _run_non_mutating_step(step=step, params=params, driver=driver, reads={})
            return True
        except (WrapBlockedError, KeyError, ValueError, RuntimeError):
            return False
    return False


def _status_for_code(
    code: str, *, default: ExecutionStatus = "blocked"
) -> ExecutionStatus:
    if code in _PAUSE_GUARD_CODES or "human_takeover" in code:
        return "paused"
    return default


class WorkflowPackExecutor:
    """Domain-agnostic runtime executor for Signed WorkflowPacks."""

    def __init__(
        self,
        *,
        signed_profile: SignedWorkstationProfile,
        profile_trusted_keys: Mapping[str, str] | Sequence[str],
        pack_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        capability_runtime: CapabilityRuntime,
        guard: WorkstationGuard,
        driver: SurfaceDriver,
        allowed_actions: Collection[str] | None = None,
        min_profile_revision: int = 1,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._signed_profile = signed_profile
        self._profile_trusted_keys = profile_trusted_keys
        self._pack_trusted_keys = pack_trusted_keys
        self._runtime = capability_runtime
        self._guard = guard
        self._driver = driver
        self._allowed_actions = (
            frozenset(allowed_actions) if allowed_actions is not None else None
        )
        self._min_profile_revision = min_profile_revision
        self._clock = clock
        self._actuator = self._ensure_actuator_registered()

    def _ensure_actuator_registered(self) -> _WorkflowPackActuator:
        existing = getattr(self._runtime.router, "_actuators", {}).get(_ACTUATOR_ID)
        if isinstance(existing, _WorkflowPackActuator):
            return existing
        actuator = _WorkflowPackActuator()
        self._runtime.router.register(actuator)
        return actuator

    def _verify_profile_and_pack(
        self,
        signed_pack: SignedWorkflowPack,
        *,
        min_pack_serial: int,
    ) -> tuple[
        WorkstationProfile | None, WorkflowPack | None, PackExecutionResult | None
    ]:
        now = self._clock() if self._clock is not None else None
        try:
            profile = verify_workstation_profile(
                self._signed_profile,
                self._profile_trusted_keys,
                min_revision=self._min_profile_revision,
                now=now,
            )
        except ProfileVerificationError as exc:
            return (
                None,
                None,
                PackExecutionResult(
                    status="blocked",
                    reason_code=f"profile_{exc.reason_code}",
                    detail=exc.detail,
                ),
            )
        try:
            pack = verify_workflow_pack(
                signed_pack,
                self._pack_trusted_keys,
                min_serial=min_pack_serial,
                now=now,
            )
        except WorkflowPackVerificationError as exc:
            return (
                profile,
                None,
                PackExecutionResult(
                    status="blocked",
                    reason_code=exc.reason_code,
                    detail=exc.detail,
                    pack_id=signed_pack.pack.pack_id,
                ),
            )
        return profile, pack, None

    def _check_action_allowed(
        self, profile: WorkstationProfile, operation_name: str
    ) -> str | None:
        profile_allowed = getattr(profile, "allowed_actions", None)
        if profile_allowed is not None and operation_name not in profile_allowed:
            return "operation_not_allowed_by_profile"
        if (
            self._allowed_actions is not None
            and operation_name not in self._allowed_actions
        ):
            return "operation_not_allowed"
        return None

    def execute_read(
        self,
        signed_pack: SignedWorkflowPack,
        operation_name: str,
        params: Mapping[str, Any] | None = None,
        *,
        min_pack_serial: int = 1,
    ) -> PackExecutionResult:
        """Execute a bounded read-only operation from a verified WorkflowPack."""
        profile, pack, err = self._verify_profile_and_pack(
            signed_pack, min_pack_serial=min_pack_serial
        )
        if err is not None or profile is None or pack is None:
            return err or PackExecutionResult(
                status="blocked", reason_code="verification_failed"
            )

        pack_sha = compute_pack_sha256(pack)
        denied_reason = self._check_action_allowed(profile, operation_name)
        if denied_reason is not None:
            return PackExecutionResult(
                status="blocked",
                reason_code=denied_reason,
                detail=f"operation {operation_name!r} is not allowlisted",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )

        operation = pack.get_operation(operation_name)
        if operation is None:
            return PackExecutionResult(
                status="blocked",
                reason_code="unknown_operation",
                detail=f"operation {operation_name!r} not found in pack {pack.pack_id!r}",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )
        if operation.action_kind != "read_only":
            return PackExecutionResult(
                status="blocked",
                reason_code="mutation_operation_requires_confirmed_write",
                detail=f"operation {operation_name!r} is mutating and cannot run via execute_read",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )

        resolved_params = dict(params or {})
        reads: dict[str, str] = {}
        executed: list[str] = []

        for step in operation.steps:
            target_path_override: str | None = None
            if step.kind == WorkflowStepKind.NAVIGATE:
                try:
                    target_path_override = (
                        _resolve_param_str(resolved_params, step.value_param)
                        if step.value_param is not None
                        else step.expected_literal
                    )
                except WrapBlockedError as exc:
                    return PackExecutionResult(
                        status="failed",
                        reason_code=str(getattr(exc, "code", "") or "missing_param"),
                        detail=str(exc),
                        operation_name=operation_name,
                        pack_id=pack.pack_id,
                        pack_sha256=pack_sha,
                        reads=reads,
                        steps_executed=tuple(executed),
                    )
            try:
                _enforce_guard_and_scope(
                    guard=self._guard,
                    driver=self._driver,
                    operation=operation,
                    action_kind="read_only",
                    target_path_override=target_path_override,
                )
                _run_non_mutating_step(
                    step=step,
                    params=resolved_params,
                    driver=self._driver,
                    reads=reads,
                )
            except WrapBlockedError as exc:
                code = str(getattr(exc, "code", "") or "step_blocked")
                status: ExecutionStatus = (
                    "paused"
                    if code in _PAUSE_GUARD_CODES
                    or code in {"origin_mismatch", "identity_mismatch"}
                    else "blocked"
                )
                return PackExecutionResult(
                    status=status,
                    reason_code=code,
                    detail=str(exc),
                    operation_name=operation_name,
                    pack_id=pack.pack_id,
                    pack_sha256=pack_sha,
                    reads=reads,
                    steps_executed=tuple(executed),
                )
            except (KeyError, LookupError, OSError, RuntimeError, ValueError) as exc:
                return PackExecutionResult(
                    status="failed",
                    reason_code=f"driver_error:{type(exc).__name__}",
                    detail=str(exc),
                    operation_name=operation_name,
                    pack_id=pack.pack_id,
                    pack_sha256=pack_sha,
                    reads=reads,
                    steps_executed=tuple(executed),
                )
            executed.append(step.step_id)

        return PackExecutionResult(
            status="completed",
            reason_code="ok",
            detail=f"read operation {operation_name!r} finished",
            operation_name=operation_name,
            pack_id=pack.pack_id,
            pack_sha256=pack_sha,
            reads=reads,
            steps_executed=tuple(executed),
        )

    def execute_confirmed_write(
        self,
        signed_pack: SignedWorkflowPack,
        operation_name: str,
        *,
        tenant_id: str,
        entity_id: str,
        request_id: str,
        params: Mapping[str, Any],
        approval_envelope: dict[str, Any] | None,
        approval_trusted_key: Ed25519PublicKey | None,
        device_grant_verified: bool,
        min_pack_serial: int = 1,
    ) -> PackExecutionResult:
        """Execute a confirmed mutating operation through CapabilityRuntime."""
        if device_grant_verified is not True:
            return PackExecutionResult(
                status="blocked",
                reason_code="device_grant_not_verified",
                detail="confirmed writes require both verified device grant and signed human approval",
                operation_name=operation_name,
                pack_id=signed_pack.pack.pack_id,
            )

        profile, pack, err = self._verify_profile_and_pack(
            signed_pack, min_pack_serial=min_pack_serial
        )
        if err is not None or profile is None or pack is None:
            return err or PackExecutionResult(
                status="blocked", reason_code="verification_failed"
            )

        pack_sha = compute_pack_sha256(pack)
        denied_reason = self._check_action_allowed(profile, operation_name)
        if denied_reason is not None:
            return PackExecutionResult(
                status="blocked",
                reason_code=denied_reason,
                detail=f"operation {operation_name!r} is not allowlisted",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )

        operation = pack.get_operation(operation_name)
        if operation is None:
            return PackExecutionResult(
                status="blocked",
                reason_code="unknown_operation",
                detail=f"operation {operation_name!r} not found in pack {pack.pack_id!r}",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )
        if (
            operation.action_kind != "mutation"
            or operation.first_mutation_step_index is None
        ):
            return PackExecutionResult(
                status="blocked",
                reason_code="operation_not_mutation",
                detail=f"operation {operation_name!r} is not a mutation operation",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )

        first_mut = operation.first_mutation_step_index
        pre_steps = operation.steps[:first_mut]
        remaining = operation.steps[first_mut:]
        first_readback_offset = next(
            (
                i
                for i, step in enumerate(remaining)
                if step.kind == WorkflowStepKind.READBACK_FIELD_EQUALS
            ),
            len(remaining),
        )
        mutating_steps = remaining[:first_readback_offset]
        readback_steps = remaining[first_readback_offset:]
        if not readback_steps:
            return PackExecutionResult(
                status="blocked",
                reason_code="missing_readback_step",
                detail="confirmed write operations must include at least one READBACK_FIELD_EQUALS step",
                operation_name=operation_name,
                pack_id=pack.pack_id,
                pack_sha256=pack_sha,
            )

        contract = build_workflow_contract(pack, operation)
        intent = build_workflow_intent(
            pack_id=pack.pack_id,
            pack_serial=pack.serial,
            operation_name=operation_name,
            request_id=request_id,
            params=params,
        )
        resolved_params = dict(params)
        reads: dict[str, str] = {}
        executed: list[str] = []

        def _precondition_check() -> None:
            for step in pre_steps:
                if step.kind in MUTATING_STEP_KINDS:
                    raise WrapBlockedError(
                        "Mutating step encountered in precondition phase.",
                        code="mutation_before_boundary",
                    )
                target_path_override = (
                    _resolve_param_str(resolved_params, step.value_param)
                    if step.kind == WorkflowStepKind.NAVIGATE
                    and step.value_param is not None
                    else (
                        step.expected_literal
                        if step.kind == WorkflowStepKind.NAVIGATE
                        else None
                    )
                )
                _enforce_guard_and_scope(
                    guard=self._guard,
                    driver=self._driver,
                    operation=operation,
                    action_kind="mutation",
                    target_path_override=target_path_override,
                )
                _run_non_mutating_step(
                    step=step,
                    params=resolved_params,
                    driver=self._driver,
                    reads=reads,
                )
                executed.append(step.step_id)

        def _independent_verifier(_outcome: ActuatorOutcome) -> bool:
            _enforce_guard_and_scope(
                guard=self._guard,
                driver=self._driver,
                operation=operation,
                action_kind="mutation",
            )
            self._driver.reopen_for_readback()
            for step in readback_steps:
                _enforce_guard_and_scope(
                    guard=self._guard,
                    driver=self._driver,
                    operation=operation,
                    action_kind="mutation",
                )
                if not _run_readback_step(
                    step=step,
                    params=resolved_params,
                    driver=self._driver,
                ):
                    return False
                executed.append(step.step_id)
            return True

        ctx = _WriteDispatchContext(
            operation=operation,
            params=resolved_params,
            driver=self._driver,
            guard=self._guard,
            steps_executed=executed,
            reads=reads,
            mutating_steps=mutating_steps,
        )
        self._actuator.set_context(ctx)
        try:
            receipt = self._runtime.execute(
                contract=contract,
                entity_id=entity_id,
                intent=intent,
                precondition_check=_precondition_check,
                independent_verifier=_independent_verifier,
                signed_approval=approval_envelope,
                trusted_approval_key=approval_trusted_key,
                preferred_actuator_id=_ACTUATOR_ID,
                tenant_id=tenant_id,
            )
        finally:
            self._actuator.set_context(None)

        mapped_status = _RECEIPT_STATUS_MAP.get(receipt.status, "failed")
        reason_code = receipt.detail or receipt.status
        if "human_takeover" in reason_code or reason_code in _PAUSE_GUARD_CODES:
            mapped_status = "paused"
            if "human_takeover" in reason_code:
                reason_code = "human_takeover_hold"

        return PackExecutionResult(
            status=mapped_status,
            reason_code=reason_code,
            detail=receipt.detail,
            operation_name=operation_name,
            pack_id=pack.pack_id,
            pack_sha256=pack_sha,
            reads=reads,
            receipt=receipt,
            steps_executed=tuple(executed),
        )


__all__ = [
    "ExecutionStatus",
    "InMemorySurfaceDriver",
    "PackExecutionResult",
    "PlaywrightSurfaceDriver",
    "SurfaceDriver",
    "WorkflowPackExecutor",
    "build_workflow_contract",
    "build_workflow_intent",
]
