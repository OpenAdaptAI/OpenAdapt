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
import re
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


def verify_adapter_file_digest(
    adapter_path: Path,
    expected_sha256: str,
    *,
    allowed_root: Optional[Path] = None,
    require_safetensors: bool = True,
) -> str:
    """Verify raw bytes, path containment, and file format before loading weights."""
    normalized = expected_sha256.strip().lower()
    if not _SHA256_RE.match(normalized):
        raise ManifestVerificationError(
            f"expected_sha256 must be 64 lowercase hex characters (got {expected_sha256!r})"
        )
    resolved = adapter_path.resolve()
    if allowed_root is not None:
        root_resolved = allowed_root.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise ManifestVerificationError(
                f"adapter path {resolved} escapes allowlisted root {root_resolved}"
            )
    if not resolved.is_file():
        raise ManifestVerificationError(f"adapter file does not exist: {resolved}")
    if require_safetensors and resolved.suffix.lower() != ".safetensors":
        raise ManifestVerificationError(
            f"refusing non-safetensors adapter file {resolved.name!r} "
            "(pickle/torch.load formats are forbidden)"
        )
    actual = sha256_file(resolved)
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
        require_safetensors: bool = True,
    ) -> str:
        """Verify ``adapter_path`` raw bytes match ``adapter_sha256``."""
        return verify_adapter_file_digest(
            adapter_path,
            self.adapter_sha256,
            allowed_root=allowed_root,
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
    ) -> None:
        self.provider_id = provider_id
        self._rule_fn = rule_fn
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
    "verify_adapter_file_digest",
]
