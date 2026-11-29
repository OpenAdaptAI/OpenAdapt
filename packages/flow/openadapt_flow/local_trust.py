"""Local trust-root and qualification certificate verification for run_gate.

Validates customer-owned Ed25519 trust roots created by ``openadapt trust init``
(schema ``openadapt.trust-key/v1``) and local qualification certificates
(schema ``openadapt.local-qualification/v1``) without importing top-level
``openadapt`` or any vision dependency.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

TRUST_METADATA_SCHEMA = "openadapt.trust-key/v1"
LOCAL_QUALIFICATION_SCHEMA = "openadapt.local-qualification/v1"
TRUST_METADATA_FILENAME = "trust.json"
TRUST_PUBLIC_KEY_FILENAME = "ed25519.pub.pem"
TRUST_PRIVATE_KEY_FILENAME = "ed25519.key.pem"
DEFAULT_LOCAL_QUALIFICATION_FILENAME = "local_qualification.json"
TRUST_DIR_ENV = "OPENADAPT_TRUST_DIR"

#: How far a certificate's ``generated_at`` may sit ahead of the verifier clock.
MAX_CLOCK_SKEW_SECONDS = 300
#: Upper bound on a certificate lifetime given as ``valid_for_seconds``.
MAX_VALID_FOR_SECONDS = 86400 * 366 * 10

__all__ = [
    "DEFAULT_LOCAL_QUALIFICATION_FILENAME",
    "LOCAL_QUALIFICATION_SCHEMA",
    "LocalQualificationCertStatus",
    "LocalTrustRoot",
    "MAX_CLOCK_SKEW_SECONDS",
    "TRUST_DIR_ENV",
    "TRUST_METADATA_FILENAME",
    "TRUST_METADATA_SCHEMA",
    "TRUST_PRIVATE_KEY_FILENAME",
    "TRUST_PUBLIC_KEY_FILENAME",
    "canonical_json_bytes",
    "configured_trust_dir",
    "load_local_trust_root",
    "sign_local_qualification_certificate",
    "verify_local_qualification_certificate",
]


@dataclass(frozen=True)
class LocalTrustRoot:
    """Verified customer-owned Ed25519 trust root loaded from a trust directory."""

    key_dir: Path
    key_id: str
    fingerprint_sha256: str
    public_key_b64: str
    public_key: Ed25519PublicKey
    owner: str


@dataclass(frozen=True)
class LocalQualificationCertStatus:
    """Outcome of validating a local trust root and qualification certificate."""

    admitted: bool
    detail: str
    key_id: Optional[str] = None
    payload_sha256: Optional[str] = None
    expires_at: Optional[str] = None


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` deterministically as UTF-8 JSON bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_key_identity(public_key: Ed25519PublicKey) -> tuple[str, str, str]:
    raw_pub = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fingerprint = hashlib.sha256(raw_pub).hexdigest()
    key_id = f"ed25519:{fingerprint[:16]}"
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")
    return fingerprint, key_id, pub_b64


def _is_within_dir(candidate: Path, container: Path) -> bool:
    cand_resolved = candidate.expanduser().resolve(strict=False)
    cont_resolved = container.expanduser().resolve(strict=False)
    if cand_resolved == cont_resolved:
        return True
    return cont_resolved in cand_resolved.parents


def _parse_utc_timestamp(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def configured_trust_dir(
    trust_dir: Optional[Path | str] = None,
) -> Optional[Path | str]:
    """Return the explicit ``trust_dir``, else ``$OPENADAPT_TRUST_DIR``, else None.

    A configured trust root, by either route, makes a local qualification
    certificate mandatory at the run gate.
    """
    if trust_dir is not None and str(trust_dir).strip():
        return trust_dir
    env_trust = os.environ.get(TRUST_DIR_ENV)
    if env_trust and env_trust.strip():
        return env_trust
    return None


def load_local_trust_root(
    trust_dir: Path | str,
    *,
    bundle_dir: Optional[Path | str] = None,
) -> tuple[Optional[LocalTrustRoot], Optional[str]]:
    """Load and validate an ``openadapt.trust-key/v1`` trust root directory."""
    root_path = Path(trust_dir).expanduser().resolve(strict=False)
    if not root_path.is_dir():
        return None, f"trust directory does not exist: {root_path}"

    if bundle_dir is not None and _is_within_dir(root_path, Path(bundle_dir)):
        return (
            None,
            f"trust directory {root_path} sits inside mutable bundle directory; "
            "move trust keys to a user-level directory outside the bundle",
        )

    meta_path = root_path / TRUST_METADATA_FILENAME
    pub_path = root_path / TRUST_PUBLIC_KEY_FILENAME
    if not meta_path.is_file():
        return None, f"trust metadata missing at {meta_path}"
    if not pub_path.is_file():
        return None, f"trust public key missing at {pub_path}"

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"malformed trust metadata at {meta_path}: {exc}"

    if not isinstance(meta, dict):
        return None, f"trust metadata at {meta_path} must be a JSON object"
    if meta.get("schema") != TRUST_METADATA_SCHEMA:
        return (
            None,
            f"unsupported trust metadata schema {meta.get('schema')!r}; "
            f"expected {TRUST_METADATA_SCHEMA!r}",
        )
    if meta.get("algorithm") != "Ed25519":
        return (
            None,
            f"unsupported trust key algorithm {meta.get('algorithm')!r}; expected 'Ed25519'",
        )

    try:
        loaded_key = serialization.load_pem_public_key(pub_path.read_bytes())
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
        return None, f"could not parse trust public key at {pub_path}: {exc}"

    if not isinstance(loaded_key, Ed25519PublicKey):
        return None, f"trust public key at {pub_path} is not an Ed25519 public key"

    fingerprint, key_id, pub_b64 = _compute_key_identity(loaded_key)
    claimed_fp = meta.get("fingerprint_sha256")
    claimed_kid = meta.get("key_id")
    if claimed_fp != fingerprint or claimed_kid != key_id:
        return (
            None,
            "trust metadata key_id/fingerprint does not match ed25519.pub.pem",
        )

    claimed_pub_b64 = meta.get("public_key_b64")
    if claimed_pub_b64 is not None and claimed_pub_b64 != pub_b64:
        return None, "trust metadata public_key_b64 does not match ed25519.pub.pem"

    owner = str(meta.get("owner") or "customer")
    return (
        LocalTrustRoot(
            key_dir=root_path,
            key_id=key_id,
            fingerprint_sha256=fingerprint,
            public_key_b64=pub_b64,
            public_key=loaded_key,
            owner=owner,
        ),
        None,
    )


def sign_local_qualification_certificate(
    report_payload: Mapping[str, Any],
    *,
    trust_dir: Optional[Path | str] = None,
    private_key: Optional[Ed25519PrivateKey] = None,
    workflow_name: Optional[str] = None,
    bundle_content_digest: Optional[str] = None,
    expires_at: Optional[str] = None,
    valid_for_seconds: int = 86400 * 30,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Attach bundle binding, expiry and an Ed25519 signature to a local qualification cert.

    ``bundle_content_digest`` (the sealed manifest's content digest) is
    required: a certificate that does not name the exact bundle content it
    qualified can never be verified.
    """
    if not isinstance(bundle_content_digest, str) or not bundle_content_digest:
        raise ValueError(
            "bundle_content_digest (the sealed manifest content digest) is required"
        )
    signing_key = private_key
    if signing_key is None:
        if trust_dir is None:
            raise ValueError("either trust_dir or private_key must be provided")
        priv_path = Path(trust_dir).expanduser().resolve(strict=False) / (
            TRUST_PRIVATE_KEY_FILENAME
        )
        if not priv_path.is_file():
            raise FileNotFoundError(f"private key file not found: {priv_path}")
        loaded = serialization.load_pem_private_key(
            priv_path.read_bytes(), password=None
        )
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError(f"key at {priv_path} is not an Ed25519 private key")
        signing_key = loaded

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    unsigned: dict[str, Any] = {
        k: v for k, v in report_payload.items() if k != "signature"
    }
    unsigned.setdefault("schema", LOCAL_QUALIFICATION_SCHEMA)
    if workflow_name is not None:
        unsigned["workflow_name"] = workflow_name
    unsigned["bundle_content_digest"] = bundle_content_digest
    if not unsigned.get("generated_at"):
        unsigned["generated_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    if expires_at is not None:
        unsigned["expires_at"] = expires_at
    elif not unsigned.get("expires_at"):
        exp_dt = now_utc + timedelta(seconds=valid_for_seconds)
        unsigned["expires_at"] = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    canonical = canonical_json_bytes(unsigned)
    payload_sha256 = hashlib.sha256(canonical).hexdigest()
    sig_bytes = signing_key.sign(canonical)
    fingerprint, key_id, pub_b64 = _compute_key_identity(signing_key.public_key())

    cert = dict(unsigned)
    cert["signature"] = {
        "algorithm": "Ed25519",
        "key_id": key_id,
        "fingerprint_sha256": fingerprint,
        "public_key_b64": pub_b64,
        "payload_sha256": payload_sha256,
        "signature_b64": base64.b64encode(sig_bytes).decode("ascii"),
    }
    return cert


def _load_cert_document(
    cert_source: Path | str | Mapping[str, Any],
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    if isinstance(cert_source, Mapping):
        return dict(cert_source), None
    cert_path = Path(cert_source).expanduser()
    if not cert_path.is_file():
        return None, f"local qualification certificate not found: {cert_path}"
    try:
        parsed = json.loads(cert_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"malformed local qualification certificate at {cert_path}: {exc}"
    if not isinstance(parsed, dict):
        return (
            None,
            f"local qualification certificate at {cert_path} must be a JSON object",
        )
    return parsed, None


def _resolve_cert_expiry(
    cert: Mapping[str, Any],
) -> tuple[Optional[datetime], Optional[str], Optional[str]]:
    raw_expires = cert.get("expires_at")
    if raw_expires is not None:
        parsed_exp = _parse_utc_timestamp(raw_expires)
        if parsed_exp is None:
            return (
                None,
                None,
                "certificate expires_at is not a valid timezone-aware ISO-8601 timestamp",
            )
        return parsed_exp, str(raw_expires), None

    raw_gen = cert.get("generated_at")
    raw_ttl = cert.get("valid_for_seconds", cert.get("ttl_seconds"))
    if (
        raw_gen is not None
        and isinstance(raw_ttl, (int, float))
        and not isinstance(raw_ttl, bool)
    ):
        if not math.isfinite(raw_ttl) or raw_ttl <= 0:
            return (
                None,
                None,
                "certificate ttl/valid_for_seconds must be a finite positive number",
            )
        if raw_ttl > MAX_VALID_FOR_SECONDS:
            return (
                None,
                None,
                "certificate ttl/valid_for_seconds exceeds the maximum lifetime",
            )
        parsed_gen = _parse_utc_timestamp(raw_gen)
        if parsed_gen is None:
            return (
                None,
                None,
                "certificate generated_at is not a valid timezone-aware ISO-8601 timestamp",
            )
        try:
            computed = parsed_gen + timedelta(seconds=float(raw_ttl))
        except (OverflowError, ValueError, TypeError):
            return None, None, "certificate ttl/valid_for_seconds is out of range"
        return computed, computed.strftime("%Y-%m-%dT%H:%M:%SZ"), None

    return None, None, "certificate is missing required expires_at timestamp"


def verify_local_qualification_certificate(
    cert_source: Path | str | Mapping[str, Any],
    *,
    trust_dir: Optional[Path | str],
    workflow_name: str,
    bundle_dir: Path | str,
    bundle_content_digest: Optional[str] = None,
    now: Optional[datetime] = None,
) -> LocalQualificationCertStatus:
    """Validate an ``openadapt.local-qualification/v1`` certificate against a trust root.

    Checks schema, qualified status, the ``checks`` list, the exact sealed
    bundle content digest (and workflow name when the certificate names one),
    issue time and expiry, trust-root key binding, payload SHA-256 digest, and
    the Ed25519 signature. A malformed certificate is refused, never raised.
    """
    try:
        return _verify_local_qualification_certificate(
            cert_source,
            trust_dir=trust_dir,
            workflow_name=workflow_name,
            bundle_dir=bundle_dir,
            bundle_content_digest=bundle_content_digest,
            now=now,
        )
    except (OverflowError, ValueError, TypeError) as exc:
        return LocalQualificationCertStatus(
            admitted=False,
            detail=(
                "malformed local qualification certificate "
                f"({type(exc).__name__}); refusing"
            ),
        )


def _verify_local_qualification_certificate(
    cert_source: Path | str | Mapping[str, Any],
    *,
    trust_dir: Optional[Path | str],
    workflow_name: str,
    bundle_dir: Path | str,
    bundle_content_digest: Optional[str],
    now: Optional[datetime],
) -> LocalQualificationCertStatus:
    resolved_trust_dir = configured_trust_dir(trust_dir)
    if resolved_trust_dir is None:
        return LocalQualificationCertStatus(
            admitted=False,
            detail="no trust_dir configured for local qualification certificate verification",
        )

    trust_root, trust_err = load_local_trust_root(
        resolved_trust_dir, bundle_dir=bundle_dir
    )
    if trust_err is not None or trust_root is None:
        return LocalQualificationCertStatus(
            admitted=False,
            detail=f"trust root invalid: {trust_err}",
        )

    def refuse(detail: str) -> LocalQualificationCertStatus:
        return LocalQualificationCertStatus(
            admitted=False, detail=detail, key_id=trust_root.key_id
        )

    cert, load_err = _load_cert_document(cert_source)
    if load_err is not None or cert is None:
        return refuse(load_err or "could not load local qualification certificate")

    if cert.get("schema") != LOCAL_QUALIFICATION_SCHEMA:
        return refuse(
            f"unsupported local qualification schema {cert.get('schema')!r}; "
            f"expected {LOCAL_QUALIFICATION_SCHEMA!r}"
        )

    if cert.get("qualified") is not True:
        return refuse("local qualification certificate reports qualified=False")

    raw_items = cert.get("checks")
    if not isinstance(raw_items, list):
        return refuse("local qualification certificate 'checks' must be a list")
    for entry in raw_items:
        if not isinstance(entry, dict) or entry.get("passed") is not True:
            item_name = entry.get("name") if isinstance(entry, dict) else "<invalid>"
            return refuse(
                f"local qualification certificate contains failed item {item_name!r}"
            )

    if not bundle_content_digest:
        return refuse(
            "workflow has no sealed manifest content digest; a local "
            "qualification certificate can only admit a sealed bundle"
        )
    cert_digest = cert.get("bundle_content_digest")
    if not isinstance(cert_digest, str) or not cert_digest:
        return refuse(
            "certificate does not bind a bundle_content_digest; it cannot "
            "admit any bundle"
        )
    if cert_digest != bundle_content_digest:
        return refuse(
            f"certificate bundle digest {cert_digest[:16]}... does not match "
            f"workflow digest {bundle_content_digest[:16]}..."
        )

    cert_workflow = cert.get("workflow_name")
    if cert_workflow is not None and cert_workflow != workflow_name:
        return refuse(
            f"certificate workflow_name {cert_workflow!r} does not match "
            f"workflow {workflow_name!r}"
        )

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if cert.get("generated_at") is not None:
        generated_dt = _parse_utc_timestamp(cert.get("generated_at"))
        if generated_dt is None:
            return LocalQualificationCertStatus(
                admitted=False,
                detail="certificate generated_at is not a valid timezone-aware ISO-8601 timestamp",
                key_id=trust_root.key_id,
            )
    else:
        generated_dt = None

    expires_dt, expires_str, exp_err = _resolve_cert_expiry(cert)
    if exp_err is not None or expires_dt is None:
        return LocalQualificationCertStatus(
            admitted=False,
            detail=exp_err or "certificate expiry is invalid",
            key_id=trust_root.key_id,
        )
    if generated_dt is not None and generated_dt > now_utc + timedelta(
        seconds=MAX_CLOCK_SKEW_SECONDS
    ):
        return LocalQualificationCertStatus(
            admitted=False,
            detail=(
                "certificate generated_at lies in the future beyond the "
                f"{MAX_CLOCK_SKEW_SECONDS}s clock skew allowance"
            ),
            key_id=trust_root.key_id,
        )
    if generated_dt is not None and expires_dt <= generated_dt:
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate expires_at must be later than generated_at",
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )
    if now_utc >= expires_dt:
        return LocalQualificationCertStatus(
            admitted=False,
            detail=f"local qualification certificate expired at {expires_str}",
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )

    sig_block = cert.get("signature")
    if not isinstance(sig_block, dict):
        return LocalQualificationCertStatus(
            admitted=False,
            detail="local qualification certificate is unsigned (missing signature block)",
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )
    if sig_block.get("algorithm") != "Ed25519":
        return LocalQualificationCertStatus(
            admitted=False,
            detail=f"unsupported certificate signature algorithm {sig_block.get('algorithm')!r}",
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )
    if (
        sig_block.get("key_id") != trust_root.key_id
        or sig_block.get("fingerprint_sha256") != trust_root.fingerprint_sha256
    ):
        return LocalQualificationCertStatus(
            admitted=False,
            detail=(
                f"certificate signing key {sig_block.get('key_id')!r} does not match "
                f"trusted key {trust_root.key_id!r}"
            ),
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )
    claimed_pub_b64 = sig_block.get("public_key_b64")
    if claimed_pub_b64 is not None and claimed_pub_b64 != trust_root.public_key_b64:
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate public_key_b64 does not match trusted public key",
            key_id=trust_root.key_id,
            expires_at=expires_str,
        )

    unsigned = {k: v for k, v in cert.items() if k != "signature"}
    canonical = canonical_json_bytes(unsigned)
    computed_sha256 = hashlib.sha256(canonical).hexdigest()
    claimed_payload_sha = sig_block.get("payload_sha256")
    if claimed_payload_sha is not None and claimed_payload_sha != computed_sha256:
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate payload_sha256 digest mismatch (tampered payload)",
            key_id=trust_root.key_id,
            payload_sha256=computed_sha256,
            expires_at=expires_str,
        )

    sig_b64 = sig_block.get("signature_b64")
    if not isinstance(sig_b64, str) or not sig_b64.strip():
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate signature_b64 is missing",
            key_id=trust_root.key_id,
            payload_sha256=computed_sha256,
            expires_at=expires_str,
        )

    try:
        sig_bytes = base64.b64decode(sig_b64, validate=True)
    except (ValueError, binascii.Error):
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate signature_b64 is not valid base64",
            key_id=trust_root.key_id,
            payload_sha256=computed_sha256,
            expires_at=expires_str,
        )

    try:
        trust_root.public_key.verify(sig_bytes, canonical)
    except InvalidSignature:
        return LocalQualificationCertStatus(
            admitted=False,
            detail="certificate Ed25519 signature invalid (tampered certificate or wrong key)",
            key_id=trust_root.key_id,
            payload_sha256=computed_sha256,
            expires_at=expires_str,
        )

    return LocalQualificationCertStatus(
        admitted=True,
        detail=(
            f"signed {LOCAL_QUALIFICATION_SCHEMA} certificate valid for {workflow_name!r} "
            f"(key {trust_root.key_id}, expires {expires_str})"
        ),
        key_id=trust_root.key_id,
        payload_sha256=computed_sha256,
        expires_at=expires_str,
    )
