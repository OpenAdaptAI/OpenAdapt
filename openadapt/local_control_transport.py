"""Cross-platform local IPC transport for OpenAdapt workstation control.

Provides a unified, zero-TCP local transport abstraction supporting:
- **POSIX ``AF_UNIX`` sockets**: ``0o700`` parent directory, ``0o600`` socket
  permissions, strict ``S_ISSOCK`` unlink guard, and macOS/BSD 104-byte
  ``sun_path`` validation.
- **Windows ACL-protected Named Pipes**:
  ``\\\\.\\pipe\\openadapt-runner-<profile_hash>`` created with an owner-only
  SDDL security descriptor (``D:(A;;GA;;;OW)`` by default) and
  ``PIPE_REJECT_REMOTE_CLIENTS`` via ``ctypes`` on ``sys.platform == "win32"``.

All framing, path/pipe validation, SDDL construction, and the Win32 named-pipe
protocol driver are cleanly factored so full transport & ACL unit tests run on
macOS, Linux, and Windows.
"""

from __future__ import annotations

import abc
import ctypes
import hashlib
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

# macOS/BSD sockaddr_un.sun_path is 104 bytes including the trailing NUL byte.
MAX_UNIX_SOCKET_PATH_BYTES = 103
MAX_MESSAGE_BYTES = 65_536

WINDOWS_PIPE_PREFIX = r"\\.\pipe\openadapt-runner-"
WINDOWS_OWNER_ONLY_SDDL = "D:(A;;GA;;;OW)"

# Win32 named-pipe and security descriptor constants (documented MSDN values).
SDDL_REVISION_1 = 1
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = -1
ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_SEM_TIMEOUT = 121
ERROR_PIPE_BUSY = 231

_WINDOWS_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\[A-Za-z0-9._-]{1,200}\Z")
_WINDOWS_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+\Z")
_SAFE_PROFILE_HASH_LEN = 16


class LocalControlTransportError(RuntimeError):
    """Raised when a local control transport encounters an I/O or security error."""

    def __init__(self, message: str, *, error_code: str = "transport_error") -> None:
        super().__init__(message)
        self.error_code = error_code


def compute_profile_hash(profile_id: str) -> str:
    """Return a deterministic, filename/pipe-safe 16-hex-char hash of ``profile_id``."""
    cleaned = str(profile_id).strip()
    if not cleaned:
        raise ValueError("profile_id must be a non-empty string")
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:_SAFE_PROFILE_HASH_LEN]


def format_windows_pipe_name(profile_id: str) -> str:
    """Format the canonical Windows named pipe path for a workstation profile."""
    return f"{WINDOWS_PIPE_PREFIX}{compute_profile_hash(profile_id)}"


def is_windows_pipe_name(endpoint: str | Path) -> bool:
    """Return True if ``endpoint`` uses the Windows named-pipe namespace."""
    return isinstance(endpoint, str) and endpoint.startswith("\\\\.\\pipe\\")


def validate_windows_pipe_name(pipe_name: str) -> str:
    """Validate a Windows named pipe path against traversal and illegal characters."""
    if not isinstance(pipe_name, str) or _WINDOWS_PIPE_RE.fullmatch(pipe_name) is None:
        raise ValueError(
            "invalid Windows named pipe path; expected "
            r"'\\.\pipe\<name>' with ASCII alphanumeric, '.', '_', or '-'"
        )
    if ".." in pipe_name:
        raise ValueError("Windows named pipe path must not contain '..'")
    return pipe_name


def build_windows_owner_only_sddl(owner_sid: str | None = None) -> str:
    """Build an owner-only DACL SDDL string for Windows named-pipe ACLs.

    Defaults to ``D:(A;;GA;;;OW)`` (Allow Generic All exclusively to Owner).
    If an explicit Windows SID (e.g. ``S-1-5-21-...``) is supplied, validates
    its syntax and returns ``D:(A;;GA;;;<owner_sid>)``.
    """
    if owner_sid is None:
        return WINDOWS_OWNER_ONLY_SDDL
    cleaned = owner_sid.strip()
    if _WINDOWS_SID_RE.fullmatch(cleaned) is None:
        raise ValueError(f"invalid Windows SID for SDDL: {owner_sid!r}")
    return f"D:(A;;GA;;;{cleaned})"


def validate_unix_socket_path(socket_path: Path) -> Path:
    """Ensure the AF_UNIX socket path fits within macOS/BSD 104-byte sun_path limit."""
    encoded = os.fsencode(str(socket_path))
    if len(encoded) > MAX_UNIX_SOCKET_PATH_BYTES:
        raise ValueError(
            f"AF_UNIX socket path exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes "
            f"({len(encoded)} bytes): use a shorter runtime directory"
        )
    return socket_path


def default_control_endpoint(
    profile_id: str,
    *,
    runtime_dir: Path | None = None,
    platform: str | None = None,
) -> str | Path:
    """Resolve the platform-appropriate local control endpoint for ``profile_id``."""
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        return format_windows_pipe_name(profile_id)
    base_dir = runtime_dir if runtime_dir is not None else Path.home() / ".openadapt"
    return validate_unix_socket_path(
        base_dir / f"openadapt-runner-{compute_profile_hash(profile_id)}.sock"
    )


class LocalControlConnection(abc.ABC):
    """Bidirectional newline-delimited JSON-frame connection over local IPC."""

    @abc.abstractmethod
    def read_line(self, *, deadline: float | None = None) -> bytes:
        """Read a single newline-terminated frame (without trailing ``\\n``)."""

    @abc.abstractmethod
    def write_line(self, payload: bytes, *, deadline: float | None = None) -> None:
        """Write a single newline-terminated frame."""

    @abc.abstractmethod
    def close(self) -> None:
        """Close the underlying IPC handle or socket."""

    def read_json(self, *, deadline: float | None = None) -> dict[str, Any]:
        """Read and parse a single JSON object frame."""
        raw = self.read_line(deadline=deadline)
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalControlTransportError(
                f"invalid JSON frame: {exc}",
                error_code="invalid_frame",
            ) from exc
        if not isinstance(decoded, dict):
            raise LocalControlTransportError(
                "protocol frame must be a JSON object",
                error_code="invalid_frame",
            )
        return decoded

    def write_json(
        self,
        payload: Mapping[str, Any],
        *,
        deadline: float | None = None,
    ) -> None:
        """Serialize and write a single canonical JSON object frame."""
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        if len(encoded) >= MAX_MESSAGE_BYTES:
            raise LocalControlTransportError(
                "outbound message exceeds maximum allowed size",
                error_code="message_too_large",
            )
        self.write_line(encoded + b"\n", deadline=deadline)

    def __enter__(self) -> LocalControlConnection:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class LocalControlListener(abc.ABC):
    """Server-side local IPC listener abstraction (AF_UNIX or Windows Named Pipe)."""

    @property
    @abc.abstractmethod
    def address(self) -> str:
        """Human-readable transport address (socket path or pipe name)."""

    @property
    @abc.abstractmethod
    def transport_kind(self) -> str:
        """Short transport identifier (``unix_socket`` or ``windows_named_pipe``)."""

    @abc.abstractmethod
    def open(self) -> None:
        """Create and bind the local IPC listener with owner-only permissions."""

    @abc.abstractmethod
    def accept(self, timeout: float = 0.2) -> LocalControlConnection | None:
        """Accept a single client connection, or return None on poll timeout."""

    @abc.abstractmethod
    def close(self) -> None:
        """Close the listener and clean up OS resources."""


class LocalControlConnector(abc.ABC):
    """Client-side local IPC connector abstraction."""

    @property
    @abc.abstractmethod
    def address(self) -> str:
        """Human-readable transport address (socket path or pipe name)."""

    @property
    @abc.abstractmethod
    def transport_kind(self) -> str:
        """Short transport identifier."""

    @abc.abstractmethod
    def connect(self, timeout: float = 5.0) -> LocalControlConnection:
        """Establish a client connection to the local control server."""


# ---------------------------------------------------------------------------
# POSIX AF_UNIX transport
# ---------------------------------------------------------------------------


def _remaining_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LocalControlTransportError(
            "request deadline exceeded",
            error_code="request_timeout",
        )
    return remaining


class UnixSocketConnection(LocalControlConnection):
    """AF_UNIX stream connection with bounded frame length and deadlines."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read_line(self, *, deadline: float | None = None) -> bytes:
        buf = bytearray()
        while len(buf) < MAX_MESSAGE_BYTES:
            rem = _remaining_timeout(deadline)
            if rem is not None:
                self._sock.settimeout(rem)
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout as exc:
                raise LocalControlTransportError(
                    "request deadline exceeded",
                    error_code="request_timeout",
                ) from exc
            if not chunk:
                break
            newline_idx = chunk.find(b"\n")
            if newline_idx != -1:
                buf.extend(chunk[:newline_idx])
                break
            buf.extend(chunk)
        if len(buf) >= MAX_MESSAGE_BYTES:
            raise LocalControlTransportError(
                "message exceeds maximum allowed size",
                error_code="message_too_large",
            )
        if not buf:
            raise LocalControlTransportError(
                "connection closed before receiving message",
                error_code="connection_closed",
            )
        return bytes(buf)

    def write_line(self, payload: bytes, *, deadline: float | None = None) -> None:
        rem = _remaining_timeout(deadline)
        if rem is not None:
            self._sock.settimeout(rem)
        try:
            self._sock.sendall(payload)
        except socket.timeout as exc:
            raise LocalControlTransportError(
                "request deadline exceeded",
                error_code="request_timeout",
            ) from exc

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class UnixSocketListener(LocalControlListener):
    """Owner-only AF_UNIX listener (``0o700`` parent directory, ``0o600`` socket)."""

    def __init__(self, socket_path: Path | str, *, backlog: int = 16) -> None:
        self.socket_path = validate_unix_socket_path(Path(socket_path))
        self._backlog = backlog
        self._sock: socket.socket | None = None

    @property
    def address(self) -> str:
        return str(self.socket_path)

    @property
    def transport_kind(self) -> str:
        return "unix_socket"

    def _unlink_existing_socket_only(self) -> None:
        try:
            st = os.lstat(self.socket_path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode):
            raise LocalControlTransportError(
                f"refusing to unlink non-socket path: {self.socket_path}",
                error_code="unsafe_socket_path",
            )
        self.socket_path.unlink()

    def open(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise LocalControlTransportError(
                "AF_UNIX sockets are not supported on this platform",
                error_code="unsupported_platform",
            )
        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        self._unlink_existing_socket_only()

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        sock.listen(self._backlog)
        sock.settimeout(0.2)
        self._sock = sock

    def accept(self, timeout: float = 0.2) -> LocalControlConnection | None:
        if self._sock is None:
            raise LocalControlTransportError("listener is not open")
        self._sock.settimeout(timeout)
        try:
            conn, _ = self._sock.accept()
        except socket.timeout:
            return None
        return UnixSocketConnection(conn)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            st = os.lstat(self.socket_path)
        except OSError:
            st = None
        if st is not None and stat.S_ISSOCK(st.st_mode):
            try:
                self.socket_path.unlink()
            except OSError:
                pass


class UnixSocketConnector(LocalControlConnector):
    """Client connector for POSIX AF_UNIX local control sockets."""

    def __init__(self, socket_path: Path | str) -> None:
        self.socket_path = validate_unix_socket_path(Path(socket_path))

    @property
    def address(self) -> str:
        return str(self.socket_path)

    @property
    def transport_kind(self) -> str:
        return "unix_socket"

    def connect(self, timeout: float = 5.0) -> LocalControlConnection:
        if not hasattr(socket, "AF_UNIX"):
            raise LocalControlTransportError(
                "AF_UNIX sockets are not supported on this platform",
                error_code="unsupported_platform",
            )
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(self.socket_path))
        except OSError:
            sock.close()
            raise
        return UnixSocketConnection(sock)


# ---------------------------------------------------------------------------
# Windows ACL-protected Named Pipe transport
# ---------------------------------------------------------------------------


class Win32PipeBackend(Protocol):
    """Low-level Win32 named-pipe operations (implemented via ctypes on Windows)."""

    def create_named_pipe(
        self,
        pipe_name: str,
        *,
        sddl: str,
        first_instance: bool,
        max_buffer_bytes: int,
        default_timeout_ms: int,
    ) -> int: ...

    def connect_named_pipe(self, handle: int, *, timeout: float) -> bool: ...

    def open_client_pipe(self, pipe_name: str, *, timeout: float) -> int: ...

    def read_bytes(
        self, handle: int, max_bytes: int, *, timeout: float | None
    ) -> bytes: ...

    def write_bytes(
        self, handle: int, data: bytes, *, timeout: float | None
    ) -> int: ...

    def disconnect_named_pipe(self, handle: int) -> None: ...

    def close_handle(self, handle: int) -> None: ...


class _SecurityAttributes(ctypes.Structure):
    """Win32 SECURITY_ATTRIBUTES layout for CreateNamedPipeW."""

    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class CtypesWin32PipeBackend:
    """Real Win32 Named Pipe backend backed by ``kernel32`` and ``advapi32``."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise LocalControlTransportError(
                "Windows named pipes require sys.platform == 'win32'",
                error_code="unsupported_platform",
            )
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._configure_signatures()

    def _configure_signatures(self) -> None:
        k32 = self._kernel32
        a32 = self._advapi32

        a32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        a32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int

        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p

        k32.CreateNamedPipeW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(_SecurityAttributes),
        ]
        k32.CreateNamedPipeW.restype = ctypes.c_void_p

        k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.ConnectNamedPipe.restype = ctypes.c_int

        k32.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        k32.WaitNamedPipeW.restype = ctypes.c_int

        k32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        k32.CreateFileW.restype = ctypes.c_void_p

        k32.ReadFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        k32.ReadFile.restype = ctypes.c_int

        k32.WriteFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        k32.WriteFile.restype = ctypes.c_int

        k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        k32.FlushFileBuffers.restype = ctypes.c_int

        k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
        k32.DisconnectNamedPipe.restype = ctypes.c_int

        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int

    def create_named_pipe(
        self,
        pipe_name: str,
        *,
        sddl: str,
        first_instance: bool,
        max_buffer_bytes: int,
        default_timeout_ms: int,
    ) -> int:
        sd_ptr = ctypes.c_void_p()
        ok = self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            SDDL_REVISION_1,
            ctypes.byref(sd_ptr),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            raise LocalControlTransportError(
                f"failed to build Windows pipe security descriptor (win32 error {err})",
                error_code="pipe_acl_error",
            )
        try:
            sa = _SecurityAttributes(
                nLength=ctypes.sizeof(_SecurityAttributes),
                lpSecurityDescriptor=sd_ptr.value,
                bInheritHandle=0,
            )
            open_mode = PIPE_ACCESS_DUPLEX
            if first_instance:
                open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE
            pipe_mode = (
                PIPE_TYPE_BYTE
                | PIPE_READMODE_BYTE
                | PIPE_WAIT
                | PIPE_REJECT_REMOTE_CLIENTS
            )
            handle = self._kernel32.CreateNamedPipeW(
                pipe_name,
                open_mode,
                pipe_mode,
                PIPE_UNLIMITED_INSTANCES,
                max_buffer_bytes,
                max_buffer_bytes,
                default_timeout_ms,
                ctypes.byref(sa),
            )
        finally:
            if sd_ptr.value:
                self._kernel32.LocalFree(sd_ptr)

        if handle is None or ctypes.c_ssize_t(handle).value == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise LocalControlTransportError(
                f"CreateNamedPipeW failed for {pipe_name!r} (win32 error {err})",
                error_code="pipe_create_error",
            )
        return int(handle)

    def connect_named_pipe(self, handle: int, *, timeout: float) -> bool:
        del timeout  # Blocking WaitNamedPipe connect; server closes handle on stop.
        ok = self._kernel32.ConnectNamedPipe(ctypes.c_void_p(handle), None)
        if ok:
            return True
        err = ctypes.get_last_error()
        if err == ERROR_PIPE_CONNECTED:
            return True
        if err in (ERROR_SEM_TIMEOUT, ERROR_NO_DATA):
            return False
        raise OSError(f"ConnectNamedPipe failed (win32 error {err})")

    def open_client_pipe(self, pipe_name: str, *, timeout: float) -> int:
        timeout_ms = max(1, int(timeout * 1000))
        deadline = time.monotonic() + timeout
        while True:
            handle = self._kernel32.CreateFileW(
                pipe_name,
                GENERIC_READ | GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if (
                handle is not None
                and ctypes.c_ssize_t(handle).value != INVALID_HANDLE_VALUE
            ):
                return int(handle)
            err = ctypes.get_last_error()
            if err != ERROR_PIPE_BUSY:
                raise OSError(
                    f"CreateFileW failed for {pipe_name!r} (win32 error {err})"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LocalControlTransportError(
                    "timed out waiting for Windows named pipe",
                    error_code="request_timeout",
                )
            self._kernel32.WaitNamedPipeW(
                pipe_name, min(timeout_ms, max(1, int(remaining * 1000)))
            )

    def read_bytes(
        self, handle: int, max_bytes: int, *, timeout: float | None
    ) -> bytes:
        del timeout
        buf = ctypes.create_string_buffer(max_bytes)
        read_count = ctypes.c_uint32(0)
        ok = self._kernel32.ReadFile(
            ctypes.c_void_p(handle),
            buf,
            max_bytes,
            ctypes.byref(read_count),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                return b""
            raise OSError(f"ReadFile failed (win32 error {err})")
        return buf.raw[: read_count.value]

    def write_bytes(self, handle: int, data: bytes, *, timeout: float | None) -> int:
        del timeout
        written = ctypes.c_uint32(0)
        ok = self._kernel32.WriteFile(
            ctypes.c_void_p(handle),
            data,
            len(data),
            ctypes.byref(written),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(f"WriteFile failed (win32 error {err})")
        self._kernel32.FlushFileBuffers(ctypes.c_void_p(handle))
        return int(written.value)

    def disconnect_named_pipe(self, handle: int) -> None:
        self._kernel32.DisconnectNamedPipe(ctypes.c_void_p(handle))

    def close_handle(self, handle: int) -> None:
        self._kernel32.CloseHandle(ctypes.c_void_p(handle))


class WindowsNamedPipeConnection(LocalControlConnection):
    """Frame-oriented connection over a Win32 Named Pipe handle."""

    def __init__(
        self,
        backend: Win32PipeBackend,
        handle: int,
        *,
        is_server: bool,
    ) -> None:
        self._backend = backend
        self._handle: int | None = handle
        self._is_server = is_server
        self._lock = threading.Lock()
        self._leftover = bytearray()

    def read_line(self, *, deadline: float | None = None) -> bytes:
        handle = self._handle
        if handle is None:
            raise LocalControlTransportError(
                "pipe connection is closed",
                error_code="connection_closed",
            )
        buf = bytearray()
        if self._leftover:
            nl = self._leftover.find(b"\n")
            if nl != -1:
                line = bytes(self._leftover[:nl])
                del self._leftover[: nl + 1]
                return line
            buf.extend(self._leftover)
            self._leftover.clear()

        while len(buf) < MAX_MESSAGE_BYTES:
            rem = _remaining_timeout(deadline)
            chunk = self._backend.read_bytes(handle, 4096, timeout=rem)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                buf.extend(chunk[:nl])
                self._leftover.extend(chunk[nl + 1 :])
                break
            buf.extend(chunk)
        if len(buf) >= MAX_MESSAGE_BYTES:
            raise LocalControlTransportError(
                "message exceeds maximum allowed size",
                error_code="message_too_large",
            )
        if not buf:
            raise LocalControlTransportError(
                "connection closed before receiving message",
                error_code="connection_closed",
            )
        return bytes(buf)

    def write_line(self, payload: bytes, *, deadline: float | None = None) -> None:
        handle = self._handle
        if handle is None:
            raise LocalControlTransportError(
                "pipe connection is closed",
                error_code="connection_closed",
            )
        view = memoryview(payload)
        sent = 0
        while sent < len(payload):
            rem = _remaining_timeout(deadline)
            written = self._backend.write_bytes(
                handle,
                bytes(view[sent:]),
                timeout=rem,
            )
            if written <= 0:
                raise LocalControlTransportError(
                    "pipe write returned zero bytes",
                    error_code="connection_closed",
                )
            sent += written

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle is None:
            return
        if self._is_server:
            try:
                self._backend.disconnect_named_pipe(handle)
            except OSError:
                pass
        try:
            self._backend.close_handle(handle)
        except OSError:
            pass


class WindowsNamedPipeListener(LocalControlListener):
    """Owner-only ACL-protected Windows Named Pipe listener."""

    def __init__(
        self,
        pipe_name: str,
        *,
        sddl: str = WINDOWS_OWNER_ONLY_SDDL,
        default_timeout_ms: int = 5_000,
        backend: Win32PipeBackend | None = None,
    ) -> None:
        self.pipe_name = validate_windows_pipe_name(pipe_name)
        if not isinstance(sddl, str) or not sddl.startswith("D:("):
            raise ValueError(
                "Windows pipe SDDL must specify an explicit DACL ('D:(...')"
            )
        self.sddl = sddl
        self._default_timeout_ms = max(100, int(default_timeout_ms))
        self._backend = backend
        self._pending_handle: int | None = None
        self._opened = False
        self._first_instance_pending = True
        self._lock = threading.Lock()

    @property
    def address(self) -> str:
        return self.pipe_name

    @property
    def transport_kind(self) -> str:
        return "windows_named_pipe"

    def _get_backend(self) -> Win32PipeBackend:
        if self._backend is None:
            self._backend = CtypesWin32PipeBackend()
        return self._backend

    def _create_instance(self) -> int:
        backend = self._get_backend()
        first = self._first_instance_pending
        handle = backend.create_named_pipe(
            self.pipe_name,
            sddl=self.sddl,
            first_instance=first,
            max_buffer_bytes=MAX_MESSAGE_BYTES,
            default_timeout_ms=self._default_timeout_ms,
        )
        self._first_instance_pending = False
        return handle

    def open(self) -> None:
        with self._lock:
            self._first_instance_pending = True
            self._pending_handle = self._create_instance()
            self._opened = True

    def accept(self, timeout: float = 0.2) -> LocalControlConnection | None:
        with self._lock:
            if not self._opened:
                raise LocalControlTransportError("listener is not open")
            if self._pending_handle is None:
                self._pending_handle = self._create_instance()
            handle = self._pending_handle
        backend = self._get_backend()
        connected = backend.connect_named_pipe(handle, timeout=timeout)
        if not connected:
            return None
        with self._lock:
            if self._pending_handle == handle:
                self._pending_handle = None
        return WindowsNamedPipeConnection(backend, handle, is_server=True)

    def close(self) -> None:
        with self._lock:
            self._opened = False
            handle = self._pending_handle
            self._pending_handle = None
        if handle is not None and self._backend is not None:
            try:
                self._backend.close_handle(handle)
            except OSError:
                pass


class WindowsNamedPipeConnector(LocalControlConnector):
    """Client connector for Windows Named Pipe local control servers."""

    def __init__(
        self,
        pipe_name: str,
        *,
        backend: Win32PipeBackend | None = None,
    ) -> None:
        self.pipe_name = validate_windows_pipe_name(pipe_name)
        self._backend = backend

    @property
    def address(self) -> str:
        return self.pipe_name

    @property
    def transport_kind(self) -> str:
        return "windows_named_pipe"

    def _get_backend(self) -> Win32PipeBackend:
        if self._backend is None:
            self._backend = CtypesWin32PipeBackend()
        return self._backend

    def connect(self, timeout: float = 5.0) -> LocalControlConnection:
        backend = self._get_backend()
        handle = backend.open_client_pipe(self.pipe_name, timeout=timeout)
        return WindowsNamedPipeConnection(backend, handle, is_server=False)


# ---------------------------------------------------------------------------
# Factory helpers
# ---------------------------------------------------------------------------


def create_control_listener(
    endpoint: str | Path,
    *,
    sddl: str = WINDOWS_OWNER_ONLY_SDDL,
    win32_backend: Win32PipeBackend | None = None,
) -> LocalControlListener:
    """Instantiate the appropriate local IPC listener for ``endpoint``."""
    if is_windows_pipe_name(endpoint):
        assert isinstance(endpoint, str)
        return WindowsNamedPipeListener(endpoint, sddl=sddl, backend=win32_backend)
    return UnixSocketListener(Path(endpoint))


def create_control_connector(
    endpoint: str | Path,
    *,
    win32_backend: Win32PipeBackend | None = None,
) -> LocalControlConnector:
    """Instantiate the appropriate local IPC client connector for ``endpoint``."""
    if is_windows_pipe_name(endpoint):
        assert isinstance(endpoint, str)
        return WindowsNamedPipeConnector(endpoint, backend=win32_backend)
    return UnixSocketConnector(Path(endpoint))


__all__ = [
    "CtypesWin32PipeBackend",
    "LocalControlConnection",
    "LocalControlConnector",
    "LocalControlListener",
    "LocalControlTransportError",
    "MAX_MESSAGE_BYTES",
    "MAX_UNIX_SOCKET_PATH_BYTES",
    "PIPE_ACCESS_DUPLEX",
    "PIPE_READMODE_BYTE",
    "PIPE_REJECT_REMOTE_CLIENTS",
    "PIPE_TYPE_BYTE",
    "PIPE_UNLIMITED_INSTANCES",
    "PIPE_WAIT",
    "SDDL_REVISION_1",
    "UnixSocketConnection",
    "UnixSocketConnector",
    "UnixSocketListener",
    "WINDOWS_OWNER_ONLY_SDDL",
    "WINDOWS_PIPE_PREFIX",
    "Win32PipeBackend",
    "WindowsNamedPipeConnection",
    "WindowsNamedPipeConnector",
    "WindowsNamedPipeListener",
    "build_windows_owner_only_sddl",
    "compute_profile_hash",
    "create_control_connector",
    "create_control_listener",
    "default_control_endpoint",
    "format_windows_pipe_name",
    "is_windows_pipe_name",
    "validate_unix_socket_path",
    "validate_windows_pipe_name",
]
