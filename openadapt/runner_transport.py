"""Pluggable RunnerTransport protocol (v1) for Cloud, BYOCP, and Offline modes.

Provides the domain-agnostic ``openadapt.runner-transport/v1`` contract so a
single runner engine can operate identically across:

- ``OpenAdaptCloudTransport``: standard OpenAdapt Cloud HTTPS contract.
- ``DirectControlPlaneTransport``: Bring-Your-Own Control Plane (BYOCP) direct
  HTTPS/mTLS transport pinned to a customer organization's signed
  ``WorkstationProfile`` trust root with zero OpenAdapt Cloud payload routing.
- ``OfflinePolicyTransport``: air-gapped / sovereign local execution using
  locally installed signed ``WorkstationProfile``, ``SignedWorkflowPack``, and
  signed local revocation list with expiring lease authority and zero outbound
  network calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import threading
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openadapt.workflow_pack import (
    PackWatermarkStore,
    SignedWorkflowPack,
    WorkflowPack,
    WorkflowPackVerificationError,
    verify_workflow_pack,
)
from openadapt.workstation_profile import (
    ProfileVerificationError,
    SignedWorkstationProfile,
    WorkstationProfile,
    canonical_json_bytes,
    decode_ed25519_public_key,
    parse_iso8601_utc,
    verify_workstation_profile,
)

RUNNER_TRANSPORT_SCHEMA = "openadapt.runner-transport/v1"
REVOCATION_LIST_SCHEMA = "openadapt.revocation-list/v1"
REVOCATION_LIST_DOMAIN = b"openadapt.revocation-list.v1|"

TransportMode = Literal["openadapt_cloud", "direct_control_plane", "offline_policy"]

_OPENADAPT_CLOUD_SUFFIXES: tuple[str, ...] = (
    "openadapt.ai",
    ".openadapt.ai",
)

REGISTER_PATH = "/api/runners/register"
POLL_PATH = "/api/runners/poll"
REVOCATION_PATH = "/api/runners/revocations"
HEARTBEAT_PATH = "/api/runners/heartbeat"


def receipt_callback_path(run_id: str) -> str:
    """Return the canonical receipt submission path for a run identifier."""
    return f"/api/runners/runs/{run_id}/callback"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_https_origin(origin: str, *, allow_loopback: bool = False) -> str:
    if not isinstance(origin, str) or not origin.strip():
        raise TransportTrustError("origin must be a non-empty HTTPS URL")
    parsed = urlsplit(origin.strip())
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        raise TransportTrustError(f"invalid control-plane origin: {origin!r}")
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if scheme == "https":
        return f"https://{parsed.netloc.lower()}"
    if (
        scheme == "http"
        and allow_loopback
        and host in {"localhost", "127.0.0.1", "::1"}
    ):
        return f"http://{parsed.netloc.lower()}"
    raise TransportTrustError(f"control-plane origin must use HTTPS: {origin!r}")


def _is_openadapt_cloud_host(origin: str) -> bool:
    host = (urlsplit(origin).hostname or "").lower()
    return any(
        host == suffix.lstrip(".") or host.endswith(suffix)
        for suffix in _OPENADAPT_CLOUD_SUFFIXES
    )


def _decode_sig_b64(signature_b64: str) -> bytes | None:
    try:
        raw = base64.b64decode(signature_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return None
    if len(raw) != 64:
        return None
    if base64.b64encode(raw).decode("ascii") != signature_b64:
        return None
    return raw


class RunnerTransportError(RuntimeError):
    """Base error raised by a RunnerTransport implementation."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class TransportAuthError(RunnerTransportError):
    """Raised when enrollment or runner credentials are missing or rejected."""

    def __init__(self, detail: str) -> None:
        super().__init__("transport_auth_error", detail)


class TransportTrustError(RunnerTransportError):
    """Raised when control-plane trust pinning or origin invariants fail."""

    def __init__(self, detail: str) -> None:
        super().__init__("transport_trust_error", detail)


class TransportRevokedError(RunnerTransportError):
    """Raised when a runner, pack, or signing key has been revoked."""

    def __init__(self, detail: str) -> None:
        super().__init__("transport_revoked", detail)


class TransportLeaseExpiredError(RunnerTransportError):
    """Raised when an offline or control-plane execution lease has expired."""

    def __init__(self, detail: str) -> None:
        super().__init__("transport_lease_expired", detail)


class OfflineNetworkForbiddenError(RunnerTransportError):
    """Raised if an offline transport is asked to perform a network operation."""

    def __init__(self, detail: str) -> None:
        super().__init__("offline_network_forbidden", detail)


class EnrollmentRequest(BaseModel):
    """Domain-agnostic runner enrollment request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-transport/v1"] = RUNNER_TRANSPORT_SCHEMA
    runner_name: str = Field(min_length=1, max_length=128)
    platform: str = Field(min_length=1, max_length=32)
    agent_version: str = Field(min_length=1, max_length=64)
    engine_version: str = Field(min_length=1, max_length=64)
    profile_id: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)


class EnrollmentResponse(BaseModel):
    """Domain-agnostic runner enrollment response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-transport/v1"] = RUNNER_TRANSPORT_SCHEMA
    runner_id: str = Field(min_length=1, max_length=128)
    runner_session_id: str = Field(min_length=1, max_length=128)
    runner_token: str = Field(min_length=1, max_length=256)
    token_expires_at_iso: str
    transport_mode: TransportMode
    organization_id: str | None = None

    @field_validator("token_expires_at_iso")
    @classmethod
    def _valid_expiry(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class PollJobsRequest(BaseModel):
    """Bounded poll request for queued runner work."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-transport/v1"] = RUNNER_TRANSPORT_SCHEMA
    runner_session_id: str = Field(min_length=1, max_length=128)
    max_jobs: int = Field(default=1, ge=1, le=32)
    wait_seconds: int = Field(default=25, ge=0, le=120)
    lease_seconds: int = Field(default=900, ge=30, le=7200)


class RunnerJob(BaseModel):
    """Single leased job delivered by a RunnerTransport."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dispatch_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    workflow_id: str = Field(min_length=1, max_length=128)
    pack_id: str | None = None
    operation_name: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    lease_expires_at_iso: str | None = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("lease_expires_at_iso")
    @classmethod
    def _valid_lease(cls, value: str | None) -> str | None:
        if value is not None:
            parse_iso8601_utc(value)
        return value


class ReceiptSubmission(BaseModel):
    """Terminal execution receipt submitted to the control plane or local sink."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-transport/v1"] = RUNNER_TRANSPORT_SCHEMA
    dispatch_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    outcome: str = Field(min_length=1, max_length=64)
    receipt_sha256: str = Field(min_length=64, max_length=64)
    uncertain_delivery: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class ReceiptAck(BaseModel):
    """Acknowledgement of a submitted terminal receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1, max_length=128)
    outcome: str = Field(min_length=1, max_length=64)
    accepted: bool
    duplicate: bool = False
    acknowledged_at_iso: str

    @field_validator("acknowledged_at_iso")
    @classmethod
    def _valid_ack_time(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class RevocationStatus(BaseModel):
    """Revocation check outcome for a runner session and optional pack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revoked: bool
    revoked_ids: tuple[str, ...] = ()
    checked_at_iso: str
    reason: str = ""
    lease_expires_at_iso: str | None = None

    @field_validator("checked_at_iso")
    @classmethod
    def _valid_checked_at(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class HeartbeatRequest(BaseModel):
    """Periodic liveness heartbeat from a runner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-transport/v1"] = RUNNER_TRANSPORT_SCHEMA
    runner_id: str = Field(min_length=1, max_length=128)
    runner_session_id: str = Field(min_length=1, max_length=128)
    state: str = Field(min_length=1, max_length=64)
    active_run_id: str | None = None


class HeartbeatResponse(BaseModel):
    """Control-plane acknowledgement of a runner heartbeat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    runner_id: str = Field(min_length=1, max_length=128)
    runner_session_id: str = Field(min_length=1, max_length=128)
    acknowledged_at_iso: str
    next_poll_seconds: int = Field(default=25, ge=1, le=300)
    revoked: bool = False

    @field_validator("acknowledged_at_iso")
    @classmethod
    def _valid_hb_time(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class RevocationListPayload(BaseModel):
    """Signed revocation list payload for BYOCP and air-gapped offline runners."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.revocation-list/v1"] = REVOCATION_LIST_SCHEMA
    serial: int = Field(ge=1)
    issued_at_iso: str
    expires_at_iso: str
    revoked_runner_ids: tuple[str, ...] = ()
    revoked_pack_ids: tuple[str, ...] = ()
    revoked_key_ids: tuple[str, ...] = ()

    @field_validator("issued_at_iso", "expires_at_iso")
    @classmethod
    def _valid_timestamps(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class SignedRevocationList(BaseModel):
    """Ed25519-signed revocation list envelope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: RevocationListPayload
    key_id: str = Field(min_length=1, max_length=128)
    signature_b64: str = Field(min_length=1, max_length=256)


def sign_revocation_list(
    payload: RevocationListPayload,
    private_key: Ed25519PrivateKey,
    *,
    key_id: str,
) -> SignedRevocationList:
    """Sign a ``RevocationListPayload`` with domain-separated Ed25519."""
    message = REVOCATION_LIST_DOMAIN + canonical_json_bytes(
        payload.model_dump(mode="json")
    )
    signature = private_key.sign(message)
    return SignedRevocationList(
        payload=payload,
        key_id=key_id,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_revocation_list(
    signed: SignedRevocationList,
    trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    *,
    min_serial: int = 1,
    now: datetime | None = None,
) -> RevocationListPayload:
    """Verify Ed25519 signature, expiry, and anti-rollback serial on a revocation list."""
    current = (now or _utc_now()).astimezone(timezone.utc)
    payload = signed.payload
    if payload.serial < min_serial:
        raise TransportTrustError(
            f"revocation list serial {payload.serial} is below minimum {min_serial}"
        )
    if current >= parse_iso8601_utc(payload.expires_at_iso):
        raise TransportLeaseExpiredError(
            f"revocation list expired at {payload.expires_at_iso}"
        )
    sig_bytes = _decode_sig_b64(signed.signature_b64)
    if sig_bytes is None:
        raise TransportTrustError("revocation list signature_b64 is invalid")

    candidates: list[Ed25519PublicKey] = []
    if isinstance(trusted_keys, Mapping):
        raw_key = trusted_keys.get(signed.key_id)
        if raw_key is not None:
            candidates.append(
                raw_key
                if isinstance(raw_key, Ed25519PublicKey)
                else decode_ed25519_public_key(raw_key)
            )
    else:
        for item in trusted_keys:
            candidates.append(
                item
                if isinstance(item, Ed25519PublicKey)
                else decode_ed25519_public_key(item)
            )
    if not candidates:
        raise TransportTrustError(
            f"no trusted key matches revocation list key_id={signed.key_id!r}"
        )

    message = REVOCATION_LIST_DOMAIN + canonical_json_bytes(
        payload.model_dump(mode="json")
    )
    for key in candidates:
        try:
            key.verify(sig_bytes, message)
            return payload
        except InvalidSignature:
            continue
    raise TransportTrustError("revocation list Ed25519 signature verification failed")


@runtime_checkable
class RunnerTransport(Protocol):
    """Pluggable transport protocol (``openadapt.runner-transport/v1``)."""

    @property
    def transport_mode(self) -> TransportMode: ...

    @property
    def origin(self) -> str: ...

    def enroll(self, request: EnrollmentRequest) -> EnrollmentResponse: ...

    def poll_jobs(self, request: PollJobsRequest) -> tuple[RunnerJob, ...]: ...

    def post_receipt(self, submission: ReceiptSubmission) -> ReceiptAck: ...

    def check_revocation(
        self,
        *,
        runner_id: str,
        pack_id: str | None = None,
    ) -> RevocationStatus: ...

    def heartbeat(self, request: HeartbeatRequest) -> HeartbeatResponse: ...

    def close(self) -> None: ...


class _HttpTransportBase:
    """Shared strict HTTPS client helpers for Cloud and BYOCP transports."""

    def __init__(
        self,
        *,
        origin: str,
        enrollment_token: str = "",
        runner_token: str = "",
        client: httpx.Client | None = None,
        allow_loopback: bool = False,
        timeout_seconds: float = 60.0,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
    ) -> None:
        self._origin = _canonical_https_origin(origin, allow_loopback=allow_loopback)
        self._enrollment_token = enrollment_token
        self._runner_token = runner_token
        if client is not None:
            client_origin = _canonical_https_origin(
                str(client.base_url).removesuffix("/"),
                allow_loopback=allow_loopback,
            )
            if client_origin != self._origin:
                raise TransportTrustError(
                    f"HTTP client base_url {client_origin!r} does not match pinned origin {self._origin!r}"
                )
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                base_url=self._origin,
                timeout=timeout_seconds,
                verify=verify,
                cert=cert,
            )
            self._owns_client = True

    @property
    def origin(self) -> str:
        return self._origin

    def set_runner_token(self, token: str) -> None:
        if not isinstance(token, str) or not token.strip():
            raise TransportAuthError("runner_token must be non-empty")
        self._runner_token = token

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self, *, enrollment: bool) -> dict[str, str]:
        token = self._enrollment_token if enrollment else self._runner_token
        if not token:
            raise TransportAuthError("missing bearer credential for runner transport")
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        enrollment: bool = False,
        expected_statuses: tuple[int, ...] = (200,),
        allow_empty_204: bool = False,
    ) -> tuple[int, dict[str, Any] | None]:
        try:
            response = self._client.request(
                method,
                path,
                json=dict(payload) if payload is not None else None,
                headers=self._headers(enrollment=enrollment),
                follow_redirects=False,
            )
        except (httpx.HTTPError, OSError) as exc:
            raise RunnerTransportError(
                "transport_network_error",
                f"{method} {path} failed: {type(exc).__name__}",
            ) from exc

        if response.status_code == 401:
            raise TransportAuthError(f"{method} {path} rejected credential (HTTP 401)")
        if response.status_code == 403:
            raise TransportRevokedError(f"{method} {path} denied access (HTTP 403)")
        if (response.headers.get("cache-control") or "").strip().lower() != "no-store":
            raise RunnerTransportError(
                "transport_cache_header_invalid",
                f"{method} {path} response missing Cache-Control: no-store",
            )
        if allow_empty_204 and response.status_code == 204:
            return 204, None
        if response.status_code not in expected_statuses:
            raise RunnerTransportError(
                "transport_unexpected_status",
                f"{method} {path} returned HTTP {response.status_code}",
            )
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise RunnerTransportError(
                "transport_invalid_json",
                f"{method} {path} returned invalid JSON",
            ) from exc
        if not isinstance(data, dict):
            raise RunnerTransportError(
                "transport_invalid_payload",
                f"{method} {path} returned non-object JSON payload",
            )
        return response.status_code, data


class OpenAdaptCloudTransport(_HttpTransportBase):
    """Standard OpenAdapt Cloud HTTPS implementation of ``RunnerTransport``."""

    def __init__(
        self,
        *,
        origin: str = "https://api.openadapt.ai",
        enrollment_token: str = "",
        runner_token: str = "",
        client: httpx.Client | None = None,
        allow_loopback: bool = False,
        timeout_seconds: float = 60.0,
    ) -> None:
        super().__init__(
            origin=origin,
            enrollment_token=enrollment_token,
            runner_token=runner_token,
            client=client,
            allow_loopback=allow_loopback,
            timeout_seconds=timeout_seconds,
        )

    @property
    def transport_mode(self) -> TransportMode:
        return "openadapt_cloud"

    def enroll(self, request: EnrollmentRequest) -> EnrollmentResponse:
        _, data = self._request_json(
            "POST",
            REGISTER_PATH,
            payload=request.model_dump(mode="json"),
            enrollment=True,
            expected_statuses=(200, 201),
        )
        assert data is not None
        response = EnrollmentResponse.model_validate(
            {
                "schema_version": RUNNER_TRANSPORT_SCHEMA,
                "runner_id": data["runner_id"],
                "runner_session_id": data["runner_session_id"],
                "runner_token": data["runner_token"],
                "token_expires_at_iso": data.get("token_expires_at_iso")
                or data["token_expires_at"],
                "transport_mode": "openadapt_cloud",
                "organization_id": data.get("organization_id"),
            }
        )
        self.set_runner_token(response.runner_token)
        return response

    def poll_jobs(self, request: PollJobsRequest) -> tuple[RunnerJob, ...]:
        status_code, data = self._request_json(
            "POST",
            POLL_PATH,
            payload=request.model_dump(mode="json"),
            expected_statuses=(200,),
            allow_empty_204=True,
        )
        if status_code == 204 or data is None:
            return ()
        raw_jobs = data.get("jobs") if isinstance(data.get("jobs"), list) else [data]
        jobs: list[RunnerJob] = []
        for item in raw_jobs[: request.max_jobs]:
            if not isinstance(item, dict):
                raise RunnerTransportError(
                    "transport_invalid_job", "poll response contained non-object job"
                )
            jobs.append(
                RunnerJob(
                    dispatch_id=str(item["dispatch_id"]),
                    run_id=str(item["run_id"]),
                    workflow_id=str(item["workflow_id"]),
                    pack_id=item.get("pack_id"),
                    operation_name=item.get("operation_name"),
                    params=dict(item.get("params") or {}),
                    lease_expires_at_iso=item.get("lease_expires_at_iso"),
                    raw_payload=dict(item),
                )
            )
        return tuple(jobs)

    def post_receipt(self, submission: ReceiptSubmission) -> ReceiptAck:
        status_code, data = self._request_json(
            "POST",
            receipt_callback_path(submission.run_id),
            payload=submission.model_dump(mode="json"),
            expected_statuses=(200, 202),
        )
        assert data is not None
        return ReceiptAck(
            run_id=str(data.get("run_id") or submission.run_id),
            outcome=str(data.get("outcome") or submission.outcome),
            accepted=status_code in (200, 202),
            duplicate=status_code == 200 or bool(data.get("duplicate", False)),
            acknowledged_at_iso=str(
                data.get("acknowledged_at_iso") or _format_iso_utc(_utc_now())
            ),
        )

    def check_revocation(
        self,
        *,
        runner_id: str,
        pack_id: str | None = None,
    ) -> RevocationStatus:
        payload: dict[str, Any] = {"runner_id": runner_id}
        if pack_id is not None:
            payload["pack_id"] = pack_id
        _, data = self._request_json(
            "POST",
            REVOCATION_PATH,
            payload=payload,
            expected_statuses=(200,),
        )
        assert data is not None
        return RevocationStatus(
            revoked=bool(data.get("revoked", False)),
            revoked_ids=tuple(str(x) for x in data.get("revoked_ids", ())),
            checked_at_iso=str(
                data.get("checked_at_iso") or _format_iso_utc(_utc_now())
            ),
            reason=str(data.get("reason") or ""),
            lease_expires_at_iso=data.get("lease_expires_at_iso"),
        )

    def heartbeat(self, request: HeartbeatRequest) -> HeartbeatResponse:
        _, data = self._request_json(
            "POST",
            HEARTBEAT_PATH,
            payload=request.model_dump(mode="json"),
            expected_statuses=(200,),
        )
        assert data is not None
        return HeartbeatResponse(
            runner_id=str(data.get("runner_id") or request.runner_id),
            runner_session_id=str(
                data.get("runner_session_id") or request.runner_session_id
            ),
            acknowledged_at_iso=str(
                data.get("acknowledged_at_iso") or _format_iso_utc(_utc_now())
            ),
            next_poll_seconds=int(data.get("next_poll_seconds", 25)),
            revoked=bool(data.get("revoked", False)),
        )


class DirectControlPlaneTransport(_HttpTransportBase):
    """Bring-Your-Own Control Plane (BYOCP) direct HTTPS/mTLS transport.

    Pins the control-plane origin and Ed25519 endpoint key directly to a
    verified customer-organization ``SignedWorkstationProfile``, forbids any
    routing to OpenAdapt Cloud hosts, supports mTLS client certificates, and
    enforces profile expiry and signed revocation checks on every operation.
    """

    def __init__(
        self,
        *,
        signed_profile: SignedWorkstationProfile,
        profile_trusted_keys: Mapping[str, str] | Sequence[str],
        enrollment_token: str = "",
        runner_token: str = "",
        client: httpx.Client | None = None,
        client_cert_path: str | Path | None = None,
        client_key_path: str | Path | None = None,
        ca_bundle_path: str | Path | None = None,
        min_profile_revision: int = 1,
        clock: Callable[[], datetime] = _utc_now,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._signed_profile = signed_profile
        self._profile_trusted_keys = profile_trusted_keys
        self._min_profile_revision = min_profile_revision
        self._clock = clock
        self._profile = self._verify_profile()

        pinned_origin = _canonical_https_origin(
            self._profile.control_plane.origin,
            allow_loopback=self._profile.control_plane.allow_loopback_dev,
        )
        if _is_openadapt_cloud_host(pinned_origin):
            raise TransportTrustError(
                f"DirectControlPlaneTransport forbids OpenAdapt Cloud routing: {pinned_origin!r}"
            )

        self._endpoint_key = decode_ed25519_public_key(
            self._profile.control_plane.endpoint_key
        )
        self._revocation_serial = 1

        cert_arg: str | tuple[str, str] | None = None
        if client_cert_path is not None and client_key_path is not None:
            cert_arg = (str(client_cert_path), str(client_key_path))
        elif client_cert_path is not None:
            cert_arg = str(client_cert_path)

        effective_ca: bool | str = True
        if ca_bundle_path is not None:
            effective_ca = str(ca_bundle_path)
        elif self._profile.control_plane.ca_bundle_path is not None:
            effective_ca = self._profile.control_plane.ca_bundle_path

        super().__init__(
            origin=pinned_origin,
            enrollment_token=enrollment_token,
            runner_token=runner_token,
            client=client,
            allow_loopback=self._profile.control_plane.allow_loopback_dev,
            timeout_seconds=timeout_seconds,
            verify=effective_ca,
            cert=cert_arg,
        )

    def _verify_profile(self) -> WorkstationProfile:
        try:
            return verify_workstation_profile(
                self._signed_profile,
                self._profile_trusted_keys,
                min_revision=self._min_profile_revision,
                now=self._clock(),
            )
        except ProfileVerificationError as exc:
            if exc.reason_code == "profile_expired":
                raise TransportLeaseExpiredError(exc.detail) from exc
            raise TransportTrustError(
                f"pinned profile verification failed ({exc.reason_code}): {exc.detail}"
            ) from exc

    @property
    def transport_mode(self) -> TransportMode:
        return "direct_control_plane"

    @property
    def profile(self) -> WorkstationProfile:
        return self._profile

    def enroll(self, request: EnrollmentRequest) -> EnrollmentResponse:
        profile = self._verify_profile()
        _, data = self._request_json(
            "POST",
            REGISTER_PATH,
            payload=request.model_dump(mode="json"),
            enrollment=True,
            expected_statuses=(200, 201),
        )
        assert data is not None
        response = EnrollmentResponse.model_validate(
            {
                "schema_version": RUNNER_TRANSPORT_SCHEMA,
                "runner_id": data["runner_id"],
                "runner_session_id": data["runner_session_id"],
                "runner_token": data["runner_token"],
                "token_expires_at_iso": data.get("token_expires_at_iso")
                or data["token_expires_at"],
                "transport_mode": "direct_control_plane",
                "organization_id": data.get("organization_id")
                or profile.branding.organization_name,
            }
        )
        self.set_runner_token(response.runner_token)
        return response

    def poll_jobs(self, request: PollJobsRequest) -> tuple[RunnerJob, ...]:
        self._verify_profile()
        status_code, data = self._request_json(
            "POST",
            POLL_PATH,
            payload=request.model_dump(mode="json"),
            expected_statuses=(200,),
            allow_empty_204=True,
        )
        if status_code == 204 or data is None:
            return ()
        raw_jobs = data.get("jobs") if isinstance(data.get("jobs"), list) else [data]
        jobs: list[RunnerJob] = []
        for item in raw_jobs[: request.max_jobs]:
            if not isinstance(item, dict):
                raise RunnerTransportError(
                    "transport_invalid_job",
                    "BYOCP poll response contained non-object job",
                )
            jobs.append(
                RunnerJob(
                    dispatch_id=str(item["dispatch_id"]),
                    run_id=str(item["run_id"]),
                    workflow_id=str(item["workflow_id"]),
                    pack_id=item.get("pack_id"),
                    operation_name=item.get("operation_name"),
                    params=dict(item.get("params") or {}),
                    lease_expires_at_iso=item.get("lease_expires_at_iso"),
                    raw_payload=dict(item),
                )
            )
        return tuple(jobs)

    def post_receipt(self, submission: ReceiptSubmission) -> ReceiptAck:
        self._verify_profile()
        status_code, data = self._request_json(
            "POST",
            receipt_callback_path(submission.run_id),
            payload=submission.model_dump(mode="json"),
            expected_statuses=(200, 202),
        )
        assert data is not None
        return ReceiptAck(
            run_id=str(data.get("run_id") or submission.run_id),
            outcome=str(data.get("outcome") or submission.outcome),
            accepted=status_code in (200, 202),
            duplicate=status_code == 200 or bool(data.get("duplicate", False)),
            acknowledged_at_iso=str(
                data.get("acknowledged_at_iso") or _format_iso_utc(self._clock())
            ),
        )

    def check_revocation(
        self,
        *,
        runner_id: str,
        pack_id: str | None = None,
    ) -> RevocationStatus:
        self._verify_profile()
        payload: dict[str, Any] = {"runner_id": runner_id}
        if pack_id is not None:
            payload["pack_id"] = pack_id
        _, data = self._request_json(
            "POST",
            REVOCATION_PATH,
            payload=payload,
            expected_statuses=(200,),
        )
        assert data is not None
        now = self._clock()
        if "signed_revocation_list" in data:
            signed_rl = SignedRevocationList.model_validate(
                data["signed_revocation_list"]
            )
            rl_payload = verify_revocation_list(
                signed_rl,
                (self._endpoint_key,),
                min_serial=self._revocation_serial,
                now=now,
            )
            self._revocation_serial = rl_payload.serial
            hit_ids: list[str] = []
            if runner_id in rl_payload.revoked_runner_ids:
                hit_ids.append(runner_id)
            if pack_id is not None and pack_id in rl_payload.revoked_pack_ids:
                hit_ids.append(pack_id)
            return RevocationStatus(
                revoked=bool(hit_ids),
                revoked_ids=tuple(hit_ids),
                checked_at_iso=_format_iso_utc(now),
                reason="matched_signed_revocation_list" if hit_ids else "",
                lease_expires_at_iso=rl_payload.expires_at_iso,
            )
        return RevocationStatus(
            revoked=bool(data.get("revoked", False)),
            revoked_ids=tuple(str(x) for x in data.get("revoked_ids", ())),
            checked_at_iso=str(data.get("checked_at_iso") or _format_iso_utc(now)),
            reason=str(data.get("reason") or ""),
            lease_expires_at_iso=data.get("lease_expires_at_iso"),
        )

    def heartbeat(self, request: HeartbeatRequest) -> HeartbeatResponse:
        self._verify_profile()
        _, data = self._request_json(
            "POST",
            HEARTBEAT_PATH,
            payload=request.model_dump(mode="json"),
            expected_statuses=(200,),
        )
        assert data is not None
        return HeartbeatResponse(
            runner_id=str(data.get("runner_id") or request.runner_id),
            runner_session_id=str(
                data.get("runner_session_id") or request.runner_session_id
            ),
            acknowledged_at_iso=str(
                data.get("acknowledged_at_iso") or _format_iso_utc(self._clock())
            ),
            next_poll_seconds=int(data.get("next_poll_seconds", 25)),
            revoked=bool(data.get("revoked", False)),
        )


class OfflinePolicyTransport:
    """Zero-cloud / air-gapped / sovereign implementation of ``RunnerTransport``.

    Loads locally installed signed ``WorkstationProfile``, ``SignedWorkflowPack``
    artifacts, and a signed local ``SignedRevocationList`` with expiring lease
    authority. Never makes any outbound network calls.
    """

    def __init__(
        self,
        *,
        signed_profile: SignedWorkstationProfile,
        profile_trusted_keys: Mapping[str, str] | Sequence[str],
        signed_packs: Sequence[SignedWorkflowPack],
        signed_revocation_list: SignedRevocationList,
        revocation_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        lease_expires_at_iso: str,
        pack_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey]
        | None = None,
        watermark_store: PackWatermarkStore | None = None,
        receipt_log_path: str | Path | None = None,
        runner_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._signed_profile = signed_profile
        self._profile_trusted_keys = profile_trusted_keys
        self._signed_packs = tuple(signed_packs)
        self._signed_revocation_list = signed_revocation_list
        self._revocation_trusted_keys = revocation_trusted_keys
        self._pack_trusted_keys = pack_trusted_keys
        self._lease_expires_at_iso = lease_expires_at_iso
        parse_iso8601_utc(lease_expires_at_iso)
        self._watermark_store = watermark_store
        self._receipt_log_path = Path(receipt_log_path) if receipt_log_path else None
        self._runner_id = runner_id or f"offline-runner-{uuid.uuid4().hex[:12]}"
        self._clock = clock
        self._lock = threading.RLock()
        self._queue: deque[RunnerJob] = deque()
        self._receipts: list[ReceiptSubmission] = []
        self._seen_run_ids: set[str] = set()
        self._session_id: str | None = None
        self._verified_packs: dict[str, WorkflowPack] = {}
        self._revocation_payload: RevocationListPayload | None = None
        self._profile: WorkstationProfile | None = None
        self._verify_local_authority()

    @property
    def transport_mode(self) -> TransportMode:
        return "offline_policy"

    @property
    def origin(self) -> str:
        return "offline://local"

    @property
    def verified_packs(self) -> Mapping[str, WorkflowPack]:
        return dict(self._verified_packs)

    @property
    def recorded_receipts(self) -> tuple[ReceiptSubmission, ...]:
        with self._lock:
            return tuple(self._receipts)

    def _assert_lease_valid(self, now: datetime) -> None:
        if now >= parse_iso8601_utc(self._lease_expires_at_iso):
            raise TransportLeaseExpiredError(
                f"offline lease authority expired at {self._lease_expires_at_iso}"
            )

    def _verify_local_authority(
        self,
    ) -> tuple[WorkstationProfile, RevocationListPayload]:
        now = self._clock().astimezone(timezone.utc)
        self._assert_lease_valid(now)
        min_rev = (
            self._watermark_store.get_profile_min_revision(
                self._signed_profile.profile.profile_id
            )
            if self._watermark_store is not None
            else 1
        )
        try:
            profile = verify_workstation_profile(
                self._signed_profile,
                self._profile_trusted_keys,
                min_revision=min_rev,
                now=now,
            )
        except ProfileVerificationError as exc:
            if exc.reason_code == "profile_expired":
                raise TransportLeaseExpiredError(exc.detail) from exc
            raise TransportTrustError(
                f"offline profile verification failed ({exc.reason_code}): {exc.detail}"
            ) from exc

        revocation_payload = verify_revocation_list(
            self._signed_revocation_list,
            self._revocation_trusted_keys,
            now=now,
        )
        if self._runner_id in revocation_payload.revoked_runner_ids:
            raise TransportRevokedError(
                f"offline runner {self._runner_id!r} is listed in local revocation list"
            )
        if self._signed_profile.key_id in revocation_payload.revoked_key_ids:
            raise TransportRevokedError(
                f"profile signing key {self._signed_profile.key_id!r} is revoked"
            )

        effective_pack_keys: (
            Mapping[str, str | Ed25519PublicKey] | Sequence[str | Ed25519PublicKey]
        ) = (
            self._pack_trusted_keys
            if self._pack_trusted_keys is not None
            else (profile.control_plane.endpoint_key,)
        )

        verified: dict[str, WorkflowPack] = {}
        for signed_pack in self._signed_packs:
            pack_id = signed_pack.pack.pack_id
            if pack_id in revocation_payload.revoked_pack_ids:
                raise TransportRevokedError(
                    f"offline workflow pack {pack_id!r} is revoked"
                )
            if signed_pack.key_id in revocation_payload.revoked_key_ids:
                raise TransportRevokedError(
                    f"pack signing key {signed_pack.key_id!r} is revoked"
                )
            min_serial = (
                self._watermark_store.get_pack_min_serial(pack_id)
                if self._watermark_store is not None
                else 1
            )
            try:
                pack = verify_workflow_pack(
                    signed_pack,
                    effective_pack_keys,
                    min_serial=min_serial,
                    now=now,
                )
            except WorkflowPackVerificationError as exc:
                raise TransportTrustError(
                    f"offline pack verification failed ({exc.reason_code}): {exc.detail}"
                ) from exc
            verified[pack.pack_id] = pack

        self._profile = profile
        self._revocation_payload = revocation_payload
        self._verified_packs = verified
        return profile, revocation_payload

    def enqueue_local_job(self, job: RunnerJob) -> None:
        """Enqueue a local offline job (never touches the network)."""
        with self._lock:
            self._queue.append(job)

    def enroll(self, request: EnrollmentRequest) -> EnrollmentResponse:
        profile, _ = self._verify_local_authority()
        with self._lock:
            session_id = self._session_id or f"offline-sess-{uuid.uuid4().hex[:12]}"
            self._session_id = session_id
            token_digest = hashlib.sha256(
                f"{self._runner_id}:{session_id}:{request.runner_name}".encode("utf-8")
            ).hexdigest()
            return EnrollmentResponse(
                runner_id=self._runner_id,
                runner_session_id=session_id,
                runner_token=f"oar_{token_digest}",
                token_expires_at_iso=self._lease_expires_at_iso,
                transport_mode="offline_policy",
                organization_id=profile.branding.organization_name,
            )

    def poll_jobs(self, request: PollJobsRequest) -> tuple[RunnerJob, ...]:
        _, revocation_payload = self._verify_local_authority()
        with self._lock:
            leased: list[RunnerJob] = []
            while self._queue and len(leased) < request.max_jobs:
                candidate = self._queue.popleft()
                if (
                    candidate.pack_id is not None
                    and candidate.pack_id in revocation_payload.revoked_pack_ids
                ):
                    raise TransportRevokedError(
                        f"job pack {candidate.pack_id!r} is revoked"
                    )
                if (
                    candidate.pack_id is not None
                    and candidate.pack_id not in self._verified_packs
                ):
                    raise TransportTrustError(
                        f"job pack {candidate.pack_id!r} is not locally installed and verified"
                    )
                leased.append(candidate)
            return tuple(leased)

    def post_receipt(self, submission: ReceiptSubmission) -> ReceiptAck:
        self._verify_local_authority()
        now_iso = _format_iso_utc(self._clock())
        with self._lock:
            is_dup = submission.run_id in self._seen_run_ids
            if not is_dup:
                self._seen_run_ids.add(submission.run_id)
                self._receipts.append(submission)
                if self._receipt_log_path is not None:
                    self._receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self._receipt_log_path.open("a", encoding="utf-8") as handle:
                        handle.write(
                            json.dumps(
                                {
                                    "acknowledged_at_iso": now_iso,
                                    "receipt": submission.model_dump(mode="json"),
                                },
                                sort_keys=True,
                            )
                            + "\n"
                        )
            return ReceiptAck(
                run_id=submission.run_id,
                outcome=submission.outcome,
                accepted=True,
                duplicate=is_dup,
                acknowledged_at_iso=now_iso,
            )

    def check_revocation(
        self,
        *,
        runner_id: str,
        pack_id: str | None = None,
    ) -> RevocationStatus:
        now = self._clock().astimezone(timezone.utc)
        self._assert_lease_valid(now)
        revocation_payload = verify_revocation_list(
            self._signed_revocation_list,
            self._revocation_trusted_keys,
            now=now,
        )
        hits: list[str] = []
        if runner_id in revocation_payload.revoked_runner_ids:
            hits.append(runner_id)
        if pack_id is not None and pack_id in revocation_payload.revoked_pack_ids:
            hits.append(pack_id)
        return RevocationStatus(
            revoked=bool(hits),
            revoked_ids=tuple(hits),
            checked_at_iso=_format_iso_utc(now),
            reason="matched_local_revocation_list" if hits else "",
            lease_expires_at_iso=self._lease_expires_at_iso,
        )

    def heartbeat(self, request: HeartbeatRequest) -> HeartbeatResponse:
        now = self._clock().astimezone(timezone.utc)
        status = self.check_revocation(runner_id=request.runner_id)
        return HeartbeatResponse(
            runner_id=request.runner_id,
            runner_session_id=request.runner_session_id,
            acknowledged_at_iso=_format_iso_utc(now),
            next_poll_seconds=30,
            revoked=status.revoked,
        )

    def close(self) -> None:
        return None


__all__ = [
    "DirectControlPlaneTransport",
    "EnrollmentRequest",
    "EnrollmentResponse",
    "HeartbeatRequest",
    "HeartbeatResponse",
    "OfflineNetworkForbiddenError",
    "OfflinePolicyTransport",
    "OpenAdaptCloudTransport",
    "PollJobsRequest",
    "REVOCATION_LIST_DOMAIN",
    "REVOCATION_LIST_SCHEMA",
    "RUNNER_TRANSPORT_SCHEMA",
    "ReceiptAck",
    "ReceiptSubmission",
    "RevocationListPayload",
    "RevocationStatus",
    "RunnerJob",
    "RunnerTransport",
    "RunnerTransportError",
    "SignedRevocationList",
    "TransportAuthError",
    "TransportLeaseExpiredError",
    "TransportMode",
    "TransportRevokedError",
    "TransportTrustError",
    "receipt_callback_path",
    "sign_revocation_list",
    "verify_revocation_list",
]
