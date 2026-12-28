"""Cross-platform host compute detection for local LLM sizing.

Detects system RAM, destination disk free space, Apple Silicon unified memory,
and discrete GPU VRAM across Windows, macOS, and Linux without relying on
brittle shell wrappers. Every field reports its value, detection source, and
whether it is unknown so callers can fail conservatively to CPU-tier models.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HostHardwareProfile:
    """Snapshot of local compute and storage resources for model sizing."""

    os_name: str
    arch: str
    ram_total_gb: float | None
    ram_available_gb: float | None
    ram_source: str
    unified_memory: bool
    gpu_name: str | None
    gpu_vram_gb: float | None
    gpu_source: str
    disk_free_gb: float | None
    disk_path: str
    disk_source: str

    @property
    def effective_accelerator_gb(self) -> float | None:
        """Usable accelerator memory in GB without double-counting unified RAM."""
        if self.unified_memory and self.ram_total_gb is not None:
            # macOS Metal recommended working set is ~75% of unified memory.
            return round(self.ram_total_gb * 0.75, 1)
        return self.gpu_vram_gb

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["effective_accelerator_gb"] = self.effective_accelerator_gb
        return data


def _bytes_to_gb(num_bytes: int | float) -> float:
    return round(float(num_bytes) / (1024**3), 1)


def _detect_ram() -> tuple[float | None, float | None, str]:
    try:
        import psutil  # type: ignore[import-untyped]

        vm = psutil.virtual_memory()
        return _bytes_to_gb(vm.total), _bytes_to_gb(vm.available), "psutil"
    except ImportError:
        pass
    if sys.platform == "darwin":
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            phys_pages = os.sysconf("SC_PHYS_PAGES")
            if page_size > 0 and phys_pages > 0:
                return _bytes_to_gb(page_size * phys_pages), None, "sysconf"
        except (OSError, ValueError, AttributeError):
            return None, None, "unknown"
    if sys.platform.startswith("linux"):
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
            total_kb = avail_kb = None
            for line in meminfo.splitlines():
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
            if total_kb is not None:
                return (
                    round(total_kb / (1024**2), 1),
                    round(avail_kb / (1024**2), 1) if avail_kb is not None else None,
                    "proc_meminfo",
                )
        except (OSError, ValueError):
            return None, None, "unknown"
    if sys.platform == "win32":
        try:

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return (
                    _bytes_to_gb(stat.ullTotalPhys),
                    _bytes_to_gb(stat.ullAvailPhys),
                    "win32_global_memory_status",
                )
        except (OSError, AttributeError):
            return None, None, "unknown"
    return None, None, "unknown"


def _detect_disk(path: Path) -> tuple[float | None, str, str]:
    target = path if path.exists() else path.parent
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        usage = shutil.disk_usage(target)
        return _bytes_to_gb(usage.free), str(target), "shutil_disk_usage"
    except OSError:
        return None, str(target), "unknown"


def _detect_nvml_gpu() -> tuple[str | None, float | None, str] | None:
    """Query NVIDIA VRAM directly via libnvidia-ml / nvml.dll without shelling out."""
    candidates = (
        ["nvml.dll"] if sys.platform == "win32" else ["libnvidia-ml.so.1", "libnvidia-ml.so"]
    )
    lib = None
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    if lib is None:
        return None
    try:
        if lib.nvmlInit_v2() != 0:
            return None
        try:
            count = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
                return None

            class _NvmlMemory(ctypes.Structure):
                _fields_ = [
                    ("total", ctypes.c_ulonglong),
                    ("free", ctypes.c_ulonglong),
                    ("used", ctypes.c_ulonglong),
                ]

            best_vram = 0
            best_name = "NVIDIA GPU"
            for idx in range(count.value):
                handle = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(handle)) != 0:
                    continue
                mem = _NvmlMemory()
                if lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) == 0:
                    if mem.total > best_vram:
                        best_vram = mem.total
                        name_buf = ctypes.create_string_buffer(96)
                        if lib.nvmlDeviceGetName(handle, name_buf, len(name_buf)) == 0:
                            best_name = name_buf.value.decode("utf-8", errors="replace").strip()
            if best_vram > 0:
                return best_name, _bytes_to_gb(best_vram), "nvml"
        finally:
            lib.nvmlShutdown()
    except (OSError, AttributeError):
        return None
    return None


def _detect_linux_amdgpu_sysfs() -> tuple[str | None, float | None, str] | None:
    drm = Path("/sys/class/drm")
    if not drm.is_dir():
        return None
    best = 0
    for card in drm.glob("card*/device/mem_info_vram_total"):
        try:
            val = int(card.read_text(encoding="utf-8").strip())
            if val > best:
                best = val
        except (OSError, ValueError):
            continue
    if best > 0:
        return "AMD GPU", _bytes_to_gb(best), "amdgpu_sysfs"
    return None


def _detect_gpu(
    os_name: str, arch: str, ram_total_gb: float | None
) -> tuple[bool, str | None, float | None, str]:
    if os_name == "Darwin" and arch in ("arm64", "aarch64"):
        # Apple Silicon uses unified memory; never double-count RAM + VRAM.
        working_set = round(ram_total_gb * 0.75, 1) if ram_total_gb is not None else None
        return True, "Apple Silicon (Unified Memory)", working_set, "apple_unified"

    nvml = _detect_nvml_gpu()
    if nvml is not None:
        return False, nvml[0], nvml[1], nvml[2]

    if os_name == "Linux":
        amd = _detect_linux_amdgpu_sysfs()
        if amd is not None:
            return False, amd[0], amd[1], amd[2]

    return False, None, None, "unknown"


def detect_host_hardware(model_storage_path: Path | None = None) -> HostHardwareProfile:
    """Detect local RAM, GPU VRAM / unified memory, and disk free space."""
    os_name = platform.system()
    arch = platform.machine().lower()
    ram_total, ram_avail, ram_source = _detect_ram()
    unified, gpu_name, gpu_vram, gpu_source = _detect_gpu(os_name, arch, ram_total)
    storage_dir = model_storage_path or Path(
        os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama"
    )
    disk_free, disk_path, disk_source = _detect_disk(storage_dir)
    return HostHardwareProfile(
        os_name=os_name,
        arch=arch,
        ram_total_gb=ram_total,
        ram_available_gb=ram_avail,
        ram_source=ram_source,
        unified_memory=unified,
        gpu_name=gpu_name,
        gpu_vram_gb=gpu_vram,
        gpu_source=gpu_source,
        disk_free_gb=disk_free,
        disk_path=disk_path,
        disk_source=disk_source,
    )
