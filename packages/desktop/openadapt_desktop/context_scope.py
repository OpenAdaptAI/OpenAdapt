"""Which apps, sites and remote desktop windows discovery may observe.

An event is in scope only when all of these hold:

- The app matches an approved name exactly. ``edge`` never matches
  ``KnowledgeBase``. Case and spaces don't matter, so ``Windows App`` and
  ``WindowsApp`` are the same app.
- A browser event names its site, the site is approved, and the browser
  profile isn't a personal one. A browser is never approved as a whole.
- A remote desktop window belongs to an approved client.

Local settings come from the person at this computer. An organization's policy
(the cached Cloud policy, and ``<data_dir>/org_scope_policy.json`` when IT
deploys one) can only narrow them: an event must pass both. A policy that
can't be read, or that has a value of the wrong type, denies everything.

Approvals from the pending list belong to one client workspace. Approving a
site for one client doesn't approve it for another.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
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


def app_key(raw: str) -> str:
    """The form app names are compared in: the stem without spaces."""
    return re.sub(r"\s+", "", normalize_app_id(raw))


def app_slug(raw: str) -> str:
    """The form an app name is logged in: ``Windows App`` -> ``windows-app``."""
    return re.sub(r"[^a-z0-9._-]+", "-", normalize_app_id(raw)).strip("-._")[:40]


#: Remote desktop client windows, as the operating system names them. These are
#: the owners in Flow's ``backends/remote_window_presets.py``; a test compares
#: the two lists.
REMOTE_DESKTOP_APPS: tuple[str, ...] = (
    "WindowsApp",
    "Windows App",
    "msrdc",
    "mstsc",
    "Microsoft Remote Desktop",
    "Citrix Viewer",
    "wfica32",
    "wfica",
    "CDViewer",
    "xfreerdp",
    "Parallels Desktop",
    "Parallels Client",
    "prl_client_app",
)

#: Remote desktop windows discovery may observe unless the person changes the
#: list. ``Citrix`` covers every Citrix window owner (:data:`APP_GROUPS`).
DEFAULT_VDI_WINDOWS: tuple[str, ...] = ("Windows App", "msrdc", "mstsc", "Citrix")

#: One name an approved list may use for several window owners.
APP_GROUPS: dict[str, frozenset[str]] = {
    "citrix": frozenset(
        {"citrix", "citrixviewer", "citrixworkspace", "wfica32", "wfica", "cdviewer"}
    ),
    "windowsapp": frozenset({"windowsapp", "microsoftremotedesktop"}),
    "parallels": frozenset({"parallels", "parallelsdesktop", "parallelsclient", "prl_client_app"}),
}

_REMOTE_DESKTOP_KEYS = frozenset(
    {app_key(a) for a in REMOTE_DESKTOP_APPS} | set().union(*APP_GROUPS.values())
)
_BROWSER_KEYS = frozenset(app_key(a) for a in BROWSER_APPS)


def app_keys(names: Iterable[Any]) -> frozenset[str]:
    """Every app a list of approved names covers."""
    out: set[str] = set()
    for name in names:
        key = app_key(name) if isinstance(name, str) else ""
        if key:
            out |= APP_GROUPS.get(key, frozenset({key}))
    return frozenset(out)


def is_remote_desktop_app(app_owner: str) -> bool:
    return app_key(app_owner) in _REMOTE_DESKTOP_KEYS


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


def _split_port(host: str) -> tuple[str, str]:
    name, _, port = host.partition(":")
    return name, port


def _name_covers(pattern: str, name: str) -> bool:
    """Whether one host pattern covers another host or pattern (no ports)."""
    if pattern == name:
        return True
    if not pattern.startswith("*."):
        return False
    suffix = pattern[2:]
    bare = name[2:] if name.startswith("*.") else name
    return bare == suffix or bare.endswith(f".{suffix}")


def matching_origin_patterns(origin: str, allowed_patterns: Iterable[str]) -> list[str]:
    """The approved patterns that cover ``origin``, normalized."""
    host = normalize_origin(origin)
    if not host or host.startswith("*."):
        return []
    name, port = _split_port(host)
    out = []
    for raw in allowed_patterns:
        pat_name, pat_port = _split_port(normalize_origin(raw))
        if pat_name and _name_covers(pat_name, name) and pat_port in ("", port):
            out.append(f"{pat_name}:{pat_port}" if pat_port else pat_name)
    return out


def origin_matches(origin: str, allowed_patterns: Sequence[str]) -> bool:
    """Return True if ``origin`` matches any exact or ``*.domain`` allowlist pattern."""
    return bool(matching_origin_patterns(origin, allowed_patterns))


def intersect_origins(left: Iterable[str], right: Iterable[str]) -> list[str]:
    """The patterns for exactly the sites that both lists approve."""
    out: list[str] = []
    others = [normalize_origin(r) for r in right]
    for raw in left:
        one = normalize_origin(raw)
        for two in others:
            if not one or not two:
                continue
            (name_a, port_a), (name_b, port_b) = _split_port(one), _split_port(two)
            if port_a and port_b and port_a != port_b:
                continue
            if _name_covers(name_a, name_b):
                name = name_b
            elif _name_covers(name_b, name_a):
                name = name_a
            else:
                continue
            port = port_a or port_b
            both = f"{name}:{port}" if port else name
            if both not in out:
                out.append(both)
    return out


def sanitize_client_id(raw: str | None) -> str:
    """Validate or normalize a client tenant identifier."""
    s = str(raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9_-]+", "-", s).strip("-_")
    if s and _CLIENT_SLUG_RE.match(s):
        return s
    return "default"


def is_browser_app(app_owner: str) -> bool:
    return app_key(app_owner) in _BROWSER_KEYS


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


DISCOVERY_TIERS = ("L0_off", "L1_structural", "L2_local_semantic")
_PROVIDERS = frozenset(
    {"1password", "bitwarden", "wincred", "keychain", "passkey", "sso", "human_handoff"}
)
_CLASSES = frozenset({"secrets", "auth_challenge", "payment", "phi_pii", "private_comms"})
#: Cloud's values, and the older ones ``org.msp_client_isolation_mode`` used.
#: Cloud sends both keys, each with its own words for the same setting.
_ISOLATION_MODES = {
    "strict_per_workspace": "strict_per_workspace",
    "shared_org": "shared_org",
    "strict_per_client": "strict_per_workspace",
    "standard": "shared_org",
}
_OLDER_BADGE_VALUES = {"show_openadapt_badge": True, "white_label_only": False}
_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: What :func:`load_org_scope_policy` returns for a file it can't use.
MALFORMED_POLICY: dict[str, Any] = {"malformed": True}


@dataclass(frozen=True)
class OrgDiscoveryPolicy:
    """What an organization permits. ``None`` means it says nothing about that.

    ``state`` is ``none`` (no organization applies), ``active``, ``malformed``
    or ``unavailable`` (this computer is signed in but holds no policy it can
    use). The last two deny all background discovery.
    """

    state: str = "none"
    source: str = "none"
    max_tier: str | None = None
    apps: frozenset[str] | None = None
    vdi_windows: frozenset[str] | None = None
    origins: tuple[str, ...] | None = None
    auth_providers: frozenset[str] | None = None
    #: Classes the organization requires. They add to the person's own.
    sensitivity_classes: frozenset[str] = frozenset()
    #: A threshold for Cloud's fleet report. Nothing on this computer uses it.
    min_k_users: int | None = None
    #: Reported only. Desktop keeps workspaces apart in every mode.
    isolation_mode: str | None = None
    #: Reported only. Desktop doesn't hide or refuse a pack because of it yet.
    vertical_packs: frozenset[str] | None = None
    #: Whether proof reports carry the OpenAdapt badge.
    proof_report_badge: bool | None = None
    background_allowed: bool = True

    @property
    def denies_all(self) -> bool:
        return self.state in ("malformed", "unavailable")

    def narrow(self, other: OrgDiscoveryPolicy) -> OrgDiscoveryPolicy:
        """Both policies at once: the stricter answer for every setting."""
        if other.state == "none":
            return self
        if self.state == "none":
            return other
        if self.denies_all:
            return self
        if other.denies_all:
            return other

        def both(a: frozenset[str] | None, b: frozenset[str] | None) -> frozenset[str] | None:
            return b if a is None else a if b is None else a & b

        origins = self.origins if other.origins is None else other.origins
        if self.origins is not None and other.origins is not None:
            origins = tuple(intersect_origins(self.origins, other.origins))
        tiers = [t for t in (self.max_tier, other.max_tier) if t is not None]
        ks = [k for k in (self.min_k_users, other.min_k_users) if k is not None]
        modes = {self.isolation_mode, other.isolation_mode} - {None}
        badges = {self.proof_report_badge, other.proof_report_badge} - {None}
        return OrgDiscoveryPolicy(
            state="active",
            source=self.source,
            max_tier=min(tiers, key=DISCOVERY_TIERS.index) if tiers else None,
            apps=both(self.apps, other.apps),
            vdi_windows=both(self.vdi_windows, other.vdi_windows),
            origins=origins,
            auth_providers=both(self.auth_providers, other.auth_providers),
            sensitivity_classes=self.sensitivity_classes | other.sensitivity_classes,
            min_k_users=max(ks) if ks else None,
            isolation_mode="strict_per_workspace" if len(modes) > 1 else next(iter(modes), None),
            vertical_packs=both(self.vertical_packs, other.vertical_packs),
            proof_report_badge=False if len(badges) > 1 else next(iter(badges), None),
            background_allowed=self.background_allowed and other.background_allowed,
        )


class _Malformed(ValueError):
    pass


def _names(value: Any) -> list[str]:
    """A list of names. Cloud stores the app list as one comma-separated text."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return list(value)
    raise _Malformed


def _known(value: Any, known: frozenset[str]) -> frozenset[str]:
    names = frozenset(_names(value))
    if not names <= known:
        raise _Malformed
    return names


def parse_org_discovery_policy(raw: Any, *, source: str = "org_file") -> OrgDiscoveryPolicy:
    """Read the discovery settings of one organization policy.

    ``raw`` is the ``org`` block of Cloud's effective policy, whose keys carry
    their full name (``org.discovery_tier``), or IT's local file, which may
    leave the prefix out. One bad value makes the whole policy malformed.
    """
    bad = OrgDiscoveryPolicy(state="malformed", source=source)
    if not isinstance(raw, Mapping) or raw.get("malformed") is True:
        return bad
    missing = object()

    def read(*names: str) -> Any:
        for name in names:
            for key in (f"org.{name}", name):
                if key in raw:
                    return raw[key]
        return missing

    try:
        tier = read("discovery_tier")
        if tier is not missing and tier not in DISCOVERY_TIERS:
            raise _Malformed
        apps = read("discovery_allowlist_apps", "allowlist_apps")
        app_set = None if apps is missing else app_keys(_names(apps))
        vdi = read("allowlist_vdi_windows")
        # Cloud's one list covers both work apps and remote desktop windows.
        vdi_set = app_set if vdi is missing else app_keys(_names(vdi))
        origins = read("discovery_allowed_origins", "allowed_origins")
        providers = read("discovery_vault_auth_providers")
        classes = read("discovery_sensitivity_classes")
        min_k = read("discovery_min_k_users")
        if min_k is not missing and (
            isinstance(min_k, bool) or not isinstance(min_k, int) or min_k < 1
        ):
            raise _Malformed
        modes = [
            m
            for m in (read("workspace_isolation_mode"), read("msp_client_isolation_mode"))
            if m is not missing
        ]
        if any(m not in _ISOLATION_MODES for m in modes):
            raise _Malformed
        modes = [_ISOLATION_MODES[m] for m in modes]
        packs = read("vertical_pack_allowlist")
        if packs is not missing and not (
            isinstance(packs, (list, tuple))
            and all(isinstance(p, str) and _PACK_ID_RE.match(p) for p in packs)
        ):
            raise _Malformed
        badge = read("proof_report_badge")
        if badge is missing:
            badge = read("msp_monthly_report_badge")
            if badge is not missing:
                if badge not in _OLDER_BADGE_VALUES:
                    raise _Malformed
                badge = _OLDER_BADGE_VALUES[badge]
        elif not isinstance(badge, bool):
            raise _Malformed
        background = read("shadow_background_policy")
        if background is not missing and background not in ("disabled", "user_opt_in"):
            raise _Malformed
        return OrgDiscoveryPolicy(
            state="active",
            source=source,
            max_tier=None if tier is missing else tier,
            apps=app_set,
            vdi_windows=vdi_set,
            # An entry that isn't a usable domain approves nothing.
            origins=(
                None
                if origins is missing
                else tuple(o for o in map(normalize_origin, _names(origins)) if o)
            ),
            auth_providers=None if providers is missing else _known(providers, _PROVIDERS),
            sensitivity_classes=(frozenset() if classes is missing else _known(classes, _CLASSES)),
            min_k_users=None if min_k is missing else min_k,
            isolation_mode=(
                None
                if not modes
                else "strict_per_workspace"
                if "strict_per_workspace" in modes
                else "shared_org"
            ),
            vertical_packs=None if packs is missing else frozenset(packs),
            proof_report_badge=None if badge is missing else badge,
            background_allowed=background != "disabled",
        )
    except (_Malformed, TypeError):
        return bad


def load_org_scope_policy(data_dir: Path) -> dict[str, Any]:
    """Read the policy file IT may deploy (Intune, Jamf). ``{}`` if there is none.

    A file that can't be read returns :data:`MALFORMED_POLICY`, which denies
    everything. It never reads as "no policy".
    """
    path = Path(data_dir) / "org_scope_policy.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return dict(MALFORMED_POLICY)
    try:
        loaded = json.loads(text)
    except ValueError:
        return dict(MALFORMED_POLICY)
    return loaded if isinstance(loaded, dict) else dict(MALFORMED_POLICY)


def evaluate_context_scope(
    *,
    app_owner: str,
    policy: Mapping[str, Any],
    is_vdi_window: bool = False,
    browser_origin: str = "",
    browser_profile: str = "",
    client_id: str = "",
    org_policy: Mapping[str, Any] | OrgDiscoveryPolicy | None = None,
) -> ScopeDecision:
    """Evaluate whether an event is inside the approved work context boundary."""
    app_norm = normalize_app_id(app_owner)
    client_slug = sanitize_client_id(client_id)
    if not app_norm:
        return ScopeDecision(False, "empty_app_owner", "out_of_scope", client_slug, "")

    if isinstance(org_policy, OrgDiscoveryPolicy):
        org = org_policy
    elif org_policy:
        org = parse_org_discovery_policy(org_policy)
    else:
        org = OrgDiscoveryPolicy()
    policy_source = "user" if org.state == "none" else "org_policy"
    if org.denies_all:
        return ScopeDecision(
            False,
            f"org_policy_{org.state}",
            "out_of_scope",
            client_slug,
            app_norm,
            policy_source=policy_source,
        )
    # An event must pass the person's list and the organization's list.
    key = app_key(app_norm)
    in_apps = key in app_keys(policy.get("allowlist_apps", [])) and (
        org.apps is None or key in org.apps
    )
    in_vdi = key in app_keys(policy.get("allowlist_vdi_windows", [])) and (
        org.vdi_windows is None or key in org.vdi_windows
    )
    allowed_origins = [o for o in policy.get("allowed_origins", []) if normalize_origin(o)]
    if org.origins is not None:
        allowed_origins = intersect_origins(allowed_origins, org.origins)

    # 1. Remote desktop windows, whoever calls it one.
    if is_vdi_window or is_remote_desktop_app(app_norm):
        if in_vdi:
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

    # 2. Browsers: the site must be approved and the profile must not be personal.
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

    # 3. Any other app: exact name only.
    if in_apps:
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


def candidate_key(workspace_id: str, kind: str, value: str) -> str:
    return f"{workspace_id}:{kind}:{value}"


class ScopeCandidateStore:
    """Apps and sites a person may approve, one entry per client workspace.

    It keeps names, a count and a time. It never keeps what happened there.
    """

    def __init__(self, data_dir: Path) -> None:
        self._path = Path(data_dir) / "scope_candidates.json"
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        empty: dict[str, Any] = {"pending": {}, "denied": []}
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return empty
        if not isinstance(loaded, dict):
            return empty
        raw = loaded.get("pending")
        pending: dict[str, Any] = {}
        for entry in raw.values() if isinstance(raw, dict) else []:
            if not isinstance(entry, dict):
                continue
            workspace = sanitize_client_id(entry.get("workspace_id") or entry.get("client_id"))
            kind, value = str(entry.get("kind") or ""), str(entry.get("value") or "")
            if kind not in ("origin", "app", "vdi") or not value:
                continue
            key = candidate_key(workspace, kind, value)
            pending[key] = {
                "key": key,
                "workspace_id": workspace,
                "client_id": workspace,
                "kind": kind,
                "value": value,
                "seen_count": int(entry.get("seen_count") or 0),
                "last_seen": float(entry.get("last_seen") or 0.0),
            }
        denied = loaded.get("denied")
        return {
            "pending": pending,
            "denied": [str(d) for d in denied] if isinstance(denied, list) else [],
        }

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
        workspace = sanitize_client_id(client_id)
        key = candidate_key(workspace, kind, norm)
        with self._lock:
            state = self._load()
            # An exclusion saved before entries had a workspace applies to all.
            if key in state["denied"] or f"{kind}:{norm}" in state["denied"]:
                return None
            entry = state["pending"].get(key) or {
                "key": key,
                "workspace_id": workspace,
                "client_id": workspace,
                "kind": kind,
                "value": norm,
                "seen_count": 0,
                "last_seen": 0.0,
            }
            entry["seen_count"] += 1
            entry["last_seen"] = round(time.time(), 3)
            state["pending"][key] = entry
            if len(state["pending"]) > 50:
                oldest = min(state["pending"], key=lambda k: state["pending"][k]["last_seen"])
                state["pending"].pop(oldest)
            self._save(state)
            return entry

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            return self._load()["pending"].get(key)

    def list_candidates(self) -> list[dict[str, Any]]:
        with self._lock:
            pending = self._load()["pending"].values()
        return sorted(pending, key=lambda item: (-item["seen_count"], item["key"]))

    def remove_candidate(self, key: str, *, deny: bool = False) -> dict[str, Any] | None:
        with self._lock:
            state = self._load()
            item = state["pending"].pop(key, None)
            if item is None:
                return None
            if deny and key not in state["denied"]:
                state["denied"].append(key)
            self._save(state)
            return item

    def purge(self) -> None:
        with self._lock:
            self._path.unlink(missing_ok=True)
