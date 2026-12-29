"""Tests for multi-signal enterprise call detection and HumanYieldMonitor integration."""

from __future__ import annotations

import http.server
import json
import threading
from typing import Any

from openadapt_flow.runtime.call_presence import (
    CalendarBusyAdapter,
    CallPausePolicy,
    EnterpriseCallPauseController,
    HostAudioCameraAdapter,
    LocalVisualCallControlAdapter,
    MicrosoftGraphPresenceAdapter,
    ZoomPresenceAdapter,
)
from openadapt_flow.runtime.human_yield import (
    HumanYieldMonitor,
    Win32AudioCaptureMonitor,
)


def test_live_graph_and_zoom_presence_http_adapters() -> None:
    state = {"graph_activity": "Available", "zoom_status": "Available"}

    class _PresenceHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/v1.0/me/presence":
                payload = {"availability": "Busy", "activity": state["graph_activity"]}
            elif self.path == "/v2/users/me/presence_status":
                payload = {"status": state["zoom_status"]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PresenceHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        now = {"t": 1000.0}
        ctrl = EnterpriseCallPauseController(
            adapters=[
                MicrosoftGraphPresenceAdapter(
                    token_provider=lambda: "graph-tok",
                    endpoint=f"http://127.0.0.1:{port}/v1.0/me/presence",
                ),
                ZoomPresenceAdapter(
                    token_provider=lambda: "zoom-tok",
                    endpoint=f"http://127.0.0.1:{port}/v2/users/me/presence_status",
                ),
            ],
            policy=CallPausePolicy(clear_hold_s=15.0),
            clock=lambda: now["t"],
        )

        # Both idle -> not paused.
        d0 = ctrl.evaluate()
        assert d0.paused is False

        # Teams call starts on another device -> paused immediately!
        state["graph_activity"] = "InACall"
        d1 = ctrl.evaluate()
        assert d1.paused is True
        assert any(
            "microsoft_graph_presence:graph_activity:InACall" in r for r in d1.reasons
        )

        # Call ends -> clear_hold_s (15s) keeps paused for 10s, then clears at +16s!
        state["graph_activity"] = "Available"
        now["t"] = 1010.0
        d2 = ctrl.evaluate()
        assert d2.paused is True
        assert "clear_hold_window" in d2.reasons

        now["t"] = 1016.0
        d3 = ctrl.evaluate()
        assert d3.paused is False

        # Zoom phone call starts -> paused immediately!
        state["zoom_status"] = "On_A_Phone_Call"
        d4 = ctrl.evaluate()
        assert d4.paused is True
        assert any("zoom_presence:zoom_status:On_A_Phone_Call" in r for r in d4.reasons)
    finally:
        server.shutdown()
        server.server_close()


def test_two_medium_signals_quorum_and_visual_call_controls() -> None:
    frame_text = {"text": "Teams Meeting 04:12 Mute Camera Leave"}
    cal_busy = {"busy": False}
    ctrl = EnterpriseCallPauseController(
        adapters=[
            LocalVisualCallControlAdapter(lambda: frame_text["text"]),
            CalendarBusyAdapter(lambda: cal_busy["busy"], confidence="medium"),
        ],
        policy=CallPausePolicy(require_two_medium_signals=True, clear_hold_s=0.0),
        clock=lambda: 2000.0,
    )

    # Single medium signal does not pause when quorum=2.
    assert ctrl.evaluate().paused is False

    # Second independent medium signal (calendar busy) triggers pause!
    cal_busy["busy"] = True
    d = ctrl.evaluate()
    assert d.paused is True
    assert len(d.reasons) == 2

    # Ordinary doc without call controls does not trigger visual adapter.
    frame_text["text"] = "Quarterly Invoice Summary"
    assert ctrl.evaluate().paused is False


def test_stale_required_signal_pauses_safely_and_plugs_into_human_yield_monitor() -> (
    None
):
    import pytest

    from openadapt_flow.runtime.human_yield import HumanYieldInterrupt

    # Missing required token -> stale_required pauses safely rather than guessing.
    ctrl = EnterpriseCallPauseController(
        adapters=[
            MicrosoftGraphPresenceAdapter(token_provider=lambda: None, required=True),
            HostAudioCameraAdapter(mic_provider=lambda: [], camera_provider=lambda: []),
        ],
        policy=CallPausePolicy(pause_on_stale_required=True, clear_hold_s=0.0),
        clock=lambda: 3000.0,
    )
    monitor = HumanYieldMonitor(call_source=ctrl, call_pause_enabled=True)
    with pytest.raises(HumanYieldInterrupt):
        monitor.check_or_raise()
    assert monitor.is_yielded() is True


def test_only_an_explicitly_named_microphone_is_exempt():
    now = [100.0]
    mic = ["ChartVoice.exe"]
    camera: list[str] = []
    busy = [False]
    assert (
        HostAudioCameraAdapter(mic_provider=lambda: mic, camera_provider=lambda: [])
        .poll(0)
        .active
    )
    ctrl = EnterpriseCallPauseController(
        adapters=[
            HostAudioCameraAdapter(
                mic_provider=lambda: mic,
                camera_provider=lambda: camera,
                exempt_processes=["chartvoice", "Chart Voice"],
            )
        ],
        clock=lambda: now[0],
        dictation_busy=lambda: busy[0],
    )
    assert not ctrl.evaluate().paused
    busy[0] = True
    assert ctrl.active_capture_processes() == ["dictation_busy"]
    busy[0] = False
    assert not ctrl.evaluate().paused
    mic.append("Teams.exe")
    assert ctrl.evaluate().reasons == ("host_audio_camera:mic:Teams.exe",)
    mic.pop()
    now[0] += 5
    assert ctrl.evaluate().reasons == ("clear_hold_window",)
    now[0] += 11
    assert not ctrl.evaluate().paused
    camera.append("ChartVoice.exe")
    assert ctrl.evaluate().paused
    camera.clear()
    mic.append("ChartVoiceHelper.exe")
    assert "ChartVoiceHelper.exe" in ctrl.evaluate().reasons[0]


def test_missing_dictation_observation_pauses():
    def unavailable():
        raise OSError

    ctrl = EnterpriseCallPauseController(adapters=[], dictation_busy=unavailable)
    assert ctrl.evaluate().reasons == ("dictation_busy",)


def test_a_listening_copilot_never_hides_a_call_another_signal_sees():
    mic = ["DictationHelper.exe"]
    frame = [""]
    calendar = [False]
    ctrl = EnterpriseCallPauseController(
        adapters=[
            HostAudioCameraAdapter(
                mic_provider=lambda: mic,
                camera_provider=lambda: [],
                exempt_processes=["dictationhelper"],
            ),
            LocalVisualCallControlAdapter(lambda: frame[0]),
            CalendarBusyAdapter(lambda: calendar[0], confidence="low"),
        ],
        policy=CallPausePolicy(clear_hold_s=0.0),
        clock=lambda: 100.0,
    )
    assert not ctrl.evaluate().paused
    # One medium signal alone would not pause; beside a copilot it does.
    frame[0] = "Meeting 04:12 Mute Leave"
    assert ctrl.evaluate().paused
    frame[0] = ""
    calendar[0] = True
    assert ctrl.evaluate().paused
    # Without the copilot the ordinary combining rule is unchanged.
    mic.clear()
    assert not ctrl.evaluate().paused


def test_voice_copilots_reach_a_run_from_the_environment(monkeypatch):
    from openadapt_flow.runtime import call_presence

    for bad in ("", "not json", '"app.exe"', "[1]", "{}"):
        monkeypatch.setenv(call_presence.VOICE_COPILOTS_ENV, bad)
        assert call_presence.voice_copilots_from_env() == ()
    monkeypatch.delenv(call_presence.VOICE_COPILOTS_ENV)
    assert call_presence.voice_copilots_from_env() == ()

    monkeypatch.setenv(call_presence.VOICE_COPILOTS_ENV, '["dictationhelper"]')
    monkeypatch.setattr(
        Win32AudioCaptureMonitor,
        "active_capture_processes",
        lambda self: self._filter(
            self._probe_fn() if self._probe_fn else ["DictationHelper.exe", *others]
        ),
    )
    monkeypatch.setattr(
        call_presence, "_query_windows_active_camera_processes", lambda: []
    )
    others: list[str] = []
    ctrl = EnterpriseCallPauseController.from_env(
        policy=CallPausePolicy(clear_hold_s=0.0)
    )
    assert not ctrl.evaluate().paused
    others.append("OtherCaller.exe")
    assert ctrl.evaluate().paused
