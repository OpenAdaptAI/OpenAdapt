"""Whether this computer allows optional usage reporting.

These are the opt-out rules of ``openadapt/telemetry.py`` in the launcher,
which Flow installs without. ``tests/test_telemetry.py`` at the repository root
fails when the two disagree. Flow reads the settings and never writes them.

Flow's failure summary goes only to the control plane that asked for the run.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip().lower()


def _system_policy_path() -> Path:
    if sys.platform == "darwin":
        return Path("/Library/Application Support/OpenAdapt/policy.toml")
    if sys.platform == "win32":
        root = os.environ.get("ProgramData") or r"C:\ProgramData"
        return Path(root) / "OpenAdapt" / "policy.toml"
    return Path("/etc/openadapt/policy.toml")


def _config_path() -> Path:
    override = (os.environ.get("OPENADAPT_CONFIG_TOML") or "").strip()
    return Path(override) if override else Path.home() / ".openadapt" / "config.toml"


def _is_no(value: Any) -> bool:
    return str(value).strip().lower() in _FALSY


def _toml_says_off(text: str) -> bool:
    privacy = tomllib.loads(text).get("privacy", {})
    return not isinstance(privacy, dict) or _is_no(privacy.get("usage_stats"))


def _json_says_off(text: str) -> bool:
    data = json.loads(text)
    return not isinstance(data, dict) or _is_no(data.get("enabled"))


def _pyproject_says_off(text: str) -> bool:
    table: Any = tomllib.loads(text)
    for name in ("tool", "openadapt"):
        table = table.get(name, {})
        if not isinstance(table, dict):
            return True
    return _is_no(table.get("telemetry"))


def _opts_out(path: Path, says_off: Callable[[str], bool]) -> bool:
    """Whether the file says off. A missing one doesn't; an unreadable one does."""
    try:
        return says_off(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        return True


def _repository_opts_out() -> bool:
    folder = Path.cwd()
    for parent in (folder, *folder.parents):
        project = parent / "pyproject.toml"
        if project.is_file():
            return _opts_out(project, _pyproject_says_off)
    return False


def _policy_opts_out() -> bool:
    """The variable adds a policy file. It can't hide the computer's own."""
    extra = (os.environ.get("OPENADAPT_POLICY_TOML") or "").strip()
    paths = [_system_policy_path(), *([Path(extra)] if extra else [])]
    return any(_opts_out(path, _toml_says_off) for path in paths)


def _allowed() -> bool:
    if _policy_opts_out():
        return False
    answers = [_env("OPENADAPT_TELEMETRY"), _env("OPENADAPT_TELEMETRY_ENABLED")]
    if _env("DO_NOT_TRACK") in _TRUTHY or _FALSY.intersection(answers):
        return False
    if _TRUTHY.intersection(answers):
        return True
    legacy = Path.home() / ".config" / "openadapt" / "telemetry.json"
    return not (
        _repository_opts_out()
        or _opts_out(_config_path(), _toml_says_off)
        or _opts_out(legacy, _json_says_off)
    )


def optional_reporting_allowed() -> bool:
    """True unless a rule turns it off. Settings that can't be found mean off."""
    try:
        return _allowed()
    except (OSError, RuntimeError):  # No home or working folder.
        return False
