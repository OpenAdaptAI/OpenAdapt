"""socket_server -- the loopback TCP wire the tray connects to.

The tray (:mod:`openadapt_tray.ipc`) is a socket CLIENT. It reads
``~/.openadapt/desktop_ipc.json`` = ``{host, port, token}`` and dials a loopback
TCP server, sending newline-delimited JSON ``IPCMessage`` frames
``{type, data, token}`` (tray→desktop commands) and receiving the same shape
(desktop→tray events). This module is the missing SERVER (review 2.1 P0-1).

Contract (spec 3d, matched to the tray's ``ipc.py`` EXACTLY):
    * bind ``127.0.0.1:<ephemeral>``; write the versioned discovery file on
      startup with a fresh per-session token;
    * accept frames ``{"type": <str>, "data": {...}, "token": <str>}``;
    * reject any frame whose ``token`` != the session token (loopback-only is not
      enough -- any local process could connect);
    * dispatch command ``type``\\ s to engine actions via the shared
      :class:`~engine.dispatch.EngineDispatcher` (same dispatcher the Tauri
      stdin/stdout wire uses, so the two never drift);
    * stream engine events back as ``{"type", "data"}`` only to clients that
      have sent at least one frame carrying the session token. A connection
      that never authenticates receives no broadcast.

Only the events the tray's ``IPCMessageType`` enum knows are forwarded; other
dispatcher events (``replay_progress``/``log_line``/``open_window`` ...) are
dropped so the tray's ``IPCMessage.from_json`` never rejects an unknown type.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import tempfile
import threading
from pathlib import Path

from loguru import logger

from openadapt_desktop.config import EngineConfig
from openadapt_desktop.dispatch import EngineDispatcher, EngineServices

# Discovery file the tray reads (tray ipc.py: DEFAULT_DISCOVERY_PATH).
DEFAULT_DISCOVERY_PATH = Path.home() / ".openadapt" / "desktop_ipc.json"
IPC_PROTOCOL_VERSION = 1

# Commands the tray may send (its IPCMessageType command members). A strict
# subset of the frontend CMD catalog; all resolve to dispatcher commands.
_TRAY_COMMANDS = frozenset(
    {
        "start_recording",
        "stop_recording",
        "get_status",
        "open_workflow_library",
        "open_teach",
        "pause_sync",
        "resume_sync",
    }
)

# Local coding-agent coach. Same loopback socket as the tray, different
# vocabulary: coach events are never forwarded to tray clients.
_LOCAL_AGENT_COMMANDS = frozenset({"set_coach", "get_coach", "clear_coach"})

# The person's own agent can set up Check it: read what OpenAdapt filled in
# from the recording, answer the record-check and values questions, and run
# the practice item and drills (the practice save still waits for a person in
# the window). Approving is not here: only a person approves, in the window.
# Every answer that arrives here is recorded as the agent's.
_SETUP_AGENT_COMMANDS = frozenset(
    {"get_workflows", "get_check_setup", "answer_check_setup", "run_check_cases"}
)

# The person's own agent can propose a run: a named workflow with exact values,
# or the text of something the person said. Both only leave a proposal for the
# person to open in the window. Listing and dismissing proposals stay on the
# window's wire, so one local program can't read or clear another's.
_INTENT_AGENT_COMMANDS = frozenset({"invoke_workflow", "propose_voice_command"})
_SOCKET_COMMANDS = (
    _TRAY_COMMANDS | _LOCAL_AGENT_COMMANDS | _SETUP_AGENT_COMMANDS | _INTENT_AGENT_COMMANDS
)

# Events the tray's IPCMessageType enum can decode. Anything else is dropped
# before forwarding so the tray never hits a from_json ValueError.
_TRAY_EVENTS = frozenset(
    {
        "recording_started",
        "recording_stopped",
        "recording_error",
        "status_update",
        "compile_progress",
        "sync_state",
        "break_count",
    }
)


class DesktopSocketServer:
    """A loopback JSON-lines TCP server bridging the tray to the engine.

    Args:
        config: Engine configuration.
        host: Loopback host to bind (always ``127.0.0.1``).
        discovery_path: Where to write ``{host, port, token}``.
        token: Per-session shared token (generated when omitted).
        dispatcher: Injected dispatcher (built from ``config`` otherwise).
        dispatch_lock: Lock shared with the Tauri IPC handler when the
            dispatcher is shared.
        services: Injected engine services for the built dispatcher.
    """

    def __init__(
        self,
        config: EngineConfig,
        *,
        host: str = "127.0.0.1",
        discovery_path: Path | None = None,
        token: str | None = None,
        dispatcher: EngineDispatcher | None = None,
        dispatch_lock: threading.RLock | None = None,
        services: EngineServices | None = None,
    ) -> None:
        self.config = config
        self.host = host
        self.discovery_path = discovery_path or DEFAULT_DISCOVERY_PATH
        self.token = token or secrets.token_urlsafe(24)
        self._upstream_emit = dispatcher.emit if dispatcher is not None else None
        self.dispatcher = dispatcher or EngineDispatcher(
            config, services=services, emit=self._broadcast
        )
        self._dispatch_lock = dispatch_lock or threading.RLock()
        if dispatcher is not None:
            # One dispatcher owns both local wires. Preserve its Tauri event
            # sink and add the tray broadcaster as a filtered second sink.
            self.dispatcher.emit = self._fanout
        self._server: socket.socket | None = None
        self._clients: list[socket.socket] = []
        # Connections that have sent a frame with the session token. Only
        # these receive broadcast engine events.
        self._authenticated: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._accept_thread: threading.Thread | None = None
        self._running = False
        self.port: int | None = None

    # ------------------------------------------------------------- lifecycle

    def start(self) -> int:
        """Bind, write the discovery file, and start accepting connections.

        Returns:
            The bound ephemeral port.
        """
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind((self.host, 0))  # ephemeral port
        self._server.listen(8)
        port = int(self._server.getsockname()[1])
        self.port = port
        self._running = True
        self._write_discovery()
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        logger.info("Desktop IPC socket server on {h}:{p}", h=self.host, p=port)
        return port

    def stop(self) -> None:
        """Stop accepting, close clients, and remove the discovery file."""
        self._running = False
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
            self._authenticated.clear()
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        try:
            if self.discovery_path.exists():
                self.discovery_path.unlink()
        except OSError:
            pass
        if self._upstream_emit is not None:
            self.dispatcher.emit = self._upstream_emit

    def _write_discovery(self) -> None:
        self.discovery_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "protocol_version": IPC_PROTOCOL_VERSION,
            "host": self.host,
            "port": self.port,
            "token": self.token,
        }
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.discovery_path.parent),
            prefix=".discovery-",
            suffix=".tmp",
        )
        tmp = Path(tmp_name)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
            fd = -1
            with handle:
                handle.write(json.dumps(payload))
                handle.flush()
            os.replace(tmp, self.discovery_path)
        except Exception:
            if fd >= 0:
                os.close(fd)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------- accept/recv

    def _accept_loop(self) -> None:
        while self._running and self._server is not None:
            try:
                conn, _addr = self._server.accept()
            except OSError:
                break
            with self._clients_lock:
                self._clients.append(conn)
            threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()

    def _client_loop(self, conn: socket.socket) -> None:
        buffer = ""
        try:
            while self._running:
                data = conn.recv(4096)
                if not data:
                    break
                buffer += data.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    if line.strip():
                        self._handle_frame(conn, line)
        except OSError:
            pass
        finally:
            self._forget(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _handle_frame(self, conn: socket.socket, line: str) -> None:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("Tray sent invalid JSON; ignoring")
            return
        if not isinstance(frame, dict):
            return
        if frame.get("token") != self.token:
            logger.warning("Tray frame rejected: bad/missing session token")
            self._send(conn, "recording_error", {"error": "unauthorized"})
            return
        # Subscribe before dispatch so events the first command emits reach it.
        with self._clients_lock:
            if conn in self._clients:
                self._authenticated.add(conn)
        cmd = frame.get("type")
        if cmd not in _SOCKET_COMMANDS:
            logger.warning("Tray sent unsupported command: {c}", c=cmd)
            return
        params = dict(frame.get("data") or {})
        if cmd == "answer_check_setup":
            # A socket caller is never the person at the window.
            params["answered_by"] = "agent"
        if cmd in _INTENT_AGENT_COMMANDS:
            params["requested_by"] = "agent"
        try:
            with self._dispatch_lock:
                result = self.dispatcher.dispatch(cmd, params)
        except Exception as exc:
            logger.exception("Tray command {c} failed", c=cmd)
            self._send(conn, "recording_error", {"error": str(exc)})
            return
        # get_status has no natural event emission -- echo it as status_update
        # so the tray (which only renders events) updates immediately.
        if cmd == "get_status" and result is not None:
            self._send(conn, "status_update", self._tray_event_data("status_update", result))
        # Coach replies stay on this connection. Never broadcast hint text
        # to a tray client that cannot decode the type.
        if cmd in _LOCAL_AGENT_COMMANDS and result is not None:
            self._send(conn, "coach", result)
        if cmd in _SETUP_AGENT_COMMANDS:
            self._send(conn, "check_setup", {"cmd": cmd, "result": result})
        if cmd in _INTENT_AGENT_COMMANDS:
            self._send(conn, "intent_proposal", {"cmd": cmd, "result": result})

    # ------------------------------------------------------------- send/emit

    def _fanout(self, event: str, data: dict) -> None:
        """Send one dispatcher event to Tauri and, when supported, the tray."""
        if self._upstream_emit is not None:
            self._upstream_emit(event, data)
        self._broadcast(event, data)

    @staticmethod
    def _tray_event_data(event: str, data: dict) -> dict:
        """Add compatibility fields used by the current tray state handlers."""
        payload = dict(data)
        capture_id = payload.get("capture_id")
        if capture_id is not None and not payload.get("name"):
            payload["name"] = capture_id
        if event == "status_update":
            if payload.get("recording"):
                payload["state"] = "RECORDING"
            else:
                payload["state"] = "IDLE"
        elif event == "compile_progress":
            payload["done"] = payload.get("state") in {
                "compiled",
                "failed",
                "review_failed",
            }
        return payload

    def _broadcast(self, event: str, data: dict) -> None:
        """Emit an engine event to every authenticated client (filtered)."""
        if event not in _TRAY_EVENTS:
            return
        tray_data = self._tray_event_data(event, data)
        with self._clients_lock:
            clients = list(self._authenticated)
        for conn in clients:
            self._send(conn, event, tray_data)

    def _send(self, conn: socket.socket, event: str, data: dict) -> None:
        frame = json.dumps({"type": event, "data": data}) + "\n"
        try:
            with self._send_lock:
                conn.sendall(frame.encode("utf-8"))
        except OSError:
            self._forget(conn)

    def _forget(self, conn: socket.socket) -> None:
        with self._clients_lock:
            if conn in self._clients:
                self._clients.remove(conn)
            self._authenticated.discard(conn)
