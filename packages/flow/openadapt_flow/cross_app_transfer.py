"""File a verified byte snapshot against the active record in another app."""

from __future__ import annotations

import secrets
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Final, Literal, Protocol, TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from openadapt_types.seal import canonical_json
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationError,
)

from openadapt_flow.verdict import FailClosed, Observed, observe

_VERSION: Final = "openadapt.cross-app-transfer/v1"
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Signature = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
_Text = Annotated[str, Field(pattern=r"\S")]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("Use a UTC timestamp")
    return value.astimezone(UTC)


_Timestamp = Annotated[AwareDatetime, AfterValidator(_utc)]
# A private copy is essential. A frozen model alone still shares mutable values.
_Fields = Annotated[
    Mapping[_Text, _Text],
    AfterValidator(MappingProxyType),
    PlainSerializer(dict, return_type=dict[str, str]),
]
_Summary = Annotated[
    Mapping[
        Literal["page_count", "item_count"], Annotated[int, Field(ge=0, le=1_000_000)]
    ],
    AfterValidator(MappingProxyType),
    PlainSerializer(dict, return_type=dict[str, int]),
]


class _Contract(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        validate_default=True,
        hide_input_in_errors=True,
    )


class AuthorityTier(str, Enum):
    READ_ONLY = "read_only"
    STAGE_DRAFT = "stage_draft"
    COMMIT_FINAL = "commit_final"


class EntityIdentity(_Contract):
    primary_id: str | None = Field(repr=False)
    display_name: str = Field(repr=False)
    secondary_id: str | None = Field(default=None, repr=False)
    source_surface: _Text
    captured_at_utc: _Timestamp
    banner_sha256: _Digest


class SourceArtifact(_Contract):
    artifact_id: _Text
    artifact_kind: _Text
    content_sha256: _Digest
    byte_size: int = Field(gt=0)
    captured_at_utc: _Timestamp
    max_age_seconds: int = Field(gt=0)
    source_app: _Text
    source_entity: EntityIdentity
    metadata: _Summary = Field(default_factory=dict)


class TargetFilingSpec(_Contract):
    target_app: _Text
    target_surface: Literal["browser", "desktop", "vdi_rdp"]
    supports_native_draft: bool
    authority_tier: AuthorityTier = AuthorityTier.STAGE_DRAFT
    required_fields: _Fields = Field(default_factory=dict, repr=False)
    route_to: _Text | None = Field(default=None, repr=False)
    require_click_approval: bool = True


class CrossAppTransferPlan(_Contract):
    schema_version: Literal["openadapt.cross-app-transfer/v1"] = _VERSION
    artifact: SourceArtifact
    filing_spec: TargetFilingSpec

    @property
    def plan_sha256(self) -> str:
        return sha256(canonical_json(self.model_dump(mode="json")).encode()).hexdigest()


_IdentityField = Literal["primary_id", "secondary_id", "display_name"]


class EntityMatchVerdict(_Contract):
    matched: bool
    reason_code: Literal["matched", "blocked_entity_mismatch"]
    mismatch_fields: tuple[_IdentityField, ...]


def _identifier(value: str | None) -> str:
    # Keep case, internal punctuation, whitespace and leading zeros significant.
    return unicodedata.normalize("NFC", (value or "").strip())


def _name(value: str) -> list[str]:
    tokens = _identifier(value).casefold().replace(",", " ").split()
    return sorted(tokens) if any(c.isalnum() for c in value) else []


def verify_cross_app_entity_match(
    source_entity: EntityIdentity, target_entity: EntityIdentity | None
) -> EntityMatchVerdict:
    """Require the primary ID and name. Either side can require a second ID."""
    mismatches: list[_IdentityField] = []
    primary = _identifier(source_entity.primary_id)
    if (
        not target_entity
        or not primary
        or primary != _identifier(target_entity.primary_id)
    ):
        mismatches.append("primary_id")
    secondary = _identifier(source_entity.secondary_id)
    other = target_entity.secondary_id if target_entity else None
    if source_entity.secondary_id is not None or other is not None:
        if not secondary or secondary != _identifier(other):
            mismatches.append("secondary_id")
    name = _name(source_entity.display_name)
    if not target_entity or not name or name != _name(target_entity.display_name):
        mismatches.append("display_name")
    return EntityMatchVerdict(
        matched=not mismatches,
        reason_code="blocked_entity_mismatch" if mismatches else "matched",
        mismatch_fields=tuple(mismatches),
    )


class _Click(_Contract):
    plan_sha256: _Digest
    expires_at_utc: _Timestamp
    method: str
    nonce: _Digest


class ClickApprovalToken(_Click):
    """Only the trusted click handler holds the approval signing key."""

    signature: _Signature = Field(repr=False)

    @classmethod
    def issue(
        cls,
        plan: CrossAppTransferPlan,
        expires_at_utc: datetime,
        key: Ed25519PrivateKey,
    ) -> ClickApprovalToken:
        click = _Click(
            plan_sha256=plan.plan_sha256,
            expires_at_utc=expires_at_utc,
            method="explicit_click",
            nonce=secrets.token_hex(32),
        )
        return cls(**click.model_dump(), signature=key.sign(_payload(click)).hex())


def _payload(body: _Contract) -> bytes:
    domain = "click" if isinstance(body, _Click) else "receipt"
    data = body.model_dump(mode="json", exclude={"signature"})
    return f"{_VERSION}/{domain}\x00".encode() + canonical_json(data).encode()


class TargetContext(Protocol):
    """Adapters bind each operation to the indicated app and active record."""

    def read_active_entity(self, spec: TargetFilingSpec) -> EntityIdentity | None: ...

    def fill_form(self, plan: CrossAppTransferPlan, content: bytes) -> bool:
        """Attach these exact bytes, fill fields and routing, and leave unsaved."""
        ...

    def save_draft(self) -> bool: ...

    def commit_final(self) -> bool: ...


class FilingReadback(_Contract):
    """Values observed by reopening the saved record independently."""

    entity: EntityIdentity
    artifact_sha256: _Digest | None
    status: Literal["draft", "final"]


ReopenVerifier = Callable[
    [EntityIdentity, str, TargetFilingSpec], FilingReadback | None
]
ApprovalHandler = Callable[[CrossAppTransferPlan], ClickApprovalToken | None]
_Step = Literal["pre_card", "pre_action", "pre_write", "pre_save"]


class Checkpoint(_Contract):
    step: _Step
    verdict: EntityMatchVerdict


_Status = Literal[
    "blocked_entity_mismatch",
    "blocked_stale_artifact",
    "blocked_artifact_mismatch",
    "blocked_policy",
    "blocked_approval",
    "blocked_missing_verifier",
    "failed_write",
    "failed_readback",
    "read_only",
    "staged_pending_human_sign",
    "committed_final",
]
_Readback = Literal["not_attempted", "matched", "mismatch", "unavailable"]


class _ReceiptBody(_Contract):
    schema_version: Literal["openadapt.cross-app-transfer/v1"] = _VERSION
    status: _Status
    authority_tier: AuthorityTier
    source_primary_id_sha256: _Digest | None
    target_primary_id_sha256: _Digest | None
    artifact_sha256: _Digest
    checkpoints: tuple[Checkpoint, ...]
    readback: _Readback


class CrossAppTransferReceipt(_ReceiptBody):
    signature: _Signature

    def to_json(self) -> str:
        return canonical_json(self.model_dump(mode="json"))

    def verify(self, public_key: Ed25519PublicKey) -> bool:
        try:
            public_key.verify(bytes.fromhex(self.signature), _payload(self))
        except (InvalidSignature, ValueError):
            return False
        return True


def verify_receipt(serialized: str, public_key: Ed25519PublicKey) -> bool:
    """Verify the closed wire format, including canonical encoding and signature."""
    try:
        receipt = CrossAppTransferReceipt.model_validate_json(serialized)
    except ValidationError:
        return False
    return receipt.to_json() == serialized and receipt.verify(public_key)


def _primary_hash(entity: EntityIdentity | None) -> str | None:
    value = _identifier(entity.primary_id) if entity else ""
    return sha256(value.encode()).hexdigest() if value else None


def _read(fn: Callable[[], object]) -> object:
    """Keep adapter errors and incomplete results out of the receipt."""
    try:
        observation = observe(fn)
    except FailClosed:
        # A save may already have landed. The caller still needs a receipt.
        return None
    if isinstance(observation, Observed) and observation.complete:
        return observation.value
    return None


_T = TypeVar("_T", bound=_Contract)


def _read_contract(fn: Callable[[], _T | None], model: type[_T]) -> _T | None:
    value = _read(fn)
    if not isinstance(value, model):
        return None
    try:
        return model.model_validate(value)
    except ValidationError:
        return None


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, kw_only=True)
class CrossAppTransferRunner:
    """Run one transfer at a time against a target controlled by the adapter."""

    target: TargetContext
    receipt_key: Ed25519PrivateKey = field(repr=False)
    reopen_verifier: ReopenVerifier | None = None
    approval_key: Ed25519PublicKey | None = None
    used_approvals: Path | None = None
    policy_allow_commit_final: bool = False
    clock: Callable[[], datetime] = _now

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_key, Ed25519PrivateKey):
            raise TypeError("An Ed25519 receipt signer is required")
        if self.approval_key is not None and not isinstance(
            self.approval_key, Ed25519PublicKey
        ):
            raise TypeError("Expected an Ed25519 approval public key")

    def _consume(
        self, plan: CrossAppTransferPlan, request_approval: ApprovalHandler | None
    ) -> ClickApprovalToken | None:
        if not request_approval or not self.approval_key or not self.used_approvals:
            return None
        token = _read_contract(lambda: request_approval(plan), ClickApprovalToken)
        if (
            token is None
            or token.method != "explicit_click"
            or token.plan_sha256 != plan.plan_sha256
            or token.expires_at_utc <= self.clock()
        ):
            return None
        try:
            self.approval_key.verify(bytes.fromhex(token.signature), _payload(token))
            # Exclusive creation arbitrates races across processes and restarts.
            # A failed or uncertain attempt must never give the click back.
            self.used_approvals.mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.used_approvals / token.nonce).touch(mode=0o600, exist_ok=False)
        except (InvalidSignature, ValueError, OSError):
            return None
        return token

    def _gate(
        self, artifact: SourceArtifact, token: ClickApprovalToken | None
    ) -> _Status | None:
        now = self.clock()
        age = (now - artifact.captured_at_utc).total_seconds()
        if not 0 <= age <= artifact.max_age_seconds:
            return "blocked_stale_artifact"
        if token is not None and now >= token.expires_at_utc:
            return "blocked_approval"
        return None

    def run(
        self,
        plan: CrossAppTransferPlan,
        content: bytes | Path,
        *,
        request_approval: ApprovalHandler | None = None,
    ) -> CrossAppTransferReceipt:
        """Ask for approval only after reading the live target for the first time."""
        # Revalidate even frozen models. Pydantic's model_copy can bypass validators.
        plan = CrossAppTransferPlan.model_validate(plan)
        artifact, spec = plan.artifact, plan.filing_spec
        source = artifact.source_entity
        tier = spec.authority_tier
        final = tier is AuthorityTier.COMMIT_FINAL
        checkpoints: list[Checkpoint] = []
        target_hash: str | None = None

        def checkpoint(step: _Step) -> EntityIdentity | None:
            nonlocal target_hash
            active = _read_contract(
                lambda: self.target.read_active_entity(spec), EntityIdentity
            )
            target_hash = _primary_hash(active)
            verdict = verify_cross_app_entity_match(source, active)
            checkpoints.append(Checkpoint(step=step, verdict=verdict))
            return active if verdict.matched else None

        def finish(
            status: _Status, readback: _Readback = "not_attempted"
        ) -> CrossAppTransferReceipt:
            body = _ReceiptBody(
                status=status,
                authority_tier=tier,
                source_primary_id_sha256=_primary_hash(source),
                target_primary_id_sha256=target_hash,
                artifact_sha256=artifact.content_sha256,
                checkpoints=tuple(checkpoints),
                readback=readback,
            )
            signature = self.receipt_key.sign(_payload(body)).hex()
            return CrossAppTransferReceipt(**body.model_dump(), signature=signature)

        if final and self.policy_allow_commit_final is not True:
            return finish("blocked_policy")
        if reason := self._gate(artifact, None):
            return finish(reason)
        if checkpoint("pre_card") is None:
            return finish("blocked_entity_mismatch")

        writing = tier is not AuthorityTier.READ_ONLY
        saving = writing and (final or spec.supports_native_draft)
        verify = self.reopen_verifier if saving else None
        if saving and not callable(verify):
            return finish("blocked_missing_verifier")
        token = None
        if writing and (final or spec.require_click_approval):
            token = self._consume(plan, request_approval)
            if token is None:
                return finish("blocked_approval")
        if writing and checkpoint("pre_action") is None:
            return finish("blocked_entity_mismatch")

        # Read once, after review. Never let the adapter reopen a mutable path.
        try:
            data = content.read_bytes() if isinstance(content, Path) else content
        except OSError:
            return finish("blocked_artifact_mismatch")
        if (
            type(data) is not bytes
            or len(data) != artifact.byte_size
            or sha256(data).hexdigest() != artifact.content_sha256
        ):
            return finish("blocked_artifact_mismatch")
        if not writing:
            return finish(self._gate(artifact, None) or "read_only")
        if checkpoint("pre_write") is None:
            return finish("blocked_entity_mismatch")
        if reason := self._gate(artifact, token):
            return finish(reason)
        if _read(lambda: self.target.fill_form(plan, data)) is not True:
            return finish("failed_write")
        if verify is None:
            return finish("staged_pending_human_sign")

        # Filling may move focus or take time. Check again at the actual save.
        active = checkpoint("pre_save")
        if active is None:
            return finish("blocked_entity_mismatch")
        if reason := self._gate(artifact, token):
            return finish(reason)
        saved = _read(
            lambda: self.target.commit_final() if final else self.target.save_draft()
        )
        if saved is not True:
            return finish("failed_write")

        result = _read_contract(
            lambda: verify(active, artifact.content_sha256, spec), FilingReadback
        )
        if result is None:
            return finish("failed_readback", "unavailable")
        if (
            not verify_cross_app_entity_match(active, result.entity).matched
            or result.artifact_sha256 != artifact.content_sha256
            or result.status != ("final" if final else "draft")
        ):
            return finish("failed_readback", "mismatch")
        return finish(
            "committed_final" if final else "staged_pending_human_sign", "matched"
        )
