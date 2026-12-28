"""Tests for cross-platform host hardware detection."""

from __future__ import annotations

from pathlib import Path

from openadapt_desktop.hardware_probe import (
    HostHardwareProfile,
    detect_host_hardware,
)


def test_detect_host_hardware_returns_valid_profile(tmp_path: Path) -> None:
    profile = detect_host_hardware(model_storage_path=tmp_path)
    assert profile.os_name
    assert profile.arch
    assert profile.disk_free_gb is not None and profile.disk_free_gb >= 0.0
    as_dict = profile.to_dict()
    assert "effective_accelerator_gb" in as_dict


def test_unified_memory_never_double_counts_ram_and_vram() -> None:
    hw = HostHardwareProfile(
        os_name="Darwin",
        arch="arm64",
        ram_total_gb=64.0,
        ram_available_gb=40.0,
        ram_source="psutil",
        unified_memory=True,
        gpu_name="Apple Silicon (Unified Memory)",
        gpu_vram_gb=48.0,
        gpu_source="apple_unified",
        disk_free_gb=200.0,
        disk_path="/Users/test/.ollama",
        disk_source="shutil_disk_usage",
    )
    assert hw.effective_accelerator_gb == 48.0
