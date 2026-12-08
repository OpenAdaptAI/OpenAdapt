"""The kernel's receipt bridge gives a post-save screen check the same word
as every other path.

The cases live in ``packages/types/tests/vectors/screen-check/cases.json``,
shared with the types, Flow and launcher tests. A complete check (every
intended value read and matched, the form closed, no error, not only a
banner) is ``VERIFIED`` with basis ``post_save_screen`` (``reopened_record``
after a reopen); anything less is not checked, and the receipt is not
``VERIFIED``. A channel the bridge does not know earns nothing.
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from openadapt_kernel import (
    ObligationLedger,
    ReadBackProof,
    generate_ephemeral_ed25519_keypair,
    kernel_receipt_to_dsse_record,
    mint_receipt,
    verify_unified_dsse_receipt,
)

_VECTORS = (
    Path(__file__).resolve().parents[2]
    / "types"
    / "tests"
    / "vectors"
    / "screen-check"
    / "cases.json"
)
CASES = json.loads(_VECTORS.read_text())["cases"] if _VECTORS.is_file() else []
COMPLETE = {
    "fields_intended": 2,
    "fields_read": 2,
    "fields_matched": 2,
    "left_edit_mode": True,
    "error_shown": False,
}


def _proof(channel: str, screen_check: Any = None) -> ReadBackProof:
    return ReadBackProof(
        channel=channel,  # type: ignore[arg-type]
        url_or_locator="https://records.example.test/r/REC-1",
        cited_substrings=["REC-1", "425.00"],
        screen_check=screen_check,
    )


def _complete_receipt(priv: bytes) -> Dict[str, Any]:
    ledger = ObligationLedger(episode_id="ep-screen-001")
    ledger.add_obligation("save", "Save the record", target_system="https://records.example.test")
    ledger.mark_committed("save", _proof("post_save_screen", dict(COMPLETE)))
    assert ledger.finalize("done").outcome == "VERIFIED"
    return mint_receipt(ledger, "screen-save-v1", priv)


def _with_proof(receipt: Dict[str, Any], **proof_changes: Any) -> Dict[str, Any]:
    """The receipt with its one proof changed (and its digest dropped)."""

    out = copy.deepcopy(receipt)
    out.pop("sha256", None)
    ob = next(iter(out["payload"]["obligations"].values()))
    ob["proof"].update(proof_changes)
    return out


def _scope(receipt: Dict[str, Any], priv: bytes, pub: bytes) -> Dict[str, Any]:
    envelope = kernel_receipt_to_dsse_record(receipt, priv, surface="dom")
    ok, statement, reason = verify_unified_dsse_receipt(envelope, pub)
    assert ok, reason
    predicate = statement["predicate"]
    scope = predicate["evidence_scope"]
    assert scope["not_covered"][:2] == ["server_side_async_effects", "outbound_effects"]
    raw = base64.b64decode(envelope["payload"]).decode("utf-8")
    assert "REC-1" not in raw  # still zero-PHI
    return {"outcome": predicate["outcome"], **scope}


@pytest.mark.skipif(not CASES, reason="shared vectors not present")
@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_bridge_matches_the_shared_cases(case: Dict[str, Any]) -> None:
    priv, pub = generate_ephemeral_ed25519_keypair()
    receipt = _with_proof(_complete_receipt(priv), screen_check=case["check"])
    scope = _scope(receipt, priv, pub)
    assert scope["word"] == case["word"]
    assert scope.get("basis") == case["basis"]
    if case["word"] == "VERIFIED":
        assert scope["outcome"] == "VERIFIED"
        assert scope["check_level"] == case["level"]
    else:
        assert scope["outcome"] != "VERIFIED"


def test_the_ledger_refuses_an_incomplete_screen_check() -> None:
    assert _proof("post_save_screen", dict(COMPLETE)).is_valid()
    assert not _proof("post_save_screen", None).is_valid()
    assert not _proof("post_save_screen", dict(COMPLETE, error_shown=None)).is_valid()
    assert not _proof("post_save_screen", dict(COMPLETE, banner_only=True)).is_valid()


def test_an_unknown_channel_earns_nothing() -> None:
    priv, pub = generate_ephemeral_ed25519_keypair()
    receipt = _with_proof(_complete_receipt(priv), channel="screen_glance")
    scope = _scope(receipt, priv, pub)
    assert scope["outcome"] != "VERIFIED"
    assert scope["word"] == "RECORDED"


def test_stronger_channels_keep_their_bases() -> None:
    priv, pub = generate_ephemeral_ed25519_keypair()
    for channel, level, basis in (
        ("cross_tab", "separate_session", "separate_session"),
        ("fresh_reload", "separate_session", "fresh_reload"),
        ("api_read", "system_of_record", "system_api"),
    ):
        receipt = _with_proof(_complete_receipt(priv), channel=channel)
        scope = _scope(receipt, priv, pub)
        assert (scope["word"], scope["check_level"], scope["basis"]) == ("VERIFIED", level, basis)


def test_a_redacted_receipt_carries_only_the_counts_and_flags() -> None:
    priv, _ = generate_ephemeral_ed25519_keypair()
    ledger = ObligationLedger(episode_id="ep-screen-redact")
    ledger.add_obligation("save", "Save", target_system="https://records.example.test")
    ledger.mark_committed("save", _proof("post_save_screen", dict(COMPLETE)))
    ledger.finalize("done")
    # A caller adds a key the check does not define after the proof was made.
    proof = ledger.obligations["save"].readback_proof
    assert proof is not None and proof.screen_check is not None
    proof.screen_check["note"] = "Jane Doe"
    # The check no longer validates, so nothing is signed at all.
    with pytest.raises(ValueError):
        mint_receipt(ledger, "screen-save-v1", priv)
    # A complete check is carried as counts and flags only.
    del proof.screen_check["note"]
    receipt = mint_receipt(ledger, "screen-save-v1", priv)
    ob = next(iter(receipt["payload"]["obligations"].values()))
    assert set(ob["proof"]["screen_check"]) <= {
        "fields_intended",
        "fields_read",
        "fields_matched",
        "left_edit_mode",
        "error_shown",
        "banner_only",
        "reopened",
    }
    assert "Jane Doe" not in json.dumps(receipt)


def test_the_ledger_refuses_an_unknown_channel() -> None:
    assert not _proof("screen_glance").is_valid()
    ledger = ObligationLedger(episode_id="ep-unknown")
    ledger.add_obligation("save", "Save", target_system="https://records.example.test")
    with pytest.raises(ValueError):
        ledger.mark_committed("save", _proof("screen_glance"))


def test_a_policy_floor_keeps_a_screen_check_from_verified() -> None:
    priv, pub = generate_ephemeral_ed25519_keypair()
    receipt = _complete_receipt(priv)
    standard = _scope(receipt, priv, pub)
    assert (standard["outcome"], standard["word"]) == ("VERIFIED", "VERIFIED")
    envelope = kernel_receipt_to_dsse_record(receipt, priv, surface="dom", minimum_level=3)
    ok, statement, reason = verify_unified_dsse_receipt(envelope, pub)
    assert ok, reason
    predicate = statement["predicate"]
    assert predicate["outcome"] == "UNKNOWN"
    assert predicate["reason_code"] == "below_verified_level"
    assert predicate["evidence_scope"]["word"] == "RECORDED"
    # A separate-session read meets the regulated floor.
    cross_tab = _with_proof(receipt, channel="cross_tab")
    envelope = kernel_receipt_to_dsse_record(cross_tab, priv, surface="dom", minimum_level=3)
    ok, statement, _ = verify_unified_dsse_receipt(envelope, pub)
    assert ok and statement["predicate"]["outcome"] == "VERIFIED"


def test_a_policy_floor_needs_a_proof() -> None:
    priv, pub = generate_ephemeral_ed25519_keypair()
    receipt = _complete_receipt(priv)
    empty = copy.deepcopy(receipt)
    empty.pop("sha256", None)
    empty["payload"]["obligations"] = {}
    envelope = kernel_receipt_to_dsse_record(empty, priv, surface="dom", minimum_level=3)
    ok, statement, _ = verify_unified_dsse_receipt(envelope, pub)
    assert ok and statement["predicate"]["outcome"] == "UNKNOWN"


_RECORD_VECTORS = (
    Path(__file__).resolve().parents[2] / "types" / "tests" / "vectors" / "record-run-v1"
)


@pytest.mark.skipif(not _RECORD_VECTORS.is_dir(), reason="shared vectors not present")
@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("valid-evidence-scope-post-save-screen", True),
        ("older-evidence-scope-shown", True),
        ("evidence-scope-screen-with-unread-fields", False),
        ("evidence-scope-screen-with-unchecked-write", False),
    ],
)
def test_the_kernel_verifier_agrees_with_the_shared_vectors(name: str, ok: bool) -> None:
    vector = json.loads((_RECORD_VECTORS / f"{name}.json").read_text())
    registry = json.loads((_RECORD_VECTORS / "registry.json").read_text())
    key = next(k for k in registry["keys"] if k["role"] == "this_computer")
    got, _, reason = verify_unified_dsse_receipt(
        vector["document"], base64.b64decode(key["public_key"])
    )
    assert got is ok, reason


def test_minting_refuses_a_missing_proof() -> None:
    priv, _ = generate_ephemeral_ed25519_keypair()
    ledger = ObligationLedger(episode_id="ep-missing")
    ledger.add_obligation("save", "Save", target_system="https://records.example.test")
    ledger.mark_committed("save", _proof("post_save_screen", dict(COMPLETE)))
    ledger.finalize("done")
    ledger.obligations["save"].readback_proof = None
    with pytest.raises(ValueError):
        mint_receipt(ledger, "screen-save-v1", priv)


def test_a_malformed_screen_receipt_is_refused_not_raised() -> None:
    from openadapt_kernel.receipt_bridge import _validate_statement_consistency

    priv, pub = generate_ephemeral_ed25519_keypair()
    envelope = kernel_receipt_to_dsse_record(_complete_receipt(priv), priv, surface="dom")
    statement = json.loads(base64.b64decode(envelope["payload"]))
    odd = copy.deepcopy(statement)
    odd["predicate"]["evidence_scope"]["basis"] = ["post_save_screen"]
    _validate_statement_consistency(odd)  # no exception
    odd = copy.deepcopy(statement)
    odd["predicate"]["lines"][0]["not_checked"] = 7
    assert _validate_statement_consistency(odd) is not None
