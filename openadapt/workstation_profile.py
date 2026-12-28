"""Signed declarative WorkstationProfile (v1) and staged update admission.

Provides domain-agnostic enterprise workstation configuration primitives:
- Immutable, strictly validated WorkstationProfile models (`openadapt.workstation-profile/v1`).
- Domain-separated Ed25519 signing and verification with expiry and anti-downgrade checks.
- Monotonic permission intersection (`build ∩ admin ∩ signed_profile ∩ server_grant`)
  with hard-enforced runner/daemon invariants.
- TUF-style staged update admission with Ed25519 manifest verification, channel pinning,
  semver anti-downgrade, artifact SHA-256 + path-traversal/symlink rejection, and
  state-gated apply blocking while operations are active or awaiting reconciliation.
"""

from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WORKSTATION_PROFILE_SCHEMA = "openadapt.workstation-profile/v1"
UPDATE_MANIFEST_SCHEMA = "openadapt.update-manifest/v1"

PROFILE_SIGNATURE_DOMAIN = b"openadapt.workstation-profile.v1|"
UPDATE_MANIFEST_SIGNATURE_DOMAIN = b"openadapt.update-manifest.v1|"

REGISTERED_MENU_COMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "pause",
        "resume",
        "stop",
        "panic_stop",
        "open_logs",
        "diagnostics",
        "check_updates",
        "about",
        "quit",
    }
)

UPDATE_BLOCKED_STATES: frozenset[str] = frozenset(
    {
        "reading",
        "writing",
        "waiting_approval",
        "reconciliation",
    }
)

UPDATE_ALLOWED_STATES: frozenset[str] = frozenset({"idle", "stopped"})
UPDATE_PUBLISHED_AT_SKEW_SECONDS: float = 60.0

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

ProxyMode = Literal["system", "explicit", "disabled"]
UpdateChannel = Literal["canary", "stable", "lts", "mdm"]


class WorkstationMode(str, Enum):
    """Supported enterprise workstation execution modes."""

    WORKSTATION_RUNNER = "workstation_runner"
    ATTENDED_COPILOT = "attended_copilot"
    RECORD = "record"
    HEADLESS_DAEMON = "headless_daemon"


class ProfileVerificationError(ValueError):
    """Raised when a signed workstation profile fails cryptographic or policy checks."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping into deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def parse_iso8601_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string and require timezone awareness."""
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone offset or 'Z'")
    return parsed.astimezone(timezone.utc)


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse strict MAJOR.MINOR.PATCH semantic version into an integer tuple."""
    match = _SEMVER_RE.match(version)
    if match is None:
        raise ValueError(f"invalid semver version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def decode_ed25519_public_key(key_b64: str) -> Ed25519PublicKey:
    """Decode and validate a base64-encoded 32-byte raw Ed25519 public key."""
    try:
        raw = base64.b64decode(key_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError("endpoint_key must be valid base64") from exc
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must decode to exactly 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def generate_ed25519_keypair() -> tuple[Ed25519PrivateKey, str]:
    """Generate a fresh Ed25519 private key and its base64-encoded 32-byte public key."""
    private_key = Ed25519PrivateKey.generate()
    raw_pub = private_key.public_key().public_bytes(
        encoding=Encoding.Raw,
        format=PublicFormat.Raw,
    )
    return private_key, base64.b64encode(raw_pub).decode("ascii")


def _validate_origin(origin: str, *, allow_loopback_dev: bool) -> str:
    if not origin or any(ord(ch) < 32 for ch in origin) or "\x00" in origin:
        raise ValueError("origin contains invalid control characters")
    parsed = urlsplit(origin)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("origin must not embed credentials")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("origin must not include path, query, or fragment")
    if not parsed.hostname:
        raise ValueError("origin must include a hostname")
    # Accessing parsed.port validates that any explicit port is a valid integer in 0..65535.
    _ = parsed.port

    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if scheme == "https":
        return origin.rstrip("/")
    if scheme == "http" and allow_loopback_dev and host in _LOOPBACK_HOSTS:
        return origin.rstrip("/")
    raise ValueError(
        "origin must use https (http is only permitted for loopback when allow_loopback_dev=True)"
    )


def _validate_safe_path_string(path_value: str, *, field_name: str) -> str:
    if not path_value or "\x00" in path_value:
        raise ValueError(f"{field_name} must be non-empty and free of null bytes")
    if "\\" in path_value:
        raise ValueError(f"{field_name} must use forward slashes")
    parts = path_value.split("/")
    if ".." in parts:
        raise ValueError(f"{field_name} must not contain '..' traversal segments")
    return path_value


class BrandingPolicy(BaseModel):
    """Workstation UI branding and strictly allowlisted menu command references."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    product_name: str = Field(min_length=1, max_length=80)
    organization_name: str = Field(min_length=1, max_length=120)
    support_url: str | None = None
    accent_color_hex: str | None = None
    allowed_menu_items: tuple[str, ...] = (
        "status",
        "pause",
        "resume",
        "panic_stop",
        "diagnostics",
        "quit",
    )

    @field_validator("support_url")
    @classmethod
    def _check_support_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError("support_url must be a valid https URL")
        return value

    @field_validator("accent_color_hex")
    @classmethod
    def _check_accent_color(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _HEX_COLOR_RE.match(value) is None:
            raise ValueError("accent_color_hex must match #RRGGBB")
        return value

    @field_validator("allowed_menu_items")
    @classmethod
    def _check_menu_items(cls, items: tuple[str, ...]) -> tuple[str, ...]:
        unknown = [item for item in items if item not in REGISTERED_MENU_COMMANDS]
        if unknown:
            raise ValueError(
                f"unregistered menu commands are forbidden: {', '.join(unknown)}"
            )
        return items


class ControlPlanePolicy(BaseModel):
    """Pinned control-plane origin, Ed25519 endpoint key, and enterprise proxy/CA config."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    origin: str
    allow_loopback_dev: bool = False
    endpoint_key: str
    proxy_mode: ProxyMode = "system"
    explicit_proxy_url: str | None = None
    ca_bundle_path: str | None = None
    allowed_origins: tuple[str, ...] = ()

    @field_validator("endpoint_key")
    @classmethod
    def _check_endpoint_key(cls, value: str) -> str:
        decode_ed25519_public_key(value)
        return value

    @field_validator("ca_bundle_path")
    @classmethod
    def _check_ca_bundle(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_path_string(value, field_name="ca_bundle_path")

    @model_validator(mode="after")
    def _validate_network_invariants(self) -> ControlPlanePolicy:
        _validate_origin(self.origin, allow_loopback_dev=self.allow_loopback_dev)
        for extra_origin in self.allowed_origins:
            _validate_origin(extra_origin, allow_loopback_dev=self.allow_loopback_dev)

        if self.proxy_mode == "explicit":
            if not self.explicit_proxy_url:
                raise ValueError(
                    "explicit_proxy_url is required when proxy_mode='explicit'"
                )
            parsed_proxy = urlsplit(self.explicit_proxy_url)
            if (
                parsed_proxy.scheme.lower() not in ("http", "https")
                or not parsed_proxy.hostname
            ):
                raise ValueError("explicit_proxy_url must be a valid http or https URL")
            if parsed_proxy.username is not None or parsed_proxy.password is not None:
                raise ValueError("explicit_proxy_url must not embed credentials")
        elif self.proxy_mode == "disabled" and self.explicit_proxy_url is not None:
            raise ValueError(
                "explicit_proxy_url must be omitted when proxy_mode='disabled'"
            )
        return self


class CapabilityFlags(BaseModel):
    """Fine-grained workstation capability toggles intersected across policy layers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recording: bool = False
    global_hotkeys: bool = False
    ui_automation: bool = True
    clipboard_access: bool = False
    file_system_write: bool = False
    network_egress: bool = True
    local_control_channel: bool = True
    auto_update: bool = False
    diagnostics_export: bool = True

    def intersect(self, other: CapabilityFlags) -> CapabilityFlags:
        """Return the narrower capability set (logical AND across every flag)."""
        return CapabilityFlags(
            recording=self.recording and other.recording,
            global_hotkeys=self.global_hotkeys and other.global_hotkeys,
            ui_automation=self.ui_automation and other.ui_automation,
            clipboard_access=self.clipboard_access and other.clipboard_access,
            file_system_write=self.file_system_write and other.file_system_write,
            network_egress=self.network_egress and other.network_egress,
            local_control_channel=(
                self.local_control_channel and other.local_control_channel
            ),
            auto_update=self.auto_update and other.auto_update,
            diagnostics_export=self.diagnostics_export and other.diagnostics_export,
        )


class GuardPolicy(BaseModel):
    """Pre-action workstation guard configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    require_unlocked_screen: bool = True
    max_clock_jump_seconds: float = Field(default=30.0, gt=0.0)
    pause_on_microphone: bool = False
    pause_on_human_takeover: bool = True
    block_on_unresolved_reconciliation: bool = True
    work_window_days: tuple[int, ...] | None = None
    work_window_start_hour: int | None = Field(default=None, ge=0, le=23)
    work_window_end_hour: int | None = Field(default=None, ge=1, le=24)
    allowed_path_prefixes: tuple[str, ...] = ()
    allowed_apps: tuple[str, ...] = ()
    allowed_window_titles: tuple[str, ...] = ()

    @field_validator("work_window_days")
    @classmethod
    def _check_days(cls, value: tuple[int, ...] | None) -> tuple[int, ...] | None:
        if value is None:
            return None
        if not value or any(day < 0 or day > 6 for day in value):
            raise ValueError("work_window_days must contain weekday integers 0..6")
        return value

    @field_validator("allowed_path_prefixes")
    @classmethod
    def _check_path_prefixes(cls, prefixes: tuple[str, ...]) -> tuple[str, ...]:
        for prefix in prefixes:
            _validate_safe_path_string(prefix, field_name="allowed_path_prefixes")
        return prefixes

    @field_validator("allowed_apps", "allowed_window_titles")
    @classmethod
    def _check_allowlist_entries(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            if not item or not item.strip() or any(ord(ch) < 32 for ch in item):
                raise ValueError(
                    "allowlist entries must be non-empty and free of control characters"
                )
        return values

    @model_validator(mode="after")
    def _check_work_window_hours(self) -> GuardPolicy:
        if (self.work_window_start_hour is None) != (self.work_window_end_hour is None):
            raise ValueError(
                "work_window_start_hour and work_window_end_hour must both be set or both omitted"
            )
        if (
            self.work_window_start_hour is not None
            and self.work_window_end_hour is not None
            and self.work_window_start_hour >= self.work_window_end_hour
        ):
            raise ValueError(
                "work_window_start_hour must be strictly less than work_window_end_hour"
            )
        return self


class UpdatePolicy(BaseModel):
    """Staged update channel and signature verification policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel: UpdateChannel = "stable"
    allow_auto_apply: bool = False
    require_idle_state: bool = True
    pinned_signer_keys: tuple[str, ...] = ()
    min_version: str = "0.0.0"

    @field_validator("pinned_signer_keys")
    @classmethod
    def _check_signer_keys(cls, keys: tuple[str, ...]) -> tuple[str, ...]:
        for key_b64 in keys:
            decode_ed25519_public_key(key_b64)
        return keys

    @field_validator("min_version")
    @classmethod
    def _check_min_version(cls, value: str) -> str:
        parse_semver(value)
        return value


class WorkstationProfile(BaseModel):
    """Declarative enterprise workstation profile (`openadapt.workstation-profile/v1`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.workstation-profile/v1"] = (
        WORKSTATION_PROFILE_SCHEMA
    )
    profile_id: str
    revision: int = Field(ge=1)
    issued_at: str
    expires_at: str
    mode: WorkstationMode
    branding: BrandingPolicy
    control_plane: ControlPlanePolicy
    capabilities: CapabilityFlags = Field(default_factory=CapabilityFlags)
    guard: GuardPolicy = Field(default_factory=GuardPolicy)
    updates: UpdatePolicy = Field(default_factory=UpdatePolicy)
    trusted_pack_signing_keys: dict[str, str] = Field(default_factory=dict)
    allowed_operations: tuple[str, ...] = ()

    @field_validator("profile_id")
    @classmethod
    def _check_profile_id(cls, value: str) -> str:
        if _PROFILE_ID_RE.match(value) is None:
            raise ValueError("profile_id must match ^[a-z0-9][a-z0-9._-]{1,63}$")
        return value

    @field_validator("trusted_pack_signing_keys")
    @classmethod
    def _check_trusted_pack_signing_keys(cls, value: dict[str, str]) -> dict[str, str]:
        for key_id, key_b64 in value.items():
            if (
                not key_id
                or len(key_id) > 64
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in key_id)
            ):
                raise ValueError(
                    "trusted_pack_signing_keys key_id must be 1..64 printable characters"
                )
            pub_key = decode_ed25519_public_key(key_b64)
            canonical_b64 = base64.b64encode(
                pub_key.public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
            ).decode("ascii")
            if canonical_b64 != key_b64:
                raise ValueError(
                    f"trusted_pack_signing_keys[{key_id!r}] must be canonical base64"
                )
        return value

    @field_validator("allowed_operations")
    @classmethod
    def _check_allowed_operations(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for op_name in values:
            if _PROFILE_ID_RE.match(op_name) is None:
                raise ValueError(
                    "allowed_operations entries must match ^[a-z0-9][a-z0-9._-]{1,63}$"
                )
        return values

    @model_validator(mode="after")
    def _check_timestamps(self) -> WorkstationProfile:
        issued = parse_iso8601_utc(self.issued_at)
        expires = parse_iso8601_utc(self.expires_at)
        if expires <= issued:
            raise ValueError("expires_at must be strictly after issued_at")
        return self


class SignedWorkstationProfile(BaseModel):
    """Ed25519-signed envelope around a WorkstationProfile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: WorkstationProfile
    key_id: str = Field(min_length=1, max_length=64)
    signature_b64: str


def _resolve_trusted_keys(
    trusted_public_keys: Mapping[str, str] | Sequence[str],
    key_id: str,
) -> list[Ed25519PublicKey]:
    if isinstance(trusted_public_keys, Mapping):
        key_b64 = trusted_public_keys.get(key_id)
        if key_b64 is None:
            return []
        return [decode_ed25519_public_key(key_b64)]
    return [decode_ed25519_public_key(k) for k in trusted_public_keys]


def _verify_ed25519_signature(
    domain: bytes,
    payload: Mapping[str, Any],
    signature_b64: str,
    candidate_keys: Sequence[Ed25519PublicKey],
) -> bool:
    try:
        sig_bytes = base64.b64decode(signature_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False
    if len(sig_bytes) != 64 or not candidate_keys:
        return False
    message = domain + canonical_json_bytes(payload)
    for pub_key in candidate_keys:
        try:
            pub_key.verify(sig_bytes, message)
            return True
        except InvalidSignature:
            continue
    return False


def sign_workstation_profile(
    profile: WorkstationProfile,
    private_key: Ed25519PrivateKey,
    *,
    key_id: str = "primary",
) -> SignedWorkstationProfile:
    """Sign a WorkstationProfile with domain-separated canonical JSON Ed25519."""
    message = PROFILE_SIGNATURE_DOMAIN + canonical_json_bytes(
        profile.model_dump(mode="json")
    )
    signature = private_key.sign(message)
    return SignedWorkstationProfile(
        profile=profile,
        key_id=key_id,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_workstation_profile(
    signed: SignedWorkstationProfile,
    trusted_public_keys: Mapping[str, str] | Sequence[str],
    *,
    min_revision: int = 1,
    now: datetime | None = None,
) -> WorkstationProfile:
    """Verify Ed25519 signature, schema version, anti-downgrade revision, and expiry."""
    profile = signed.profile
    if profile.schema_version != WORKSTATION_PROFILE_SCHEMA:
        raise ProfileVerificationError(
            "unsupported_schema",
            f"unsupported schema_version: {profile.schema_version}",
        )
    if profile.revision < min_revision:
        raise ProfileVerificationError(
            "profile_downgrade",
            f"profile revision {profile.revision} is below minimum {min_revision}",
        )

    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    issued = parse_iso8601_utc(profile.issued_at)
    expires = parse_iso8601_utc(profile.expires_at)
    if current_time < issued:
        raise ProfileVerificationError(
            "profile_not_yet_valid",
            "profile issued_at is in the future",
        )
    if current_time >= expires:
        raise ProfileVerificationError(
            "profile_expired",
            "profile has expired",
        )

    keys = _resolve_trusted_keys(trusted_public_keys, signed.key_id)
    if not keys:
        raise ProfileVerificationError(
            "unknown_signer_key",
            f"no trusted key matches key_id={signed.key_id!r}",
        )
    valid_sig = _verify_ed25519_signature(
        PROFILE_SIGNATURE_DOMAIN,
        profile.model_dump(mode="json"),
        signed.signature_b64,
        keys,
    )
    if not valid_sig:
        raise ProfileVerificationError(
            "invalid_signature",
            "Ed25519 signature verification failed",
        )
    return profile


def intersect_effective_policy(
    *,
    mode: WorkstationMode,
    build_capabilities: CapabilityFlags,
    admin_policy: CapabilityFlags,
    signed_profile: CapabilityFlags,
    server_grant: CapabilityFlags,
) -> CapabilityFlags:
    """Compute effective = build ∩ admin ∩ signed_profile ∩ server_grant.

    Profiles and servers can only narrow capabilities, never escalate past build
    or admin policy. In WORKSTATION_RUNNER and HEADLESS_DAEMON modes, recording
    and global_hotkeys are unconditionally disabled.
    """
    effective = (
        build_capabilities.intersect(admin_policy)
        .intersect(signed_profile)
        .intersect(server_grant)
    )
    if mode in (WorkstationMode.WORKSTATION_RUNNER, WorkstationMode.HEADLESS_DAEMON):
        return effective.model_copy(
            update={"recording": False, "global_hotkeys": False}
        )
    return effective


class UpdateManifestPayload(BaseModel):
    """Unsigned payload of a staged workstation update manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.update-manifest/v1"] = UPDATE_MANIFEST_SCHEMA
    version: str
    channel: UpdateChannel
    published_at: str
    expires_at: str
    artifact_filename: str
    artifact_sha256: str
    artifact_size_bytes: int = Field(gt=0)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        parse_semver(value)
        return value

    @field_validator("artifact_sha256")
    @classmethod
    def _check_sha256(cls, value: str) -> str:
        if _SHA256_RE.match(value) is None:
            raise ValueError("artifact_sha256 must be 64 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _check_dates(self) -> UpdateManifestPayload:
        published = parse_iso8601_utc(self.published_at)
        expires = parse_iso8601_utc(self.expires_at)
        if expires <= published:
            raise ValueError("manifest expires_at must be strictly after published_at")
        return self


class UpdateManifest(BaseModel):
    """Ed25519-signed TUF-style workstation update manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: UpdateManifestPayload
    key_id: str = Field(min_length=1, max_length=64)
    signature_b64: str


def sign_update_manifest(
    payload: UpdateManifestPayload,
    private_key: Ed25519PrivateKey,
    *,
    key_id: str = "release",
) -> UpdateManifest:
    """Sign an UpdateManifestPayload with domain-separated Ed25519."""
    message = UPDATE_MANIFEST_SIGNATURE_DOMAIN + canonical_json_bytes(
        payload.model_dump(mode="json")
    )
    signature = private_key.sign(message)
    return UpdateManifest(
        payload=payload,
        key_id=key_id,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


@dataclass(frozen=True)
class UpdateAdmissionDecision:
    """Structured admission outcome for staged workstation updates."""

    admitted: bool
    reason_code: str
    detail: str


class UpdateAdmissionPolicy:
    """Evaluates staged update manifests against cryptographic, version, and runtime gates."""

    def __init__(
        self,
        *,
        policy: UpdatePolicy,
        current_version: str,
        trusted_signer_keys: Mapping[str, str] | Sequence[str],
        staging_root: Path | None = None,
    ) -> None:
        parse_semver(current_version)
        self.policy = policy
        self.current_version = current_version
        self.trusted_signer_keys = trusted_signer_keys
        self.staging_root = staging_root

    def admit(
        self,
        manifest: UpdateManifest,
        *,
        runtime_state: str,
        unresolved_holds_count: int = 0,
        artifact_path: Path | None = None,
        now: datetime | None = None,
    ) -> UpdateAdmissionDecision:
        """Admit or reject a staged update manifest and optional downloaded artifact."""
        if unresolved_holds_count != 0:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="unresolved_holds_blocked",
                detail=f"update blocked while unresolved_holds_count={unresolved_holds_count}",
            )

        if (
            self.policy.require_idle_state
            and runtime_state not in UPDATE_ALLOWED_STATES
        ):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="runtime_state_blocked",
                detail=f"update blocked while runtime state is {runtime_state!r}",
            )

        payload = manifest.payload
        if payload.channel != self.policy.channel:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="channel_mismatch",
                detail=f"manifest channel {payload.channel!r} != pinned {self.policy.channel!r}",
            )

        current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        published_at = parse_iso8601_utc(payload.published_at)
        if published_at > current_time + timedelta(
            seconds=UPDATE_PUBLISHED_AT_SKEW_SECONDS
        ):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="manifest_not_yet_valid",
                detail="update manifest published_at is in the future",
            )
        if current_time >= parse_iso8601_utc(payload.expires_at):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="manifest_expired",
                detail="update manifest has expired",
            )

        keys = _resolve_trusted_keys(self.trusted_signer_keys, manifest.key_id)
        if self.policy.pinned_signer_keys:
            pinned_raw = {
                decode_ed25519_public_key(k).public_bytes(
                    encoding=Encoding.Raw,
                    format=PublicFormat.Raw,
                )
                for k in self.policy.pinned_signer_keys
            }
            keys = [
                key
                for key in keys
                if key.public_bytes(
                    encoding=Encoding.Raw,
                    format=PublicFormat.Raw,
                )
                in pinned_raw
            ]
            if not keys:
                return UpdateAdmissionDecision(
                    admitted=False,
                    reason_code="signer_not_pinned",
                    detail=f"signer key_id={manifest.key_id!r} is not in policy pinned_signer_keys",
                )

        if not _verify_ed25519_signature(
            UPDATE_MANIFEST_SIGNATURE_DOMAIN,
            payload.model_dump(mode="json"),
            manifest.signature_b64,
            keys,
        ):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="invalid_signature",
                detail="update manifest Ed25519 signature invalid",
            )

        target_ver = parse_semver(payload.version)
        if target_ver <= parse_semver(self.current_version):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="version_downgrade",
                detail=f"target {payload.version} is not newer than current {self.current_version}",
            )
        if target_ver < parse_semver(self.policy.min_version):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="below_min_version",
                detail=f"target {payload.version} is below policy min_version {self.policy.min_version}",
            )

        if not _is_safe_artifact_filename(payload.artifact_filename):
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="unsafe_artifact_path",
                detail="artifact_filename contains traversal, absolute path, or invalid characters",
            )

        if artifact_path is not None:
            artifact_decision = self._validate_artifact_file(artifact_path, payload)
            if not artifact_decision.admitted:
                return artifact_decision

        return UpdateAdmissionDecision(
            admitted=True,
            reason_code="admitted",
            detail=f"update {payload.version} admitted for channel {payload.channel}",
        )

    def _validate_artifact_file(
        self,
        artifact_path: Path,
        payload: UpdateManifestPayload,
    ) -> UpdateAdmissionDecision:
        if artifact_path.is_symlink():
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="symlink_rejected",
                detail="artifact path must not be a symlink",
            )
        if self.staging_root is not None:
            resolved_root = self.staging_root.resolve()
            resolved_artifact = artifact_path.resolve()
            try:
                resolved_artifact.relative_to(resolved_root)
            except ValueError:
                return UpdateAdmissionDecision(
                    admitted=False,
                    reason_code="path_escape_rejected",
                    detail="artifact resolves outside staging_root",
                )
        if artifact_path.name != payload.artifact_filename:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="artifact_filename_mismatch",
                detail="staged artifact filename does not match manifest",
            )

        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(os.fspath(artifact_path), open_flags)
        except FileNotFoundError:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="artifact_missing",
                detail="staged artifact file does not exist",
            )
        except OSError as exc:
            if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)):
                return UpdateAdmissionDecision(
                    admitted=False,
                    reason_code="symlink_rejected",
                    detail="artifact path must not be a symlink",
                )
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="artifact_open_error",
                detail="failed to open staged artifact file",
            )

        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                return UpdateAdmissionDecision(
                    admitted=False,
                    reason_code="artifact_missing",
                    detail="staged artifact path is not a regular file",
                )
            if file_stat.st_size != payload.artifact_size_bytes:
                return UpdateAdmissionDecision(
                    admitted=False,
                    reason_code="artifact_size_mismatch",
                    detail="staged artifact size does not match manifest",
                )
            hasher = hashlib.sha256()
            total_read = 0
            max_bytes = payload.artifact_size_bytes
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        return UpdateAdmissionDecision(
                            admitted=False,
                            reason_code="artifact_size_mismatch",
                            detail="staged artifact size does not match manifest",
                        )
                    hasher.update(chunk)
        finally:
            if fd >= 0:
                os.close(fd)

        if total_read != payload.artifact_size_bytes:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="artifact_size_mismatch",
                detail="staged artifact size does not match manifest",
            )
        digest = hasher.hexdigest()
        if digest != payload.artifact_sha256:
            return UpdateAdmissionDecision(
                admitted=False,
                reason_code="artifact_hash_mismatch",
                detail="staged artifact SHA-256 does not match manifest",
            )
        return UpdateAdmissionDecision(
            admitted=True,
            reason_code="admitted",
            detail="artifact integrity ok",
        )


def _is_safe_artifact_filename(filename: str) -> bool:
    if not filename or "\x00" in filename or "\\" in filename:
        return False
    if filename.startswith("/") or ":" in filename:
        return False
    parts = filename.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return True


def reference_accounts_payable_profile(endpoint_key: str) -> WorkstationProfile:
    """Built-in reference profile for an unattended Accounts Payable runner."""
    return WorkstationProfile(
        profile_id="accounts-payable-runner",
        revision=1,
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2027-01-01T00:00:00Z",
        mode=WorkstationMode.WORKSTATION_RUNNER,
        branding=BrandingPolicy(
            product_name="LedgerFlow AP Runner",
            organization_name="Acme Finance Operations",
            support_url="https://support.acme-finance.example/workstation",
            accent_color_hex="#1D4ED8",
            allowed_menu_items=(
                "status",
                "pause",
                "resume",
                "panic_stop",
                "diagnostics",
                "quit",
            ),
        ),
        control_plane=ControlPlanePolicy(
            origin="https://control.acme-finance.example",
            endpoint_key=endpoint_key,
            proxy_mode="explicit",
            explicit_proxy_url="https://proxy.corp.acme-finance.example:8443",
            ca_bundle_path="/etc/ssl/certs/acme-corp-root.pem",
            allowed_origins=("https://erp.acme-finance.example",),
        ),
        capabilities=CapabilityFlags(
            recording=False,
            global_hotkeys=False,
            ui_automation=True,
            clipboard_access=False,
            file_system_write=False,
            network_egress=True,
            local_control_channel=True,
            auto_update=False,
            diagnostics_export=True,
        ),
        guard=GuardPolicy(
            require_unlocked_screen=True,
            max_clock_jump_seconds=30.0,
            pause_on_microphone=False,
            pause_on_human_takeover=True,
            block_on_unresolved_reconciliation=True,
            work_window_days=(0, 1, 2, 3, 4),
            work_window_start_hour=7,
            work_window_end_hour=20,
            allowed_path_prefixes=("/ap/invoices", "/ap/vendors"),
        ),
        updates=UpdatePolicy(
            channel="stable",
            allow_auto_apply=False,
            require_idle_state=True,
            pinned_signer_keys=(endpoint_key,),
            min_version="1.0.0",
        ),
    )


def reference_regulated_runner_profile(endpoint_key: str) -> WorkstationProfile:
    """Built-in reference profile for a regulated attended operations copilot."""
    return WorkstationProfile(
        profile_id="regulated-ops-copilot",
        revision=1,
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2027-01-01T00:00:00Z",
        mode=WorkstationMode.ATTENDED_COPILOT,
        branding=BrandingPolicy(
            product_name="Atlas Regulated Copilot",
            organization_name="Northstar Compliance Operations",
            support_url="https://support.northstar-ops.example/copilot",
            accent_color_hex="#0F766E",
            allowed_menu_items=(
                "status",
                "pause",
                "resume",
                "stop",
                "panic_stop",
                "diagnostics",
                "check_updates",
                "quit",
            ),
        ),
        control_plane=ControlPlanePolicy(
            origin="https://control.northstar-ops.example",
            endpoint_key=endpoint_key,
            proxy_mode="system",
            ca_bundle_path="/etc/ssl/certs/northstar-enterprise-ca.pem",
            allowed_origins=("https://portal.northstar-ops.example",),
        ),
        capabilities=CapabilityFlags(
            recording=False,
            global_hotkeys=True,
            ui_automation=True,
            clipboard_access=False,
            file_system_write=False,
            network_egress=True,
            local_control_channel=True,
            auto_update=False,
            diagnostics_export=True,
        ),
        guard=GuardPolicy(
            require_unlocked_screen=True,
            max_clock_jump_seconds=20.0,
            pause_on_microphone=False,
            pause_on_human_takeover=True,
            block_on_unresolved_reconciliation=True,
            work_window_days=(0, 1, 2, 3, 4),
            work_window_start_hour=6,
            work_window_end_hour=22,
            allowed_path_prefixes=("/cases", "/filings"),
        ),
        updates=UpdatePolicy(
            channel="lts",
            allow_auto_apply=False,
            require_idle_state=True,
            pinned_signer_keys=(endpoint_key,),
            min_version="1.0.0",
        ),
    )
