"""Encrypted private-evidence sidecars for local receipts.

A write receipt carries only digests; the values it commits to stay in a
private evidence file beside it (``<receipt>.evidence.json``). In a clinic
that file can hold patient data. This module seals such a sidecar with
AES-256-GCM under ``OPENADAPT_BUNDLE_KEY``, through the same container format
as :mod:`openadapt_flow.crypto` (scrypt-stretched passphrase, random salt and
nonce, authenticated tag).

* **Bound to its receipt.** The GCM associated data is
  :data:`SIDECAR_AAD_PREFIX` plus the receipt id, so a sidecar copied beside
  another receipt does not decrypt there.
* **No plaintext in zero-PHI mode.** With ``OPENADAPT_ZERO_PHI_MODE`` on, a
  write needs the configured key (an explicit argument or
  ``OPENADAPT_BUNDLE_KEY``); this machine's generated at-rest key does not
  count, and without a key nothing is written.
* **Private file.** The sidecar is created with mode 0600, whole, and never
  over an existing file.

Without zero-PHI mode, callers keep their existing plaintext path; this
module never writes plaintext itself.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any, Final, Mapping, Optional, Union

from openadapt_flow import crypto

#: Turns on zero-PHI mode: private evidence is written only encrypted.
ZERO_PHI_ENV: Final[str] = "OPENADAPT_ZERO_PHI_MODE"

#: Associated data prefix; the receipt id follows it.
SIDECAR_AAD_PREFIX: Final[bytes] = b"openadapt-flow/receipt-evidence-sidecar/v1:"

_TRUE = frozenset({"1", "true", "yes", "on"})


class SidecarError(crypto.CryptoError):
    """A sidecar could not be written or read as asked."""


def zero_phi_mode(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether ``OPENADAPT_ZERO_PHI_MODE`` is on (``1``/``true``/``yes``/``on``)."""
    env = os.environ if env is None else env
    return str(env.get(ZERO_PHI_ENV, "")).strip().lower() in _TRUE


def sidecar_aad(receipt_id: str) -> bytes:
    """The associated data that binds a sidecar to ``receipt_id``."""
    if not isinstance(receipt_id, str) or not receipt_id.strip():
        raise SidecarError("a sidecar needs a non-empty receipt_id")
    return SIDECAR_AAD_PREFIX + receipt_id.encode("utf-8")


def _write_key(key: Optional[str]) -> str:
    if zero_phi_mode():
        # Only the deployment key: refuse rather than fall back to a
        # machine-local key or to plaintext.
        return crypto.require_configured_key(key)
    return crypto.require_key(key)


def _as_bytes(evidence: Union[bytes, Mapping[str, Any]]) -> bytes:
    if isinstance(evidence, (bytes, bytearray)):
        return bytes(evidence)
    if isinstance(evidence, Mapping):
        return json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    raise SidecarError("sidecar evidence must be bytes or a JSON object")


def seal_sidecar(
    evidence: Union[bytes, Mapping[str, Any]],
    *,
    receipt_id: str,
    key: Optional[str] = None,
) -> bytes:
    """Encrypt ``evidence`` for ``receipt_id`` and return the container bytes.

    Raises :class:`~openadapt_flow.crypto.MissingKeyError` when no usable key
    is configured (in zero-PHI mode: no explicit key and no
    ``OPENADAPT_BUNDLE_KEY``).
    """
    aad = sidecar_aad(receipt_id)
    passphrase = _write_key(key)
    return crypto.encrypt_bytes(_as_bytes(evidence), passphrase, aad=aad)


def open_sidecar(
    container: bytes, *, receipt_id: str, key: Optional[str] = None
) -> bytes:
    """Authenticate and decrypt sidecar ``container`` for ``receipt_id``.

    Raises :class:`~openadapt_flow.crypto.DecryptionError` for a wrong key, a
    tampered container, a different ``receipt_id``, or a plaintext file.
    """
    aad = sidecar_aad(receipt_id)
    if not crypto.is_encrypted(container):
        raise crypto.DecryptionError("not an encrypted sidecar")
    passphrase = crypto.resolve_read_key(key)
    if passphrase is None:
        raise crypto.MissingKeyError(
            f"no key to open the sidecar: set {crypto.ENV_KEY} or pass a key."
        )
    return crypto.decrypt_bytes(container, passphrase, aad=aad)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_encrypted_sidecar(
    path: Union[str, Path],
    evidence: Union[bytes, Mapping[str, Any]],
    *,
    receipt_id: str,
    key: Optional[str] = None,
) -> Path:
    """Encrypt ``evidence`` and write it to ``path`` (mode 0600, new file only).

    Encrypts before touching the disk, so a missing key leaves no file.
    Raises :class:`SidecarError` when ``path`` already exists.
    """
    path = Path(path)
    container = seal_sidecar(evidence, receipt_id=receipt_id, key=key)
    if path.exists() or path.is_symlink():
        raise SidecarError(f"{path.name} already exists")
    try:
        _write_private(path, container)
    except FileExistsError as exc:
        raise SidecarError(f"{path.name} already exists") from exc
    return path


def load_encrypted_sidecar(
    path: Union[str, Path], *, receipt_id: str, key: Optional[str] = None
) -> bytes:
    """Read and decrypt the sidecar at ``path`` for ``receipt_id``."""
    return open_sidecar(Path(path).read_bytes(), receipt_id=receipt_id, key=key)


def load_encrypted_sidecar_json(
    path: Union[str, Path], *, receipt_id: str, key: Optional[str] = None
) -> Any:
    """:func:`load_encrypted_sidecar`, parsed as JSON."""
    return json.loads(load_encrypted_sidecar(path, receipt_id=receipt_id, key=key))
