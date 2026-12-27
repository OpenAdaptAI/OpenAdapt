"""OpenAdapt Verified Capability Runtime.

Separates *intelligence* (how an actuator achieves an intent) from *authority
and verification* (what actions are permitted, whether human approval is valid,
and how post-action state is independently verified).

Design principle: *"If a perfect Computer-Use Agent (CUA) ships tomorrow, every
primitive here GAINS value."*

Key components:
1. **Core Contract, Domain Pack & Policy Types** (``CapabilityRiskClass``,
   ``ProposedAction``, ``CapabilityContract``, ``DomainPack``, ``PolicyGate``):
   non-bypassable pre-action mediation using ``ActionRiskClassifier``,
   pluggable per-contract / per-pack risk policies, and a human-takeover abort
   switch.
2. **Interchangeable Actuators** (``Actuator`` protocol, ``SanctionedAPIActuator``,
   ``CompiledCacheActuator``, ``FrontierCUAActuator``): uniform execution
   interface across APIs, disposable compiled replay caches, and frontier CUAs.
3. **Adaptive Actuator Router** (``ActuatorRouter``): ranks actuators by
   verified success rate, cost, and latency, with automatic cache invalidation
   and fallback on drift plus opportunistic trajectory caching.
4. **Universal Domain-Separated Ed25519 Approval Envelope**
   (``APPROVAL_DOMAIN``, ``compute_intent_sha256``, ``sign_capability_approval``):
   cryptographically binds a principal's approval to the exact contract ID,
   contract version, entity ID, canonical SHA-256 digest of the entire intent
   payload, expiration, and single-use nonce.
5. **Deterministic Safety & Verification Kernel** (``CapabilityRuntime``):
   enforces persistent SQLite reconciliation locks, Ed25519 signed approvals
   with single-use consumption, precondition checks, ``WrapLedger``
   single-flight / non-replay verification, independent read-back verification,
   and Ed25519-signed ``CapabilityReceipt`` issuance.
"""

from __future__ import annotations

import base64
import enum
import hashlib
import json
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt.desktop_native_adapter import (
    ActionRiskAssessment,
    ActionRiskClass,
    ActionRiskClassifier,
)
from openadapt.wrap_sdk import (
    WrapBlockedError,
    WrapLedger,
    WrapOutcome,
    verify_wrap_receipt,
    wrap,
)

__all__ = [
    "APPROVAL_DOMAIN",
    "Actuator",
    "ActuatorDriftError",
    "ActuatorKind",
    "ActuatorMetrics",
    "ActuatorOutcome",
    "ActuatorRouter",
    "CAPABILITY_RECEIPT_DOMAIN",
    "CapabilityContract",
    "CapabilityReceipt",
    "CapabilityRiskClass",
    "CapabilityRuntime",
    "CompiledCacheActuator",
    "DomainPack",
    "FrontierCUAActuator",
    "PolicyGate",
    "ProposedAction",
    "SanctionedAPIActuator",
    "compute_intent_sha256",
    "sign_capability_approval",
    "verify_capability_receipt",
]

APPROVAL_DOMAIN = "openadapt.approval.v1|"
CAPABILITY_RECEIPT_DOMAIN = b"openadapt.capability_receipt/v1\n"

_DEFAULT_FORBIDDEN_ACTION_CLASSES: tuple[ActionRiskClass, ...] = (
    ActionRiskClass.NEVER_AUTO_ATTESTATION,
    ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
    ActionRiskClass.RISKY_CONFIRM,
)

_ACTUATOR_KIND_PRIORITY: dict[str, int] = {
    "sanctioned_api": 0,
    "compiled_cache": 1,
    "frontier_cua": 2,
}

_REQUIRED_APPROVAL_FIELDS: tuple[str, ...] = (
    "domain",
    "contract_id",
    "contract_version",
    "entity_id",
    "intent_sha256",
    "principal_id",
    "expires_at",
    "approval_nonce",
    "approval_signature_b64",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def compute_intent_sha256(intent: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of the canonical JSON encoding of ``intent``."""
    return hashlib.sha256(_canonical_json_bytes(intent)).hexdigest()


# ---------------------------------------------------------------------------
# 1. Core Contract, Domain Pack & Policy Types
# ---------------------------------------------------------------------------


class CapabilityRiskClass(str, enum.Enum):
    """Coarse risk classification for a governed capability contract."""

    READ_ONLY = "read_only"
    REVERSIBLE_DRAFT = "reversible_draft"
    HIGH_RISK_WRITE = "high_risk_write"
    FORBIDDEN_ATTESTATION = "forbidden_attestation"


@dataclass(frozen=True)
class ProposedAction:
    """Single concrete action proposed by an actuator before execution."""

    kind: Literal["click", "write_text", "api_call", "navigate"]
    target_label: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CapabilityContract:
    """Declarative safety and verification policy for a governed capability."""

    capability_id: str
    version: str
    risk_class: CapabilityRiskClass
    forbidden_action_classes: tuple[ActionRiskClass, ...] = (
        _DEFAULT_FORBIDDEN_ACTION_CLASSES
    )
    require_signed_approval: bool = True
    require_independent_verification: bool = True
    action_policy: Callable[[ProposedAction], ActionRiskAssessment] | None = None


@dataclass(frozen=True)
class DomainPack:
    """Pluggable vertical domain pack bundling capability contracts and risk policy."""

    pack_id: str
    version: str
    contracts: dict[str, CapabilityContract] = field(default_factory=dict)
    action_policy: Callable[[ProposedAction], ActionRiskAssessment] | None = None

    def get_contract(self, capability_id: str) -> CapabilityContract:
        """Resolve a contract from this pack, inheriting the pack's ``action_policy`` if unset."""
        contract = self.contracts[capability_id]
        if contract.action_policy is None and self.action_policy is not None:
            return CapabilityContract(
                capability_id=contract.capability_id,
                version=contract.version,
                risk_class=contract.risk_class,
                forbidden_action_classes=contract.forbidden_action_classes,
                require_signed_approval=contract.require_signed_approval,
                require_independent_verification=contract.require_independent_verification,
                action_policy=self.action_policy,
            )
        return contract


class PolicyGate:
    """Non-bypassable pre-action policy mediator.

    Every ``ProposedAction`` an actuator intends to execute MUST pass through
    ``check_action(...)`` before the underlying click, text write, navigation,
    or API mutation occurs.
    """

    def __init__(
        self,
        *,
        contract: CapabilityContract | None = None,
        abort_event: threading.Event | None = None,
    ) -> None:
        self._contract = contract
        self._abort_event = abort_event
        self._checked_actions: list[dict[str, Any]] = []

    @property
    def checked_actions(self) -> list[dict[str, Any]]:
        """Copy of the actions evaluated by this gate."""
        return list(self._checked_actions)

    def check_action(
        self,
        action: ProposedAction,
        *,
        contract: CapabilityContract | None = None,
        abort_event: threading.Event | None = None,
    ) -> ActionRiskAssessment:
        """Evaluate ``action`` against abort state, baseline classifier, and pack policy.

        Raises ``WrapBlockedError`` with:
        - ``code="human_takeover_abort"`` if ``abort_event`` is set.
        - ``code="policy_forbidden_action"`` if the contract itself is
          ``FORBIDDEN_ATTESTATION``, or if either the baseline
          ``ActionRiskClassifier`` or the contract's pluggable ``action_policy``
          classifies the action into ``contract.forbidden_action_classes`` (or
          denies auto-execution / fails closed).
        """
        active_abort = abort_event if abort_event is not None else self._abort_event
        if active_abort is not None and active_abort.is_set():
            raise WrapBlockedError(
                "Human takeover / abort switch active; refusing action.",
                code="human_takeover_abort",
            )

        active_contract = contract if contract is not None else self._contract
        if active_contract is None:
            raise ValueError("PolicyGate.check_action requires a CapabilityContract.")

        if active_contract.risk_class == CapabilityRiskClass.FORBIDDEN_ATTESTATION:
            raise WrapBlockedError(
                f"Capability {active_contract.capability_id!r} has risk_class=forbidden_attestation "
                "and may never be auto-executed.",
                code="policy_forbidden_action",
            )

        baseline_assessment = ActionRiskClassifier.classify(action.target_label)
        baseline_allowed = (
            baseline_assessment.risk_class
            not in active_contract.forbidden_action_classes
        )

        effective_assessment = baseline_assessment
        allowed = baseline_allowed

        if active_contract.action_policy is not None:
            try:
                pack_assessment = active_contract.action_policy(action)
            except (
                ActuatorDriftError,
                AttributeError,
                KeyError,
                LookupError,
                OSError,
                RuntimeError,
                TimeoutError,
                TypeError,
                ValueError,
            ) as exc:
                self._checked_actions.append(
                    {
                        "kind": action.kind,
                        "target_label": action.target_label,
                        "risk_class": ActionRiskClass.RISKY_CONFIRM.value,
                        "allowed": False,
                        "timestamp": _utc_now_iso(),
                    }
                )
                raise WrapBlockedError(
                    f"PolicyGate action_policy failed closed on {action.kind!r} {action.target_label!r}: {exc}",
                    code="policy_forbidden_action",
                ) from exc

            if not isinstance(pack_assessment, ActionRiskAssessment):
                self._checked_actions.append(
                    {
                        "kind": action.kind,
                        "target_label": action.target_label,
                        "risk_class": ActionRiskClass.RISKY_CONFIRM.value,
                        "allowed": False,
                        "timestamp": _utc_now_iso(),
                    }
                )
                raise WrapBlockedError(
                    f"PolicyGate action_policy returned invalid assessment for {action.target_label!r}; failing closed.",
                    code="policy_forbidden_action",
                )

            pack_allowed = (
                pack_assessment.risk_class
                not in active_contract.forbidden_action_classes
                and pack_assessment.allow_auto_click
            )
            allowed = baseline_allowed and pack_allowed
            effective_assessment = (
                pack_assessment
                if not pack_allowed
                else (baseline_assessment if not baseline_allowed else pack_assessment)
            )

        self._checked_actions.append(
            {
                "kind": action.kind,
                "target_label": action.target_label,
                "risk_class": effective_assessment.risk_class.value,
                "allowed": allowed,
                "timestamp": _utc_now_iso(),
            }
        )
        if not allowed:
            raise WrapBlockedError(
                f"PolicyGate blocked {action.kind!r} on {action.target_label!r} "
                f"(risk_class={effective_assessment.risk_class.value}): {effective_assessment.reason}",
                code="policy_forbidden_action",
            )
        return effective_assessment


# ---------------------------------------------------------------------------
# 2. Interchangeable Actuator Protocol & Reference Actuators
# ---------------------------------------------------------------------------


class ActuatorKind(str, enum.Enum):
    """Execution substrate class for an interchangeable actuator."""

    SANCTIONED_API = "sanctioned_api"
    COMPILED_CACHE = "compiled_cache"
    FRONTIER_CUA = "frontier_cua"


class ActuatorDriftError(RuntimeError):
    """Raised when a disposable compiled cache misses or detects UI/locator drift."""


@dataclass
class ActuatorOutcome:
    """Structured result returned by an actuator execution."""

    actuator_id: str
    kind: ActuatorKind
    output: dict[str, Any]
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    trace: list[dict[str, Any]] = field(default_factory=list)


@runtime_checkable
class Actuator(Protocol):
    """Interchangeable execution backend mediated by ``PolicyGate``."""

    actuator_id: str
    kind: ActuatorKind

    def supports(self, contract_id: str) -> bool: ...

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome: ...


class SanctionedAPIActuator:
    """Actuator wrapping a sanctioned first-party or standards-based API callable."""

    kind: ActuatorKind = ActuatorKind.SANCTIONED_API

    def __init__(
        self,
        actuator_id: str,
        api_fn: Callable[[dict[str, Any], PolicyGate], dict[str, Any]],
        *,
        supported_contracts: Collection[str] | None = None,
        cost_usd: float = 0.0,
    ) -> None:
        self.actuator_id = actuator_id
        self._api_fn = api_fn
        self._supported_contracts = (
            set(supported_contracts) if supported_contracts is not None else None
        )
        self._cost_usd = float(cost_usd)

    def supports(self, contract_id: str) -> bool:
        return (
            self._supported_contracts is None
            or contract_id in self._supported_contracts
        )

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome:
        t0 = time.perf_counter()
        output = self._api_fn(intent, policy_gate)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ActuatorOutcome(
            actuator_id=self.actuator_id,
            kind=self.kind,
            output=dict(output),
            cost_usd=self._cost_usd,
            latency_ms=latency_ms,
            trace=[],
        )


class CompiledCacheActuator:
    """Disposable compiled replay store that can be populated and invalidated on drift."""

    kind: ActuatorKind = ActuatorKind.COMPILED_CACHE

    def __init__(
        self,
        actuator_id: str = "compiled-cache",
        *,
        cache_store: dict[str, Callable[[dict[str, Any], PolicyGate], dict[str, Any]]]
        | None = None,
        key_fn: Callable[[CapabilityContract, dict[str, Any]], str] | None = None,
        supported_contracts: Collection[str] | None = None,
    ) -> None:
        self.actuator_id = actuator_id
        self._store: dict[
            str, Callable[[dict[str, Any], PolicyGate], dict[str, Any]]
        ] = dict(cache_store) if cache_store is not None else {}
        self._key_fn = key_fn or (
            lambda contract, _intent: f"{contract.capability_id}:{contract.version}"
        )
        self._supported_contracts = (
            set(supported_contracts) if supported_contracts is not None else None
        )

    def cache_key(self, contract: CapabilityContract, intent: dict[str, Any]) -> str:
        """Resolve the cache key for ``(contract, intent)``."""
        return self._key_fn(contract, intent)

    def cache_trajectory(
        self,
        key: str,
        fn: Callable[[dict[str, Any], PolicyGate], dict[str, Any]],
    ) -> None:
        """Opportunistically store a disposable replay callable under ``key``."""
        self._store[key] = fn

    def invalidate(self, key: str) -> bool:
        """Remove a drifted or stale compiled replay entry."""
        return self._store.pop(key, None) is not None

    def has_entry(self, key: str) -> bool:
        return key in self._store

    def cached_keys(self) -> list[str]:
        return list(self._store.keys())

    def supports(self, contract_id: str) -> bool:
        if (
            self._supported_contracts is not None
            and contract_id not in self._supported_contracts
        ):
            return False
        return any(
            k == contract_id or k.startswith(f"{contract_id}:") for k in self._store
        )

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome:
        key = self.cache_key(contract, intent)
        fn = self._store.get(key)
        if fn is None:
            fn = self._store.get(contract.capability_id)
        if fn is None:
            raise ActuatorDriftError(f"No compiled replay cached for {key!r}")
        t0 = time.perf_counter()
        output = fn(intent, policy_gate)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ActuatorOutcome(
            actuator_id=self.actuator_id,
            kind=self.kind,
            output=dict(output),
            cost_usd=0.0,
            latency_ms=latency_ms,
            trace=[],
        )


class FrontierCUAActuator:
    """Actuator wrapping a frontier Computer-Use Agent (CUA) callable.

    The wrapped ``cua_fn(intent, policy_gate)`` returns ``(output, trace, cost_usd)``
    and MUST mediate every proposed UI/API action through ``policy_gate.check_action(...)``
    before execution.
    """

    kind: ActuatorKind = ActuatorKind.FRONTIER_CUA

    def __init__(
        self,
        actuator_id: str,
        cua_fn: Callable[
            [dict[str, Any], PolicyGate],
            tuple[dict[str, Any], list[dict[str, Any]], float],
        ],
        *,
        supported_contracts: Collection[str] | None = None,
    ) -> None:
        self.actuator_id = actuator_id
        self._cua_fn = cua_fn
        self._supported_contracts = (
            set(supported_contracts) if supported_contracts is not None else None
        )

    def supports(self, contract_id: str) -> bool:
        return (
            self._supported_contracts is None
            or contract_id in self._supported_contracts
        )

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome:
        t0 = time.perf_counter()
        output, trace, cost_usd = self._cua_fn(intent, policy_gate)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ActuatorOutcome(
            actuator_id=self.actuator_id,
            kind=self.kind,
            output=dict(output),
            cost_usd=float(cost_usd),
            latency_ms=latency_ms,
            trace=list(trace),
        )


# ---------------------------------------------------------------------------
# 3. Adaptive Actuator Router
# ---------------------------------------------------------------------------


@dataclass
class ActuatorMetrics:
    """Observed runtime telemetry for a single registered actuator."""

    attempts: int = 0
    verified_successes: int = 0
    failures: int = 0
    total_cost_usd: float = 0.0
    total_latency_ms: float = 0.0

    @property
    def verified_success_rate(self) -> float:
        if self.attempts == 0:
            return 1.0
        return self.verified_successes / self.attempts

    @property
    def avg_cost_usd(self) -> float:
        if self.attempts == 0:
            return 0.0
        return self.total_cost_usd / self.attempts

    @property
    def avg_latency_ms(self) -> float:
        if self.attempts == 0:
            return 0.0
        return self.total_latency_ms / self.attempts

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "verified_successes": self.verified_successes,
            "failures": self.failures,
            "verified_success_rate": round(self.verified_success_rate, 4),
            "total_cost_usd": round(self.total_cost_usd, 6),
            "avg_cost_usd": round(self.avg_cost_usd, 6),
            "total_latency_ms": round(self.total_latency_ms, 2),
            "avg_latency_ms": round(self.avg_latency_ms, 2),
        }


def _default_compile_trace(
    contract: CapabilityContract,
    _intent: dict[str, Any],
    outcome: ActuatorOutcome,
) -> Callable[[dict[str, Any], PolicyGate], dict[str, Any]] | None:
    """Compile a policy-checked replay function when trace steps carry executable hooks."""
    executable_steps = [
        step for step in outcome.trace if callable(step.get("replay_fn"))
    ]
    if not executable_steps:
        return None

    def _replay(intent: dict[str, Any], policy_gate: PolicyGate) -> dict[str, Any]:
        last_result: dict[str, Any] = {}
        for step in executable_steps:
            action = step.get("action")
            if isinstance(action, ProposedAction):
                policy_gate.check_action(action, contract=contract)
            elif isinstance(action, dict):
                policy_gate.check_action(
                    ProposedAction(
                        kind=action.get("kind", "click"),
                        target_label=str(action.get("target_label", "")),
                        payload=dict(action.get("payload") or {}),
                    ),
                    contract=contract,
                )
            res = step["replay_fn"](intent, policy_gate)
            if isinstance(res, dict):
                last_result = res
        return last_result

    return _replay


class ActuatorRouter:
    """Adaptive router ranking actuators by verified reliability, cost, and latency."""

    def __init__(
        self,
        actuators: Collection[Actuator] | None = None,
        *,
        trajectory_compiler: Callable[
            [CapabilityContract, dict[str, Any], ActuatorOutcome],
            Callable[[dict[str, Any], PolicyGate], dict[str, Any]] | None,
        ]
        | None = None,
    ) -> None:
        self._actuators: dict[str, Actuator] = {}
        self._metrics: dict[str, ActuatorMetrics] = {}
        self._trajectory_compiler = trajectory_compiler or _default_compile_trace
        for actuator in actuators or ():
            self.register(actuator)

    def register(self, actuator: Actuator) -> None:
        """Register (or replace) an actuator and preserve/initialize its metrics."""
        self._actuators[actuator.actuator_id] = actuator
        self._metrics.setdefault(actuator.actuator_id, ActuatorMetrics())

    def get(self, actuator_id: str) -> Actuator | None:
        return self._actuators.get(actuator_id)

    def get_metrics(self, actuator_id: str) -> ActuatorMetrics:
        return self._metrics.setdefault(actuator_id, ActuatorMetrics())

    def all_metrics(self) -> dict[str, dict[str, Any]]:
        return {aid: m.to_dict() for aid, m in self._metrics.items()}

    def record_attempt(
        self,
        actuator_id: str,
        *,
        verified_success: bool,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        m = self._metrics.setdefault(actuator_id, ActuatorMetrics())
        m.attempts += 1
        if verified_success:
            m.verified_successes += 1
        else:
            m.failures += 1
        m.total_cost_usd += float(cost_usd)
        m.total_latency_ms += float(latency_ms)

    def select_order(
        self,
        contract_id: str,
        *,
        preferred_actuator_id: str | None = None,
    ) -> list[Actuator]:
        """Rank supporting actuators by ``(verified_success_rate desc, cost asc, latency asc)``.

        Untried actuators tie on telemetry and fall back to the default substrate
        preference order: ``SANCTIONED_API`` -> ``COMPILED_CACHE`` -> ``FRONTIER_CUA``.
        """
        candidates = [a for a in self._actuators.values() if a.supports(contract_id)]

        def _sort_key(actuator: Actuator) -> tuple[int, float, float, float, int, str]:
            m = self._metrics.setdefault(actuator.actuator_id, ActuatorMetrics())
            pref_rank = (
                0
                if (
                    preferred_actuator_id
                    and actuator.actuator_id == preferred_actuator_id
                )
                else 1
            )
            kind_rank = _ACTUATOR_KIND_PRIORITY.get(actuator.kind.value, 99)
            return (
                pref_rank,
                -m.verified_success_rate,
                m.avg_cost_usd,
                m.avg_latency_ms,
                kind_rank,
                actuator.actuator_id,
            )

        return sorted(candidates, key=_sort_key)

    def maybe_cache_verified_outcome(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        outcome: ActuatorOutcome,
    ) -> bool:
        """Opportunistically populate registered ``CompiledCacheActuator`` instances."""
        compiled_fn = self._trajectory_compiler(contract, intent, outcome)
        if compiled_fn is None:
            return False
        cached_any = False
        for actuator in self._actuators.values():
            if isinstance(actuator, CompiledCacheActuator):
                key = actuator.cache_key(contract, intent)
                actuator.cache_trajectory(key, compiled_fn)
                # Reset stale drift-failure telemetry so the freshly compiled
                # $0 replay entry is eligible ahead of frontier CUA on the next run.
                self._metrics[actuator.actuator_id] = ActuatorMetrics()
                cached_any = True
        return cached_any


# ---------------------------------------------------------------------------
# 4. Universal Domain-Separated Signed Approval & Capability Receipt Helpers
# ---------------------------------------------------------------------------


def sign_capability_approval(
    *,
    signing_key: Ed25519PrivateKey,
    contract: CapabilityContract,
    entity_id: str,
    intent: dict[str, Any],
    principal_id: str,
    ttl_seconds: float = 900.0,
    approval_nonce: str | None = None,
) -> dict[str, Any]:
    """Create a universal domain-separated Ed25519 capability approval envelope.

    The signature binds ``APPROVAL_DOMAIN`` plus the canonical JSON encoding of
    the full envelope — including ``contract_id``, ``contract_version``,
    ``entity_id``, ``intent_sha256`` (SHA-256 of canonical JSON of the entire
    ``intent`` dict), ``principal_id``, ``approved_at``, ``expires_at``, and a
    unique ``approval_nonce``.
    """
    if not principal_id or not principal_id.strip():
        raise ValueError("principal_id must be a non-empty string.")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive.")

    approved_at = time.time()
    expires_at = approved_at + float(ttl_seconds)
    nonce = approval_nonce if approval_nonce is not None else secrets.token_hex(16)

    envelope = {
        "domain": APPROVAL_DOMAIN,
        "contract_id": contract.capability_id,
        "contract_version": contract.version,
        "entity_id": entity_id,
        "intent_sha256": compute_intent_sha256(intent),
        "principal_id": principal_id.strip(),
        "approved_at": approved_at,
        "expires_at": expires_at,
        "approval_nonce": nonce,
    }
    signing_input = APPROVAL_DOMAIN.encode("utf-8") + _canonical_json_bytes(envelope)
    sig_b64 = base64.b64encode(signing_key.sign(signing_input)).decode("ascii")
    return {**envelope, "approval_signature_b64": sig_b64}


def _verify_signed_approval(
    signed_approval: dict[str, Any] | None,
    *,
    trusted_approval_key: Ed25519PublicKey | None,
    contract: CapabilityContract,
    entity_id: str,
    intent: dict[str, Any],
    now_ts: float | None = None,
) -> None:
    """Verify a universal Ed25519 approval envelope, failing closed on any defect."""
    if not isinstance(signed_approval, dict):
        raise WrapBlockedError(
            "Signed approval is required for this capability.", code="unsigned_approval"
        )
    if trusted_approval_key is None:
        raise WrapBlockedError(
            "trusted_approval_key is required to verify signed approval.",
            code="missing_approval_key",
        )

    missing = [
        k
        for k in _REQUIRED_APPROVAL_FIELDS
        if k not in signed_approval or signed_approval[k] in (None, "")
    ]
    if missing:
        raise WrapBlockedError(
            f"Approval envelope missing required fields: {', '.join(missing)}.",
            code="invalid_approval_payload",
        )

    domain = str(signed_approval["domain"])
    if domain != APPROVAL_DOMAIN:
        raise WrapBlockedError(
            f"Unsupported approval domain: expected {APPROVAL_DOMAIN!r}, got {domain!r}.",
            code="invalid_approval_domain",
        )

    if str(signed_approval["contract_id"]) != contract.capability_id:
        raise WrapBlockedError(
            f"Approval capability mismatch: expected {contract.capability_id!r}, "
            f"got {signed_approval['contract_id']!r}.",
            code="approval_capability_mismatch",
        )

    if str(signed_approval["contract_version"]) != contract.version:
        raise WrapBlockedError(
            f"Approval contract version mismatch: expected {contract.version!r}, "
            f"got {signed_approval['contract_version']!r}.",
            code="approval_version_mismatch",
        )

    if str(signed_approval["entity_id"]) != entity_id:
        raise WrapBlockedError(
            f"Approval entity mismatch: expected {entity_id!r}, got {signed_approval['entity_id']!r}.",
            code="approval_entity_mismatch",
        )

    if not str(signed_approval["principal_id"]).strip():
        raise WrapBlockedError(
            "Approval principal_id must be non-empty.", code="invalid_approval_payload"
        )

    if not str(signed_approval["approval_nonce"]).strip():
        raise WrapBlockedError(
            "Approval approval_nonce must be non-empty.",
            code="invalid_approval_payload",
        )

    try:
        expires_at = float(signed_approval["expires_at"])
    except (TypeError, ValueError) as exc:
        raise WrapBlockedError(
            f"Invalid expires_at timestamp: {exc}", code="expired_approval"
        ) from exc

    now = time.time() if now_ts is None else now_ts
    if expires_at <= now:
        raise WrapBlockedError(
            "Signed capability approval has expired.", code="expired_approval"
        )

    sig_b64 = str(signed_approval["approval_signature_b64"])
    body = {k: v for k, v in signed_approval.items() if k != "approval_signature_b64"}
    signing_input = APPROVAL_DOMAIN.encode("utf-8") + _canonical_json_bytes(body)
    try:
        trusted_approval_key.verify(
            base64.b64decode(sig_b64, validate=True), signing_input
        )
    except Exception as exc:
        raise WrapBlockedError(
            f"Invalid Ed25519 approval signature: {exc}",
            code="invalid_approval_signature",
        ) from exc

    expected_intent_sha256 = compute_intent_sha256(intent)
    approved_intent_sha256 = str(signed_approval["intent_sha256"])
    if approved_intent_sha256 != expected_intent_sha256:
        raise WrapBlockedError(
            f"Intent digest mismatch: approval bound to {approved_intent_sha256!r}, "
            f"but runtime received {expected_intent_sha256!r}.",
            code="approval_intent_digest_mismatch",
        )


@dataclass(frozen=True)
class CapabilityReceipt:
    """Cryptographically signed audit receipt returned by ``CapabilityRuntime.execute``."""

    status: str
    contract_id: str
    contract_version: str
    entity_id: str
    actuator_id: str
    actuator_kind: str
    cost_usd: float
    latency_ms: float
    ed25519_verified: bool
    receipt_sha256: str
    receipt_signature_b64: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _receipt_signing_body(data: dict[str, Any]) -> bytes:
    body = {
        k: v
        for k, v in data.items()
        if k not in {"receipt_sha256", "receipt_signature_b64"}
    }
    return _canonical_json_bytes(body)


def verify_capability_receipt(
    receipt: CapabilityReceipt | dict[str, Any],
    *,
    trusted_public_key: Ed25519PublicKey,
) -> bool:
    """Verify SHA-256 digest and Ed25519 signature of a ``CapabilityReceipt``."""
    data = (
        receipt.to_dict() if isinstance(receipt, CapabilityReceipt) else dict(receipt)
    )
    sig_b64 = str(data.get("receipt_signature_b64") or "")
    expected_sha = str(data.get("receipt_sha256") or "")
    if not sig_b64 or not expected_sha:
        return False
    canonical = _receipt_signing_body(data)
    if hashlib.sha256(canonical).hexdigest() != expected_sha:
        return False
    try:
        trusted_public_key.verify(
            base64.b64decode(sig_b64), CAPABILITY_RECEIPT_DOMAIN + canonical
        )
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# 5. CapabilityRuntime (Deterministic Safety & Verification Kernel)
# ---------------------------------------------------------------------------


def _is_cache_drift_error(exc: Exception) -> bool:
    """Return True ONLY on explicit pre-write ActuatorDriftError (never on TimeoutError/KeyError after a possible write)."""
    return isinstance(exc, ActuatorDriftError)


class CapabilityRuntime:
    """Deterministic safety, routing, reconciliation, and verification kernel."""

    def __init__(
        self,
        *,
        ledger_path: Path | str | None = None,
        signing_key: Ed25519PrivateKey | None = None,
        router: ActuatorRouter | None = None,
        abort_event: threading.Event | None = None,
    ) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory() if ledger_path is None else None
        if ledger_path is None:
            ledger_dir = Path(self._tmp_dir.name)  # type: ignore[union-attr]
            resolved_ledger = ledger_dir / "capability_ledger.jsonl"
        else:
            resolved_ledger = Path(ledger_path)
            ledger_dir = resolved_ledger.parent
            ledger_dir.mkdir(parents=True, exist_ok=True)

        self.ledger = WrapLedger(resolved_ledger)
        self._lock_db_path = ledger_dir / "capability_locks.sqlite3"
        self._init_reconciliation_lock_db()
        self.signing_key = signing_key or Ed25519PrivateKey.generate()
        self.router = router or ActuatorRouter()
        self.abort_event = abort_event or threading.Event()
        self._entity_locks_guard = threading.Lock()
        self._entity_locks: dict[str, threading.Lock] = {}

    def _entity_lock(self, entity_id: str) -> threading.Lock:
        with self._entity_locks_guard:
            lk = self._entity_locks.get(entity_id)
            if lk is None:
                lk = threading.Lock()
                self._entity_locks[entity_id] = lk
            return lk

    def close(self) -> None:
        """Clean up temporary storage when initialized with ``ledger_path=None``."""
        if self._tmp_dir is not None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None

    def _init_reconciliation_lock_db(self) -> None:
        with sqlite3.connect(self._lock_db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS capability_reconciliation_locks (
                    entity_id TEXT PRIMARY KEY,
                    contract_id TEXT NOT NULL,
                    locked_at TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reconciliation_lock_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    cleared_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_approvals (
                    approval_sha256 TEXT PRIMARY KEY,
                    entity_id TEXT NOT NULL,
                    consumed_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _consume_approval_once(self, sig_b64: str, entity_id: str) -> None:
        digest = hashlib.sha256(sig_b64.encode("utf-8")).hexdigest()
        with sqlite3.connect(self._lock_db_path) as conn:
            try:
                conn.execute(
                    "INSERT INTO consumed_approvals (approval_sha256, entity_id, consumed_at) VALUES (?, ?, ?)",
                    (digest, entity_id, _utc_now_iso()),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise WrapBlockedError(
                    "Principal approval has already been consumed; approvals are single-use.",
                    code="approval_already_consumed",
                ) from exc

    def get_reconciliation_lock(self, entity_id: str) -> dict[str, str] | None:
        """Return active reconciliation lock metadata for ``entity_id``, if any."""
        with sqlite3.connect(self._lock_db_path) as conn:
            row = conn.execute(
                "SELECT entity_id, contract_id, locked_at, reason "
                "FROM capability_reconciliation_locks WHERE entity_id = ?",
                (entity_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "entity_id": row[0],
            "contract_id": row[1],
            "locked_at": row[2],
            "reason": row[3],
        }

    def _set_reconciliation_lock(
        self, entity_id: str, contract_id: str, reason: str
    ) -> None:
        with sqlite3.connect(self._lock_db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO capability_reconciliation_locks
                (entity_id, contract_id, locked_at, reason)
                VALUES (?, ?, ?, ?)
                """,
                (entity_id, contract_id, _utc_now_iso(), reason),
            )
            conn.commit()

    def clear_reconciliation_lock(
        self,
        entity_id: str,
        *,
        principal_id: str,
        reason: str,
    ) -> bool:
        """Explicitly clear a persistent reconciliation lock and record an audit row."""
        if not principal_id.strip() or not reason.strip():
            raise ValueError(
                "principal_id and reason are required to clear a reconciliation lock."
            )
        with sqlite3.connect(self._lock_db_path) as conn:
            cur = conn.execute(
                "DELETE FROM capability_reconciliation_locks WHERE entity_id = ?",
                (entity_id,),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "INSERT INTO reconciliation_lock_audit "
                    "(entity_id, principal_id, reason, cleared_at) VALUES (?, ?, ?, ?)",
                    (entity_id, principal_id.strip(), reason.strip(), _utc_now_iso()),
                )
            conn.commit()
            return cur.rowcount > 0

    def get_lock_audit_log(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        """Return reconciliation lock clearance audit entries."""
        with sqlite3.connect(self._lock_db_path) as conn:
            if entity_id is not None:
                rows = conn.execute(
                    "SELECT id, entity_id, principal_id, reason, cleared_at "
                    "FROM reconciliation_lock_audit WHERE entity_id = ? ORDER BY id ASC",
                    (entity_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, entity_id, principal_id, reason, cleared_at "
                    "FROM reconciliation_lock_audit ORDER BY id ASC"
                ).fetchall()
        return [
            {
                "id": r[0],
                "entity_id": r[1],
                "principal_id": r[2],
                "reason": r[3],
                "cleared_at": r[4],
            }
            for r in rows
        ]

    def _build_signed_receipt(
        self,
        *,
        status: str,
        contract: CapabilityContract,
        entity_id: str,
        actuator_id: str,
        actuator_kind: str,
        cost_usd: float,
        latency_ms: float,
        ed25519_verified: bool,
        detail: str,
    ) -> CapabilityReceipt:
        unsigned = {
            "status": status,
            "contract_id": contract.capability_id,
            "contract_version": contract.version,
            "entity_id": entity_id,
            "actuator_id": actuator_id,
            "actuator_kind": actuator_kind,
            "cost_usd": round(float(cost_usd), 6),
            "latency_ms": round(float(latency_ms), 2),
            "ed25519_verified": bool(ed25519_verified),
            "detail": detail,
        }
        canonical = _receipt_signing_body(unsigned)
        receipt_sha256 = hashlib.sha256(canonical).hexdigest()
        sig = self.signing_key.sign(CAPABILITY_RECEIPT_DOMAIN + canonical)
        receipt_signature_b64 = base64.b64encode(sig).decode("ascii")
        return CapabilityReceipt(
            status=status,
            contract_id=contract.capability_id,
            contract_version=contract.version,
            entity_id=entity_id,
            actuator_id=actuator_id,
            actuator_kind=actuator_kind,
            cost_usd=unsigned["cost_usd"],
            latency_ms=unsigned["latency_ms"],
            ed25519_verified=bool(ed25519_verified),
            receipt_sha256=receipt_sha256,
            receipt_signature_b64=receipt_signature_b64,
            detail=detail,
        )

    def execute(
        self,
        *,
        contract: CapabilityContract,
        entity_id: str,
        intent: dict[str, Any],
        precondition_check: Callable[[], None],
        independent_verifier: Callable[[ActuatorOutcome], bool],
        signed_approval: dict[str, Any] | None = None,
        trusted_approval_key: Ed25519PublicKey | None = None,
        preferred_actuator_id: str | None = None,
    ) -> CapabilityReceipt:
        """Execute a governed capability with deterministic safety and verification."""
        t0 = time.perf_counter()

        with self._entity_lock(entity_id):
            return self._execute_locked(
                contract=contract,
                entity_id=entity_id,
                intent=intent,
                precondition_check=precondition_check,
                independent_verifier=independent_verifier,
                signed_approval=signed_approval,
                trusted_approval_key=trusted_approval_key,
                preferred_actuator_id=preferred_actuator_id,
                t0=t0,
            )

    def _execute_locked(
        self,
        *,
        contract: CapabilityContract,
        entity_id: str,
        intent: dict[str, Any],
        precondition_check: Callable[[], None],
        independent_verifier: Callable[[ActuatorOutcome], bool],
        signed_approval: dict[str, Any] | None,
        trusted_approval_key: Ed25519PublicKey | None,
        preferred_actuator_id: str | None,
        t0: float,
    ) -> CapabilityReceipt:
        def _elapsed_ms() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 2)

        # 1. Persistent reconciliation lock check (blocks retries even if payload mutated)
        active_lock = self.get_reconciliation_lock(entity_id)
        if active_lock is not None:
            return self._build_signed_receipt(
                status="needs_reconciliation",
                contract=contract,
                entity_id=entity_id,
                actuator_id="none",
                actuator_kind="none",
                cost_usd=0.0,
                latency_ms=_elapsed_ms(),
                ed25519_verified=True,
                detail=(
                    f"Persistent reconciliation lock active since {active_lock['locked_at']}: "
                    f"{active_lock['reason']}"
                ),
            )

        # Fail closed on human takeover / abort switch or forbidden contract before approval/actuation
        if self.abort_event.is_set():
            return self._build_signed_receipt(
                status="blocked_policy",
                contract=contract,
                entity_id=entity_id,
                actuator_id="none",
                actuator_kind="none",
                cost_usd=0.0,
                latency_ms=_elapsed_ms(),
                ed25519_verified=True,
                detail="human_takeover_abort: Human takeover / abort switch active.",
            )
        if contract.risk_class == CapabilityRiskClass.FORBIDDEN_ATTESTATION:
            return self._build_signed_receipt(
                status="blocked_policy",
                contract=contract,
                entity_id=entity_id,
                actuator_id="none",
                actuator_kind="none",
                cost_usd=0.0,
                latency_ms=_elapsed_ms(),
                ed25519_verified=True,
                detail=f"policy_forbidden_action: Contract {contract.capability_id!r} is forbidden_attestation.",
            )

        # 2. Universal Ed25519 approval verification + full intent digest binding + single-use consumption
        if contract.require_signed_approval:
            try:
                _verify_signed_approval(
                    signed_approval,
                    trusted_approval_key=trusted_approval_key,
                    contract=contract,
                    entity_id=entity_id,
                    intent=intent,
                )
                assert signed_approval is not None
                sig_b64 = str(signed_approval["approval_signature_b64"])
                self._consume_approval_once(sig_b64, entity_id)
            except WrapBlockedError as exc:
                return self._build_signed_receipt(
                    status="blocked_policy",
                    contract=contract,
                    entity_id=entity_id,
                    actuator_id="none",
                    actuator_kind="none",
                    cost_usd=0.0,
                    latency_ms=_elapsed_ms(),
                    ed25519_verified=True,
                    detail=f"{getattr(exc, 'code', 'approval_blocked')}: {exc}",
                )

        # 3. Precondition check BEFORE actuation (identity, unlocked status, compare-before-write)
        try:
            precondition_check()
        except (
            WrapBlockedError,
            AssertionError,
            KeyError,
            LookupError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            code = getattr(exc, "code", "precondition_failed")
            return self._build_signed_receipt(
                status="blocked_precondition",
                contract=contract,
                entity_id=entity_id,
                actuator_id="none",
                actuator_kind="none",
                cost_usd=0.0,
                latency_ms=_elapsed_ms(),
                ed25519_verified=True,
                detail=f"{code}: {exc}",
            )

        # 4. Select supporting actuators in adaptive order
        candidates = self.router.select_order(
            contract.capability_id,
            preferred_actuator_id=preferred_actuator_id,
        )
        if not candidates:
            return self._build_signed_receipt(
                status="blocked_precondition",
                contract=contract,
                entity_id=entity_id,
                actuator_id="none",
                actuator_kind="none",
                cost_usd=0.0,
                latency_ms=_elapsed_ms(),
                ed25519_verified=True,
                detail=f"No registered actuator supports capability {contract.capability_id!r}.",
            )

        intent_sha256 = hashlib.sha256(
            _canonical_json_bytes(
                {
                    "contract_id": contract.capability_id,
                    "contract_version": contract.version,
                    "entity_id": entity_id,
                    "intent": intent,
                }
            )
        ).hexdigest()[:16]

        last_drift_error: str = ""
        for idx, actuator in enumerate(candidates):
            policy_gate = PolicyGate(contract=contract, abort_event=self.abort_event)
            attempt_t0 = time.perf_counter()

            # For disposable compiled caches, handle drift/locator failures cleanly before WrapLedger lock
            if actuator.kind == ActuatorKind.COMPILED_CACHE and isinstance(
                actuator, CompiledCacheActuator
            ):
                cache_key = actuator.cache_key(contract, intent)
                if not actuator.has_entry(cache_key) and not actuator.has_entry(
                    contract.capability_id
                ):
                    continue

            outcome_holder: list[ActuatorOutcome] = []

            def _invoke_actuator(
                *,
                entity_id: str,
                contract_id: str,
                intent_sha256: str,
            ) -> dict[str, Any]:
                outcome = actuator.execute(contract, intent, policy_gate=policy_gate)
                outcome_holder.append(outcome)
                return {
                    "entity_id": entity_id,
                    "contract_id": contract_id,
                    "intent_sha256": intent_sha256,
                    "actuator_id": outcome.actuator_id,
                    "output": outcome.output,
                }

            def _verify_outcome(
                _out: dict[str, Any], *args: Any, **kwargs: Any
            ) -> bool:
                if not contract.require_independent_verification:
                    return True
                if not outcome_holder:
                    return False
                return bool(independent_verifier(outcome_holder[-1]))

            wrapped = wrap(
                _invoke_actuator,
                name=f"capability:{contract.capability_id}:{actuator.actuator_id}",
                pinned={
                    "entity_id": entity_id,
                    "contract_id": contract.capability_id,
                    "intent_sha256": intent_sha256,
                },
                identity_keys=("entity_id", "contract_id", "intent_sha256"),
                check=_verify_outcome,
                checked_how="separate_session"
                if contract.require_independent_verification
                else "unchecked",
                ledger=self.ledger,
                idempotent=False,
                block_uncertain_retries=True,
                return_receipt=True,
                on_block="raise",
                signing_key=self.signing_key,
                agent_id=f"openadapt-capability-runtime:{actuator.actuator_id}",
            )

            try:
                res = wrapped(
                    entity_id=entity_id,
                    contract_id=contract.capability_id,
                    intent_sha256=intent_sha256,
                )
            except WrapBlockedError as exc:
                attempt_ms = round((time.perf_counter() - attempt_t0) * 1000.0, 2)
                err_code = str(getattr(exc, "code", "") or "")
                self.router.record_attempt(
                    actuator.actuator_id,
                    verified_success=False,
                    cost_usd=0.0,
                    latency_ms=attempt_ms,
                )
                if err_code in {"policy_forbidden_action", "human_takeover_abort"}:
                    return self._build_signed_receipt(
                        status="blocked_policy",
                        contract=contract,
                        entity_id=entity_id,
                        actuator_id=actuator.actuator_id,
                        actuator_kind=actuator.kind.value,
                        cost_usd=0.0,
                        latency_ms=_elapsed_ms(),
                        ed25519_verified=True,
                        detail=f"{err_code}: {exc}",
                    )
                if (
                    err_code == "precondition_failed"
                    or "precondition" in err_code.lower()
                ):
                    return self._build_signed_receipt(
                        status="blocked_precondition",
                        contract=contract,
                        entity_id=entity_id,
                        actuator_id=actuator.actuator_id,
                        actuator_kind=actuator.kind.value,
                        cost_usd=0.0,
                        latency_ms=_elapsed_ms(),
                        ed25519_verified=True,
                        detail=f"{err_code}: {exc}",
                    )
                # Uncertain retry / ledger conflict -> persistent reconciliation lock
                self._set_reconciliation_lock(
                    entity_id, contract.capability_id, f"{err_code}: {exc}"
                )
                return self._build_signed_receipt(
                    status="needs_reconciliation",
                    contract=contract,
                    entity_id=entity_id,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
                    cost_usd=0.0,
                    latency_ms=_elapsed_ms(),
                    ed25519_verified=True,
                    detail=f"{err_code}: {exc}",
                )
            except (
                ActuatorDriftError,
                AttributeError,
                KeyError,
                LookupError,
                OSError,
                RuntimeError,
                TimeoutError,
                TypeError,
                ValueError,
            ) as exc:
                attempt_ms = round((time.perf_counter() - attempt_t0) * 1000.0, 2)
                self.router.record_attempt(
                    actuator.actuator_id,
                    verified_success=False,
                    cost_usd=0.0,
                    latency_ms=attempt_ms,
                )
                # Automatic fallback: invalidate disposable COMPILED_CACHE on drift/locator error
                if (
                    actuator.kind == ActuatorKind.COMPILED_CACHE
                    and _is_cache_drift_error(exc)
                    and idx + 1 < len(candidates)
                ):
                    if isinstance(actuator, CompiledCacheActuator):
                        actuator.invalidate(actuator.cache_key(contract, intent))
                        actuator.invalidate(contract.capability_id)
                    last_drift_error = (
                        f"Compiled cache drift ({exc}); fell back to next actuator."
                    )
                    continue

                # Unexpected actuation failure -> set persistent reconciliation lock
                self._set_reconciliation_lock(
                    entity_id,
                    contract.capability_id,
                    f"Actuation exception on {actuator.actuator_id}: {exc}",
                )
                return self._build_signed_receipt(
                    status="needs_reconciliation",
                    contract=contract,
                    entity_id=entity_id,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
                    cost_usd=0.0,
                    latency_ms=_elapsed_ms(),
                    ed25519_verified=True,
                    detail=f"Actuation error — persistently locked until reconciled: {exc}",
                )

            # 5. Independent verification & WrapReceipt signature check
            outcome = outcome_holder[-1]
            sig_ok = bool(
                verify_wrap_receipt(
                    res.receipt, trusted_keys=[self.signing_key.public_key()]
                )
            )
            outcome_val = getattr(
                res.receipt.outcome, "value", str(res.receipt.outcome)
            )
            replayed = bool(getattr(res.receipt, "replayed", False))
            expected_outcome = (
                WrapOutcome.CONFIRMED.value
                if contract.require_independent_verification
                else WrapOutcome.UNCHECKED.value
            )
            confirmed = (
                (outcome_val in {WrapOutcome.CONFIRMED.value, expected_outcome})
                and sig_ok
                and (not replayed)
            )

            self.router.record_attempt(
                actuator.actuator_id,
                verified_success=confirmed,
                cost_usd=outcome.cost_usd,
                latency_ms=outcome.latency_ms,
            )

            if not confirmed:
                self._set_reconciliation_lock(
                    entity_id,
                    contract.capability_id,
                    f"Independent verification failed ({res.receipt.checked_how}:{outcome_val}, replayed={replayed})",
                )
                return self._build_signed_receipt(
                    status="needs_reconciliation",
                    contract=contract,
                    entity_id=entity_id,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
                    cost_usd=outcome.cost_usd,
                    latency_ms=_elapsed_ms(),
                    ed25519_verified=sig_ok,
                    detail=(
                        f"Verification failed ({res.receipt.checked_how}:{outcome_val}, "
                        f"sig_ok={sig_ok}, replayed={replayed})"
                    ),
                )

            # Opportunistically cache a fresh replay entry when Frontier CUA succeeds & verifies
            cached_replay = False
            if actuator.kind == ActuatorKind.FRONTIER_CUA:
                cached_replay = self.router.maybe_cache_verified_outcome(
                    contract, intent, outcome
                )

            detail_parts = [f"{res.receipt.checked_how}:{outcome_val}"]
            if last_drift_error:
                detail_parts.append(last_drift_error)
            if cached_replay:
                detail_parts.append("opportunistically_cached_replay")
            return self._build_signed_receipt(
                status="confirmed",
                contract=contract,
                entity_id=entity_id,
                actuator_id=actuator.actuator_id,
                actuator_kind=actuator.kind.value,
                cost_usd=outcome.cost_usd,
                latency_ms=_elapsed_ms(),
                ed25519_verified=sig_ok,
                detail="; ".join(detail_parts),
            )

        return self._build_signed_receipt(
            status="blocked_precondition",
            contract=contract,
            entity_id=entity_id,
            actuator_id="none",
            actuator_kind="none",
            cost_usd=0.0,
            latency_ms=_elapsed_ms(),
            ed25519_verified=True,
            detail=last_drift_error
            or f"No runnable actuator available for {contract.capability_id!r}.",
        )
