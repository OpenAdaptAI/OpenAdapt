"""Usage-stats and update-check settings for OpenAdapt Desktop.

Both settings live in the ``[privacy]`` table of the engine's non-secret
config file (``~/.openadapt/config.toml``, overridable with
``OPENADAPT_CONFIG_TOML``), next to the ``[hosted]`` settings:

.. code-block:: toml

    [privacy]
    usage_stats = "share"   # or "off"; absent means on
    update_check = true     # absent means on

Usage stats are on unless something turns them off. The order is the one in
:mod:`openadapt_desktop._telemetry_core`, shared by every OpenAdapt package:
this computer's ``policy.toml``, then ``DO_NOT_TRACK``, ``OPENADAPT_TELEMETRY``
and ``OPENADAPT_TELEMETRY_ENABLED``, then ``OPENADAPT_WORKSTATION_MODE``, the
nearest ``pyproject.toml``, the saved answer (here or in ``telemetry.json``),
and CI. Settings can change only the saved answer, so
:func:`usage_stats_managed_by` names any other rule that decides.

``OPENADAPT_UPDATE_CHECK=false`` turns the update check off.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal

from openadapt_desktop import _telemetry_core as core

UsageStats = Literal["share", "off"]

_FALSY = {"0", "false", "no", "off"}

#: What :func:`core.telemetry_status` names when the saved answer decides.
_SAVED_ANSWER = frozenset({"default", "config.toml", "telemetry.json"})


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip().lower()


def config_path() -> Path:
    from openadapt_desktop.config import _config_toml_path

    return _config_toml_path()


def state_dir() -> Path:
    """Directory for local, non-setting state (install id, update cache)."""
    return config_path().parent


def _read_all() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_privacy() -> dict[str, Any]:
    privacy = _read_all().get("privacy")
    return privacy if isinstance(privacy, dict) else {}


def _write_privacy_key(key: str, value: Any) -> None:
    from openadapt_desktop.dispatch import _dumps_toml

    data = _read_all()
    privacy = data.get("privacy")
    if not isinstance(privacy, dict):
        privacy = {}
    privacy[key] = value
    data["privacy"] = privacy
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dumps_toml(data))


def stored_usage_stats() -> UsageStats | None:
    """The saved answer, or None while the person hasn't given one."""
    value = _read_privacy().get("usage_stats")
    return value if value in ("share", "off") else None


def usage_stats_enabled() -> bool:
    return core.telemetry_status().enabled


def usage_stats_managed_by() -> str | None:
    """The rule that decides over the saved answer, or None when Settings does."""
    source = core.telemetry_status().source
    return None if source in _SAVED_ANSWER else source


def show_usage_stats_notice() -> bool:
    """True until the person answers, while usage stats are on by default."""
    enabled, source = core.telemetry_status()
    return enabled and source == "default" and stored_usage_stats() is None


def set_usage_stats(share: bool) -> None:
    """Save the answer. Turning off also deletes this computer's install id."""
    core.set_telemetry_enabled(share)


def update_check_env_disabled() -> bool:
    return _env("OPENADAPT_UPDATE_CHECK") in _FALSY


def update_check_enabled() -> bool:
    if update_check_env_disabled():
        return False
    value = _read_privacy().get("update_check")
    return value if isinstance(value, bool) else True


def set_update_check(enabled: bool) -> None:
    _write_privacy_key("update_check", bool(enabled))


def status() -> dict[str, Any]:
    """The settings as the Desktop window reads them."""
    managed_by = usage_stats_managed_by()
    return {
        "usage_stats": stored_usage_stats(),
        "usage_stats_enabled": usage_stats_enabled(),
        "show_usage_stats_notice": show_usage_stats_notice(),
        "usage_stats_managed_by": managed_by,
        "usage_stats_managed_by_env": (managed_by or "").startswith("env:"),
        "update_check": update_check_enabled(),
        "update_check_managed_by_env": update_check_env_disabled(),
    }
