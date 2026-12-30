"""Signed, expiring Ed25519 DeviceGrant for governed WorkflowPack mutations.

Provides the ``openadapt.device-grant/v1`` primitive replacing boolean
``device_grant_verified`` shortcuts with a cryptographically signed,
time-bounded, intent-bound grant verified against trusted Ed25519 public keys.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from openadapt.workstation_profile import (
    canonical_json_bytes,
    decode_ed25519_public_key,
    parse_iso8601_utc,
)

DEVICE_GRANT_SCHEMA = "openadapt.device-grant/v1"
DEVICE_GRANT_SIGNATURE_DOMAIN = b"openadapt.device-grant.v1|"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class DeviceGrantVerificationError(ValueError):
    """Raised when a ``SignedDeviceGrant`` fails cryptographic, scope, or expiry checks."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class SignedDeviceGrant(BaseModel):
    """Ed25519-signed, expiring device grant bound to a single mutation intent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: str
    device_id: str
    tenant_id: str
    session_id: str
    operation_id: str
    intent_sha256: str
    issued_at_iso: str
    expires_at_iso: str
    key_id: str
    signature_b64: str

    @field_validator(
        "grant_id",
        "device_id",
        "tenant_id",
        "session_id",
        "operation_id",
        "key_id",
        "signature_b64",
    )
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("intent_sha256")
    @classmethod
    def _validate_intent_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if _SHA256_RE.match(normalized) is None:
            raise ValueError("intent_sha256 must be 64 lowercase hex characters")
        return normalized

    @field_validator("issued_at_iso", "expires_at_iso")
    @classmethod
    def _validate_iso(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @model_validator(mode="after")
    def _validate_window(self) -> SignedDeviceGrant:
        issued = parse_iso8601_utc(self.issued_at_iso)
        expires = parse_iso8601_utc(self.expires_at_iso)
        if expires <= issued:
            raise ValueError("expires_at_iso must be strictly after issued_at_iso")
        return self


def _unsigned_grant_payload(
    *,
    grant_id: str,
    device_id: str,
    tenant_id: str,
    session_id: str,
    operation_id: str,
    intent_sha256: str,
    issued_at_iso: str,
    expires_at_iso: str,
    key_id: str,
) -> dict[str, Any]:
    return {
        "schema_version": DEVICE_GRANT_SCHEMA,
        "grant_id": grant_id.strip(),
        "device_id": device_id.strip(),
        "tenant_id": tenant_id.strip(),
        "session_id": session_id.strip(),
        "operation_id": operation_id.strip(),
        "intent_sha256": intent_sha256.strip().lower(),
        "issued_at_iso": issued_at_iso,
        "expires_at_iso": expires_at_iso,
        "key_id": key_id.strip(),
    }


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_public_key(raw: str | Ed25519PublicKey) -> Ed25519PublicKey:
    if isinstance(raw, Ed25519PublicKey):
        return raw
    return decode_ed25519_public_key(raw)


def _resolve_trusted_grant_keys(
    trusted_public_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    key_id: str,
) -> list[Ed25519PublicKey]:
    if isinstance(trusted_public_keys, Mapping):
        raw = trusted_public_keys.get(key_id)
        if raw is None:
            return []
        try:
            return [_coerce_public_key(raw)]
        except ValueError:
            return []
    resolved: list[Ed25519PublicKey] = []
    for item in trusted_public_keys:
        try:
            resolved.append(_coerce_public_key(item))
        except ValueError:
            continue
    return resolved


def sign_device_grant(
    private_key: Ed25519PrivateKey,
    *,
    grant_id: str,
    device_id: str,
    tenant_id: str,
    session_id: str,
    operation_id: str,
    intent_sha256: str,
    issued_at_iso: str | None = None,
    expires_at_iso: str | None = None,
    ttl_seconds: int = 300,
    key_id: str = "device-grant-primary",
    now: datetime | None = None,
) -> SignedDeviceGrant:
    """Create and Ed25519-sign a time-bounded, intent-bound ``SignedDeviceGrant``."""
    base_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if issued_at_iso is None:
        issued_at_iso = _format_iso_utc(base_time)
    if expires_at_iso is None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1")
        expires_at_iso = _format_iso_utc(
            parse_iso8601_utc(issued_at_iso) + timedelta(seconds=ttl_seconds)
        )
    payload = _unsigned_grant_payload(
        grant_id=grant_id,
        device_id=device_id,
        tenant_id=tenant_id,
        session_id=session_id,
        operation_id=operation_id,
        intent_sha256=intent_sha256,
        issued_at_iso=issued_at_iso,
        expires_at_iso=expires_at_iso,
        key_id=key_id,
    )
    message = DEVICE_GRANT_SIGNATURE_DOMAIN + canonical_json_bytes(payload)
    signature = private_key.sign(message)
    return SignedDeviceGrant(
        grant_id=payload["grant_id"],
        device_id=payload["device_id"],
        tenant_id=payload["tenant_id"],
        session_id=payload["session_id"],
        operation_id=payload["operation_id"],
        intent_sha256=payload["intent_sha256"],
        issued_at_iso=payload["issued_at_iso"],
        expires_at_iso=payload["expires_at_iso"],
        key_id=payload["key_id"],
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_device_grant(
    grant: SignedDeviceGrant,
    trusted_public_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    *,
    expected_tenant_id: str,
    expected_operation_id: str,
    expected_intent_sha256: str,
    now: datetime | None = None,
) -> SignedDeviceGrant:
    """Verify Ed25519 signature, time window, and exact binding of a ``SignedDeviceGrant``."""
    if not isinstance(grant, SignedDeviceGrant):
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device_grant must be a SignedDeviceGrant instance",
        )

    if grant.tenant_id != expected_tenant_id.strip():
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            f"device grant tenant_id {grant.tenant_id!r} does not match "
            f"expected {expected_tenant_id!r}",
        )
    if grant.operation_id != expected_operation_id.strip():
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            f"device grant operation_id {grant.operation_id!r} does not match "
            f"expected {expected_operation_id!r}",
        )
    if not hmac.compare_digest(
        grant.intent_sha256.lower(), expected_intent_sha256.strip().lower()
    ):
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device grant intent_sha256 does not match approved workflow intent",
        )

    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    issued = parse_iso8601_utc(grant.issued_at_iso)
    expires = parse_iso8601_utc(grant.expires_at_iso)
    if current_time < issued:
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device grant issued_at_iso is in the future",
        )
    if current_time >= expires:
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device grant has expired",
        )

    candidate_keys = _resolve_trusted_grant_keys(trusted_public_keys, grant.key_id)
    if not candidate_keys:
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            f"no trusted device grant key matches key_id={grant.key_id!r}",
        )

    try:
        sig_bytes = base64.b64decode(grant.signature_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device grant signature_b64 is not valid base64",
        ) from exc
    if len(sig_bytes) != 64:
        raise DeviceGrantVerificationError(
            "device_grant_invalid",
            "device grant Ed25519 signature must be 64 bytes",
        )

    payload = _unsigned_grant_payload(
        grant_id=grant.grant_id,
        device_id=grant.device_id,
        tenant_id=grant.tenant_id,
        session_id=grant.session_id,
        operation_id=grant.operation_id,
        intent_sha256=grant.intent_sha256,
        issued_at_iso=grant.issued_at_iso,
        expires_at_iso=grant.expires_at_iso,
        key_id=grant.key_id,
    )
    message = DEVICE_GRANT_SIGNATURE_DOMAIN + canonical_json_bytes(payload)
    for pub_key in candidate_keys:
        try:
            pub_key.verify(sig_bytes, message)
            return grant
        except InvalidSignature:
            continue

    raise DeviceGrantVerificationError(
        "device_grant_invalid",
        "device grant Ed25519 signature verification failed",
    )


__all__ = [
    "DEVICE_GRANT_SCHEMA",
    "DEVICE_GRANT_SIGNATURE_DOMAIN",
    "DeviceGrantVerificationError",
    "SignedDeviceGrant",
    "sign_device_grant",
    "verify_device_grant",
]
