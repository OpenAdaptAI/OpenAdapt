"""Tests for Desktop multi-signal call-detection service."""

from __future__ import annotations

import json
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


def test_a_run_gets_the_list_beside_the_bundle_key(tmp_path: Path) -> None:
    presence = pytest.importorskip("openadapt_flow.runtime.call_presence")
    from openadapt_desktop.bundle_keys import run_environment, store_bundle_key

    store_bundle_key("wf-1", "k" * 48)
    assert run_environment("wf-1", tmp_path) == {"OPENADAPT_BUNDLE_KEY": "k" * 48}
    CallDetectionService(tmp_path).set_config(voice_copilot_allowlist=["Dictation.exe"])
    assert run_environment("wf-1", tmp_path) == {
        "OPENADAPT_BUNDLE_KEY": "k" * 48,
        presence.VOICE_COPILOTS_ENV: '["Dictation.exe"]',
    }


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
