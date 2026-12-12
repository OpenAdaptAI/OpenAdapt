"""A deployment with no database or API gets the careful person's policy (#2859).

``clinical-write`` and ``record-write`` require an idempotency key on every
write, which only a record connector can carry. A customer who gives no
database or API access has only the screen after the save and the reopened
record, so with no policy named the run gate certifies under ``screen-write``.
A named policy, or a configured record connector, keeps the strict default.
"""

from __future__ import annotations

import pytest

from openadapt_flow.deployment import DeploymentConfig, EffectsConfig, PolicySection
from openadapt_flow.execution_profiles import execution_profile_contract
from openadapt_flow.ir import Workflow
from openadapt_flow.run_gate import (
    DEFAULT_POLICY,
    GATE_CERTIFICATION,
    SCREEN_ONLY_POLICY,
    default_certifying_policy,
    evaluate_run_gate,
    has_record_connector,
)
from openadapt_flow.runtime.effects import Effect, EffectKind
from tests.test_run_gate import _click, _seal


def _screen_only_workflow() -> Workflow:
    """An armed navigation click and an armed save whose effect has no
    idempotency key: what a compile without record access produces."""

    return Workflow(
        name="screen_only",
        steps=[
            _click("s0", "click 'Open chart'", ocr="Open"),
            _click(
                "s1",
                "click 'Save note'",
                ocr="Save",
                risk="irreversible",
                effects=[
                    Effect(
                        kind=EffectKind.RECORD_WRITTEN,
                        match={"patient_id": "p1"},
                        risk="irreversible",
                    )
                ],
            ),
        ],
    )


def _gate(tmp_path, effects: EffectsConfig, policy=None):
    wf, bundle = _seal(_screen_only_workflow(), tmp_path)
    return evaluate_run_gate(
        wf,
        bundle_dir=bundle,
        deployment=DeploymentConfig(
            effects=effects, policy=PolicySection(policy=policy)
        ),
        effect_verifier=object(),
    )


@pytest.mark.parametrize("kind", ["none", "onscreen", "fresh_session"])
def test_no_record_connector_certifies_under_screen_write(tmp_path, kind):
    report = _gate(tmp_path, EffectsConfig(kind=kind))

    assert report.policy_name == SCREEN_ONLY_POLICY
    gate = report.gate(GATE_CERTIFICATION)
    assert gate is not None and gate.passed, gate.detail


def test_a_named_strict_policy_still_wants_the_idempotency_key(tmp_path):
    report = _gate(tmp_path, EffectsConfig(kind="onscreen"), policy="clinical-write")

    gate = report.gate(GATE_CERTIFICATION)
    assert report.policy_name == "clinical-write"
    assert gate is not None and not gate.passed
    assert "require_idempotency_key_for" in gate.detail


def test_a_record_connector_keeps_the_strict_default(tmp_path):
    rest = EffectsConfig(
        kind="rest", records_path="/api/db", base_url="http://sor.local"
    )
    report = _gate(tmp_path, rest)

    gate = report.gate(GATE_CERTIFICATION)
    assert report.policy_name == DEFAULT_POLICY
    assert gate is not None and not gate.passed


def test_the_default_follows_the_connector_not_the_profile():
    standard = execution_profile_contract("standard")
    screen = DeploymentConfig(effects=EffectsConfig(kind="onscreen"))
    rest = DeploymentConfig(
        effects=EffectsConfig(
            kind="rest", records_path="/api/db", base_url="http://sor.local"
        )
    )

    assert not has_record_connector(screen)
    assert has_record_connector(screen, api_actuator=object())
    assert default_certifying_policy(screen, standard) == SCREEN_ONLY_POLICY
    assert default_certifying_policy(rest, standard) == standard.default_policy
    assert default_certifying_policy(rest) == DEFAULT_POLICY
