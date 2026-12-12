"""A reopen that doesn't show the saved values halts AND keeps the read-back.

Regression for the nightly ``tutorial --break-it`` failure (Dec 3-8 2026):
the careful-person reopen halt returned before the configured record
read-back ran, so the halted save kept no effect evidence. The halt must stay,
the record's verdict must be on the step, and no compensation may run while
the run is halting.
"""

from __future__ import annotations

import pytest

from openadapt_flow.runtime.effects import (
    Effect,
    EffectKind,
    EffectState,
    EffectVerdict,
    Verdict,
)
from openadapt_flow.ir import StepResult
from openadapt_flow.runtime.replayer import Replayer
from tests.test_replayer import click_step

REOPEN = "Post-save check of step 's1': the reopened record shows 0 of 1"


class _Verifier:
    substrate = "test-store"

    def __init__(self, verdict: Verdict) -> None:
        self.verdict = verdict

    def capture_pre_state(self):
        return EffectState(substrate=self.substrate, reachable=True)

    def verify(self, effect, before):
        del before
        return EffectVerdict(
            verdict=self.verdict,
            kind=effect.kind,
            substrate=self.substrate,
            reason="note is blank",
        )


class _NoCompensation:
    def __getattr__(self, name):
        raise AssertionError(f"compensator.{name} used while halting")


def _halted_save(verdict: Verdict):
    step = click_step(risk="irreversible")
    step.effects = [
        Effect(kind=EffectKind.RECORD_WRITTEN, match={"id": "1"}, risk="irreversible")
    ]
    verifier = _Verifier(verdict)
    replayer = Replayer.__new__(Replayer)
    replayer.effect_verifier = verifier
    replayer.effect_compensator = _NoCompensation()
    replayer._post_save_halt = REOPEN
    result = StepResult(step_id=step.id, intent=step.intent, ok=True)
    error = replayer._verify_effects(step, verifier.capture_pre_state(), result)
    return error, result


@pytest.mark.parametrize("verdict", [Verdict.REFUTED, Verdict.INDETERMINATE])
def test_a_failed_reopen_keeps_the_record_verdict(verdict: Verdict) -> None:
    error, result = _halted_save(verdict)

    assert error is not None and error.startswith(REOPEN)
    assert "note is blank" in error
    assert result.safety_halt is True
    assert result.effect_verified is False
    assert [e.final_verdict for e in result.effect_evidence] == [verdict.value]


def test_a_failed_reopen_halts_even_when_the_record_confirms() -> None:
    error, result = _halted_save(Verdict.CONFIRMED)

    assert error == REOPEN
    assert result.safety_halt is True
    assert result.effect_verified is False
    assert [e.final_verdict for e in result.effect_evidence] == ["confirmed"]
