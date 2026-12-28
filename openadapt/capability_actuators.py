"""Interchangeable Actuators & Adaptive ActuatorRouter for OpenAdapt CapabilityRuntime."""

from __future__ import annotations

import enum
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from openadapt.capability_runtime import CapabilityContract, PolicyGate

_ACTUATOR_KIND_PRIORITY: dict[str, int] = {
    "sanctioned_api": 0,
    "compiled_cache": 1,
    "frontier_cua": 2,
}

# ---------------------------------------------------------------------------
# 2. Interchangeable Actuator Protocol & Reference Actuators
# ---------------------------------------------------------------------------


class ActuatorKind(str, enum.Enum):
    """Execution substrate class for an interchangeable actuator."""

    SANCTIONED_API = "sanctioned_api"
    COMPILED_CACHE = "compiled_cache"
    FRONTIER_CUA = "frontier_cua"


class ActuatorDriftError(RuntimeError):
    """Raised when a disposable compiled cache misses or detects UI/locator drift.

    Set ``mutation_dispatched=True`` if side effects may already have started before
    drift was observed; fallback is strictly forbidden once any mutation starts.
    """

    def __init__(self, message: str = "", *, mutation_dispatched: bool = False) -> None:
        super().__init__(message)
        self.mutation_dispatched = bool(mutation_dispatched)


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
        from openadapt.capability_runtime import ProposedAction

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

    def can_fallback_after_error(
        self,
        actuator: Actuator,
        exc: Exception,
        *,
        mutation_dispatched: bool,
        has_next_candidate: bool,
    ) -> bool:
        """Return True ONLY on explicit pre-write drift before any mutation started.

        Once ``mutation_dispatched`` is True (either tracked by ``PolicyGate`` or
        signaled on ``ActuatorDriftError``), fallback to another actuator is
        strictly forbidden; the runtime MUST halt and transition to
        ``needs_reconciliation``.
        """
        if mutation_dispatched or getattr(exc, "mutation_dispatched", False):
            return False
        return (
            isinstance(exc, ActuatorDriftError)
            and actuator.kind == ActuatorKind.COMPILED_CACHE
            and has_next_candidate
        )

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
