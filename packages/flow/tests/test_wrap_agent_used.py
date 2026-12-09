"""``agent_used`` names the compiled plan on the cached path, never the agent (#2824)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openadapt_flow.integrations.agents.skills import SkillRun
from openadapt_flow.wrap import _agent_used, _result

AGENT = SimpleNamespace(command=["/usr/local/bin/claude", "-p"], model="some-model")


def _run(path: str, status: str, replay: dict | None = None) -> SkillRun:
    return SkillRun(
        path=path,
        status=status,
        verified=status == "VERIFIED",
        model_calls=0,
        cost_usd=0.0,
        seconds=0.1,
        replay=replay or {},
    )


def test_a_compiled_replay_names_the_plan_not_the_agent() -> None:
    run = _run("skill", "VERIFIED", {"program_sha256": "abcdef0123456789ffff"})
    assert _agent_used(run, AGENT) == "compiled-plan@abcdef012345"


def test_a_compiled_replay_without_a_digest_is_still_the_plan() -> None:
    assert _agent_used(_run("skill", "RECORD_CHECK_FAILED"), AGENT) == "compiled-plan"


@pytest.mark.parametrize(
    "status", ["NO_ADMITTED_PROGRAM", "CACHE_HALTED", "BASELINE_UNAVAILABLE"]
)
def test_a_skill_path_run_where_nothing_ran_names_no_producer(status: str) -> None:
    assert _agent_used(_run("skill", status), AGENT) is None


def test_an_agent_run_names_the_agent() -> None:
    assert _agent_used(_run("agent", "VERIFIED"), AGENT) == "claude"


def test_a_run_with_no_baseline_records_no_producer() -> None:
    # The cache skipped the compiled call: it could not read the baseline.
    run = _run(
        "skill",
        "BASELINE_UNAVAILABLE",
        {"status": "BASELINE_UNAVAILABLE", "verified": False, "model_calls": 0},
    )
    assert _result(run, AGENT)["agent_used"] is None
