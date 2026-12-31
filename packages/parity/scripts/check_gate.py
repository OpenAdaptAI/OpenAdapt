"""Run ``openadapt-parity compare`` on known data and check each decision.

The benchmark's catalog has one rule that no captured case uses, so even an
exact copy of the old system's output must be blocked. The gate passes only
when that rule is taken out of the catalog. A copy that pays the right amounts
through the wrong upline must be blocked either way. So must outputs that leave
out most of what was captured, even if both sides leave out the same rows.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

UNSEEN_RULE = "R_CA_CLAWBACK_90D"


def run(*arguments: str | Path) -> int:
    command = [sys.executable, "-m", "openadapt_parity", *map(str, arguments)]
    return subprocess.run(command, check=False).returncode


def main() -> int:
    data = Path(sys.argv[1])
    failures = 0
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        cases = work / "linked_cases.json"
        if run("link", data / "capture_events.jsonl", "-o", cases) != 0:
            return 1

        full = data / "rule_catalog.json"
        catalog = json.loads(full.read_text(encoding="utf-8"))
        rules = [r for r in catalog["rules"] if r["rule_id"] != UNSEEN_RULE]
        assert len(rules) == len(catalog["rules"]) - 1
        seen = work / "seen_rules.json"
        seen.write_text(json.dumps({"rules": rules}), encoding="utf-8")

        rows = [
            json.loads(line)
            for line in (data / "candidate_exact.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        chain = next(
            row["metadata"]["override_chain"]
            for row in rows
            if len(row["metadata"]["override_chain"]) > 1
        )
        chain[-1] = "PRD-WRONG"
        upline = work / "candidate_wrong_upline.jsonl"
        upline.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

        # One matching row for each market and rule, and nothing else.
        first = {
            (row["market"], row["rule_id"]): line
            for line in reversed(
                (data / "legacy_outputs.jsonl").read_text(encoding="utf-8").splitlines()
            )
            for row in [json.loads(line)]
        }
        assert len(first) == len(rules)
        few = work / "one_row_per_rule.jsonl"
        few.write_text("\n".join(first.values()), encoding="utf-8")

        legacy = data / "legacy_outputs.jsonl"
        faults = ["amount_mismatch_detected", "missing_obligations_in_candidate"]
        unseen = ["unobserved_rules_present"]
        for old, candidate, rule_file, code, reasons in (
            (legacy, "candidate_with_bug.jsonl", full, 1, faults + unseen),
            (legacy, "candidate_exact.jsonl", full, 1, unseen),
            (legacy, "candidate_with_bug.jsonl", seen, 1, faults),
            (legacy, "candidate_exact.jsonl", seen, 0, []),
            (legacy, upline, seen, 1, ["relationship_mismatch_detected"]),
            (few, few, seen, 1, ["uncompared_observed_cases"]),
        ):
            report = work / "report.json"
            report.unlink(missing_ok=True)
            actual = run(
                "compare",
                *("--legacy", old),
                *("--candidate", data / candidate),
                *("--catalog", rule_file, "--cases", cases, "-o", report),
            )
            result = json.loads(report.read_text(encoding="utf-8"))
            got = (
                actual,
                result["cutover_approved"],
                sorted(result["blocking_reasons"]),
            )
            want = (code, code == 0, sorted(reasons))
            print(
                f"{'ok' if got == want else 'WRONG'}: {Path(candidate).name} "
                f"with {rule_file.name}: {got}"
            )
            if got != want:
                print(f"  expected {want}")
                failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
