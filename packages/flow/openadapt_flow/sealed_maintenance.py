"""Cooperative mutation lock and durable publication for sealed-set maintenance.

The private lock directory is outside authenticated payload inventories.
Sealed-set writers and maintenance commits also share a POSIX directory lock,
independent of process lock-directory configuration. Inventory and revision
checks remain mandatory. These cooperative locks do not constrain other tools
or a privileged host.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from openadapt_flow.private_file import open_binary


class MaintenanceError(ValueError):
    """Maintenance could not preserve an exact source or durable publication."""


@contextmanager
def _root_directory_lock(root: Path, deadline: float) -> Iterator[None]:
    """Pin/lock the root inode across header replacement on the proven backend."""
    if os.name != "posix":
        yield
        return
    import fcntl

    descriptor = open_binary(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    acquired = False
    try:
        original = os.fstat(descriptor)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise MaintenanceError("mutation_lock_busy") from exc
                time.sleep(0.02)

        def revalidate() -> None:
            current = root.lstat()
            if not stat.S_ISDIR(current.st_mode) or (
                current.st_dev,
                current.st_ino,
            ) != (original.st_dev, original.st_ino):
                raise MaintenanceError("source_directory_replaced")
            if any(parent.is_symlink() for parent in root.parents):
                raise MaintenanceError("source_directory_ancestry_changed")

        revalidate()
        yield
        revalidate()
    finally:
        try:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def lock_root() -> Path:
    """The private directory every process's mutation locks live in (the
    same for a service and a CLI whatever their at-rest home), made if
    missing; refused (``unsafe_mutation_lock_directory``) unless it is ours
    alone and reached through no symlink."""
    default = Path(tempfile.gettempdir()).resolve() / (
        "openadapt-sealed-mutation-"
        + hashlib.sha256(os.fsencode(Path.home())).hexdigest()[:16]
    )
    root = Path(os.environ.get("OPENADAPT_SEALED_LOCK_DIR", str(default))).absolute()
    if any(parent.is_symlink() for parent in (root, *root.parents)):
        raise MaintenanceError("unsafe_mutation_lock_directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = root.lstat()
    if not stat.S_ISDIR(directory.st_mode) or (
        os.name == "posix"
        and (directory.st_uid != os.geteuid() or directory.st_mode & 0o077)
    ):
        raise MaintenanceError("unsafe_mutation_lock_directory")
    return root


@contextmanager
def mutation_lock(root: Path, *, wait_s: float = 10.0) -> Iterator[None]:
    """Kernel-released, no-follow lock; a stale lock file is not ownership."""
    root = Path(os.path.normcase(os.path.realpath(root)))
    with named_lock(os.fsencode(root), wait_s=wait_s) as deadline:
        with _root_directory_lock(root, deadline):
            yield


@contextmanager
def named_lock(name: bytes, *, wait_s: float = 10.0) -> Iterator[float]:
    """The kernel-released lock file for ``name`` in :func:`lock_root`; gives
    the wait's deadline. ``mutation_lock_busy`` once ``wait_s`` has passed."""
    path = lock_root() / (hashlib.sha256(name).hexdigest() + ".lock")
    with file_lock(path, wait_s=wait_s) as deadline:
        yield deadline


@contextmanager
def file_lock(path: Path, *, wait_s: float = 10.0) -> Iterator[float]:
    """The kernel-released lock on the file ``path`` (made if missing, never
    through a symlink, one link only); gives the wait's deadline.
    ``mutation_lock_busy`` once ``wait_s`` has passed. A file that can't be
    made or opened (``EACCES``) raises its ``OSError``."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = open_binary(path, flags, 0o600)
    acquired = False
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink():
            raise MaintenanceError("unsafe_mutation_lock")
        if os.name == "nt" and info.st_size == 0:
            os.write(descriptor, b"0")
            os.fsync(descriptor)
        deadline = time.monotonic() + wait_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise MaintenanceError("mutation_lock_busy") from exc
                time.sleep(0.02)
        current = path.lstat()
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise MaintenanceError("mutation_lock_replaced")
        yield deadline
    finally:
        try:
            if acquired:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def run_lock_path(run_dir: Path | str, purpose: str) -> Path:
    """Where the per-run ``purpose`` lock of ``run_dir`` lives: beside the
    physical run directory (``.<name>.<purpose>.lock`` in its parent), never
    inside it, so it is no file of the run's sealed set. Derived from the run
    directory alone, so every process on the host, whatever its
    ``OPENADAPT_SEALED_LOCK_DIR``, at-rest home, ``TMPDIR`` or ``HOME``, and
    every name for the run (a symlink, ``link/..``), takes the same file.

    A run inside an enclosing sealed set (a run of a sealed bundle) has its
    lock beside the outermost such set instead, named by the run's device
    and inode: a lock file in the enclosing set would be a file its index
    doesn't record, and fail its verification."""
    real = Path(os.path.realpath(os.fspath(run_dir)))
    outer = _outermost_enclosing_set(real)
    if outer is None:
        return real.parent / f".{real.name}.{purpose}.lock"
    try:
        found = os.stat(real)
        identity = f"{found.st_dev}:{found.st_ino}".encode("ascii")
    except OSError:
        identity = os.fsencode(os.path.normcase(os.fspath(real)))
    digest = hashlib.sha256(identity).hexdigest()[:32]
    if outer.parent == outer:
        # A set rooted at a volume (``/``, ``D:\``, a UNC share) has no
        # directory beside it: the lock goes in a private per-user directory
        # outside every sealed set, or nowhere.
        return _external_lock_dir() / f"{digest}.{purpose}.lock"
    return outer.parent / f".{outer.name}.{digest}.{purpose}.lock"


def _external_lock_dir() -> Path:
    """This user's private run-lock directory under the temporary directory,
    refused (:class:`~.sealed_set.SealedSetError`) when it lies in a sealed
    set, is a link or another user's."""
    from openadapt_flow import sealed_set

    owner = os.getuid() if hasattr(os, "getuid") else os.environ.get("USERNAME", "")
    base = Path(os.path.realpath(tempfile.gettempdir()))
    directory = base / f"openadapt-run-locks-{owner}"
    if _outermost_enclosing_set(directory / "lock") is not None or (
        sealed_set.is_sealed_path(directory)
    ):
        raise sealed_set.SealedSetError(
            f"no run lock outside a sealed set: {directory} lies in one"
        )
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    found = os.lstat(directory)
    if not stat.S_ISDIR(found.st_mode) or (
        hasattr(os, "getuid") and found.st_uid != os.getuid()
    ):
        raise sealed_set.SealedSetError(f"{directory} is no private lock directory")
    return directory


def _outermost_enclosing_set(real: Path) -> Path | None:
    """The outermost sealed set or active writer root strictly above the
    physical directory ``real``; None when it lies in none."""
    from openadapt_flow import sealed_set

    outer = None
    for ancestor in real.parents:
        if sealed_set.is_sealed(ancestor) or sealed_set.active_writer(ancestor):
            outer = ancestor
    return outer


def sync_directory(path: Path) -> None:
    """Refuse unsupported directory durability rather than claim it."""
    if os.name != "posix":
        raise MaintenanceError("directory_durability_unsupported")
    descriptor = open_binary(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _staging_parent(path: Path) -> Path:
    """Stage outside the target and all enclosing sealed ownership boundaries."""
    root = path.parent
    if any(parent.is_symlink() for parent in (root, *root.parents)):
        raise MaintenanceError("source_directory_ancestry_changed")
    staging = root.parent
    for ancestor in root.parents:
        try:
            (ancestor / path.name).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise MaintenanceError("staging_ownership_unreadable") from exc
        if ancestor.parent == ancestor:
            raise MaintenanceError("outside_sealed_staging_unavailable")
        staging = ancestor.parent
    return staging


def durable_replace(
    path: Path, data: bytes, *, expected_parent: tuple[int, int]
) -> None:
    """Fsync encrypted header bytes outside sealed ancestors, then replace.

    A hard exit before rename must not strand an unindexed file in this set or
    an enclosing set. Cross-device staging refuses; no copy fallback is safe.
    Callers hold the set lock; no plaintext or unwrapped DEK is accepted here.
    """
    import secrets

    if os.name != "posix":
        raise MaintenanceError("directory_durability_unsupported")
    staging_path = _staging_parent(path)
    parent = open_binary(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    staging: int | None = None
    temporary = f".openadapt-header-{secrets.token_hex(16)}.tmp"
    created = False
    try:
        info = os.fstat(parent)
        if (info.st_dev, info.st_ino) != expected_parent:
            raise MaintenanceError("source_directory_replaced")
        staging = open_binary(
            staging_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        stage_info = os.fstat(staging)
        current = staging_path.lstat()
        if (stage_info.st_dev, stage_info.st_ino) != (current.st_dev, current.st_ino):
            raise MaintenanceError("staging_directory_replaced")
        if stage_info.st_dev != info.st_dev:
            raise MaintenanceError("cross_device_staging")
        descriptor = open_binary(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=staging,
        )
        created = True
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Recheck ancestry/source immediately before publication. The retained
        # destination descriptor still names only the authorized root inode.
        if _staging_parent(path) != staging_path:
            raise MaintenanceError("staging_ownership_changed")
        current_root = path.parent.lstat()
        if (current_root.st_dev, current_root.st_ino) != expected_parent:
            raise MaintenanceError("source_directory_replaced")
        os.replace(temporary, path.name, src_dir_fd=staging, dst_dir_fd=parent)
        created = False
        os.fsync(parent)
        os.fsync(staging)
    finally:
        try:
            if staging is not None and created:
                os.unlink(temporary, dir_fd=staging)
        finally:
            if staging is not None:
                os.close(staging)
            os.close(parent)


def rename_claim(parent_fd: int, source: str, destination: str) -> None:
    """Linux descriptor-relative no-replace rename; never emulate by overwrite.

    Unsupported kernels/filesystems refuse with their native error. The small
    libc ABI wrapper uses no borrowed implementation or crypto primitive.
    """
    import ctypes
    import sys

    if sys.platform != "linux":
        raise MaintenanceError("no_replace_rename_unsupported")
    try:
        operation = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise MaintenanceError("no_replace_rename_unsupported") from exc
    operation.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    operation.restype = ctypes.c_int
    if (
        operation(
            parent_fd, os.fsencode(source), parent_fd, os.fsencode(destination), 1
        )
        != 0
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
