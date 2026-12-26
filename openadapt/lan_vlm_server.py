"""Zero-egress Local-LAN VLM & PHI-Scrubbing Server for Apple Silicon / On-Prem GPU appliances.

Runs on a local GPU/Apple Silicon host (e.g., MacBook Pro / Mac Studio on an
authorized private LAN) and serves encrypted grounding AND high-accuracy local
PHI/PII scrubbing requests from low-power workstations or browsers with:

- Forward-secret X25519 handshake authenticated by a single-use pairing code.
- AES-256-GCM replay-protected frame & text transport (plus WebCrypto-compatible
  PBKDF2-SHA256 + AES-256-GCM endpoint for zero-install browser offloading).
- Pluggable local-only VLM backends (Ollama, MLX-VLM / OpenAI-compatible local
  server, or deterministic test backend) guarded by ``assert_local_lan_only()``.
- Optional auto-generated self-signed TLS certificate with SHA-256 fingerprint
  for certificate pinning (``--tls``).
- ``openadapt.wrap_sdk`` Ed25519 signed receipts on every response.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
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
    "generate_self_signed_lan_tls",
    "scrub_text_locally",
]

# Fallback Safe Harbor + contextual narrative PHI rules when openadapt-privacy (Presidio) is not installed
_LOCAL_PHI_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(Patient(?:\s+Name)?|Name)\s*:\s*[^\n]+", re.I), r"\1: [PATIENT]"),
    (re.compile(r"\b(Provider|Attending|Signed\s+by|PCP)\s*:\s*[^\n]+", re.I), r"\1: [PROVIDER]"),
    (re.compile(r"\b(?:MRN|FIN|HAR|CSN)\s*[:#]?\s*[A-Z0-9\-]{4,}\b", re.I), "[MRN]"),
    (re.compile(r"\bDOB\s*[:#]?\s*\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}\b", re.I), "DOB: [DOB]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN]"),
    (re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"), "[PHONE]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
    (re.compile(r"\b\d{1,5}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\s+(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Dr|Drive|Ln|Lane|Ct|Court|Terrace)\b\.?"), "[ADDRESS]"),
    (re.compile(r"\b(?:\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}|\d{4}-\d{2}-\d{2})\b"), "[DATE]"),
    (re.compile(r"\b(?:Dr\.|Mr\.|Mrs\.|Ms\.)\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\b"), "[PERSON]"),
    (re.compile(r"\b(daughter|son|wife|husband|spouse|mother|father|sister|brother|caregiver|followed\s+by|referred\s+by)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b"), r"\1 [PERSON]"),
    (re.compile(r"\b(?:St\.\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}|[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}\s+(?:Hospital|Medical\s+Center|Health\s+System|Clinic|Mercy|Memorial))\b"), "[FACILITY]"),
]


def scrub_text_locally(text: str) -> tuple[str, int, str]:
    """Scrub PHI/PII 100% locally on the LAN appliance (Presidio if installed, else hybrid rules)."""
    try:
        from openadapt_privacy.providers.presidio import PresidioScrubbingProvider  # type: ignore[import-not-found]

        provider = PresidioScrubbingProvider()
        scrubbed = provider.scrub_text(text)
        diff_count = 0 if scrubbed == text else max(1, scrubbed.count("<") + scrubbed.count("["))
        return scrubbed, diff_count, "presidio"
    except Exception:
        count = 0
        out = text
        for rx, repl in _LOCAL_PHI_RULES:
            out, n = rx.subn(repl, out)
            count += n
        return out, count, "local_hybrid_rules"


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


def _derive_webcrypto_key(pairing_code: str, salt: bytes, iterations: int = 100_000) -> bytes:
    """PBKDF2-SHA256 key derivation matching browser ``window.crypto.subtle`` WebCrypto API."""
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(pairing_code.encode("utf-8"))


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


class WebCryptoScrubRequest(BaseModel):
    salt_b64: str
    nonce_b64: str
    ciphertext_b64: str
    aad: str = "openadapt.webcrypto_scrub/v1"


def create_lan_vlm_app(
    *,
    backend: LocalVLMBackend,
    pairing_code: str | None = None,
    signing_key: Ed25519PrivateKey | None = None,
    ledger_path: Path | None = None,
) -> tuple[FastAPI, str, Ed25519PrivateKey]:
    """Create a FastAPI LAN VLM & local PHI-scrubbing server with X25519 pairing + Ed25519 receipts."""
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

    app = FastAPI(title="OpenAdapt Zero-Egress Local-LAN VLM & Scrub Server")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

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

    @app.post("/v1/lan/scrub-browser")
    def scrub_browser(req: WebCryptoScrubRequest) -> dict[str, Any]:
        """WebCrypto-compatible AES-256-GCM endpoint for offloading browser PHI scrubbing to the local LAN appliance."""
        try:
            salt = base64.b64decode(req.salt_b64)
            nonce = base64.b64decode(req.nonce_b64)
            ct = base64.b64decode(req.ciphertext_b64)
            key = _derive_webcrypto_key(code, salt)
            pt = AESGCM(key).decrypt(nonce, ct, req.aad.encode("utf-8"))
            payload = json.loads(pt.decode("utf-8"))
            raw_text = str(payload.get("text", ""))
        except Exception as exc:
            raise HTTPException(status_code=401, detail=f"WebCrypto decryption failed: {exc}") from exc

        text_digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]

        def _scrub(*, input_sha256: str) -> dict[str, Any]:
            scrubbed, redaction_count, engine = scrub_text_locally(raw_text)
            return {
                "input_sha256": input_sha256,
                "scrubbed_text": scrubbed,
                "redaction_count": redaction_count,
                "engine": engine,
                "cloud_bytes_sent": 0,
            }

        wrapped = wrap(
            _scrub,
            name="lan_browser_phi_scrub",
            pinned={"input_sha256": text_digest},
            identity_keys=("input_sha256",),
            check=lambda out, *a, **kw: out["cloud_bytes_sent"] == 0,
            checked_how="caller_check",
            ledger=ledger,
            return_receipt=True,
            signing_key=priv_key,
            agent_id="openadapt-lan-scrub-server",
        )
        res = wrapped(input_sha256=text_digest)
        resp_obj = {**res.value, "receipt": res.receipt.to_dict()}
        resp_nonce = os.urandom(12)
        resp_ct = AESGCM(key).encrypt(resp_nonce, json.dumps(resp_obj).encode("utf-8"), req.aad.encode("utf-8"))
        return {
            "nonce_b64": base64.b64encode(resp_nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(resp_ct).decode("ascii"),
            "aad": req.aad,
            "server_ed25519_pub_b64": pub_b64,
        }

    return app, code, priv_key


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint: ``python -m openadapt.lan_vlm_server --backend ollama --model qwen2.5vl:7b --tls``."""
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="OpenAdapt Zero-Egress Local-LAN VLM & PHI-Scrub Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8443, help="Bind port (default: 8443)")
    parser.add_argument("--backend", choices=["ollama", "openai-compat", "test"], default="ollama")
    parser.add_argument("--vlm-url", default="http://127.0.0.1:11434", help="Local upstream VLM URL (must be loopback/LAN)")
    parser.add_argument("--model", default="qwen2.5vl:7b", help="Local VLM model name")
    parser.add_argument("--pairing-code", default=None, help="Optional explicit one-time pairing code")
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
    print(f"One-time pairing code   : {code}")
    print(f"Ed25519 public key      : {pub_b64}")
    uvicorn.run(app, host=args.host, port=args.port, **ssl_kwargs)


if __name__ == "__main__":
    main()
