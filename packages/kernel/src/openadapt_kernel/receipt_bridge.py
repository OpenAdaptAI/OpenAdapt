"""Unified DSSE record/run/v1 receipt bridge for openadapt-kernel.

Converts zero-PHI ``openadapt.kernel.receipt/v1`` receipts minted by
:func:`openadapt_kernel.copilot.mint_receipt` into standard DSSE envelopes
carrying canonical in-toto ``https://openadapt.ai/record/run/v1`` statements
signed with Ed25519 over DSSEv1 Pre-Authentication Encoding (PAE).

The wire format matches :mod:`openadapt_types.receipt` and
:mod:`openadapt_flow.receipt_record` verbatim without adding any dependency on
``openadapt_types``, ``openadapt_flow``, or ``pydantic``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any, Dict, Final, List, Mapping, Optional, Tuple, Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

#: Exact DSSE payloadType from ``openadapt_types.receipt.PAYLOAD_TYPE``
#: (used by ``openadapt_flow.receipt_record`` and ``seal-view``).
DSSE_PAYLOAD_TYPE_RECORD_RUN_V1: Final[str] = "application/vnd.in-toto+json"
IN_TOTO_STATEMENT_TYPE: Final[str] = "https://in-toto.io/Statement/v1"
RECORD_RUN_V1_PREDICATE_TYPE: Final[str] = "https://openadapt.ai/record/run/v1"
PUBLIC_DISCLOSURE_VERSION: Final[str] = "openadapt.public-disclosure/v1"
EVIDENCE_SCOPE_SCHEMA: Final[str] = "openadapt.evidence-scope/v1"
KERNEL_RECEIPT_SCHEMA: Final[str] = "openadapt.kernel.receipt/v1"

MAX_DSSE_PAYLOAD_BYTES: Final[int] = 65536
MAX_RECEIPT_LINES: Final[int] = 256

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_ISO_SECONDS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_SURFACE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_DATA_URI_RE = re.compile(r"data:[a-z]+/", re.IGNORECASE)
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/_-]{96,}={0,2}")
_IMAGE_MAGIC: Final[Tuple[str, ...]] = ("iVBORw0KGgo", "/9j/", "R0lGOD", "UklGR", "PHN2Zy")
_URL_SCHEME_EXTRA = frozenset("+.-")
_VALID_OUTCOMES = frozenset({"VERIFIED", "STOPPED", "UNKNOWN", "FAILED"})
_VALID_CHECKS = frozenset({"confirmed", "refuted", "not_checked"})
_VALID_STRENGTHS = frozenset({"read_back", "same_screen", "none"})
_VERIFIED_WORDS = frozenset({"VERIFIED", "CONFIRMED"})
_SCREEN_BASES = frozenset({"post_save_screen", "reopened_record"})

_KERNEL_OUTCOME_MAP: Final[Mapping[str, str]] = {
    "VERIFIED": "VERIFIED",
    "HALTED": "STOPPED",
    "HALTED_INFRA_FAULT": "STOPPED",
    "STOPPED": "STOPPED",
    "ROLLED_BACK": "STOPPED",
    "PREPARE_REQUIRED": "STOPPED",
    "READY_FOR_HUMAN_COMMIT": "STOPPED",
    "ESCALATED": "STOPPED",
    "FAILED": "FAILED",
    "UNVERIFIED": "UNKNOWN",
}

# Maps kernel ReadBackProof.channel to (check_level, basis) in openadapt_types.check_level.
# A channel not listed here earns no level: the line is not checked, so the
# receipt is never VERIFIED on a channel this bridge does not know.
# ``post_save_screen`` is not listed: it earns its level only from a complete
# screen check (see :func:`_screen_level_and_basis`).
_CHANNEL_LEVEL_AND_BASIS: Final[Mapping[str, Tuple[int, str, str]]] = {
    "fresh_reload": (3, "separate_session", "fresh_reload"),
    "cross_tab": (3, "separate_session", "separate_session"),
    "api_read": (4, "system_of_record", "system_api"),
    "sql_read": (4, "system_of_record", "owned_connection"),
    "pdf_stream": (4, "system_of_record", "owned_connection"),
    "artifact_file": (4, "system_of_record", "owned_connection"),
}


#: The channel of a post-save screen check (``openadapt_types`` basis
#: ``post_save_screen``, or ``reopened_record`` after a reopen).
POST_SAVE_SCREEN_CHANNEL: Final = "post_save_screen"
_SCREEN_COUNTS: Final = ("fields_intended", "fields_read", "fields_matched")
_SCREEN_KEYS: Final = (
    *_SCREEN_COUNTS,
    "left_edit_mode",
    "error_shown",
    "banner_only",
    "reopened",
)
#: The proof channels the bridge grades; any other earns nothing.
KNOWN_CHANNELS: Final = frozenset(
    {
        "fresh_reload",
        "cross_tab",
        "api_read",
        "sql_read",
        "pdf_stream",
        "artifact_file",
        "post_save_screen",
    }
)


def _screen_check_summary(raw: Any) -> Optional[Dict[str, Any]]:
    """The counts and flags of a proof's ``screen_check``; None when malformed.

    Holds no value, only counts and booleans, so it may go in the receipt.
    """

    if not isinstance(raw, Mapping):
        return None
    if set(raw) - set(_SCREEN_KEYS):
        return None  # an unexpected key may hold a value; never carry it
    out: Dict[str, Any] = {}
    for key in _SCREEN_COUNTS:
        value = raw.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        out[key] = value
    for key in ("left_edit_mode", "error_shown"):
        value = raw.get(key)
        if value is not None and not isinstance(value, bool):
            return None
        out[key] = value
    for key in ("banner_only", "reopened"):
        value = raw.get(key, False)
        if not isinstance(value, bool):
            return None
        out[key] = value
    return out


def _screen_level_and_basis(summary: Optional[Mapping[str, Any]]) -> Optional[Tuple[int, str, str]]:
    """The level a post-save screen check earns, the same rule as
    ``openadapt_types.check_level.post_save_screen_basis``.

    Only when every intended value was read on the screen field by field and
    matched, the form left edit mode, no error is shown and the sign of the
    save is not only a banner. Anything less earns nothing.
    """

    if summary is None:
        return None
    intended = summary["fields_intended"]
    if not (
        intended >= 1
        and summary["fields_read"] == intended
        and summary["fields_matched"] == intended
        and summary["left_edit_mode"] is True
        and summary["error_shown"] is False
        and summary["banner_only"] is False
    ):
        return None
    if summary["reopened"]:
        return (2, "reopened", "reopened_record")
    return (1, "same_screen", "post_save_screen")


def canonical_json(value: Any) -> str:
    """Return compact sorted-key UTF-8 JSON matching ``openadapt_types.receipt.canonical_json``."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dsse_pae(payload_type: str, payload: bytes) -> bytes:
    """Compute DSSEv1 Pre-Authentication Encoding: ``DSSEv1 <len> <type> <len> <payload>``."""
    kind = payload_type.encode("utf-8")
    return b"DSSEv1 %d %b %d %b" % (len(kind), kind, len(payload), payload)


def _coerce_private_key(private_key: Union[Ed25519PrivateKey, bytes]) -> Ed25519PrivateKey:
    if isinstance(private_key, Ed25519PrivateKey):
        return private_key
    if isinstance(private_key, (bytes, bytearray)):
        raw = bytes(private_key)
        if len(raw) == 32:
            return Ed25519PrivateKey.from_private_bytes(raw)
        loaded = serialization.load_pem_private_key(raw, password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519 private key")
        return loaded
    raise TypeError("private_key must be Ed25519PrivateKey or PEM/raw bytes")


def _coerce_public_key(public_key: Union[Ed25519PublicKey, bytes]) -> Ed25519PublicKey:
    if isinstance(public_key, Ed25519PublicKey):
        return public_key
    if isinstance(public_key, (bytes, bytearray)):
        raw = bytes(public_key)
        if len(raw) == 32:
            return Ed25519PublicKey.from_public_bytes(raw)
        loaded = serialization.load_pem_public_key(raw)
        if not isinstance(loaded, Ed25519PublicKey):
            raise TypeError("public_key must be an Ed25519 public key")
        return loaded
    raise TypeError("public_key must be Ed25519PublicKey or PEM/raw bytes")


def private_key_to_pem(private_key: Union[Ed25519PrivateKey, bytes]) -> bytes:
    """Normalize an Ed25519 private key (object, raw 32 bytes, or PEM) to PKCS8 PEM bytes."""
    key_obj = _coerce_private_key(private_key)
    return key_obj.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def dsse_key_id(public_key: Union[Ed25519PublicKey, bytes]) -> str:
    """Derive the canonical ``seal-ed25519-<16hex>`` key id from an Ed25519 public key."""
    pub = _coerce_public_key(public_key)
    raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return "seal-ed25519-" + hashlib.sha256(raw).hexdigest()[:16]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _program_id(name: Any, version_sha256: str) -> str:
    basis = name if isinstance(name, str) and name else version_sha256
    return "prog-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _truncate_to_hour(timestamp: Any) -> str:
    if isinstance(timestamp, str) and _ISO_SECONDS_RE.fullmatch(timestamp):
        return timestamp[:13] + ":00:00Z"
    return "1970-01-01T00:00:00Z"


def _sanitize_reason(raw_reason: Any, fallback: str = "other") -> str:
    text = str(raw_reason or "").strip().lower()
    text = re.sub(r"[^a-z0-9_]+", "_", text).strip("_")
    if text and text[0].isdigit():
        text = "r_" + text
    text = text[:48]
    if _REASON_RE.fullmatch(text):
        return text
    return fallback


def _sanitize_surface(surface: str) -> str:
    clean = str(surface or "dom").strip().lower()
    if not _SURFACE_RE.fullmatch(clean):
        raise ValueError(f"invalid surface label {surface!r}")
    return clean


def _has_url(text: str) -> bool:
    pos = text.find("://")
    while pos != -1:
        idx = pos - 1
        has_alpha = False
        while (
            idx >= 0
            and text[idx].isascii()
            and (text[idx].isalnum() or text[idx] in _URL_SCHEME_EXTRA)
        ):
            if text[idx].isalpha():
                has_alpha = True
            idx -= 1
        if has_alpha:
            return True
        pos = text.find("://", pos + 3)
    return False


def _has_embedded_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(
            len(value) > 256
            or _DATA_URI_RE.search(value)
            or _has_url(value)
            or _BASE64_RUN_RE.search(value)
            or any(value.startswith(magic) for magic in _IMAGE_MAGIC)
            or "<svg" in value.lower()
            or "<img" in value.lower()
        )
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and _has_embedded_content(k):
                return True
            if _has_embedded_content(v):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_embedded_content(item) for item in value)
    return False


def _no_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _loads_strict(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)


def _extract_proof_summary(proof: Any) -> Optional[Dict[str, Any]]:
    """Build a strictly zero-PHI digest summary from a kernel receipt obligation proof."""
    if not isinstance(proof, Mapping):
        return None
    channel = str(proof.get("channel") or "").strip()
    if not channel:
        return None

    cited_hashes: List[str] = []
    raw_hashes = proof.get("cited_value_sha256")
    if isinstance(raw_hashes, list):
        for item in raw_hashes:
            h = str(item or "").strip().lower()
            if _SHA256_RE.fullmatch(h):
                cited_hashes.append(h)
    elif isinstance(proof.get("cited_substrings"), list):
        # Even if caller passes an unredacted debug receipt, hash every cited value.
        for item in proof["cited_substrings"]:
            s = str(item or "").strip()
            if s:
                cited_hashes.append(_sha256_text(s))

    ext_hash = proof.get("external_ref_sha256")
    if isinstance(ext_hash, str) and _SHA256_RE.fullmatch(ext_hash.strip().lower()):
        resolved_ext_hash: Optional[str] = ext_hash.strip().lower()
    elif proof.get("external_ref"):
        resolved_ext_hash = _sha256_text(str(proof["external_ref"]))
    else:
        resolved_ext_hash = None

    observed_at = proof.get("observed_at_utc")
    valid_ts = (
        observed_at
        if isinstance(observed_at, str) and _ISO_SECONDS_RE.fullmatch(observed_at)
        else None
    )

    origin_val = proof.get("origin_host") or proof.get("url_or_locator") or ""
    origin_hash = _sha256_text(str(origin_val)) if origin_val else None

    if not cited_hashes:
        return None

    summary: Dict[str, Any] = {
        "channel": channel,
        "cited_value_sha256": cited_hashes,
        "external_ref_sha256": resolved_ext_hash,
        "origin_sha256": origin_hash,
        "observed_at_utc": valid_ts,
    }
    if channel == POST_SAVE_SCREEN_CHANNEL:
        summary["screen_check"] = _screen_check_summary(proof.get("screen_check"))
    return summary


def kernel_receipt_to_dsse_record(
    kernel_receipt: Mapping[str, Any],
    private_key: Union[Ed25519PrivateKey, bytes],
    *,
    key_id: Optional[str] = None,
    surface: str = "dom",
    pack_digest: Optional[str] = None,
    model_calls: int = 0,
    minimum_level: int = 1,
) -> Dict[str, Any]:
    """Convert an ``openadapt.kernel.receipt/v1`` receipt into a signed DSSE ``record/run/v1`` envelope.

    ``minimum_level`` is the weakest check level (``openadapt_types.check_level``)
    the caller's policy accepts for ``VERIFIED``: 1, the post-save screen
    check, by default; a regulated caller passes 3 (a separate session). A
    run whose weakest read is below it is ``UNKNOWN`` (``below_verified_level``).

    The resulting envelope uses ``payloadType`` :data:`DSSE_PAYLOAD_TYPE_RECORD_RUN_V1`,
    wraps a canonical in-toto ``Statement/v1`` with ``predicateType``
    ``https://openadapt.ai/record/run/v1``, and signs ``DSSEv1`` PAE bytes with Ed25519.
    All values in the signed statement are zero-PHI (digests, counts, enums, timestamps).
    """
    if not isinstance(kernel_receipt, Mapping):
        raise ValueError("kernel_receipt must be a mapping")
    payload_obj = kernel_receipt.get("payload")
    if not isinstance(payload_obj, Mapping):
        raise ValueError("kernel_receipt must contain a 'payload' mapping")
    if payload_obj.get("schema") != KERNEL_RECEIPT_SCHEMA:
        raise ValueError(
            f"unsupported kernel receipt schema: {payload_obj.get('schema')!r}; "
            f"expected {KERNEL_RECEIPT_SCHEMA!r}"
        )

    kernel_canonical = json.dumps(payload_obj, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    kernel_sha256 = hashlib.sha256(kernel_canonical).hexdigest()
    declared_sha256 = kernel_receipt.get("sha256")
    if declared_sha256 is not None and str(declared_sha256) != kernel_sha256:
        raise ValueError("kernel_receipt sha256 does not match canonical payload")

    clean_surface = _sanitize_surface(surface)
    priv = _coerce_private_key(private_key)
    resolved_kid = key_id if key_id is not None else dsse_key_id(priv.public_key())
    if not isinstance(resolved_kid, str) or not resolved_kid.strip():
        raise ValueError("key_id must be a non-empty string")

    workflow_name = str(payload_obj.get("workflow_name") or "")
    if pack_digest is not None:
        if not isinstance(pack_digest, str) or not _SHA256_RE.fullmatch(pack_digest):
            raise ValueError("pack_digest must be a 64-character lowercase hex SHA-256 digest")
        resolved_pack_digest = pack_digest
    else:
        resolved_pack_digest = hashlib.sha256(
            canonical_json(
                {
                    "schema": KERNEL_RECEIPT_SCHEMA,
                    "surface": clean_surface,
                    "workflow_name": workflow_name,
                }
            ).encode("utf-8")
        ).hexdigest()

    obligations = payload_obj.get("obligations")
    if not isinstance(obligations, Mapping):
        raise ValueError("kernel_receipt payload must contain an 'obligations' mapping")
    if len(obligations) > MAX_RECEIPT_LINES:
        raise ValueError(f"obligations exceed max receipt lines ({MAX_RECEIPT_LINES})")

    lines: List[Dict[str, Any]] = []
    evidence_items: List[Dict[str, Any]] = []
    weakest_proof_level: Optional[Tuple[int, str, str]] = None
    latest_readback_at: Optional[str] = None
    confirmed_count = 0
    refuted_count = 0
    not_checked_count = 0

    for idx, (oid, raw_ob) in enumerate(sorted(obligations.items())):
        if not isinstance(raw_ob, Mapping):
            raise ValueError(f"obligation {oid!r} must be a mapping")
        state = str(raw_ob.get("state") or "PENDING")
        proof_summary = _extract_proof_summary(raw_ob.get("proof"))
        channel = proof_summary["channel"] if proof_summary is not None else ""
        target_kind = "api" if channel in ("api_read", "sql_read") else "gui"

        level_tuple: Optional[Tuple[int, str, str]] = None
        if proof_summary is not None:
            if channel == POST_SAVE_SCREEN_CHANNEL:
                level_tuple = _screen_level_and_basis(proof_summary.get("screen_check"))
            else:
                level_tuple = _CHANNEL_LEVEL_AND_BASIS.get(channel)
        not_checked: List[str]
        if (
            state in ("COMMITTED", "EXEMPT")
            and level_tuple is not None
            and proof_summary is not None
        ):
            check = "confirmed"
            strength = "same_screen" if level_tuple[0] <= 2 else "read_back"
            not_checked = []
            confirmed_count += 1
            if weakest_proof_level is None or level_tuple[0] < weakest_proof_level[0]:
                weakest_proof_level = level_tuple
            obs_ts = proof_summary.get("observed_at_utc")
            if isinstance(obs_ts, str) and (
                latest_readback_at is None or obs_ts > latest_readback_at
            ):
                latest_readback_at = obs_ts
        elif state == "ESCALATED":
            check = "refuted"
            strength = "none"
            not_checked = ["uncertain"]
            refuted_count += 1
        else:
            check = "not_checked"
            strength = "none"
            not_checked = ["uncertain"]
            not_checked_count += 1

        lines.append(
            {
                "step": idx,
                "target_kind": target_kind,
                "operation": "write",
                "check": check,
                "strength": strength,
                "not_checked": not_checked,
            }
        )
        evidence_items.append(
            {
                "obligation_id_sha256": _sha256_text(str(oid)),
                "state": state,
                "check": check,
                "proof": proof_summary,
            }
        )

    evidence_digest = hashlib.sha256(
        canonical_json(
            {
                "surface": clean_surface,
                "kernel_receipt_sha256": kernel_sha256,
                "obligations": evidence_items,
            }
        ).encode("utf-8")
    ).hexdigest()

    raw_outcome = str(payload_obj.get("outcome") or "")
    mapped_outcome = _KERNEL_OUTCOME_MAP.get(raw_outcome, "UNKNOWN")
    raw_escalation = str(payload_obj.get("escalation_reason") or "").strip()
    reason_code = _sanitize_reason(raw_escalation or raw_outcome, fallback="other")

    # Never upgrade an unverified write to VERIFIED.
    if mapped_outcome == "VERIFIED" and lines and confirmed_count != len(lines):
        mapped_outcome = "UNKNOWN"
        reason_code = "unverified_write"
    if (
        mapped_outcome == "VERIFIED"
        and int(minimum_level) > 1
        and (weakest_proof_level is None or weakest_proof_level[0] < int(minimum_level))
    ):
        mapped_outcome = "UNKNOWN"
        reason_code = "below_verified_level"

    total_steps = len(lines)
    ok_steps = confirmed_count
    auth_confirmed = 1 if mapped_outcome == "VERIFIED" else 0

    verifier_adapter = (
        "openadapt-kernel-readback"
        if clean_surface == "dom"
        else f"openadapt-kernel-ocr-readback:{clean_surface}"
    )

    evidence_scope: Optional[Dict[str, Any]] = None
    if mapped_outcome == "VERIFIED" and weakest_proof_level is not None:
        _, level_label, basis_label = weakest_proof_level
        not_covered = ["server_side_async_effects", "outbound_effects"]
        scope_obj: Dict[str, Any] = {
            "schema": EVIDENCE_SCOPE_SCHEMA,
            "check_level": level_label,
            "word": "VERIFIED",
            "basis": basis_label,
            "wire": {"channel": "none", "protocols_parsed": []},
            "not_covered": not_covered,
            "agent_used": f"openadapt-kernel:{clean_surface}",
            "verifier_adapter": verifier_adapter,
        }
        if latest_readback_at is not None:
            scope_obj["read_back_at"] = latest_readback_at
        else:
            not_covered.append("read_back_time")
        evidence_scope = scope_obj
    elif mapped_outcome != "VERIFIED":
        evidence_scope = {
            "schema": EVIDENCE_SCOPE_SCHEMA,
            "check_level": "unchecked",
            "word": "RECORDED",
            "wire": {"channel": "none", "protocols_parsed": []},
            "not_covered": [
                "server_side_async_effects",
                "outbound_effects",
                "read_back_time",
            ],
            "agent_used": f"openadapt-kernel:{clean_surface}",
            "verifier_adapter": verifier_adapter,
        }

    predicate: Dict[str, Any] = {
        "program": {
            "id": _program_id(workflow_name, resolved_pack_digest),
            "version_sha256": resolved_pack_digest,
        },
        "started_hour": _truncate_to_hour(payload_obj.get("issued_at_utc")),
        "outcome": mapped_outcome,
        "reason_code": reason_code,
        "steps": {"total": total_steps, "ok": ok_steps},
        "lines": lines,
        "checks": {
            "identity": {"required": total_steps, "confirmed": confirmed_count},
            "postconditions": {"required": total_steps, "confirmed": confirmed_count},
            "effects": {"required": total_steps, "confirmed": confirmed_count},
            "authorization": {"required": 1, "confirmed": auth_confirmed},
            "lines_confirmed": confirmed_count,
            "lines_refuted": refuted_count,
            "lines_not_checked": not_checked_count,
        },
        "model_calls": max(0, int(model_calls)),
        "disclosure": {
            "version": PUBLIC_DISCLOSURE_VERSION,
            "commitments": {},
        },
    }
    if evidence_scope is not None:
        predicate["evidence_scope"] = evidence_scope

    statement: Dict[str, Any] = {
        "_type": IN_TOTO_STATEMENT_TYPE,
        "subject": [
            {"name": "report.canonical", "digest": {"sha256": kernel_sha256}},
            {"name": "bundle", "digest": {"sha256": resolved_pack_digest}},
            {"name": "evidence", "digest": {"sha256": evidence_digest}},
        ],
        "predicateType": RECORD_RUN_V1_PREDICATE_TYPE,
        "predicate": predicate,
    }

    payload_bytes = canonical_json(statement).encode("utf-8")
    if len(payload_bytes) > MAX_DSSE_PAYLOAD_BYTES:
        raise ValueError("DSSE statement payload exceeds maximum allowed size")

    sig_bytes = priv.sign(dsse_pae(DSSE_PAYLOAD_TYPE_RECORD_RUN_V1, payload_bytes))
    return {
        "payloadType": DSSE_PAYLOAD_TYPE_RECORD_RUN_V1,
        "payload": base64.b64encode(payload_bytes).decode("ascii"),
        "signatures": [
            {
                "keyid": resolved_kid,
                "sig": base64.b64encode(sig_bytes).decode("ascii"),
            }
        ],
    }


def _validate_statement_consistency(statement: Mapping[str, Any]) -> Optional[str]:
    if statement.get("_type") != IN_TOTO_STATEMENT_TYPE:
        return "unknown_statement_type"
    if statement.get("predicateType") != RECORD_RUN_V1_PREDICATE_TYPE:
        return "unknown_predicate_type"

    # Reject embedded raw content (URLs, images, base64 blobs, long text) outside fixed URIs.
    rest = {k: v for k, v in statement.items() if k not in ("_type", "predicateType")}
    if _has_embedded_content(rest):
        return "embedded_content"

    subjects = statement.get("subject")
    if not isinstance(subjects, list) or not (1 <= len(subjects) <= 4):
        return "invalid_subject"
    subject_names: List[str] = []
    for subj in subjects:
        if not isinstance(subj, Mapping):
            return "invalid_subject"
        name = subj.get("name")
        digest = subj.get("digest")
        if (
            not isinstance(name, str)
            or not isinstance(digest, Mapping)
            or not isinstance(digest.get("sha256"), str)
            or not _SHA256_RE.fullmatch(digest["sha256"])
        ):
            return "invalid_subject"
        subject_names.append(name)
    if len(set(subject_names)) != len(subject_names):
        return "duplicate_subject"
    if not ({"report.json", "report.canonical"} & set(subject_names)):
        return "missing_report_subject"

    predicate = statement.get("predicate")
    if not isinstance(predicate, Mapping):
        return "invalid_predicate"
    outcome = predicate.get("outcome")
    if outcome not in _VALID_OUTCOMES:
        return "invalid_outcome"

    steps = predicate.get("steps")
    if (
        not isinstance(steps, Mapping)
        or not isinstance(steps.get("total"), int)
        or not isinstance(steps.get("ok"), int)
        or isinstance(steps.get("total"), bool)
        or isinstance(steps.get("ok"), bool)
        or steps["total"] < 0
        or steps["ok"] < 0
        or steps["ok"] > steps["total"]
    ):
        return "invalid_steps"

    lines = predicate.get("lines")
    if not isinstance(lines, list) or len(lines) > MAX_RECEIPT_LINES:
        return "invalid_lines"

    tally = {"confirmed": 0, "refuted": 0, "not_checked": 0}
    prev_step = -1
    for line in lines:
        if not isinstance(line, Mapping):
            return "invalid_line"
        step_idx = line.get("step")
        if not isinstance(step_idx, int) or isinstance(step_idx, bool) or step_idx <= prev_step:
            return "invalid_line_order"
        prev_step = step_idx
        check = line.get("check")
        strength = line.get("strength")
        if check not in _VALID_CHECKS or strength not in _VALID_STRENGTHS:
            return "invalid_line_check"
        if check == "confirmed" and strength == "none":
            return "confirmed_line_without_strength"
        tally[check] += 1

    checks = predicate.get("checks")
    if not isinstance(checks, Mapping):
        return "invalid_checks"
    if (
        checks.get("lines_confirmed"),
        checks.get("lines_refuted"),
        checks.get("lines_not_checked"),
    ) != (tally["confirmed"], tally["refuted"], tally["not_checked"]):
        return "checks_tally_mismatch"

    if outcome == "VERIFIED" and tally["refuted"] > 0:
        return "verified_with_refuted_line"

    scope = predicate.get("evidence_scope")
    if scope is not None:
        if not isinstance(scope, Mapping):
            return "invalid_evidence_scope"
        word = scope.get("word")
        if outcome == "VERIFIED" and word not in _VERIFIED_WORDS:
            return "evidence_scope_outcome_mismatch"
        if outcome != "VERIFIED" and word in _VERIFIED_WORDS:
            return "evidence_scope_outcome_mismatch"
        basis = scope.get("basis")
        if isinstance(basis, str) and basis in _SCREEN_BASES:
            # A screen check confirms every write it covers and reads every
            # intended field (openadapt_types.evidence_scope).
            for line in lines:
                skipped = line.get("not_checked")
                if (
                    line.get("check") != "confirmed"
                    or not isinstance(skipped, list)
                    or "field_values" in skipped
                ):
                    return "evidence_scope_lines"
            not_covered = scope.get("not_covered")
            if not isinstance(not_covered, list) or "fields_not_read" in not_covered:
                return "evidence_scope_lines"

    return None


def verify_unified_dsse_receipt(
    envelope: Mapping[str, Any],
    public_key: Union[Ed25519PublicKey, bytes],
) -> Tuple[bool, Dict[str, Any], str]:
    """Verify a DSSE ``record/run/v1`` envelope offline against an Ed25519 public key.

    Returns ``(ok, decoded_statement, reason)``. Rejects any 1-byte tamper in the
    payload, payloadType, or signature, non-canonical JSON, duplicate keys, wrong
    keys, or inconsistent statement fields.
    """
    if not isinstance(envelope, Mapping):
        return False, {}, "malformed_envelope"
    if set(envelope.keys()) != {"payloadType", "payload", "signatures"}:
        return False, {}, "malformed_envelope_fields"

    payload_type = envelope.get("payloadType")
    if payload_type != DSSE_PAYLOAD_TYPE_RECORD_RUN_V1:
        return False, {}, "unknown_payload_type"

    raw_payload_b64 = envelope.get("payload")
    if not isinstance(raw_payload_b64, str) or not raw_payload_b64:
        return False, {}, "malformed_payload"
    try:
        payload_bytes = base64.b64decode(raw_payload_b64, validate=True)
    except (binascii.Error, ValueError):
        return False, {}, "invalid_payload_base64"
    if not payload_bytes or len(payload_bytes) > MAX_DSSE_PAYLOAD_BYTES:
        return False, {}, "invalid_payload_size"

    signatures = envelope.get("signatures")
    if not isinstance(signatures, list) or not signatures:
        return False, {}, "unsigned"

    try:
        pub = _coerce_public_key(public_key)
    except (TypeError, ValueError):
        return False, {}, "invalid_public_key"

    expected_kid = dsse_key_id(pub)
    pae_bytes = dsse_pae(DSSE_PAYLOAD_TYPE_RECORD_RUN_V1, payload_bytes)

    seen_kids: set[str] = set()
    parsed_sigs: List[Tuple[str, bytes]] = []
    for entry in signatures:
        if not isinstance(entry, Mapping) or set(entry.keys()) != {"keyid", "sig"}:
            return False, {}, "malformed_signature_entry"
        kid = entry.get("keyid")
        sig_b64 = entry.get("sig")
        if not isinstance(kid, str) or not kid or kid in seen_kids:
            return False, {}, "invalid_or_duplicate_keyid"
        if not isinstance(sig_b64, str) or not sig_b64:
            return False, {}, "malformed_signature_value"
        try:
            sig_bytes = base64.b64decode(sig_b64, validate=True)
        except (binascii.Error, ValueError):
            return False, {}, "invalid_signature_base64"
        seen_kids.add(kid)
        parsed_sigs.append((kid, sig_bytes))

    matched_sig: Optional[bytes] = None
    for kid, sig_bytes in parsed_sigs:
        if kid == expected_kid:
            matched_sig = sig_bytes
            break

    verified_sig = False
    if matched_sig is not None:
        try:
            pub.verify(matched_sig, pae_bytes)
            verified_sig = True
        except (InvalidSignature, ValueError):
            return False, {}, "bad_signature"
    else:
        for _, sig_bytes in parsed_sigs:
            try:
                pub.verify(sig_bytes, pae_bytes)
                verified_sig = True
                break
            except (InvalidSignature, ValueError):
                continue

    if not verified_sig:
        return False, {}, "bad_signature"

    try:
        statement = _loads_strict(payload_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, {}, "invalid_json_payload"

    if not isinstance(statement, dict):
        return False, {}, "payload_not_object"

    if canonical_json(statement).encode("utf-8") != payload_bytes:
        return False, {}, "non_canonical_json_payload"

    problem = _validate_statement_consistency(statement)
    if problem is not None:
        return False, {}, problem

    return True, statement, "ok"


__all__ = [
    "DSSE_PAYLOAD_TYPE_RECORD_RUN_V1",
    "EVIDENCE_SCOPE_SCHEMA",
    "IN_TOTO_STATEMENT_TYPE",
    "KERNEL_RECEIPT_SCHEMA",
    "MAX_DSSE_PAYLOAD_BYTES",
    "MAX_RECEIPT_LINES",
    "PUBLIC_DISCLOSURE_VERSION",
    "RECORD_RUN_V1_PREDICATE_TYPE",
    "canonical_json",
    "dsse_key_id",
    "dsse_pae",
    "kernel_receipt_to_dsse_record",
    "private_key_to_pem",
    "verify_unified_dsse_receipt",
]
