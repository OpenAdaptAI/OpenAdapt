"""Every workflow and composite action pins its actions to a full commit SHA.

A tag such as ``actions/checkout@v7`` can be moved to new code by whoever
controls the action's repository; a 40-character SHA cannot. main.yml ran
checkout and setup-python by tag until the 29 November 2026 review.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

GITHUB = Path(__file__).resolve().parents[1] / ".github"
PINNED = re.compile(r"@[0-9a-f]{40}(\s|$)")


def _files() -> list[Path]:
    workflows = sorted((GITHUB / "workflows").glob("*.yml"))
    actions = sorted((GITHUB / "actions").glob("*/action.yml"))
    return workflows + actions


def test_every_action_is_pinned_by_sha() -> None:
    problems = []
    for path in _files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = re.match(r"\s*(?:-\s+)?uses:\s*(\S+)", line)
            if not match or match.group(1).startswith("./"):
                continue
            if not PINNED.search(line):
                problems.append(f"{path.relative_to(GITHUB)}:{number}: {line.strip()}")
    assert problems == [], "\n".join(problems)


def test_main_workflow_token_is_read_only() -> None:
    workflow = yaml.safe_load(
        (GITHUB / "workflows" / "main.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        granted = job.get("permissions") or {}
        assert set(granted.values()) <= {"read", "none"}, (name, granted)
