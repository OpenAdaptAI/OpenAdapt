"""Durable local Execute store: idempotency, dispatch, self-signed receipts."""

from __future__ import annotations

import functools
import json
import logging
import threading
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional, cast
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from openadapt_types.execute import (
    ExecuteAcceptedV1,
    ExecuteEvidenceContractV1,
    ExecuteEvidenceReceiptV1,
    ExecuteLifecycleStateV1,
    ExecuteRequestV1,
    ExecuteStatusV1,
    ExecuteTerminalOutcomeV1,
)
from openadapt_types.oracle import oracle_tier_from_effect_strength
from pydantic import ValidationError

from openadapt_flow.execute.dispatch import (
    DispatchError,
    DispatchResult,
    Runner,
    default_runner,
)
from openadapt_flow.execute.keys import (
    DEMO_KEY_DIR,
    archived_issuer,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    load_or_create_token,
    remember_issuer,
    sign_bytes,
    sign_role_binding,
    verify_role_binding,
    verify_signature,
)
from openadapt_flow.execute.models import (
    AdmittedBundle,
    SelfSignedSealV1,
    assert_no_forbidden_keys,
)
from openadapt_flow.execute.registry import (
    AdmissionError,
    lookup_admission,
)
from openadapt_flow.execute.registry import (
    seed_admissions as write_seeded_admissions,
)

logger = logging.getLogger(__name__)

#: What a stored file that cannot be read or parsed may raise.
_UNREADABLE = (OSError, ValueError, RecursionError)


class ExecuteServiceError(Exception):
    """Typed failure with an HTTP status for the reference server."""

    def __init__(self, status_code: int, error: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.error = error
        self.detail = detail

    def body(self) -> dict[str, str]:
        return {"error": self.error, "detail": self.detail}


class ExecuteService:
    """One-operator Execute store on the local filesystem."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        token: str | None = None,
        runner: Runner | None = None,
        process_inline: bool = True,
        seed_admissions: Iterable[AdmittedBundle] = (),
        deployment: Path | str | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._key: Ed25519PrivateKey = load_or_create_private_key(self.data_dir)
        self.token = load_or_create_token(self.data_dir, token)
        self.fingerprint = fingerprint_of(self._key.public_key())
        # Runs on the bundled synthetic demo app are signed with a separate
        # demo key, so a client that pins this worker's key never accepts a
        # seal about a synthetic app as proof about a real system.
        self._demo_key: Ed25519PrivateKey = load_or_create_private_key(
            self.data_dir / DEMO_KEY_DIR
        )
        self.demo_fingerprint = fingerprint_of(self._demo_key.public_key())
        bind_key_role(self.data_dir, self._key, demo=False)
        bind_key_role(self.data_dir / DEMO_KEY_DIR, self._demo_key, demo=True)
        remember_issuer(self.data_dir, self._key, demo=False)
        remember_issuer(self.data_dir, self._demo_key, demo=True)
        self.runner = runner or functools.partial(
            default_runner,
            deployment=Path(deployment).expanduser() if deployment else None,
        )
        self.process_inline = process_inline
        seeded = tuple(seed_admissions)
        if seeded:
            write_seeded_admissions(self.data_dir, seeded)
        (self.data_dir / "executions").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "idempotency").mkdir(parents=True, exist_ok=True)

    def create_execution(self, payload: dict[str, Any]) -> ExecuteAcceptedV1:
        try:
            request = ExecuteRequestV1.model_validate(payload)
        except ValidationError as exc:
            raise ExecuteServiceError(422, "invalid_request", str(exc)) from exc
        canonical = _canonical_request(request)
        digest = _sha256_hex(canonical)
        with self._lock:
            existing = self._read_idempotency(request.idempotency_key)
            if existing is not None:
                if existing["request_digest"] != digest:
                    raise ExecuteServiceError(
                        409,
                        "idempotency_conflict",
                        "idempotency key already bound to a different request",
                    )
                return ExecuteAcceptedV1(execution_id=existing["execution_id"])
            try:
                lookup_admission(
                    self.data_dir,
                    qualification_id=request.qualification_id,
                    workflow_version=request.workflow_version,
                    workflow_digest=request.workflow_digest,
                    environment_id=request.environment_id,
                    minimum_effect_strength=request.minimum_effect_strength.value,
                )
            except AdmissionError as exc:
                raise ExecuteServiceError(
                    422, "qualification_mismatch", str(exc)
                ) from exc
            execution_id = _new_id("execution")
            now = _now()
            self._write_json(
                self._execution_path(execution_id) / "request.json",
                json.loads(canonical),
            )
            status = ExecuteStatusV1(
                execution_id=execution_id,
                state=ExecuteLifecycleStateV1.QUEUED,
                updated_at=now,
            )
            self._write_status(status)
            self._write_json(
                self.data_dir / "idempotency" / f"{request.idempotency_key}.json",
                {"execution_id": execution_id, "request_digest": digest},
            )
        self._start(execution_id, request)
        return ExecuteAcceptedV1(execution_id=execution_id)

    def get_status(self, execution_id: str) -> ExecuteStatusV1:
        """The stored status; one that cannot be read or is invalid is
        refused with 409 on every surface, never a 500."""
        path = self._execution_path(execution_id) / "status.json"
        if not path.is_file():
            raise ExecuteServiceError(404, "not_found", "no such execution")
        try:
            status = ExecuteStatusV1.model_validate(json.loads(path.read_text("utf-8")))
        except _UNREADABLE as exc:
            raise ExecuteServiceError(
                409, "status_unavailable", "the execution's status is unreadable"
            ) from exc
        if status.execution_id != execution_id:
            raise ExecuteServiceError(
                409, "status_unavailable", "the stored status is another execution's"
            )
        return status

    def get_receipt(self, execution_id: str) -> ExecuteEvidenceReceiptV1:
        """The receipt only as HTTP, MCP and /seals serve it: sealed."""
        return ExecuteEvidenceReceiptV1.model_validate(
            self.sealed_receipt(execution_id)[0]
        )

    def receipt_body(
        self, execution_id: str, *, status: Optional[ExecuteStatusV1] = None
    ) -> dict[str, Any]:
        """The stored receipt exactly as on disk, validated: no defaults are
        added, so a receipt sealed before a later optional field still
        matches its seal byte for byte. ``status`` is the caller's own
        snapshot, so both judge the same terminal state."""
        if status is None:
            status = self._readable_status(execution_id)
        if status.state is not ExecuteLifecycleStateV1.TERMINAL:
            raise ExecuteServiceError(
                409,
                "receipt_not_ready",
                "execution is not terminal",
            )
        path = self._execution_path(execution_id) / "receipt.json"
        if not path.is_file():
            raise ExecuteServiceError(
                409,
                "receipt_not_ready",
                "terminal run still waits for trusted evidence",
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("receipt.json is not an object")
            assert_no_forbidden_keys(payload)
            ExecuteEvidenceReceiptV1.model_validate(payload)
        except _UNREADABLE as exc:
            raise ExecuteServiceError(
                409, "seal_unavailable", "the stored receipt is not a valid receipt"
            ) from exc
        return cast(dict[str, Any], payload)

    def _readable_status(self, execution_id: str) -> ExecuteStatusV1:
        """``get_status`` for a receipt: an unreadable or invalid status names
        no receipt, so it refuses with 409 rather than failing with 500."""
        try:
            return self.get_status(execution_id)
        except ExecuteServiceError as exc:
            if exc.error != "status_unavailable":
                raise
            raise ExecuteServiceError(
                409, "seal_unavailable", "the execution's status is unreadable"
            ) from exc

    def sealed_receipt(self, execution_id: str) -> tuple[dict[str, Any], str, bool]:
        """The stored receipt with its seal's issuer fingerprint and demo
        flag, refused unless that seal holds exactly this receipt for this
        execution. One status snapshot judges both the body and its seal."""
        status = self._readable_status(execution_id)
        body = self.receipt_body(execution_id, status=status)
        _bind_status(status, execution_id, body)
        try:
            fingerprint, demo = self.seal_issuer(
                execution_id,
                expected_receipt=body,
                expected_receipt_id=status.evidence_receipt_id,
            )
        except _UNREADABLE:
            fingerprint, demo = None, False
        if fingerprint is None or body.get("execution_id") != execution_id:
            # No readable seal, so no issuer to name: never this worker's key,
            # which a demo receipt was not signed with.
            raise ExecuteServiceError(
                409,
                "seal_unavailable",
                "the receipt's seal is missing or unreadable, so its issuer is unknown",
            )
        return body, fingerprint, demo

    def seal_issuer(
        self,
        execution_id: str,
        *,
        expected_receipt: Optional[dict[str, Any]] = None,
        expected_receipt_id: Optional[str] = None,
    ) -> tuple[Optional[str], bool]:
        """The stored seal's own issuer fingerprint, and whether the demo key
        signed it; ``(None, False)`` while there is no seal.

        Demo is the role recorded for the seal's issuer, so a seal stays a
        demo seal after the demo key changes; see ``_sealed_as_demo`` for
        when a seal is refused as ambiguous instead. ``expected_receipt``
        is the receipt the caller already read and serves: a seal that does
        not hold exactly those canonical bytes is refused, since another
        run's seal names its own issuer, not this receipt's. receipt.json is
        never read again here, so a swap between reads cannot pair them.
        ``expected_receipt_id`` is the receipt the caller's terminal status
        names; status is never read again here either.
        """
        stored = self._stored_seal(execution_id)
        if stored is None:
            return None, False
        seal, issuer_demo = stored
        if expected_receipt is not None and (
            not _same_receipt(expected_receipt, seal.receipt)
            or seal.receipt.get("execution_id") != execution_id
            or expected_receipt_id is None
            or expected_receipt_id != seal.receipt.get("receipt_id")
        ):
            raise ExecuteServiceError(
                409, "seal_unavailable", "the stored seal is for another receipt"
            )
        return seal.issuer_key_fingerprint, self._sealed_as_demo(
            execution_id, seal, issuer_demo
        )

    def _sealed_as_demo(
        self, execution_id: str, seal: SelfSignedSealV1, issuer_demo: bool
    ) -> bool:
        """Whether ``seal`` is a demo seal, refused unless that is certain.

        ``issuer_demo`` is the role recorded for the key that signed it. The
        index written with the seal must name this execution, this receipt
        and this issuer, and say demo or not in agreement with that role. A
        seal sealed before demo seals had their own key has an index with no
        demo flag, and was signed with the worker key whatever app it ran
        on: it is ambiguous, so it is refused, never served as an ordinary
        seal. Without an index only a demo issuer still decides, since
        labelling a seal demo never overstates it."""
        path = self._execution_path(execution_id) / "seal-index.json"
        try:
            index: Any = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if issuer_demo:
                return True
            index = None
        except _UNREADABLE:
            index = None
        if (
            not isinstance(index, dict)
            or not isinstance(index.get("demo"), bool)
            or index["demo"] is not issuer_demo
            or index.get("execution_id") != execution_id
            or index.get("receipt_id") != seal.receipt.get("receipt_id")
            or index.get("issuer_key_fingerprint") != seal.issuer_key_fingerprint
        ):
            raise ExecuteServiceError(
                409,
                "seal_unavailable",
                "the seal's demo role is unrecorded or contradicted, so it is "
                "not served",
            )
        return issuer_demo

    def get_seal(self, seal_id: str) -> SelfSignedSealV1:
        return self.get_seal_with_demo(seal_id)[0]

    def get_seal_with_demo(self, seal_id: str) -> tuple[SelfSignedSealV1, bool]:
        """The validated seal and whether it is a demo seal, from one read of
        seal.json, so the demo flag always describes the seal served."""
        execution_id = self._execution_id_for_seal(seal_id)
        stored_seal = self._stored_seal(execution_id)
        if stored_seal is None:
            raise ExecuteServiceError(404, "not_found", "no such seal")
        seal, issuer_demo = stored_seal
        receipt = seal.receipt
        try:
            stored = json.loads(
                (self._execution_path(execution_id) / "receipt.json").read_text(
                    encoding="utf-8"
                )
            )
        except _UNREADABLE:
            stored = None
        # The terminal status, never the seal itself, names the receipt.
        try:
            status: Optional[ExecuteStatusV1] = self.get_status(execution_id)
        except (*_UNREADABLE, ExecuteServiceError):
            status = None
        try:
            ExecuteEvidenceReceiptV1.model_validate(receipt)
        except ValueError as exc:
            raise ExecuteServiceError(
                409, "seal_unavailable", "the sealed receipt is not a valid receipt"
            ) from exc
        # Only a seal over this execution's own stored receipt, the one its
        # terminal status names, is this seal.
        if (
            not receipt
            or seal_id not in (receipt.get("receipt_id"), receipt.get("execution_id"))
            or receipt.get("execution_id") != execution_id
            or not isinstance(stored, dict)
            or not _same_receipt(stored, receipt)
        ):
            raise ExecuteServiceError(
                409, "seal_unavailable", "the stored seal is for another receipt"
            )
        _bind_status(status, execution_id, receipt)
        assert_no_forbidden_keys(receipt)
        return seal, self._sealed_as_demo(execution_id, seal, issuer_demo)

    def _stored_seal(
        self, execution_id: str
    ) -> Optional[tuple[SelfSignedSealV1, bool]]:
        """The validated stored seal whose signature verifies under the key
        it names, with that key's recorded demo role; ``None`` while there
        is no seal. Its role signature, by the same key, must bind that
        role to this execution and its receipt: a seal sealed before role
        binding is refused whatever ``seal-index.json`` says, since the
        index is unsigned."""
        path = self._execution_path(execution_id) / "seal.json"
        if not path.is_file():
            return None
        try:
            seal = SelfSignedSealV1.model_validate(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except _UNREADABLE as exc:
            # A malformed or unsigned seal names no issuer anyone can trust.
            raise ExecuteServiceError(
                409, "seal_unavailable", "the stored seal is malformed or incomplete"
            ) from exc
        issuer = self._issuer_key_and_role(seal.issuer_key_fingerprint)
        if (
            issuer is None
            or not verify_signature(
                issuer[0], _canonical_json(seal.receipt), seal.signature
            )
            or not verify_role_binding(
                issuer[0],
                seal.role_signature,
                demo=issuer[1],
                receipt_id=seal.receipt.get("receipt_id"),
                execution_id=execution_id,
            )
        ):
            raise ExecuteServiceError(
                409,
                "seal_unavailable",
                "the stored seal's signature or signed role binding does not "
                "verify under a known issuer key with a recorded role",
            )
        return seal, issuer[1]

    def _issuer_key_and_role(
        self, fingerprint: str
    ) -> Optional[tuple[Ed25519PublicKey, bool]]:
        """The public key of an issuer this worker has held and whether it
        was the demo key; ``None`` for a key it never held, or one archived
        without a role (a bare ``.pub``), whose seals are ambiguous."""
        for key, demo in ((self._key, False), (self._demo_key, True)):
            if fingerprint_of(key.public_key()) == fingerprint:
                return key.public_key(), demo
        return archived_issuer(self.data_dir, fingerprint)

    def _start(self, execution_id: str, request: ExecuteRequestV1) -> None:
        if self.process_inline:
            self._run(execution_id, request)
            return
        thread = threading.Thread(
            target=self._run,
            args=(execution_id, request),
            name=f"execute-ref-{execution_id}",
            daemon=True,
        )
        thread.start()

    def _run(self, execution_id: str, request: ExecuteRequestV1) -> None:
        # Before dispatch: no business effect is possible, so a fault here is
        # failed_platform and the caller may safely resubmit.
        try:
            self._write_status(
                ExecuteStatusV1(
                    execution_id=execution_id,
                    state=ExecuteLifecycleStateV1.RUNNING,
                    updated_at=_now(),
                )
            )
            admission = lookup_admission(
                self.data_dir,
                qualification_id=request.qualification_id,
                workflow_version=request.workflow_version,
                workflow_digest=request.workflow_digest,
                environment_id=request.environment_id,
                minimum_effect_strength=request.minimum_effect_strength.value,
            )
        except Exception as exc:
            self._finalize_fault(
                execution_id, request, _failed_platform_result(request, str(exc))
            )
            return
        # After dispatch: a write may have landed. Only an error the runner
        # marks as raised before any replay started keeps failed_platform.
        run_dir = self._execution_path(execution_id) / "run"
        try:
            result = self.runner(admission, request, run_dir)
        except DispatchError as exc:
            fault = (
                _failed_platform_result(request, str(exc))
                if exc.pre_effect
                else _reconciliation_required_result(request, str(exc))
            )
            demo = admission.synthetic or exc.demo_app
            self._finalize_fault(execution_id, request, fault, demo=demo)
            return
        except Exception as exc:
            self._finalize_fault(
                execution_id,
                request,
                _reconciliation_required_result(request, str(exc)),
                demo=admission.synthetic,
            )
            return
        demo = admission.synthetic or result.demo_app
        try:
            self._finalize(execution_id, request, result, demo=demo)
        except Exception as exc:
            self._finalize_fault(
                execution_id,
                request,
                _reconciliation_required_result(request, str(exc)),
                demo=demo,
            )

    def _finalize_fault(
        self,
        execution_id: str,
        request: ExecuteRequestV1,
        fault: DispatchResult,
        *,
        demo: bool = False,
    ) -> None:
        """Seal a fault receipt, or hand the run to a person if that fails.

        Without a sealed receipt the run cannot be terminal. It must not stay
        ``running`` either: nothing would ever move it on, and a client would
        poll forever. ``waiting_for_reconciliation`` tells the caller that a
        person has to check the record before anything is retried.
        """
        try:
            self._finalize(execution_id, request, fault, demo=demo)
        except Exception:
            logger.exception(
                "could not seal the fault receipt for %s; waiting for reconciliation",
                execution_id,
            )
            try:
                self._write_status(
                    ExecuteStatusV1(
                        execution_id=execution_id,
                        state=ExecuteLifecycleStateV1.WAITING_FOR_RECONCILIATION,
                        updated_at=_now(),
                    )
                )
            except Exception:
                logger.exception(
                    "could not record waiting_for_reconciliation for %s",
                    execution_id,
                )

    def _finalize(
        self,
        execution_id: str,
        request: ExecuteRequestV1,
        result: DispatchResult,
        *,
        demo: bool = False,
    ) -> None:
        receipt_id = _new_id("receipt")
        issued_at = _now()
        contracts = ExecuteEvidenceContractV1(
            authorization_passed=result.authorization_passed,
            identity_passed=result.identity_passed,
            postcondition_passed=result.postcondition_passed,
            effect_passed=result.effect_passed,
            minimum_effect_strength=result.minimum_effect_strength,
            observed_effect_strength=result.observed_effect_strength,
            model_used=result.model_used,
            external_network_used=result.external_network_used,
        )
        receipt = ExecuteEvidenceReceiptV1(
            receipt_id=receipt_id,
            execution_id=execution_id,
            workflow_digest=result.workflow_digest,
            workflow_version=request.workflow_version,
            qualification_id=request.qualification_id,
            environment_id=request.environment_id,
            runner_id=_new_id("runner"),
            nonce=_new_id("nonce"),
            oracle_tier=_oracle_tier(result.observed_effect_strength),
            outcome=result.outcome,
            contracts=contracts,
            delivery_uncertain=result.delivery_uncertain,
            compensation_effect_verified=result.compensation_effect_verified,
            evidence_digest=result.evidence_digest,
            issued_at=issued_at,
        )
        payload = receipt.model_dump(mode="json")
        assert_no_forbidden_keys(payload)
        seal = seal_receipt(
            self._demo_key if demo else self._key,
            payload,
            demo=demo,
            execution_id=execution_id,
        )
        directory = self._execution_path(execution_id)
        self._write_json(directory / "receipt.json", payload)
        self._write_json(directory / "seal.json", seal.model_dump(mode="json"))
        self._write_json(
            directory / "seal-index.json",
            {
                "receipt_id": receipt_id,
                "execution_id": execution_id,
                "demo": demo,
                "issuer_key_fingerprint": seal.issuer_key_fingerprint,
            },
        )
        self._write_status(
            ExecuteStatusV1(
                execution_id=execution_id,
                state=ExecuteLifecycleStateV1.TERMINAL,
                terminal_outcome=result.outcome,
                evidence_receipt_id=receipt_id,
                updated_at=issued_at,
            )
        )

    def _execution_id_for_seal(self, seal_id: str) -> str:
        direct = self.data_dir / "executions" / seal_id / "seal.json"
        if direct.is_file():
            return seal_id
        for status_path in (self.data_dir / "executions").glob("*/status.json"):
            try:
                status = ExecuteStatusV1.model_validate(
                    json.loads(status_path.read_text(encoding="utf-8"))
                )
            except _UNREADABLE:
                continue
            if status.evidence_receipt_id == seal_id:
                # The directory names the execution; the status it holds is
                # then checked against it like any other.
                return status_path.parent.name
        raise ExecuteServiceError(404, "not_found", "no such seal")

    def _execution_path(self, execution_id: str) -> Path:
        return self.data_dir / "executions" / execution_id

    def _read_idempotency(self, key: str) -> Optional[dict[str, str]]:
        path = self.data_dir / "idempotency" / f"{key}.json"
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        return {
            "execution_id": str(payload["execution_id"]),
            "request_digest": str(payload["request_digest"]),
        }

    def _write_status(self, status: ExecuteStatusV1) -> None:
        self._write_json(
            self._execution_path(status.execution_id) / "status.json",
            status.model_dump(mode="json"),
        )

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)


def seal_receipt(
    key: Ed25519PrivateKey,
    payload: dict[str, Any],
    *,
    demo: bool,
    execution_id: str,
) -> SelfSignedSealV1:
    """Seal ``payload`` with ``key``. ``signature`` covers the canonical
    receipt bytes alone, exactly what offline verifiers check;
    ``role_signature`` binds the key's role to this execution and receipt,
    so the seal itself, not the unsigned index beside it, says which role
    signed it."""
    return SelfSignedSealV1(
        issuer_key_fingerprint=fingerprint_of(key.public_key()),
        signature=sign_bytes(key, _canonical_json(payload)),
        role_signature=sign_role_binding(
            key,
            demo=demo,
            # Always present on a receipt this worker seals; ``get`` only so
            # a test can re-seal a deliberately emptied one.
            receipt_id=str(payload.get("receipt_id", "")),
            execution_id=execution_id,
        ),
        production_seal=False,
        meter_usd=0.0,
        receipt=payload,
    )


def _bind_status(
    status: Optional[ExecuteStatusV1], execution_id: str, receipt: dict[str, Any]
) -> None:
    """Refuse ``receipt`` unless this execution's terminal status names it:
    the same execution, receipt id and outcome."""
    outcome = status.terminal_outcome if status is not None else None
    if (
        status is None
        or status.state is not ExecuteLifecycleStateV1.TERMINAL
        or status.execution_id != execution_id
        or status.evidence_receipt_id is None
        or status.evidence_receipt_id != receipt.get("receipt_id")
        or outcome is None
        or outcome.value != receipt.get("outcome")
    ):
        raise ExecuteServiceError(
            409,
            "seal_unavailable",
            "the execution's terminal status does not name this receipt",
        )


def _oracle_tier(observed: object | None) -> Literal[0, 1, 2, 3]:
    return cast(
        Literal[0, 1, 2, 3],
        int(oracle_tier_from_effect_strength(observed)),
    )


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _canonical_request(request: ExecuteRequestV1) -> bytes:
    return _canonical_json(request.model_dump(mode="json"))


def _same_receipt(a: Any, b: Any) -> bool:
    """Equal as signed canonical JSON bytes: ``True`` is not ``1`` here."""
    try:
        return _canonical_json(a) == _canonical_json(b)
    except (TypeError, ValueError):
        return False


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _failed_platform_result(request: ExecuteRequestV1, tag: str) -> DispatchResult:
    from openadapt_flow.execute.dispatch import _result

    return _result(
        outcome=ExecuteTerminalOutcomeV1.FAILED_PLATFORM,
        authorization_passed=False,
        identity_passed=False,
        postcondition_passed=False,
        effect_passed=False,
        minimum_effect_strength=request.minimum_effect_strength,
        observed_effect_strength=None,
        workflow_digest=request.workflow_digest,
        evidence_tag=f"platform-fault:{tag[:64]}",
    )


def _reconciliation_required_result(
    request: ExecuteRequestV1, tag: str
) -> DispatchResult:
    """A fault after dispatch: the effect is unknown, so never claim none."""
    from openadapt_flow.execute.dispatch import _result

    return _result(
        outcome=ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED,
        authorization_passed=False,
        identity_passed=False,
        postcondition_passed=False,
        effect_passed=False,
        minimum_effect_strength=request.minimum_effect_strength,
        observed_effect_strength=None,
        workflow_digest=request.workflow_digest,
        evidence_tag=f"post-dispatch-fault:{tag[:64]}",
        delivery_uncertain=True,
    )


def default_data_dir() -> Path:
    return Path.home() / ".openadapt" / "execute-ref"
