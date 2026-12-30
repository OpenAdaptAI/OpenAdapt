"""Stripped ``openadapt-runner`` artifact manifest and upgrade/rollback state gate.

Provides:
- ``RunnerArtifactManifest`` (``openadapt.runner-artifact/v1``): declares
  allowed runtime modules, explicitly forbidden modules (``pynput``,
  ``openadapt_capture.recorder``, authoring UI, keyhooks, etc.), and an
  optional separately verified vision module digest.
- ``verify_runner_artifact_tree(installed_modules, ...)``: enforces that a
  stripped runner installation contains zero forbidden modules, zero unlisted
  modules, and verifies any optional vision module digest/signature.
- ``snapshot_runner_state(...)`` and ``verify_upgrade_preserves_state(...)``:
  proves that active ``DispatchJournal`` holds, ``PackWatermarkStore``
  anti-rollback watermarks, and local revocations survive runner upgrades and
  rollbacks without silent loss or downgrade.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openadapt.dispatch_journal import ACTIVE_HOLD_PHASES, DispatchJournal
from openadapt.workflow_pack import PackWatermarkStore
from openadapt.workstation_profile import (
    canonical_json_bytes,
    decode_ed25519_public_key,
    parse_semver,
)

RUNNER_ARTIFACT_SCHEMA = "openadapt.runner-artifact/v1"
RUNNER_ARTIFACT_DOMAIN = b"openadapt.runner-artifact.v1|"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MODULE_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*$")

DEFAULT_ALLOWED_RUNNER_MODULES: tuple[str, ...] = (
    "openadapt.capability_actuators",
    "openadapt.capability_runtime",
    "openadapt.collection_disposition",
    "openadapt.desktop_native_adapter",
    "openadapt.device_grant",
    "openadapt.dialog_guard",
    "openadapt.dispatch_journal",
    "openadapt.extract_snapshot_adapter",
    "openadapt.flow_governance_shell",
    "openadapt.local_control_transport",
    "openadapt.native_surface_drivers",
    "openadapt.runner_cli",
    "openadapt.runner_manifest",
    "openadapt.runner_transport",
    "openadapt.staged_cart",
    "openadapt.surface_drivers",
    "openadapt.workflow_pack",
    "openadapt.workflow_pack_executor",
    "openadapt.workflow_pack_steps",
    "openadapt.workstation_control",
    "openadapt.workstation_guard",
    "openadapt.workstation_profile",
    "openadapt.wrap_sdk",
    "openadapt_desktop.governed_dispatch",
    "openadapt_desktop.hosted_runner",
    "openadapt_flow.recorder",
    "openadapt_flow.runtime",
)

# Narrowed recorder ban: explicitly forbids openadapt_capture.recorder,
# openadapt.recorder, and pynput without accidentally banning
# openadapt_flow.recorder when required by the Flow runtime.
DEFAULT_FORBIDDEN_RUNNER_MODULES: tuple[str, ...] = (
    "pynput",
    "openadapt_capture",
    "openadapt_capture.recorder",
    "openadapt.recorder",
    "openadapt_desktop.authoring",
    "openadapt_desktop.authoring_ui",
    "openadapt_desktop.capture_watcher",
    "openadapt_desktop.keyhooks",
    "authoring_ui",
    "keyhooks",
)


class RunnerManifestError(ValueError):
    """Raised when runner artifact manifest verification fails."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class OptionalVisionModule(BaseModel):
    """Separately verified optional vision module pinned by SHA-256 digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module_name: str
    version: str
    sha256: str
    key_id: str | None = None
    signature_b64: str | None = None

    @field_validator("module_name")
    @classmethod
    def _valid_module(cls, value: str) -> str:
        if _MODULE_RE.match(value) is None:
            raise ValueError(f"invalid module_name: {value!r}")
        return value

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str) -> str:
        parse_semver(value)
        return value

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if _SHA256_RE.match(normalized) is None:
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return normalized


class RunnerArtifactManifest(BaseModel):
    """Signed manifest for a stripped ``openadapt-runner`` distribution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["openadapt.runner-artifact/v1"] = RUNNER_ARTIFACT_SCHEMA
    runner_version: str
    allowed_modules: tuple[str, ...] = DEFAULT_ALLOWED_RUNNER_MODULES
    forbidden_modules: tuple[str, ...] = DEFAULT_FORBIDDEN_RUNNER_MODULES
    optional_vision_module: OptionalVisionModule | None = None

    @field_validator("runner_version")
    @classmethod
    def _valid_runner_version(cls, value: str) -> str:
        parse_semver(value)
        return value

    @field_validator("allowed_modules", "forbidden_modules")
    @classmethod
    def _valid_module_list(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            if _MODULE_RE.match(item) is None:
                raise ValueError(f"invalid module identifier: {item!r}")
        return values


class SignedRunnerArtifactManifest(BaseModel):
    """Ed25519-signed envelope for ``RunnerArtifactManifest``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: RunnerArtifactManifest
    key_id: str = Field(min_length=1, max_length=128)
    signature_b64: str = Field(min_length=1, max_length=256)


class ArtifactVerificationReport(BaseModel):
    """Structured outcome of ``verify_runner_artifact_tree``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    admitted: bool
    reason_code: str
    forbidden_found: tuple[str, ...] = ()
    unlisted_found: tuple[str, ...] = ()
    vision_module_present: bool = False
    vision_module_digest_matched: bool = False
    violations: tuple[str, ...] = ()


class RunnerStateSnapshot(BaseModel):
    """Pre-upgrade/pre-rollback snapshot of durable runner safety state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    active_hold_operation_ids: tuple[str, ...] = ()
    watermarks: dict[str, int] = Field(default_factory=dict)
    revoked_ids: tuple[str, ...] = ()


class UpgradeStatePreservationReport(BaseModel):
    """Structured outcome of ``verify_upgrade_preserves_state``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preserved: bool
    reason_code: str
    missing_hold_ids: tuple[str, ...] = ()
    downgraded_watermarks: tuple[str, ...] = ()
    missing_revoked_ids: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()


def sign_runner_manifest(
    manifest: RunnerArtifactManifest,
    private_key: Ed25519PrivateKey,
    *,
    key_id: str,
) -> SignedRunnerArtifactManifest:
    """Sign a ``RunnerArtifactManifest`` with domain-separated Ed25519."""
    message = RUNNER_ARTIFACT_DOMAIN + canonical_json_bytes(
        manifest.model_dump(mode="json")
    )
    signature = private_key.sign(message)
    return SignedRunnerArtifactManifest(
        manifest=manifest,
        key_id=key_id,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_runner_manifest(
    signed: SignedRunnerArtifactManifest,
    trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
) -> RunnerArtifactManifest:
    """Verify the Ed25519 signature on a ``SignedRunnerArtifactManifest``."""
    try:
        sig_bytes = base64.b64decode(
            signed.signature_b64.encode("ascii"), validate=True
        )
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise RunnerManifestError(
            "invalid_signature", "signature_b64 is not valid base64"
        ) from exc
    if len(sig_bytes) != 64:
        raise RunnerManifestError(
            "invalid_signature", "Ed25519 signature must be 64 bytes"
        )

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
        raise RunnerManifestError(
            "unknown_key_id",
            f"no trusted key matches manifest key_id={signed.key_id!r}",
        )

    message = RUNNER_ARTIFACT_DOMAIN + canonical_json_bytes(
        signed.manifest.model_dump(mode="json")
    )
    for key in candidates:
        try:
            key.verify(sig_bytes, message)
            return signed.manifest
        except InvalidSignature:
            continue
    raise RunnerManifestError(
        "invalid_signature", "runner manifest Ed25519 signature verification failed"
    )


def _module_matches(installed: str, rule: str) -> bool:
    return installed == rule or installed.startswith(f"{rule}.")


def verify_runner_artifact_tree(
    installed_modules: Collection[str],
    manifest: RunnerArtifactManifest | None = None,
    *,
    vision_module_bytes: bytes | None = None,
    vision_trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey]
    | None = None,
) -> ArtifactVerificationReport:
    """Verify an installed runner module tree against ``RunnerArtifactManifest``."""
    active_manifest = manifest or RunnerArtifactManifest(runner_version="1.0.0")
    normalized_installed = sorted({m.strip() for m in installed_modules if m.strip()})

    forbidden_found: list[str] = []
    unlisted_found: list[str] = []
    violations: list[str] = []

    vision_spec = active_manifest.optional_vision_module
    vision_present = False
    vision_digest_matched = False

    for mod in normalized_installed:
        if any(
            _module_matches(mod, rule) for rule in active_manifest.forbidden_modules
        ):
            forbidden_found.append(mod)
            violations.append(f"forbidden_module:{mod}")
            continue
        if vision_spec is not None and _module_matches(mod, vision_spec.module_name):
            vision_present = True
            continue
        if not any(
            _module_matches(mod, rule) for rule in active_manifest.allowed_modules
        ):
            unlisted_found.append(mod)
            violations.append(f"unlisted_module:{mod}")

    if vision_present and vision_spec is not None:
        if vision_module_bytes is None:
            violations.append("vision_module_bytes_missing")
        else:
            actual_sha = hashlib.sha256(vision_module_bytes).hexdigest()
            if actual_sha != vision_spec.sha256:
                violations.append(
                    f"vision_module_digest_mismatch:{actual_sha}!={vision_spec.sha256}"
                )
            else:
                vision_digest_matched = True
                if vision_spec.signature_b64 is not None:
                    if vision_trusted_keys is None:
                        violations.append("vision_module_trusted_keys_missing")
                        vision_digest_matched = False
                    else:
                        sig_ok = _verify_vision_signature(
                            vision_spec, vision_module_bytes, vision_trusted_keys
                        )
                        if not sig_ok:
                            violations.append("vision_module_signature_invalid")
                            vision_digest_matched = False

    admitted = len(violations) == 0
    reason_code = "artifact_admitted" if admitted else violations[0].split(":", 1)[0]
    return ArtifactVerificationReport(
        admitted=admitted,
        reason_code=reason_code,
        forbidden_found=tuple(forbidden_found),
        unlisted_found=tuple(unlisted_found),
        vision_module_present=vision_present,
        vision_module_digest_matched=vision_digest_matched,
        violations=tuple(violations),
    )


def _verify_vision_signature(
    vision_spec: OptionalVisionModule,
    module_bytes: bytes,
    trusted_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
) -> bool:
    if vision_spec.signature_b64 is None:
        return False
    try:
        sig_bytes = base64.b64decode(
            vision_spec.signature_b64.encode("ascii"), validate=True
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False
    if len(sig_bytes) != 64:
        return False
    candidates: list[Ed25519PublicKey] = []
    if isinstance(trusted_keys, Mapping):
        if vision_spec.key_id is not None and vision_spec.key_id in trusted_keys:
            raw_key = trusted_keys[vision_spec.key_id]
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
    for key in candidates:
        try:
            key.verify(sig_bytes, module_bytes)
            return True
        except InvalidSignature:
            continue
    return False


def _read_all_watermarks(watermark_path: Path) -> dict[str, int]:
    if not watermark_path.exists():
        return {}
    conn = sqlite3.connect(str(watermark_path))
    try:
        rows = conn.execute(
            "SELECT kind, item_id, max_serial FROM pack_watermarks"
        ).fetchall()
    finally:
        conn.close()
    return {f"{row[0]}:{row[1]}": int(row[2]) for row in rows}


def _read_revoked_ids(revocations_path: Path | None) -> tuple[str, ...]:
    if revocations_path is None or not revocations_path.exists():
        return ()
    raw = json.loads(revocations_path.read_text(encoding="utf-8"))
    if isinstance(raw, Mapping):
        payload = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else raw
        ids: set[str] = set()
        for field_name in (
            "revoked_runner_ids",
            "revoked_pack_ids",
            "revoked_key_ids",
            "revoked_ids",
        ):
            entries = payload.get(field_name)
            if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
                ids.update(str(item) for item in entries)
        return tuple(sorted(ids))
    return ()


def _read_active_hold_ids(journal_path: Path) -> set[str]:
    if not journal_path.exists():
        return set()
    # Open via DispatchJournal first to verify schema integrity.
    with DispatchJournal(journal_path):
        pass
    phases = tuple(phase.value for phase in ACTIVE_HOLD_PHASES)
    placeholders = ", ".join("?" for _ in phases)
    conn = sqlite3.connect(str(journal_path))
    try:
        rows = conn.execute(
            f"SELECT operation_id FROM dispatch_journal WHERE phase IN ({placeholders})",
            phases,
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


def snapshot_runner_state(
    journal_path: str | Path,
    watermark_path: str | Path,
    *,
    revocations_path: str | Path | None = None,
) -> RunnerStateSnapshot:
    """Capture a pre-upgrade/pre-rollback snapshot of holds, watermarks, and revocations."""
    jpath = Path(journal_path)
    wpath = Path(watermark_path)
    rpath = Path(revocations_path) if revocations_path is not None else None

    active_holds = sorted(_read_active_hold_ids(jpath))
    watermarks = _read_all_watermarks(wpath)
    revoked_ids = _read_revoked_ids(rpath)
    return RunnerStateSnapshot(
        active_hold_operation_ids=tuple(active_holds),
        watermarks=watermarks,
        revoked_ids=revoked_ids,
    )


def verify_upgrade_preserves_state(
    journal_path: str | Path,
    watermark_path: str | Path,
    *,
    expected_snapshot: RunnerStateSnapshot | None = None,
    revocations_path: str | Path | None = None,
    expected_active_hold_ids: Collection[str] = (),
    expected_watermarks: Mapping[str, int] | None = None,
    expected_revoked_ids: Collection[str] = (),
) -> UpgradeStatePreservationReport:
    """Verify holds, anti-rollback watermarks, and revocations survived upgrade/rollback."""
    jpath = Path(journal_path)
    wpath = Path(watermark_path)
    rpath = Path(revocations_path) if revocations_path is not None else None

    req_holds = set(expected_active_hold_ids)
    req_watermarks: dict[str, int] = dict(expected_watermarks or {})
    req_revoked = set(expected_revoked_ids)
    if expected_snapshot is not None:
        req_holds.update(expected_snapshot.active_hold_operation_ids)
        for key, serial in expected_snapshot.watermarks.items():
            req_watermarks[key] = max(req_watermarks.get(key, 0), int(serial))
        req_revoked.update(expected_snapshot.revoked_ids)

    violations: list[str] = []
    missing_holds: list[str] = []
    downgraded_watermarks: list[str] = []
    missing_revoked: list[str] = []

    if not jpath.exists():
        violations.append("dispatch_journal_missing")
        missing_holds.extend(sorted(req_holds))
    else:
        live_holds = _read_active_hold_ids(jpath)
        for op_id in sorted(req_holds):
            if op_id not in live_holds:
                missing_holds.append(op_id)
                violations.append(f"active_hold_lost:{op_id}")

    if not wpath.exists():
        violations.append("watermark_store_missing")
        downgraded_watermarks.extend(sorted(req_watermarks))
    else:
        # Ensure PackWatermarkStore can still open and read every expected watermark.
        with PackWatermarkStore(wpath) as store:
            for key, min_serial in sorted(req_watermarks.items()):
                if ":" not in key:
                    violations.append(f"invalid_watermark_key:{key}")
                    downgraded_watermarks.append(key)
                    continue
                kind, item_id = key.split(":", 1)
                live_serial = store.get_min_serial(kind, item_id, default=1)
                if live_serial < min_serial:
                    downgraded_watermarks.append(key)
                    violations.append(
                        f"watermark_downgraded:{key}:{live_serial}<{min_serial}"
                    )

    if req_revoked:
        live_revoked = set(_read_revoked_ids(rpath))
        for item_id in sorted(req_revoked):
            if item_id not in live_revoked:
                missing_revoked.append(item_id)
                violations.append(f"revocation_lost:{item_id}")

    preserved = len(violations) == 0
    reason_code = "state_preserved" if preserved else violations[0].split(":", 1)[0]
    return UpgradeStatePreservationReport(
        preserved=preserved,
        reason_code=reason_code,
        missing_hold_ids=tuple(missing_holds),
        downgraded_watermarks=tuple(downgraded_watermarks),
        missing_revoked_ids=tuple(missing_revoked),
        violations=tuple(violations),
    )


__all__ = [
    "ArtifactVerificationReport",
    "DEFAULT_ALLOWED_RUNNER_MODULES",
    "DEFAULT_FORBIDDEN_RUNNER_MODULES",
    "OptionalVisionModule",
    "RUNNER_ARTIFACT_DOMAIN",
    "RUNNER_ARTIFACT_SCHEMA",
    "RunnerArtifactManifest",
    "RunnerManifestError",
    "RunnerStateSnapshot",
    "SignedRunnerArtifactManifest",
    "UpgradeStatePreservationReport",
    "sign_runner_manifest",
    "snapshot_runner_state",
    "verify_runner_artifact_tree",
    "verify_runner_manifest",
    "verify_upgrade_preserves_state",
]
