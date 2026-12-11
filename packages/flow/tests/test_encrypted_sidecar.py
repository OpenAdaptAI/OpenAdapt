"""Encrypted receipt evidence sidecars: AES-256-GCM, bound to the receipt.

Covers the module on its own and its use by ``write_receipt.issue`` and
``verify`` in zero-PHI mode. The patient data is made up.
"""

from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any

import pytest

from openadapt_flow import crypto
from openadapt_flow import encrypted_sidecar as es

KEY = "clinic-deployment-key-for-tests"
RECEIPT = "sha256:" + "ab" * 32
EVIDENCE = {
    "patient": "Jane Q. Testpatient",
    "mrn": "MRN-48213377",
    "ssn": "123-45-6789",
    "note": "Hx of type 2 diabetes; metformin 500 mg BID",
}
MARKERS = [v.encode() for v in EVIDENCE.values()] + [b"Testpatient", b"48213377"]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(crypto.ENV_KEY, raising=False)
    monkeypatch.delenv(es.ZERO_PHI_ENV, raising=False)
    monkeypatch.setenv("OPENADAPT_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("OPENADAPT_FLOW_AT_REST_HOME", str(tmp_path / "at-rest"))
    monkeypatch.setenv("OPENADAPT_FLOW_KEY_STORE", "file")


def _assert_no_plaintext(data: bytes) -> None:
    for marker in MARKERS:
        assert marker not in data, marker


def test_round_trip_is_private_and_has_no_plaintext(tmp_path: Path) -> None:
    path = es.save_encrypted_sidecar(
        tmp_path / "w.evidence.json", EVIDENCE, receipt_id=RECEIPT, key=KEY
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_bytes()
    assert crypto.is_encrypted(raw)
    _assert_no_plaintext(raw)
    assert es.load_encrypted_sidecar_json(path, receipt_id=RECEIPT, key=KEY) == EVIDENCE


def test_round_trip_under_the_env_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(crypto.ENV_KEY, KEY)
    monkeypatch.setenv(es.ZERO_PHI_ENV, "true")
    path = es.save_encrypted_sidecar(tmp_path / "e", b"raw bytes", receipt_id=RECEIPT)
    assert es.load_encrypted_sidecar(path, receipt_id=RECEIPT) == b"raw bytes"


def test_a_tampered_ciphertext_is_refused(tmp_path: Path) -> None:
    path = es.save_encrypted_sidecar(
        tmp_path / "e", EVIDENCE, receipt_id=RECEIPT, key=KEY
    )
    container = json.loads(path.read_bytes())
    blob = bytearray(base64.b64decode(container["ciphertext"]))
    blob[-1] ^= 0x01  # the GCM tag
    container["ciphertext"] = base64.b64encode(bytes(blob)).decode()
    with pytest.raises(crypto.DecryptionError):
        es.open_sidecar(json.dumps(container).encode(), receipt_id=RECEIPT, key=KEY)
    blob[0] ^= 0x01
    blob[-1] ^= 0x01  # tag restored, body changed
    container["ciphertext"] = base64.b64encode(bytes(blob)).decode()
    with pytest.raises(crypto.DecryptionError):
        es.open_sidecar(json.dumps(container).encode(), receipt_id=RECEIPT, key=KEY)


def test_another_receipt_id_or_key_is_refused(tmp_path: Path) -> None:
    path = es.save_encrypted_sidecar(
        tmp_path / "e", EVIDENCE, receipt_id=RECEIPT, key=KEY
    )
    with pytest.raises(crypto.DecryptionError):
        es.load_encrypted_sidecar(path, receipt_id="sha256:" + "cd" * 32, key=KEY)
    with pytest.raises(crypto.DecryptionError):
        es.load_encrypted_sidecar(path, receipt_id=RECEIPT, key="another key")


def test_a_relabelled_container_aad_does_not_help(tmp_path: Path) -> None:
    # The stored "aad" label is informational; the reader supplies its own.
    path = es.save_encrypted_sidecar(
        tmp_path / "e", EVIDENCE, receipt_id=RECEIPT, key=KEY
    )
    other = "sha256:" + "cd" * 32
    container = json.loads(path.read_bytes())
    container["aad"] = es.sidecar_aad(other).decode()
    with pytest.raises(crypto.DecryptionError):
        es.open_sidecar(json.dumps(container).encode(), receipt_id=other, key=KEY)


def test_a_plaintext_file_is_not_read_as_a_sidecar(tmp_path: Path) -> None:
    path = tmp_path / "plain.json"
    path.write_text(json.dumps(EVIDENCE))
    with pytest.raises(crypto.DecryptionError):
        es.load_encrypted_sidecar(path, receipt_id=RECEIPT, key=KEY)


def test_zero_phi_mode_without_a_key_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(es.ZERO_PHI_ENV, "true")
    path = tmp_path / "w.evidence.json"
    with pytest.raises(crypto.MissingKeyError):
        es.save_encrypted_sidecar(path, EVIDENCE, receipt_id=RECEIPT)
    assert not path.exists()
    assert not any(p.name.endswith(".tmp") for p in tmp_path.rglob("*"))
    # The machine's generated at-rest key does not stand in for the deployment key.
    assert not (tmp_path / "at-rest").exists()


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_zero_phi_mode_switch(value: str) -> None:
    assert es.zero_phi_mode({es.ZERO_PHI_ENV: value})
    assert not es.zero_phi_mode({es.ZERO_PHI_ENV: "0"})
    assert not es.zero_phi_mode({})


def test_an_existing_sidecar_is_never_overwritten(tmp_path: Path) -> None:
    path = es.save_encrypted_sidecar(
        tmp_path / "e", b"one", receipt_id=RECEIPT, key=KEY
    )
    with pytest.raises(es.SidecarError):
        es.save_encrypted_sidecar(path, b"two", receipt_id=RECEIPT, key=KEY)
    assert es.load_encrypted_sidecar(path, receipt_id=RECEIPT, key=KEY) == b"one"


def test_an_empty_receipt_id_is_refused(tmp_path: Path) -> None:
    with pytest.raises(es.SidecarError):
        es.save_encrypted_sidecar(tmp_path / "e", b"x", receipt_id="", key=KEY)


# --- write receipts in zero-PHI mode -----------------------------------------------


@pytest.fixture
def receipt_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    monkeypatch.setenv("OPENADAPT_RECEIPT_HOME", str(tmp_path / "receipts-home"))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)


def _issue(tmp_path: Path, name: str = "w") -> Any:
    from openadapt_flow import write_receipt as wr
    from tests.test_write_receipt import HELD, SCOPE

    return wr.issue(
        tmp_path / f"{name}.receipt.cbor",
        evidence=EVIDENCE,
        source="verifier",
        verdict="CONFIRMED",
        scope=SCOPE,
        checked=HELD,
        write_id=f"write-{name}",
    )


def _verify(data: bytes, evidence: bytes) -> Any:
    from openadapt_flow import write_receipt as wr
    from openadapt_flow.receipt_log import LocalLog

    return wr.verify(
        data,
        issuer_public=wr.default_signer().public_raw(),
        log_public=LocalLog().public_raw(),
        evidence=evidence,
    )


@pytest.mark.usefixtures("receipt_homes")
def test_receipt_evidence_is_encrypted_in_zero_phi_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_flow.receipt_log import receipt_id

    monkeypatch.setenv(es.ZERO_PHI_ENV, "true")
    monkeypatch.setenv(crypto.ENV_KEY, KEY)
    issued = _issue(tmp_path)
    raw = issued.evidence_path.read_bytes()
    assert crypto.is_encrypted(raw)
    _assert_no_plaintext(raw)
    assert stat.S_IMODE(issued.evidence_path.stat().st_mode) == 0o600
    data = issued.path.read_bytes()
    assert _verify(data, raw).evidence_opened is True
    doc = json.loads(es.open_sidecar(raw, receipt_id=receipt_id(data)))
    assert doc["evidence"] == EVIDENCE


@pytest.mark.usefixtures("receipt_homes")
def test_receipt_sidecar_does_not_open_beside_another_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_flow import write_receipt as wr

    monkeypatch.setenv(es.ZERO_PHI_ENV, "true")
    monkeypatch.setenv(crypto.ENV_KEY, KEY)
    first = _issue(tmp_path, "a")
    second = _issue(tmp_path, "b")
    with pytest.raises(wr.ReceiptError) as info:
        _verify(second.path.read_bytes(), first.evidence_path.read_bytes())
    assert info.value.code == "evidence_invalid"


@pytest.mark.usefixtures("receipt_homes")
def test_zero_phi_mode_without_a_key_issues_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_flow import write_receipt as wr

    monkeypatch.setenv(es.ZERO_PHI_ENV, "true")
    with pytest.raises(wr.ReceiptError) as info:
        _issue(tmp_path)
    assert info.value.code == "evidence_key_unavailable"
    assert not (tmp_path / "w.receipt.cbor").exists()
    assert not (tmp_path / "w.receipt.cbor.evidence.json").exists()


@pytest.mark.usefixtures("receipt_homes")
def test_without_zero_phi_mode_evidence_stays_as_before(tmp_path: Path) -> None:
    issued = _issue(tmp_path)
    raw = issued.evidence_path.read_bytes()
    assert not crypto.is_encrypted(raw)
    assert json.loads(raw)["evidence"] == EVIDENCE
    assert _verify(issued.path.read_bytes(), raw).evidence_opened is True
