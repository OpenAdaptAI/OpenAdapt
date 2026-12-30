"""Context-scoped, closed-schema structural & outside-VDI discovery engine (v2).

Architecture guarantees:
- Off by default (``L0_off``). Enforces hierarchical context boundaries via
  ``context_scope.py``: exact app matching, browser work-profile + origin
  allowlisting, and enforced ``allowlist_vdi_windows`` with per-client
  ``client_id`` isolation. Software NEVER widens scope on its own.
- Universal Sensitivity Firewall via ``sensitivity_gate.py``: drops passwords,
  MFA/TOTP challenges, payment cards, API/SSH/JWT keys, private messaging,
  banking/HR/medical portals, and incognito/secure-desktop surfaces. Emits
  typed Vault-Delegated Auth steps instead of storing credentials.
- Zero raw text on disk: NEVER persists window titles, CLI commands, raw field
  values, screenshots, or keystroke logs. The closed-schema writer physically
  rejects any field outside the allowlisted schema and any string outside
  approved enums, opaque keyed structural IDs, client slugs, or dataflow edges.
- General-purpose workflow mining: mines variable-length (2 to 6 step) motifs
  on structural ``(client_id, app_or_origin, screen_id, action, ctrl_id)``
  tokens so it works on any desktop or web app without hardcoded label lists.
- Honest live VDI capture probe: samples real pixels when available and never
  fabricates synthetic ``capturable: True`` results.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.context_scope import (
    ScopeCandidateStore,
    evaluate_context_scope,
    load_org_scope_policy,
    normalize_app_id,
    normalize_origin,
    sanitize_client_id,
)
from openadapt_desktop.private_fs import ensure_private_dir, make_private_file
from openadapt_desktop.sensitivity_gate import (
    SENSITIVITY_CLASSES,
    VAULT_AUTH_PROVIDERS,
    build_auth_delegate_step,
    evaluate_sensitivity,
    is_secret_like_value,
)
from openadapt_desktop.vertical_packs import sensitivity_overrides_for_workspace
from openadapt_desktop.virality_ugc import scan_for_pii

DISCOVERY_TIERS = ("L0_off", "L1_structural", "L2_local_semantic")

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
_ALLOWED_KINDS = frozenset(
    {
        "out_of_scope",
        "private_surface_skipped",
        "structural_activity",
        "native_semantic_step",
        "vdi_semantic_step",
        "auth_delegate_suggested",
    }
)
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
_SAFE_DATAFLOW_RE = re.compile(r"^[a-z0-9_.:-]{2,64} <- [a-z0-9_.:-]{2,64}$")

# Optional canonical UI verbs for generic structural roles (never required to mine).
APPROVED_ACTION_KINDS = frozenset(
    {
        "click",
        "type_commit",
        "submit",
        "select",
        "navigate",
        "copy",
        "paste",
        "shortcut",
        "window_focus",
        "vdi_transition",
        "auth_handoff",
    }
)

_CONTROL_ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{1,24}$")

_LEGACY_FORBIDDEN_KEYS = frozenset({"title_template", "command_template", "raw_title"})


def _normalize_action_kind(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    if s in APPROVED_ACTION_KINDS:
        return s
    return "click" if not s else "submit" if "save" in s or "submit" in s else "click"


def _normalize_control_role(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    if s and _CONTROL_ROLE_RE.match(s):
        return s
    return "control"


def probe_vdi_capture(frame_luma_samples: Sequence[int] | None = None) -> dict[str, Any]:
    """Check whether host-side VDI capture returns real pixels or blank protected frames.

    Never fabricates fake ``capturable: True`` samples. When ``frame_luma_samples``
    is None, attempts a real local screen sample via Pillow/mss and reports
    honestly if capture is unavailable or returns uniform black frames.
    """
    samples: list[int] = []
    sample_source = "caller"
    if frame_luma_samples is not None:
        samples = [int(x) for x in frame_luma_samples]
    else:
        sample_source = "live_screen"
        try:
            from PIL import ImageGrab  # type: ignore[import-not-found]

            img = ImageGrab.grab(bbox=(0, 0, 128, 128)).convert("L")
            pixels = list(img.getdata())
            if pixels:
                step = max(1, len(pixels) // 64)
                samples = [int(p) for p in pixels[::step][:64]]
        except Exception:
            samples = []

    if not samples:
        return {
            "ok": True,
            "capturable": False,
            "sample_source": sample_source,
            "reason": "capture_unavailable_or_no_frame_samples",
            "advice": (
                "No live screen pixels could be sampled. Verify screen recording "
                "permissions and that the target VDI window is visible on the host desktop."
            ),
        }
    min_v = min(samples)
    max_v = max(samples)
    if max_v <= 2 and min_v == max_v:
        return {
            "ok": True,
            "capturable": False,
            "sample_source": sample_source,
            "reason": "screen_capture_protection_detected",
            "advice": (
                "The remote desktop returned a blank black frame, which indicates "
                "AVD/Windows 365 Screen Capture Protection or Citrix App Protection. "
                "OpenAdapt respects this policy and will not bypass it."
            ),
        }
    return {
        "ok": True,
        "capturable": True,
        "sample_source": sample_source,
        "reason": "ok",
        "advice": "Host-side VDI capture returned non-blank pixels for outside-VDI discovery.",
    }


@dataclass(frozen=True)
class DiscoveryPolicy:
    tier: str = "L0_off"
    allowlist_apps: tuple[str, ...] = ("WindowsApp", "msrdc", "mstsc", "Citrix", "ConnectWise")
    allowlist_vdi_windows: tuple[str, ...] = ("WindowsApp", "msrdc", "mstsc", "Citrix")
    allowed_origins: tuple[str, ...] = ()
    vault_auth_provider: str = "sso"
    sensitivity_classes: tuple[str, ...] = SENSITIVITY_CLASSES
    min_repeats: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "allowlist_apps": list(self.allowlist_apps),
            "allowlist_vdi_windows": list(self.allowlist_vdi_windows),
            "allowed_origins": list(self.allowed_origins),
            "vault_auth_provider": self.vault_auth_provider,
            "sensitivity_classes": list(self.sensitivity_classes),
            "min_repeats": self.min_repeats,
        }


class SemanticDiscoveryService:
    """Context-scoped, closed-schema structural & outside-VDI discovery service."""

    def __init__(self, data_dir: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._data_dir = Path(data_dir)
        self._policy_path = self._data_dir / "discovery_policy.json"
        self._log_dir = self._data_dir / "discovery"
        self._log_path = self._log_dir / "events.jsonl"
        self._candidates = ScopeCandidateStore(self._data_dir)
        self._clock = clock
        # Ephemeral RAM-only state (never written to disk; rotated on purge).
        self._session_hmac_key: bytes = secrets.token_bytes(32)
        self._ephemeral_entities: dict[str, tuple[str, str, float]] = {}
        self._sticky_secret_fields: set[str] = set()
        self._chrome_observations: dict[str, set[str]] = {}
        self._recent_auth_delegate: dict[tuple[str, str], float] = {}
        self._migrate_legacy_log_if_needed()

    def _migrate_legacy_log_if_needed(self) -> None:
        """Purge any legacy pre-0.42.0 events.jsonl containing raw title/command fields."""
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

    def get_policy(self) -> dict[str, Any]:
        defaults = DiscoveryPolicy().to_dict()
        if not self._policy_path.exists():
            return {"ok": True, **defaults}
        try:
            loaded = json.loads(self._policy_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                out = dict(defaults)
                for k in defaults:
                    if k in loaded:
                        out[k] = loaded[k]
                return {"ok": True, **out}
        except (OSError, ValueError):
            pass
        return {"ok": True, **defaults}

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
    ) -> dict[str, Any]:
        cur = self.get_policy()
        cur.pop("ok", None)
        if tier is not None:
            if tier not in DISCOVERY_TIERS:
                return {"ok": False, "error": f"tier must be one of: {', '.join(DISCOVERY_TIERS)}"}
            cur["tier"] = tier
        if allowlist_apps is not None:
            cur["allowlist_apps"] = [
                normalize_app_id(a) for a in allowlist_apps if normalize_app_id(a)
            ][:50]
        if allowlist_vdi_windows is not None:
            cur["allowlist_vdi_windows"] = [
                normalize_app_id(a) for a in allowlist_vdi_windows if normalize_app_id(a)
            ][:20]
        if allowed_origins is not None:
            cur["allowed_origins"] = [
                normalize_origin(o) for o in allowed_origins if normalize_origin(o)
            ][:64]
        if vault_auth_provider is not None:
            prov = str(vault_auth_provider).strip().lower()
            if prov not in VAULT_AUTH_PROVIDERS:
                opts = ", ".join(VAULT_AUTH_PROVIDERS)
                return {"ok": False, "error": f"vault_auth_provider must be one of: {opts}"}
            cur["vault_auth_provider"] = prov
        if sensitivity_classes is not None:
            cleaned = [c for c in sensitivity_classes if c in SENSITIVITY_CLASSES]
            # Secrets protection always remains enforced.
            if "secrets" not in cleaned:
                cleaned.insert(0, "secrets")
            cur["sensitivity_classes"] = cleaned
        if min_repeats is not None:
            cur["min_repeats"] = max(2, min(int(min_repeats), 50))
        self._write_private(self._policy_path, json.dumps(cur, indent=2) + "\n")
        return {"ok": True, **cur}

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
        """Strict closed-schema writer: physically blocks raw user text or PII."""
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

    def observe_event(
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
        client_id: str = "default",
        is_password_field: bool = False,
        is_secure_desktop: bool = False,
        is_incognito: bool = False,
        is_vdi_window: bool = False,
        vdi_header_text: str = "",
        vdi_roi_text: str = "",
        vdi_layout_hash: str = "",
        typing_produced_readable_text: bool = True,
    ) -> dict[str, Any]:
        """Evaluate sensitivity + context scope in RAM and write strict closed-schema JSON."""
        policy = self.get_policy()
        tier = str(policy.get("tier") or "L0_off")
        ts = round(self._clock(), 3)
        client_slug = sanitize_client_id(client_id)

        if tier == "L0_off":
            return {"ok": True, "skipped": True, "reason": "discovery_off"}

        # 1. Sticky secret-field veto + Universal Sensitivity Firewall (checked FIRST).
        if control_id and is_password_field:
            self._sticky_secret_fields.add(control_id)
        effective_pw = is_password_field or bool(
            control_id and control_id in self._sticky_secret_fields
        )
        # Which approved context this is, if any (never auto-widens scope).
        scope = evaluate_context_scope(
            app_owner=app_owner,
            policy=policy,
            is_vdi_window=is_vdi_window,
            browser_origin=browser_origin,
            browser_profile=browser_profile,
            client_id=client_slug,
            org_policy=load_org_scope_policy(self._data_dir),
        )
        # A workspace's pack may treat a private site as work, but only a site
        # a person already approved. Approval alone, or the pack alone, isn't
        # enough.
        overrides = (
            sensitivity_overrides_for_workspace(self._data_dir, client_slug)
            if scope.allowed and scope.scope_kind == "browser_origin"
            else ()
        )
        sens = evaluate_sensitivity(
            app_owner=app_owner,
            browser_origin=browser_origin,
            window_title=window_title,
            control_label=control_label,
            autocomplete=autocomplete,
            field_value=field_value or command_text,
            vdi_header_text=vdi_header_text,
            vdi_roi_text=vdi_roi_text,
            is_password_field=effective_pw,
            is_secure_desktop=is_secure_desktop,
            is_incognito=is_incognito,
            typing_produced_readable_text=typing_produced_readable_text,
            enabled_classes=policy.get("sensitivity_classes", SENSITIVITY_CLASSES),
            private_domain_overrides=overrides,
        )
        if sens.blocked:
            if sens.suggest_auth_delegate:
                if scope.allowed:
                    target = scope.normalized_origin or scope.normalized_app
                    dedup_key = (client_slug, target)
                    last_ts = self._recent_auth_delegate.get(dedup_key)
                    if last_ts is not None and (ts - last_ts) <= 30.0:
                        return {
                            "ok": True,
                            "deduplicated": True,
                            "event": {
                                "ts": ts,
                                "kind": "auth_delegate_suggested",
                                "client_id": client_slug,
                                "app": scope.normalized_app[:40],
                                "auth_provider": str(policy.get("vault_auth_provider") or "sso"),
                            },
                        }
                    self._recent_auth_delegate[dedup_key] = ts
                    evt: dict[str, Any] = {
                        "ts": ts,
                        "kind": "auth_delegate_suggested",
                        "client_id": client_slug,
                        "app": scope.normalized_app[:40],
                        "sensitivity_class": sens.sensitivity_class,
                        "reason": sens.reason,
                        "auth_provider": str(policy.get("vault_auth_provider") or "sso"),
                    }
                    if scope.normalized_origin:
                        evt["origin"] = scope.normalized_origin[:60]
                    return self._validate_and_write_event(evt)
            return self._validate_and_write_event(
                {
                    "ts": ts,
                    "kind": "private_surface_skipped",
                    "client_id": client_slug,
                    "sensitivity_class": sens.sensitivity_class,
                    "reason": sens.reason,
                }
            )

        # 2. Hierarchical Context-Scope Boundary check.
        if not scope.allowed:
            if scope.reason == "browser_origin_not_allowlisted" and scope.normalized_origin:
                self._candidates.record_candidate(
                    kind="origin", value=scope.normalized_origin, client_id=client_slug
                )
            elif scope.reason == "app_not_allowlisted" and scope.normalized_app:
                self._candidates.record_candidate(
                    kind="app", value=scope.normalized_app, client_id=client_slug
                )
            elif scope.reason == "vdi_window_not_allowlisted" and scope.normalized_app:
                self._candidates.record_candidate(
                    kind="vdi", value=scope.normalized_app, client_id=client_slug
                )
            return self._validate_and_write_event(
                {
                    "ts": ts,
                    "kind": "out_of_scope",
                    "client_id": client_slug,
                    "reason": scope.reason,
                }
            )

        act = _normalize_action_kind(action_kind)
        role = _normalize_control_role(control_role)

        # 3. Level 1 (Structural counts only — zero titles, zero text).
        if tier == "L1_structural":
            l1_evt: dict[str, Any] = {
                "ts": ts,
                "kind": "structural_activity",
                "client_id": client_slug,
                "app": scope.normalized_app[:40],
                "scope_kind": scope.scope_kind,
                "action": act,
            }
            if scope.normalized_origin:
                l1_evt["origin"] = scope.normalized_origin[:60]
            return self._validate_and_write_event(l1_evt)

        # 4. Level 2 (RAM-only structural abstraction -> opaque IDs + dataflow edges only).
        ns = "vdi" if is_vdi_window else "app"
        screen_hint = (
            vdi_header_text if is_vdi_window else (scope.normalized_origin or window_title)
        )
        screen_id = self._structural_screen_id(
            namespace=ns, raw_hint=screen_hint, layout_hash=vdi_layout_hash
        )
        ctrl_id = self._structural_ctrl_id(
            role=role,
            control_id=control_id,
            label_hint=vdi_roi_text or control_label,
        )

        # RAM-only entity dataflow linking (strictly scoped to the same client_id).
        dataflow_edge: str | None = None
        if field_value:
            val_s = field_value.strip()
            if _EMAIL_RE.fullmatch(val_s) or not is_secret_like_value(val_s):
                dataflow_edge = self._link_dataflow_in_ram(
                    client_id=client_slug,
                    source_tag=f"{screen_id}.{ctrl_id}",
                    raw_value=val_s,
                )

        l2_evt: dict[str, Any] = {
            "ts": ts,
            "kind": "vdi_semantic_step" if is_vdi_window else "native_semantic_step",
            "client_id": client_slug,
            "app": scope.normalized_app[:40],
            "scope_kind": scope.scope_kind,
            "screen_id": screen_id,
            "action": act,
            "control_role": role,
            "ctrl_id": ctrl_id,
        }
        if scope.normalized_origin:
            l2_evt["origin"] = scope.normalized_origin[:60]
        if dataflow_edge:
            l2_evt["dataflow_edge"] = dataflow_edge
        return self._validate_and_write_event(l2_evt)

    def list_scope_candidates(self) -> dict[str, Any]:
        return {"ok": True, "candidates": self._candidates.list_candidates()}

    def approve_scope_candidate(self, key: str) -> dict[str, Any]:
        item = self._candidates.remove_candidate(key, deny=False)
        if item is None:
            return {"ok": False, "error": f"scope candidate not found: {key}"}
        cur = self.get_policy()
        kind = item.get("kind")
        val = str(item.get("value") or "")
        if kind == "origin":
            origins = list(cur.get("allowed_origins", []))
            if val not in origins:
                origins.append(val)
            updated = self.set_policy(allowed_origins=origins)
        elif kind == "vdi":
            vdis = list(cur.get("allowlist_vdi_windows", []))
            if val not in vdis:
                vdis.append(val)
            updated = self.set_policy(allowlist_vdi_windows=vdis)
        else:
            apps = list(cur.get("allowlist_apps", []))
            if val not in apps:
                apps.append(val)
            updated = self.set_policy(allowlist_apps=apps)
        return {"ok": True, "approved": item, "policy": updated}

    def deny_scope_candidate(self, key: str) -> dict[str, Any]:
        item = self._candidates.remove_candidate(key, deny=True)
        return {"ok": True, "denied": item or {"key": key}}

    def list_events(self, *, limit: int = 100, client_id: str | None = None) -> dict[str, Any]:
        self._migrate_legacy_log_if_needed()
        if not self._log_path.exists():
            return {"ok": True, "events": [], "total": 0}
        events: list[dict[str, Any]] = []
        filter_client = sanitize_client_id(client_id) if client_id else None
        for line in self._log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if filter_client and obj.get("client_id") != filter_client:
                    continue
                events.append(obj)
            except ValueError:
                continue
        cap = max(1, min(int(limit), 500))
        return {"ok": True, "events": events[-cap:], "total": len(events)}

    def mine_repeated_workflows(
        self, *, min_repeats: int | None = None, client_id: str | None = None
    ) -> dict[str, Any]:
        """Mine variable-length (2-6 step) structural motifs per client_id."""
        policy = self.get_policy()
        threshold = int(min_repeats if min_repeats is not None else policy.get("min_repeats", 3))
        events = self.list_events(limit=500, client_id=client_id)["events"]
        by_client: dict[str, list[dict[str, Any]]] = {}
        for e in events:
            if e.get("kind") in (
                "vdi_semantic_step",
                "native_semantic_step",
                "auth_delegate_suggested",
            ):
                cid = str(e.get("client_id") or "default")
                by_client.setdefault(cid, []).append(e)

        proposals: list[dict[str, Any]] = []
        for cid, steps in by_client.items():
            if len(steps) < 2:
                continue
            tokens: list[str] = []
            for s in steps:
                if s.get("kind") == "auth_delegate_suggested":
                    tgt = str(s.get("origin") or s.get("app") or "unknown")
                    prov = str(s.get("auth_provider") or "sso")
                    tokens.append(f"auth_delegate:{prov}:{tgt}")
                else:
                    tokens.append(
                        ":".join(
                            (
                                str(s.get("origin") or s.get("app") or ""),
                                str(s.get("screen_id") or ""),
                                str(s.get("action") or ""),
                                str(s.get("ctrl_id") or ""),
                            )
                        )
                    )
            motif_counts: Counter[tuple[str, ...]] = Counter()
            motif_edges: dict[tuple[str, ...], set[str]] = {}
            for width in (6, 5, 4, 3, 2):
                if len(tokens) < width:
                    continue
                for i in range(0, len(tokens) - width + 1):
                    seq = tuple(tokens[i : i + width])
                    if len(set(seq)) < 2:
                        continue
                    motif_counts[seq] += 1
                    edges = motif_edges.setdefault(seq, set())
                    for s in steps[i : i + width]:
                        if s.get("dataflow_edge"):
                            edges.add(str(s["dataflow_edge"]))

            seen_subseqs: set[tuple[str, ...]] = set()
            for seq, count in motif_counts.most_common(10):
                if count < threshold:
                    continue
                if any(set(seq).issubset(set(prev)) for prev in seen_subseqs):
                    continue
                seen_subseqs.add(seq)
                structured_steps: list[dict[str, Any]] = []
                includes_auth = False
                for idx, tok in enumerate(seq):
                    if tok.startswith("auth_delegate:"):
                        includes_auth = True
                        parts = tok.split(":", 2)
                        prov = parts[1] if len(parts) > 1 else "sso"
                        tgt = parts[2] if len(parts) > 2 else ""
                        next_screen = ""
                        if idx + 1 < len(seq) and not seq[idx + 1].startswith("auth_delegate:"):
                            nparts = seq[idx + 1].split(":")
                            if len(nparts) >= 2:
                                next_screen = nparts[1]
                        built = build_auth_delegate_step(
                            client_id=cid,
                            origin_or_host=tgt,
                            provider=prov,
                            expected_post_auth_screen_id=next_screen,
                        )
                        if built.get("ok"):
                            structured_steps.append(built["step"])
                    else:
                        structured_steps.append({"kind": "structural_step", "token": tok})
                proposals.append(
                    {
                        "client_id": cid,
                        "title": f"[{cid}] " + " -> ".join(seq),
                        "steps": list(seq),
                        "structured_steps": structured_steps,
                        "includes_auth_delegate": includes_auth,
                        "occurrences": count,
                        "dataflow_edges": sorted(motif_edges.get(seq, set())),
                        "next_action": (
                            "Run once more to confirm, name, and save as a verified workflow."
                        ),
                    }
                )
        return {"ok": True, "proposals": proposals}

    def purge_log(self) -> dict[str, Any]:
        """Erase the local discovery log and rotate the ephemeral RAM HMAC key."""
        self._session_hmac_key = secrets.token_bytes(32)
        self._ephemeral_entities.clear()
        self._sticky_secret_fields.clear()
        self._chrome_observations.clear()
        if self._log_path.exists():
            self._log_path.unlink()
        return {"ok": True, "purged": True}


def semantic_discovery_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for v2 context-scoped discovery and vault-delegated auth."""

    def _svc() -> SemanticDiscoveryService:
        svc = getattr(dispatcher, "_semantic_discovery_service", None)
        if svc is None:
            svc = SemanticDiscoveryService(dispatcher.config.data_dir)
            dispatcher._semantic_discovery_service = svc
        return svc

    def get_discovery_policy(**params: Any) -> dict[str, Any]:
        return _svc().get_policy()

    def set_discovery_policy(**params: Any) -> dict[str, Any]:
        return _svc().set_policy(
            tier=params.get("tier"),
            allowlist_apps=params.get("allowlist_apps"),
            allowlist_vdi_windows=params.get("allowlist_vdi_windows"),
            allowed_origins=params.get("allowed_origins"),
            vault_auth_provider=params.get("vault_auth_provider"),
            sensitivity_classes=params.get("sensitivity_classes"),
            min_repeats=params.get("min_repeats"),
        )

    def probe_vdi_capture_cmd(**params: Any) -> dict[str, Any]:
        samples = params.get("frame_luma_samples")
        if samples is not None and isinstance(samples, list):
            return probe_vdi_capture([int(x) for x in samples])
        return probe_vdi_capture(None)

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
        return _svc().purge_log()

    def list_scope_candidates(**params: Any) -> dict[str, Any]:
        return _svc().list_scope_candidates()

    def approve_scope_candidate(**params: Any) -> dict[str, Any]:
        return _svc().approve_scope_candidate(str(params.get("key") or ""))

    def deny_scope_candidate(**params: Any) -> dict[str, Any]:
        return _svc().deny_scope_candidate(str(params.get("key") or ""))

    def build_auth_delegate(**params: Any) -> dict[str, Any]:
        default_prov = _svc().get_policy().get("vault_auth_provider", "sso")
        return build_auth_delegate_step(
            client_id=str(params.get("client_id") or "default"),
            origin_or_host=str(params.get("origin_or_host") or ""),
            provider=str(params.get("provider") or default_prov),
            method=str(params.get("method") or "auto"),
            vault_item_ref=str(params.get("vault_item_ref") or ""),
            expected_account=str(params.get("expected_account") or ""),
            expected_post_auth_screen_id=str(params.get("expected_post_auth_screen_id") or ""),
            account_hint=str(params.get("account_hint") or ""),
        )

    def probe_auth_provider(**params: Any) -> dict[str, Any]:
        from openadapt_desktop.auth_delegate import probe_vault_provider

        default_prov = _svc().get_policy().get("vault_auth_provider", "sso")
        return probe_vault_provider(str(params.get("provider") or default_prov))

    def run_auth_delegate(**params: Any) -> dict[str, Any]:
        from openadapt_desktop.auth_delegate import AuthDelegateRunner, AuthRunContext

        step = params.get("step")
        if not isinstance(step, Mapping):
            return {"ok": False, "resumed": False, "reason": "step must be a JSON object"}
        ctx = AuthRunContext(
            active_client_id=str(params.get("active_client_id") or step.get("client_id") or ""),
            active_origin_or_host=str(
                params.get("active_origin_or_host") or step.get("target_origin_or_host") or ""
            ),
            already_signed_in=bool(params.get("already_signed_in", False)),
            mfa_challenge_present=bool(params.get("mfa_challenge_present", False)),
            post_login_screen_id=str(params.get("post_login_screen_id") or ""),
            observed_account=str(params.get("observed_account") or ""),
        )
        return AuthDelegateRunner().execute(step, ctx)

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
        "build_auth_delegate": build_auth_delegate,
        "probe_auth_provider": probe_auth_provider,
        "run_auth_delegate": run_auth_delegate,
    }
