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
import copy
import enum
import hashlib
import secrets
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt.capability_actuators import (
    APPROVAL_DOMAIN,
    CAPABILITY_RECEIPT_DOMAIN,
    Actuator,
    ActuatorDriftError,
    ActuatorKind,
    ActuatorMetrics,
    ActuatorOutcome,
    ActuatorRouter,
    CapabilityReceipt,
    CompiledCacheActuator,
    FrontierCUAActuator,
    SanctionedAPIActuator,
    _canonical_json_bytes,
    _receipt_signing_body,
    _utc_now_iso,
    compute_intent_sha256,
    sign_capability_approval,
    verify_capability_approval,
    verify_capability_receipt,
)
from openadapt.capability_actuators import (
    _verify_signed_approval as _verify_signed_approval,
)
from openadapt.desktop_native_adapter import (
    ActionRiskAssessment,
    ActionRiskClass,
    ActionRiskClassifier,
)
from openadapt.dispatch_journal import (
    DispatchJournal,
    DuplicateOperationError,
    EntityHoldActiveError,
    JournalPhase,
    generate_boot_id,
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
    "verify_capability_approval",
    "verify_capability_receipt",
]

_DEFAULT_FORBIDDEN_ACTION_CLASSES: tuple[ActionRiskClass, ...] = (
    ActionRiskClass.NEVER_AUTO_ATTESTATION,
    ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
    ActionRiskClass.RISKY_CONFIRM,
)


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
        self._mutation_dispatched: bool = False
        self._denied: bool = False

    @property
    def checked_actions(self) -> list[dict[str, Any]]:
        """Copy of the actions evaluated by this gate."""
        return list(self._checked_actions)

    @property
    def mutation_dispatched(self) -> bool:
        """Return True once any mutating action has been permitted or marked dispatched."""
        return self._mutation_dispatched

    @property
    def denied(self) -> bool:
        """Return True once any action evaluated by this gate was refused."""
        return self._denied

    def mark_mutation_dispatched(self) -> None:
        """Explicitly mark that a mutating side effect has started."""
        self._mutation_dispatched = True

    def check_action(self, action: ProposedAction) -> ActionRiskAssessment:
        """Evaluate ``action`` against bound abort state, baseline classifier, and pack policy."""
        if self._abort_event is not None and self._abort_event.is_set():
            self._denied = True
            raise WrapBlockedError(
                "Human takeover / abort switch active; refusing action.",
                code="human_takeover_abort",
            )

        active_contract = self._contract
        if active_contract is None:
            self._denied = True
            raise ValueError("PolicyGate.check_action requires a CapabilityContract.")

        if active_contract.risk_class == CapabilityRiskClass.FORBIDDEN_ATTESTATION:
            self._denied = True
            raise WrapBlockedError(
                f"Capability {active_contract.capability_id!r} has risk_class=forbidden_attestation "
                "and may never be auto-executed.",
                code="policy_forbidden_action",
            )

        if (
            active_contract.risk_class == CapabilityRiskClass.READ_ONLY
            and action.kind in {"click", "write_text", "api_call"}
        ):
            self._denied = True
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
                f"READ_ONLY contract {active_contract.capability_id!r} forbids mutating "
                f"{action.kind!r} on {action.target_label!r}.",
                code="policy_forbidden_action",
            )

        baseline_assessment = ActionRiskClassifier.classify(action.target_label)
        # Fail closed on unclassified mutating click/write_text/api_call labels
        # when no domain pack action_policy explicitly classifies them as safe.
        if (
            active_contract.action_policy is None
            and action.kind in {"click", "write_text", "api_call"}
            and baseline_assessment.risk_class == ActionRiskClass.SAFE_READ
            and not baseline_assessment.matched_categories
        ):
            baseline_assessment = ActionRiskAssessment(
                risk_class=ActionRiskClass.RISKY_CONFIRM,
                matched_categories=("unclassified_mutating_action",),
                allow_auto_click=False,
                reason=(
                    f"Unclassified mutating {action.kind!r} label "
                    f"{action.target_label!r} fails closed."
                ),
            )
        baseline_allowed = (
            baseline_assessment.risk_class
            not in active_contract.forbidden_action_classes
            and baseline_assessment.allow_auto_click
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
                self._denied = True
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
                self._denied = True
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
            self._denied = True
            raise WrapBlockedError(
                f"PolicyGate blocked {action.kind!r} on {action.target_label!r} "
                f"(risk_class={effective_assessment.risk_class.value}): {effective_assessment.reason}",
                code="policy_forbidden_action",
            )
        if action.kind in {"click", "write_text", "api_call"}:
            self._mutation_dispatched = True
        return effective_assessment


# ---------------------------------------------------------------------------
# 5. CapabilityRuntime (Deterministic Safety & Verification Kernel)
# ---------------------------------------------------------------------------


class CapabilityRuntime:
    """Deterministic safety, routing, reconciliation, and verification kernel."""

    def __init__(
        self,
        *,
        ledger_path: Path | str | None = None,
        signing_key: Ed25519PrivateKey | None = None,
        router: ActuatorRouter | None = None,
        abort_event: threading.Event | None = None,
        dispatch_journal: DispatchJournal | None = None,
        owner_boot_id: str | None = None,
        lease_epoch: int = 1,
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
        self._owns_dispatch_journal = dispatch_journal is None
        self.dispatch_journal = (
            dispatch_journal
            if dispatch_journal is not None
            else DispatchJournal(
                ledger_dir / f"{resolved_ledger.stem}.dispatch_journal.sqlite3"
            )
        )
        self._owner_boot_id = owner_boot_id or generate_boot_id()
        self._lease_epoch = lease_epoch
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
        """Close owned journal storage and clean up temporary directory if any."""
        if self._owns_dispatch_journal:
            self.dispatch_journal.close()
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
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    entity_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL DEFAULT '',
                    principal_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    cleared_at TEXT NOT NULL
                )
                """
            )
            audit_cols = {
                r[1]
                for r in conn.execute(
                    "PRAGMA table_info(reconciliation_lock_audit)"
                ).fetchall()
            }
            if "tenant_id" not in audit_cols:
                conn.execute(
                    "ALTER TABLE reconciliation_lock_audit "
                    "ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "operation_id" not in audit_cols:
                conn.execute(
                    "ALTER TABLE reconciliation_lock_audit "
                    "ADD COLUMN operation_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_approval_nonces (
                    principal_id TEXT NOT NULL,
                    approval_nonce TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    consumed_at TEXT NOT NULL,
                    PRIMARY KEY (principal_id, approval_nonce)
                )
                """
            )
            conn.commit()

    def _consume_approval_once(
        self, principal_id: str, approval_nonce: str, entity_id: str
    ) -> None:
        canonical_principal = principal_id.strip()
        canonical_nonce = approval_nonce.strip()
        with sqlite3.connect(self._lock_db_path) as conn:
            try:
                conn.execute(
                    "INSERT INTO consumed_approval_nonces "
                    "(principal_id, approval_nonce, entity_id, consumed_at) "
                    "VALUES (?, ?, ?, ?)",
                    (canonical_principal, canonical_nonce, entity_id, _utc_now_iso()),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise WrapBlockedError(
                    "Principal approval nonce has already been consumed; approvals are single-use.",
                    code="approval_already_consumed",
                ) from exc

    def reserve_entity_hold(
        self,
        tenant_id: str,
        entity_id: str,
        operation_id: str,
        intent_sha256: str,
        *,
        contract_id: str = "",
        reason: str = "pre_dispatch_write_hold",
    ) -> None:
        """Persist a durable pre-dispatch entity hold in ``DispatchJournal``."""
        pre_digest = hashlib.sha256(
            f"pre:{tenant_id}:{entity_id}:{operation_id}".encode()
        ).hexdigest()
        post_digest = hashlib.sha256(
            f"post:{tenant_id}:{entity_id}:{operation_id}:{intent_sha256}".encode()
        ).hexdigest()
        try:
            self.dispatch_journal.begin_dispatch(
                operation_id=operation_id,
                tenant_id=tenant_id,
                entity_id=entity_id,
                secondary_entity_id=contract_id or None,
                intent_sha256=intent_sha256,
                pre_state_sha256=pre_digest,
                expected_post_state_sha256=post_digest,
                owner_boot_id=self._owner_boot_id,
                lease_epoch=self._lease_epoch,
            )
        except (EntityHoldActiveError, DuplicateOperationError) as exc:
            raise WrapBlockedError(
                "Entity hold already active; reconciliation required.",
                code="entity_hold_active",
            ) from exc

    def get_entity_hold(self, tenant_id: str, entity_id: str) -> dict[str, str] | None:
        """Return active durable entity hold metadata for ``(tenant_id, entity_id)``."""
        rec = self.dispatch_journal.get_active_hold(tenant_id, entity_id)
        if rec is None:
            return None
        status = (
            "in_flight"
            if rec.phase == JournalPhase.DISPATCHING
            else "needs_reconciliation"
        )
        return {
            "tenant_id": rec.tenant_id,
            "entity_id": rec.entity_id,
            "operation_id": rec.operation_id,
            "intent_sha256": rec.intent_sha256,
            "contract_id": rec.secondary_entity_id or "",
            "locked_at": rec.created_at_iso,
            "reserved_at": rec.created_at_iso,
            "status": status,
            "reason": rec.reconciliation_reason or "pre_dispatch_write_hold",
        }

    def _release_entity_hold(
        self,
        tenant_id: str,
        entity_id: str,
        operation_id: str,
        *,
        receipt_sha256: str = "",
    ) -> bool:
        rec = self.dispatch_journal.get_record(operation_id)
        if (
            rec is None
            or rec.tenant_id != tenant_id
            or rec.entity_id != entity_id
            or rec.phase != JournalPhase.DISPATCHING
        ):
            return False
        digest = (
            receipt_sha256
            or hashlib.sha256(f"released:{operation_id}".encode()).hexdigest()
        )
        self.dispatch_journal.settle_terminal(
            operation_id, confirmed=True, receipt_sha256=digest
        )
        return True

    def _mark_entity_hold_needs_reconciliation(
        self,
        tenant_id: str,
        entity_id: str,
        operation_id: str,
        reason: str,
        *,
        intent_sha256: str = "",
        contract_id: str = "",
    ) -> None:
        clean_reason = reason.strip() or "needs_reconciliation"
        rec = self.dispatch_journal.get_record(operation_id)
        if rec is None:
            try:
                self.reserve_entity_hold(
                    tenant_id,
                    entity_id,
                    operation_id,
                    intent_sha256
                    or hashlib.sha256(f"intent:{operation_id}".encode()).hexdigest(),
                    contract_id=contract_id,
                    reason=clean_reason,
                )
            except WrapBlockedError:
                return
            rec = self.dispatch_journal.get_record(operation_id)
        if rec is not None and rec.phase == JournalPhase.DISPATCHING:
            self.dispatch_journal.mark_uncertain(operation_id, reason=clean_reason)

    def _clear_hold_with_status(
        self,
        tenant_id: str,
        entity_id: str,
        principal_id: str,
        reason: str,
        *,
        required_status: str,
        operation_id: str | None = None,
        allow_legacy_default: bool = False,
    ) -> bool:
        if not principal_id.strip() or not reason.strip():
            raise ValueError("principal_id and reason are required to clear a hold.")
        required_phase = (
            JournalPhase.UNCERTAIN_HELD
            if required_status == "needs_reconciliation"
            else JournalPhase.DISPATCHING
        )
        cleared = False
        cleared_op = operation_id or ""
        active = self.dispatch_journal.get_active_hold(tenant_id, entity_id)
        if (
            active is not None
            and active.phase == required_phase
            and (operation_id is None or active.operation_id == operation_id)
        ):
            if active.phase == JournalPhase.DISPATCHING:
                self.dispatch_journal.mark_uncertain(
                    active.operation_id,
                    reason=f"abandoned_recovery:{reason.strip()}",
                )
            self.dispatch_journal.reconcile_hold(
                active.operation_id,
                actor_id=principal_id.strip(),
                reason=reason.strip(),
                observed_post_state_sha256=active.expected_post_state_sha256,
            )
            cleared = True
            cleared_op = active.operation_id

        with sqlite3.connect(self._lock_db_path) as conn:
            legacy_cleared = 0
            if (
                not cleared
                and allow_legacy_default
                and tenant_id == "default"
                and operation_id is None
            ):
                legacy_cleared = conn.execute(
                    "DELETE FROM capability_reconciliation_locks WHERE entity_id = ?",
                    (entity_id,),
                ).rowcount
            if cleared or legacy_cleared > 0:
                cleared = True
                conn.execute(
                    "INSERT INTO reconciliation_lock_audit "
                    "(tenant_id, entity_id, operation_id, principal_id, reason, cleared_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        tenant_id,
                        entity_id,
                        cleared_op,
                        principal_id.strip(),
                        reason.strip(),
                        _utc_now_iso(),
                    ),
                )
            conn.commit()
            return cleared

    def reconcile_entity_hold(
        self,
        tenant_id: str,
        entity_id: str,
        principal_id: str,
        reason: str,
        *,
        operation_id: str | None = None,
    ) -> bool:
        """Clear a ``needs_reconciliation`` hold with audit logging (refuses live ``in_flight`` holds)."""
        return self._clear_hold_with_status(
            tenant_id,
            entity_id,
            principal_id,
            reason,
            required_status="needs_reconciliation",
            operation_id=operation_id,
            allow_legacy_default=True,
        )

    def recover_abandoned_hold(
        self,
        tenant_id: str,
        entity_id: str,
        principal_id: str,
        reason: str,
        *,
        operation_id: str | None = None,
    ) -> bool:
        """Explicitly recover a crashed/abandoned ``in_flight`` hold with audit logging."""
        return self._clear_hold_with_status(
            tenant_id,
            entity_id,
            principal_id,
            reason,
            required_status="in_flight",
            operation_id=operation_id,
            allow_legacy_default=False,
        )

    def get_reconciliation_lock(
        self, entity_id: str, *, tenant_id: str = "default"
    ) -> dict[str, str] | None:
        """Return active entity hold or default-tenant legacy reconciliation lock."""
        hold = self.get_entity_hold(tenant_id, entity_id)
        if hold is not None:
            return hold
        if tenant_id != "default":
            return None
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

    def clear_reconciliation_lock(
        self,
        entity_id: str,
        *,
        principal_id: str,
        reason: str,
        tenant_id: str = "default",
        operation_id: str | None = None,
    ) -> bool:
        """Clear a ``needs_reconciliation`` lock/hold and record an audit row."""
        return self.reconcile_entity_hold(
            tenant_id,
            entity_id,
            principal_id=principal_id,
            reason=reason,
            operation_id=operation_id,
        )

    def get_lock_audit_log(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        """Return reconciliation lock clearance audit entries."""
        with sqlite3.connect(self._lock_db_path) as conn:
            if entity_id is not None:
                rows = conn.execute(
                    "SELECT id, tenant_id, entity_id, operation_id, principal_id, reason, cleared_at "
                    "FROM reconciliation_lock_audit WHERE entity_id = ? ORDER BY id ASC",
                    (entity_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, tenant_id, entity_id, operation_id, principal_id, reason, cleared_at "
                    "FROM reconciliation_lock_audit ORDER BY id ASC"
                ).fetchall()
        return [
            {
                "id": r[0],
                "tenant_id": r[1],
                "entity_id": r[2],
                "operation_id": r[3],
                "principal_id": r[4],
                "reason": r[5],
                "cleared_at": r[6],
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
        operation_id: str = "",
        intent_sha256: str = "",
        principal_id: str = "",
        approval_nonce: str = "",
        verified_at: str = "",
    ) -> CapabilityReceipt:
        issued_at = _utc_now_iso()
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
            "operation_id": operation_id,
            "intent_sha256": intent_sha256,
            "principal_id": principal_id,
            "approval_nonce": approval_nonce,
            "issued_at": issued_at,
            "verified_at": verified_at,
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
            operation_id=operation_id,
            intent_sha256=intent_sha256,
            principal_id=principal_id,
            approval_nonce=approval_nonce,
            issued_at=issued_at,
            verified_at=verified_at,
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
        tenant_id: str = "default",
    ) -> CapabilityReceipt:
        """Execute a governed capability with deterministic safety and verification."""
        t0 = time.perf_counter()

        with self._entity_lock(f"{tenant_id}:{entity_id}"):
            return self._execute_locked(
                contract=contract,
                tenant_id=tenant_id,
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
        tenant_id: str,
        entity_id: str,
        intent: dict[str, Any],
        precondition_check: Callable[[], None],
        independent_verifier: Callable[[ActuatorOutcome], bool],
        signed_approval: dict[str, Any] | None,
        trusted_approval_key: Ed25519PublicKey | None,
        preferred_actuator_id: str | None,
        t0: float,
    ) -> CapabilityReceipt:
        operation_id = f"op_{secrets.token_hex(12)}"
        intent = copy.deepcopy(intent)
        full_intent_sha256 = compute_intent_sha256(intent)
        approval_verified = False
        principal_id = ""
        approval_nonce = ""

        def _elapsed_ms() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 2)

        def _receipt(
            status: str,
            detail: str,
            *,
            actuator_id: str = "none",
            actuator_kind: str = "none",
            cost_usd: float = 0.0,
            ed25519_verified: bool | None = None,
            verified_at: str = "",
        ) -> CapabilityReceipt:
            return self._build_signed_receipt(
                status=status,
                contract=contract,
                entity_id=entity_id,
                actuator_id=actuator_id,
                actuator_kind=actuator_kind,
                cost_usd=cost_usd,
                latency_ms=_elapsed_ms(),
                ed25519_verified=(
                    approval_verified if ed25519_verified is None else ed25519_verified
                ),
                detail=detail,
                operation_id=operation_id,
                intent_sha256=full_intent_sha256,
                principal_id=principal_id,
                approval_nonce=approval_nonce,
                verified_at=verified_at,
            )

        # 1. Durable entity hold / reconciliation lock check (blocks any actuator or intent)
        active_lock = self.get_reconciliation_lock(entity_id, tenant_id=tenant_id)
        if active_lock is not None:
            lock_status = active_lock.get("status", "needs_reconciliation")
            lock_reason = active_lock.get("reason", "entity_hold_active")
            return _receipt(
                "needs_reconciliation",
                f"entity_hold_active:{lock_status}:{lock_reason}",
                ed25519_verified=False,
            )

        # Fail closed on human takeover / abort switch, forbidden contract, or missing verifier
        if self.abort_event.is_set():
            return _receipt(
                "blocked_policy", "human_takeover_abort", ed25519_verified=False
            )
        if contract.risk_class == CapabilityRiskClass.FORBIDDEN_ATTESTATION:
            return _receipt(
                "blocked_policy", "policy_forbidden_action", ed25519_verified=False
            )
        if contract.require_independent_verification and not callable(
            independent_verifier
        ):
            return _receipt(
                "blocked_precondition",
                "missing_independent_verifier",
                ed25519_verified=False,
            )

        # 2. Reserve durable SQLite entity hold FIRST (before approval & precondition check)
        hold_reserved = contract.risk_class != CapabilityRiskClass.READ_ONLY
        if hold_reserved:
            try:
                self.reserve_entity_hold(
                    tenant_id,
                    entity_id,
                    operation_id,
                    full_intent_sha256,
                    contract_id=contract.capability_id,
                )
            except WrapBlockedError as exc:
                err_code = str(getattr(exc, "code", "") or "entity_hold_active")
                return _receipt(
                    "needs_reconciliation", err_code, ed25519_verified=False
                )

        def _release_if_reserved() -> None:
            if hold_reserved:
                self._release_entity_hold(tenant_id, entity_id, operation_id)

        # 3. Universal Ed25519 approval verification + canonical (principal_id, nonce) consumption
        if contract.require_signed_approval:
            try:
                verified = verify_capability_approval(
                    signed_approval,
                    trusted_approval_key=trusted_approval_key,
                    contract=contract,
                    entity_id=entity_id,
                    intent=intent,
                )
                self._consume_approval_once(
                    verified["principal_id"], verified["approval_nonce"], entity_id
                )
                approval_verified = True
                principal_id = verified["principal_id"]
                approval_nonce = verified["approval_nonce"]
            except WrapBlockedError as exc:
                _release_if_reserved()
                err_code = str(getattr(exc, "code", "") or "approval_blocked")
                return _receipt("blocked_policy", err_code, ed25519_verified=False)

        # 4. Precondition check while holding durable entity reservation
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
            _release_if_reserved()
            code = str(
                getattr(exc, "code", "") or f"precondition_failed:{type(exc).__name__}"
            )
            return _receipt("blocked_precondition", code)
        except Exception:
            _release_if_reserved()
            raise

        # 5. Select supporting actuators in adaptive order
        candidates = self.router.select_order(
            contract.capability_id,
            preferred_actuator_id=preferred_actuator_id,
        )
        if not candidates:
            _release_if_reserved()
            return _receipt("blocked_precondition", "no_supporting_actuator")

        pin_digest = hashlib.sha256(
            _canonical_json_bytes(
                {
                    "contract_id": contract.capability_id,
                    "contract_version": contract.version,
                    "entity_id": entity_id,
                    "intent": intent,
                }
            )
        ).hexdigest()[:16]

        last_drift_code = ""
        for idx, actuator in enumerate(candidates):
            policy_gate = PolicyGate(contract=contract, abort_event=self.abort_event)
            attempt_t0 = time.perf_counter()

            # Skip empty compiled cache entries before invoking wrap
            if actuator.kind == ActuatorKind.COMPILED_CACHE and isinstance(
                actuator, CompiledCacheActuator
            ):
                cache_key = actuator.cache_key(contract, intent)
                if not actuator.has_entry(cache_key) and not actuator.has_entry(
                    contract.capability_id
                ):
                    continue

            outcome_holder: list[ActuatorOutcome] = []
            verifier_errors: list[str] = []

            def _invoke_actuator(
                *,
                entity_id: str,
                contract_id: str,
                intent_sha256: str,
            ) -> dict[str, Any]:
                outcome = actuator.execute(
                    contract, copy.deepcopy(intent), policy_gate=policy_gate
                )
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
                if policy_gate.denied or (
                    contract.risk_class != CapabilityRiskClass.READ_ONLY
                    and not policy_gate.mutation_dispatched
                ):
                    return False
                if not outcome_holder:
                    return False
                verified_raw = independent_verifier(outcome_holder[-1])
                if not isinstance(verified_raw, bool):
                    verifier_errors.append("invalid_verifier_result")
                    return False
                return verified_raw

            wrapped = wrap(
                _invoke_actuator,
                name=f"capability:{contract.capability_id}:{actuator.actuator_id}",
                pinned={
                    "entity_id": entity_id,
                    "contract_id": contract.capability_id,
                    "intent_sha256": pin_digest,
                },
                identity_keys=("entity_id", "contract_id", "intent_sha256"),
                check=_verify_outcome
                if contract.require_independent_verification
                else None,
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
                    intent_sha256=pin_digest,
                )
            except WrapBlockedError as exc:
                attempt_ms = round((time.perf_counter() - attempt_t0) * 1000.0, 2)
                err_code = str(getattr(exc, "code", "") or "wrap_blocked")
                self.router.record_attempt(
                    actuator.actuator_id,
                    verified_success=False,
                    cost_usd=0.0,
                    latency_ms=attempt_ms,
                )
                dispatched = policy_gate.mutation_dispatched
                if not dispatched and err_code in {
                    "policy_forbidden_action",
                    "human_takeover_abort",
                }:
                    _release_if_reserved()
                    return _receipt(
                        "blocked_policy",
                        err_code,
                        actuator_id=actuator.actuator_id,
                        actuator_kind=actuator.kind.value,
                    )
                if not dispatched and (
                    err_code == "precondition_failed"
                    or "precondition" in err_code.lower()
                ):
                    _release_if_reserved()
                    return _receipt(
                        "blocked_precondition",
                        err_code,
                        actuator_id=actuator.actuator_id,
                        actuator_kind=actuator.kind.value,
                    )
                # Mutation already dispatched or ledger conflict -> keep durable hold active
                self._mark_entity_hold_needs_reconciliation(
                    tenant_id,
                    entity_id,
                    operation_id,
                    err_code,
                    intent_sha256=full_intent_sha256,
                    contract_id=contract.capability_id,
                )
                return _receipt(
                    "needs_reconciliation",
                    err_code,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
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
                dispatched = policy_gate.mutation_dispatched or bool(
                    getattr(exc, "mutation_dispatched", False)
                )
                # Fallback is ONLY allowed on explicit pre-write drift before any mutation starts
                if self.router.can_fallback_after_error(
                    actuator,
                    exc,
                    mutation_dispatched=dispatched,
                    has_next_candidate=(idx + 1 < len(candidates)),
                ):
                    if isinstance(actuator, CompiledCacheActuator):
                        actuator.invalidate(actuator.cache_key(contract, intent))
                        actuator.invalidate(contract.capability_id)
                    last_drift_code = "compiled_cache_drift_fallback"
                    continue

                reason = (
                    f"post_write_drift:{type(exc).__name__}"
                    if dispatched
                    else f"actuation_error:{type(exc).__name__}"
                )
                self._mark_entity_hold_needs_reconciliation(
                    tenant_id,
                    entity_id,
                    operation_id,
                    reason,
                    intent_sha256=full_intent_sha256,
                    contract_id=contract.capability_id,
                )
                return _receipt(
                    "needs_reconciliation",
                    reason,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
                )

            # 6. Structural PolicyGate enforcement + independent verification + WrapReceipt signature
            outcome = outcome_holder[-1]
            policy_gate_enforced = (not policy_gate.denied) and (
                contract.risk_class == CapabilityRiskClass.READ_ONLY
                or policy_gate.mutation_dispatched
            )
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
                policy_gate_enforced
                and (not verifier_errors)
                and (outcome_val in {WrapOutcome.CONFIRMED.value, expected_outcome})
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
                if policy_gate.denied:
                    reason = "policy_denial_ignored"
                elif not policy_gate_enforced:
                    reason = "policy_gate_bypassed"
                elif verifier_errors:
                    reason = verifier_errors[0]
                else:
                    reason = (
                        f"verification_failed:{res.receipt.checked_how}:{outcome_val}"
                    )
                self._mark_entity_hold_needs_reconciliation(
                    tenant_id,
                    entity_id,
                    operation_id,
                    reason,
                    intent_sha256=full_intent_sha256,
                    contract_id=contract.capability_id,
                )
                return _receipt(
                    "needs_reconciliation",
                    reason,
                    actuator_id=actuator.actuator_id,
                    actuator_kind=actuator.kind.value,
                    cost_usd=outcome.cost_usd,
                    ed25519_verified=(
                        (approval_verified and sig_ok)
                        if contract.require_signed_approval
                        else sig_ok
                    ),
                )

            # Best-effort opportunistic trajectory compilation (must never lose confirmed receipt)
            cached_replay = False
            if actuator.kind == ActuatorKind.FRONTIER_CUA:
                try:
                    cached_replay = bool(
                        self.router.maybe_cache_verified_outcome(
                            contract, intent, outcome
                        )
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
                ):
                    cached_replay = False

            detail_parts = [f"{res.receipt.checked_how}:{outcome_val}"]
            if last_drift_code:
                detail_parts.append(last_drift_code)
            if cached_replay:
                detail_parts.append("opportunistically_cached_replay")
            # Build final signed CapabilityReceipt BEFORE releasing durable hold
            final_receipt = _receipt(
                "confirmed",
                "; ".join(detail_parts),
                actuator_id=actuator.actuator_id,
                actuator_kind=actuator.kind.value,
                cost_usd=outcome.cost_usd,
                ed25519_verified=(
                    (approval_verified and sig_ok)
                    if contract.require_signed_approval
                    else sig_ok
                ),
                verified_at=_utc_now_iso(),
            )
            _release_if_reserved()
            return final_receipt

        _release_if_reserved()
        return _receipt(
            "blocked_precondition",
            last_drift_code or "no_runnable_actuator",
        )
