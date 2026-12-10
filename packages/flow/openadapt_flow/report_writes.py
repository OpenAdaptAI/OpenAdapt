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
import threading
from pathlib import Path
from typing import Iterator, Optional

_LOCK = threading.Lock()
_WRITTEN: contextvars.ContextVar[Optional[dict[Path, set[str]]]] = (
    contextvars.ContextVar("openadapt_flow_report_writes", default=None)
)


@contextlib.contextmanager
def invocation() -> Iterator[None]:
    """Record the reports written until the block ends; forget them after."""
    token = _WRITTEN.set({})
    try:
        yield
    finally:
        _WRITTEN.reset(token)


def note(run_dir: Path | str, payload: bytes) -> None:
    """Record that ``payload`` is now on disk as a report in ``run_dir``.

    Outside :func:`invocation` nothing is recorded: nothing signs afterwards.
    """
    digest = hashlib.sha256(payload).hexdigest()
    written = _WRITTEN.get()
    if written is not None:
        with _LOCK:
            written.setdefault(Path(run_dir).resolve(), set()).add(digest)


def written_here(run_dir: Path | str, raw: bytes) -> bool:
    """Whether this invocation wrote ``raw`` as a report in ``run_dir``."""
    digest = hashlib.sha256(raw).hexdigest()
    written = _WRITTEN.get()
    if written is None:
        return False
    with _LOCK:
        return digest in written.get(Path(run_dir).resolve(), set())


def write_atomically(run: Path, path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` (in ``run``) by rename, fsynced, mode 0600
    from its first byte, through the handle a receipt lock holds on ``run``
    (:func:`~openadapt_flow.receipt_record.receipt_lock`) when one does."""
    from openadapt_flow.private_file import write_private_atomically
    from openadapt_flow.receipt_record import held_directory

    write_private_atomically(run, path.name, payload, dir_fd=held_directory(run))
