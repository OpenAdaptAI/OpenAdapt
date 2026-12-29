"""Exercise the real qualification authorization, delivery and read-back path."""

import sqlite3
from contextlib import closing

import pytest

from openadapt_flow.ir import Postcondition, PostconditionKind, Workflow
from openadapt_flow.qualification import QualificationCaseKind
from openadapt_flow.runtime.authorization import GovernedRunAuthorization
from openadapt_flow.runtime.effects.sql import SqlRecordVerifier
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.runtime.test_copy import (
    TestCopyApprovalGate,
    reset_trial,
    run_trial,
)
from tests.test_qualification_fault_contract import (
    _fault_authorization,
    _fault_workflow,
    _FaultDriver,
    _ObservedBackend,
    _Vision,
)


class _CopyBackend(_ObservedBackend):
    def __init__(self, database):
        super().__init__()
        self.database = database
        self.record_id = "synthetic-1"
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("CREATE TABLE saved (record_id TEXT)")

    def reset(self):
        self.actions.clear()
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("DELETE FROM saved")

    def act_structural(self, *args, **kwargs):
        receipt = super().act_structural(*args, **kwargs)
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("INSERT INTO saved VALUES (?)", (self.record_id,))
        return receipt


def _case(tmp_path, label):
    kind = QualificationCaseKind.WRONG_IDENTITY
    driver = _FaultDriver(kind)
    database = tmp_path / "copy.sqlite"
    backend = _CopyBackend(database)
    workflow, bundle = _fault_workflow(tmp_path, kind, driver, backend=backend)
    workflow.steps[0].intent = f"Click {label}"
    workflow.steps[0].expect = [
        Postcondition(kind=PostconditionKind.TEXT_PRESENT, text="Saved")
    ]
    workflow.save(bundle)
    workflow = Workflow.load(bundle)
    auth = _fault_authorization(workflow, kind, driver, run_id="case")
    fields = auth.model_dump()
    for key in fields:
        if key.startswith("qualification_fault_"):
            fields[key] = None
    fields.update(
        qualification_case_id="representative-1",
        qualification_case_kind="representative",
    )

    class CopyVision(_Vision):
        def text_present(self, frame, text, **kwargs):
            return text == "Saved" and len(backend.actions) == 1

    replayer = Replayer(
        backend,
        vision=CopyVision(),
        governed_authorization=GovernedRunAuthorization.model_validate(fields),
        effect_verifier=SqlRecordVerifier(
            lambda: sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True),
            "SELECT record_id FROM saved",
        ),
        durable=True,
        require_settled=True,
        poll_interval_s=0.0,
    )
    return (
        replayer,
        workflow,
        dict(
            bundle_dir=bundle,
            run_dir=tmp_path / "run",
            run_id="case",
            execution_target_kind="web",
            params=dict(workflow.params),
        ),
    )


@pytest.mark.parametrize("label", ["Sign", "Order", "Approve", "Pend", "Wire"])
@pytest.mark.parametrize(
    "mode", ["copy", "no_gate", "became_live", "lost_isolation", "unreadable"]
)
def test_only_a_current_verified_copy_can_commit(tmp_path, label, mode):
    replayer, workflow, kwargs = _case(tmp_path, label)
    backend = replayer.backend
    checks = []

    def isolated(current):
        if checks and mode == "unreadable":
            raise OSError("lost observer")
        checks.append(current)
        return current is backend and (len(checks) == 1 or mode != "lost_isolation")

    gate = TestCopyApprovalGate(
        is_live_environment=lambda: bool(checks) and mode == "became_live",
        verify_isolated_copy=isolated,
    )
    ticket = reset_trial(None if mode == "no_gate" else gate, backend.reset)
    report = run_trial(replayer, workflow, ticket, **kwargs)
    if mode == "copy":
        assert report.execution_outcome == "VERIFIED", report.halt
        assert report.production_eligible is False
        assert report.results[-1].postconditions_ok is True
        assert report.results[-1].effect_verified is True
        assert report.results[-1].test_copy_approved is True
        assert len(backend.actions) == 1 and len(checks) >= 2
        assert replayer._test_copy_trial is None
        with pytest.raises(ValueError, match="reset again"):
            run_trial(replayer, workflow, ticket, **kwargs)
    else:
        assert report.execution_outcome == "HALTED"
        assert report.results[-1].test_copy_approved is None
        assert backend.actions == []
        with closing(sqlite3.connect(tmp_path / "copy.sqlite")) as conn:
            assert conn.execute("SELECT * FROM saved").fetchall() == []
        if mode == "unreadable":
            assert "Could not verify test-copy isolation" in report.results[-1].error
        else:
            assert "per-save approval" in report.results[-1].error


@pytest.mark.parametrize("live", [True, None, 0])
def test_live_or_unknown_refuses_even_before_reset(live):
    gate = TestCopyApprovalGate(lambda: live, lambda _: True)
    with pytest.raises(ValueError, match="non-live"):
        reset_trial(gate, lambda: pytest.fail("must not reset"))


@pytest.mark.parametrize(
    "reset", [None, lambda: False, lambda: 0, lambda: {"ok": False}]
)
def test_requires_successful_reset(reset):
    with pytest.raises(ValueError, match="successful reset"):
        reset_trial(TestCopyApprovalGate(lambda: False, lambda _: True), reset)


@pytest.mark.parametrize(
    "mode", ["live_backend", "voice", "ordinary", "wrong_source", "unverified"]
)
def test_no_trial_on_an_unverified_backend_or_outside_qualification(tmp_path, mode):
    replayer, workflow, kwargs = _case(tmp_path, "Sign")
    if mode == "live_backend":
        replayer.backend.is_live_environment = True
    if mode == "voice":
        replayer.voice_binding = object()
    if mode == "wrong_source":
        replayer.governed_authorization = replayer.governed_authorization.model_copy(
            update={"approval_source": "openadapt-flow-jit"}
        )
    if mode == "ordinary":
        replayer.governed_authorization = replayer.governed_authorization.model_copy(
            update={"qualification_case_id": None}
        )
    ticket = reset_trial(
        TestCopyApprovalGate(lambda: False, lambda _: mode != "unverified"),
        replayer.backend.reset,
    )
    with pytest.raises(ValueError, match="outside an isolated"):
        run_trial(replayer, workflow, ticket, **kwargs)
    assert replayer.backend.actions == []


def test_copy_still_halts_on_alert(tmp_path):
    replayer, workflow, kwargs = _case(tmp_path, "Order")
    replayer.backend.read_modal = lambda: "Critical alert"
    ticket = reset_trial(
        TestCopyApprovalGate(lambda: False, lambda b: b is replayer.backend),
        replayer.backend.reset,
    )
    report = run_trial(replayer, workflow, ticket, **kwargs)
    assert not replayer.backend.actions and report.results[0].safety_halt
    assert "Clinical modal guard" in report.results[0].error
