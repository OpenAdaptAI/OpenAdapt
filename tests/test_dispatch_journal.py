"""Unit tests for openadapt.dispatch_journal (openadapt.dispatch-journal/v1)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from openadapt.dispatch_journal import (
    DispatchJournal,
    EntityHoldActiveError,
    InvalidJournalTransitionError,
    JournalPhase,
    ReconciliationMismatchError,
    ReconciliationProofRequiredError,
    TerminalProof,
    generate_boot_id,
)

_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
_INTENT_SHA = "a" * 64
_PRE_SHA = "b" * 64
_POST_SHA = "c" * 64
_UNEXPECTED_SHA = "d" * 64
_RECEIPT_SHA = "e" * 64


def test_atomic_reserve_blocks_concurrent_dispatch_and_settle_releases(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dispatch_journal.sqlite3"
    boot_id = generate_boot_id()

    with DispatchJournal(db_path, clock=lambda: _NOW) as journal:
        rec = journal.begin_dispatch(
            operation_id="op-1",
            tenant_id="tenant-acme",
            entity_id="INV-100",
            secondary_entity_id="SUB-1",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id=boot_id,
            lease_epoch=1,
        )
        assert rec.phase == JournalPhase.DISPATCHING
        assert rec.owner_boot_id == boot_id
        assert rec.lease_epoch == 1
        assert journal.is_entity_held("tenant-acme", "INV-100") is True

        # Concurrent dispatch for the same (tenant_id, entity_id) is atomically blocked.
        with pytest.raises(EntityHoldActiveError) as exc_info:
            journal.begin_dispatch(
                operation_id="op-2",
                tenant_id="tenant-acme",
                entity_id="INV-100",
                intent_sha256=_INTENT_SHA,
                pre_state_sha256=_PRE_SHA,
                expected_post_state_sha256=_POST_SHA,
                owner_boot_id=boot_id,
                lease_epoch=1,
            )
        assert exc_info.value.active_hold.operation_id == "op-1"

        # Different entity in same tenant is NOT blocked.
        other = journal.begin_dispatch(
            operation_id="op-other",
            tenant_id="tenant-acme",
            entity_id="INV-200",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id=boot_id,
            lease_epoch=1,
        )
        assert other.phase == JournalPhase.DISPATCHING

        # Authoritative terminal settlement releases the hold cleanly.
        settled = journal.settle_terminal(
            "op-1", confirmed=True, receipt_sha256=_RECEIPT_SHA
        )
        assert settled.phase == JournalPhase.SETTLED_CONFIRMED
        assert settled.receipt_sha256 == _RECEIPT_SHA
        assert journal.is_entity_held("tenant-acme", "INV-100") is False
        assert journal.get_active_hold("tenant-acme", "INV-100") is None

        # Subsequent dispatch now succeeds.
        rec2 = journal.begin_dispatch(
            operation_id="op-3",
            tenant_id="tenant-acme",
            entity_id="INV-100",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id=boot_id,
            lease_epoch=1,
        )
        assert rec2.phase == JournalPhase.DISPATCHING

        # Rejected settlement also releases the hold.
        rejected = journal.settle_terminal(
            "op-3", confirmed=False, receipt_sha256=_RECEIPT_SHA
        )
        assert rejected.phase == JournalPhase.SETTLED_REJECTED
        assert journal.is_entity_held("tenant-acme", "INV-100") is False


def test_uncertain_timeout_keeps_hold_locked_and_refuses_absence_without_proof(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dispatch_journal.sqlite3"
    with DispatchJournal(db_path, clock=lambda: _NOW) as journal:
        journal.begin_dispatch(
            operation_id="op-timeout",
            tenant_id="tenant-acme",
            entity_id="PO-42",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id="boot-alpha",
            lease_epoch=1,
        )
        uncertain = journal.mark_uncertain("op-timeout", reason="upstream_timeout")
        assert uncertain.phase == JournalPhase.UNCERTAIN_HELD
        assert journal.is_entity_held("tenant-acme", "PO-42") is True

        # Cannot settle an uncertain hold directly.
        with pytest.raises(InvalidJournalTransitionError):
            journal.settle_terminal(
                "op-timeout", confirmed=False, receipt_sha256=_RECEIPT_SHA
            )

        # Unchanged readback (observed == pre_state_sha256) WITHOUT a typed
        # TerminalProof MUST be refused and keep hold locked!
        with pytest.raises(ReconciliationProofRequiredError):
            journal.reconcile_hold(
                "op-timeout",
                actor_id="operator.alice",
                reason="readback looks unchanged",
                observed_post_state_sha256=_PRE_SHA,
                terminal_proof=None,
            )
        assert journal.is_entity_held("tenant-acme", "PO-42") is True
        active = journal.get_active_hold("tenant-acme", "PO-42")
        assert active is not None
        assert active.phase == JournalPhase.UNCERTAIN_HELD

        proof = TerminalProof(
            proof_kind="server_rejection_receipt",
            source_id="erp-audit-log",
            observed_at_iso="2026-06-15T12:05:00Z",
            evidence_sha256=_RECEIPT_SHA,
            verified_by="operator.alice",
        )

        # Conflicting/unexpected post-state raises ReconciliationMismatchError and keeps hold locked!
        with pytest.raises(ReconciliationMismatchError):
            journal.reconcile_hold(
                "op-timeout",
                actor_id="operator.alice",
                reason="unexpected state",
                observed_post_state_sha256=_UNEXPECTED_SHA,
                terminal_proof=proof,
            )
        assert journal.is_entity_held("tenant-acme", "PO-42") is True

        # Unchanged readback WITH a valid TerminalProof releases as RECONCILED_ABSENT.
        reconciled = journal.reconcile_hold(
            "op-timeout",
            actor_id="operator.alice",
            reason="confirmed rejection in upstream audit log",
            observed_post_state_sha256=_PRE_SHA,
            terminal_proof=proof,
        )
        assert reconciled.phase == JournalPhase.RECONCILED_ABSENT
        assert reconciled.reconciled_by == "operator.alice"
        assert reconciled.receipt_sha256 == _RECEIPT_SHA
        assert journal.is_entity_held("tenant-acme", "PO-42") is False


def test_reconcile_hold_positive_post_state_releases_as_present(tmp_path: Path) -> None:
    db_path = tmp_path / "dispatch_journal.sqlite3"
    with DispatchJournal(db_path, clock=lambda: _NOW) as journal:
        journal.begin_dispatch(
            operation_id="op-present",
            tenant_id="tenant-acme",
            entity_id="PO-77",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id="boot-beta",
            lease_epoch=2,
        )
        journal.mark_uncertain("op-present", reason="readback_network_reset")

        reconciled = journal.reconcile_hold(
            "op-present",
            actor_id="operator.bob",
            reason="fresh readback confirmed expected post-state",
            observed_post_state_sha256=_POST_SHA,
        )
        assert reconciled.phase == JournalPhase.RECONCILED_PRESENT
        assert reconciled.reconciled_by == "operator.bob"
        assert journal.is_entity_held("tenant-acme", "PO-77") is False


def test_crash_and_restart_with_new_boot_id_and_lease_epoch_preserves_hold(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dispatch_journal.sqlite3"

    # Boot 1 starts a dispatch and crashes (never calls settle_terminal).
    with DispatchJournal(db_path, clock=lambda: _NOW) as boot1:
        boot1.begin_dispatch(
            operation_id="op-crash-1",
            tenant_id="tenant-acme",
            entity_id="PO-999",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id="boot-1",
            lease_epoch=1,
        )

    # Boot 2 restarts with a new owner_boot_id and incremented lease_epoch.
    with DispatchJournal(db_path, clock=lambda: _NOW) as boot2:
        assert boot2.is_entity_held("tenant-acme", "PO-999") is True
        active = boot2.get_active_hold("tenant-acme", "PO-999")
        assert active is not None
        assert active.operation_id == "op-crash-1"
        assert active.owner_boot_id == "boot-1"
        assert active.lease_epoch == 1
        assert active.phase == JournalPhase.DISPATCHING

        # New dispatch attempt from boot-2 / epoch-2 is STILL blocked!
        with pytest.raises(EntityHoldActiveError) as exc_info:
            boot2.begin_dispatch(
                operation_id="op-boot2-retry",
                tenant_id="tenant-acme",
                entity_id="PO-999",
                intent_sha256=_INTENT_SHA,
                pre_state_sha256=_PRE_SHA,
                expected_post_state_sha256=_POST_SHA,
                owner_boot_id="boot-2",
                lease_epoch=2,
            )
        assert exc_info.value.active_hold.operation_id == "op-crash-1"

        # Boot-2 starts an unrelated entity dispatch, then runs sweep_stale_dispatches("boot-2").
        boot2.begin_dispatch(
            operation_id="op-boot2-live",
            tenant_id="tenant-acme",
            entity_id="PO-1000",
            intent_sha256=_INTENT_SHA,
            pre_state_sha256=_PRE_SHA,
            expected_post_state_sha256=_POST_SHA,
            owner_boot_id="boot-2",
            lease_epoch=2,
        )
        swept = boot2.sweep_stale_dispatches("boot-2")
        assert [r.operation_id for r in swept] == ["op-crash-1"]
        assert swept[0].phase == JournalPhase.UNCERTAIN_HELD
        assert boot2.is_entity_held("tenant-acme", "PO-999") is True

        # Active boot-2 dispatch was NOT swept.
        live = boot2.get_record("op-boot2-live")
        assert live is not None
        assert live.phase == JournalPhase.DISPATCHING

        # Swept crashed dispatch can now be reconciled!
        reconciled = boot2.reconcile_hold(
            "op-crash-1",
            actor_id="operator.carol",
            reason="confirmed committed after crash sweep",
            observed_post_state_sha256=_POST_SHA,
        )
        assert reconciled.phase == JournalPhase.RECONCILED_PRESENT
        assert boot2.is_entity_held("tenant-acme", "PO-999") is False
