"""The ``report.json`` bytes this process wrote, per run folder.

After ``run`` or ``replay`` the legacy Seal signs ``report.json`` only when
this process wrote those exact bytes. A command refused before it dispatched
anything wrote none, so it never signs a report another process (a concurrent
replay into the same folder) wrote meanwhile.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

_LOCK = threading.Lock()
_WRITTEN: dict[Path, set[str]] = {}


def note(run_dir: Path | str, payload: bytes) -> None:
    """Record that this process writes ``payload`` as a report in ``run_dir``."""
    digest = hashlib.sha256(payload).hexdigest()
    with _LOCK:
        _WRITTEN.setdefault(Path(run_dir).resolve(), set()).add(digest)


def written_here(run_dir: Path | str, raw: bytes) -> bool:
    """Whether this process wrote ``raw`` as a report in ``run_dir``."""
    digest = hashlib.sha256(raw).hexdigest()
    with _LOCK:
        return digest in _WRITTEN.get(Path(run_dir).resolve(), set())
