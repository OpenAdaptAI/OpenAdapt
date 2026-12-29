"""Context-scoped identity boundaries for OpenAdapt Desktop discovery.

Replaces flat substring app lists with a hierarchical scope tuple:
``(app_id, browser_profile, browser_origin, vdi_window, client_id, policy_source)``.

Guarantees:
- Exact process/app stem matching (never substring matching such as ``edge``
  matching ``KnowledgeBase``).
- Browser binaries require BOTH a non-personal, non-incognito profile AND an
  explicitly approved origin/domain (e.g. ``*.connectwise.com``).
- VDI windows enforce ``allowlist_vdi_windows`` and isolate events by
  ``client_id`` so Client A and Client B never mix.
- Enterprise policies (Intune/Jamf/SSO/AVD feed) can be loaded from
  ``<data_dir>/org_scope_policy.json``.
- Unapproved work sites/apps are queued as metadata-only 1-click candidates;
  software NEVER widens scope automatically without explicit approval.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from openadapt_desktop.private_fs import ensure_private_dir, make_private_file

BROWSER_APPS = frozenset(
    {
        "chrome",
        "google chrome",
        "msedge",
        "edge",
        "microsoft edge",
        "firefox",
        "mozilla firefox",
        "brave",
        "brave browser",
        "safari",
        "arc",
        "opera",
        "vivaldi",
        "chromium",
    }
)

PERSONAL_PROFILE_TOKENS = frozenset(
    {"personal", "private", "incognito", "inprivate", "guest", "home"}
)

_CLIENT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_ORIGIN_PATTERN_RE = re.compile(r"^(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(:\d{1,5})?$")


def normalize_app_id(raw: str) -> str:
    """Normalize an executable path or app name to its lowercase stem."""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    # Strip Windows/POSIX directory prefixes.
    s = s.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    for suffix in (".exe", ".app", ".bin"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return s.strip()


def normalize_origin(raw: str) -> str:
    """Extract a canonical lowercase host[:port] or wildcard domain pattern."""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        parsed = urlparse(s)
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        if parsed.port:
            return f"{host}:{parsed.port}"
        return host
    # Strip any trailing path/query/fragment.
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    if not s or s == "*" or s.startswith("*.") and s.count(".") < 2:
        return ""
    if not _ORIGIN_PATTERN_RE.match(s):
        return ""
    return s


def origin_matches(origin: str, allowed_patterns: Sequence[str]) -> bool:
    """Return True if ``origin`` matches any exact or ``*.domain`` allowlist pattern."""
    host = normalize_origin(origin)
    if not host:
        return False
    host_only = host.split(":", 1)[0]
    for raw_pat in allowed_patterns:
        pat = normalize_origin(raw_pat)
        if not pat:
            continue
        if pat == host:
            return True
        if pat.startswith("*."):
            suffix = pat[2:].split(":", 1)[0]
            if host_only == suffix or host_only.endswith(f".{suffix}"):
                return True
        elif ":" not in pat and host_only == pat:
            return True
    return False


def sanitize_client_id(raw: str | None) -> str:
    """Validate or normalize a client tenant identifier."""
    s = str(raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9_-]+", "-", s).strip("-_")
    if s and _CLIENT_SLUG_RE.match(s):
        return s
    return "default"


def is_browser_app(app_owner: str) -> bool:
    return normalize_app_id(app_owner) in BROWSER_APPS


def is_personal_profile(browser_profile: str) -> bool:
    prof = str(browser_profile or "").strip().lower()
    if not prof:
        return False
    tokens = set(re.split(r"[\s_\-/]+", prof))
    return bool(tokens & PERSONAL_PROFILE_TOKENS)


@dataclass(frozen=True)
class ScopeDecision:
    allowed: bool
    reason: str
    scope_kind: str  # "native_app" | "browser_origin" | "vdi_session" | "out_of_scope"
    client_id: str
    normalized_app: str
    normalized_origin: str = ""
    policy_source: str = "user"


def load_org_scope_policy(data_dir: Path) -> dict[str, Any]:
    """Load optional MDM/Intune/Jamf/SSO enterprise scope policy from disk."""
    path = Path(data_dir) / "org_scope_policy.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def evaluate_context_scope(
    *,
    app_owner: str,
    policy: Mapping[str, Any],
    is_vdi_window: bool = False,
    browser_origin: str = "",
    browser_profile: str = "",
    client_id: str = "",
    org_policy: Mapping[str, Any] | None = None,
) -> ScopeDecision:
    """Evaluate whether an event is inside the approved work context boundary."""
    app_norm = normalize_app_id(app_owner)
    client_slug = sanitize_client_id(client_id)
    if not app_norm:
        return ScopeDecision(False, "empty_app_owner", "out_of_scope", client_slug, "")

    org = org_policy or {}
    allowed_apps = {
        normalize_app_id(a)
        for a in list(policy.get("allowlist_apps", [])) + list(org.get("allowlist_apps", []))
        if normalize_app_id(a)
    }
    allowed_vdi = {
        normalize_app_id(a)
        for a in list(policy.get("allowlist_vdi_windows", []))
        + list(org.get("allowlist_vdi_windows", []))
        if normalize_app_id(a)
    }
    allowed_origins = [
        o
        for o in list(policy.get("allowed_origins", []))
        + list(org.get("discovery_allowed_origins", []))
        if normalize_origin(o)
    ]
    policy_source = "org_policy" if org else "user"

    # 1. VDI window check — enforces allowlist_vdi_windows explicitly.
    if is_vdi_window:
        if app_norm in allowed_vdi:
            return ScopeDecision(
                True,
                "vdi_window_approved",
                "vdi_session",
                client_slug,
                app_norm,
                policy_source=policy_source,
            )
        return ScopeDecision(
            False,
            "vdi_window_not_allowlisted",
            "out_of_scope",
            client_slug,
            app_norm,
            policy_source=policy_source,
        )

    # 2. Browser check — never allowlist a browser wholesale; require work profile + origin.
    if is_browser_app(app_norm):
        if is_personal_profile(browser_profile):
            return ScopeDecision(
                False,
                "personal_browser_profile_excluded",
                "out_of_scope",
                client_slug,
                app_norm,
                normalize_origin(browser_origin),
                policy_source=policy_source,
            )
        origin_norm = normalize_origin(browser_origin)
        if not origin_norm:
            return ScopeDecision(
                False,
                "browser_origin_missing",
                "out_of_scope",
                client_slug,
                app_norm,
                "",
                policy_source=policy_source,
            )
        if origin_matches(origin_norm, allowed_origins):
            return ScopeDecision(
                True,
                "browser_origin_approved",
                "browser_origin",
                client_slug,
                app_norm,
                origin_norm,
                policy_source=policy_source,
            )
        return ScopeDecision(
            False,
            "browser_origin_not_allowlisted",
            "out_of_scope",
            client_slug,
            app_norm,
            origin_norm,
            policy_source=policy_source,
        )

    # 3. Native desktop work app — exact normalized app ID match only.
    if app_norm in allowed_apps:
        return ScopeDecision(
            True,
            "native_app_approved",
            "native_app",
            client_slug,
            app_norm,
            policy_source=policy_source,
        )
    return ScopeDecision(
        False,
        "app_not_allowlisted",
        "out_of_scope",
        client_slug,
        app_norm,
        policy_source=policy_source,
    )


class ScopeCandidateStore:
    """Metadata-only queue of unapproved apps/origins for 1-click user approval."""

    def __init__(self, data_dir: Path) -> None:
        self._path = Path(data_dir) / "scope_candidates.json"

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"pending": {}, "denied": []}
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return {
                    "pending": dict(loaded.get("pending") or {}),
                    "denied": list(loaded.get("denied") or []),
                }
        except (OSError, ValueError):
            pass
        return {"pending": {}, "denied": []}

    def _save(self, data: Mapping[str, Any]) -> None:
        ensure_private_dir(self._path.parent)
        self._path.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
        make_private_file(self._path)

    def record_candidate(
        self,
        *,
        kind: str,
        value: str,
        client_id: str = "default",
    ) -> dict[str, Any] | None:
        norm = normalize_origin(value) if kind == "origin" else normalize_app_id(value)
        if not norm:
            return None
        key = f"{kind}:{norm}"
        state = self._load()
        if key in state["denied"]:
            return None
        entry = state["pending"].get(key) or {
            "key": key,
            "kind": kind,
            "value": norm,
            "client_id": sanitize_client_id(client_id),
            "seen_count": 0,
            "last_seen": 0.0,
        }
        entry["seen_count"] = int(entry.get("seen_count", 0)) + 1
        entry["last_seen"] = round(time.time(), 3)
        state["pending"][key] = entry
        # Cap stored pending metadata entries.
        if len(state["pending"]) > 50:
            oldest = sorted(state["pending"].items(), key=lambda kv: kv[1].get("last_seen", 0))[0][
                0
            ]
            state["pending"].pop(oldest, None)
        self._save(state)
        return entry

    def list_candidates(self) -> list[dict[str, Any]]:
        state = self._load()
        return sorted(
            state["pending"].values(),
            key=lambda item: (-int(item.get("seen_count", 0)), str(item.get("value", ""))),
        )

    def remove_candidate(self, key: str, *, deny: bool = False) -> dict[str, Any] | None:
        state = self._load()
        item = state["pending"].pop(key, None)
        if deny and key not in state["denied"]:
            state["denied"].append(key)
        self._save(state)
        return item
