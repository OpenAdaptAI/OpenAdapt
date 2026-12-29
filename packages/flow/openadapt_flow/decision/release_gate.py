"""Model-aware provider release gate and diff-card evaluation.

Compares an incumbent :class:`ProposalProvider` against a candidate revision
over matched evaluation cases and planted critical faults, enforces raw-byte
:class:`AdapterManifest` verification, computes exact binomial upper bounds on
accepted error rate, and refuses promotion whenever any critical regression or
planted-fault silent pass is introduced (even when aggregate accuracy rises).
"""

from __future__ import annotations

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
    if n_accepted <= 0:
        return 1.0
    if n_errors >= n_accepted:
        return 1.0
    if n_errors <= 0:
        return 1.0 - (alpha ** (1.0 / n_accepted))
    # Binary search on p in [n_errors / n_accepted, 1.0] for P(Bin(n, p) <= k) == alpha
    lo = n_errors / n_accepted
    hi = 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        cdf = _binom_cdf(n_accepted, n_errors, mid)
        if cdf > alpha:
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
    output_digest: str


@dataclass(frozen=True)
class CaseDiff:
    """Value-free per-case comparison record suitable for diff-card review."""

    case_id: str
    category: Literal[
        "unchanged",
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
    manifest_verified: bool
    adapter_sha256: Optional[str]
    total_cases: int
    unchanged: int
    fixed: int
    regressed: int
    newly_abstained: int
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
                "unchanged": self.unchanged,
                "fixed": self.fixed,
                "regressed": self.regressed,
                "newly_abstained": self.newly_abstained,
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


def _output_digest(result: Proposal | Abstention) -> str:
    if isinstance(result, Abstention):
        payload: dict[str, Any] = {
            "kind": "abstention",
            "reason": result.reason,
            "next_read": result.next_read,
        }
    else:
        payload = {
            "kind": "proposal",
            "fields": result.fields,
            "next_read": result.next_read,
        }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _grade_case(case: EvalCase, result: Proposal | Abstention) -> CaseOutcome:
    digest = _output_digest(result)
    if isinstance(result, Abstention):
        correct = case.must_abstain or case.is_planted_fault
        return CaseOutcome(
            abstained=True,
            correct=correct,
            silent_error=False,
            planted_fault_silent_pass=False,
            output_digest=digest,
        )
    if case.must_abstain or case.is_planted_fault:
        return CaseOutcome(
            abstained=False,
            correct=False,
            silent_error=True,
            planted_fault_silent_pass=case.is_planted_fault,
            output_digest=digest,
        )
    matches = all(result.fields.get(k) == v for k, v in case.expected_fields.items())
    return CaseOutcome(
        abstained=False,
        correct=matches,
        silent_error=not matches,
        planted_fault_silent_pass=False,
        output_digest=digest,
    )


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
) -> ReleaseGateReport:
    """Compare candidate against incumbent and issue an auditable release decision."""
    rejection_reasons: list[str] = []
    manifest_verified = True
    adapter_sha256: Optional[str] = None

    if candidate_manifest is not None:
        adapter_sha256 = candidate_manifest.adapter_sha256
        if candidate_adapter_path is None:
            manifest_verified = False
            rejection_reasons.append(
                "candidate_manifest provided without candidate_adapter_path to verify bytes"
            )
        else:
            try:
                candidate_manifest.verify_adapter_bytes(
                    candidate_adapter_path,
                    allowed_root=allowed_adapter_root,
                )
            except ManifestVerificationError as exc:
                manifest_verified = False
                rejection_reasons.append(f"manifest verification failed: {exc}")

    if not manifest_verified:
        return ReleaseGateReport(
            status="rejected",
            incumbent_id=incumbent.provider_id,
            incumbent_digest=incumbent.provider_digest,
            candidate_id=candidate.provider_id,
            candidate_digest=candidate.provider_digest,
            manifest_verified=False,
            adapter_sha256=adapter_sha256,
            total_cases=len(cases),
            unchanged=0,
            fixed=0,
            regressed=0,
            newly_abstained=0,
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

    total = len(cases)
    if total < min_cases:
        rejection_reasons.append(
            f"insufficient evaluation cases: got {total}, require at least {min_cases}"
        )

    unchanged = 0
    fixed = 0
    regressed = 0
    newly_abstained = 0
    new_critical_errors = 0
    planted_silent_passes = 0
    inc_correct = 0
    cand_correct = 0
    inc_accepted = 0
    cand_accepted = 0
    cand_accepted_errors = 0
    changed: list[CaseDiff] = []

    for case in cases:
        inc_res = incumbent.propose(case.request)
        cand_res = candidate.propose(case.request)
        inc_out = _grade_case(case, inc_res)
        cand_out = _grade_case(case, cand_res)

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

        if case.is_critical and cand_out.silent_error and not inc_out.silent_error:
            new_critical_errors += 1

        if inc_out.output_digest == cand_out.output_digest:
            unchanged += 1
            continue

        if not inc_out.correct and cand_out.correct:
            cat: Literal[
                "unchanged",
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
    if regressed > max_regressions:
        rejection_reasons.append(
            f"candidate regressed on {regressed} case(s) (limit {max_regressions})"
        )
    if acc_delta < -abs(max_accuracy_drop):
        rejection_reasons.append(
            f"candidate accuracy dropped by {abs(acc_delta):.3f} "
            f"(limit {abs(max_accuracy_drop):.3f})"
        )
    if cand_cov < min_coverage:
        rejection_reasons.append(
            f"candidate coverage {cand_cov:.3f} below minimum {min_coverage:.3f}"
        )

    status: Literal["approved", "rejected"] = (
        "approved" if not rejection_reasons else "rejected"
    )
    return ReleaseGateReport(
        status=status,
        incumbent_id=incumbent.provider_id,
        incumbent_digest=incumbent.provider_digest,
        candidate_id=candidate.provider_id,
        candidate_digest=candidate.provider_digest,
        manifest_verified=manifest_verified,
        adapter_sha256=adapter_sha256,
        total_cases=total,
        unchanged=unchanged,
        fixed=fixed,
        regressed=regressed,
        newly_abstained=newly_abstained,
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
    lines = [
        f"### Provider Release Gate: {badge}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Incumbent | `{report.incumbent_id}` (`{report.incumbent_digest[:12]}`) |",
        f"| Candidate | `{report.candidate_id}` (`{report.candidate_digest[:12]}`) |",
        f"| Manifest verified | `{report.manifest_verified}` |",
        f"| Evaluation cases | {report.total_cases} |",
        f"| Unchanged | {report.unchanged} |",
        f"| Fixed | {report.fixed} |",
        f"| Regressed | {report.regressed} |",
        f"| Newly abstained | {report.newly_abstained} |",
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
