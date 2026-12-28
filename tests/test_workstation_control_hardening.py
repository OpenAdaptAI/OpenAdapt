"""Hardening tests for openadapt.workstation_control (P0/P1 fixes)."""

from __future__ import annotations

import json
import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from openadapt.workstation_control import (
    ControlChannelError,
    LocalControlClient,
    LocalControlServer,
    WorkstationControlRuntime,
)


def _raw_exchange(
    sock_path: Path, request_payload: dict[str, object]
) -> dict[str, object]:
    """Connect directly over AF_UNIX, read challenge, send raw request, read reply."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3.0)
        conn.connect(str(sock_path))
        challenge_buf = bytearray()
        while b"\n" not in challenge_buf:
            chunk = conn.recv(4096)
            assert chunk, "server closed before challenge"
            challenge_buf.extend(chunk)

        wire = (
            json.dumps(request_payload, separators=(",", ":")).encode("utf-8") + b"\n"
        )
        conn.sendall(wire)

        reply_buf = bytearray()
        while b"\n" not in reply_buf:
            chunk = conn.recv(4096)
            assert chunk, "server closed before reply"
            reply_buf.extend(chunk)
        return json.loads(reply_buf.split(b"\n", 1)[0].decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. P0-5: Non-ASCII / malformed MAC does NOT crash the accept loop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_mac",
    [
        "é",
        "é" * 64,
        "A" * 64,  # uppercase hex rejected
        "a" * 63,  # too short
        "a" * 65,  # too long
        "a" * 64 + "\n",  # trailing newline
        "g" * 64,  # non-hex ASCII
        12345,  # non-string
    ],
)
def test_malformed_or_non_ascii_mac_does_not_kill_server(bad_mac: object) -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime()

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, key, runtime):
            resp = _raw_exchange(
                sock_path,
                {
                    "type": "request",
                    "command": "status",
                    "args": {},
                    "mac": bad_mac,
                },
            )
            assert resp["ok"] is False
            assert resp["error_code"] == "unauthorized"

            # Subsequent valid authenticated requests must continue succeeding
            client = LocalControlClient(sock_path, key)
            ok_resp = client.status()
            assert ok_resp["ok"] is True
            assert ok_resp["data"]["state"] == "idle"


# ---------------------------------------------------------------------------
# 2. P0-5: Slow/silent & trickle-byte clients NEVER block panic_stop
# ---------------------------------------------------------------------------


def test_slow_silent_client_does_not_block_concurrent_panic_stop() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime()

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(
            sock_path,
            key,
            runtime,
            client_timeout_seconds=4.0,
            max_workers=8,
        ):
            # Open a silent client that connects and holds the socket without replying
            silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                silent.connect(str(sock_path))
                silent.settimeout(2.0)
                # Read challenge so server is blocked waiting on client request
                challenge = silent.recv(4096)
                assert b"challenge" in challenge

                client = LocalControlClient(sock_path, key, timeout_seconds=2.0)
                t0 = time.monotonic()
                panic_resp = client.panic_stop()
                elapsed = time.monotonic() - t0

                assert panic_resp["ok"] is True
                assert panic_resp["data"]["panic_latched"] is True
                assert elapsed < 1.0, (
                    f"panic_stop took {elapsed:.3f}s behind slow client"
                )
            finally:
                silent.close()


def test_trickle_byte_client_enforces_wall_clock_deadline() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime()

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(
            sock_path,
            key,
            runtime,
            client_timeout_seconds=0.35,
            max_workers=4,
        ):
            trickle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                trickle.connect(str(sock_path))
                trickle.settimeout(1.0)
                assert b"challenge" in trickle.recv(4096)

                # Send 1 byte every 50ms without newline; must be cut off near 0.35s
                t0 = time.monotonic()
                disconnected = False
                for _ in range(30):
                    try:
                        trickle.sendall(b"{")
                    except OSError:
                        disconnected = True
                        break
                    time.sleep(0.05)
                # Wait briefly for peer EOF if last sendall was buffered locally
                if not disconnected:
                    trickle.settimeout(0.5)
                    try:
                        data = trickle.recv(16)
                        disconnected = data == b""
                    except OSError:
                        disconnected = True
                elapsed = time.monotonic() - t0
                assert disconnected, "trickle client was not disconnected at deadline"
                assert elapsed < 1.5
            finally:
                trickle.close()


# ---------------------------------------------------------------------------
# 3. Callback containment & panic_stop abort_completed accuracy
# ---------------------------------------------------------------------------


def test_failed_panic_abort_callback_reports_abort_completed_false() -> None:
    key = secrets.token_bytes(32)

    def failing_abort() -> None:
        raise RuntimeError("hardware relay disconnect failed")

    runtime = WorkstationControlRuntime(on_panic_abort=failing_abort)

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, key, runtime):
            client = LocalControlClient(sock_path, key)
            resp = client.panic_stop()
            assert resp["ok"] is True
            assert resp["data"]["panic_latched"] is True
            assert resp["data"]["abort_completed"] is False
            assert resp["data"]["state"] == "panic_stopped"

            diag = client.diagnostics()
            assert diag["ok"] is True
            assert diag["data"]["last_error_code"] == "panic_abort_callback_error"


def test_timed_out_panic_abort_callback_reports_abort_completed_false() -> None:
    release = threading.Event()

    def slow_abort() -> None:
        release.wait(timeout=5.0)

    runtime = WorkstationControlRuntime(
        on_panic_abort=slow_abort,
        abort_timeout_seconds=0.1,
    )
    try:
        result = runtime.handle_command("panic_stop", {})
        assert result["panic_latched"] is True
        assert result["abort_completed"] is False
    finally:
        release.set()


def test_enroll_and_rotate_callback_exceptions_are_contained() -> None:
    key = secrets.token_bytes(32)

    def bad_enroll(_args: object) -> dict[str, object]:
        raise ValueError("enrollment backend unreachable")

    def bad_rotate(_args: object) -> dict[str, object]:
        raise RuntimeError("key rotation failure")

    runtime = WorkstationControlRuntime(on_enroll=bad_enroll, on_rotate=bad_rotate)

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, key, runtime):
            client = LocalControlClient(sock_path, key)

            enroll_resp = client.enroll({"profile_id": "p1"})
            assert enroll_resp["ok"] is False
            assert enroll_resp["error_code"] == "enroll_callback_error"

            rotate_resp = client.rotate({})
            assert rotate_resp["ok"] is False
            assert rotate_resp["error_code"] == "rotate_callback_error"

            # Server remains alive and responsive
            st = client.status()
            assert st["ok"] is True
            assert st["data"]["state"] == "idle"


# ---------------------------------------------------------------------------
# 4. State machine guards & sticky reconciliation_required
# ---------------------------------------------------------------------------


def test_begin_mutation_refused_in_non_writable_states() -> None:
    runtime = WorkstationControlRuntime()

    # Allowed in idle and writing
    runtime.begin_mutation("op-1")
    runtime.begin_mutation("op-2")
    runtime.complete_mutation("op-1")
    runtime.complete_mutation("op-2")
    assert runtime.handle_command("status", {})["state"] == "idle"

    # Refused while paused
    runtime.handle_command("pause", {})
    with pytest.raises(ControlChannelError):
        runtime.begin_mutation("op-paused")

    # Resume -> allowed again
    assert runtime.handle_command("resume", {})["resumed"] is True
    runtime.begin_mutation("op-3")
    runtime.complete_mutation("op-3")

    # Refused while stopped
    runtime.handle_command("stop", {})
    with pytest.raises(ControlChannelError):
        runtime.begin_mutation("op-stopped")

    # Resume -> panic_stop with no in-flight ops -> panic_stopped -> refused
    assert runtime.handle_command("resume", {})["resumed"] is True
    panic = runtime.handle_command("panic_stop", {})
    assert panic["state"] == "panic_stopped"
    with pytest.raises(ControlChannelError):
        runtime.begin_mutation("op-panic")


def test_reconciliation_required_is_sticky_until_explicit_reconcile_operation() -> None:
    runtime = WorkstationControlRuntime()
    runtime.begin_mutation("op-42")
    panic = runtime.handle_command("panic_stop", {})
    assert panic["state"] == "reconciliation_required"
    assert runtime.mutation_status("op-42") == "reconciliation_required"

    # begin_mutation is refused while reconciliation_required
    with pytest.raises(ControlChannelError):
        runtime.begin_mutation("op-43")

    # complete_mutation MUST NOT clear a reconciliation_required operation
    runtime.complete_mutation("op-42")
    assert runtime.mutation_status("op-42") == "reconciliation_required"
    assert runtime.reconciliation_required_ops() == ("op-42",)
    assert runtime.handle_command("resume", {})["resumed"] is False

    # Explicit reconcile_operation clears it, leaving state panic_stopped until resume
    assert runtime.reconcile_operation("op-42") is True
    assert runtime.reconcile_operation("op-42") is False
    assert runtime.mutation_status("op-42") is None
    assert runtime.reconciliation_required_ops() == ()
    assert runtime.handle_command("status", {})["state"] == "panic_stopped"

    # Still refused until explicit resume clears panic latch
    with pytest.raises(ControlChannelError):
        runtime.begin_mutation("op-44")

    resumed = runtime.handle_command("resume", {})
    assert resumed["resumed"] is True
    assert resumed["state"] == "idle"
    runtime.begin_mutation("op-44")
    runtime.complete_mutation("op-44")


# ---------------------------------------------------------------------------
# 5. rotate without handler returns explicit error (never fakes rotated: true)
# ---------------------------------------------------------------------------


def test_rotate_without_handler_returns_error() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime(on_rotate=None)

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, key, runtime):
            client = LocalControlClient(sock_path, key)
            resp = client.rotate()
            assert resp["ok"] is False
            assert resp["error_code"] == "rotate_not_configured"
            assert "rotated" not in resp


# ---------------------------------------------------------------------------
# 6. Safe socket startup refuses to unlink non-socket paths
# ---------------------------------------------------------------------------


def test_server_refuses_to_unlink_regular_file_dir_or_symlink() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime()

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        base = Path(tmpdir)

        # Regular file must not be unlinked
        reg_file = base / "important.dat"
        reg_file.write_text("do not delete", encoding="utf-8")
        server_file = LocalControlServer(reg_file, key, runtime)
        with pytest.raises(ControlChannelError, match="non-socket"):
            server_file.start()
        assert reg_file.exists()
        assert reg_file.read_text(encoding="utf-8") == "do not delete"

        # Directory must not be unlinked
        existing_dir = base / "subdir"
        existing_dir.mkdir()
        server_dir = LocalControlServer(existing_dir, key, runtime)
        with pytest.raises(ControlChannelError, match="non-socket"):
            server_dir.start()
        assert existing_dir.is_dir()

        # Symlink must not be unlinked
        symlink_path = base / "ctl.link"
        symlink_path.symlink_to(reg_file)
        server_link = LocalControlServer(symlink_path, key, runtime)
        with pytest.raises(ControlChannelError, match="non-socket"):
            server_link.start()
        assert symlink_path.is_symlink()
        assert reg_file.exists()
