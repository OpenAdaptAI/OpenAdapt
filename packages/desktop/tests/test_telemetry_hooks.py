"""Which engine command sends which usage event, and that values never go in."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openadapt_desktop import _telemetry_core as core
from openadapt_desktop import privacy_settings, socket_server, telemetry, telemetry_hooks
from openadapt_desktop.config import EngineConfig
from openadapt_desktop.dispatch import EngineDispatcher
from openadapt_desktop.ipc import CONCURRENT_COMMANDS, WINDOW_EVENT_COMMAND, IPCHandler

PRIVATE = {
    "task_description": "Update the chart for Jane Roe",
    "workflow_id": "jane-roe-chart",
    "bundle": "/Users/jane.roe/bundles/chart",
    "host": "https://app.clinic.example/patients/pt9z8y7x",
    "token": "oai_ingest_ABCDEF",
    "account": {"email": "jane.roe@clinic.example"},
    "error": "could not find Jane Roe",
}


@pytest.fixture
def usage(monkeypatch, tmp_path: Path, tmp_path_factory):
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
    folder = tmp_path / "usage"
    folder.mkdir()
    monkeypatch.setenv("OPENADAPT_CONFIG_TOML", str(folder / "config.toml"))
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(telemetry, "_post", lambda _url, payload: sent.append(payload))
    monkeypatch.setattr(telemetry, "_start", lambda target: target())
    monkeypatch.setattr(telemetry_hooks, "_last_permissions", None)
    monkeypatch.setattr(telemetry_hooks, "_last_policy", None)
    return SimpleNamespace(
        sent=sent,
        names=lambda: [payload["event"] for payload in sent],
        last=lambda: sent[-1]["properties"],
        share=lambda: privacy_settings.set_usage_stats(True),
    )


class _Engine:
    """The two things the hooks read from a dispatcher."""

    def __init__(self, *, stage: str | None = None, flow_recording: object = None) -> None:
        self.stage = stage
        self._flow_recording = flow_recording
        db = SimpleNamespace(get_first_workflow_state=lambda: {"stage": self.stage, **PRIVATE})
        self.services = SimpleNamespace(db=db)


def _observe(cmd: str, result: Any = None, *, engine: _Engine | None = None, **params: Any) -> Any:
    def handler(**_params: Any) -> Any:
        if isinstance(result, BaseException):
            raise result
        return result

    engine = engine or _Engine()
    return telemetry_hooks.observe(engine, cmd, {**PRIVATE, **params}, handler)


def _assert_uuid4_hex(value: Any) -> None:
    assert isinstance(value, str)
    parsed = uuid.UUID(value)
    assert parsed.version == 4 and value == parsed.hex


def _assert_private(usage) -> None:
    stripped = []
    for payload in usage.sent:
        _assert_uuid4_hex(payload.get("distinct_id"))
        props = dict(payload.get("properties") or {})
        _assert_uuid4_hex(props.pop("session_id", None))
        stripped.append(
            {**{k: v for k, v in payload.items() if k != "distinct_id"}, "properties": props}
        )
    text = json.dumps(stripped).lower()
    for private in ("jane", "roe", "clinic", "oai_ingest", "pt9z8y7x", "chart"):
        assert private not in text


def test_every_desktop_event_is_in_the_shared_schema() -> None:
    assert telemetry.ALLOWED_EVENTS <= set(core.EVENTS)
    assert telemetry_hooks.WINDOW_EVENTS <= telemetry.ALLOWED_EVENTS
    assert set(telemetry_hooks._SETTINGS.values()) <= core.SETTING_KEYS
    assert set(telemetry_hooks._CHECKS.values()) <= core.PROPERTIES["check"]


def test_every_hooked_command_exists(tmp_path: Path) -> None:
    dispatcher = EngineDispatcher(EngineConfig(data_dir=tmp_path / "data"))
    hooked = {
        *telemetry_hooks._RUN_COMMANDS,
        *telemetry_hooks._CHECKS,
        *telemetry_hooks._SIGN_IN,
        *telemetry_hooks._SETTINGS,
        *telemetry_hooks._STAGE_COMMANDS,
        *telemetry_hooks._LIFECYCLE,
        *telemetry_hooks._POLICY_COMMANDS,
        "run_auth_delegate",
        *("teach_branch", "pairing_allow", "pairing_switch", "set_config"),
        *("check_permissions", "request_input_monitoring", "start_recording"),
    }
    assert hooked <= set(dispatcher.commands)


@pytest.mark.parametrize(
    ("cmd", "result", "events", "properties"),
    [
        (
            "run_workflow",
            {"outcome": "VERIFIED", **PRIVATE},
            ["workflow_run_started", "workflow_run_succeeded"],
            {"outcome": "VERIFIED", "mode": "governed"},
        ),
        (
            "run_workflow",
            {"outcome": "HALTED", **PRIVATE},
            ["workflow_run_started", "workflow_run_failed"],
            {"outcome": "HALTED"},
        ),
        (
            "run_item",
            {"report": {"outcome": "VERIFIED", "pre_action_refusal": "Jane Roe"}},
            ["workflow_run_started", "workflow_run_failed"],
            {"outcome": "refused"},
        ),
        (
            "run_check_cases",
            {"ok": True, **PRIVATE},
            ["verify_check_completed"],
            {"check": "practice", "outcome": "passed"},
        ),
        (
            "certify_qualification",
            {"ok": True, "certification_current": False},
            ["verify_check_completed"],
            {"check": "certification", "outcome": "not_passed"},
        ),
        (
            "login_browser",
            {"authenticated": True, **PRIVATE},
            ["cloud_signin_started", "cloud_signin_completed"],
            {"method": "browser"},
        ),
        (
            "login_paste",
            {"authenticated": False, **PRIVATE},
            ["cloud_signin_started", "cloud_signin_failed"],
            {"method": "paste"},
        ),
        ("pairing_switch", {"ok": True}, ["cloud_signin_completed"], {"method": "pairing"}),
        (
            "teach_branch",
            {"promoted": True, **PRIVATE},
            ["teach_started", "teach_completed"],
            {"mode": "branch", "outcome": "promoted"},
        ),
        (
            "compile_recording",
            {"ok": True, **PRIVATE},
            ["workflow_compiled", "workflow_created"],
            {"mode": "manual"},
        ),
        (
            "compile_recording",
            {"ok": False, **PRIVATE},
            ["workflow_compiled"],
            {"outcome": "failed"},
        ),
        ("runner_enable", {"ok": True}, ["settings_changed"], {"setting": "runner"}),
        ("runner_enable", {"ok": False}, [], {}),
        ("get_workflows", {"items": [PRIVATE]}, [], {}),
    ],
)
def test_a_command_sends_its_events(usage, cmd, result, events, properties) -> None:
    usage.share()
    assert _observe(cmd, result) is result
    assert usage.names() == events
    if events:
        got = usage.last()
        assert {key: got[key] for key in properties} == properties
        assert got["surface"] == "dispatch"
    _assert_private(usage)


def test_an_exception_passes_through_and_only_its_class_is_sent(usage) -> None:
    usage.share()

    class JaneRoeError(ConnectionError):
        pass

    with pytest.raises(JaneRoeError, match="Jane Roe"):
        _observe("run_workflow", JaneRoeError("Jane Roe at app.clinic.example"))
    assert usage.names() == ["workflow_run_started", "workflow_run_failed"]
    assert usage.last()["error_class"] == "ConnectionError"
    _assert_private(usage)


@pytest.mark.parametrize(
    ("key", "setting"),
    [
        ("host", "hosted_host"),
        ("deployment_lane", "deployment_lane"),
        ("jane.roe@clinic.example", "other"),
    ],
)
def test_a_setting_sends_its_key_never_its_value(usage, key, setting) -> None:
    usage.share()
    _observe("set_config", {"ok": True}, key=key, value="https://app.clinic.example/1234")
    assert usage.last()["setting"] == setting
    _assert_private(usage)


def test_permissions_are_sent_when_they_change(usage) -> None:
    usage.share()
    denied = {"accessibility": False, "screen_recording": False, "app_name": "Jane Roe"}
    _observe("check_permissions", denied)
    _observe("check_permissions", denied)
    _observe("check_permissions", {**denied, "accessibility": True})
    assert usage.names() == ["permission_check_result"] * 2
    assert usage.last()["accessibility"] is True
    assert usage.last()["screen_recording"] is False
    _assert_private(usage)


def test_the_first_workflow_moves_through_setup(usage) -> None:
    usage.share()
    engine = _Engine(stage=None)

    def move(stage: str) -> None:
        def handler(**_params: Any) -> dict[str, Any]:
            engine.stage = stage
            return {"ok": True}

        telemetry_hooks.observe(engine, "set_first_workflow_stage", {}, handler)

    move("record")
    move("record")
    move("review")
    move("complete")
    steps = [(p["event"], p["properties"].get("step")) for p in usage.sent]
    assert steps == [
        ("onboarding_step_completed", "welcome"),
        ("onboarding_step_viewed", "record"),
        ("onboarding_step_completed", "record"),
        ("onboarding_step_viewed", "review"),
        ("onboarding_step_completed", "review"),
        ("onboarding_completed", None),
    ]


def test_a_flow_recording_that_fails_to_stop(usage) -> None:
    usage.share()
    engine = _Engine(flow_recording=object())
    with pytest.raises(OSError):
        _observe("stop_recording", OSError("Jane Roe.mp4"), engine=engine)
    assert usage.names() == ["recording_failed"]
    assert usage.last()["mode"] == "flow"
    assert usage.last()["error_code"] == "stop_failed"
    _assert_private(usage)


@pytest.mark.parametrize("answer", ["off", "dnt", "env"])
def test_after_an_opt_out_a_command_only_runs(usage, monkeypatch, answer) -> None:
    privacy_settings.set_usage_stats(answer != "off")
    if answer == "dnt":
        monkeypatch.setenv("DO_NOT_TRACK", "1")
    elif answer == "env":
        monkeypatch.setenv("OPENADAPT_TELEMETRY_ENABLED", "false")

    def unread(*_args: Any) -> None:
        raise AssertionError("a command was inspected after an opt-out")

    monkeypatch.setattr(telemetry_hooks, "_before", unread)
    monkeypatch.setattr(telemetry_hooks, "_after", unread)
    assert _observe("run_workflow", {"outcome": "VERIFIED"}) == {"outcome": "VERIFIED"}
    telemetry_hooks.window_event(event="view_navigated", view="run")
    assert usage.sent == []


def test_a_broken_hook_never_changes_a_command(usage, monkeypatch) -> None:
    usage.share()

    def broken(*_args: Any) -> None:
        raise RuntimeError("hook")

    monkeypatch.setattr(telemetry_hooks, "_before", broken)
    assert _observe("run_workflow", {"outcome": "VERIFIED"}) == {"outcome": "VERIFIED"}


# ------------------------------------------- discovery and sign-in handoffs


class _Shadow:
    def __init__(self, observing: bool) -> None:
        self.observing = observing

    def status(self) -> dict[str, Any]:
        discovery = {"level": "L2_local_semantic", "waiting_for": "Jane Roe"}
        return {"background_active": self.observing, "discovery": discovery, **PRIVATE}


@pytest.mark.parametrize(
    ("cmd", "before", "after", "action"),
    [
        ("set_discovery_policy", False, True, "start"),
        ("shadow_set_background", False, True, "start"),
        ("set_discovery_policy", True, True, None),
        ("set_discovery_policy", False, False, None),
        ("shadow_pause", True, False, "pause"),
        ("shadow_pause", False, False, None),
        ("shadow_unpause", False, True, "resume"),
        ("purge_discovery_log", True, True, "purge"),
        ("purge_discovery_log", False, False, "purge"),
    ],
)
def test_discovery_reports_real_changes_only(usage, cmd, before, after, action) -> None:
    usage.share()
    engine = _Engine()
    engine._shadow = _Shadow(before)

    def handler(**_params: Any) -> dict[str, Any]:
        engine._shadow.observing = after
        return {"ok": True, **PRIVATE}

    telemetry_hooks.observe(engine, cmd, dict(PRIVATE), handler)
    sent = [p["properties"] for p in usage.sent if p["event"] == "discovery_lifecycle"]
    assert [p["action"] for p in sent] == ([action] if action else [])
    assert all(p["level"] == "L2_local_semantic" for p in sent)
    _assert_private(usage)


def test_an_organizations_policy_is_reported_by_size_and_once(usage) -> None:
    usage.share()
    org = {
        "enforced": True,
        "source": "cloud",
        "narrowed": ["clinic.example"],
        "narrowed_count": 2,
        "fail_closed": False,
        **PRIVATE,
    }
    _observe("get_discovery_policy", {"ok": True, "org_policy": org, **PRIVATE})
    _observe("get_discovery_policy", {"ok": True, "org_policy": org})
    assert usage.names() == ["cloud_policy_enforced"]
    got = usage.last()
    assert (got["policy_source"], got["narrowed_count"], got["fail_closed"]) == ("cloud", 2, False)
    _observe("get_discovery_policy", {"ok": True, "org_policy": {**org, "fail_closed": True}})
    assert usage.names() == ["cloud_policy_enforced"] * 2 and usage.last()["fail_closed"] is True
    _observe("get_discovery_policy", {"ok": True, "org_policy": {"enforced": False}})
    assert len(usage.sent) == 2
    _assert_private(usage)


@pytest.mark.parametrize("source", ["cloud", "org_file"])
def test_every_policy_source_survives_the_redaction(usage, source) -> None:
    usage.share()
    org = {"enforced": True, "source": source, "narrowed_count": 0, "fail_closed": True}
    _observe("set_discovery_policy", {"ok": True, "org_policy": org})
    got = usage.last()
    assert (got["policy_source"], got["narrowed_count"], got["fail_closed"]) == (source, 0, True)


@pytest.mark.parametrize("level", ["L0_off", "L1_structural", "L2_local_semantic", None])
def test_every_level_survives_the_redaction(usage, level) -> None:
    usage.share()
    engine = _Engine()
    if level is not None:
        engine._shadow = _Shadow(False)
        engine._shadow.status = lambda: {"discovery": {"level": level}}
    telemetry_hooks.observe(engine, "purge_discovery_log", {}, lambda **_p: {"ok": True})
    assert usage.names() == ["discovery_lifecycle"]
    assert usage.last()["action"] == "purge" and usage.last().get("level") == level


@pytest.mark.parametrize("provider", sorted(telemetry_hooks._PROVIDER_KINDS))
def test_every_sign_in_method_survives_the_redaction(usage, provider) -> None:
    from openadapt_desktop.sensitivity_gate import VAULT_AUTH_PROVIDERS

    usage.share()
    assert set(telemetry_hooks._PROVIDER_KINDS) == set(VAULT_AUTH_PROVIDERS)
    _observe("run_auth_delegate", {"status": "awaiting_human_signin", "provider": provider})
    assert usage.last()["provider_kind"] == telemetry_hooks._PROVIDER_KINDS[provider]


@pytest.mark.parametrize(
    ("provider", "kind"),
    [("1password", "password_manager"), ("keychain", "os_store"), ("Jane Roe", "other")],
)
def test_a_sign_in_handoff_names_the_kind_only(usage, provider, kind) -> None:
    usage.share()
    paused = {"ok": False, "status": "awaiting_human_signin", "provider": provider, **PRIVATE}
    _observe("run_auth_delegate", paused)
    assert usage.names() == ["auth_handoff_paused"]
    assert usage.last()["provider_kind"] == kind
    assert usage.last()["outcome"] == "awaiting_person"
    _observe("run_auth_delegate", {"ok": False, "reason": "client_tenant_mismatch"})
    assert len(usage.sent) == 1
    _assert_private(usage)


# ------------------------------------------------------------ the window


def test_the_window_sends_a_screen_name_only(usage) -> None:
    usage.share()
    result = telemetry_hooks.window_event(event="view_navigated", view="run", **PRIVATE)
    assert result == {"ok": True}
    assert usage.last()["view"] == "run"
    assert usage.last()["surface"] == "window"
    telemetry_hooks.window_event(event="view_navigated", view="/run/jane-roe-chart?mrn=1234")
    assert usage.last()["view"] == "other"
    _assert_private(usage)


def test_the_window_cannot_send_an_engine_event(usage) -> None:
    usage.share()
    assert telemetry_hooks.window_event(event="workflow_run_succeeded") == {"ok": False}
    assert telemetry_hooks.window_event(event="Jane Roe") == {"ok": False}
    assert usage.sent == []


def test_window_events_are_served_to_the_window_only(tmp_path: Path) -> None:
    ipc = IPCHandler(EngineConfig(data_dir=tmp_path / "data"))
    assert WINDOW_EVENT_COMMAND in ipc._handlers
    assert WINDOW_EVENT_COMMAND in CONCURRENT_COMMANDS
    assert WINDOW_EVENT_COMMAND not in ipc.dispatcher.commands
    exposed = (
        socket_server._TRAY_COMMANDS
        | socket_server._LOCAL_AGENT_COMMANDS
        | socket_server._SETUP_AGENT_COMMANDS
    )
    assert WINDOW_EVENT_COMMAND not in exposed


def test_the_screens_the_window_sends_have_words() -> None:
    """Route names in the window's router are all in the shared list."""
    import re

    routes = Path(__file__).resolve().parents[1] / "src" / "App.tsx"
    if not routes.exists():
        pytest.skip("the window's source is not in this checkout")
    names = set(re.findall(r'\bname: "([a-z_]+)"', routes.read_text(encoding="utf-8")))
    assert names and names <= core.VIEWS


def test_the_session_counts_active_minutes_in_a_range(usage) -> None:
    usage.share()
    session = core.Session(telemetry.capture, surface="engine")
    session.open()
    session.touch()
    session.beat()
    session.close(wait=False)
    session.close(wait=False)
    assert usage.names() == ["app_opened", "session_heartbeat", "app_closed"]
    assert usage.last()["active_minutes_bucket"] == "0-1"


def test_private_check_ignores_random_hex_uuid_collisions(usage, monkeypatch) -> None:
    """Random UUIDv4 distinct_id and session_id containing '1234' pass; leaks or non-v4 IDs fail."""
    colliding_id = "795ac23671234df79d07bc7e474e2686"
    usage.share()
    monkeypatch.setattr(core, "_session", None)
    monkeypatch.setattr(core.uuid, "uuid4", lambda: uuid.UUID(colliding_id))
    _observe("run_workflow", {"outcome": "VERIFIED"})
    assert usage.sent[0]["distinct_id"] == colliding_id
    assert usage.sent[0]["properties"]["session_id"] == colliding_id
    _assert_private(usage)

    leaked_prop = SimpleNamespace(
        sent=[
            {
                "event": "workflow_run_succeeded",
                "distinct_id": colliding_id,
                "properties": {
                    "session_id": colliding_id,
                    "host": "https://app.clinic.example/patients/1234",
                },
            }
        ]
    )
    with pytest.raises(AssertionError):
        _assert_private(leaked_prop)

    for bad_payload in (
        {
            "event": "workflow_run_succeeded",
            "distinct_id": "jane-roe-1234",
            "properties": {"session_id": colliding_id},
        },
        {
            "event": "workflow_run_succeeded",
            "distinct_id": "00000000000000000000000000001234",
            "properties": {"session_id": colliding_id},
        },
        {
            "event": "workflow_run_succeeded",
            "distinct_id": colliding_id,
            "properties": {"session_id": "jane-roe-1234"},
        },
        {
            "event": "workflow_run_succeeded",
            "distinct_id": colliding_id,
            "properties": {"session_id": "00000000000000000000000000001234"},
        },
        {"event": "workflow_run_succeeded", "distinct_id": colliding_id, "properties": {}},
    ):
        with pytest.raises((AssertionError, ValueError)):
            _assert_private(SimpleNamespace(sent=[bad_payload]))
