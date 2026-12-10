"""Attach a Cloud-signed Execute receipt (the Seal) to a local run report.

When a governed run is connected to OpenAdapt Cloud Execute, Cloud issues an
``ExecuteEvidenceReceiptV1`` for the execution and, when its signing key is
configured, a ``seal_signature`` (``openadapt.seal-signature/v1``, Ed25519).
This module fetches that receipt after a VERIFIED local outcome and writes it
into the run's ``report.json`` as ``execute_receipt`` with the Cloud
``cloud_execution_id`` it belongs to. ``openadapt-agent`` then reports
``sealed: true`` only if the signature verifies against keys a person pinned.

Fail closed, never upgrade:

* Nothing is fetched unless the local report is ``VERIFIED``.
* Cloud must report the execution terminal with a verified outcome, and the
  receipt must name the same execution, carry a verified outcome, and carry a
  ``seal_signature``. Anything else attaches nothing.
* This module does not decide whether the Seal is genuine. It never
  verifies or trusts the signature; verification belongs to the holder's
  pinned keys (``openadapt-agent seal verify``).
* The report as it was before attaching is kept as ``report.pre-seal.json``
  so any earlier digest of the report stays checkable.

Configuration (or the matching keyword arguments):

* ``OPENADAPT_CLOUD_EXECUTION_ID`` - the Cloud execution this run belongs to.
* ``OPENADAPT_EXECUTE_API_KEY`` - an Execute API key for that org.
* ``OPENADAPT_CLOUD_URL`` - default ``https://app.openadapt.ai``.

In strict no-outbound mode (``OPENADAPT_NO_OUTBOUND=1``) nothing is fetched
and the result is ``no_outbound``.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

DEFAULT_CLOUD_URL = "https://app.openadapt.ai"
RECEIPT_SCHEMA = "openadapt.execute-evidence-receipt/v1"
SEAL_SIGNATURE_SCHEMA = "openadapt.seal-signature/v1"
_SEALABLE = {"verified", "rolled_back_verified"}
_EXECUTION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MAX_RECEIPT_BYTES = 65536

#: (method, url, headers) -> (status, body bytes). Injected by tests.
Transport = Callable[[str, str, Mapping[str, str]], "tuple[int, bytes]"]


class CloudSealError(RuntimeError):
    """A closed reason the receipt was not attached."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class AttachResult:
    attached: bool
    code: str
    execution_id: Optional[str] = None


def _default_transport(
    method: str, url: str, headers: Mapping[str, str]
) -> "tuple[int, bytes]":
    import httpx

    with httpx.Client(timeout=20.0, follow_redirects=False) as client:
        response = client.request(method, url, headers=dict(headers))
        return response.status_code, response.content[: MAX_RECEIPT_BYTES + 1]


def _get_json(transport: Transport, url: str, api_key: str) -> "tuple[int, Any]":
    status, body = transport(
        "GET", url, {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    )
    if len(body) > MAX_RECEIPT_BYTES:
        raise CloudSealError("response_too_large")
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CloudSealError("malformed_response") from exc


def fetch_sealed_receipt(
    execution_id: str,
    *,
    api_key: str,
    cloud_url: str = DEFAULT_CLOUD_URL,
    transport: Optional[Transport] = None,
    attempts: int = 6,
    delay_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Return Cloud's signed receipt for a verified execution, or raise."""
    if not isinstance(execution_id, str) or not _EXECUTION_ID.match(execution_id):
        raise CloudSealError("invalid_execution_id")
    if not api_key:
        raise CloudSealError("missing_api_key")
    base = cloud_url.rstrip("/")
    if not base.startswith("https://") and not re.match(
        r"^http://(127\.0\.0\.1|localhost)(:\d+)?$", base
    ):
        raise CloudSealError("insecure_cloud_url")
    transport = transport or _default_transport
    for attempt in range(max(1, attempts)):
        status, payload = _get_json(
            transport, f"{base}/api/v1/executions/{execution_id}/receipt", api_key
        )
        if status == 200:
            break
        # Cloud says the evidence is still being verified: retry briefly.
        if status == 409 and isinstance(payload, Mapping) and attempt + 1 < attempts:
            sleep(delay_s)
            continue
        code = (
            (payload.get("code") or payload.get("error"))
            if isinstance(payload, Mapping)
            else None
        )
        raise CloudSealError(
            "receipt_unavailable", f"HTTP {status} {code or ''}".strip()
        )
    else:  # pragma: no cover - loop always breaks or raises
        raise CloudSealError("receipt_unavailable")
    if not isinstance(payload, dict):
        raise CloudSealError("malformed_receipt")
    if payload.get("schema_version") != RECEIPT_SCHEMA:
        raise CloudSealError("malformed_receipt", "unexpected schema_version")
    if payload.get("execution_id") != execution_id:
        raise CloudSealError("execution_mismatch")
    if payload.get("outcome") not in _SEALABLE:
        raise CloudSealError("not_verified")
    sig = payload.get("seal_signature")
    if not isinstance(sig, Mapping) or sig.get("schema") != SEAL_SIGNATURE_SCHEMA:
        raise CloudSealError(
            "unsigned", "Cloud issued no Seal signature for this receipt"
        )
    if sig.get("run_id") != execution_id:
        raise CloudSealError("execution_mismatch")
    return payload


def attach_receipt(
    run_dir: Path, receipt: Mapping[str, Any], execution_id: str
) -> Path:
    """Write ``receipt`` into ``run_dir/report.json``; keep the prior report.

    Read, changed and replaced under the run's receipt lock, as every
    replacement of ``report.json`` is, so a Seal or receipt never publishes
    over a report replaced after it read it."""
    from openadapt_flow.receipt_record import receipt_lock

    with receipt_lock(Path(run_dir)) as pinned:
        return _attach_receipt_locked(pinned, receipt, execution_id)


def _attach_receipt_locked(
    run_dir: Path, receipt: Mapping[str, Any], execution_id: str
) -> Path:
    from openadapt_flow.receipt_record import held_sealed, read_in_run_with_stat

    report_path = Path(run_dir) / "report.json"
    # Through the run's sealed set when it is encrypted, else a regular file
    # only, read without blocking: a FIFO there would stall this attach, and
    # every signer waiting on the run's lock. In plaintext the file read, as
    # the very descriptor that read it saw it (never a second look by name),
    # is the one report.json's swap must displace.
    raw, read_as = read_in_run_with_stat(report_path)
    sealed = held_sealed(report_path.parent)
    report = json.loads(raw.decode("utf-8"))
    if not isinstance(report, dict) or report.get("execution_outcome") != "VERIFIED":
        raise CloudSealError("local_not_verified")
    if receipt.get("execution_id") != execution_id:
        raise CloudSealError("execution_mismatch")
    previous = report.get("cloud_execution_id")
    if previous is not None and previous != execution_id:
        raise CloudSealError(
            "execution_mismatch", "report already bound to another execution"
        )
    backup = report_path.with_name("report.pre-seal.json")
    # A report that already holds a receipt is no pre-seal original: its
    # backup must be the one the first attach kept. One bound to this
    # execution but holding no receipt yet is still the original.
    first = "execute_receipt" not in report
    kept = _keep_once(backup, raw, first=first)
    report["cloud_execution_id"] = execution_id
    report["execute_receipt"] = dict(receipt)
    from openadapt_flow.private_file import NO_EXCHANGE
    from openadapt_flow.receipt_record import publish_file

    # Staged owner-only before its first byte (whatever the umask), fsynced,
    # then renamed over report.json through the run's held handle, once the
    # backup kept is checked, right before that rename, to be still there as
    # kept: one gone meanwhile leaves report.json as it is. Encrypted, only
    # a report.json still holding the bytes read is replaced, checked in the
    # sealed writer's own hold (a report committed since, a FAILED one
    # included, is kept: ``report_replaced``). In plaintext the
    # rename is a swap, and once report.json is in place the file it
    # displaced must be the report read (a restore renamed in right before
    # the swap is swapped back, ``report_replaced``) and the backup is
    # checked again (one changed or made readable by others in between
    # swaps the original report back). Without an atomic swap nothing is
    # replaced: a plain replace would leave the original nowhere on disk
    # until that check passes, and a failed check could only write it back
    # by name.
    data = json.dumps(report, indent=2, sort_keys=False) + "\n"

    def displaced(name: str, handle: Optional[int]) -> None:
        _require_read(name, handle, read_as, raw)
        _require_kept(backup, kept)

    try:
        published = publish_file(
            report_path,
            data.encode("utf-8"),
            before_replace=lambda: _require_kept(backup, kept),
            expected=raw if sealed else None,
            exchange=displaced,
        )
    except OSError as exc:
        if exc.errno not in NO_EXCHANGE:
            raise
        raise CloudSealError(
            "backup_unreadable",
            "report.json can't be replaced here without an atomic swap",
        ) from exc
    if not published:
        raise CloudSealError(
            "report_replaced", "report.json was replaced while it was attached"
        )
    return report_path


def _require_read(
    name: str, handle: Optional[int], read_as: Optional[os.stat_result], raw: bytes
) -> None:
    """Refuse (``report_replaced``) unless the file report.json's swap
    displaced (``name``, in ``handle``) is the one read (``read_as``),
    still holding the bytes read (``raw``): a report restored
    at its name meanwhile is put back, never removed."""
    from openadapt_flow.private_file import read_regular_file

    try:
        found = os.stat(name, dir_fd=handle, follow_symlinks=False)
        same = (
            read_as is not None
            and os.path.samestat(found, read_as)
            and read_regular_file(Path(name), dir_fd=handle) == raw
        )
    except OSError:
        same = False
    if not same:
        raise CloudSealError(
            "report_replaced", "report.json was replaced while it was attached"
        )


#: What a kept backup must still be: the file as it was kept (plaintext:
#: its device, inode, size and change times, :func:`_same_file`) and the
#: digest of its bytes.
_Kept = tuple[Optional[os.stat_result], str]


def _keep_once(path: Path, data: bytes, *, first: bool = True) -> _Kept:
    """Write ``data`` (the report bytes read above, never a second open) as
    ``path`` unless it is already there, and give what the backup kept is
    (:func:`_require_kept` checks it again before ``report.json`` is
    replaced). The bytes are staged and fsynced in an owner-only temporary
    file first and only then linked to ``path``, which never replaces an
    existing file or writes through a link: a crash leaves no backup or a
    complete one.

    On a ``first`` attach ``data`` is still the unattached original, so a
    backup already there is checked against it: the same bytes are kept; an
    empty file, a strict prefix of them or anything that is no complete JSON
    report (an older attach's interrupted backup) is replaced by the whole
    original; another complete report is refused (``backup_mismatch``),
    neither overwritten nor left as the only backup. An entry that is no
    regular file (a link, FIFO or directory, which a backup restored
    meanwhile could replace), a file with another name (a hard link), one of
    mode ``000`` or that can't be read refuses (``backup_unreadable``), left
    untouched. On a later attach (``data`` already holds a receipt) the
    first one's backup is kept only while it is a complete JSON report, as
    read here and again when it is kept; none there, or one empty,
    truncated or unparsable, refuses (``backup_unreadable``): nothing is
    ever written to it, so an attached report is never kept as the pre-seal
    original."""
    from openadapt_flow.receipt_record import held_sealed, publish_file

    if not first:
        _require_complete(path, _existing_backup(path))
    elif publish_file(path, data, overwrite=False):
        return _kept(path, data)
    if not held_sealed(path.parent):
        return _keep_plaintext(path, data, first=first)
    existing = _existing_backup(path)
    if existing is None:
        raise CloudSealError("backup_unreadable", f"{path.name} is no regular file")
    if not first:
        return _kept(path, _require_complete(path, existing))
    if existing == data:
        return _kept(path, existing)
    if first and existing and not data.startswith(existing):
        if _complete_report(existing):
            raise CloudSealError(
                "backup_mismatch",
                f"{path.name} holds another report than the unattached report.json",
            )
    # Only over the very bytes examined, checked in the sealed writer's own
    # hold: a backup a restore published since is kept.
    if not publish_file(path, data, expected=existing):
        raise CloudSealError(
            "backup_unreadable", f"{path.name} changed while it was repaired"
        )
    return _kept(path, data)


def _require_complete(path: Path, existing: Optional[bytes]) -> bytes:
    """``existing``, the backup a later attach keeps, when it is a complete
    JSON report; else ``backup_unreadable``."""
    if existing is None or not _complete_report(existing):
        raise CloudSealError(
            "backup_unreadable",
            f"report.json is already attached and {path.name} holds no report",
        )
    return existing


def _kept(path: Path, data: bytes) -> _Kept:
    """The backup ``path`` as kept with ``data``: the file as it is now in a
    plaintext run, and the digest of ``data``."""
    from openadapt_flow.receipt_record import _sha256_tag, held_sealed

    if held_sealed(path.parent):
        return None, _sha256_tag(data)
    found = _backup_entry(path)
    if found is None or not stat.S_ISREG(found.st_mode):
        raise CloudSealError("backup_unreadable", f"{path.name} disappeared")
    return found, _sha256_tag(data)


def _same_file(found: os.stat_result, kept: os.stat_result) -> bool:
    """Whether ``found`` is the file ``kept`` as it was then: its device,
    inode, size and modification and change times. Any write, truncation or
    mode change since, the same inode's included, moves its change time."""
    return (
        found.st_dev,
        found.st_ino,
        found.st_size,
        found.st_mtime_ns,
        found.st_ctime_ns,
    ) == (kept.st_dev, kept.st_ino, kept.st_size, kept.st_mtime_ns, kept.st_ctime_ns)


def _require_kept(path: Path, kept: _Kept) -> None:
    """Refuse (``backup_unreadable``) unless the backup ``path`` is still the
    file kept holding the same bytes: in a plaintext run the same file,
    unchanged since it was kept (:func:`_same_file`), its only name and, on
    POSIX, owner-only, before and after its bytes are read. A backup
    removed, replaced, written in place or made readable by others since it
    was checked, or while it is read, never lets ``report.json`` be replaced
    without it."""
    from openadapt_flow.private_file import _windows
    from openadapt_flow.receipt_record import _sha256_tag

    identity, digest = kept

    def still_there() -> None:
        if identity is not None:
            found = _backup_entry(path)
            if found is None or not _same_file(found, identity) or found.st_nlink != 1:
                raise OSError(errno.ENOENT, "not the backup kept", path.name)
            if not _windows() and found.st_mode & 0o077:
                raise OSError(errno.EACCES, "readable by others", path.name)

    try:
        still_there()
        same = _sha256_tag(_read_kept(path, identity)) == digest
        still_there()  # not removed while it was read
    except OSError as exc:
        raise CloudSealError("backup_unreadable", f"{path.name}: {exc}") from exc
    if not same:
        raise CloudSealError(
            "backup_unreadable", f"{path.name} changed after it was kept"
        )


def _read_kept(path: Path, identity: Optional[os.stat_result]) -> bytes:
    """The kept backup's bytes: through the run's sealed set or held handle
    (:func:`~.receipt_record.read_in_run`); on Windows a plaintext one is
    opened as a backup is (:func:`~.private_file.open_existing_windows`), so
    one no longer owner-only, or no longer its only name, is refused."""
    from openadapt_flow.private_file import _windows, open_existing_windows
    from openadapt_flow.receipt_record import read_in_run

    if identity is None or not _windows():
        return read_in_run(path)
    descriptor = open_existing_windows(os.fspath(path), write=False)
    try:
        chunks = []
        while chunk := os.read(descriptor, 1 << 20):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _backup_entry(path: Path) -> Optional[os.stat_result]:
    """``path`` as it is on disk (never followed), through the run's held
    handle; None when nothing is there."""
    from openadapt_flow.receipt_record import held_directory

    handle = held_directory(path.parent)
    try:
        if handle is None:
            return os.lstat(path)
        return os.stat(path.name, dir_fd=handle, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _keep_plaintext(path: Path, data: bytes, *, first: bool) -> _Kept:
    """:func:`_keep_once` for a plaintext run's existing backup: it is
    opened once, checked and read through that one descriptor. A repair
    never writes into that file (a name linked to it meanwhile would get
    the report): the whole original is staged in a fresh owner-only file
    and renamed over the backup only if, right before, the backup is still
    the file opened, unchanged (:func:`_same_file`), its only name and not
    mode ``000``, holding still the very bytes examined; the rename is an
    atomic swap (refused, ``backup_unreadable``, where there is none, on
    Windows too), and the file it displaced is checked to be that very file
    still, swapped back otherwise
    (``backup_unreadable``; a file restored at its name, linked to it or
    written into meanwhile, a completed restore, is left as it is, even one
    put there between that check and the rename). Nothing about the file
    opened changes before keep,
    repair or refuse is decided: a backup refused or repaired keeps its
    mode; only one kept (the same report) that others may read is made
    owner-only (``backup_unreadable`` when it can't be)."""
    from openadapt_flow.private_file import NO_EXCHANGE
    from openadapt_flow.receipt_record import _sha256_tag, publish_file

    descriptor, existing, found = _open_backup(path)
    try:
        if not first:
            # As read through this descriptor: one emptied or cut off since
            # the look before refuses, never repaired with the attached report.
            _require_complete(path, existing)
        if existing == data or not first:
            # The first attach's backup, or the same report: kept, as it is
            # once owner-only (a mode change moves its change time).
            _owner_only(path, descriptor, found)
            return os.fstat(descriptor), _sha256_tag(existing)
        if first and existing and not data.startswith(existing):
            if _complete_report(existing):
                raise CloudSealError(
                    "backup_mismatch",
                    f"{path.name} holds another report than the unattached report.json",
                )

        def unchanged() -> bool:
            return _same_file(os.fstat(descriptor), found)

        def still_sole() -> None:
            _check_still_named(path, descriptor)
            # On Windows no other handle may write it while it is open
            # (opened sharing read only).
            if not unchanged() or _read_from_start(descriptor) != existing:
                raise CloudSealError(
                    "backup_unreadable", f"{path.name} was written while repaired"
                )
            # Still its name once read: a restore renamed over it while it
            # was read leaves the descriptor on the file it replaced.
            _check_still_named(path, descriptor)

        def displaced(name: str, handle: Optional[int]) -> None:
            # The file the swap took from the backup's name: the one opened,
            # unchanged but for the rename's change time (its mode too: one
            # made mode 000 meanwhile is put back), its only name.
            try:
                old = os.stat(name, dir_fd=handle, follow_symlinks=False)
                opened = os.fstat(descriptor)
                same = (
                    os.path.samestat(old, opened)
                    and os.path.samestat(old, found)
                    and (old.st_size, old.st_mtime_ns, stat.S_IMODE(old.st_mode))
                    == (found.st_size, found.st_mtime_ns, stat.S_IMODE(found.st_mode))
                    and old.st_nlink == 1
                    and _read_from_start(descriptor) == existing
                )
            except OSError:
                same = False
            if not same:
                raise CloudSealError(
                    "backup_unreadable", f"{path.name} was restored while repaired"
                )

        # Without a swap (Windows included) nothing checks the very file a
        # rename would displace, so a restore renamed in right before it
        # would be lost: refused, the backup left as it is.
        try:
            publish_file(path, data, before_replace=still_sole, exchange=displaced)
        except OSError as exc:
            if exc.errno not in NO_EXCHANGE:
                raise
            raise CloudSealError(
                "backup_unreadable",
                f"{path.name} can't be repaired here without an atomic swap",
            ) from exc
        if os.fstat(descriptor).st_nlink != 0:
            raise CloudSealError(
                "backup_unreadable", f"{path.name} was linked while it was repaired"
            )
        return _kept(path, data)
    finally:
        os.close(descriptor)


def _read_from_start(descriptor: int) -> bytes:
    """Every byte of the file open as ``descriptor``, from its start."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(descriptor, 1 << 20):
        chunks.append(chunk)
    return b"".join(chunks)


def _owner_only(path: Path, descriptor: int, found: os.stat_result) -> None:
    """Make the kept backup open as ``descriptor`` owner-only (POSIX) when
    its group or others may read it, and check it is; ``backup_unreadable``
    when it can't be (another account owns it)."""
    from openadapt_flow.private_file import _windows

    if _windows() or not found.st_mode & 0o077:
        return  # Windows: checked owner-only when it was opened
    try:
        os.fchmod(descriptor, 0o600)
        tightened = not os.fstat(descriptor).st_mode & 0o077
    except OSError:
        tightened = False
    if not tightened:
        raise CloudSealError(
            "backup_unreadable", f"{path.name} is readable by others and stays so"
        )


def _open_backup(path: Path) -> tuple[int, bytes, os.stat_result]:
    """The plaintext backup at ``path`` opened read-only on POSIX (through
    the run's held handle, without following a link or blocking; on Windows
    never through a reparse point, sharing delete only while its own
    staging link is removed and held sharing read only from then on,
    :func:`~.private_file.open_existing_windows`), checked and read from
    that descriptor, with what it is; its mode is never changed here (a
    repair never writes through it). Refused (``backup_unreadable``), left
    untouched, before a byte is written: an entry that is no regular file
    (a link, a directory, a FIFO), a file with more than one link (writing
    it would change another name's file), one of mode ``000`` (even for a
    process that may open it anyway), one that is not owner-only on Windows,
    and one that can't be read. A second name that is only the backup's own
    staging file, left by a first attach cut off between linking it and
    removing it, is removed first (:func:`~.private_file.drop_staging_links`):
    any other link still refuses."""
    from openadapt_flow.private_file import (
        _windows,
        drop_staging_links,
        open_binary,
        open_existing_windows,
        reopen_sharing_read_windows,
        require_sole_name_windows,
    )
    from openadapt_flow.receipt_record import held_directory

    handle = held_directory(path.parent)
    name = path if handle is None else path.name
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    def opened(write: bool) -> int:
        if _windows():
            # Its own staging link, if any, is removed before its names
            # are counted (below), never refused at the open.
            return open_existing_windows(
                os.fspath(path), write=write, allow_extra_links=True
            )
        mode = os.O_RDWR if write else os.O_RDONLY
        return open_binary(name, mode | flags, dir_fd=handle)

    descriptor: Optional[int] = None
    try:
        # Windows: read-write first, so no other handle writes it while it
        # is held; POSIX: read-only (nothing is written through it).
        writable = _windows()
        try:
            descriptor = opened(writable)
        except PermissionError:
            writable = False
            descriptor = opened(False)
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode):
            raise CloudSealError("backup_unreadable", f"{path.name} is no regular file")
        if found.st_nlink > 1:
            drop_staging_links(path.parent, path.name, descriptor, dir_fd=handle)
            found = os.fstat(descriptor)
        if _windows():
            # One name now, as the handle reports it, before a byte is read;
            # then held by a handle sharing read alone (the one that removed
            # its staging link shared delete), the very file reopened.
            require_sole_name_windows(descriptor, os.fspath(path))
            shared, descriptor = descriptor, None
            descriptor = reopen_sharing_read_windows(
                shared, os.fspath(path), write=writable
            )
            found = os.fstat(descriptor)
        if found.st_nlink != 1 or not found.st_mode & 0o777:
            raise CloudSealError(
                "backup_unreadable", f"{path.name} is linked elsewhere or mode 000"
            )
        existing = _read_from_start(descriptor)
        # As it is once read: a mode or name changed while it was read is
        # what the keep, repair or refuse decision sees.
        after = os.fstat(descriptor)
        if (
            not os.path.samestat(after, found)
            or after.st_nlink != 1
            or not after.st_mode & 0o777
        ):
            raise CloudSealError(
                "backup_unreadable", f"{path.name} changed while it was read"
            )
        found = after
    except CloudSealError:
        if descriptor is not None:
            os.close(descriptor)
        raise
    except FileNotFoundError:
        if descriptor is not None:
            os.close(descriptor)
        raise CloudSealError("backup_unreadable", f"{path.name} disappeared") from None
    except OSError as exc:
        if descriptor is not None:
            os.close(descriptor)
        # A link, a directory, a FIFO, another name's file, an unreadable
        # one: never followed, never written.
        raise CloudSealError("backup_unreadable", f"{path.name}: {exc}") from exc
    return descriptor, existing, found


def _check_still_named(path: Path, descriptor: int) -> None:
    """Refuse (``backup_unreadable``) unless ``path`` still names the file
    opened as ``descriptor``, its only name and not mode ``000``: another
    put at its name meanwhile (a restored backup), or a name linked to it,
    is left as it is."""
    try:
        found = _backup_entry(path)
        opened = os.fstat(descriptor)
        same = (
            found is not None
            and os.path.samestat(found, opened)
            and found.st_nlink == 1
            and opened.st_nlink == 1
            and bool(found.st_mode & 0o777)
        )
    except OSError:
        same = False
    if not same:
        raise CloudSealError(
            "backup_unreadable", f"{path.name} was replaced or linked meanwhile"
        )


def _existing_backup(path: Path) -> Optional[bytes]:
    """The backup at ``path``, read without following a link or blocking,
    through its sealed set or the run's held handle; None when the entry
    there is no regular file (a link, FIFO or the like: no backup, never
    followed). A regular file that can't be read (mode ``000``, an I/O
    error) is a backup this attach can't check: it refuses
    (``backup_unreadable``) and leaves it untouched."""
    from openadapt_flow.receipt_record import held_directory, held_sealed, read_in_run

    if not held_sealed(path.parent):
        handle = held_directory(path.parent)
        try:
            if handle is None:
                found = os.lstat(path)
            else:
                found = os.stat(path.name, dir_fd=handle, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CloudSealError("backup_unreadable", str(exc)) from exc
        if not stat.S_ISREG(found.st_mode):
            return None
    try:
        return read_in_run(path)
    except OSError as exc:
        raise CloudSealError("backup_unreadable", f"{path.name}: {exc}") from exc


def _complete_report(raw: bytes) -> bool:
    """Whether ``raw`` parses as one complete JSON report (an object)."""
    try:
        return isinstance(json.loads(raw.decode("utf-8")), dict)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False


def attach_from_cloud(
    run_dir: Path,
    *,
    execution_id: Optional[str] = None,
    api_key: Optional[str] = None,
    cloud_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> AttachResult:
    """Fetch and attach the Seal for a connected, VERIFIED run. Never raises:
    a report that can't be read or decrypted (a wrong passphrase) is
    ``report_unreadable``."""
    env = os.environ if env is None else env
    from openadapt_flow import no_outbound
    from openadapt_flow.crypto import CryptoError

    if no_outbound.enabled(env):
        # Strict no-outbound mode: Cloud is never contacted. The run keeps
        # its offline Seal (openadapt_flow.offline_seal).
        return AttachResult(False, "no_outbound", execution_id)
    execution_id = (execution_id or env.get("OPENADAPT_CLOUD_EXECUTION_ID", "")).strip()
    if not execution_id:
        return AttachResult(False, "not_connected")
    api_key = (api_key or env.get("OPENADAPT_EXECUTE_API_KEY", "")).strip()
    cloud_url = (
        cloud_url or env.get("OPENADAPT_CLOUD_URL", "") or DEFAULT_CLOUD_URL
    ).strip()
    from openadapt_flow.receipt_record import ReceiptRecordError, read_in_run

    try:
        # Through the run's sealed set when it is encrypted.
        report = json.loads(read_in_run(Path(run_dir) / "report.json"))
    except ReceiptRecordError as exc:  # run_replaced: a RuntimeError
        return AttachResult(False, exc.code, execution_id)
    except (OSError, ValueError, CryptoError):  # a SealedSetError is a ValueError
        return AttachResult(False, "report_unreadable", execution_id)
    if not isinstance(report, dict) or report.get("execution_outcome") != "VERIFIED":
        return AttachResult(False, "local_not_verified", execution_id)
    try:
        receipt = fetch_sealed_receipt(
            execution_id,
            api_key=api_key,
            cloud_url=cloud_url,
            transport=transport,
            sleep=sleep,
        )
    except CloudSealError as exc:
        return AttachResult(False, exc.code, execution_id)
    except Exception:  # network errors must never change the run's result
        return AttachResult(False, "cloud_unreachable", execution_id)
    try:
        attach_receipt(Path(run_dir), receipt, execution_id)
    except (CloudSealError, ReceiptRecordError) as exc:
        return AttachResult(False, exc.code, execution_id)
    except (OSError, ValueError, CryptoError):
        return AttachResult(False, "report_unreadable", execution_id)
    return AttachResult(True, "attached", execution_id)
