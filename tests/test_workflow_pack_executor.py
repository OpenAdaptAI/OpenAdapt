"""Unit tests for WorkflowPackExecutor exact typed entity identity matching."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openadapt.capability_runtime import CapabilityRuntime, sign_capability_approval
from openadapt.workflow_pack import (
    FlowOperationContract,
    ReadbackContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    compute_pack_sha256,
    sign_workflow_pack,
)
from openadapt.workflow_pack_executor import (
    InMemorySurfaceDriver,
    WorkflowPackExecutor,
    _entity_id_matches,
    build_workflow_contract,
    build_workflow_intent,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    generate_ed25519_keypair,
    reference_accounts_payable_profile,
    sign_workstation_profile,
)

_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
_ISSUED = (_NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
_EXPIRES = (_NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("123", "123"),
        ("123", "  123  "),
        ("INV-123", "inv-123"),
        ("123", "Entity ID: 123 | Status: Draft"),
        ("123", "Record #123"),
        ("123", "ID: 123."),
        ("Ann", "Account: Ann (Active)"),
        ("INV-12", "Invoice: INV-12, Pending"),
    ],
)
def test_entity_id_matches_exact_and_token_boundary(expected: str, actual: str) -> None:
    assert _entity_id_matches(expected, actual) is True


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("123", "12345"),
        ("123", "0123"),
        ("123", "123-45"),
        ("123", "123_45"),
        ("123", "123.45"),
        ("123", "9.123"),
        ("123", "A123"),
        ("123", "123B"),
        ("Ann", "Anne"),
        ("Ann", "JoAnn"),
        ("Ann", "Ann-Marie"),
        ("INV-12", "INV-123"),
        ("", "123"),
        ("123", ""),
    ],
)
def test_entity_id_matches_rejects_partial_substrings(
    expected: str, actual: str
) -> None:
    assert _entity_id_matches(expected, actual) is False


def _run_identity_check_execution(
    tmp_path: Path, *, expected_entity_id: str, observed_banner: str
) -> Any:
    prof_key, prof_pub = generate_ed25519_keypair()
    pack_key, pack_pub = generate_ed25519_keypair()
    approval_key, _ = generate_ed25519_keypair()

    flow_bundle = {
        "ir_version": "2",
        "workflows": {
            "stage_invoice_draft": {
                "steps": [
                    {
                        "id": "fill_amount",
                        "action": "fill",
                        "selector": "#amount",
                        "value_param": "amount",
                    },
                    {"id": "save_btn", "action": "click", "selector": "#save"},
                ]
            }
        },
    }
    profile = reference_accounts_payable_profile(prof_pub).model_copy(
        update={
            "trusted_pack_signing_keys": {"pack-2026": pack_pub},
            "allowed_operations": ("invoice.stage_draft",),
        }
    )
    signed_profile = sign_workstation_profile(profile, prof_key, key_id="prof-1")
    op = FlowOperationContract(
        operation_name="invoice.stage_draft",
        action_kind="mutation",
        flow_bundle_sha256=compute_flow_bundle_sha256(flow_bundle),
        entry_workflow_id="stage_invoice_draft",
        allowed_origins=("https://erp.acme-finance.example",),
        identity_selector="#invoice-id",
        first_mutation_step_id="fill_amount",
        safe_action_labels=("Save Draft",),
        readback=ReadbackContract(
            mode="fresh_get_separate_context",
            readback_path="/ap/invoices/view",
            target_selector="#amount",
            expected_value_param="amount",
        ),
    )
    pack = WorkflowPack(
        pack_id="ap-invoice-pack",
        serial=1,
        issued_at=_ISSUED,
        expires_at=_EXPIRES,
        operations=(op,),
    )
    signed_pack = sign_workflow_pack(pack, pack_key, key_id="pack-2026")
    runtime = CapabilityRuntime(ledger_path=tmp_path / "ledger.jsonl")
    work_dt = datetime(2026, 6, 15, 10, 0, 0)
    guard = WorkstationGuard(
        profile.guard,
        allowed_origins=profile.control_plane.allowed_origins,
        screen_lock_probe=lambda: False,
        local_datetime_fn=lambda: work_dt,
    )
    driver = InMemorySurfaceDriver(
        origin="https://erp.acme-finance.example",
        path="/ap/invoices/view",
        app="chromium",
        pages={
            "/ap/invoices/view": {
                "#invoice-id": observed_banner,
                "#amount": "100.00",
            }
        },
        control_labels={"#save": "Save Draft"},
    )
    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys={"prof-1": prof_pub},
        pack_trusted_keys=profile.trusted_pack_signing_keys,
        capability_runtime=runtime,
        guard=guard,
        driver=driver,
        flow_bundles={op.flow_bundle_sha256: flow_bundle},
        clock=lambda: _NOW,
    )
    params = {"amount": "250.00"}
    contract = build_workflow_contract(pack, op)
    intent = build_workflow_intent(
        tenant_id="acme",
        entity_id=expected_entity_id,
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        pack_sha256=compute_pack_sha256(pack),
        flow_bundle_sha256=op.flow_bundle_sha256,
        operation_name="invoice.stage_draft",
        request_id="req-id-1",
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=approval_key,
        contract=contract,
        entity_id=expected_entity_id,
        intent=intent,
        principal_id="reviewer.alice",
    )
    return executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id=expected_entity_id,
        request_id="req-id-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant_verified=True,
    )


def test_executor_blocks_substring_entity_id_123_against_12345(tmp_path: Path) -> None:
    result = _run_identity_check_execution(
        tmp_path / "substring_fail",
        expected_entity_id="123",
        observed_banner="12345",
    )
    assert result.status == "blocked"
    assert result.reason_code == "identity_mismatch"


def test_executor_allows_exact_entity_id_123_against_123(tmp_path: Path) -> None:
    result = _run_identity_check_execution(
        tmp_path / "exact_pass",
        expected_entity_id="123",
        observed_banner="123",
    )
    assert result.status == "completed"
