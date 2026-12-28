"""Locale configuration and resolution for OpenAdapt Desktop.

Persists the user's language choice in ``~/.openadapt/locale.json`` as::

    {"locale": "auto" | "en" | "zh-CN"}

Resolution priority (highest first):

1. ``OPENADAPT_LANG`` environment variable (when non-empty and not ``"auto"``).
2. Explicit locale saved in ``~/.openadapt/locale.json`` (``"en"`` or ``"zh-CN"``).
3. Operating-system locale detection (``zh*`` -> ``"zh-CN"``, everything else -> ``"en"``).

Zero third-party dependencies (Python stdlib only).
"""

from __future__ import annotations

import json
import locale as _locale
import os
from pathlib import Path
from typing import Any

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES: tuple[str, ...] = ("en", "zh-CN")
VALID_CONFIGURED_LOCALES: tuple[str, ...] = ("auto", "en", "zh-CN")

DEFAULT_LOCALE_FILE = Path.home() / ".openadapt" / "locale.json"


def locale_file_path() -> Path:
    """Return the path to ``locale.json`` (overridable via ``OPENADAPT_LOCALE_FILE``)."""
    override = os.environ.get("OPENADAPT_LOCALE_FILE", "").strip()
    if override:
        return Path(override)
    return DEFAULT_LOCALE_FILE


def normalize_locale(raw: str | None) -> str:
    """Normalize a locale tag (e.g. ``zh_CN.UTF-8``, ``zh-Hans``, ``en-US``).

    Matches ``zh*`` to ``"zh-CN"``; everything else resolves to ``"en"``.
    """
    if not raw or not isinstance(raw, str):
        return DEFAULT_LOCALE
    cleaned = raw.strip().split(".", 1)[0].split("@", 1)[0].replace("_", "-").lower()
    if cleaned == "zh" or cleaned.startswith("zh-"):
        return "zh-CN"
    return DEFAULT_LOCALE


def detect_os_locale() -> str:
    """Detect the operating system locale and map it to ``"zh-CN"`` or ``"en"``."""
    candidates: list[str | None] = []
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    try:
        sys_loc, _ = _locale.getlocale()
        if sys_loc:
            candidates.append(sys_loc)
    except (ValueError, TypeError):
        pass

    for candidate in candidates:
        if not candidate:
            continue
        cleaned = candidate.strip().split(".", 1)[0].split("@", 1)[0].lower()
        if cleaned in ("c", "posix", ""):
            continue
        return normalize_locale(candidate)
    return DEFAULT_LOCALE


def env_locale_override() -> str | None:
    """Return the resolved locale forced by ``OPENADAPT_LANG``, or ``None`` if unset/auto."""
    raw = os.environ.get("OPENADAPT_LANG", "").strip()
    if not raw or raw.lower() == "auto":
        return None
    return normalize_locale(raw)


def read_configured_locale(path: Path | None = None) -> str:
    """Read the persisted locale preference (``"auto"``, ``"en"``, or ``"zh-CN"``)."""
    target = path or locale_file_path()
    if not target.exists():
        return "auto"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "auto"
    if not isinstance(data, dict):
        return "auto"
    value = data.get("locale")
    if isinstance(value, str) and value in VALID_CONFIGURED_LOCALES:
        return value
    return "auto"


def write_configured_locale(locale_value: str, path: Path | None = None) -> str:
    """Validate and persist ``{"locale": <value>}`` to ``locale.json``.

    Raises:
        ValueError: If ``locale_value`` is not one of ``"auto"``, ``"en"``, ``"zh-CN"``.
    """
    if not isinstance(locale_value, str):
        raise ValueError(
            f"Unsupported locale {locale_value!r}; expected one of {VALID_CONFIGURED_LOCALES}"
        )
    cleaned = locale_value.strip()
    if cleaned not in VALID_CONFIGURED_LOCALES:
        raise ValueError(
            f"Unsupported locale {locale_value!r}; expected one of {VALID_CONFIGURED_LOCALES}"
        )
    target = path or locale_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"locale": cleaned}, ensure_ascii=False, indent=2) + "\n"
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(target)
    return cleaned


def resolve_locale(path: Path | None = None) -> str:
    """Resolve the active locale following ``OPENADAPT_LANG > locale.json > OS locale``."""
    override = env_locale_override()
    if override is not None:
        return override
    configured = read_configured_locale(path=path)
    if configured in SUPPORTED_LOCALES:
        return configured
    return detect_os_locale()


def get_locale_status(path: Path | None = None) -> dict[str, Any]:
    """Return the full locale status dict used by IPC dispatch and Portal ``/api/locale``."""
    override = env_locale_override()
    configured = read_configured_locale(path=path)
    resolved = resolve_locale(path=path)
    return {
        "locale": resolved,
        "resolved": resolved,
        "configured": configured,
        "supported": list(SUPPORTED_LOCALES),
        "managed_by_env": override is not None,
    }
