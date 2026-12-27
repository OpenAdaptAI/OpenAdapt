# Zero-Egress Local-LAN VLM Appliance, Self-Healing Replay & Clinical Day Pipeline

OpenAdapt’s local-LAN appliance stack lets a **low-power, zero-GPU workstation** offload visual grounding and Presidio PHI scrubbing to an **authorized Apple Silicon MacBook Pro / Mac Studio or on-prem GPU host** on the same private LAN — with **zero cloud calls** and **zero VLM calls on repeated runs**.

---

## Architecture

```mermaid
flowchart LR
    subgraph Workstation["Low-Power Workstation (CPU-Only)"]
        Router["GroundingRouter\n(workstation / lan_appliance / phone / cloud_baa)"]
        Exec["SelfHealingLANExecutor\nRun 1: Teach -> Runs 2..N: 0-VLM Replay -> Drift: Self-Heal"]
        Client["LANEncryptedGrounder + DifferentialFrameEncoder\n(dirty-rect JPEG patches, 97% bandwidth savings)"]
        Day["CapturedDayPipeline\n(Read-Ahead not_checked -> Risk-Ordered Write-Back)"]
    end

    subgraph Appliance["Authorized Local-LAN Appliance (MacBook Pro / Mac Studio)"]
        App["python -m openadapt.lan_appliance\n(auto LAN IP, auto-TLS + SHA-256 fp, 128-bit secret)"]
        Server["openadapt.lan_vlm_server\nX25519 PFS + Full-Frame Reconstruction + 5-Try Lockout"]
        VLM["Local VLM (Ollama qwen2.5vl:7b / MLX-VLM / services/vlm_service)"]
        Scrub["Fail-Closed Presidio (/v1/lan/scrub, HTTP 503 if missing)"]
        Wrap["openadapt.wrap_sdk -> Ed25519 WrapReceipt"]
    end

    Day --> Exec
    Exec -->|"0-VLM compiled selector (Runs 2..N)"| Workstation
    Exec -->|"Teach / Self-Heal (Run 1 or UI Drift)"| Router
    Router --> Client
    Client -->|"X25519 + AES-256-GCM\nDelta Patch"| Server
    App --> Server
    Server --> VLM
    Server --> Scrub
    VLM --> Wrap
    Wrap -->|"Full-Frame Coords + Ed25519 Receipt"| Client
```

---

## Security & Safety Guarantees

1. **Fail-Closed Zero-Cloud Egress (`assert_local_lan_only`):** Permits only loopback (`127.0.0.1`/`localhost`), RFC 1918 private LAN IPs, and `.local` mDNS hosts by default. Authorized Tailscale tailnets (`100.64.0.0/10`, `*.ts.net`) require explicit `allow_tailscale=True` / `--allow-tailscale`.
2. **128-Bit Single-Use Pairing + Brute-Force Lockout (`openadapt/local_peer_relay.py`):** 128-bit base32 pairing secret (`generate_pairing_code()`), forward-secret X25519 handshake where `server_mac_b64` authenticates **both** `server_pub_b64` and `server_ed25519_pub_b64`, single-use consumption (`HTTP 403` on reuse), and 5-attempt lockout (`HTTP 429`).
3. **Full-Frame Server Reconstruction (`openadapt/lan_vlm_server.py`):** Client transmits tiny differential dirty-rect JPEG patches (`DifferentialFrameEncoder`), and the server composites each patch onto `session.last_full_frame` so the VLM **always sees the complete screen** (never a 16×16 corner).
4. **Fail-Closed Grounding & Presidio Scrubbing:** Unparseable VLM outputs or confidence below `min_confidence` (`0.70` default) fail closed with `WrapBlockedError` (never fabricates a click). `/v1/lan/scrub` requires an active X25519 session and returns `HTTP 503` if `openadapt-privacy` (Presidio) is unavailable.
5. **Clinician Safety (`openadapt/captured_day.py`, `openadapt/captured_day_pipeline.py`):** Unread EHR domains are explicitly marked `CaptureStatus.NOT_CHECKED` (`clinician_confirmed_reviewed=False`), writes execute in strict risk order (`TIER_1_UNSIGNED_AP` → `TIER_2_DIAGNOSES` → `TIER_3_CHARGES`) leaving Sign/Close to the clinician, 4-field patient-identity pinning blocks chart drift, and unclear saves mark `needs_reconciliation` without auto-retry.

---

## Quickstart

### 1. Start the 1-Command Mac LAN Appliance

```bash
python -m openadapt.lan_appliance --model qwen2.5vl:7b
```

Auto-detects your RFC 1918 LAN IP, checks/pulls `qwen2.5vl:7b` in local Ollama, generates a self-signed TLS cert with SHA-256 fingerprint, and prints a single copyable JSON pairing bundle (`server_url`, `pairing_secret`, `ed25519_public_key_b64`, `tls_sha256_fingerprint`).

### 2. Teach-Once → 0-VLM Replay → Self-Heal (`openadapt/lan_teach_compile.py`)

```python
from pathlib import Path
from openadapt.lan_teach_compile import CompiledWorkflowStore, SelfHealingLANExecutor

executor = SelfHealingLANExecutor(
    grounder=grounder,
    store=CompiledWorkflowStore(Path("compiled_workflows.json")),
    ledger_path=Path("exec_ledger.sqlite3"),
)
# Run 1: grounds via LAN VLM, learns DOM selector, compiles workflow.json
# Runs 2..N: 0 VLM calls via compiled selector
# UI Drift: automatically wakes LAN VLM, learns new selector, re-compiles
report = executor.click_step(
    page=page,
    workflow_name="emr_coding",
    step_name="save_coding",
    instruction="Click Save Coding button",
    post_check=lambda p: p.locator("#status").inner_text() == "SAVED",
)
```

### 3. Live Empirical Benchmark (Apple M2 Max 96 GB + `qwen2.5vl:7b`, 0 Cloud Calls)

Reproduce with `python examples/benchmark_local_vlm_emr.py`:

| Step | Grounded `(x, y)` (Real BBox `x: 62..324, y: 323..382`) | Bandwidth Saved | Latency | Verified Result |
| :--- | :---: | :---: | :---: | :--- |
| **1. Full-Frame Ground** | `[189, 355]` (dead center, `conf=0.9999`) | `0.0%` | `1,318.6 ms` | Clicked → EMR `SAVED`; Ed25519 verified |
| **2. Delta-Frame Ground** | `[189, 355]` (dead center, `conf=0.9999`) | **`97.2%`** | `2,067.9 ms` | Full-frame reconstructed; Ed25519 verified |
| **3. Non-Existent Target** | Refused (`None`, `conf=0.0`) | — | `3,412.2 ms` | Fail-closed (`WrapBlockedError`), 0 clicks |

---

## Verification

```bash
pytest -q tests/test_local_peer_relay.py \
          tests/test_lan_vlm_offline_computer_use.py \
          tests/test_captured_day_end_to_end.py \
          tests/test_lan_teach_compile.py
```
