"""Usage stats for recordings. On unless a person turns them off.

The on/off rules, the closed event list and the sender are in
:mod:`openadapt_capture._telemetry_core`. This module turns a finished
recording into counts and ranges. It reads the capture's own database to count
event types and to sort the recorded application into a category. No title,
key, coordinate, path, task description or application name is sent. A failure
here never reaches the recorder.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from openadapt_capture import _telemetry_core as core

client = core.Telemetry("capture", "openadapt-capture")


# ---------------------------------------------------------------- app category

# Application name words -> category, most specific first. Matching is on whole
# words of the application's own name, never on a window title.
_APP_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ide",
        (
            "visual studio",
            "vs code",
            "vscode",
            "code",
            "xcode",
            "pycharm",
            "intellij",
            "webstorm",
            "android studio",
            "sublime text",
            "cursor",
            "eclipse",
        ),
    ),
    (
        "database",
        ("dbeaver", "datagrip", "pgadmin", "msaccess", "ssms", "tableplus", "access"),
    ),
    (
        "erp_crm",
        (
            "sap",
            "saplogon",
            "salesforce",
            "dynamics",
            "netsuite",
            "quickbooks",
            "odoo",
        ),
    ),
    ("spreadsheet", ("excel", "numbers", "calc", "soffice calc")),
    (
        "design",
        (
            "figma",
            "photoshop",
            "illustrator",
            "sketch",
            "indesign",
            "gimp",
            "inkscape",
            "blender",
            "autocad",
        ),
    ),
    (
        "communication",
        (
            "outlook",
            "mail",
            "thunderbird",
            "slack",
            "teams",
            "zoom",
            "discord",
            "messages",
            "whatsapp",
            "skype",
        ),
    ),
    (
        "terminal",
        (
            "terminal",
            "iterm",
            "iterm2",
            "powershell",
            "pwsh",
            "cmd",
            "windowsterminal",
            "konsole",
            "xterm",
            "alacritty",
            "kitty",
            "warp",
        ),
    ),
    ("file_manager", ("finder", "explorer", "nautilus", "dolphin", "thunar")),
    (
        "browser",
        (
            "chrome",
            "chromium",
            "firefox",
            "safari",
            "msedge",
            "edge",
            "brave",
            "opera",
            "vivaldi",
            "arc",
        ),
    ),
    (
        "document",
        (
            "word",
            "winword",
            "pages",
            "acrobat",
            "acrord32",
            "preview",
            "notepad",
            "textedit",
            "writer",
            "powerpoint",
            "powerpnt",
            "keynote",
        ),
    ),
)


def app_category(app_name: Any) -> str:
    """The category of an application, from its own name.

    Pass the application or process name (``"Google Chrome"``,
    ``"EXCEL.EXE"``). Only the category leaves this function.
    """
    if not isinstance(app_name, str):
        return "other"
    name = re.sub(r"\.(exe|app|bin)$", "", app_name.strip().lower())
    words = f" {' '.join(re.findall(r'[a-z0-9]+', name))} "
    for category, names in _APP_WORDS:
        if any(f" {candidate} " in words for candidate in names):
            return category
    return "other"


def os_backend() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux_wayland" if os.environ.get("WAYLAND_DISPLAY") else "linux_x11"
    return "other"


def recording_started(recorder: Any) -> None:
    """The recorder is ready and taking input."""
    if not client.enabled():
        return
    try:
        owner = recorder._recording_config.window_owner
        client.capture(
            "recording_started",
            {"os_backend": os_backend(), "app_category": app_category(owner)},
        )
    except Exception:
        pass


def recording_finished(recorder: Any) -> None:
    """The recorder reached its final state, saved or failed."""
    if not client.enabled():
        return
    try:
        error = recorder._worker_error
        facts = _facts(recorder)
        if recorder._control_phase == "complete" and error is None:
            client.capture("recording_stopped", {**facts, "outcome": "completed"})
            return
        client.capture(
            "recording_failed",
            {
                **facts,
                "error_code": "recorder_failed",
                "error_class": error,
                "stop_reason": "error" if error is not None else "startup_incomplete",
            },
        )
    except Exception:
        pass


def _facts(recorder: Any) -> dict[str, Any]:
    from openadapt_capture import recorder as recorder_module

    ended = recorder._control_finalized_at or time.time()
    seconds = max(0.0, ended - recorder._control_started_at)
    frames = recorder.video_frame_count or recorder.screen_count
    by_sequence = recorder_module.stop_sequence_detected
    facts: dict[str, Any] = {
        "duration_sec": seconds,
        "action_count": recorder.event_count,
        "screenshot_count": recorder.screen_count,
        "os_backend": os_backend(),
        "stop_reason": "stop_sequence" if by_sequence else "user",
    }
    if seconds:
        facts["fps_bucket"] = core.bucket("fps", frames / seconds)
    capture_dir = Path(recorder.capture_dir)
    facts["file_size_mb_bucket"] = core.bucket("size_mb", _size_mb(capture_dir))
    facts.update(_database_facts(capture_dir / "recording.db"))
    return facts


def _size_mb(folder: Path) -> float:
    total = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    return total / (1024 * 1024)


def _database_facts(path: Path) -> dict[str, Any]:
    """Event counts and the main application's category, read without a trace.

    The capture is sealed by now. ``immutable`` keeps SQLite from adding a
    journal or shared-memory file next to the sealed database.
    """
    if not path.is_file():
        return {}
    try:
        database = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return {}
    try:
        counts = dict(
            database.execute("SELECT name, COUNT(*) FROM action_event GROUP BY name")
        )
        return {
            "click_count": counts.get("click", 0),
            "key_event_count": counts.get("press", 0),
            "scroll_count": counts.get("scroll", 0),
            "app_category": app_category(_main_application(database)),
        }
    except sqlite3.Error:
        return {}
    finally:
        database.close()


def _main_application(database: sqlite3.Connection) -> str | None:
    """The recorded window's application, or the one seen most often."""
    for query in (
        "SELECT json_extract(config, '$.capture_window.owner') FROM recording",
        "SELECT json_extract(state, '$.meta.kCGWindowOwnerName') AS owner "
        "FROM window_event WHERE owner IS NOT NULL "
        "GROUP BY owner ORDER BY COUNT(*) DESC LIMIT 1",
    ):
        try:
            row = database.execute(query).fetchone()
        except sqlite3.Error:
            continue
        if row and isinstance(row[0], str):
            return row[0]
    return None


def recording_exported(
    outcome: str, archive: Path, *, scrubbed: bool, redactions: int
) -> None:
    """A person sent a recording to someone with ``capture share send``."""
    if not client.enabled():
        return
    try:
        client.capture(
            "recording_exported",
            {
                "outcome": outcome,
                "privacy_scrub_enabled": scrubbed,
                "redaction_count": redactions,
                "file_size_mb_bucket": core.bucket(
                    "size_mb", archive.stat().st_size / (1024 * 1024)
                ),
                "os_backend": os_backend(),
            },
        )
    except Exception:
        pass
