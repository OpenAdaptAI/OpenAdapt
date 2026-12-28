"""Build-time zero-capture / zero-keyhook checks for workstation-runner builds."""

from __future__ import annotations

import subprocess
import sys

import pytest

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
