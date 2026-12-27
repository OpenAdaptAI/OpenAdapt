"""Example: Zero-egress local-LAN encrypted peer relay wrapped with OpenAdapt Ed25519 receipts.

Demonstrates pairing an authorized local client with a local-LAN inference host
(e.g., an on-prem Apple Silicon / GPU workstation running a local VLM/LLM)
using a Magic-Wormhole-style one-time pairing code, AES-256-GCM encryption,
RFC 1918 egress enforcement, and verified Ed25519 ``WrapReceipt`` output.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.local_peer_relay import (
    assert_local_lan_only,
    decrypt_from_local_peer,
    encrypt_for_local_peer,
    generate_pairing_code,
)
from openadapt.wrap_sdk import WrapLedger, verify_wrap_receipt, wrap


def main() -> dict[str, Any]:
    local_endpoint = "https://127.0.0.1:8443/v1/local-infer"
    host = assert_local_lan_only(local_endpoint)

    pairing_code = generate_pairing_code()
    payload = {"task": "summarize_document", "content": "Synthetic redacted document payload."}
    envelope = encrypt_for_local_peer(payload, pairing_code)
    decrypted = decrypt_from_local_peer(envelope, pairing_code)

    digest = hashlib.sha256(decrypted["content"].encode("utf-8")).hexdigest()[:16]
    priv_key = Ed25519PrivateKey.generate()

    with tempfile.TemporaryDirectory() as tmpdir:
        ledger = WrapLedger(Path(tmpdir) / "local_peer_relay.sqlite3")

        def _run_local_peer(*, endpoint_host: str, payload_sha256: str) -> dict[str, Any]:
            assert_local_lan_only(f"https://{endpoint_host}:8443/v1/local-infer")
            return {
                "endpoint_host": endpoint_host,
                "payload_sha256": payload_sha256,
                "cloud_bytes_sent": 0,
                "status": "completed",
            }

        wrapped = wrap(
            _run_local_peer,
            name="local_lan_peer_infer",
            pinned={"endpoint_host": host, "payload_sha256": digest},
            identity_keys=("endpoint_host", "payload_sha256"),
            check=lambda out, *a, **kw: out["cloud_bytes_sent"] == 0 and out["status"] == "completed",
            checked_how="caller_check",
            ledger=ledger,
            return_receipt=True,
            signing_key=priv_key,
            agent_id="openadapt-local-peer-example",
        )
        res = wrapped(endpoint_host=host, payload_sha256=digest)
        sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[priv_key.public_key()]))

    out = {
        "pairing_code": pairing_code,
        "endpoint_host": host,
        "cloud_bytes_sent": res.value["cloud_bytes_sent"],
        "receipt_outcome": str(res.receipt.outcome),
        "ed25519_verified": sig_ok,
    }
    print(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    main()
