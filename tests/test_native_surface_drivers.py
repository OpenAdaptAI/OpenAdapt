"""Tests for governed native surface drivers (Windows UIA, macOS AX, Remote Display) & registry."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openadapt.capability_runtime import CapabilityRuntime
from openadapt.dialog_guard import DialogHardHaltError
from openadapt.native_surface_drivers import (
    MacosAxIdentity,
    MacosAxSurfaceDriver,
    RemoteDisplaySurfaceDriver,
    RemoteSessionIdentity,
    SurfaceDriverRegistry,
    WindowsUiaSurfaceDriver,
    WindowsWindowIdentity,
)
from openadapt.surface_drivers import (
    InMemorySurfaceDriver,
    SurfaceDriver,
    SurfaceDriverError,
)
from openadapt.workflow_pack import (
    FlowOperationContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    sign_workflow_pack,
)
from openadapt.workflow_pack_executor import WorkflowPackExecutor
from openadapt.workstation_profile import (
    BrandingPolicy,
    CapabilityFlags,
    ControlPlanePolicy,
    WorkstationMode,
    WorkstationProfile,
    generate_ed25519_keypair,
    sign_workstation_profile,
)


class _FakeNativeBackend:
    """Cross-platform test double for a Flow native UI backend."""

    def __init__(
        self,
        *,
        fields: Mapping[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        self.fields: dict[str, str] = dict(fields or {})
        self.saved: dict[str, str] = dict(fields or {})
        self.labels: dict[str, str] = dict(labels or {})
        self.actions: list[tuple[str, str]] = []

    def navigate(self, path: str) -> None:
        self.actions.append(("navigate", path))

    def read_text(self, selector: str) -> str:
        if selector not in self.fields:
            raise KeyError(selector)
        return self.fields[selector]

    def read_control_label(self, selector: str) -> str:
        return self.labels.get(selector, "")

    def fill_text(self, selector: str, value: str) -> None:
        self.fields[selector] = value
        self.actions.append(("fill_text", selector))

    def click(self, selector: str) -> None:
        self.saved = dict(self.fields)
        self.actions.append(("click", selector))

    def readback_fresh(self, path: str, selector: str) -> str:
        self.actions.append(("readback_fresh", f"{path}:{selector}"))
        return self.saved[selector]


def test_windows_uia_driver_identity_modal_and_evidence_tier() -> None:
    backend = _FakeNativeBackend(
        fields={"#record_id": "REC-42", "#notes": "initial"},
        labels={"#save_btn": "Save Draft"},
    )
    identity = [
        WindowsWindowIdentity(
            app_name="AcmeDesktop.exe",
            window_title="Workspace - REC-42",
            pid=4242,
            session_id=1,
        )
    ]
    modals: list[dict[str, str]] = []
    driver = WindowsUiaSurfaceDriver(
        backend,
        expected_app="AcmeDesktop.exe",
        expected_pid=4242,
        expected_session_id=1,
        expected_window_title_contains="Workspace",
        identity_probe=lambda: identity[0],
        modal_probe=lambda: modals,
    )
    assert isinstance(driver, SurfaceDriver)
    assert driver.surface_kind() == "windows_uia"
    assert driver.read_text("#record_id") == "REC-42"
    assert driver.read_control_label("#save_btn") == "Save Draft"

    driver.fill_text("#notes", "updated-note")
    driver.click("#save_btn")
    assert driver.readback_fresh_get("/records/42", "#notes") == "updated-note"
    assert driver.last_readback_evidence_tier == "windows_uia_tree"

    # PID drift fails closed
    identity[0] = WindowsWindowIdentity(
        app_name="AcmeDesktop.exe",
        window_title="Workspace - REC-42",
        pid=9999,
        session_id=1,
    )
    with pytest.raises(SurfaceDriverError) as exc_info:
        driver.read_text("#record_id")
    assert exc_info.value.reason_code == "window_identity_mismatch"

    # Restore identity, inject unexpected modal -> DialogHardHaltError
    identity[0] = WindowsWindowIdentity(
        app_name="AcmeDesktop.exe",
        window_title="Workspace - REC-42",
        pid=4242,
        session_id=1,
    )
    modals.append(
        {"id": "unexpected-modal", "type": "modal", "message": "Confirm action?"}
    )
    with pytest.raises(DialogHardHaltError):
        driver.click("#save_btn")


def test_macos_ax_driver_identity_modal_and_evidence_tier() -> None:
    backend = _FakeNativeBackend(
        fields={"ax:title": "Order #100", "ax:status": "Draft"},
        labels={"ax:save": "Save Draft"},
    )
    identity = [
        MacosAxIdentity(
            bundle_id="com.acme.workspace",
            pid=7711,
            window_title="Acme Workspace",
            app_name="Acme Workspace",
        )
    ]
    modals: list[dict[str, str]] = []
    driver = MacosAxSurfaceDriver(
        backend,
        expected_bundle_id="com.acme.workspace",
        expected_pid=7711,
        expected_window_title_contains="Acme",
        identity_probe=lambda: identity[0],
        modal_probe=lambda: modals,
    )
    assert isinstance(driver, SurfaceDriver)
    assert driver.surface_kind() == "macos_ax"
    assert driver.read_text("ax:title") == "Order #100"

    driver.fill_text("ax:status", "Staged")
    driver.click("ax:save")
    assert driver.readback_fresh_get("/orders/100", "ax:status") == "Staged"
    assert driver.last_readback_evidence_tier == "macos_ax_tree"

    # Bundle ID drift fails closed
    identity[0] = MacosAxIdentity(
        bundle_id="com.other.app",
        pid=7711,
        window_title="Acme Workspace",
    )
    with pytest.raises(SurfaceDriverError) as exc_info:
        driver.fill_text("ax:status", "Tampered")
    assert exc_info.value.reason_code == "macos_ax_identity_mismatch"

    # Modal check fails closed
    identity[0] = MacosAxIdentity(
        bundle_id="com.acme.workspace",
        pid=7711,
        window_title="Acme Workspace",
    )
    modals.append({"id": "sheet-1", "type": "dialog", "message": "System sheet"})
    with pytest.raises(DialogHardHaltError):
        driver.read_text("ax:title")


def test_remote_display_driver_pixel_only_enforces_non_mutating_without_independent_readback() -> (
    None
):
    backend = _FakeNativeBackend(
        fields={"region:summary": "Account Balance: $100"},
        labels={"region:submit": "Save Draft"},
    )
    ident = RemoteSessionIdentity(
        host="vdi-01.acme.internal",
        session_id="rdp-sess-7",
        window_title="Remote Desktop - vdi-01",
        app_name="Microsoft Remote Desktop",
    )

    # Pixel-only without independent readback -> advisory / non-mutating only
    advisory_driver = RemoteDisplaySurfaceDriver(
        backend,
        mode="outside_session_pixel",
        expected_host="vdi-01.acme.internal",
        expected_session_id="rdp-sess-7",
        identity_probe=lambda: ident,
    )
    assert isinstance(advisory_driver, SurfaceDriver)
    assert advisory_driver.mutation_allowed is False
    assert advisory_driver.read_text("region:summary") == "Account Balance: $100"

    with pytest.raises(SurfaceDriverError) as fill_err:
        advisory_driver.fill_text("region:summary", "mutated")
    assert fill_err.value.reason_code == "pixel_only_mutation_forbidden"

    with pytest.raises(SurfaceDriverError) as click_err:
        advisory_driver.click("region:submit")
    assert click_err.value.reason_code == "pixel_only_mutation_forbidden"

    with pytest.raises(SurfaceDriverError) as rb_err:
        advisory_driver.readback_fresh_get("/account/1", "region:summary")
    assert rb_err.value.reason_code == "pixel_only_readback_untrusted"

    # Pixel-only WITH independent readback tier -> mutations permitted & independent tier recorded
    upgraded_driver = RemoteDisplaySurfaceDriver(
        backend,
        mode="outside_session_pixel",
        expected_host="vdi-01.acme.internal",
        expected_session_id="rdp-sess-7",
        identity_probe=lambda: ident,
        independent_readback_fn=lambda _path, sel: f"api:{backend.saved[sel]}",
        independent_readback_tier="independent_api",
    )
    assert upgraded_driver.mutation_allowed is True
    upgraded_driver.fill_text("region:summary", "Account Balance: $250")
    upgraded_driver.click("region:submit")
    assert (
        upgraded_driver.readback_fresh_get("/account/1", "region:summary")
        == "api:Account Balance: $250"
    )
    assert upgraded_driver.last_readback_evidence_tier == "independent_api"

    # In-session structured mode -> mutations & structured readback permitted
    structured_driver = RemoteDisplaySurfaceDriver(
        backend,
        mode="in_session_structured",
        expected_host="vdi-01.acme.internal",
        expected_session_id="rdp-sess-7",
        identity_probe=lambda: ident,
    )
    assert structured_driver.mutation_allowed is True
    structured_driver.fill_text("region:summary", "Account Balance: $300")
    structured_driver.click("region:submit")
    assert (
        structured_driver.readback_fresh_get("/account/1", "region:summary")
        == "Account Balance: $300"
    )
    assert (
        structured_driver.last_readback_evidence_tier == "remote_in_session_structured"
    )


def test_surface_driver_registry_and_executor_integration(tmp_path: Path) -> None:
    web_driver = InMemorySurfaceDriver(
        origin="https://app.acme.example", fields={"#a": "1"}
    )
    win_backend = _FakeNativeBackend(fields={"#id": "ENT-1", "#val": "hello"})
    win_driver = WindowsUiaSurfaceDriver(
        win_backend,
        expected_app="AcmeWin.exe",
        expected_pid=101,
        expected_session_id=1,
        identity_probe=lambda: WindowsWindowIdentity(
            app_name="AcmeWin.exe",
            window_title="AcmeWin",
            pid=101,
            session_id=1,
            origin="https://app.acme.example",
            path="/records/1",
        ),
    )
    registry = SurfaceDriverRegistry(
        {
            "web": web_driver,
            "windows_uia": win_driver,
        }
    )
    assert registry.supported_surfaces() == ("web", "windows_uia")
    assert registry.resolve("windows_uia") is win_driver

    bundle = {
        "ir_version": "2",
        "workflows": {
            "wf_native_read": {
                "steps": [
                    {"id": "s1", "action": "read_fields", "selectors": {"val": "#val"}},
                ]
            }
        },
    }
    bundle_sha = compute_flow_bundle_sha256(bundle)
    op = FlowOperationContract(
        operation_name="read_native_field",
        action_kind="read_only",
        flow_bundle_sha256=bundle_sha,
        entry_workflow_id="wf_native_read",
        target_surfaces=("windows_uia",),
        allowed_apps=("AcmeWin.exe",),
    )
    resolved = registry.resolve_for_operation(op)
    assert resolved is win_driver

    with pytest.raises(SurfaceDriverError) as err:
        registry.resolve_for_operation(op, preferred_surface="web")
    assert err.value.reason_code == "operation_surface_not_allowed"

    # End-to-end read through WorkflowPackExecutor with WindowsUiaSurfaceDriver
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)

    def _iso(dt: datetime) -> str:
        return dt.isoformat().replace("+00:00", "Z")

    prof_priv, prof_pub = generate_ed25519_keypair()
    pack_priv, pack_pub = generate_ed25519_keypair()
    profile = WorkstationProfile(
        profile_id="acme-win-runner",
        revision=1,
        mode=WorkstationMode.WORKSTATION_RUNNER,
        branding=BrandingPolicy(product_name="Acme Runner", organization_name="Acme"),
        control_plane=ControlPlanePolicy(
            origin="https://cp.acme.example",
            endpoint_key=pack_pub,
            allowed_origins=("https://app.acme.example",),
        ),
        capabilities=CapabilityFlags(ui_automation=True),
        trusted_pack_signing_keys={"k1": pack_pub},
        issued_at=_iso(now - timedelta(minutes=5)),
        expires_at=_iso(now + timedelta(hours=24)),
    )
    signed_profile = sign_workstation_profile(profile, prof_priv, key_id="pk1")
    pack = WorkflowPack(
        pack_id="acme.win.read",
        serial=1,
        issued_at=_iso(now - timedelta(minutes=5)),
        expires_at=_iso(now + timedelta(hours=24)),
        operations=(op,),
    )
    signed_pack = sign_workflow_pack(pack, pack_priv, key_id="k1")

    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys={"pk1": prof_pub},
        capability_runtime=CapabilityRuntime(ledger_path=tmp_path / "ledger.jsonl"),
        driver=resolved,
        flow_bundles={bundle_sha: bundle},
        clock=lambda: now,
        screen_lock_probe=lambda: False,
        microphone_active_probe=lambda: False,
    )
    res = executor.execute_read(
        signed_pack=signed_pack,
        operation_name="read_native_field",
        params={},
    )
    assert res.status == "completed"
    assert res.reads == {"val": "hello"}
