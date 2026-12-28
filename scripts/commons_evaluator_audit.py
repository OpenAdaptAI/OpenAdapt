#!/usr/bin/env python3
"""Evaluator-first coverage gap ranker for benchmark verifiers.

Audits OSWorld evaluator JSONs, Harbor/ATIF verifiers, and OpenAdapt Commons
task definitions before auditing individual model runs. One weak evaluator can
corrupt every model's score on that task, so ranking evaluators by structural
coverage gaps multiplies human audit leverage.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any


NUMERIC_TASK_RE = re.compile(
    r"\b(speedtest|measure|latency|ping|download|upload|mbps|average|sum|total|"
    r"percent|percentage|ratio|budget|balance|price|amount|count|score|rate|"
    r"temperature|size|bytes|kb|mb|gb|seconds|milliseconds)\b",
    re.IGNORECASE,
)

SECURITY_TASK_RE = re.compile(
    r"\b(ssh|sshd|chroot|only allowed to access|restrict(?:ed)? to|permission|"
    r"firewall|ufw|iptables|sudoers|read-only|readonly|password|encrypt|sandbox|"
    r"jail|access control|least privilege)\b",
    re.IGNORECASE,
)

SECURITY_CHECK_RE = re.compile(
    r"(sshd_config|chrootdirectory|forcecommand|internal-sftp|sshd\s+-t|"
    r"getfacl|ufw|iptables|sudoers|visudo|ssh\s+.*@)",
    re.IGNORECASE,
)

OFFICE_APP_RE = re.compile(
    r"\b(libreoffice|calc|writer|impress|excel|word|spreadsheet|workbook|"
    r"\.ods|\.xlsx|\.docx|\.odt|\.pptx|gimp|inkscape)\b",
    re.IGNORECASE,
)

REOPEN_HINT_RE = re.compile(
    r"(reopen|soffice|libreoffice\s+--headless|second[_-]?process|fresh[_-]?profile|"
    r"convert-to|compare_table|compare_docx)",
    re.IGNORECASE,
)

ERROR_EXCLUSION_TOKENS = (
    "can not be resolved",
    "cannot be resolved",
    "unable to",
    "failed to",
    "error dialog",
    "please open",
)

GAP_WEIGHTS: dict[str, float] = {
    "substring_numeric_mismatch": 0.45,
    "security_restriction_unchecked": 0.50,
    "a11y_tree_missing_error_exclusions": 0.40,
    "missing_reopen_check": 0.25,
    "untouched_surface_blindness": 0.30,
    "missing_evaluator": 0.60,
}

GAP_FIXES: dict[str, str] = {
    "substring_numeric_mismatch": (
        "Compare parsed numeric values against the measured or expected ground "
        "truth within tolerance instead of checking label substrings only."
    ),
    "security_restriction_unchecked": (
        "Inspect the enforced policy (for example sshd -T -C user=... / "
        "ChrootDirectory) and run a negative access test confirming outside paths "
        "are denied."
    ),
    "a11y_tree_missing_error_exclusions": (
        "Exclude modal error strings (such as 'can not be resolved' or 'Error') "
        "and verify an active viewer/session state instead of bare identifier "
        "substrings that already appear in open source code."
    ),
    "missing_reopen_check": (
        "Reopen the saved artifact in a fresh second process with a clean profile "
        "so formulas, styles, and persistence errors surface before scoring."
    ),
    "untouched_surface_blindness": (
        "Assert that all untouched rows, columns, fields, or headers remain "
        "unchanged rather than checking only the edited target cell or field."
    ),
    "missing_evaluator": (
        "Attach an explicit deterministic verifier specification before trusting "
        "any automated PASS score."
    ),
}


@dataclass(frozen=True)
class EvaluatorRiskReport:
    """Structural coverage risk assessment for a single benchmark task evaluator."""

    task_id: str
    domain: str
    evaluator_func: str
    risk_score: float
    runs_affected: int
    expected_leverage: float
    gap_codes: tuple[str, ...] = field(default_factory=tuple)
    reasons: tuple[str, ...] = field(default_factory=tuple)
    suggested_fixes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_expected_lists(evaluator: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (include_tokens, exclude_tokens) from OSWorld/Harbor rule shapes."""
    expected = evaluator.get("expected") or {}
    if isinstance(expected, list):
        expected = expected[0] if expected and isinstance(expected[0], dict) else {}
    rules = expected.get("rules") if isinstance(expected, dict) else {}
    if not isinstance(rules, dict):
        rules = {}

    include: list[str] = []
    exclude: list[str] = []
    for key in ("include", "expected"):
        val = rules.get(key)
        if isinstance(val, list):
            include.extend(str(x) for x in val)
        elif isinstance(val, str):
            include.append(val)
    ex = rules.get("exclude")
    if isinstance(ex, list):
        exclude.extend(str(x) for x in ex)
    elif isinstance(ex, str):
        exclude.append(ex)
    return include, exclude


def audit_evaluator(task: dict[str, Any], runs_affected: int = 1) -> EvaluatorRiskReport:
    """Inspect a single task + evaluator dict for structural coverage gaps."""
    task_id = str(task.get("id") or task.get("task_id") or "unknown")
    domain = str(
        task.get("domain")
        or task.get("snapshot")
        or (task.get("related_apps") or ["unknown"])[0]
    )
    instruction = str(task.get("instruction") or task.get("prompt") or "")
    evaluator = task.get("evaluator")
    if not isinstance(evaluator, dict) or not evaluator:
        score = GAP_WEIGHTS["missing_evaluator"]
        return EvaluatorRiskReport(
            task_id=task_id,
            domain=domain,
            evaluator_func="none",
            risk_score=round(score, 4),
            runs_affected=max(1, int(runs_affected)),
            expected_leverage=round(score * max(1, int(runs_affected)), 4),
            gap_codes=("missing_evaluator",),
            reasons=("Task has no structured evaluator specification.",),
            suggested_fixes=(GAP_FIXES["missing_evaluator"],),
        )

    func = evaluator.get("func")
    if isinstance(func, list):
        func_name = ",".join(str(f) for f in func)
    else:
        func_name = str(func or "unknown")

    result_spec = evaluator.get("result") or {}
    if isinstance(result_spec, list):
        result_types = ",".join(
            str(r.get("type", "")) for r in result_spec if isinstance(r, dict)
        )
        result_blob = json.dumps(result_spec, sort_keys=True)
    elif isinstance(result_spec, dict):
        result_types = str(result_spec.get("type", ""))
        result_blob = json.dumps(result_spec, sort_keys=True)
    else:
        result_types = ""
        result_blob = str(result_spec)

    eval_blob = json.dumps(evaluator, sort_keys=True)
    include_tokens, exclude_tokens = _extract_expected_lists(evaluator)

    gaps: list[str] = []
    reasons: list[str] = []

    # 1. Substring-only check on numeric/measurement task
    if any(k in func_name for k in ("file_contains", "check_include_exclude")):
        non_numeric_includes = [
            t for t in include_tokens if not re.search(r"\d", t)
        ]
        if NUMERIC_TASK_RE.search(instruction) and include_tokens and len(non_numeric_includes) == len(include_tokens):
            gaps.append("substring_numeric_mismatch")
            reasons.append(
                f"Instruction requests numeric values, but {func_name} matches only "
                f"non-numeric label substrings ({include_tokens[:4]})."
            )

    # 2. Security / restriction task without checking actual enforcement
    if SECURITY_TASK_RE.search(instruction) and not SECURITY_CHECK_RE.search(eval_blob):
        gaps.append("security_restriction_unchecked")
        reasons.append(
            "Instruction requires an access or security restriction, but the "
            "evaluator never inspects sshd_config, ChrootDirectory, ACLs, or a "
            "negative access check."
        )

    # 3. Accessibility-tree substring check missing modal error exclusions
    if "accessibility_tree" in result_types and "check_include_exclude" in func_name:
        lower_excludes = [e.lower() for e in exclude_tokens]
        has_modal_exclusion = any(
            any(tok in ex for tok in ERROR_EXCLUSION_TOKENS)
            for ex in lower_excludes
        )
        if not has_modal_exclusion:
            gaps.append("a11y_tree_missing_error_exclusions")
            reasons.append(
                "Evaluator checks accessibility_tree substrings without excluding "
                "error dialogs or unresolved-variable modals."
            )

    # 4. Office/desktop document edit without second-process reopen check
    if (
        OFFICE_APP_RE.search(f"{domain} {instruction} {result_blob}")
        and not REOPEN_HINT_RE.search(eval_blob)
        and "file_contains" in func_name
    ):
        gaps.append("missing_reopen_check")
        reasons.append(
            "Office or desktop file task checks raw file text without reopening "
            "the artifact in a fresh application process."
        )

    # 5. Untouched-surface blindness (explicit metadata or single-target check)
    checks_untouched = evaluator.get("checks_untouched_surfaces")
    if checks_untouched is False or (
        "compare_single_cell" in func_name
        or "check_single_field" in func_name
        or (
            "leave every other" in instruction.lower()
            and "unchanged" not in eval_blob.lower()
            and "full_table" not in eval_blob.lower()
        )
    ):
        gaps.append("untouched_surface_blindness")
        reasons.append(
            "Evaluator verifies only the edited target without checking that "
            "untouched rows, fields, or headers stayed unchanged."
        )

    raw_score = min(1.0, sum(GAP_WEIGHTS[g] for g in gaps))
    affected = max(1, int(runs_affected))
    leverage = round(raw_score * affected, 4)

    return EvaluatorRiskReport(
        task_id=task_id,
        domain=domain,
        evaluator_func=func_name,
        risk_score=round(raw_score, 4),
        runs_affected=affected,
        expected_leverage=leverage,
        gap_codes=tuple(gaps),
        reasons=tuple(reasons),
        suggested_fixes=tuple(GAP_FIXES[g] for g in gaps),
    )


def rank_evaluators(
    tasks: list[dict[str, Any]],
    runs_by_task: dict[str, int] | None = None,
) -> list[EvaluatorRiskReport]:
    """Audit and rank evaluators descending by expected_leverage, then risk_score."""
    counts = runs_by_task or {}
    reports = [
        audit_evaluator(
            task,
            runs_affected=counts.get(
                str(task.get("id") or task.get("task_id") or ""), 1
            ),
        )
        for task in tasks
    ]
    return sorted(
        reports,
        key=lambda r: (-r.expected_leverage, -r.risk_score, r.task_id),
    )


def load_evaluator_dir(eval_dir: Path) -> list[dict[str, Any]]:
    """Load all *.json task definitions recursively from eval_dir."""
    tasks: list[dict[str, Any]] = []
    for path in sorted(eval_dir.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and ("evaluator" in data or "instruction" in data):
            if "domain" not in data and path.parent != eval_dir:
                data.setdefault("domain", path.parent.name)
            tasks.append(data)
    return tasks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rank benchmark task evaluators by structural coverage gaps."
    )
    parser.add_argument("--eval-dir", type=Path, required=True, help="Directory of task JSON files")
    parser.add_argument("--top", type=int, default=25, help="Maximum reports to print")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    tasks = load_evaluator_dir(args.eval_dir)
    ranked = rank_evaluators(tasks)[: args.top]

    if args.as_json:
        print(json.dumps([r.to_dict() for r in ranked], indent=2))
        return 0

    for idx, rep in enumerate(ranked, start=1):
        gaps = ", ".join(rep.gap_codes) if rep.gap_codes else "none"
        print(
            f"{idx:2d}. [{rep.risk_score:.2f} | lev={rep.expected_leverage:.2f}] "
            f"{rep.domain}/{rep.task_id} ({rep.evaluator_func}) -> {gaps}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
