"""Wrap receipts are trusted only through a key you trust.

Real Ed25519 keys under tmp_path. Covers the two forgeries a plain digest
check let through (an unsigned receipt with a recomputed SHA-256, and a
receipt signed by the key it carries), default signing with this computer's
``openadapt trust init`` key, ``caller_check``, and ``openadapt verify``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from openadapt_types.receipt import REGISTRY_SCHEMA, RoleKey, key_id

import openadapt
from openadapt import wrap_sdk
from openadapt.cli import main
from openadapt.trust_init import init_trust_key, load_public_key
from openadapt.wrap_sdk import (
    SIGNING_DOMAIN,
    _canonical_bytes,
    check_wrap_receipt,
    verify_wrap_receipt,
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal-home"))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.setattr(wrap_sdk, "_UNSIGNED_WARNED", False)


@pytest.fixture
def trust_key(tmp_path, monkeypatch):
    """This computer's ``openadapt trust init`` key, file-backed under tmp_path."""
    key_dir = tmp_path / "trust"
    result = init_trust_key(key_dir=key_dir, storage="file")
    monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(key_dir))
    return result


def _raw(public_key: Any) -> bytes:
    return wrap_sdk._raw_public_bytes(public_key)


def _forged_payload() -> dict[str, Any]:
    return {
        "schema": "openadapt.wrap_receipt/v1",
        "outcome": "confirmed",
        "checked_how": "system_of_record",
        "timestamp": "2026-11-29T12:00:00Z",
        "action": "save_chart_note",
        "request_key": "forged",
        "arguments_sha256": "0" * 64,
        "dispatched": True,
        "replayed": False,
        "identity": {"patient_id": "PT-104"},
        "declared_by": {"patient_id": "operator"},
        "reason": "",
        "contract_receipt_sha256": None,
    }


def _unsigned_forgery() -> dict[str, Any]:
    payload = _forged_payload()
    body = dict(payload)
    body["sha256"] = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    body["signature"] = None
    body["public_key"] = None
    return body


def _self_signed_forgery(*, name_key: Any = None) -> dict[str, Any]:
    """Signed by a key the forger made, which the receipt carries.

    ``name_key`` puts another key's id and fingerprint in the hints, as a
    forger would to point at the trusted key.
    """
    attacker = Ed25519PrivateKey.generate()
    payload = _forged_payload()
    canonical = _canonical_bytes(payload)
    body = dict(payload)
    body["sha256"] = hashlib.sha256(canonical).hexdigest()
    body["signature"] = base64.b64encode(
        attacker.sign(SIGNING_DOMAIN + canonical)
    ).decode("ascii")
    body["public_key"] = _raw(attacker.public_key()).hex()
    hinted = _raw(name_key if name_key is not None else attacker.public_key())
    kid, fingerprint = wrap_sdk._key_id_and_fingerprint(hinted)
    body["integrity"] = "ed25519"
    body["signed"] = True
    body["key_id"] = kid
    body["key_fingerprint"] = fingerprint
    return body


# -- the two forgeries -----------------------------------------------------------


def test_an_unsigned_receipt_with_a_recomputed_digest_does_not_verify(trust_key):
    forged = _unsigned_forgery()
    with pytest.warns(DeprecationWarning):
        assert verify_wrap_receipt(forged) is False
    assert verify_wrap_receipt(forged, public_key=load_public_key()) is False
    assert check_wrap_receipt(forged, public_key=load_public_key()).reason == (
        "unsigned"
    )
    # Integrity only, when asked for by name.
    assert verify_wrap_receipt(forged, allow_digest_only=True) is True


def test_a_receipt_signed_by_the_key_it_carries_does_not_verify(trust_key):
    forged = _self_signed_forgery()
    with pytest.warns(DeprecationWarning):
        assert verify_wrap_receipt(forged) is False
    result = check_wrap_receipt(forged, public_key=load_public_key())
    assert (result.ok, result.reason) == (False, "unknown_signer")
    # The embedded key passed as data is still not a trusted key.
    assert verify_wrap_receipt(forged, trusted_keys=[]) is False


def test_hints_naming_the_trusted_key_do_not_make_a_forgery_verify(trust_key):
    trusted = load_public_key()
    forged = _self_signed_forgery(name_key=trusted)
    result = check_wrap_receipt(forged, public_key=trusted)
    assert (result.ok, result.reason) == (False, "bad_signature")


# -- trusted keys ----------------------------------------------------------------


def test_a_receipt_signed_by_a_trusted_key_verifies():
    key = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate().public_key()
    fn = openadapt.wrap(lambda x: {"x": x}, check=lambda r: True, signing_key=key)
    fn(1)
    receipt = fn.last_receipt
    assert receipt["signed"] is True
    assert receipt.key_id == key_id(_raw(key.public_key()))
    assert receipt.key_fingerprint == hashlib.sha256(_raw(key.public_key())).hexdigest()

    assert verify_wrap_receipt(receipt, public_key=key.public_key()) is True
    assert verify_wrap_receipt(receipt, trusted_keys=[other, key.public_key()]) is True
    assert verify_wrap_receipt(receipt, trusted_keys=[other]) is False
    # As JSON, the way it is stored.
    stored = json.loads(json.dumps(receipt.to_dict()))
    assert verify_wrap_receipt(stored, public_key=key.public_key()) is True

    raw = _raw(key.public_key())
    entry = RoleKey(key_id(raw), base64.b64encode(raw).decode("ascii"), "this_computer")
    assert verify_wrap_receipt(receipt, trusted_keys=[entry]) is True
    revoked = RoleKey(
        entry.key_id,
        entry.public_key,
        "this_computer",
        "revoked",
        "2026-11-01T00:00:00Z",
    )
    assert check_wrap_receipt(receipt, trusted_keys=[revoked]).reason == "revoked_key"
    # Listed twice, once revoked: the revocation wins.
    assert verify_wrap_receipt(receipt, trusted_keys=[entry, revoked]) is False
    demo = RoleKey(entry.key_id, entry.public_key, "demo")
    assert verify_wrap_receipt(receipt, trusted_keys=[demo]) is False


def test_tampering_with_a_signed_receipt_is_detected():
    key = Ed25519PrivateKey.generate()
    fn = openadapt.wrap(lambda: "ok", check=lambda r: True, signing_key=key)
    fn()
    tampered = fn.last_receipt.to_dict()
    tampered["checked_how"] = "system_of_record"
    result = check_wrap_receipt(tampered, public_key=key.public_key())
    assert (result.ok, result.reason) == (False, "bad_digest")
    # Recomputing the digest doesn't help: the signature covers the payload.
    payload = wrap_sdk._digest_payload(tampered)
    tampered["sha256"] = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    result = check_wrap_receipt(tampered, public_key=key.public_key())
    assert (result.ok, result.reason) == (False, "bad_signature")


def test_digest_only_is_its_own_explicit_check():
    key = Ed25519PrivateKey.generate()
    with pytest.raises(ValueError):
        verify_wrap_receipt(
            _unsigned_forgery(), public_key=key.public_key(), allow_digest_only=True
        )
    broken = _unsigned_forgery()
    broken["outcome"] = "refuted"
    assert verify_wrap_receipt(broken, allow_digest_only=True) is False


# -- signing by default ----------------------------------------------------------


def test_wrap_signs_with_the_trust_init_key_by_default(trust_key):
    fn = openadapt.wrap(lambda x: x, check=lambda r: True)
    fn(3)
    receipt = fn.last_receipt
    assert receipt["signed"] is True
    assert receipt.integrity == "ed25519"
    assert receipt.key_fingerprint == trust_key.fingerprint_sha256
    assert receipt.key_id == "seal-ed25519-" + trust_key.fingerprint_sha256[:16]
    assert verify_wrap_receipt(receipt, public_key=load_public_key()) is True
    with pytest.warns(DeprecationWarning):
        assert receipt.verify() is True


def test_no_key_means_digest_only_and_one_warning(tmp_path, monkeypatch, caplog):
    empty = tmp_path / "no-trust"
    empty.mkdir()
    monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(empty))
    with caplog.at_level(logging.WARNING, logger="openadapt.wrap"):
        first = openadapt.wrap(lambda: 1, check=lambda r: True)
        first()
        second = openadapt.wrap(lambda: 2)
        second()
    warnings = [r for r in caplog.records if r.name == "openadapt.wrap"]
    assert len(warnings) == 1
    assert "openadapt trust init" in warnings[0].getMessage()
    for fn in (first, second):
        assert fn.last_receipt["signed"] is False
        assert fn.last_receipt["integrity"] == "digest_only"
        assert fn.last_receipt.signature is None
    # wrap() never makes a key.
    assert list(empty.iterdir()) == []


def test_signing_key_false_opts_out_quietly(trust_key, caplog):
    with caplog.at_level(logging.WARNING, logger="openadapt.wrap"):
        fn = openadapt.wrap(lambda: 1, signing_key=False)
        fn()
    assert fn.last_receipt["signed"] is False
    assert not [r for r in caplog.records if r.name == "openadapt.wrap"]


def test_a_key_that_cannot_be_opened_is_not_replaced(trust_key, caplog):
    Path(trust_key.private_key_path).unlink()
    with caplog.at_level(logging.WARNING, logger="openadapt.wrap"):
        fn = openadapt.wrap(lambda: 1)
        fn()
    assert fn.last_receipt["signed"] is False
    assert "couldn't be opened" in caplog.text
    assert not Path(trust_key.private_key_path).exists()


# -- checked_how -----------------------------------------------------------------


def test_a_check_callable_is_a_caller_check():
    fn = openadapt.wrap(lambda: {"saved": True}, check=lambda r: r["saved"])
    fn()
    assert fn.last_receipt.checked_how == "caller_check"
    assert fn.last_receipt.verified is True


@pytest.mark.parametrize(
    "claimed", ["system_of_record", "separate_session", "reopened", "same_screen"]
)
def test_a_check_cannot_claim_its_own_strength(claimed):
    fn = openadapt.wrap(lambda: 1, check=lambda r: {"ok": True, "checked_how": claimed})
    fn()
    assert fn.last_receipt.outcome == "confirmed"
    assert fn.last_receipt.checked_how == "caller_check"


def test_checked_how_comes_from_wrap_config():
    fn = openadapt.wrap(
        lambda: 1,
        check=lambda r: {"ok": True},
        checked_how="system_of_record",
    )
    fn()
    assert fn.last_receipt.checked_how == "system_of_record"


def test_a_check_may_still_say_it_checked_nothing():
    fn = openadapt.wrap(
        lambda: 1,
        check=lambda r: {"ok": True, "checked_how": "unchecked"},
        on_unverified="return",
    )
    fn()
    assert fn.last_receipt.outcome == "uncertain"
    assert fn.last_receipt.checked_how == "unchecked"


# -- openadapt verify ------------------------------------------------------------


def _write(tmp_path: Path, receipt: Any, name: str = "wrap.json") -> Path:
    body = receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
    path = tmp_path / name
    path.write_text(json.dumps(body))
    return path


def _verify(*args: str):
    return CliRunner().invoke(main, ["verify", *args], catch_exceptions=False)


def test_openadapt_verify_accepts_a_wrap_receipt_from_this_computer(
    tmp_path, trust_key
):
    fn = openadapt.wrap(lambda: 1, check=lambda r: True, name="save_chart_note")
    fn()
    result = _verify(str(_write(tmp_path, fn.last_receipt)))
    assert result.exit_code == 0, result.output
    assert "wrap receipt (wrap_receipt/v1)" in result.output
    assert "Signed by this computer" in result.output
    assert "Action: save_chart_note" in result.output
    assert "checked how: caller_check" in result.output


def test_openadapt_verify_refuses_an_unknown_signer(tmp_path, trust_key):
    stranger = Ed25519PrivateKey.generate()
    fn = openadapt.wrap(lambda: 1, signing_key=stranger)
    fn()
    result = _verify(str(_write(tmp_path, fn.last_receipt)))
    assert result.exit_code == 1
    assert "Not verified: unknown signer" in result.output
    assert "--keys" in result.output


def test_openadapt_verify_trusts_a_key_pinned_with_keys(tmp_path):
    customer = Ed25519PrivateKey.generate()
    raw = _raw(customer.public_key())
    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps(
            {
                "schema": REGISTRY_SCHEMA,
                "keys": [
                    {
                        "key_id": key_id(raw),
                        "public_key": base64.b64encode(raw).decode("ascii"),
                        "role": "customer_key",
                        "org": "Acme",
                    }
                ],
            }
        )
    )
    fn = openadapt.wrap(lambda: 1, signing_key=customer)
    fn()
    path = _write(tmp_path, fn.last_receipt)
    result = _verify(str(path), "--keys", str(keys))
    assert result.exit_code == 0, result.output
    assert "Signed by Acme's key" in result.output
    assert _verify(str(path)).exit_code == 1


def test_openadapt_verify_says_a_digest_only_receipt_is_not_signed(tmp_path):
    fn = openadapt.wrap(lambda: 1, signing_key=False)
    fn()
    result = _verify(str(_write(tmp_path, fn.last_receipt)))
    assert result.exit_code == 1
    assert "Not verified: not signed" in result.output


@pytest.mark.parametrize("forgery", ["unsigned", "self_signed", "hinted"])
def test_openadapt_verify_refuses_both_forgeries(tmp_path, trust_key, forgery):
    doc = {
        "unsigned": _unsigned_forgery,
        "self_signed": _self_signed_forgery,
        "hinted": lambda: _self_signed_forgery(name_key=load_public_key()),
    }[forgery]()
    result = _verify(str(_write(tmp_path, doc)))
    assert result.exit_code == 1
    assert "Not verified" in result.output
    assert "Signed by" not in result.output


def test_openadapt_verify_refuses_a_tampered_wrap_receipt(tmp_path, trust_key):
    fn = openadapt.wrap(lambda: 1, check=lambda r: True)
    fn()
    doc = fn.last_receipt.to_dict()
    doc["outcome"] = "refuted"
    result = _verify(str(_write(tmp_path, doc)))
    assert result.exit_code == 1
    assert "digest doesn't match" in result.output
