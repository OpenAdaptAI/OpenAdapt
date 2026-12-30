#!/usr/bin/env python3
"""Find the green main run a package release must come from.

Every release follows one rule (desktop-release.yml set it first): take the
newest commit on main's own history (first parent) that changed the package,
the subject S, and require a successful push run on main with the package's
own jobs run and passed. The release then builds main's tip. Nothing changed
the package after S, so the package's tree is the one that run tested.

The run may be S's own, or (proposal A in scripts/ci/post_merge_batching.md)
the push run of a later first-parent commit C on the way from S to the tip
whose package tree is identical to S's and to the tip's (checked with
`git diff --quiet` against both, so a wrong S fails closed). This covers the merge queue pushing several merges at
once: only the last commit of the push gets a run, and its scope diff (against
the previous tip) still selects the package. The newest qualifying C wins.
S's own runs are always looked up; later commits are found among the recent
successful push runs on main.

    python scripts/ci/newest_green.py flow --tip "$GITHUB_SHA" \\
        --github-output "$GITHUB_OUTPUT"

It writes `sha` (the commit whose run passed) and `run_id` (the green run), or
exits 1 and says why: no commit changed the package, no run on S or a later
commit with the same package tree passed with the package's jobs, or the tree
changed after S. Needs git history (fetch-depth: 0) and the gh CLI with
GH_TOKEN (actions: read).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

# package -> (paths that make a commit change it, workflow, job-name prefixes
# that must each have passed in that workflow's run)
PACKAGES: dict[str, tuple[list[str], str, list[str]]] = {
    "types": (["packages/types"], "packages.yml", ["types ("]),
    "flow": (
        ["packages/flow"],
        "packages.yml",
        ["flow core lint", "flow core unit", "flow core critical"],
    ),
    "agent": (["packages/agent"], "packages.yml", ["agent shim"]),
    "capture": (
        ["packages/capture"],
        "packages.yml",
        ["capture (linux", "capture lint"],
    ),
    "privacy": (["packages/privacy"], "packages.yml", ["privacy (", "privacy lint"]),
    "tray": (["packages/tray"], "packages.yml", ["tray (", "tray lint"]),
    "verify": (
        ["packages/verify"],
        "packages.yml",
        ["verify facade (", "verify clean install"],
    ),
    "kernel": (["packages/kernel"], "packages.yml", ["kernel ("]),
    "parity": (["packages/parity"], "parity-ci.yml", ["parity ("]),
    "program-graph": (["packages/program-graph"], "packages.yml", ["program-graph"]),
    "desktop": (
        ["packages/desktop"],
        "packages.yml",
        ["desktop test / ", "desktop build / "],
    ),
    # Everything the wheel and sdist ship: README.md also supplies the wheel's
    # description (hatch_build.py), and the sdist includes LICENSE and
    # CHANGELOG.md (pyproject.toml).
    "launcher": (
        [
            "openadapt",
            "pyproject.toml",
            "uv.lock",
            "hatch_build.py",
            "README.md",
            "LICENSE",
            "CHANGELOG.md",
        ],
        "main.yml",
        ["run-ci ("],
    ),
}
FAILED = {"failure", "cancelled", "timed_out", "startup_failure"}
# How many recent successful push runs on main to search for a later commit.
RECENT_RUNS = 100
# How many later commits' green runs to inspect for the package's jobs. Most
# skip an unchanged package's jobs; past this many, the refusal says how many
# were not inspected rather than claiming none qualified.
MAX_LATER_RUNS = 20


def subject(tip: str, paths: list[str]) -> str | None:
    out = subprocess.run(
        ["git", "log", "-1", "--first-parent", "--format=%H", tip, "--", *paths],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return out or None


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True)


def is_ancestor(ancestor: str, commit: str) -> bool:
    return _git("merge-base", "--is-ancestor", ancestor, commit).returncode == 0


def tree_equal(subject: str, commit: str, paths: list[str]) -> bool:
    """True when `paths` are identical at both commits; False on any error."""
    return _git("diff", "--quiet", subject, commit, "--", *paths).returncode == 0


def candidates(tip: str, subject: str) -> list[str]:
    """First-parent commits from tip back to subject, newest first.

    The subject is last. main() also checks that a commit descends from the
    subject before it accepts that commit's run.
    """
    out = subprocess.run(
        ["git", "rev-list", "--first-parent", tip, f"^{subject}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return [*out, subject]


def select_run(runs: list[dict], sha: str, repo: str) -> dict | None:
    """The newest successful push run on this repository's main for `sha`."""
    green = [
        run
        for run in runs
        if run.get("head_sha") == sha
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("conclusion") == "success"
        and (run.get("repository") or {}).get("full_name") == repo
    ]
    return max(green, key=lambda run: run["updated_at"]) if green else None


def job_problems(jobs: list[dict], prefixes: list[str]) -> list[str]:
    """Why these jobs do not prove the package, or [] when they do.

    A green run whose package jobs were skipped proves nothing about the
    package, so each prefix needs at least one passed job and none failed.
    """
    problems = []
    for prefix in prefixes:
        mine = [job for job in jobs if job["name"].startswith(prefix)]
        if not any(job.get("conclusion") == "success" for job in mine):
            problems.append(f"no passed job named '{prefix}...'")
        problems += [
            f"'{job['name']}' ended {job['conclusion']}"
            for job in mine
            if job.get("conclusion") in FAILED
        ]
    return problems


def _gh(path: str, key: str, paginate: bool = True) -> list[dict]:
    out = subprocess.run(
        ["gh", "api", *(["--paginate"] if paginate else []), path, "--jq", f".{key}[]"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], allow_abbrev=False
    )
    parser.add_argument("package", choices=sorted(PACKAGES))
    parser.add_argument("--tip", default="HEAD")
    parser.add_argument("--github-output")
    args = parser.parse_args(argv)
    repo = os.environ["GITHUB_REPOSITORY"]
    paths, workflow, prefixes = PACKAGES[args.package]

    sha = subject(args.tip, paths)
    if not sha:
        print(f"No commit on main changes {args.package}.", file=sys.stderr)
        return 1
    shas = candidates(args.tip, sha)
    base = f"repos/{repo}/actions/workflows/{workflow}/runs"
    # S's own runs (any state, for the message), plus the recent green push
    # runs on main, where a later commit's run would be.
    own = _gh(
        f"{base}?head_sha={sha}&event=push&branch=main&per_page=50", "workflow_runs"
    )
    recent = (
        _gh(
            f"{base}?event=push&branch=main&status=success&per_page={RECENT_RUNS}",
            "workflow_runs",
            paginate=False,
        )
        if len(shas) > 1
        else []
    )
    runs = own + recent
    run, problems_seen, looked_up, unchecked = None, [], 0, 0
    for later in shas:  # newest first; the subject is last
        green = select_run(runs, later, repo)
        if green is None:
            continue
        if later != sha and not is_ancestor(sha, later):
            continue
        # The release builds the tip, so the tested tree must be the tip's,
        # whatever S is (S's own run included).
        for other, what in (
            (sha, "the newest commit that changed it"),
            (args.tip, "the build tip"),
        ):
            if not tree_equal(later, other, paths):
                print(
                    f"Refusing to release {args.package}: its tree at {later[:12]} "
                    f"differs from {other[:12]}, {what}.",
                    file=sys.stderr,
                )
                return 1
        if later != sha:
            # Bound the API calls: a package unchanged for weeks has many
            # later green runs that skipped its jobs. The subject is always
            # checked, as before.
            if looked_up >= MAX_LATER_RUNS:
                unchecked += 1
                continue
            looked_up += 1
        problems = job_problems(
            _gh(f"repos/{repo}/actions/runs/{green['id']}/jobs?per_page=100", "jobs"),
            prefixes,
        )
        if not problems:
            run, sha = green, later
            break
        problems_seen.append(
            f"run {green['id']} for {later[:12]} passed but {'; '.join(problems)}"
        )
    if run is None:
        states = sorted({f"{r.get('status')}/{r.get('conclusion')}" for r in own}) or [
            "none"
        ]
        detail = f" ({'; '.join(problems_seen)})" if problems_seen else ""
        if unchecked:
            detail += (
                f". {unchecked} older later green run(s) were not inspected "
                f"(limit {MAX_LATER_RUNS}), so one of them may qualify"
            )
        print(
            f"Refusing to release {args.package}: {sha[:12]}, the newest commit that "
            f"changed it, has no successful {workflow} push run on main with its "
            f"jobs passed (its runs: {', '.join(states)}), and neither does any "
            f"later commit with the same package tree{detail}. Wait for one, or "
            "re-run it until it passes.",
            file=sys.stderr,
        )
        return 1
    print(f"{args.package}: {sha} passed in run {run['html_url']}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"sha={sha}\nrun_id={run['id']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
