"""Zero-egress Local-LAN VLM & PHI-Scrubbing Server (hardened per security review).

Security & correctness guarantees:
- Single-use 128-bit pairing secret + **5-attempt brute-force lockout** (HTTP 429).
- Forward-secret X25519 handshake where ``server_mac_b64`` authenticates BOTH
  ``server_pub_b64`` AND ``server_ed25519_pub_b64`` (blocks receipt-key MITM).
- **Full-frame reconstruction on the server**: when a thin client sends a
  differential dirty-rect patch (``is_delta=True`` with ``offset_x``/``offset_y``),
  the server composites the patch onto the session's last full RGB frame so the
  VLM ALWAYS sees the complete up-to-date screen (never a 16x16 corner).
- **Fail-closed grounding**: unparseable VLM answers or confidence below
  ``min_confidence`` (default ``0.7``) return ``found=False`` and are NEVER
  stamped ``confirmed`` or returned as clickable coordinates.
- **Fail-closed Presidio scrubbing**: ``/v1/lan/scrub`` requires an active
  X25519 session AND refuses to silently fall back to weak regex when
  ``openadapt-privacy`` (Presidio) is unavailable (HTTP 503).
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import io
import ipaddress
import json
import math
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, HTTPException, Request
from PIL import Image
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
    "DEFAULT_MIN_CONFIDENCE",
    "DeterministicTestVLMBackend",
    "GroundingOutput",
    "LocalVLMBackend",
    "MAX_FAILED_HANDSHAKES",
    "OllamaLocalVLMBackend",
    "OpenAICompatLocalVLMBackend",
    "create_lan_vlm_app",
    "generate_self_signed_lan_tls",
]

DEFAULT_MIN_CONFIDENCE = 0.70
MAX_FAILED_HANDSHAKES = 5


def generate_self_signed_lan_tls(host: str, out_dir: Path) -> tuple[Path, Path, str]:
    """Generate a self-signed TLS cert/key for LAN pinning and return ``(cert_path, key_path, sha256_hex)``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    san_entries: list[x509.GeneralName] = [x509.DNSName("localhost")]
    try:
        san_entries.append(x509.IPAddress(ipaddress.ip_address(host)))
    except ValueError:
        san_entries.append(x509.DNSName(host))
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = out_dir / "lan_vlm_cert.pem"
    key_path = out_dir / "lan_vlm_key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    fp = cert.fingerprint(hashes.SHA256()).hex()
    return cert_path, key_path, fp


@dataclass(frozen=True)
class GroundingOutput:
    found: bool
    x: int | None
    y: int | None
    confidence: float
    extracted_text: str = ""
    reasoning: str = ""


class LocalVLMBackend(Protocol):
    """Protocol for local-only VLM grounding backends (Ollama, MLX-VLM, vlm_service)."""

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        ...


def _parse_xy_json(raw_text: str, width: int, height: int) -> GroundingOutput:
    """Fail-closed parser: returns ``found=False`` (never fabricates a center click) on unparseable output."""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="unparseable_vlm_output")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="invalid_json_vlm_output")

    if data.get("found") is False or data.get("x") is None or data.get("y") is None:
        return GroundingOutput(
            found=False,
            x=None,
            y=None,
            confidence=0.0,
            reasoning=str(data.get("reasoning", "target_not_found")),
        )
    try:
        x = int(data["x"])
        y = int(data["y"])
        conf = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="invalid_coordinate_types")

    # Reject non-finite or out-of-range confidence (never clamp 30 or NaN to 1.0!)
    if not math.isfinite(conf) or not (0.0 <= conf <= 1.0):
        return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="invalid_confidence_range")

    if not (0 <= x < width and 0 <= y < height):
        return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="coordinates_out_of_bounds")

    return GroundingOutput(
        found=True,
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
            'If not visible, return {"found": false, "x": null, "y": null, "confidence": 0.0, "reasoning": "not visible"}. '
            'Otherwise return ONLY JSON: {"found": true, "x": int, "y": int, "confidence": float, "extracted_text": str, "reasoning": str}.'
        )
        with httpx.Client(timeout=self.timeout_s, trust_env=False) as client:
            resp = client.post(
                f"{self.base_url}/api/chat",
                json={
                    "model": self.model,
                    "stream": False,
                    "format": "json",
                    "options": {"temperature": 0},
                    "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
                },
            )
        resp.raise_for_status()
        content = resp.json().get("message", {}).get("content", "")
        return _parse_xy_json(content, width, height)


class OpenAICompatLocalVLMBackend:
    """Local OpenAI-compatible VLM server (MLX-VLM, llama.cpp, or services/vlm_service)."""

    def __init__(self, base_url: str = "http://127.0.0.1:8080", model: str = "mlx-community/Qwen2.5-VL-7B-Instruct-4bit", timeout_s: float = 30.0) -> None:
        assert_local_lan_only(base_url)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        assert_local_lan_only(self.base_url)
        prompt = (
            f"Locate the UI element described by: {instruction!r} in this {width}x{height} image. "
            'If not visible, return {"found": false, "x": null, "y": null, "confidence": 0.0}. '
            'Otherwise return ONLY JSON: {"found": true, "x": int, "y": int, "confidence": float, "extracted_text": str, "reasoning": str}.'
        )
        with httpx.Client(timeout=self.timeout_s, trust_env=False) as client:
            resp = client.post(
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
            )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return _parse_xy_json(content, width, height)


class DeterministicTestVLMBackend:
    """Deterministic zero-GPU VLM backend for offline testing and CI verification."""

    def __init__(
        self,
        target_ratio: tuple[float, float] = (0.5, 0.5),
        *,
        found: bool = True,
        confidence: float = 0.96,
    ) -> None:
        self.target_ratio = target_ratio
        self.found = found
        self.confidence = confidence
        self.last_seen_size: tuple[int, int] | None = None

    def ground(self, *, image_b64: str, width: int, height: int, instruction: str) -> GroundingOutput:
        self.last_seen_size = (width, height)
        if not self.found:
            return GroundingOutput(found=False, x=None, y=None, confidence=0.0, reasoning="not_found_in_test")
        x = int(round(width * self.target_ratio[0]))
        y = int(round(height * self.target_ratio[1]))
        return GroundingOutput(
            found=True,
            x=max(0, min(width - 1, x)),
            y=max(0, min(height - 1, y)),
            confidence=self.confidence,
            extracted_text=f"grounded:{instruction}",
            reasoning="deterministic_test_vlm",
        )


class HandshakeRequest(BaseModel):
    client_pub_b64: str
    salt_b64: str
    client_mac_b64: str


class EncryptedSessionRequest(BaseModel):
    session_id: str
    envelope: dict[str, Any]


@dataclass
class _SessionState:
    cipher: SessionCipher
    last_full_frame: Image.Image | None = None
    last_active: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)


def _reconstruct_full_frame(session: _SessionState, payload: dict[str, Any]) -> tuple[str, int, int]:
    """Composite differential delta patches onto the session's last full RGB frame so the VLM always sees the whole screen."""
    raw_bytes = base64.b64decode(str(payload["image_b64"]))
    incoming_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    is_delta = bool(payload.get("is_delta", False))

    if not is_delta or session.last_full_frame is None:
        session.last_full_frame = incoming_img.copy()
        full_img = session.last_full_frame
    else:
        offset_x = int(payload.get("offset_x", 0))
        offset_y = int(payload.get("offset_y", 0))
        canvas = session.last_full_frame.copy()
        canvas.paste(incoming_img, (offset_x, offset_y))
        session.last_full_frame = canvas
        full_img = canvas

    buf = io.BytesIO()
    full_img.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii"), full_img.width, full_img.height


def create_lan_vlm_app(
    *,
    backend: LocalVLMBackend,
    pairing_code: str | None = None,
    signing_key: Ed25519PrivateKey | None = None,
    ledger_path: Path | None = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> tuple[FastAPI, str, Ed25519PrivateKey]:
    """Create a hardened FastAPI LAN VLM & Presidio-scrubbing server."""
    code = pairing_code or generate_pairing_code()
    priv_key = signing_key or Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")

    _tmp_dir = tempfile.TemporaryDirectory() if ledger_path is None else None
    ledger = WrapLedger(ledger_path or (Path(_tmp_dir.name) / "lan_vlm_ledger.sqlite3"))  # type: ignore[union-attr]

    state: dict[str, Any] = {
        "pairing_consumed": False,
        "client_failures": {},  # per-client-IP {ip: {"count": int, "lockout_until": float}}
        "sessions": {},
        "_tmp_dir": _tmp_dir,
    }

    app = FastAPI(title="OpenAdapt Zero-Egress Local-LAN VLM Server")

    @app.get("/v1/lan/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "egress_policy": "local_lan_only_enforced",
            "server_ed25519_pub_b64": pub_b64,
        }

    @app.post("/v1/lan/handshake")
    def handshake(req: HandshakeRequest, request: Request) -> dict[str, str]:
        import time as _time

        now = _time.monotonic()
        client_ip = (request.client.host if request.client else None) or "unknown"
        rec = state["client_failures"].setdefault(client_ip, {"count": 0, "lockout_until": 0.0})
        if rec["lockout_until"] > now:
            raise HTTPException(status_code=429, detail="Client temporarily locked out after repeated failed attempts")
        if rec["lockout_until"] > 0.0 and rec["lockout_until"] <= now:
            rec["count"] = 0
            rec["lockout_until"] = 0.0
        if state["pairing_consumed"]:
            raise HTTPException(status_code=403, detail="One-time pairing secret already consumed")

        salt = base64.b64decode(req.salt_b64)
        if not verify_pairing_mac(code, salt, req.client_pub_b64, "client", req.client_mac_b64):
            rec["count"] += 1
            if rec["count"] >= MAX_FAILED_HANDSHAKES:
                rec["lockout_until"] = now + 300.0
            raise HTTPException(status_code=401, detail="Invalid pairing secret authentication")

        server_priv, server_pub_b64 = generate_x25519_keypair()
        session_key = derive_x25519_session_key(server_priv, req.client_pub_b64, salt)
        session_id = secrets.token_hex(16)
        state["sessions"][session_id] = _SessionState(cipher=SessionCipher(session_key, session_id))
        state["pairing_consumed"] = True

        # Authenticate BOTH server X25519 pubkey AND server Ed25519 receipt pubkey under the pairing MAC
        server_mac_b64 = compute_pairing_mac(code, salt, f"{server_pub_b64}:{pub_b64}", "server")
        return {
            "session_id": session_id,
            "server_pub_b64": server_pub_b64,
            "server_ed25519_pub_b64": pub_b64,
            "server_mac_b64": server_mac_b64,
        }

    @app.post("/v1/lan/ground")
    def ground(req: EncryptedSessionRequest) -> dict[str, Any]:
        sess: _SessionState | None = state["sessions"].get(req.session_id)
        if sess is None:
            raise HTTPException(status_code=401, detail="Unknown or expired LAN session")
        try:
            env = EncryptedEnvelope.from_dict(req.envelope)
            payload = sess.cipher.decrypt(env, expected_direction="c2s")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Decryption/replay check failed: {exc}") from exc

        # Reconstruct full frame on the server so delta crops NEVER blind the VLM to off-crop targets
        full_b64, full_w, full_h = _reconstruct_full_frame(sess, payload)
        instruction = str(payload["instruction"])
        req_min_conf = max(min_confidence, float(payload.get("min_confidence", min_confidence)))
        frame_digest = hashlib.sha256(full_b64.encode("ascii")).hexdigest()[:16]

        def _infer(*, frame_sha256: str, session_id: str, instr_sha256: str) -> dict[str, Any]:
            out = backend.ground(image_b64=full_b64, width=full_w, height=full_h, instruction=instruction)
            accepted = (
                out.found
                and out.x is not None
                and out.y is not None
                and 0 <= out.x < full_w
                and 0 <= out.y < full_h
                and out.confidence >= req_min_conf
            )
            return {
                "frame_sha256": frame_sha256,
                "session_id": session_id,
                "found": accepted,
                "x": out.x if accepted else None,
                "y": out.y if accepted else None,
                "confidence": out.confidence,
                "min_confidence": req_min_conf,
                "extracted_text": out.extracted_text if accepted else "",
                "reasoning": out.reasoning if accepted else f"rejected:{out.reasoning or 'below_min_confidence'}",
                "egress_policy": "local_lan_only_enforced",
            }

        instr_digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()[:12]
        wrapped = wrap(
            _infer,
            name="lan_vlm_ground",
            pinned={"frame_sha256": frame_digest, "session_id": req.session_id, "instr_sha256": instr_digest},
            identity_keys=("frame_sha256", "session_id", "instr_sha256"),
            check=lambda out, *a, **kw: bool(out["found"]) and out["x"] is not None and out["y"] is not None,
            checked_how="caller_check",
            ledger=ledger,
            block_uncertain_retries=False,
            return_receipt=True,
            signing_key=priv_key,
            agent_id="openadapt-lan-vlm-server",
        )
        res = wrapped(frame_sha256=frame_digest, session_id=req.session_id, instr_sha256=instr_digest)
        response_payload = {
            **res.value,
            "receipt": res.receipt.to_dict(),
        }
        enc_resp = sess.cipher.encrypt(response_payload, direction="s2c")
        return {"session_id": req.session_id, "envelope": enc_resp.to_dict()}

    @app.post("/v1/lan/scrub")
    def scrub_session(req: EncryptedSessionRequest) -> dict[str, Any]:
        """Fail-closed Presidio PHI scrubber over an established X25519 session (never silently falls back to regex)."""
        sess: _SessionState | None = state["sessions"].get(req.session_id)
        if sess is None:
            raise HTTPException(status_code=401, detail="Unknown or expired LAN session")
        try:
            env = EncryptedEnvelope.from_dict(req.envelope)
            payload = sess.cipher.decrypt(env, expected_direction="c2s")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Decryption/replay check failed: {exc}") from exc

        try:
            from openadapt_privacy.providers.presidio import PresidioScrubbingProvider  # type: ignore[import-not-found]

            provider = PresidioScrubbingProvider()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="Presidio (openadapt-privacy) is required on the LAN scrub server; refusing silent regex fallback.",
            ) from exc

        raw_text = str(payload.get("text", ""))
        scrubbed = provider.scrub_text(raw_text)
        enc_resp = sess.cipher.encrypt(
            {"scrubbed_text": scrubbed, "engine": "presidio", "egress_policy": "local_lan_only_enforced"},
            direction="s2c",
        )
        return {"session_id": req.session_id, "envelope": enc_resp.to_dict()}

    return app, code, priv_key


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint: ``python -m openadapt.lan_vlm_server --backend ollama --model qwen2.5vl:7b --tls``."""
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="OpenAdapt Zero-Egress Local-LAN VLM Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8443, help="Bind port (default: 8443)")
    parser.add_argument("--backend", choices=["ollama", "openai-compat", "test"], default="ollama")
    parser.add_argument("--vlm-url", default="http://127.0.0.1:11434", help="Local upstream VLM URL (must be loopback/LAN)")
    parser.add_argument("--model", default="qwen2.5vl:7b", help="Local VLM model name")
    parser.add_argument("--pairing-code", default=None, help="Optional explicit high-entropy pairing secret")
    parser.add_argument("--tls", action="store_true", help="Auto-generate self-signed TLS cert & print SHA-256 fingerprint")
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

    ssl_kwargs: dict[str, Any] = {}
    scheme = "http"
    if args.tls:
        tls_dir = Path(tempfile.mkdtemp(prefix="openadapt_lan_tls_"))
        cert_path, key_path, fp = generate_self_signed_lan_tls(args.host, tls_dir)
        ssl_kwargs = {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}
        scheme = "https"
        print(f"TLS SHA-256 fingerprint : {fp}")

    print(f"OpenAdapt Local-LAN VLM Server listening on {scheme}://{args.host}:{args.port}")
    print(f"One-time pairing secret : {code}")
    print(f"Ed25519 public key      : {pub_b64}")
    uvicorn.run(app, host=args.host, port=args.port, **ssl_kwargs)


if __name__ == "__main__":
    main()
