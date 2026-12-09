"""Writing ``report.json``, and the bytes this CLI invocation wrote, per run folder.

After ``run`` or ``replay`` the legacy Seal signs ``report.json`` only when
this invocation wrote those exact bytes. A command refused before it dispatched
anything wrote none, so it never signs a report another process (a concurrent
replay into the same folder) wrote meanwhile.

The ledger lives only inside :func:`invocation`, which ``main()`` opens around
one command: a second ``main()`` call in the same process starts empty, so no
ownership carries over between Python API invocations. It is a module-level
ledger, not a context variable, because a worker pool saves reports from its
own threads, which don't inherit the caller's context.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import threading
from pathlib import Path
from typing import Iterator, Optional

_LOCK = threading.Lock()
_WRITTEN: Optional[dict[Path, set[str]]] = None


@contextlib.contextmanager
def invocation() -> Iterator[None]:
    """Record the reports written until the block ends; forget them after."""
    global _WRITTEN
    with _LOCK:
        previous, _WRITTEN = _WRITTEN, {}
    try:
        yield
    finally:
        with _LOCK:
            _WRITTEN = previous


def note(run_dir: Path | str, payload: bytes) -> None:
    """Record that ``payload`` is now on disk as a report in ``run_dir``.

    Outside :func:`invocation` nothing is recorded: nothing signs afterwards.
    """
    digest = hashlib.sha256(payload).hexdigest()
    with _LOCK:
        if _WRITTEN is not None:
            _WRITTEN.setdefault(Path(run_dir).resolve(), set()).add(digest)


def written_here(run_dir: Path | str, raw: bytes) -> bool:
    """Whether this invocation wrote ``raw`` as a report in ``run_dir``."""
    digest = hashlib.sha256(raw).hexdigest()
    with _LOCK:
        if _WRITTEN is None:
            return False
        return digest in _WRITTEN.get(Path(run_dir).resolve(), set())


def write_atomically(run: Path, path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` (in ``run``) by rename, fsynced, mode 0600."""
    temporary = run / (f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory = os.open(run, os.O_RDONLY)
        except OSError:
            directory = None
        if directory is not None:
            try:
                os.fsync(directory)
            except OSError:
                pass
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
