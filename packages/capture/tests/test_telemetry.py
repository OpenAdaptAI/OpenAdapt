"""A recording is reported as counts and ranges, unless a person opts out."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from openadapt_capture import _telemetry_core as core
from openadapt_capture import recorder as recorder_module
from openadapt_capture import share, telemetry
from openadapt_capture.db import create_db, crud
from openadapt_capture.recorder import Recorder

PATIENT = "Jane Roe"


@pytest.fixture
def usage(monkeypatch, tmp_path_factory):
    for name in (
        *("DO_NOT_TRACK", "OPENADAPT_TELEMETRY", "OPENADAPT_TELEMETRY_ENABLED"),
        *("OPENADAPT_WORKSTATION_MODE", "OPENADAPT_POLICY_TOML"),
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
        config=config,
        share=lambda: config.write_text('[privacy]\nusage_stats = "share"\n'),
    )


def _capture(folder: Path) -> Path:
    """A small finished capture holding private text in every text column."""
    folder.mkdir()
    engine, session_class = create_db(str(folder / "recording.db"))
    session = session_class()
    recording = crud.insert_recording(
        session,
        {
            "timestamp": 1000.0,
            "monitor_width": 1920,
            "monitor_height": 1080,
            "double_click_interval_seconds": 0.5,
            "double_click_distance_pixels": 5,
            "platform": "darwin",
            "task_description": f"Update the chart for {PATIENT}",
            "config": {"capture_window": {"owner": "Google Chrome", "title": PATIENT}},
        },
    )
    names = ["move", "click", "click", "press", "press", "press", "release", "scroll"]
    for number, name in enumerate(names):
        at = 1001.0 + number
        crud.insert_action_event(
            session, recording, at, {"name": name, "key_char": "J", "mouse_x": 4242}
        )
    session.commit()
    session.close()
    engine.dispose()
    return folder


def _finished(folder: Path, **changed):
    facts = {
        "_worker_error": None,
        "_control_phase": "complete",
        "_control_started_at": 1000.0,
        "_control_finalized_at": 1012.0,
        "capture_dir": str(folder),
        "event_count": 8,
        "screen_count": 24,
        "video_frame_count": 120,
        "task_description": f"Update the chart for {PATIENT}",
    }
    return SimpleNamespace(**{**facts, **changed})


def _assert_uuid4_hex(value: object) -> None:
    assert isinstance(value, str)
    parsed = uuid.UUID(value)
    assert parsed.version == 4 and value == parsed.hex


def _assert_private(usage, folder: Path) -> None:
    stripped = []
    for payload in usage.sent:
        _assert_uuid4_hex(payload.get("distinct_id"))
        props = dict(payload.get("properties") or {})
        _assert_uuid4_hex(props.pop("session_id", None))
        stripped.append(
            {**{k: v for k, v in payload.items() if k != "distinct_id"}, "properties": props}
        )
    text = json.dumps(stripped)
    for private in ("Jane", "Roe", "Chrome", "chart", "4242", str(folder), folder.name):
        assert private not in text


def test_a_saved_recording(usage, tmp_path, monkeypatch) -> None:
    usage.share()
    monkeypatch.setattr(recorder_module, "stop_sequence_detected", False)
    folder = _capture(tmp_path / "jane-roe-chart")
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    telemetry.recording_finished(_finished(folder))

    (payload,) = usage.sent
    assert payload["event"] == "recording_stopped"
    props = payload["properties"]
    expected = {
        "duration_sec": 12,
        "action_count": 8,
        "click_count": 2,
        "key_event_count": 3,
        "scroll_count": 1,
        "screenshot_count": 24,
        "app_category": "browser",
        "fps_bucket": "5-10",
        "file_size_mb_bucket": "0-1",
        "stop_reason": "user",
        "outcome": "completed",
        "surface": "capture",
        "package": "openadapt-capture",
    }
    assert {key: props[key] for key in expected} == expected
    assert props["os_backend"] in core.PROPERTIES["os_backend"]
    _assert_private(usage, folder)
    # The sealed capture is unchanged, with no new SQLite files beside it.
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


def test_a_failed_recording_reports_a_class_not_a_message(usage, tmp_path) -> None:
    usage.share()
    folder = _capture(tmp_path / "jane-roe-chart")
    error = PermissionError(f"cannot write {folder}")
    telemetry.recording_finished(_finished(folder, _worker_error=error, _control_phase="failed"))
    (payload,) = usage.sent
    assert payload["event"] == "recording_failed"
    assert payload["properties"]["error_class"] == "PermissionError"
    assert payload["properties"]["stop_reason"] == "error"
    _assert_private(usage, folder)


def test_a_recording_that_never_started(usage, tmp_path) -> None:
    usage.share()
    telemetry.recording_finished(
        _finished(tmp_path / "missing", _control_phase="failed", event_count=0)
    )
    (payload,) = usage.sent
    assert payload["event"] == "recording_failed"
    assert payload["properties"]["stop_reason"] == "startup_incomplete"


def test_the_start_event_carries_the_category_not_the_window(usage) -> None:
    usage.share()
    config = SimpleNamespace(window_owner="Microsoft Excel", window_title=PATIENT)
    telemetry.recording_started(SimpleNamespace(_recording_config=config))
    (payload,) = usage.sent
    assert payload["event"] == "recording_started"
    assert payload["properties"]["app_category"] == "spreadsheet"
    assert "Jane" not in json.dumps(usage.sent) and "Excel" not in json.dumps(usage.sent)


def test_a_recording_is_reported_without_an_answer(usage, tmp_path) -> None:
    telemetry.recording_finished(_finished(_capture(tmp_path / "jane-roe-chart")))
    assert [payload["event"] for payload in usage.sent] == ["recording_stopped"]


@pytest.mark.parametrize("answer", ["off", "dnt", "env"])
def test_nothing_is_read_or_sent_after_an_opt_out(usage, tmp_path, monkeypatch, answer) -> None:
    if answer == "off":
        usage.config.write_text('[privacy]\nusage_stats = "off"\n')
    elif answer == "dnt":
        usage.share()
        monkeypatch.setenv("DO_NOT_TRACK", "1")
    else:
        monkeypatch.setenv("OPENADAPT_TELEMETRY", "0")

    def unread(*_args):
        raise AssertionError("the capture was read after an opt-out")

    monkeypatch.setattr(telemetry, "_facts", unread)
    telemetry.recording_started(SimpleNamespace())
    telemetry.recording_finished(_finished(tmp_path))
    telemetry.recording_exported("completed", tmp_path / "x.zip", scrubbed=True, redactions=1)
    assert usage.sent == []
    assert not (usage.config.parent / "telemetry_id").exists()


def test_the_recorder_reports_its_real_start_and_end(usage, tmp_path, monkeypatch) -> None:
    """The hooks run in the recorder's own threads, once each."""
    usage.share()

    def fails_after_starting(*, status_pipe, **_kwargs):
        status_pipe.send({"type": "record.started"})
        deadline = recorder_module.time.monotonic() + 5
        while not any(p["event"] == "recording_started" for p in usage.sent):
            assert recorder_module.time.monotonic() < deadline
            recorder_module.time.sleep(0.01)
        raise RuntimeError(f"writer lost {PATIENT}")

    monkeypatch.setattr(recorder_module, "record", fails_after_starting)
    recorder = Recorder(str(tmp_path / "jane-roe"), task_description=PATIENT)
    with pytest.raises(BaseException, match="writer lost"):
        with recorder:
            recorder._record_thread.join(10)
            recorder.check_health()
    assert [p["event"] for p in usage.sent] == ["recording_started", "recording_failed"]
    assert usage.sent[1]["properties"]["error_class"] == "RuntimeError"
    assert "Jane" not in json.dumps(usage.sent) and "jane" not in json.dumps(usage.sent)


def test_a_broken_hook_never_reaches_the_recorder(usage) -> None:
    usage.share()
    telemetry.recording_started(object())
    telemetry.recording_finished(object())
    assert usage.sent == []


def test_a_shared_recording(usage, tmp_path, monkeypatch) -> None:
    usage.share()
    folder = _capture(tmp_path / "jane-roe-chart")
    monkeypatch.setattr(share, "_ensure_wormhole", lambda: "wormhole", raising=False)
    monkeypatch.setattr(share, "_find_wormhole", lambda: "/usr/bin/wormhole")
    monkeypatch.setattr(share.subprocess, "run", lambda *_args, **_kwargs: None)
    assert share.send(str(folder), unscrubbed=True, reason=f"{PATIENT} agreed") == "sent"
    (payload,) = usage.sent
    props = payload["properties"]
    assert payload["event"] == "recording_exported"
    assert props["outcome"] == "completed"
    assert props["privacy_scrub_enabled"] is False
    assert props["redaction_count"] == 0
    _assert_private(usage, folder)


def test_a_scrubbed_share_reports_how_many_items(usage, tmp_path) -> None:
    usage.share()
    archive = tmp_path / "jane.zip"
    archive.write_bytes(b"x" * 10)
    telemetry.recording_exported("completed", archive, scrubbed=True, redactions=7)
    props = usage.sent[0]["properties"]
    assert (props["privacy_scrub_enabled"], props["redaction_count"]) == (True, 7)
    assert "jane" not in json.dumps(usage.sent)


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("Microsoft Excel", "spreadsheet"),
        ("EXCEL.EXE", "spreadsheet"),
        ("Google Chrome", "browser"),
        ("Visual Studio Code", "ide"),
        ("Microsoft Word", "document"),
        ("Figma", "design"),
        ("saplogon.exe", "erp_crm"),
        ("iTerm2", "terminal"),
        ("Microsoft Outlook", "communication"),
        ("pgAdmin 4", "database"),
        ("Finder", "file_manager"),
        ("Jane Roe's Charting Tool", "other"),
        ("Passwords", "other"),
        (None, "other"),
    ],
)
def test_app_category(name, category) -> None:
    assert telemetry.app_category(name) == category
    assert category in core.APP_CATEGORIES
