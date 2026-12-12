"""The publish lock beside a key file, and publishing a file once under it.

Part of :mod:`openadapt_flow.execute.keys`, which re-exports every name here."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from openadapt_flow.binary_open import open_binary
from openadapt_flow.execute import _key_files
from openadapt_flow.execute._key_files import (
    _NO_EXCLUSIVE_RENAME,
    _READ_ONLY,
    _T,
    _rename_noreplace_at,
    _write_new_at,
)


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
        _key_files._write_new(tmp, data, mode=mode | stat.S_IRUSR | stat.S_IWUSR)
        with _publish_dir_lock(path):
            if path.exists():
                return False
            try:  # never replacing, even if the lock was deleted
                _key_files._rename_noreplace(tmp, path)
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
        held = _key_files._hold_dir(stack, real.parent)
        if held is None and _key_files._LINK_AT:
            return  # never by path where it could be held: the key stays refused
        stack.enter_context(_key_files._first_use_lock(real.parent, dir_fd=held))
        _clear_dead_staging(real.parent, real.name, dir_fd=held)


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
            lambda p, fd: _key_files._read_regular_bytes(p, dir_fd=fd), name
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
            _key_files._rename_noreplace(stage.path, lock.path)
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
