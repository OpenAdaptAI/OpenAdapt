"""Tests for hardware detection, model catalog ranking, and live Ollama pull/cancel."""

from __future__ import annotations

import http.server
import json
import threading
import time
from pathlib import Path
from typing import Any

from openadapt_desktop.hardware_probe import HostHardwareProfile
from openadapt_desktop.local_models import LocalModelManager, recommend_models
from openadapt_desktop.triage_service import TriageService


def _hw(
    *,
    ram_gb: float = 32.0,
    vram_gb: float | None = 24.0,
    unified: bool = False,
    disk_gb: float = 120.0,
) -> HostHardwareProfile:
    return HostHardwareProfile(
        os_name="Windows" if not unified else "Darwin",
        arch="amd64" if not unified else "arm64",
        ram_total_gb=ram_gb,
        ram_available_gb=ram_gb * 0.7,
        ram_source="test",
        unified_memory=unified,
        gpu_name="RTX 4090" if vram_gb else None,
        gpu_vram_gb=vram_gb,
        gpu_source="nvml" if vram_gb else "unknown",
        disk_free_gb=disk_gb,
        disk_path="/models",
        disk_source="test",
    )


def test_recommend_models_tiers_and_disk_preflight(tmp_path: Path) -> None:
    svc = TriageService(tmp_path)
    mgr = LocalModelManager(tmp_path, svc)
    catalog = mgr.load_catalog()

    # 24 GB VRAM GPU -> recommends muse-glimmer-1.5:30b
    recs_24 = recommend_models(_hw(ram_gb=32.0, vram_gb=24.0), catalog)
    assert recs_24[0]["ollama_tag"] == "muse-glimmer-1.5:30b"
    assert recs_24[0]["recommended"] is True

    # 16 GB VRAM GPU -> recommends gemma4:12b
    recs_16 = recommend_models(_hw(ram_gb=32.0, vram_gb=16.0), catalog)
    assert recs_16[0]["ollama_tag"] == "gemma4:12b"
    assert recs_16[0]["recommended"] is True

    # Low disk (10 GB free) -> muse-glimmer-1.5 marked insufficient_disk, recommends gemma4/qwen3.5
    recs_low_disk = recommend_models(_hw(ram_gb=64.0, vram_gb=24.0, disk_gb=10.0), catalog)
    glimmer = next(r for r in recs_low_disk if r["ollama_tag"] == "muse-glimmer-1.5:30b")
    assert glimmer["fit"] == "insufficient_disk"
    assert recs_low_disk[0]["ollama_tag"] in ("gemma4:12b", "qwen3.5:9b")


def test_catalog_import_rejects_rollback_and_accepts_newer(tmp_path: Path) -> None:
    svc = TriageService(tmp_path)
    mgr = LocalModelManager(tmp_path, svc)
    current = mgr.load_catalog()

    older = {**current, "catalog_version": current["catalog_version"] - 1}
    assert mgr.import_catalog(older)["ok"] is False

    newer = {**current, "catalog_version": current["catalog_version"] + 1}
    res = mgr.import_catalog(newer)
    assert res["ok"] is True
    assert mgr.load_catalog()["catalog_version"] == current["catalog_version"] + 1


def test_live_ollama_pull_consent_progress_and_auto_configure(tmp_path: Path) -> None:
    pulled_models: list[str] = []

    class _MockOllamaPullHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": m} for m in pulled_models]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            req_body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/api/pull":
                name = str(req_body["name"])
                chunks = [
                    {"status": "pulling manifest"},
                    {"status": "downloading", "completed": 500, "total": 1000},
                    {"status": "downloading", "completed": 1000, "total": 1000},
                    {"status": "success"},
                ]
                pulled_models.append(name)
                body = ("\n".join(json.dumps(c) for c in chunks) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockOllamaPullHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        svc = TriageService(tmp_path)
        svc.set_config(base_url=f"http://127.0.0.1:{port}/v1", model="gemma4:12b")
        mgr = LocalModelManager(
            tmp_path,
            svc,
            hardware_probe_fn=lambda _p: _hw(ram_gb=32.0, vram_gb=24.0, disk_gb=120.0),
        )

        # Refuses without explicit consent.
        no_consent = mgr.start_download("muse-glimmer-1.5-30b", acknowledged_download=False)
        assert no_consent["ok"] is False

        # Refuses registry pull while strict_local is on unless explicitly acknowledged.
        blocked_strict = mgr.start_download(
            "muse-glimmer-1.5-30b",
            acknowledged_download=True,
            allow_registry_in_strict_local=False,
        )
        assert blocked_strict["ok"] is False

        # Succeeds with explicit consent, streams pull, verifies /v1/models, and updates config.
        started = mgr.start_download(
            "muse-glimmer-1.5-30b",
            acknowledged_download=True,
            allow_registry_in_strict_local=True,
        )
        assert started["ok"] is True

        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = mgr.get_download_status()
            if not st["active"]:
                break
            time.sleep(0.05)

        final = mgr.get_download_status()
        assert final["status"] == "ready"
        assert final["configured"] is True
        assert final["percent"] == 100.0
        assert svc.get_config()["model"] == "muse-glimmer-1.5:30b"
    finally:
        server.shutdown()
        server.server_close()
