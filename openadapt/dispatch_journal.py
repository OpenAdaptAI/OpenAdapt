"""Domain-agnostic transactional pre-dispatch journal & evidence-gated reconciliation.

Provides the ``openadapt.dispatch-journal/v1`` horizontal primitive combining a
durable per-entity hold, pre-dispatch intent recording, atomic terminal
settlement, and evidence-gated reconciliation in a single SQLite WAL database
(``BEGIN IMMEDIATE`` transactions + partial unique active-hold index):

- ``begin_dispatch`` atomically verifies no active hold (``DISPATCHING`` or
  ``UNCERTAIN_HELD``) exists for ``(tenant_id, entity_id)`` and records the
  in-flight intent bound to ``owner_boot_id`` and ``lease_epoch`` (never raw
  OS PID).
- ``settle_terminal`` transitions ``DISPATCHING`` to ``SETTLED_CONFIRMED`` or
  ``SETTLED_REJECTED`` ONLY for authoritative terminal outcomes, releasing the
  entity hold.
- ``mark_uncertain`` transitions ``DISPATCHING`` to ``UNCERTAIN_HELD`` (never
  ``SETTLED_*``), keeping the entity hold LOCKED across timeouts, crashes, and
  restarts.
- ``reconcile_hold`` requires explicit post-state evidence:
  * **Presence path:** ``observed_post_state_sha256 == expected_post_state_sha256``
    transitions ``UNCERTAIN_HELD`` to ``RECONCILED_PRESENT`` and releases hold.
  * **Absence path:** ``observed_post_state_sha256 == pre_state_sha256`` is
    REFUSED with ``ReconciliationProofRequiredError`` unless
    ``authoritative_terminal_proof=True``; only then does it transition to
    ``RECONCILED_ABSENT`` and release hold.
  * **Unexpected / conflicting state:** raises ``ReconciliationMismatchError``
    and retains the hold.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from openadapt.workstation_profile import parse_iso8601_utc

DISPATCH_JOURNAL_SCHEMA = "openadapt.dispatch-journal/v1"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

TerminalProofKind = Literal[
    "authoritative_transport_error",
    "server_rejection_receipt",
    "quiescence_verified_absence",
]


class TerminalProof(BaseModel):
    """Typed evidence proving an uncertain dispatch never committed upstream."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proof_kind: TerminalProofKind
    source_id: str
    observed_at_iso: str
    evidence_sha256: str
    verified_by: str

    @field_validator("source_id", "verified_by")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("observed_at_iso")
    @classmethod
    def _valid_observed_iso(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @field_validator("evidence_sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if _SHA256_RE.match(normalized) is None:
            raise ValueError("evidence_sha256 must be 64 lowercase hex characters")
        return normalized


class JournalPhase(str, Enum):
    """Lifecycle phase of a durable pre-dispatch journal record."""

    DISPATCHING = "dispatching"
    UNCERTAIN_HELD = "uncertain_held"
    SETTLED_CONFIRMED = "settled_confirmed"
    SETTLED_REJECTED = "settled_rejected"
    RECONCILED_PRESENT = "reconciled_present"
    RECONCILED_ABSENT = "reconciled_absent"


ACTIVE_HOLD_PHASES: frozenset[JournalPhase] = frozenset(
    {JournalPhase.DISPATCHING, JournalPhase.UNCERTAIN_HELD}
)


class DispatchJournalError(RuntimeError):
    """Base error raised by ``DispatchJournal`` operations."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class EntityHoldActiveError(DispatchJournalError):
    """Raised when an entity already has an active ``DISPATCHING`` or ``UNCERTAIN_HELD`` hold."""

    def __init__(self, detail: str, *, active_hold: DispatchRecord) -> None:
        super().__init__("entity_hold_active", detail)
        self.active_hold = active_hold


class ReconciliationProofRequiredError(DispatchJournalError):
    """Raised when absence reconciliation lacks a valid ``TerminalProof``."""

    def __init__(self, detail: str) -> None:
        super().__init__("reconciliation_proof_required", detail)


class ReconciliationMismatchError(DispatchJournalError):
    """Raised when observed post-state matches neither expected nor pre-dispatch state."""

    def __init__(self, detail: str) -> None:
        super().__init__("reconciliation_state_mismatch", detail)


class InvalidJournalTransitionError(DispatchJournalError):
    """Raised when a journal transition is requested on a missing or invalid phase."""

    def __init__(self, detail: str) -> None:
        super().__init__("invalid_journal_transition", detail)


class DuplicateOperationError(DispatchJournalError):
    """Raised when ``begin_dispatch`` receives an already-recorded ``operation_id``."""

    def __init__(self, detail: str, *, existing_record: DispatchRecord) -> None:
        super().__init__("duplicate_operation_id", detail)
        self.existing_record = existing_record


class DispatchRecord(BaseModel):
    """Immutable durable record of a pre-dispatch intent and its settlement state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: str
    tenant_id: str
    entity_id: str
    secondary_entity_id: str | None = None
    intent_sha256: str
    pre_state_sha256: str
    expected_post_state_sha256: str
    owner_boot_id: str
    lease_epoch: int
    phase: JournalPhase
    receipt_sha256: str | None = None
    reconciled_by: str | None = None
    reconciliation_reason: str | None = None
    created_at_iso: str
    updated_at_iso: str

    @field_validator(
        "operation_id",
        "tenant_id",
        "entity_id",
        "intent_sha256",
        "pre_state_sha256",
        "expected_post_state_sha256",
        "owner_boot_id",
    )
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("lease_epoch")
    @classmethod
    def _positive_epoch(cls, value: int) -> int:
        if value < 1:
            raise ValueError("lease_epoch must be >= 1")
        return value

    @field_validator("created_at_iso", "updated_at_iso")
    @classmethod
    def _valid_iso(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


def generate_boot_id() -> str:
    """Return a unique opaque runtime boot identifier (never a raw OS PID)."""
    return f"boot-{uuid.uuid4().hex}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must be non-empty")
    return stripped


def _normalize_digest(value: str, field_name: str) -> str:
    return _require_non_empty(value, field_name).lower()


def _row_to_record(row: tuple[object, ...]) -> DispatchRecord:
    return DispatchRecord(
        operation_id=str(row[0]),
        tenant_id=str(row[1]),
        entity_id=str(row[2]),
        secondary_entity_id=str(row[3]) if row[3] is not None else None,
        intent_sha256=str(row[4]),
        pre_state_sha256=str(row[5]),
        expected_post_state_sha256=str(row[6]),
        owner_boot_id=str(row[7]),
        lease_epoch=int(row[8]),  # type: ignore[arg-type]
        phase=JournalPhase(str(row[9])),
        receipt_sha256=str(row[10]) if row[10] is not None else None,
        reconciled_by=str(row[11]) if row[11] is not None else None,
        reconciliation_reason=str(row[12]) if row[12] is not None else None,
        created_at_iso=str(row[13]),
        updated_at_iso=str(row[14]),
    )


_SELECT_COLUMNS = """
    operation_id,
    tenant_id,
    entity_id,
    secondary_entity_id,
    intent_sha256,
    pre_state_sha256,
    expected_post_state_sha256,
    owner_boot_id,
    lease_epoch,
    phase,
    receipt_sha256,
    reconciled_by,
    reconciliation_reason,
    created_at_iso,
    updated_at_iso
"""


class DispatchJournal:
    """Single-SQLite-WAL transactional pre-dispatch journal and entity hold store."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self._db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dispatch_journal (
                operation_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                secondary_entity_id TEXT,
                intent_sha256 TEXT NOT NULL,
                pre_state_sha256 TEXT NOT NULL,
                expected_post_state_sha256 TEXT NOT NULL,
                owner_boot_id TEXT NOT NULL,
                lease_epoch INTEGER NOT NULL CHECK (lease_epoch >= 1),
                phase TEXT NOT NULL,
                receipt_sha256 TEXT,
                reconciled_by TEXT,
                reconciliation_reason TEXT,
                created_at_iso TEXT NOT NULL,
                updated_at_iso TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatch_journal_active_hold
            ON dispatch_journal (tenant_id, entity_id)
            WHERE phase IN ('dispatching', 'uncertain_held')
            """
        )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> DispatchJournal:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _now_iso(self) -> str:
        return _format_iso_utc(self._clock())

    def begin_dispatch(
        self,
        *,
        operation_id: str,
        tenant_id: str,
        entity_id: str,
        intent_sha256: str,
        pre_state_sha256: str,
        expected_post_state_sha256: str,
        owner_boot_id: str,
        lease_epoch: int,
        secondary_entity_id: str | None = None,
    ) -> DispatchRecord:
        """Atomically reserve an entity hold and record a ``DISPATCHING`` intent."""
        op_id = _require_non_empty(operation_id, "operation_id")
        t_id = _require_non_empty(tenant_id, "tenant_id")
        e_id = _require_non_empty(entity_id, "entity_id")
        sec_id = (
            _require_non_empty(secondary_entity_id, "secondary_entity_id")
            if secondary_entity_id is not None
            else None
        )
        intent_digest = _normalize_digest(intent_sha256, "intent_sha256")
        pre_digest = _normalize_digest(pre_state_sha256, "pre_state_sha256")
        post_digest = _normalize_digest(
            expected_post_state_sha256, "expected_post_state_sha256"
        )
        boot_id = _require_non_empty(owner_boot_id, "owner_boot_id")
        if (
            isinstance(lease_epoch, bool)
            or not isinstance(lease_epoch, int)
            or lease_epoch < 1
        ):
            raise ValueError("lease_epoch must be an integer >= 1")

        now_iso = self._now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    f"""
                    SELECT {_SELECT_COLUMNS}
                    FROM dispatch_journal
                    WHERE tenant_id = ? AND entity_id = ?
                      AND phase IN ('dispatching', 'uncertain_held')
                    LIMIT 1
                    """,
                    (t_id, e_id),
                ).fetchone()
                if existing is not None:
                    active = _row_to_record(existing)
                    self._conn.execute("ROLLBACK")
                    raise EntityHoldActiveError(
                        f"Entity ({t_id!r}, {e_id!r}) already held by operation "
                        f"{active.operation_id!r} in phase {active.phase.value!r} "
                        f"(owner_boot_id={active.owner_boot_id!r}, lease_epoch={active.lease_epoch})",
                        active_hold=active,
                    )

                dup_row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ? LIMIT 1",
                    (op_id,),
                ).fetchone()
                if dup_row is not None:
                    existing_rec = _row_to_record(dup_row)
                    self._conn.execute("ROLLBACK")
                    raise DuplicateOperationError(
                        f"Operation {op_id!r} already recorded in phase "
                        f"{existing_rec.phase.value!r}",
                        existing_record=existing_rec,
                    )

                self._conn.execute(
                    """
                    INSERT INTO dispatch_journal (
                        operation_id,
                        tenant_id,
                        entity_id,
                        secondary_entity_id,
                        intent_sha256,
                        pre_state_sha256,
                        expected_post_state_sha256,
                        owner_boot_id,
                        lease_epoch,
                        phase,
                        receipt_sha256,
                        reconciled_by,
                        reconciliation_reason,
                        created_at_iso,
                        updated_at_iso
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        op_id,
                        t_id,
                        e_id,
                        sec_id,
                        intent_digest,
                        pre_digest,
                        post_digest,
                        boot_id,
                        lease_epoch,
                        JournalPhase.DISPATCHING.value,
                        now_iso,
                        now_iso,
                    ),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return DispatchRecord(
            operation_id=op_id,
            tenant_id=t_id,
            entity_id=e_id,
            secondary_entity_id=sec_id,
            intent_sha256=intent_digest,
            pre_state_sha256=pre_digest,
            expected_post_state_sha256=post_digest,
            owner_boot_id=boot_id,
            lease_epoch=lease_epoch,
            phase=JournalPhase.DISPATCHING,
            receipt_sha256=None,
            reconciled_by=None,
            reconciliation_reason=None,
            created_at_iso=now_iso,
            updated_at_iso=now_iso,
        )

    def settle_terminal(
        self,
        operation_id: str,
        *,
        confirmed: bool,
        receipt_sha256: str,
    ) -> DispatchRecord:
        """Atomically settle a ``DISPATCHING`` operation with an authoritative outcome."""
        op_id = _require_non_empty(operation_id, "operation_id")
        receipt_digest = _normalize_digest(receipt_sha256, "receipt_sha256")
        target_phase = (
            JournalPhase.SETTLED_CONFIRMED
            if confirmed
            else JournalPhase.SETTLED_REJECTED
        )
        now_iso = self._now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"operation_id {op_id!r} not found in dispatch journal"
                    )
                record = _row_to_record(row)
                if record.phase != JournalPhase.DISPATCHING:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"cannot settle operation {op_id!r} from phase {record.phase.value!r}; "
                        f"expected {JournalPhase.DISPATCHING.value!r}"
                    )

                self._conn.execute(
                    """
                    UPDATE dispatch_journal
                    SET phase = ?, receipt_sha256 = ?, updated_at_iso = ?
                    WHERE operation_id = ?
                    """,
                    (target_phase.value, receipt_digest, now_iso, op_id),
                )
                updated_row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        assert updated_row is not None
        return _row_to_record(updated_row)

    def mark_uncertain(
        self,
        operation_id: str,
        *,
        reason: str,
    ) -> DispatchRecord:
        """Transition ``DISPATCHING`` -> ``UNCERTAIN_HELD``, keeping the entity hold LOCKED."""
        op_id = _require_non_empty(operation_id, "operation_id")
        clean_reason = _require_non_empty(reason, "reason")
        now_iso = self._now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"operation_id {op_id!r} not found in dispatch journal"
                    )
                record = _row_to_record(row)
                if record.phase != JournalPhase.DISPATCHING:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"cannot mark operation {op_id!r} uncertain from phase "
                        f"{record.phase.value!r}; expected {JournalPhase.DISPATCHING.value!r}"
                    )

                self._conn.execute(
                    """
                    UPDATE dispatch_journal
                    SET phase = ?, reconciliation_reason = ?, updated_at_iso = ?
                    WHERE operation_id = ?
                    """,
                    (JournalPhase.UNCERTAIN_HELD.value, clean_reason, now_iso, op_id),
                )
                updated_row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        assert updated_row is not None
        return _row_to_record(updated_row)

    def sweep_stale_dispatches(self, current_boot_id: str) -> list[DispatchRecord]:
        """Atomically transition stale ``DISPATCHING`` records from prior boots to ``UNCERTAIN_HELD``."""
        boot_id = _require_non_empty(current_boot_id, "current_boot_id")
        now_iso = self._now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                stale_rows = self._conn.execute(
                    f"""
                    SELECT {_SELECT_COLUMNS}
                    FROM dispatch_journal
                    WHERE phase = ? AND owner_boot_id != ?
                    """,
                    (JournalPhase.DISPATCHING.value, boot_id),
                ).fetchall()
                if not stale_rows:
                    self._conn.execute("COMMIT")
                    return []

                stale_ids = [str(row[0]) for row in stale_rows]
                placeholders = ",".join("?" for _ in stale_ids)
                self._conn.execute(
                    f"""
                    UPDATE dispatch_journal
                    SET phase = ?, reconciliation_reason = ?, updated_at_iso = ?
                    WHERE operation_id IN ({placeholders})
                    """,
                    (
                        JournalPhase.UNCERTAIN_HELD.value,
                        f"stale_boot_crash_sweep:{boot_id}",
                        now_iso,
                        *stale_ids,
                    ),
                )
                updated_rows = self._conn.execute(
                    f"""
                    SELECT {_SELECT_COLUMNS}
                    FROM dispatch_journal
                    WHERE operation_id IN ({placeholders})
                    ORDER BY created_at_iso ASC, operation_id ASC
                    """,
                    tuple(stale_ids),
                ).fetchall()
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return [_row_to_record(row) for row in updated_rows]

    def reconcile_hold(
        self,
        operation_id: str,
        *,
        actor_id: str,
        reason: str,
        observed_post_state_sha256: str,
        terminal_proof: TerminalProof | None = None,
    ) -> DispatchRecord:
        """Evidence-gated reconciliation for an ``UNCERTAIN_HELD`` operation.

        - If ``observed_post_state_sha256 == expected_post_state_sha256``:
          transitions to ``RECONCILED_PRESENT`` and releases the hold.
        - If ``observed_post_state_sha256 == pre_state_sha256``:
          REFUSES with ``ReconciliationProofRequiredError`` unless a valid
          ``TerminalProof`` is supplied, in which case transitions to
          ``RECONCILED_ABSENT`` and releases the hold.
        - Otherwise: raises ``ReconciliationMismatchError`` and retains the hold.
        """
        op_id = _require_non_empty(operation_id, "operation_id")
        clean_actor = _require_non_empty(actor_id, "actor_id")
        clean_reason = _require_non_empty(reason, "reason")
        observed_digest = _normalize_digest(
            observed_post_state_sha256, "observed_post_state_sha256"
        )
        now_iso = self._now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"operation_id {op_id!r} not found in dispatch journal"
                    )
                record = _row_to_record(row)
                if record.phase != JournalPhase.UNCERTAIN_HELD:
                    self._conn.execute("ROLLBACK")
                    raise InvalidJournalTransitionError(
                        f"cannot reconcile operation {op_id!r} from phase "
                        f"{record.phase.value!r}; expected {JournalPhase.UNCERTAIN_HELD.value!r}"
                    )

                proof_receipt_sha = record.receipt_sha256
                if observed_digest == record.expected_post_state_sha256:
                    target_phase = JournalPhase.RECONCILED_PRESENT
                elif observed_digest == record.pre_state_sha256:
                    if not isinstance(terminal_proof, TerminalProof):
                        self._conn.execute("ROLLBACK")
                        raise ReconciliationProofRequiredError(
                            f"Observed state matches pre-dispatch state for operation {op_id!r}, "
                            f"but a valid TerminalProof is required to prove absence "
                            f"and release the hold."
                        )
                    target_phase = JournalPhase.RECONCILED_ABSENT
                    proof_receipt_sha = terminal_proof.evidence_sha256
                else:
                    self._conn.execute("ROLLBACK")
                    raise ReconciliationMismatchError(
                        f"Observed post-state digest {observed_digest!r} matches neither "
                        f"expected_post_state_sha256 {record.expected_post_state_sha256!r} "
                        f"nor pre_state_sha256 {record.pre_state_sha256!r} for operation {op_id!r}; "
                        f"hold retained."
                    )

                self._conn.execute(
                    """
                    UPDATE dispatch_journal
                    SET phase = ?, receipt_sha256 = ?, reconciled_by = ?, reconciliation_reason = ?, updated_at_iso = ?
                    WHERE operation_id = ?
                    """,
                    (
                        target_phase.value,
                        proof_receipt_sha,
                        clean_actor,
                        clean_reason,
                        now_iso,
                        op_id,
                    ),
                )
                updated_row = self._conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        assert updated_row is not None
        return _row_to_record(updated_row)

    def get_active_hold(self, tenant_id: str, entity_id: str) -> DispatchRecord | None:
        """Return the active ``DISPATCHING`` or ``UNCERTAIN_HELD`` record, if any."""
        t_id = _require_non_empty(tenant_id, "tenant_id")
        e_id = _require_non_empty(entity_id, "entity_id")
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM dispatch_journal
                WHERE tenant_id = ? AND entity_id = ?
                  AND phase IN ('dispatching', 'uncertain_held')
                LIMIT 1
                """,
                (t_id, e_id),
            ).fetchone()
        return _row_to_record(row) if row is not None else None

    def is_entity_held(self, tenant_id: str, entity_id: str) -> bool:
        """Return ``True`` if ``(tenant_id, entity_id)`` has an active hold."""
        return self.get_active_hold(tenant_id, entity_id) is not None

    def get_record(self, operation_id: str) -> DispatchRecord | None:
        """Return the journal record for ``operation_id``, or ``None`` if absent."""
        op_id = _require_non_empty(operation_id, "operation_id")
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM dispatch_journal WHERE operation_id = ?",
                (op_id,),
            ).fetchone()
        return _row_to_record(row) if row is not None else None


__all__ = [
    "ACTIVE_HOLD_PHASES",
    "DISPATCH_JOURNAL_SCHEMA",
    "DispatchJournal",
    "DispatchJournalError",
    "DispatchRecord",
    "DuplicateOperationError",
    "EntityHoldActiveError",
    "InvalidJournalTransitionError",
    "JournalPhase",
    "ReconciliationMismatchError",
    "ReconciliationProofRequiredError",
    "TerminalProof",
    "TerminalProofKind",
    "generate_boot_id",
]
