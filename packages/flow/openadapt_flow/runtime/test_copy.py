"""One reset, one governed trial. This gate cannot answer person requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openadapt_flow.ir import RunReport, Workflow
    from openadapt_flow.runtime.authorization import GovernedRunAuthorization
    from openadapt_flow.runtime.replayer import Replayer


class IsolationCheckError(ValueError):
    """The harness could not read the current environment."""


@dataclass(frozen=True)
class TestCopyApprovalGate:
    """Trusted harness callbacks, never read from a bundle or a request.

    The harness must identify the environment before reset and independently
    verify the opened backend against its isolated copy after reset. Repeat
    both checks before each commit. Unknown observations refuse.
    """

    __test__ = False
    is_live_environment: Callable[[], bool]
    verify_isolated_copy: Callable[[Any], bool]

    def _verified(self, backend: Any) -> bool:
        try:
            return (
                self.is_live_environment() is False
                and getattr(backend, "is_live_environment", False) is False
                and self.verify_isolated_copy(backend) is True
            )
        except Exception as exc:
            raise IsolationCheckError("Could not verify test-copy isolation") from exc


def reset_trial(
    gate: TestCopyApprovalGate | None, reset: Callable[[], Any] | None
) -> _ResetCopy | None:
    if gate is None:
        if reset is not None:
            reset()
        return None
    if (
        type(gate) is not TestCopyApprovalGate
        or gate.is_live_environment() is not False
    ):
        raise ValueError("Test-copy approval requires a verified non-live environment")
    if reset is None:
        raise ValueError("Test-copy approval requires a successful reset")
    # Session reset hooks return None on success and raise on failure. A
    # harness may also attest success explicitly. Refuse ambiguous results.
    result = reset()
    if result is not None and result is not True:
        raise ValueError("Test-copy approval requires a successful reset")
    return _ResetCopy(gate)


@dataclass
class _ResetCopy:
    gate: TestCopyApprovalGate
    used: bool = False


@dataclass(frozen=True)
class _Trial:
    gate: TestCopyApprovalGate
    backend: Any
    authorization: GovernedRunAuthorization
    run_id: str

    def permits(self, replayer: Replayer, step_id: str) -> bool:
        auth = self.authorization
        return (
            replayer._test_copy_trial is self
            and replayer._run_id == self.run_id
            and replayer.backend is self.backend
            and replayer.governed_authorization == auth
            and replayer.voice_binding is None
            and replayer.approval_gate is None
            and (
                auth.qualification_case_id is None
                or auth.qualification_case_action_paths.get(step_id) == "gui"
            )
            and self.gate._verified(self.backend)
        )


def run_trial(
    replayer: Replayer, workflow: Workflow, reset_copy: _ResetCopy | None, **kwargs: Any
) -> RunReport:
    """Scope an optional test-copy approval to one case or attended draft."""
    if reset_copy is None:
        return replayer.run(workflow, **kwargs)
    if type(reset_copy) is not _ResetCopy or reset_copy.used:
        raise ValueError("The test copy must be reset again")
    reset_copy.used = True
    auth = replayer.governed_authorization
    if (
        auth is None
        or auth.execution_profile != "standard"
        or auth.production_qualification_admission_id is not None
        or auth.qualification_admission is not None
        or replayer.production_qualification_guard is not None
        or auth.approval_mode is not None
        or replayer._test_copy_trial is not None
        or replayer.approval_gate is not None
        or replayer.voice_binding is not None
        or not (
            (
                auth.approval_source == "qualification-campaign"
                and auth.qualification_case_id
                and auth.qualification_campaign_id_sha256
                and workflow.qualification is not None
            )
            or (
                auth.qualification_case_id is None
                and replayer._attended_draft_by
                and workflow.origin == "agent_run"
                and auth.approval_source.startswith("openadapt-flow-jit-canary:")
            )
        )
        or not reset_copy.gate._verified(replayer.backend)
    ):
        raise ValueError(
            "Test-copy approval refused outside an isolated qualification trial"
        )
    replayer._test_copy_trial = _Trial(
        reset_copy.gate,
        replayer.backend,
        auth,
        kwargs.get("run_id") or auth.authorization_id,
    )
    try:
        return replayer.run(workflow, **kwargs)
    finally:
        replayer._test_copy_trial = None
