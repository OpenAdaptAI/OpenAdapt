"""1-Command Turnkey Mac / On-Prem Local-LAN VLM Appliance Launcher.

Turns an Apple Silicon Mac (MacBook Pro / Mac Studio) or on-prem GPU workstation
into a zero-cloud-egress OpenAdapt LAN VLM & Presidio-scrubbing appliance:

1. Verifies local Ollama (or OpenAI-compatible MLX-VLM / llama.cpp) is reachable
   on loopback (``127.0.0.1``).
2. Auto-detects the host's private RFC 1918 LAN IP (never binds to a public IP
   by accident unless explicitly specified).
3. Auto-generates a self-signed TLS certificate (enabled by default) and prints
   its SHA-256 fingerprint, the 128-bit single-use pairing secret, and the
   Ed25519 receipt-verification public key.
4. Prints a single copyable JSON pairing blob for the thin workstation client.

Usage::

    python -m openadapt.lan_appliance --model qwen2.5vl:7b
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from openadapt.lan_vlm_server import (
    DeterministicTestVLMBackend,
    LocalVLMBackend,
    OllamaLocalVLMBackend,
    OpenAICompatLocalVLMBackend,
    create_lan_vlm_app,
    generate_self_signed_lan_tls,
)

__all__ = [
    "check_ollama_model",
    "detect_private_lan_ip",
    "ensure_ollama_model",
    "main",
]


def detect_private_lan_ip() -> str:
    """Return this machine's primary RFC 1918 LAN IP, falling back to ``127.0.0.1``."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            # Does not transmit packets; asks OS routing table for preferred interface IP
            s.connect(("10.255.255.255", 1))
            ip_str = s.getsockname()[0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private and not ip.is_loopback:
            return ip_str
    except Exception:
        pass
    return "127.0.0.1"


def check_ollama_model(base_url: str, model: str) -> tuple[bool, list[str]]:
    """Return ``(is_installed, installed_model_names)`` from local Ollama."""
    resp = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=5.0)
    resp.raise_for_status()
    names = [str(m.get("name", "")) for m in resp.json().get("models", [])]
    present = any(n == model or n.startswith(f"{model}:") for n in names)
    return present, names


def ensure_ollama_model(base_url: str, model: str, *, auto_pull: bool = True) -> None:
    """Verify ``model`` is available in local Ollama, optionally pulling it automatically."""
    present, names = check_ollama_model(base_url, model)
    if present:
        return
    if not auto_pull:
        raise RuntimeError(
            f"Ollama model {model!r} not found (installed: {names}). "
            f"Run `ollama pull {model}` or pass --auto-pull."
        )
    print(f"[openadapt.lan_appliance] Pulling local VLM {model!r} via Ollama...", file=sys.stderr)
    subprocess.run(["ollama", "pull", model], check=True)


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="OpenAdapt 1-Command Zero-Egress Local-LAN VLM Appliance")
    parser.add_argument("--host", default=None, help="Bind host (default: auto-detected RFC 1918 LAN IP)")
    parser.add_argument("--port", type=int, default=8443, help="Bind port (default: 8443)")
    parser.add_argument("--backend", choices=["ollama", "openai-compat", "test"], default="ollama")
    parser.add_argument("--vlm-url", default="http://127.0.0.1:11434", help="Local VLM endpoint (loopback/LAN only)")
    parser.add_argument("--model", default="qwen2.5vl:7b", help="Local VLM model name (default: qwen2.5vl:7b)")
    parser.add_argument("--no-auto-pull", action="store_true", help="Fail instead of running `ollama pull` if missing")
    parser.add_argument("--no-tls", action="store_true", help="Disable auto-generated self-signed TLS (HTTP only)")
    parser.add_argument("--pairing-code", default=None, help="Optional explicit 128-bit pairing secret")
    args = parser.parse_args(argv)

    bind_host = args.host or detect_private_lan_ip()
    backend: LocalVLMBackend
    if args.backend == "ollama":
        ensure_ollama_model(args.vlm_url, args.model, auto_pull=not args.no_auto_pull)
        backend = OllamaLocalVLMBackend(base_url=args.vlm_url, model=args.model)
    elif args.backend == "openai-compat":
        backend = OpenAICompatLocalVLMBackend(base_url=args.vlm_url, model=args.model)
    else:
        backend = DeterministicTestVLMBackend()

    app, code, priv_key = create_lan_vlm_app(backend=backend, pairing_code=args.pairing_code)
    pub_b64 = base64.b64encode(priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")

    ssl_kwargs: dict[str, Any] = {}
    scheme = "http"
    tls_fp = ""
    if not args.no_tls:
        tls_dir = Path(tempfile.mkdtemp(prefix="openadapt_appliance_tls_"))
        cert_path, key_path, tls_fp = generate_self_signed_lan_tls(bind_host, tls_dir)
        ssl_kwargs = {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}
        scheme = "https"

    pairing_bundle = {
        "server_url": f"{scheme}://{bind_host}:{args.port}",
        "pairing_secret": code,
        "ed25519_public_key_b64": pub_b64,
        "tls_sha256_fingerprint": tls_fp,
        "vlm_backend": args.backend,
        "vlm_model": args.model,
        "egress_policy": "local_lan_only_enforced",
    }
    print("=" * 72)
    print("OpenAdapt Zero-Egress Local-LAN VLM Appliance READY")
    print("=" * 72)
    print(json.dumps(pairing_bundle, indent=2))
    print("=" * 72)
    uvicorn.run(app, host=bind_host, port=args.port, **ssl_kwargs)


if __name__ == "__main__":
    main()
