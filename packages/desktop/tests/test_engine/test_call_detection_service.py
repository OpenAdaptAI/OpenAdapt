"""Tests for Desktop multi-signal call-detection service."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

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
