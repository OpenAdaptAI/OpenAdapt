"""Authenticated local control channel (v1 contract) over user-only AF_UNIX sockets.

Provides domain-agnostic local IPC for enterprise workstation management:
- User-only `AF_UNIX` socket inside a `0o700` directory with `0o600` socket permissions
  (zero loopback TCP ports; enforces macOS 104-byte `sun_path` limit cleanly).
- HMAC-SHA256 challenge-response authentication with a 32-byte shared secret and
  constant-time `hmac.compare_digest` verification.
- Strict v1 command allowlist: `status`, `pause`, `resume`, `stop`, `panic_stop`,
  `enroll`, `rotate`, `diagnostics`.
- Atomic `panic_stop` latch with bounded abort callback that transitions every
  in-flight mutation to `reconciliation_required` (never silently retried or failed).
- Strictly allowlisted `diagnostics` fields with zero raw payloads, tokens, or PII paths.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from typing import Any

from openadapt.workstation_profile import canonical_json_bytes

CONTROL_PROTOCOL_VERSION = "openadapt.control/v1"
CONTROL_MAC_DOMAIN = b"openadapt.control.v1|"

# macOS/BSD sockaddr_un.sun_path is 104 bytes including the trailing NUL byte.
MAX_UNIX_SOCKET_PATH_BYTES = 103
MAX_MESSAGE_BYTES = 65_536

CONTROL_COMMANDS_V1: frozenset[str] = frozenset(
    {
        "status",
        "pause",
        "resume",
        "stop",
        "panic_stop",
        "enroll",
        "rotate",
        "diagnostics",
    }
)

DIAGNOSTIC_ALLOWLIST_KEYS: frozenset[str] = frozenset(
    {
        "mode",
        "state",
        "profile_id",
        "profile_revision",
        "uptime_s",
        "unresolved_holds_count",
        "last_error_code",
    }
)


class MutationStatus(str, Enum):
    """Lifecycle states for tracked in-flight workstation mutations."""

    IN_FLIGHT = "in_flight"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class ControlChannelError(RuntimeError):
    """Raised when the local control channel encounters a transport or protocol error."""


def validate_secret_key(secret_key: bytes) -> bytes:
    """Require an exact 32-byte secret key for HMAC-SHA256 control authentication."""
    if not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) != 32:
        raise ValueError("control channel secret_key must be exactly 32 bytes")
    return bytes(secret_key)


def validate_unix_socket_path(socket_path: Path) -> Path:
    """Ensure the AF_UNIX socket path fits within macOS/BSD 104-byte sun_path limit."""
    encoded = os.fsencode(str(socket_path))
    if len(encoded) > MAX_UNIX_SOCKET_PATH_BYTES:
        raise ValueError(
            f"AF_UNIX socket path exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes "
            f"({len(encoded)} bytes): use a shorter runtime directory"
        )
    return socket_path


def compute_command_mac(
    secret_key: bytes,
    nonce: str,
    command: str,
    args: Mapping[str, Any],
) -> str:
    """Compute HMAC-SHA256 hex digest binding challenge nonce, command, and canonical args."""
    key = validate_secret_key(secret_key)
    message = (
        CONTROL_MAC_DOMAIN
        + nonce.encode("ascii")
        + b"|"
        + command.encode("ascii")
        + b"|"
        + canonical_json_bytes(args)
    )
    return hmac.new(key, message, hashlib.sha256).hexdigest()


class WorkstationControlRuntime:
    """Thread-safe runtime state backing the local control channel."""

    def __init__(
        self,
        *,
        mode: str = "workstation_runner",
        profile_id: str = "unassigned",
        profile_revision: int = 0,
        on_panic_stop: Callable[[], None] | None = None,
        on_enroll: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        on_rotate: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        abort_timeout_seconds: float = 2.0,
    ) -> None:
        self._lock = threading.Lock()
        self._mode = mode
        self._state = "idle"
        self._profile_id = profile_id
        self._profile_revision = profile_revision
        self._started_monotonic = time.monotonic()
        self._last_error_code: str | None = None
        self._panic_stop_event = threading.Event()
        self._in_flight_mutations: dict[str, MutationStatus] = {}
        self._on_panic_stop = on_panic_stop
        self._on_enroll = on_enroll
        self._on_rotate = on_rotate
        self._abort_timeout_seconds = abort_timeout_seconds

    @property
    def panic_latched(self) -> bool:
        """True once panic_stop has been triggered until explicit recovery."""
        return self._panic_stop_event.is_set()

    def begin_mutation(self, operation_id: str) -> None:
        """Register an in-flight mutating operation."""
        with self._lock:
            self._in_flight_mutations[operation_id] = MutationStatus.IN_FLIGHT
            self._state = "writing"

    def complete_mutation(self, operation_id: str) -> None:
        """Mark a mutating operation cleanly completed."""
        with self._lock:
            self._in_flight_mutations.pop(operation_id, None)
            if not self._in_flight_mutations and self._state == "writing":
                self._state = "idle"

    def mutation_status(self, operation_id: str) -> str | None:
        """Return the tracked status for an operation ID, or None if not tracked."""
        with self._lock:
            status = self._in_flight_mutations.get(operation_id)
            return status.value if status is not None else None

    def reconciliation_required_ops(self) -> tuple[str, ...]:
        """Return operation IDs currently marked as reconciliation_required."""
        with self._lock:
            return tuple(
                op_id
                for op_id, status in self._in_flight_mutations.items()
                if status is MutationStatus.RECONCILIATION_REQUIRED
            )

    def set_last_error_code(self, code: str | None) -> None:
        """Record a structured, non-sensitive error code for diagnostics."""
        with self._lock:
            self._last_error_code = code

    def diagnostics_snapshot(self) -> dict[str, Any]:
        """Return strictly allowlisted operational diagnostics (zero PII or payloads)."""
        with self._lock:
            unresolved_count = sum(
                1
                for status in self._in_flight_mutations.values()
                if status is MutationStatus.RECONCILIATION_REQUIRED
            )
            snapshot: dict[str, Any] = {
                "mode": self._mode,
                "state": self._state,
                "profile_id": self._profile_id,
                "profile_revision": self._profile_revision,
                "uptime_s": round(
                    max(0.0, time.monotonic() - self._started_monotonic), 3
                ),
                "unresolved_holds_count": unresolved_count,
                "last_error_code": self._last_error_code,
            }
        # Enforce strict allowlist boundary before returning.
        return {k: snapshot[k] for k in DIAGNOSTIC_ALLOWLIST_KEYS if k in snapshot}

    def handle_command(
        self,
        command: str,
        args: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Dispatch an authenticated, allowlisted v1 control command."""
        if command == "status":
            with self._lock:
                return {
                    "state": self._state,
                    "panic_latched": self._panic_stop_event.is_set(),
                    "in_flight_count": len(self._in_flight_mutations),
                }

        if command == "pause":
            with self._lock:
                self._state = "paused"
                return {"state": self._state}

        if command == "resume":
            with self._lock:
                unresolved = [
                    op_id
                    for op_id, status in self._in_flight_mutations.items()
                    if status is MutationStatus.RECONCILIATION_REQUIRED
                ]
                if unresolved:
                    return {
                        "state": self._state,
                        "resumed": False,
                        "reason_code": MutationStatus.RECONCILIATION_REQUIRED.value,
                    }
                self._panic_stop_event.clear()
                self._state = "idle"
                return {"state": self._state, "resumed": True}

        if command == "stop":
            with self._lock:
                self._state = "stopped"
                return {"state": self._state}

        if command == "panic_stop":
            return self._execute_panic_stop()

        if command == "diagnostics":
            return self.diagnostics_snapshot()

        if command == "enroll":
            if self._on_enroll is not None:
                return dict(self._on_enroll(args))
            with self._lock:
                if isinstance(args.get("profile_id"), str):
                    self._profile_id = args["profile_id"]
                if isinstance(args.get("profile_revision"), int):
                    self._profile_revision = args["profile_revision"]
                return {
                    "profile_id": self._profile_id,
                    "profile_revision": self._profile_revision,
                }

        if command == "rotate":
            if self._on_rotate is not None:
                return dict(self._on_rotate(args))
            return {"rotated": True}

        raise ControlChannelError(f"unsupported command: {command}")

    def _execute_panic_stop(self) -> dict[str, Any]:
        self._panic_stop_event.set()
        with self._lock:
            marked: list[str] = []
            for op_id, status in list(self._in_flight_mutations.items()):
                if status is MutationStatus.IN_FLIGHT:
                    self._in_flight_mutations[op_id] = (
                        MutationStatus.RECONCILIATION_REQUIRED
                    )
                    marked.append(op_id)
                elif status is MutationStatus.RECONCILIATION_REQUIRED:
                    marked.append(op_id)
            self._state = (
                MutationStatus.RECONCILIATION_REQUIRED.value if marked else "stopped"
            )
            self._last_error_code = "panic_stop"
            new_state = self._state

        abort_completed = True
        if self._on_panic_stop is not None:
            abort_thread = threading.Thread(
                target=self._invoke_abort_callback,
                daemon=True,
            )
            abort_thread.start()
            abort_thread.join(timeout=self._abort_timeout_seconds)
            abort_completed = not abort_thread.is_alive()

        return {
            "state": new_state,
            "panic_latched": True,
            "abort_completed": abort_completed,
            "reconciliation_required_ops": marked,
        }

    def _invoke_abort_callback(self) -> None:
        if self._on_panic_stop is None:
            return
        try:
            self._on_panic_stop()
        except (OSError, RuntimeError, ValueError):
            self.set_last_error_code("panic_abort_callback_error")


def _read_json_line(conn: socket.socket) -> dict[str, Any]:
    buf = bytearray()
    while len(buf) < MAX_MESSAGE_BYTES:
        chunk = conn.recv(4096)
        if not chunk:
            break
        newline_idx = chunk.find(b"\n")
        if newline_idx != -1:
            buf.extend(chunk[:newline_idx])
            break
        buf.extend(chunk)
    if len(buf) >= MAX_MESSAGE_BYTES:
        raise ControlChannelError("message exceeds maximum allowed size")
    if not buf:
        raise ControlChannelError("connection closed before receiving message")
    decoded = json.loads(buf.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ControlChannelError("protocol frame must be a JSON object")
    return decoded


def _write_json_line(conn: socket.socket, payload: Mapping[str, Any]) -> None:
    encoded = (
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        + b"\n"
    )
    conn.sendall(encoded)


class LocalControlServer:
    """User-only AF_UNIX control server with HMAC-SHA256 challenge-response auth."""

    def __init__(
        self,
        socket_path: Path,
        secret_key: bytes,
        runtime: WorkstationControlRuntime,
        *,
        client_timeout_seconds: float = 5.0,
    ) -> None:
        self.socket_path = validate_unix_socket_path(Path(socket_path))
        self._secret_key = validate_secret_key(secret_key)
        self.runtime = runtime
        self._client_timeout_seconds = client_timeout_seconds
        self._sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Create 0o700 directory, bind 0o600 AF_UNIX socket, and start accept loop."""
        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)

        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink()

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        sock.listen(16)
        sock.settimeout(0.2)
        self._sock = sock
        self._stop_event.clear()

        self._thread = threading.Thread(
            target=self._accept_loop,
            name="openadapt-workstation-control",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the accept loop, close the socket, and unlink the socket file."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

    def __enter__(self) -> LocalControlServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set() and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._handle_connection(conn)

    def _handle_connection(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(self._client_timeout_seconds)
            nonce = secrets.token_hex(32)
            try:
                _write_json_line(
                    conn,
                    {
                        "type": "challenge",
                        "protocol": CONTROL_PROTOCOL_VERSION,
                        "nonce": nonce,
                    },
                )
                request = _read_json_line(conn)
            except (OSError, ValueError, ControlChannelError):
                return

            response = self._process_request(nonce, request)
            try:
                _write_json_line(conn, response)
            except OSError:
                return

    def _process_request(
        self,
        nonce: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        if request.get("type") != "request":
            return {
                "ok": False,
                "error_code": "invalid_frame",
                "detail": "expected request frame",
            }

        command = request.get("command")
        args = request.get("args")
        provided_mac = request.get("mac")

        if not isinstance(command, str) or not isinstance(args, dict):
            return {
                "ok": False,
                "error_code": "invalid_request",
                "detail": "command must be a string and args must be an object",
            }
        if command not in CONTROL_COMMANDS_V1:
            return {
                "ok": False,
                "error_code": "unknown_command",
                "detail": "command is not in v1 allowlist",
            }
        if not isinstance(provided_mac, str):
            return {
                "ok": False,
                "error_code": "unauthorized",
                "detail": "missing authentication MAC",
            }

        expected_mac = compute_command_mac(self._secret_key, nonce, command, args)
        if not hmac.compare_digest(provided_mac, expected_mac):
            return {
                "ok": False,
                "error_code": "unauthorized",
                "detail": "HMAC challenge-response authentication failed",
            }

        data = self.runtime.handle_command(command, args)
        return {
            "ok": True,
            "command": command,
            "data": data,
        }


class LocalControlClient:
    """HMAC-SHA256 authenticated client for the local AF_UNIX control channel."""

    def __init__(
        self,
        socket_path: Path,
        secret_key: bytes,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.socket_path = validate_unix_socket_path(Path(socket_path))
        self._secret_key = validate_secret_key(secret_key)
        self._timeout_seconds = timeout_seconds

    def send_command(
        self,
        command: str,
        args: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a single authenticated challenge-response command roundtrip."""
        payload_args: dict[str, Any] = dict(args) if args is not None else {}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(self._timeout_seconds)
            conn.connect(str(self.socket_path))
            challenge = _read_json_line(conn)
            nonce = challenge.get("nonce")
            if (
                challenge.get("type") != "challenge"
                or challenge.get("protocol") != CONTROL_PROTOCOL_VERSION
                or not isinstance(nonce, str)
                or not nonce
            ):
                raise ControlChannelError("invalid server challenge frame")

            mac = compute_command_mac(self._secret_key, nonce, command, payload_args)
            _write_json_line(
                conn,
                {
                    "type": "request",
                    "command": command,
                    "args": payload_args,
                    "mac": mac,
                },
            )
            return _read_json_line(conn)

    def status(self) -> dict[str, Any]:
        return self.send_command("status")

    def pause(self) -> dict[str, Any]:
        return self.send_command("pause")

    def resume(self) -> dict[str, Any]:
        return self.send_command("resume")

    def stop(self) -> dict[str, Any]:
        return self.send_command("stop")

    def panic_stop(self) -> dict[str, Any]:
        return self.send_command("panic_stop")

    def enroll(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return self.send_command("enroll", args)

    def rotate(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.send_command("rotate", args or {})

    def diagnostics(self) -> dict[str, Any]:
        return self.send_command("diagnostics")
