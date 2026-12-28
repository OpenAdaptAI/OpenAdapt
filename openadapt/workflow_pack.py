"""Signed declarative WorkflowPack (v1) models and Ed25519 verification.

Provides domain-agnostic, strictly validated declarative workflow packs that allow
any vertical SaaS to execute bounded reads and confirmed writes on the OpenAdapt
workstation runtime with zero vertical Python code on the workstation:
- Strict immutable Pydantic v2 schemas (`frozen=True, extra="forbid"`).
- Bounded step vocabulary (navigation, origin/text/digest/state assertions, bounded
  selector reads, policy-gated field writes and action clicks, and post-save readback).
- Structural mutation boundary validation (`first_mutation_step_index` prevents any
  mutating step from appearing before preconditions complete).
- Domain-separated canonical JSON Ed25519 signing and verification using
  `WORKFLOW_PACK_DOMAIN = b"openadapt.workflow-pack.v1|"` with strict canonical
  base64 validation, expiry checks, and anti-downgrade serial enforcement.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from typing import Literal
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

MAX_WORKFLOW_STEPS = 64
MAX_WORKFLOW_OPERATIONS = 64
MAX_READ_FIELDS = 64
DEFAULT_MAX_READ_CHARS = 32768
MAX_READ_CHARS_LIMIT = 262144

_IDENTIFIER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_STEP_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_PARAM_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

ActionKind = Literal["read_only", "mutation"]


class WorkflowPackVerificationError(ValueError):
    """Raised when a signed workflow pack fails cryptographic or policy verification."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class WorkflowStepKind(str, Enum):
    """Closed declarative vocabulary of bounded workstation workflow steps."""

    NAVIGATE = "navigate"
    ASSERT_ORIGIN = "assert_origin"
    ASSERT_TEXT_EQUALS = "assert_text_equals"
    ASSERT_FIELD_DIGEST = "assert_field_digest"
    ASSERT_FIELD_STATE = "assert_field_state"
    READ_FIELDS = "read_fields"
    FILL_FIELD = "fill_field"
    CLICK_ACTION = "click_action"
    READBACK_FIELD_EQUALS = "readback_field_equals"


MUTATING_STEP_KINDS: frozenset[WorkflowStepKind] = frozenset(
    {
        WorkflowStepKind.FILL_FIELD,
        WorkflowStepKind.CLICK_ACTION,
    }
)


def _check_no_control_chars(value: str, *, field_name: str) -> str:
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(
            f"{field_name} must not contain control characters or null bytes"
        )
    return value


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


def _validate_path_prefix(prefix: str) -> str:
    if not prefix:
        raise ValueError("allowed_path_prefixes entry must be non-empty")
    _check_no_control_chars(prefix, field_name="allowed_path_prefixes")
    if "\\" in prefix:
        raise ValueError("allowed_path_prefixes entry must use forward slashes")
    if ".." in prefix.split("/"):
        raise ValueError("allowed_path_prefixes entry must not contain '..' segments")
    if "://" in prefix:
        raise ValueError("allowed_path_prefixes entry must not contain a URI scheme")
    return prefix


class WorkflowStep(BaseModel):
    """Single declarative, bounded step within a WorkflowOperation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: str = Field(min_length=1, max_length=64)
    kind: WorkflowStepKind
    selector: str | None = Field(default=None, min_length=1, max_length=512)
    selectors: dict[str, str] | None = None
    value_param: str | None = Field(default=None, min_length=1, max_length=64)
    expected_param: str | None = Field(default=None, min_length=1, max_length=64)
    expected_literal: str | None = Field(default=None, max_length=4096)
    forbidden_literal: str | None = Field(default=None, max_length=4096)
    action_label: str | None = Field(default=None, min_length=1, max_length=128)
    max_chars: int = Field(
        default=DEFAULT_MAX_READ_CHARS, ge=1, le=MAX_READ_CHARS_LIMIT
    )
    post_state_selector: str | None = Field(default=None, min_length=1, max_length=512)
    post_state_expected_literal: str | None = Field(default=None, max_length=256)
    post_state_forbidden_literal: str | None = Field(default=None, max_length=256)

    @field_validator("step_id")
    @classmethod
    def _check_step_id(cls, value: str) -> str:
        if _STEP_ID_RE.match(value) is None:
            raise ValueError("step_id must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
        return value

    @field_validator("value_param", "expected_param")
    @classmethod
    def _check_param_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _PARAM_NAME_RE.match(value) is None:
            raise ValueError("parameter name must match ^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
        return value

    @field_validator("selector", "action_label", "post_state_selector")
    @classmethod
    def _check_clean_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("selector/label must not be blank")
        return _check_no_control_chars(value, field_name="selector/label")

    @field_validator("selectors")
    @classmethod
    def _check_selectors_map(
        cls, value: dict[str, str] | None
    ) -> dict[str, str] | None:
        if value is None:
            return None
        if not value or len(value) > MAX_READ_FIELDS:
            raise ValueError(
                f"selectors must contain between 1 and {MAX_READ_FIELDS} entries"
            )
        for field_key, sel in value.items():
            if _PARAM_NAME_RE.match(field_key) is None:
                raise ValueError(f"invalid READ_FIELDS key: {field_key!r}")
            if not sel or not sel.strip() or len(sel) > 512:
                raise ValueError(f"invalid selector for field {field_key!r}")
            _check_no_control_chars(sel, field_name=f"selectors[{field_key}]")
        return value

    @model_validator(mode="after")
    def _validate_step_contract(self) -> WorkflowStep:
        kind = self.kind
        if kind == WorkflowStepKind.NAVIGATE:
            if self.value_param is None and self.expected_literal is None:
                raise ValueError("NAVIGATE requires value_param or expected_literal")
        elif kind == WorkflowStepKind.ASSERT_ORIGIN:
            if self.expected_param is None and self.expected_literal is None:
                raise ValueError(
                    "ASSERT_ORIGIN requires expected_param or expected_literal"
                )
        elif kind == WorkflowStepKind.ASSERT_TEXT_EQUALS:
            if not self.selector:
                raise ValueError("ASSERT_TEXT_EQUALS requires selector")
            if self.expected_param is None and self.expected_literal is None:
                raise ValueError(
                    "ASSERT_TEXT_EQUALS requires expected_param or expected_literal"
                )
        elif kind == WorkflowStepKind.ASSERT_FIELD_DIGEST:
            if not self.selector:
                raise ValueError("ASSERT_FIELD_DIGEST requires selector")
            if self.expected_param is None and self.expected_literal is None:
                raise ValueError(
                    "ASSERT_FIELD_DIGEST requires expected_param or expected_literal"
                )
        elif kind == WorkflowStepKind.ASSERT_FIELD_STATE:
            if not self.selector:
                raise ValueError("ASSERT_FIELD_STATE requires selector")
            if (
                self.expected_param is None
                and self.expected_literal is None
                and self.forbidden_literal is None
            ):
                raise ValueError(
                    "ASSERT_FIELD_STATE requires expected_param, expected_literal, or forbidden_literal"
                )
        elif kind == WorkflowStepKind.READ_FIELDS:
            if not self.selectors:
                raise ValueError("READ_FIELDS requires a non-empty selectors mapping")
        elif kind == WorkflowStepKind.FILL_FIELD:
            if not self.selector:
                raise ValueError("FILL_FIELD requires selector")
            if not self.value_param:
                raise ValueError("FILL_FIELD requires value_param")
        elif kind == WorkflowStepKind.CLICK_ACTION:
            if not self.selector:
                raise ValueError("CLICK_ACTION requires selector")
            if not self.action_label:
                raise ValueError(
                    "CLICK_ACTION requires action_label for PolicyGate mediation"
                )
        elif kind == WorkflowStepKind.READBACK_FIELD_EQUALS:
            if not self.selector:
                raise ValueError("READBACK_FIELD_EQUALS requires selector")
            if self.expected_param is None and self.expected_literal is None:
                raise ValueError(
                    "READBACK_FIELD_EQUALS requires expected_param or expected_literal"
                )
            if (
                self.post_state_expected_literal is not None
                or self.post_state_forbidden_literal is not None
            ) and not self.post_state_selector:
                raise ValueError(
                    "post_state_selector is required when post_state expectations are set"
                )
        return self


class WorkflowOperation(BaseModel):
    """Single bounded read or confirmed-write operation within a WorkflowPack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_name: str
    action_kind: ActionKind
    allowed_origins: tuple[str, ...] = ()
    allowed_path_prefixes: tuple[str, ...] = ()
    allowed_apps: tuple[str, ...] = ()
    first_mutation_step_index: int | None = None
    steps: tuple[WorkflowStep, ...] = Field(min_length=1, max_length=MAX_WORKFLOW_STEPS)

    @field_validator("operation_name")
    @classmethod
    def _check_operation_name(cls, value: str) -> str:
        if _IDENTIFIER_RE.match(value) is None:
            raise ValueError("operation_name must match ^[a-z0-9][a-z0-9._-]{1,63}$")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_pack_origin(origin) for origin in origins)

    @field_validator("allowed_path_prefixes")
    @classmethod
    def _check_prefixes(cls, prefixes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_path_prefix(prefix) for prefix in prefixes)

    @field_validator("allowed_apps")
    @classmethod
    def _check_apps(cls, apps: tuple[str, ...]) -> tuple[str, ...]:
        for app in apps:
            if not app or not app.strip():
                raise ValueError("allowed_apps entries must be non-empty")
            _check_no_control_chars(app, field_name="allowed_apps")
        return apps

    @model_validator(mode="after")
    def _validate_mutation_boundary(self) -> WorkflowOperation:
        step_ids = [step.step_id for step in self.steps]
        if len(set(step_ids)) != len(step_ids):
            raise ValueError("step_id values must be unique within an operation")

        mutating_indices = [
            idx
            for idx, step in enumerate(self.steps)
            if step.kind in MUTATING_STEP_KINDS
        ]
        readback_indices = [
            idx
            for idx, step in enumerate(self.steps)
            if step.kind == WorkflowStepKind.READBACK_FIELD_EQUALS
        ]

        if self.action_kind == "read_only":
            if mutating_indices:
                raise ValueError(
                    "read_only operation must not contain mutating steps (FILL_FIELD or CLICK_ACTION)"
                )
            if self.first_mutation_step_index is not None:
                raise ValueError(
                    "read_only operation must not set first_mutation_step_index"
                )
            return self

        if self.first_mutation_step_index is None:
            raise ValueError(
                "mutation operation must specify first_mutation_step_index"
            )
        if not (0 <= self.first_mutation_step_index < len(self.steps)):
            raise ValueError(
                "first_mutation_step_index must be within [0, len(steps) - 1]"
            )
        if not mutating_indices:
            raise ValueError(
                "mutation operation must contain at least one mutating step"
            )
        first_mut_idx = mutating_indices[0]
        if first_mut_idx < self.first_mutation_step_index:
            raise ValueError(
                f"mutating step at index {first_mut_idx} appears before "
                f"first_mutation_step_index={self.first_mutation_step_index}"
            )
        if readback_indices and max(mutating_indices) > min(readback_indices):
            raise ValueError(
                "mutating steps must not appear after READBACK_FIELD_EQUALS steps"
            )
        return self


class WorkflowPack(BaseModel):
    """Declarative domain-agnostic workflow pack (`openadapt.workflow-pack/v1`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.workflow-pack/v1"] = WORKFLOW_PACK_SCHEMA
    pack_id: str
    serial: int = Field(ge=1)
    issued_at: str
    expires_at: str
    operations: tuple[WorkflowOperation, ...] = Field(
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

    def get_operation(self, operation_name: str) -> WorkflowOperation | None:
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


__all__ = [
    "ActionKind",
    "DEFAULT_MAX_READ_CHARS",
    "MAX_READ_CHARS_LIMIT",
    "MAX_READ_FIELDS",
    "MAX_WORKFLOW_OPERATIONS",
    "MAX_WORKFLOW_STEPS",
    "MUTATING_STEP_KINDS",
    "SignedWorkflowPack",
    "WORKFLOW_PACK_DOMAIN",
    "WORKFLOW_PACK_SCHEMA",
    "WorkflowOperation",
    "WorkflowPack",
    "WorkflowPackVerificationError",
    "WorkflowStep",
    "WorkflowStepKind",
    "compute_pack_sha256",
    "compute_text_sha256",
    "sign_workflow_pack",
    "verify_workflow_pack",
]
