"""``openadapt diff`` on receipts from the code that really writes them.

The wrap receipts come from ``openadapt.wrap``. The filing receipts come from
``CrossAppTransferRunner`` in this checkout, driving a small synthetic target.
The signed run records are the shared vectors. None of them is typed in here.
"""

from __future__ import annotations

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
    assert compare["uses"] == "OpenAdaptAI/OpenAdapt/.github/actions/diff-card@main"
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
