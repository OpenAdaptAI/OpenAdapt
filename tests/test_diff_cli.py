"""``openadapt diff`` on receipts from the code that really writes them.

The wrap receipts come from ``openadapt.wrap``. The filing receipts come from
``CrossAppTransferRunner`` in this checkout, driving a small synthetic target.
The signed run records are the shared vectors. None of them is typed in here.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

import openadapt
from openadapt import cli, diff_cli, diff_read
from openadapt import diff_card as dc
from openadapt.diff_receipt import write_comparison

ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "packages" / "types" / "tests" / "vectors" / "record-run-v1"
CHECKS_ONLY = "Saved values not compared (checks only)"


class Run:
    def __init__(self, code: int, output: str, out: Path) -> None:
        self.code, self.output = code, output
        report, cards = out / diff_cli.REPORT_NAME, out / diff_cli.CARDS_NAME
        self.report = report.read_text("utf-8") if report.exists() else ""
        self.cards = json.loads(cards.read_text("utf-8"))["cards"] if report else []
        self.text = output + self.report


@pytest.fixture
def diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Run]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)

    def call(*args: Any) -> Run:
        out = tmp_path / "out"
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir()
        (out / diff_cli.CARDS_NAME).write_text('{"cards": []}')
        argv = ["diff", *map(str, args), "--out-dir", str(out)]
        done = CliRunner().invoke(cli.main, argv)
        assert not done.exception or isinstance(done.exception, SystemExit)
        return Run(done.exit_code, done.output, out)

    return call


# --- openadapt.wrap -----------------------------------------------------------


def _wrapped(note: str = "A", *, ok: bool = True, **options: Any) -> Any:
    """The receipt of one real wrapped call."""

    def save(patient_id: str, note: str) -> dict[str, bool]:
        return {"saved": ok}

    options.setdefault("check", lambda out, *a, **k: out["saved"] is True)
    safe = openadapt.wrap(save, pinned={"patient_id": "PT-104"}, **options)
    try:
        safe(patient_id="PT-104", note=note)
    except openadapt.WrapVerificationError:
        assert not ok
    return safe.last_receipt


def _saved(folder: Path, receipt: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    receipt.save(folder / "receipt.json")
    return folder


def test_a_wrap_check_that_now_fails_is_a_regression(tmp_path: Path, diff: Any) -> None:
    good, bad = _wrapped(), _wrapped(ok=False)
    assert (good.outcome, bad.outcome) == ("confirmed", "refuted")
    run = diff(_saved(tmp_path / "b", good), _saved(tmp_path / "c", bad))
    assert run.code == 1
    assert "New regression" in run.report and "CONFIRMED -> REFUTED" in run.output
    assert "Still stopped | 0" in run.report
    assert [card["grade"] for card in run.cards] == ["fail"]
    assert diff(tmp_path / "b", tmp_path / "c", "--no-fail-on-regression").code == 0
    # The other way round, the run recovered.
    assert diff(tmp_path / "c", tmp_path / "b", "--allow-empty-baseline").code == 0
    # Left alone, a baseline that never passed is an error.
    assert diff(tmp_path / "c", tmp_path / "c").code == 2


def test_two_confirmed_wrap_runs_are_never_all_clear(tmp_path: Path, diff: Any) -> None:
    # A different note was written, and the check can't tell.
    before = _saved(tmp_path / "b", _wrapped("A"))
    run = diff(before, _saved(tmp_path / "c", _wrapped("B")))
    assert run.code == 0
    assert CHECKS_ONLY in run.output and CHECKS_ONLY in run.report
    assert "all clear" not in run.text.lower()


def test_a_wrap_receipt_nobody_checked_is_not_a_pass(tmp_path: Path, diff: Any) -> None:
    unchecked = _wrapped(check=None)
    assert unchecked.outcome == "unchecked"
    run = diff(_saved(tmp_path / "b", _wrapped()), _saved(tmp_path / "c", unchecked))
    assert run.code == 1 and "CONFIRMED -> UNCHECKED" in run.output


@pytest.mark.parametrize("word", ["refuted", "uncertain", "error", "blocked"])
def test_no_other_wrap_outcome_is_a_pass(word: str) -> None:
    receipt = {**_wrapped().to_dict(), "outcome": word}
    run = dc.parse_receipt(receipt, fallback_id="t", source="t.json")
    assert not dc.is_accepted(run, frozenset({"VERIFIED"}))


def test_a_new_wrap_outcome_is_refused_until_someone_maps_it() -> None:
    receipt = {**_wrapped().to_dict(), "outcome": "maybe"}
    with pytest.raises(ValueError, match="unknown wrap outcome"):
        dc.parse_receipt(receipt, fallback_id="t", source="t.json")


def test_a_wrap_pass_for_another_record_or_weaker_check_is_listed(
    tmp_path: Path, diff: Any
) -> None:
    base = _wrapped().to_dict()
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "receipt.json").write_text(json.dumps(base))
    for name, change in (
        ("who", {"identity": {"patient_id": "PT-999"}}),
        ("how", {"checked_how": "same_screen"}),
    ):
        other = tmp_path / name
        other.mkdir()
        (other / "receipt.json").write_text(json.dumps({**base, **change}))
        run = diff(folder, other)
        assert run.code == 1 and "PT-999" not in run.text, name


# --- write_comparison ---------------------------------------------------------


def test_a_readback_finds_the_change_the_check_missed(
    tmp_path: Path, diff: Any
) -> None:
    for side, note in (("b", "A"), ("same", "A"), ("c", "B")):
        for task in ("note-1", "note-2"):
            text = note if task == "note-1" else "A"
            write_comparison(
                tmp_path / side,
                task_id=task,
                receipt=_wrapped(text),
                readback=lambda text=text: {"note": text},
                app="MockMed",
                claim="Saved the note.",
            )
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 1 and "1 of 2 runs to review" in run.output
    assert "note: A -> B" in run.output and "note-1" in run.output
    assert "The caller's own reader supplied the saved values in 2 runs" in run.report
    (card,) = run.cards
    assert (card["app"], card["claim"]) == ("MockMed", "Saved the note.")
    assert "note: was A, now B" in card["record"]

    run = diff(tmp_path / "b", tmp_path / "same")
    assert run.code == 0 and "All clear" in run.report
    assert CHECKS_ONLY not in run.text


def test_the_receipt_is_kept_as_it_was_written(tmp_path: Path) -> None:
    receipt = _wrapped()
    original = receipt.save(tmp_path / "receipt.json")
    raw = original.read_bytes()
    path = write_comparison(tmp_path / "o", task_id=7, receipt=original)
    assert original.read_bytes() == raw
    body = json.loads(path.read_text("utf-8"))
    assert body["receipt"] == receipt.to_dict()
    assert openadapt.WrapReceipt(
        **{k: v for k, v in body["receipt"].items() if k != "signed"}
    ).verify(allow_digest_only=True)
    assert body["source"]["receipt_format"] == diff_read.WRAP_SCHEMA
    assert len(body["source"]["receipt_sha256"]) == 64
    assert "save_count" not in body and "reopened_record" not in body
    assert "agent_claim" not in body

    counted = write_comparison(
        tmp_path / "o", task_id=8, receipt=receipt, readback=[{"id": 1}], save_count=1
    )
    source = json.loads(counted.read_text("utf-8"))["source"]
    assert source["reopened_record"] == source["save_count"] == "supplied by the caller"


def test_two_calls_are_never_reported_as_two_saves(tmp_path: Path) -> None:
    safe = openadapt.wrap(lambda n: {"ok": True}, check=lambda out, *a, **k: True)
    safe(1)
    safe(2)
    path = write_comparison(tmp_path, task_id="t", receipt=safe.last_receipt)
    assert "save_count" not in json.loads(path.read_text("utf-8"))


def test_a_task_id_is_used_once_per_folder(tmp_path: Path) -> None:
    receipt = _wrapped()
    first = write_comparison(tmp_path / "a", task_id="Note 1", receipt=receipt)
    before = first.read_bytes()
    with pytest.raises(ValueError, match="already in"):
        write_comparison(tmp_path / "a", task_id=" Note 1 ", receipt=receipt)
    assert first.read_bytes() == before
    # These two would share a file name if it were made from the words alone.
    write_comparison(tmp_path / "a", task_id="note-1", receipt=receipt)
    write_comparison(tmp_path / "b", task_id="Note 1", receipt=receipt)
    assert len(dc.load_receipts(str(tmp_path / "a"), "candidate").receipts) == 2


def test_what_write_comparison_refuses(tmp_path: Path) -> None:
    good = _wrapped()
    altered = {**good.to_dict(), "outcome": "confirmed", "reason": "edited"}
    for error, options in (
        (ValueError, {}),
        (ValueError, {"receipt": altered}),
        (ValueError, {"receipt": b"{"}),
        (ValueError, {"receipt": {"note": "no outcome"}}),
        (ValueError, {"receipt": good, "readback": {}}),
        (ValueError, {"receipt": good, "readback": lambda: None}),
        (ValueError, {"receipt": good, "readback": {"a": float("nan")}}),
        (ValueError, {"receipt": good, "save_count": -1}),
        (TypeError, {"receipt": good, "save_count": True}),
        (TypeError, {"receipt": good, "readback": 3}),
        (TypeError, {"receipt": 3}),
    ):
        with pytest.raises(error):
            write_comparison(tmp_path / "o", task_id="t", **options)
    with pytest.raises(ValueError):
        write_comparison(tmp_path / "o", task_id=" ", receipt=good)
    assert not list(tmp_path.rglob("*.json"))


def test_a_readback_alone_only_passes_against_another(
    tmp_path: Path, diff: Any
) -> None:
    def write(side: str, total: int, **options: Any) -> Path:
        folder = tmp_path / side
        write_comparison(folder, task_id="t", readback={"total": total}, **options)
        return folder

    base = write("base", 5)
    assert diff(base, write("same", 5)).code == 0
    assert diff(base, write("other", 6)).code == 1
    assert diff(base, write("gave-up", 5, claim=False)).code == 1
    # Nothing graded it, so it is no pass on its own or after a real check.
    assert diff("--candidate", base).code == 1
    graded = write("graded", 5, receipt=_wrapped())
    assert diff(graded, base).code == 1


def test_a_contract_receipt_must_be_the_one_named(tmp_path: Path) -> None:
    pytest.importorskip("openadapt_flow.verify_run")
    with pytest.raises(ValueError, match="not the one"):
        write_comparison(
            tmp_path,
            task_id="t",
            receipt=_wrapped(),
            contract_receipt={"outcome": "verified"},
        )
    path = write_comparison(
        tmp_path, task_id="t", contract_receipt={"outcome": "verified"}
    )
    assert json.loads(path.read_text("utf-8"))["receipt"] == {"outcome": "verified"}


# --- Cross-app filing ---------------------------------------------------------

# Runs CrossAppTransferRunner from this checkout, whatever Flow is installed.
FILING = r"""
import sys
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from openadapt_flow.cross_app_transfer import (
    AuthorityTier, ClickApprovalToken, CrossAppTransferPlan, CrossAppTransferRunner,
    EntityIdentity, FilingReadback, SourceArtifact, TargetFilingSpec,
)

NOW = datetime(2026, 5, 12, 10, tzinfo=timezone.utc)
DATA = b"synthetic report"
DIGEST = sha256(DATA).hexdigest()

def entity(primary="00042197"):
    return EntityIdentity(primary_id=primary, display_name="Doe, Jane",
        source_surface="desktop", captured_at_utc=NOW, banner_sha256=DIGEST)

class Target:
    def __init__(self, primary): self.active, self.status = entity(primary), None
    def read_active_entity(self, spec): return self.active
    def fill_form(self, plan, content): self.content = content; return True
    def save_draft(self): self.status = "draft"; return True
    def commit_final(self): self.status = "final"; return True

def file(name, tier, native=True, allow=True, primary="00042197", lost=False):
    target, approver = Target(primary), Ed25519PrivateKey.generate()
    plan = CrossAppTransferPlan(
        artifact=SourceArtifact(artifact_id="a", artifact_kind="pdf",
            content_sha256=DIGEST, byte_size=len(DATA), captured_at_utc=NOW,
            max_age_seconds=60, source_app="Viewer", source_entity=entity()),
        filing_spec=TargetFilingSpec(target_app="EMR", target_surface="browser",
            authority_tier=tier, supports_native_draft=native))
    def reopen(active, digest, spec):
        if lost: return None
        return FilingReadback(entity=active, status=target.status,
            artifact_sha256=sha256(target.content).hexdigest())
    out = Path(sys.argv[1]) / name
    out.mkdir(parents=True)
    runner = CrossAppTransferRunner(target=target,
        receipt_key=Ed25519PrivateKey.generate(), reopen_verifier=reopen,
        approval_key=approver.public_key(), used_approvals=out / "spent",
        policy_allow_commit_final=allow, clock=lambda: NOW)
    receipt = runner.run(plan, DATA, request_approval=lambda p:
        ClickApprovalToken.issue(p, NOW + timedelta(seconds=30), approver))
    (out / "receipt.json").write_text(receipt.to_json())

DRAFT, FINAL = AuthorityTier.STAGE_DRAFT, AuthorityTier.COMMIT_FINAL
file("draft", DRAFT)
file("form", DRAFT, native=False)
file("final", FINAL)
file("policy", FINAL, allow=False)
file("wrong", FINAL, primary="00042179")
file("lost", DRAFT, lost=True)
file("read", AuthorityTier.READ_ONLY)
"""


@pytest.fixture(scope="module")
def filings(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("filings")
    source = [ROOT / "packages" / "flow", ROOT / "packages" / "types"]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, source))}
    done = subprocess.run(
        [sys.executable, "-c", FILING, str(folder)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return folder


def _filing(folder: Path, name: str) -> dict[str, Any]:
    return json.loads((folder / name / "receipt.json").read_text("utf-8"))


def test_the_filing_receipts_are_what_the_runner_writes(filings: Path) -> None:
    found = {
        name: tuple(
            _filing(filings, name)[k] for k in ("status", "authority_tier", "readback")
        )
        for name in ("draft", "form", "final", "policy", "wrong", "lost", "read")
    }
    staged, final = "staged_pending_human_sign", "commit_final"
    assert found == {
        "draft": (staged, "stage_draft", "matched"),
        "form": (staged, "stage_draft", "not_attempted"),
        "final": ("committed_final", final, "matched"),
        "policy": ("blocked_policy", final, "not_attempted"),
        "wrong": ("blocked_entity_mismatch", final, "not_attempted"),
        "lost": ("failed_readback", "stage_draft", "unavailable"),
        "read": ("read_only", "read_only", "not_attempted"),
    }


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        ("draft", "draft", 0),
        ("final", "final", 0),
        # Both say "staged", but only one was saved and reopened.
        ("draft", "form", 1),
        ("draft", "lost", 1),
        ("final", "policy", 1),
        ("final", "wrong", 1),
        ("draft", "read", 1),
        # A draft and a final filing are not the same result, in either direction.
        ("final", "draft", 1),
        ("draft", "final", 1),
        # A form nobody saved is no baseline to compare with.
        ("form", "form", 2),
    ],
)
def test_filing_results_are_kept_apart(
    filings: Path, diff: Any, before: str, after: str, code: int
) -> None:
    run = diff(filings / before, filings / after)
    assert run.code == code, run.text
    assert "all clear" not in run.text.lower()
    if code == 0:
        assert CHECKS_ONLY in run.output


def test_a_filing_shows_its_readback_and_tier(filings: Path, diff: Any) -> None:
    run = diff(filings / "draft", filings / "form")
    staged = "STAGED_PENDING_HUMAN_SIGN"
    assert f"{staged} (MATCHED) -> {staged} (NOT_ATTEMPTED)" in run.output
    run = diff(filings / "final", filings / "draft")
    assert "authority tier: commit_final -> stage_draft" in run.output


def test_a_refused_filing_fails_and_an_unknown_status_is_an_error(
    filings: Path, tmp_path: Path, diff: Any
) -> None:
    final = _filing(filings, "final")
    for status, code in (("refused_policy", 1), ("filed_somewhere", 2)):
        folder = tmp_path / status
        folder.mkdir()
        body = {**final, "status": status, "readback": "not_attempted"}
        (folder / "receipt.json").write_text(json.dumps(body))
        assert diff(filings / "final", folder).code == code


def test_a_signed_filing_stays_verifiable_inside_a_comparison(
    filings: Path, tmp_path: Path, diff: Any
) -> None:
    raw = (filings / "draft" / "receipt.json").read_bytes()
    for side, room in (("b", "4"), ("c", "5")):
        path = write_comparison(
            tmp_path / side, task_id="t", receipt=raw, readback={"room": room}
        )
        kept = json.loads(path.read_text("utf-8"))["receipt"]
        packed = json.dumps(kept, sort_keys=True, separators=(",", ":"))
        assert packed.encode() == raw
    assert "room: 4 -> 5" in diff(tmp_path / "b", tmp_path / "c").output


# --- Signed run records -------------------------------------------------------


def test_signed_run_records(tmp_path: Path, diff: Any) -> None:
    for name in ("valid", "valid-stopped"):
        document = json.loads((VECTORS / f"{name}.json").read_text("utf-8"))["document"]
        (tmp_path / name).mkdir()
        (tmp_path / name / "receipt.json").write_text(json.dumps(document))
    same = diff(tmp_path / "valid", tmp_path / "valid")
    assert same.code == 0 and CHECKS_ONLY in same.output
    assert "all clear" not in same.text.lower()
    stopped = diff(tmp_path / "valid", tmp_path / "valid-stopped")
    assert stopped.code == 1 and "VERIFIED -> STOPPED" in stopped.output


# --- What a comparison must never hide ----------------------------------------


def _blocked(supplied: str = "PT-999", **options: Any) -> Any:
    """The receipt of a real call that the operator's pin stopped."""
    ran: list[str] = []
    safe = openadapt.wrap(
        lambda patient_id, note: ran.append(patient_id),
        pinned={"patient_id": "PT-104"},
        check=lambda out, *a, **k: True,
        **options,
    )
    with pytest.raises(openadapt.WrapBlockedError):
        safe(patient_id=supplied, note="A")
    assert not ran and safe.last_receipt.outcome == "blocked"
    return safe.last_receipt


@pytest.mark.parametrize("added", [False, True], ids=["receipt", "comparison"])
def test_a_blocked_call_never_shows_the_values_that_differed(
    tmp_path: Path, diff: Any, added: bool
) -> None:
    blocked = _blocked()
    # The receipt itself does hold both, so this is worth testing.
    assert "PT-104" in blocked.reason and "PT-999" in blocked.reason
    if added:
        for side, receipt in (("b", _wrapped()), ("c", blocked)):
            write_comparison(tmp_path / side, task_id="note", receipt=receipt)
    else:
        _saved(tmp_path / "b", _wrapped())
        _saved(tmp_path / "c", blocked)
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 1 and "CONFIRMED -> BLOCKED" in run.output
    (card,) = run.cards
    for text in (run.output, run.report, json.dumps(card)):
        assert "104" not in text and "999" not in text
    why = "Reason: a value did not match the one the operator pinned"
    assert why in run.report and why in card["record"]
    assert card["scrubbed"] is True
    # Read on its own, the blocked run says as little.
    alone = diff("--candidate", tmp_path / "c")
    assert "104" not in alone.text and "999" not in alone.text


@pytest.mark.parametrize("key", ["record", "case", "visit"])
def test_no_identity_value_is_shown_whatever_its_name(
    tmp_path: Path, diff: Any, key: str
) -> None:
    for side, value in (("b", "PT-104"), ("c", "PT-999")):
        safe = openadapt.wrap(
            lambda note: {"saved": True},
            pinned={key: value},
            check=lambda out, *a, **k: True,
        )
        safe(note="A")
        assert safe.last_receipt.outcome == "confirmed"
        _saved(tmp_path / side, safe.last_receipt)
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 1 and "identity" in run.output
    (card,) = run.cards
    assert not re.search("104|999", run.text + json.dumps(card))
    assert card["scrubbed"] is True


@pytest.mark.parametrize("word", ["refuted", "uncertain", "blocked", "unchecked"])
def test_no_wrap_reason_is_quoted(word: str) -> None:
    # An exception message or a request key can hold a value as well.
    reason = "action raised KeyError: Ann Lee 104"
    receipt = {**_wrapped().to_dict(), "outcome": word, "reason": reason}
    run = diff_read.parse_receipt(receipt, fallback_id="t", source="t.json")
    shown = diff_read.show_reason(run)
    assert shown and "Ann" not in shown and "104" not in shown
    assert "redacted" not in shown and run.reason_hidden


def test_values_are_cut_out_of_any_other_reason(tmp_path: Path, diff: Any) -> None:
    for side, extra in (
        ("b", {"outcome": "VERIFIED"}),
        (
            "c",
            {
                "outcome": "STOPPED",
                "reason": "patient PT-104 didn't match 'Ann O'Neil' or \"Bo\"",
            },
        ),
    ):
        (tmp_path / side).mkdir()
        (tmp_path / side / "r.json").write_text(json.dumps({"task_id": "t", **extra}))
    run = diff(tmp_path / "b", tmp_path / "c")
    (card,) = run.cards
    for text in (run.report, card["record"]):
        assert "didn't match" in text
        assert not re.search(r"104|Ann|Neil|Bo\b", text)
    assert card["scrubbed"] is True


def _compared(folder: Path, receipt: dict[str, Any], **options: Any) -> Path:
    write_comparison(
        folder, task_id="t", receipt={"outcome": "VERIFIED", **receipt}, **options
    )
    return folder


def test_a_readback_never_hides_what_the_producer_recorded(
    tmp_path: Path, diff: Any
) -> None:
    room = {"readback": {"room": "4"}}
    before = _compared(tmp_path / "b", {"persisted_state": {"total": 5}}, **room)
    after = _compared(tmp_path / "c", {"persisted_state": {"total": 6}}, **room)
    run = diff(before, after)
    assert run.code == 1 and "total: 5 -> 6" in run.output
    assert "All clear" not in run.report
    same = diff(before, before)
    assert same.code == 0 and "All clear" in same.report
    # The same field name in both places is two values, not one.
    first = _compared(
        tmp_path / "d", {"persisted_state": {"total": 5}}, readback={"total": 5}
    )
    second = _compared(
        tmp_path / "e", {"persisted_state": {"total": 5}}, readback={"total": 7}
    )
    run = diff(first, second)
    assert run.code == 1 and "caller readback total: 5 -> 7" in run.output
    # Losing either one fails too.
    bare = _compared(tmp_path / "f", {"persisted_state": {"total": 5}})
    lost = diff(first, bare)
    assert lost.code == 1 and "no longer recorded" in lost.output
    assert diff(before, _compared(tmp_path / "g", {}, **room)).code == 1


def test_a_private_field_is_hidden_in_both_places(tmp_path: Path, diff: Any) -> None:
    for side, name in (("b", "Ann"), ("c", "Bea")):
        _compared(
            tmp_path / side,
            {"persisted_state": {"patient_name": name}},
            readback={"patient_name": name},
        )
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 1
    assert not re.search("Ann|Bea", run.text + json.dumps(run.cards))


def test_a_save_count_that_contradicts_the_receipt_is_refused(
    tmp_path: Path, diff: Any
) -> None:
    before = _compared(tmp_path / "b", {"save_count": 1}, save_count=1)
    with pytest.raises(ValueError, match="save_count"):
        _compared(tmp_path / "c", {"save_count": 2}, save_count=1)
    assert not (tmp_path / "c").exists()
    # A file that write_comparison didn't write is refused as well.
    (path,) = before.glob("*.json")
    body = json.loads(path.read_text("utf-8"))
    body["receipt"]["save_count"] = 2
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "t.json").write_text(json.dumps(body))
    assert diff(before, tmp_path / "c").code == 2
    # The caller's count doesn't stand in for one the receipt no longer has.
    lost = diff(before, _compared(tmp_path / "e", {}, save_count=1))
    assert lost.code == 1 and "no longer holds a save count" in lost.output
    # With no count from the caller, the producer's own count is compared.
    after = _compared(tmp_path / "d", {"save_count": 2})
    run = diff(before, after)
    assert run.code == 1 and "Duplicate save" in run.output


def test_two_producer_counts_that_disagree_are_refused(
    tmp_path: Path, diff: Any
) -> None:
    both = {"commit_count": 1, "save_count": 1}
    readback = {"readback": {"room": "4"}}
    before = _compared(tmp_path / "b", both, save_count=1, **readback)
    assert diff(before, before).code == 0
    for counts in ({"save_count": 0}, {"commit_count": 0}):
        for options in ({}, {"save_count": 1}):
            with pytest.raises(ValueError, match="save counts disagree"):
                _compared(tmp_path / "c", {**both, **counts}, **options, **readback)
    assert not (tmp_path / "c").exists()
    # Nor is such a file read when something else wrote it, alone or held.
    (path,) = before.glob("*.json")
    body = json.loads(path.read_text("utf-8"))
    body["receipt"]["save_count"] = 0
    for name, document in (("held", body), ("alone", body["receipt"])):
        (tmp_path / name).mkdir()
        (tmp_path / name / path.name).write_text(json.dumps(document))
        run = diff(before, tmp_path / name)
        assert run.code == 2, name
        assert "commit_count is 1 but save_count is 0" in run.output


def _confirmed(name: str, outcome: str = "VERIFIED", **change: Any) -> dict[str, Any]:
    """A shared vector, with its outcome or its confirmation changed if asked."""
    raw = (VECTORS / f"confirmation-{name}.json").read_text("utf-8")
    document = json.loads(raw)["document"]
    if outcome == "VERIFIED" and not change:
        return document
    statement = json.loads(base64.b64decode(document["payload"]))
    predicate = statement["predicate"]
    predicate["outcome"] = outcome
    predicate["confirmations"][0].update(change)
    if change.get("state", "") is None:
        del predicate["confirmations"]
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return {**document, "payload": payload}


GOOD, WRONG = "recorded-as-intended", "recorded-differently"


@pytest.mark.parametrize("readback", [None, {"room": "4"}], ids=["alone", "readback"])
@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        (_confirmed(GOOD), _confirmed(GOOD), 0),
        (_confirmed(GOOD), _confirmed(WRONG), 1),
        (_confirmed(GOOD), _confirmed("sent"), 1),
        (_confirmed(GOOD), _confirmed("acknowledged"), 1),
        (_confirmed("acknowledged"), _confirmed("sent"), 1),
        (_confirmed(GOOD), _confirmed(GOOD, state=None), 1),
        (_confirmed(WRONG), _confirmed(WRONG, differing_count=2), 1),
        # A recovery doesn't excuse a weaker confirmation, or a wrong record.
        (_confirmed(GOOD, "STOPPED"), _confirmed(WRONG), 1),
        (_confirmed(GOOD, "STOPPED"), _confirmed("sent"), 1),
        (_confirmed(GOOD, "STOPPED"), _confirmed(GOOD, state=None), 1),
        (_confirmed(GOOD, "STOPPED", state=None), _confirmed(WRONG), 1),
        # It may well come with a better one.
        (_confirmed("sent", "STOPPED"), _confirmed(GOOD), 0),
        (_confirmed(GOOD, "STOPPED", state=None), _confirmed(GOOD), 0),
        # A run that stays stopped is compared too.
        (_confirmed(GOOD, "STOPPED"), _confirmed(WRONG, "STOPPED"), 1),
    ],
)
def test_a_worse_confirmation_always_fails(
    tmp_path: Path,
    diff: Any,
    before: dict[str, Any],
    after: dict[str, Any],
    code: int,
    readback: Any,
) -> None:
    for side, receipt in (("b", before), ("c", after)):
        write_comparison(
            tmp_path / side, task_id="t", receipt=receipt, readback=readback
        )
    run = diff(tmp_path / "b", tmp_path / "c", "--allow-empty-baseline")
    assert run.code == code, run.text
    if code:
        assert "All clear" not in run.report
        assert "confirmation 1 (step 4)" in run.output


def _steps(outcome: str, *found: tuple[Any, ...]) -> dict[str, Any]:
    """A vector with one confirmation for each (step, state, system)."""
    document = _confirmed(GOOD)
    statement = json.loads(base64.b64decode(document["payload"]))
    predicate = statement["predicate"]
    (pattern,) = predicate["confirmations"]
    predicate["outcome"] = outcome
    predicate["confirmations"] = [
        {
            **pattern,
            "for_step": step,
            "state": state,
            "strength": diff_read._CONFIRMATIONS[state],
            "differing_count": int(state == "recorded_differently"),
            "system_kind": system[0] if system else "ehr",
        }
        for step, state, *system in found
    ]
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return {**document, "payload": payload}


INTENDED, DIFFERENT = "recorded_as_intended", "recorded_differently"
WEAKER, MISSING = "weaker than before (step 4)", "is missing (step 4)"
DIFFERS = "record differs (step 4)"


@pytest.mark.parametrize(
    ("before", "after", "note"),
    [
        # A new confirmation on another step hides nothing, wherever it is listed.
        ([(4, INTENDED)], [(2, INTENDED), (4, "sent")], WEAKER),
        ([(4, INTENDED)], [(4, "sent"), (2, INTENDED)], WEAKER),
        ([(4, INTENDED)], [(2, INTENDED)], MISSING),
        ([(4, INTENDED)], [(2, INTENDED), (4, INTENDED)], None),
        ([(2, "sent"), (4, INTENDED)], [(4, INTENDED), (2, "sent")], None),
        # A wrong record that stays wrong shows no change, and is still wrong.
        ([(4, DIFFERENT)], [(4, DIFFERENT)], DIFFERS),
        ([(4, DIFFERENT)], [(2, INTENDED), (4, DIFFERENT)], DIFFERS),
        ([(4, DIFFERENT)], [], MISSING),
        # Only a read-back can say that it was put right.
        ([(4, DIFFERENT)], [(4, "sent")], WEAKER),
        ([(4, DIFFERENT)], [(4, INTENDED)], None),
        # One step can have a confirmation from each of two systems, or two alike.
        (
            [(4, INTENDED, "ehr"), (4, "sent", "email")],
            [(4, "sent", "ehr"), (4, INTENDED, "email")],
            WEAKER,
        ),
        ([(4, INTENDED)], [(4, INTENDED), (4, "sent")], WEAKER),
        ([(None, INTENDED)], [(4, INTENDED), (None, "sent")], "before (no step)"),
    ],
)
def test_a_recovery_is_checked_step_by_step(
    tmp_path: Path, diff: Any, before: Any, after: Any, note: str | None
) -> None:
    for side, receipt in (
        ("b", _steps("STOPPED", *before)),
        ("c", _steps("VERIFIED", *after)),
    ):
        write_comparison(tmp_path / side, task_id="t", receipt=receipt)
        write_comparison(tmp_path / side, task_id="same", receipt=_confirmed(GOOD))
    run = diff(tmp_path / "b", tmp_path / "c")
    if note is None:
        assert run.code == 0, run.text
        assert "Now passes" in run.report
    else:
        assert run.code == 1, run.text
        assert note in run.output and note in run.report.replace("\\", "")
        assert "| Now passes" not in run.report.split("| Run |")[-1]


def test_the_order_of_confirmations_is_not_a_change(tmp_path: Path, diff: Any) -> None:
    pair = [(2, "sent"), (4, INTENDED), (4, "sent", "email")]
    for side, found in (("b", pair), ("c", pair[::-1])):
        receipt = _steps("VERIFIED", *found)
        write_comparison(tmp_path / side, task_id="t", receipt=receipt)
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 0 and "0 of 1 runs to review" in run.output


def test_the_report_says_how_an_email_confirmation_got_worse(
    tmp_path: Path, diff: Any
) -> None:
    for side, state in (("b", INTENDED), ("c", "sent")):
        receipt = _steps("VERIFIED", (4, state, "email"))
        write_comparison(tmp_path / side, task_id="t", receipt=receipt)
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 1
    assert "confirmation 1 (step 4) strength: read_back -> none" in run.output
    assert "(redacted)" not in run.output and "email" not in run.output


@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("new", ["bank", "phone"])  # Sorted before and after email.
def test_a_new_confirmation_is_not_shown_as_a_change_to_another(
    tmp_path: Path, diff: Any, new: str, flip: bool
) -> None:
    kept, added = (4, INTENDED, "email"), (4, "sent", new)
    found = [added, kept] if flip else [kept, added]
    for side, receipt in (
        ("b", _steps("STOPPED", kept)),
        ("c", _steps("VERIFIED", *found)),
    ):
        write_comparison(tmp_path / side, task_id="t", receipt=receipt)
        write_comparison(tmp_path / side, task_id="same", receipt=_confirmed(GOOD))
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 0, run.text
    number = 1 if new < "email" else 2
    label = f"confirmation {number} (step 4)"
    assert f"{label} system: not present -> {new}" in run.output
    assert f"{label} state: not present -> sent" in run.output
    assert f"confirmation {3 - number} (step 4)" not in run.text
    for unchanged in ("email", INTENDED, "strength: read_back", "(redacted)"):
        assert unchanged not in run.text.replace("\\", "")


def test_the_shared_confirmation_vectors_as_plain_files(
    tmp_path: Path, diff: Any
) -> None:
    for name in (GOOD, WRONG, "sent"):
        (tmp_path / f"{name}.json").write_text(json.dumps(_confirmed(name)))
    run = diff(tmp_path / f"{GOOD}.json", tmp_path / f"{WRONG}.json")
    assert run.code == 1
    assert "state: recorded_as_intended -> recorded_differently" in run.output
    assert "differing fields: 0 -> 1" in run.output
    run = diff(tmp_path / f"{GOOD}.json", tmp_path / "sent.json")
    assert run.code == 1 and "strength: read_back -> none" in run.output


@pytest.mark.parametrize(
    "change",
    [
        {"state": "probably"},
        {"differing_count": 1},
        {"differing_count": True},
        {"strength": "none"},
        {"for_step": True},
        {"for_step": "4"},
        {"system_kind": None},
    ],
)
def test_a_confirmation_that_makes_no_sense_is_an_error(change: Any) -> None:
    with pytest.raises(ValueError, match="confirmation"):
        diff_read.parse_receipt(_confirmed(GOOD, **change), fallback_id="t", source="t")


@pytest.mark.parametrize("make", [lambda: _wrapped(ok=False), _blocked])
def test_a_producers_no_is_never_an_accepted_outcome(
    tmp_path: Path, diff: Any, make: Callable[[], Any]
) -> None:
    receipt = make()
    named = f"--accepted-outcomes=VERIFIED,{receipt.outcome.upper()}"
    base, bad = _saved(tmp_path / "b", _wrapped()), _saved(tmp_path / "c", receipt)
    assert diff("--candidate", bad, named).code == 1
    assert diff(base, bad, named).code == 1
    # Nor is it a baseline to compare with.
    assert diff(bad, bad, named).code == 2


def test_a_refused_filing_is_never_an_accepted_outcome(
    filings: Path, diff: Any
) -> None:
    named = "--accepted-outcomes=BLOCKED_POLICY"
    assert diff("--candidate", filings / "policy", named).code == 1


def test_an_operator_pin_and_a_callers_value_are_not_the_same_pass(
    tmp_path: Path, diff: Any
) -> None:
    pinned = _wrapped()
    safe = openadapt.wrap(
        lambda patient_id, note: {"saved": True},
        identity_keys=["patient_id"],
        check=lambda out, *a, **k: True,
    )
    safe(patient_id="PT-104", note="A")
    given = safe.last_receipt
    assert dict(pinned.identity) == dict(given.identity)
    assert given.outcome == pinned.outcome and given.checked_how == pinned.checked_how
    run = diff(_saved(tmp_path / "b", pinned), _saved(tmp_path / "c", given))
    assert run.code == 1
    assert "identity value 1 set by: operator -> caller" in run.output
    assert "PT-104" not in run.text


def test_write_comparison_refuses_a_folder_that_would_not_be_read(
    tmp_path: Path, diff: Any
) -> None:
    good, bad = _wrapped(), _wrapped(ok=False)
    for name in ("receipt.json", "receipt.card.json"):
        folder = tmp_path / name.replace(".", "-")
        folder.mkdir()
        good.save(folder / name)
        with pytest.raises(ValueError, match=re.escape(name)):
            write_comparison(folder, task_id="t", receipt=bad)
        assert [p.name for p in folder.iterdir()] == [name]
    # The other way round, the receipt arrives second. The comparison says so.
    for side, receipt in (("b", good), ("c", bad)):
        write_comparison(tmp_path / side, task_id="t", receipt=receipt)
        good.save(tmp_path / side / "receipt.json")
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 2 and "would not be read" in run.output


CONSTANTS = ("NaN", "Infinity", "-Infinity")


@pytest.mark.parametrize(
    "how", ["escaped", "large", "repeated key", "cut short", *CONSTANTS]
)
def test_no_comparison_hides_beside_a_receipt(
    tmp_path: Path, diff: Any, how: str
) -> None:
    good = _wrapped()
    for side, receipt in (("b", good), ("c", _wrapped(ok=False))):
        path = write_comparison(tmp_path / side, task_id="t", receipt=receipt)
        text = path.read_text("utf-8")
        name = f'"{diff_read.COMPARISON_SCHEMA}"'
        assert text.count(name) == 1
        if how == "escaped":
            text = text.replace(name, name.replace("/", "\\/"))
        elif how == "large":
            text += " " * dc.MAX_FILE_BYTES
        elif how == "repeated key":
            text = text.replace(name, f'{name}, "schema": "other"')
        elif how in CONSTANTS:
            text = text.replace(name, how)
        else:
            text = text[:-20]
        path.write_text(text, encoding="utf-8")
    if how == "escaped":  # It is still a comparison like any other.
        assert diff(tmp_path / "b", tmp_path / "c").code == 1
    for side in ("b", "c"):
        good.save(tmp_path / side / "receipt.json")
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 2, run.text
    assert "in a run folder" in run.output and "All clear" not in run.text


@pytest.mark.parametrize("key", ["outcome", "schema"])
@pytest.mark.parametrize("value", CONSTANTS)
def test_a_file_beside_a_receipt_may_not_hold_a_non_json_number(
    tmp_path: Path, diff: Any, key: str, value: str
) -> None:
    receipt = {"task_id": "t", "outcome": "VERIFIED", "persisted_state": {"a": 1}}
    for side in ("b", "c"):
        (tmp_path / side).mkdir()
        (tmp_path / side / "receipt.json").write_text(json.dumps(receipt))
    assert diff(tmp_path / "b", tmp_path / "c").code == 0
    (tmp_path / "c" / "other.json").write_text(f'{{"{key}": {value}}}')
    run = diff(tmp_path / "b", tmp_path / "c")
    assert run.code == 2, run.text
    assert "is not valid JSON" in run.output and "All clear" not in run.text


def test_write_comparison_never_writes_a_file_too_large_to_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two bytes for each letter: the limit is on the file, not on its characters.
    with pytest.raises(ValueError, match="larger than 5 MB"):
        big = {"note": "\u00e9" * (dc.MAX_FILE_BYTES // 2)}
        write_comparison(tmp_path / "o", task_id="t", receipt=_wrapped(), readback=big)
    assert not (tmp_path / "o").exists()
    # A file of exactly the limit can be written and read. One byte more can't.
    receipt = _wrapped()
    size = write_comparison(tmp_path / "a", task_id="t", receipt=receipt).stat().st_size
    for module in ("openadapt.diff_receipt", "openadapt.diff_card"):
        monkeypatch.setattr(f"{module}.MAX_FILE_BYTES", size)
    write_comparison(tmp_path / "b", task_id="t", receipt=receipt)
    assert len(dc.load_receipts(str(tmp_path / "b"), "candidate").receipts) == 1
    monkeypatch.setattr("openadapt.diff_receipt.MAX_FILE_BYTES", size - 1)
    with pytest.raises(ValueError, match="larger than"):
        write_comparison(tmp_path / "c", task_id="t", receipt=receipt)


def test_a_task_id_is_found_under_any_file_name(tmp_path: Path) -> None:
    receipt = _wrapped()
    first = write_comparison(tmp_path, task_id="note-1", receipt=receipt)
    renamed = first.rename(tmp_path / "old.json")
    with pytest.raises(ValueError, match="already in"):
        write_comparison(tmp_path, task_id="note-1", receipt=receipt)
    # A receipt with no ID of its own goes by its file name.
    (tmp_path / "plain.json").write_text('{"outcome": "VERIFIED"}')
    with pytest.raises(ValueError, match="already in"):
        write_comparison(tmp_path, task_id="plain", receipt=receipt)
    assert {p.name for p in tmp_path.iterdir()} == {renamed.name, "plain.json"}
    # A file that can't be read is the comparison's error to report.
    (tmp_path / "broken.json").write_text("{")
    write_comparison(tmp_path, task_id="note-2", receipt=receipt)
    with pytest.raises(dc.DiffCardError, match="broken.json"):
        dc.load_receipts(str(tmp_path), "candidate")


# --- The demo -----------------------------------------------------------------


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the demo opened a connection")

    monkeypatch.setenv("OPENADAPT_TELEMETRY", "0")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.mark.usefixtures("no_network")
def test_the_demo_reproduces_the_published_result(tmp_path: Path, diff: Any) -> None:
    started = time.monotonic()
    run = diff("--demo")
    assert time.monotonic() - started < 2
    assert run.code == 0, run.output
    assert "| Runs compared | 32 |" in run.report
    assert "| Accepted and unchanged | 28 |" in run.report
    assert "| New regressions | 4 |" in run.report
    for topic in (
        "Lemon Herb Salmon",
        "Charred Corn Chowder",
        "Spinach Mushroom Risotto",
        "Logged courier pickup window",
    ):
        assert topic in run.output
    out = tmp_path / "out"
    assert str((out / diff_cli.REPORT_NAME).resolve()) in run.output
    assert str((out / diff_cli.CARDS_NAME).resolve()) in run.output
    assert "openadapt" in run.output and "diff receipts/baseline" in run.output

    bundle = json.loads((out / diff_cli.CARDS_NAME).read_text("utf-8"))
    assert bundle["schema"] == "openadapt.case-card/v1" and len(run.cards) == 4
    limits = {"title": 90, "app": 60, "claim": 240, "record": 240}
    for card in run.cards:
        assert list(card) == [*limits, "grade", "scrubbed"]
        assert all(0 < len(card[key]) <= limit for key, limit in limits.items())
        assert card["grade"] == "fail" and card["scrubbed"] is False
        assert "Matching records: was 1, now 2." in card["record"]

    # The folders it leaves are ordinary input for the ordinary command.
    inputs = shutil.copytree(out, tmp_path / "demo")
    base, new = inputs / "baseline", inputs / "candidate"
    named = "--accepted-outcomes=ONE_RECORD"
    assert diff(base, new, named).code == 1
    assert diff("--baseline", base, "--candidate", new, named).code == 1
    same = diff(base, base, named)
    assert same.code == 0 and "0 of 32 runs to review" in same.output
    assert "All clear" in same.report
    # Without the setting, the outcome names are unknown. That is an error.
    assert diff(base, new).code == 2


def test_the_demo_is_computed_not_printed(
    diff: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = diff_cli.load_demo()
    demo["runs"][0]["candidate_records"] = 2
    monkeypatch.setattr(diff_cli, "load_demo", lambda: demo)
    run = diff("--demo")
    assert run.code == 2 and "5 of 32 runs to review" in run.output


def test_the_demo_data_is_a_small_attributed_projection() -> None:
    demo = diff_cli.load_demo()
    assert len({run["ref"] for run in demo["runs"]}) == len(demo["runs"]) == 32
    keys = {"ref", "app", "kind", "topic", "baseline_records", "candidate_records"}
    assert all(set(run) == keys for run in demo["runs"])
    source = demo["source"]
    assert re.fullmatch(r"[0-9a-f]{40}", source["commit"])
    assert source["repository"].endswith("/openadapt-evals")
    assert (source["baseline"]["arm"], source["candidate"]["arm"]) == (3, 0)


# --- The command --------------------------------------------------------------


def test_bad_arguments_and_unreadable_input(tmp_path: Path, diff: Any) -> None:
    folder = _saved(tmp_path / "b", _wrapped())
    for args in (
        [],
        [folder],
        [folder, folder, folder],
        [folder, folder, "--candidate", folder],
        ["--baseline", folder],
        ["--demo", folder, folder],
        [folder, tmp_path / "missing"],
    ):
        assert diff(*args).code == 2, args


@pytest.mark.parametrize("name", ["diff_card.py", "diff_read.py", "diff_scrub.py"])
def test_the_command_and_the_action_compare_the_same_way(name: str) -> None:
    action = ROOT / ".github" / "actions" / "diff-card" / name
    assert (ROOT / "openadapt" / name).read_bytes() == action.read_bytes()


def test_help_and_single_files(tmp_path: Path, diff: Any) -> None:
    text = CliRunner().invoke(cli.main, ["diff", "--help"]).output
    assert "--demo" in text and "init-ci" in text
    file = _saved(tmp_path / "b", _wrapped()) / "receipt.json"
    assert diff(file, file).code == 0


def test_init_ci_writes_a_working_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    done = CliRunner().invoke(cli.main, ["diff", "init-ci"])
    assert done.exit_code == 0, done.output
    path = tmp_path / ".github" / "workflows" / "openadapt-diff.yml"
    workflow = yaml.safe_load(path.read_text("utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["diff"]["steps"]
    compare, keep = steps[-2:]
    uses = "OpenAdaptAI/OpenAdapt/.github/actions/diff-card@"
    assert compare["uses"] == f"{uses}main"
    # Next to the line it is about, how to stop that from changing underneath.
    note = path.read_text("utf-8").split(f"uses: {uses}")[0].splitlines()[-5:]
    assert "commit SHA" in " ".join(n for n in note if n.lstrip().startswith("#"))
    action = yaml.safe_load(
        (ROOT / ".github" / "actions" / "diff-card" / "action.yml").read_text("utf-8")
    )
    assert set(compare["with"]) == {"baseline", "candidate"} <= set(action["inputs"])
    assert keep["if"] == "always()"
    assert keep["uses"].startswith("actions/upload-artifact@")
    # It keeps the files that the action writes by default, with the same pins
    # as this repository's own workflows.
    for name in ("summary-output", "case-cards-output"):
        assert action["inputs"][name]["default"] in keep["with"]["path"].split()
    ours = "".join(
        p.read_text("utf-8") for p in (ROOT / ".github" / "workflows").glob("*.yml")
    )
    assert steps[0]["uses"] in ours and keep["uses"] in ours

    path.write_text("mine")
    again = CliRunner().invoke(cli.main, ["diff", "init-ci"])
    assert again.exit_code == 2 and path.read_text() == "mine"
    named = ["diff", "init-ci", "--output", "ci.yml"]
    assert CliRunner().invoke(cli.main, named).exit_code == 0
    assert (tmp_path / "ci.yml").exists()
