"""Signed WorkflowPack (v1) distribution and verification envelope over Flow IR.

Provides domain-agnostic, strictly validated signed envelopes that bind
OpenAdapt Flow IR workflow bundles (`packages/flow`) to workstation policy,
surface scope, mutation boundaries, and independent readback contracts:
- Immutable Pydantic v2 schemas (`frozen=True, extra="forbid"`).
- `FlowOperationContract` binds each operation to an exact Flow IR bundle via
  `flow_bundle_sha256`, `flow_ir_version`, `entry_workflow_id`, allowed target
  surfaces/origins/paths/apps, precondition selectors, `first_mutation_step_id`,
  allowlisted `safe_action_labels`, and a mandatory `ReadbackContract` for
  mutations (`fresh_get_separate_context` or `independent_api`; never page reload).
- Domain-separated canonical JSON Ed25519 signing and verification using
  `WORKFLOW_PACK_DOMAIN = b"openadapt.workflow-pack.v1|"` with strict canonical
  base64 validation, expiry checks, and anti-downgrade serial enforcement.
- `PackWatermarkStore`: durable SQLite monotonic watermark store so
  `min_pack_serial` and `min_profile_revision` survive restarts.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openadapt.workstation_profile import (
    canonical_json_bytes,
    decode_ed25519_public_key,
    parse_iso8601_utc,
)

WORKFLOW_PACK_SCHEMA = "openadapt.workflow-pack/v1"
WORKFLOW_PACK_DOMAIN = b"openadapt.workflow-pack.v1|"

MAX_WORKFLOW_OPERATIONS = 64
DEFAULT_MAX_READ_CHARS = 32768
MAX_READ_CHARS_LIMIT = 262144

_IDENTIFIER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_STEP_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_PARAM_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

ActionKind = Literal["read_only", "mutation"]
TargetSurface = Literal[
    "web", "windows_uia", "macos_ax", "remote_display", "citrix", "rdp", "api"
]
ReadbackMode = Literal["fresh_get_separate_context", "independent_api", "none"]
WatermarkKind = Literal["pack", "profile"]


class WorkflowPackVerificationError(ValueError):
    """Raised when a signed workflow pack fails cryptographic or policy verification."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def _check_no_control_chars(value: str, *, field_name: str) -> str:
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(
            f"{field_name} must not contain control characters or null bytes"
        )
    return value


def _check_non_blank(value: str, *, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return _check_no_control_chars(value, field_name=field_name)


def _validate_pack_origin(origin: str) -> str:
    _check_no_control_chars(origin, field_name="allowed_origins")
    parsed = urlsplit(origin)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("allowed_origins entry must not embed credentials")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(
            "allowed_origins entry must not include path, query, or fragment"
        )
    if not parsed.hostname:
        raise ValueError("allowed_origins entry must include a hostname")
    _ = parsed.port
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if scheme == "https":
        return origin.rstrip("/")
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return origin.rstrip("/")
    raise ValueError(
        "allowed_origins entry must use https (http is only permitted for loopback)"
    )


def _validate_path_prefix(
    prefix: str, *, field_name: str = "allowed_path_prefixes"
) -> str:
    if not prefix:
        raise ValueError(f"{field_name} entry must be non-empty")
    _check_no_control_chars(prefix, field_name=field_name)
    if "\\" in prefix:
        raise ValueError(f"{field_name} entry must use forward slashes")
    if ".." in prefix.split("/"):
        raise ValueError(f"{field_name} entry must not contain '..' segments")
    if "://" in prefix:
        raise ValueError(f"{field_name} entry must not contain a URI scheme")
    return prefix


class ReadbackContract(BaseModel):
    """Independent post-mutation verification contract (never in-page reload)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: ReadbackMode
    readback_path: str | None = None
    target_selector: str | None = Field(default=None, min_length=1, max_length=512)
    expected_value_param: str | None = Field(default=None, min_length=1, max_length=64)
    expected_state_selector: str | None = Field(
        default=None, min_length=1, max_length=512
    )
    expected_state_literal: str | None = Field(default=None, max_length=256)
    forbidden_state_literal: str | None = Field(default=None, max_length=256)
    max_chars: int = Field(
        default=DEFAULT_MAX_READ_CHARS, ge=1, le=MAX_READ_CHARS_LIMIT
    )

    @field_validator("readback_path")
    @classmethod
    def _check_readback_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_path_prefix(value, field_name="readback_path")

    @field_validator("target_selector", "expected_state_selector")
    @classmethod
    def _check_selectors(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_non_blank(value, field_name="selector")

    @field_validator("expected_value_param")
    @classmethod
    def _check_param_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _PARAM_NAME_RE.match(value) is None:
            raise ValueError(
                "expected_value_param must match ^[a-zA-Z_][a-zA-Z0-9_]{0,63}$"
            )
        return value

    @field_validator("expected_state_literal", "forbidden_state_literal")
    @classmethod
    def _check_state_literals(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_no_control_chars(value, field_name="state_literal")

    @model_validator(mode="after")
    def _validate_readback_invariants(self) -> ReadbackContract:
        if self.mode == "fresh_get_separate_context" and not self.readback_path:
            raise ValueError(
                "readback_path is required when mode='fresh_get_separate_context'"
            )
        if (
            self.expected_state_literal is not None
            or self.forbidden_state_literal is not None
        ) and not self.expected_state_selector:
            raise ValueError(
                "expected_state_selector is required when expected_state_literal "
                "or forbidden_state_literal is set"
            )
        return self


class FlowOperationContract(BaseModel):
    """Signed contract binding a workstation operation to a Flow IR bundle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_name: str
    action_kind: ActionKind
    flow_bundle_sha256: str
    flow_ir_version: str = Field(default="2", min_length=1, max_length=32)
    entry_workflow_id: str = Field(min_length=1, max_length=128)
    target_surfaces: tuple[TargetSurface, ...] = Field(default=("web",), min_length=1)
    allowed_origins: tuple[str, ...] = ()
    allowed_path_prefixes: tuple[str, ...] = ()
    allowed_apps: tuple[str, ...] = ()
    identity_selector: str | None = Field(default=None, min_length=1, max_length=512)
    prior_digest_selector: str | None = Field(
        default=None, min_length=1, max_length=512
    )
    prior_state_selector: str | None = Field(default=None, min_length=1, max_length=512)
    expected_prior_state: str | None = Field(default=None, max_length=256)
    forbidden_prior_state: str | None = Field(default=None, max_length=256)
    first_mutation_step_id: str | None = Field(
        default=None, min_length=1, max_length=64
    )
    safe_action_labels: tuple[str, ...] = ()
    readback: ReadbackContract | None = None

    @field_validator("operation_name")
    @classmethod
    def _check_operation_name(cls, value: str) -> str:
        if _IDENTIFIER_RE.match(value) is None:
            raise ValueError("operation_name must match ^[a-z0-9][a-z0-9._-]{1,63}$")
        return value

    @field_validator("flow_bundle_sha256")
    @classmethod
    def _check_flow_bundle_sha256(cls, value: str) -> str:
        if _SHA256_RE.match(value) is None:
            raise ValueError("flow_bundle_sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("flow_ir_version", "entry_workflow_id")
    @classmethod
    def _check_flow_identifiers(cls, value: str) -> str:
        return _check_non_blank(value, field_name="flow identifier")

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_pack_origin(origin) for origin in origins)

    @field_validator("allowed_path_prefixes")
    @classmethod
    def _check_prefixes(cls, prefixes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_path_prefix(prefix) for prefix in prefixes)

    @field_validator("allowed_apps", "safe_action_labels")
    @classmethod
    def _check_non_blank_entries(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            _check_non_blank(item, field_name="allowlist entry")
        return values

    @field_validator(
        "identity_selector",
        "prior_digest_selector",
        "prior_state_selector",
    )
    @classmethod
    def _check_optional_selectors(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_non_blank(value, field_name="selector")

    @field_validator("expected_prior_state", "forbidden_prior_state")
    @classmethod
    def _check_prior_state_literals(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_no_control_chars(value, field_name="prior_state")

    @field_validator("first_mutation_step_id")
    @classmethod
    def _check_first_mutation_step_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _STEP_ID_RE.match(value) is None:
            raise ValueError(
                "first_mutation_step_id must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"
            )
        return value

    @model_validator(mode="after")
    def _validate_operation_invariants(self) -> FlowOperationContract:
        if (
            self.expected_prior_state is not None
            or self.forbidden_prior_state is not None
        ) and not self.prior_state_selector:
            raise ValueError(
                "prior_state_selector is required when expected_prior_state "
                "or forbidden_prior_state is set"
            )

        if self.action_kind == "read_only":
            if self.first_mutation_step_id is not None:
                raise ValueError(
                    "read_only operation must not set first_mutation_step_id"
                )
            if self.safe_action_labels:
                raise ValueError("read_only operation must not set safe_action_labels")
            return self

        if not self.identity_selector:
            raise ValueError("mutation operation requires identity_selector")
        if not self.first_mutation_step_id:
            raise ValueError("mutation operation requires first_mutation_step_id")
        if self.readback is None or self.readback.mode == "none":
            raise ValueError(
                "mutation operation requires a ReadbackContract with mode != 'none'"
            )
        return self


class WorkflowPack(BaseModel):
    """Signed distribution envelope wrapping Flow IR operation contracts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.workflow-pack/v1"] = WORKFLOW_PACK_SCHEMA
    pack_id: str
    serial: int = Field(ge=1)
    issued_at: str
    expires_at: str
    operations: tuple[FlowOperationContract, ...] = Field(
        min_length=1, max_length=MAX_WORKFLOW_OPERATIONS
    )
    metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("pack_id")
    @classmethod
    def _check_pack_id(cls, value: str) -> str:
        if _IDENTIFIER_RE.match(value) is None:
            raise ValueError("pack_id must match ^[a-z0-9][a-z0-9._-]{1,63}$")
        return value

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 64:
            raise ValueError("metadata may contain at most 64 entries")
        for key, item in value.items():
            if not key or len(key) > 64 or len(item) > 512:
                raise ValueError("metadata keys/values exceed allowed bounds")
            _check_no_control_chars(key, field_name="metadata key")
            _check_no_control_chars(item, field_name="metadata value")
        return value

    @model_validator(mode="after")
    def _validate_pack_invariants(self) -> WorkflowPack:
        issued = parse_iso8601_utc(self.issued_at)
        expires = parse_iso8601_utc(self.expires_at)
        if expires <= issued:
            raise ValueError("expires_at must be strictly after issued_at")
        names = [op.operation_name for op in self.operations]
        if len(set(names)) != len(names):
            raise ValueError("operation_name values must be unique within a pack")
        return self

    def get_operation(self, operation_name: str) -> FlowOperationContract | None:
        """Return the operation matching ``operation_name``, or None if absent."""
        for op in self.operations:
            if op.operation_name == operation_name:
                return op
        return None


class SignedWorkflowPack(BaseModel):
    """Ed25519-signed envelope around a WorkflowPack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pack: WorkflowPack
    key_id: str = Field(min_length=1, max_length=64)
    signature_b64: str


def compute_text_sha256(text: str) -> str:
    """Compute the lowercase hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_pack_sha256(pack: WorkflowPack) -> str:
    """Compute the canonical JSON SHA-256 hex digest of a WorkflowPack."""
    return hashlib.sha256(
        canonical_json_bytes(pack.model_dump(mode="json"))
    ).hexdigest()


def compute_flow_bundle_sha256(
    bundle_payload: Mapping[str, Any] | bytes | str,
) -> str:
    """Compute the canonical JSON SHA-256 hex digest of a Flow IR bundle."""
    if isinstance(bundle_payload, bytes):
        parsed = json.loads(bundle_payload.decode("utf-8"))
    elif isinstance(bundle_payload, str):
        parsed = json.loads(bundle_payload)
    elif isinstance(bundle_payload, Mapping):
        parsed = dict(bundle_payload)
    else:
        raise TypeError("bundle_payload must be a mapping, JSON string, or UTF-8 bytes")
    if not isinstance(parsed, Mapping):
        raise ValueError("Flow IR bundle payload must decode to a JSON object")
    return hashlib.sha256(canonical_json_bytes(parsed)).hexdigest()


def _coerce_public_key(key: str | Ed25519PublicKey) -> Ed25519PublicKey:
    if isinstance(key, Ed25519PublicKey):
        return key
    return decode_ed25519_public_key(key)


def _resolve_pack_trusted_keys(
    trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    key_id: str,
) -> list[Ed25519PublicKey]:
    if isinstance(trusted_keys, Mapping):
        entry = trusted_keys.get(key_id)
        if entry is None:
            return []
        return [_coerce_public_key(entry)]
    return [_coerce_public_key(item) for item in trusted_keys]


def _decode_canonical_ed25519_sig(signature_b64: str) -> bytes | None:
    try:
        raw = base64.b64decode(signature_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return None
    if len(raw) != 64:
        return None
    if base64.b64encode(raw).decode("ascii") != signature_b64:
        return None
    return raw


def sign_workflow_pack(
    pack: WorkflowPack,
    signing_key: Ed25519PrivateKey,
    key_id: str = "pack-primary",
) -> SignedWorkflowPack:
    """Sign a WorkflowPack with domain-separated canonical JSON Ed25519."""
    message = WORKFLOW_PACK_DOMAIN + canonical_json_bytes(pack.model_dump(mode="json"))
    signature = signing_key.sign(message)
    return SignedWorkflowPack(
        pack=pack,
        key_id=key_id,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_workflow_pack(
    signed_pack: SignedWorkflowPack,
    trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    *,
    min_serial: int = 1,
    now: datetime | None = None,
) -> WorkflowPack:
    """Verify Ed25519 signature, schema version, expiry, and anti-downgrade serial."""
    pack = signed_pack.pack
    if pack.schema_version != WORKFLOW_PACK_SCHEMA:
        raise WorkflowPackVerificationError(
            "unsupported_schema",
            f"unsupported schema_version: {pack.schema_version}",
        )
    if pack.serial < min_serial:
        raise WorkflowPackVerificationError(
            "pack_downgrade",
            f"pack serial {pack.serial} is below minimum {min_serial}",
        )

    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    issued = parse_iso8601_utc(pack.issued_at)
    expires = parse_iso8601_utc(pack.expires_at)
    if current_time < issued:
        raise WorkflowPackVerificationError(
            "pack_not_yet_valid",
            "workflow pack issued_at is in the future",
        )
    if current_time >= expires:
        raise WorkflowPackVerificationError(
            "pack_expired",
            "workflow pack has expired",
        )

    try:
        candidate_keys = _resolve_pack_trusted_keys(trusted_keys, signed_pack.key_id)
    except ValueError as exc:
        raise WorkflowPackVerificationError(
            "invalid_trusted_key",
            str(exc),
        ) from exc
    if not candidate_keys:
        raise WorkflowPackVerificationError(
            "unknown_signer_key",
            f"no trusted key matches key_id={signed_pack.key_id!r}",
        )

    sig_bytes = _decode_canonical_ed25519_sig(signed_pack.signature_b64)
    if sig_bytes is None:
        raise WorkflowPackVerificationError(
            "invalid_signature",
            "signature_b64 is not canonical 64-byte base64",
        )

    message = WORKFLOW_PACK_DOMAIN + canonical_json_bytes(pack.model_dump(mode="json"))
    for pub_key in candidate_keys:
        try:
            pub_key.verify(sig_bytes, message)
            return pack
        except InvalidSignature:
            continue

    raise WorkflowPackVerificationError(
        "invalid_signature",
        "Ed25519 signature verification failed",
    )


class PackWatermarkStore:
    """Durable SQLite anti-downgrade watermark store for packs and profiles.

    Stores the highest verified ``serial`` (for workflow packs) or ``revision``
    (for workstation profiles) in ``pack_watermarks(kind, item_id, max_serial)``
    so minimum accepted versions persist across process restarts.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pack_watermarks (
                kind TEXT NOT NULL,
                item_id TEXT NOT NULL,
                max_serial INTEGER NOT NULL CHECK (max_serial >= 1),
                PRIMARY KEY (kind, item_id)
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> PackWatermarkStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _validate_key(kind: str, item_id: str) -> None:
        if not kind or not kind.strip():
            raise ValueError("watermark kind must be non-empty")
        if not item_id or not item_id.strip():
            raise ValueError("watermark item_id must be non-empty")
        _check_no_control_chars(kind, field_name="kind")
        _check_no_control_chars(item_id, field_name="item_id")

    def get_min_serial(self, kind: str, item_id: str, *, default: int = 1) -> int:
        """Return the durable minimum serial for ``(kind, item_id)``."""
        self._validate_key(kind, item_id)
        if default < 1:
            raise ValueError("default serial must be >= 1")
        with self._lock:
            row = self._conn.execute(
                "SELECT max_serial FROM pack_watermarks WHERE kind = ? AND item_id = ?",
                (kind, item_id),
            ).fetchone()
        if row is None:
            return default
        return max(int(row[0]), default)

    def advance(self, kind: str, item_id: str, serial: int) -> int:
        """Atomically record ``serial`` if >= stored watermark; reject downgrades."""
        self._validate_key(kind, item_id)
        if serial < 1:
            raise ValueError("serial must be >= 1")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT max_serial FROM pack_watermarks WHERE kind = ? AND item_id = ?",
                    (kind, item_id),
                ).fetchone()
                current = int(row[0]) if row is not None else 0
                if serial < current:
                    self._conn.rollback()
                    raise WorkflowPackVerificationError(
                        "watermark_downgrade",
                        f"{kind} {item_id!r} serial {serial} is below durable watermark {current}",
                    )
                if serial > current:
                    self._conn.execute(
                        """
                        INSERT INTO pack_watermarks (kind, item_id, max_serial)
                        VALUES (?, ?, ?)
                        ON CONFLICT(kind, item_id) DO UPDATE SET max_serial = excluded.max_serial
                        WHERE excluded.max_serial > pack_watermarks.max_serial
                        """,
                        (kind, item_id, serial),
                    )
                self._conn.commit()
                return max(serial, current)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def get_pack_min_serial(self, pack_id: str, *, default: int = 1) -> int:
        """Return the durable minimum serial for a workflow pack."""
        return self.get_min_serial("pack", pack_id, default=default)

    def advance_pack_serial(self, pack_id: str, serial: int) -> int:
        """Advance the durable minimum serial for a workflow pack."""
        return self.advance("pack", pack_id, serial)

    def get_profile_min_revision(self, profile_id: str, *, default: int = 1) -> int:
        """Return the durable minimum revision for a workstation profile."""
        return self.get_min_serial("profile", profile_id, default=default)

    def advance_profile_revision(self, profile_id: str, revision: int) -> int:
        """Advance the durable minimum revision for a workstation profile."""
        return self.advance("profile", profile_id, revision)


__all__ = [
    "ActionKind",
    "DEFAULT_MAX_READ_CHARS",
    "FlowOperationContract",
    "MAX_READ_CHARS_LIMIT",
    "MAX_WORKFLOW_OPERATIONS",
    "PackWatermarkStore",
    "ReadbackContract",
    "ReadbackMode",
    "SignedWorkflowPack",
    "TargetSurface",
    "WORKFLOW_PACK_DOMAIN",
    "WORKFLOW_PACK_SCHEMA",
    "WatermarkKind",
    "WorkflowPack",
    "WorkflowPackVerificationError",
    "compute_flow_bundle_sha256",
    "compute_pack_sha256",
    "compute_text_sha256",
    "sign_workflow_pack",
    "verify_workflow_pack",
]
