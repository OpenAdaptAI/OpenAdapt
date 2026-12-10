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
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from openadapt_flow.private_file import open_binary


class MaintenanceError(ValueError):
    """Maintenance could not preserve an exact source or durable publication."""


#: The lock descriptors this process holds open (a lock file's, a root
#: directory's). A child forked inside a hold inherits copies of them, which
#: would keep its parent's locks taken after the parent dies: the child
#: closes its copies as it starts (:func:`_drop_inherited_locks`).
_LOCK_FDS: set[int] = set()


#: Held while a lock descriptor is opened and tracked, or untracked and
#: closed, and by :func:`os.fork` (:func:`_before_fork`): a fork from
#: another thread waits until the descriptor is in :data:`_LOCK_FDS` or
#: closed, so a child never inherits an open lock descriptor it doesn't
#: know of (nor closes a number another file took).
_FORK_LOCK = threading.RLock()


def _open_lock(path: Path | str, flags: int, *args: Any, **kwargs: Any) -> int:
    """Open a lock descriptor (:func:`open_binary`) and track it."""
    with _FORK_LOCK:
        descriptor = open_binary(path, flags, *args, **kwargs)
        _LOCK_FDS.add(descriptor)
    return descriptor


def _close_lock(descriptor: int, opener: int) -> None:
    """Close a lock descriptor this process (``opener``) opened. In a child
    forked inside the hold it was closed as the child started, and its
    number may now be another file's: left alone."""
    if opener != os.getpid():
        return
    with _FORK_LOCK:
        _LOCK_FDS.discard(descriptor)
        os.close(descriptor)


def _before_fork() -> None:
    _FORK_LOCK.acquire()


def _after_fork_in_parent() -> None:
    _FORK_LOCK.release()


def _after_fork_in_child() -> None:
    """The child's half of :func:`os.fork`: a fresh :data:`_FORK_LOCK` (the
    one taken before the fork belongs to the parent's thread), then every
    inherited lock descriptor dropped (:func:`_drop_inherited_locks`)."""
    global _FORK_LOCK
    _FORK_LOCK = threading.RLock()
    _drop_inherited_locks()


def _drop_inherited_locks() -> None:
    """In a child just forked: close every inherited lock descriptor, never
    unlocking it (a ``flock`` is its open description's, which the parent
    still holds: unlocking would release the parent's lock), and forget the
    parent's holds. The parent's lock then stays taken while it lives and
    is released by the kernel the moment it exits, so a child that
    outlives it can take the lock."""
    for descriptor in list(_LOCK_FDS):
        try:
            os.close(descriptor)
        except OSError:
            pass
    _LOCK_FDS.clear()
    _HELD.__dict__.clear()


@contextmanager
def _root_directory_lock(
    root: Path, deadline: float
) -> Iterator[Optional[tuple[int, int]]]:
    """Pin/lock the root inode across header replacement on the proven
    backend; gives the device and inode it pinned (None off POSIX)."""
    if os.name != "posix":
        yield None
        return
    import fcntl

    descriptor = _open_lock(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    opener = os.getpid()
    owner: Optional[int] = None
    try:
        original = os.fstat(descriptor)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owner = os.getpid()
                break
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise MaintenanceError("mutation_lock_busy") from exc
                time.sleep(0.02)

        def revalidate() -> None:
            try:
                current = root.lstat()
            except OSError as exc:  # gone: moved away, nothing at its name
                raise MaintenanceError("source_directory_replaced") from exc
            if not stat.S_ISDIR(current.st_mode) or (
                current.st_dev,
                current.st_ino,
            ) != (original.st_dev, original.st_ino):
                raise MaintenanceError("source_directory_replaced")
            if any(parent.is_symlink() for parent in root.parents):
                raise MaintenanceError("source_directory_ancestry_changed")

        revalidate()
        yield (original.st_dev, original.st_ino)
        revalidate()
    finally:
        try:
            if _owns(owner):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            _close_lock(descriptor, opener)


def _owns(owner: Optional[int]) -> bool:
    """Whether this process took the lock (``owner``, the process that did):
    a child forked inside a hold shares its parent's open lock description,
    so it only closes its copy, never unlocking the parent's lock."""
    return owner is not None and owner == os.getpid()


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


#: The mutation locks this thread holds: (process, the root's device and
#: inode) -> [depth, the device and inode pinned]. Keyed by the directory
#: itself, so another spelling of it (another case on a case-insensitive
#: disk) is the same hold, and by process, so a child forked inside a hold
#: never takes its parent's for its own.
_HELD = threading.local()

if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork,
        after_in_parent=_after_fork_in_parent,
        after_in_child=_after_fork_in_child,
    )


def _hold_key(root: Path) -> tuple[object, ...]:
    """Who holds ``root``'s lock in this thread: this process and the
    directory's device and inode (its path where it can't be looked at)."""
    try:
        found = os.lstat(root)
    except OSError:
        return (os.getpid(), os.fspath(root))
    return (os.getpid(), found.st_dev, found.st_ino)


@contextmanager
def mutation_lock(root: Path, *, wait_s: float = 10.0) -> Iterator[None]:
    """Kernel-released, no-follow lock; a stale lock file is not ownership.

    Reentrant in one thread of one process for one root directory (its
    device and inode, whatever the spelling): a hold taken inside another
    (rotation or retention opening the set, which recovers an interrupted
    write under this lock) checks the root is still the directory pinned
    (``source_directory_replaced``) and never waits on its own lock; the
    outermost hold alone releases it. A child forked inside a hold waits
    for the lock like any other process, and holds none of its parent's
    descriptors (:func:`_drop_inherited_locks`): once the parent exits, the
    child takes the lock."""
    root = Path(os.path.normcase(os.path.realpath(root)))
    held: dict[tuple[object, ...], list[Any]] = _HELD.__dict__.setdefault("roots", {})
    key = _hold_key(root)
    entry = held.get(key)
    if entry is not None:
        _same_directory(root, entry[1])
        entry[0] += 1
        try:
            yield
        finally:
            entry[0] -= 1
            _same_directory(root, entry[1])
        return
    with named_lock(os.fsencode(root), wait_s=wait_s) as deadline:
        with _root_directory_lock(root, deadline) as identity:
            held[key] = [1, identity]
            try:
                yield
            finally:
                del held[key]


def _same_directory(root: Path, identity: object) -> None:
    """Refuse (``source_directory_replaced``) unless ``root`` is still the
    directory whose device and inode are ``identity`` (None: unpinned)."""
    if identity is None:
        return
    try:
        current = root.lstat()
    except OSError as exc:
        raise MaintenanceError("source_directory_replaced") from exc
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != identity
    ):
        raise MaintenanceError("source_directory_replaced")


@contextmanager
def named_lock(name: bytes, *, wait_s: float = 10.0) -> Iterator[float]:
    """The kernel-released lock file for ``name`` in :func:`lock_root`; gives
    the wait's deadline. ``mutation_lock_busy`` once ``wait_s`` has passed."""
    path = lock_root() / (hashlib.sha256(name).hexdigest() + ".lock")
    with file_lock(path, wait_s=wait_s) as deadline:
        yield deadline


@contextmanager
def file_lock(
    path: Path, *, wait_s: float = 10.0, dir_fd: Optional[int] = None
) -> Iterator[float]:
    """The kernel-released lock on the file ``path`` (made if missing, never
    through a symlink, one link only); gives the wait's deadline.
    ``mutation_lock_busy`` once ``wait_s`` has passed. A file that can't be
    made or opened (``EACCES``) raises its ``OSError``. With ``dir_fd`` (an
    open handle on ``path``'s directory) the file is made and checked
    through that handle, never by ``path``: a directory put at its name
    meanwhile never gets a lock file."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    name: Path | str = path if dir_fd is None else path.name
    descriptor = _open_lock(name, flags, 0o600, dir_fd=dir_fd)
    opener = os.getpid()
    owner: Optional[int] = None  # the process that took the lock

    def lstat() -> os.stat_result:
        if dir_fd is None:
            return path.lstat()
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)

    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_ISLNK(lstat().st_mode)
        ):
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
                owner = os.getpid()
                break
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise MaintenanceError("mutation_lock_busy") from exc
                time.sleep(0.02)
        current = lstat()
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise MaintenanceError("mutation_lock_replaced")
        yield deadline
    finally:
        try:
            if _owns(owner):
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            _close_lock(descriptor, opener)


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
    doesn't record, and fail its verification.

    A run whose outermost sealed set (itself included) is rooted at a volume
    (``/``, ``D:\\``, a UNC share) has no directory beside that set to hold
    a lock every process finds: it refuses
    (:class:`~.sealed_set.SealedSetError`) before any lock is made, never
    one inside the set nor one under a process's own temporary directory
    (a service and a CLI with different ``TMP`` would take two)."""
    from openadapt_flow import sealed_set

    real = Path(os.path.realpath(os.fspath(run_dir)))
    outer = _outermost_enclosing_set(real)
    if outer is None and real.parent == real:
        outer = real  # a volume root: nothing beside it, sealed or not
    if outer is not None and outer.parent == outer:
        raise sealed_set.SealedSetError(
            f"no run lock outside the volume-root sealed set {outer} for {real}"
        )
    if outer is None:
        return real.parent / f".{real.name}.{purpose}.lock"
    try:
        found = os.stat(real)
        identity = f"{found.st_dev}:{found.st_ino}".encode("ascii")
    except OSError:
        identity = os.fsencode(os.path.normcase(os.fspath(real)))
    digest = hashlib.sha256(identity).hexdigest()[:32]
    return outer.parent / f".{outer.name}.{digest}.{purpose}.lock"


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
