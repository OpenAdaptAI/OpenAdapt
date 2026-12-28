"""Every usage-stats opt-out also stops Flow's optional failure summary."""

from __future__ import annotations

from pathlib import Path

import pytest

from openadapt_flow.failure_signals import failure_signal_sharing_enabled


@pytest.fixture
def computer(monkeypatch, tmp_path: Path) -> Path:
    """A computer where nothing has been decided. Its home is ``tmp_path``."""
    for name in (
        "DO_NOT_TRACK",
        "OPENADAPT_TELEMETRY",
        "OPENADAPT_TELEMETRY_ENABLED",
        "OPENADAPT_WORKSTATION_MODE",
        "OPENADAPT_CONFIG_TOML",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENADAPT_POLICY_TOML", str(tmp_path / "policy.toml"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return tmp_path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_sharing_is_on_when_nothing_turns_it_off(computer, monkeypatch) -> None:
    assert failure_signal_sharing_enabled() is True
    # The summary goes to the control plane that asked for the run, in CI too.
    monkeypatch.setenv("CI", "true")
    assert failure_signal_sharing_enabled() is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DO_NOT_TRACK", "1"),
        ("DO_NOT_TRACK", "on"),
        ("OPENADAPT_TELEMETRY", "0"),
        ("OPENADAPT_TELEMETRY_ENABLED", "false"),
        ("OPENADAPT_WORKSTATION_MODE", "workstation-runner"),
        ("OPENADAPT_WORKSTATION_MODE", "headless_daemon"),
    ],
)
def test_the_environment_turns_it_off(computer, monkeypatch, name, value) -> None:
    monkeypatch.setenv(name, value)
    assert failure_signal_sharing_enabled() is False


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("policy.toml", '[privacy]\nusage_stats = "off"\n'),
        ("policy.toml", "not toml ["),
        ("pyproject.toml", "[tool.openadapt]\ntelemetry = false\n"),
        (".openadapt/config.toml", '[privacy]\nusage_stats = "off"\n'),
        (".openadapt/config.toml", "not toml ["),
        (".config/openadapt/telemetry.json", '{"enabled": false}'),
    ],
)
def test_a_file_turns_it_off(computer, path, text) -> None:
    _write(computer / path, text)
    assert failure_signal_sharing_enabled() is False


def test_an_explicit_yes_beats_everything_but_a_no_and_the_policy(
    computer, monkeypatch
) -> None:
    monkeypatch.setenv("OPENADAPT_WORKSTATION_MODE", "workstation-runner")
    _write(computer / ".openadapt/config.toml", '[privacy]\nusage_stats = "off"\n')
    monkeypatch.setenv("OPENADAPT_TELEMETRY", "1")
    assert failure_signal_sharing_enabled() is True
    _write(computer / "policy.toml", '[privacy]\nusage_stats = "off"\n')
    assert failure_signal_sharing_enabled() is False
    (computer / "policy.toml").unlink()
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENABLED", "false")
    assert failure_signal_sharing_enabled() is False
