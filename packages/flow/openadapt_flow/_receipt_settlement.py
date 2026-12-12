"""Publish, settle and correct a resumed run's report under the receipt lock.

Part of :mod:`openadapt_flow.receipt_record`, which re-exports every name here.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Optional,
)

if TYPE_CHECKING:
    pass

from openadapt_flow import _receipt_run_dir
from openadapt_flow._receipt_run_dir import (
    ReceiptRecordError,
    held_sealed,
    rename_in_run,
    unlink_in_run,
)

#: A durable resume's terminal report, saved before it is installed as
#: ``report.json``: while it is in the run, ``report.json`` is not the
#: run's outcome.
TERMINAL_CANDIDATE = ".report.terminal-candidate.json"


def promote_report(run: Path, candidate: Path) -> None:
    """Install ``candidate``, a report already saved in ``run``, as its
    ``report.json`` (a durable resume's terminal report), under
    :func:`receipt_lock` like every other replacement of ``report.json``, so
    a Seal or receipt never publishes over a report replaced after it read
    it. In an encrypted run the rename is a sealed rewrite."""
    from openadapt_flow import sealed_set

    with _receipt_run_dir.receipt_lock(run) as pinned:
        candidate = pinned / candidate.name
        if held_sealed(pinned):
            _receipt_run_dir.publish_file(
                pinned / "report.json", sealed_set.read_bytes(candidate)
            )
            sealed_set.unlink(candidate)
        else:
            rename_in_run(pinned, candidate.name, "report.json")


#: A durable resume's settlement barrier: written before its terminal report
#: is installed and removed only once the pause is consumed and the ledger
#: projection (or its fail-closed correction) is bound. While it is in the
#: run, ``report.json`` may still change (a ``FAILED`` correction) or no
#: longer match the durable state (a failed commit): nothing signs it.
SETTLEMENT_BARRIER = ".settlement.pending"


def publish_resumed_report(
    run: Path,
    candidate: Path,
    complete: Callable[[Path], None],
    *,
    attempt: str,
    report_sha256: str,
) -> None:
    """Settle a durable resume: raise its :data:`SETTLEMENT_BARRIER`, install
    its terminal ``candidate`` as ``report.json`` (the verified bytes read
    once, never the candidate re-read or renamed), then ``complete`` (consume the pause, in the run pinned), in one
    :func:`receipt_lock` hold. The pause is never cleared while the
    pre-resume report is still ``report.json``, and no Seal or receipt reads
    between the two; a crash between them leaves the pause, which refuses
    signing (``restartable_run``). The barrier stays (refusing signing,
    ``settlement_pending``) after a failed commit or a crash, until
    :func:`settle_resumed_report` lowers it. It names the run held (device
    and inode), the continuation ``attempt`` and ``report_sha256``, the
    digest the terminal commit prepared, so it is lowered only for that
    report. A candidate that is no longer those bytes refuses
    (``settlement_mismatch``) before anything is installed or consumed: the
    pause stays and ``report.json`` is untouched."""
    from openadapt_flow import sealed_set

    _require_attempt(attempt)
    with _receipt_run_dir.receipt_lock(run) as pinned:
        # Read once: these verified bytes are what is installed, never the
        # candidate's name again (a file restored there meanwhile).
        data = require_candidate(pinned / candidate.name, report_sha256)
        _receipt_run_dir.publish_file(
            pinned / SETTLEMENT_BARRIER, _barrier(pinned, attempt, report_sha256)
        )
        _receipt_run_dir.save_report_bytes(pinned, pinned / "report.json", data)
        if held_sealed(pinned):
            sealed_set.unlink(pinned / candidate.name, missing_ok=True)
        else:
            unlink_in_run(pinned / candidate.name)
        complete(pinned)


def require_candidate(candidate: Path, report_sha256: str) -> bytes:
    """``candidate``'s bytes, read once under :func:`receipt_lock`, refused
    (``settlement_mismatch``) unless their digest is ``report_sha256``: a
    terminal candidate another writer saved over the one prepared is never
    fenced or installed."""
    with _receipt_run_dir.receipt_lock(candidate.parent) as pinned:
        try:
            data = _receipt_run_dir.read_in_run(pinned / candidate.name)
        except OSError as exc:
            raise ReceiptRecordError("settlement_mismatch", str(exc)) from exc
        # Compared under the hold: a caller that keeps holding it (terminal
        # preparation) fences these bytes before another writer can save.
        if _sha256_tag(data) != report_sha256:
            raise ReceiptRecordError(
                "settlement_mismatch",
                f"{candidate.name} is not the terminal report prepared",
            )
    return data


def _require_attempt(attempt: Optional[str]) -> None:
    """Refuse (``settlement_mismatch``) a settlement with no attempt: every
    barrier names the continuation attempt that raised it."""
    if not isinstance(attempt, str) or not attempt:
        raise ReceiptRecordError(
            "settlement_mismatch", "a settlement names its continuation attempt"
        )


def _sha256_tag(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _barrier(pinned: Path, attempt: str, report_sha256: str) -> bytes:
    """A settlement barrier's bytes: the run held, its attempt, its report."""
    run = list(
        _receipt_run_dir._run_identity(pinned, _receipt_run_dir.held_directory(pinned))
    )
    record = {"run": run, "attempt": attempt, "report_sha256": report_sha256}
    return (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")


def _check_settlement(pinned: Path, attempt: str, report_sha256: str, now: str) -> None:
    """Refuse (``settlement_mismatch``) unless the held run's barrier names
    this run (device and inode), ``attempt`` (never none) and ``report_sha256``,
    and ``report.json`` is now the report whose digest is ``now``: a report
    saved meanwhile by another writer is never settled as this one."""
    try:
        record = json.loads(_receipt_run_dir.read_in_run(pinned / SETTLEMENT_BARRIER))
        report = _sha256_tag(_receipt_run_dir.read_in_run(pinned / "report.json"))
    except (OSError, ValueError) as exc:
        raise ReceiptRecordError("settlement_mismatch", str(exc)) from exc
    held = list(
        _receipt_run_dir._run_identity(pinned, _receipt_run_dir.held_directory(pinned))
    )
    if (
        not isinstance(record, dict)
        or record.get("run") != held
        or not attempt
        or record.get("attempt") != attempt
        or record.get("report_sha256") != report_sha256
        or report != now
    ):
        raise ReceiptRecordError(
            "settlement_mismatch",
            "the settlement barrier or report.json is not the report settled",
        )


def rebind_settlement(
    run: Path,
    *,
    attempt: str,
    report_sha256: str,
    previous_sha256: Optional[str] = None,
) -> None:
    """Check a raised :data:`SETTLEMENT_BARRIER` names its continuation
    ``attempt`` (the terminal commit's), or, with ``previous_sha256``, move
    it from that report to its fail-closed ``FAILED`` correction
    ``report_sha256``, which must be ``report.json`` now
    (``settlement_mismatch`` otherwise; the barrier is kept)."""
    _require_attempt(attempt)
    with _receipt_run_dir.receipt_lock(run) as pinned:
        _check_settlement(
            pinned, attempt, previous_sha256 or report_sha256, report_sha256
        )
        _receipt_run_dir.publish_file(
            pinned / SETTLEMENT_BARRIER, _barrier(pinned, attempt, report_sha256)
        )


def correct_resumed_report(
    run: Path, *, attempt: str, original_sha256: str, corrected: bytes
) -> str:
    """Install ``corrected``, a durable resume's fail-closed ``FAILED``
    correction, as ``report.json`` and move its :data:`SETTLEMENT_BARRIER`
    to it, in one :func:`receipt_lock` hold, and give its digest. Before a
    byte is written the barrier must name ``attempt`` and
    ``original_sha256`` and ``report.json`` still be that report: one saved
    over it meanwhile (even one newline apart) refuses
    (``settlement_mismatch``), left as it is with the barrier kept."""
    _require_attempt(attempt)
    corrected_sha256 = _sha256_tag(corrected)
    with _receipt_run_dir.receipt_lock(run) as pinned:
        _check_settlement(pinned, attempt, original_sha256, original_sha256)
        _receipt_run_dir.save_report_bytes(pinned, pinned / "report.json", corrected)
        rebind_settlement(
            pinned,
            attempt=attempt,
            report_sha256=corrected_sha256,
            previous_sha256=original_sha256,
        )
    return corrected_sha256


def settle_resumed_report(run: Path, *, report_sha256: str, attempt: str) -> None:
    """Lower a durable resume's :data:`SETTLEMENT_BARRIER` (under
    :func:`receipt_lock`) once its pause is consumed and its final report's
    ledger projection or fail-closed correction is bound: only when the
    barrier names the run held, ``attempt`` and ``report_sha256``, and
    ``report.json`` is still that report (``settlement_mismatch`` otherwise,
    the barrier kept and signing still refused). ``attempt`` is required."""
    from openadapt_flow import sealed_set

    _require_attempt(attempt)
    with _receipt_run_dir.receipt_lock(run) as pinned:
        _check_settlement(pinned, attempt, report_sha256, report_sha256)
        if held_sealed(pinned):
            sealed_set.unlink(pinned / SETTLEMENT_BARRIER, missing_ok=True)
        else:
            unlink_in_run(pinned / SETTLEMENT_BARRIER)


def settled_pause(run_dir: Path) -> Any:
    """The run's durable pause (None when it has none), refused while the
    run can still continue (``restartable_run``), while its state can't be
    read (``settlement_unknown``), while a durable resume's terminal report
    is saved but not yet ``report.json`` (``resume_unpublished``), or while
    its settlement is not yet bound (``settlement_pending``): only a settled
    run's report is signed.

    No pause is "none" only when nothing is at either name of the pause
    record (``ENOENT``) and no sealed index records one. Either name is read
    as a regular file only, never through a link and without blocking,
    before its record is believed: a link (to a valid record included), a
    directory, a FIFO, a record that reads as JSON ``null`` or anything
    unreadable there is unknown state, never "settled"."""
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        PENDING_FILENAME,
        CheckpointStore,
    )

    try:
        # Written and removed on disk, never through a sealed writer (a set
        # only adopts it), so judged by what is on disk alone.
        names = (PENDING_FILENAME, PENDING_FILENAME + ENC_SUFFIX)
        present = [name for name in names if _on_disk(run_dir / name)]
        for name in present:
            _regular_on_disk(run_dir / name)
        pending = CheckpointStore(run_dir).bound_to(run_dir).read_pending()
        if pending is None and present:
            raise ValueError("the durable pause record is unreadable")
    except Exception as exc:
        raise ReceiptRecordError(
            "settlement_unknown", "cannot read durable run state"
        ) from exc
    if pending is not None and pending.status in {"pending", "approved", "continuing"}:
        raise ReceiptRecordError(
            "restartable_run", "the durable run can still continue"
        )
    try:
        unpublished = _run_entry(run_dir / TERMINAL_CANDIDATE)
        unsettled = _run_entry(run_dir / SETTLEMENT_BARRIER)
    except Exception as exc:
        raise ReceiptRecordError(
            "settlement_unknown", "cannot read durable run state"
        ) from exc
    if unpublished:
        raise ReceiptRecordError(
            "resume_unpublished",
            "a durable resume's terminal report is not yet report.json",
        )
    if unsettled:
        raise ReceiptRecordError(
            "settlement_pending",
            "a durable resume's terminal commit or ledger projection is unbound",
        )
    return pending


def _regular_on_disk(path: Path) -> None:
    """Refuse (``OSError``) unless ``path`` is a regular file, opened without
    following a link or blocking (through the held run's handle when this
    thread holds its lock)."""
    from openadapt_flow.private_file import read_regular_file

    handle = _receipt_run_dir.held_directory(path.parent)
    if handle is None:
        read_regular_file(path)
    else:
        read_regular_file(Path(path.name), dir_fd=handle)


def _on_disk(path: Path) -> bool:
    """Whether any entry (a dangling link or a directory included) is at
    ``path``; only "no such file" is absent, anything else raises."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _run_entry(path: Path) -> bool:
    """Whether anything is at ``path`` in a run: any entry (a dangling link
    or a directory included), or a file its sealed set holds or its index
    records. Only "no such file" is absent; anything that can't be looked
    at raises."""
    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import recorded_in_index

    if _on_disk(path):
        return True
    if not held_sealed(path.parent):
        return False
    return sealed_set.is_file(path) or recorded_in_index(path)
