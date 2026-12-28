"""Zero-dependency Python i18n kernel for OpenAdapt Desktop.

Uses Python standard library only. Reads flat dotted-key JSON catalogs and
interpolates ``{name}`` placeholders safely (never raises on missing params,
never invokes ``str.format`` attribute traversal).

Fallback chain for ``t(key, locale, ns)``:

1. External override ``~/.openadapt/locales/<locale>/<ns>.json``
   (skipped when ``allow_external=False`` or for security-locked namespaces
   such as ``notifications``).
2. Built-in target locale ``<builtin_locales>/<locale>/<ns>.json``.
3. Built-in base English ``<builtin_locales>/en/<ns>.json``.
4. The raw ``key`` itself.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from openadapt_desktop.locale_settings import (
    DEFAULT_LOCALE,
    normalize_locale,
    resolve_locale,
)

#: Namespaces that may NEVER be overridden by external user files on disk.
#: Lock-screen notifications have a structural PHI-free invariant.
BUILTIN_ONLY_NAMESPACES: frozenset[str] = frozenset({"notifications"})

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_CACHE_LOCK = threading.RLock()
_CATALOG_CACHE: dict[tuple[str, str, bool], dict[str, str]] = {}


def builtin_locales_dirs() -> list[Path]:
    """Return candidate built-in locale directories in priority order.

    1. Packaged copy inside ``packages/desktop/openadapt_desktop/locales/``.
    2. Monorepo root ``locales/`` (dev-mode fallback when running from source).
    """
    pkg_dir = Path(__file__).resolve().parent
    dirs: list[Path] = []
    packaged = pkg_dir / "locales"
    if packaged.is_dir():
        dirs.append(packaged)
    # Dev-mode fallback: OpenAdapt/packages/desktop/openadapt_desktop -> OpenAdapt/locales
    for parent in pkg_dir.parents:
        candidate = parent / "locales"
        if candidate.is_dir() and candidate not in dirs:
            dirs.append(candidate)
            break
    return dirs


def external_locales_dir() -> Path:
    """Return the external override directory (default ``~/.openadapt/locales``)."""
    override = os.environ.get("OPENADAPT_EXTERNAL_LOCALES_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".openadapt" / "locales"


def _read_json_catalog(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _load_builtin_catalog(locale: str, ns: str) -> dict[str, str]:
    if not _SAFE_SEGMENT_RE.fullmatch(locale) or not _SAFE_SEGMENT_RE.fullmatch(ns):
        return {}
    for base in builtin_locales_dirs():
        catalog_path = base / locale / f"{ns}.json"
        if catalog_path.is_file():
            return _read_json_catalog(catalog_path)
    return {}


def _load_external_catalog(locale: str, ns: str) -> dict[str, str]:
    if ns in BUILTIN_ONLY_NAMESPACES:
        return {}
    if not _SAFE_SEGMENT_RE.fullmatch(locale) or not _SAFE_SEGMENT_RE.fullmatch(ns):
        return {}
    catalog_path = external_locales_dir() / locale / f"{ns}.json"
    return _read_json_catalog(catalog_path)


def load_catalog(
    locale: str | None = None,
    ns: str = "common",
    *,
    allow_external: bool = True,
) -> dict[str, str]:
    """Load the merged catalog for ``(locale, ns)`` applying the full fallback chain.

    Merge order (later overrides earlier):
    ``builtin en`` -> ``builtin <locale>`` -> ``external <locale>`` (if allowed).
    """
    resolved = normalize_locale(locale) if locale is not None else resolve_locale()
    effective_external = bool(allow_external) and (ns not in BUILTIN_ONLY_NAMESPACES)
    cache_key = (resolved, ns, effective_external)

    with _CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)

    merged: dict[str, str] = {}
    merged.update(_load_builtin_catalog(DEFAULT_LOCALE, ns))
    if resolved != DEFAULT_LOCALE:
        merged.update(_load_builtin_catalog(resolved, ns))
    if effective_external:
        merged.update(_load_external_catalog(resolved, ns))

    with _CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = merged
        return dict(merged)


def clear_cache() -> None:
    """Clear the in-memory catalog cache (call after locale changes or in tests)."""
    with _CACHE_LOCK:
        _CATALOG_CACHE.clear()


def _interpolate(template: str, params: dict[str, Any]) -> str:
    if not params or "{" not in template:
        return template

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in params:
            return str(params[name])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def t(
    key: str,
    locale: str | None = None,
    ns: str = "common",
    *,
    allow_external: bool = True,
    **params: Any,
) -> str:
    """Translate ``key`` in namespace ``ns`` for ``locale`` (defaults to resolved locale).

    Returns ``key`` verbatim if not found in any layer of the fallback chain.
    """
    catalog = load_catalog(locale=locale, ns=ns, allow_external=allow_external)
    template = catalog.get(key)
    if template is None:
        return key
    return _interpolate(template, params)


def tp(
    key: str,
    count: int,
    locale: str | None = None,
    ns: str = "common",
    *,
    allow_external: bool = True,
    **params: Any,
) -> str:
    """Translate a pluralized key using ``.zero`` / ``.one`` / ``.other`` suffixes.

    Automatically injects ``count`` into interpolation params if not already provided.
    """
    resolved = normalize_locale(locale) if locale is not None else resolve_locale()
    catalog = load_catalog(locale=resolved, ns=ns, allow_external=allow_external)
    all_params = {"count": count, **params}

    candidate_keys: list[str] = []
    if count == 0:
        candidate_keys.append(f"{key}.zero")
    if count == 1:
        candidate_keys.append(f"{key}.one")
    candidate_keys.append(f"{key}.other")
    candidate_keys.append(key)

    for candidate in candidate_keys:
        template = catalog.get(candidate)
        if template is not None:
            return _interpolate(template, all_params)
    return key
