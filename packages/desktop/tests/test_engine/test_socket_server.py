"""Tests for the tray-facing loopback socket server + discovery file (P0-1)."""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path

import pytest

from openadapt_desktop.config import EngineConfig
from openadapt_desktop.socket_server import IPC_PROTOCOL_VERSION, DesktopSocketServer


@pytest.fixture
def server(tmp_path: Path):
    config = EngineConfig(data_dir=tmp_path / ".openadapt", log_level="WARNING")
    disc = tmp_path / "desktop_ipc.json"
    srv = DesktopSocketServer(config, discovery_path=disc)
    srv.start()
    yield srv
    srv.stop()


def _connect(server: DesktopSocketServer) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(5.0)
    s.connect((server.host, server.port))
    return s


def _read_frame(sock: socket.socket) -> dict:
    buf = ""
    deadline = time.time() + 5.0
    while "\n" not in buf and time.time() < deadline:
        buf += sock.recv(4096).decode("utf-8")
    return json.loads(buf.split("\n", 1)[0])


def _send_frame(sock: socket.socket, token: str) -> None:
    frame = {"type": "get_status", "data": {}, "token": token}
    sock.sendall((json.dumps(frame) + "\n").encode())


def _connect_authenticated(server: DesktopSocketServer) -> socket.socket:
    """Connect and send one frame with the session token, as the tray does."""
    sock = _connect(server)
    _send_frame(sock, server.token)
    assert _read_frame(sock)["type"] == "status_update"
    return sock


def _receives_nothing(sock: socket.socket) -> bool:
    sock.settimeout(0.3)
    try:
        return sock.recv(4096) == b""
    except TimeoutError:
        return True


class TestDiscoveryFile:
    def test_discovery_file_shape(self, server) -> None:
        """The tray reads the versioned endpoint and token from discovery."""
        data = json.loads(server.discovery_path.read_text())
        assert data["protocol_version"] == IPC_PROTOCOL_VERSION
        assert data["host"] == "127.0.0.1"
        assert data["port"] == server.port
        assert data["token"] == server.token
        assert isinstance(data["token"], str) and len(data["token"]) >= 16

    def test_discovery_file_removed_on_stop(self, tmp_path: Path) -> None:
        config = EngineConfig(data_dir=tmp_path / ".openadapt", log_level="WARNING")
        disc = tmp_path / "d.json"
        srv = DesktopSocketServer(config, discovery_path=disc)
        srv.start()
        assert disc.exists()
        srv.stop()
        assert not disc.exists()


class TestCommandDispatch:
    def test_get_status_returns_status_update_event(self, server) -> None:
        """A tray get_status command streams back a status_update event."""
        sock = _connect(server)
        try:
            frame = {"type": "get_status", "data": {}, "token": server.token}
            sock.sendall((json.dumps(frame) + "\n").encode())
            event = _read_frame(sock)
        finally:
            sock.close()
        assert event["type"] == "status_update"
        assert "recording" in event["data"]
        assert event["data"]["state"] == "IDLE"

    def test_bad_token_rejected(self, server) -> None:
        """A frame with the wrong session token is rejected as unauthorized."""
        sock = _connect(server)
        try:
            frame = {"type": "get_status", "data": {}, "token": "wrong"}
            sock.sendall((json.dumps(frame) + "\n").encode())
            event = _read_frame(sock)
        finally:
            sock.close()
        assert event["type"] == "recording_error"
        assert event["data"]["error"] == "unauthorized"

    def test_engine_event_broadcast_to_client(self, server) -> None:
        """A tray-known engine event is streamed to the connected client."""
        sock = _connect_authenticated(server)
        try:
            server._broadcast("sync_state", {"state": "pushing", "queued": 1})
            event = _read_frame(sock)
        finally:
            sock.close()
        assert event["type"] == "sync_state"
        assert event["data"]["state"] == "pushing"

    @pytest.mark.parametrize("state", ["compiled", "failed", "review_failed"])
    def test_compile_terminal_states_use_the_current_tray_contract(
        self, server, state: str
    ) -> None:
        sock = _connect_authenticated(server)
        try:
            server._broadcast(
                "compile_progress",
                {"state": state, "capture_id": "capture-1"},
            )
            event = _read_frame(sock)
        finally:
            sock.close()
        assert event["data"]["done"] is True
        assert event["data"]["name"] == "capture-1"

    def test_recording_started_preserves_capture_identity_for_tray(self, server) -> None:
        sock = _connect_authenticated(server)
        try:
            server._broadcast("recording_started", {"capture_id": "capture-1"})
            event = _read_frame(sock)
        finally:
            sock.close()
        assert event["data"] == {"capture_id": "capture-1", "name": "capture-1"}

    def test_unauthenticated_clients_receive_no_broadcast(self, server) -> None:
        """Only a client that sent the session token gets engine events."""
        silent = _connect(server)
        wrong = _connect(server)
        try:
            _send_frame(wrong, "wrong")
            assert _read_frame(wrong)["data"]["error"] == "unauthorized"
            authed = _connect_authenticated(server)
            try:
                server._broadcast("sync_state", {"state": "pushing", "queued": 1})
                assert _read_frame(authed)["type"] == "sync_state"
            finally:
                authed.close()
            assert _receives_nothing(silent)
            assert _receives_nothing(wrong)
        finally:
            silent.close()
            wrong.close()

    def test_injected_dispatcher_fans_out_without_sending_unknown_tray_events(
        self, tmp_path: Path
    ) -> None:
        class FakeDispatcher:
            def __init__(self) -> None:
                self.events: list[tuple[str, dict]] = []
                self.emit = lambda event, data: self.events.append((event, data))

            def dispatch(self, _cmd: str, _params: dict) -> dict:
                return {"recording": False}

        config = EngineConfig(data_dir=tmp_path / ".openadapt", log_level="WARNING")
        dispatcher = FakeDispatcher()
        original_emit = dispatcher.emit
        srv = DesktopSocketServer(
            config,
            discovery_path=tmp_path / "desktop_ipc.json",
            dispatcher=dispatcher,  # type: ignore[arg-type]
        )
        assert srv.dispatcher is dispatcher

        dispatcher.emit("open_window", {"view": "workflow_library"})
        assert dispatcher.events == [("open_window", {"view": "workflow_library"})]

        srv.stop()
        assert dispatcher.emit is original_emit

    def test_non_tray_events_are_filtered(self, server) -> None:
        """Events the tray enum can't decode are never forwarded."""
        from openadapt_desktop.socket_server import _TRAY_EVENTS

        # replay_progress / log_line / open_window are not tray vocabulary.
        assert "replay_progress" not in _TRAY_EVENTS
        assert "log_line" not in _TRAY_EVENTS
        assert "open_window" not in _TRAY_EVENTS
        assert "coach" not in _TRAY_EVENTS
        # Broadcasting one with no client connected must not raise.
        server._broadcast("replay_progress", {"state": "running"})
