"""Build-time zero-capture / zero-keyhook checks for workstation-runner builds."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openadapt_desktop.config import EngineConfig
from openadapt_desktop.dispatch import EngineDispatcher
from openadapt_desktop.hosted_runner import RunnerService
from scripts import frozen_notices as notices
from scripts import verify_build_artifact as verify

CLEAN_RUNNER_MANIFEST = (
    "openadapt_desktop/__init__.pyc",
    "openadapt_desktop/main.pyc",
    "openadapt_desktop/hosted_runner.pyc",
    "openadapt_desktop/dispatch.pyc",
    "openadapt_desktop/auth/store.pyc",
    "openadapt_flow/__init__.pyc",
    "openadapt_flow/runtime.pyc",
    "playwright/sync_api.pyc",
    "third_party/onnxruntime/LICENSE",
)


def _runner_notice_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_capture: bool,
) -> tuple[bytes, set[str], dict[str, bytes]]:
    bootloader_text = "\n".join(notices.PYINSTALLER_EXCEPTION_MARKERS) + "\n"
    bootloader_bytes = bootloader_text.encode("utf-8")
    bootloader_sha = hashlib.sha256(bootloader_bytes).hexdigest()
    monkeypatch.setattr(verify, "PYINSTALLER_NOTICE_SHA256", bootloader_sha)

    member_payloads: dict[str, bytes] = {
        notices.PYINSTALLER_NOTICE_MEMBER: bootloader_bytes,
    }
    packages = []
    for pkg_name in notices.REQUIRED_NOTICE_TOKENS:
        if pkg_name == notices.CAPTURE_DISTRIBUTION and not include_capture:
            continue
        member = f"{notices.NOTICE_BUNDLE_MEMBER}/packages/{pkg_name}/LICENSE"
        payload = f"{pkg_name} MIT license\n".encode("utf-8")
        member_payloads[member] = payload
        packages.append(
            {
                "name": pkg_name,
                "version": "1.0.0",
                "license_evidence": ["MIT"],
                "notices": [
                    {
                        "bundled_member": member,
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }
                ],
            }
        )

    inventory = {
        "schema_version": 2,
        "runtime_roots": list(notices.FROZEN_RUNTIME_ROOTS),
        "packages": packages,
        "build_only_packages": [
            {
                "name": notices.PYINSTALLER_DISTRIBUTION,
                "version": notices.PYINSTALLER_VERSION,
                "archive_import_roots": ["PyInstaller"],
            }
        ],
        "embedded_build_components": [
            {
                "name": "pyinstaller-bootloader",
                "source_distribution": notices.PYINSTALLER_DISTRIBUTION,
                "source_version": notices.PYINSTALLER_VERSION,
                "license_scope": "GPL-2.0-or-later WITH PyInstaller-Bootloader-exception",
                "source_member": (
                    f"pyinstaller-{notices.PYINSTALLER_VERSION}.dist-info/licenses/COPYING.txt"
                ),
                "bundled_member": notices.PYINSTALLER_NOTICE_MEMBER,
                "sha256": bootloader_sha,
                "bytes": len(bootloader_bytes),
                "required_markers": list(notices.PYINSTALLER_EXCEPTION_MARKERS),
            }
        ],
    }
    return json.dumps(inventory).encode("utf-8"), set(member_payloads), member_payloads


def test_verify_runner_artifact_passes_on_clean_runner_manifest() -> None:
    verify.verify_runner_artifact(CLEAN_RUNNER_MANIFEST)


@pytest.mark.parametrize(
    "forbidden_member",
    [
        "openadapt_capture/__init__.pyc",
        "openadapt_capture.events",
        "openadapt-capture-0.5.0.dist-info/METADATA",
        "pynput/__init__.pyc",
        "pynput/keyboard/_darwin.pyc",
        "pynput.mouse",
        "openadapt_desktop/recorder.py",
        "openadapt_desktop.recorder",
        "openadapt_desktop/capture_watcher.py",
        "openadapt_desktop.capture_watcher",
    ],
)
def test_verify_runner_artifact_rejects_capture_keyhook_and_recording_modules(
    forbidden_member: str,
) -> None:
    manifest = (*CLEAN_RUNNER_MANIFEST, forbidden_member)
    with pytest.raises(ValueError, match="forbidden capture/keyhook/recording modules"):
        verify.verify_runner_artifact(manifest)


def test_cli_exposes_runner_only_flag() -> None:
    result = subprocess.run(
        [sys.executable, str(verify.ROOT / "scripts" / "verify_build_artifact.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0
    assert "--runner-only" in result.stdout


def test_validate_frozen_notice_inventory_passes_capture_free_runner_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inventory_payload, members, payloads = _runner_notice_fixture(
        monkeypatch, include_capture=False
    )
    roots = verify.validate_frozen_notice_inventory(
        inventory_payload,
        members=members,
        extract_member=payloads.__getitem__,
        require_capture=False,
    )
    assert roots == ("PyInstaller",)


def test_validate_frozen_notice_inventory_rejects_capture_in_runner_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inventory_payload, members, payloads = _runner_notice_fixture(monkeypatch, include_capture=True)
    with pytest.raises(ValueError, match="workstation-runner closure must omit openadapt-capture"):
        verify.validate_frozen_notice_inventory(
            inventory_payload,
            members=members,
            extract_member=payloads.__getitem__,
            require_capture=False,
        )


def test_engine_dispatcher_registers_all_runner_lifecycle_commands(tmp_path: Path) -> None:
    dispatcher = EngineDispatcher(EngineConfig(data_dir=tmp_path))
    expected = {
        "runner_status",
        "runner_enable",
        "runner_disable",
        "runner_pause",
        "runner_resume",
    }
    assert expected.issubset(dispatcher._handlers)  # noqa: SLF001


def test_runner_service_pause_and_resume_hold_at_poll_boundary(tmp_path: Path) -> None:
    emitted: list[tuple[str, dict]] = []
    config = EngineConfig(data_dir=tmp_path, runner_enabled=True)
    services = MagicMock()
    service = RunnerService(
        config,
        services,
        emit=lambda event, data: emitted.append((event, data)),
    )
    service._state = "running"  # noqa: SLF001

    paused = service.pause()
    assert paused["state"] == "paused"
    assert service.tick() == 0.0
    services.flow_bridge.hosted_runner_contract.assert_not_called()

    resumed = service.resume()
    assert resumed["state"] == "running"
    assert [data["state"] for event, data in emitted if event == "runner_state"] == [
        "paused",
        "running",
    ]


def test_runner_service_workstation_guard_blocks_dispatch_and_pauses(tmp_path: Path) -> None:
    calls: list[str] = []

    class _BlockingGuard:
        def check_pre_action(self, *, action_kind: str = "mutation") -> SimpleNamespace:
            calls.append(action_kind)
            return SimpleNamespace(
                allowed=False,
                reason_code="screen_locked",
                detail="workstation screen is locked",
            )

    emitted: list[tuple[str, dict]] = []
    config = EngineConfig(data_dir=tmp_path, runner_enabled=True)
    services = MagicMock()
    service = RunnerService(
        config,
        services,
        emit=lambda event, data: emitted.append((event, data)),
        workstation_guard=_BlockingGuard(),
        workstation_profile_id="clinic-workstation-01",
    )
    service._state = "polling"  # noqa: SLF001

    adapter = MagicMock()
    transport = MagicMock()
    dispatch = SimpleNamespace(
        dispatch_id="dispatch-guard-001",
        run_id="11111111-1111-4111-8111-111111111111",
        workflow_id="wf-1",
    )

    service._handle_dispatch(MagicMock(), adapter, transport, dispatch)  # noqa: SLF001

    assert calls == ["mutation"]
    adapter.execute.assert_not_called()
    adapter.recovery_binding.assert_not_called()
    assert service.journal.get("dispatch-guard-001") is None

    status = service.status()
    assert status["state"] == "paused"
    assert status["guard_active"] is True
    assert status["profile_id"] == "clinic-workstation-01"
    assert status["last_guard_denial"] == "screen_locked"
    assert service.tick() == 0.0
    services.audit.log.assert_called_once_with(
        "hosted_runner_guard_denied",
        dispatch_id="dispatch-guard-001",
        run_id="11111111-1111-4111-8111-111111111111",
        reason_code="screen_locked",
        profile_id="clinic-workstation-01",
    )
    assert emitted[-1][0] == "runner_state"
    assert emitted[-1][1]["state"] == "paused"
    assert emitted[-1][1]["last_guard_denial"] == "screen_locked"


def test_runner_service_workstation_guard_exception_fails_closed(tmp_path: Path) -> None:
    class _ExplodingGuard:
        def check_pre_action(self, *, action_kind: str = "mutation") -> SimpleNamespace:
            raise RuntimeError(f"probe unavailable for {action_kind}")

    config = EngineConfig(data_dir=tmp_path, runner_enabled=True)
    services = MagicMock()
    service = RunnerService(
        config,
        services,
        workstation_guard=_ExplodingGuard(),
        workstation_profile_id="clinic-workstation-02",
    )
    service._state = "polling"  # noqa: SLF001

    adapter = MagicMock()
    dispatch = SimpleNamespace(
        dispatch_id="dispatch-guard-002",
        run_id="22222222-2222-4222-8222-222222222222",
        workflow_id="wf-2",
    )

    service._handle_dispatch(MagicMock(), adapter, MagicMock(), dispatch)  # noqa: SLF001

    adapter.execute.assert_not_called()
    status = service.status()
    assert status["state"] == "paused"
    assert status["guard_active"] is True
    assert status["profile_id"] == "clinic-workstation-02"
    assert status["last_guard_denial"] == "guard_error:RuntimeError"


def test_runner_service_without_workstation_guard_unchanged(tmp_path: Path) -> None:
    config = EngineConfig(data_dir=tmp_path, runner_enabled=True)
    services = MagicMock()
    service = RunnerService(config, services)

    status = service.status()
    assert status["guard_active"] is False
    assert status["profile_id"] is None
    assert status["last_guard_denial"] is None
    assert service._check_workstation_guard(SimpleNamespace(dispatch_id="d1")) is True  # noqa: SLF001
    assert service.status()["state"] == "offline"
