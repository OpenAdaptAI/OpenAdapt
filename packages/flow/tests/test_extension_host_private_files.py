"""The Chrome extension's native host writes owner-only files.

Extension evidence and co-pilot pause state can hold page values from a
signed-in session. The host runs with a 077 umask, like the Desktop engine, so
another local account cannot read what it writes, whatever umask Chrome
started it with.
"""

from __future__ import annotations

import json
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path

import pytest

HOST = (
    Path(__file__).resolve().parents[1]
    / "chrome_extension"
    / "native_host"
    / "openadapt_extension_host.py"
)


def _frame(message: dict) -> bytes:
    raw = json.dumps(message).encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permission bits")
def test_host_writes_owner_only_files_under_a_permissive_umask(tmp_path: Path) -> None:
    recording = tmp_path / "fresh" / "recording"
    evidence = {
        "schema": "openadapt.extension-evidence/1",
        "kind": "target",
        "event": "input",
        "tag": "input",
        "path": "input#applicant",
        "in_shadow": False,
        "closed_shadow": False,
        "frame_url": "https://portal.example.com/quote",
        "frame_origin": "https://portal.example.com",
        "is_iframe": False,
        "cross_origin_parent": False,
        "frame": {"tab_id": 7, "frame_id": 0, "origin": "https://portal.example.com"},
        "secret_field": False,
        "value": "Jane Doe",
        "seq": 1,
        "t_ms": 1700000000000,
    }
    stdin = _frame(
        {
            "type": "EXTENSION_EVIDENCE",
            "schema": "openadapt.extension-evidence/1",
            "evidence": evidence,
        }
    ) + _frame({"type": "COPILOT_AUTH_PAUSED", "tab_id": 9, "kind": "mfa"})

    previous = os.umask(0o022)  # the common default; the child inherits it
    try:
        proc = subprocess.run(
            [sys.executable, str(HOST), "--recording", str(recording)],
            input=stdin,
            capture_output=True,
            timeout=30,
            check=False,
        )
    finally:
        os.umask(previous)

    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    written = sorted(p for p in recording.iterdir() if p.is_file())
    names = {p.name for p in written}
    assert {"extension_evidence.jsonl", "copilot_auth_state.json"} <= names
    for path in written:
        assert _mode(path) == 0o600, f"{path.name} is {oct(_mode(path))}"
    # Folders the host created for a recording that did not exist yet.
    assert _mode(recording) == 0o700
    assert _mode(recording.parent) == 0o700
