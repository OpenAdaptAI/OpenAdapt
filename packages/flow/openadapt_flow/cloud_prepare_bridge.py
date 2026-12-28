"""Opt-in zero-PHI bridge between local FormHaltItem halts and Cloud Prepare.

Converts live local ``FormHaltItem`` halts into zero-PHI ``PrepareCard`` JSON
payloads for ``POST /api/prepare``, polls ``GET /api/prepare?card_id=<id>`` for
the operator resolution and converts it back into a ``HumanResolutionInput``
(with optional durable submission to ``BoundDecisionStore``).

What counts as authority
------------------------
Only an RFC 8032 Ed25519 signature that verifies against a public key the
caller already trusts is authority to act. :func:`verify_signed_prepare_resolution`
checks it, then the card, organization, role, expiry and one-time use. A
SHA-256 digest proves only that a record was not edited after it was hashed;
anyone can compute one. A record with a digest and no signature is
informational: :func:`prepare_resolution_to_human_input` returns it with
``actor_role="unverified_cloud_record"`` and refuses it outright when
``require_signature=True`` or when a decision is being stored.

Signed bytes (``prepare_signoff_v1``)
-------------------------------------
Cloud signs ``PREPARE_SIGNOFF_DOMAIN`` + canonical JSON of a fixed field set
(:data:`SIGNED_REQUIRED_FIELDS` and :data:`SIGNED_OPTIONAL_FIELDS`). The
signature, key id, embedded public key, digest and preview fields are added
afterwards and are not part of the message. Canonical JSON here is: object
keys sorted by Unicode code point, no whitespace, strings as UTF-8 with
JSON's short escapes, integers only. Floats, non-string keys and unpaired
surrogates have no portable encoding and are refused.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from openadapt_flow.copilot_bridge import (
    is_secret_key_name,
    is_secret_selector,
)
from openadapt_flow.copilot_protocol import (
    BoundDecisionStore,
    CopilotBoundDecision,
    CopilotRunBinding,
    FormHaltItem,
    FormHaltKind,
    HumanDecisionAction,
    HumanResolutionInput,
)
from openadapt_flow.single_use import SingleUseLedger

_RAW_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_RAW_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RAW_PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")
_RAW_SECRET_RE = re.compile(
    r"(?:"
    r"\bBearer\s+\S+"
    r"|\bgh[pousr]_[A-Za-z0-9_]{16,}\b"
    r"|\bsk-[A-Za-z0-9_\-]{16,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"
    r"|\beyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b"
    r")",
    re.I,
)

#: Domain prefix of the signed message, so a sign-off signature can't be
#: replayed as another message type. Ends in a NUL byte.
PREPARE_SIGNOFF_DOMAIN = "openadapt.prepare-signoff/v1\x00"
PREPARE_SIGNOFF_SCHEMA = "prepare_signoff_v1"
PREPARE_SIGNATURE_SCHEME = "ed25519+sha256"
PREPARE_ORG_ROLES = ("owner", "admin", "member")
#: The longest life Cloud gives an approval; a longer one is refused.
PREPARE_APPROVAL_MAX_TTL_SECONDS = 24 * 60 * 60

#: Signed fields that are always part of the message when present (a JSON
#: ``null`` is signed as ``null``; an absent key is left out).
SIGNED_REQUIRED_FIELDS = (
    "schema_version",
    "card_id",
    "portal_origin",
    "office_name",
    "portal_name",
    "commit_mode",
    "action",
    "resolution",
    "merged_bindings",
    "zero_phi_verified",
)
#: Signed fields that are part of the message only when non-empty.
SIGNED_OPTIONAL_FIELDS = (
    "note",
    "rejection_reason",
    "prose_text",
    "verification_status",
    "receipt_ref",
    "org_id",
    "resolved_by_role",
    "card_created_at_utc",
    "issued_at_utc",
    "expires_at_utc",
)
#: Added after signing; never part of the digest or the signed message.
SIGNATURE_ENVELOPE_FIELDS = (
    "digest_sha256",
    "signature_scheme",
    "signature",
    "signer_key_id",
    "signer_public_key",
    "signature_preview",
)

_DIGEST_ENVELOPE_KEYS = frozenset({"payload_sha256", *SIGNATURE_ENVELOPE_FIELDS})
_MAX_SAFE_INTEGER = 2**53 - 1
_UNVERIFIED_ACTOR_ROLE = "unverified_cloud_record"


class ZeroPhiViolationError(ValueError):
    """Raised when raw PHI or secret material would cross the cloud boundary."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def assert_zero_phi_value(value: str, context_label: str) -> None:
    """Reject raw SSNs, emails, phone numbers, and secret tokens."""
    if _RAW_SSN_RE.search(value):
        raise ZeroPhiViolationError(
            f"Refused raw SSN pattern in {context_label}; use a $var reference instead."
        )
    if _RAW_EMAIL_RE.search(value):
        raise ZeroPhiViolationError(
            f"Refused raw email address in {context_label}; use a $var reference instead."
        )
    if _RAW_PHONE_RE.search(value):
        raise ZeroPhiViolationError(
            f"Refused raw phone number in {context_label}; use a $var reference instead."
        )
    if _RAW_SECRET_RE.search(value):
        raise ZeroPhiViolationError(
            f"Refused secret token value in {context_label}; keep credentials local."
        )


def _assert_zero_phi_recursive(value: Any, context_label: str) -> None:
    if isinstance(value, str):
        assert_zero_phi_value(value, context_label)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            assert_zero_phi_value(key_str, f"{context_label} key")
            _assert_zero_phi_recursive(item, f"{context_label}[{key_str}]")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_zero_phi_recursive(item, f"{context_label}[{idx}]")


def assert_prepare_card_zero_phi(card: Mapping[str, Any]) -> None:
    """Verify that a PrepareCard payload contains no raw PHI or secret values."""
    _assert_zero_phi_recursive(card, "PrepareCard")

    staged = card.get("staged_bindings")
    if isinstance(staged, Mapping):
        for idx, val in staged.items():
            if is_secret_key_name(str(val)):
                raise ZeroPhiViolationError(
                    f"Refused secret variable binding in staged_bindings[{idx}]."
                )

    labels = card.get("control_labels")
    if isinstance(labels, Mapping):
        for idx, label in labels.items():
            if is_secret_key_name(str(label)):
                raise ZeroPhiViolationError(
                    f"Refused secret field label in control_labels[{idx}]."
                )

    selectors = card.get("control_selectors")
    if isinstance(selectors, Mapping):
        for idx, selector in selectors.items():
            if is_secret_selector(str(selector)):
                raise ZeroPhiViolationError(
                    f"Refused secret selector in control_selectors[{idx}]."
                )

    slots = card.get("unresolved_slots")
    if isinstance(slots, (list, tuple)):
        for idx, slot in enumerate(slots):
            if not isinstance(slot, Mapping):
                continue
            if is_secret_key_name(str(slot.get("control_label") or "")):
                raise ZeroPhiViolationError(
                    f"Refused secret control_label in unresolved_slots[{idx}]."
                )
            if is_secret_key_name(str(slot.get("parameter_name") or "")):
                raise ZeroPhiViolationError(
                    f"Refused secret parameter_name in unresolved_slots[{idx}]."
                )


def canonical_json(value: Any) -> str:
    """Serialize a JSON-compatible value deterministically for SHA-256 hashing."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


class PrepareSignatureError(ValueError):
    """A Cloud Prepare resolution that is not authority to act.

    ``code`` is a closed, value-free reason. The message never quotes a field
    value from the payload.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def _assert_portable_value(value: Any, where: str) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise PrepareSignatureError(
                "non_portable_value",
                f"{where} holds an unpaired surrogate, which has no portable encoding.",
            ) from None
        return
    if isinstance(value, int):
        if abs(value) > _MAX_SAFE_INTEGER:
            raise PrepareSignatureError(
                "non_portable_value",
                f"{where} holds an integer outside the portable range.",
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PrepareSignatureError(
                    "non_portable_value", f"{where} has a key that is not a string."
                )
            _assert_portable_value(key, f"{where} key")
            _assert_portable_value(item, f"{where}.{len(key)}-char key")
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_portable_value(item, f"{where}[]")
        return
    raise PrepareSignatureError(
        "non_portable_value",
        f"{where} holds a {type(value).__name__}, which has no portable encoding.",
    )


def canonical_signoff_json(value: Any) -> str:
    """Canonical JSON of a sign-off value: the exact text Cloud hashes and signs.

    Keys are sorted by Unicode code point. Raises :class:`PrepareSignatureError`
    (``non_portable_value``) for a float, a non-string key, an out-of-range
    integer or an unpaired surrogate, instead of guessing an encoding.
    """
    _assert_portable_value(value, "sign-off payload")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def signed_signoff_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a ``prepare_signoff_v1`` payload that the signature covers.

    An allowlist: anything else in the payload (the signature, the key id, the
    embedded public key, previews, or a key a third party added) is not signed
    and is left out.
    """
    fields: dict[str, Any] = {
        name: payload[name] for name in SIGNED_REQUIRED_FIELDS if name in payload
    }
    for name in SIGNED_OPTIONAL_FIELDS:
        value = payload.get(name)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise PrepareSignatureError(
                "malformed_payload", f"Signed field {name} must be a string."
            )
        fields[name] = value
    return fields


def prepare_signoff_message(payload: Mapping[str, Any]) -> bytes:
    """The exact bytes an Ed25519 signer signs for *payload*."""
    canonical = canonical_signoff_json(signed_signoff_fields(payload))
    return (PREPARE_SIGNOFF_DOMAIN + canonical).encode("utf-8")


def prepare_signer_key_id(raw_public_key: bytes) -> str:
    """``prepare-ed25519-`` plus the first 16 hex digits of the key's SHA-256."""
    if len(raw_public_key) != 32:
        raise ValueError("An Ed25519 public key is exactly 32 bytes.")
    return f"prepare-ed25519-{hashlib.sha256(raw_public_key).hexdigest()[:16]}"


def compute_resolution_sha256(payload: Mapping[str, Any]) -> str:
    """SHA-256 hex digest over the fields a resolution's digest covers.

    A ``prepare_signoff_v1`` payload hashes exactly its signed fields, as
    Cloud does. An older payload hashes everything except the digest and
    signature fields.
    """
    if payload.get("schema_version") == PREPARE_SIGNOFF_SCHEMA:
        canonical = canonical_signoff_json(signed_signoff_fields(payload))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    unsigned = {
        key: val for key, val in payload.items() if key not in _DIGEST_ENVELOPE_KEYS
    }
    return hashlib.sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()


def verify_resolution_digest(payload: Mapping[str, Any]) -> str | None:
    """Verify ``payload_sha256`` and/or ``digest_sha256`` when present.

    Returns the verified hex digest, or ``None`` if neither digest field is present.
    Raises ``ValueError`` when a digest or signature preview does not match.

    A matching digest shows the record was not edited after it was hashed. It
    is not a signature and never authority to act; see
    :func:`verify_signed_prepare_resolution`.
    """
    has_payload_sha = (
        "payload_sha256" in payload and payload["payload_sha256"] is not None
    )
    has_digest_sha = "digest_sha256" in payload and payload["digest_sha256"] is not None
    if not has_payload_sha and not has_digest_sha:
        return None

    recomputed = compute_resolution_sha256(payload)

    if has_payload_sha:
        claimed = payload["payload_sha256"]
        if not isinstance(claimed, str) or not claimed.strip():
            raise ValueError(
                "Resolution payload_sha256 must be a non-empty hex string."
            )
        if not hmac.compare_digest(claimed.strip().lower(), recomputed):
            raise ValueError(
                "Resolution payload_sha256 digest mismatch; payload may have been tampered with."
            )

    if has_digest_sha:
        claimed_digest = payload["digest_sha256"]
        if not isinstance(claimed_digest, str) or not claimed_digest.strip():
            raise ValueError("Resolution digest_sha256 must be a non-empty hex string.")
        if not hmac.compare_digest(claimed_digest.strip().lower(), recomputed):
            raise ValueError(
                "Resolution digest_sha256 mismatch; payload may have been tampered with."
            )
        sig_preview = payload.get("signature_preview")
        if sig_preview is not None:
            expected_sig = hashlib.sha256(
                f"ed25519:{recomputed}".encode("utf-8")
            ).hexdigest()[:32]
            if not isinstance(sig_preview, str) or not hmac.compare_digest(
                sig_preview.strip().lower(), expected_sig
            ):
                raise ValueError("Resolution signature_preview verification failed.")

    return recomputed


# -- signed sign-off verification ---------------------------------------------

_PORTABLE_KEY_RE = re.compile(r"[a-z0-9_]*\Z")


def _key_order_is_portable(value: Any) -> bool:
    """Whether every object's keys sort the same by code point and by locale.

    Cloud's ``prepare_signoff_v1`` builder sorts keys with a locale-aware
    comparison. For lowercase ASCII letters, digits and ``_`` the two orders
    agree except where ``_`` meets a digit. Anything else (uppercase, other
    punctuation, non-ASCII) is treated as not provably the same.
    """
    if isinstance(value, Mapping):
        keys = sorted(str(key) for key in value)
        if not all(_PORTABLE_KEY_RE.match(key) for key in keys):
            return False
        for left, right in zip(keys, keys[1:]):
            for a, b in zip(left, right):
                if a != b:
                    if "_" in (a, b) and (a.isdigit() or b.isdigit()):
                        return False
                    break
        return all(_key_order_is_portable(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_key_order_is_portable(item) for item in value)
    return True


def _b64_bytes(value: Any, length: int) -> bytes | None:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value):
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            return None
    else:
        return None
    return raw if len(raw) == length else None


def _trusted_key_table(trusted_public_keys: Any) -> dict[str, bytes]:
    """Map key id to raw public key, from what the caller trusts.

    Accepts a mapping of key id to key, or an iterable of keys. A key is raw
    32 bytes or its base64. A mapping entry whose id is not the id derived
    from its key is a configuration error.
    """
    if trusted_public_keys is None:
        return {}
    if isinstance(trusted_public_keys, (str, bytes, bytearray)):
        trusted_public_keys = [trusted_public_keys]
    table: dict[str, bytes] = {}
    named = isinstance(trusted_public_keys, Mapping)
    entries: Iterable[tuple[Any, Any]] = (
        trusted_public_keys.items()
        if named
        else ((None, key) for key in trusted_public_keys)
    )
    for name, key in entries:
        raw = _b64_bytes(key, 32)
        if raw is None:
            raise ValueError(
                "A trusted Prepare public key must be 32 raw bytes or their base64."
            )
        derived = prepare_signer_key_id(raw)
        if named and name != derived:
            raise ValueError(
                "A trusted Prepare key is listed under an id that is not derived "
                "from the key."
            )
        table[derived] = raw
    return table


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


#: Records each approval the first time it is used, so it is used once.
PrepareReplayLedger = SingleUseLedger


@dataclass(frozen=True)
class VerifiedPrepareSignoff:
    """A sign-off whose Ed25519 signature and bindings were all checked.

    ``fields`` holds only what the signature covers. Read the decision from
    it, never from the raw payload.
    """

    fields: Mapping[str, Any]
    action: str
    card_id: str
    org_id: str
    resolved_by_role: str
    key_id: str
    digest_sha256: str
    issued_at_utc: str
    expires_at_utc: str
    #: One-time id of this approval (Cloud's v1 payload has no nonce field, so
    #: this is the signing key id and the digest of the signed fields, which
    #: cover the card, its creation time and the time of issue).
    approval_id: str


def verify_signed_prepare_resolution(
    payload: Mapping[str, Any],
    *,
    trusted_public_keys: Any,
    expected_card_id: str,
    expected_org_id: str,
    key_id: str | None = None,
    allowed_roles: Iterable[str] = PREPARE_ORG_ROLES,
    expected_card_created_at_utc: str | None = None,
    expected_portal_origin: str | None = None,
    replay_ledger: PrepareReplayLedger | None = None,
    now: datetime | None = None,
    max_clock_skew_seconds: float = 300.0,
) -> VerifiedPrepareSignoff:
    """Check a Cloud Prepare sign-off before anything acts on it.

    Raises :class:`PrepareSignatureError` unless all of these hold:

    * the payload is ``prepare_signoff_v1`` with an ``ed25519+sha256``
      signature, and the signature verifies (RFC 8032) over
      :func:`prepare_signoff_message` with a key from *trusted_public_keys*.
      The public key embedded in the payload is never trusted: a payload
      signed by any other key, including one it carries itself, is refused.
      ``key_id`` narrows trust to one key, for example after a rotation;
    * the signed card is *expected_card_id* (top level and inside the
      resolution), the signed organization is *expected_org_id*, and the
      signed role is one of *allowed_roles*;
    * the approval has not expired, is not dated in the future, and does not
      live longer than Cloud's limit;
    * the approval has not been used before (*replay_ledger*).

    The approval is marked used only after every other check passes. Pass a
    ledger with a directory to keep that across restarts and processes;
    without one the call is still checked but not remembered.
    """
    if not isinstance(payload, Mapping):
        raise PrepareSignatureError("malformed_payload", "Resolution is not an object.")
    trusted = _trusted_key_table(trusted_public_keys)
    if not trusted:
        raise PrepareSignatureError(
            "no_trusted_keys",
            "No trusted Prepare public key was supplied, so no signature can be "
            "authority.",
        )
    if not expected_card_id or not expected_org_id:
        raise PrepareSignatureError(
            "missing_expectation",
            "The expected card and organization must be named to verify a sign-off.",
        )
    if payload.get("schema_version") != PREPARE_SIGNOFF_SCHEMA:
        raise PrepareSignatureError(
            "unsupported_schema", "Resolution is not a prepare_signoff_v1 payload."
        )
    signature_text = payload.get("signature")
    if not signature_text:
        raise PrepareSignatureError(
            "unsigned",
            "Resolution carries no Ed25519 signature. A digest alone is not "
            "authority to act.",
        )
    if payload.get("signature_scheme") != PREPARE_SIGNATURE_SCHEME:
        raise PrepareSignatureError(
            "malformed_signature", "Resolution names an unknown signature scheme."
        )
    signature = _b64_bytes(signature_text, 64)
    if signature is None or isinstance(signature_text, (bytes, bytearray)):
        raise PrepareSignatureError(
            "malformed_signature", "Signature is not 64 base64-encoded bytes."
        )
    signer_key_id = payload.get("signer_key_id")
    if not isinstance(signer_key_id, str) or not signer_key_id:
        raise PrepareSignatureError(
            "malformed_signature", "Resolution does not name its signing key."
        )
    if key_id is not None and signer_key_id != key_id:
        raise PrepareSignatureError(
            "untrusted_key", "Resolution was not signed by the required key."
        )
    public_key = trusted.get(signer_key_id)
    if public_key is None:
        raise PrepareSignatureError(
            "untrusted_key", "Resolution was signed by a key that is not trusted."
        )
    embedded = payload.get("signer_public_key")
    if embedded is not None and _b64_bytes(embedded, 32) != public_key:
        raise PrepareSignatureError(
            "untrusted_key",
            "Resolution embeds a public key that is not the trusted key it names.",
        )

    fields = signed_signoff_fields(payload)
    canonical = canonical_signoff_json(fields)
    message = (PREPARE_SIGNOFF_DOMAIN + canonical).encode("utf-8")
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    claimed_digest = payload.get("digest_sha256")
    digest_ok = isinstance(claimed_digest, str) and hmac.compare_digest(
        claimed_digest.encode("utf-8"), digest.encode("utf-8")
    )
    signature_ok = False
    if digest_ok:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
            signature_ok = True
        except InvalidSignature:
            signature_ok = False
    if not (digest_ok and signature_ok):
        if not _key_order_is_portable(fields):
            raise PrepareSignatureError(
                "non_portable_key_order",
                "Signature does not verify, and the payload has object keys whose "
                "order differs between code-point and locale sorting. It is "
                "refused; the signer must sort keys by code point.",
            )
        raise PrepareSignatureError(
            "digest_mismatch" if not digest_ok else "bad_signature",
            "Resolution digest_sha256 does not match its signed fields."
            if not digest_ok
            else "Ed25519 signature does not verify over the signed fields.",
        )

    action = fields.get("action")
    if action not in ("approve", "reject"):
        raise PrepareSignatureError("malformed_payload", "Signed action is unknown.")
    nested = fields.get("resolution")
    if not isinstance(nested, Mapping):
        raise PrepareSignatureError(
            "malformed_payload", "Signed resolution is not an object."
        )
    if fields.get("card_id") != expected_card_id or nested.get("card_id") != (
        expected_card_id
    ):
        raise PrepareSignatureError(
            "card_mismatch", "Sign-off was issued for a different card."
        )
    if fields.get("org_id") != expected_org_id:
        raise PrepareSignatureError(
            "org_mismatch",
            "Sign-off names no organization, or a different organization.",
        )
    role = fields.get("resolved_by_role")
    permitted = set(allowed_roles) & set(PREPARE_ORG_ROLES)
    if role not in permitted:
        raise PrepareSignatureError(
            "role_not_allowed",
            "Sign-off names no role, or a role that may not approve this card.",
        )
    if expected_card_created_at_utc is not None:
        signed_created = _parse_utc(fields.get("card_created_at_utc"))
        if signed_created is None or signed_created != _parse_utc(
            expected_card_created_at_utc
        ):
            raise PrepareSignatureError(
                "card_mismatch", "Sign-off was issued for another issue of this card."
            )
    if expected_portal_origin is not None and fields.get("portal_origin") != (
        expected_portal_origin
    ):
        raise PrepareSignatureError(
            "card_mismatch", "Sign-off was issued for a different portal origin."
        )

    issued = _parse_utc(fields.get("issued_at_utc"))
    expires = _parse_utc(fields.get("expires_at_utc"))
    if issued is None or expires is None:
        raise PrepareSignatureError(
            "missing_expiry", "Sign-off does not state when it was issued and expires."
        )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    skew = timedelta(seconds=max_clock_skew_seconds)
    if expires <= issued or expires - issued > timedelta(
        seconds=PREPARE_APPROVAL_MAX_TTL_SECONDS
    ):
        raise PrepareSignatureError(
            "invalid_lifetime", "Sign-off lifetime is empty or longer than allowed."
        )
    if issued > current + skew:
        raise PrepareSignatureError("not_yet_valid", "Sign-off is dated in the future.")
    if current >= expires:
        raise PrepareSignatureError("expired", "Sign-off has expired.")

    approval_id = f"{signer_key_id}:{digest}"
    if replay_ledger is not None and not replay_ledger.consume(approval_id):
        raise PrepareSignatureError(
            "replayed", "Sign-off was already used once and can't be used again."
        )
    return VerifiedPrepareSignoff(
        fields=fields,
        action=str(action),
        card_id=expected_card_id,
        org_id=expected_org_id,
        resolved_by_role=str(role),
        key_id=signer_key_id,
        digest_sha256=digest,
        issued_at_utc=str(fields["issued_at_utc"]),
        expires_at_utc=str(fields["expires_at_utc"]),
        approval_id=approval_id,
    )


def _pause_reason_for_halt(kind: FormHaltKind) -> str:
    if kind == FormHaltKind.UNGROUNDED_REQUIRED_FIELD:
        return "missing_required_field"
    if kind in {
        FormHaltKind.MODAL_CONFIRMATION_REQUIRED,
        FormHaltKind.AUTH_WALL_DETECTED,
        FormHaltKind.MUTATION_BUDGET_EXCEEDED,
    }:
        return "high_risk_approval"
    return "policy_conflict"


def _select_control_idx(
    halt: FormHaltItem,
    staged: Mapping[int, str],
    labels: Mapping[int, str],
    selectors: Mapping[int, str],
) -> int:
    if halt.dom_selector:
        for idx, sel in selectors.items():
            if sel == halt.dom_selector:
                return idx
    if halt.field_label:
        target = halt.field_label.strip().casefold()
        for idx, label in labels.items():
            if label.strip().casefold() == target:
                return idx
    if halt.control_id and halt.control_id.isdigit():
        parsed = int(halt.control_id)
        if parsed not in staged:
            return parsed
    existing = set(staged.keys()) | set(labels.keys()) | set(selectors.keys())
    return (max(existing) + 1) if existing else 0


def form_halt_to_prepare_card(
    halt: FormHaltItem,
    *,
    portal_origin: str,
    card_id: str | None = None,
    staged_bindings: Mapping[int, str] | None = None,
    control_labels: Mapping[int, str] | None = None,
    control_selectors: Mapping[int, str] | None = None,
    workflow_summary: str | None = None,
    office_name: str | None = None,
    portal_name: str | None = None,
) -> dict[str, Any]:
    """Convert a live local ``FormHaltItem`` into a zero-PHI ``PrepareCard`` JSON dict.

    Never forwards ``halt.portal_value`` or ``halt.dossier_value`` into the cloud card.
    Raises ``ZeroPhiViolationError`` (a ``ValueError`` subclass) if any card field
    contains a raw SSN, email, phone number, secret token, or targets a secret field.
    """
    clean_origin = portal_origin.strip()
    if not clean_origin:
        raise ValueError("portal_origin must be a non-empty string.")
    parsed_origin = urllib.parse.urlsplit(clean_origin)
    if parsed_origin.username or parsed_origin.password:
        raise ZeroPhiViolationError("Refused credentials embedded in portal_origin.")

    if (
        is_secret_key_name(halt.dossier_key)
        or is_secret_key_name(halt.control_id)
        or is_secret_key_name(halt.field_label)
        or is_secret_selector(halt.dom_selector)
    ):
        raise ZeroPhiViolationError(
            "Refused to send a secret or credential halt to Cloud Prepare; handle it locally."
        )

    resolved_card_id = (card_id or "").strip() or f"prep_{halt.halt_id}"

    staged: dict[int, str] = {
        int(idx): str(val) for idx, val in (staged_bindings or {}).items()
    }
    labels: dict[int, str] = {
        int(idx): str(val) for idx, val in (control_labels or {}).items()
    }
    selectors: dict[int, str] = {
        int(idx): str(val) for idx, val in (control_selectors or {}).items()
    }

    control_idx = _select_control_idx(halt, staged, labels, selectors)
    staged.pop(control_idx, None)

    slot_label = (
        halt.field_label.strip()
        or (halt.control_id or "").strip()
        or (halt.dossier_key or "").strip()
        or halt.kind.value
    )
    labels[control_idx] = slot_label
    if halt.dom_selector and halt.dom_selector.strip():
        selectors[control_idx] = halt.dom_selector.strip()

    allowed_enum_options: list[str] = []
    seen_options: set[str] = set()
    for opt in halt.available_options:
        entry = opt.label.strip() or opt.value.strip()
        if entry and entry not in seen_options:
            seen_options.add(entry)
            allowed_enum_options.append(entry)

    input_mode = "choice" if allowed_enum_options else "typed"

    unresolved_slot: dict[str, Any] = {
        "control_idx": control_idx,
        "control_label": slot_label,
        "reason": halt.message,
        "candidate_vars": [],
        "allowed_enum_options": allowed_enum_options,
        "expected_field_type": "exact",
        "input_mode": input_mode,
    }
    if halt.dossier_key and halt.dossier_key.strip():
        unresolved_slot["parameter_name"] = halt.dossier_key.strip()

    pause_reason = _pause_reason_for_halt(halt.kind)
    pause_category = (
        "Missing Info"
        if input_mode == "typed" or pause_reason == "missing_required_field"
        else "Policy Sign-Off"
    )

    card: dict[str, Any] = {
        "card_id": resolved_card_id,
        "portal_origin": clean_origin,
        "staged_bindings": staged,
        "unresolved_slots": [unresolved_slot],
        "control_labels": labels,
        "control_selectors": selectors,
        "created_at_utc": _utc_now_iso(),
        "commit_mode": "DRAFT_TO_COMMIT",
        "redacted_preview": True,
        "pause_reason": pause_reason,
        "pause_category": pause_category,
        "session_state": "live",
    }
    if office_name and office_name.strip():
        card["office_name"] = office_name.strip()
    if portal_name and portal_name.strip():
        card["portal_name"] = portal_name.strip()
    if workflow_summary and workflow_summary.strip():
        card["workflow_summary"] = workflow_summary.strip()

    assert_prepare_card_zero_phi(card)
    return card


def _extract_bound_slot_value(
    halt: FormHaltItem,
    resolution_payload: Mapping[str, Any],
    nested_resolution: Mapping[str, Any],
) -> str:
    candidate_maps: list[Mapping[Any, Any]] = []
    for source in (
        nested_resolution.get("slot_bindings"),
        resolution_payload.get("slot_bindings"),
        resolution_payload.get("merged_bindings"),
    ):
        if isinstance(source, Mapping) and source:
            candidate_maps.append(source)

    for mapping in candidate_maps:
        if len(mapping) == 1:
            only_val = next(iter(mapping.values()))
            text = str(only_val).strip()
            if text:
                return text

        # Prefer control_id when numeric, else slot 0, else lowest integer key.
        preferred_keys: list[Any] = []
        if halt.control_id and halt.control_id.isdigit():
            preferred_keys.extend([int(halt.control_id), halt.control_id])
        preferred_keys.extend([0, "0"])
        for key in preferred_keys:
            if key in mapping:
                text = str(mapping[key]).strip()
                if text:
                    return text

        sorted_items = sorted(
            (
                (int(k), str(v).strip())
                for k, v in mapping.items()
                if str(k).lstrip("-").isdigit()
            ),
            key=lambda pair: pair[0],
        )
        for _, text in sorted_items:
            if text:
                return text

    param_values = nested_resolution.get("parameter_values")
    if isinstance(param_values, Mapping) and param_values:
        if halt.dossier_key and halt.dossier_key in param_values:
            text = str(param_values[halt.dossier_key]).strip()
            if text:
                return text
        for val in param_values.values():
            text = str(val).strip()
            if text:
                return text

    raise ValueError(
        "Approved PrepareResolution is missing a non-empty bound slot value."
    )


def _map_option_label_to_value(halt: FormHaltItem, chosen: str) -> str:
    if not halt.available_options:
        return chosen
    for opt in halt.available_options:
        if chosen == opt.value:
            return opt.value
    for opt in halt.available_options:
        if chosen == opt.label:
            return opt.value
    chosen_cf = chosen.strip().casefold()
    for opt in halt.available_options:
        if opt.label.strip().casefold() == chosen_cf:
            return opt.value
    return chosen


def prepare_resolution_to_human_input(
    halt: FormHaltItem,
    resolution_payload: Mapping[str, Any],
    *,
    remember_as_candidate_rule: bool = False,
    require_signature: bool = False,
    trusted_public_keys: Any = None,
    key_id: str | None = None,
    expected_card_id: str | None = None,
    expected_org_id: str | None = None,
    allowed_roles: Iterable[str] = PREPARE_ORG_ROLES,
    expected_card_created_at_utc: str | None = None,
    expected_portal_origin: str | None = None,
    replay_ledger: PrepareReplayLedger | None = None,
    now: datetime | None = None,
) -> HumanResolutionInput:
    """Convert a Cloud Prepare resolution to ``HumanResolutionInput``.

    With ``require_signature=True``, or whenever *trusted_public_keys* is
    given, the resolution must pass :func:`verify_signed_prepare_resolution`
    and the decision is read only from the signed fields. An unsigned or
    digest-only resolution then raises :class:`PrepareSignatureError`.

    Otherwise the resolution is informational. Its digest, if it has one, is
    checked for edits, and the result carries
    ``actor_role="unverified_cloud_record"`` so nothing mistakes it for an
    operator's authority: the local run's decision check accepts only
    ``operator``.
    """
    verified: VerifiedPrepareSignoff | None = None
    if require_signature or trusted_public_keys is not None:
        verified = verify_signed_prepare_resolution(
            resolution_payload,
            trusted_public_keys=trusted_public_keys,
            expected_card_id=expected_card_id or "",
            expected_org_id=expected_org_id or "",
            key_id=key_id,
            allowed_roles=allowed_roles,
            expected_card_created_at_utc=expected_card_created_at_utc,
            expected_portal_origin=expected_portal_origin,
            replay_ledger=replay_ledger,
            now=now,
        )
        verified_digest: str | None = verified.digest_sha256
        resolution_payload = verified.fields
    else:
        verified_digest = verify_resolution_digest(resolution_payload)
        if resolution_payload.get("schema_version") == PREPARE_SIGNOFF_SCHEMA:
            # Read only what the digest covers, not keys added beside it.
            resolution_payload = signed_signoff_fields(resolution_payload)
    actor_role = "operator" if verified is not None else _UNVERIFIED_ACTOR_ROLE

    action = str(resolution_payload.get("action") or "").strip().lower()
    if action not in {"approve", "reject"}:
        raise ValueError(
            f"Unsupported PrepareResolution action {action!r}; expected 'approve' or 'reject'."
        )

    nested = resolution_payload.get("resolution")
    nested_resolution: Mapping[str, Any] = nested if isinstance(nested, Mapping) else {}

    actor_id = (
        str(
            nested_resolution.get("operator_id")
            or resolution_payload.get("operator_id")
            or "cloud_prepare_operator"
        ).strip()
        or "cloud_prepare_operator"
    )
    card_id = (
        str(
            resolution_payload.get("card_id")
            or nested_resolution.get("card_id")
            or halt.halt_id
        ).strip()
        or halt.halt_id
    )
    resolved_at = str(
        nested_resolution.get("resolved_at_utc")
        or resolution_payload.get("resolved_at_utc")
        or ""
    ).strip()

    if verified_digest:
        idempotency_key = f"cloud-prepare:{card_id}:{verified_digest[:16]}"
    else:
        fallback_digest = compute_resolution_sha256(resolution_payload)[:16]
        suffix = resolved_at or fallback_digest
        idempotency_key = f"cloud-prepare:{card_id}:{action}:{suffix}"

    if action == "reject":
        reason_note = (
            str(
                resolution_payload.get("rejection_reason")
                or nested_resolution.get("rejection_reason")
                or resolution_payload.get("note")
                or "Rejected in Cloud Prepare"
            ).strip()
            or "Rejected in Cloud Prepare"
        )
        assert_zero_phi_value(reason_note, "rejection_reason")
        return HumanResolutionInput(
            halt_id=halt.halt_id,
            action=HumanDecisionAction.ABORT_RUN,
            actor_id=actor_id,
            actor_role=actor_role,
            provided_value=None,
            mapped_dossier_key=None,
            remember_as_candidate_rule=False,
            note=reason_note,
            idempotency_key=idempotency_key,
        )

    chosen_raw = _extract_bound_slot_value(halt, resolution_payload, nested_resolution)
    assert_zero_phi_value(chosen_raw, "approved slot_binding")
    provided_value = _map_option_label_to_value(halt, chosen_raw)

    note = str(resolution_payload.get("note") or "").strip()
    if note:
        assert_zero_phi_value(note, "resolution note")

    return HumanResolutionInput(
        halt_id=halt.halt_id,
        action=HumanDecisionAction.PROVIDE_VALUE,
        actor_id=actor_id,
        actor_role=actor_role,
        provided_value=provided_value,
        mapped_dossier_key=halt.dossier_key,
        remember_as_candidate_rule=remember_as_candidate_rule,
        note=note,
        idempotency_key=idempotency_key,
    )


def _extract_resolution_from_poll_response(
    data: Mapping[str, Any], card_id: str
) -> dict[str, Any] | None:
    resolutions = data.get("resolutions")
    if isinstance(resolutions, list):
        for item in resolutions:
            if isinstance(item, Mapping) and item.get("card_id") == card_id:
                return dict(item)

    for key in ("audit", "resolution"):
        candidate = data.get(key)
        if isinstance(candidate, Mapping) and (
            candidate.get("card_id") == card_id or "action" in candidate
        ):
            if "action" in candidate:
                return dict(candidate)

    if data.get("card_id") == card_id and "action" in data:
        return dict(data)

    return None


class CloudPrepareClient:
    """Stdlib HTTP client for enqueuing and polling zero-PHI Cloud Prepare cards."""

    def __init__(
        self,
        base_url: str,
        *,
        api_token: str | None = None,
        request_timeout_seconds: float = 30.0,
    ) -> None:
        clean_base = base_url.strip().rstrip("/")
        if not clean_base.startswith(("http://", "https://")):
            raise ValueError("base_url must start with 'http://' or 'https://'.")
        if request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive.")
        self.base_url = clean_base
        self.api_token = api_token.strip() if api_token else None
        self.request_timeout_seconds = float(request_timeout_seconds)

    def _headers(self, *, has_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body_bytes = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=self._headers(has_body=body_bytes is not None),
            method=method,
        )
        try:
            with urllib.request.urlopen(
                req, timeout=self.request_timeout_seconds
            ) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Cloud Prepare {method} {url} failed with HTTP {exc.code}: {detail}"
            ) from exc

        parsed = json.loads(raw) if raw.strip() else {}
        if not isinstance(parsed, dict):
            raise ValueError(
                f"Expected JSON object from Cloud Prepare {method} {url}, got {type(parsed).__name__}."
            )
        return parsed

    def enqueue(self, card: Mapping[str, Any]) -> dict[str, Any]:
        """Enqueue a zero-PHI ``PrepareCard`` via ``POST /api/prepare``."""
        assert_prepare_card_zero_phi(card)
        url = f"{self.base_url}/api/prepare"
        return self._request_json(
            "POST",
            url,
            payload={"type": "enqueue", "card": dict(card)},
        )

    def poll_resolution(
        self,
        card_id: str,
        *,
        timeout_seconds: float = 300.0,
        poll_interval_seconds: float = 2.0,
    ) -> dict[str, Any]:
        """Poll ``GET /api/prepare?card_id=<id>`` until a resolution arrives or timeout."""
        clean_card_id = card_id.strip()
        if not clean_card_id:
            raise ValueError("card_id must be a non-empty string.")
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be non-negative.")
        if poll_interval_seconds < 0:
            raise ValueError("poll_interval_seconds must be non-negative.")

        query = urllib.parse.urlencode({"card_id": clean_card_id})
        url = f"{self.base_url}/api/prepare?{query}"
        deadline = time.monotonic() + timeout_seconds

        while True:
            data = self._request_json("GET", url)
            found = _extract_resolution_from_poll_response(data, clean_card_id)
            if found is not None:
                return found

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for Cloud Prepare resolution for card_id={clean_card_id!r} "
                    f"after {timeout_seconds}s."
                )
            time.sleep(min(poll_interval_seconds, remaining))

    def resolve_halt_via_cloud(
        self,
        halt: FormHaltItem,
        *,
        portal_origin: str,
        card_id: str | None = None,
        staged_bindings: Mapping[int, str] | None = None,
        control_labels: Mapping[int, str] | None = None,
        control_selectors: Mapping[int, str] | None = None,
        workflow_summary: str | None = None,
        office_name: str | None = None,
        portal_name: str | None = None,
        timeout_seconds: float = 300.0,
        poll_interval_seconds: float = 2.0,
        remember_as_candidate_rule: bool = False,
        binding: CopilotRunBinding | None = None,
        store: BoundDecisionStore | None = None,
        validate_current: Callable[[CopilotBoundDecision], None] | None = None,
        require_signature: bool = False,
        trusted_public_keys: Any = None,
        key_id: str | None = None,
        expected_org_id: str | None = None,
        allowed_roles: Iterable[str] = PREPARE_ORG_ROLES,
        replay_ledger: PrepareReplayLedger | None = None,
    ) -> HumanResolutionInput:
        """Enqueue a halt, poll for the resolution, convert it, and optionally store it.

        Storing a decision (``binding`` and ``store``) hands it to the live
        run, so it always requires a verified signature: *trusted_public_keys*
        and *expected_org_id* must be given, and an unsigned or digest-only
        resolution raises :class:`PrepareSignatureError` and is not stored.
        The sign-off must name this card and the time this card was created.
        Without a *replay_ledger* an in-process one is used for the call.
        """
        if (binding is None) != (store is None):
            raise ValueError(
                "Both binding and store must be provided together when persisting a bound decision."
            )
        signature_required = (
            require_signature or store is not None or trusted_public_keys is not None
        )
        if signature_required:
            # Refuse before anything is sent, not after an operator has answered.
            if not _trusted_key_table(trusted_public_keys):
                raise PrepareSignatureError(
                    "no_trusted_keys",
                    "Acting on a Cloud Prepare resolution needs trusted_public_keys; "
                    "a digest-only resolution is informational.",
                )
            if not expected_org_id:
                raise PrepareSignatureError(
                    "missing_expectation",
                    "Acting on a Cloud Prepare resolution needs expected_org_id.",
                )

        card = form_halt_to_prepare_card(
            halt,
            portal_origin=portal_origin,
            card_id=card_id,
            staged_bindings=staged_bindings,
            control_labels=control_labels,
            control_selectors=control_selectors,
            workflow_summary=workflow_summary,
            office_name=office_name,
            portal_name=portal_name,
        )
        self.enqueue(card)
        resolution_payload = self.poll_resolution(
            card["card_id"],
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        decision = prepare_resolution_to_human_input(
            halt,
            resolution_payload,
            remember_as_candidate_rule=remember_as_candidate_rule,
            require_signature=signature_required,
            trusted_public_keys=trusted_public_keys if signature_required else None,
            key_id=key_id,
            expected_card_id=card["card_id"],
            expected_org_id=expected_org_id,
            allowed_roles=allowed_roles,
            expected_card_created_at_utc=card["created_at_utc"],
            expected_portal_origin=card["portal_origin"],
            replay_ledger=(
                (replay_ledger or PrepareReplayLedger()) if signature_required else None
            ),
        )

        if binding is not None and store is not None:
            bound = CopilotBoundDecision(binding=binding, decision=decision)

            def _default_validate(item: CopilotBoundDecision) -> None:
                if (
                    item.binding != binding
                    or item.binding.expires_at_unix <= time.time()
                ):
                    raise ValueError(
                        "Cloud Prepare decision does not match an active run binding."
                    )

            store.append(bound, validate_current or _default_validate)

        return decision


__all__ = [
    "PREPARE_ORG_ROLES",
    "PREPARE_SIGNOFF_DOMAIN",
    "PREPARE_SIGNOFF_SCHEMA",
    "SIGNATURE_ENVELOPE_FIELDS",
    "SIGNED_OPTIONAL_FIELDS",
    "SIGNED_REQUIRED_FIELDS",
    "CloudPrepareClient",
    "PrepareReplayLedger",
    "PrepareSignatureError",
    "VerifiedPrepareSignoff",
    "ZeroPhiViolationError",
    "assert_prepare_card_zero_phi",
    "assert_zero_phi_value",
    "canonical_json",
    "canonical_signoff_json",
    "compute_resolution_sha256",
    "form_halt_to_prepare_card",
    "prepare_resolution_to_human_input",
    "prepare_signer_key_id",
    "prepare_signoff_message",
    "signed_signoff_fields",
    "verify_resolution_digest",
    "verify_signed_prepare_resolution",
]
