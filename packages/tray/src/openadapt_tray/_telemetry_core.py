"""Anonymous usage stats: on by default, with one command to turn them off.

This one file serves every OpenAdapt surface. It uses the standard library
only, does nothing at import time, and is copied byte for byte into the
packages that can't import the launcher (``openadapt_capture``,
``openadapt_desktop`` and ``openadapt_tray``, as ``_telemetry_core.py``);
``tests/test_telemetry.py`` fails when a copy differs. Edit
``openadapt/telemetry.py`` and copy it over the others.

On or off. :func:`telemetry_status` takes the first rule that decides:

1. The computer's ``policy.toml`` (:func:`system_policy_path`), written by IT,
   with ``[privacy].usage_stats = "off"``. ``OPENADAPT_POLICY_TOML`` can name a
   second policy file, never replace the first. A policy file that can't be
   read counts as off.
2. ``DO_NOT_TRACK=1``, ``OPENADAPT_TELEMETRY=0`` or
   ``OPENADAPT_TELEMETRY_ENABLED=false``: off.
3. ``OPENADAPT_TELEMETRY=1`` or ``OPENADAPT_TELEMETRY_ENABLED=true``: on.
4. The nearest ``pyproject.toml`` has ``[tool.openadapt] telemetry = false``.
5. ``~/.openadapt/config.toml`` has ``[privacy].usage_stats = "off"``, or
   ``~/.config/openadapt/telemetry.json`` has ``"enabled": false``.
6. Otherwise: on, also in CI (every event says ``is_ci``) and on managed runners.

``openadapt telemetry off`` and Desktop's Settings write rule 5. The last 20
requests stay in ``~/.openadapt/telemetry_recent.jsonl`` for
``openadapt telemetry inspect``.

Contents. :data:`EVENTS` lists every event and the only properties each may
carry. :data:`PROPERTIES` gives every property a closed type: a member of a
fixed set, a boolean, a bounded whole number, a list of known command-line flag
names, or the class name of a known exception. There is no free-text type, so
paths, addresses, window titles, typed text and flag values have nowhere to go.
A value that doesn't fit is dropped, or becomes ``"other"`` where the set has
that member.

Sending. Each event is one HTTPS request on a daemon thread with a 3-second
timeout. Failures are silent and redirects aren't followed. :func:`endpoint`
picks the address: OpenAdapt's own ingest address, unless
``OPENADAPT_TELEMETRY_ENDPOINT`` names another or a PostHog variable
(``OPENADAPT_POSTHOG_PROJECT_API_KEY``, ``OPENADAPT_POSTHOG_KEY``,
``OPENADAPT_POSTHOG_HOST``) asks for PostHog. A managed runner ignores those
variables and uses only the control plane its operator pinned, or OpenAdapt's
address when none is pinned.

The full list is in docs/design/telemetry-design.md.
"""

from __future__ import annotations

import atexit
import builtins
import contextlib
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, NamedTuple

#: Where events go unless :func:`endpoint` finds a reason to send them elsewhere.
INGEST_PATH = "/api/telemetry/ingest"
DEFAULT_ENDPOINT = f"https://app.openadapt.ai{INGEST_PATH}"
#: Public, write-only PostHog project key, the one the website ships. Used only
#: when a PostHog variable is set.
POSTHOG_PROJECT_KEY = "phc_935iWKc6O7u6DCp2eFAmK5WmCwv35QXMa6LulTJ3uqh"
POSTHOG_HOST = "https://us.i.posthog.com"
#: Seconds before one request is abandoned.
TIMEOUT_S = 3.0
#: Longest wait at process exit for events still being sent.
EXIT_FLUSH_S = 1.5
#: Events in flight at once, and events of one name per process. A loop around
#: a wrapped function must not start thousands of requests.
MAX_PENDING = 32
MAX_PER_EVENT = 200
#: Requests kept on this computer for ``openadapt telemetry inspect``.
RECENT_LIMIT = 20

#: Printed once, to a terminal, before the first command reports anything.
FIRST_RUN_NOTICE = (
    "OpenAdapt collects anonymous usage counts (command names, OS, Python version, "
    "exit code) to fix bugs and guide development.\n"
    "No screenshots, typed text, file paths, window titles, or arguments are ever "
    "collected.\n"
    "Inspect payloads: openadapt telemetry inspect | Disable: openadapt telemetry "
    "off (or DO_NOT_TRACK=1)\n"
    "Details: https://openadapt.ai/telemetry"
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


# --------------------------------------------------------------------- schema


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Every command, subcommand and option name OpenAdapt itself defines. A name
# outside these lists is reported as "other" (commands) or left out (flags).
_COMMAND_NAMES = _words(
    """
    accept add add-case add-requalification admit admit-local agent allow anchor
    answer api apply approve approve-batch approve-sanitized approver approver-grant
    archive at-rest attach attach-seal audit author authorize batch bench benchmark
    bind bind-record-checks boot-check browser-accessibility business-decision
    business-decisions calibrate campaign canary canary-record cancel capture
    certify check cleanup clear-hold close cohort-receipt collect compare compile
    compile-agent compose confirm confirm-surfaces connect connector console
    countersign create decide declare decline deferred demo demo-record deploy
    disable disallow disambiguate disclose doctor dossier down draft drills
    egress-audit eligibility emit-mcp emit-skill enable encrypt enroll entities
    estimate eval evict exceptions explain export file fleet flight flow for-each
    from-demo gate guard handoff health hooks import induce init inspect install
    intake item-approval jit judgment-cases kernel key keygen keys known-ids label
    learn ledger lint list local-seal login mark materialize-approved mcpify medplum
    mock narration no-outbound notices off on onboard pf plan policy pool prepare probe
    process profile proof propose propose-qualification proxy public pull purge push
    qualify quickstart readiness receipt reconcile record recovery redact-report
    register reject release repair replay report report-break report-run research
    resolve restart restore resume revert review review-sanitized roles rollback
    rotate-token route run run-case sample sanitize scaffold-verifier schema seal
    sections send serve serve-execute serve-reward service services set-effect
    set-identity set-risk settle setup shadow show shred sign sign-policy
    silent-saves simulate skill stage standard-changes start status stop submit
    summary support-bundle teach teach-authorization teach-branch telemetry test timestamp
    timestamp-baseline train triage trust trust-runner tutorial undo uninstall up
    validate-hosted variants verify verify-run version view visualize watch workflow
    wrap wrap-dispatch
    """
)

_FLAG_NAMES = _words(
    """
    actor-role agent agent-request allow-actions allow-model-grounding
    allow-plaintext-token allow-surface-override allow-test-key allow-trusted-code
    allow-unencrypted allow-unenforced-egress allow-unsigned alpha-max api-actuator
    app approve-unverified-writes arl attend attest-non-phi audio audit-sample
    authorization authorize-uncertain-retry auto-approve backend benchmark break-it
    browser by calendar capture capture-network check checkpoint client cohort-id
    complete-read config contracts count delta demo demo-app destination-kind
    device-name dir disable display-base dry-run durable duration enable event-uid
    exclude-already-sampled explain fault-gate force found guard guided headed
    headless held-out help hold host human-yield i-accept-unscrubbed image input
    install-browser interactive interactive-record json key-dir ledger ledger-row
    limit linux-allow-physical-input list local-grounding max-samples min-samples model
    more name narration-model no-audio no-auto-repair no-break no-browser
    no-confirm-params no-egress-block no-encrypt no-hold no-input no-ledger-row
    no-open no-receipt no-restart no-revert no-save no-scrub no-teach no-video
    observe-only once open out output overwrite own owner pagination-complete
    pagination-incomplete pairing path pause-on-call pixel-verify-enabled platform
    pool-name port print-service probe-baseline probe-reads production public-key
    rate rdp-host reason receipts receipts-dir recording recurrence refresh-trust
    remote-decisions report require-approval reset revert roll-back runtime
    sample-rate secret-ref seed seed-mockmed self-repair server show-browser since
    start state state-dir status stop-before-effect storage strict strict-templates
    task tasks title token trusted-host undo uri url verbose verify version video watch
    with-check workers worklist write yes
    """
)

APP_CATEGORIES = _words(
    "spreadsheet browser ide document design erp_crm terminal communication "
    "database file_manager other"
)
FRAMEWORKS = _words(
    "python_callable browser_use langchain langgraph openai_agents openai anthropic "
    "crewai autogen llama_index pydantic_ai smolagents google_adk playwright "
    "openadapt other"
)
#: Screens and tabs. Desktop's window sends its route name, never its id.
VIEWS = _words(
    "tasks needs stops results sample check run advanced setup library record "
    "qualify watch teach runner portal settings login welcome desktop_app "
    "cloud_dashboard needs_attention other"
)
ONBOARDING_STEPS = _words(
    "welcome recording_setup record review qualification executing reconciliation "
    "result qualification_after_result complete"
)
SETTING_KEYS = _words(
    "hosted_host deployment_lane poll_interval_s update_check runner shadow_mode "
    "phone_portal cloud_sync other"
)
OUTCOMES = _words(
    "completed failed cancelled refused unknown success halt promoted not_promoted "
    "passed not_passed confirmed refuted uncertain blocked unchecked verified "
    "not_verified VERIFIED COMPLETED_UNVERIFIED HALTED FAILED PASSED ROLLED_BACK"
)

_BUCKETS: dict[str, tuple[tuple[float, str], ...]] = {
    "fps": ((1, "0-1"), (5, "1-5"), (10, "5-10"), (15, "10-15"), (30, "15-30")),
    "size_mb": (
        (1, "0-1"),
        (10, "1-10"),
        (50, "10-50"),
        (100, "50-100"),
        (500, "100-500"),
        (1000, "500-1000"),
    ),
    "minutes": (
        (1, "0-1"),
        (5, "1-5"),
        (15, "5-15"),
        (30, "15-30"),
        (60, "30-60"),
        (240, "60-240"),
    ),
}
_BUCKET_TOP = {"fps": "30+", "size_mb": "1000+", "minutes": "240+"}


def bucket(kind: str, value: float) -> str:
    """The range ``value`` falls in; a bound belongs to the range below it."""
    for upper, label in _BUCKETS[kind]:
        if value <= upper:
            return label
    return _BUCKET_TOP[kind]


def _bucket_names(kind: str) -> frozenset[str]:
    return frozenset(label for _, label in _BUCKETS[kind]) | {_BUCKET_TOP[kind]}


BOOL = "bool"
COUNT = "count"
FLAGS = "flags"
ERROR = "error"

#: Property name -> its closed type: a set of allowed strings, or one of
#: ``BOOL``, ``COUNT``, ``FLAGS`` and ``ERROR``.
PROPERTIES: dict[str, frozenset[str] | str] = {
    "surface": _words(
        "cli capture desktop tray wrap_sdk seal engine controller dispatch consent "
        "window"
    ),
    # command line
    "command": _COMMAND_NAMES | {"none", "other"},
    "subcommand": _COMMAND_NAMES | {"none", "other"},
    "flags": FLAGS,
    "duration_ms": COUNT,
    "exit_code": COUNT,
    "error_class": ERROR,
    # recorder
    "duration_sec": COUNT,
    "action_count": COUNT,
    "click_count": COUNT,
    "key_event_count": COUNT,
    "scroll_count": COUNT,
    "screenshot_count": COUNT,
    "app_category": APP_CATEGORIES,
    "os_backend": _words("macos windows linux_x11 linux_wayland other"),
    "privacy_scrub_enabled": BOOL,
    "redaction_count": COUNT,
    "fps_bucket": _bucket_names("fps"),
    "file_size_mb_bucket": _bucket_names("size_mb"),
    "stop_reason": _words("user stop_sequence error startup_incomplete other"),
    # Desktop and tray
    "mode": _words("governed replay fix branch flow native manual automatic"),
    "outcome": OUTCOMES,
    "error_code": _words("start_failed stop_failed finalize_failed recorder_failed"),
    "update_available": BOOL,
    "active_minutes_bucket": _bucket_names("minutes"),
    "step": ONBOARDING_STEPS,
    "accessibility": BOOL,
    "screen_recording": BOOL,
    "input_monitoring": BOOL,
    "view": VIEWS,
    "setting": SETTING_KEYS,
    "method": _words("browser paste pairing"),
    "check": _words("practice qualification_case certification"),
    "count": COUNT,
    # wrap and Seals
    "framework": FRAMEWORKS,
    "wrap_path": _words("callable proxy transducer auto_compile"),
    "step_count": COUNT,
    "reopen_checked": BOOL,
    "checked_how": _words(
        "caller_check system_of_record reopened separate_session same_screen "
        "unchecked other"
    ),
    "latency_ms": COUNT,
    "receipt_kind": _words("file folder link other"),
}

_CLI = ("command", "subcommand", "flags")
_RECORDING = (
    "duration_sec",
    "action_count",
    "click_count",
    "key_event_count",
    "scroll_count",
    "screenshot_count",
    "app_category",
    "os_backend",
    "privacy_scrub_enabled",
    "redaction_count",
    "fps_bucket",
    "file_size_mb_bucket",
    "stop_reason",
)
_RUN = ("mode", "outcome", "error_code", "error_class", "duration_ms")

_EVENT_KEYS: dict[str, tuple[str, ...]] = {
    # command line
    "cli_command_invoked": _CLI,
    "cli_command_completed": (*_CLI, "duration_ms", "exit_code"),
    "cli_command_failed": (*_CLI, "duration_ms", "exit_code", "error_class"),
    # recorder, Desktop and tray
    "recording_started": ("mode", "app_category", "os_backend", "fps_bucket"),
    "recording_paused": _RECORDING,
    "recording_resumed": _RECORDING,
    "recording_stopped": ("mode", "outcome", *_RECORDING),
    "recording_failed": ("mode", "error_code", "error_class", *_RECORDING),
    "recording_exported": ("outcome", "error_class", *_RECORDING),
    # Desktop and tray
    "app_opened": (),
    "app_closed": ("active_minutes_bucket",),
    "session_heartbeat": ("active_minutes_bucket",),
    "onboarding_step_viewed": ("step",),
    "onboarding_step_completed": ("step",),
    "onboarding_completed": (),
    "permission_check_result": (
        "accessibility",
        "screen_recording",
        "input_monitoring",
    ),
    "view_navigated": ("view",),
    "settings_changed": ("setting",),
    "replay_started": _RUN,
    "replay_stopped": _RUN,
    "replay_failed": _RUN,
    "teach_started": _RUN,
    "teach_completed": _RUN,
    "workflow_created": ("mode",),
    "workflow_compiled": _RUN,
    "workflow_run_started": _RUN,
    "workflow_run_succeeded": _RUN,
    "workflow_run_failed": _RUN,
    "verify_check_completed": ("check", "outcome", "error_class", "duration_ms"),
    "cloud_signin_started": ("method",),
    "cloud_signin_completed": ("method", "duration_ms"),
    "cloud_signin_failed": ("method", "error_class", "duration_ms"),
    "update_check": ("update_available",),
    "update_clicked": (),
    "crash_recovered": ("count",),
    # wrap and Seals
    "wrap_initialized": ("framework", "wrap_path", "reopen_checked"),
    "wrap_run_completed": (
        "framework",
        "wrap_path",
        "step_count",
        "outcome",
        "reopen_checked",
        "latency_ms",
        "error_class",
    ),
    "wrap_reopen_check_result": (
        "framework",
        "wrap_path",
        "outcome",
        "checked_how",
        "latency_ms",
    ),
    "seal_verified": ("outcome", "receipt_kind", "latency_ms", "error_class"),
}

#: Event name -> the only caller properties it may carry.
EVENTS: dict[str, frozenset[str]] = {
    name: frozenset((*keys, "surface")) for name, keys in _EVENT_KEYS.items()
}

_MAX_COUNT = 10**9
_MAX_FLAGS = 24

# Exceptions whose class name OpenAdapt or a library it drives defines. Another
# exception is reported as its nearest listed base class, because a caller's
# own class name could say something about their work.
_ERROR_MODULES = frozenset(
    {
        "builtins",
        "asyncio",
        "click",
        "concurrent",
        "http",
        "httpx",
        "json",
        "playwright",
        "pydantic_core",
        "socket",
        "sqlalchemy",
        "sqlite3",
        "ssl",
        "subprocess",
        "urllib",
    }
)
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def error_class(value: Any) -> str | None:
    """A known exception class name for ``value``, never its message."""
    if isinstance(value, BaseException):
        value = type(value)
    if isinstance(value, type) and issubclass(value, BaseException):
        for cls in value.__mro__:
            root = (cls.__module__ or "").partition(".")[0]
            known = root in _ERROR_MODULES or f"{root}_".startswith("openadapt_")
            if known and _ERROR_NAME.fullmatch(cls.__name__):
                return cls.__name__
        return None
    if isinstance(value, str):
        found = getattr(builtins, value, None)
        if isinstance(found, type) and issubclass(found, BaseException):
            return value
    return None


def _clean(kind: frozenset[str] | str, value: Any) -> Any:
    """``value`` if it fits its closed type, else None."""
    if isinstance(kind, frozenset):
        if not isinstance(value, str):
            return None
        if value in kind:
            return str(value)
        return "other" if "other" in kind else None
    if kind == BOOL:
        return value if isinstance(value, bool) else None
    if kind == COUNT:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value):
            return None
        return max(0, min(_MAX_COUNT, round(value)))
    if kind == FLAGS:
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None
        names = {str(v).lstrip("-") for v in value if isinstance(v, str)}
        return sorted(names & _FLAG_NAMES)[:_MAX_FLAGS]
    if kind == ERROR:
        return error_class(value)
    return None


def sanitize(
    properties: Mapping[str, Any] | None, *, event: str | None = None
) -> dict[str, Any]:
    """Only the listed properties, each reduced to its closed type.

    With ``event``, only the properties that event may carry.
    """
    allowed = EVENTS.get(event, frozenset()) if event is not None else PROPERTIES
    out: dict[str, Any] = {}
    for key, value in (properties or {}).items():
        if key not in allowed or key not in PROPERTIES or value is None:
            continue
        cleaned = _clean(PROPERTIES[key], value)
        if cleaned is not None:
            out[key] = cleaned
    return out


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


# ------------------------------------------------------------------- on or off


class TelemetryStatus(NamedTuple):
    """Whether usage stats are on, and the rule that decided it."""

    enabled: bool
    source: str


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip().lower()


def system_policy_path() -> Path:
    """The computer-wide file an IT team manages. No variable replaces it."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/OpenAdapt/policy.toml")
    if sys.platform == "win32":
        root = os.environ.get("ProgramData") or r"C:\ProgramData"
        return Path(root) / "OpenAdapt" / "policy.toml"
    return Path("/etc/openadapt/policy.toml")


def policy_opt_out() -> Path | None:
    """The policy file that turns usage stats off, if one does.

    ``OPENADAPT_POLICY_TOML`` adds a file. It can add a no, but can't hide one.
    """
    extra = (os.environ.get("OPENADAPT_POLICY_TOML") or "").strip()
    paths = [system_policy_path(), *([Path(extra)] if extra else [])]
    return next((path for path in paths if _opts_out(path, _toml_says_off)), None)


def config_path() -> Path:
    """The person's settings file, shared with Desktop."""
    override = (os.environ.get("OPENADAPT_CONFIG_TOML") or "").strip()
    return Path(override) if override else Path.home() / ".openadapt" / "config.toml"


def legacy_config_path() -> Path:
    """The settings file of the separate ``openadapt-telemetry`` package."""
    return Path.home() / ".config" / "openadapt" / "telemetry.json"


def _file_state(path: Path) -> str:
    """Identifies one version of the file, so it is parsed once per change."""
    stat = path.stat()
    return f"{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"


_file_cache: dict[str, tuple[str, bool]] = {}


def _opts_out(path: Path, says_off: Callable[[str], bool]) -> bool:
    """Whether the file says off. A missing one doesn't; an unreadable one does."""
    try:
        state = _file_state(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    cached = _file_cache.get(str(path))
    if cached is not None and cached[0] == state:
        return cached[1]
    try:
        off = says_off(path.read_text(encoding="utf-8"))
    except OSError:
        return True  # Maybe only for a moment, so it isn't remembered.
    except (ValueError, RecursionError):
        off = True
    _file_cache[str(path)] = (state, off)
    return off


def _is_no(value: Any) -> bool:
    return str(value).strip().lower() in _FALSY


def _toml_says_off(text: str) -> bool:
    import tomllib

    privacy = tomllib.loads(text).get("privacy", {})
    return not isinstance(privacy, dict) or _is_no(privacy.get("usage_stats"))


def _json_says_off(text: str) -> bool:
    data = json.loads(text)
    return not isinstance(data, dict) or _is_no(data.get("enabled"))


def _pyproject_says_off(text: str) -> bool:
    import tomllib

    table: Any = tomllib.loads(text)
    for name in ("tool", "openadapt"):
        table = table.get(name, {})
        if not isinstance(table, dict):
            return True
    return _is_no(table.get("telemetry"))


def _repository_opts_out() -> bool:
    folder = Path.cwd()
    for parent in (folder, *folder.parents):
        project = parent / "pyproject.toml"
        if project.is_file():
            return _opts_out(project, _pyproject_says_off)
    return False


def _environment_status() -> TelemetryStatus | None:
    """What the environment decides, if anything. Any "no" beats a "yes"."""
    if _env("DO_NOT_TRACK") in _TRUTHY:
        return TelemetryStatus(False, "env:DO_NOT_TRACK")
    names = ("OPENADAPT_TELEMETRY", "OPENADAPT_TELEMETRY_ENABLED")
    for answer, words in ((False, _FALSY), (True, _TRUTHY)):
        for name in names:
            if _env(name) in words:
                return TelemetryStatus(answer, f"env:{name}")
    return None


def telemetry_status() -> TelemetryStatus:
    """``(enabled, source)``. Writes nothing and makes no install id."""
    try:
        if policy_opt_out() is not None:
            return TelemetryStatus(False, "mdm_policy")
        decided = _environment_status()
        if decided is not None:
            return decided
        if _repository_opts_out():
            return TelemetryStatus(False, "pyproject.toml")
        if _opts_out(config_path(), _toml_says_off):
            return TelemetryStatus(False, "config.toml")
        if _opts_out(legacy_config_path(), _json_says_off):
            return TelemetryStatus(False, "telemetry.json")
        return TelemetryStatus(True, "default")
    except (OSError, RuntimeError, ValueError):  # No home or working folder.
        return TelemetryStatus(False, "error")


def enabled() -> bool:
    """Whether usage stats are on right now. Checked again for every event."""
    return telemetry_status().enabled


@contextlib.contextmanager
def _folder_lock(folder: Path) -> Iterator[None]:
    """One writer at a time across processes, with openadapt-telemetry's locks.

    A disk that can't lock (some network homes) is written without one.
    """
    if sys.platform == "win32":
        import msvcrt

        flags = os.O_CREAT | os.O_RDWR | os.O_TEMPORARY
        handle = os.open(folder / "telemetry_recent.lock", flags, 0o600)
        with os.fdopen(handle, "r+b") as lock:
            with contextlib.suppress(OSError):
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            yield
    else:
        import fcntl

        handle = os.open(folder, os.O_RDONLY)
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            os.close(handle)


def _write_private(path: Path, text: str) -> None:
    """Replace a file in one step. A new one is readable by its owner only."""
    path = path.resolve()  # Keep a link to a settings file a link.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


_PRIVACY_TABLE = re.compile(r"\s*\[\s*privacy\s*\]\s*(#.*)?")
_ANY_TABLE = re.compile(r"\s*\[")
_USAGE_STATS = re.compile(
    r"""(\s*usage_stats\s*=\s*)("[^"]*"|'[^']*'|[^\s#]+)(\s*(?:#.*)?)"""
)


def _with_usage_stats(text: str, choice: str) -> str:
    """``text`` with ``[privacy].usage_stats`` set and every other line kept."""
    import tomllib

    expected = tomllib.loads(text)
    privacy = expected.setdefault("privacy", {})
    if not isinstance(privacy, dict):
        raise ValueError("[privacy] isn't a table")  # noqa: TRY004
    privacy["usage_stats"] = choice

    end = "\r\n" if "\r\n" in text else "\n"
    lines = re.split(r"\r?\n", text)
    if not lines[-1]:
        lines.pop()
    new = f'usage_stats = "{choice}"'
    table = next((i for i, x in enumerate(lines) if _PRIVACY_TABLE.fullmatch(x)), None)
    if table is None:
        lines += [*([""] if lines else []), "[privacy]", new]
    else:
        for number in range(table + 1, len(lines)):
            found = _USAGE_STATS.fullmatch(lines[number])
            if found:
                lines[number] = f'{found[1]}"{choice}"{found[3]}'
                break
            if _ANY_TABLE.match(lines[number]):
                lines.insert(table + 1, new)
                break
        else:
            lines.insert(table + 1, new)
    changed = end.join(lines) + end
    # An unusual layout must never cost the person another setting.
    if tomllib.loads(changed) != expected:
        raise ValueError("the [privacy] table has a layout this can't edit")
    return changed


def set_telemetry_enabled(enabled: bool) -> None:
    """Save the person's choice. Off also deletes the install id and the kept requests.

    Raises ``OSError`` or ``ValueError`` when the choice can't be saved. An
    environment variable or a policy file can still decide otherwise; ask
    :func:`telemetry_status` afterwards.
    """
    path = config_path()
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        text = ""
    _write_private(path, _with_usage_stats(text, "share" if enabled else "off"))
    # A file the other package made keeps saying the same thing. A damaged one
    # already counts as off, and is left for the person to look at.
    with contextlib.suppress(OSError, ValueError, RecursionError):
        other = legacy_config_path()
        if other.exists():
            settings = json.loads(other.read_text(encoding="utf-8"))
            if isinstance(settings, dict):
                settings["enabled"] = bool(enabled)
                _write_private(other, json.dumps(settings, indent=2) + "\n")
    if not enabled:
        _forget_install()


# ---------------------------------------------------------------- install facts

_install_lock = threading.Lock()
_install_cache: dict[str, tuple[str, float, bool]] = {}


def _read_install_id(path: Path) -> str | None:
    """A stored id, in either form OpenAdapt packages write, or None."""
    try:
        value = path.read_text(encoding="ascii").strip()
    except (FileNotFoundError, ValueError):
        return None
    if re.fullmatch(r"[0-9a-f]{32}", value):
        return value
    if re.fullmatch(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", value):
        return value if uuid.UUID(value).version == 4 else None
    return None


def _install() -> tuple[str, float, bool]:
    """``(id, created_at, first_run)``. Writes the id on first use.

    ``telemetry_id`` holds only the random id. The ``openadapt-telemetry``
    package shares the file and writes a hyphenated UUID, so a valid id in
    either form is kept as it is. ``telemetry_distinct_id`` is that package's
    earlier name for the file. The creation time is kept next to the id.
    """
    folder = config_path().parent
    with _install_lock:
        cached = _install_cache.get(str(folder))
        if cached is not None:
            return cached
        id_path, created_path = folder / "telemetry_id", folder / "telemetry_created_at"
        value, created, first = uuid.uuid4().hex, time.time(), False
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _folder_lock(folder):  # Two commands started together share one.
                stored = None
                for path in (id_path, folder / "telemetry_distinct_id"):
                    stored = _read_install_id(path)
                    if stored is not None:
                        value, created = stored, path.stat().st_mtime
                        break
                if stored is not None:
                    with contextlib.suppress(OSError, ValueError):
                        created = float(created_path.read_text().strip())
                if stored is None or path != id_path:
                    _write_private(id_path, value)
                    _write_private(created_path, f"{created:.0f}")
                    first = stored is None
        except OSError:
            pass  # A read-only home: this process gets an id of its own.
        _install_cache[str(folder)] = (value, created, first)
        return _install_cache[str(folder)]


def _forget_install() -> None:
    """Delete the install id and every file that holds a copy of it."""
    folder = config_path().parent
    names = ("telemetry_distinct_id", "telemetry_id", "telemetry_created_at")
    with _install_lock, _folder_lock(folder):
        _install_cache.pop(str(folder), None)
        for path in (*(folder / name for name in names), _recent_path()):
            path.unlink(missing_ok=True)


def stored_install_id() -> str | None:
    """The install id if there is one. Never makes one."""
    try:
        return _read_install_id(config_path().parent / "telemetry_id")
    except OSError:
        return None


def install_id() -> str:
    """A random id made on this computer, not derived from anything about it."""
    return _install()[0]


def days_since_install() -> int:
    """Whole days since the install id was made."""
    created = _install()[1]
    age = time.time() - created if math.isfinite(created) else 0
    return max(0, min(36500, int(age // 86400)))


def is_first_run() -> bool:
    """Whether this process made the install id."""
    return _install()[2]


_session: tuple[int, str] | None = None


def session_id() -> str:
    """A random id for this process."""
    global _session
    if _session is None or _session[0] != os.getpid():
        _session = (os.getpid(), uuid.uuid4().hex)
    return _session[1]


# --------------------------------------------------------------------- context


def os_name() -> str:
    names = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}
    return names.get(platform.system(), "other")


def arch_name() -> str:
    machine = platform.machine().lower()
    if machine in {"amd64", "x64", "x86_64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    return "x86" if machine in {"i386", "i686", "x86"} else "other"


def _version_text(value: Any, parts: int = 3) -> str:
    """Leading version numbers and a short release tag, or ``"unknown"``."""
    match = re.match(
        rf"\d{{1,5}}(?:\.\d{{1,5}}){{0,{parts - 1}}}(?:(?:a|b|rc|\.dev|\.post)\d{{1,4}})?",
        str(value or ""),
    )
    return match.group(0) if match else "unknown"


def _os_version() -> str:
    system = platform.system()
    if system == "Darwin":
        return _version_text(platform.mac_ver()[0], 2)
    if system == "Windows":
        return _version_text(platform.version(), 3)
    return _version_text(platform.release(), 2)


_CI_VARIABLES = (
    "CI",
    "CONTINUOUS_INTEGRATION",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "JENKINS_URL",
    "TRAVIS",
    "CIRCLECI",
    "BUILDKITE",
    "AZURE_PIPELINES",
    "TF_BUILD",
    "CODEBUILD_BUILD_ID",
    "TEAMCITY_VERSION",
    "BITBUCKET_BUILD_NUMBER",
)


def is_ci() -> bool:
    return any(os.environ.get(name) for name in _CI_VARIABLES)


def is_internal() -> bool:
    """CI, or a computer marked as an OpenAdapt developer's."""
    marked = any(_env(n) in _TRUTHY for n in ("OPENADAPT_INTERNAL", "OPENADAPT_DEV"))
    return marked or is_ci()


def _is_container() -> bool:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return True
    return any(os.path.exists(p) for p in ("/.dockerenv", "/run/.containerenv"))


def _install_method(package: str) -> str:
    if getattr(sys, "frozen", False):
        return "installer"
    prefix = sys.prefix.replace("\\", "/").lower()
    if "/uv/tools/" in prefix:
        return "uv_tool"
    if "/uv/" in prefix and ("/archive-v" in prefix or "/environments-v" in prefix):
        return "uvx"
    if "/pipx/" in prefix:
        return "pipx"
    try:
        from importlib.metadata import distribution

        direct = distribution(package).read_text("direct_url.json")
        if direct and json.loads(direct).get("dir_info", {}).get("editable"):
            return "source"
    except (ImportError, OSError, ValueError, AttributeError):
        return "source"  # No installed distribution: a source checkout.
    if os.path.isdir(os.path.join(sys.prefix, "conda-meta")):
        return "conda"
    return "pip"


def _has_gpu() -> bool:
    """A cheap look for a usable GPU that imports and runs nothing."""
    if sys.platform == "darwin":
        return arch_name() == "arm64"
    return os.path.exists("/dev/nvidia0") or shutil.which("nvidia-smi") is not None


@lru_cache(maxsize=8)
def _app_version(package: str) -> str:
    try:
        from importlib.metadata import version

        return _version_text(version(package))
    except (ImportError, OSError, ValueError):
        return "unknown"


@lru_cache(maxsize=8)
def _static_context(package: str) -> tuple[tuple[str, Any], ...]:
    return (
        ("python_version", f"{sys.version_info[0]}.{sys.version_info[1]}"),
        ("os", os_name()),
        ("os_version", _os_version()),
        ("arch", arch_name()),
        ("install_method", _install_method(package)),
        ("is_container", _is_container()),
        ("has_gpu", _has_gpu()),
    )


def context(surface: str, package: str, app_version: str | None = None) -> dict:
    """What every event says about the install. Call only when enabled."""
    return {
        "surface": surface,
        "package": package,
        "app_version": _version_text(app_version)
        if app_version
        else _app_version(package),
        **dict(_static_context(package)),
        "is_ci": is_ci(),
        "is_internal": is_internal(),
        "session_id": session_id(),
        "is_first_run": is_first_run(),
        "days_since_install": days_since_install(),
    }


# --------------------------------------------------------------------- sending


#: Modes of a runner its operator manages. It contacts only pinned addresses.
_RUNNER_MODES = frozenset({"workstation-runner", "headless-daemon"})

#: ``https://host[:port]``, then any path. No user name, password or bare host.
_HTTPS_URL = re.compile(
    r"(https://((?:[a-z0-9-]+\.)*[a-z0-9-]+|\[[0-9a-f:]+\])(?::\d{1,5})?)(?:/\S*)?",
    re.IGNORECASE,
)


class Endpoint(NamedTuple):
    """The address of one request. Only PostHog needs a project key."""

    url: str
    api_key: str | None = None


def _is_managed_runner() -> bool:
    mode = _env("OPENADAPT_WORKSTATION_MODE").replace("_", "-")
    return mode in _RUNNER_MODES


def _control_planes() -> Iterator[str]:
    """Every control plane this computer is set up with, in Desktop's order."""
    names = ("CONTROL_PLANE_ORIGIN", "CLOUD_URL", "HOSTED_HOST")
    for name in names:
        yield (os.environ.get(f"OPENADAPT_{name}") or "").strip()
    import tomllib

    try:
        settings = tomllib.loads(config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    hosted = settings.get("hosted")
    for value in (
        hosted.get("host") if isinstance(hosted, dict) else None,
        settings.get("hosted_host"),
    ):
        yield str(value or "").strip()


def _runner_endpoint() -> Endpoint | None:
    """The first control plane that isn't OpenAdapt's, or OpenAdapt's address.

    A pinned address that isn't valid HTTPS means no request at all: falling
    back to OpenAdapt would contact a host the operator didn't choose.
    """
    for value in filter(None, _control_planes()):
        match = _HTTPS_URL.fullmatch(value)
        if match is None:
            return None
        if not f".{match[2].lower()}".endswith(".openadapt.ai"):
            return Endpoint(match[1] + INGEST_PATH)
    return Endpoint(DEFAULT_ENDPOINT)


def endpoint() -> Endpoint | None:
    """Where events go now, or None when the configured address isn't valid."""
    if _is_managed_runner():
        try:
            return _runner_endpoint()
        except (OSError, ValueError, RecursionError):  # Its pin can't be read.
            return None
    url = (os.environ.get("OPENADAPT_TELEMETRY_ENDPOINT") or "").strip()
    if url:
        return Endpoint(url) if _HTTPS_URL.fullmatch(url) else None
    names = ("OPENADAPT_POSTHOG_PROJECT_API_KEY", "OPENADAPT_POSTHOG_KEY")
    given = ((os.environ.get(name) or "").strip() for name in names)
    key = next(filter(None, given), "")
    host = (os.environ.get("OPENADAPT_POSTHOG_HOST") or "").strip()
    if not key and not host:
        return Endpoint(DEFAULT_ENDPOINT)
    key, host = key or POSTHOG_PROJECT_KEY, host or POSTHOG_HOST
    if not key.startswith("phc_") or not _HTTPS_URL.fullmatch(host):
        return None
    return Endpoint(f"{host.rstrip('/')}/capture/", key)


def request_body(
    to: Endpoint, event: str, properties: Mapping[str, Any], package: str
) -> dict[str, Any]:
    """One request, in the form both OpenAdapt's address and PostHog read."""
    return {
        **({"api_key": to.api_key} if to.api_key else {}),
        "event": event,
        "distinct_id": install_id(),
        "properties": {
            **properties,
            "$lib": package,
            "$process_person_profile": False,
            "$geoip_disable": True,
        },
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
    }


def _post(url: str, payload: dict[str, Any]) -> None:
    import ssl
    import urllib.request

    try:  # Some macOS Pythons have no certificates of their own.
        import certifi

        tls = ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError):
        tls = ssl.create_default_context()

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        """A redirect could lead to a host nobody chose, so it is an error."""

        def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    opener = urllib.request.build_opener(
        NoRedirect, urllib.request.HTTPSHandler(context=tls)
    )
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "openadapt-usage-stats",
        },
        method="POST",
    )
    with opener.open(request, timeout=TIMEOUT_S):
        pass


def _recent_path() -> Path:
    return config_path().parent / "telemetry_recent.jsonl"


def _without_key(payload: Mapping[str, Any]) -> dict[str, Any]:
    hidden = {"api_key": "[redacted]"} if "api_key" in payload else {}
    return {**payload, **hidden}


def _remember(payload: Mapping[str, Any]) -> None:
    """Keep a copy of one request for the person to read."""
    path = _recent_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _folder_lock(path.parent):
        if not enabled():  # Turned off since, and the file is already deleted.
            return
        kept = recent_events(RECENT_LIMIT - 1)
        lines = [json.dumps(p) for p in (*kept, _without_key(payload))]
        _write_private(path, "\n".join(lines) + "\n")


def recent_events(limit: int = 10) -> list[dict[str, Any]]:
    """The last requests from this computer, oldest first, without the key."""
    try:
        lines = _recent_path().read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    found = []
    for line in lines:
        with contextlib.suppress(ValueError, RecursionError):
            payload = json.loads(line)
            if isinstance(payload, dict):
                found.append(_without_key(payload))
    return found[-min(limit, RECENT_LIMIT) :] if limit > 0 else []


def deliver(
    url: str, payload: dict[str, Any], post: Callable[[str, dict[str, Any]], Any]
) -> None:
    """Send one request from a sender thread, unless the answer became no."""
    if not enabled():
        return
    with contextlib.suppress(Exception):
        _remember(payload)
    with contextlib.suppress(Exception):
        post(url, payload)


def quietly(report: Callable[..., None]) -> Callable[..., None]:
    """A report that never disturbs the work it reports on."""

    @wraps(report)
    def run(*args: Any, **kwargs: Any) -> None:
        with contextlib.suppress(Exception):
            report(*args, **kwargs)

    return run


def maybe_print_first_run_notice(quiet: bool = False) -> None:
    """Say once, on a terminal, that usage stats are on and how to stop them.

    Call it from an interactive command before anything is sent. Without a
    terminal it prints nothing and leaves the notice for a later command.
    """
    try:
        if quiet or sys.stderr is None or not sys.stderr.isatty() or not enabled():
            return
        marker = config_path().parent / "telemetry_notice_shown"
        try:
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return
        except OSError:
            pass  # A read-only home. Saying it again beats not saying it.
        print(FIRST_RUN_NOTICE, file=sys.stderr)
    except (OSError, ValueError):
        return


_pending: set[threading.Thread] = set()
_sent: dict[str, int] = {}
_send_lock = threading.Lock()
_flush_registered = False


def _start(target: Callable[[], None]) -> None:
    """Run ``target`` on a daemon thread that :func:`flush` can wait for."""
    global _flush_registered

    def run() -> None:
        try:
            target()
        finally:
            with _send_lock:
                _pending.discard(threading.current_thread())

    thread = threading.Thread(target=run, name="oa-telemetry", daemon=True)
    with _send_lock:
        if len(_pending) >= MAX_PENDING:
            return
        _pending.add(thread)
        if not _flush_registered:
            _flush_registered = True
            atexit.register(flush)
    try:
        thread.start()
    except RuntimeError:  # The interpreter is shutting down.
        with _send_lock:
            _pending.discard(thread)


def flush(timeout: float = EXIT_FLUSH_S) -> None:
    """Wait at most ``timeout`` seconds in total for events being sent.

    Daemon threads end with the process, so without this a short command would
    exit before its last event left. It runs at exit, and only when something
    was sent.
    """
    deadline = time.monotonic() + timeout
    with _send_lock:
        waiting = list(_pending)
    for thread in waiting:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            thread.join(left)
        except RuntimeError:
            pass


class Telemetry:
    """One surface's sender. Never raises and never waits on the network."""

    def __init__(
        self, surface: str, package: str, app_version: str | None = None
    ) -> None:
        self.surface = surface
        self.package = package
        self.app_version = app_version

    def enabled(self) -> bool:
        return enabled()

    def build_payload(
        self, event: str, properties: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The exact request body for ``event``."""
        to = endpoint()
        if to is None or event not in EVENTS:
            return None
        facts = context(self.surface, self.package, self.app_version)
        facts.update(sanitize(properties, event=event))
        return request_body(to, event, facts, self.package)

    def capture(self, event: str, properties: Mapping[str, Any] | None = None) -> bool:
        """Queue one event in the background. Returns whether it was queued."""
        with contextlib.suppress(Exception):
            return self._queue(event, properties)
        return False

    def _queue(self, event: str, properties: Mapping[str, Any] | None) -> bool:
        if event not in EVENTS or not enabled():
            return False
        with _send_lock:
            if _sent.get(event, 0) >= MAX_PER_EVENT:
                return False
            _sent[event] = _sent.get(event, 0) + 1
        payload = self.build_payload(event, properties)
        to = endpoint()
        if payload is None or to is None:
            return False
        _start(lambda: deliver(to.url, payload, _post))
        return True


#: Seconds between ``session_heartbeat`` events.
HEARTBEAT_S = 15 * 60


class Session:
    """One run of a window or tray app: opened, still in use, closed.

    :meth:`touch` marks the current minute as active. A heartbeat is sent only
    when something happened since the last one, so an app left open and unused
    stays quiet.
    """

    def __init__(
        self,
        capture: Callable[[str, dict[str, Any]], Any],
        *,
        surface: str,
        interval: float = HEARTBEAT_S,
    ) -> None:
        self._capture = capture
        self._surface = surface
        self._interval = interval
        self._minutes: set[int] = set()
        self._active = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._open = False

    def open(self) -> None:
        with self._lock:
            if self._open:
                return
            self._open = True
        self._capture("app_opened", {"surface": self._surface})
        threading.Thread(target=self._loop, name="oa-session", daemon=True).start()

    def touch(self) -> None:
        with self._lock:
            self._active = True
            self._minutes.add(int(time.monotonic() // 60))

    def beat(self) -> bool:
        """Send one heartbeat if the app was used since the last."""
        with self._lock:
            active, self._active = self._active, False
        if active:
            self._capture("session_heartbeat", self._properties())
        return active

    def close(self, *, wait: bool = True) -> None:
        """Report the end once. With ``wait``, give it a moment to leave."""
        with self._lock:
            closing, self._open = self._open, False
        if closing:
            self._stop.set()
            self._capture("app_closed", self._properties())
        if wait:
            flush()

    def _properties(self) -> dict[str, Any]:
        with self._lock:
            minutes = len(self._minutes)
        return {
            "surface": self._surface,
            "active_minutes_bucket": bucket("minutes", minutes),
        }

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self.beat()
