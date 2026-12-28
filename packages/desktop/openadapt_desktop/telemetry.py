"""Anonymous usage stats for OpenAdapt Desktop, sent only after consent.

Nothing is sent until the person answers "Share" in the first-launch question
(or in Settings). The answer is stored in ``[privacy].usage_stats`` of
``~/.openadapt/config.toml`` (see :mod:`openadapt_desktop.privacy_settings`).
``DO_NOT_TRACK=1``, ``OPENADAPT_TELEMETRY=0`` (or other falsy values), or
``OPENADAPT_TELEMETRY_ENABLED=false`` always turns it off.

What an event carries is closed: an event name from :data:`ALLOWED_EVENTS`,
the install facts in :func:`base_properties` (versions, operating system,
random ids made on this computer, and yes/no flags), and the few properties
:mod:`openadapt_desktop._telemetry_core` lists for that event, each limited to
fixed words, whole numbers, or yes/no. Screen content, keystrokes, file paths,
task text, workflow names, and errors' text are never sent. PostHog is asked
not to build a person profile or look up a location from the IP.

The PostHog project key is a public, write-only ingestion key (the same one
the openadapt.ai website ships to every browser). It can send events but
cannot read any data. ``OPENADAPT_POSTHOG_KEY`` and ``OPENADAPT_POSTHOG_HOST``
override it for self-hosted or test projects.

Which command sends which event is in :mod:`openadapt_desktop.telemetry_hooks`.
"""

from __future__ import annotations

from typing import Any, Callable

from openadapt_desktop import __version__, privacy_settings
from openadapt_desktop import _telemetry_core as core

try:
    from loguru import logger
except ImportError:  # pragma: no cover - desktop runtime always has loguru
    import logging

    logger = logging.getLogger("openadapt_desktop.telemetry")

#: Public, write-only PostHog project key, kept in the shared module.
POSTHOG_PROJECT_KEY = core.POSTHOG_PROJECT_KEY
#: Seconds before a capture request is abandoned.
TIMEOUT_S = core.TIMEOUT_S

ALLOWED_EVENTS = frozenset(
    {
        "app_opened",
        "app_closed",
        "session_heartbeat",
        "onboarding_step_viewed",
        "onboarding_step_completed",
        "onboarding_completed",
        "permission_check_result",
        "view_navigated",
        "settings_changed",
        "recording_started",
        "recording_stopped",
        "recording_failed",
        "replay_started",
        "replay_stopped",
        "replay_failed",
        "teach_started",
        "teach_completed",
        "workflow_created",
        "workflow_compiled",
        "workflow_run_started",
        "workflow_run_succeeded",
        "workflow_run_failed",
        "verify_check_completed",
        "cloud_signin_started",
        "cloud_signin_completed",
        "cloud_signin_failed",
        "update_check",
        "update_clicked",
        "crash_recovered",
    }
)

#: Every property a caller may add. Each event allows only its own few.
ALLOWED_PROPERTIES = frozenset().union(*(core.EVENTS[event] for event in ALLOWED_EVENTS))

os_name = core.os_name
arch_name = core.arch_name
is_internal_usage = core.is_internal
install_id = core.install_id
endpoint = core.endpoint


def telemetry_enabled() -> bool:
    """True only after consent and when nothing in the environment says no."""
    try:
        return privacy_settings.usage_stats_enabled()
    except Exception:
        return False


def base_properties() -> dict[str, Any]:
    return {
        **core.context("desktop", "openadapt-desktop", __version__),
        # The name this flag had before the other packages shared it.
        "internal": is_internal_usage(),
    }


def sanitize(properties: dict[str, Any] | None, event: str | None = None) -> dict[str, Any]:
    """Base properties plus only the allowed, closed caller properties."""
    return {**base_properties(), **core.sanitize(properties, event=event)}


def build_payload(event: str, properties: dict[str, Any] | None = None) -> dict[str, Any] | None:
    resolved = endpoint()
    if resolved is None:
        return None
    key, _host = resolved
    return {
        "api_key": key,
        "event": event,
        "distinct_id": install_id(),
        "properties": {
            **sanitize(properties, event),
            "$lib": "openadapt-desktop",
            "$process_person_profile": False,
            "$geoip_disable": True,
        },
    }


def _post(url: str, payload: dict[str, Any]) -> None:
    import httpx

    httpx.post(url, json=payload, timeout=TIMEOUT_S)


def _start(target: Callable[[], None]) -> None:
    # A daemon thread the session can wait a moment for when the app closes.
    core._start(target)


def capture(event: str, properties: dict[str, Any] | None = None) -> bool:
    """Queue one event in the background. Returns whether it was queued.

    Never raises and never blocks the caller on the network.
    """
    try:
        if event not in ALLOWED_EVENTS or not telemetry_enabled():
            return False
        payload = build_payload(event, properties)
        resolved = endpoint()
        if payload is None or resolved is None:
            return False
        url = f"{resolved[1]}/capture/"

        def _send() -> None:
            try:
                _post(url, payload)
            except Exception:
                logger.debug("Usage stats event {} not sent", event)

        _start(_send)
        return True
    except Exception:
        logger.debug("Usage stats event {} skipped", event)
        return False
