"""Owner-only permissions for Desktop's local data.

Captures, run folders, reports and the index database can hold patient
details. On a shared workstation another local account must not be able to
list or read them, so Desktop keeps its data directories at 0700 and its files
at 0600. The engine also sets a 077 umask at startup, which covers files that
Flow and other child processes write inside those directories.

Windows has no POSIX permission bits; there these helpers only create the
directories and leave access control to the user profile's ACLs.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

PRIVATE_UMASK = 0o077
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def _posix() -> bool:
    return os.name != "nt"


def apply_private_umask() -> None:
    """Make every file and directory this process creates owner-only.

    Child processes (the Flow subprocess, the embedded Flow mode) inherit it.
    """

    if _posix():
        os.umask(PRIVATE_UMASK)


def ensure_private_dir(path: Path, *, root: Path | None = None) -> Path:
    """Create ``path`` if needed and make it owner-only.

    When ``root`` is given and contains ``path``, every directory from
    ``root`` down to ``path`` is tightened too, so an install made before this
    rule (0755 folders) is fixed the next time the engine touches it.
    Directories above ``root`` (such as the home folder) are never changed.
    """

    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    if path.is_symlink() or not path.is_dir():
        # A symlink here could send owner-only files somewhere else.
        raise OSError(f"{path} is not a plain folder; refusing to use it")
    if not _posix():
        return path
    chain = [path]
    if root is not None:
        root = Path(root)
        try:
            relative = path.relative_to(root)
        except ValueError:
            relative = None
        if relative is not None:
            chain = [root]
            current = root
            for part in relative.parts:
                current = current / part
                chain.append(current)
    for directory in chain:
        os.chmod(directory, PRIVATE_DIR_MODE)
    return path


def make_private_file(path: Path) -> Path:
    """Make an existing file owner-only (0600)."""

    path = Path(path)
    if _posix() and path.exists():
        os.chmod(path, PRIVATE_FILE_MODE)
    return path


def write_private_text(path: Path, content: str) -> None:
    """Atomically write ``content`` to ``path`` as an owner-only file.

    Refuses a symlink, so the text can't land outside the folder it is for.
    """

    ensure_private_dir(path.parent)
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:12]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, PRIVATE_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        make_private_file(tmp_path)
        os.replace(tmp_path, path)
        make_private_file(path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_private_text(path: Path, *, root: Path) -> str | None:
    """Read UTF-8 text under ``root`` without following a symlink."""

    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        raise OSError(f"Refusing symlinked file inside workspace: {path}")
    root_resolved = root.resolve()
    resolved = path.resolve()
    if root_resolved not in resolved.parents:
        raise OSError(f"Path {path} escapes workspace {root_resolved}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(resolved), flags)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        return handle.read()


def secure_sqlite_files(db_path: Path) -> None:
    """Make a SQLite database and its WAL and shared-memory files owner-only."""

    db_path = Path(db_path)
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        make_private_file(candidate)
