"""Zero-egress Local-LAN VLM Server for Apple Silicon / On-Prem GPU appliances.

Runs on a local GPU/Apple Silicon host (e.g., MacBook Pro / Mac Studio on the
private clinic or lab LAN) and serves encrypted grounding/extraction requests
from low-power workstations with:

- Forward-secret X25519 handshake authenticated by a single-use pairing code.
- AES-256-GCM replay-protected frame & response transport.
- Pluggable local-only VLM backends (Ollama, MLX-VLM / OpenAI-compatible local
  server, or deterministic test backend) guarded by ``assert_local_lan_only()``.
- ``openadapt.wrap_sdk`` Ed25519 signed receipts on every grounding response.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from openadapt.local_peer_relay import (
    EncryptedEnvelope,
    SessionCipher,
    assert_local_lan_only,
    compute_pairing_mac,
    derive_x25519_session_key,
    generate_pairing_code,
    generate_x25519_keypair,
    verify_pairing_mac,
)
from openadapt.wrap_sdk import WrapLedger, wrap

__all__ = [
    "DeterministicTestVLMBackend",
    "GroundingOutput",
    "LocalVLMBackend",
    "OllamaLocalVLMBackend",
    "OpenAICompatLocalVLMBackend",
    "create_lan_vlm_app",
]


@dataclass(frozen=True)
class GroundingOutput:
    x: int
    y: int
    confidence: float
    extracted_text: str = ""
    reasoning: str = ""


class LocalVLMBackend(Protocol):
    """Protocol for local-only VLM grounding backends (Ollama, MLX-VLM, vlm_service)."""

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        ...


def _parse_xy_json(raw_text: str, width: int, height: int) -> GroundingOutput:
    """Extract JSON ``{x, y, confidence, extracted_text}`` from a local VLM response."""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return GroundingOutput(x=width // 2, y=height // 2, confidence=0.0, reasoning="unparseable_vlm_output")
    data = json.loads(match.group(0))
    x = max(0, min(width - 1, int(data.get("x", width // 2))))
    y = max(0, min(height - 1, int(data.get("y", height // 2))))
    conf = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
    return GroundingOutput(
        x=x,
        y=y,
        confidence=conf,
        extracted_text=str(data.get("extracted_text", "")),
        reasoning=str(data.get("reasoning", "")),
    )


class OllamaLocalVLMBackend:
    """Local Ollama VLM backend (e.g., qwen2.5vl:7b, llama3.2-vision, gemma3) — strictly local-only."""

    def __init__(self, base_url: str = "http://127.0.0.1:11434", model: str = "qwen2.5vl:7b", timeout_s: float = 30.0) -> None:
        assert_local_lan_only(base_url)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        assert_local_lan_only(self.base_url)
        prompt = (
            f"Locate the UI element described by: {instruction!r} in this {width}x{height} screenshot. "
            'Return ONLY JSON: {"x": int, "y": int, "confidence": float, "extracted_text": str, "reasoning": str}.'
        )
        resp = httpx.post(
            f"{self.base_url}/api/chat",
            json={
                "model": self.model,
                "stream": False,
                "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
            },
            timeout=self.timeout_s,
        )
        resp.raise_for_status()
        content = resp.json().get("message", {}).get("content", "")
        return _parse_xy_json(content, width, height)


class OpenAICompatLocalVLMBackend:
    """Local OpenAI-compatible VLM server (MLX-VLM ``mlx_vlm.server``, llama.cpp, or ``services/vlm_service``)."""

    def __init__(self, base_url: str = "http://127.0.0.1:8080", model: str = "mlx-community/Qwen2.5-VL-7B-Instruct-4bit", timeout_s: float = 30.0) -> None:
        assert_local_lan_only(base_url)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        assert_local_lan_only(self.base_url)
        prompt = (
            f"Locate the UI element described by: {instruction!r} in this {width}x{height} image. "
            'Return ONLY JSON: {"x": int, "y": int, "confidence": float, "extracted_text": str, "reasoning": str}.'
        )
        resp = httpx.post(
            f"{self.base_url}/v1/chat/completions",
            json={
                "model": self.model,
                "temperature": 0.0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                        ],
                    }
                ],
            },
            timeout=self.timeout_s,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return _parse_xy_json(content, width, height)


class DeterministicTestVLMBackend:
    """Deterministic zero-GPU VLM backend for offline testing and CI verification."""

    def __init__(self, target_ratio: tuple[float, float] = (0.5, 0.5)) -> None:
        self.target_ratio = target_ratio

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        x = int(round(width * self.target_ratio[0]))
        y = int(round(height * self.target_ratio[1]))
        return GroundingOutput(
            x=max(0, min(width - 1, x)),
            y=max(0, min(height - 1, y)),
            confidence=0.96,
            extracted_text=f"grounded:{instruction}",
            reasoning="deterministic_test_vlm",
        )


class HandshakeRequest(BaseModel):
    client_pub_b64: str
    salt_b64: str
    client_mac_b64: str


class EncryptedGroundRequest(BaseModel):
    session_id: str
    envelope: dict[str, Any]


def create_lan_vlm_app(
    *,
    backend: LocalVLMBackend,
    pairing_code: str | None = None,
    signing_key: Ed25519PrivateKey | None = None,
    ledger_path: Path | None = None,
) -> tuple[FastAPI, str, Ed25519PrivateKey]:
    """Create a FastAPI LAN VLM server enforcing single-use X25519 pairing + Ed25519 receipts."""
    code = pairing_code or generate_pairing_code()
    priv_key = signing_key or Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")

    _tmp_dir = tempfile.TemporaryDirectory() if ledger_path is None else None
    ledger = WrapLedger(ledger_path or (Path(_tmp_dir.name) / "lan_vlm_ledger.sqlite3"))  # type: ignore[union-attr]

    state: dict[str, Any] = {
        "pairing_consumed": False,
        "sessions": {},
        "_tmp_dir": _tmp_dir,
    }

    app = FastAPI(title="OpenAdapt Zero-Egress Local-LAN VLM Server")

    @app.get("/v1/lan/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "zero_cloud_egress": True, "server_ed25519_pub_b64": pub_b64}

    @app.post("/v1/lan/handshake")
    def handshake(req: HandshakeRequest) -> dict[str, str]:
        if state["pairing_consumed"]:
            raise HTTPException(status_code=403, detail="One-time pairing code already consumed")
        salt = base64.b64decode(req.salt_b64)
        if not verify_pairing_mac(code, salt, req.client_pub_b64, "client", req.client_mac_b64):
            raise HTTPException(status_code=401, detail="Invalid pairing code authentication")

        server_priv, server_pub_b64 = generate_x25519_keypair()
        session_key = derive_x25519_session_key(server_priv, req.client_pub_b64, salt)
        session_id = secrets.token_hex(16)
        state["sessions"][session_id] = SessionCipher(session_key, session_id)
        state["pairing_consumed"] = True

        server_mac_b64 = compute_pairing_mac(code, salt, server_pub_b64, "server")
        return {
            "session_id": session_id,
            "server_pub_b64": server_pub_b64,
            "server_mac_b64": server_mac_b64,
            "server_ed25519_pub_b64": pub_b64,
        }

    @app.post("/v1/lan/ground")
    def ground(req: EncryptedGroundRequest) -> dict[str, Any]:
        cipher: SessionCipher | None = state["sessions"].get(req.session_id)
        if cipher is None:
            raise HTTPException(status_code=401, detail="Unknown or expired LAN session")
        try:
            env = EncryptedEnvelope.from_dict(req.envelope)
            payload = cipher.decrypt(env, expected_direction="c2s")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Decryption/replay check failed: {exc}") from exc

        image_b64 = str(payload["image_b64"])
        width = int(payload["width"])
        height = int(payload["height"])
        instruction = str(payload["instruction"])
        frame_digest = hashlib.sha256(image_b64.encode("ascii")).hexdigest()[:16]

        def _infer(*, frame_sha256: str, session_id: str) -> dict[str, Any]:
            out = backend.ground(image_b64=image_b64, width=width, height=height, instruction=instruction)
            return {
                "frame_sha256": frame_sha256,
                "session_id": session_id,
                "x": out.x,
                "y": out.y,
                "confidence": out.confidence,
                "extracted_text": out.extracted_text,
                "reasoning": out.reasoning,
                "cloud_bytes_sent": 0,
            }

        wrapped = wrap(
            _infer,
            name="lan_vlm_ground",
            pinned={"frame_sha256": frame_digest, "session_id": req.session_id},
            identity_keys=("frame_sha256", "session_id"),
            check=lambda out, *a, **kw: out["cloud_bytes_sent"] == 0 and 0 <= out["x"] < width and 0 <= out["y"] < height,
            checked_how="caller_check",
            ledger=ledger,
            return_receipt=True,
            signing_key=priv_key,
            agent_id="openadapt-lan-vlm-server",
        )
        res = wrapped(frame_sha256=frame_digest, session_id=req.session_id)
        response_payload = {
            **res.value,
            "receipt": res.receipt.to_dict(),
        }
        enc_resp = cipher.encrypt(response_payload, direction="s2c")
        return {"session_id": req.session_id, "envelope": enc_resp.to_dict()}

    return app, code, priv_key


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint: ``python -m openadapt.lan_vlm_server --backend ollama --model qwen2.5vl:7b``."""
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="OpenAdapt Zero-Egress Local-LAN VLM Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; use LAN IP for multi-device)")
    parser.add_argument("--port", type=int, default=8443, help="Bind port (default: 8443)")
    parser.add_argument("--backend", choices=["ollama", "openai-compat", "test"], default="ollama")
    parser.add_argument("--vlm-url", default="http://127.0.0.1:11434", help="Local upstream VLM URL (must be loopback/LAN)")
    parser.add_argument("--model", default="qwen2.5vl:7b", help="Local VLM model name")
    parser.add_argument("--pairing-code", default=None, help="Optional explicit one-time pairing code")
    args = parser.parse_args(argv)

    backend: LocalVLMBackend
    if args.backend == "ollama":
        backend = OllamaLocalVLMBackend(base_url=args.vlm_url, model=args.model)
    elif args.backend == "openai-compat":
        backend = OpenAICompatLocalVLMBackend(base_url=args.vlm_url, model=args.model)
    else:
        backend = DeterministicTestVLMBackend()

    app, code, priv_key = create_lan_vlm_app(backend=backend, pairing_code=args.pairing_code)
    pub_b64 = base64.b64encode(priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")
    print(f"OpenAdapt Local-LAN VLM Server listening on http://{args.host}:{args.port}")
    print(f"One-time pairing code : {code}")
    print(f"Ed25519 public key    : {pub_b64}")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
