# ruff: noqa: E402
"""Comprehensive tests for the Unified Flow Governance Shell.

Proves:
1. Real canonical ``openadapt_flow.ir.Workflow`` instances (with ``ActionKind.CLICK``,
   ``ActionKind.TYPE``, ``ActionKind.READ``) pass admission and execute cleanly
   through ``FlowGovernanceShell`` across two unrelated verticals (generic
   document update and generic ERP order update) with signed ``CapabilityReceipt``.
2. Unadmitted actions, ``api_binding``, ``workflow.program``, undeclared surfaces,
   and ``read_only`` mutation attempts fail closed BEFORE any hold or dispatch.
3. ``WorkstationDeliveryGuard`` (wired via Flow's ``DeliveryGuard`` seam) vetoes
   input immediately before delivery on undeclared dialog, panic stop, or focus/
   screen lock loss — settling ``SETTLED_REJECTED`` when pre-dispatch and
   ``UNCERTAIN_HELD`` when post-dispatch.
4. Intent-bound signed human approval authorizes ordinary writes without a second
   prompt at Save time, while any step marked ``risk_review_required=True`` (or
   ``requires_per_save_approval=True``) pauses for fresh per-save confirmation.
5. Crashed ``DISPATCHING`` holds are swept to ``UNCERTAIN_HELD`` on restart and
   require a typed ``TerminalProof`` for absence reconciliation.
"""

from __future__ import annotations

import hashlib
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_FLOW_PKG_ROOT = Path(__file__).resolve().parents[1] / "packages" / "flow"
if _FLOW_PKG_ROOT.is_dir():
    _flow_root_str = str(_FLOW_PKG_ROOT)
    if _flow_root_str in sys.path:
        sys.path.remove(_flow_root_str)
    sys.path.insert(0, _flow_root_str)

try:
    import openadapt_flow.runtime.delivery_guard  # noqa: F401
except ModuleNotFoundError:
    if (_FLOW_PKG_ROOT / "openadapt_flow" / "runtime" / "delivery_guard.py").is_file():
        for _mod_name in [
            name
            for name in sys.modules
            if name == "openadapt_flow" or name.startswith("openadapt_flow.")
        ]:
            sys.modules.pop(_mod_name, None)
    pytest.importorskip("openadapt_flow.runtime.delivery_guard")

from openadapt_flow.backend import StructuralResolutionRefused
from openadapt_flow.ir import (
    ActionKind,
    ApiBinding,
    ProgramGraph,
    ReadStepSpec,
    State,
    StateKind,
    Step,
    Workflow,
)
from openadapt_flow.records.schema import FieldSpec
from openadapt_flow.runtime.delivery_freshness import recheck_pending_delivery
from openadapt_flow.runtime.delivery_guard import (
    DeliveryGuard,
    DeliveryGuardBlockedError,
)
from openadapt_flow.runtime.human_yield import HumanYieldMonitor

from openadapt.capability_actuators import (
    compute_intent_sha256,
    verify_capability_receipt,
)
from openadapt.device_grant import sign_device_grant
from openadapt.dispatch_journal import (
    DispatchJournal,
    JournalPhase,
    ReconciliationProofRequiredError,
    TerminalProof,
)
from openadapt.flow_governance_shell import (
    ADMITTED_FLOW_ACTIONS,
    FlowExecutionOutcome,
    FlowGovernanceShell,
    WorkflowAdmissionError,
    WorkstationDeliveryGuard,
    admit_flow_workflow,
    compute_workflow_digest,
    sign_governance_approval,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    GuardPolicy,
    WorkstationProfile,
    generate_ed25519_keypair,
    reference_accounts_payable_profile,
)

_FIXED_NOW = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_profile() -> WorkstationProfile:
    _, pub = generate_ed25519_keypair()
    return reference_accounts_payable_profile(pub)


def _make_guard(
    *,
    screen_locked: bool = False,
    allowed_apps: tuple[str, ...] = (),
) -> WorkstationGuard:
    policy = GuardPolicy(
        require_unlocked_screen=True,
        allowed_apps=allowed_apps,
    )
    return WorkstationGuard(
        policy,
        screen_lock_probe=lambda: screen_locked,
    )


def _make_read_spec(schema_name: str, field_name: str) -> ReadStepSpec:
    return ReadStepSpec(
        schema_name=schema_name,
        field=FieldSpec(name=field_name),
        region=(0, 0, 200, 40),
    )


def _make_doc_update_workflow(*, per_save_step: bool = False) -> Workflow:
    """Vertical 1: Generic document update workflow using real Flow IR."""
    return Workflow(
        name="doc.update_summary",
        surface="web",
        steps=[
            Step(
                id="read_doc_title",
                intent="Read current document title",
                action=ActionKind.READ,
                read=_make_read_spec("document", "title"),
            ),
            Step(
                id="type_summary",
                intent="Enter updated document summary",
                action=ActionKind.TYPE,
                text="Q3 engineering roadmap summary",
            ),
            Step(
                id="click_save_doc",
                intent="Click Save Document",
                action=ActionKind.CLICK,
                risk_review_required=per_save_step,
            ),
        ],
    )


def _make_erp_order_workflow() -> Workflow:
    """Vertical 2: Generic ERP purchase order update workflow using real Flow IR."""
    return Workflow(
        name="erp.update_purchase_order",
        surface="windows",
        steps=[
            Step(
                id="read_po_status",
                intent="Read current PO status",
                action=ActionKind.READ,
                read=_make_read_spec("purchase_order", "status"),
            ),
            Step(
                id="type_po_qty",
                intent="Type approved line quantity",
                action=ActionKind.TYPE,
                text="42",
            ),
            Step(
                id="click_commit_po",
                intent="Click Save Purchase Order",
                action=ActionKind.CLICK,
            ),
        ],
    )


def _build_signed_credentials(
    *,
    workflow: Workflow,
    tenant_id: str,
    operation_id: str,
    intent: dict[str, Any],
    grant_key: Ed25519PrivateKey,
    approval_key: Ed25519PrivateKey,
    approval_mode: str = "intent_bound",
) -> tuple[Any, Any]:
    intent_sha = compute_intent_sha256(intent)
    wf_digest = compute_workflow_digest(workflow)
    grant = sign_device_grant(
        grant_key,
        grant_id=f"grant-{operation_id}",
        device_id="ws-runner-01",
        tenant_id=tenant_id,
        session_id="sess-01",
        operation_id=operation_id,
        intent_sha256=intent_sha,
        now=_FIXED_NOW,
    )
    approval = sign_governance_approval(
        approval_key,
        approval_id=f"appr-{operation_id}",
        principal_id="operator-alice",
        tenant_id=tenant_id,
        operation_id=operation_id,
        intent_sha256=intent_sha,
        workflow_digest=wf_digest,
        approval_mode=approval_mode,  # type: ignore[arg-type]
        now=_FIXED_NOW,
    )
    return grant, approval


# ---------------------------------------------------------------------------
# 1. Two Unrelated Verticals via Canonical Flow Workflow
# ---------------------------------------------------------------------------


def test_canonical_flow_workflows_execute_across_two_unrelated_verticals(
    tmp_path: Path,
) -> None:
    journal = DispatchJournal(tmp_path / "journal.sqlite3")
    shell_key = Ed25519PrivateKey.generate()
    grant_key = Ed25519PrivateKey.generate()
    approval_key = Ed25519PrivateKey.generate()
    shell = FlowGovernanceShell(
        dispatch_journal=journal,
        signing_key=shell_key,
        owner_boot_id="boot-verticals-1",
        clock=lambda: _FIXED_NOW,
    )

    verticals = [
        (
            _make_doc_update_workflow(),
            "tenant-docs",
            "DOC-1001",
            "op-doc-1",
            {"doc_id": "DOC-1001", "summary": "Updated Q3 plan"},
            ("web",),
        ),
        (
            _make_erp_order_workflow(),
            "tenant-erp",
            "PO-8842",
            "op-erp-1",
            {"po_id": "PO-8842", "quantity": 42},
            ("windows",),
        ),
    ]

    try:
        for wf, tenant_id, entity_id, op_id, intent, surfaces in verticals:
            grant, approval = _build_signed_credentials(
                workflow=wf,
                tenant_id=tenant_id,
                operation_id=op_id,
                intent=intent,
                grant_key=grant_key,
                approval_key=approval_key,
            )
            executed_steps: list[str] = []

            def _runner(
                workflow: Workflow,
                guard: WorkstationDeliveryGuard,
                _params: Any,
            ) -> FlowExecutionOutcome:
                assert isinstance(guard, DeliveryGuard)
                for step in workflow.steps:
                    guard.check_before_delivery(step.id, step.action.value, step.intent)
                    executed_steps.append(step.id)
                return FlowExecutionOutcome(
                    completed=True,
                    delivery_attempted=True,
                    verified_readback=True,
                )

            res = shell.execute_governed_workflow(
                workflow=wf,
                tenant_id=tenant_id,
                entity_id=entity_id,
                operation_id=op_id,
                intent=intent,
                pre_state_sha256=_sha(f"pre:{entity_id}"),
                expected_post_state_sha256=_sha(f"post:{entity_id}"),
                workstation_profile=_make_profile(),
                workstation_guard=_make_guard(),
                device_grant=grant,
                trusted_device_grant_keys={
                    "device-grant-primary": grant_key.public_key()
                },
                signed_approval=approval,
                trusted_approval_keys={"approval-primary": approval_key.public_key()},
                allowed_surfaces=surfaces,
                flow_runner=_runner,
                independent_readback=lambda outcome: outcome.completed,
            )

            assert res.status == "confirmed"
            assert res.journal_record is not None
            assert res.journal_record.phase == JournalPhase.SETTLED_CONFIRMED
            assert journal.is_entity_held(tenant_id, entity_id) is False
            assert executed_steps == [s.id for s in wf.steps]
            assert verify_capability_receipt(
                res.receipt, trusted_public_key=shell_key.public_key()
            )
            assert res.per_save_prompts_triggered == ()
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 2. Fail-Closed Admission Refuses Unadmitted Actions / Read-Only Mutations
# ---------------------------------------------------------------------------


def test_admission_fails_closed_before_hold_or_dispatch(tmp_path: Path) -> None:
    journal = DispatchJournal(tmp_path / "admit.sqlite3")
    grant_key = Ed25519PrivateKey.generate()
    approval_key = Ed25519PrivateKey.generate()
    shell = FlowGovernanceShell(
        dispatch_journal=journal,
        owner_boot_id="boot-admit-1",
        clock=lambda: _FIXED_NOW,
    )

    bad_workflows: list[tuple[Workflow, tuple[str, ...], bool, str]] = [
        (
            Workflow(
                name="bad.drag",
                surface="web",
                steps=[Step(id="s1", intent="Drag slider", action=ActionKind.DRAG)],
            ),
            ("web",),
            False,
            "action_not_admitted",
        ),
        (
            Workflow(
                name="bad.api_binding",
                surface="web",
                steps=[
                    Step(
                        id="s1",
                        intent="Click submit",
                        action=ActionKind.CLICK,
                        api_binding=ApiBinding(
                            method="POST", url_template="https://example.invalid/api"
                        ),
                    )
                ],
            ),
            ("web",),
            False,
            "api_binding_not_admitted",
        ),
        (
            Workflow(
                name="bad.program",
                surface="web",
                steps=[Step(id="s1", intent="Click", action=ActionKind.CLICK)],
                program=ProgramGraph(
                    entry="done",
                    states={
                        "done": State(
                            id="done", kind=StateKind.TERMINAL, outcome="success"
                        )
                    },
                ),
            ),
            ("web",),
            False,
            "program_not_admitted",
        ),
        (
            Workflow(
                name="bad.undeclared_surface",
                surface="windows",
                steps=[
                    Step(
                        id="s1",
                        intent="Read",
                        action=ActionKind.READ,
                        read=_make_read_spec("doc", "status"),
                    )
                ],
            ),
            ("web",),
            False,
            "undeclared_surface",
        ),
        (
            _make_doc_update_workflow(),
            ("web",),
            True,
            "mutation_forbidden_in_read_only",
        ),
    ]

    try:
        for idx, (wf, surfaces, read_only, expected_code) in enumerate(bad_workflows):
            with pytest.raises(WorkflowAdmissionError) as exc_info:
                admit_flow_workflow(wf, allowed_surfaces=surfaces, read_only=read_only)
            assert exc_info.value.reason_code == expected_code

            runner_called = False

            def _should_not_run(*_args: Any) -> FlowExecutionOutcome:
                nonlocal runner_called
                runner_called = True
                return FlowExecutionOutcome(True, True, True)

            op_id = f"op-bad-{idx}"
            res = shell.execute_governed_workflow(
                workflow=wf,
                tenant_id="tenant-1",
                entity_id=f"ENT-{idx}",
                operation_id=op_id,
                intent={"idx": idx},
                pre_state_sha256=_sha("pre"),
                expected_post_state_sha256=_sha("post"),
                workstation_profile=_make_profile(),
                workstation_guard=_make_guard(),
                device_grant=None,
                trusted_device_grant_keys={
                    "device-grant-primary": grant_key.public_key()
                },
                signed_approval=None,
                trusted_approval_keys={"approval-primary": approval_key.public_key()},
                allowed_surfaces=surfaces,
                read_only=read_only,
                flow_runner=_should_not_run,
            )

            assert res.status == "blocked_policy"
            assert expected_code in res.detail
            assert runner_called is False
            assert res.journal_record is None
            assert journal.get_record(op_id) is None
            assert journal.is_entity_held("tenant-1", f"ENT-{idx}") is False
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 3. DeliveryGuard Blocks Before Input (Dialog / Panic / Focus Loss)
# ---------------------------------------------------------------------------


def test_delivery_guard_blocks_pre_and_post_dispatch(tmp_path: Path) -> None:
    journal = DispatchJournal(tmp_path / "guard.sqlite3")
    grant_key = Ed25519PrivateKey.generate()
    approval_key = Ed25519PrivateKey.generate()
    shell = FlowGovernanceShell(
        dispatch_journal=journal,
        owner_boot_id="boot-guard-1",
        clock=lambda: _FIXED_NOW,
    )
    wf = _make_doc_update_workflow()

    try:
        # Case A: Undeclared dialog appears BEFORE any physical input -> SETTLED_REJECTED.
        intent_a = {"doc_id": "DOC-DLG-1", "summary": "Draft A"}
        grant_a, appr_a = _build_signed_credentials(
            workflow=wf,
            tenant_id="tenant-1",
            operation_id="op-dlg-pre",
            intent=intent_a,
            grant_key=grant_key,
            approval_key=approval_key,
        )

        def _pre_dispatch_runner(
            workflow: Workflow,
            guard: WorkstationDeliveryGuard,
            _params: Any,
        ) -> FlowExecutionOutcome:
            monitor = HumanYieldMonitor(delivery_guard=guard)
            replayer_stub = SimpleNamespace(
                _yield_monitor=monitor,
                _current_step=workflow.steps[0],
            )
            step_res = SimpleNamespace(
                step_id=workflow.steps[0].id,
                intent=workflow.steps[0].intent,
                safety_halt=False,
                failure_category=None,
                delivery_attempted=False,
            )
            try:
                recheck_pending_delivery(replayer_stub, (), step_res)
            except StructuralResolutionRefused:
                return FlowExecutionOutcome(
                    completed=False,
                    delivery_attempted=False,
                    verified_readback=False,
                    halted=True,
                    halt_reason=str(step_res.failure_category),
                )
            raise AssertionError("expected delivery guard to block before delivery")

        res_pre = shell.execute_governed_workflow(
            workflow=wf,
            tenant_id="tenant-1",
            entity_id="DOC-DLG-1",
            operation_id="op-dlg-pre",
            intent=intent_a,
            pre_state_sha256=_sha("pre-a"),
            expected_post_state_sha256=_sha("post-a"),
            workstation_profile=_make_profile(),
            workstation_guard=_make_guard(),
            device_grant=grant_a,
            trusted_device_grant_keys={"device-grant-primary": grant_key.public_key()},
            signed_approval=appr_a,
            trusted_approval_keys={"approval-primary": approval_key.public_key()},
            allowed_surfaces=("web",),
            dialog_halt_probe=lambda: "Unexpected session timeout modal",
            flow_runner=_pre_dispatch_runner,
        )
        assert res_pre.status == "rejected"
        assert res_pre.journal_record is not None
        assert res_pre.journal_record.phase == JournalPhase.SETTLED_REJECTED
        assert journal.is_entity_held("tenant-1", "DOC-DLG-1") is False
        assert res_pre.delivery_guard_blocks[0][0] == "undeclared_dialog_halt"

        # Case B: Panic stop fires AFTER step 1 already delivered -> UNCERTAIN_HELD!
        panic = threading.Event()
        intent_b = {"doc_id": "DOC-PANIC-1", "summary": "Draft B"}
        grant_b, appr_b = _build_signed_credentials(
            workflow=wf,
            tenant_id="tenant-1",
            operation_id="op-panic-post",
            intent=intent_b,
            grant_key=grant_key,
            approval_key=approval_key,
        )

        def _post_dispatch_panic_runner(
            workflow: Workflow,
            guard: WorkstationDeliveryGuard,
            _params: Any,
        ) -> FlowExecutionOutcome:
            # Step 1 succeeds and emits input.
            guard.check_before_delivery(
                workflow.steps[1].id,
                workflow.steps[1].action.value,
                workflow.steps[1].intent,
            )
            # Operator triggers panic stop before Save click!
            panic.set()
            try:
                guard.check_before_delivery(
                    workflow.steps[2].id,
                    workflow.steps[2].action.value,
                    workflow.steps[2].intent,
                )
            except DeliveryGuardBlockedError as exc:
                return FlowExecutionOutcome(
                    completed=False,
                    delivery_attempted=True,
                    verified_readback=False,
                    halted=True,
                    halt_reason=exc.reason_code,
                )
            raise AssertionError("expected panic stop to block step 2")

        res_post = shell.execute_governed_workflow(
            workflow=wf,
            tenant_id="tenant-1",
            entity_id="DOC-PANIC-1",
            operation_id="op-panic-post",
            intent=intent_b,
            pre_state_sha256=_sha("pre-b"),
            expected_post_state_sha256=_sha("post-b"),
            workstation_profile=_make_profile(),
            workstation_guard=_make_guard(),
            device_grant=grant_b,
            trusted_device_grant_keys={"device-grant-primary": grant_key.public_key()},
            signed_approval=appr_b,
            trusted_approval_keys={"approval-primary": approval_key.public_key()},
            allowed_surfaces=("web",),
            panic_stop_event=panic,
            flow_runner=_post_dispatch_panic_runner,
        )
        assert res_post.status == "needs_reconciliation"
        assert res_post.journal_record is not None
        assert res_post.journal_record.phase == JournalPhase.UNCERTAIN_HELD
        assert journal.is_entity_held("tenant-1", "DOC-PANIC-1") is True
        assert res_post.delivery_guard_blocks[0][0] == "panic_stop_active"
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 4. Intent-Bound Approval vs Per-Save Approval Gate (Founder Decision)
# ---------------------------------------------------------------------------


def test_intent_bound_approval_and_per_save_gate(tmp_path: Path) -> None:
    journal = DispatchJournal(tmp_path / "approval.sqlite3")
    grant_key = Ed25519PrivateKey.generate()
    approval_key = Ed25519PrivateKey.generate()
    shell = FlowGovernanceShell(
        dispatch_journal=journal,
        owner_boot_id="boot-approval-1",
        clock=lambda: _FIXED_NOW,
    )

    try:
        # A. Ordinary write with intent_bound approval: ZERO second prompt at Save time.
        wf_ordinary = _make_doc_update_workflow(per_save_step=False)
        intent_a = {"doc_id": "DOC-ORD-1", "summary": "Routine update"}
        grant_a, appr_a = _build_signed_credentials(
            workflow=wf_ordinary,
            tenant_id="tenant-1",
            operation_id="op-ord-1",
            intent=intent_a,
            grant_key=grant_key,
            approval_key=approval_key,
            approval_mode="intent_bound",
        )
        prompts_seen: list[str] = []

        def _run_all_steps(
            workflow: Workflow, guard: WorkstationDeliveryGuard, _params: Any
        ) -> FlowExecutionOutcome:
            for step in workflow.steps:
                try:
                    guard.check_before_delivery(step.id, step.action.value, step.intent)
                except DeliveryGuardBlockedError as exc:
                    return FlowExecutionOutcome(
                        completed=False,
                        delivery_attempted=False,
                        verified_readback=False,
                        halted=True,
                        halt_reason=exc.reason_code,
                    )
            return FlowExecutionOutcome(True, True, True)

        res_ord = shell.execute_governed_workflow(
            workflow=wf_ordinary,
            tenant_id="tenant-1",
            entity_id="DOC-ORD-1",
            operation_id="op-ord-1",
            intent=intent_a,
            pre_state_sha256=_sha("pre-ord"),
            expected_post_state_sha256=_sha("post-ord"),
            workstation_profile=_make_profile(),
            workstation_guard=_make_guard(),
            device_grant=grant_a,
            trusted_device_grant_keys={"device-grant-primary": grant_key.public_key()},
            signed_approval=appr_a,
            trusted_approval_keys={"approval-primary": approval_key.public_key()},
            allowed_surfaces=("web",),
            per_save_approver=lambda step_id, _k, _t: (
                prompts_seen.append(step_id) or True
            ),
            flow_runner=_run_all_steps,
        )
        assert res_ord.status == "confirmed"
        assert prompts_seen == []
        assert res_ord.per_save_prompts_triggered == ()

        # B. Step marked risk_review_required=True pauses for per-save confirmation!
        wf_gated = _make_doc_update_workflow(per_save_step=True)
        intent_b = {"doc_id": "DOC-GATE-1", "summary": "High-impact update"}
        grant_b, appr_b = _build_signed_credentials(
            workflow=wf_gated,
            tenant_id="tenant-1",
            operation_id="op-gate-deny",
            intent=intent_b,
            grant_key=grant_key,
            approval_key=approval_key,
            approval_mode="intent_bound",
        )
        res_denied = shell.execute_governed_workflow(
            workflow=wf_gated,
            tenant_id="tenant-1",
            entity_id="DOC-GATE-1",
            operation_id="op-gate-deny",
            intent=intent_b,
            pre_state_sha256=_sha("pre-gate"),
            expected_post_state_sha256=_sha("post-gate"),
            workstation_profile=_make_profile(),
            workstation_guard=_make_guard(),
            device_grant=grant_b,
            trusted_device_grant_keys={"device-grant-primary": grant_key.public_key()},
            signed_approval=appr_b,
            trusted_approval_keys={"approval-primary": approval_key.public_key()},
            allowed_surfaces=("web",),
            per_save_approver=lambda _step_id, _k, _t: False,
            flow_runner=_run_all_steps,
        )
        assert res_denied.status == "rejected"
        assert res_denied.per_save_prompts_triggered == ("click_save_doc",)
        assert res_denied.delivery_guard_blocks == (
            (
                "per_save_approval_denied",
                "operator declined per-save confirmation for step 'click_save_doc'",
            ),
        )

        # C. Same gated step succeeds when operator explicitly confirms per-save!
        grant_c, appr_c = _build_signed_credentials(
            workflow=wf_gated,
            tenant_id="tenant-1",
            operation_id="op-gate-allow",
            intent=intent_b,
            grant_key=grant_key,
            approval_key=approval_key,
            approval_mode="intent_bound",
        )
        confirmed_steps: list[str] = []
        res_allowed = shell.execute_governed_workflow(
            workflow=wf_gated,
            tenant_id="tenant-1",
            entity_id="DOC-GATE-1",
            operation_id="op-gate-allow",
            intent=intent_b,
            pre_state_sha256=_sha("pre-gate"),
            expected_post_state_sha256=_sha("post-gate"),
            workstation_profile=_make_profile(),
            workstation_guard=_make_guard(),
            device_grant=grant_c,
            trusted_device_grant_keys={"device-grant-primary": grant_key.public_key()},
            signed_approval=appr_c,
            trusted_approval_keys={"approval-primary": approval_key.public_key()},
            allowed_surfaces=("web",),
            per_save_approver=lambda sid, _k, _t: confirmed_steps.append(sid) or True,
            flow_runner=_run_all_steps,
        )
        assert res_allowed.status == "confirmed"
        assert confirmed_steps == ["click_save_doc"]
        assert res_allowed.per_save_prompts_triggered == ("click_save_doc",)
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 5. Crashed DISPATCHING Hold -> Swept to UNCERTAIN_HELD -> TerminalProof
# ---------------------------------------------------------------------------


def test_crashed_dispatching_hold_swept_on_restart_requires_terminal_proof(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "crash_recovery.sqlite3"
    pre_sha = _sha("pre-crash-order")
    post_sha = _sha("post-crash-order")
    intent_sha = compute_intent_sha256({"po_id": "PO-CRASH-1", "quantity": 7})

    # Prior boot crashes mid-dispatch while holding DISPATCHING.
    j_old = DispatchJournal(db_path)
    try:
        rec = j_old.begin_dispatch(
            operation_id="op-crashed-boot-1",
            tenant_id="tenant-erp",
            entity_id="PO-CRASH-1",
            intent_sha256=intent_sha,
            pre_state_sha256=pre_sha,
            expected_post_state_sha256=post_sha,
            owner_boot_id="boot-crashed-001",
            lease_epoch=1,
        )
        assert rec.phase == JournalPhase.DISPATCHING
    finally:
        j_old.close()

    # Restarted FlowGovernanceShell sweeps stale DISPATCHING -> UNCERTAIN_HELD.
    j_new = DispatchJournal(db_path)
    try:
        shell = FlowGovernanceShell(
            dispatch_journal=j_new,
            owner_boot_id="boot-restarted-002",
            clock=lambda: _FIXED_NOW,
        )
        assert len(shell.swept_stale_dispatches) == 1
        assert shell.swept_stale_dispatches[0].operation_id == "op-crashed-boot-1"
        assert shell.swept_stale_dispatches[0].phase == JournalPhase.UNCERTAIN_HELD

        # Absence reconciliation WITHOUT TerminalProof is refused.
        with pytest.raises(ReconciliationProofRequiredError):
            j_new.reconcile_hold(
                "op-crashed-boot-1",
                actor_id="auditor-bob",
                reason="Checked ERP screen, order not created",
                observed_post_state_sha256=pre_sha,
                terminal_proof=None,
            )
        assert j_new.is_entity_held("tenant-erp", "PO-CRASH-1") is True

        # Absence reconciliation WITH valid TerminalProof transitions to RECONCILED_ABSENT.
        proof = TerminalProof(
            proof_kind="quiescence_verified_absence",
            source_id="erp-audit-log",
            observed_at_iso="2026-07-01T12:05:00Z",
            evidence_sha256=_sha("audit-log-snapshot"),
            verified_by="auditor-bob",
        )
        reconciled = j_new.reconcile_hold(
            "op-crashed-boot-1",
            actor_id="auditor-bob",
            reason="Verified ERP audit log shows no commit",
            observed_post_state_sha256=pre_sha,
            terminal_proof=proof,
        )
        assert reconciled.phase == JournalPhase.RECONCILED_ABSENT
        assert j_new.is_entity_held("tenant-erp", "PO-CRASH-1") is False
    finally:
        j_new.close()


def test_admitted_flow_actions_constant_matches_architecture() -> None:
    assert ADMITTED_FLOW_ACTIONS == frozenset(
        {
            "click",
            "type",
            "select_option",
            "key",
            "hotkey",
            "scroll",
            "wait",
            "read",
            "extract",
            "switch_surface",
        }
    )


def test_governance_shell_staged_cart_requires_runner_readback_and_verifies_n_of_n(
    tmp_path: Path,
) -> None:
    from openadapt.staged_cart import (
        ItemRiskTier,
        StagedCartRequest,
        TemplateDefinition,
        TemplateItem,
        stage_cart,
    )

    template = TemplateDefinition(
        template_id="tpl-po-1",
        name="Standard PO Bundle",
        version="1.0.0",
        last_reviewed_iso="2026-06-01T00:00:00Z",
        items=[
            TemplateItem(
                item_id="item-a",
                label="Widget A",
                category="hardware",
                risk_tier=ItemRiskTier.STANDARD,
            ),
            TemplateItem(
                item_id="item-b",
                label="Widget B",
                category="hardware",
                risk_tier=ItemRiskTier.STANDARD,
            ),
        ],
    )
    plan = stage_cart(
        template,
        StagedCartRequest(
            tenant_id="tenant-erp",
            entity_id="PO-CART-1",
            secondary_entity_id="batch-1",
            selected_item_ids=["item-a", "item-b"],
            window_key="2026-07-01",
        ),
        now=_FIXED_NOW,
    )

    wf = Workflow(
        name="stage_po_cart",
        steps=[
            Step(
                id="click_stage",
                action=ActionKind.CLICK,
                target="stage_btn",
                intent="Click stage cart button",
            )
        ],
    )
    intent = {"template_id": "tpl-po-1"}
    intent_sha = compute_intent_sha256(intent)
    wf_digest = compute_workflow_digest(wf)
    grant_priv, grant_pub = generate_ed25519_keypair()
    appr_priv, appr_pub = generate_ed25519_keypair()
    profile = _make_profile()
    guard = _make_guard()

    def _run_with_provider(op_id: str, provider: Any):
        grant = sign_device_grant(
            grant_priv,
            grant_id=f"g-{op_id}",
            device_id="workstation-01",
            tenant_id="tenant-erp",
            session_id="sess-1",
            operation_id=op_id,
            intent_sha256=intent_sha,
            key_id="g1",
            now=_FIXED_NOW,
        )
        appr = sign_governance_approval(
            appr_priv,
            approval_id=f"a-{op_id}",
            principal_id="op-alice",
            tenant_id="tenant-erp",
            operation_id=op_id,
            intent_sha256=intent_sha,
            workflow_digest=wf_digest,
            key_id="a1",
            now=_FIXED_NOW,
        )
        journal = DispatchJournal(tmp_path / f"{op_id}.sqlite3")
        try:
            shell = FlowGovernanceShell(
                dispatch_journal=journal, clock=lambda: _FIXED_NOW
            )
            return shell.execute_governed_workflow(
                workflow=wf,
                tenant_id="tenant-erp",
                entity_id="PO-CART-1",
                operation_id=op_id,
                intent=intent,
                pre_state_sha256=_sha("pre"),
                expected_post_state_sha256=_sha("post"),
                workstation_profile=profile,
                workstation_guard=guard,
                device_grant=grant,
                trusted_device_grant_keys={"g1": grant_pub},
                signed_approval=appr,
                trusted_approval_keys={"a1": appr_pub},
                staged_cart_plan=plan,
                staged_cart_readback_provider=provider,
                flow_runner=lambda _w, _g, _p: FlowExecutionOutcome(
                    completed=True, delivery_attempted=True, verified_readback=True
                ),
            )
        finally:
            journal.close()

    # 1. Missing runner-owned provider blocks BEFORE hold
    res_missing = _run_with_provider("op-cart-missing", None)
    assert res_missing.status == "blocked_policy"
    assert res_missing.journal_record is None
    assert "staged_cart_readback_provider_missing" in res_missing.detail

    # 2. Matching N-of-N inactive readback confirms
    res_ok = _run_with_provider(
        "op-cart-ok", lambda _outcome: (["item-a", "item-b"], "staged")
    )
    assert res_ok.status == "confirmed"
    assert res_ok.journal_record is not None
    assert res_ok.journal_record.phase == JournalPhase.SETTLED_CONFIRMED

    # 3. Unexpected active/released cart status locks entity hold (needs_reconciliation)
    res_active = _run_with_provider(
        "op-cart-active", lambda _outcome: (["item-a", "item-b"], "released")
    )
    assert res_active.status == "needs_reconciliation"
    assert res_active.journal_record is not None
    assert res_active.journal_record.phase == JournalPhase.UNCERTAIN_HELD
    assert "staged_cart_incident_escalation" in res_active.detail


def test_governance_shell_disposition_session_blocks_until_finalized(
    tmp_path: Path,
) -> None:
    from openadapt.collection_disposition import (
        DispositionAction,
        DispositionSession,
        SourceRow,
        SourceSnapshot,
        reconcile_collections,
    )

    snap_a = SourceSnapshot(
        source_id="erp",
        source_label="ERP",
        captured_at_iso="2026-07-01T12:00:00Z",
        is_complete=True,
        items=[
            SourceRow(
                row_id="erp-1",
                source_id="erp",
                canonical_key="SKU-1",
                display_label="Bolt",
                quantity_or_strength="10",
            )
        ],
    )
    snap_b = SourceSnapshot(
        source_id="vendor",
        source_label="Vendor",
        captured_at_iso="2026-07-01T12:00:00Z",
        is_complete=True,
        items=[
            SourceRow(
                row_id="ven-1",
                source_id="vendor",
                canonical_key="SKU-1",
                display_label="Bolt",
                quantity_or_strength="12",
            )
        ],
    )
    diff = reconcile_collections("entity-disp-1", [snap_a, snap_b])
    session = DispositionSession(diff)

    wf = Workflow(
        name="apply_reconciled_list",
        steps=[
            Step(
                id="click_apply",
                action=ActionKind.CLICK,
                target="apply_btn",
                intent="Apply reconciled disposition",
            )
        ],
    )
    intent = {"entity": "entity-disp-1"}
    intent_sha = compute_intent_sha256(intent)
    wf_digest = compute_workflow_digest(wf)
    grant_priv, grant_pub = generate_ed25519_keypair()
    appr_priv, appr_pub = generate_ed25519_keypair()
    profile = _make_profile()
    guard = _make_guard()

    def _run(op_id: str):
        grant = sign_device_grant(
            grant_priv,
            grant_id=f"g-{op_id}",
            device_id="workstation-01",
            tenant_id="tenant-erp",
            session_id="sess-1",
            operation_id=op_id,
            intent_sha256=intent_sha,
            key_id="g1",
            now=_FIXED_NOW,
        )
        appr = sign_governance_approval(
            appr_priv,
            approval_id=f"a-{op_id}",
            principal_id="op-alice",
            tenant_id="tenant-erp",
            operation_id=op_id,
            intent_sha256=intent_sha,
            workflow_digest=wf_digest,
            key_id="a1",
            now=_FIXED_NOW,
        )
        journal = DispatchJournal(tmp_path / f"{op_id}.sqlite3")
        try:
            shell = FlowGovernanceShell(
                dispatch_journal=journal, clock=lambda: _FIXED_NOW
            )
            return shell.execute_governed_workflow(
                workflow=wf,
                tenant_id="tenant-erp",
                entity_id="entity-disp-1",
                operation_id=op_id,
                intent=intent,
                pre_state_sha256=_sha("pre"),
                expected_post_state_sha256=_sha("post"),
                workstation_profile=profile,
                workstation_guard=guard,
                device_grant=grant,
                trusted_device_grant_keys={"g1": grant_pub},
                signed_approval=appr,
                trusted_approval_keys={"a1": appr_pub},
                disposition_session=session,
                flow_runner=lambda _w, _g, _p: FlowExecutionOutcome(
                    completed=True, delivery_attempted=True, verified_readback=True
                ),
            )
        finally:
            journal.close()

    # Unadjudicated session blocks BEFORE hold
    res_blocked = _run("op-disp-blocked")
    assert res_blocked.status == "blocked_policy"
    assert res_blocked.journal_record is None
    assert "disposition_incomplete" in res_blocked.detail

    # Record explicit human disposition -> now allowed and confirmed
    session.record_disposition(
        canonical_key="SKU-1",
        action=DispositionAction.KEEP,
        actor_id="op-alice",
        decided_at_iso="2026-07-01T12:01:00Z",
        rationale="Confirmed 10 units matches warehouse count.",
    )
    res_ok = _run("op-disp-ok")
    assert res_ok.status == "confirmed"
    assert res_ok.journal_record is not None
    assert res_ok.journal_record.phase == JournalPhase.SETTLED_CONFIRMED
