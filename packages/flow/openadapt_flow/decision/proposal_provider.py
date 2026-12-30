"""Typed, non-authorizing ProposalProvider contract and signed AdapterManifest.

Sibling to :mod:`openadapt_flow.decision.provider` (which keeps its narrow
``minimized_features_only`` boundary for save triage). A :class:`ProposalProvider`
proposes structured fields, cites supporting evidence, or requests the next
authorized read-only observation (``next_read``) or abstains. It carries zero
execution, approval, or commit authority.

Deterministic rules, retrieval systems, stock local models, prompted frontier
models, and fine-tuned adapters all compete behind this single interface.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
from pathlib import Path
from typing import (
    Any,
    Callable,
    Literal,
    Mapping,
    Optional,
    Protocol,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROPOSAL_REQUEST_SCHEMA: Literal["openadapt.proposal-request/v1"] = (
    "openadapt.proposal-request/v1"
)
PROPOSAL_SCHEMA: Literal["openadapt.proposal/v1"] = "openadapt.proposal/v1"
ABSTENTION_SCHEMA: Literal["openadapt.abstention/v1"] = "openadapt.abstention/v1"
ADAPTER_MANIFEST_SCHEMA: Literal["openadapt.adapter-manifest/v1"] = (
    "openadapt.adapter-manifest/v1"
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,127}$")
_MAX_SAFETENSORS_HEADER_BYTES = 100 * 1024 * 1024


class ManifestVerificationError(RuntimeError):
    """Raised when an adapter manifest or weight file fails byte-level verification."""


def sha256_file(path: Path, *, chunk_bytes: int = 1024 * 1024) -> str:
    """Stream-compute lowercase hex SHA-256 over the raw bytes of ``path``."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_bytes)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


_SAFETENSORS_DTYPE_BYTES: dict[str, int] = {
    "BOOL": 1,
    "U8": 1,
    "I8": 1,
    "F8_E5M2": 1,
    "F8_E4M3": 1,
    "I16": 2,
    "U16": 2,
    "F16": 2,
    "BF16": 2,
    "I32": 4,
    "U32": 4,
    "F32": 4,
    "I64": 8,
    "U64": 8,
    "F64": 8,
}


def validate_safetensors_format(path: Path) -> None:
    """Validate that ``path`` has a structurally valid safetensors header and layout.

    Enforces the safetensors binary specification: 8-byte little-endian uint64
    header length, UTF-8 JSON object mapping tensor names (plus optional
    ``__metadata__``) to valid ``dtype``, ``shape``, and ``data_offsets`` whose
    byte length matches ``prod(shape) * dtype_size``, with non-overlapping
    spans covering the exact payload size.
    """
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        raise ManifestVerificationError(
            f"unable to stat adapter file {path.name!r}: {exc}"
        ) from exc

    if file_size < 10:
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: too small ({file_size} bytes)"
        )

    with path.open("rb") as f:
        len_bytes = f.read(8)
        if len(len_bytes) != 8:
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: truncated header length"
            )
        (header_len,) = struct.unpack("<Q", len_bytes)
        if (
            header_len == 0
            or header_len > _MAX_SAFETENSORS_HEADER_BYTES
            or 8 + header_len > file_size
        ):
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: "
                f"header length {header_len} out of bounds for size {file_size}"
            )
        header_raw = f.read(header_len)

    if not header_raw.startswith(b"{"):
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: header must start with '{{' without leading whitespace"
        )

    def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ManifestVerificationError(
                    f"invalid safetensors file {path.name!r}: duplicate header key {k!r}"
                )
            obj[k] = v
        return obj

    try:
        header = json.loads(
            header_raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys
        )
    except ManifestVerificationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: malformed JSON header ({exc})"
        ) from exc

    if not isinstance(header, dict):
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: header root must be a JSON object"
        )

    payload_size = file_size - 8 - header_len
    spans: list[tuple[int, int, str]] = []
    for tensor_name, meta in header.items():
        if tensor_name == "__metadata__":
            if not isinstance(meta, dict) or not all(
                isinstance(mk, str) and isinstance(mv, str) for mk, mv in meta.items()
            ):
                raise ManifestVerificationError(
                    f"invalid safetensors file {path.name!r}: __metadata__ must map strings to strings"
                )
            continue
        if not isinstance(meta, dict):
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: entry {tensor_name!r} must be an object"
            )
        dtype = meta.get("dtype")
        if not isinstance(dtype, str) or dtype not in _SAFETENSORS_DTYPE_BYTES:
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: invalid dtype {dtype!r} for {tensor_name!r}"
            )
        shape = meta.get("shape")
        if not isinstance(shape, list) or not all(
            isinstance(dim, int) and not isinstance(dim, bool) and dim >= 0
            for dim in shape
        ):
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: invalid shape {shape!r} for {tensor_name!r}"
            )
        offsets = meta.get("data_offsets")
        if (
            not isinstance(offsets, list)
            or len(offsets) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) for x in offsets)
            or offsets[0] < 0
            or offsets[1] < offsets[0]
            or offsets[1] > payload_size
        ):
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: invalid data_offsets for {tensor_name!r}"
            )
        expected_nbytes = math.prod(shape) * _SAFETENSORS_DTYPE_BYTES[dtype]
        actual_nbytes = offsets[1] - offsets[0]
        if actual_nbytes != expected_nbytes:
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: tensor {tensor_name!r} "
                f"expects {expected_nbytes} bytes for dtype={dtype} shape={shape}, "
                f"got {actual_nbytes}"
            )
        spans.append((offsets[0], offsets[1], tensor_name))

    if not spans:
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: header defines no tensors"
        )
    spans.sort(key=lambda s: (s[0], s[1]))
    cursor = 0
    for start, end, tensor_name in spans:
        if start != cursor:
            raise ManifestVerificationError(
                f"invalid safetensors file {path.name!r}: non-contiguous or overlapping "
                f"offsets at tensor {tensor_name!r} (expected start {cursor}, got {start})"
            )
        cursor = end
    if cursor != payload_size:
        raise ManifestVerificationError(
            f"invalid safetensors file {path.name!r}: payload size mismatch "
            f"(tensors end at {cursor}, payload is {payload_size} bytes)"
        )


def verify_adapter_file_digest(
    adapter_path: Path,
    expected_sha256: str,
    *,
    allowed_root: Optional[Path] = None,
    require_allowed_root: bool = False,
    require_safetensors: bool = True,
) -> str:
    """Verify raw bytes, path containment, and safetensors format before loading."""
    normalized = expected_sha256.strip().lower()
    if not _SHA256_RE.match(normalized):
        raise ManifestVerificationError(
            f"expected_sha256 must be 64 lowercase hex characters (got {expected_sha256!r})"
        )
    if require_allowed_root and allowed_root is None:
        raise ManifestVerificationError(
            "allowed_root is required for file-backed adapter verification"
        )
    raw_path = Path(adapter_path)
    if raw_path.is_symlink():
        raise ManifestVerificationError(f"refusing symlinked adapter path: {raw_path}")
    resolved = raw_path.resolve()
    if allowed_root is not None:
        root_resolved = Path(allowed_root).resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise ManifestVerificationError(
                f"adapter path {resolved} escapes allowlisted root {root_resolved}"
            )
    if not resolved.is_file():
        raise ManifestVerificationError(f"adapter file does not exist: {resolved}")
    if require_safetensors:
        if resolved.suffix.lower() != ".safetensors":
            raise ManifestVerificationError(
                f"refusing non-safetensors adapter file {resolved.name!r} "
                "(pickle/torch.load formats are forbidden)"
            )
        validate_safetensors_format(resolved)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(resolved), flags)
    except OSError as exc:
        raise ManifestVerificationError(
            f"unable to open adapter file without following symlinks: {exc}"
        ) from exc
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    actual = h.hexdigest()
    if actual != normalized:
        raise ManifestVerificationError(
            f"adapter byte digest mismatch for {resolved.name}: "
            f"expected {normalized}, got {actual}"
        )
    return actual


class ProposalRequest(BaseModel):
    """One bounded semantic decision request inside a compiled workflow."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["openadapt.proposal-request/v1"] = PROPOSAL_REQUEST_SCHEMA
    contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision_name: str = Field(min_length=1, max_length=128)
    expected_fields: tuple[str, ...] = Field(default_factory=tuple)
    allowed_values: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    allowed_reads: tuple[str, ...] = Field(default_factory=tuple)
    input_payload: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: tuple[str, ...] = Field(default_factory=tuple)


class Proposal(BaseModel):
    """Typed non-authorizing proposal returned by a :class:`ProposalProvider`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["openadapt.proposal/v1"] = PROPOSAL_SCHEMA
    provider_id: str = Field(pattern=_PROVIDER_ID_RE.pattern)
    provider_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    fields: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: tuple[str, ...] = Field(default_factory=tuple)
    #: Optional authorized read-only observation requested to close ambiguity.
    next_read: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)

    @field_validator("confidence")
    @classmethod
    def _finite_confidence(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and not math.isfinite(value):
            raise ValueError("confidence must be finite")
        return value


class Abstention(BaseModel):
    """Explicit stop returned whenever a provider cannot safely propose."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["openadapt.abstention/v1"] = ABSTENTION_SCHEMA
    provider_id: str = Field(pattern=_PROVIDER_ID_RE.pattern)
    provider_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=256)
    missing_evidence: tuple[str, ...] = Field(default_factory=tuple)
    next_read: Optional[str] = None


class AdapterManifest(BaseModel):
    """Pinned, data-only release manifest for one candidate adapter or model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["openadapt.adapter-manifest/v1"] = ADAPTER_MANIFEST_SCHEMA
    adapter_id: str = Field(pattern=_PROVIDER_ID_RE.pattern)
    base_model_id: str = Field(min_length=1, max_length=256)
    base_model_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    adapter_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tokenizer_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quantization: str = Field(min_length=1, max_length=64)
    max_image_dim: Optional[int] = Field(default=None, ge=64, le=4096)
    prompt_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    calibration_artifact_sha256: Optional[str] = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    serial: int = Field(ge=1)
    fallback_provider: str = Field(pattern=_PROVIDER_ID_RE.pattern)
    signature_ed25519: Optional[str] = None

    def canonical_digest(self) -> str:
        """Return deterministic SHA-256 over the manifest excluding signature."""
        data = self.model_dump(exclude={"signature_ed25519"})
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def verify_adapter_bytes(
        self,
        adapter_path: Path,
        *,
        allowed_root: Optional[Path] = None,
        require_allowed_root: bool = False,
        require_safetensors: bool = True,
    ) -> str:
        """Verify ``adapter_path`` raw bytes match ``adapter_sha256``."""
        return verify_adapter_file_digest(
            adapter_path,
            self.adapter_sha256,
            allowed_root=allowed_root,
            require_allowed_root=require_allowed_root,
            require_safetensors=require_safetensors,
        )


@runtime_checkable
class ProposalProvider(Protocol):
    """Any rule, retriever, stock model, or adapter that answers a ProposalRequest."""

    provider_id: str
    provider_digest: str

    def propose(self, request: ProposalRequest) -> Proposal | Abstention: ...


class RuleProposalProvider:
    """Deterministic rule/lookup provider competing behind ProposalProvider."""

    def __init__(
        self,
        provider_id: str,
        rule_fn: Callable[[ProposalRequest], Mapping[str, Any] | None],
        *,
        rule_version: str = "v1",
        provider_digest: Optional[str] = None,
    ) -> None:
        self.provider_id = provider_id
        self._rule_fn = rule_fn
        if provider_digest is not None:
            if not _SHA256_RE.match(provider_digest):
                raise ValueError("provider_digest must be 64 lowercase hex characters")
            self.provider_digest = provider_digest
        else:
            self.provider_digest = hashlib.sha256(
                f"{provider_id}:{rule_version}".encode("utf-8")
            ).hexdigest()

    def propose(self, request: ProposalRequest) -> Proposal | Abstention:
        matched = self._rule_fn(request)
        if matched is None:
            return Abstention(
                provider_id=self.provider_id,
                provider_digest=self.provider_digest,
                reason="no_matching_rule",
            )
        return Proposal(
            provider_id=self.provider_id,
            provider_digest=self.provider_digest,
            fields=dict(matched),
            evidence_refs=request.evidence_refs,
            confidence=1.0,
        )


class CallableProposalProvider:
    """Wrap any local or remote callable behind ProposalProvider with pinned digest."""

    def __init__(
        self,
        provider_id: str,
        provider_digest: str,
        fn: Callable[[ProposalRequest], Proposal | Abstention],
    ) -> None:
        if not _SHA256_RE.match(provider_digest):
            raise ValueError("provider_digest must be 64 lowercase hex characters")
        self.provider_id = provider_id
        self.provider_digest = provider_digest
        self._fn = fn

    def propose(self, request: ProposalRequest) -> Proposal | Abstention:
        return self._fn(request)


__all__ = [
    "ABSTENTION_SCHEMA",
    "ADAPTER_MANIFEST_SCHEMA",
    "PROPOSAL_REQUEST_SCHEMA",
    "PROPOSAL_SCHEMA",
    "Abstention",
    "AdapterManifest",
    "CallableProposalProvider",
    "ManifestVerificationError",
    "Proposal",
    "ProposalProvider",
    "ProposalRequest",
    "RuleProposalProvider",
    "sha256_file",
    "validate_safetensors_format",
    "verify_adapter_file_digest",
]
