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
from typing import TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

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
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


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
            # removed before it lets go of the lock: read it again then.
            if not isinstance(exc.__cause__, HardLinkedKey):
                raise
    with _first_use_lock(directory):
        if os.path.lexists(path):  # another caller generated it meanwhile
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
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _publish_exclusive(
    path: Path, data: bytes, *, mode: int, on_link: Callable[[], None] | None = None
) -> bool:
    """Create ``path`` holding ``data`` only if it does not exist yet.

    The bytes are written to a temporary file first and hard-linked into
    place, so a reader never sees a partial key. Where hard links are
    unsupported, a lock directory serializes the publishers and the full
    temporary file is renamed into place: ``path`` never exists empty.
    False when another caller already published ``path``. ``on_link`` runs
    the moment ``path`` is published, before anything that may still fail
    (releasing the lock included). The temporary file's own link is removed
    at once, so a private key is never seen with a second link for longer
    than that.
    """

    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    linked = on_link if on_link is not None else (lambda: None)
    try:
        _write_new(tmp, data, mode=mode | stat.S_IRUSR | stat.S_IWUSR)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError:  # no hard links here: rename under a lock directory
            with _publish_dir_lock(path):
                if path.exists():
                    return False
                try:  # never replacing, even if the lock was deleted
                    _rename_noreplace(tmp, path)
                except FileExistsError:
                    return False
                linked()
        else:
            linked()
            tmp.unlink(missing_ok=True)
        os.chmod(path, mode)
        return True
    finally:
        tmp.unlink(missing_ok=True)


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


def _make_placeholder(path: Path) -> None:
    """``mkdir`` ``path`` (``FileExistsError`` when anything is there), with
    one file in it, then make it read-only so that file stays."""
    os.mkdir(path, 0o700)
    (path / _PLACEHOLDER_SENTINEL).touch(exist_ok=False)
    os.chmod(path, 0o500)


def _remove_placeholder(path: Path) -> None:
    """Remove a placeholder directory; never a file an older publisher wrote."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return
        os.chmod(path, 0o700)
        with contextlib.suppress(FileNotFoundError):
            (path / _PLACEHOLDER_SENTINEL).unlink()
        os.rmdir(path)
    except OSError:
        pass


def _is_legacy_file(path: Path) -> bool:
    """Whether an older publisher's ``pid`` or ``pid.tmp`` file is at ``path``."""
    try:
        return not stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _acquire_owned_dir(lock_dir: Path) -> str | None:
    """Take ``lock_dir`` by creating it, then record our
    ``owner.<pid>.<nonce>`` file and the placeholders in it; the owner token
    on success, ``None`` while somebody else holds it.

    ``mkdir`` never replaces anything, an empty directory an older version
    just created included, and on contention it raises ``FileExistsError``
    on every platform, so only a real failure (a denied permission) is
    raised. What is at ``lock_dir`` then is judged by one ``lstat``, which
    never follows a symlink: a real directory is a holder, nothing there is
    a holder that just released, and anything else (a file, or a symlink
    even to a directory) no holder will ever release.

    A holder stopped between ``mkdir`` and its owner file for longer than
    the stale window may be evicted: its owner file then has nowhere to go,
    or lands beside the next holder's files, and it backs off. An older
    publisher's ``pid.tmp`` or ``pid`` already there is a holder too: the
    placeholder cannot be made, and this one backs off."""
    token = f"{_OWNER_PREFIX}{os.getpid()}.{os.urandom(8).hex()}"
    try:
        os.mkdir(lock_dir, 0o700)
    except FileExistsError:
        try:
            found = os.lstat(lock_dir)
        except FileNotFoundError:
            return None  # the holder released it meanwhile
        if stat.S_ISDIR(found.st_mode):
            return None  # held
        raise  # a non-directory no holder will ever release
    try:
        (lock_dir / token).touch(exist_ok=False)
    except (FileNotFoundError, PermissionError):
        # Evicted before recording an owner: there is no lock, or the next
        # holder's, already read-only. Never held.
        return None
    try:
        for name in _PLACEHOLDERS:
            _make_placeholder(lock_dir / name)
        alone = sorted(os.listdir(lock_dir)) == sorted((token, *_PLACEHOLDERS))
    except OSError:
        alone = False
    if not alone:  # recorded inside another holder's lock: back off
        with contextlib.suppress(FileNotFoundError, PermissionError):
            (lock_dir / token).unlink()
        _clear_unowned(lock_dir)
        return None
    os.chmod(lock_dir, 0o500)
    return token


def _release_owned_dir(lock_dir: Path, token: str) -> None:
    """Remove our owner file, then the placeholders and the directory only
    while no owner file is left, so a lock somebody else now holds is never
    removed."""
    with contextlib.suppress(OSError):
        os.chmod(lock_dir, 0o700)
    with contextlib.suppress(FileNotFoundError):
        (lock_dir / token).unlink()
    _clear_unowned(lock_dir)


def _clear_unowned(lock_dir: Path) -> None:
    """Remove ``lock_dir``'s placeholders and then ``lock_dir`` itself, only
    while it holds no owner file; an older publisher's files stay."""
    try:
        entries = os.listdir(lock_dir)
    except OSError:
        return
    if any(name.startswith(_OWNER_PREFIX) for name in entries):
        return
    with contextlib.suppress(OSError):
        os.chmod(lock_dir, 0o700)
    for name in _PLACEHOLDERS:
        if name in entries:
            _remove_placeholder(lock_dir / name)
    with contextlib.suppress(OSError):
        os.rmdir(lock_dir)  # fails if a holder filled it meanwhile


def _break_stale_lock(lock_dir: Path) -> None:
    """Clear ``lock_dir`` only on evidence its owner is gone. Each step names
    the exact dead owner file and removes only a directory no owner holds,
    so a waiter that resumes late can never clear a fresh holder's lock. A
    lock with no owner file still there past the stale window was left by a
    publisher that stopped between creating it and recording its owner."""
    try:
        entries = os.listdir(lock_dir)
    except (FileNotFoundError, NotADirectoryError):
        return
    owners = [name for name in entries if name.startswith(_OWNER_PREFIX)]
    if not owners:
        if any(
            name in entries and _is_legacy_file(lock_dir / name)
            for name in _PLACEHOLDERS
        ):
            _break_legacy_lock(lock_dir)
            return
        try:
            age = time.time() - lock_dir.stat().st_mtime
        except FileNotFoundError:
            return
        if age > _STALE_PUBLISH_LOCK_S:
            _clear_unowned(lock_dir)
        return
    for name in owners:
        try:
            pid = int(name[len(_OWNER_PREFIX) :].split(".", 1)[0])
        except ValueError:
            continue
        if _pid_alive(pid):
            continue  # age alone never evicts a live holder
        if not (lock_dir / name).exists():
            continue  # cleared by another waiter meanwhile
        with contextlib.suppress(OSError):
            os.chmod(lock_dir, 0o700)  # a dead holder left it read-only
        try:
            (lock_dir / name).unlink()
        except FileNotFoundError:
            continue  # cleared by another waiter meanwhile
        _clear_unowned(lock_dir)


def _break_legacy_lock(lock_dir: Path) -> None:
    """Clear a lock an older version left holding ``pid``, once that PID is
    dead, or unreadable (or never published past ``pid.tmp``) past the stale
    window."""
    try:
        pid: int | None = int((lock_dir / _LEGACY_PID).read_text(encoding="ascii"))
    except FileNotFoundError:
        try:
            pending = (lock_dir / f"{_LEGACY_PID}.tmp").read_text(encoding="ascii")
        except FileNotFoundError:
            return  # released meanwhile
        except (OSError, ValueError):  # unreadable, non-ASCII bytes included
            pending = ""
        # Not yet renamed to ``pid``: a live holder may be publishing it now.
        with contextlib.suppress(ValueError):
            if _pid_alive(int(pending)):
                return
        pid = None  # dead or unreadable: judged by age alone
    except (OSError, ValueError):
        pid = None
    if pid is not None and _pid_alive(pid):
        return
    if pid is None:
        try:
            age = time.time() - lock_dir.stat().st_mtime
        except FileNotFoundError:
            return
        if age <= _STALE_PUBLISH_LOCK_S:
            return
    for name in _PLACEHOLDERS:
        if _is_legacy_file(lock_dir / name):
            with contextlib.suppress(FileNotFoundError):
                (lock_dir / name).unlink()
    _clear_unowned(lock_dir)


@contextlib.contextmanager
def _publish_dir_lock(path: Path) -> Iterator[None]:
    """Hold ``<path>.publish.lock``, published already owned (see above)."""
    with _owned_dir_lock(path.with_name(f"{path.name}.publish.lock")):
        yield


@contextlib.contextmanager
def _owned_dir_lock(lock_dir: Path) -> Iterator[str]:
    """Hold ``lock_dir``, published already owned, waiting for a live holder
    and clearing one that died (see above); given our owner file's name."""
    while True:
        token = _acquire_owned_dir(lock_dir)
        if token is not None:
            break
        _break_stale_lock(lock_dir)
        time.sleep(0.01)
    try:
        yield token
    finally:
        _release_owned_dir(lock_dir, token)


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
    fd = os.open(path, _READ_FLAGS, dir_fd=dir_fd)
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


def _open_dir(name: str | Path, *, dir_fd: int | None = None) -> int:
    """``name`` opened as a directory descriptor; one that may be searched
    but not listed (mode 0100) is opened search-only where the OS can."""
    flags = os.O_DIRECTORY
    try:
        return os.open(name, os.O_RDONLY | flags, dir_fd=dir_fd)
    except PermissionError:
        if not _SEARCH_FLAG:
            raise
        return os.open(name, _SEARCH_FLAG | flags, dir_fd=dir_fd)


class PinnedKeyDir:
    """A key directory, its parent and its grandparent held open, so the key
    file, its role record and the issuer archives at all three levels are
    read from the same directories, however they are renamed meanwhile.
    Where the OS has no directory descriptors, or cannot open one, each is
    read by path instead."""

    def __init__(self, directory: Path, *, dir_fd: int | None = None) -> None:
        self.directory = Path(directory)
        #: An open descriptor of ``directory`` to hold (a copy of) instead.
        self._seed = dir_fd
        parent = self.directory.parent
        self.levels = (self.directory, parent, parent.parent)
        self.fds: tuple[int, ...] | None = None
        #: The key file last read, whose own role record is checked too.
        self.key_name = _KEY_NAME

    def __enter__(self) -> PinnedKeyDir:
        if not _DIR_FDS:
            return self
        fds: list[int] = []
        try:
            if self._seed is not None:
                fds.append(os.dup(self._seed))
            else:
                fds.append(_open_dir(self.directory))
            for _ in range(2):
                fds.append(_open_dir("..", dir_fd=fds[-1]))
        except PermissionError:
            for fd in fds:  # no search-only open here: read by path
                os.close(fd)
            return self
        except BaseException:
            for fd in fds:
                os.close(fd)
            raise
        self.fds = tuple(fds)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for fd in self.fds or ():
            os.close(fd)
        self.fds = None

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
            if sys.platform != "win32" and st.st_nlink > 1:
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
            public, self.directory, self.key_name, demo=demo, dir_fd=self.fds[0]
        )
        fingerprint = fingerprint_of(public)
        for fd, data_dir in zip(self.fds, self.levels):
            data = _read_issuer_at(fd, data_dir, fingerprint)
            if data is not None:
                _refuse_other_role(
                    data_dir,
                    fingerprint,
                    _read_issuer(data_dir, fingerprint, data)[1],
                    demo,
                )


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
def _first_use_lock(directory: Path) -> Iterator[None]:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.setdefault(str(directory.resolve()), threading.Lock())
    with lock, open(directory / _LOCK_NAME, "a+b") as handle:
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
) -> None:
    """Refuse ``public`` for this role by the role records in ``directory``
    (read by name in ``dir_fd``, where given). Those :func:`_role_names`
    names for the key file ``pem_name``, and for each name the directory
    lists for that same file (another case of it), are checked as
    :func:`check_role_slot` checks them. Every other record there was named
    for some key file by an earlier version, whatever that file is called
    now: one that reads cleanly and records this key with the other role
    is refused too; one that cannot be read may be any other file's, and
    is left to it. A directory that cannot be listed is read by name."""
    try:
        entries = os.listdir(directory if dir_fd is None else dir_fd)
    except OSError:
        entries = []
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
        if not entry.endswith(".role.json") or entry in names:
            continue
        where = directory / entry
        try:
            data = _role_bytes(where, dir_fd)
            recorded = None if data is None else _read_role_record(where, data)
        except ValueError:
            continue
        if recorded is not None and recorded[0] == public_raw:
            _check_role_record(where, public_raw, demo=demo, data=data)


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
    key: Ed25519PrivateKey,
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
    ``dir_fd``. Where it cannot hard-link, the record is renamed into place
    without replacing anything, by name in the same directory."""
    tmp = f"{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        _write_new_at(tmp, data, mode=mode, dir_fd=dir_fd)
        try:
            os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileExistsError:
            return False
        except OSError:  # no hard links here: rename, never replacing
            try:
                _rename_noreplace_at(tmp, name, dir_fd)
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
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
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
        if pem_dir == slot:
            slot_fd = pinned_fd
        elif slot_fd is None:
            slot_fd = _hold_dir(stack, slot)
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
    where it is written by path."""
    if not _LINK_AT:
        return None
    try:
        fd = _open_dir(directory)
    except OSError:
        return None
    stack.callback(os.close, fd)
    return fd


def _bind_records(
    key: Ed25519PrivateKey,
    *,
    demo: bool,
    slot: Path,
    slot_fd: int | None,
    target: tuple[Path, str, int | None],
    checked: tuple[Path, ...],
    pinned: PinnedKeyDir | None,
) -> None:
    """:func:`bind_key_role`'s check and publication: the slot's record
    (through ``slot_fd``) and, where it is another record, the key file's
    own in ``target`` (its directory, name and held descriptor)."""
    pem_dir, pem_name, pinned_fd = target
    records: list[tuple[Path, int | None]] = [(slot / _ROLE_NAME, slot_fd)]
    name = role_record_name(pem_name, key)
    if (pem_dir.resolve(), name) != (slot, _ROLE_NAME):
        records.insert(0, (pem_dir / name, pinned_fd))
    public_raw = _public_raw(key)

    def unwritten() -> list[tuple[Path, int | None]]:
        for one in dict.fromkeys(checked):
            check_key_role(key, demo=demo, key_dir=one)
        if pinned is not None:
            pinned.check_role(key, demo=demo)
        else:
            check_key_role(key, demo=demo, key_dir=pem_dir, pem_name=pem_name)
        missing = []
        for path, fd in records:
            data = _role_bytes(path, fd)
            if data is None:
                missing.append((path, fd))
            else:
                _check_role_record(path, public_raw, demo=demo, data=data)
        return missing

    # Every data dir whose slot is written or checked is locked, so two
    # binders whose slots see each other always share a lock, whatever
    # their directories are named; one not created yet holds no key. So is
    # the key file's directory wherever a record can be written there, so
    # no binder relies on a record another may still remove. The slot's
    # home and the key file's directory are locked through the directories
    # held open, where records are written, however they are renamed.
    created: list[tuple[Path, int | None]] = []
    publish = functools.partial(
        _publish_role_record, key=key, demo=demo, created=created
    )
    slot.parent.mkdir(parents=True, exist_ok=True)  # the home written to
    with contextlib.ExitStack() as stack:
        lock_dirs = [
            (slot.parent, _hold_parent(stack, slot_fd)),
            *((one.parent, None) for one in checked if one.is_dir()),
        ]
        if pem_dir != slot and _writable(pem_dir, pinned_fd):
            lock_dirs.append((pem_dir, pinned_fd))
        try:
            stack.enter_context(_role_locks(lock_dirs))
        except OSError:
            # A home no binder can lock (read-only) is only ever read: its
            # records are all there, or the key is refused.
            if not unwritten():
                return
            raise
        # Read under the locks, so no binder relies on a record another
        # binder has published but may still remove.
        missing = unwritten()
        try:
            for path, fd in missing:
                if path.parent == slot:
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


def _writable(directory: Path, dir_fd: int | None) -> bool:
    """Whether a file can be created in ``directory`` (the open directory
    ``dir_fd``, where given)."""
    if dir_fd is not None and os.access in os.supports_dir_fd:
        return os.access(".", os.W_OK, dir_fd=dir_fd)
    return os.access(directory, os.W_OK)


@contextlib.contextmanager
def _role_locks(homes: Iterable[tuple[Path, int | None]]) -> Iterator[None]:
    """Hold each directory's role lock once, in one order, so binders never
    deadlock: two spellings of one directory (another case, a symlink) are
    one directory, by its device and inode. A directory given with its
    open descriptor is locked there (:func:`_held_role_lock`)."""
    unique: dict[tuple[object, ...], tuple[Path, int | None]] = {}
    for home, fd in homes:
        home = home.resolve()
        unique.setdefault(_dir_identity(home, fd), (home, fd))
    with contextlib.ExitStack() as stack:
        for _, (home, fd) in sorted(unique.items(), key=lambda item: str(item[0])):
            stack.enter_context(_held_role_lock(home, fd))
        yield


#: Attempts to take a role lock inside a held directory that keeps moving.
_HELD_LOCK_TRIES = 5


@contextlib.contextmanager
def _held_role_lock(home: Path, dir_fd: int | None) -> Iterator[None]:
    """Hold the role lock in ``home``; with ``dir_fd``, in that open
    directory however it is renamed. The lock is taken where the directory
    is now, and held only once our owner token reads back through
    ``dir_fd``: the lock lives inside the directory, so it moves with it
    from then on. A directory that keeps moving is refused."""
    for _ in range(_HELD_LOCK_TRIES):
        where = home if dir_fd is None else _held_path(dir_fd, home)
        with _owned_dir_lock(where / _ROLE_LOCK_NAME) as token:
            if dir_fd is None or _lexists_at(f"{_ROLE_LOCK_NAME}/{token}", dir_fd):
                yield
                return
    raise ValueError(f"{home} kept moving while a key role was bound in it")


def _dir_identity(directory: Path, fd: int | None = None) -> tuple[object, ...]:
    """The directory ``directory`` (the open directory ``fd``, where given)
    names, by device and inode; by its resolved, case-folded path where it
    cannot be read or has no inode."""
    try:
        st = os.stat(directory) if fd is None else os.fstat(fd)
    except OSError:
        st = None
    if st is None or not st.st_ino:  # some file systems report no inode
        return ("path", os.path.normcase(str(Path(directory).resolve())))
    return ("inode", st.st_dev, st.st_ino)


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
