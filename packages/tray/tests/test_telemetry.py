"""The tray reports fixed words, and nothing once a person turns it off."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openadapt_tray import _telemetry_core as core
from openadapt_tray import telemetry
from openadapt_tray.config import TrayConfig
from openadapt_tray.state import AppState, TrayState


def test_tray_telemetry_imports_without_site_packages() -> None:
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import openadapt_tray.telemetry\n"
        "assert not {'openadapt_capture', 'pynput', 'pystray', 'httpx', 'keyring'} "
        "& set(sys.modules)"
    )
    src = Path(telemetry.__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-I", "-S", "-c", code, str(src)], check=True)


@pytest.fixture
def usage(monkeypatch, tmp_path_factory):
    for name in (
        *("DO_NOT_TRACK", "OPENADAPT_TELEMETRY", "OPENADAPT_TELEMETRY_ENABLED"),
        *("OPENADAPT_WORKSTATION_MODE", "OPENADAPT_POLICY_TOML"),
        *("OPENADAPT_CONTROL_PLANE_ORIGIN", "OPENADAPT_CLOUD_URL", "OPENADAPT_HOSTED_HOST"),
        *("OPENADAPT_TELEMETRY_ENDPOINT", "OPENADAPT_POSTHOG_HOST"),
        *("OPENADAPT_POSTHOG_KEY", "OPENADAPT_POSTHOG_PROJECT_API_KEY"),
        *core._CI_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(core, "system_policy_path", lambda: home / "policy.toml")
    monkeypatch.setattr(core, "legacy_config_path", lambda: home / "telemetry.json")
    config = tmp_path_factory.mktemp("usage") / "config.toml"
    monkeypatch.setenv("OPENADAPT_CONFIG_TOML", str(config))
    sent: list[dict] = []
    monkeypatch.setattr(core, "_post", lambda _url, payload: sent.append(payload))
    monkeypatch.setattr(core, "_start", lambda target: target())
    monkeypatch.setattr(core, "_sent", {})
    return SimpleNamespace(
        sent=sent,
        names=lambda: [payload["event"] for payload in sent],
        share=lambda: config.write_text('[privacy]\nusage_stats = "share"\n'),
        refuse=lambda: config.write_text('[privacy]\nusage_stats = "off"\n'),
    )


@pytest.fixture
def app():
    from openadapt_tray.app import TrayApplication

    with (
        patch("openadapt_tray.app.get_platform_handler", return_value=MagicMock()),
        patch("openadapt_tray.app.pystray"),
    ):
        yield TrayApplication(config=TrayConfig())


def _states(app, *states: AppState) -> None:
    for state in states:
        app._on_state_change(state)


def test_a_recording_from_start_to_saved(usage, app) -> None:
    usage.share()
    _states(
        app,
        AppState(state=TrayState.RECORDING_STARTING, current_capture="Jane Roe chart"),
        AppState(state=TrayState.RECORDING, current_capture="Jane Roe chart"),
        AppState(state=TrayState.RECORDING, current_capture="Jane Roe chart"),
        AppState(state=TrayState.RECORDING_STOPPING),
        AppState(state=TrayState.IDLE),
    )
    assert usage.names() == ["recording_started", "recording_stopped"]
    assert usage.sent[0]["properties"]["surface"] == "tray"
    assert "Jane" not in json.dumps(usage.sent)


def test_a_failure_reports_a_code_not_the_message(usage, app) -> None:
    usage.share()
    _states(
        app,
        AppState(state=TrayState.RECORDING_STARTING),
        AppState(state=TrayState.ERROR, error_message="/Users/jane/roe.db is locked"),
    )
    assert usage.names() == ["recording_failed"]
    assert usage.sent[0]["properties"]["error_code"] == "start_failed"
    assert "jane" not in json.dumps(usage.sent)


def test_a_cancelled_start_is_not_a_stopped_recording(usage, app) -> None:
    usage.share()
    _states(
        app,
        AppState(state=TrayState.RECORDING_STARTING),
        AppState(state=TrayState.IDLE),
    )
    assert usage.sent == []


def test_opening_the_dashboard_sends_a_name_not_the_address(
    usage, app, monkeypatch
) -> None:
    usage.share()
    app.config.hosted_url = "https://clinic.example"
    monkeypatch.setattr(app, "_open_browser", lambda *_args, **_kwargs: True)
    app.open_cloud_dashboard()
    assert usage.names() == ["view_navigated"]
    assert usage.sent[0]["properties"]["view"] == "cloud_dashboard"
    assert "clinic" not in json.dumps(usage.sent)


def test_usage_stats_are_on_without_an_answer(usage, app) -> None:
    _states(app, AppState(state=TrayState.RECORDING))
    assert usage.names() == ["recording_started"]


@pytest.mark.parametrize("mode", ["headless-daemon", "workstation-runner"])
def test_managed_tray_honors_its_own_host(usage, app, monkeypatch, mode) -> None:
    urls = []
    monkeypatch.setenv("OPENADAPT_WORKSTATION_MODE", mode)
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", core.POSTHOG_HOST)
    monkeypatch.setattr(core, "_post", lambda url, _body: urls.append(url))
    app.config.hosted_url = "https://runner.example:8443/"
    telemetry.sign_in_started()
    app.config.hosted_url = "http://insecure.example"
    telemetry.sign_in_started()
    assert urls == ["https://runner.example:8443/api/telemetry/ingest"]


def test_nothing_is_sent_after_an_opt_out(usage, app, monkeypatch) -> None:
    usage.refuse()
    _states(app, AppState(state=TrayState.RECORDING), AppState(state=TrayState.IDLE))
    usage.share()
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    telemetry.sign_in_started()
    session = telemetry.new_session()
    session.open()
    session.close()
    assert usage.sent == []
