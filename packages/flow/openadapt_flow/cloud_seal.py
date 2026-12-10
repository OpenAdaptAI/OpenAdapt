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
    from openadapt_flow.private_file import read_regular_file

    report_path = Path(run_dir) / "report.json"
    # A regular file only, read without blocking: a FIFO there would stall
    # this attach, and every signer waiting on the run's lock.
    raw = read_regular_file(report_path)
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
    _keep_once(
        report_path.with_name("report.pre-seal.json"), raw, first=previous is None
    )
    report["cloud_execution_id"] = execution_id
    report["execute_receipt"] = dict(receipt)
    from openadapt_flow.receipt_record import publish_file

    # Staged owner-only before its first byte (whatever the umask), fsynced,
    # then renamed over report.json through the run's held handle.
    data = json.dumps(report, indent=2, sort_keys=False) + "\n"
    publish_file(report_path, data.encode("utf-8"))
    return report_path


def _keep_once(path: Path, data: bytes, *, first: bool = True) -> None:
    """Write ``data`` (the report bytes read above, never a second open) as
    ``path`` unless it is already there. The bytes are staged and fsynced in
    an owner-only temporary file first and only then linked to ``path``,
    which never replaces an existing file or writes through a link: a crash
    leaves no backup or a complete one.

    On a ``first`` attach ``data`` is still the unattached original, so a
    backup already there is checked against it: the same bytes are kept; an
    empty file, a strict prefix of them or anything that is no complete JSON
    report (an older attach's interrupted backup) is replaced by the whole
    original, and so is an entry that is no regular file (a link is
    replaced itself, never written through); another complete report is
    refused (``backup_mismatch``), neither overwritten nor left as the only
    backup, and so is a regular file that can't be read (``backup_unreadable``,
    kept untouched). On a later attach the first one's backup is kept (an empty one,
    which holds no report, is replaced)."""
    from openadapt_flow.receipt_record import held_sealed, publish_file

    if publish_file(path, data, overwrite=False):
        return
    if not held_sealed(path.parent):
        _keep_plaintext(path, data, first=first)
        return
    existing = _existing_backup(path)
    if existing == data:
        return
    if not first:
        if existing == b"":
            publish_file(path, data)
        return
    if existing is None:
        publish_file(path, data)  # replaces the entry itself, never its target
        return
    if not existing or data.startswith(existing) or not _complete_report(existing):
        publish_file(path, data)
        return
    raise CloudSealError(
        "backup_mismatch",
        f"{path.name} holds another report than the unattached report.json",
    )


def _keep_plaintext(path: Path, data: bytes, *, first: bool) -> None:
    """:func:`_keep_once` for a plaintext run's existing backup: it is
    opened once, checked, read and repaired through that one descriptor, so
    a file restored at its name meanwhile is never overwritten. An entry
    that is no regular file is replaced itself (never written through)."""
    from openadapt_flow.receipt_record import publish_file

    opened = _open_backup(path)
    if opened is None:
        publish_file(path, data)  # replaces the entry itself, never its target
        return
    descriptor, existing = opened
    try:
        if existing == data:
            return
        if first and existing and not data.startswith(existing):
            if _complete_report(existing):
                raise CloudSealError(
                    "backup_mismatch",
                    f"{path.name} holds another report than the unattached report.json",
                )
        elif not first and existing:
            return  # the first attach's backup is kept
        if descriptor is None:
            raise CloudSealError(
                "backup_unreadable", f"{path.name} can't be repaired in place"
            )
        os.lseek(descriptor, 0, os.SEEK_SET)
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.ftruncate(descriptor, len(data))
        os.fsync(descriptor)
        _check_still_named(path, descriptor)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _open_backup(path: Path) -> Optional[tuple[Optional[int], bytes]]:
    """The plaintext backup at ``path`` opened read-write (through the run's
    held handle, without following a link or blocking), made owner-only and
    read from that descriptor; None when the entry there is no regular file.
    One this process may only read gives no descriptor (it can be kept,
    never repaired); one it can't read refuses (``backup_unreadable``) and
    is left untouched."""
    from openadapt_flow.private_file import open_binary
    from openadapt_flow.receipt_record import held_directory

    handle = held_directory(path.parent)
    name = path if handle is None else path.name
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor: Optional[int] = None
    try:
        try:
            descriptor = open_binary(name, os.O_RDWR | flags, dir_fd=handle)
            writable = True
        except PermissionError:
            descriptor = open_binary(name, os.O_RDONLY | flags, dir_fd=handle)
            writable = False
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode):
            os.close(descriptor)
            return None
        if writable and hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        chunks = []
        while chunk := os.read(descriptor, 1 << 20):
            chunks.append(chunk)
    except FileNotFoundError:
        if descriptor is not None:
            os.close(descriptor)
        raise CloudSealError("backup_unreadable", f"{path.name} disappeared") from None
    except OSError as exc:
        if descriptor is not None:
            os.close(descriptor)
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            return None  # a link, a directory, a FIFO: no backup, never followed
        raise CloudSealError("backup_unreadable", f"{path.name}: {exc}") from exc
    if not writable:
        os.close(descriptor)
        return None, b"".join(chunks)
    return descriptor, b"".join(chunks)


def _check_still_named(path: Path, descriptor: int) -> None:
    """Refuse (``backup_unreadable``) when ``path`` no longer names the file
    repaired through ``descriptor``: another was put at its name meanwhile,
    which is left as it is."""
    from openadapt_flow.receipt_record import held_directory

    handle = held_directory(path.parent)
    try:
        if handle is None:
            found = os.lstat(path)
        else:
            found = os.stat(path.name, dir_fd=handle, follow_symlinks=False)
        same = os.path.samestat(found, os.fstat(descriptor))
    except OSError:
        same = False
    if not same:
        raise CloudSealError(
            "backup_unreadable", f"{path.name} was replaced while it was repaired"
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
    """Fetch and attach the Seal for a connected, VERIFIED run. Never raises."""
    env = os.environ if env is None else env
    from openadapt_flow import no_outbound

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
    try:
        from openadapt_flow.private_file import read_regular_file

        report = json.loads(read_regular_file(Path(run_dir) / "report.json"))
    except (OSError, ValueError):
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
    except CloudSealError as exc:
        return AttachResult(False, exc.code, execution_id)
    except (OSError, ValueError):
        return AttachResult(False, "report_unreadable", execution_id)
    return AttachResult(True, "attached", execution_id)
