"""notify-docs.yml dispatches to the docs repository with a read-only token.

Without a top-level ``permissions`` block a job gets the repository's default
token, which can be read-write. notify-docs.yml had none until the 29 November
2026 review. The dispatch itself uses DOCS_DISPATCH_TOKEN.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_docs_dispatch_token_is_read_only() -> None:
    workflow = yaml.safe_load(
        (WORKFLOWS / "notify-docs.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}


def test_docs_dispatch_targets_the_docs_repository() -> None:
    workflow = yaml.safe_load(
        (WORKFLOWS / "notify-docs.yml").read_text(encoding="utf-8")
    )
    (step,) = workflow["jobs"]["notify"]["steps"]
    assert step["uses"].startswith("peter-evans/repository-dispatch@")
    # openadapt-ops's sync.yml listens for exactly this repository and type.
    assert step["with"]["repository"] == "OpenAdaptAI/openadapt-ops"
    assert step["with"]["event-type"] == "repo-updated"
