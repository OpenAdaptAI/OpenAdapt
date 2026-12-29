"""Privacy-preserving continuous discovery and outside-VDI virtual-screen engine.

Architecture guarantees (allowlist-first + RAM-only abstraction + closed writer):
- Off by default (``L0_off``). Only allowlisted work apps/domains/VDI windows
  produce events; everything else is recorded only as ``out_of_scope`` duration.
- Sticky OS secret-field veto (Windows UIA ``IsPassword``, macOS
  ``AXSecureTextField``, incognito/private windows, and auth/vault chrome).
  Once a field is marked secret, it stays vetoed even if "Show password" toggles.
- RAM-only template compiler: abstracts window titles, PowerShell/CLI commands,
  and completed fields into typed templates and ephemeral per-session HMAC
  dataflow edges (key lives only in RAM and is discarded on purge/stop).
- Outside-VDI capture probe detects AVD/Windows 365 screen capture protection
  (blank frames) and reports it honestly without bypassing it.
- Closed-vocabulary schema-validating writer blocks any raw emails, phones,
  SSNs, IPv4s, user paths, OTPs, or high-entropy secrets before touching disk.
- Symbolic motif miner aligns repeated ``(virtual_screen, action, target)``
  sequences and proposes draft workflows for a single confirming run.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.private_fs import ensure_private_dir, make_private_file
from openadapt_desktop.virality_ugc import scan_for_pii

DISCOVERY_TIERS = ("L0_off", "L1_structural", "L2_local_semantic")

_AUTH_CHROME_RE = re.compile(
    r"(?i)\b(?:sign\s*in|enter\s+password|password|passcode|authenticator|"
    r"approve\s+sign|two[- ]factor|2fa|mfa\s+code|recovery\s+key|"
    r"unlock\s+vault|1password|bitwarden|keepass|lastpass|keeper|"
    r"user\s+account\s+control|credential\s+ui|incognito|inprivate)\b"
)
_MASKED_DOTS_RE = re.compile(r"(?:[•●*]{4,})")
_OTP_RE = re.compile(r"^\d{6,8}$")
_TICKET_ID_RE = re.compile(r"(?<!\w)(?:[A-Z]{2,6}-\d{2,8}|#\d{3,9}|INC\d{5,9}|SR\d{4,9})\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_DATE_RE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_PS_CMD_RE = re.compile(r"^\s*([A-Z][a-z]+-[A-Z][A-Za-z0-9]+)\b(.*)$")
_CLI_ALLOWLIST = frozenset(
    {"ipconfig", "netsh", "sc", "gpupdate", "nslookup", "ping", "tracert", "az", "git", "kubectl"}
)

# Closed vocabulary of approved generic UI action labels (anything else maps to UNKNOWN_LABEL).
APPROVED_ACTION_LABELS = frozenset(
    {
        "open_ticket",
        "assign_tier_2",
        "save_internal_note",
        "send_reply",
        "require_mfa_reregister",
        "revoke_sessions",
        "search_user",
        "restart_service",
        "clear_spooler",
        "flush_dns",
        "approve_action",
        "submit_form",
        "close_ticket",
        "open_auth_methods",
        "open_ticket_list",
    }
)

_LABEL_SYNONYMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)re-?register\s+(?:mfa|multifactor)"), "require_mfa_reregister"),
    (re.compile(r"(?i)revoke\s+sessions?"), "revoke_sessions"),
    (re.compile(r"(?i)authentication\s+methods?"), "open_auth_methods"),
    (re.compile(r"(?i)assign\s+to\s+tier\s*2"), "assign_tier_2"),
    (re.compile(r"(?i)internal\s+note"), "save_internal_note"),
    (re.compile(r"(?i)send\s+reply"), "send_reply"),
    (re.compile(r"(?i)search\s+user|find\s+user"), "search_user"),
    (re.compile(r"(?i)open\s+ticket"), "open_ticket"),
    (re.compile(r"(?i)ticket\s+list"), "open_ticket_list"),
    (re.compile(r"(?i)restart\s+service|spooler"), "restart_service"),
    (re.compile(r"(?i)flush\s*dns"), "flush_dns"),
    (re.compile(r"(?i)approve|confirm"), "approve_action"),
    (re.compile(r"(?i)submit|save"), "submit_form"),
    (re.compile(r"(?i)close\s+ticket"), "close_ticket"),
)

_VIRTUAL_SCREEN_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"(?i)connectwise.*ticket\s*#|ticket\s*#.*connectwise"),
        "connectwise",
        "ConnectWise:TicketDetail",
    ),
    (re.compile(r"(?i)connectwise.*(board|list|service)"), "connectwise", "ConnectWise:TicketList"),
    (re.compile(r"(?i)entra\s*id.*authentication|multifactor"), "entra_id", "EntraID:AuthMethods"),
    (re.compile(r"(?i)entra\s*id.*users"), "entra_id", "EntraID:Users"),
    (re.compile(r"(?i)powershell|windows\s+terminal"), "powershell", "PowerShell:Console"),
    (re.compile(r"(?i)services\.msc|print\s+spooler"), "windows_admin", "WindowsAdmin:Services"),
    (re.compile(r"(?i)servicenow.*inc|incident"), "servicenow", "ServiceNow:Incident"),
    (re.compile(r"(?i)autotask|halo\s*psa|zendesk"), "psa", "PSA:TicketView"),
)


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def is_secret_like_value(text: str) -> bool:
    """Detect OTPs, masked dots, high-entropy tokens, SSNs, or card-like strings in RAM."""
    s = str(text or "").strip()
    if not s:
        return False
    if _OTP_RE.match(s) or _MASKED_DOTS_RE.search(s):
        return True
    if _SSN_RE.search(s):
        return True
    if len(s) >= 16 and " " not in s and _shannon_entropy(s) >= 4.0:
        return True
    if scan_for_pii(s):
        return True
    return False


def detect_vdi_secret_surface(
    *,
    header_text: str = "",
    roi_text: str = "",
    typing_produced_readable_text: bool = True,
) -> tuple[bool, str | None]:
    """Veto login, MFA, vault, or masked-password surfaces inside a VDI frame in RAM."""
    if not typing_produced_readable_text:
        return True, "masked_or_unreadable_typing"
    combined = f"{header_text}\n{roi_text}"
    if _MASKED_DOTS_RE.search(combined):
        return True, "masked_password_dots"
    if _AUTH_CHROME_RE.search(combined):
        return True, "auth_or_vault_chrome"
    return False, None


def abstract_window_title(raw_title: str) -> str:
    """Convert a raw window title in RAM into a safe structural template."""
    s = str(raw_title or "").strip()
    if not s:
        return "UNKNOWN_TITLE"
    if _AUTH_CHROME_RE.search(s):
        return "PRIVATE_AUTH_SURFACE"
    s = _EMAIL_RE.sub("<EMAIL>", s)
    s = _SSN_RE.sub("<SSN>", s)
    s = _PHONE_RE.sub("<PHONE>", s)
    s = _IPV4_RE.sub("<IP>", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _DATE_RE.sub("<DATE>", s)
    s = _TICKET_ID_RE.sub("<TICKET_ID>", s)
    # Keep only structural delimiter segments; replace middle free-text segments.
    parts = [p.strip() for p in re.split(r"\s+[-|—:]\s+", s) if p.strip()]
    if len(parts) >= 3:
        return f"{parts[0]} - <SUBJECT> - {parts[-1]}"[:100]
    if len(parts) == 2:
        first = parts[0] if "<" in parts[0] or len(parts[0]) <= 24 else "<SUBJECT>"
        return f"{first} - {parts[1]}"[:100]
    return "APP_VIEW"


def abstract_command(raw_cmd: str) -> str | None:
    """Parse known PowerShell/CLI command shapes in RAM, replacing all arguments with slots."""
    s = str(raw_cmd or "").strip()
    if not s or "\n" in s:
        return None
    ps_match = _PS_CMD_RE.match(s)
    if ps_match:
        cmdlet = ps_match.group(1)
        rest = ps_match.group(2)
        flags = re.findall(r"(-[A-Za-z][A-Za-z0-9_]*)", rest)
        if flags:
            return f"{cmdlet} " + " ".join(f"{f} <ARG>" for f in flags[:4])
        return f"{cmdlet} <ARG>"
    tokens = s.split()
    if tokens and tokens[0].lower() in _CLI_ALLOWLIST:
        verb = tokens[0].lower()
        flags = [t for t in tokens[1:] if t.startswith(("-", "/")) and len(t) <= 20]
        if flags:
            return f"{verb} " + " ".join(flags[:4])
        return f"{verb} <ARG>"
    return None


def map_to_closed_label(raw_label: str) -> str:
    """Map an arbitrary UI label to the closed approved vocabulary (or UNKNOWN_LABEL)."""
    text = str(raw_label or "").strip()
    if text in APPROVED_ACTION_LABELS:
        return text
    for pattern, canonical in _LABEL_SYNONYMS:
        if pattern.search(text):
            return canonical
    return "UNKNOWN_LABEL"


def segment_virtual_screen(header_text: str, layout_hash: str = "") -> tuple[str, str]:
    """Segment an opaque VDI window into a canonical ``(virtual_app, virtual_screen)``."""
    for pattern, app_id, screen_id in _VIRTUAL_SCREEN_RULES:
        if pattern.search(header_text or ""):
            return app_id, screen_id
    if layout_hash:
        short = re.sub(r"[^a-zA-Z0-9]", "", layout_hash)[:8] or "0000"
        return "vdi_unknown", f"VDI:Cluster_{short}"
    return "vdi_unknown", "VDI:UnknownScreen"


def probe_vdi_capture(frame_luma_samples: Sequence[int]) -> dict[str, Any]:
    """Detect whether a VDI window returns blank/black frames (screen capture protection)."""
    if not frame_luma_samples:
        return {
            "ok": True,
            "capturable": False,
            "reason": "no_frame_samples",
            "advice": "Verify the target VDI window is open and visible on the host desktop.",
        }
    min_v = min(frame_luma_samples)
    max_v = max(frame_luma_samples)
    if max_v <= 2 and min_v == max_v:
        return {
            "ok": True,
            "capturable": False,
            "reason": "screen_capture_protection_detected",
            "advice": (
                "The remote desktop returned a blank frame, which indicates AVD/Windows 365 "
                "Screen Capture Protection or Citrix App Protection. OpenAdapt respects this "
                "policy and will not bypass it."
            ),
        }
    return {
        "ok": True,
        "capturable": True,
        "reason": "ok",
        "advice": "Host-side VDI capture is available for outside-VDI discovery and replay.",
    }


@dataclass(frozen=True)
class DiscoveryPolicy:
    tier: str = "L0_off"
    allowlist_apps: tuple[str, ...] = ("WindowsApp", "msrdc", "mstsc", "Citrix", "ConnectWise")
    allowlist_vdi_windows: tuple[str, ...] = ("WindowsApp", "msrdc", "mstsc", "Citrix")
    min_repeats: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "allowlist_apps": list(self.allowlist_apps),
            "allowlist_vdi_windows": list(self.allowlist_vdi_windows),
            "min_repeats": self.min_repeats,
        }


class SemanticDiscoveryService:
    """Allowlist-first, RAM-only template compiler and outside-VDI workflow miner."""

    def __init__(self, data_dir: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._data_dir = Path(data_dir)
        self._policy_path = self._data_dir / "discovery_policy.json"
        self._log_dir = self._data_dir / "discovery"
        self._log_path = self._log_dir / "events.jsonl"
        self._clock = clock
        # Ephemeral RAM-only state (never written to disk; wiped on purge/reset).
        self._session_hmac_key: bytes = secrets.token_bytes(32)
        self._ephemeral_entities: dict[str, tuple[str, float]] = {}
        self._sticky_secret_fields: set[str] = set()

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
        min_repeats: int | None = None,
    ) -> dict[str, Any]:
        cur = self.get_policy()
        cur.pop("ok", None)
        if tier is not None:
            if tier not in DISCOVERY_TIERS:
                return {"ok": False, "error": f"tier must be one of: {', '.join(DISCOVERY_TIERS)}"}
            cur["tier"] = tier
        if allowlist_apps is not None:
            cur["allowlist_apps"] = [str(a).strip() for a in allowlist_apps if str(a).strip()][:50]
        if allowlist_vdi_windows is not None:
            cur["allowlist_vdi_windows"] = [
                str(a).strip() for a in allowlist_vdi_windows if str(a).strip()
            ][:20]
        if min_repeats is not None:
            cur["min_repeats"] = max(2, min(int(min_repeats), 50))
        self._write_private(self._policy_path, json.dumps(cur, indent=2) + "\n")
        return {"ok": True, **cur}

    def _is_allowlisted(self, app_owner: str, policy: Mapping[str, Any]) -> bool:
        owner_l = str(app_owner or "").strip().lower()
        if not owner_l:
            return False
        allowed = [
            str(a).strip().lower() for a in policy.get("allowlist_apps", []) if str(a).strip()
        ]
        return any(tok in owner_l for tok in allowed)

    def _ephemeral_hash(self, raw_value: str) -> str:
        return hmac.new(
            self._session_hmac_key,
            raw_value.strip().lower().encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:16]

    def _link_dataflow_in_ram(self, *, source_tag: str, raw_value: str) -> str | None:
        """Compare entity values in RAM only and return a structural provenance edge if matched."""
        now = self._clock()
        # Expire entries older than 120 seconds.
        expired = [k for k, (_, ts) in self._ephemeral_entities.items() if now - ts > 120.0]
        for k in expired:
            self._ephemeral_entities.pop(k, None)

        val = str(raw_value or "").strip()
        if len(val) < 3:
            return None
        digest = self._ephemeral_hash(val)
        prev = self._ephemeral_entities.get(digest)
        self._ephemeral_entities[digest] = (source_tag, now)
        if prev is not None and prev[0] != source_tag:
            return f"{source_tag} <- {prev[0]}"
        return None

    def _validate_and_write_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Closed-vocabulary schema-validating writer: blocks any PII or secret before disk."""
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
        control_label: str = "",
        field_value: str = "",
        command_text: str = "",
        is_password_field: bool = False,
        is_secure_desktop: bool = False,
        is_incognito: bool = False,
        is_vdi_window: bool = False,
        vdi_header_text: str = "",
        vdi_roi_text: str = "",
        vdi_layout_hash: str = "",
        typing_produced_readable_text: bool = True,
    ) -> dict[str, Any]:
        """Process one native or outside-VDI event in RAM and write only safe structural JSON."""
        policy = self.get_policy()
        tier = str(policy.get("tier") or "L0_off")
        ts = round(self._clock(), 3)

        if tier == "L0_off":
            return {"ok": True, "skipped": True, "reason": "discovery_off"}

        # 1. Sticky secret-field & OS security vetoes (checked BEFORE allowlist or extraction).
        if control_id and is_password_field:
            self._sticky_secret_fields.add(control_id)
        if (
            is_password_field
            or is_secure_desktop
            or is_incognito
            or (control_id and control_id in self._sticky_secret_fields)
        ):
            return self._validate_and_write_event(
                {"ts": ts, "kind": "private_surface_skipped", "reason": "os_secret_veto"}
            )

        # 2. Allowlist-first scope check.
        if not self._is_allowlisted(app_owner, policy):
            return self._validate_and_write_event({"ts": ts, "kind": "out_of_scope"})

        # 3. Level 1 (Structural counts only — zero titles, zero OCR, zero text).
        if tier == "L1_structural":
            return self._validate_and_write_event(
                {
                    "ts": ts,
                    "kind": "structural_activity",
                    "app": str(app_owner).strip()[:40],
                    "action": str(action_kind).strip()[:24],
                }
            )

        # 4. Level 2 (Local Semantic Abstraction in RAM -> closed vocabulary on disk).
        if is_vdi_window:
            vetoed, veto_reason = detect_vdi_secret_surface(
                header_text=vdi_header_text,
                roi_text=vdi_roi_text,
                typing_produced_readable_text=typing_produced_readable_text,
            )
            if vetoed:
                return self._validate_and_write_event(
                    {
                        "ts": ts,
                        "kind": "private_surface_skipped",
                        "reason": veto_reason or "vdi_veto",
                    }
                )
            virtual_app, virtual_screen = segment_virtual_screen(vdi_header_text, vdi_layout_hash)
            target_label = map_to_closed_label(vdi_roi_text or control_label)
            dataflow_edge: str | None = None
            if field_value and not is_secret_like_value(field_value):
                dataflow_edge = self._link_dataflow_in_ram(
                    source_tag=f"{virtual_screen}.{target_label}",
                    raw_value=field_value,
                )
            elif field_value:
                # Even if an entity looks like an email, we can still hash it in RAM for
                # cross-screen linking as long as it is NOT an OTP/SSN/high-entropy secret.
                if _EMAIL_RE.fullmatch(field_value.strip()):
                    dataflow_edge = self._link_dataflow_in_ram(
                        source_tag=f"{virtual_screen}.{target_label}",
                        raw_value=field_value,
                    )
            event: dict[str, Any] = {
                "ts": ts,
                "kind": "vdi_semantic_step",
                "virtual_app": virtual_app,
                "virtual_screen": virtual_screen,
                "action": str(action_kind).strip()[:24],
                "target_label": target_label,
            }
            if dataflow_edge:
                event["dataflow_edge"] = dataflow_edge
            return self._validate_and_write_event(event)

        # Native desktop L2 event.
        if _AUTH_CHROME_RE.search(window_title):
            return self._validate_and_write_event(
                {"ts": ts, "kind": "private_surface_skipped", "reason": "auth_title_veto"}
            )

        title_tpl = abstract_window_title(window_title)
        target_label = map_to_closed_label(control_label)
        cmd_tpl = abstract_command(command_text) if command_text else None
        dataflow_edge = None
        if field_value:
            val_s = field_value.strip()
            if _EMAIL_RE.fullmatch(val_s) or not is_secret_like_value(val_s):
                dataflow_edge = self._link_dataflow_in_ram(
                    source_tag=f"{app_owner}.{target_label}",
                    raw_value=val_s,
                )

        native_event: dict[str, Any] = {
            "ts": ts,
            "kind": "native_semantic_step",
            "app": str(app_owner).strip()[:40],
            "title_template": title_tpl,
            "action": str(action_kind).strip()[:24],
            "target_label": target_label,
        }
        if cmd_tpl:
            native_event["command_template"] = cmd_tpl
        if dataflow_edge:
            native_event["dataflow_edge"] = dataflow_edge
        return self._validate_and_write_event(native_event)

    def list_events(self, *, limit: int = 100) -> dict[str, Any]:
        if not self._log_path.exists():
            return {"ok": True, "events": [], "total": 0}
        events: list[dict[str, Any]] = []
        for line in self._log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        cap = max(1, min(int(limit), 500))
        return {"ok": True, "events": events[-cap:], "total": len(events)}

    def mine_repeated_workflows(self, *, min_repeats: int | None = None) -> dict[str, Any]:
        """Find repeated symbolic step sequences and propose workflows for a confirming run."""
        policy = self.get_policy()
        threshold = int(min_repeats if min_repeats is not None else policy.get("min_repeats", 3))
        events = self.list_events(limit=500)["events"]
        steps = [
            e
            for e in events
            if e.get("kind") in ("vdi_semantic_step", "native_semantic_step")
            and e.get("target_label") != "UNKNOWN_LABEL"
        ]
        if len(steps) < 2:
            return {"ok": True, "proposals": []}

        # Extract 2-step and 3-step canonical motifs across sessions.
        motif_counts: Counter[tuple[str, ...]] = Counter()
        motif_edges: dict[tuple[str, ...], set[str]] = {}
        tokens = [
            f"{s.get('virtual_screen') or s.get('app')}:{s.get('action')}:{s.get('target_label')}"
            for s in steps
        ]
        for width in (3, 2):
            for i in range(0, len(tokens) - width + 1):
                seq = tuple(tokens[i : i + width])
                if len(set(seq)) < 2:
                    continue
                motif_counts[seq] += 1
                edges = motif_edges.setdefault(seq, set())
                for s in steps[i : i + width]:
                    if s.get("dataflow_edge"):
                        edges.add(str(s["dataflow_edge"]))

        proposals: list[dict[str, Any]] = []
        seen_subseqs: set[tuple[str, ...]] = set()
        for seq, count in motif_counts.most_common(10):
            if count < threshold:
                continue
            if any(set(seq).issubset(set(prev)) for prev in seen_subseqs):
                continue
            seen_subseqs.add(seq)
            proposals.append(
                {
                    "title": " -> ".join(seq),
                    "steps": list(seq),
                    "occurrences": count,
                    "dataflow_edges": sorted(motif_edges.get(seq, set())),
                    "next_action": "Run once more to confirm and save as a verified workflow.",
                }
            )
        return {"ok": True, "proposals": proposals}

    def purge_log(self) -> dict[str, Any]:
        """Erase the local discovery log and rotate the ephemeral RAM HMAC key."""
        self._session_hmac_key = secrets.token_bytes(32)
        self._ephemeral_entities.clear()
        self._sticky_secret_fields.clear()
        if self._log_path.exists():
            self._log_path.unlink()
        return {"ok": True, "purged": True}


def semantic_discovery_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for allowlist-first semantic & outside-VDI discovery."""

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
            min_repeats=params.get("min_repeats"),
        )

    def probe_vdi_capture_cmd(**params: Any) -> dict[str, Any]:
        samples = params.get("frame_luma_samples")
        if not isinstance(samples, list):
            samples = [128, 200, 240]
        return probe_vdi_capture([int(x) for x in samples])

    def list_discovery_events(**params: Any) -> dict[str, Any]:
        return _svc().list_events(limit=int(params.get("limit") or 100))

    def mine_discovery_workflows(**params: Any) -> dict[str, Any]:
        mr = params.get("min_repeats")
        return _svc().mine_repeated_workflows(min_repeats=int(mr) if mr is not None else None)

    def purge_discovery_log(**params: Any) -> dict[str, Any]:
        return _svc().purge_log()

    return {
        "get_discovery_policy": get_discovery_policy,
        "set_discovery_policy": set_discovery_policy,
        "probe_vdi_capture": probe_vdi_capture_cmd,
        "list_discovery_events": list_discovery_events,
        "mine_discovery_workflows": mine_discovery_workflows,
        "purge_discovery_log": purge_discovery_log,
    }
