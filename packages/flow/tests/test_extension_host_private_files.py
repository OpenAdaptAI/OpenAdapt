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


def _evidence(seq: int, value: str) -> dict:
    return {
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
        "value": value,
        "seq": seq,
        "t_ms": 1700000000000 + seq,
    }


def _evidence_message(seq: int, value: str) -> bytes:
    return _frame(
        {
            "type": "EXTENSION_EVIDENCE",
            "schema": "openadapt.extension-evidence/1",
            "evidence": _evidence(seq, value),
        }
    )


def _run_host(recording: Path, stdin: bytes) -> None:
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


posix_only = pytest.mark.skipif(
    os.name == "nt", reason="Windows has no POSIX permission bits"
)


@posix_only
def test_host_writes_owner_only_files_under_a_permissive_umask(tmp_path: Path) -> None:
    recording = tmp_path / "fresh" / "recording"
    _run_host(
        recording,
        _evidence_message(1, "Jane Doe")
        + _frame({"type": "COPILOT_AUTH_PAUSED", "tab_id": 9, "kind": "mfa"}),
    )

    written = sorted(p for p in recording.iterdir() if p.is_file())
    names = {p.name for p in written}
    assert {"extension_evidence.jsonl", "copilot_auth_state.json"} <= names
    for path in written:
        assert _mode(path) == 0o600, f"{path.name} is {oct(_mode(path))}"
    # Folders the host created for a recording that did not exist yet.
    assert _mode(recording) == 0o700
    assert _mode(recording.parent) == 0o700


@posix_only
def test_reconnect_tightens_an_existing_world_readable_evidence_file(
    tmp_path: Path,
) -> None:
    recording = tmp_path / "recording"
    _run_host(recording, _evidence_message(1, "first value"))
    evidence = recording / "extension_evidence.jsonl"
    evidence.chmod(0o644)  # a file written before the host set its umask

    _run_host(recording, _evidence_message(2, "second value"))

    assert _mode(evidence) == 0o600
    lines = [json.loads(line) for line in evidence.read_text().splitlines()]
    assert lines[0]["events"] == 2
    assert [row["seq"] for row in lines[1:]] == [1, 2]
    assert [row["value"] for row in lines[1:]] == ["first value", "second value"]
    assert sorted(p.name for p in recording.iterdir()) == ["extension_evidence.jsonl"]
