# Zero-Egress Local-LAN VLM & PHI-Scrubbing Appliance

OpenAdapt’s local-LAN appliance lets a **low-power, zero-GPU workstation** (or a **zero-install browser**) offload heavy VLM visual grounding and high-accuracy PHI/PII scrubbing to an **authorized Apple Silicon MacBook Pro / Mac Studio or on-prem GPU host** on the same private LAN — with **zero bytes sent to any public cloud**.

---

## Architecture

```mermaid
flowchart LR
    subgraph Workstation["Low-Power Workstation / Browser"]
        Client["LANEncryptedGrounder (lan_thin_client.py)\n+ DifferentialFrameEncoder (dirty-rect JPEG)"]
        Browser["Zero-Install Browser (WebCrypto AES-256-GCM)"]
    end

    subgraph Appliance["Authorized Local-LAN Appliance (MacBook Pro / On-Prem GPU)"]
        Server["openadapt.lan_vlm_server (FastAPI + --tls)\nX25519 PFS Handshake + Replay-Protected SessionCipher"]
        VLM["Local VLM (Ollama / MLX-VLM / services/vlm_service)"]
        Scrub["Local Scrubber (openadapt-privacy Presidio / hybrid)"]
        Wrap["openadapt.wrap_sdk -> Ed25519 WrapReceipt"]
    end

    Client -->|"X25519 + AES-256-GCM\nEncrypted Delta Frame"| Server
    Browser -->|"WebCrypto PBKDF2 + AES-256-GCM\n/v1/lan/scrub-browser"| Server
    Server --> VLM
    Server --> Scrub
    VLM --> Wrap
    Scrub --> Wrap
    Wrap -->|"Encrypted Result + Ed25519 Receipt\n(cloud_bytes_sent: 0)"| Client
```

---

## Security & Zero-Egress Guarantees

1. **Fail-Closed Zero-Cloud Egress (`assert_local_lan_only`):** Refuses all public IPs and domains by default — permits only loopback (`127.0.0.1`/`localhost`), RFC 1918 private LAN IPs (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), and `.local` mDNS hosts. Authorized Tailscale tailnets (`100.64.0.0/10`, `*.ts.net`) require explicit `allow_tailscale=True` / `--allow-tailscale`.
2. **Forward-Secret Single-Use Pairing (`openadapt/local_peer_relay.py`):** Ephemeral X25519 Diffie-Hellman authenticated by a single-use human-readable pairing code (e.g. `42-anchor-pulse`) via `scrypt` + HMAC-SHA256. Pairing codes are consumed on first handshake (`HTTP 403` on reuse).
3. **Replay-Protected AEAD (`SessionCipher`):** Every frame and response uses AES-256-GCM with domain-separated AAD and monotonic sequence numbers.
4. **Optional Auto-TLS (`--tls`):** Generates a self-signed X.509 certificate on startup and prints its SHA-256 fingerprint for certificate pinning.
5. **Cryptographic Audit Receipts (`openadapt.wrap_sdk`):** Every grounding and scrub response includes a signed **Ed25519 `WrapReceipt`** verified against the server’s pinned public key (`cloud_bytes_sent == 0`).

---

## Quickstart

### 1. Start the Local-LAN Server (on Apple Silicon / GPU Host)

```bash
# With local Ollama (e.g., Qwen2.5-VL-7B):
python -m openadapt.lan_vlm_server \
  --host 0.0.0.0 \
  --port 8443 \
  --backend ollama \
  --vlm-url http://127.0.0.1:11434 \
  --model qwen2.5vl:7b \
  --tls

# With MLX-VLM / llama.cpp OpenAI-compatible server:
python -m openadapt.lan_vlm_server \
  --host 0.0.0.0 \
  --port 8443 \
  --backend openai-compat \
  --vlm-url http://127.0.0.1:8080 \
  --model mlx-community/Qwen2.5-VL-7B-Instruct-4bit

# Offline deterministic test backend (no GPU required):
python -m openadapt.lan_vlm_server --host 127.0.0.1 --port 8443 --backend test
```

The server prints the **one-time pairing code**, **Ed25519 public key**, and (with `--tls`) **TLS SHA-256 fingerprint**.

### 2. Run the 1-Command Thin-Client Grounding Agent

```bash
# Stage-Only by default (grounds coordinates & verifies Ed25519 receipt without clicking):
python -m openadapt.lan_agent_cli \
  --server http://127.0.0.1:8443 \
  --pair <PAIRING_CODE> \
  --url http://127.0.0.1:8000/target-page \
  --instruction "Click the Save button" \
  --stage-only
```

Pass `--execute` to click after grounding, or `--allow-tailscale` for an authorized Tailscale tailnet.

### 3. Offload Browser PHI Scrubbing (`POST /v1/lan/scrub-browser`)

Any browser on the same authorized LAN can encrypt raw text using native `window.crypto.subtle` (`PBKDF2-SHA256`, `100,000` iterations + `AES-256-GCM`, AAD `openadapt.webcrypto_scrub/v1`) with the pairing code and `POST` to `/v1/lan/scrub-browser`. The appliance runs `openadapt-privacy` (Presidio when installed, else local hybrid rules) and returns the encrypted scrubbed text + Ed25519 `WrapReceipt` with `cloud_bytes_sent: 0`.

---

## Verification

```bash
pytest -q tests/test_local_peer_relay.py tests/test_lan_vlm_offline_computer_use.py
```
