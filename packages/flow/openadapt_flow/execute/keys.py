"""Local Ed25519 key for self-signed Execute receipts.

The key lives under the operator's data directory. Nothing here talks to
OpenAdapt Cloud or to ``openadapt.ai``.
"""

from __future__ import annotations

import contextlib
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


#: A publish lock directory that recorded no PID and is older than this was
#: left by a caller that crashed between creating it and recording its PID.
_STALE_PUBLISH_LOCK_S = 30.0
_LOCK_PID = "pid"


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


def _make_owned_dir(path: Path) -> None:
    """``mkdir`` ``path`` (FileExistsError when held) and record our PID."""
    os.mkdir(path)
    tmp = path / f"{_LOCK_PID}.tmp"
    try:
        tmp.write_text(str(os.getpid()), encoding="ascii")
        os.replace(tmp, path / _LOCK_PID)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def _remove_owned_dir(path: Path) -> None:
    """Release ``path``; a lock somebody already cleaned up is released."""
    with contextlib.suppress(FileNotFoundError):
        (path / _LOCK_PID).unlink()
    with contextlib.suppress(FileNotFoundError):
        os.rmdir(path)


def _owner_exited(path: Path) -> bool:
    """True only on evidence the holder of ``path`` is gone: its recorded PID
    is dead, or it recorded none within the grace window. Age alone never
    evicts a holder whose PID is alive."""
    try:
        pid = int((path / _LOCK_PID).read_text(encoding="ascii"))
    except FileNotFoundError:
        pid = None
    except (OSError, ValueError):
        return False
    if pid is not None:
        return not _pid_alive(pid)
    try:
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return False  # released meanwhile
    return age > _STALE_PUBLISH_LOCK_S


def _break_stale_lock(lock_dir: Path) -> None:
    """Remove ``lock_dir`` if its owner exited, under a break lock so two
    waiters never both clear it (the second would clear a new live lock)."""
    guard = lock_dir.with_name(f"{lock_dir.name}.break")
    try:
        _make_owned_dir(guard)
    except FileExistsError:
        if _owner_exited(guard):
            shutil.rmtree(guard, ignore_errors=True)
        return
    try:
        if _owner_exited(lock_dir):
            # Rename first: only this exact stale directory is deleted.
            tomb = lock_dir.with_name(
                f"{lock_dir.name}.{os.getpid()}.{threading.get_ident()}.stale"
            )
            try:
                os.rename(lock_dir, tomb)
            except FileNotFoundError:
                return
            shutil.rmtree(tomb, ignore_errors=True)
    finally:
        _remove_owned_dir(guard)


@contextlib.contextmanager
def _publish_dir_lock(path: Path) -> Iterator[None]:
    """Hold ``<path>.publish.lock``: ``mkdir`` is atomic on every filesystem."""
    lock_dir = path.with_name(f"{path.name}.publish.lock")
    while True:
        try:
            _make_owned_dir(lock_dir)
            break
        except FileExistsError:
            _break_stale_lock(lock_dir)
            time.sleep(0.01)
    try:
        yield
    finally:
        _remove_owned_dir(lock_dir)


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
