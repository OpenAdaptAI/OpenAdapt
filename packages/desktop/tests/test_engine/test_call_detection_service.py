"""Tests for Desktop multi-signal call-detection service."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any, Mapping

import pytest

from openadapt_desktop.call_detection_service import CallDetectionService


def test_call_detection_config_refuses_raw_secret_and_tests_presence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def fake_get(url: str, headers: Mapping[str, str], timeout_s: float) -> dict[str, Any]:
        if "presence_status" in url:
            return {"status": "On_A_Phone_Call"}
        return {"activity": "InACall"}

    svc = CallDetectionService(tmp_path, http_get=fake_get)
    # Rejects raw value instead of env var name.
    bad = svc.set_config(graph_token_env="not-an-env-var.example")
    assert bad["ok"] is False

    monkeypatch.setenv("OPENADAPT_GRAPH_ACCESS_TOKEN", "test-graph-tok")
    monkeypatch.setenv("OPENADAPT_ZOOM_ACCESS_TOKEN", "test-zoom-tok")

    saved = svc.set_config(
        host_audio_camera=True,
        graph_presence_enabled=True,
        zoom_presence_enabled=True,
        visual_call_controls=True,
        clear_hold_s=20.0,
    )
    assert saved["ok"] is True
    assert saved["graph_token_present"] is True
    assert saved["zoom_token_present"] is True

    res = svc.test_signals()
    assert res["ok"] is True
    assert res["paused"] is True
    assert any("microsoft_graph_presence:InACall" in r for r in res["reasons"])
    assert any("zoom_presence:On_A_Phone_Call" in r for r in res["reasons"])


def _host(svc: CallDetectionService) -> dict[str, Any]:
    (signal,) = [s for s in svc.test_signals()["signals"] if s["adapter"] == "host_audio_camera"]
    return signal


def test_voice_copilot_names_are_cleaned_and_a_bad_list_changes_nothing(tmp_path: Path) -> None:
    svc = CallDetectionService(tmp_path)
    assert svc.get_config()["voice_copilot_allowlist"] == []

    saved = svc.set_config(voice_copilot_allowlist=["  Dictation.exe ", "dictation", "Scribe"])
    assert saved["ok"] is True
    assert saved["voice_copilot_allowlist"] == ["Dictation.exe", "Scribe"]

    for bad in (
        ["ok", "   "],
        ["ok", 3],
        [".exe"],
        "Dictation.exe",
        ["C:\\Apps\\a.exe"],
        ["/Apps/a"],
        ["a\nb"],
        ["x" * 129],
        [f"app{i}" for i in range(33)],
    ):
        refused = svc.set_config(voice_copilot_allowlist=bad)  # type: ignore[arg-type]
        assert refused["ok"] is False and refused["error"]
        assert refused["voice_copilot_allowlist"] == ["Dictation.exe", "Scribe"]

    # Leaving it out keeps the list. An empty list clears it.
    assert svc.set_config(clear_hold_s=5.0)["voice_copilot_allowlist"] == [
        "Dictation.exe",
        "Scribe",
    ]
    assert svc.set_config(voice_copilot_allowlist=[])["voice_copilot_allowlist"] == []


def test_a_damaged_saved_list_allows_nothing(tmp_path: Path) -> None:
    (tmp_path / "call_detection.json").write_text(
        json.dumps({"voice_copilot_allowlist": ["ok.exe", 7]}), encoding="utf-8"
    )
    assert CallDetectionService(tmp_path).voice_copilots() == []


def test_only_a_listed_voice_app_alone_avoids_the_pause(tmp_path: Path, monkeypatch: Any) -> None:
    pytest.importorskip("openadapt_flow.runtime.call_presence")
    mic: list[str] = ["Dictation.exe"]
    camera: list[str] = []
    presence = {"activity": "Available"}
    monkeypatch.setenv("OPENADAPT_GRAPH_ACCESS_TOKEN", "test-graph-tok")
    svc = CallDetectionService(
        tmp_path,
        http_get=lambda url, headers, timeout_s: dict(presence),
        mic_provider=lambda: mic,
        camera_provider=lambda: camera,
    )
    svc.set_config(graph_presence_enabled=True)

    # Nothing is allowed by default, whatever the app is called.
    assert svc.test_signals()["paused"] is True

    svc.set_config(voice_copilot_allowlist=["dictation"])
    alone = svc.test_signals()
    assert alone["paused"] is False
    assert _host(svc)["status"] == "voice_app_listening"

    # A call always wins: another app on the microphone, any camera, or presence.
    mic.append("OtherCaller.exe")
    assert svc.test_signals()["paused"] is True
    mic.pop()
    camera.append("Dictation.exe")
    assert svc.test_signals()["paused"] is True
    camera.clear()
    presence["activity"] = "InACall"
    assert svc.test_signals()["paused"] is True
    presence["activity"] = "Available"
    assert svc.test_signals()["paused"] is False


def test_a_check_that_cannot_run_says_so(tmp_path: Path, monkeypatch: Any) -> None:
    from openadapt_desktop import call_detection_service as module

    monkeypatch.setattr(module.sys, "platform", "darwin")
    signal = _host(CallDetectionService(tmp_path))
    assert signal["status"] == "not_checked" and "only on Windows" in signal["error"]

    def unavailable(name: str) -> None:
        raise module.FlowFeatureUnavailable("Update OpenAdapt Desktop")

    monkeypatch.setattr(module, "flow_feature", unavailable)
    signal = _host(CallDetectionService(tmp_path, mic_provider=lambda: ["Dictation.exe"]))
    assert signal["status"] == "not_checked" and signal["active"] is False
    svc = CallDetectionService(tmp_path)
    svc.set_config(voice_copilot_allowlist=["Dictation.exe"])
    assert svc.run_environment() == {}


def test_a_flow_without_the_run_list_still_checks_and_exempts_nothing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    monkeypatch.delattr(presence, "VOICE_COPILOTS_ENV")
    svc = CallDetectionService(
        tmp_path, mic_provider=lambda: ["Dictation.exe"], camera_provider=lambda: []
    )
    config = svc.set_config(voice_copilot_allowlist=["Dictation.exe"])
    assert config["voice_copilots_reach_runs"] is False
    assert svc.test_signals()["paused"] is True
    assert svc.run_environment() == {}


@pytest.mark.parametrize("name", ["Dictation Caller.exe", "Dictation2.exe", "My Dictation"])
def test_only_the_exact_app_name_is_exempt(tmp_path: Path, name: str) -> None:
    pytest.importorskip("openadapt_flow.runtime.call_presence")
    svc = CallDetectionService(tmp_path, mic_provider=lambda: [name], camera_provider=lambda: [])
    svc.set_config(voice_copilot_allowlist=["Dictation.exe"])
    assert svc.test_signals()["paused"] is True


def _controller(env: Mapping[str, str], monkeypatch: Any, *, mic: list[str], camera: list[str]):
    """The controller a run builds, in a process with exactly this environment."""

    from openadapt_flow.runtime import call_presence

    for name in list(call_presence.os.environ):
        if name.startswith("OPENADAPT_"):
            monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(call_presence, "_query_windows_active_camera_processes", lambda: camera)
    monkeypatch.setattr(
        call_presence.Win32AudioCaptureMonitor,
        "active_capture_processes",
        lambda self: self._filter(self._probe_fn() if self._probe_fn else mic),
    )
    return call_presence.EnterpriseCallPauseController.from_env()


def _run_env(tmp_path: Path) -> dict[str, str]:
    """What Desktop hands the run's process, inherited variables included."""

    from openadapt_desktop.bundle_keys import run_environment
    from openadapt_desktop.flow_bridge import _subprocess_env

    return {**_subprocess_env(), **run_environment("wf-1", tmp_path)}


def test_a_run_gets_the_settings_beside_the_bundle_key(tmp_path: Path, monkeypatch: Any) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    from openadapt_desktop.bundle_keys import run_environment, store_bundle_key

    store_bundle_key("wf-1", "k" * 48)
    monkeypatch.setenv(presence.GRAPH_TOKEN_ENV, "inherited-token")
    env = run_environment("wf-1", tmp_path)
    assert env["OPENADAPT_BUNDLE_KEY"] == "k" * 48
    # The empty list and the signals that are off are said, not left out.
    assert env[presence.VOICE_COPILOTS_ENV] == "[]"
    assert env[presence.GRAPH_TOKEN_ENV] == "" and env[presence.ZOOM_TOKEN_ENV] == ""
    CallDetectionService(tmp_path).set_config(voice_copilot_allowlist=["Dictation.exe"])
    assert run_environment("wf-1", tmp_path)[presence.VOICE_COPILOTS_ENV] == '["Dictation.exe"]'


@pytest.mark.parametrize("saved_as", ["vault", "custom_variable"])
def test_a_call_settings_sees_also_pauses_the_run(
    tmp_path: Path, monkeypatch: Any, saved_as: str
) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    answer = {"activity": "InACall"}
    seen: list[str] = []

    def http_get(url: str, headers: Mapping[str, str], timeout_s: float) -> dict[str, Any]:
        seen.append(headers["Authorization"])
        return dict(answer)

    svc = CallDetectionService(
        tmp_path,
        http_get=http_get,
        mic_provider=lambda: ["Dictation.exe"],
        camera_provider=lambda: [],
    )
    svc.set_config(
        graph_presence_enabled=True, voice_copilot_allowlist=["Dictation.exe"], clear_hold_s=0
    )
    if saved_as == "vault":
        svc.set_presence_token(provider="graph", token="the-graph-token")
    else:
        monkeypatch.setenv("MY_GRAPH_TOKEN", "the-graph-token")
        svc.set_config(graph_token_env="MY_GRAPH_TOKEN")
    assert svc.test_signals()["paused"] is True

    env = _run_env(tmp_path)
    # The token is not in the settings the run is told about, or in a file it reads.
    assert "the-graph-token" not in env[presence.CALL_SIGNALS_ENV]
    assert "the-graph-token" not in (tmp_path / "call_detection.json").read_text()
    monkeypatch.setattr(presence, "_default_http_get_json", http_get)
    controller = _controller(env, monkeypatch, mic=["Dictation.exe"], camera=[])
    assert controller.evaluate().paused is True
    assert set(seen) == {"Bearer the-graph-token"} and len(seen) == 2
    answer["activity"] = "Available"
    assert controller.evaluate().paused is False


def test_an_inherited_list_or_signal_never_reaches_a_run(tmp_path: Path, monkeypatch: Any) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    from openadapt_desktop.flow_bridge import _subprocess_env

    monkeypatch.setenv(presence.VOICE_COPILOTS_ENV, '["Dictation.exe"]')
    monkeypatch.setenv(presence.CALL_SIGNALS_ENV, "{}")
    assert not {presence.VOICE_COPILOTS_ENV, presence.CALL_SIGNALS_ENV} & set(_subprocess_env())
    controller = _controller(_run_env(tmp_path), monkeypatch, mic=["Dictation.exe"], camera=[])
    assert controller.evaluate().paused is True


def test_desktop_and_flow_accept_the_same_names(tmp_path: Path, monkeypatch: Any) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    from openadapt_desktop.call_detection_service import clean_voice_copilots

    for names in (
        [],
        [" A.exe ", "a", "B"],
        ["x" * 128],
        ["x" * 129],
        ["a/b"],
        ["a\\b"],
        ["a\tb"],
        [""],
        [".exe"],
        [f"app{i}" for i in range(32)],
        [f"app{i}" for i in range(33)],
    ):
        monkeypatch.setenv(presence.VOICE_COPILOTS_ENV, json.dumps(names))
        try:
            expected = tuple(clean_voice_copilots(names))
        except ValueError:
            expected = ()
        assert presence.voice_copilots_from_env() == expected, names


def test_coverage_is_clear_only_when_every_enabled_check_ran(
    tmp_path: Path, monkeypatch: Any
) -> None:
    pytest.importorskip("openadapt_flow.runtime.call_presence")
    monkeypatch.delenv("OPENADAPT_GRAPH_ACCESS_TOKEN", raising=False)
    answer: dict[str, Any] = {"activity": "Available"}
    failure: list[Exception] = []

    def http_get(url: str, headers: Mapping[str, str], timeout_s: float) -> dict[str, Any]:
        if failure:
            raise failure[0]
        return dict(answer)

    svc = CallDetectionService(
        tmp_path, http_get=http_get, mic_provider=lambda: [], camera_provider=lambda: []
    )
    assert svc.test_signals()["coverage"] == "verified_clear"

    svc.set_config(graph_presence_enabled=True)
    missing = svc.test_signals()
    assert missing["coverage"] == "incomplete_coverage"
    # A run pauses when a service that is on can't be read, so Settings says so.
    assert missing["reasons"] == ["microsoft_graph_presence:stale_required"]

    svc.set_presence_token(provider="graph", token="the-graph-token")
    assert svc.test_signals()["coverage"] == "verified_clear"
    failure.append(ValueError("Invalid header value b'Bearer the-graph-token'"))
    failed = svc.test_signals()
    assert failed["coverage"] == "incomplete_coverage" and failed["paused"] is True
    assert "the-graph-token" not in json.dumps(failed)
    failure.clear()
    answer["activity"] = "PresenceUnknown"
    assert svc.test_signals()["coverage"] == "incomplete_coverage"
    answer["activity"] = "InACall"
    assert svc.test_signals()["coverage"] == "active_call"

    # On-screen meeting controls aren't checked by anything, so never "ready".
    svc.set_config(graph_presence_enabled=False, visual_call_controls=True)
    visual = svc.test_signals()
    assert visual["coverage"] == "incomplete_coverage"
    assert visual["signals"][-1]["status"] == "not_supported"
    svc.set_config(host_audio_camera=False)
    assert svc.test_signals()["coverage"] == "no_coverage"
    svc.set_config(visual_call_controls=False)
    assert svc.test_signals()["coverage"] == "no_coverage"


def test_only_an_unavailable_host_check_is_no_coverage(tmp_path: Path, monkeypatch: Any) -> None:
    from openadapt_desktop import call_detection_service as module

    monkeypatch.setattr(module.sys, "platform", "darwin")
    result = CallDetectionService(tmp_path).test_signals()
    assert result["coverage"] == "no_coverage" and result["paused"] is False
    assert result["signals"][0]["checked"] is False


def _denied_windows(monkeypatch: Any) -> None:
    """Windows with every registry key refused."""

    from openadapt_desktop import call_detection_service as module

    def refuse(*args: Any) -> None:
        raise PermissionError("access denied")

    registry = types.SimpleNamespace(HKEY_CURRENT_USER=object(), OpenKey=refuse)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(module.sys, "platform", "win32")


def test_a_denied_windows_probe_is_never_clear(tmp_path: Path, monkeypatch: Any) -> None:
    pytest.importorskip("openadapt_flow.runtime.call_presence")
    _denied_windows(monkeypatch)
    svc = CallDetectionService(tmp_path, http_get=lambda *args: {"activity": "Available"})
    alone = svc.test_signals()
    assert alone["coverage"] == "no_coverage" and alone["paused"] is False
    (host,) = alone["signals"]
    assert host["checked"] is False and host["status"] == "error"
    assert "microphone" in host["error"] and "camera" in host["error"]

    svc.set_presence_token(provider="graph", token="the-graph-token")
    svc.set_config(graph_presence_enabled=True)
    assert svc.test_signals()["coverage"] == "incomplete_coverage"


def test_a_flow_that_cannot_report_a_denied_probe_is_not_trusted(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from openadapt_desktop import call_detection_service as module

    class OlderAdapter:
        def __init__(self, **kwargs: Any) -> None: ...

        def poll(self, now: float) -> Any:
            return types.SimpleNamespace(active=False, reason="host_audio_camera_idle", error=None)

    older = types.SimpleNamespace(HostAudioCameraAdapter=OlderAdapter)
    monkeypatch.setattr(module.sys, "platform", "win32")
    monkeypatch.setattr(module, "flow_feature", lambda name: older)
    result = CallDetectionService(tmp_path).test_signals()
    assert result["coverage"] == "no_coverage" and result["signals"][0]["checked"] is False


def test_background_observation_sees_a_new_camera_at_once(tmp_path: Path, monkeypatch: Any) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    from openadapt_flow.runtime import human_yield

    from openadapt_desktop import shadow_background

    camera: list[str] = []
    now = [1000.0]
    requests: list[str] = []
    monkeypatch.setattr(shadow_background.sys, "platform", "win32")
    monkeypatch.setattr(shadow_background.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        human_yield, "_query_windows_active_mic_processes", lambda: ["Dictation.exe"]
    )
    monkeypatch.setattr(presence, "_query_windows_active_camera_processes", lambda: camera)
    svc = CallDetectionService(tmp_path)
    svc.set_config(voice_copilot_allowlist=["Dictation.exe"], graph_presence_enabled=True)
    monkeypatch.setattr(
        CallDetectionService,
        "remote_signals",
        lambda self: requests.append("asked") or [],
    )
    active = shadow_background._default_call_active_fn(tmp_path)
    assert active() is False
    camera.append("OtherCaller.exe")
    now[0] += 0.1
    assert active() is True
    camera.clear()
    assert active() is False
    # Only the web requests are cached.
    assert requests == ["asked"]
    now[0] += 5
    assert active() is False and requests == ["asked", "asked"]


def test_background_observation_applies_the_list_at_once(tmp_path: Path, monkeypatch: Any) -> None:
    pytest.importorskip("openadapt_flow.runtime.human_yield")
    from openadapt_flow.runtime import human_yield

    from openadapt_desktop import shadow_background

    monkeypatch.setattr(shadow_background.sys, "platform", "win32")
    mic = ["Dictation.exe"]
    monkeypatch.setattr(human_yield, "_query_windows_active_mic_processes", lambda: mic)
    svc = CallDetectionService(tmp_path)
    svc.set_config(host_audio_camera=False)
    active = shadow_background._default_call_active_fn(tmp_path)
    assert active() is True
    svc.set_config(voice_copilot_allowlist=["Dictation"])
    assert active() is False
    mic.append("OtherCaller.exe")
    assert active() is True
