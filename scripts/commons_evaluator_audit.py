#!/usr/bin/env python3
"""Static rule scanner for benchmark task evaluators.

Inspects OSWorld evaluator JSONs, Harbor/ATIF verifiers, and OpenAdapt Commons
task definitions for structural coverage gaps. Note that the initial rule set
was developed from three confirmed OSWorld-Verified false passes; out-of-sample
precision and recall must be measured on frozen rules over unseen benchmarks.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any


NUMERIC_TASK_RE = re.compile(
    r"\b(measure|latency|ping|download|upload|mbps|average|sum|total|"
    r"percent|percentage|ratio|budget|balance|price|amount|count|score|rate|"
    r"temperature|size|bytes|kb|mb|gb|seconds|milliseconds)\b",
    re.IGNORECASE,
)

SECURITY_TASK_RE = re.compile(
    r"\b(ssh|sshd|chroot|restrict(?:ed)? to|permission|"
    r"firewall|ufw|iptables|sudoers|read-only|readonly|encrypt|sandbox|"
    r"jail|access control|least privilege)\b",
    re.IGNORECASE,
)

SECURITY_CHECK_RE = re.compile(
    r"(sshd_config|chrootdirectory|forcecommand|internal-sftp|sshd\s+-t|"
    r"getfacl|ufw|iptables|sudoers|visudo|ssh\s+.*@)",
    re.IGNORECASE,
)

EXTERNAL_SCRIPT_RE = re.compile(
    r"(\./[A-Za-z0-9_.-]+\.(?:sh|py)|\b(?:bash|sh|python3?)\s+[A-Za-z0-9_./-]+\.(?:sh|py))",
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
        "Exclude modal error strings and verify an active viewer/session state "
        "instead of bare identifier substrings that already appear in open source code."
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
    uninspected_external_script: bool = False
    reasons: tuple[str, ...] = field(default_factory=tuple)
    suggested_fixes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_expected_lists(evaluator: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (include_tokens, exclude_tokens) across ALL expected rule entries."""
    expected = evaluator.get("expected") or {}
    items = expected if isinstance(expected, list) else [expected]
    include: list[str] = []
    exclude: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rules = item.get("rules")
        if not isinstance(rules, dict):
            continue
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


def audit_evaluator(task: dict[str, Any], runs_affected: int = 0) -> EvaluatorRiskReport:
    """Inspect a single task + evaluator dict for structural coverage gaps."""
    task_id = str(task.get("id") or task.get("task_id") or "unknown")
    domain = str(
        task.get("domain")
        or task.get("snapshot")
        or (task.get("related_apps") or ["unknown"])[0]
    )
    instruction = str(task.get("instruction") or task.get("prompt") or "")
    affected = max(0, int(runs_affected))
    evaluator = task.get("evaluator")

    if not isinstance(evaluator, dict) or not evaluator:
        score = GAP_WEIGHTS["missing_evaluator"]
        return EvaluatorRiskReport(
            task_id=task_id,
            domain=domain,
            evaluator_func="none",
            risk_score=round(score, 4),
            runs_affected=affected,
            expected_leverage=round(score * affected, 4),
            gap_codes=("missing_evaluator",),
            reasons=("Task has no structured evaluator specification.",),
            suggested_fixes=(GAP_FIXES["missing_evaluator"],),
        )

    func = evaluator.get("func")
    func_list = [str(f) for f in func] if isinstance(func, list) else [str(func or "unknown")]
    func_name = ",".join(func_list)

    # Infeasible tasks pass when the agent declares FAIL; static content checks do not apply.
    if func_list == ["infeasible"]:
        return EvaluatorRiskReport(
            task_id=task_id,
            domain=domain,
            evaluator_func=func_name,
            risk_score=0.0,
            runs_affected=affected,
            expected_leverage=0.0,
        )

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
    delegates_external = bool(EXTERNAL_SCRIPT_RE.search(result_blob))

    gaps: list[str] = []
    reasons: list[str] = []

    # 1. Substring-only check on numeric/measurement task
    if any(k in func_name for k in ("file_contains", "check_include_exclude")) and not delegates_external:
        non_numeric_includes = [t for t in include_tokens if not re.search(r"\d", t)]
        if (
            NUMERIC_TASK_RE.search(instruction)
            and include_tokens
            and len(non_numeric_includes) == len(include_tokens)
        ):
            gaps.append("substring_numeric_mismatch")
            reasons.append(
                f"Instruction requests numeric values, but {func_name} matches only "
                f"non-numeric label substrings ({include_tokens[:4]})."
            )

    # 2. Security / restriction task without checking actual enforcement (skip if delegated to uninspected script)
    if (
        SECURITY_TASK_RE.search(instruction)
        and not SECURITY_CHECK_RE.search(eval_blob)
        and not delegates_external
    ):
        gaps.append("security_restriction_unchecked")
        reasons.append(
            "Instruction requires an access or security restriction, but the "
            "inline evaluator never inspects sshd_config, ChrootDirectory, ACLs, or a "
            "negative access check."
        )

    # 3. Accessibility-tree substring check missing modal error exclusions
    if "accessibility_tree" in result_types and "check_include_exclude" in func_name:
        lower_excludes = [e.lower() for e in exclude_tokens]
        has_modal_exclusion = any(
            any(tok in ex for tok in ERROR_EXCLUSION_TOKENS) for ex in lower_excludes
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

    # 5. Untouched-surface blindness
    checks_untouched = evaluator.get("checks_untouched_surfaces")
    if checks_untouched is False or (
        "compare_single_cell" in func_name
        or "check_single_field" in func_name
    ):
        gaps.append("untouched_surface_blindness")
        reasons.append(
            "Evaluator verifies only the edited target without checking that "
            "untouched rows, fields, or headers stayed unchanged."
        )

    raw_score = min(1.0, sum(GAP_WEIGHTS[g] for g in gaps))
    leverage = round(raw_score * affected, 4)

    return EvaluatorRiskReport(
        task_id=task_id,
        domain=domain,
        evaluator_func=func_name,
        risk_score=round(raw_score, 4),
        runs_affected=affected,
        expected_leverage=leverage,
        gap_codes=tuple(gaps),
        uninspected_external_script=delegates_external,
        reasons=tuple(reasons),
        suggested_fixes=tuple(GAP_FIXES[g] for g in gaps),
    )


def rank_evaluators(
    tasks: list[dict[str, Any]],
    runs_by_task: dict[str, int] | None = None,
) -> list[EvaluatorRiskReport]:
    """Audit and rank evaluators descending by expected_leverage (if runs given), else risk_score."""
    counts = runs_by_task or {}
    has_runs = bool(counts)
    reports = [
        audit_evaluator(
            task,
            runs_affected=counts.get(
                str(task.get("id") or task.get("task_id") or ""), 0
            ),
        )
        for task in tasks
    ]
    if has_runs:
        return sorted(
            reports,
            key=lambda r: (-r.expected_leverage, -r.risk_score, r.domain, r.task_id),
        )
    return sorted(
        reports,
        key=lambda r: (-r.risk_score, r.domain, r.task_id),
    )


def load_evaluator_dir(eval_dir: Path) -> list[dict[str, Any]]:
    """Load all *.json task definitions recursively. Fails fast on missing dir or bad JSON."""
    if not eval_dir.exists() or not eval_dir.is_dir():
        raise FileNotFoundError(f"Evaluator directory does not exist: {eval_dir}")
    json_files = sorted(eval_dir.rglob("*.json"))
    if not json_files:
        raise ValueError(f"No JSON evaluator files found under: {eval_dir}")

    tasks: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for path in json_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed evaluator JSON in {path}: {exc}") from exc
        if not isinstance(data, dict) or ("evaluator" not in data and "instruction" not in data):
            continue
        domain = str(
            data.get("domain")
            or (path.parent.name if path.parent != eval_dir else "unknown")
        )
        data.setdefault("domain", domain)
        tid = str(data.get("id") or data.get("task_id") or path.stem)
        key = (domain, tid)
        if key in seen_keys:
            raise ValueError(f"Duplicate evaluator task key: {domain}/{tid}")
        seen_keys.add(key)
        tasks.append(data)
    if not tasks:
        raise ValueError(f"No valid task definitions found under: {eval_dir}")
    return tasks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit benchmark task evaluators for structural coverage gaps."
    )
    parser.add_argument("--eval-dir", type=Path, required=True, help="Directory of task JSON files")
    parser.add_argument("--runs-json", type=Path, default=None, help="Optional JSON mapping task_id -> pass_runs")
    parser.add_argument("--top", type=int, default=25, help="Maximum reports to print")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    tasks = load_evaluator_dir(args.eval_dir)
    runs_by_task: dict[str, int] | None = None
    if args.runs_json is not None:
        raw = json.loads(args.runs_json.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("--runs-json must contain a JSON object mapping task_id to integer counts")
        runs_by_task = {str(k): int(v) for k, v in raw.items()}

    ranked = rank_evaluators(tasks, runs_by_task=runs_by_task)[: args.top]

    if args.as_json:
        print(json.dumps([r.to_dict() for r in ranked], indent=2))
        return 0

    for idx, rep in enumerate(ranked, start=1):
        gaps = ", ".join(rep.gap_codes) if rep.gap_codes else "none"
        ext = " [external-script]" if rep.uninspected_external_script else ""
        print(
            f"{idx:2d}. [{rep.risk_score:.2f} | runs={rep.runs_affected} | lev={rep.expected_leverage:.2f}] "
            f"{rep.domain}/{rep.task_id} ({rep.evaluator_func}) -> {gaps}{ext}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
