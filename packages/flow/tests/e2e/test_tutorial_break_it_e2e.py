"""``tutorial --break-it``, end to end: the engine catches the fault it names.

The clean free path is pinned by :mod:`test_free_path_e2e` (golden task).  This
module covers the OTHER half of the tutorial's demonstration: the SAME
certified bundle, rerun against a partial save (``?fault=partial``): the app
stores the encounter but drops the typed note, and still closes the form with
its saved message.  Every on-screen check passes; reading the record back shows
the note is blank -- and the run must end HALTED because of it.

What is asserted, on one real browser run:

* the clean half still terminates ``VERIFIED`` with its receipt;
* the broken half terminates ``HALTED`` / ``RECONCILIATION_REQUIRED``, not
  billable, with the declared note effect (``field_equals``) REFUTED at
  INDEPENDENT_SYSTEM strength while the store holds the encounter row with a
  blank note;
* the screen really looked fine: the consequential step's on-screen
  postconditions all PASSED on the broken run -- the halt did not come from
  the screen;
* the caught fault leaves a clearly-labeled LOCAL report
  (``run-broken/REPORT.md`` leads with ``HALTED``) and NO shareable receipt,
  and ``report-run`` still refuses the halted run -- the success rail was not
  weakened to make the fault showable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from openadapt_flow.__main__ import main as cli_main
from openadapt_flow.ir import RunReport
from openadapt_flow.tutorial import TutorialResult, run_tutorial


@pytest.fixture
def break_it_path(
    tmp_path_factory: pytest.TempPathFactory, module_durable_authority
) -> Iterator[TutorialResult]:
    """Keep each isolated test's encrypted tutorial readable through its proof."""

    # Function isolation changes the at-rest home and plaintext opt-out.
    # This synthetic key keeps setup and the later proof reader consistent.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENADAPT_BUNDLE_KEY", "tutorial-break-it-synthetic-test-key")
        result = run_tutorial(tmp_path_factory.mktemp("break-it"), break_it=True)
        pending = result.run_dir.parent / "run-broken" / "pending_escalation.json.enc"
        assert pending.is_file()
        yield result


def _report(run_dir: Path) -> RunReport:
    return RunReport.model_validate_json(
        (run_dir / "report.json").read_text(encoding="utf-8")
    )


def test_the_clean_half_still_verifies(break_it_path: TutorialResult) -> None:
    """--break-it prepends, never replaces, the clean VERIFIED run."""

    assert break_it_path.execution_outcome == "VERIFIED"
    assert break_it_path.receipt_paths, "the clean half stopped emitting its receipt"
    assert break_it_path.receipt_paths["json"].is_file()


def test_the_engine_halts_on_the_injected_fault(
    break_it_path: TutorialResult,
) -> None:
    """The aha itself: same bundle, note dropped on save, HALT -- not success."""

    broken = break_it_path.break_it
    assert broken is not None
    assert broken.fault == "partial"
    assert broken.execution_outcome == "HALTED"
    assert broken.transaction_outcome == "RECONCILIATION_REQUIRED"
    assert broken.transaction_billable is not True
    # The partial save: the encounter row landed, the typed note did not.
    assert broken.system_of_record_records == 1
    assert broken.notes_as_typed == 0
    assert broken.effects_refuted >= 1
    # The engine's own explanation names the refuted contract, not a guess.
    assert "field_equals" in broken.halt_reason
    assert "refuted" in broken.halt_reason
    assert "'note'" in broken.halt_reason


def test_the_screen_looked_like_a_good_save(break_it_path: TutorialResult) -> None:
    """The halt came from the independent verifier, not from the screen.

    If the on-screen postconditions had failed, the run would have halted for
    an ordinary reason and the demonstration would prove nothing about effect
    verification.  The whole point is that the screen PASSED.
    """

    broken = break_it_path.break_it
    assert broken is not None
    assert broken.screen_claimed_success is True

    report = _report(broken.run_dir)
    [save] = [step for step in report.results if step.risk == "irreversible"]
    assert save.postconditions_ok is True
    assert save.safety_halt is True
    refuted = [
        evidence
        for evidence in save.effect_evidence
        if evidence.final_verdict == "refuted"
    ]
    assert refuted, "the save step retained no refuted effect evidence"
    assert all(evidence.verification_tier == 1 for evidence in refuted)


def test_the_caught_fault_is_showable_but_not_a_success(
    break_it_path: TutorialResult, tmp_path: Path
) -> None:
    """A clearly-labeled LOCAL report exists; the success rail does not bend."""

    broken = break_it_path.break_it
    assert broken is not None

    # The local evidence: REPORT.md leads with the honest outcome.
    assert broken.report_path.is_file()
    first_line = broken.report_path.read_text(encoding="utf-8").split("\n", 1)[0]
    assert "HALTED" in first_line
    assert "VERIFIED" not in first_line

    # No shareable receipt was emitted for the halted run...
    assert not (broken.run_dir / "receipt.json").exists()
    assert not (broken.run_dir / "receipt.png").exists()

    # ...and report-run still refuses it (exit 0, nothing emitted).
    refused = tmp_path / "refused"
    assert cli_main(["report-run", str(broken.run_dir), "--receipt", str(refused)]) == 0
    assert not refused.exists(), "a HALTED run emitted a receipt"


def test_the_broken_run_is_separate_from_the_clean_evidence(
    break_it_path: TutorialResult,
) -> None:
    """The halt lands in run-broken/ and never contaminates the clean run."""

    broken = break_it_path.break_it
    assert broken is not None
    assert broken.run_dir != break_it_path.run_dir
    assert broken.run_dir.name == "run-broken"
    clean = _report(break_it_path.run_dir)
    assert clean.execution_outcome == "VERIFIED"


def test_the_demo_proof_page_reads_this_pair(break_it_path: TutorialResult) -> None:
    """``openadapt-flow demo`` renders this same pair from its own evidence.

    Reuses the module's one real browser run: the final frames really are
    byte-identical, the stopped run's plain result comes from its transaction
    outcome, and the person's choices come from the retained pending decision.
    """

    from openadapt_flow import demo_proof

    root = Path(break_it_path.run_dir).parent
    evidence = demo_proof.collect_evidence(break_it_path, root)
    assert evidence.showed_the_difference
    assert evidence.screens_identical
    assert evidence.clean.plain.key == "done_and_checked"
    assert evidence.broken.plain.key == "check_the_record"
    assert not evidence.broken.plain.nothing_written
    # The save was sent and then refuted, so it may have landed. The run's
    # write-ahead pause before that first local save stands: the engine offers
    # only reconciliation, never a resend or a plain resume.
    assert [choice.plain for choice in evidence.choices] == [
        "Check in the app whether the save landed. OpenAdapt won't send it again.",
    ]
    page = demo_proof.render_demo_page(evidence)
    assert "identical, pixel for pixel" in page
    assert "Stopped: the record is missing the typed note" in page
