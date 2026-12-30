"""Cross-platform unit tests for openadapt.local_control_transport.

Verifies both POSIX AF_UNIX (0o700 dir / 0o600 socket) and Windows ACL-protected
Named Pipe (\\\\.\\pipe\\openadapt-runner-<profile_hash> with SDDL owner-only
DACL ``D:(A;;GA;;;OW)``) transports end-to-end through ``LocalControlServer``
and ``LocalControlClient`` on macOS, Linux, and Windows.
"""

from __future__ import annotations

import os
import queue
import secrets
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from openadapt.local_control_transport import (
    WINDOWS_OWNER_ONLY_SDDL,
    WINDOWS_PIPE_PREFIX,
    CtypesWin32PipeBackend,
    LocalControlTransportError,
    WindowsNamedPipeConnector,
    WindowsNamedPipeListener,
    build_windows_owner_only_sddl,
    compute_profile_hash,
    create_control_connector,
    create_control_listener,
    default_control_endpoint,
    format_windows_pipe_name,
    is_windows_pipe_name,
    validate_unix_socket_path,
    validate_windows_pipe_name,
)
from openadapt.workstation_control import (
    LocalControlClient,
    LocalControlServer,
    WorkstationControlRuntime,
)


class _InMemoryWin32PipeBackend:
    """Thread-safe in-memory Win32PipeBackend for deterministic cross-OS tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_handle = 100
        self.created_pipes: list[dict[str, object]] = []
        self.closed_handles: list[int] = []
        self.disconnected_handles: list[int] = []
        # pipe_name -> queue of server handles waiting for a client
        self._listening: dict[str, queue.Queue[int]] = {}
        # handle -> (read_q, write_q, connected_event, closed_flag)
        self._endpoints: dict[
            int,
            tuple[
                queue.Queue[bytes | None],
                queue.Queue[bytes | None],
                threading.Event,
            ],
        ] = {}
        self._peer_of: dict[int, int] = {}

    def create_named_pipe(
        self,
        pipe_name: str,
        *,
        sddl: str,
        first_instance: bool,
        max_buffer_bytes: int,
        default_timeout_ms: int,
    ) -> int:
        with self._lock:
            handle = self._next_handle
            self._next_handle += 1
            self.created_pipes.append(
                {
                    "handle": handle,
                    "pipe_name": pipe_name,
                    "sddl": sddl,
                    "first_instance": first_instance,
                    "max_buffer_bytes": max_buffer_bytes,
                    "default_timeout_ms": default_timeout_ms,
                }
            )
            s2c: queue.Queue[bytes | None] = queue.Queue()
            c2s: queue.Queue[bytes | None] = queue.Queue()
            connected = threading.Event()
            self._endpoints[handle] = (c2s, s2c, connected)
            self._listening.setdefault(pipe_name, queue.Queue()).put(handle)
            return handle

    def connect_named_pipe(self, handle: int, *, timeout: float) -> bool:
        with self._lock:
            ep = self._endpoints.get(handle)
        if ep is None:
            raise OSError("invalid pipe handle")
        _, _, connected = ep
        return connected.wait(timeout=timeout)

    def open_client_pipe(self, pipe_name: str, *, timeout: float) -> int:
        with self._lock:
            listen_q = self._listening.get(pipe_name)
        if listen_q is None:
            raise OSError(f"pipe not found: {pipe_name}")
        try:
            server_handle = listen_q.get(timeout=timeout)
        except queue.Empty as exc:
            raise LocalControlTransportError(
                "timed out waiting for Windows named pipe",
                error_code="request_timeout",
            ) from exc

        with self._lock:
            server_ep = self._endpoints.get(server_handle)
            if server_ep is None:
                raise OSError("server pipe handle closed")
            c2s, s2c, connected = server_ep
            client_handle = self._next_handle
            self._next_handle += 1
            self._endpoints[client_handle] = (s2c, c2s, connected)
            self._peer_of[client_handle] = server_handle
            self._peer_of[server_handle] = client_handle
            connected.set()
            return client_handle

    def read_bytes(
        self, handle: int, max_bytes: int, *, timeout: float | None
    ) -> bytes:
        del max_bytes
        with self._lock:
            ep = self._endpoints.get(handle)
        if ep is None:
            return b""
        read_q, _, _ = ep
        try:
            chunk = read_q.get(timeout=timeout if timeout is not None else 5.0)
        except queue.Empty as exc:
            raise LocalControlTransportError(
                "request deadline exceeded",
                error_code="request_timeout",
            ) from exc
        if chunk is None:
            return b""
        return chunk

    def write_bytes(self, handle: int, data: bytes, *, timeout: float | None) -> int:
        del timeout
        with self._lock:
            ep = self._endpoints.get(handle)
        if ep is None:
            raise OSError("pipe handle closed")
        _, write_q, _ = ep
        write_q.put(data)
        return len(data)

    def disconnect_named_pipe(self, handle: int) -> None:
        with self._lock:
            self.disconnected_handles.append(handle)
            ep = self._endpoints.get(handle)
        if ep is not None:
            _, write_q, _ = ep
            write_q.put(None)

    def close_handle(self, handle: int) -> None:
        with self._lock:
            self.closed_handles.append(handle)
            ep = self._endpoints.pop(handle, None)
        if ep is not None:
            _, write_q, _ = ep
            write_q.put(None)


def test_profile_hash_and_windows_pipe_name_formatting() -> None:
    h1 = compute_profile_hash("profile-ap-01")
    h2 = compute_profile_hash("profile-ap-01")
    h3 = compute_profile_hash("profile-ap-02")
    assert len(h1) == 16
    assert h1 == h2
    assert h1 != h3

    pipe = format_windows_pipe_name("profile-ap-01")
    assert pipe == f"{WINDOWS_PIPE_PREFIX}{h1}"
    assert is_windows_pipe_name(pipe) is True
    assert validate_windows_pipe_name(pipe) == pipe

    with pytest.raises(ValueError, match="non-empty"):
        compute_profile_hash("   ")


@pytest.mark.parametrize(
    "bad_pipe",
    [
        "/tmp/not-a-pipe.sock",
        r"\\.\pipe\..\escape",
        r"\\.\pipe\bad/slash",
        r"\\.\pipe\bad space",
        r"\\.\pipe\",",
        r"\\remote-host\pipe\openadapt-runner-1234",
    ],
)
def test_validate_windows_pipe_name_rejects_unsafe_paths(bad_pipe: str) -> None:
    with pytest.raises(ValueError):
        validate_windows_pipe_name(bad_pipe)


def test_windows_owner_only_sddl_builder() -> None:
    assert build_windows_owner_only_sddl() == "D:(A;;GA;;;OW)"
    assert WINDOWS_OWNER_ONLY_SDDL == "D:(A;;GA;;;OW)"

    sid = "S-1-5-21-3623811015-3361044348-30300820-1013"
    assert build_windows_owner_only_sddl(sid) == f"D:(A;;GA;;;{sid})"

    with pytest.raises(ValueError, match="invalid Windows SID"):
        build_windows_owner_only_sddl("S-1-5-21)(A;;GA;;;WD")

    with pytest.raises(ValueError, match="explicit DACL"):
        WindowsNamedPipeListener(
            format_windows_pipe_name("prof-1"),
            sddl="INVALID_SDDL",
        )


def test_default_control_endpoint_by_platform() -> None:
    win_ep = default_control_endpoint("workstation-a", platform="win32")
    assert isinstance(win_ep, str)
    assert win_ep.startswith(WINDOWS_PIPE_PREFIX)

    short_dir = Path("/tmp/oa-ctl")
    posix_ep = default_control_endpoint(
        "workstation-a",
        runtime_dir=short_dir,
        platform="darwin",
    )
    assert isinstance(posix_ep, Path)
    assert posix_ep.parent == short_dir
    assert posix_ep.name.endswith(".sock")


def test_validate_unix_socket_path_enforces_sun_path_limit() -> None:
    too_long = Path("/tmp/" + ("a" * 120) + ".sock")
    with pytest.raises(ValueError, match="103 bytes"):
        validate_unix_socket_path(too_long)


def test_factory_selects_transport_by_endpoint() -> None:
    pipe = format_windows_pipe_name("prof-win")
    backend = _InMemoryWin32PipeBackend()
    listener = create_control_listener(pipe, win32_backend=backend)
    connector = create_control_connector(pipe, win32_backend=backend)
    assert isinstance(listener, WindowsNamedPipeListener)
    assert isinstance(connector, WindowsNamedPipeConnector)
    assert listener.transport_kind == "windows_named_pipe"
    assert connector.transport_kind == "windows_named_pipe"

    unix_listener = create_control_listener(Path("/tmp/oa-test-ctl.sock"))
    unix_connector = create_control_connector(Path("/tmp/oa-test-ctl.sock"))
    assert unix_listener.transport_kind == "unix_socket"
    assert unix_connector.transport_kind == "unix_socket"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX AF_UNIX permissions test")
def test_unix_socket_control_server_roundtrip_and_permissions() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime(profile_id="prof-posix", profile_revision=2)

    with tempfile.TemporaryDirectory(prefix="oa_tr_") as tmpdir:
        sock_dir = Path(tmpdir) / "ctl"
        sock_path = sock_dir / "runner.sock"
        with LocalControlServer(sock_path, key, runtime) as server:
            assert server.transport_kind == "unix_socket"
            assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o600

            client = LocalControlClient(sock_path, key)
            assert client.transport_kind == "unix_socket"
            resp = client.status()
            assert resp["ok"] is True
            assert resp["data"]["state"] == "idle"


def test_windows_named_pipe_control_server_end_to_end_with_owner_acl() -> None:
    pipe_name = format_windows_pipe_name("enterprise-win-01")
    backend = _InMemoryWin32PipeBackend()
    key = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime(
        profile_id="enterprise-win-01", profile_revision=4
    )
    runtime.begin_mutation("op-win-1")

    listener = WindowsNamedPipeListener(
        pipe_name,
        sddl=build_windows_owner_only_sddl(),
        backend=backend,
    )
    connector = WindowsNamedPipeConnector(pipe_name, backend=backend)

    with LocalControlServer(pipe_name, key, runtime, listener=listener) as server:
        assert server.transport_kind == "windows_named_pipe"
        assert len(backend.created_pipes) >= 1
        first_call = backend.created_pipes[0]
        assert first_call["pipe_name"] == pipe_name
        assert first_call["sddl"] == "D:(A;;GA;;;OW)"
        assert first_call["first_instance"] is True

        # Wrong HMAC secret must be rejected cleanly over the pipe.
        bad_client = LocalControlClient(pipe_name, wrong_key, connector=connector)
        assert bad_client.transport_kind == "windows_named_pipe"
        bad_resp = bad_client.status()
        assert bad_resp["ok"] is False
        assert bad_resp["error_code"] == "unauthorized"

        # Authenticated status + diagnostics + panic_stop over the named pipe.
        good_client = LocalControlClient(pipe_name, key, connector=connector)
        status_resp = good_client.status()
        assert status_resp["ok"] is True
        assert status_resp["data"]["state"] == "writing"

        diag_resp = good_client.diagnostics()
        assert diag_resp["ok"] is True
        assert diag_resp["data"]["profile_id"] == "enterprise-win-01"
        assert diag_resp["data"]["profile_revision"] == 4

        panic_resp = good_client.panic_stop()
        assert panic_resp["ok"] is True
        assert panic_resp["data"]["panic_latched"] is True
        assert panic_resp["data"]["reconciliation_required_ops"] == ["op-win-1"]
        assert runtime.reconciliation_required_ops() == ("op-win-1",)

    assert len(backend.closed_handles) > 0
    assert len(backend.disconnected_handles) > 0


@pytest.mark.skipif(sys.platform == "win32", reason="Non-Windows guard check")
def test_ctypes_win32_backend_fails_closed_on_non_windows() -> None:
    with pytest.raises(LocalControlTransportError) as exc_info:
        CtypesWin32PipeBackend()
    assert exc_info.value.error_code == "unsupported_platform"
