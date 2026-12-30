"""Which usage event each engine command stands for.

The dispatcher passes every command through :func:`observe`. While usage stats
are off that is one check and a plain call. While they are on, the command's
name and the shape of its result decide the event. Parameters and results are read only for a
success flag, a known outcome word, or a permission's yes or no; their other
contents (task text, targets, item values, hosts, tokens, error messages) are
never read into an event. The allowed events and properties are in
:mod:`openadapt_desktop._telemetry_core`, which drops anything else.

The window reports its own screens through :func:`window_event`, a command
served only on the window's wire, never on the local socket.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from openadapt_desktop import _telemetry_core as core
from openadapt_desktop import telemetry

Properties = dict[str, Any]

#: What the window may report. Everything else is decided by the engine.
WINDOW_EVENTS = frozenset(
    {"view_navigated", "onboarding_step_viewed", "onboarding_step_completed", "update_clicked"}
)

#: This engine process, from its start until the window closes.
session = core.Session(lambda event, props: telemetry.capture(event, props), surface="engine")

_PASSIVE_PREFIXES = ("get_", "list_", "check_permissions")

_RUN_COMMANDS = frozenset({"run_workflow", "run_item"})
_SUCCESS = frozenset({"VERIFIED", "COMPLETED_UNVERIFIED", "success"})
_CHECKS = {
    "run_check_cases": "practice",
    "run_qualification_case": "qualification_case",
    "certify_qualification": "certification",
}
_SIGN_IN = {"login_browser": "browser", "login_paste": "paste"}
_SETTINGS = {
    "set_update_check": "update_check",
    "runner_enable": "runner",
    "runner_disable": "runner",
    "shadow_enable": "shadow_mode",
    "shadow_turn_off": "shadow_mode",
    "portal_start": "phone_portal",
    "portal_stop": "phone_portal",
    "pause_sync": "cloud_sync",
    "resume_sync": "cloud_sync",
}
#: Commands that can move the first workflow to its next stage.
_STAGE_COMMANDS = frozenset(
    {
        "set_first_workflow_stage",
        "stop_recording",
        "compile_recording",
        "replay_first_workflow",
        "certify_qualification",
    }
)

#: Commands that can start or stop background observation.
_LIFECYCLE = {
    "shadow_set_background": "start",
    "shadow_enable": "start",
    "set_discovery_policy": "start",
    "shadow_pause": "pause",
    "shadow_unpause": "resume",
    "purge_discovery_log": "purge",
    "shadow_purge_and_disable": "purge",
}
#: Commands whose result says how the organization's policy applies.
_POLICY_COMMANDS = frozenset(
    {"get_discovery_policy", "set_discovery_policy", "revoke_scope_approval"}
)
_PROVIDER_KINDS = {
    "1password": "password_manager",
    "bitwarden": "password_manager",
    "wincred": "os_store",
    "keychain": "os_store",
    "passkey": "passkey",
    "sso": "sso",
    "human_handoff": "person",
}

_last_permissions: Properties | None = None
_last_policy: Properties | None = None


def _send(event: str, properties: Properties | None = None) -> None:
    telemetry.capture(event, {"surface": "dispatch", **(properties or {})})


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stage(dispatcher: Any) -> str | None:
    state = _dict(dispatcher.services.db.get_first_workflow_state())
    return state.get("stage")


def _before(dispatcher: Any, cmd: str) -> Properties:
    """Report what is starting, and remember what the end is compared with."""
    if not cmd.startswith(_PASSIVE_PREFIXES) and not cmd.endswith("_status"):
        session.touch()
    if cmd in _RUN_COMMANDS:
        _send("workflow_run_started", {"mode": "governed"})
    elif cmd in _SIGN_IN:
        _send("cloud_signin_started", {"method": _SIGN_IN[cmd]})
    elif cmd == "pairing_allow":
        _send("cloud_signin_started", {"method": "pairing"})
    elif cmd == "teach_branch":
        _send("teach_started", {"mode": "branch"})
    seen: Properties = {"flow_recording": dispatcher._flow_recording is not None}
    if cmd in _LIFECYCLE:
        seen["observing"], _level = _observing(dispatcher)
    if cmd in _STAGE_COMMANDS:
        seen["stage"] = _stage(dispatcher)
    return seen


def _after(
    dispatcher: Any,
    cmd: str,
    params: Properties,
    seen: Properties,
    result: Any,
    error: BaseException | None,
    elapsed_ms: float,
) -> None:
    done = _dict(result)
    timing: Properties = {"error_class": error, "duration_ms": elapsed_ms}
    if cmd in _RUN_COMMANDS:
        _run_ended(cmd, done, timing)
    elif cmd in _CHECKS:
        passed = bool(done.get("ok"))
        if cmd == "certify_qualification":
            passed = bool(done.get("certification_current"))
        outcome = "passed" if passed else "not_passed"
        _send("verify_check_completed", {**timing, "check": _CHECKS[cmd], "outcome": outcome})
    elif cmd in _SIGN_IN or cmd == "pairing_switch":
        signed_in = error is None and (cmd == "pairing_switch" or done.get("authenticated") is True)
        event = "cloud_signin_completed" if signed_in else "cloud_signin_failed"
        _send(event, {**timing, "method": _SIGN_IN.get(cmd, "pairing")})
    elif cmd == "pairing_allow" and error is not None:
        _send("cloud_signin_failed", {**timing, "method": "pairing"})
    elif cmd == "teach_branch":
        promoted = "promoted" if done.get("promoted") or done.get("ok") else "not_promoted"
        _send("teach_completed", {**timing, "mode": "branch", "outcome": promoted})
    elif cmd == "check_permissions" or cmd == "request_input_monitoring":
        _permissions(done)
    elif error is None and done.get("ok") is not False:
        if cmd == "set_config":
            key = "hosted_host" if params.get("key") == "host" else params.get("key")
            _send("settings_changed", {"setting": key})
        elif cmd in _SETTINGS:
            _send("settings_changed", {"setting": _SETTINGS[cmd]})

    if error is None:
        if cmd in _LIFECYCLE and done.get("ok") is not False:
            _lifecycle(dispatcher, cmd, bool(seen.get("observing")))
        if cmd in _POLICY_COMMANDS:
            _policy_enforced(_dict(done.get("org_policy")))
        if cmd == "run_auth_delegate" and done.get("status") == "awaiting_human_signin":
            kind = _PROVIDER_KINDS.get(str(done.get("provider")), "other")
            _send(
                "auth_handoff_paused",
                {"provider_kind": kind, "outcome": "awaiting_person"},
            )

    _flow_recording(dispatcher, cmd, seen, error)
    if cmd == "compile_recording" and error is None:
        _compiled(done, "manual", elapsed_ms)
    elif cmd == "stop_recording" and isinstance(done.get("compile"), dict):
        _compiled(done["compile"], "automatic", None)
    if cmd in _STAGE_COMMANDS:
        _onboarding(seen.get("stage"), _stage(dispatcher))


def _run_ended(cmd: str, done: Properties, timing: Properties) -> None:
    report = _dict(done.get("report")) if cmd == "run_item" else done
    outcome = report.get("outcome")
    if not report or report.get("pre_action_refusal"):
        outcome = "refused"
    event = "workflow_run_succeeded" if outcome in _SUCCESS else "workflow_run_failed"
    _send(event, {**timing, "mode": "governed", "outcome": outcome})


def _permissions(done: Properties) -> None:
    """One event per change, because the setup screen asks again and again."""
    global _last_permissions
    names = ("accessibility", "screen_recording", "input_monitoring")
    answers = {name: done[name] for name in names if isinstance(done.get(name), bool)}
    if answers and answers != _last_permissions:
        _last_permissions = answers
        _send("permission_check_result", answers)


def _observing(dispatcher: Any) -> tuple[bool, str | None]:
    """Whether the background worker runs, and Discovery's level. No names."""
    shadow = getattr(dispatcher, "_shadow", None)
    if shadow is None:
        return False, None
    status = shadow.status()
    level = _dict(status.get("discovery")).get("level")
    return bool(status.get("background_active")), level


def _lifecycle(dispatcher: Any, cmd: str, was_observing: bool) -> None:
    observing, level = _observing(dispatcher)
    action = _LIFECYCLE[cmd]
    if action == "start" and (was_observing or not observing):
        return  # it was running already, or something still keeps it off
    if action == "resume" and not observing:
        return
    if action == "pause" and not was_observing:
        return
    _send("discovery_lifecycle", {"action": action, "level": level})


def _policy_enforced(org: Properties) -> None:
    """One event per change, because Settings reads the policy again and again."""
    global _last_policy
    if not org.get("enforced"):
        _last_policy = None
        return
    facts = {
        "policy_source": org.get("source"),
        "narrowed_count": org.get("narrowed_count"),
        "fail_closed": org.get("fail_closed"),
    }
    if facts != _last_policy:
        _last_policy = facts
        _send("cloud_policy_enforced", facts)


def _flow_recording(
    dispatcher: Any, cmd: str, seen: Properties, error: BaseException | None
) -> None:
    """Recordings Flow makes. The controller reports the native ones itself."""
    recording = dispatcher._flow_recording is not None
    if cmd == "start_recording" and recording and not seen["flow_recording"]:
        _send("recording_started", {"mode": "flow"})
    elif cmd == "stop_recording" and seen["flow_recording"]:
        if error is None:
            _send("recording_stopped", {"mode": "flow", "outcome": "completed"})
        else:
            failed = {"mode": "flow", "error_code": "stop_failed", "error_class": error}
            _send("recording_failed", failed)


def _compiled(done: Properties, mode: str, elapsed_ms: float | None) -> None:
    ok = done.get("ok") is True
    outcome = "completed" if ok else "failed"
    _send("workflow_compiled", {"mode": mode, "outcome": outcome, "duration_ms": elapsed_ms})
    if ok:
        _send("workflow_created", {"mode": mode})


def _onboarding(before: str | None, after: str | None) -> None:
    """The first workflow's stages, from the welcome screen to its result."""
    if after is None or after == before:
        return
    _send("onboarding_step_completed", {"step": before or "welcome"})
    if after == "complete":
        _send("onboarding_completed")
    else:
        _send("onboarding_step_viewed", {"step": after})


def observe(
    dispatcher: Any, cmd: str, params: Properties, handler: Callable[..., dict | None]
) -> dict | None:
    """Run ``handler`` exactly as before, and report it when sharing is on."""
    if not telemetry.telemetry_enabled():
        return handler(**params)
    seen: Properties | None = None
    try:
        seen = _before(dispatcher, cmd)
    except Exception:
        telemetry.logger.debug("Usage stats for %s skipped", cmd)
    started = time.monotonic()
    result: Any = None
    error: BaseException | None = None
    try:
        result = handler(**params)
        return result
    except BaseException as exc:
        error = exc
        raise
    finally:
        if seen is not None:
            elapsed = (time.monotonic() - started) * 1000
            try:
                _after(dispatcher, cmd, params, seen, result, error, elapsed)
            except Exception:
                telemetry.logger.debug("Usage stats for %s skipped", cmd)


def recent_events(**_params: Any) -> dict:
    """Show the last ten local requests with project keys redacted."""
    return {"events": core.recent_events(limit=10)}


def window_event(**params: Any) -> dict:
    """A screen the window showed, by its fixed name only."""
    event = params.get("event")
    if event not in WINDOW_EVENTS:
        return {"ok": False}
    session.touch()
    known = {key: params.get(key) for key in ("view", "step")}
    return {"ok": telemetry.capture(event, {**known, "surface": "window"})}
