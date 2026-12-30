"""Operator Golden-Path CLI for governed OpenAdapt runners.

Callable programmatically or via ``python -m openadapt.runner_cli ...``:

- ``status``: renders exactly one of the 4 clear operator states
  (``Ready``, ``Needs approval``, ``Paused``, ``Check the record``) without
  ever exposing raw internal error codes or stack traces to operators.
- ``pack-verify``: verifies a ``SignedWorkflowPack`` JSON file against a
  trusted Ed25519 public key and optional anti-rollback ``PackWatermarkStore``.
- ``reconcile``: lists or reconciles ``UNCERTAIN_HELD`` operations in a
  ``DispatchJournal`` using evidence-gated ``TerminalProof`` verification.
- ``verify-receipt``: verifies a ``CapabilityReceipt`` JSON file's canonical
  payload SHA-256 digest and Ed25519 signature.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from openadapt.capability_actuators import (
    CapabilityReceipt,
    verify_capability_receipt,
)
from openadapt.dispatch_journal import (
    ACTIVE_HOLD_PHASES,
    DispatchJournal,
    DispatchJournalError,
    DispatchRecord,
    JournalPhase,
    TerminalProof,
)
from openadapt.workflow_pack import (
    PackWatermarkStore,
    SignedWorkflowPack,
    WorkflowPackVerificationError,
    verify_workflow_pack,
)
from openadapt.workstation_profile import decode_ed25519_public_key

OperatorState = Literal[
    "Ready",
    "Needs approval",
    "Paused",
    "Check the record",
]

OPERATOR_STATES: tuple[OperatorState, ...] = (
    "Ready",
    "Needs approval",
    "Paused",
    "Check the record",
)

_STATE_SUMMARIES: dict[OperatorState, str] = {
    "Ready": "The runner is ready for the next task.",
    "Needs approval": "A pending task is waiting for your approval before continuing.",
    "Paused": "Automation is currently paused on this workstation.",
    "Check the record": (
        "A previous action needs a quick check in the target record before continuing."
    ),
}


@dataclass(frozen=True)
class OperatorStatusView:
    """Operator-safe status summary with zero raw internal error codes."""

    state: OperatorState
    summary: str
    pending_record_checks: int = 0
    pending_approvals: int = 0


def _list_active_hold_records(journal_path: Path) -> list[DispatchRecord]:
    if not journal_path.is_file():
        return []
    placeholders = ",".join("?" for _ in ACTIVE_HOLD_PHASES)
    phases = tuple(p.value for p in ACTIVE_HOLD_PHASES)
    conn = sqlite3.connect(str(journal_path))
    try:
        rows = conn.execute(
            f"SELECT operation_id FROM dispatch_journal WHERE phase IN ({placeholders}) "
            "ORDER BY created_at_iso ASC",
            phases,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    records: list[DispatchRecord] = []
    with DispatchJournal(journal_path) as journal:
        for (op_id,) in rows:
            rec = journal.get_record(str(op_id))
            if rec is not None:
                records.append(rec)
    return records


def classify_operator_state(
    *,
    journal_path: Path | None = None,
    pending_approvals: int = 0,
    paused: bool = False,
    revoked: bool = False,
    panic_stop: bool = False,
    screen_locked: bool = False,
) -> OperatorStatusView:
    """Classify workstation state into one of the 4 clear operator states.

    Priority (fail-closed):
    1. ``Check the record`` — any active hold or unconfirmed dispatch in journal.
    2. ``Paused`` — paused, panic stop, revoked session, or locked screen.
    3. ``Needs approval`` — one or more items awaiting human approval.
    4. ``Ready`` — clear to run.
    """
    active_holds = (
        len(_list_active_hold_records(journal_path))
        if journal_path is not None and journal_path.is_file()
        else 0
    )

    if active_holds > 0:
        return OperatorStatusView(
            state="Check the record",
            summary=_STATE_SUMMARIES["Check the record"],
            pending_record_checks=active_holds,
            pending_approvals=max(0, int(pending_approvals)),
        )
    if paused or revoked or panic_stop or screen_locked:
        return OperatorStatusView(
            state="Paused",
            summary=_STATE_SUMMARIES["Paused"],
            pending_record_checks=0,
            pending_approvals=max(0, int(pending_approvals)),
        )
    if int(pending_approvals) > 0:
        return OperatorStatusView(
            state="Needs approval",
            summary=_STATE_SUMMARIES["Needs approval"],
            pending_record_checks=0,
            pending_approvals=int(pending_approvals),
        )
    return OperatorStatusView(
        state="Ready",
        summary=_STATE_SUMMARIES["Ready"],
        pending_record_checks=0,
        pending_approvals=0,
    )


def _load_key_text(raw_or_path: str) -> str:
    candidate = Path(raw_or_path)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8").strip()
    return raw_or_path.strip()


def cmd_status(args: argparse.Namespace) -> int:
    """Render operator status in human-friendly or JSON format."""
    journal_path = Path(args.journal) if args.journal else None
    view = classify_operator_state(
        journal_path=journal_path,
        pending_approvals=args.pending_approvals,
        paused=args.paused,
        revoked=args.revoked,
        panic_stop=args.panic_stop,
        screen_locked=args.screen_locked,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "state": view.state,
                    "summary": view.summary,
                    "pending_record_checks": view.pending_record_checks,
                    "pending_approvals": view.pending_approvals,
                },
                indent=2,
            )
        )
    else:
        print(f"Status: {view.state}")
        print(view.summary)
    return 0


def cmd_pack_verify(args: argparse.Namespace) -> int:
    """Verify a SignedWorkflowPack JSON file and optional anti-rollback watermark."""
    pack_path = Path(args.pack)
    if not pack_path.is_file():
        print(f"Pack file not found: {pack_path}", file=sys.stderr)
        return 1

    try:
        raw_pack = json.loads(pack_path.read_text(encoding="utf-8"))
        signed_pack = SignedWorkflowPack.model_validate(raw_pack)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"Pack verification failed: invalid pack format ({exc})", file=sys.stderr)
        return 1

    key_text = _load_key_text(args.public_key)
    trusted_keys: dict[str, str] | list[str] = (
        {args.key_id: key_text} if args.key_id else [key_text]
    )

    watermark_store: PackWatermarkStore | None = None
    try:
        min_serial = 1
        if args.watermark_db:
            watermark_store = PackWatermarkStore(Path(args.watermark_db))
            min_serial = watermark_store.get_pack_min_serial(signed_pack.pack.pack_id)
        verified = verify_workflow_pack(
            signed_pack,
            trusted_keys,
            min_serial=min_serial,
        )
        if watermark_store is not None and args.advance_watermark:
            watermark_store.advance_pack_serial(verified.pack_id, verified.serial)
    except WorkflowPackVerificationError as exc:
        print(f"Pack verification failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if watermark_store is not None:
            watermark_store.close()

    result = {
        "verified": True,
        "pack_id": verified.pack_id,
        "serial": verified.serial,
        "operations": len(verified.operations),
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Verified workflow pack {verified.pack_id} "
            f"(serial {verified.serial}, {len(verified.operations)} operations)."
        )
    return 0


def _record_summary(rec: DispatchRecord) -> dict[str, str]:
    return {
        "operation_id": rec.operation_id,
        "entity_id": rec.entity_id,
        "phase": rec.phase.value,
        "updated_at": rec.updated_at_iso,
    }


def cmd_reconcile(args: argparse.Namespace) -> int:
    """List active holds or reconcile an UNCERTAIN_HELD operation with typed proof."""
    journal_path = Path(args.journal)
    if not journal_path.is_file():
        print(f"Journal file not found: {journal_path}", file=sys.stderr)
        return 1

    if args.list:
        holds = _list_active_hold_records(journal_path)
        if args.json:
            print(json.dumps([_record_summary(r) for r in holds], indent=2))
        elif not holds:
            print("No items need reconciliation.")
        else:
            for rec in holds:
                print(
                    f"- {rec.operation_id} (entity={rec.entity_id}, "
                    f"phase={rec.phase.value})"
                )
        return 0

    if not args.operation_id or not args.outcome or not args.actor:
        print(
            "reconcile requires --list or (--operation-id, --outcome, --actor).",
            file=sys.stderr,
        )
        return 2

    with DispatchJournal(journal_path) as journal:
        existing = journal.get_record(args.operation_id)
        if existing is None:
            print(
                f"Reconciliation failed: operation {args.operation_id!r} not found.",
                file=sys.stderr,
            )
            return 1

        is_present = {"confirmed": True, "absent": False}[args.outcome]
        if args.observed_state_sha256:
            observed_sha = args.observed_state_sha256
        elif is_present:
            observed_sha = existing.expected_post_state_sha256
        else:
            observed_sha = existing.pre_state_sha256

        proof: TerminalProof | None = None
        if not is_present:
            if not args.evidence:
                print(
                    "Reconciling an absent outcome requires --evidence describing the verification proof.",
                    file=sys.stderr,
                )
                return 2
            evidence_sha = (
                args.evidence_sha256
                or hashlib.sha256(args.evidence.encode("utf-8")).hexdigest()
            )
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            proof = TerminalProof(
                proof_kind=args.proof_kind,
                source_id=args.source_id,
                observed_at_iso=now_iso,
                evidence_sha256=evidence_sha,
                verified_by=args.actor,
            )

        reason = args.evidence or f"Reconciled as {args.outcome} by {args.actor}"
        try:
            settled = journal.reconcile_hold(
                args.operation_id,
                actor_id=args.actor,
                reason=reason,
                observed_post_state_sha256=observed_sha,
                terminal_proof=proof,
            )
        except (DispatchJournalError, ValueError) as exc:
            print(f"Reconciliation failed: {exc}", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(_record_summary(settled), indent=2))
    else:
        label = (
            "confirmed in target record"
            if settled.phase == JournalPhase.RECONCILED_PRESENT
            else "verified absent from target record"
        )
        print(f"Reconciled {settled.operation_id}: {label}.")
    return 0


def verify_receipt(
    receipt_or_path: CapabilityReceipt | Path | str | dict[str, Any],
    trusted_public_key: Ed25519PublicKey | Path | str,
) -> bool:
    """Verify a ``CapabilityReceipt`` (instance, dict, or JSON file) against an Ed25519 key."""
    if isinstance(receipt_or_path, CapabilityReceipt):
        receipt = receipt_or_path
    elif isinstance(receipt_or_path, dict):
        receipt = CapabilityReceipt(**receipt_or_path)
    else:
        receipt_path = Path(receipt_or_path)
        if not receipt_path.is_file():
            return False
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        receipt = CapabilityReceipt(**raw)

    if isinstance(trusted_public_key, Ed25519PublicKey):
        pub_key = trusted_public_key
    else:
        key_text = _load_key_text(str(trusted_public_key))
        pub_key = decode_ed25519_public_key(key_text)

    return verify_capability_receipt(receipt, trusted_public_key=pub_key)


def cmd_verify_receipt(args: argparse.Namespace) -> int:
    """Verify a CapabilityReceipt JSON file's payload digest and Ed25519 signature."""
    receipt_path = Path(args.receipt)
    if not receipt_path.is_file():
        print(f"Receipt file not found: {receipt_path}", file=sys.stderr)
        return 1

    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("receipt JSON must be an object")
        receipt = CapabilityReceipt(**raw)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(
            f"Receipt verification failed: invalid receipt format ({exc})",
            file=sys.stderr,
        )
        return 1

    key_text = _load_key_text(args.public_key)
    try:
        pub_key = decode_ed25519_public_key(key_text)
    except ValueError as exc:
        print(
            f"Receipt verification failed: invalid public key ({exc})", file=sys.stderr
        )
        return 1
    verified = verify_capability_receipt(receipt, trusted_public_key=pub_key)
    if not verified:
        if args.json:
            print(
                json.dumps(
                    {
                        "verified": False,
                        "operation_id": receipt.operation_id,
                        "receipt_sha256": receipt.receipt_sha256,
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"Receipt verification FAILED for operation {receipt.operation_id}.",
                file=sys.stderr,
            )
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "verified": True,
                    "operation_id": receipt.operation_id,
                    "status": receipt.status,
                    "receipt_sha256": receipt.receipt_sha256,
                },
                indent=2,
            )
        )
    else:
        print(
            f"Verified receipt for operation {receipt.operation_id} "
            f"(status={receipt.status}, sha256={receipt.receipt_sha256[:16]}...)."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the ``openadapt.runner_cli`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="openadapt-runner",
        description="Operator Golden-Path CLI for governed OpenAdapt runners.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show the current operator state.")
    p_status.add_argument(
        "--journal", default=None, help="Path to DispatchJournal SQLite DB."
    )
    p_status.add_argument("--pending-approvals", type=int, default=0)
    p_status.add_argument("--paused", action="store_true")
    p_status.add_argument("--revoked", action="store_true")
    p_status.add_argument("--panic-stop", action="store_true")
    p_status.add_argument("--screen-locked", action="store_true")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_pack = sub.add_parser("pack-verify", help="Verify a signed workflow pack.")
    p_pack.add_argument(
        "--pack", required=True, help="Path to SignedWorkflowPack JSON."
    )
    p_pack.add_argument(
        "--public-key",
        required=True,
        help="Ed25519 public key (base64/hex or file path).",
    )
    p_pack.add_argument("--key-id", default=None, help="Expected signing key ID.")
    p_pack.add_argument(
        "--watermark-db", default=None, help="Optional PackWatermarkStore SQLite DB."
    )
    p_pack.add_argument("--advance-watermark", action="store_true")
    p_pack.add_argument("--json", action="store_true")
    p_pack.set_defaults(func=cmd_pack_verify)

    p_rec = sub.add_parser("reconcile", help="List or reconcile held operations.")
    p_rec.add_argument(
        "--journal", required=True, help="Path to DispatchJournal SQLite DB."
    )
    p_rec.add_argument("--list", action="store_true", help="List active holds.")
    p_rec.add_argument("--operation-id", default=None)
    p_rec.add_argument("--outcome", choices=["confirmed", "absent"], default=None)
    p_rec.add_argument(
        "--actor", default=None, help="Operator ID performing reconciliation."
    )
    p_rec.add_argument(
        "--evidence",
        default=None,
        help="Verification note required for absent outcome.",
    )
    p_rec.add_argument("--proof-kind", default="quiescence_verified_absence")
    p_rec.add_argument("--source-id", default="operator-record-check")
    p_rec.add_argument("--evidence-sha256", default=None)
    p_rec.add_argument("--observed-state-sha256", default=None)
    p_rec.add_argument("--json", action="store_true")
    p_rec.set_defaults(func=cmd_reconcile)

    p_rcpt = sub.add_parser(
        "verify-receipt",
        help="Verify a CapabilityReceipt Ed25519 signature and payload digest.",
    )
    p_rcpt.add_argument(
        "--receipt", required=True, help="Path to CapabilityReceipt JSON."
    )
    p_rcpt.add_argument(
        "--public-key",
        required=True,
        help="Ed25519 public key (base64/hex or file path).",
    )
    p_rcpt.add_argument("--json", action="store_true")
    p_rcpt.set_defaults(func=cmd_verify_receipt)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m openadapt.runner_cli``."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
