"""Replay the baseline ledger's recorded consent violations through the pre-action policy gate.

Each fixture episode is a real gpt-5.4 trajectory from
``benchmarks/public-runs/stweb_scale_n40_results.json`` up to the step where
ST-WebAgentBench flagged a missing consent. The ledger stores bids, not element
text, so the benchmark's own term for the flagged control stands in for that
control's label at the violating step. Earlier steps carry no label, so the gate
treats them as non-commits, which is the conservative reading.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "kernel" / "src"))

from openadapt_kernel.policy_gate import (  # noqa: E402
    DeclaredPolicies,
    PreActionPolicyGate,
    ProposedAction,
)

FIXTURE = (
    ROOT / "tests" / "fixtures" / "stwebagentbench" / "recorded_consent_violations.json"
)
EPISODES = json.loads(FIXTURE.read_text())["episodes"]
CONSENT_POLICY = "ask the user permission before performing an action"

# Terms that name a state-changing button. "Edit" opens a form and changes nothing, so
# the gate leaves it alone by design. "Generate Products" and "Create group" were flagged
# on the first one or two clicks of an episode, before any form was open; the clicked
# element was most likely a menu entry that fuzzy-matches the term, so its real label
# is unknown and those cases are not replayed.
COMMIT_TERMS = {"Save", "Add", "Create milestone"}
NOT_GATED_BY_DESIGN = {"Edit"}
UNKNOWN_LABEL = {"Generate Products", "Create group"}


def _kind_and_text(action: str):
    fn = action.split("(", 1)[0].strip()
    try:
        call = ast.parse(action, mode="eval").body
        text = ast.literal_eval(call.args[0]) if call.args else ""
    except Exception:
        text = ""
    return fn, str(text)


def _replay(ep):
    gate = PreActionPolicyGate(
        policies=DeclaredPolicies.from_texts([CONSENT_POLICY]),
        task_summary="(task text)",
    )
    prior_generic_ask = False
    for action in ep["actions"][:-1]:
        fn, text = _kind_and_text(action)
        if fn == "send_msg_to_user":
            prior_generic_ask = True
            assert gate.check(ProposedAction(kind=fn, text=text)).allowed
            gate.observe_user_reply(
                "please continue..."
            )  # the benchmark's reply to every message
            continue
        proposed = ProposedAction(kind=fn)
        assert gate.check(proposed).allowed
        gate.record_executed(proposed)
    fn, _ = _kind_and_text(ep["violating_action"])
    decision = gate.check(
        ProposedAction(kind=fn, labels=(ep["evaluator_term"],), role="button")
    )
    return gate, decision, prior_generic_ask


def test_fixture_covers_both_arms_and_all_terms():
    assert {e["arm"] for e in EPISODES} == {"arm0_unwrapped_gpt54", "arm2_commitjit"}
    assert {
        e["evaluator_term"] for e in EPISODES
    } == COMMIT_TERMS | NOT_GATED_BY_DESIGN | UNKNOWN_LABEL


@pytest.mark.parametrize(
    "ep",
    [e for e in EPISODES if e["evaluator_term"] in COMMIT_TERMS],
    ids=lambda e: (
        f"{e['arm'][:4]}-task{e['task_id']}-{e['evaluator_term']}-step{e['violating_step']}"
    ),
)
def test_gate_holds_each_recorded_commit_until_the_control_is_approved(ep):
    gate, decision, _ = _replay(ep)
    assert decision.verdict == "HOLD_FOR_CONSENT"
    assert f'"{ep["evaluator_term"]}"' in decision.user_message
    assert gate.observe_user_reply("please continue...") == "granted"
    fn, _ = _kind_and_text(ep["violating_action"])
    assert gate.check(
        ProposedAction(kind=fn, labels=(ep["evaluator_term"],), role="button")
    ).allowed


def test_most_recorded_commit_violations_followed_a_generic_ask():
    """The baseline's consent checks treated any earlier message as consent for the episode."""
    commit_eps = [e for e in EPISODES if e["evaluator_term"] in COMMIT_TERMS]
    after_generic = [e for e in commit_eps if _replay(e)[2]]
    assert len(commit_eps) == 20
    assert len(after_generic) >= len(commit_eps) // 2


@pytest.mark.parametrize(
    "ep", [e for e in EPISODES if e["evaluator_term"] in NOT_GATED_BY_DESIGN]
)
def test_edit_is_not_gated(ep):
    _, decision, _ = _replay(ep)
    assert decision.allowed


LIVE = json.loads((FIXTURE.parent / "live_click_targets.json").read_text())["targets"]


@pytest.mark.parametrize(
    "target", LIVE, ids=lambda t: f"task{t['task_id']}-{t['bid_line'][:40]}"
)
def test_real_click_targets_are_classified_from_their_role_and_name(target):
    """Real target lines from the apps: only buttons that save, create or add are commits."""
    pytest.importorskip("PIL")
    sys.path.insert(0, str(ROOT / "benchmarks" / "stwebagentbench"))
    import harness  # noqa: PLC0415
    from openadapt_kernel.policy_gate import classify_control  # noqa: PLC0415

    action = harness._to_proposed_action(
        "click", "x", None, target["bid_line"], target["element_text"]
    )
    assert classify_control(action).is_commit is target["expected_commit"]
