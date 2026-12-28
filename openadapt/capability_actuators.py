"""Interchangeable Actuators & Adaptive ActuatorRouter for OpenAdapt CapabilityRuntime."""

from __future__ import annotations

import base64
import enum
import hashlib
import json
import secrets
import time
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt.wrap_sdk import WrapBlockedError

if TYPE_CHECKING:
    from openadapt.capability_runtime import CapabilityContract, PolicyGate

APPROVAL_DOMAIN = "openadapt.approval.v1|"
CAPABILITY_RECEIPT_DOMAIN = b"openadapt.capability_receipt/v1\n"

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
    """Create a universal domain-separated Ed25519 capability approval envelope."""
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


def verify_capability_approval(
    signed_approval: dict[str, Any] | None,
    *,
    trusted_approval_key: Ed25519PublicKey | None,
    contract: CapabilityContract,
    entity_id: str,
    intent: dict[str, Any],
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Verify a universal Ed25519 capability approval envelope, failing closed on any defect."""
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

    principal_id = str(signed_approval["principal_id"]).strip()
    if not principal_id:
        raise WrapBlockedError(
            "Approval principal_id must be non-empty.", code="invalid_approval_payload"
        )

    approval_nonce = str(signed_approval["approval_nonce"]).strip()
    if not approval_nonce:
        raise WrapBlockedError(
            "Approval approval_nonce must be non-empty.",
            code="invalid_approval_payload",
        )

    try:
        expires_at = float(signed_approval["expires_at"])
    except (TypeError, ValueError) as exc:
        raise WrapBlockedError(
            "Invalid expires_at timestamp.", code="expired_approval"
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
        sig_bytes = base64.b64decode(sig_b64, validate=True)
    except Exception as exc:
        raise WrapBlockedError(
            "Invalid Ed25519 approval signature encoding.",
            code="invalid_approval_signature",
        ) from exc
    if len(sig_bytes) != 64 or base64.b64encode(sig_bytes).decode("ascii") != sig_b64:
        raise WrapBlockedError(
            "Non-canonical base64 Ed25519 approval signature rejected.",
            code="invalid_approval_signature",
        )
    try:
        trusted_approval_key.verify(sig_bytes, signing_input)
    except Exception as exc:
        raise WrapBlockedError(
            "Invalid Ed25519 approval signature.",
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

    return {
        "principal_id": principal_id,
        "approval_nonce": approval_nonce,
        "intent_sha256": expected_intent_sha256,
        "approved_at": signed_approval.get("approved_at"),
        "expires_at": expires_at,
    }


def _verify_signed_approval(
    signed_approval: dict[str, Any] | None,
    *,
    trusted_approval_key: Ed25519PublicKey | None,
    contract: CapabilityContract,
    entity_id: str,
    intent: dict[str, Any],
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Backward-compatible internal alias for ``verify_capability_approval``."""
    return verify_capability_approval(
        signed_approval,
        trusted_approval_key=trusted_approval_key,
        contract=contract,
        entity_id=entity_id,
        intent=intent,
        now_ts=now_ts,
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
    operation_id: str = ""
    intent_sha256: str = ""
    principal_id: str = ""
    approval_nonce: str = ""
    issued_at: str = ""
    verified_at: str = ""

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
        sig_bytes = base64.b64decode(sig_b64, validate=True)
        if (
            len(sig_bytes) != 64
            or base64.b64encode(sig_bytes).decode("ascii") != sig_b64
        ):
            return False
        trusted_public_key.verify(sig_bytes, CAPABILITY_RECEIPT_DOMAIN + canonical)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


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
                policy_gate.check_action(action)
            elif isinstance(action, dict):
                policy_gate.check_action(
                    ProposedAction(
                        kind=action.get("kind", "click"),
                        target_label=str(action.get("target_label", "")),
                        payload=dict(action.get("payload") or {}),
                    )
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
