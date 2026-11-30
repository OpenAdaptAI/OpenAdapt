"""Test helper: turn a flat pack JSON file into a signed registry envelope."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Optional

from openadapt_kernel.copilot import generate_ephemeral_ed25519_keypair
from openadapt_kernel.registry import portal_pack_from_dict, publish_signed_pack


def sign_pack_file(pack_path: Path, private_key_pem: Optional[bytes] = None) -> bytes:
    """Sign the pack at ``pack_path`` in place and return the trusted public key PEM.

    The stage written in the file is signed as-is; set it to VERIFIED_AUTOPILOT
    in the test when autopilot must be allowed.
    """
    if private_key_pem is None:
        private_key_pem, public_key_pem = generate_ephemeral_ed25519_keypair()
    else:
        from cryptography.hazmat.primitives import serialization

        priv = serialization.load_pem_private_key(private_key_pem, password=None)
        public_key_pem = priv.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    pack = portal_pack_from_dict(json.loads(pack_path.read_text(encoding="utf-8")))
    with tempfile.TemporaryDirectory(prefix="oa_signed_pack_") as tmp:
        signed = publish_signed_pack(pack, private_key_pem, Path(tmp))
        pack_path.write_text(signed.read_text(encoding="utf-8"), encoding="utf-8")
    return public_key_pem
