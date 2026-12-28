"""Use an approval once: a small ledger of ids that have already been taken."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

__all__ = ["SingleUseLedger"]


class SingleUseLedger:
    """Records each id the first time it is used, so it is used once.

    With a directory, one owner-only marker file per id is created with
    ``O_EXCL``: two processes can't both take the same id, and a restart
    remembers. Without one, the record lives in this process only. Marker
    names are SHA-256 digests, so the ids themselves are not written down.
    """

    def __init__(self, directory: str | os.PathLike[str] | None = None) -> None:
        self.directory = Path(directory) if directory is not None else None
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def consume(self, item_id: str) -> bool:
        """Take *item_id*. True the first time, False on every later call."""
        name = hashlib.sha256(item_id.encode("utf-8")).hexdigest()
        with self._lock:
            if name in self._seen:
                return False
            if self.directory is not None:
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                flags |= getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(self.directory / f"{name}.used", flags, 0o600)
                except FileExistsError:
                    self._seen.add(name)
                    return False
                os.close(fd)
            self._seen.add(name)
            return True
