"""`openadapt trust init` with nobody at the keyboard never waits on a keystore.

A coding agent or CI job runs `openadapt trust init` without a terminal. The
macOS Keychain could open a prompt there and hang for minutes, so
`--storage auto` writes the 0600 key file without touching the keystore.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Optional

import pytest
from click.testing import CliRunner

from openadapt import cli, trust_init
from openadapt.trust_init import (
    PRIVATE_KEY_FILENAME,
    init_trust_key,
    interactive_session,
)


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _HangingKeyStore:
    """A keystore whose every call would block on a prompt."""

    name = "hanging-keychain"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def is_available(self) -> bool:
        self.calls.append("is_available")
        return True

    def store(self, account: str, secret: str) -> None:
        self.calls.append("store")
        raise AssertionError("a non-interactive trust init touched the keystore")

    def load(self, account: str) -> Optional[str]:
        return None


def test_a_pipe_on_stdin_is_not_interactive() -> None:
    assert interactive_session(env={}, stdin=io.StringIO()) is False
    assert interactive_session(env={}, stdin=None) in (True, False)
    assert interactive_session(env={}, stdin=_Tty()) is True


@pytest.mark.parametrize("name", ["CI", "OPENADAPT_NONINTERACTIVE"])
def test_a_headless_variable_wins_over_a_terminal(name: str) -> None:
    assert interactive_session(env={name: "true"}, stdin=_Tty()) is False
    assert interactive_session(env={name: "0"}, stdin=_Tty()) is True


def test_auto_without_a_person_writes_the_file_and_skips_the_keystore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _HangingKeyStore()
    monkeypatch.setattr(trust_init, "_select_os_keystore", lambda *a, **k: store)
    result = init_trust_key(
        key_dir=tmp_path / "trust", storage="auto", interactive=False
    )
    assert store.calls == []
    assert result.storage_backend == "file"
    key = tmp_path / "trust" / PRIVATE_KEY_FILENAME
    assert result.private_key_path == str(key)
    assert key.stat().st_mode & 0o777 == 0o600


def test_auto_with_a_person_still_uses_the_keystore(tmp_path: Path) -> None:
    class _Store(_HangingKeyStore):
        def store(self, account: str, secret: str) -> None:
            self.calls.append("store")

    store = _Store()
    result = init_trust_key(
        key_dir=tmp_path / "trust", storage="auto", keystore=store, interactive=True
    )
    assert "store" in store.calls
    assert result.storage_backend == "hanging-keychain"


def test_cli_without_a_terminal_prints_the_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trust_init, "_select_os_keystore", lambda *a, **k: _HangingKeyStore()
    )
    key_dir = tmp_path / "trust"
    # CliRunner's stdin is not a terminal, as under an agent or in CI.
    res = CliRunner().invoke(cli.main, ["trust", "init", "--key-dir", str(key_dir)])
    assert res.exit_code == 0, res.output
    assert "Storage:     file" in res.output
    assert f"Private key: {key_dir.resolve() / PRIVATE_KEY_FILENAME}" in res.output
    assert "No terminal to answer a keystore prompt" in res.output
    meta = json.loads((key_dir / "trust.json").read_text())
    assert meta["storage_backend"] == "file"
