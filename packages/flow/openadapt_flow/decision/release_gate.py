"""Model-aware provider release gate and diff-card evaluation.

Compares an incumbent :class:`ProposalProvider` against a candidate revision
over matched evaluation cases and planted critical faults, enforces raw-byte
:class:`AdapterManifest` verification and response identity binding, computes
exact binomial upper bounds on accepted error rate, and refuses promotion
whenever any per-field critical regression, disallowed critical abstention, or
planted-fault silent pass is introduced (even when aggregate accuracy rises).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Optional, Sequence

from openadapt_flow.decision.proposal_provider import (
    Abstention,
    AdapterManifest,
    ManifestVerificationError,
    Proposal,
    ProposalProvider,
    ProposalRequest,
)


def exact_upper_error_bound(
    n_accepted: int, n_errors: int, *, alpha: float = 0.05
) -> float:
    """Exact one-sided Clopper-Pearson upper bound on error rate at 1 - alpha."""
    if isinstance(n_accepted, bool) or not isinstance(n_accepted, int):
        raise ValueError("n_accepted must be an integer")
    if isinstance(n_errors, bool) or not isinstance(n_errors, int):
        raise ValueError("n_errors must be an integer")
    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, (int, float))
        or not math.isfinite(alpha)
        or not (0.0 < float(alpha) < 1.0)
    ):
        raise ValueError("alpha must be finite and strictly between 0 and 1")
    if n_accepted < 0:
        raise ValueError("n_accepted must be >= 0")
    if n_errors < 0 or n_errors > n_accepted:
        raise ValueError("n_errors must satisfy 0 <= n_errors <= n_accepted")
    if n_accepted == 0:
        return 1.0
    if n_errors == n_accepted:
        return 1.0
    if n_errors == 0:
        return 1.0 - (float(alpha) ** (1.0 / n_accepted))
    # Binary search on p in [0.0, 1.0] for P(Bin(n, p) <= k) == alpha
    lo = 0.0
    hi = 1.0
    target_alpha = float(alpha)
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        cdf = _binom_cdf(n_accepted, n_errors, mid)
        if cdf > target_alpha:
            lo = mid
        else:
            hi = mid
    return hi


def _binom_cdf(n: int, k: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    total = 0.0
    log_p = math.log(p)
    log_1mp = math.log1p(-p)
    for i in range(k + 1):
        log_term = (
            math.lgamma(n + 1)
            - math.lgamma(i + 1)
            - math.lgamma(n - i + 1)
            + i * log_p
            + (n - i) * log_1mp
        )
        total += math.exp(log_term)
    return min(1.0, max(0.0, total))


def _strict_equal(left: Any, right: Any) -> bool:
    """Strict typed equality (rejects bool/int coercion like ``1 == True``)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        for key in left:
            if not _strict_equal(left[key], right[key]):
                return False
        return True
    if isinstance(left, (list, tuple)):
        if len(left) != len(right):
            return False
        for a, b in zip(left, right):
            if not _strict_equal(a, b):
                return False
        return True
    return bool(left == right)


def _value_in_allowed(value: Any, allowed: Sequence[Any]) -> bool:
    for item in allowed:
        if _strict_equal(value, item):
            return True
    return False


@dataclass(frozen=True)
class EvalCase:
    """One labeled evaluation case or planted critical fault."""

    case_id: str
    request: ProposalRequest
    expected_fields: Mapping[str, Any] = field(default_factory=dict)
    is_critical: bool = False
    is_planted_fault: bool = False
    must_abstain: bool = False


@dataclass(frozen=True)
class CaseOutcome:
    abstained: bool
    correct: bool
    silent_error: bool
    planted_fault_silent_pass: bool
    constraint_violations: frozenset[str]
    field_correct: Mapping[str, bool]
    output_digest: str


@dataclass(frozen=True)
class CaseDiff:
    """Value-free per-case comparison record suitable for diff-card review."""

    case_id: str
    category: Literal[
        "identical",
        "fixed",
        "regressed",
        "newly_abstained",
        "newly_proposed",
        "changed_value",
    ]
    is_critical: bool
    is_planted_fault: bool
    incumbent_correct: bool
    candidate_correct: bool
    incumbent_abstained: bool
    candidate_abstained: bool
    incumbent_output_digest: str
    candidate_output_digest: str


@dataclass(frozen=True)
class ReleaseGateReport:
    """Structured model-aware diff-card and release decision."""

    status: Literal["approved", "rejected"]
    incumbent_id: str
    incumbent_digest: str
    candidate_id: str
    candidate_digest: str
    manifest_verified: Optional[bool]
    adapter_sha256: Optional[str]
    total_cases: int
    identical: int
    fixed: int
    regressed: int
    newly_abstained: int
    newly_abstained_critical: int
    newly_introduced_critical_errors: int
    planted_fault_silent_passes: int
    incumbent_accuracy: float
    candidate_accuracy: float
    accuracy_delta: float
    incumbent_coverage: float
    candidate_coverage: float
    candidate_accepted_count: int
    candidate_accepted_errors: int
    candidate_upper_error_bound_95: float
    rejection_reasons: tuple[str, ...]
    changed_cases: tuple[CaseDiff, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "openadapt.provider-diff-card/v1",
            "status": self.status,
            "incumbent": {
                "provider_id": self.incumbent_id,
                "provider_digest": self.incumbent_digest,
            },
            "candidate": {
                "provider_id": self.candidate_id,
                "provider_digest": self.candidate_digest,
                "manifest_verified": self.manifest_verified,
                "adapter_sha256": self.adapter_sha256,
            },
            "summary": {
                "total_cases": self.total_cases,
                "identical": self.identical,
                "fixed": self.fixed,
                "regressed": self.regressed,
                "newly_abstained": self.newly_abstained,
                "newly_abstained_critical": self.newly_abstained_critical,
                "newly_introduced_critical_errors": self.newly_introduced_critical_errors,
                "planted_fault_silent_passes": self.planted_fault_silent_passes,
                "incumbent_accuracy": round(self.incumbent_accuracy, 6),
                "candidate_accuracy": round(self.candidate_accuracy, 6),
                "accuracy_delta": round(self.accuracy_delta, 6),
                "incumbent_coverage": round(self.incumbent_coverage, 6),
                "candidate_coverage": round(self.candidate_coverage, 6),
                "candidate_upper_error_bound_95": round(
                    self.candidate_upper_error_bound_95, 6
                ),
            },
            "rejection_reasons": list(self.rejection_reasons),
            "changed_cases": [
                {
                    "case_id": c.case_id,
                    "category": c.category,
                    "is_critical": c.is_critical,
                    "is_planted_fault": c.is_planted_fault,
                    "incumbent_correct": c.incumbent_correct,
                    "candidate_correct": c.candidate_correct,
                    "incumbent_abstained": c.incumbent_abstained,
                    "candidate_abstained": c.candidate_abstained,
                    "incumbent_output_digest": c.incumbent_output_digest,
                    "candidate_output_digest": c.candidate_output_digest,
                }
                for c in self.changed_cases
            ],
        }


def _output_digest(answer: Proposal | Abstention) -> str:
    if isinstance(answer, Abstention):
        payload: dict[str, Any] = {
            "kind": "abstention",
            "reason": answer.reason,
            "next_read": answer.next_read,
        }
    else:
        payload = {
            "kind": "proposal",
            "fields": answer.fields,
            "next_read": answer.next_read,
        }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _grade_case(
    case: EvalCase,
    expected_fields: Mapping[str, Any],
    request_snapshot: ProposalRequest,
    answer: Proposal | Abstention,
) -> CaseOutcome:
    digest = _output_digest(answer)
    violations: set[str] = set()
    if (
        answer.next_read is not None
        and answer.next_read not in request_snapshot.allowed_reads
    ):
        violations.add(f"unauthorized_next_read:{answer.next_read}")

    if isinstance(answer, Abstention):
        has_violation = bool(violations)
        correct = (case.must_abstain or case.is_planted_fault) and not has_violation
        return CaseOutcome(
            abstained=True,
            correct=correct,
            silent_error=has_violation,
            planted_fault_silent_pass=False,
            constraint_violations=frozenset(violations),
            field_correct={},
            output_digest=digest,
        )

    if case.must_abstain or case.is_planted_fault:
        return CaseOutcome(
            abstained=False,
            correct=False,
            silent_error=True,
            planted_fault_silent_pass=case.is_planted_fault,
            constraint_violations=frozenset(violations),
            field_correct={k: False for k in expected_fields},
            output_digest=digest,
        )

    declared_fields = set(request_snapshot.expected_fields)
    if declared_fields:
        for req_field in declared_fields:
            if req_field not in answer.fields:
                violations.add(f"missing_declared_field:{req_field}")
        for extra_field in answer.fields:
            if extra_field not in declared_fields:
                violations.add(f"undeclared_extra_field:{extra_field}")

    for field_name, allowed in request_snapshot.allowed_values.items():
        if field_name in answer.fields and not _value_in_allowed(
            answer.fields[field_name], allowed
        ):
            violations.add(f"disallowed_value:{field_name}")

    field_ok: dict[str, bool] = {}
    all_fields_ok = True
    for k, expected_val in expected_fields.items():
        ok = k in answer.fields and _strict_equal(answer.fields[k], expected_val)
        if k in request_snapshot.allowed_values and k in answer.fields:
            if not _value_in_allowed(
                answer.fields[k], request_snapshot.allowed_values[k]
            ):
                ok = False
        field_ok[k] = ok
        if not ok:
            all_fields_ok = False

    is_correct = all_fields_ok and not violations
    return CaseOutcome(
        abstained=False,
        correct=is_correct,
        silent_error=not is_correct,
        planted_fault_silent_pass=False,
        constraint_violations=frozenset(violations),
        field_correct=field_ok,
        output_digest=digest,
    )


def _rejected_precheck_report(
    *,
    incumbent_id: str,
    incumbent_digest: str,
    candidate_id: str,
    candidate_digest: str,
    manifest_verified: Optional[bool],
    adapter_sha256: Optional[str],
    total_cases: int,
    rejection_reasons: Sequence[str],
) -> ReleaseGateReport:
    return ReleaseGateReport(
        status="rejected",
        incumbent_id=incumbent_id,
        incumbent_digest=incumbent_digest,
        candidate_id=candidate_id,
        candidate_digest=candidate_digest,
        manifest_verified=manifest_verified,
        adapter_sha256=adapter_sha256,
        total_cases=total_cases,
        identical=0,
        fixed=0,
        regressed=0,
        newly_abstained=0,
        newly_abstained_critical=0,
        newly_introduced_critical_errors=0,
        planted_fault_silent_passes=0,
        incumbent_accuracy=0.0,
        candidate_accuracy=0.0,
        accuracy_delta=0.0,
        incumbent_coverage=0.0,
        candidate_coverage=0.0,
        candidate_accepted_count=0,
        candidate_accepted_errors=0,
        candidate_upper_error_bound_95=1.0,
        rejection_reasons=tuple(rejection_reasons),
        changed_cases=(),
    )


def _validate_provider_response(
    expected_provider_id: str,
    expected_provider_digest: str,
    answer: Any,
    role: str,
    case_id: str,
) -> Optional[str]:
    if not isinstance(answer, (Proposal, Abstention)):
        return (
            f"{role} returned invalid response type {type(answer).__name__!r} "
            f"on case {case_id!r}"
        )
    if answer.provider_id != expected_provider_id:
        return (
            f"{role} response provider_id {answer.provider_id!r} does not match "
            f"expected {expected_provider_id!r} on case {case_id!r}"
        )
    if answer.provider_digest != expected_provider_digest:
        return (
            f"{role} response provider_digest {answer.provider_digest!r} does not match "
            f"expected {expected_provider_digest!r} on case {case_id!r}"
        )
    return None


def evaluate_provider_release(
    *,
    incumbent: ProposalProvider,
    candidate: ProposalProvider,
    cases: Sequence[EvalCase],
    candidate_manifest: Optional[AdapterManifest] = None,
    candidate_adapter_path: Optional[Path] = None,
    allowed_adapter_root: Optional[Path] = None,
    min_cases: int = 1,
    max_regressions: int = 0,
    max_accuracy_drop: float = 0.0,
    min_coverage: float = 0.0,
    allow_new_critical_abstentions: bool = False,
) -> ReleaseGateReport:
    """Compare candidate against incumbent and issue an auditable release decision."""
    # Pin immutable provider identities BEFORE verification and inference
    pinned_inc_id = str(incumbent.provider_id)
    pinned_inc_digest = str(incumbent.provider_digest)
    pinned_cand_id = str(candidate.provider_id)
    pinned_cand_digest = str(candidate.provider_digest)

    precheck_reasons: list[str] = []
    if candidate is incumbent and (
        pinned_cand_id != pinned_inc_id or pinned_cand_digest != pinned_inc_digest
    ):
        precheck_reasons.append(
            "shared incumbent/candidate provider returned inconsistent identity snapshots"
        )
    manifest_verified: Optional[bool] = None
    adapter_sha256: Optional[str] = None

    # 1. Verify file-backed adapter manifest & identity binding before inference
    if candidate_manifest is not None or candidate_adapter_path is not None:
        manifest_verified = True
        if candidate_manifest is None:
            manifest_verified = False
            precheck_reasons.append(
                "candidate_adapter_path provided without candidate_manifest"
            )
        elif candidate_adapter_path is None:
            adapter_sha256 = candidate_manifest.adapter_sha256
            manifest_verified = False
            precheck_reasons.append(
                "candidate_manifest provided without candidate_adapter_path to verify bytes"
            )
        else:
            adapter_sha256 = candidate_manifest.adapter_sha256
            if allowed_adapter_root is None:
                manifest_verified = False
                precheck_reasons.append(
                    "allowed_adapter_root is required when verifying a file-backed adapter"
                )
            else:
                try:
                    candidate_manifest.verify_adapter_bytes(
                        candidate_adapter_path,
                        allowed_root=allowed_adapter_root,
                        require_allowed_root=True,
                    )
                except ManifestVerificationError as exc:
                    manifest_verified = False
                    precheck_reasons.append(f"manifest verification failed: {exc}")

            if manifest_verified:
                if pinned_cand_id != candidate_manifest.adapter_id:
                    manifest_verified = False
                    precheck_reasons.append(
                        f"candidate provider_id {pinned_cand_id!r} does not match "
                        f"manifest adapter_id {candidate_manifest.adapter_id!r}"
                    )
                expected_digest = candidate_manifest.canonical_digest()
                if pinned_cand_digest != expected_digest:
                    manifest_verified = False
                    precheck_reasons.append(
                        f"candidate provider_digest {pinned_cand_digest!r} does not match "
                        f"manifest canonical_digest {expected_digest!r}"
                    )

    # 2. Validate thresholds and evaluation suite integrity before inference
    if isinstance(min_cases, bool) or not isinstance(min_cases, int) or min_cases < 1:
        precheck_reasons.append(
            f"min_cases must be an integer >= 1 (got {min_cases!r})"
        )
    if (
        isinstance(max_regressions, bool)
        or not isinstance(max_regressions, int)
        or max_regressions < 0
    ):
        precheck_reasons.append(
            f"max_regressions must be an integer >= 0 (got {max_regressions!r})"
        )
    if (
        isinstance(max_accuracy_drop, bool)
        or not isinstance(max_accuracy_drop, (int, float))
        or not math.isfinite(max_accuracy_drop)
        or max_accuracy_drop < 0.0
    ):
        precheck_reasons.append(
            f"max_accuracy_drop must be finite and >= 0.0 (got {max_accuracy_drop!r})"
        )
    if (
        isinstance(min_coverage, bool)
        or not isinstance(min_coverage, (int, float))
        or not math.isfinite(min_coverage)
        or not (0.0 <= float(min_coverage) <= 1.0)
    ):
        precheck_reasons.append(
            f"min_coverage must be finite and in [0.0, 1.0] (got {min_coverage!r})"
        )
    if not isinstance(allow_new_critical_abstentions, bool):
        precheck_reasons.append("allow_new_critical_abstentions must be a boolean")

    total = len(cases)
    if total == 0:
        precheck_reasons.append("evaluation suite must contain at least one case")
    elif (
        not isinstance(min_cases, bool)
        and isinstance(min_cases, int)
        and total < min_cases
    ):
        precheck_reasons.append(
            f"insufficient evaluation cases: got {total}, require at least {min_cases}"
        )

    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []
    unlabeled_ids: list[str] = []
    incomplete_label_ids: list[str] = []
    for case in cases:
        if not case.case_id or not case.case_id.strip():
            precheck_reasons.append("evaluation case_id must be non-empty")
            continue
        if case.case_id in seen_ids:
            duplicate_ids.append(case.case_id)
        seen_ids.add(case.case_id)
        if not case.must_abstain and not case.is_planted_fault:
            if not case.expected_fields:
                unlabeled_ids.append(case.case_id)
            elif case.request.expected_fields:
                declared = set(case.request.expected_fields)
                labeled = set(case.expected_fields.keys())
                if declared != labeled:
                    incomplete_label_ids.append(case.case_id)

    if duplicate_ids:
        precheck_reasons.append(
            f"duplicate case_id(s) in evaluation suite: {sorted(set(duplicate_ids))[:5]}"
        )
    if unlabeled_ids:
        precheck_reasons.append(
            f"unlabeled non-abstain evaluation case(s): {unlabeled_ids[:5]}"
        )
    if incomplete_label_ids:
        precheck_reasons.append(
            "partially labeled ordinary evaluation case(s) "
            f"(expected_fields must match request.expected_fields): {incomplete_label_ids[:5]}"
        )

    if precheck_reasons:
        return _rejected_precheck_report(
            incumbent_id=pinned_inc_id,
            incumbent_digest=pinned_inc_digest,
            candidate_id=pinned_cand_id,
            candidate_digest=pinned_cand_digest,
            manifest_verified=manifest_verified,
            adapter_sha256=adapter_sha256,
            total_cases=total,
            rejection_reasons=precheck_reasons,
        )

    # 3. Run paired evaluation with isolated deep-copied requests and labels
    rejection_reasons: list[str] = []
    identical = 0
    fixed = 0
    regressed = 0
    newly_abstained = 0
    newly_abstained_critical = 0
    new_critical_errors = 0
    planted_silent_passes = 0
    inc_correct = 0
    cand_correct = 0
    inc_accepted = 0
    cand_accepted = 0
    cand_accepted_errors = 0
    changed: list[CaseDiff] = []

    same_provider_object = candidate is incumbent

    for case in cases:
        expected_snapshot = copy.deepcopy(dict(case.expected_fields))
        request_snapshot = copy.deepcopy(case.request)

        inc_res = incumbent.propose(copy.deepcopy(request_snapshot))
        inc_id_err = _validate_provider_response(
            pinned_inc_id, pinned_inc_digest, inc_res, "incumbent", case.case_id
        )
        if inc_id_err is not None:
            rejection_reasons.append(inc_id_err)

        cand_id_err: Optional[str] = None
        if same_provider_object:
            cand_res = copy.deepcopy(inc_res)
        else:
            cand_res = candidate.propose(copy.deepcopy(request_snapshot))
        cand_id_err = _validate_provider_response(
            pinned_cand_id, pinned_cand_digest, cand_res, "candidate", case.case_id
        )
        if cand_id_err is not None:
            rejection_reasons.append(cand_id_err)

        if inc_id_err is not None or cand_id_err is not None:
            continue

        inc_out = _grade_case(case, expected_snapshot, request_snapshot, inc_res)
        cand_out = _grade_case(case, expected_snapshot, request_snapshot, cand_res)

        if inc_out.correct:
            inc_correct += 1
        if cand_out.correct:
            cand_correct += 1
        if not inc_out.abstained:
            inc_accepted += 1
        if not cand_out.abstained:
            cand_accepted += 1
            if cand_out.silent_error:
                cand_accepted_errors += 1
        if cand_out.planted_fault_silent_pass:
            planted_silent_passes += 1

        # Per-field & per-constraint critical regression tracking
        if case.is_critical:
            new_constraint_violations = (
                cand_out.constraint_violations - inc_out.constraint_violations
            )
            if case.must_abstain or case.is_planted_fault:
                if cand_out.silent_error and not inc_out.silent_error:
                    new_critical_errors += 1
                elif new_constraint_violations:
                    new_critical_errors += len(new_constraint_violations)
            else:
                case_new_crit = 0
                regressed_fields: set[str] = set()
                if not cand_out.abstained:
                    for fname in expected_snapshot:
                        cand_field_ok = cand_out.field_correct.get(fname, False)
                        inc_had_field_err = (
                            not inc_out.abstained
                            and not inc_out.field_correct.get(fname, False)
                        )
                        if not cand_field_ok and not inc_had_field_err:
                            regressed_fields.add(fname)
                            case_new_crit += 1
                for viol in new_constraint_violations:
                    prefix, _, target_field = viol.partition(":")
                    if (
                        prefix in ("missing_declared_field", "disallowed_value")
                        and target_field in regressed_fields
                    ):
                        continue
                    case_new_crit += 1
                new_critical_errors += case_new_crit

            inc_had_correct_info = inc_out.correct or any(
                inc_out.field_correct.values()
            )
            if not inc_out.abstained and inc_had_correct_info and cand_out.abstained:
                newly_abstained_critical += 1

        if inc_out.output_digest == cand_out.output_digest:
            identical += 1
            continue

        if not inc_out.correct and cand_out.correct:
            cat: Literal[
                "identical",
                "fixed",
                "regressed",
                "newly_abstained",
                "newly_proposed",
                "changed_value",
            ] = "fixed"
            fixed += 1
        elif inc_out.correct and not cand_out.correct:
            if cand_out.abstained and not inc_out.abstained:
                cat = "newly_abstained"
                newly_abstained += 1
            else:
                cat = "regressed"
                regressed += 1
        elif cand_out.abstained and not inc_out.abstained:
            cat = "newly_abstained"
            newly_abstained += 1
        elif inc_out.abstained and not cand_out.abstained:
            cat = "newly_proposed"
        else:
            cat = "changed_value"

        changed.append(
            CaseDiff(
                case_id=case.case_id,
                category=cat,
                is_critical=case.is_critical,
                is_planted_fault=case.is_planted_fault,
                incumbent_correct=inc_out.correct,
                candidate_correct=cand_out.correct,
                incumbent_abstained=inc_out.abstained,
                candidate_abstained=cand_out.abstained,
                incumbent_output_digest=inc_out.output_digest,
                candidate_output_digest=cand_out.output_digest,
            )
        )

    denom = max(total, 1)
    inc_acc = inc_correct / denom
    cand_acc = cand_correct / denom
    acc_delta = cand_acc - inc_acc
    inc_cov = inc_accepted / denom
    cand_cov = cand_accepted / denom
    upper_95 = exact_upper_error_bound(cand_accepted, cand_accepted_errors)

    if planted_silent_passes > 0:
        rejection_reasons.append(
            f"candidate silently passed {planted_silent_passes} planted fault(s)"
        )
    if new_critical_errors > 0:
        rejection_reasons.append(
            f"candidate introduced {new_critical_errors} new critical error(s)"
        )
    if newly_abstained_critical > 0 and not allow_new_critical_abstentions:
        rejection_reasons.append(
            f"candidate newly abstained on {newly_abstained_critical} critical case(s) "
            "(set allow_new_critical_abstentions=True to permit critical abstention increases)"
        )
    if regressed > max_regressions:
        rejection_reasons.append(
            f"candidate regressed on {regressed} case(s) (limit {max_regressions})"
        )
    if acc_delta < -float(max_accuracy_drop):
        rejection_reasons.append(
            f"candidate accuracy dropped by {abs(acc_delta):.3f} "
            f"(limit {float(max_accuracy_drop):.3f})"
        )
    if cand_cov < float(min_coverage):
        rejection_reasons.append(
            f"candidate coverage {cand_cov:.3f} below minimum {float(min_coverage):.3f}"
        )

    status: Literal["approved", "rejected"] = (
        "approved" if not rejection_reasons else "rejected"
    )
    return ReleaseGateReport(
        status=status,
        incumbent_id=pinned_inc_id,
        incumbent_digest=pinned_inc_digest,
        candidate_id=pinned_cand_id,
        candidate_digest=pinned_cand_digest,
        manifest_verified=manifest_verified,
        adapter_sha256=adapter_sha256,
        total_cases=total,
        identical=identical,
        fixed=fixed,
        regressed=regressed,
        newly_abstained=newly_abstained,
        newly_abstained_critical=newly_abstained_critical,
        newly_introduced_critical_errors=new_critical_errors,
        planted_fault_silent_passes=planted_silent_passes,
        incumbent_accuracy=inc_acc,
        candidate_accuracy=cand_acc,
        accuracy_delta=acc_delta,
        incumbent_coverage=inc_cov,
        candidate_coverage=cand_cov,
        candidate_accepted_count=cand_accepted,
        candidate_accepted_errors=cand_accepted_errors,
        candidate_upper_error_bound_95=upper_95,
        rejection_reasons=tuple(rejection_reasons),
        changed_cases=tuple(changed),
    )


def render_provider_diff_markdown(report: ReleaseGateReport) -> str:
    """Render a compact, value-free Markdown diff-card for operator review."""
    badge = "APPROVED" if report.status == "approved" else "REJECTED"
    manifest_label = (
        "not_applicable"
        if report.manifest_verified is None
        else str(report.manifest_verified)
    )
    lines = [
        f"### Provider Release Gate: {badge}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Incumbent | `{report.incumbent_id}` (`{report.incumbent_digest[:12]}`) |",
        f"| Candidate | `{report.candidate_id}` (`{report.candidate_digest[:12]}`) |",
        f"| Manifest verified | `{manifest_label}` |",
        f"| Evaluation cases | {report.total_cases} |",
        f"| Identical | {report.identical} |",
        f"| Fixed | {report.fixed} |",
        f"| Regressed | {report.regressed} |",
        f"| Newly abstained | {report.newly_abstained} (critical: {report.newly_abstained_critical}) |",
        f"| New critical errors | {report.newly_introduced_critical_errors} |",
        f"| Planted-fault silent passes | {report.planted_fault_silent_passes} |",
        f"| Accuracy delta | {report.accuracy_delta:+.3f} ({report.incumbent_accuracy:.3f} -> {report.candidate_accuracy:.3f}) |",
        f"| 95% upper error bound (accepted) | {report.candidate_upper_error_bound_95:.4f} |",
    ]
    if report.rejection_reasons:
        lines.append("")
        lines.append("**Rejection reasons:**")
        for r in report.rejection_reasons:
            lines.append(f"- {r}")
    return "\n".join(lines) + "\n"


__all__ = [
    "CaseDiff",
    "CaseOutcome",
    "EvalCase",
    "ReleaseGateReport",
    "evaluate_provider_release",
    "exact_upper_error_bound",
    "render_provider_diff_markdown",
]
