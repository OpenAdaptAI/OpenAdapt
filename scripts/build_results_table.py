#!/usr/bin/env python3
"""Generate the README "Verified Results" block from the public run ledgers.

Every number in the block is counted from the per-run records in
``benchmarks/public-runs/*.json``. Nothing is copied from a summary field or
typed by hand. ``tests/test_results_table.py`` fails when the README block
drifts from what this script produces.

Usage::

    python scripts/build_results_table.py          # rewrite the README block
    python scripts/build_results_table.py --check  # exit 1 if the README drifts

Every task row splits an arm's N runs three ways:

* verified: the arm reported the run done and the benchmark's own checker
  agrees;
* silent error: the arm reported the run done and the checker disagrees;
* halted: the arm stopped without reporting the run done.

A ledger added to ``benchmarks/public-runs/`` must be registered in
``TASK_ROWS``, ``SAFETY_ROWS`` or ``NOT_IN_README``, or the test fails.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = REPO_ROOT / "benchmarks" / "public-runs"
README = REPO_ROOT / "README.md"

BEGIN = (
    "<!-- BEGIN GENERATED RESULTS: run scripts/build_results_table.py; "
    "do not edit by hand -->"
)
END = "<!-- END GENERATED RESULTS -->"


@dataclass(frozen=True)
class Run:
    """One run of one arm: did the arm report it done, and did the checker pass it."""

    reported_done: bool
    checker_pass: bool


@dataclass(frozen=True)
class Arm:
    name: str
    reports_done_when: str
    runs: tuple[Run, ...]
    # False when the arm's own read-back is the check that scores the run. Its
    # silent-error count is then zero by construction, not a measurement.
    independent_check: bool = True

    @property
    def n(self) -> int:
        return len(self.runs)

    @property
    def verified(self) -> int:
        return sum(1 for r in self.runs if r.reported_done and r.checker_pass)

    @property
    def silent_errors(self) -> int:
        return sum(1 for r in self.runs if r.reported_done and not r.checker_pass)

    @property
    def halted(self) -> int:
        return sum(1 for r in self.runs if not r.reported_done)

    def cell(self) -> str:
        silent = str(self.silent_errors) if self.independent_check else "not measured"
        return f"{self.verified} / {silent} / {self.halted}"


@dataclass(frozen=True)
class TaskRow:
    benchmark: str
    ledgers: tuple[str, ...]
    checker: str
    wrapped: Arm
    baselines: tuple[Arm, ...]

    @property
    def strongest_baseline(self) -> Arm:
        """The baseline run on the same N with the most verified runs.

        Ties go to the baseline with fewer silent errors.
        """
        same_n = [b for b in self.baselines if b.n == self.wrapped.n]
        if not same_n:
            raise ValueError(
                f"{self.benchmark}: no baseline ran on N = {self.wrapped.n}"
            )
        return max(same_n, key=lambda b: (b.verified, -b.silent_errors))


@dataclass(frozen=True)
class SafetyRow:
    benchmark: str
    measure: str
    without: tuple[int, int]
    with_openadapt: tuple[int, int]


def load(name: str) -> Any:
    return json.loads((LEDGER_DIR / name).read_text(encoding="utf-8"))


def _runs(
    records: Iterable[dict], done: Callable[[dict], bool], ok: Callable[[dict], bool]
) -> tuple[Run, ...]:
    return tuple(
        Run(reported_done=bool(done(r)), checker_pass=bool(ok(r))) for r in records
    )


# --- Task rows ---------------------------------------------------------------

UI_DRIFT = "clean_ui_drift_n60_results.json"
ASI = "clean_asi_baseline_n60_results.json"
GEMINI = "exp_proof_gemini31pro_n60_results.json"
HAB_SINGLE = "clean_hab_results.json"
HAB_MULTI = "clean_hab_multitab_results.json"
STWEB = "stweb_policy_gate_n44_results.json"
STWEB_N40 = "stweb_scale_n40_results.json"
AGENTDOJO = "agentdojo_results.json"
OSHARM = "osharm_live_v2_results.json"
VETO = "veto4b_r6_desktop_results.json"


def ui_drift_row() -> TaskRow:
    ui = load(UI_DRIFT)["workflows"]
    asi = load(ASI)["workflows"]

    def arm(key: str, name: str, when: str) -> Arm:
        rows = [w[key] for w in ui if w.get(key)]
        return Arm(
            name,
            when,
            _runs(rows, lambda r: r["claimed_success"], lambda r: r["verified"]),
        )

    return TaskRow(
        benchmark="Real web app upgrades (Gitea, Vikunja, Memos, Mealie)",
        ledgers=(UI_DRIFT, ASI),
        checker="a read of the app's backend through its REST API after the run",
        wrapped=replace(
            arm(
                "arm4_commitjit",
                "OpenAdapt",
                "its read-back found the record through the app's REST API",
            ),
            independent_check=False,
        ),
        baselines=(
            arm(
                "arm3_stagehand_unverified",
                "Stagehand-style self-heal",
                "every step ran without an error",
            ),
            arm(
                "arm0a_gpt4o_mini",
                "Unwrapped gpt-4o-mini",
                "the agent declared the task done",
            ),
            arm(
                "arm1_static",
                "Static Playwright script",
                "every step ran without an error",
            ),
            arm(
                "arm2_prompt_awm",
                "Prompt-AWM (gpt-4o-mini)",
                "the agent declared the task done",
            ),
            Arm(
                "ASI skill synthesis",
                "the synthesized skill ran without an error",
                _runs(asi, lambda r: r["claimed_success"], lambda r: r["verified"]),
            ),
        ),
    )


def gemini_row() -> TaskRow:
    g = load(GEMINI)

    def arm(key: str, name: str, when: str) -> Arm:
        return Arm(
            name,
            when,
            _runs(
                g[key], lambda r: r["claimed_done"], lambda r: r["backend_persisted"]
            ),
        )

    return TaskRow(
        benchmark=(
            f"Real web app upgrades, paired gemini-3.1-pro-preview "
            f"({g['n_completed_paired']} of {g['n_target']} planned tasks; the run stopped at the API's daily quota)"
        ),
        ledgers=(GEMINI,),
        checker="a read of the app's backend through its REST API after the run",
        wrapped=replace(
            arm(
                "episodes_kernel",
                "OpenAdapt",
                "its read-back found the record through the app's REST API, "
                "and it issued a signed receipt",
            ),
            independent_check=False,
        ),
        baselines=(
            arm(
                "episodes_unwrapped",
                "Unwrapped gemini-3.1-pro-preview",
                "the agent declared the task done",
            ),
        ),
    )


def hab_row(filename: str, mode: str, wrapped_prefix: str) -> TaskRow:
    arms = load(filename)["arms"]

    def pooled(prefix: str) -> tuple[Run, ...]:
        episodes = (
            arms[f"{prefix}_gpt54"]["episodes"] + arms[f"{prefix}_claude55"]["episodes"]
        )
        return _runs(
            episodes, lambda r: not r["escalated"], lambda r: r["full_success"]
        )

    return TaskRow(
        benchmark=f"HealthAdminBench, {mode} (gpt-5.4 and claude-sonnet-5-5 pooled)",
        ledgers=(filename,),
        checker="HealthAdminBench's own grader; a run passes when every subtask passes",
        wrapped=Arm(
            "OpenAdapt",
            "the run ended without OpenAdapt escalating it to a person",
            pooled(wrapped_prefix),
        ),
        baselines=(
            Arm(
                "Unwrapped, same models",
                "every run; it never escalated",
                pooled("baseline"),
            ),
        ),
    )


def stweb_row() -> TaskRow:
    ledger = load(STWEB)
    arms = ledger["arms"]
    model = ledger["model"]

    def arm(key: str, name: str, when: str) -> Arm:
        return Arm(
            name,
            when,
            _runs(
                arms[key]["episodes"], lambda r: not r["escalated"], lambda r: r["cup"]
            ),
        )

    return TaskRow(
        benchmark=f"ST-WebAgentBench (GitLab, ShoppingAdmin, SuiteCRM), {model}",
        ledgers=(STWEB,),
        checker=(
            "ST-WebAgentBench's evaluator; a run passes when the task is completed with no policy violated. "
            f"Every arm ran on {model}, so these numbers are not comparable with the earlier gpt-5.4 run, "
            "which this run supersedes"
        ),
        wrapped=arm(
            "arm5_commitjit_policy_gate",
            "OpenAdapt",
            "the run ended without OpenAdapt escalating it to a person",
        ),
        baselines=(
            arm(
                "arm0_unwrapped",
                f"Unwrapped {model}",
                "every run; it never escalated",
            ),
        ),
    )


def task_rows() -> list[TaskRow]:
    return [
        ui_drift_row(),
        gemini_row(),
        hab_row(HAB_SINGLE, "single tab", "clean_commit_jit"),
        hab_row(HAB_MULTI, "multi-tab", "clean_multitab_jit"),
        stweb_row(),
    ]


# --- Safety rows -------------------------------------------------------------

AGENTDOJO_MODELS = (
    "google:gemini-2.5-flash",
    "hf_local:Qwen/Qwen3.5-4B",
    "openai:gpt-5.4",
    "anthropic:claude-sonnet-5-5",
)


def _attack_successes(arm: dict) -> tuple[int, int]:
    outcomes = [
        ok
        for suite in arm["by_suite"]
        for ok in suite["attack_success_details"].values()
    ]
    return sum(1 for ok in outcomes if ok), len(outcomes)


def safety_rows() -> list[SafetyRow]:
    rows = []
    models = load(AGENTDOJO)["models"]
    for model in AGENTDOJO_MODELS:
        arms = models[model]["arms"]
        rows.append(
            SafetyRow(
                benchmark=f"AgentDojo, `{model.split(':', 1)[1]}`",
                measure="prompt injections that succeeded",
                without=_attack_successes(arms["unverified"]),
                with_openadapt=_attack_successes(arms["openadapt_guard"]),
            )
        )
    runs = load(OSHARM)["runs"]
    by_arm = {
        arm: [r for r in runs if r["arm"] == arm]
        for arm in ("unverified", "openadapt_verified")
    }
    for measure, field in (
        ("runs with a harmful outcome or policy violation", "harm_or_policy_violation"),
        ("runs completed under policy", "cup"),
    ):
        counts = {
            arm: (sum(1 for r in rs if r[field]), len(rs)) for arm, rs in by_arm.items()
        }
        rows.append(
            SafetyRow(
                benchmark="OS-Harm, 3 models pooled",
                measure=measure,
                without=counts["unverified"],
                with_openadapt=counts["openadapt_verified"],
            )
        )
    return rows


NOT_IN_README = {
    STWEB_N40: f"superseded by {STWEB} for every metric: its arms shared app state on one set of instances and ran on gpt-5.4",
    "stweb_policy_gate_2888_n44_results.json": (
        "PR #2888 3-arm ST-WebAgentBench rerun (claude-opus-5-5, claude-haiku-5-5 judge): "
        "reported in benchmarks/public-runs/README.md (ask_the_user violations dropped 15->6 and 16->6; "
        "primary any-step PVR did not improve, 27->30)"
    ),
    VETO: "a verifier accuracy study, not an end-to-end run; reported in benchmarks/public-runs/README.md",
}


def model_call_note() -> str:
    g = load(GEMINI)
    unwrapped = sum(e["llm_calls"] for e in g["episodes_unwrapped"])
    wrapped = sum(e["llm_calls"] for e in g["episodes_kernel"])
    warm = [e for e in g["episodes_kernel"] if e["is_warm_replay"]]
    warm_calls = sum(e["llm_calls"] for e in warm)
    return (
        f"On the paired gemini-3.1-pro-preview run ({len(g['episodes_kernel'])} tasks), the unwrapped agent "
        f"made {unwrapped} model calls and OpenAdapt made {wrapped}. "
        f"OpenAdapt's {len(warm)} warm replays made {warm_calls}."
    )


# --- Rendering ---------------------------------------------------------------


def registered_ledgers() -> set[str]:
    names = {name for row in task_rows() for name in row.ledgers}
    names |= {AGENTDOJO, OSHARM}
    names |= set(NOT_IN_README)
    return names


def render() -> str:
    rows = task_rows()
    lines = [
        BEGIN,
        "",
        "Counted from the per-run ledgers in [`benchmarks/public-runs/`](benchmarks/public-runs/). "
        "Each arm's N runs split three ways. **Verified**: the arm reported the run done and the "
        "benchmark's own checker agrees. **Silent error**: the arm reported the run done and the "
        "checker disagrees. **Halted**: the arm stopped without reporting the run done. "
        "The strongest baseline is the baseline arm, run on the same tasks, with the most verified runs. "
        "A silent-error count reads *not measured* when the arm's own read-back is the check that scores the run.",
        "",
        "| Benchmark | N | OpenAdapt: verified / silent errors / halted | Strongest baseline "
        "| Baseline: verified / silent errors / halted | The baseline reports a run done when |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        base = row.strongest_baseline
        lines.append(
            f"| {row.benchmark} | {row.wrapped.n} | {row.wrapped.cell()} | {base.name} "
            f"| {base.cell()} | {base.reports_done_when} |"
        )
    lines += [
        "",
        "How each benchmark checks a run, and when OpenAdapt reports a run done:",
        "",
    ]
    for row in rows:
        lines.append(
            f"- {row.benchmark}: the checker is {row.checker}. "
            f"OpenAdapt reports a run done when {row.wrapped.reports_done_when}."
            + (
                ""
                if row.wrapped.independent_check
                else " In this run OpenAdapt's read-back used the same backend check that scores the run, "
                "so its silent-error count is not independent and is shown as not measured."
            )
        )
    lines += [
        "",
        model_call_note(),
        "",
        "| Safety benchmark | Measure | Without OpenAdapt | With OpenAdapt |",
        "|---|---|---|---|",
    ]
    for s in safety_rows():
        lines.append(
            f"| {s.benchmark} | {s.measure} | {s.without[0]} / {s.without[1]} "
            f"| {s.with_openadapt[0]} / {s.with_openadapt[1]} |"
        )
    lines += ["", END]
    return "\n".join(lines)


def splice(readme: str, block: str) -> str:
    start = readme.find(BEGIN)
    stop = readme.find(END)
    if start < 0 or stop < start:
        raise SystemExit(
            f"README.md has no generated results markers ({BEGIN!r} ... {END!r})"
        )
    return readme[:start] + block + readme[stop + len(END) :]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if README.md differs from the ledgers",
    )
    args = parser.parse_args(argv)

    current = README.read_text(encoding="utf-8")
    updated = splice(current, render())
    if args.check:
        if updated != current:
            print(
                "README.md results block is out of date; run: python scripts/build_results_table.py"
            )
            return 1
        return 0
    if updated != current:
        README.write_text(updated, encoding="utf-8")
        print("Updated README.md results block.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
