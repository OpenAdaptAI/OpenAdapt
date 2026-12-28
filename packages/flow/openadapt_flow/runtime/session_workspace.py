"""Per-VDI / per-window session workspace isolation and local hash-chained audit log.

Operators who work across multiple virtual desktops (Windows 365 Cloud PCs,
Azure Virtual Desktop, Citrix Workspace, or multiple clinic/client RDP
sessions) must never mix recordings, compiled bundles, durable checkpoints,
write ledgers, or audit logs between target environments.

This module provides:

* :class:`SessionIdentity` — canonical, sanitized session identifier derived
  from the target preset, host window owner, and exact window title (or an
  explicit operator-chosen slug).
* :class:`SessionWorkspace` — creates and enforces mode-0700 partitioned
  subdirectories under ``<root>/sessions/<session_id>/`` for bundles,
  recordings, checkpoints, write ledgers, and local audit logs.
* :func:`verify_session_binding` — refuses any cross-session checkpoint,
  ledger, or bundle resume (:class:`SessionIsolationError`).
* Tamper-evident local JSONL audit log (:meth:`SessionWorkspace.append_audit_event`
  and :meth:`SessionWorkspace.verify_audit_chain`) using SHA-256 hash chaining
  with zero external network egress.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

_SAFE_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_MAX_SLUG_LEN = 64
_GENESIS_HASH = "0" * 64


class SessionIsolationError(RuntimeError):
    """Raised when an artifact or resume attempt crosses VDI session boundaries."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_slug(raw: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", raw.strip().lower()).strip("-._")
    if not cleaned:
        raise ValueError("session identifier cannot be empty after sanitization")
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"invalid session identifier: {raw!r}")
    return cleaned[:_MAX_SLUG_LEN]


def derive_session_id(
    *,
    preset: Optional[str] = None,
    window_owner: Optional[str] = None,
    window_title: Optional[str] = None,
    explicit_id: Optional[str] = None,
) -> str:
    """Derive a stable, filesystem-safe session ID for a target VDI window.

    When ``explicit_id`` is provided, it is sanitized and used directly.
    Otherwise, a readable prefix plus a 12-hex SHA-256 fingerprint of
    ``(preset, window_owner, window_title)`` guarantees that two distinct
    VDI windows never collide—even if their titles differ only by punctuation
    or case.
    """
    if explicit_id is not None:
        return _sanitize_slug(explicit_id)

    norm_preset = (preset or "host").strip().lower()
    norm_owner = (window_owner or "").strip().lower()
    norm_title = (window_title or "").strip()
    if not norm_owner and not norm_title:
        raise ValueError(
            "derive_session_id requires explicit_id or at least one of "
            "window_owner / window_title"
        )
    canonical = json.dumps(
        [norm_preset, norm_owner, norm_title],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    prefix_source = norm_title or norm_owner or norm_preset
    prefix = _sanitize_slug(prefix_source)[:32]
    return f"{prefix}-{digest}"


@dataclass(frozen=True)
class SessionIdentity:
    """Immutable identity of one isolated host-window / VDI session."""

    session_id: str
    preset: str = "generic"
    window_owner: Optional[str] = None
    window_title: Optional[str] = None

    @classmethod
    def from_target(
        cls,
        *,
        preset: Optional[str] = None,
        window_owner: Optional[str] = None,
        window_title: Optional[str] = None,
        explicit_id: Optional[str] = None,
    ) -> "SessionIdentity":
        sid = derive_session_id(
            preset=preset,
            window_owner=window_owner,
            window_title=window_title,
            explicit_id=explicit_id,
        )
        return cls(
            session_id=sid,
            preset=(preset or "generic").strip().lower(),
            window_owner=window_owner,
            window_title=window_title,
        )

    def to_metadata(self) -> dict[str, Any]:
        """Return non-secret session metadata suitable for checkpoint binding."""
        return {
            "session_id": self.session_id,
            "preset": self.preset,
            "window_owner": self.window_owner,
            # Store a hash of window_title rather than raw title in logs to
            # avoid leaking client/patient names if a title contains them.
            "window_title_sha256": (
                hashlib.sha256(self.window_title.encode("utf-8")).hexdigest()
                if self.window_title
                else None
            ),
        }


def verify_session_binding(
    expected_session_id: str,
    artifact_session_id: Optional[str],
    *,
    artifact_kind: str = "artifact",
) -> None:
    """Refuse cross-session access if an artifact's session ID does not match."""
    if not artifact_session_id:
        raise SessionIsolationError(
            f"{artifact_kind} is missing session_id; refusing cross-session use "
            f"for session {expected_session_id!r}"
        )
    if artifact_session_id != expected_session_id:
        raise SessionIsolationError(
            f"{artifact_kind} belongs to session {artifact_session_id!r}, "
            f"not active session {expected_session_id!r}; refusing cross-VDI access"
        )


def _mkdir_private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


class SessionWorkspace:
    """Filesystem-isolated storage partition for one VDI / host-window session.

    Directory layout under ``<root>/sessions/<session_id>/``:

    * ``session.json`` — immutable session binding metadata
    * ``bundles/`` — compiled workflow bundles scoped to this VDI
    * ``recordings/`` — local demonstrations scoped to this VDI
    * ``checkpoints/`` — durable pause/resume checkpoints
    * ``ledger/`` — uncertain-write ledger
    * ``audit/events.jsonl`` — append-only SHA-256 hash-chained audit trail
    """

    def __init__(self, root: Path | str, identity: SessionIdentity) -> None:
        self._root = Path(root).resolve()
        self._identity = identity
        sessions_dir = self._root / "sessions"
        self._dir = (sessions_dir / identity.session_id).resolve()
        # Path-traversal guard: resolved workspace must remain under sessions/.
        if sessions_dir.resolve() not in self._dir.parents:
            raise SessionIsolationError(
                f"session path {self._dir} escapes {sessions_dir}"
            )
        self._init_layout()

    def _init_layout(self) -> None:
        _mkdir_private(self._root / "sessions")
        _mkdir_private(self._dir)
        for sub in ("bundles", "recordings", "checkpoints", "ledger", "audit"):
            _mkdir_private(self._dir / sub)

        meta_path = self._dir / "session.json"
        if meta_path.exists():
            existing = json.loads(meta_path.read_text(encoding="utf-8"))
            verify_session_binding(
                self._identity.session_id,
                existing.get("session_id"),
                artifact_kind="session workspace manifest",
            )
        else:
            payload = {
                **self._identity.to_metadata(),
                "created_at": _utc_now_iso(),
            }
            meta_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    @property
    def identity(self) -> SessionIdentity:
        return self._identity

    @property
    def session_id(self) -> str:
        return self._identity.session_id

    @property
    def root_dir(self) -> Path:
        return self._dir

    @property
    def bundles_dir(self) -> Path:
        return self._dir / "bundles"

    @property
    def recordings_dir(self) -> Path:
        return self._dir / "recordings"

    @property
    def checkpoints_dir(self) -> Path:
        return self._dir / "checkpoints"

    @property
    def ledger_dir(self) -> Path:
        return self._dir / "ledger"

    @property
    def audit_log_path(self) -> Path:
        return self._dir / "audit" / "events.jsonl"

    def assert_path_inside(self, path: Path | str) -> Path:
        """Verify ``path`` resolves inside this session's isolated directory."""
        resolved = Path(path).resolve()
        if resolved != self._dir and self._dir not in resolved.parents:
            raise SessionIsolationError(
                f"path {resolved} is outside isolated session workspace "
                f"{self._dir} (session_id={self.session_id!r})"
            )
        return resolved

    def _last_audit_hash(self) -> str:
        log = self.audit_log_path
        if not log.exists():
            return _GENESIS_HASH
        last_line = ""
        with log.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    last_line = stripped
        if not last_line:
            return _GENESIS_HASH
        record = json.loads(last_line)
        return str(record["entry_hash"])

    def append_audit_event(
        self,
        event_type: str,
        details: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Append one SHA-256 hash-chained event to the session's local audit log."""
        prev_hash = self._last_audit_hash()
        body: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "session_id": self.session_id,
            "event_type": str(event_type),
            "details": dict(details or {}),
            "prev_hash": prev_hash,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        entry_hash = hashlib.sha256(canonical).hexdigest()
        record = {**body, "entry_hash": entry_hash}
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    def verify_audit_chain(self) -> tuple[bool, int, Optional[str]]:
        """Verify the SHA-256 hash chain of the local audit log.

        Returns ``(valid, entry_count, error_message)``.
        """
        log = self.audit_log_path
        if not log.exists():
            return True, 0, None
        expected_prev = _GENESIS_HASH
        count = 0
        with log.open("r", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, start=1):
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    return False, count, f"line {line_no}: malformed JSON ({exc})"
                if record.get("session_id") != self.session_id:
                    return (
                        False,
                        count,
                        f"line {line_no}: session_id mismatch "
                        f"({record.get('session_id')!r} != {self.session_id!r})",
                    )
                if record.get("prev_hash") != expected_prev:
                    return (
                        False,
                        count,
                        f"line {line_no}: broken prev_hash link",
                    )
                recorded_hash = record.get("entry_hash")
                body = {k: v for k, v in record.items() if k != "entry_hash"}
                canonical = json.dumps(
                    body, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                computed = hashlib.sha256(canonical).hexdigest()
                if recorded_hash != computed:
                    return (
                        False,
                        count,
                        f"line {line_no}: entry_hash mismatch (tampered entry)",
                    )
                expected_prev = computed
                count += 1
        return True, count, None

    @classmethod
    def list_sessions(cls, root: Path | str) -> list[dict[str, Any]]:
        """List all isolated session manifests under ``root``."""
        sessions_dir = Path(root).resolve() / "sessions"
        if not sessions_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for child in sorted(sessions_dir.iterdir()):
            manifest = child / "session.json"
            if child.is_dir() and manifest.is_file():
                try:
                    out.append(json.loads(manifest.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    continue
        return out
