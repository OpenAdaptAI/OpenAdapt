"""Local Ed25519 key for self-signed Execute receipts.

The key lives under the operator's data directory. Nothing here talks to
OpenAdapt Cloud or to ``openadapt.ai``.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path, PurePath
from types import TracebackType
from typing import BinaryIO, TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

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


def key_dir(data_dir: Path) -> Path:
    return data_dir / "keys"


def fingerprint_of(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def load_or_create_private_key(
    data_dir: Path,
    *,
    demo: bool | None = None,
    extra_key_dirs: tuple[Path, ...] = (),
) -> Ed25519PrivateKey:
    """Return the local signing key, generating it on first start.

    First use is serialized per key directory, across threads and processes:
    every caller racing on an empty directory gets the one key on disk. With
    ``demo``, the key is bound to that role (:func:`bind_key_role`, checking
    ``extra_key_dirs`` too) before it is returned, so it never signs
    anything under the other role. The role is bound while the directory
    the key was read from is still held open, so the key file is resolved
    once.
    """
    bind = None
    if demo is not None:
        bind = functools.partial(
            bind_key_role, data_dir, demo=demo, extra_key_dirs=extra_key_dirs
        )
    return _load_or_create(
        _logical_path(Path(data_dir)).resolve(), demo=demo, bind=bind
    )


#: Binds a key's role, given the key and the directory it was read from.
_Bind = Callable[..., None]


def _load_or_create(
    data_dir: Path, *, demo: bool | None = None, bind: _Bind | None = None
) -> Ed25519PrivateKey:

    directory = key_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _KEY_NAME
    if os.path.lexists(path):  # a FIFO or a dangling link is refused, not replaced
        try:
            return _load(path, demo=demo, bind=bind, pub=True)
        except ValueError as exc:
            # A key still linked twice may be a publisher's temporary link,
            # removed before it lets go of the lock, or one a publisher that
            # died left behind: read it again then.
            if not isinstance(exc.__cause__, HardLinkedKey):
                raise
            _clear_dead_staging_beside(path, directory)
    with contextlib.ExitStack() as stack:
        held = _hold_dir(stack, directory)
        stack.enter_context(_first_use_lock(directory, dir_fd=held))
        if os.path.lexists(path):  # another caller generated it meanwhile
            _clear_dead_staging(directory, path.name, dir_fd=held)
            return _load(path, demo=demo, bind=bind, pub=True)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # The private key first, published by exclusive create, so one key
        # wins even where no cross-process lock exists; a loser adopts the
        # winner's key. Only then the public half, always derived from the
        # key read back from disk, so a caller stopped mid-race never leaves
        # its own. A role is bound to that key too.
        _publish_exclusive(path, pem, mode=0o600)
        return _load(path, demo=demo, bind=bind, pub=True)


def _with_public_half(
    directory: Path, key: Ed25519PrivateKey, *, dir_fd: int | None = None
) -> Ed25519PrivateKey:
    """Write ``ed25519.pub`` from ``key`` when it is missing or another key's;
    with ``dir_fd``, by name in that open directory, beside the key's own
    role record however ``directory`` is renamed meanwhile."""
    pub = directory / _PUB_NAME
    line = _pub_line(key)
    try:
        if dir_fd is None:
            current: bytes | None = _read_regular_bytes(pub)
        else:
            current = _read_regular_bytes(_PUB_NAME, dir_fd=dir_fd)
    except OSError:
        current = None
    if current == line:
        return key
    if dir_fd is None:
        _atomic_write(pub, line, mode=0o644)
    else:
        _atomic_write_at(_PUB_NAME, line, mode=0o644, dir_fd=dir_fd)
    return key


def _pub_line(key: Ed25519PrivateKey) -> bytes:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return raw.hex().encode("ascii") + b"\n"


def _write_new(path: Path, data: bytes, *, mode: int) -> None:
    """Write ``data`` to a new file created with ``mode`` (never wider under
    the umask), so it is not readable by others even for a moment."""
    path.unlink(missing_ok=True)  # a temp a crashed caller left behind
    fd = open_binary(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _publish_exclusive(
    path: Path, data: bytes, *, mode: int, on_link: Callable[[], None] | None = None
) -> bool:
    """Create ``path`` holding ``data`` only if it does not exist yet.

    The bytes are written to a temporary file first and renamed into place
    without replacing anything, under a lock directory that serializes the
    publishers (older ones included), so a reader never sees a partial key
    and the key never has a second link, even for a moment: a publisher
    stopped at any step leaves a key with one link, or none. Only where the
    file system has no such rename is the temporary file hard-linked into
    place instead, and its own link removed at once. False when another
    caller already published ``path``. ``on_link`` runs the moment ``path``
    is published, before anything that may still fail (releasing the lock
    included).
    """

    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    linked = on_link if on_link is not None else (lambda: None)
    try:
        _write_new(tmp, data, mode=mode | stat.S_IRUSR | stat.S_IWUSR)
        with _publish_dir_lock(path):
            if path.exists():
                return False
            try:  # never replacing, even if the lock was deleted
                _rename_noreplace(tmp, path)
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in _NO_EXCLUSIVE_RENAME:
                    raise
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    return False
                linked()
                tmp.unlink(missing_ok=True)
            else:
                linked()
        os.chmod(path, mode)
        return True
    finally:
        tmp.unlink(missing_ok=True)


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


def _clear_dead_staging(
    directory: Path, name: str, *, dir_fd: int | None = None
) -> None:
    """Remove the temporary link a publisher that died between hard-linking
    the key ``name`` into ``directory`` and removing its own link left
    behind, so the key is not refused forever. Only a key with exactly two
    links whose other link is such a temporary name in ``directory``, the
    same file, of a process that is gone, is cleared; any other link stays,
    and the key is refused. With ``dir_fd``, everything is read and removed
    by name in that open directory (the one locked), however ``directory``
    is renamed meanwhile."""

    def at(entry: str) -> str | Path:
        return entry if dir_fd is not None else directory / entry

    try:
        key = os.stat(at(name), dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return
    if not stat.S_ISREG(key.st_mode) or key.st_nlink != 2:
        return
    prefix = f"{name}."
    try:
        entries = os.listdir(directory if dir_fd is None else dir_fd)
    except OSError:
        return  # the key stays refused
    for entry in entries:
        if not (entry.startswith(prefix) and entry.endswith(".tmp")):
            continue
        parts = entry[len(prefix) : -len(".tmp")].split(".")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        if _pid_alive(int(parts[0])):
            continue
        with contextlib.suppress(FileNotFoundError):
            found = os.stat(at(entry), dir_fd=dir_fd, follow_symlinks=False)
            if (found.st_dev, found.st_ino) == (key.st_dev, key.st_ino):
                os.unlink(at(entry), dir_fd=dir_fd)
                return


def _clear_dead_staging_beside(path: Path, directory: Path) -> None:
    """:func:`_clear_dead_staging` for the key file a symlink at ``path``
    names, in the directory that file is in, where its publisher staged it,
    under that directory's own first-use lock (taken alone, never nested
    in ``directory``'s). That directory is held open before its lock is
    taken, and locked, scanned and cleared through that one descriptor, so
    a directory renamed meanwhile is the one scanned; where it cannot be
    held, nothing is cleared, never by path. A key file in
    ``directory`` itself is cleared under ``directory``'s lock by the
    caller."""
    if not os.path.islink(path):
        return
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return  # the key stays refused
    with contextlib.suppress(OSError), contextlib.ExitStack() as stack:
        held = _hold_dir(stack, real.parent)
        if held is None and _LINK_AT:
            return  # never by path where it could be held: the key stays refused
        stack.enter_context(_first_use_lock(real.parent, dir_fd=held))
        _clear_dead_staging(real.parent, real.name, dir_fd=held)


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


#: An empty publish lock directory older than this was left by a publisher
#: that crashed between creating it and recording its owner.
_STALE_PUBLISH_LOCK_S = 30.0
_OWNER_PREFIX = "owner."
#: Before owner files, a lock recorded its holder's PID in this file.
_LEGACY_PID = "pid"


class LockDirReadOnly(PermissionError):
    """A lock directory cannot be created where it goes (``mkdir`` raised
    ``EROFS``, ``EACCES`` or ``EPERM``): nothing can be published there by
    any caller with the same access. Raised by nothing else, so a lock that
    exists but cannot be inspected is never mistaken for one."""


#: An existing lock whose contents cannot be read is waited on as held for
#: this long, then the wait fails: it is never taken for a read-only one.
_UNREADABLE_LOCK_WAIT_S = 30.0


def _pid_alive(pid: int) -> bool:
    """Whether process ``pid`` still runs; unknown counts as alive."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: gone
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


#: Names an older publisher writes into its lock by path: first ``pid.tmp``,
#: then ``pid``. A holder makes both directories in its own lock, each kept
#: non-empty and read-only, then makes the lock itself read-only, so an
#: older publisher evicted while paused that resumes inside this lock fails
#: on them (EISDIR) and never publishes, and its cleanup (a best-effort
#: recursive delete) can remove nothing in it, the owner file included.
#: Where a directory's mode does not stop deletes (Windows), only the EISDIR
#: refusal holds.
_PLACEHOLDERS = (f"{_LEGACY_PID}.tmp", _LEGACY_PID)
_PLACEHOLDER_SENTINEL = "sentinel"


class _DirPin:
    """A lock directory held open by name where a directory can't be opened
    as a descriptor to work in (Windows). There it is opened without delete
    sharing, so while it is held no process can rename, replace or remove
    it: the name names this directory throughout, what is in it is reached
    by name in it, and it is removed only through that handle
    (:meth:`remove`). Elsewhere (only where ``_LOCK_AT`` is off) it is held
    as a descriptor whose identity the name must still show."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd = _open_pinned_dir(path)
        try:
            found = os.fstat(self._fd)
            if not stat.S_ISDIR(found.st_mode) or (
                getattr(found, "st_file_attributes", 0) & 0x400  # a reparse point
            ):
                raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(path))
            if not self.is_current():
                raise FileNotFoundError(errno.ENOENT, "replaced", str(path))
        except BaseException:
            os.close(self._fd)
            raise

    def is_current(self) -> bool:
        """Whether the name still names the directory held."""
        try:
            return os.path.samestat(os.lstat(self.path), os.fstat(self._fd))
        except OSError:
            return False

    def remove(self) -> None:
        """Remove the directory held (empty only), never another at its name."""
        if _PIN_DENIES_DELETE:
            _delete_by_handle(self._fd)  # removed once this handle closes
            return
        if not self.is_current():
            raise FileNotFoundError(errno.ENOENT, "replaced", str(self.path))
        os.rmdir(self.path)

    def close(self) -> None:
        os.close(self._fd)


#: Whether a pinned directory's handle denies delete sharing (Windows), so
#: it can be removed only through that handle.
_PIN_DENIES_DELETE = sys.platform == "win32"
#: How long a directory another waiter has pinned is waited for.
_PIN_WAIT_S = 10.0


def _open_pinned_dir(path: Path) -> int:
    """A descriptor on the directory ``path``; on Windows its handle denies
    delete sharing (so it can't be renamed or removed while open) and opens
    a link or junction itself, never its target."""
    if sys.platform != "win32":
        flags = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        return open_binary(path, os.O_RDONLY | flags)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    deadline = time.monotonic() + _PIN_WAIT_S
    while True:
        handle = create(
            os.fspath(path),
            0x00010000 | 0x0080,  # DELETE | FILE_READ_ATTRIBUTES
            0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE: never FILE_SHARE_DELETE
            None,
            3,  # OPEN_EXISTING
            0x02000000
            | 0x00200000,  # BACKUP_SEMANTICS (a directory) | OPEN_REPARSE_POINT
            None,
        )
        if handle is not None and handle != wintypes.HANDLE(-1).value:
            break
        code = ctypes.get_last_error()
        # Pinned by another waiter judging it, for as long as that takes:
        # wait, as for any holder; never taken for a lock that is gone.
        if code != 32 or time.monotonic() >= deadline:  # ERROR_SHARING_VIOLATION
            raise ctypes.WinError(code)
        time.sleep(0.01)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY)  # type: ignore[attr-defined]
    except BaseException:
        kernel32.CloseHandle(handle)
        raise


def _delete_by_handle(fd: int) -> None:
    """Windows: mark the directory open as ``fd`` for deletion through that
    handle (``FileDispositionInfo``); refused unless it is empty."""
    if sys.platform != "win32":
        raise OSError(errno.ENOSYS, "no handle deletion here")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Disposition(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_info = kernel32.SetFileInformationByHandle
    set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    set_info.restype = wintypes.BOOL
    info = _Disposition(True)
    handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
    if not set_info(handle, 4, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())


class _Lock:
    """A lock directory at ``path``, or (with ``dir_fd``) by its name in
    that open directory, so it is made, read and removed in that directory
    however it is renamed, before, while or after it is held. What is
    inside it is reached through the lock directory opened from there."""

    def __init__(
        self,
        path: Path,
        dir_fd: int | None = None,
        *,
        held_fd: int | None = None,
        pin: _DirPin | None = None,
    ) -> None:
        self.path = Path(path)
        self.dir_fd = dir_fd if _LOCK_AT else None
        self.name: str | Path = self.path if self.dir_fd is None else self.path.name
        #: The lock directory itself held open (:meth:`hold`): what is inside
        #: it is reached only through that one directory.
        self.held_fd = held_fd
        #: Where it cannot be held open to work in (Windows), the directory
        #: pinned at its name (:class:`_DirPin`) for as long as it is held.
        self.pin = pin

    @contextlib.contextmanager
    def hold(self) -> Iterator[_Lock]:
        """This lock directory opened once, and what is inside it reached
        through that one descriptor, so a newer lock made at the same name
        meanwhile is never touched. Where directories cannot be opened by
        name (Windows), this lock pinned at its name (:class:`_DirPin`): no
        newer lock can take the name while it is held."""
        if not _LOCK_AT:
            pin = _DirPin(self.path)
            try:
                yield _Lock(self.path, pin=pin)
            finally:
                pin.close()
            return
        fd = open_binary(
            self.name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=self.dir_fd,
        )
        try:
            yield _Lock(self.path, self.dir_fd, held_fd=fd)
        finally:
            os.close(fd)

    def is_held_generation(self) -> bool:
        """Whether the name still names the directory :meth:`hold` opened
        (or pinned); one that cannot be looked at, or a lock never held, is
        not known to."""
        if self.pin is not None:
            return self.pin.is_current()
        try:
            if self.held_fd is not None:
                return os.path.samestat(self.lstat(), os.fstat(self.held_fd))
        except OSError:
            return False
        return False

    def clear_held(self) -> None:
        """Remove the placeholders and then the lock directory :meth:`hold`
        holds, only while it holds no owner file: what is inside it is
        reached only through it (or, by name, only while it is pinned
        there), and its name is removed only if, checked just before, it
        still names it. A holder's lock is never empty
        (:func:`_acquire_owned_dir`), so that removal can never take a
        newer holder's lock made at the name meanwhile."""
        if not self.is_held_generation():
            return
        try:
            entries = self.listdir()
        except OSError:
            return
        if any(name.startswith(_OWNER_PREFIX) for name in entries):
            return
        with contextlib.suppress(OSError):
            self.chmod(0o700)
        for name in _PLACEHOLDERS:
            if name not in entries:
                continue
            if not self.is_held_generation():
                return
            self.remove_placeholder(name)
        if self.is_held_generation():
            with contextlib.suppress(OSError):
                self.rmdir()  # fails if a holder filled it meanwhile

    def mkdir(self) -> None:
        os.mkdir(self.name, 0o700, dir_fd=self.dir_fd)

    def lstat(self) -> os.stat_result:
        return os.lstat(self.name, dir_fd=self.dir_fd)

    def chmod(self, mode: int) -> None:
        if self.held_fd is not None:
            os.fchmod(self.held_fd, mode)  # the directory held, never a newer one
            return
        os.chmod(self.name, mode, dir_fd=self.dir_fd)

    def rmdir(self) -> None:
        if self.pin is not None:
            self.pin.remove()  # through the handle held, never by name
            return
        os.rmdir(self.name, dir_fd=self.dir_fd)

    def mtime(self) -> float:
        if self.held_fd is not None:
            return os.fstat(self.held_fd).st_mtime
        return os.stat(self.name, dir_fd=self.dir_fd).st_mtime

    def _inside(self, op: Callable[[str | Path, int | None], _T], name: str) -> _T:
        if self.held_fd is not None:
            return op(name, self.held_fd)
        if self.dir_fd is None:
            return op(self.path / name, None)
        fd = open_binary(
            self.name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=self.dir_fd,
        )
        try:
            return op(name, fd)
        finally:
            os.close(fd)

    def listdir(self) -> list[str]:
        if self.dir_fd is None and self.held_fd is None:
            return os.listdir(self.path)
        return self._inside(lambda _, fd: os.listdir(fd), ".")

    def touch(self, name: str) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        self._inside(
            lambda p, fd: os.close(open_binary(p, flags, 0o600, dir_fd=fd)), name
        )

    def unlink(self, name: str) -> None:
        self._inside(lambda p, fd: os.unlink(p, dir_fd=fd), name)

    def is_file_at(self, name: str) -> bool:
        """Whether something not a directory is at ``name`` in the lock;
        only "nothing there" is no; any other failure to look is raised."""
        try:
            found = self._inside(
                lambda p, fd: os.stat(p, dir_fd=fd, follow_symlinks=False), name
            )
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                return False
            raise
        return not stat.S_ISDIR(found.st_mode)

    def exists_at(self, name: str) -> bool:
        try:
            self._inside(lambda p, fd: os.stat(p, dir_fd=fd), name)
        except OSError:
            return False
        return True

    def read_text(self, name: str) -> str:
        return self._inside(
            lambda p, fd: _read_regular_bytes(p, dir_fd=fd), name
        ).decode("ascii")

    def make_placeholder(self, name: str) -> None:
        """``mkdir`` ``name`` in the lock (``FileExistsError`` when anything
        is there), with one file in it, then make it read-only so that file
        stays."""

        def make(p: str | Path, fd: int | None) -> None:
            os.mkdir(p, 0o700, dir_fd=fd)
            os.chmod(p, 0o700, dir_fd=fd)  # whatever the umask left it
            inner = _Lock(Path(p) if fd is None else self.path / p, fd)
            inner.touch(_PLACEHOLDER_SENTINEL)
            os.chmod(p, 0o500, dir_fd=fd)

        self._inside(make, name)

    def remove_placeholder(self, name: str) -> None:
        """Remove a placeholder directory; never a file an older publisher
        wrote."""

        def remove(p: str | Path, fd: int | None) -> None:
            if not stat.S_ISDIR(os.stat(p, dir_fd=fd, follow_symlinks=False).st_mode):
                return
            os.chmod(p, 0o700, dir_fd=fd)
            inner = _Lock(Path(p) if fd is None else self.path / p, fd)
            with contextlib.suppress(FileNotFoundError):
                inner.unlink(_PLACEHOLDER_SENTINEL)
            os.rmdir(p, dir_fd=fd)

        with contextlib.suppress(OSError):
            self._inside(remove, name)


#: Whether a lock directory can be made, read and removed by name in an open
#: directory, so a lock stays in the directory held open.
_LOCK_AT = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and all(
        fn in os.supports_dir_fd
        for fn in (os.mkdir, os.rmdir, os.unlink, os.stat, os.chmod)
    )
)

#: A lock directory being filled before it is installed at the lock's name.
_STAGING_SUFFIX = ".staging"


def _acquire_owned_dir(lock_dir: Path, *, dir_fd: int | None = None) -> str | None:
    """Take ``lock_dir`` (by name in the open directory ``dir_fd``, where
    given); our ``owner.<pid>.<nonce>`` token on success, ``None`` while
    somebody else holds it.

    The lock is filled before it is at its name: a staging directory beside
    it (named for our token, so nobody else touches it) gets our owner file
    and the placeholders, and is then renamed to ``lock_dir`` without
    replacing anything. A holder's lock is therefore never empty, from the
    moment it is at the name until its holder releases it, so no ``rmdir``
    by name (a stale-lock cleaner's, ours or an older version's) can ever
    remove it, and nothing can be renamed over it. Where the file system has
    no rename that never replaces, a plain rename is used: it replaces only
    an empty directory, which is no holder of ours (an older publisher's,
    just made, whose ``pid`` write then fails on our placeholders).

    On contention the rename fails; what is at ``lock_dir`` is then judged
    by one ``lstat``, which never follows a symlink: a real directory is a
    holder, nothing there is a holder that just released, and anything else
    (a file, or a symlink even to a directory) no holder will ever release.
    An older publisher's ``pid.tmp`` or ``pid`` in its lock is a holder too.
    A failure to make, fill or install the staging directory (a denied
    permission, ``ENOSPC``) is raised, and the staging directory removed."""
    lock = _Lock(lock_dir, dir_fd)
    token = f"{_OWNER_PREFIX}{os.getpid()}.{os.urandom(8).hex()}"
    stage = _Lock(
        lock_dir.with_name(f"{lock_dir.name}.{token}{_STAGING_SUFFIX}"), dir_fd
    )
    try:
        stage.mkdir()
    except OSError as exc:
        if exc.errno not in _READ_ONLY:
            raise
        if _held_where_read_only(lock):
            return None  # a holder, or one that can't be judged: waited on
        raise LockDirReadOnly(exc.errno, exc.strerror, str(lock_dir)) from exc
    installed = False
    try:
        # Made by us just now, so nobody else holds it: its mode is ours to
        # set, whatever the umask left it, and a failure to is raised.
        stage.chmod(0o700)
        stage.touch(token)
        for name in _PLACEHOLDERS:
            stage.make_placeholder(name)
        try:
            _install_lock(stage, lock)
        except OSError as exc:
            if not isinstance(exc, FileExistsError) and exc.errno not in (
                errno.EEXIST,
                errno.ENOTEMPTY,
            ):
                raise
            try:
                found = lock.lstat()
            except FileNotFoundError:
                return None  # the holder released it meanwhile
            if stat.S_ISDIR(found.st_mode):
                return None  # held
            raise FileExistsError(
                errno.EEXIST, "a lock no holder releases", str(lock_dir)
            ) from exc
        installed = True
        try:
            # At its name now, and never empty there: only now read-only.
            if _LOCK_AT:
                with lock.hold() as held:
                    held.chmod(0o500)
                    if held.listdir().count(token) != 1:
                        raise OSError(errno.EBUSY, "lock replaced", str(lock_dir))
            else:
                lock.chmod(0o500)  # never empty: nothing is renamed over it
        except BaseException:
            _release_owned_dir(lock_dir, token, dir_fd=dir_fd)
            raise
        return token
    finally:
        if not installed:
            _discard_staging(stage, token)


def _held_where_read_only(lock: _Lock) -> bool:
    """Whether a lock may be held at ``lock``, judged where no staging
    directory can be made beside it (a read-only parent): the lock there is
    looked at before the parent is ever taken for one no lock is needed in.
    Nothing there (``ENOENT``) is no holder; nor is a lock directory that
    holds no owner file and no older publisher's ``pid``: a holder's lock is
    never empty of its owner (:func:`_acquire_owned_dir`), so that is one
    released whose name couldn't be removed. Anything else is held: a lock
    with an owner (a dead one's is cleared by the waiter), and one that
    can't be looked at or read, which the waiter gives up on once
    :data:`_UNREADABLE_LOCK_WAIT_S` has passed. A file or a link at the name
    is a lock no holder releases (``FileExistsError``)."""
    try:
        found = lock.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISDIR(found.st_mode):
        raise FileExistsError(errno.EEXIST, "a lock no holder releases", str(lock.path))
    try:
        with lock.hold() as held:
            entries = held.listdir()
            if any(name.startswith(_OWNER_PREFIX) for name in entries):
                return True
            return any(
                name in entries and held.is_file_at(name) for name in _PLACEHOLDERS
            )
    except FileNotFoundError:
        return False  # released meanwhile
    except OSError:
        return True


def _install_lock(stage: _Lock, lock: _Lock) -> None:
    """Rename the filled staging directory to the lock's name, never
    replacing a lock there (see :func:`_acquire_owned_dir`)."""
    try:
        if lock.dir_fd is not None:
            _rename_noreplace_at(str(stage.name), str(lock.name), lock.dir_fd)
        else:
            _rename_noreplace(stage.path, lock.path)
    except OSError as exc:
        if exc.errno not in _NO_EXCLUSIVE_RENAME or isinstance(exc, FileExistsError):
            raise
        os.rename(stage.name, lock.name, src_dir_fd=lock.dir_fd, dst_dir_fd=lock.dir_fd)


def _discard_staging(stage: _Lock, token: str) -> None:
    """Remove a staging directory and what was put in it; it never held a
    lock, and nobody else uses its name. It is opened first without
    following a symlink (or, on Windows, pinned, which refuses a link or
    junction) and changed only through that handle: something else put at
    the name, a link above all, is never followed, and its target's mode
    and contents are never touched."""
    try:
        with stage.hold() as held:
            with contextlib.suppress(OSError):
                held.chmod(0o700)
            with contextlib.suppress(OSError):
                held.unlink(token)
            for name in _PLACEHOLDERS:
                held.remove_placeholder(name)
            if held.is_held_generation():
                with contextlib.suppress(OSError):
                    held.rmdir()
    except OSError:
        return  # gone, or not a directory: nothing of a staging to remove


def _clear_dead_stagings(lock_dir: Path, dir_fd: int | None) -> None:
    """Remove the staging directories a publisher that died before installing
    its lock left beside ``lock_dir``: only those named for a process that is
    gone, never one still filling its own."""
    prefix = f"{lock_dir.name}.{_OWNER_PREFIX}"
    try:
        entries = os.listdir(
            lock_dir.parent if dir_fd is None or not _LOCK_AT else dir_fd
        )
    except OSError:
        return
    for entry in entries:
        if not (entry.startswith(prefix) and entry.endswith(_STAGING_SUFFIX)):
            continue
        token = entry[len(lock_dir.name) + 1 : -len(_STAGING_SUFFIX)]
        try:
            pid = int(token[len(_OWNER_PREFIX) :].split(".", 1)[0])
        except ValueError:
            continue
        if not _pid_alive(pid):
            _discard_staging(_Lock(lock_dir.with_name(entry), dir_fd), token)


def _release_owned_dir(
    lock_dir: Path, token: str, *, dir_fd: int | None = None
) -> None:
    """Remove our owner file, then the placeholders and the directory only
    while no owner file is left, all through the lock directory held open
    (or pinned), so a lock somebody else now holds is never touched."""
    try:
        with _Lock(lock_dir, dir_fd).hold() as lock:
            with contextlib.suppress(OSError):
                lock.chmod(0o700)
            with contextlib.suppress(FileNotFoundError):
                lock.unlink(token)
            lock.clear_held()
    except (FileNotFoundError, NotADirectoryError):
        return  # gone already: nothing of ours is left to remove


def _break_stale_lock(lock_dir: Path, *, dir_fd: int | None = None) -> bool:
    """Clear ``lock_dir`` only on evidence its owner is gone. Each step names
    the exact dead owner file and removes only a directory no owner holds,
    so a waiter that resumes late can never clear a fresh holder's lock. A
    lock with no owner file still there past the stale window was left by a
    publisher that stopped between creating it and recording its owner.
    True when the lock cannot be inspected (another user's, say): it is
    held, as far as anyone can tell.

    The lock directory is held (:meth:`_Lock.hold`) for the whole judgement:
    everything in it is read and removed through it, and its name is removed
    only while it still names it, so a newer lock made at the name meanwhile
    is never touched."""
    try:
        with _Lock(lock_dir, dir_fd).hold() as lock:
            return _break_held_stale_lock(lock)
    except (FileNotFoundError, NotADirectoryError):
        return False  # released meanwhile
    except OSError:
        return True  # cannot be opened to inspect: held


def _break_held_stale_lock(lock: _Lock) -> bool:
    """:func:`_break_stale_lock` on the lock directory ``lock`` holds."""
    try:
        entries = lock.listdir()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError:
        return True
    owners = [name for name in entries if name.startswith(_OWNER_PREFIX)]
    if not owners:
        try:
            legacy = any(
                name in entries and lock.is_file_at(name) for name in _PLACEHOLDERS
            )
        except OSError:
            return True  # what is in it cannot be told: held
        if legacy:
            try:
                return _break_held_legacy_lock(lock)
            except OSError:
                return True  # what is in it cannot be told: held
        try:
            age = time.time() - lock.mtime()
        except FileNotFoundError:
            return False
        if age > _STALE_PUBLISH_LOCK_S:
            lock.clear_held()
        return False
    for name in owners:
        try:
            pid = int(name[len(_OWNER_PREFIX) :].split(".", 1)[0])
        except ValueError:
            continue
        if _pid_alive(pid):
            continue  # age alone never evicts a live holder
        if not lock.exists_at(name):
            continue  # cleared by another waiter meanwhile
        with contextlib.suppress(OSError):
            lock.chmod(0o700)  # a dead holder left it read-only
        if not lock.is_held_generation():
            return False  # replaced meanwhile: a newer lock, not ours
        try:
            lock.unlink(name)
        except FileNotFoundError:
            continue  # cleared by another waiter meanwhile
        lock.clear_held()
    return False


def _break_legacy_lock(lock_dir: Path, *, dir_fd: int | None = None) -> bool:
    """Clear a lock an older version left holding ``pid``, once that PID is
    dead, or garbled (or never published past ``pid.tmp``) past the stale
    window. Both ``pid`` and ``pid.tmp`` are read wherever present: either
    naming a live PID holds the lock, and either being there but unreadable
    (``EACCES``, ``EIO``) names an owner nobody can judge: it is held, never
    aged out, and True is returned, as for any lock that cannot be
    inspected.

    The lock directory is opened once and everything in it is read and
    removed through that one descriptor, so a waiter that resumes after a
    fresh holder has made a new lock at the same name never removes that
    holder's ``pid``; the directory itself is cleared only while its name
    still names the one inspected."""
    try:
        with _Lock(lock_dir, dir_fd).hold() as lock:
            return _break_held_legacy_lock(lock)
    except (FileNotFoundError, NotADirectoryError):
        return False  # released meanwhile
    except OSError:
        return True  # cannot be opened to inspect: held


def _break_held_legacy_lock(lock: _Lock) -> bool:
    """:func:`_break_legacy_lock` on the lock directory ``lock`` holds open."""
    found: dict[str, int | None] = {}
    try:
        for name in _PLACEHOLDERS:
            if not lock.is_file_at(name):
                continue  # absent, or a newer holder's placeholder
            try:
                text = lock.read_text(name)
            except FileNotFoundError:
                continue  # released meanwhile
            except ValueError:  # non-ASCII bytes
                text = ""
            try:
                found[name] = int(text)
            except ValueError:
                found[name] = None  # garbled
    except OSError:
        return True  # an owner that cannot be read: held
    if not found:
        return False  # released meanwhile
    if any(pid is not None and _pid_alive(pid) for pid in found.values()):
        return False
    # Only a ``pid`` that names a dead process clears the lock at once; one
    # garbled, or only ``pid.tmp``, is judged by age.
    if found.get(_LEGACY_PID) is None:
        try:
            age = time.time() - lock.mtime()
        except FileNotFoundError:
            return False
        if age <= _STALE_PUBLISH_LOCK_S:
            return False
    try:
        for name in _PLACEHOLDERS:
            if not lock.is_held_generation():
                return False  # replaced meanwhile: a newer lock, not ours
            if lock.is_file_at(name):
                with contextlib.suppress(FileNotFoundError):
                    lock.unlink(name)
    except OSError:
        return True
    lock.clear_held()
    return False


@contextlib.contextmanager
def _publish_dir_lock(path: Path) -> Iterator[None]:
    """Hold ``<path>.publish.lock``, published already owned (see above)."""
    with _owned_dir_lock(path.with_name(f"{path.name}.publish.lock")):
        yield


@contextlib.contextmanager
def _owned_dir_lock(lock_dir: Path, *, dir_fd: int | None = None) -> Iterator[str]:
    """Hold ``lock_dir`` (by name in the open directory ``dir_fd``, where
    given), published already owned, waiting for a live holder and clearing
    one that died (see above); given our owner file's name."""
    unreadable_since: float | None = None
    _clear_dead_stagings(lock_dir, dir_fd)
    while True:
        token = _acquire_owned_dir(lock_dir, dir_fd=dir_fd)
        if token is not None:
            break
        if not _break_stale_lock(lock_dir, dir_fd=dir_fd):
            unreadable_since = None
        elif unreadable_since is None:
            unreadable_since = time.monotonic()
        elif time.monotonic() - unreadable_since > _UNREADABLE_LOCK_WAIT_S:
            raise OSError(
                errno.EBUSY, "held by a lock that cannot be inspected", str(lock_dir)
            )
        time.sleep(0.01)
    try:
        yield token
    finally:
        _release_owned_dir(lock_dir, token, dir_fd=dir_fd)


def _load(
    path: Path,
    *,
    demo: bool | None = None,
    bind: _Bind | None = None,
    pub: bool = False,
) -> Ed25519PrivateKey:
    """The key at ``path``, read from its resolved directory held open, so
    with ``demo`` its role record and the issuer archives in that directory,
    its parent and its grandparent are checked in the same directories the
    key came from, and with ``bind`` its role is bound there (given the key,
    the :class:`PinnedKeyDir` and the slot ``path`` is in, held open from
    before the key is read), before the directories are let go. The key
    file is found through that held slot: a key file in it is read from it,
    and a symlink there is read as the slot links it now, so a slot swapped
    meanwhile never pairs one slot's key with another's records. With
    ``pub``, the public half is written into that slot too."""
    path = Path(path)
    with contextlib.ExitStack() as stack:
        slot_fd = None
        if bind is not None or pub:
            slot_fd = _hold_dir(stack, path.parent)
        try:
            real, held, expect = _key_in_slot(path, slot_fd)
            pinned = stack.enter_context(
                PinnedKeyDir(real.parent, dir_fd=slot_fd if held else None)
            )
            data, _ = pinned.read_key(real.name, expect=expect)
            loaded = serialization.load_pem_private_key(data, password=None)
            if not isinstance(loaded, Ed25519PrivateKey):
                raise ValueError(f"execute-ref key is not Ed25519: {path}")
            if demo is not None:
                pinned.check_role(loaded, demo=demo)
        except OSError as exc:
            raise ValueError(f"execute-ref key {path} cannot be read ({exc})") from exc
        if bind is not None:
            bind(loaded, pinned=pinned, slot_fd=slot_fd)
        if pub:
            _with_public_half(path.parent, loaded, dir_fd=slot_fd)
    return loaded


def _key_in_slot(
    path: Path, slot_fd: int | None
) -> tuple[Path, bool, tuple[int, int] | None]:
    """Where the key file ``path`` is, seen through its slot ``slot_fd``
    held open: the file's resolved path; whether it is in that slot itself;
    and, for a symlink there, the device and inode of the file it links to
    now, which the file read must be. Without ``slot_fd``, by path."""
    if slot_fd is None:
        return path.resolve(strict=True), False, None
    found = os.stat(path.name, dir_fd=slot_fd, follow_symlinks=False)
    here = _held_path(slot_fd, path.parent.resolve())
    if not stat.S_ISLNK(found.st_mode):
        return here / path.name, True, None
    target = os.stat(path.name, dir_fd=slot_fd)
    link = os.readlink(path.name, dir_fd=slot_fd)
    real = (here / link).resolve(strict=True)
    return real, False, (target.st_dev, target.st_ino)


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


class PinnedKeyDir:
    """A key directory, its parent and its grandparent held open, so the key
    file, its role record and the issuer archives at all three levels are
    read from the same directories, however they are renamed meanwhile.
    Where the OS has no directory descriptors, or cannot open the key
    directory, each is read by path instead; an ancestor that cannot be
    opened is read by path, and the directories below it stay held."""

    def __init__(self, directory: Path, *, dir_fd: int | None = None) -> None:
        self.directory = Path(directory)
        #: An open descriptor of ``directory`` to hold (a copy of) instead.
        self._seed = dir_fd
        parent = self.directory.parent
        self.levels = (self.directory, parent, parent.parent)
        self.fds: tuple[int, ...] | None = None
        #: For each of ``fds``, whether it was opened search-only: one that
        #: was lists nothing and its records are read by name.
        self.search_only: tuple[bool, ...] = ()
        #: The key file last read, whose own role record is checked too.
        self.key_name = _KEY_NAME

    def __enter__(self) -> PinnedKeyDir:
        if not _DIR_FDS:
            return self
        try:
            if self._seed is not None:
                fds = [os.dup(self._seed)]
            else:
                fds = [_open_dir(self.directory)]
        except PermissionError:  # no search-only open here: read by path
            return self
        try:
            for _ in range(2):
                try:
                    fds.append(_open_dir("..", dir_fd=fds[-1]))
                except OSError:
                    # An ancestor that cannot be opened is read by path;
                    # the directory already held stays held.
                    break
            search_only = tuple(_search_only(fd) for fd in fds)
        except BaseException:
            with contextlib.suppress(OSError):  # the setup failure is raised
                _close_all(fds)
            raise
        self.fds = tuple(fds)
        self.search_only = search_only
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        fds, self.fds, self.search_only = self.fds or (), None, ()
        _close_all(fds)

    @property
    def dir_fd(self) -> int | None:
        """The key directory's descriptor while held open; ``None`` where it
        is read by path."""
        return self.fds[0] if self.fds else None

    def read_key(
        self,
        name: str,
        *,
        check_mode: Callable[[int], None] | None = None,
        expect: tuple[int, int] | None = None,
    ) -> tuple[bytes, int]:
        """The private key file ``name`` in the directory, and its mode,
        which ``check_mode`` sees before any of it is read. A file with
        another link raises :class:`HardLinkedKey`; one that is not the file
        ``expect`` (device, inode) names, ``OSError``."""
        self.key_name = name

        def check(st: os.stat_result) -> None:
            if expect is not None and (st.st_dev, st.st_ino) != expect:
                raise OSError(errno.ESTALE, "key file replaced meanwhile", name)
            if st.st_nlink > 1:  # Windows reports links too
                raise HardLinkedKey(
                    errno.EMLINK, "private key file has another hard link", name
                )
            if check_mode is not None:
                check_mode(st.st_mode)

        if self.fds is None:
            return _read_regular(self.directory / name, check_stat=check)
        return _read_regular(name, dir_fd=self.fds[0], check_stat=check)

    def check_role(
        self, key: Ed25519PrivateKey | Ed25519PublicKey, *, demo: bool
    ) -> None:
        """:func:`check_key_role` for the directory, read through the held
        descriptors: ``ValueError`` when its role records (the directory's
        and the key file's own) or an issuer archive at any level records
        ``key`` with the other role, or cannot be read."""
        if self.fds is None:
            check_key_role(
                key, demo=demo, key_dir=self.directory, pem_name=self.key_name
            )
            return
        public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
        _check_role_records(
            public,
            self.directory,
            self.key_name,
            demo=demo,
            dir_fd=self.fds[0],
            search_only=self.search_only[0],
        )
        fingerprint = fingerprint_of(public)
        for level, data_dir in enumerate(self.levels):
            if level >= len(self.fds):  # an ancestor not held: by path
                recorded = _archived_role(data_dir, fingerprint)
            else:
                data = _read_issuer_at(self.fds[level], data_dir, fingerprint)
                recorded = (
                    None
                    if data is None
                    else _read_issuer(data_dir, fingerprint, data)[1]
                )
            _refuse_other_role(data_dir, fingerprint, recorded, demo)

    def check_siblings(
        self, key: Ed25519PrivateKey | Ed25519PublicKey, *, demo: bool
    ) -> None:
        """:meth:`check_role` for the other role's slot beside the
        directory, found through its parent and grandparent held open, never
        by a path that may name another directory now: ``demo/keys`` beside
        a ``keys``, and ``keys`` beside a ``demo``'s ``keys``. Each held
        ancestor is used on its own: ``demo/keys`` through a held parent
        even where the grandparent cannot be opened. Only a sibling whose
        ancestor is not held is found by path (:func:`_physical_siblings`)."""
        if self.fds is None or len(self.fds) < 2:
            for one in _physical_siblings((), (self.directory,)):
                check_key_role(key, demo=demo, key_dir=one)
            return
        here, parent = self.fds[:2]
        if not _entry_is(parent, "keys", here):
            return
        found: list[tuple[int, tuple[str, ...], Path]] = [
            (parent, (DEMO_KEY_DIR, "keys"), self.levels[1] / DEMO_KEY_DIR)
        ]
        if len(self.fds) > 2:
            if _entry_is(self.fds[2], DEMO_KEY_DIR, parent):
                found.append((self.fds[2], ("keys",), self.levels[2]))
        elif _named(self.levels[1], DEMO_KEY_DIR):  # grandparent not held
            check_key_role(key, demo=demo, key_dir=key_dir(self.levels[2]))
        for base, names, home in found:
            fd = _open_below(base, names, key_dir(home))
            if fd is None:
                continue
            try:
                with PinnedKeyDir(key_dir(home), dir_fd=fd) as other:
                    other.check_role(key, demo=demo)
            finally:
                os.close(fd)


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


def _read_issuer_at(fd: int, data_dir: Path, fingerprint: str) -> bytes | None:
    """``issuers/<fingerprint>.json`` read through the open directory ``fd``
    (``data_dir``); ``None`` only when nothing is there. An ``issuers`` that
    is no directory or a symlink to nothing, or a record that is a symlink
    or cannot be read, raises ``ValueError``."""
    path = _issuer_path(data_dir, fingerprint)
    try:
        issuers = _open_dir(ISSUERS_DIR, dir_fd=fd)
    except FileNotFoundError:
        if _lexists_at(ISSUERS_DIR, fd):
            raise ValueError(f"{path.parent} is a symlink to nothing") from None
        return None
    except OSError as exc:
        raise ValueError(f"{path.parent} cannot be read ({exc})") from exc
    try:
        return _read_regular_bytes(path.name, dir_fd=issuers)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"issuer record {path} cannot be read ({exc})") from exc
    finally:
        os.close(issuers)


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


def sign_bytes(key: Ed25519PrivateKey, payload: bytes) -> str:
    return "ed25519:" + key.sign(payload).hex()


def verify_signature(
    public_key: Ed25519PublicKey, payload: bytes, signature: str
) -> bool:
    if not signature.startswith("ed25519:"):
        return False
    try:
        public_key.verify(bytes.fromhex(signature.split(":", 1)[1]), payload)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


#: What a role binding signs, beside the receipt itself: which role the key
#: had when it signed this receipt. Domain-separated from every receipt.
ROLE_BINDING_SCHEMA = "openadapt.issuer-role-binding/v1"
#: Public halves of every key a worker has signed with, by fingerprint, each
#: with its role (demo or not), so a receipt still verifies, and keeps its
#: label, after its key is replaced. Outside every key directory, so
#: replacing a key leaves it in place.
ISSUERS_DIR = "issuers"


def _role_binding(
    *,
    demo: bool,
    issuer_key_fingerprint: str,
    receipt_id: str,
    execution_id: str | None,
) -> bytes:
    binding: dict[str, object] = {
        "demo": bool(demo),
        "issuer_key_fingerprint": issuer_key_fingerprint,
        "receipt_id": receipt_id,
        "schema": ROLE_BINDING_SCHEMA,
    }
    if execution_id is not None:
        binding["execution_id"] = execution_id
    return json.dumps(
        binding, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def sign_role_binding(
    key: Ed25519PrivateKey,
    *,
    demo: bool,
    receipt_id: str,
    execution_id: str | None = None,
) -> str:
    """Sign, with the key that signs the receipt, that it signed
    ``receipt_id`` (for ``execution_id``, where there is one) as a demo key
    or not. The receipt's own signature stays over the receipt alone."""
    return sign_bytes(
        key,
        _role_binding(
            demo=demo,
            issuer_key_fingerprint=fingerprint_of(key.public_key()),
            receipt_id=receipt_id,
            execution_id=execution_id,
        ),
    )


def verify_role_binding(
    public_key: Ed25519PublicKey,
    signature: object,
    *,
    demo: bool,
    receipt_id: object,
    execution_id: str | None = None,
) -> bool:
    """Whether ``signature`` binds exactly this role, issuer and receipt."""
    if not isinstance(signature, str) or not isinstance(receipt_id, str):
        return False
    return verify_signature(
        public_key,
        _role_binding(
            demo=demo,
            issuer_key_fingerprint=fingerprint_of(public_key),
            receipt_id=receipt_id,
            execution_id=execution_id,
        ),
        signature,
    )


def _issuer_path(data_dir: Path, fingerprint: str) -> Path:
    return data_dir / ISSUERS_DIR / f"{fingerprint.split(':', 1)[-1]}.json"


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for name, value in pairs:
        if name in out:
            raise ValueError(f"duplicate key {name!r}")
        out[name] = value
    return out


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _read_record(path: Path, data: bytes | None = None) -> object:
    """``path`` (or ``data``, already read from it) parsed as JSON, refusing
    a repeated key, whose meaning depends on the parser, and ``NaN`` or
    ``Infinity``, which are not JSON. ``FileNotFoundError`` only when
    nothing is there: a symlink to nothing, at ``path`` or a directory above
    it, is a record that cannot be read (``ValueError``), never an absent
    one."""
    if data is None:
        data = _read_record_bytes(path)
    return json.loads(
        data.decode("ascii"),
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def _read_record_bytes(path: Path) -> bytes:
    """The bytes of the record at ``path``; ``FileNotFoundError`` only when
    nothing is there, never for a symlink to nothing at ``path`` or above."""
    try:
        return _read_regular_bytes(path)
    except FileNotFoundError:
        for name in (path, *path.parents):
            if os.path.islink(name) and not os.path.exists(name):
                raise ValueError(f"{name} is a symlink to nothing") from None
        raise


_P = TypeVar("_P", bound=PurePath)


def _logical_path(
    raw: _P,
    *,
    cwd: _P | None = None,
    drive_cwd: Callable[[str], str] = os.path.abspath,
) -> _P:
    """``raw`` made absolute the way the OS walks it, with its symlinks
    kept. A ``..`` steps out of the directory reached so far: a symlink's
    target's parent (so ``link/..`` is resolved, as the OS walks it), an
    ordinary directory's parent as written (so ``alias/sub/..`` keeps
    ``alias``). Every other component stays as written, so
    ``sub/../alias/key.pem`` keeps ``alias`` and the archive beside it. A
    ``..`` out of a name that is missing, no directory, or not searchable
    raises ``FileNotFoundError``, ``NotADirectoryError`` or
    ``PermissionError``, as the OS refuses to walk it; the last component
    need not exist. A Windows path keeps its anchor: ``\\vault`` is on the
    current (``cwd``) drive, and ``D:item`` is relative to drive ``D:``'s
    own current directory (``drive_cwd``)."""
    cur = _walk_start(raw, cwd, drive_cwd)
    for part in raw.parts[1:] if raw.anchor else raw.parts:
        if part == ".":
            continue
        if part == "..":
            here = Path(cur)
            os.stat(here / "..")  # as the OS walks it: exists, a dir, searchable
            if here.is_symlink():
                cur = type(raw)(here.resolve(strict=True).parent)
            else:
                cur = cur.parent
        else:
            cur = cur / part
    return cur


def _walk_start(raw: _P, cwd: _P | None, drive_cwd: Callable[[str], str]) -> _P:
    """Where the OS starts walking ``raw``: its anchor, the current drive's
    root for a rooted path with no drive, a drive's current directory for a
    drive-relative path, or the current directory."""
    cls = type(raw)

    def here() -> _P:
        return cls(os.getcwd()) if cwd is None else cwd

    if raw.is_absolute():
        return cls(raw.anchor)
    if raw.root:  # \vault: rooted on the current drive
        return cls(here().drive + raw.root)
    if raw.drive:  # D:item: relative to that drive's current directory
        current = here()
        if raw.drive.casefold() == current.drive.casefold():
            return current
        return cls(drive_cwd(raw.drive))
    return here()


def _spellings(path: Path) -> tuple[Path, ...]:
    """``path`` as written, made absolute with its symlinks kept
    (:func:`_logical_path`), and resolved: a directory reached through a
    symlink has an archive beside it under each spelling."""
    logical = _logical_path(Path(path))
    return tuple(dict.fromkeys((logical, logical.resolve())))


def _role_names(
    pem_name: str, key: Ed25519PrivateKey | Ed25519PublicKey
) -> tuple[str, ...]:
    """The role records read for ``key`` in the key file ``pem_name``: its
    directory's, its own (:func:`role_record_name`), and those earlier
    versions named for the key file: ``<pem_name>.role.json`` (where that
    name fits) and a hash of the key file's name."""
    if pem_name == _KEY_NAME:
        legacy: tuple[str, ...] = ()
    else:
        raw = pem_name.encode("utf-8", "surrogateescape")
        hashed = f"pem-{hashlib.sha256(raw).hexdigest()[:32]}.role.json"
        named = (f"{pem_name}.role.json",) if len(raw) + 10 <= 255 else ()
        legacy = (*named, hashed)
    return tuple(dict.fromkeys((_ROLE_NAME, _key_record_name(key), *legacy)))


def _check_role_records(
    public: Ed25519PublicKey,
    directory: Path,
    pem_name: str,
    *,
    demo: bool,
    dir_fd: int | None = None,
    search_only: bool = False,
) -> None:
    """Refuse ``public`` for this role by the role records in ``directory``
    (read by name in ``dir_fd``, where given). Those :func:`_role_names`
    names for the key file ``pem_name``, and for each name the directory
    lists for that same file (another case of it), are checked as
    :func:`check_role_slot` checks them. Every other record there was named
    for some key file by an earlier version, whatever that file is called
    now: one that reads cleanly and records this key with the other role
    is refused too; one that cannot be read may be any other file's, and
    is left to it, whatever the case of its ``.role.json``. A directory
    that is absent, or may be searched but not listed (``search_only``,
    for ``dir_fd``), is read by name; one that fails to list for any other
    reason is refused."""
    entries = _list_records(directory, dir_fd, search_only=search_only)
    names = list(_role_names(pem_name, public))
    if pem_name != _KEY_NAME:
        folded = pem_name.casefold()
        for entry in entries:
            if entry != pem_name and entry.casefold() == folded:
                if _same_file(directory, entry, pem_name, dir_fd):
                    names.extend(_role_names(entry, public))
    names = list(dict.fromkeys(names))
    for name in names:
        where = directory / name
        data = _role_bytes(where, dir_fd)
        if data is not None:
            check_role_slot(public, where, demo=demo, data=data)
    public_raw = _public_raw(public)
    for entry in entries:
        if not entry.lower().endswith(".role.json") or entry in names:
            continue
        where = directory / entry
        try:
            data = _role_bytes(where, dir_fd)
            recorded = None if data is None else _read_role_record(where, data)
        except ValueError:
            continue
        if recorded is not None and recorded[0] == public_raw:
            _check_role_record(where, public_raw, demo=demo, data=data)


def _list_records(
    directory: Path, dir_fd: int | None, *, search_only: bool = False
) -> list[str]:
    """The names in ``directory`` (the open directory ``dir_fd``, where
    given); none where it is not there or may be searched but not listed
    (``dir_fd`` opened ``search_only``, or by path a directory that denies
    listing, read by path because it could not be opened), whose records
    are then read by name. Any other failure raises ``ValueError``: a
    listing that fails never hides a record, and a descriptor opened for
    listing that is then denied (``EACCES``) is such a failure."""
    if dir_fd is not None and search_only:
        return []  # opened search-only: nothing to list
    try:
        return os.listdir(directory if dir_fd is None else dir_fd)
    except OSError as exc:
        # Matched by errno: EPERM (a PermissionError too) and ENOTDIR are
        # failures, never an empty directory; so is any denial on a
        # descriptor that was opened to be listed.
        if dir_fd is None and exc.errno in (errno.ENOENT, errno.EACCES):
            return []
        raise ValueError(f"{directory} cannot be listed ({exc})") from exc


def _same_file(directory: Path, one: str, other: str, dir_fd: int | None) -> bool:
    """Whether the names ``one`` and ``other`` in ``directory`` (or the open
    directory ``dir_fd``) are one file."""
    try:
        if dir_fd is None:
            return os.path.samefile(directory / one, directory / other)
        return os.path.samestat(
            os.stat(one, dir_fd=dir_fd), os.stat(other, dir_fd=dir_fd)
        )
    except OSError:
        return False


def role_record_name(pem_name: str, key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    """The role record bound for ``key`` in the key file ``pem_name``:
    ``ed25519.pem`` keeps ``ed25519.role.json``; any other key file has one
    named by its public key, so every spelling of one file (another case, a
    hard link, another name) binds one record, two keys side by side never
    share one, and the name always fits."""
    return _ROLE_NAME if pem_name == _KEY_NAME else _key_record_name(key)


def _key_record_name(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    digest = hashlib.sha256(_public_raw(key)).hexdigest()
    return f"key-{digest[:32]}.role.json"


def _role_bytes(path: Path, dir_fd: int | None = None) -> bytes | None:
    """The role record at ``path`` (read by name through the open directory
    ``dir_fd``, where given); ``None`` only when nothing is there. One that
    cannot be read raises ``ValueError``."""
    try:
        if dir_fd is None:
            return _read_record_bytes(path)
        return _read_regular_bytes(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"key role record {path} cannot be read ({exc})") from exc


def _publish_role_record(
    path: Path,
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    dir_fd: int | None = None,
    created: list[tuple[Path, int | None]] | None = None,
) -> bool:
    """Publish ``key``'s public half and role at ``path`` by exclusive
    create, never replacing it; with ``dir_fd``, by name in that open
    directory, however ``path`` is renamed meanwhile. A record already there
    must name this key with this role, and then nothing is written; one that
    names another, or cannot be read, is refused and left in place. True
    only when this call created the record, which is added to ``created``
    the moment it exists, so an error after that still removes it."""
    public_raw = _public_raw(key)
    current = _role_bytes(path, dir_fd)
    if current is not None:
        _check_role_record(path, public_raw, demo=demo, data=current)
        return False
    record = {"public_key_hex": public_raw.hex(), "demo": bool(demo)}
    data = (json.dumps(record, sort_keys=True) + "\n").encode("ascii")
    on_link = None if created is None else lambda: created.append((path, dir_fd))
    if dir_fd is not None and _LINK_AT:
        made = _publish_exclusive_at(
            path.name, data, mode=0o644, dir_fd=dir_fd, on_link=on_link
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        made = _publish_exclusive(path, data, mode=0o644, on_link=on_link)
    if not made:  # another caller published first
        _check_role_record(path, public_raw, demo=demo, data=_role_bytes(path, dir_fd))
    return made


#: Whether a file can be created, linked and removed by name in an open
#: directory, so a record is published where the key was read.
_LINK_AT = _DIR_FDS and all(
    fn in os.supports_dir_fd for fn in (os.link, os.unlink, os.open)
)


def _publish_exclusive_at(
    name: str,
    data: bytes,
    *,
    mode: int,
    dir_fd: int,
    on_link: Callable[[], None] | None = None,
) -> bool:
    """:func:`_publish_exclusive` by ``name`` in the open directory
    ``dir_fd``: renamed into place without replacing anything, by name in
    the same directory, or hard-linked there where it cannot be."""
    tmp = f"{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        _write_new_at(tmp, data, mode=mode, dir_fd=dir_fd)
        try:
            _rename_noreplace_at(tmp, name, dir_fd)
        except FileExistsError:
            return False
        except OSError as exc:  # no such rename here: hard-link, never replacing
            if exc.errno not in _NO_EXCLUSIVE_RENAME:
                raise
            try:
                os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except FileExistsError:
                return False
        if on_link is not None:
            on_link()
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)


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


def _public_raw(key: Ed25519PrivateKey | Ed25519PublicKey) -> bytes:
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return public.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


def _read_role_record(path: Path, data: bytes | None = None) -> tuple[bytes, bool]:
    """The raw public key and role the record at ``path`` (or ``data``,
    already read from it) names, so one key is one key however its hex is
    spelled. ``FileNotFoundError`` when there is none; ``ValueError`` for
    one that cannot be read, repeats a key, or does not name one Ed25519
    public key and a boolean role."""
    try:
        current = _read_record(path, data)
        hex_key, demo = current["public_key_hex"], current["demo"]  # type: ignore[index]
        if not isinstance(hex_key, str) or not isinstance(demo, bool):
            raise TypeError("public_key_hex must be a string and demo a boolean")
        raw = bytes.fromhex(hex_key)
        Ed25519PublicKey.from_public_bytes(raw)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError, KeyError, TypeError) as exc:
        raise ValueError(
            f"key role record {path} is unreadable or damaged; refusing to replace it"
        ) from exc
    return raw, demo


def _check_role_record(
    path: Path, public_raw: bytes, *, demo: bool, data: bytes | None = None
) -> None:
    """Refuse the role record at ``path`` (or ``data``, already read from
    it) unless it names this key with this role. ``FileNotFoundError`` when
    there is none."""
    recorded = _read_role_record(path, data)
    if recorded[0] != public_raw:
        raise ValueError(f"key role record {path} names another key")
    if recorded[1] is not bool(demo):
        raise ValueError(
            f"{path} records a {'demo' if recorded[1] else 'non-demo'} key;"
            " a key never changes role"
        )


def bind_key_role(
    directory: Path,
    key: Ed25519PrivateKey,
    *,
    demo: bool,
    extra_key_dirs: tuple[Path, ...] = (),
    pinned: PinnedKeyDir | None = None,
    slot_fd: int | None = None,
) -> None:
    """Bind ``key``, loaded from ``directory`` by
    :func:`load_or_create_private_key`, to one role inside its own key
    directory, so workers with different data dirs sharing it cannot give
    it opposite roles. A key an issuer archive beside or above ``directory``
    already records with the other role (one used before role records
    existed), or records in a way that cannot be read, is refused rather
    than given a new role. ``directory`` is checked as written and resolved,
    so ``.`` finds the same archive above it as its absolute path, and a
    ``keys`` reached through a symlink finds the archives on both sides.
    So are the directory the key was read from (``pinned``, held open since;
    without it, where ``ed25519.pem`` resolves now), the other role's slot
    beside each spelling (``demo/keys`` under a data dir, ``keys`` beside a
    ``demo`` one, so an alias of ``worker/demo`` checks ``worker/keys``),
    and each of ``extra_key_dirs``. The records about to be written must be
    absent or already name this key with this role. All of that is checked
    before anything is written: a refused key leaves no record anywhere.

    A key read through a symlink is bound in its target's directory first,
    so every slot that links to one key shares that one first binding (an
    ``ed25519.pem`` in ``ed25519.role.json``, any other key file in its own
    :func:`role_record_name`), written through the directory still held
    open; where that directory cannot take the record, the key is refused,
    and a record this bind already created is removed. The slot's own
    record is written through ``slot_fd``, the slot held open since before
    the key was read (or from now, without it). Publication holds a lock in
    the data dir of every slot written or checked, and in the key file's
    directory, so a key copied into two slots that see each other, or
    linked from two homes, gets one role."""
    spellings = _spellings(directory)
    slot = key_dir(spellings[-1]).resolve()
    if pinned is None:
        pem = (slot / _KEY_NAME).resolve()
        pem_dir, pem_name = pem.parent, pem.name
    else:
        pem_dir, pem_name = pinned.directory, pinned.key_name
    # A ``keys`` that is itself a symlink into another data dir, or an
    # ``ed25519.pem`` linked into another data dir's ``keys``, has that data
    # dir's other slot beside it too (``alias/keys`` or ``alias/keys/
    # ed25519.pem`` linked into ``worker/demo/keys`` checks ``worker/keys``).
    others = _physical_siblings(spellings, (slot, pem_dir))
    # The key file's own record wherever it is a different record from the
    # slot's (a key read through a symlink, or an ``ed25519.pem`` aliasing
    # another file beside it), written through the directory it was read
    # from where that is still held open.
    pinned_fd = pinned.dir_fd if pinned is not None else None
    with contextlib.ExitStack() as stack:
        # A slot held open by the caller stays the slot, even where the key
        # file's directory is now at the same path: two held directories are
        # two records (``_bind_records`` compares them by device and inode).
        if slot_fd is None:
            slot_fd = pinned_fd if pem_dir == slot else _hold_dir(stack, slot)
        _bind_records(
            key,
            demo=demo,
            slot=slot,
            slot_fd=slot_fd,
            target=(pem_dir, pem_name, pinned_fd),
            checked=(key_dir(spellings[0]), *others, *extra_key_dirs),
            pinned=pinned,
        )


def _physical_siblings(
    data_dirs: Iterable[Path], key_dirs: Iterable[Path] = ()
) -> list[Path]:
    """The other role's key slot beside each of ``data_dirs``, and beside
    the data dir of each of ``key_dirs`` that is a ``keys``: ``demo/keys``
    under a data dir, and ``keys`` beside one that is a ``demo``. A name
    spelled in another case is that name wherever it is the same directory
    (a volume that folds case)."""
    homes = (*data_dirs, *(one.parent for one in key_dirs if _named(one, "keys")))
    others: list[Path] = []
    for one in dict.fromkeys(homes):
        others.append(key_dir(one / DEMO_KEY_DIR))
        if _named(one, DEMO_KEY_DIR):
            others.append(key_dir(one.parent))
    return others


def _named(directory: Path, name: str) -> bool:
    """Whether ``directory`` is its parent's ``name``: so spelled, or
    spelled in another case and the same directory."""
    if directory.name == name:
        return True
    if directory.name.casefold() != name.casefold():
        return False
    try:
        return os.path.samefile(directory, directory.parent / name)
    except OSError:
        return False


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


def _bind_records(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    slot: Path,
    slot_fd: int | None,
    target: tuple[Path, str, int | None] | None,
    checked: tuple[Path, ...],
    pinned: PinnedKeyDir | None,
    slot_record: str = _ROLE_NAME,
    target_record: str | None = None,
    target_optional: bool = False,
) -> None:
    """:func:`bind_key_role`'s check and publication: the slot's record
    ``slot_record`` (through ``slot_fd``) and, where it is another record,
    the key file's own in ``target`` (its directory, name and held
    descriptor; none for a key held in no file), named ``target_record``
    or else :func:`role_record_name`. Where ``target``'s directory takes no
    lock (read-only), its record is refused, or with ``target_optional``
    only checked, never written."""
    records: list[tuple[Path, int | None]] = [(slot / slot_record, slot_fd)]
    pem_dir, pem_name, pinned_fd = target or (None, _KEY_NAME, None)
    # The key file's directory is the slot only when both name one directory
    # by device and inode (through the descriptors held, where held): one
    # held open and since replaced by name is a directory of its own.
    same_dir = pem_dir is not None and _dir_identity(
        pem_dir, pinned_fd
    ) == _dir_identity(slot, slot_fd)
    if pem_dir is not None:
        name = target_record or role_record_name(pem_name, key)
        if not same_dir or name != slot_record:
            records.insert(0, (pem_dir / name, pinned_fd))
    public_raw = _public_raw(key)

    def unwritten(held: list[tuple[Path, int | None]]) -> list[tuple[Path, int | None]]:
        # The slot written to, held open, gets every check a checked slot
        # does (records named for the key and by earlier versions), not only
        # its own record's name: it may no longer be at ``slot``.
        if slot_fd is not None:
            _check_held_key_role(key, demo=demo, key_dir=slot, dir_fd=slot_fd)
        # Each checked slot through the descriptor its lock was taken in,
        # never by a path that may name a replacement now.
        for one, fd in held:
            if fd is None:
                check_key_role(key, demo=demo, key_dir=one)
            else:
                _check_held_key_role(key, demo=demo, key_dir=one, dir_fd=fd)
        if pinned is not None:
            pinned.check_role(key, demo=demo)
            pinned.check_siblings(key, demo=demo)
        elif pem_dir is not None:
            check_key_role(key, demo=demo, key_dir=pem_dir, pem_name=pem_name)
        missing = []
        for path, fd in records:
            data = _role_bytes(path, fd)
            if data is None:
                missing.append((path, fd))
            else:
                _check_role_record(path, public_raw, demo=demo, data=data)
        return missing

    # Every slot written or checked is locked, itself and its data dir, so
    # two binders whose slots see each other always share a lock, whatever
    # their directories are named, and a slot moved into another data dir
    # still shares its own; one not created yet holds no key. So is the key
    # file's directory wherever a record can be written there, so no binder
    # relies on a record another may still remove. The slot, its home and
    # the key file's directory are locked through the directories held
    # open, where records are written, however they are renamed. A
    # directory no binder can lock (read-only) is only ever read: a record
    # it lacks is never published there, even where the directory takes a
    # file but no lock (an ACL that denies only subdirectories).
    created: list[tuple[Path, int | None]] = []
    publish = functools.partial(
        _publish_role_record, key=key, demo=demo, created=created
    )
    slot.parent.mkdir(parents=True, exist_ok=True)  # the home written to
    with contextlib.ExitStack() as stack:
        lock_dirs = [(slot.parent, _hold_parent(stack, slot_fd))]
        if slot_fd is not None or slot.is_dir():
            lock_dirs.append((slot, slot_fd))
        held: list[tuple[Path, int | None]] = []
        for one in dict.fromkeys(checked):
            # Held open before the locks are taken and closed only after
            # they are released (the stack unwinds in reverse), so a checked
            # slot renamed meanwhile is locked, checked and unlocked in
            # itself.
            fd = None
            if one.is_dir():
                fd = _hold_dir(stack, one)
                lock_dirs += [(one, fd), (one.parent, _hold_parent(stack, fd))]
            held.append((one, fd))
        if pem_dir is not None and not same_dir:
            # Locked wherever its lock can be made, never judged by an access
            # probe; one that cannot (read-only) is only read.
            lock_dirs.append((pem_dir, pinned_fd))
        locked = stack.enter_context(_role_locks(lock_dirs))
        # Read under the locks, so no binder relies on a record another
        # binder has published but may still remove.
        writable: list[tuple[Path, int | None]] = []
        for path, fd in unwritten(held):  # all refused before any is written
            if _dir_identity(path.parent, fd) in locked:
                writable.append((path, fd))
                continue
            denied = LockDirReadOnly(
                errno.EACCES, "no role lock can be held here", str(path.parent)
            )
            if (path, fd) == records[-1]:  # the slot's own record
                raise denied
            if target_optional:
                continue  # a read-only key file directory: checked only
            raise ValueError(
                f"{pem_dir} cannot record the role of the key it holds ({denied})"
            ) from denied
        try:
            for path, fd in writable:
                if (path, fd) == records[-1]:  # the slot's own record
                    publish(path, dir_fd=fd)
                    continue
                try:
                    publish(path, dir_fd=fd)
                except OSError as exc:
                    raise ValueError(
                        f"{pem_dir} cannot record the role of the key it holds ({exc})"
                    ) from exc
        except BaseException:
            # All or nothing: a record this bind created is removed when a
            # later one cannot be written.
            for path, fd in reversed(created):
                _unpublish(path, fd)
            raise


def bind_machine_role(
    public: Ed25519PublicKey,
    *,
    home: Path,
    pinned: PinnedKeyDir | None = None,
    checked: tuple[Path, ...] = (),
) -> None:
    """Bind ``public``, a Seal key configured outside ``home`` (a key file,
    keychain item or token), to the machine role before it signs: a record
    named for the key itself (``key-<fingerprint>.role.json``, never
    another key's) in ``home``'s key slot, and beside the key file in
    ``pinned`` (held open since the key was read) wherever that directory
    can take one, checked
    and published under the role locks a demo bind takes, with ``checked``
    and ``pinned``'s other slot checked under them too. A demo slot given
    the same key later is then refused. A directory that is read-only is
    only checked: the bind succeeds wherever nothing records the key as a
    demo key once the Seal home's record is there; a Seal home that lacks
    it and cannot take it (read-only) refuses the key (``PermissionError``),
    and a record already written beside the key file is removed, so a key
    is never returned with its machine role recorded nowhere."""
    slot = key_dir(_logical_path(Path(home)).resolve())
    try:
        slot.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if exc.errno not in _READ_ONLY:
            raise
    target = None
    if pinned is not None:
        target = (pinned.directory, pinned.key_name, pinned.dir_fd)
    with contextlib.ExitStack() as stack:
        if not slot.is_dir():  # a read-only home with no key slot at all
            for one in dict.fromkeys(checked):
                check_key_role(public, demo=False, key_dir=one)
            raise PermissionError(
                errno.EACCES,
                "the Seal home cannot record the key's machine role",
                str(slot),
            )
        _bind_records(
            public,
            demo=False,
            slot=slot,
            slot_fd=_hold_dir(stack, slot),
            target=target,
            checked=(slot, *checked),
            pinned=pinned,
            slot_record=_key_record_name(public),
            target_record=_key_record_name(public),
            target_optional=True,
        )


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


@contextlib.contextmanager
def _role_locks(
    homes: Iterable[tuple[Path, int | None]],
) -> Iterator[frozenset[tuple[object, ...]]]:
    """Hold each directory's role lock once, in one order, so binders never
    deadlock: two spellings of one directory (another case, a symlink) are
    one directory, by its device and inode, locked through its open
    descriptor wherever one is given for it (:func:`_held_role_lock`). A
    directory where the lock cannot be created (:class:`LockDirReadOnly`)
    is not locked, and only read: given the identities
    (:func:`_dir_identity`) of the directories locked, a caller writes in
    no other. Any other failure, a lock already there that cannot be
    inspected included, stops the bind."""
    unique: dict[tuple[object, ...], tuple[Path, int | None]] = {}
    for home, fd in homes:
        home = home.resolve()
        identity = _dir_identity(home, fd)
        if fd is not None or identity not in unique:
            unique[identity] = (home, fd)
    locked: set[tuple[object, ...]] = set()
    with contextlib.ExitStack() as stack:
        for identity, (home, fd) in sorted(
            unique.items(), key=lambda item: str(item[0])
        ):
            with contextlib.suppress(LockDirReadOnly):
                stack.enter_context(_held_role_lock(home, fd))
                locked.add(identity)
        yield frozenset(locked)


@contextlib.contextmanager
def _held_role_lock(home: Path, dir_fd: int | None) -> Iterator[None]:
    """Hold the role lock in ``home``; with ``dir_fd``, made, checked and
    removed by name in that open directory, so it stays in that directory
    and is released there however it is renamed, before, while or after it
    is held."""
    where = home if dir_fd is None else _held_path(dir_fd, home)  # for messages
    with _owned_dir_lock(where / _ROLE_LOCK_NAME, dir_fd=dir_fd):
        yield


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


def _check_held_key_role(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    key_dir: Path,
    dir_fd: int,
) -> None:
    """:func:`check_key_role` for ``key_dir`` held open as ``dir_fd``: its
    role records, and the issuer archives in it, its parent and its
    grandparent, read through that descriptor and the ancestors opened from
    it, so the directory checked is the one held, however it is renamed;
    the archives beside each other spelling of ``key_dir`` by path too."""
    with PinnedKeyDir(key_dir, dir_fd=dir_fd) as pinned:
        pinned.check_role(key, demo=demo)
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    fingerprint = fingerprint_of(public)
    dirs = (p for d in _spellings(key_dir) for p in (d, d.parent, d.parent.parent))
    for data_dir in dict.fromkeys(dirs):
        _refuse_other_role(
            data_dir, fingerprint, _archived_role(data_dir, fingerprint), demo
        )


def check_key_role(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    key_dir: Path,
    archives: tuple[Path, ...] = (),
    pem_name: str = _KEY_NAME,
) -> None:
    """Refuse ``key`` for this role, writing nothing, when the role record
    in ``key_dir`` (or the key file ``pem_name``'s own) or an issuer archive in ``key_dir``, its parent, its
    grandparent (the data dir's parent, where a demo key's worker archives
    it), or any of ``archives`` records it with the other role, or cannot be
    read. Only a record that is not there at all is no record. A role record
    in ``key_dir`` that reads cleanly and names another key is that slot's
    key, not this one. Each directory is checked as written and resolved,
    with the same ancestors on both sides of a symlink."""
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    _check_role_records(public, Path(key_dir).resolve(), pem_name, demo=demo)
    fingerprint = fingerprint_of(public)
    dirs = (
        *(p for d in _spellings(key_dir) for p in (d, d.parent, d.parent.parent)),
        *(s for a in archives for s in _spellings(a)),
    )
    for data_dir in dict.fromkeys(dirs):
        _refuse_other_role(
            data_dir, fingerprint, _archived_role(data_dir, fingerprint), demo
        )


def _refuse_other_role(
    data_dir: Path, fingerprint: str, recorded: bool | None, demo: bool
) -> None:
    if recorded is not None and recorded is not bool(demo):
        raise ValueError(
            f"{_issuer_path(data_dir, fingerprint)} records this key as a "
            f"{'demo' if recorded else 'non-demo'} key; a key never"
            " changes role"
        )


def check_role_slot(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    path: Path,
    *,
    demo: bool,
    data: bytes | None = None,
) -> None:
    """Refuse ``key`` for this role when the role record at ``path`` (or
    ``data``, already read from it) records it with the other role, or
    cannot be read. No record, or a valid one naming another key, passes."""
    public_raw = _public_raw(key)
    try:
        _check_role_record(path, public_raw, demo=demo, data=data)
    except FileNotFoundError:
        pass
    except ValueError:
        if not _names_another_key(path, public_raw, data):
            raise


def _names_another_key(path: Path, public_raw: bytes, data: bytes | None) -> bool:
    """Whether the role record at ``path`` (or ``data``) is a whole, valid
    record that names a key other than this one. Any record that cannot be
    read or is damaged may be about this key, so it is not."""
    try:
        return _read_role_record(path, data)[0] != public_raw
    except (OSError, ValueError):
        return False


def remember_issuer(data_dir: Path, key: Ed25519PrivateKey, *, demo: bool) -> None:
    """Record ``key``'s public half and its role, written atomically
    together, so neither is ever read without the other. A key archived
    with the other role is refused: its role never changes."""
    path = _issuer_path(data_dir, fingerprint_of(key.public_key()))
    _publish_role_record(path, key, demo=demo)


def archived_issuer(
    data_dir: Path, fingerprint: str
) -> tuple[Ed25519PublicKey, bool] | None:
    """The public key and recorded role of an issuer ``data_dir`` archived;
    ``None`` for a key it never recorded, or one archived without a role (a
    bare ``.pub``), or unreadably, whose receipts are ambiguous."""
    try:
        return _read_issuer(data_dir, fingerprint)
    except (FileNotFoundError, ValueError):
        return None


def _archived_role(data_dir: Path, fingerprint: str) -> bool | None:
    """The role ``data_dir`` archived for ``fingerprint``; ``None`` only when
    there is no such record. One that cannot be read, or is damaged, raises
    ``ValueError``: binding a role never treats it as absent."""
    try:
        return _read_issuer(data_dir, fingerprint)[1]
    except FileNotFoundError:
        return None


def _read_issuer(
    data_dir: Path, fingerprint: str, data: bytes | None = None
) -> tuple[Ed25519PublicKey, bool]:
    """``FileNotFoundError`` when ``data_dir`` archived no such issuer;
    ``ValueError`` for any record there (or ``data``, already read from it)
    that cannot be read or is damaged."""
    path = _issuer_path(data_dir, fingerprint)
    try:
        record = _read_record(path, data)
        demo = record["demo"]  # type: ignore[index]
        public_key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(record["public_key_hex"])  # type: ignore[index]
        )
    except FileNotFoundError:
        # Windows reports an ``issuers`` that is a file this way too.
        if path.parent.exists() and not path.parent.is_dir():
            raise ValueError(f"{path.parent} is not a directory") from None
        raise
    except (OSError, ValueError, RecursionError, KeyError, TypeError) as exc:
        raise ValueError(f"issuer record {path} is unreadable or damaged") from exc
    # A record named for this issuer that holds another key is no issuer.
    if not isinstance(demo, bool) or fingerprint_of(public_key) != fingerprint:
        raise ValueError(f"issuer record {path} is damaged")
    return public_key, demo


def load_or_create_token(data_dir: Path, explicit: str | None = None) -> str:
    """Return the local bearer token, generating it on first start."""

    if explicit:
        token = explicit.strip()
        if not token:
            raise ValueError("explicit Execute token must not be empty")
        return token
    path = data_dir / "token"
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"execute-ref token file is empty: {path}")
        return token
    token = os.urandom(24).hex()
    data_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, (token + "\n").encode("utf-8"), mode=0o600)
    return token


def _atomic_write(path: Path, data: bytes, *, mode: int) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        _write_new(tmp, data, mode=mode | stat.S_IRUSR | stat.S_IWUSR)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    os.chmod(path, mode)
