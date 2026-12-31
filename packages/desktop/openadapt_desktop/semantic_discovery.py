"""Continuous discovery: notices repeated steps in approved apps, on this computer.

Off by default. One :class:`SemanticDiscoveryService` per data folder serves
the background worker and the window's commands
(:func:`shared_discovery_service`), so a purge or a policy change reaches both.

Order of checks. :meth:`SemanticDiscoveryService.screen` looks at an event in
memory: first the sensitivity rules (``sensitivity_gate.py``), then the
approved scope (``context_scope.py``), both narrowed by the organization's
policy. The background worker calls it before anything else sees the event,
Shadow mode included.

What is stored, by level:

- Level 0 (``L0_off``): nothing.
- Level 1 (``L1_structural``): totals per client, app and kind of action, and
  totals of skipped events per reason (``discovery/counts.json``). No times and
  no order, so no workflow can be read from them.
- Level 2 (``L2_local_semantic``): one row per step
  (``discovery/events.jsonl``) with a time, the client, the app, an approved
  site, the kind of action, and ids made with a key that exists only in
  memory. The writer refuses any other field.

Window titles, typed text, commands and field values are used in memory only.
A restart or a purge makes a new key, so ids from before can't be matched with
ids from after.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from openadapt_desktop import policy as policy_mod
from openadapt_desktop.context_scope import (
    DEFAULT_VDI_WINDOWS,
    DISCOVERY_TIERS,
    OrgDiscoveryPolicy,
    ScopeCandidateStore,
    ScopeDecision,
    app_key,
    app_keys,
    app_slug,
    evaluate_context_scope,
    intersect_origins,
    is_remote_desktop_app,
    load_org_scope_policy,
    normalize_app_id,
    normalize_origin,
    parse_org_discovery_policy,
    sanitize_client_id,
)
from openadapt_desktop.private_fs import ensure_private_dir, make_private_file
from openadapt_desktop.sensitivity_gate import (
    SENSITIVITY_CLASSES,
    VAULT_AUTH_PROVIDERS,
    SensitivityDecision,
    build_auth_delegate_step,
    evaluate_sensitivity,
    is_secret_like_value,
)
from openadapt_desktop.vertical_packs import sensitivity_overrides_for_workspace
from openadapt_desktop.virality_ugc import scan_for_pii

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# Strict closed-schema validation for every event written to events.jsonl.
_ALLOWED_EVENT_KEYS = frozenset(
    {
        "ts",
        "kind",
        "client_id",
        "app",
        "origin",
        "scope_kind",
        "action",
        "screen_id",
        "ctrl_id",
        "control_role",
        "dataflow_edge",
        "sensitivity_class",
        "reason",
        "auth_provider",
    }
)
#: Rows that end a sequence: the miner never joins steps across one.
_BOUNDARY_KINDS = frozenset({"out_of_scope", "private_surface_skipped"})
_ALLOWED_KINDS = frozenset(
    {
        "out_of_scope",
        "private_surface_skipped",
        "native_semantic_step",
        "vdi_semantic_step",
        "auth_delegate_suggested",
    }
)
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
_SAFE_DATAFLOW_RE = re.compile(r"^[a-z0-9_.:-]{2,64} <- [a-z0-9_.:-]{2,64}$")

APPROVED_ACTION_KINDS = frozenset(
    {
        "click",
        "type_commit",
        "type_field",
        "key_press",
        "submit",
        "select",
        "navigate",
        "copy",
        "paste",
        "shortcut",
        "window_focus",
        "vdi_transition",
        "auth_handoff",
        "other_action",
    }
)

_CONTROL_ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{1,24}$")

_LEGACY_FORBIDDEN_KEYS = frozenset({"title_template", "command_template", "raw_title"})


#: Other names the recorders use for the same actions.
_ACTION_ALIASES = {
    "text_input": "type_field",
    "text_entry": "type_field",
    "key_category": "key_press",
    "key": "key_press",
}
#: Actions that repeat while a person does one thing. A run of them is one step.
_COLLAPSED_ACTIONS = frozenset({"type_field", "key_press"})


def _normalize_action_kind(raw: str) -> str:
    """An approved action name. An unknown one is ``other_action``, never a click."""
    s = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    s = _ACTION_ALIASES.get(s, s)
    if s in APPROVED_ACTION_KINDS:
        return s
    return "submit" if "save" in s or "submit" in s else "other_action"


def _normalize_control_role(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    if s and _CONTROL_ROLE_RE.match(s):
        return s
    return "control"


def _host_windows(preset: str | None) -> list[dict[str, Any]] | None:
    """Open remote desktop windows, or None when this build can't list them."""
    from openadapt_desktop.triage_service import _optional_flow_module

    module = _optional_flow_module("backends", "remote_window_presets")
    if module is None or not hasattr(module, "list_host_windows"):
        return None
    try:
        return list(module.list_host_windows(preset=preset))
    except (RuntimeError, OSError, ImportError):
        return None


def _window_luma(window: Mapping[str, Any]) -> list[int]:
    """Brightness samples of one window, never of what else is on the screen."""
    import io

    from PIL import Image  # type: ignore[import-not-found]

    from openadapt_desktop.triage_service import _optional_flow_module

    display = _optional_flow_module("backends", "remote_display")
    if display is None:
        return []
    png, _width, _height = display._default_window_client().capture(int(window["window_id"]))
    with Image.open(io.BytesIO(png)) as image:
        pixels = image.convert("L").resize((16, 16)).tobytes()
    return list(pixels)


def probe_vdi_capture(
    frame_luma_samples: Sequence[int] | None = None,
    *,
    owner: str | None = None,
    title: str | None = None,
    preset: str | None = None,
    approved_windows: Iterable[str] = DEFAULT_VDI_WINDOWS,
    list_windows: Callable[[str | None], list[dict[str, Any]] | None] = _host_windows,
    sample_window: Callable[[Mapping[str, Any]], Sequence[int]] = _window_luma,
) -> dict[str, Any]:
    """Check whether an approved remote desktop window can be captured.

    ``owner``, ``title`` and ``preset`` choose a window. Without an open,
    approved window the answer is ``ok: False``: nothing else on the screen is
    ever sampled. ``frame_luma_samples`` classifies brightness values a caller
    already has.
    """
    source = "caller"
    window: Mapping[str, Any] | None = None
    if frame_luma_samples is not None:
        samples = [int(x) for x in frame_luma_samples]
    else:
        source = "remote_desktop_window"
        try:
            windows = list_windows(preset)
        except ValueError:
            return _no_window("unknown_preset", "That isn't a remote desktop app OpenAdapt knows.")
        if windows is None:
            return _no_window(
                "window_list_unavailable",
                "This version of OpenAdapt can't list remote desktop windows on this computer.",
            )
        approved = app_keys(approved_windows)
        found = [
            w
            for w in windows
            if app_key(str(w.get("owner") or "")) in approved
            and (not owner or app_key(str(w.get("owner") or "")) in app_keys([owner]))
            and (not title or str(w.get("title") or "") == title)
        ]
        found.sort(key=lambda w: not w.get("on_screen", True))
        if not found:
            return _no_window(
                "no_approved_vdi_window",
                "No approved remote desktop window is open. Open one, or add its app to "
                "the approved remote desktop windows, then check again.",
            )
        window = found[0]
        try:
            samples = [int(x) for x in sample_window(window)]
        except Exception as exc:  # a missing permission or a window that just closed
            logger.warning("Remote desktop capture check failed: {}", type(exc).__name__)
            samples = []
    bound = {"window_owner": app_slug(str(window.get("owner") or ""))} if window else {}
    if not samples:
        return {
            "ok": True,
            "capturable": False,
            "sample_source": source,
            "reason": "capture_unavailable_or_no_frame_samples",
            "advice": (
                "OpenAdapt couldn't read that window. Check the screen recording "
                "permission, and that the window isn't minimized."
            ),
            **bound,
        }
    if max(samples) <= 2:
        return {
            "ok": True,
            "capturable": False,
            "sample_source": source,
            "reason": "screen_capture_protection_detected",
            "advice": (
                "The window came back black. That usually means screen capture protection "
                "is on (Azure Virtual Desktop, Windows 365, or Citrix App Protection). "
                "OpenAdapt doesn't bypass it."
            ),
            **bound,
        }
    return {
        "ok": True,
        "capturable": True,
        "sample_source": source,
        "reason": "ok",
        "advice": "The remote desktop window can be captured from this computer.",
        **bound,
    }


def _no_window(reason: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "capturable": False,
        "sample_source": "none",
        "reason": reason,
        "error": message,
        "advice": message,
    }


@dataclass(frozen=True)
class DiscoveryPolicy:
    tier: str = "L0_off"
    allowlist_apps: tuple[str, ...] = ()
    allowlist_vdi_windows: tuple[str, ...] = DEFAULT_VDI_WINDOWS
    allowed_origins: tuple[str, ...] = ()
    vault_auth_provider: str = "sso"
    sensitivity_classes: tuple[str, ...] = SENSITIVITY_CLASSES
    min_repeats: int = 3
    #: The client the person is working for now. Events carry it.
    active_workspace_id: str = "default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "allowlist_apps": list(self.allowlist_apps),
            "allowlist_vdi_windows": list(self.allowlist_vdi_windows),
            "allowed_origins": list(self.allowed_origins),
            "vault_auth_provider": self.vault_auth_provider,
            "sensitivity_classes": list(self.sensitivity_classes),
            "min_repeats": self.min_repeats,
            "active_workspace_id": self.active_workspace_id,
            "workspace_scopes": {},
        }


#: What an approval of each candidate kind adds to.
_SCOPE_LISTS = {
    "origin": "allowed_origins",
    "app": "allowlist_apps",
    "vdi": "allowlist_vdi_windows",
}


@dataclass(frozen=True)
class ScreenedEvent:
    """One event after the checks. Lives in memory only."""

    allowed: bool
    tier: str
    client_id: str
    scope: ScopeDecision
    sensitivity: SensitivityDecision
    is_vdi: bool
    auth_provider: str
    generation: int
    #: Titles, labels and values. Kept out of ``repr`` so no log shows them.
    raw: Mapping[str, Any] = field(repr=False, default_factory=dict)

    @property
    def reason(self) -> str:
        return self.sensitivity.reason if self.sensitivity.blocked else self.scope.reason


#: How long the cached organization policy is reused before it is read again.
_ORG_POLICY_TTL_S = 15.0
_ORG_REFRESH_S = 3600.0
_ORG_RETRY_S = 300.0


class SemanticDiscoveryService:
    """The one owner of a data folder's discovery policy, log and keys."""

    def __init__(
        self,
        data_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
        hosted_host: Callable[[], str] | None = None,
        refresh_org_policy: Callable[[str], Any] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._policy_path = self._data_dir / "discovery_policy.json"
        self._log_dir = self._data_dir / "discovery"
        self._log_path = self._log_dir / "events.jsonl"
        self._counts_path = self._log_dir / "counts.json"
        self._candidates = ScopeCandidateStore(self._data_dir)
        self._clock = clock
        self._hosted_host = hosted_host
        self._refresh_org_policy = refresh_org_policy
        #: Called after a newer organization policy arrived in the background.
        self.on_org_policy_refreshed: Callable[[], Any] | None = None
        self._cloud: tuple[float, str, OrgDiscoveryPolicy] | None = None
        self._next_refresh = 0.0
        self._lock = threading.RLock()
        # In memory only, and replaced by a purge.
        self._generation = 0
        self._session_hmac_key: bytes = secrets.token_bytes(32)
        self._ephemeral_entities: dict[str, tuple[str, str, float]] = {}
        self._sticky_secret_fields: set[str] = set()
        self._last_row: tuple[str, ...] | None = None
        self._migrate_legacy_log_if_needed()

    def connect_cloud(
        self, hosted_host: Callable[[], str], refresh_org_policy: Callable[[str], Any] | None
    ) -> None:
        """Say which Cloud this computer belongs to, so its policy applies."""
        with self._lock:
            self._hosted_host = hosted_host
            self._refresh_org_policy = refresh_org_policy
            self._cloud = None

    def _migrate_legacy_log_if_needed(self) -> None:
        """Delete a log from before 0.42.0, which held titles and commands."""
        if not self._log_path.exists():
            return
        try:
            raw = self._log_path.read_text(encoding="utf-8")
            for line in raw.splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict) and (_LEGACY_FORBIDDEN_KEYS & set(obj.keys())):
                    self._log_path.unlink(missing_ok=True)
                    return
        except (OSError, ValueError):
            pass

    def _write_private(self, path: Path, text: str, *, append: bool = False) -> None:
        ensure_private_dir(path.parent)
        mode = "a" if append else "w"
        with path.open(mode, encoding="utf-8") as fh:
            fh.write(text)
        make_private_file(path)

    # ------------------------------------------------------------- policy

    def _cloud_policy(self) -> OrgDiscoveryPolicy:
        if self._hosted_host is None:
            return OrgDiscoveryPolicy()
        host = str(self._hosted_host() or "")
        now = time.monotonic()
        with self._lock:
            if (
                self._cloud is not None
                and self._cloud[1] == host
                and now - self._cloud[0] < _ORG_POLICY_TTL_S
            ):
                return self._cloud[2]
            state, org = policy_mod.cached_org_settings(host)
            if state == "active":
                parsed = parse_org_discovery_policy(org, source="cloud")
            else:
                parsed = OrgDiscoveryPolicy(
                    state=state, source="none" if state == "none" else "cloud"
                )
            self._cloud = (now, host, parsed)
            refresh = self._refresh_org_policy
            if refresh is None or state == "none" or now < self._next_refresh:
                return parsed
            self._next_refresh = now + (_ORG_REFRESH_S if state == "active" else _ORG_RETRY_S)
        # The cache expires after a day. Renew it, but never make an event wait.
        threading.Thread(
            target=self._refresh, args=(refresh, host), name="discovery-policy", daemon=True
        ).start()
        return parsed

    def _refresh(self, refresh: Callable[[str], Any], host: str) -> None:
        try:
            refresh(host)
        except Exception as exc:
            logger.debug("Organization policy not refreshed: {}", type(exc).__name__)
        self.reload_org_policy()
        if self.on_org_policy_refreshed is not None:
            self.on_org_policy_refreshed()

    def reload_org_policy(self) -> None:
        """Read the cached organization policy again at the next check."""
        with self._lock:
            self._cloud = None

    def org_policy(self) -> OrgDiscoveryPolicy:
        """Cloud's cached policy and IT's local file, whichever is stricter."""
        raw = load_org_scope_policy(self._data_dir)
        local_file = parse_org_discovery_policy(raw) if raw else OrgDiscoveryPolicy()
        return self._cloud_policy().narrow(local_file)

    def _local_policy(self) -> dict[str, Any]:
        """The person's own settings. A value that can't be read is its default."""
        out = DiscoveryPolicy().to_dict()
        with self._lock:
            try:
                loaded = json.loads(self._policy_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return out
        if not isinstance(loaded, dict):
            return out
        if loaded.get("tier") in DISCOVERY_TIERS:
            out["tier"] = loaded["tier"]
        for key in ("allowlist_apps", "allowlist_vdi_windows", "allowed_origins"):
            if isinstance(loaded.get(key), list):
                out[key] = [v for v in loaded[key] if isinstance(v, str)]
        if loaded.get("vault_auth_provider") in VAULT_AUTH_PROVIDERS:
            out["vault_auth_provider"] = loaded["vault_auth_provider"]
        if isinstance(loaded.get("sensitivity_classes"), list):
            kept = [c for c in SENSITIVITY_CLASSES if c in loaded["sensitivity_classes"]]
            out["sensitivity_classes"] = kept if "secrets" in kept else ["secrets", *kept]
        repeats = loaded.get("min_repeats")
        if isinstance(repeats, int) and not isinstance(repeats, bool):
            out["min_repeats"] = max(2, min(repeats, 50))
        out["active_workspace_id"] = sanitize_client_id(loaded.get("active_workspace_id"))
        scopes = loaded.get("workspace_scopes")
        for name, scope in scopes.items() if isinstance(scopes, dict) else []:
            if isinstance(scope, dict):
                out["workspace_scopes"][sanitize_client_id(name)] = {
                    key: [v for v in scope.get(key) or [] if isinstance(v, str)]
                    for key in _SCOPE_LISTS.values()
                }
        return out

    def _workspace_policy(self, local: Mapping[str, Any], workspace: str) -> dict[str, Any]:
        """The shared lists plus this one client's approvals."""
        out = dict(local)
        own = local["workspace_scopes"].get(workspace, {})
        for key in _SCOPE_LISTS.values():
            out[key] = list(dict.fromkeys([*local[key], *own.get(key, [])]))
        return out

    def effective_policy(self, workspace_id: str | None = None) -> dict[str, Any]:
        """What applies to one client now, after the organization narrowed it."""
        local = self._local_policy()
        workspace = sanitize_client_id(workspace_id or local["active_workspace_id"])
        return self._narrowed(self._workspace_policy(local, workspace), self.org_policy())

    @staticmethod
    def _narrowed(scoped: dict[str, Any], org: OrgDiscoveryPolicy) -> dict[str, Any]:
        out = {k: v for k, v in scoped.items() if k != "workspace_scopes"}
        if org.denies_all:
            out.update(tier="L0_off", allowlist_apps=[], allowlist_vdi_windows=[])
            out.update(allowed_origins=[], vault_auth_provider="human_handoff")
            out["sensitivity_classes"] = list(SENSITIVITY_CLASSES)
            return out
        if org.max_tier is not None:
            out["tier"] = min(out["tier"], org.max_tier, key=DISCOVERY_TIERS.index)
        if not org.background_allowed:
            out["tier"] = "L0_off"
        for key, permitted in (
            ("allowlist_apps", org.apps),
            ("allowlist_vdi_windows", org.vdi_windows),
        ):
            if permitted is None:
                continue
            kept: list[str] = []
            for name in out[key]:
                covers = app_keys([name])
                # A group name such as Citrix may be approved only in part.
                kept += [name] if covers <= permitted else sorted(covers & permitted)
            out[key] = list(dict.fromkeys(kept))
        if org.origins is not None:
            out["allowed_origins"] = intersect_origins(out["allowed_origins"], org.origins)
        if org.auth_providers is not None and out["vault_auth_provider"] not in org.auth_providers:
            out["vault_auth_provider"] = "human_handoff"
        required = org.sensitivity_classes | set(out["sensitivity_classes"])
        out["sensitivity_classes"] = [c for c in SENSITIVITY_CLASSES if c in required]
        return out

    def background_allowed(self) -> bool:
        """Whether the organization permits any background observation."""
        org = self.org_policy()
        return org.background_allowed and not org.denies_all

    def get_policy(self) -> dict[str, Any]:
        """The person's settings, what applies now, and what the organization changed."""
        local = self._local_policy()
        org = self.org_policy()
        scoped = self._workspace_policy(local, local["active_workspace_id"])
        effective = self._narrowed(scoped, org)
        narrowed = [k for k, v in effective.items() if v != scoped[k]]
        return {
            "ok": True,
            **local,
            "effective": effective,
            "org_policy": {
                "state": org.state,
                "source": org.source,
                "enforced": org.state != "none",
                "fail_closed": org.denies_all,
                "narrowed": narrowed,
                "narrowed_count": len(narrowed),
                "max_tier": "L0_off"
                if org.denies_all or not org.background_allowed
                else org.max_tier,
                "min_k_users": org.min_k_users,
                "workspace_isolation_mode": org.isolation_mode,
                "vertical_pack_allowlist": (
                    None if org.vertical_packs is None else sorted(org.vertical_packs)
                ),
                "proof_report_badge": org.proof_report_badge,
            },
        }

    def set_policy(
        self,
        *,
        tier: str | None = None,
        allowlist_apps: Sequence[str] | None = None,
        allowlist_vdi_windows: Sequence[str] | None = None,
        allowed_origins: Sequence[str] | None = None,
        vault_auth_provider: str | None = None,
        sensitivity_classes: Sequence[str] | None = None,
        min_repeats: int | None = None,
        active_workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Save the person's settings. The organization's limits still apply to them."""
        with self._lock:
            cur = self._local_policy()
            if tier is not None:
                if tier not in DISCOVERY_TIERS:
                    return {
                        "ok": False,
                        "error": f"tier must be one of: {', '.join(DISCOVERY_TIERS)}",
                    }
                cur["tier"] = tier
            for key, names, cap in (
                ("allowlist_apps", allowlist_apps, 50),
                ("allowlist_vdi_windows", allowlist_vdi_windows, 20),
            ):
                if names is not None:
                    cur[key] = [n for n in map(normalize_app_id, names) if n][:cap]
            if allowed_origins is not None:
                cur["allowed_origins"] = [o for o in map(normalize_origin, allowed_origins) if o][
                    :64
                ]
            if vault_auth_provider is not None:
                prov = str(vault_auth_provider).strip().lower()
                if prov not in VAULT_AUTH_PROVIDERS:
                    opts = ", ".join(VAULT_AUTH_PROVIDERS)
                    return {"ok": False, "error": f"vault_auth_provider must be one of: {opts}"}
                cur["vault_auth_provider"] = prov
            if sensitivity_classes is not None:
                # Password and key protection can't be turned off.
                wanted = {"secrets", *sensitivity_classes}
                cur["sensitivity_classes"] = [c for c in SENSITIVITY_CLASSES if c in wanted]
            if min_repeats is not None:
                cur["min_repeats"] = max(2, min(int(min_repeats), 50))
            if active_workspace_id is not None:
                cur["active_workspace_id"] = sanitize_client_id(active_workspace_id)
            self._write_private(self._policy_path, json.dumps(cur, indent=2) + "\n")
        return self.get_policy()

    # ------------------------------------------------------------- ids and rows

    def _ephemeral_hash(self, raw_value: str) -> str:
        return hmac.new(
            self._session_hmac_key,
            raw_value.strip().lower().encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:12]

    def _structural_screen_id(self, *, namespace: str, raw_hint: str, layout_hash: str = "") -> str:
        """Produce an opaque keyed structural screen ID in RAM (never stores raw text)."""
        basis = layout_hash.strip() or raw_hint.strip() or "default"
        return f"screen_{namespace}_{self._ephemeral_hash(basis)}"[:48]

    def _structural_ctrl_id(self, *, role: str, control_id: str = "", label_hint: str = "") -> str:
        basis = control_id.strip() or label_hint.strip() or role
        return f"ctrl_{role}_{self._ephemeral_hash(basis)}"[:48]

    def _link_dataflow_in_ram(
        self, *, client_id: str, source_tag: str, raw_value: str
    ) -> str | None:
        """Compare entity values in RAM within the same client_id only."""
        now = self._clock()
        expired = [k for k, (_, _, ts) in self._ephemeral_entities.items() if now - ts > 120.0]
        for k in expired:
            self._ephemeral_entities.pop(k, None)

        val = str(raw_value or "").strip()
        if len(val) < 3:
            return None
        digest = self._ephemeral_hash(f"{client_id}:{val}")
        prev = self._ephemeral_entities.get(digest)
        self._ephemeral_entities[digest] = (client_id, source_tag, now)
        if prev is not None and prev[0] == client_id and prev[1] != source_tag:
            return f"{source_tag} <- {prev[1]}"
        return None

    def _validate_and_write_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Append one row. Refuses any field or value outside the fixed schema."""
        keys = set(event.keys())
        unknown_keys = keys - _ALLOWED_EVENT_KEYS
        if unknown_keys:
            return {
                "ok": False,
                "blocked": True,
                "reason": "closed_schema_unknown_keys",
                "unknown_keys": sorted(unknown_keys),
            }
        if event.get("kind") not in _ALLOWED_KINDS:
            return {"ok": False, "blocked": True, "reason": "closed_schema_invalid_kind"}
        for k, v in event.items():
            if k == "ts":
                if not isinstance(v, (int, float)):
                    return {"ok": False, "blocked": True, "reason": "closed_schema_invalid_ts"}
                continue
            if not isinstance(v, str):
                return {"ok": False, "blocked": True, "reason": f"closed_schema_non_string:{k}"}
            if k == "dataflow_edge":
                if not _SAFE_DATAFLOW_RE.match(v):
                    return {"ok": False, "blocked": True, "reason": "closed_schema_bad_dataflow"}
            elif not _SAFE_SLUG_RE.match(v):
                return {"ok": False, "blocked": True, "reason": f"closed_schema_unsafe_value:{k}"}

        pii_hits = scan_for_pii(event)
        if pii_hits:
            return {
                "ok": False,
                "blocked": True,
                "reason": "closed_writer_pii_blocked",
                "pii_hits": pii_hits,
            }
        line = json.dumps(dict(event), separators=(",", ":")) + "\n"
        self._write_private(self._log_path, line, append=True)
        return {"ok": True, "event": dict(event)}

    def _write_row(self, row: dict[str, Any], *, collapse: bool) -> dict[str, Any]:
        """Write a row, or skip one that only repeats the row before it."""
        signature = tuple(f"{k}={v}" for k, v in sorted(row.items()) if k != "ts")
        if collapse and signature == self._last_row:
            return {"ok": True, "deduplicated": True, "event": row}
        written = self._validate_and_write_event(row)
        if written["ok"]:
            self._last_row = signature
        return written

    def _read_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {"activity": {}, "skipped": {}}
        try:
            loaded = json.loads(self._counts_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return out
        for name in out:
            table = loaded.get(name) if isinstance(loaded, dict) else None
            if isinstance(table, dict):
                out[name] = {k: v for k, v in table.items() if isinstance(v, int)}
        return out

    def _count(self, table: str, key: str) -> None:
        counts = self._read_counts()
        counts[table][key] = counts[table].get(key, 0) + 1
        self._write_private(self._counts_path, json.dumps(counts, sort_keys=True) + "\n")

    # ------------------------------------------------------------- observing

    def titles_allowed(self) -> bool:
        """Whether window titles may be read, in memory.

        Shadow mode's notice says it never reads them. Discovery is a separate
        choice, so they are read only while its level is on.
        """
        return self.effective_policy()["tier"] != "L0_off"

    def screen(
        self,
        *,
        app_owner: str,
        action_kind: str,
        window_title: str = "",
        control_id: str = "",
        control_role: str = "control",
        control_label: str = "",
        field_value: str = "",
        command_text: str = "",
        autocomplete: str = "",
        browser_origin: str = "",
        browser_profile: str = "",
        client_id: str | None = None,
        is_password_field: bool = False,
        is_secure_desktop: bool = False,
        is_incognito: bool = False,
        is_vdi_window: bool = False,
        vdi_header_text: str = "",
        vdi_roi_text: str = "",
        vdi_layout_hash: str = "",
        typing_produced_readable_text: bool = True,
    ) -> ScreenedEvent:
        """Check one event in memory, before anything stores or forwards it.

        Works at every level, off included, because Shadow mode's background
        observation depends on it too. Writes nothing.
        """
        policy = self.effective_policy(client_id)
        workspace = sanitize_client_id(client_id or policy["active_workspace_id"])
        is_vdi = is_vdi_window or is_remote_desktop_app(app_owner)
        with self._lock:
            generation = self._generation
            if control_id and is_password_field:
                self._sticky_secret_fields.add(control_id)
            password = is_password_field or control_id in self._sticky_secret_fields
        sensitivity = evaluate_sensitivity(
            app_owner=app_owner,
            browser_origin=browser_origin,
            window_title=window_title,
            control_label=control_label,
            autocomplete=autocomplete,
            field_value=field_value or command_text,
            vdi_header_text=vdi_header_text,
            vdi_roi_text=vdi_roi_text,
            is_password_field=password,
            is_secure_desktop=is_secure_desktop,
            is_incognito=is_incognito,
            typing_produced_readable_text=typing_produced_readable_text,
            enabled_classes=policy["sensitivity_classes"],
            approved_origins=policy["allowed_origins"],
            pack_sites=sensitivity_overrides_for_workspace(self._data_dir, workspace),
        )
        org = self.org_policy()
        scope = evaluate_context_scope(
            app_owner=app_owner,
            policy=policy,
            is_vdi_window=is_vdi,
            browser_origin=browser_origin,
            browser_profile=browser_profile,
            client_id=workspace,
            org_policy=org,
        )
        return ScreenedEvent(
            allowed=scope.allowed and not sensitivity.blocked,
            tier=policy["tier"],
            client_id=workspace,
            scope=scope,
            sensitivity=sensitivity,
            is_vdi=is_vdi,
            auth_provider=policy["vault_auth_provider"],
            generation=generation,
            raw={
                "action": _normalize_action_kind(action_kind),
                "role": _normalize_control_role(control_role),
                "control_id": control_id,
                "label": vdi_roi_text or control_label,
                "screen": (vdi_header_text or window_title)
                if is_vdi
                else (scope.normalized_origin or window_title),
                "layout": vdi_layout_hash,
                "value": field_value,
            },
        )

    def observe_event(self, **event: Any) -> dict[str, Any]:
        """Check one event and store what the current level allows."""
        if self.effective_policy()["tier"] == "L0_off":
            return {"ok": True, "skipped": True, "reason": "discovery_off"}
        return self.record(self.screen(**event))

    def record(self, seen: ScreenedEvent) -> dict[str, Any]:
        """Store a checked event at its level, or the fact that one was skipped."""
        if seen.tier == "L0_off":
            return {"ok": True, "skipped": True, "reason": "discovery_off"}
        with self._lock:
            if seen.generation != self._generation:
                return {"ok": True, "skipped": True, "reason": "purged"}
            ts = round(self._clock(), 3)
            if seen.sensitivity.blocked:
                return self._record_sensitive(seen, ts)
            if not seen.scope.allowed:
                self._offer_candidate(seen)
                return self._record_boundary(
                    seen.tier,
                    {
                        "ts": ts,
                        "kind": "out_of_scope",
                        "client_id": seen.client_id,
                        "reason": seen.scope.reason,
                    },
                )
            return self._record_step(seen, ts)

    def _record_sensitive(self, seen: ScreenedEvent, ts: float) -> dict[str, Any]:
        sens = seen.sensitivity
        base = {
            "ts": ts,
            "client_id": seen.client_id,
            "sensitivity_class": sens.sensitivity_class,
            "reason": sens.reason,
        }
        if not (sens.suggest_auth_delegate and seen.scope.allowed):
            return self._record_boundary(seen.tier, {**base, "kind": "private_surface_skipped"})
        # A sign-in on an approved screen is a step in its own right: a person
        # signs in there. The row says where, never what was on the screen.
        row = {
            "ts": ts,
            "kind": "auth_delegate_suggested",
            "client_id": seen.client_id,
            "app": app_slug(seen.scope.normalized_app),
            "sensitivity_class": "auth_challenge",
            "reason": "sign_in_screen",
            "auth_provider": seen.auth_provider,
        }
        if seen.scope.normalized_origin:
            row["origin"] = seen.scope.normalized_origin[:60]
        if seen.tier == "L1_structural":
            self._count("skipped", "sign_in_screen")
            return {"ok": True, "aggregated": True, "event": row}
        return self._write_row(row, collapse=True)

    def _record_boundary(self, tier: str, row: dict[str, Any]) -> dict[str, Any]:
        if tier == "L1_structural":
            self._count("skipped", str(row["reason"]))
            return {"ok": True, "aggregated": True, "event": row}
        return self._write_row(row, collapse=True)

    def mark_gap(self, reason: str = "observation_gap") -> None:
        """Note that events were missed here, so no sequence crosses the gap."""
        policy = self.effective_policy()
        if policy["tier"] != "L2_local_semantic":
            return
        with self._lock:
            self._write_row(
                {
                    "ts": round(self._clock(), 3),
                    "kind": "out_of_scope",
                    "client_id": policy["active_workspace_id"],
                    "reason": reason,
                },
                collapse=True,
            )

    def _offer_candidate(self, seen: ScreenedEvent) -> None:
        kind = {
            "browser_origin_not_allowlisted": "origin",
            "app_not_allowlisted": "app",
            "vdi_window_not_allowlisted": "vdi",
        }.get(seen.scope.reason)
        value = seen.scope.normalized_origin if kind == "origin" else seen.scope.normalized_app
        if kind and value:
            self._candidates.record_candidate(kind=kind, value=value, client_id=seen.client_id)

    def _record_step(self, seen: ScreenedEvent, ts: float) -> dict[str, Any]:
        scope, raw = seen.scope, seen.raw
        action = raw["action"]
        if seen.tier == "L1_structural":
            app = app_slug(scope.normalized_app)
            self._count("activity", f"{seen.client_id}|{app}|{action}")
            return {
                "ok": True,
                "aggregated": True,
                "event": {
                    "kind": "structural_activity",
                    "client_id": seen.client_id,
                    "app": app,
                    "action": action,
                },
            }
        screen_id = self._structural_screen_id(
            namespace="vdi" if seen.is_vdi else "app",
            raw_hint=raw["screen"],
            layout_hash=raw["layout"],
        )
        ctrl_id = self._structural_ctrl_id(
            role=raw["role"], control_id=raw["control_id"], label_hint=raw["label"]
        )
        row: dict[str, Any] = {
            "ts": ts,
            "kind": "vdi_semantic_step" if seen.is_vdi else "native_semantic_step",
            "client_id": seen.client_id,
            "app": app_slug(scope.normalized_app),
            "scope_kind": scope.scope_kind,
            "screen_id": screen_id,
            "action": action,
            "control_role": raw["role"],
            "ctrl_id": ctrl_id,
        }
        if scope.normalized_origin:
            row["origin"] = scope.normalized_origin[:60]
        value = raw["value"].strip()
        if value and (_EMAIL_RE.fullmatch(value) or not is_secret_like_value(value)):
            edge = self._link_dataflow_in_ram(
                client_id=seen.client_id, source_tag=f"{screen_id}.{ctrl_id}", raw_value=value
            )
            if edge:
                row["dataflow_edge"] = edge
        return self._write_row(row, collapse=action in _COLLAPSED_ACTIONS)

    # ------------------------------------------------------------- approvals

    def list_scope_candidates(self) -> dict[str, Any]:
        return {"ok": True, "candidates": self._candidates.list_candidates()}

    def approve_scope_candidate(self, key: str) -> dict[str, Any]:
        """Approve one pending app or site for the client it was seen with."""
        with self._lock:
            item = self._candidates.get(key)
            if item is None:
                return {"ok": False, "error": f"scope candidate not found: {key}"}
            org = self.org_policy()
            value, kind, workspace = item["value"], item["kind"], item["workspace_id"]
            if kind == "origin":
                permitted = org.origins is None or bool(intersect_origins([value], org.origins))
            else:
                names = org.vdi_windows if kind == "vdi" else org.apps
                permitted = names is None or app_key(value) in names
            if org.denies_all or not permitted:
                return {
                    "ok": False,
                    "code": "org_policy",
                    "error": (
                        f"Your organization's policy doesn't include {value}. "
                        "Ask an admin to add it."
                    ),
                }
            cur = self._local_policy()
            own = cur["workspace_scopes"].setdefault(
                workspace, {name: [] for name in _SCOPE_LISTS.values()}
            )
            if value not in own[_SCOPE_LISTS[kind]]:
                own[_SCOPE_LISTS[kind]].append(value)
            self._write_private(self._policy_path, json.dumps(cur, indent=2) + "\n")
            self._candidates.remove_candidate(key)
        return {
            "ok": True,
            "approved": item,
            "workspace_id": workspace,
            "policy": self.effective_policy(workspace),
        }

    def revoke_scope_approval(self, workspace_id: str, kind: str, value: str) -> dict[str, Any]:
        """Take back one approval. The app or site may be offered again later."""
        workspace = sanitize_client_id(workspace_id)
        name = _SCOPE_LISTS.get(kind)
        with self._lock:
            cur = self._local_policy()
            own = cur["workspace_scopes"].get(workspace, {})
            if name is None or value not in own.get(name, []):
                return {"ok": False, "error": "That approval isn't saved."}
            own[name].remove(value)
            if not any(own.values()):
                del cur["workspace_scopes"][workspace]
            self._write_private(self._policy_path, json.dumps(cur, indent=2) + "\n")
        return self.get_policy()

    def deny_scope_candidate(self, key: str) -> dict[str, Any]:
        item = self._candidates.remove_candidate(key, deny=True)
        if item is None:
            return {"ok": False, "error": f"scope candidate not found: {key}"}
        return {"ok": True, "denied": item}

    # ------------------------------------------------------------- reading

    def _rows(self) -> list[dict[str, Any]]:
        with self._lock:
            self._migrate_legacy_log_if_needed()
            try:
                text = self._log_path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                return []
        rows = []
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def list_events(self, *, limit: int = 100, client_id: str | None = None) -> dict[str, Any]:
        rows = self._rows()
        if client_id:
            wanted = sanitize_client_id(client_id)
            rows = [r for r in rows if r.get("client_id") == wanted]
        with self._lock:
            counts = self._read_counts()
        return {
            "ok": True,
            "events": rows[-max(1, min(int(limit), 500)) :],
            "total": len(rows),
            "counts": counts,
            "counted": sum(counts["activity"].values()),
        }

    def _segments(self) -> dict[str, list[list[dict[str, Any]]]]:
        """Each client's unbroken runs of steps.

        A skipped screen, a gap in observation, or another client's step ends
        the run, so a sequence never joins what happened before with what
        happened after.
        """
        out: dict[str, list[list[dict[str, Any]]]] = {}
        run_client: str | None = None
        for row in self._rows()[-5000:]:
            if row.get("kind") in _BOUNDARY_KINDS:
                run_client = None
                continue
            client = str(row.get("client_id") or "default")
            if client != run_client:
                out.setdefault(client, []).append([])
                run_client = client
            out[client][-1].append(row)
        return out

    def mine_repeated_workflows(
        self, *, min_repeats: int | None = None, client_id: str | None = None
    ) -> dict[str, Any]:
        """Find sequences of 2 to 6 steps that repeat, separately per client."""
        policy = self.effective_policy()
        if policy["tier"] != "L2_local_semantic":
            return {
                "ok": True,
                "proposals": [],
                "note": "Workflow suggestions need Level 2. Level 1 keeps totals only.",
            }
        threshold = max(2, int(min_repeats if min_repeats is not None else policy["min_repeats"]))
        wanted = sanitize_client_id(client_id) if client_id else None
        proposals: list[dict[str, Any]] = []
        for cid, runs in self._segments().items():
            if wanted is None or cid == wanted:
                proposals += self._mine_client(cid, runs, threshold)
        return {"ok": True, "proposals": proposals}

    @staticmethod
    def _token(step: Mapping[str, Any]) -> str:
        if step.get("kind") == "auth_delegate_suggested":
            target = step.get("origin") or step.get("app") or "unknown"
            return f"auth_delegate:{step.get('auth_provider') or 'sso'}:{target}"
        where = step.get("origin") or step.get("app") or ""
        return ":".join(
            str(part or "")
            for part in (where, step.get("screen_id"), step.get("action"), step.get("ctrl_id"))
        )

    def _mine_client(
        self, cid: str, runs: list[list[dict[str, Any]]], threshold: int
    ) -> list[dict[str, Any]]:
        counts: Counter[tuple[str, ...]] = Counter()
        edges: dict[tuple[str, ...], set[str]] = {}
        example: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for steps in runs:
            tokens = [self._token(s) for s in steps]
            for width in (6, 5, 4, 3, 2):
                for i in range(0, len(tokens) - width + 1):
                    seq = tuple(tokens[i : i + width])
                    if len(set(seq)) < 2:
                        continue
                    counts[seq] += 1
                    example.setdefault(seq, steps[i : i + width])
                    edges.setdefault(seq, set()).update(
                        str(s["dataflow_edge"])
                        for s in steps[i : i + width]
                        if s.get("dataflow_edge")
                    )
        proposals: list[dict[str, Any]] = []
        kept: list[set[str]] = []
        for seq, count in counts.most_common(10):
            if count < threshold or any(set(seq) <= seen for seen in kept):
                continue
            kept.append(set(seq))
            steps = example[seq]
            structured: list[dict[str, Any]] = []
            for idx, step in enumerate(steps):
                if step.get("kind") != "auth_delegate_suggested":
                    structured.append({"kind": "structural_step", "token": seq[idx]})
                    continue
                after = steps[idx + 1] if idx + 1 < len(steps) else {}
                built = build_auth_delegate_step(
                    client_id=cid,
                    origin_or_host=str(step.get("origin") or step.get("app") or ""),
                    provider=str(step.get("auth_provider") or "sso"),
                    expected_post_auth_screen_id=str(after.get("screen_id") or ""),
                )
                if built.get("ok"):
                    structured.append(built["step"])
            places = list(dict.fromkeys(str(s.get("origin") or s.get("app") or "") for s in steps))
            proposals.append(
                {
                    "client_id": cid,
                    "title": f"[{cid}] " + " -> ".join(seq),
                    # Words a person can read, for the recording's name.
                    "suggested_title": f"Repeated workflow in {' and '.join(places[:3])}",
                    "steps": list(seq),
                    "structured_steps": structured,
                    "includes_auth_delegate": any(s["kind"] == "auth_delegate" for s in structured),
                    "occurrences": count,
                    "dataflow_edges": sorted(edges[seq]),
                    "next_action": (
                        "This is a pattern, not a workflow yet. Record it once so "
                        "OpenAdapt can learn and check the steps."
                    ),
                }
            )
        return proposals

    # ------------------------------------------------------------- erasing

    def purge(self) -> dict[str, Any]:
        """Erase the log, the totals and the pending list, and make a new key.

        An event that was checked before the purge is dropped when it arrives
        after it.
        """
        with self._lock:
            self._generation += 1
            self._session_hmac_key = secrets.token_bytes(32)
            self._ephemeral_entities.clear()
            self._sticky_secret_fields.clear()
            self._last_row = None
            self._log_path.unlink(missing_ok=True)
            self._counts_path.unlink(missing_ok=True)
            self._candidates.purge()
        return {"ok": True, "purged": True}

    purge_log = purge


_SERVICES: dict[Path, SemanticDiscoveryService] = {}
_SERVICES_LOCK = threading.Lock()


def shared_discovery_service(
    data_dir: Path, *, clock: Callable[[], float] | None = None
) -> SemanticDiscoveryService:
    """The one service for a data folder. Every part of Desktop must use it."""
    key = Path(data_dir).expanduser().resolve()
    with _SERVICES_LOCK:
        service = _SERVICES.get(key)
        if service is None:
            service = SemanticDiscoveryService(key, clock=clock or time.time)
            _SERVICES[key] = service
        return service


def semantic_discovery_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """The window's commands for discovery and sign-in handoffs."""

    def _svc() -> SemanticDiscoveryService:
        return dispatcher.discovery

    def _with_background(result: dict[str, Any]) -> dict[str, Any]:
        """Add whether observation runs now, and what it waits for."""
        shadow = dispatcher._shadow
        if shadow is not None and result.get("ok"):
            result["background"] = shadow.discovery_state()
        return result

    def get_discovery_policy(**params: Any) -> dict[str, Any]:
        return _with_background(_svc().get_policy())

    def set_discovery_policy(**params: Any) -> dict[str, Any]:
        result = _svc().set_policy(
            tier=params.get("tier"),
            allowlist_apps=params.get("allowlist_apps"),
            allowlist_vdi_windows=params.get("allowlist_vdi_windows"),
            allowed_origins=params.get("allowed_origins"),
            vault_auth_provider=params.get("vault_auth_provider"),
            sensitivity_classes=params.get("sensitivity_classes"),
            min_repeats=params.get("min_repeats"),
            active_workspace_id=params.get("active_workspace_id"),
        )
        if result["ok"] and dispatcher._shadow is not None:
            dispatcher._shadow.reconcile_background()
        return _with_background(result)

    def probe_vdi_capture_cmd(**params: Any) -> dict[str, Any]:
        samples = params.get("frame_luma_samples")
        if isinstance(samples, list):
            return probe_vdi_capture([int(x) for x in samples])

        def text(name: str) -> str | None:
            value = params.get(name)
            return value.strip() or None if isinstance(value, str) else None

        return probe_vdi_capture(
            owner=text("owner"),
            title=text("title"),
            preset=text("preset"),
            approved_windows=_svc().effective_policy()["allowlist_vdi_windows"],
        )

    def list_discovery_events(**params: Any) -> dict[str, Any]:
        return _svc().list_events(
            limit=int(params.get("limit") or 100),
            client_id=params.get("client_id"),
        )

    def mine_discovery_workflows(**params: Any) -> dict[str, Any]:
        return _svc().mine_repeated_workflows(
            min_repeats=params.get("min_repeats"),
            client_id=params.get("client_id"),
        )

    def purge_discovery_log(**params: Any) -> dict[str, Any]:
        # One purge for both, so neither keeps what the other erased.
        if dispatcher._shadow is not None:
            return dispatcher._shadow.purge()
        return {**_svc().purge(), "shadow_purged": False}

    def list_scope_candidates(**params: Any) -> dict[str, Any]:
        return _svc().list_scope_candidates()

    def approve_scope_candidate(**params: Any) -> dict[str, Any]:
        return _svc().approve_scope_candidate(str(params.get("key") or ""))

    def deny_scope_candidate(**params: Any) -> dict[str, Any]:
        return _svc().deny_scope_candidate(str(params.get("key") or ""))

    def revoke_scope_approval(**params: Any) -> dict[str, Any]:
        return _with_background(
            _svc().revoke_scope_approval(
                str(params.get("workspace_id") or ""),
                str(params.get("kind") or ""),
                str(params.get("value") or ""),
            )
        )

    def _provider_refused(provider: str) -> dict[str, Any] | None:
        org = _svc().org_policy()
        if provider == "human_handoff":
            return None  # a person signing in is always possible
        if org.denies_all or (
            org.auth_providers is not None and provider not in org.auth_providers
        ):
            return {
                "ok": False,
                "resumed": False,
                "reason": "provider_not_allowed_by_org",
                "error": "Your organization's policy doesn't allow this sign-in provider.",
            }
        return None

    def build_auth_delegate(**params: Any) -> dict[str, Any]:
        provider = str(params.get("provider") or _svc().effective_policy()["vault_auth_provider"])
        return _provider_refused(provider) or build_auth_delegate_step(
            client_id=str(params.get("client_id") or "default"),
            origin_or_host=str(params.get("origin_or_host") or ""),
            provider=provider,
            method=str(params.get("method") or "auto"),
            vault_item_ref=str(params.get("vault_item_ref") or ""),
            expected_account=str(params.get("expected_account") or ""),
            expected_post_auth_screen_id=str(params.get("expected_post_auth_screen_id") or ""),
            account_hint=str(params.get("account_hint") or ""),
        )

    def probe_auth_provider(**params: Any) -> dict[str, Any]:
        from openadapt_desktop.auth_delegate import probe_vault_provider

        provider = params.get("provider") or _svc().effective_policy()["vault_auth_provider"]
        return probe_vault_provider(str(provider))

    def run_auth_delegate(**params: Any) -> dict[str, Any]:
        from openadapt_desktop.auth_delegate import (
            AuthDelegateRunner,
            AuthRunContext,
            open_sign_in_card,
        )

        step = params.get("step")
        if not isinstance(step, Mapping):
            return {"ok": False, "resumed": False, "reason": "step must be a JSON object"}
        refused = _provider_refused(str(step.get("provider") or "sso").strip().lower())
        if refused is not None:
            return refused
        # The caller says where it is. The step can't vouch for itself.
        ctx = AuthRunContext(
            active_client_id=str(params.get("active_client_id") or ""),
            active_origin_or_host=str(params.get("active_origin_or_host") or ""),
            already_signed_in=params.get("already_signed_in") is True,
            mfa_challenge_present=params.get("mfa_challenge_present") is True,
            post_login_screen_id=str(params.get("post_login_screen_id") or ""),
            observed_account=str(params.get("observed_account") or ""),
        )
        return AuthDelegateRunner(open_card_fn=open_sign_in_card).execute(step, ctx)

    return {
        "get_discovery_policy": get_discovery_policy,
        "set_discovery_policy": set_discovery_policy,
        "probe_vdi_capture": probe_vdi_capture_cmd,
        "list_discovery_events": list_discovery_events,
        "mine_discovery_workflows": mine_discovery_workflows,
        "purge_discovery_log": purge_discovery_log,
        "list_scope_candidates": list_scope_candidates,
        "approve_scope_candidate": approve_scope_candidate,
        "deny_scope_candidate": deny_scope_candidate,
        "revoke_scope_approval": revoke_scope_approval,
        "build_auth_delegate": build_auth_delegate,
        "probe_auth_provider": probe_auth_provider,
        "run_auth_delegate": run_auth_delegate,
    }
