"""Local Ed25519 key for self-signed Execute receipts.

The key lives under the operator's data directory. Nothing here talks to
OpenAdapt Cloud or to ``openadapt.ai``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path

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
#: Held while a key is generated, so callers racing on first use get one key.
_LOCK_NAME = ".ed25519.lock"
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


def load_or_create_private_key(data_dir: Path) -> Ed25519PrivateKey:
    """Return the local signing key, generating it on first start.

    First use is serialized per key directory, across threads and processes:
    every caller racing on an empty directory gets the one key on disk.
    """

    directory = key_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _KEY_NAME
    if path.is_file():
        return _with_public_half(directory, _load(path))
    with _first_use_lock(directory):
        if path.is_file():  # another caller generated it while this one waited
            return _with_public_half(directory, _load(path))
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # The private key first, published by exclusive create, so one key
        # wins even where no cross-process lock exists; a loser adopts the
        # winner's key. Only then the public half, always derived from the
        # key on disk, so a caller stopped mid-race never leaves its own.
        if not _publish_exclusive(path, pem, mode=0o600):
            key = _load(path)
        return _with_public_half(directory, key)


def _with_public_half(directory: Path, key: Ed25519PrivateKey) -> Ed25519PrivateKey:
    """Write ``ed25519.pub`` from ``key`` when it is missing or another key's."""
    pub = directory / _PUB_NAME
    line = _pub_line(key)
    try:
        current = pub.read_bytes()
    except OSError:
        current = None
    if current != line:
        _atomic_write(pub, line, mode=0o644)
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


def _publish_exclusive(path: Path, data: bytes, *, mode: int) -> bool:
    """Create ``path`` holding ``data`` only if it does not exist yet.

    The bytes are written to a temporary file first and hard-linked into
    place, so a reader never sees a partial key. Where hard links are
    unsupported, a lock directory serializes the publishers and the full
    temporary file is renamed into place: ``path`` never exists empty.
    False when another caller already published ``path``.
    """

    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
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
                os.replace(tmp, path)
        os.chmod(path, mode)
        return True
    finally:
        tmp.unlink(missing_ok=True)


#: An empty publish lock directory older than this was left by an older
#: version that crashed between creating it and recording its owner.
_STALE_PUBLISH_LOCK_S = 30.0
_OWNER_PREFIX = "owner."
#: Before owner files, a lock recorded its holder's PID in this file.
_LEGACY_PID = "pid"


def _pid_alive(pid: int) -> bool:
    """Whether process ``pid`` still runs; unknown counts as alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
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


def _acquire_owned_dir(lock_dir: Path) -> str | None:
    """Publish ``lock_dir`` already holding our ``owner.<pid>.<nonce>`` file;
    the owner token on success, ``None`` while somebody else holds it.

    The directory is filled before it is renamed into place, and a rename
    onto a non-empty directory fails, so ``lock_dir`` never exists without
    its owner and a held lock is never replaced.

    What is at ``lock_dir`` after a failed rename is judged by one
    ``lstat``, which never follows a symlink: a real directory is a holder,
    nothing there is a holder that just released, and anything else (a
    file, or a symlink even to a directory) no holder will ever release."""
    token = f"{_OWNER_PREFIX}{os.getpid()}.{os.urandom(8).hex()}"
    staging = lock_dir.with_name(f"{lock_dir.name}.tmp.{token}")
    os.mkdir(staging, 0o700)
    try:
        (staging / token).touch(exist_ok=False)
        for attempt in range(2):
            try:
                os.rename(staging, lock_dir)
            except OSError as exc:
                try:
                    found = os.lstat(lock_dir)
                except FileNotFoundError:
                    if isinstance(exc, FileExistsError) or exc.errno in (
                        errno.EEXIST,
                        errno.ENOTEMPTY,
                    ):
                        return None  # the holder released it meanwhile
                    if attempt == 0:
                        continue  # Windows: denied, then released; try again
                    raise exc  # nobody holds it: retrying would never succeed
                if stat.S_ISDIR(found.st_mode):
                    return None  # held (Windows denies renaming onto it)
                raise  # a non-directory no holder will ever release
            return token
        raise AssertionError("unreachable")  # pragma: no cover
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _release_owned_dir(lock_dir: Path, token: str) -> None:
    """Remove our owner file, then the directory only while it is empty, so a
    lock somebody else now holds is never removed."""
    with contextlib.suppress(FileNotFoundError):
        (lock_dir / token).unlink()
    with contextlib.suppress(OSError):
        os.rmdir(lock_dir)


def _break_stale_lock(lock_dir: Path) -> None:
    """Clear ``lock_dir`` only on evidence its owner is gone. Each step names
    the exact dead owner file and removes only an empty directory, so a
    waiter that resumes late can never clear a fresh holder's lock."""
    try:
        entries = os.listdir(lock_dir)
    except (FileNotFoundError, NotADirectoryError):
        return
    if not entries:
        try:
            age = time.time() - lock_dir.stat().st_mtime
        except FileNotFoundError:
            return
        if age > _STALE_PUBLISH_LOCK_S:
            with contextlib.suppress(OSError):
                os.rmdir(lock_dir)  # fails if a holder filled it meanwhile
        return
    if _LEGACY_PID in entries or entries == [f"{_LEGACY_PID}.tmp"]:
        _break_legacy_lock(lock_dir)
        return
    for name in entries:
        if not name.startswith(_OWNER_PREFIX):
            continue
        try:
            pid = int(name[len(_OWNER_PREFIX) :].split(".", 1)[0])
        except ValueError:
            continue
        if _pid_alive(pid):
            continue  # age alone never evicts a live holder
        _release_owned_dir(lock_dir, name)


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
        except OSError:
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
    for name in (_LEGACY_PID, f"{_LEGACY_PID}.tmp"):
        with contextlib.suppress(FileNotFoundError):
            (lock_dir / name).unlink()
    with contextlib.suppress(OSError):
        os.rmdir(lock_dir)  # fails if a holder filled it meanwhile


@contextlib.contextmanager
def _publish_dir_lock(path: Path) -> Iterator[None]:
    """Hold ``<path>.publish.lock``, published already owned (see above)."""
    lock_dir = path.with_name(f"{path.name}.publish.lock")
    while True:
        token = _acquire_owned_dir(lock_dir)
        if token is not None:
            break
        _break_stale_lock(lock_dir)
        time.sleep(0.01)
    try:
        yield
    finally:
        _release_owned_dir(lock_dir, token)


def _load(path: Path) -> Ed25519PrivateKey:
    loaded = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise ValueError(f"execute-ref key is not Ed25519: {path}")
    return loaded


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
