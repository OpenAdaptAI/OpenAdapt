"""Hardware-aware local model recommendation, consented download, and configuration.

Architecture (MIT client):
- Bundled versioned JSON catalog (``local_model_catalog.json``) kept separate from
  code, with rollback-protected offline catalog import for air-gapped or updated
  workstations.
- Deterministic local ranker using :mod:`openadapt_desktop.hardware_probe` that
  never double-counts Apple Silicon unified memory, fails conservatively when GPU
  VRAM is unknown, and checks disk free space with 20% headroom.
- Cancellable Ollama ``/api/pull`` adapter that requires explicit user consent
  (showing model tag, download size, license, and registry source), verifies the
  installed model via ``/v1/models``, and only then atomically saves
  ``triage_config.json``. Zero silent outbound traffic.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from openadapt_desktop.hardware_probe import HostHardwareProfile, detect_host_hardware
from openadapt_desktop.private_fs import ensure_private_dir, make_private_file
from openadapt_desktop.triage_service import TriageService, is_loopback_url

CATALOG_SCHEMA = "openadapt.local-model-catalog/v1"
BUNDLED_CATALOG_PATH = Path(__file__).with_name("local_model_catalog.json")
DISK_HEADROOM_FACTOR = 1.2


@dataclass
class ModelDownloadJob:
    job_id: str
    model_id: str
    ollama_tag: str
    status: str = "queued"
    active: bool = False
    completed_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    configured: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "model_id": self.model_id,
            "ollama_tag": self.ollama_tag,
            "status": self.status,
            "active": self.active,
            "completed_bytes": self.completed_bytes,
            "total_bytes": self.total_bytes,
            "percent": round(self.percent, 1),
            "configured": self.configured,
            "error": self.error,
        }


def _ollama_origin(base_url: str) -> str:
    parsed = urlparse(base_url.strip())
    scheme = parsed.scheme or "http"
    netloc = parsed.netloc or "127.0.0.1:11434"
    return f"{scheme}://{netloc}"


def _validate_catalog(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Model catalog must be a JSON object.")
    if data.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"Unsupported catalog schema: {data.get('schema')!r}")
    version = data.get("catalog_version")
    if not isinstance(version, int) or version <= 0:
        raise ValueError("Catalog must have a positive integer catalog_version.")
    models = data.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("Catalog must contain a non-empty models list.")
    for entry in models:
        if not isinstance(entry, dict) or not entry.get("id") or not entry.get("name"):
            raise ValueError("Each model entry must include id and name.")
        tags = entry.get("runtime_tags")
        if not isinstance(tags, dict):
            raise ValueError(f"Model {entry.get('id')!r} must include runtime_tags.")
    return data


def _evaluate_fit(
    model: Mapping[str, Any],
    hw: HostHardwareProfile,
) -> tuple[str, str, int]:
    """Return ``(fit_tier, reason, sort_priority)`` conservatively."""
    download_gb = float(model.get("download_gb") or 0.0)
    required_disk_gb = round(download_gb * DISK_HEADROOM_FACTOR, 1)
    if hw.disk_free_gb is not None and hw.disk_free_gb < required_disk_gb:
        return (
            "insufficient_disk",
            f"Needs ~{required_disk_gb} GB free disk ({hw.disk_free_gb} GB available).",
            4,
        )

    min_vram = float(model.get("min_vram_gb") or 0.0)
    min_unified = float(model.get("min_unified_ram_gb") or min_vram)
    min_cpu = float(model.get("min_cpu_ram_gb") or min_unified)

    if hw.unified_memory:
        ram = hw.ram_total_gb
        if ram is not None and ram >= min_unified:
            return (
                "fits",
                f"Fits {ram} GB unified memory (needs {min_unified} GB).",
                1,
            )
        return (
            "insufficient_memory",
            f"Needs {min_unified} GB unified memory ({ram or 'unknown'} GB detected).",
            3,
        )

    if hw.gpu_vram_gb is not None:
        if hw.gpu_vram_gb >= min_vram:
            return (
                "fits",
                f"Fits {hw.gpu_vram_gb} GB GPU VRAM ({hw.gpu_name or 'GPU'}).",
                1,
            )
        if hw.ram_total_gb is not None and hw.ram_total_gb >= min_cpu:
            return (
                "tight",
                (
                    f"Exceeds {hw.gpu_vram_gb} GB VRAM; will offload to "
                    f"{hw.ram_total_gb} GB system RAM (slower)."
                ),
                2,
            )
        return (
            "insufficient_memory",
            f"Needs {min_vram} GB VRAM or {min_cpu} GB RAM.",
            3,
        )

    # Unknown GPU VRAM: conservative CPU RAM sizing.
    if hw.ram_total_gb is not None and hw.ram_total_gb >= min_cpu:
        return (
            "tight",
            f"GPU VRAM not detected; fits {hw.ram_total_gb} GB system RAM on CPU.",
            2,
        )
    return (
        "insufficient_memory",
        f"Needs {min_cpu} GB RAM (or {min_vram} GB dedicated VRAM).",
        3,
    )


def recommend_models(
    hardware: HostHardwareProfile,
    catalog: Mapping[str, Any],
    *,
    installed_models: Sequence[str] = (),
    allowed_model_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Rank catalog models for ``hardware`` without double-counting unified memory."""
    installed_set = {m.strip().lower() for m in installed_models if m.strip()}
    allow_set = (
        {m.strip().lower() for m in allowed_model_ids if m.strip()}
        if allowed_model_ids is not None
        else None
    )

    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for raw in catalog.get("models", []):
        model_id = str(raw["id"])
        ollama_tag = str(raw.get("runtime_tags", {}).get("ollama") or "")
        if allow_set is not None:
            if model_id.lower() not in allow_set and ollama_tag.lower() not in allow_set:
                continue
        fit, fit_reason, priority = _evaluate_fit(raw, hardware)
        is_installed = bool(
            ollama_tag
            and (
                ollama_tag.lower() in installed_set
                or f"{ollama_tag.lower()}:latest" in installed_set
            )
        )
        quality_rank = int(raw.get("quality_rank") or 0)
        entry = {
            "id": model_id,
            "name": str(raw["name"]),
            "family": str(raw.get("family") or ""),
            "license": str(raw.get("license") or "Unknown"),
            "ollama_tag": ollama_tag,
            "download_gb": float(raw.get("download_gb") or 0.0),
            "min_vram_gb": float(raw.get("min_vram_gb") or 0.0),
            "min_unified_ram_gb": float(raw.get("min_unified_ram_gb") or 0.0),
            "min_cpu_ram_gb": float(raw.get("min_cpu_ram_gb") or 0.0),
            "context_tokens": int(raw.get("context_tokens") or 0),
            "capabilities": list(raw.get("capabilities") or []),
            "summary": str(raw.get("summary") or ""),
            "fit": fit,
            "fit_reason": fit_reason,
            "installed": is_installed,
            "recommended": False,
        }
        ranked.append((priority, -quality_rank, entry))

    ranked.sort(key=lambda item: (item[0], item[1]))
    results = [item[2] for item in ranked]
    for item in results:
        if item["fit"] in ("fits", "tight"):
            item["recommended"] = True
            break
    return results


class LocalModelManager:
    """Manages hardware detection, catalog overrides, and Ollama model downloads."""

    def __init__(
        self,
        data_dir: Path,
        triage_service: TriageService,
        *,
        hardware_probe_fn: Callable[[Path | None], HostHardwareProfile] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._triage = triage_service
        self._hardware_probe = hardware_probe_fn or detect_host_hardware
        self._override_catalog_path = self.data_dir / "local_model_catalog.override.json"
        self._lock = threading.RLock()
        self._job: ModelDownloadJob | None = None
        self._cancel_evt = threading.Event()
        self._active_response: Any = None
        self._thread: threading.Thread | None = None

    def load_catalog(self) -> dict[str, Any]:
        bundled = _validate_catalog(json.loads(BUNDLED_CATALOG_PATH.read_text(encoding="utf-8")))
        if self._override_catalog_path.exists():
            try:
                override = _validate_catalog(
                    json.loads(self._override_catalog_path.read_text(encoding="utf-8"))
                )
                if int(override["catalog_version"]) >= int(bundled["catalog_version"]):
                    return override
            except (OSError, ValueError):
                pass
        return bundled

    def import_catalog(self, catalog_payload: Mapping[str, Any]) -> dict[str, Any]:
        """Validate and persist a newer offline catalog JSON (rollback-protected)."""
        try:
            incoming = _validate_catalog(dict(catalog_payload))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        current = self.load_catalog()
        if int(incoming["catalog_version"]) < int(current["catalog_version"]):
            return {
                "ok": False,
                "error": (
                    f"Catalog version {incoming['catalog_version']} is older than "
                    f"current version {current['catalog_version']} (rollback refused)."
                ),
            }
        ensure_private_dir(self.data_dir)
        tmp = self._override_catalog_path.with_name(".local_model_catalog.override.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(incoming, handle, indent=2, sort_keys=True)
        make_private_file(tmp)
        os.replace(tmp, self._override_catalog_path)
        return {
            "ok": True,
            "catalog_version": incoming["catalog_version"],
            "model_count": len(incoming["models"]),
        }

    def detect_and_recommend(
        self,
        *,
        allowed_model_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        hw = self._hardware_probe(None)
        catalog = self.load_catalog()
        probe = self._triage.test_connection(timeout_s=2.0)
        installed = list(probe.get("models") or []) if probe.get("reachable") else []
        recs = recommend_models(
            hw,
            catalog,
            installed_models=installed,
            allowed_model_ids=allowed_model_ids,
        )
        return {
            "ok": True,
            "hardware": hw.to_dict(),
            "catalog_version": catalog["catalog_version"],
            "ollama_reachable": bool(probe.get("reachable")),
            "installed_models": installed,
            "recommendations": recs,
            "download_job": self.get_download_status(),
        }

    def get_download_status(self) -> dict[str, Any]:
        with self._lock:
            if self._job is None:
                return {
                    "active": False,
                    "job_id": None,
                    "model_id": None,
                    "ollama_tag": None,
                    "status": "idle",
                    "completed_bytes": 0,
                    "total_bytes": 0,
                    "percent": 0.0,
                    "configured": False,
                    "error": None,
                }
            return self._job.to_dict()

    def start_download(
        self,
        model_id: str,
        *,
        acknowledged_download: bool = False,
        allow_registry_in_strict_local: bool = False,
    ) -> dict[str, Any]:
        """Start a consented, cancellable Ollama /api/pull download and auto-configure."""
        if not acknowledged_download:
            return {
                "ok": False,
                "error": (
                    "Explicit user consent (acknowledged_download=true) is required "
                    "before downloading model weights."
                ),
            }
        cfg = self._triage.get_config()
        base_url = str(cfg["base_url"])
        if not is_loopback_url(base_url):
            return {
                "ok": False,
                "error": (
                    "One-click model download is only supported for a local loopback Ollama server."
                ),
            }
        if cfg.get("strict_local") and not allow_registry_in_strict_local:
            return {
                "ok": False,
                "error": (
                    "Strict local mode is enabled, which blocks outbound model downloads "
                    "(including Ollama registry pulls). Confirm allow_registry_in_strict_local "
                    "or import weights offline."
                ),
            }

        catalog = self.load_catalog()
        target = next(
            (
                m
                for m in catalog["models"]
                if m["id"] == model_id or m.get("runtime_tags", {}).get("ollama") == model_id
            ),
            None,
        )
        if target is None:
            return {"ok": False, "error": f"Unknown model id: {model_id!r}"}
        ollama_tag = str(target.get("runtime_tags", {}).get("ollama") or "").strip()
        if not ollama_tag:
            return {"ok": False, "error": f"Model {model_id!r} has no Ollama tag."}

        # Disk-space preflight check (1.2x headroom).
        hw = self._hardware_probe(None)
        req_disk = round(float(target.get("download_gb") or 0.0) * DISK_HEADROOM_FACTOR, 1)
        if hw.disk_free_gb is not None and hw.disk_free_gb < req_disk:
            return {
                "ok": False,
                "error": (
                    f"Not enough free disk space on {hw.disk_path}: "
                    f"needs ~{req_disk} GB, only {hw.disk_free_gb} GB free."
                ),
            }

        with self._lock:
            if self._job is not None and self._job.active:
                return {
                    "ok": False,
                    "error": f"Download already in progress for {self._job.ollama_tag}.",
                    "job": self._job.to_dict(),
                }
            self._cancel_evt.clear()
            job = ModelDownloadJob(
                job_id=f"pull-{uuid.uuid4().hex[:8]}",
                model_id=str(target["id"]),
                ollama_tag=ollama_tag,
                status="starting",
                active=True,
            )
            self._job = job
            pull_url = f"{_ollama_origin(base_url)}/api/pull"
            self._thread = threading.Thread(
                target=self._run_ollama_pull,
                args=(job, pull_url, base_url),
                name=f"openadapt-pull-{job.job_id}",
                daemon=True,
            )
            self._thread.start()
            return {"ok": True, "job": job.to_dict()}

    def cancel_download(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_evt.set()
            resp = self._active_response
            if self._job is not None and self._job.active:
                self._job.status = "cancelling"
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass
        return {"ok": True, "job": self.get_download_status()}

    def _run_ollama_pull(self, job: ModelDownloadJob, pull_url: str, base_url: str) -> None:
        payload = json.dumps({"name": job.ollama_tag, "stream": True}).encode("utf-8")
        req = urllib.request.Request(
            pull_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                with self._lock:
                    self._active_response = resp
                for raw_line in resp:
                    if self._cancel_evt.is_set():
                        with self._lock:
                            job.status = "cancelled"
                            job.active = False
                            job.error = "Download cancelled by user."
                        return
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("error"):
                        with self._lock:
                            job.status = "failed"
                            job.active = False
                            job.error = str(event["error"])
                        return
                    with self._lock:
                        job.status = str(event.get("status") or job.status)
                        if isinstance(event.get("total"), (int, float)) and event["total"] > 0:
                            job.total_bytes = int(event["total"])
                        if isinstance(event.get("completed"), (int, float)):
                            job.completed_bytes = int(event["completed"])
                        if job.total_bytes > 0:
                            job.percent = min(
                                100.0, (job.completed_bytes / job.total_bytes) * 100.0
                            )

            if self._cancel_evt.is_set():
                with self._lock:
                    job.status = "cancelled"
                    job.active = False
                return

            # Verify installed model before atomically saving config.
            with self._lock:
                job.status = "verifying"
            probe = self._triage.test_connection(timeout_s=5.0)
            models_lower = {m.lower() for m in probe.get("models") or []}
            if not probe.get("reachable") or (
                job.ollama_tag.lower() not in models_lower
                and f"{job.ollama_tag.lower()}:latest" not in models_lower
            ):
                with self._lock:
                    job.status = "failed"
                    job.active = False
                    job.error = (
                        f"Downloaded {job.ollama_tag}, but Ollama did not list it in /v1/models."
                    )
                return

            saved = self._triage.set_config(base_url=base_url, model=job.ollama_tag)
            with self._lock:
                job.percent = 100.0
                job.configured = bool(saved.get("ok"))
                job.status = "ready" if job.configured else "failed"
                job.active = False
                if not job.configured:
                    job.error = str(saved.get("error") or "Failed to save model config.")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            with self._lock:
                if self._cancel_evt.is_set():
                    job.status = "cancelled"
                    job.error = "Download cancelled by user."
                else:
                    job.status = "failed"
                    job.error = f"Ollama pull failed: {exc}"
                job.active = False
        finally:
            with self._lock:
                self._active_response = None
