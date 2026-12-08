"""One word per check, the same on every path.

Each shared case (``packages/types/tests/vectors/screen-check/cases.json``)
goes through the types ladder, Flow's run receipt block, the kernel's receipt
bridge and ``openadapt.wrap``'s receipt word. All four must give the same word
and basis, and every block must validate against ``openadapt_types``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

openadapt_types = pytest.importorskip("openadapt_types")
if not hasattr(
    pytest.importorskip("openadapt_types.check_level"), "ScreenCheck"
):  # the launcher's lock pins an openadapt-types from before the screen bases
    pytest.skip("openadapt-types predates post_save_screen", allow_module_level=True)
from openadapt_types.check_level import (  # noqa: E402
    CheckLevel,
    ScreenCheck,
    outcome_word,
    post_save_screen_basis,
)
from openadapt_types.evidence_scope import (  # noqa: E402
    build_evidence_scope,
    evidence_scope_problem,
)

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads(
    (ROOT / "packages/types/tests/vectors/screen-check/cases.json").read_text()
)["cases"]
T = "2026-11-30T12:00:00Z"


def _types_path(case):
    basis = post_save_screen_basis(ScreenCheck.from_mapping(case["check"]))
    return outcome_word(CheckLevel.from_label(case["level"]), basis), basis


def _flow_path(case):
    flow = pytest.importorskip("openadapt_flow.evidence_basis")
    scope = flow.evidence_scope_for_run(
        {
            "checked_how": case["level"],
            "minimum": "same_screen",
            "saves": [{"step_id": "save", "checked_how": case["level"]}],
        },
        "VERIFIED",
        read_back_at=T,
        screen_checks={"save": case["check"]},
    )
    assert evidence_scope_problem(scope) is None
    return scope["word"], scope.get("basis")


def _kernel_path(case):
    kernel = pytest.importorskip("openadapt_kernel")
    priv, pub = kernel.generate_ephemeral_ed25519_keypair()
    ledger = kernel.ObligationLedger(episode_id="ep-parity")
    ledger.add_obligation("save", "Save", target_system="https://records.example.test")
    complete = {
        "fields_intended": 1,
        "fields_read": 1,
        "fields_matched": 1,
        "left_edit_mode": True,
        "error_shown": False,
    }
    ledger.mark_committed(
        "save",
        kernel.ReadBackProof(
            channel="post_save_screen",
            url_or_locator="https://records.example.test/r/1",
            cited_substrings=["REC-1"],
            screen_check=complete,
        ),
    )
    ledger.finalize("done")
    receipt = kernel.mint_receipt(ledger, "parity-v1", priv)
    receipt.pop("sha256", None)
    ob = next(iter(receipt["payload"]["obligations"].values()))
    ob["proof"]["screen_check"] = case["check"]
    envelope = kernel.kernel_receipt_to_dsse_record(receipt, priv)
    ok, statement, reason = kernel.verify_unified_dsse_receipt(envelope, pub)
    assert ok, reason
    scope = statement["predicate"]["evidence_scope"]
    assert evidence_scope_problem(scope) is None
    return scope["word"], scope.get("basis")


def _wrap_path(case):
    pytest.importorskip("openadapt_flow.verify_run")
    from openadapt_flow.verify_run import receipt_sha256

    from openadapt.wrap_sdk import WrapOutcome, _build_receipt, wrap_receipt_word

    word, basis = _types_path(case)
    level = CheckLevel.from_label(case["level"])
    contract = {
        "schema_version": "test",
        "outcome": "verified",
        "evidence_scope": build_evidence_scope(
            level,
            basis=basis,
            read_back_at=T,
            screen_checks=[case["check"]] if basis else (),
        ),
    }
    receipt = _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how=case["level"],
        action="save",
        request_key="k",
        arguments_sha256="0" * 64,
        dispatched=True,
        contract_receipt_sha256=receipt_sha256(contract),
    )
    got = wrap_receipt_word(receipt, contract)
    return got, contract["evidence_scope"].get("basis") if got == "VERIFIED" else None


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_every_path_gives_the_same_word(case, monkeypatch) -> None:
    # The wrap path relays a Contract receipt's word. Here the Contract
    # receipt is a stand-in, so verify-run's own schema check is stubbed;
    # test_a_wrap_word_needs_a_valid_contract_receipt runs it for real.
    import openadapt_flow.verify_run as verify_run_mod

    monkeypatch.setattr(verify_run_mod, "receipt_problem", lambda receipt: None)
    expected = (case["word"], case["basis"])
    assert _types_path(case) == expected
    assert _flow_path(case) == expected
    assert _kernel_path(case) == expected
    assert _wrap_path(case) == expected


def test_a_wrap_check_alone_never_earns_a_basis() -> None:
    from openadapt.wrap_sdk import WrapOutcome, _build_receipt, wrap_receipt_word

    for how in ("same_screen", "reopened", "separate_session", "system_of_record"):
        receipt = _build_receipt(
            outcome=WrapOutcome.CONFIRMED,
            checked_how=how,
            action="save",
            request_key="k",
            arguments_sha256="0" * 64,
            dispatched=True,
        )
        # A declared checked_how is a claim, not evidence.
        assert wrap_receipt_word(receipt) == "RECORDED"
    # A contract receipt whose digest does not match earns nothing either.
    contract = {
        "evidence_scope": build_evidence_scope(
            CheckLevel.SYSTEM_OF_RECORD, basis="system_api", read_back_at=T
        )
    }
    receipt = _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how="system_of_record",
        action="save",
        request_key="k",
        arguments_sha256="0" * 64,
        dispatched=True,
        contract_receipt_sha256="f" * 64,
    )
    assert wrap_receipt_word(receipt, contract) == "RECORDED"


def test_verify_prints_the_check_and_labels_shown_as_older() -> None:
    from openadapt.receipt_verify import _check_line

    current = build_evidence_scope(
        CheckLevel.SAME_SCREEN,
        basis="post_save_screen",
        read_back_at=T,
        screen_checks=[CASES[0]["check"]],
    )
    assert (
        _check_line(current)
        == "Check: VERIFIED (level same_screen, basis post_save_screen)"
    )
    older = dict(
        build_evidence_scope(CheckLevel.SAME_SCREEN, read_back_at=T), word="SHOWN"
    )
    assert evidence_scope_problem(older) is None
    line = _check_line(older)
    assert line.startswith("Check: SHOWN (older format")


def test_a_wrap_word_needs_a_valid_contract_receipt() -> None:
    from openadapt_flow.verify_run import receipt_sha256

    from openadapt.wrap_sdk import WrapOutcome, _build_receipt, wrap_receipt_word

    # Not a verify-run receipt: verify-run's own checks refuse it.
    contract = {
        "schema_version": "test",
        "evidence_scope": build_evidence_scope(
            CheckLevel.SYSTEM_OF_RECORD, basis="system_api", read_back_at=T
        ),
    }
    receipt = _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how="system_of_record",
        action="save",
        request_key="k",
        arguments_sha256="0" * 64,
        dispatched=True,
        contract_receipt_sha256=receipt_sha256(contract),
    )
    assert wrap_receipt_word(receipt, contract) == "RECORDED"


def test_a_wrap_word_needs_an_intact_wrap_receipt(monkeypatch) -> None:
    import openadapt_flow.verify_run as verify_run_mod
    from openadapt_flow.verify_run import receipt_sha256

    from openadapt.wrap_sdk import WrapOutcome, _build_receipt, wrap_receipt_word

    monkeypatch.setattr(verify_run_mod, "receipt_problem", lambda receipt: None)
    contract = {
        "outcome": "verified",
        "evidence_scope": build_evidence_scope(
            CheckLevel.SYSTEM_OF_RECORD, basis="system_api", read_back_at=T
        ),
    }
    receipt = _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how="system_of_record",
        action="save",
        request_key="k",
        arguments_sha256="0" * 64,
        dispatched=True,
        contract_receipt_sha256=receipt_sha256(contract),
    )
    assert wrap_receipt_word(receipt, contract) == "VERIFIED"
    # Only the outcome and the contract digest: the wrap digest doesn't match.
    bare = {
        "outcome": "confirmed",
        "contract_receipt_sha256": receipt_sha256(contract),
    }
    assert wrap_receipt_word(bare, contract) == "RECORDED"
    edited = dict(receipt.to_dict(), action="other")
    assert wrap_receipt_word(edited, contract) == "RECORDED"
    # A verified rollback does not support a confirmed write.
    rollback = dict(contract, outcome="rolled_back_verified")
    rolled = _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how="system_of_record",
        action="save",
        request_key="k",
        arguments_sha256="0" * 64,
        dispatched=True,
        contract_receipt_sha256=receipt_sha256(rollback),
    )
    assert wrap_receipt_word(rolled, rollback) == "RECORDED"
    # A parent with another schema is not a wrap receipt.
    other = dict(receipt.to_dict(), schema="openadapt.wrap_receipt/v9")
    assert wrap_receipt_word(other, contract) == "RECORDED"


def test_the_launcher_names_the_same_older_word_as_types() -> None:
    # receipt_verify names SHOWN itself so it works with older openadapt-types.
    from openadapt_types.check_level import LEGACY_WORDS

    assert LEGACY_WORDS == frozenset({"SHOWN"})
