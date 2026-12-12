"""Key-directory file primitives: names, descriptors, reads and no-replace writes.

Part of :mod:`openadapt_flow.execute.keys`, which re-exports every name here."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO, TypeVar

from openadapt_flow.binary_open import open_binary

_KEY_NAME = "ed25519.pem"
#: Subdirectory of a worker's data dir that holds its demo key: the key that
#: signs results about the bundled synthetic demo app, never the worker's key.
DEMO_KEY_DIR = "demo"
_PUB_NAME = "ed25519.pub"
#: The key's one role (demo or not), bound beside it by exclusive create.
_ROLE_NAME = "ed25519.role.json"
#: Held while a key is generated, so callers racing on first use get one key.
_LOCK_NAME = ".ed25519.lock"
#: Held in a data dir while a role is bound in its own or its demo key slot,
#: so a key copied into both cannot be given both roles at once.
_ROLE_LOCK_NAME = ".key-role.lock"
_THREAD_LOCKS: dict[object, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
#: Why a directory cannot be written: a lock or record it lacks can never be
#: made there, by any binder with the same access.
_READ_ONLY = frozenset({errno.EROFS, errno.EACCES, errno.EPERM})
_T = TypeVar("_T")


def _write_new(path: Path, data: bytes, *, mode: int) -> None:
    """Write ``data`` to a new file created with ``mode`` (never wider under
    the umask), so it is not readable by others even for a moment."""
    path.unlink(missing_ok=True)  # a temp a crashed caller left behind
    fd = open_binary(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


#: What a rename that never replaces raises where the platform or file
#: system has none, so a hard link is tried instead.
_NO_EXCLUSIVE_RENAME = frozenset(
    code
    for code in (
        errno.ENOSYS,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)


def _rename_noreplace(src: Path, dst: Path) -> None:
    """Rename ``src`` to ``dst`` atomically, raising ``FileExistsError``
    rather than replacing an existing ``dst``. Where the platform or file
    system has no such rename it raises ``OSError``: publication stops
    rather than risk replacing another caller's file."""
    if sys.platform == "win32":
        os.rename(src, dst)  # never replaces on Windows
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(src), os.fsencode(dst)
    if hasattr(libc, "renamex_np"):  # macOS: RENAME_EXCL
        code = libc.renamex_np(old, new, 0x4) and ctypes.get_errno()
    elif hasattr(libc, "renameat2"):  # Linux: AT_FDCWD, RENAME_NOREPLACE
        code = libc.renameat2(-100, old, -100, new, 1) and ctypes.get_errno()
    else:
        code = errno.ENOSYS
    if code:  # EEXIST makes this a FileExistsError
        raise OSError(code, os.strerror(code), str(dst))


def _held_path(fd: int, guess: Path) -> Path:
    """``guess`` while it still names the open directory ``fd``; otherwise
    where ``fd`` is now, where the OS can tell (else ``guess``)."""
    try:
        if os.path.samestat(os.stat(guess), os.fstat(fd)):
            return guess
    except OSError:
        pass
    return _fd_path(fd) or guess


def _fd_path(fd: int) -> Path | None:
    """The path of the open directory ``fd`` now, where the OS can tell."""
    try:
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        if sys.platform.startswith("linux"):
            return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except (OSError, AttributeError, ValueError):
        pass
    return None


class HardLinkedKey(OSError):
    """A private key file with more than one link: a link in another
    directory, which no directory lists, could be bound to the other role
    there, so the key is refused, as OpenSSH refuses one."""


class NotRegularFile(OSError):
    """A key, role or issuer file that is a directory, FIFO or device."""


#: Opens a key, role or issuer file without following a symlink there and
#: without waiting on a FIFO, so its ``fstat`` always runs before a read.
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
#: Opens a directory one may search but not list (mode 0100) as a dir_fd.
_SEARCH_FLAG: int = getattr(os, "O_SEARCH", 0) or getattr(os, "O_PATH", 0)
_DIR_FDS = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")


def _read_regular(
    path: str | Path,
    *,
    dir_fd: int | None = None,
    check_mode: Callable[[int], None] | None = None,
    check_stat: Callable[[os.stat_result], None] | None = None,
) -> tuple[bytes, int]:
    """The bytes and mode of the regular file at ``path``. Its ``fstat`` is
    taken before anything is read: a directory, FIFO or device raises
    :class:`NotRegularFile` at once, a symlink there raises ``OSError``, and
    ``check_stat`` sees the ``fstat`` and ``check_mode`` the mode before the
    first byte is read."""
    fd = open_binary(path, _READ_FLAGS, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        mode = st.st_mode
        if not stat.S_ISREG(mode):
            raise NotRegularFile(errno.EINVAL, "not a regular file", str(path))
        if check_stat is not None:
            check_stat(st)
        if check_mode is not None:
            check_mode(mode)
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks), mode
    finally:
        os.close(fd)


def _read_regular_bytes(path: str | Path, *, dir_fd: int | None = None) -> bytes:
    return _read_regular(path, dir_fd=dir_fd)[0]


def _search_only(fd: int) -> bool:
    """Whether the open directory ``fd`` was opened search-only (by
    :func:`_open_dir`'s fallback), read from its own open flags, which a
    copy of it keeps: such a directory can be searched, never listed. The
    access bits are compared (``O_SEARCH`` reads back as ``O_EXEC``, without
    ``O_DIRECTORY``). Where they cannot be read back, a search-only
    directory fails to list and is refused, never taken for an empty one."""
    access = _SEARCH_FLAG & ~getattr(os, "O_DIRECTORY", 0)
    if not access:
        return False
    try:
        import fcntl
    except ImportError:
        return False
    return fcntl.fcntl(fd, fcntl.F_GETFL) & access == access


def _open_dir(name: str | Path, *, dir_fd: int | None = None) -> int:
    """``name`` opened as a directory descriptor; one that may be searched
    but not listed (mode 0100) is opened search-only where the OS can."""
    flags = os.O_DIRECTORY
    try:
        return open_binary(name, os.O_RDONLY | flags, dir_fd=dir_fd)
    except PermissionError:
        if not _SEARCH_FLAG:
            raise
        return open_binary(name, _SEARCH_FLAG | flags, dir_fd=dir_fd)


def _close_all(fds: Iterable[int]) -> None:
    """Close every one of ``fds``, even after one fails to close; the first
    failure is raised once all have been tried, so no descriptor leaks."""
    error: OSError | None = None
    for fd in fds:
        try:
            os.close(fd)
        except OSError as exc:
            error = error or exc
    if error is not None:
        raise error


def _entry_is(parent_fd: int, name: str, fd: int) -> bool:
    """Whether ``name`` in the open directory ``parent_fd`` is the open
    directory ``fd`` (in any case, on a volume that folds case). Only
    nothing there is no; an identity that cannot be read (``EIO``,
    ``EACCES``) raises ``ValueError``, so no sibling is skipped unseen."""
    try:
        return os.path.samestat(os.stat(name, dir_fd=parent_fd), os.fstat(fd))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise ValueError(f"{name} cannot be identified ({exc})") from exc


def _open_below(fd: int, names: tuple[str, ...], where: Path) -> int | None:
    """The directory ``names`` below the open directory ``fd``, opened;
    ``None`` when it is not there. One that cannot be opened raises
    ``ValueError``: a slot that cannot be read is never an empty one."""
    opened: list[int] = []
    try:
        for name in names:
            opened.append(_open_dir(name, dir_fd=opened[-1] if opened else fd))
    except (FileNotFoundError, NotADirectoryError):
        for one in opened:
            os.close(one)
        return None
    except OSError as exc:
        for one in opened:
            os.close(one)
        raise ValueError(f"{where} cannot be read ({exc})") from exc
    for one in opened[:-1]:
        os.close(one)
    return opened[-1]


def _lexists_at(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextlib.contextmanager
def _first_use_lock(directory: Path, *, dir_fd: int | None = None) -> Iterator[None]:
    """Hold ``directory``'s first-use lock; with ``dir_fd``, its lock file
    is opened by name in that open directory, so the directory locked is
    the one held, however ``directory`` is renamed meanwhile."""
    ident = _dir_identity(directory, dir_fd)  # one lock per directory
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.setdefault(ident, threading.Lock())
    with lock, _open_lock_file(directory, dir_fd) as handle:
        try:
            import fcntl
        except ImportError:
            fcntl = None  # type: ignore[assignment]
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        try:
            import msvcrt
        except ImportError:  # no OS lock: the exclusive publish decides
            yield
            return
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:  # LK_LOCK gives up after ~10 s; keep waiting
                continue
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _open_lock_file(directory: Path, dir_fd: int | None) -> BinaryIO:
    """``directory``'s first-use lock file, opened for update (by name in
    the open directory ``dir_fd``, where given, never through a symlink)."""
    if dir_fd is None:
        return open(directory / _LOCK_NAME, "a+b")

    def opener(name: str, flags: int) -> int:
        flags |= getattr(os, "O_NOFOLLOW", 0)
        for _ in range(1000):
            try:
                return open_binary(name, flags, 0o666, dir_fd=dir_fd)
            except FileNotFoundError:
                # Darwin's openat may report ENOENT while another process
                # creates the same name; the held directory is still there
                # (it has a link), so the lock file is opened again.
                if os.fstat(dir_fd).st_nlink == 0:
                    raise
        return open_binary(name, flags, 0o666, dir_fd=dir_fd)

    return open(_LOCK_NAME, "a+b", opener=opener)


#: Whether a file can be created, linked and removed by name in an open
#: directory, so a record is published where the key was read.
_LINK_AT = _DIR_FDS and all(
    fn in os.supports_dir_fd for fn in (os.link, os.unlink, os.open)
)


def _write_new_at(name: str, data: bytes, *, mode: int, dir_fd: int) -> None:
    """:func:`_write_new` by ``name`` in the open directory ``dir_fd``."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=dir_fd)  # a temp a crashed caller left behind
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = open_binary(name, flags, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_at(name: str, data: bytes, *, mode: int, dir_fd: int) -> None:
    """Replace ``name`` in the open directory ``dir_fd`` with ``data``."""
    tmp = f"{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        _write_new_at(tmp, data, mode=mode, dir_fd=dir_fd)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)


def _rename_noreplace_at(src: str, dst: str, dir_fd: int) -> None:
    """:func:`_rename_noreplace` by name within the open directory
    ``dir_fd``; ``OSError`` where the platform has no such rename."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(src), os.fsencode(dst)
    if hasattr(libc, "renameatx_np"):  # macOS: RENAME_EXCL
        code = libc.renameatx_np(dir_fd, old, dir_fd, new, 0x4) and ctypes.get_errno()
    elif hasattr(libc, "renameat2"):  # Linux: RENAME_NOREPLACE
        code = libc.renameat2(dir_fd, old, dir_fd, new, 1) and ctypes.get_errno()
    else:
        code = errno.ENOSYS
    if code:  # EEXIST makes this a FileExistsError
        raise OSError(code, os.strerror(code), dst)


def _unpublish(path: Path, dir_fd: int | None) -> None:
    """Remove a record this bind created, by name in ``dir_fd`` where given."""
    with contextlib.suppress(FileNotFoundError):
        if dir_fd is not None and _LINK_AT:
            os.unlink(path.name, dir_fd=dir_fd)
        else:
            path.unlink()


def _hold_dir(stack: contextlib.ExitStack, directory: Path) -> int | None:
    """``directory`` held open until ``stack`` closes, so a record is
    written where it was checked however the directory is renamed; ``None``
    where it is written by path: where the OS holds no directories, or the
    directory is not there or may not be opened (a path then fails the
    same way). Any other failure to open it (``EIO``) is raised, never
    taken for a directory to use by path."""
    if not _LINK_AT:
        return None
    try:
        fd = _open_dir(directory)
    except (FileNotFoundError, PermissionError):
        return None
    stack.callback(os.close, fd)
    return fd


def _hold_parent(stack: contextlib.ExitStack, fd: int | None) -> int | None:
    """The parent of the open directory ``fd``, held open until ``stack``
    closes; ``None`` where there is none to hold."""
    if fd is None or not _LINK_AT:
        return None
    try:
        parent = _open_dir("..", dir_fd=fd)
    except OSError:
        return None
    stack.callback(os.close, parent)
    return parent


def _dir_identity(directory: Path, fd: int | None = None) -> tuple[object, ...]:
    """The directory ``directory`` (the open directory ``fd``, where given)
    names, by device and inode; by its resolved, case-folded path where it
    is not there (yet) or has no inode. Any other failure to look (``EIO``,
    ``EACCES``, and any on a held descriptor) is raised: a directory named
    one way once and another way next is locked twice."""
    try:
        st = os.stat(directory) if fd is None else os.fstat(fd)
    except FileNotFoundError:
        if fd is not None:
            raise
        st = None
    if st is None or not st.st_ino:  # some file systems report no inode
        return ("path", os.path.normcase(str(Path(directory).resolve())))
    return ("inode", st.st_dev, st.st_ino)


def _atomic_write(path: Path, data: bytes, *, mode: int) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        _write_new(tmp, data, mode=mode | stat.S_IRUSR | stat.S_IWUSR)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    os.chmod(path, mode)
