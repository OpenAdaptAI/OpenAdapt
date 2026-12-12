"""Writing ``report.json``, and the bytes this CLI invocation wrote, per run folder.

After ``run`` or ``replay`` the legacy Seal signs ``report.json`` only when
this invocation wrote those exact bytes. A command refused before it dispatched
anything wrote none, so it never signs a report another process (a concurrent
replay into the same folder) wrote meanwhile.

The ledger lives only inside :func:`invocation`, which ``main()`` opens around
one command: a second ``main()`` call in the same process starts empty, so no
ownership carries over between Python API invocations. It is a context
variable, so two invocations that overlap in threads or async tasks never see
or erase each other's writes. A thread started inside an invocation records
nothing unless it runs in a copy of the caller's context; the worklist pool's
threads write only their own items' folders, which ``run`` and ``replay``
never sign.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Iterator, Optional

_LOCK = threading.Lock()
_WRITTEN: contextvars.ContextVar[Optional[dict[Any, set[str]]]] = (
    contextvars.ContextVar("openadapt_flow_report_writes", default=None)
)


def _identity(run_dir: Path | str) -> Any:
    """The run folder as a physical directory: its device and inode (from
    the handle a receipt lock holds on it, when this thread holds one), so
    a new directory put at an old name is another folder, whatever bytes it
    holds; its resolved, case-folded path only where it has none."""
    from openadapt_flow.receipt_record import held_directory

    try:
        handle = held_directory(Path(run_dir))
        found = os.stat(run_dir) if handle is None else os.fstat(handle)
    except OSError:
        return os.path.normcase(os.fspath(Path(run_dir).resolve()))
    return (found.st_dev, found.st_ino)


@contextlib.contextmanager
def invocation() -> Iterator[None]:
    """Record the reports written until the block ends; forget them after."""
    token = _WRITTEN.set({})
    try:
        yield
    finally:
        _WRITTEN.reset(token)


def note(run_dir: Path | str, payload: bytes) -> None:
    """Record that ``payload`` is now on disk as a report in ``run_dir``
    (by its device and inode, :func:`_identity`).

    Outside :func:`invocation` nothing is recorded: nothing signs afterwards.
    """
    digest = hashlib.sha256(payload).hexdigest()
    written = _WRITTEN.get()
    if written is not None:
        with _LOCK:
            written.setdefault(_identity(run_dir), set()).add(digest)


def written_here(run_dir: Path | str, raw: bytes) -> bool:
    """Whether this invocation wrote ``raw`` as a report in ``run_dir``."""
    digest = hashlib.sha256(raw).hexdigest()
    written = _WRITTEN.get()
    if written is None:
        return False
    key = _identity(run_dir)
    with _LOCK:
        return digest in written.get(key, set())


def write_atomically(run: Path, path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` (in ``run``) by rename, fsynced, mode 0600
    from its first byte, through the handle a receipt lock holds on ``run``
    (:func:`~openadapt_flow.receipt_record.receipt_lock`) when one does."""
    from openadapt_flow.private_file import write_private_atomically
    from openadapt_flow.receipt_record import held_directory

    write_private_atomically(run, path.name, payload, dir_fd=held_directory(run))
