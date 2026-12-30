"""Tests for multi-signal enterprise call detection and HumanYieldMonitor integration."""

from __future__ import annotations

import contextlib
import http.server
import json
import sys
import threading
from typing import Any

import pytest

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


def test_the_environment_list_follows_the_same_rules_as_desktop(monkeypatch):
    from openadapt_flow.runtime import call_presence

    def read(names: Any) -> tuple[str, ...]:
        monkeypatch.setenv(call_presence.VOICE_COPILOTS_ENV, json.dumps(names))
        return call_presence.voice_copilots_from_env()

    assert read(["  Dictation.exe ", "dictation", "Scribe"]) == (
        "Dictation.exe",
        "Scribe",
    )
    assert len(read([f"app{i}" for i in range(32)])) == 32
    assert read(["x" * 128]) == ("x" * 128,)
    for bad in (
        [f"app{i}" for i in range(33)],
        ["ok", "x" * 129],
        ["ok", "a\nb"],
        ["ok", "/Apps/a"],
        ["ok", "C:\\Apps\\a.exe"],
        ["ok", "  "],
        ["ok", ".exe"],
    ):
        assert read(bad) == (), bad


def _signals(**change: Any) -> str:
    return json.dumps(
        {
            "host_audio_camera": False,
            "graph_presence": False,
            "zoom_presence": False,
            "pause_on_stale_required": True,
            "clear_hold_s": 0,
            **change,
        }
    )


def test_a_run_checks_exactly_the_signals_its_caller_turned_on(monkeypatch):
    from openadapt_flow.runtime import call_presence

    monkeypatch.setenv(call_presence.GRAPH_TOKEN_ENV, "graph-token")
    monkeypatch.setenv(call_presence.ZOOM_TOKEN_ENV, "zoom-token")
    monkeypatch.setenv(call_presence.CALL_SIGNALS_ENV, _signals(graph_presence=True))
    answer = {"activity": "InACall"}
    monkeypatch.setattr(
        call_presence, "_default_http_get_json", lambda *args: dict(answer)
    )
    ctrl = EnterpriseCallPauseController.from_env()
    assert [adapter.name for adapter in ctrl.adapters] == ["microsoft_graph_presence"]
    assert ctrl.evaluate().paused
    answer["activity"] = "Available"
    assert not ctrl.evaluate().paused
    # An answer that doesn't say is not an all-clear.
    answer["activity"] = "PresenceUnknown"
    assert ctrl.evaluate().reasons == ("microsoft_graph_presence:stale_required",)

    # Turned on without a token: the check can't run, so the run pauses.
    monkeypatch.setenv(call_presence.GRAPH_TOKEN_ENV, "")
    assert EnterpriseCallPauseController.from_env().evaluate().paused
    monkeypatch.setenv(
        call_presence.CALL_SIGNALS_ENV,
        _signals(graph_presence=True, pause_on_stale_required=False),
    )
    assert not EnterpriseCallPauseController.from_env().evaluate().paused


def test_an_invalid_signal_setting_stops_the_run(monkeypatch):
    import pytest

    from openadapt_flow.runtime import call_presence

    for bad in (
        "nope",
        "[]",
        "{}",
        _signals(extra=True),
        _signals(graph_presence="yes"),
        _signals(clear_hold_s=301),
        _signals(clear_hold_s=True),
    ):
        monkeypatch.setenv(call_presence.CALL_SIGNALS_ENV, bad)
        with pytest.raises(ValueError, match="valid call-signal setting"):
            EnterpriseCallPauseController.from_env()


def test_a_failed_presence_check_never_repeats_the_token():
    def broken(url: str, headers: Any, timeout_s: float) -> dict[str, Any]:
        raise ValueError(f"Invalid header value {headers['Authorization']!r}")

    for adapter in (MicrosoftGraphPresenceAdapter, ZoomPresenceAdapter):
        signal = adapter(token_provider=lambda: "secret-token", http_get=broken).poll(0)
        assert signal.stale and "secret-token" not in json.dumps(signal.to_audit_dict())


class _Winreg:
    """The registry calls the probe uses, over ``{path: values or error}``."""

    HKEY_CURRENT_USER = object()

    def __init__(self, keys: dict[str, Any]) -> None:
        self.keys = keys

    def OpenKey(self, _root: Any, path: str) -> Any:
        path = path.split("ConsentStore\\")[-1]
        found = self.keys.get(path, self.keys.get("*", FileNotFoundError("no key")))
        if isinstance(found, Exception):
            raise found
        return contextlib.nullcontext((path, found))

    def EnumKey(self, key: Any, index: int) -> str:
        prefix = key[0] + "\\"
        names = [
            path.removeprefix(prefix)
            for path in self.keys
            if path.startswith(prefix) and "\\" not in path.removeprefix(prefix)
        ]
        if index >= len(names):
            raise OSError("no more data")
        return names[index]

    def QueryValueEx(self, key: Any, name: str) -> tuple[int, int]:
        if name not in key[1]:
            raise FileNotFoundError(name)
        return key[1][name], 11


def _windows(monkeypatch: Any, keys: dict[str, Any]) -> None:
    from openadapt_flow.runtime import human_yield

    monkeypatch.setitem(sys.modules, "winreg", _Winreg(keys))
    monkeypatch.setattr(human_yield.sys, "platform", "win32")


_IN_USE = {"LastUsedTimeStart": 5, "LastUsedTimeStop": 0}
_USED = {"LastUsedTimeStart": 5, "LastUsedTimeStop": 6}
_DENIED = PermissionError("access denied")
_QUIET = {
    "microphone": {},
    "microphone\\NonPackaged": {},
    "microphone\\NonPackaged\\C:#Apps#old.exe": _USED,
    "microphone\\never.used": {},
    "webcam": {},
}


def test_a_windows_probe_that_reads_everything_is_clear(monkeypatch):
    _windows(monkeypatch, _QUIET)
    signal = HostAudioCameraAdapter().poll(1.0)
    assert signal.active is False and signal.available is True
    assert signal.stale is False and signal.error is None

    _windows(
        monkeypatch, {**_QUIET, "webcam\\NonPackaged": {}, "webcam\\Caller": _IN_USE}
    )
    assert HostAudioCameraAdapter().poll(1.0).reason == "camera:Caller"


@pytest.mark.parametrize(
    "denied",
    [
        {"*": _DENIED},
        {**_QUIET, "microphone": _DENIED},
        {**_QUIET, "microphone\\NonPackaged": _DENIED},
        {**_QUIET, "microphone\\Caller": _DENIED},
        {**_QUIET, "webcam": _DENIED},
    ],
    ids=["everything", "microphone", "desktop_apps", "one_app", "camera"],
)
def test_a_denied_windows_probe_is_unavailable_not_idle(monkeypatch, denied):
    _windows(monkeypatch, denied)
    signal = HostAudioCameraAdapter().poll(1.0)
    assert signal.active is False
    assert signal.available is False and signal.stale is True
    assert signal.reason == "host_probe_unavailable"
    assert "PermissionError" in signal.error and "access denied" not in signal.error
    assert signal.to_audit_dict()["available"] is False
    # The plain list still answers, so a run doesn't stop on a refused read.
    assert Win32AudioCaptureMonitor().active_capture_processes() == []


def test_a_call_that_was_seen_wins_over_a_denied_read(monkeypatch):
    _windows(
        monkeypatch,
        {
            **_QUIET,
            "microphone\\Hidden": _DENIED,
            "microphone\\NonPackaged\\C:#Apps#caller.exe": _IN_USE,
            "webcam": _DENIED,
        },
    )
    signal = HostAudioCameraAdapter(required=True).poll(1.0)
    assert signal.active is True and signal.reason == "mic:caller.exe"
    assert signal.available is False and signal.stale is False


def test_a_probe_that_raises_does_not_escape():
    def refuse():
        raise PermissionError("access denied")

    signal = HostAudioCameraAdapter(
        mic_provider=lambda: [], camera_provider=refuse
    ).poll(1.0)
    assert signal.active is False and signal.available is False
