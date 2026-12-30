"""Unit tests for WorkflowPackExecutor exact typed entity identity matching."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openadapt.capability_runtime import CapabilityRuntime, sign_capability_approval
from openadapt.collection_disposition import (
    DispositionAction,
    DispositionSession,
    SourceRow,
    SourceSnapshot,
    reconcile_collections,
)
from openadapt.dialog_guard import DialogGuard, DialogHardHaltError
from openadapt.dispatch_journal import DispatchJournal, JournalPhase
from openadapt.staged_cart import (
    DeclaredVariable,
    ItemRiskTier,
    StagedCartRequest,
    TemplateDefinition,
    TemplateItem,
    stage_cart,
)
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
    PlaywrightSurfaceDriver,
    SignedDeviceGrant,
    WorkflowPackExecutor,
    _entity_id_matches,
    build_workflow_contract,
    build_workflow_intent,
    sign_device_grant,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    canonical_json_bytes,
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
    grant_key, grant_pub = generate_ed25519_keypair()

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
        device_grant_trusted_keys={"grant-2026": grant_pub},
        capability_runtime=runtime,
        guard=guard,
        driver=driver,
        flow_bundles={op.flow_bundle_sha256: flow_bundle},
        dispatch_journal_path=tmp_path / "dispatch_journal.sqlite3",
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
    grant = sign_device_grant(
        grant_key,
        grant_id="grant-id-1",
        device_id="workstation-01",
        tenant_id="acme",
        session_id="sess-1",
        operation_id="req-id-1",
        intent_sha256=hashlib.sha256(canonical_json_bytes(intent)).hexdigest(),
        key_id="grant-2026",
        now=_NOW,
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
        device_grant=grant,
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


def _build_test_harness(
    tmp_path: Path,
    *,
    driver: Any | None = None,
    dialog_guard: DialogGuard | None = None,
    dispatch_journal: DispatchJournal | None = None,
    use_default_journal: bool = True,
) -> tuple[WorkflowPackExecutor, Any, Any, Any, Any, Any, Any]:
    prof_key, prof_pub = generate_ed25519_keypair()
    pack_key, pack_pub = generate_ed25519_keypair()
    approval_key, _ = generate_ed25519_keypair()
    grant_key, grant_pub = generate_ed25519_keypair()

    flow_bundle = {
        "ir_version": "2",
        "workflows": {
            "stage_invoice_draft": {
                "steps": [
                    {
                        "id": "fill_payload",
                        "action": "fill",
                        "selector": "#payload",
                        "value_param": "payload",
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
        first_mutation_step_id="fill_payload",
        safe_action_labels=("Save Draft",),
        readback=ReadbackContract(
            mode="fresh_get_separate_context",
            readback_path="/ap/invoices/view",
            target_selector="#payload",
            expected_value_param="payload",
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
    active_driver = driver or InMemorySurfaceDriver(
        origin="https://erp.acme-finance.example",
        path="/ap/invoices/view",
        app="chromium",
        pages={
            "/ap/invoices/view": {
                "#invoice-id": "INV-500",
                "#payload": "",
            }
        },
        control_labels={"#save": "Save Draft"},
    )
    journal_path = (
        tmp_path / "default_journal.sqlite3"
        if dispatch_journal is None and use_default_journal
        else None
    )
    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys={"prof-1": prof_pub},
        pack_trusted_keys=profile.trusted_pack_signing_keys,
        device_grant_trusted_keys={"grant-2026": grant_pub},
        capability_runtime=runtime,
        guard=guard,
        driver=active_driver,
        flow_bundles={op.flow_bundle_sha256: flow_bundle},
        clock=lambda: _NOW,
        dialog_guard=dialog_guard,
        dispatch_journal=dispatch_journal,
        dispatch_journal_path=journal_path,
    )
    return executor, signed_pack, pack, op, approval_key, grant_key, active_driver


def _sign_req(
    pack: WorkflowPack,
    op: FlowOperationContract,
    approval_key: Any,
    grant_key: Any,
    *,
    entity_id: str,
    request_id: str,
    params: dict[str, Any],
    tenant_id: str = "acme",
    now: datetime = _NOW,
    ttl_seconds: int = 300,
) -> tuple[dict[str, Any], SignedDeviceGrant]:
    contract = build_workflow_contract(pack, op)
    intent = build_workflow_intent(
        tenant_id=tenant_id,
        entity_id=entity_id,
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        pack_sha256=compute_pack_sha256(pack),
        flow_bundle_sha256=op.flow_bundle_sha256,
        operation_name=op.operation_name,
        request_id=request_id,
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=approval_key,
        contract=contract,
        entity_id=entity_id,
        intent=intent,
        principal_id="reviewer.alice",
    )
    grant = sign_device_grant(
        grant_key,
        grant_id=f"grant-{request_id}",
        device_id="workstation-01",
        tenant_id=tenant_id,
        session_id="sess-test",
        operation_id=request_id,
        intent_sha256=hashlib.sha256(canonical_json_bytes(intent)).hexdigest(),
        key_id="grant-2026",
        ttl_seconds=ttl_seconds,
        now=now,
    )
    return approval, grant


def test_executor_supports_structured_json_parameters(tmp_path: Path) -> None:
    executor, signed_pack, pack, op, approval_key, grant_key, driver = (
        _build_test_harness(tmp_path)
    )
    params: dict[str, Any] = {
        "payload": {
            "items": [{"sku": "A1", "qty": 3}],
            "expedite": True,
            "limit": 42.5,
        },
        "count": 3,
        "approved": True,
        "tags": ["batch", "q2"],
    }
    approval, grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-json-1",
        params=params,
    )
    result = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-json-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant,
    )
    assert result.status == "completed"
    assert (
        driver.get_saved_field("#payload", path="/ap/invoices/view")
        == '{"expedite":true,"items":[{"qty":3,"sku":"A1"}],"limit":42.5}'
    )

    # Non-JSON-serializable parameter is rejected cleanly.
    bad_result = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-json-bad",
        params={"payload": object()},
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant,
    )
    assert bad_result.status == "blocked"
    assert bad_result.reason_code == "invalid_param_type"


class _FakeLocator:
    def __init__(self, text: str, *, tag: str = "div") -> None:
        self._text = text
        self._tag = tag

    def count(self) -> int:
        return 1

    def evaluate(self, script: str, timeout: int = 10000) -> str:
        _ = (script, timeout)
        return self._tag

    def input_value(self, timeout: int = 10000) -> str:
        _ = timeout
        return self._text

    def inner_text(self, timeout: int = 10000) -> str:
        _ = timeout
        return self._text


class _FakePlaywrightPage:
    def __init__(
        self, url: str, selectors: dict[str, str], *, context: Any = None
    ) -> None:
        self.url = url
        self._selectors = selectors
        self.context = context
        self.closed = False
        self.listeners: dict[str, list[Any]] = {}
        self.visited_urls: list[str] = []

    def title(self) -> str:
        return "Invoice Portal"

    def on(self, event: str, handler: Any) -> None:
        self.listeners.setdefault(event, []).append(handler)

    def emit_dialog(self, dialog: Any) -> None:
        for fn in self.listeners.get("dialog", []):
            fn(dialog)

    def goto(self, url: str, **kwargs: Any) -> None:
        _ = kwargs
        self.url = url
        self.visited_urls.append(url)

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self._selectors[selector])

    def close(self) -> None:
        self.closed = True


def test_playwright_driver_readback_uses_isolated_fresh_context() -> None:
    created_contexts: list[dict[str, Any]] = []
    closed_contexts: list[bool] = []
    fresh_pages: list[_FakePlaywrightPage] = []

    class _FakeFreshContext:
        def new_page(self) -> _FakePlaywrightPage:
            pg = _FakePlaywrightPage(
                "https://erp.acme-finance.example/ap/invoices/view",
                {"#payload": "confirmed-value"},
            )
            fresh_pages.append(pg)
            return pg

        def close(self) -> None:
            closed_contexts.append(True)

    class _FakeBrowser:
        def new_context(self, **kwargs: Any) -> _FakeFreshContext:
            created_contexts.append(kwargs)
            return _FakeFreshContext()

    class _FakeActingContext:
        browser = _FakeBrowser()

        def storage_state(self) -> dict[str, Any]:
            return {"cookies": [{"name": "sid", "value": "tok"}]}

        def new_page(self) -> _FakePlaywrightPage:
            raise AssertionError(
                "should not reuse acting context when browser.new_context exists"
            )

    acting_page = _FakePlaywrightPage(
        "https://erp.acme-finance.example/ap/invoices/edit",
        {"#payload": "stale-value"},
        context=_FakeActingContext(),
    )
    driver = PlaywrightSurfaceDriver(acting_page)
    observed = driver.readback_fresh_get("/ap/invoices/view", "#payload")

    assert observed == "confirmed-value"
    assert driver.last_readback_evidence_tier == "isolated_browser_context"
    assert len(created_contexts) == 1
    assert created_contexts[0]["service_workers"] == "block"
    assert created_contexts[0]["storage_state"] == {
        "cookies": [{"name": "sid", "value": "tok"}]
    }
    assert len(fresh_pages) == 1 and fresh_pages[0].closed is True
    assert closed_contexts == [True]


def test_playwright_driver_readback_fails_closed_without_isolated_context() -> None:
    class _ContextWithoutBrowser:
        browser = None

        def new_page(self) -> _FakePlaywrightPage:
            raise AssertionError("must NEVER fall back to acting context new_page()")

    acting_page = _FakePlaywrightPage(
        "https://erp.acme-finance.example/ap/invoices/edit",
        {"#payload": "stale-value"},
        context=_ContextWithoutBrowser(),
    )
    driver = PlaywrightSurfaceDriver(acting_page)
    with pytest.raises(RuntimeError, match="isolated_readback_context_unavailable"):
        driver.readback_fresh_get("/ap/invoices/view", "#payload")
    assert driver.last_readback_evidence_tier is None


def test_dialog_guard_hard_halts_execution_and_keeps_journal_uncertain(
    tmp_path: Path,
) -> None:
    guard = DialogGuard()
    journal = DispatchJournal(tmp_path / "journal.sqlite3", clock=lambda: _NOW)
    accepted = False
    dismissed = False

    class _FakeDialog:
        type = "confirm"
        message = "Proceed with irreversible release?"

        def accept(self) -> None:
            nonlocal accepted
            accepted = True

        def dismiss(self) -> None:
            nonlocal dismissed
            dismissed = True

    fake_page = _FakePlaywrightPage(
        "https://erp.acme-finance.example/ap/invoices/view", {}
    )
    guard.attach_playwright_page(fake_page, source_surface="chromium")

    def _trigger_dialog_on_click(action: str, target: str) -> None:
        if action == "click":
            fake_page.emit_dialog(_FakeDialog())

    driver = InMemorySurfaceDriver(
        origin="https://erp.acme-finance.example",
        path="/ap/invoices/view",
        app="chromium",
        pages={"/ap/invoices/view": {"#invoice-id": "INV-500", "#payload": ""}},
        control_labels={"#save": "Save Draft"},
        on_step_hook=_trigger_dialog_on_click,
    )
    executor, signed_pack, pack, op, approval_key, grant_key, _ = _build_test_harness(
        tmp_path, driver=driver, dialog_guard=guard, dispatch_journal=journal
    )
    params = {"payload": "draft-1"}
    approval, grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-dlg-1",
        params=params,
    )

    with pytest.raises(DialogHardHaltError) as exc_info:
        executor.execute_confirmed_write(
            signed_pack,
            "invoice.stage_draft",
            tenant_id="acme",
            entity_id="INV-500",
            request_id="req-dlg-1",
            params=params,
            approval_envelope=approval,
            approval_trusted_key=approval_key.public_key(),
            device_grant=grant,
        )

    assert exc_info.value.event.auto_dismissed is False
    assert accepted is False
    assert dismissed is False
    assert journal.is_entity_held("acme", "INV-500") is True
    active = journal.get_active_hold("acme", "INV-500")
    assert active is not None
    assert active.phase == JournalPhase.UNCERTAIN_HELD
    journal.close()


def test_executor_gates_on_disposition_session_and_dispatch_journal(
    tmp_path: Path,
) -> None:
    journal = DispatchJournal(tmp_path / "journal.sqlite3", clock=lambda: _NOW)
    executor, signed_pack, pack, op, approval_key, grant_key, _ = _build_test_harness(
        tmp_path, dispatch_journal=journal
    )

    # Unadjudicated DispositionSession blocks execution before touching journal.
    diff = reconcile_collections(
        "INV-500",
        [
            SourceSnapshot(
                source_id="erp",
                source_label="ERP Ledger",
                captured_at_iso="2026-06-15T12:00:00Z",
                is_complete=True,
                items=[
                    SourceRow(
                        row_id="r1",
                        source_id="erp",
                        canonical_key="item-a",
                        display_label="Item A",
                        quantity_or_strength="10",
                    )
                ],
            ),
            SourceSnapshot(
                source_id="vendor",
                source_label="Vendor Feed",
                captured_at_iso="2026-06-15T12:00:00Z",
                is_complete=True,
                items=[
                    SourceRow(
                        row_id="r2",
                        source_id="vendor",
                        canonical_key="item-a",
                        display_label="Item A",
                        quantity_or_strength="20",
                    )
                ],
            ),
        ],
    )
    session = DispositionSession(diff)
    params = {"payload": "final-draft"}
    approval, grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-disp-1",
        params=params,
    )

    blocked = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-disp-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant,
        disposition_session=session,
    )
    assert blocked.status == "blocked"
    assert blocked.reason_code == "disposition_not_finalized"
    assert journal.is_entity_held("acme", "INV-500") is False

    # After explicit human adjudication, execution succeeds and settles the journal.
    session.record_disposition(
        canonical_key="item-a",
        action=DispositionAction.KEEP,
        actor_id="reviewer.alice",
        decided_at_iso="2026-06-15T12:05:00Z",
        rationale="Confirmed quantity 10 in signed PO.",
    )
    ok = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-disp-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant,
        disposition_session=session,
    )
    assert ok.status == "completed"
    assert journal.is_entity_held("acme", "INV-500") is False
    rec = journal.get_record("req-disp-1")
    assert rec is not None
    assert rec.phase == JournalPhase.SETTLED_CONFIRMED
    journal.close()


def test_executor_staged_cart_plan_readback_verification(tmp_path: Path) -> None:
    journal = DispatchJournal(tmp_path / "journal.sqlite3", clock=lambda: _NOW)
    executor, signed_pack, pack, op, approval_key, grant_key, _ = _build_test_harness(
        tmp_path, dispatch_journal=journal
    )
    tpl = TemplateDefinition(
        template_id="tpl-inv",
        name="Invoice Bundle",
        version="1.0.0",
        last_reviewed_iso="2026-05-01T00:00:00Z",
        variables=[DeclaredVariable(name="cc", prompt="Cost center", required=True)],
        items=[
            TemplateItem(
                item_id="line-1",
                label="Line 1",
                category="standard",
                risk_tier=ItemRiskTier.STANDARD,
                parameters={"cc": "{cc}"},
                consumed_variables=["cc"],
            )
        ],
    )
    plan = stage_cart(
        tpl,
        StagedCartRequest(
            tenant_id="acme",
            entity_id="INV-500",
            secondary_entity_id="SUB-1",
            filled_variables={"cc": "CC-100"},
            selected_item_ids=["line-1"],
            window_key="2026-06-15",
        ),
        now=_NOW,
    )

    # Missing runner-owned staged_cart_readback_provider MUST fail closed even if
    # caller tries to smuggle observed_staged_items / observed_cart_status in params!
    smuggled_params: dict[str, Any] = {
        "payload": "cart-staged",
        "observed_staged_items": [
            {"item_id": "line-1", "parameters": {"cc": "CC-100"}}
        ],
        "observed_cart_status": "staged",
    }
    approval_smuggle, grant_smuggle = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-cart-smuggle",
        params=smuggled_params,
    )
    blocked_observer = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-cart-smuggle",
        params=smuggled_params,
        approval_envelope=approval_smuggle,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant_smuggle,
        staged_cart_plan=plan,
        staged_cart_readback_provider=None,
    )
    assert blocked_observer.status == "blocked"
    assert blocked_observer.reason_code == "staged_cart_observer_required"
    assert journal.is_entity_held("acme", "INV-500") is False

    params = {"payload": "cart-staged"}
    approval, grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-cart-1",
        params=params,
    )
    ok = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-cart-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant,
        staged_cart_plan=plan,
        staged_cart_readback_provider=lambda _p, _params: (
            [{"item_id": "line-1", "parameters": {"cc": "CC-100"}}],
            "staged",
        ),
    )
    assert ok.status == "completed"
    assert ok.staged_cart_readback is not None
    assert ok.staged_cart_readback.verified is True
    assert journal.is_entity_held("acme", "INV-500") is False

    # Parameter mismatch in staged cart readback fails closed and locks journal hold.
    approval2, grant2 = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-cart-2",
        params=params,
    )
    mismatch = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-cart-2",
        params=params,
        approval_envelope=approval2,
        approval_trusted_key=approval_key.public_key(),
        device_grant=grant2,
        staged_cart_plan=plan,
        staged_cart_readback_provider=lambda _p, _params: (
            [{"item_id": "line-1", "parameters": {"cc": "CC-999"}}],
            "staged",
        ),
    )
    assert mismatch.status == "needs_reconciliation"
    assert mismatch.staged_cart_readback is not None
    assert mismatch.staged_cart_readback.verified is False
    assert mismatch.staged_cart_readback.reason_code == "parameter_mismatch"
    assert journal.is_entity_held("acme", "INV-500") is True
    journal.close()


def test_executor_enforces_signed_device_grant_and_mandatory_dispatch_journal(
    tmp_path: Path,
) -> None:
    executor, signed_pack, pack, op, approval_key, grant_key, _ = _build_test_harness(
        tmp_path, use_default_journal=False
    )
    params = {"payload": "secured-write"}
    approval, valid_grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
    )

    # 1. Missing device_grant fails closed with device_grant_required.
    no_grant = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=None,
    )
    assert no_grant.status == "blocked"
    assert no_grant.reason_code == "device_grant_required"

    # 2. Expired device_grant fails closed with device_grant_invalid.
    _, expired_grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
        now=_NOW - timedelta(hours=2),
        ttl_seconds=60,
    )
    exp_res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=expired_grant,
    )
    assert exp_res.status == "blocked"
    assert exp_res.reason_code == "device_grant_invalid"

    # 3. Grant signed for different operation_id fails closed with device_grant_invalid.
    _, wrong_op_grant = _sign_req(
        pack,
        op,
        approval_key,
        grant_key,
        entity_id="INV-500",
        request_id="req-other",
        params=params,
    )
    wrong_op_res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=wrong_op_grant,
    )
    assert wrong_op_res.status == "blocked"
    assert wrong_op_res.reason_code == "device_grant_invalid"

    # 4. Valid grant without a configured DispatchJournal fails closed with dispatch_journal_required.
    no_journal = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-500",
        request_id="req-sec-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=valid_grant,
    )
    assert no_journal.status == "blocked"
    assert no_journal.reason_code == "dispatch_journal_required"

    # 5. Supplying a durable DispatchJournal succeeds and records real state digests.
    with DispatchJournal(tmp_path / "journal.sqlite3", clock=lambda: _NOW) as journal:
        ok = executor.execute_confirmed_write(
            signed_pack,
            "invoice.stage_draft",
            tenant_id="acme",
            entity_id="INV-500",
            request_id="req-sec-1",
            params=params,
            approval_envelope=approval,
            approval_trusted_key=approval_key.public_key(),
            device_grant=valid_grant,
            dispatch_journal=journal,
        )
        assert ok.status == "completed"
        rec = journal.get_record("req-sec-1")
        assert rec is not None
        assert rec.phase == JournalPhase.SETTLED_CONFIRMED
        assert len(rec.pre_state_sha256) == 64
        assert len(rec.expected_post_state_sha256) == 64
        assert rec.pre_state_sha256 != rec.expected_post_state_sha256
