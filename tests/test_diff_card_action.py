"""Tests for the .github/actions/diff-card composite GitHub Action."""

from __future__ import annotations

import ast
import base64
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / ".github" / "actions" / "diff-card"
SCRIPT = ACTION_DIR / "action.py"
VECTORS = ROOT / "packages" / "types" / "tests" / "vectors" / "record-run-v1"

# The script adds its own folder to sys.path. Take it off again for other tests.
_spec = importlib.util.spec_from_file_location("diff_card_action", SCRIPT)
assert _spec and _spec.loader
act = importlib.util.module_from_spec(_spec)
_path = list(sys.path)
_spec.loader.exec_module(act)
sys.path[:] = _path
dc = act.dc
scrub = sys.modules["diff_scrub"]
reader = sys.modules["diff_read"]

ACCEPTED = frozenset({"VERIFIED"})


def _run(task: str = "t1", outcome: str = "VERIFIED", **extra: Any) -> dict[str, Any]:
    return {"task_id": task, "outcome": outcome, **extra}


def _write(folder: Path, *runs: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for index, run in enumerate(runs):
        (folder / f"r{index}.json").write_text(json.dumps(run), encoding="utf-8")
    return folder


def _vector(name: str) -> dict[str, Any]:
    return json.loads((VECTORS / f"{name}.json").read_text("utf-8"))["document"]


def _envelope(statement: Any) -> dict[str, Any]:
    raw = statement if isinstance(statement, bytes) else json.dumps(statement).encode()
    return {
        "payloadType": reader.PAYLOAD_TYPE,
        "payload": base64.b64encode(raw).decode(),
        "signatures": [],
    }


class Result:
    """One run of the command line, with its files and outputs read back."""

    def __init__(self, code: int, tmp: Path, printed: str) -> None:
        self.code = code
        self.printed = printed
        self.out = dict(
            line.split("=", 1)
            for line in (tmp / "output").read_text("utf-8").splitlines()
        )
        self.summary = (tmp / "summary").read_text("utf-8")
        cards = tmp / "cards.json"
        self.cards = json.loads(cards.read_text("utf-8")) if cards.exists() else None
        report = tmp / "report.md"
        self.report = report.read_text("utf-8") if report.exists() else ""


@pytest.fixture
def go(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Any:
    def call(
        candidate: Path,
        baseline: Path | None = None,
        *args: str,
        env: dict[str, str] | None = None,
        opener: Any = None,
    ) -> Result:
        out = tmp_path / "_out"
        out.mkdir(exist_ok=True)
        for name in ("output", "summary"):
            (out / name).unlink(missing_ok=True)
        code = act.run(
            [
                f"--candidate={candidate}",
                f"--baseline={baseline or ''}",
                f"--case-cards-output={out / 'cards.json'}",
                f"--summary-output={out / 'report.md'}",
                *args,
            ],
            {
                "GITHUB_OUTPUT": str(out / "output"),
                "GITHUB_STEP_SUMMARY": str(out / "summary"),
                **(env or {}),
            },
            opener,
        )
        return Result(code, out, capsys.readouterr().out)

    return call


def _pair(before: Any, after: Any) -> Any:
    def read(run: Any) -> Any:
        if run is None:
            return None
        return dc.parse_receipt(run, fallback_id="t1", source="r.json")

    return dc.classify(read(before), read(after), ACCEPTED, item_id="t1", number=1)


# --- Reading receipts ---------------------------------------------------------


def test_signed_run_records_are_read_from_the_payload() -> None:
    run = dc.parse_receipt(_vector("valid"), fallback_id="a", source="a.json")
    assert (run.outcome, run.item_id, run.has_own_id) == ("VERIFIED", "a", False)
    assert run.state is None  # How a write was checked is not what was saved.
    assert run.checks is not None and len(run.checks) == 2
    assert "confirmed, read back" in run.checks[(("field", "write 1 (step 2)"),)]
    assert run.saves is None
    stopped = dc.parse_receipt(_vector("valid-stopped"), fallback_id="a", source="a")
    assert stopped.outcome == "STOPPED"


def test_a_public_card_takes_its_outcome_from_the_envelope() -> None:
    card = {**_vector("public-redaction"), "outcome": "FAILED"}
    run = dc.parse_receipt(card, fallback_id="a", source="a.json")
    assert (run.outcome, run.title) == ("VERIFIED", "MockMed referral")


def test_a_flat_receipt_card_is_read() -> None:
    card = {
        "schema": reader.CARD_SCHEMA,
        "item_id": 7,
        "status": "stopped",
        "application": "Calc",
        "claimed": True,
        "observed": "Total is blank",
        "commit_count": 0,
    }
    run = dc.parse_receipt(card, fallback_id="x", source="x.json")
    assert (run.item_id, run.outcome, run.app, run.saves) == ("7", "STOPPED", "Calc", 0)
    assert run.claim == "The task is done."
    assert run.state == {(("field", "record"),): "Total is blank"}


@pytest.mark.parametrize(
    "document",
    [
        {**_envelope({}), "payloadType": "text/plain"},
        {**_envelope({}), "payload": "%%%"},
        {**_envelope({}), "payload": 3},
        _envelope(b"not json"),
        _envelope([1]),
        _envelope({"predicateType": "https://example.test/other", "predicate": {}}),
        _envelope({"predicateType": reader.PREDICATE_TYPE}),
        {"schema": reader.CARD_SCHEMA, "envelope": "x", "outcome": "VERIFIED"},
        {"task_id": "t"},
        {"outcome": True},
        _run(save_count=-1),
        _run(save_count=True),
        _run(commit_count="2"),
        [],
        None,
    ],
)
def test_documents_that_are_not_receipts_are_refused(document: Any) -> None:
    with pytest.raises(ValueError):
        dc.parse_receipt(document, fallback_id="t", source="t.json")


def test_id_order_and_filename_fallback(tmp_path: Path) -> None:
    folder = _write(tmp_path / "c", {"workflow_id": "w", "item_id": "i", "status": "x"})
    (folder / "deep").mkdir()
    (folder / "deep" / "one.json").write_text('{"outcome": "VERIFIED"}')
    assert set(dc.load_receipts(str(folder), "candidate").receipts) == {"i", "deep/one"}


def test_run_folders_read_only_the_receipt_and_say_so(tmp_path: Path, go: Any) -> None:
    for name in ("run-a", "run-b"):
        folder = tmp_path / "c" / name
        (folder / "evidence").mkdir(parents=True)
        (folder / "receipt.json").write_text(json.dumps(_vector("valid")))
        (folder / "report.json").write_text('{"outcome": "HALTED"}')
        (folder / "evidence" / "x.json").write_text("not even json")
    loaded = dc.load_receipts(str(tmp_path / "c"), "candidate")
    assert set(loaded.receipts) == {"run-a", "run-b"}
    assert loaded.not_read == 4
    assert "4 other JSON files" in go(tmp_path / "c").summary


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("{", "not valid JSON"),
        ("", "not valid JSON"),
        pytest.param("[" * 200_000, "nested too deeply", id="deep-nesting"),
        ('{"outcome": NaN}', "not valid JSON"),
        ('{"outcome": "FAILED", "outcome": "VERIFIED"}', "appears twice"),
        ("[]", "must be a JSON object"),
    ],
)
def test_malformed_files_report_an_error(
    tmp_path: Path, go: Any, text: str, expected: str
) -> None:
    folder = _write(tmp_path / "c", _run())
    (folder / "bad.json").write_text(text)
    result = go(folder, None, "--fail-on-regression=false")
    assert (result.code, result.out["status"]) == (1, "error")
    assert set(result.out) == set(act.OUTPUT_NAMES)
    assert result.out["total-items"] == result.out["case-cards-path"] == ""
    assert expected in result.summary and expected in result.printed


def test_non_utf8_and_oversized_files_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.json").write_bytes(b'{"outcome": "\xff"}')
    with pytest.raises(dc.DiffCardError, match="UTF-8"):
        dc.load_receipts(str(tmp_path / "a.json"), "candidate")
    monkeypatch.setattr(dc, "MAX_FILE_BYTES", 5)
    with pytest.raises(dc.DiffCardError, match="larger"):
        dc.load_receipts(str(tmp_path / "a.json"), "candidate")


def test_empty_and_missing_folders_are_errors(tmp_path: Path, go: Any) -> None:
    (tmp_path / "empty").mkdir()
    good = _write(tmp_path / "c", _run())
    assert go(tmp_path / "empty").out["status"] == "error"
    assert go(good, tmp_path / "empty").out["status"] == "error"
    result = go(tmp_path / "nope")
    assert result.code == 1 and "does not exist" in result.summary


def test_duplicate_ids_in_one_folder_are_refused(tmp_path: Path, go: Any) -> None:
    result = go(_write(tmp_path / "c", _run("same"), _run("same")))
    assert (result.code, result.out["status"]) == (1, "error")
    assert "have the same ID" in result.summary


def test_links_that_leave_the_folder_are_refused(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside", _run("secret"))
    for name, target in (
        ("file.json", outside / "r0.json"),
        ("folder", outside),
        ("gone.json", tmp_path / "missing.json"),
    ):
        folder = _write(tmp_path / f"c-{name}", _run())
        (folder / name).symlink_to(target)
        with pytest.raises(dc.DiffCardError, match="links outside"):
            dc.load_receipts(str(folder), "candidate")
    single = tmp_path / "one"
    single.mkdir()
    (single / "x.json").symlink_to(outside / "r0.json")
    with pytest.raises(dc.DiffCardError, match="links outside"):
        dc.load_receipts(str(single / "x.json"), "candidate")


def test_links_inside_the_folder(tmp_path: Path) -> None:
    folder = _write(tmp_path / "c", {"outcome": "VERIFIED"})
    (folder / "alias.json").symlink_to(folder / "r0.json")
    assert set(dc.load_receipts(str(folder), "candidate").receipts) == {"r0", "alias"}
    (folder / "loop").symlink_to(folder)
    with pytest.raises(dc.DiffCardError, match="link to a folder"):
        dc.load_receipts(str(folder), "candidate")


def test_a_root_link_out_of_the_workspace_is_refused(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside", _run())
    work = tmp_path / "work"
    work.mkdir()
    (work / "receipts").symlink_to(outside)
    env = {"GITHUB_WORKSPACE": str(work)}
    with pytest.raises(dc.DiffCardError, match="outside the workspace"):
        dc.load_receipts(str(work / "receipts"), "candidate", env=env)
    # A folder that was named outright, such as one in RUNNER_TEMP, is fine.
    assert dc.load_receipts(str(outside), "candidate", env=env).receipts


# --- Sorting pairs ------------------------------------------------------------

OK, STOP = "VERIFIED", "STOPPED"
CHANGED, NEW = "changed_effect", "new_pass"


@pytest.mark.parametrize(
    ("before", "after", "category", "fails"),
    [
        (_run(), _run(), "unchanged_verified", False),
        (_run(), _run(outcome=STOP), "new_regression", True),
        (_run(), None, "new_regression", True),
        (None, _run(outcome=STOP), "new_regression", True),
        (None, _run(), "new_pass", False),
        (_run(outcome=STOP), _run(), "new_pass", False),
        (_run(outcome=STOP), _run(outcome="FAILED"), "still_stopped", False),
        (_run(outcome=STOP), None, "still_stopped", False),
        # Saved values.
        (_run(persisted_state={"a": 1}), _run(persisted_state={"a": 1.0}), None, False),
        (_run(persisted_state={"a": 1}), _run(persisted_state={"a": 2}), "c", True),
        (_run(persisted_state={"a": 1}), _run(persisted_state={"a": "1"}), "c", True),
        (_run(persisted_state={"a": 1}), _run(persisted_state={"a": True}), "c", True),
        (_run(persisted_state={"a": 1}), _run(persisted_state={}), "c", True),
        (_run(persisted_state={}), _run(persisted_state={"a": None}), "c", True),
        (_run(persisted_state={"a": 1}), _run(), "c", True),
        (_run(), _run(persisted_state={"a": 1}), "c", False),
        (_run(persisted_state={"a": 1}), _run(verified_fields={"a": 1}), None, False),
        (_run(persisted_state={"a": 1}), _run(verified_fields={"a": 2}), "c", True),
        # Save counts.
        (_run(save_count=1), _run(save_count=2), "c", True),
        (_run(save_count=2), _run(save_count=3), "c", True),
        (_run(save_count=2), _run(save_count=2), None, False),
        (_run(), _run(save_count=2), "c", True),
        (_run(), _run(save_count=1), None, False),
        (_run(save_count=0), _run(save_count=1), "c", True),
        (_run(save_count=2), _run(save_count=1), "c", False),
        (_run(save_count=1), _run(save_count=0), "c", True),
        (_run(save_count=1), _run(), "c", True),
        # A stopped run that now saves once has recovered. Twice is a duplicate.
        (
            _run(outcome=STOP, save_count=0),
            _run(save_count=1, persisted_state={"a": 1}),
            "new_pass",
            False,
        ),
        (_run(outcome=STOP, save_count=0), _run(save_count=2), "c", True),
        # A run that stopped but saved anyway is not just "still stopped".
        (
            _run(outcome=STOP, save_count=0),
            _run(outcome=STOP, save_count=1),
            "c",
            True,
        ),
        (
            _run(outcome=STOP, persisted_state={"a": 1}),
            _run(outcome=STOP, persisted_state={"a": 2}),
            "c",
            True,
        ),
    ],
)
def test_how_each_pair_is_sorted(
    before: Any, after: Any, category: str | None, fails: bool
) -> None:
    names = {None: "unchanged_verified", "c": "changed_effect"}
    item = _pair(before, after)
    assert (item.category, item.fails) == (names.get(category, category), fails)


def test_two_sources_for_one_field_are_both_kept() -> None:
    both = _run(persisted_state={"a": 1}, verified_fields={"a": 2})
    item = _pair(both, _run(persisted_state={"a": 1}, verified_fields={"a": 3}))
    assert [(c.path, c.before, c.after) for c in item.changes] == [
        ((("source", "verified_fields"), ("field", "a")), 2, 3)
    ]


def test_nested_and_listed_fields_are_compared_one_by_one() -> None:
    before = {"bill": {"lines": [{"field": "total", "value": 5}, {"q": 1}]}, "x.y": 1}
    after = {"bill": {"lines": [{"field": "total", "value": 6}, {"q": 1}]}, "x.y": 1}
    item = _pair(_run(persisted_state=before), _run(persisted_state=after))
    assert [c.path for c in item.changes] == [
        (("field", "bill"), ("key", "lines"), ("field", "total"))
    ]


def test_a_signed_pair_compares_how_each_write_was_checked() -> None:
    valid = _vector("valid")
    statement = json.loads(base64.b64decode(valid["payload"]))
    statement["predicate"]["lines"][0]["strength"] = "same_screen"
    assert _pair(valid, valid).category == "unchanged_verified"
    item = _pair(valid, _envelope(statement))
    assert item.category == "changed_effect" and len(item.changes) == 1
    assert _pair(valid, _vector("valid-stopped")).category == "new_regression"


# --- The command line ---------------------------------------------------------


def test_only_changed_runs_are_listed_and_counts_add_up(
    tmp_path: Path, go: Any
) -> None:
    same = [_run(f"same-{n}", persisted_state={"total": n}) for n in range(5)]
    before = [
        *same,
        _run("broke"),
        _run("moved", persisted_state={"total": 820}),
        _run("fixed", STOP),
        _run("stuck", STOP),
        _run("twice", save_count=1),
    ]
    after = [
        *same,
        _run("broke", STOP, reason="save button missing"),
        _run("moved", persisted_state={"total": 670}),
        _run("fixed"),
        _run("stuck", STOP),
        _run("twice", save_count=2),
    ]
    result = go(_write(tmp_path / "c", *after), _write(tmp_path / "b", *before))
    assert result.code == 1
    out = result.out
    assert tuple(out) == act.OUTPUT_NAMES
    assert out["status"] == "regressions"
    assert (out["total-items"], out["unchanged-verified"]) == ("10", "5")
    counts = [out[k] for k in act.OUTPUT_NAMES[3:8]]
    assert counts == ["5", "1", "2", "1", "1"]
    assert out["review-reduction-ratio"] == "2.0x"
    assert result.summary == result.report
    assert "same-" not in result.summary
    assert "total: 820 → 670" in result.summary
    assert "Duplicate save: saved 2 times" in result.summary
    assert "save button missing" in result.summary
    assert "Signatures were not checked" in result.summary
    assert dc.COMMONS_URL in result.summary
    assert len(result.cards["cards"]) == 3

    lenient = go(tmp_path / "c", tmp_path / "b", "--fail-on-regression=false")
    assert (lenient.code, lenient.out["status"]) == (0, "regressions")


def test_ratio_when_one_of_ten_changed(tmp_path: Path, go: Any) -> None:
    before = [_run(f"t{n}") for n in range(10)]
    after = [*before[:9], _run("t9", STOP)]
    result = go(_write(tmp_path / "c", *after), _write(tmp_path / "b", *before))
    assert result.out["review-reduction-ratio"] == "10.0x"


def test_all_clear(tmp_path: Path, go: Any) -> None:
    saved = {"total": 5}
    folder = _write(
        tmp_path / "c", _run("a", observed=saved), _run("b", observed=saved)
    )
    result = go(folder, folder)
    assert (result.code, result.out["status"]) == (0, "pass")
    assert result.out["review-reduction-ratio"] == "all clear (2 skipped)"
    assert result.cards == {
        "schema": "openadapt.case-card/v1",
        "commons_url": "https://openadapt.ai/commons/case",
        "cards": [],
    }
    assert dc.COMMONS_URL not in result.summary


def test_single_run_audit(tmp_path: Path, go: Any) -> None:
    folder = _write(tmp_path / "c", _run("a"), _run("b", STOP, reason="no_match"))
    result = go(folder)
    assert (result.code, result.out["regression-count"]) == (1, "1")
    assert "Not accepted" in result.summary and "| a |" not in result.summary
    assert result.cards["cards"][0]["grade"] == "none"
    passed = go(folder, None, "--accepted-outcomes= verified , Stopped")
    assert (passed.code, passed.out["status"]) == (0, "pass")
    one = go(folder / "r0.json")
    assert (one.code, one.out["total-items"]) == (0, "1")


def test_two_single_files_without_ids_are_paired(tmp_path: Path, go: Any) -> None:
    _write(tmp_path, {"outcome": OK}, {"outcome": STOP})
    result = go(tmp_path / "r1.json", tmp_path / "r0.json")
    assert (result.out["total-items"], result.out["regression-count"]) == ("1", "1")
    # Two different task IDs are two different tasks.
    _write(tmp_path / "x", _run("a"), _run("b"))
    other = go(tmp_path / "x" / "r1.json", tmp_path / "x" / "r0.json")
    assert (other.out["total-items"], other.out["new-pass-count"]) == ("2", "1")


@pytest.mark.parametrize(
    "bad",
    [
        "--fail-on-regression=yes",
        "--post-pr-comment=1",
        "--accepted-outcomes= , ",
        "--case-cards-output=",
        "--summary-output=a\nb",
    ],
)
def test_bad_options_are_errors(tmp_path: Path, go: Any, bad: str) -> None:
    result = go(_write(tmp_path / "c", _run()), None, bad)
    assert (result.code, result.out["status"]) == (1, "error")


def test_outputs_never_overwrite_an_input_or_each_other(
    tmp_path: Path, go: Any
) -> None:
    file = _write(tmp_path / "c", _run()) / "r0.json"
    text = file.read_text()
    assert go(file, None, f"--summary-output={file}").out["status"] == "error"
    assert file.read_text() == text
    same = [
        f"--summary-output={tmp_path / 'x'}",
        f"--case-cards-output={tmp_path / 'x'}",
    ]
    assert go(file, None, *same).out["status"] == "error"


def test_earlier_output_in_the_input_folder_is_skipped(tmp_path: Path, go: Any) -> None:
    folder = _write(tmp_path / "c", _run("a", STOP))
    args = [f"--case-cards-output={folder / 'cards.json'}"]
    assert go(folder, None, *args).out["total-items"] == "1"
    assert go(folder, None, *args).out["total-items"] == "1"


def test_an_unexpected_failure_still_reports_an_error(
    tmp_path: Path, go: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: Any) -> None:
        raise KeyError("a value from a receipt")

    monkeypatch.setattr(dc, "compare", boom)
    result = go(_write(tmp_path / "c", _run()))
    assert (result.code, result.out["status"]) == (1, "error")
    assert "KeyError" in result.summary and "a value" not in result.summary


def test_an_unknown_outcome_is_an_error_not_a_stop(tmp_path: Path, go: Any) -> None:
    before = _write(tmp_path / "b", _run("a"), _run("b", "DONE"))
    after = _write(tmp_path / "c", _run("a"), _run("b", "TIMEOUT"))
    result = go(after, before, "--fail-on-regression=false")
    assert (result.code, result.out["status"]) == (1, "error")
    assert "'TIMEOUT'" in result.printed and "stopped-outcomes" in result.printed
    named = ["--accepted-outcomes=verified,done", "--stopped-outcomes=timeout"]
    result = go(after, before, *named)
    assert (result.code, result.out["regression-count"]) == (1, "1")
    both = go(after, before, *named, "--accepted-outcomes=done,timeout")
    assert both.out["status"] == "error" and "both" in both.printed


def test_a_baseline_with_no_accepted_run_is_an_error(tmp_path: Path, go: Any) -> None:
    before = _write(tmp_path / "b", _run("a", "STOPPED"))
    after = _write(tmp_path / "c", _run("a", "FAILED"))
    result = go(after, before, "--fail-on-regression=false")
    assert (result.code, result.out["status"]) == (1, "error")
    assert "no baseline run was accepted" in result.printed
    allowed = go(after, before, "--allow-empty-baseline=true")
    assert (allowed.code, allowed.out["still-stopped-count"]) == (0, "1")


def test_all_clear_needs_saved_values_on_both_sides(tmp_path: Path, go: Any) -> None:
    saved = {"persisted_state": {"total": 5}}
    bare = _write(tmp_path / "bare", _run("a"), _run("b"))
    result = go(bare, bare)
    assert (result.code, result.out["status"]) == (0, "pass")
    assert result.out["review-reduction-ratio"] == "checks only (2 skipped)"
    for text in (result.summary, result.printed):
        assert dc.NOT_COMPARED in text and "all clear" not in text.lower()

    mixed = _write(tmp_path / "mixed", _run("a", **saved), _run("b"))
    result = go(mixed, mixed)
    assert f"{dc.NOT_COMPARED} on 1 of 2 runs." in result.summary
    assert "all clear" not in result.summary.lower()
    # An empty record on both sides shows nothing either.
    empty = _write(tmp_path / "empty", _run("a", persisted_state={}))
    assert dc.NOT_COMPARED in go(empty, empty).summary
    # Neither does an audit, which has nothing to compare with.
    audit = go(_write(tmp_path / "audit", _run("a", **saved)))
    assert audit.code == 0 and "All clear" not in audit.summary
    # A list of changes says so too, and doesn't tell anyone to skip the rest.
    worse = _write(tmp_path / "worse", _run("a", **saved), _run("b", STOP), _run("c"))
    base = _write(tmp_path / "base", _run("a", **saved), _run("b"), _run("c"))
    text = go(worse, base).summary
    assert dc.NOT_COMPARED in text and "you can skip them" not in text


def test_the_result_table_adds_up(tmp_path: Path, go: Any) -> None:
    before = _write(tmp_path / "b", _run("a"), _run("b", save_count=1), _run("c", STOP))
    after = _write(tmp_path / "c", _run("a", STOP), _run("b", save_count=2), _run("c"))
    text = go(after, before).summary
    assert "| New regressions | 1 |" in text and "Changed records" not in text
    assert "| Other record changes | 1 |" in text and "| Now passing | 1 |" in text


# --- Regressions found in review ----------------------------------------------


def _file(path: Path, run: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run), encoding="utf-8")
    return path


def test_folders_never_pair_runs_with_different_names(tmp_path: Path, go: Any) -> None:
    before = _file(tmp_path / "baseline" / "alpha.json", {"outcome": OK})
    after = _file(tmp_path / "candidate" / "beta.json", {"outcome": OK})
    result = go(after.parent, before.parent)
    assert (result.code, result.out["status"]) == (1, "regressions")
    counts = [result.out[k] for k in ("total-items", "regression-count")]
    assert counts == ["2", "1"] and result.out["new-pass-count"] == "1"
    assert "| alpha | Run missing |" in result.summary
    assert "| beta | New run, passes |" in result.summary
    # A folder on either side is enough to rule pairing out.
    assert go(after, before.parent).out["total-items"] == "2"
    assert go(after.parent, before).out["total-items"] == "2"
    assert go(after, before).out["total-items"] == "1"


def test_a_file_with_an_id_is_not_paired_with_one_without(
    tmp_path: Path, go: Any
) -> None:
    named = _file(tmp_path / "alpha.json", _run("a"))
    bare = _file(tmp_path / "beta.json", {"outcome": OK})
    for candidate, baseline in ((named, bare), (bare, named)):
        result = go(candidate, baseline)
        assert (result.code, result.out["total-items"]) == (1, "2")


@pytest.mark.parametrize("outcome", [STOP, OK])
def test_a_stopped_run_can_not_lose_its_saved_data(
    tmp_path: Path, go: Any, outcome: str
) -> None:
    before = {"outcome": STOP, "save_count": 1, "persisted_state": {"total": 5}}
    result = go(
        _file(tmp_path / "c" / "a.json", {"outcome": outcome}).parent,
        _file(tmp_path / "b" / "a.json", before).parent,
        "--allow-empty-baseline=true",
    )
    assert (result.code, result.out["changed-effect-count"]) == (1, "1")
    assert "Saved values are no longer recorded" in result.summary
    assert "Save count is no longer recorded" in result.summary
    assert "total: 5 → not present" in result.summary
    assert "No saved values changed" not in result.summary


@pytest.mark.parametrize(
    ("before", "after", "category", "fails"),
    [
        # Stopped, now accepted.
        ({"persisted_state": {"a": 1}}, {"persisted_state": {"a": 2}}, CHANGED, True),
        ({"persisted_state": {"a": 1}}, {"persisted_state": {}}, CHANGED, True),
        ({"persisted_state": {}}, {}, CHANGED, True),
        ({"persisted_state": {"a": 1}}, {"persisted_state": {"a": 1}}, NEW, False),
        ({"persisted_state": {}}, {"persisted_state": {"a": 1}}, NEW, False),
        ({"save_count": 1}, {"save_count": 0}, CHANGED, True),
        ({"save_count": 1}, {}, CHANGED, True),
        ({"save_count": 1}, {"save_count": 1}, NEW, False),
        ({"save_count": 0}, {"save_count": 0}, NEW, False),
        ({"save_count": 2}, {"save_count": 1}, NEW, False),
        # A stopped baseline does not excuse an accepted run that saved twice.
        ({"save_count": 2}, {"save_count": 2}, CHANGED, True),
        ({"save_count": 3}, {"save_count": 2}, CHANGED, True),
    ],
)
def test_a_recovered_run_is_still_checked_for_what_it_saved(
    before: Any, after: Any, category: str, fails: bool
) -> None:
    item = _pair(_run(outcome=STOP, **before), _run(**after))
    assert (item.category, item.fails) == (category, fails)


@pytest.mark.parametrize(
    ("before", "after", "category", "fails"),
    [
        ({"save_count": 1}, {}, CHANGED, True),
        ({"save_count": 1}, {"save_count": 0}, CHANGED, False),
        ({"save_count": 2}, {"save_count": 2}, "still_stopped", False),
        ({"persisted_state": {}}, {}, CHANGED, True),
        ({}, {"persisted_state": {"a": 1}}, CHANGED, False),
    ],
)
def test_a_run_that_stays_stopped_is_checked_too(
    before: Any, after: Any, category: str, fails: bool
) -> None:
    item = _pair(_run(outcome=STOP, **before), _run(outcome=STOP, **after))
    assert (item.category, item.fails) == (category, fails)


def test_a_new_regression_shows_what_it_no_longer_saved() -> None:
    before = _run(save_count=1, persisted_state={"a": 1})
    item = _pair(before, _run(outcome=STOP))
    assert item.category == "new_regression" and len(item.changes) == 1
    assert "Save count is no longer recorded" in item.notes


def _nest(value: Any, depth: int) -> Any:
    for level in range(depth):
        value = [value] if level % 2 else {"k": value}
    return value


@pytest.mark.parametrize("depth", [0, 1, 2, 5])
def test_values_are_compared_strictly_at_any_depth(depth: int) -> None:
    def same(left: Any, right: Any) -> bool:
        return dc.same_value(_nest(left, depth), _nest(right, depth))

    nan = float("nan")
    for left, right in (
        (1, True),
        (0, False),
        (1.0, True),
        (1, "1"),
        (None, False),
        (None, 0),
        ([], {}),
        ([1, 2], [2, 1]),
        ([1], [1, 1]),
        ({"a": 1}, {"b": 1}),
        ({"a": None}, {}),
        (nan, 0.0),
    ):
        assert not same(left, right) and not same(right, left), (left, right)
    for left, right in (
        (1, 1.0),
        (0, -0.0),
        (nan, float("nan")),
        (True, True),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    ):
        assert same(left, right), (left, right)


def test_a_nested_number_that_became_a_boolean_is_a_change(
    tmp_path: Path, go: Any
) -> None:
    def run(value: Any) -> Any:
        return _run(verified_fields=[{"field": "config", "value": value}])

    result = go(
        _write(tmp_path / "c", run({"enabled": True})),
        _write(tmp_path / "b", run({"enabled": 1})),
    )
    assert (result.code, result.out["changed-effect-count"]) == (1, "1")


def test_a_new_run_that_saved_twice_fails(tmp_path: Path, go: Any) -> None:
    base = _write(tmp_path / "b", _run("a"))
    result = go(_write(tmp_path / "c", _run("a"), _run("n", save_count=2)), base)
    assert (result.code, result.out["changed-effect-count"]) == (1, "1")
    assert result.out["new-pass-count"] == "0"
    assert "| n | New run, duplicate save |" in result.summary
    assert "Duplicate save: saved 2 times" in result.summary
    assert result.cards["cards"][0]["record"].startswith("Duplicate save: saved 2")
    once = go(_write(tmp_path / "d", _run("a"), _run("n", save_count=1)), base)
    assert (once.code, once.out["new-pass-count"]) == (0, "1")


def test_a_single_run_audit_flags_duplicate_saves(tmp_path: Path, go: Any) -> None:
    folder = _write(
        tmp_path / "c",
        _run("once", save_count=1),
        _run("twice", save_count=2),
        _run("halted", STOP, save_count=2),
    )
    result = go(folder)
    assert (result.code, result.out["status"]) == (1, "regressions")
    assert result.out["changed-effect-count"] == result.out["regression-count"] == "1"
    assert result.out["unchanged-verified"] == "1"
    assert "**2 of 3 runs need a look.**" in result.summary
    assert "| twice | Duplicate save |" in result.summary
    assert "| halted | Not accepted |" in result.summary
    assert result.summary.count("Duplicate save: saved 2 times") == 2
    assert "| Not accepted | 1 |" in result.summary
    assert "| Duplicate saves | 1 |" in result.summary
    lenient = go(folder, None, "--fail-on-regression=false")
    assert (lenient.code, lenient.out["status"]) == (0, "regressions")


def test_output_paths_keep_their_spaces(tmp_path: Path, go: Any) -> None:
    cards, report = tmp_path / "run  1.json", tmp_path / "my   report.md"
    args = [f"--case-cards-output={cards}", f"--summary-output={report}"]
    result = go(_write(tmp_path / "c", _run()), None, *args)
    assert result.out["case-cards-path"] == str(cards) and cards.is_file()
    assert result.out["summary-markdown-path"] == str(report) and report.is_file()
    failed = go(tmp_path / "nope", None, *args)
    assert failed.out["summary-markdown-path"] == str(report)


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_a_line_break_can_not_add_an_output(tmp_path: Path, newline: str) -> None:
    with pytest.raises(dc.DiffCardError):
        act._output_path(f"a{newline}status=pass", "summary-output")
    out = tmp_path / "output"
    values = {"case-cards-path": f"a  b{newline}status=pass"}
    act._write_outputs({"GITHUB_OUTPUT": str(out)}, values)
    lines = re.split(r"[\r\n]+", out.read_bytes().decode().rstrip("\n"))
    assert len(lines) == len(act.OUTPUT_NAMES)
    assert "case-cards-path=a  bstatus=pass" in lines


def _fields(*pairs: tuple[str, Any]) -> dict[str, Any]:
    return _run(verified_fields=[{"field": f, "value": v} for f, v in pairs])


@pytest.mark.parametrize(
    "after",
    [
        [("t", 1), ("t", 9), ("t", 3)],
        [("t", 1), ("t", 2)],
        [("t", 1), ("t", 2), ("t", 3), ("t", 3)],
    ],
)
def test_a_repeated_field_name_never_hides_a_change(
    tmp_path: Path, go: Any, after: Any
) -> None:
    before = _fields(("t", 1), ("t", 2), ("t", 3))
    result = go(_write(tmp_path / "c", _fields(*after)), _write(tmp_path / "b", before))
    assert (result.code, result.out["changed-effect-count"]) == (1, "1")
    assert len(_pair(before, _fields(*after)).changes) == 1
    assert _pair(before, before).category == "unchanged_verified"


def test_private_names_inside_a_field_value_are_hidden(tmp_path: Path, go: Any) -> None:
    result = go(
        _write(tmp_path / "c", _fields(("contact", {"patient_name": "Bob Ray"}))),
        _write(tmp_path / "b", _fields(("contact", {"patient_name": "Ann Lee"}))),
    )
    assert result.code == 1 and "contact patient name:" in result.summary
    everything = result.summary + json.dumps(result.cards)
    assert "Ann" not in everything and "Bob" not in everything


def _private_pairs() -> dict[str, tuple[Any, Any]]:
    red, blue = "FixtureRed", "FixtureBlue"

    def names(*values: Any) -> Any:
        return _fields(*(("patient_name", v) for v in values))

    def state(make: Any) -> tuple[Any, Any]:
        return _run(persisted_state=make(red)), _run(persisted_state=make(blue))

    return {
        "repeated": (names("X", red), names("X", blue)),
        "list": (names(["Alice", "Bob"]), names(["Alice", red])),
        "list in a repeat": (names("X", ["Alice", red]), names("X", ["Alice", blue])),
        "deep": (names({"a": [{"b": red}]}), names({"a": [{"b": blue}]})),
        "added repeat": (names("Alice"), names("Alice", "Bob")),
        "private parent": state(lambda v: {"patient": {"note": [v, "Alice"]}}),
        "dotted parent": state(lambda v: {"contact.patient_name.x": v}),
        "value as a key": state(lambda v: {"patient": {v: "Alice"}}),
        "value as a dotted key": state(lambda v: {f"patient.{v}": "Alice"}),
        "records in a list": state(
            lambda v: {"rows": [{"field": "dob", "value": {"y": [v]}}]}
        ),
    }


@pytest.mark.parametrize("case", list(_private_pairs()))
def test_nothing_below_a_private_name_is_shown(
    tmp_path: Path, go: Any, case: str
) -> None:
    before, after = _private_pairs()[case]
    base = _write(tmp_path / "b", before)
    stopped = _write(tmp_path / "s", {**after, "outcome": STOP})
    claimed = {**after, "agent_claim": after.get("verified_fields") or after}
    for result in (
        go(_write(tmp_path / "c", after), base),
        go(_write(tmp_path / "d", claimed), base),
        # With no baseline, the whole saved record is shown.
        go(stopped),
    ):
        assert result.code == 1
        (card,) = result.cards["cards"]
        assert "(redacted)" in card["record"] and card["scrubbed"] is True
        assert "redacted" in result.summary
        shown = result.summary + result.report + result.printed + json.dumps(card)
        for value in ("FixtureRed", "FixtureBlue", "Alice", "Bob"):
            assert value not in shown, value


def _described_shapes() -> dict[str, Any]:
    """Records that name a private field in a value. Each takes the private value."""
    row = {"field": "patient_name", "source": "FixtureScreen"}
    return {
        "extra key in a list": lambda v: [{**row, "value": v}],
        "extra key in a nested list": lambda v: {"rows": [{**row, "value": v}]},
        "listed under name": lambda v: [{"name": "patient_name", "value": v}],
        "listed under key": lambda v: [{"key": "patient_name", "value": v}],
        "alone": lambda v: {"field": "patient_name", "value": v},
        "alone under name": lambda v: {"name": "firstName", "value": v},
        "alone under key": lambda v: {"key": "contact.email", "value": v},
        "alone with an extra key": lambda v: {**row, "value": v},
        "alone and nested": lambda v: {"form": {"field": "dob", "value": v}},
        "capital keys": lambda v: {"form": {"Field": "Patient Name", "Value": v}},
        "a label with a colon": lambda v: [
            {**row, "field": "Patient Name:", "value": v}
        ],
        "a label with a star": lambda v: {"field": "Last Name *", "value": v},
        "a key with a colon": lambda v: {"form": {"Last Name:": v}},
        "a label with a slash": lambda v: {"field": "patient/name", "value": v},
        "in a field entry": lambda v: [
            {"field": "form", "value": {"field": "patient_name", "value": v}}
        ],
        "in a list in a field entry": lambda v: [
            {"field": "form", "value": [{**row, "value": v}]}
        ],
        "in another value": lambda v: {"value": {"value": {**row, "value": v}}},
        "sibling": lambda v: {"form": {**row, "shown_as": v}},
        "sibling before the name": lambda v: {"form": {"shown_as": v, **row}},
        "below a sibling": lambda v: {"form": {**row, "seen": [{"as": [v]}]}},
        "below the value": lambda v: {"form": {**row, "value": {"a": [{"b": v}]}}},
        "a key below the value": lambda v: {"form": {**row, "value": {v: 1}}},
    }


def _assert_hidden(result: Any) -> None:
    assert result.code == 1
    (card,) = result.cards["cards"]
    assert "(redacted)" in card["record"] and card["scrubbed"] is True
    assert "(redacted)" in result.summary.replace("\\", "")
    shown = result.summary + result.report + result.printed + json.dumps(card)
    for value in ("Ann", "Bob", "FixtureScreen"):
        assert value not in shown, value


@pytest.mark.parametrize("where", ["persisted_state", "verified_fields", "observed"])
@pytest.mark.parametrize("shape", list(_described_shapes()))
def test_an_object_that_names_a_private_field_is_hidden(
    tmp_path: Path, go: Any, shape: str, where: str
) -> None:
    make = _described_shapes()[shape]
    base = _write(tmp_path / "b", _run(**{where: make("Ann")}))
    changed = _run(**{where: make("Bob")})
    claimed = {**changed, "agent_claim": make("Ann")}
    _assert_hidden(go(_write(tmp_path / "c", changed), base))
    result = go(_write(tmp_path / "d", claimed), base)
    _assert_hidden(result)
    assert "(redacted)" in result.cards["cards"][0]["claim"]
    # With no baseline, the whole saved record is shown.
    _assert_hidden(go(_write(tmp_path / "s", {**changed, "outcome": STOP})))
    assert go(base, base).code == 0


@pytest.mark.parametrize("described_first", [True, False])
@pytest.mark.parametrize("other", [{"value": "Ann"}, ["Ann"], "Ann"])
def test_a_place_that_is_private_in_one_run_is_private_in_both(
    tmp_path: Path, go: Any, described_first: bool, other: Any
) -> None:
    folders = [
        _write(tmp_path / "x", _run(observed={"form": other})),
        _write(
            tmp_path / "y",
            _run(observed={"form": {"field": "patient_name", "value": "Bob"}}),
        ),
    ]
    baseline, candidate = folders[::-1] if described_first else folders
    _assert_hidden(go(candidate, baseline))


@pytest.mark.parametrize("named_first", [True, False])
@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize(
    "where", ["persisted_state", "verified_fields", "reopened_record", "observed"]
)
def test_a_private_row_that_gains_or_loses_its_name_stays_hidden(
    tmp_path: Path,
    go: Any,
    pr_env: dict[str, str],
    where: str,
    nested: bool,
    named_first: bool,
) -> None:
    def folder(name: str, row: Any) -> Path:
        # The row before it has a name too, so places and repeats don't line up.
        rows = [{"field": "total", "value": 5}, row]
        return _write(
            tmp_path / name, _run(**{where: {"rows": rows} if nested else rows})
        )

    named = folder("n", {"field": "patient_name", "value": "FixtureRed"})
    unnamed = folder("u", {"value": "FixtureRed"})
    baseline, candidate = (named, unnamed) if named_first else (unnamed, named)
    fake = FakeGitHub()
    args = (candidate, baseline, "--post-pr-comment=true")
    result = go(*args, env=pr_env, opener=fake.opener())
    _assert_hidden(result)
    assert "\\[1\\] value: " in result.summary
    [(_, _, comment)] = fake.writes()
    assert "redacted" in comment["body"]
    card = json.dumps(result.cards)
    for shown in (result.summary, result.report, result.printed, comment["body"], card):
        assert "FixtureRed" not in shown


@pytest.mark.parametrize("private_first", [True, False])
@pytest.mark.parametrize("quantities", [(2, 3), (3, 2)])
def test_a_private_entry_does_not_hide_the_next_one_with_its_name(
    tmp_path: Path, go: Any, private_first: bool, quantities: tuple[int, int]
) -> None:
    def run(name: str, qty: int, outcome: str = "VERIFIED") -> Any:
        entries = [
            ("line", {"field": "patient_name", "value": name}),
            ("line", {"qty": qty}),
        ]
        fields = _fields(*(entries if private_first else entries[::-1]))
        return {**fields, "outcome": outcome}

    old, new = quantities
    same = _write(tmp_path / "b", run("FixtureRed", old))
    results = [
        go(_write(tmp_path / "c", run("FixtureRed", new)), same),
        go(_write(tmp_path / "d", run("FixtureBlue", new)), same),
        # With no baseline, the whole saved record is shown.
        go(_write(tmp_path / "s", run("FixtureRed", new, STOP))),
    ]
    in_table = "line #\u200b2 qty" if private_first else "line qty"
    in_card = "line #2 qty" if private_first else "line qty"
    for result in results[:2]:
        assert f"{in_table}: {old} → {new}" in result.summary
        record = result.cards["cards"][0]["record"]
        assert f"{in_card}: was {old}, now {new}." in record
    assert f"{in_card}: {new}" in results[2].cards["cards"][0]["record"]
    for result in results[1:]:
        _assert_hidden(result)
    for result in results:
        shown = result.summary + result.report + result.printed
        assert "Fixture" not in shown + json.dumps(result.cards)


def test_a_private_object_stays_hidden_when_two_sources_disagree(
    tmp_path: Path, go: Any
) -> None:
    def run(value: str) -> Any:
        row = {"field": "patient_name", "source": "screen"}
        return _run(
            persisted_state={"form": {**row, "value": "Ann"}},
            verified_fields={"form": {**row, "value": value}},
        )

    base = _write(tmp_path / "b", run("Bob"))
    _assert_hidden(go(_write(tmp_path / "c", run("Bob Ann")), base))


def test_an_object_that_names_an_ordinary_field_is_still_shown(
    tmp_path: Path, go: Any
) -> None:
    def run(total: int, name: str) -> Any:
        total_row = {"field": "total", "value": total, "source": "screen"}
        name_row = {"field": "patient_name", "value": name, "source": "screen"}
        return _run(verified_fields=[total_row, name_row])

    base = _write(tmp_path / "b", run(5, "Ann"))
    result = go(_write(tmp_path / "c", run(6, "Bob")), base)
    _assert_hidden(result)
    assert "\\[0\\] value: 5 → 6" in result.summary
    assert "\\[1\\] value: \\(redacted\\) → \\(redacted\\)" in result.summary


@pytest.mark.parametrize("extra", [[], [("line", {"sku": "C", "qty": 1})]])
def test_a_quantity_can_not_move_between_repeated_items(
    tmp_path: Path, go: Any, extra: Any
) -> None:
    before = [("line", {"sku": "A", "qty": 2}), ("line", {"sku": "B"}), *extra]
    after = [("line", {"sku": "A"}), ("line", {"sku": "B", "qty": 2}), *extra]
    base = _write(tmp_path / "b", _fields(*before))
    result = go(_write(tmp_path / "c", _fields(*after)), base)
    assert (result.code, result.out["changed-effect-count"]) == (1, "1")
    assert "line qty: 2 → not present" in result.summary
    assert "line #\u200b2 qty: not present → 2" in result.summary
    record = result.cards["cards"][0]["record"]
    assert "line #2 qty: was not present, now 2." in record
    assert go(base, base).code == 0


def test_a_recovered_run_may_add_a_second_entry() -> None:
    before = {**_fields(("line", {"sku": "A"})), "outcome": STOP}
    item = _pair(before, _fields(("line", {"sku": "A"}), ("line", {"sku": "B"})))
    assert (item.category, item.fails) == ("new_pass", False)


@pytest.mark.parametrize("where", ["value", "nested", "repeat", "state"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ([1], {"0": 1}),
        ([1], {"1": 1}),
        ([], {}),
        ([5, 6], [{"field": "1", "value": 5}, 6]),
        ({"a": 1}, [{"field": "a", "value": 1}]),
        ({"a": {"2": 1}}, [{"field": "a", "value": 0}, {"field": "a", "value": 1}]),
    ],
)
def test_a_list_and_an_object_are_never_the_same(
    tmp_path: Path, go: Any, where: str, before: Any, after: Any
) -> None:
    def run(value: Any) -> Any:
        return {
            "value": _fields(("config", value)),
            "nested": _fields(("config", {"a": [value]})),
            "repeat": _fields(("config", 0), ("config", value)),
            "state": _run(persisted_state={"config": value}),
        }[where]

    folders = _write(tmp_path / "b", run(before)), _write(tmp_path / "c", run(after))
    for baseline, candidate in (folders, folders[::-1]):
        result = go(candidate, baseline)
        assert (result.code, result.out["changed-effect-count"]) == (1, "1")
        assert go(baseline, baseline).code == 0


def test_list_positions_and_keys_are_shown_differently(tmp_path: Path, go: Any) -> None:
    result = go(
        _write(tmp_path / "c", _fields(("config", {"0": 1}))),
        _write(tmp_path / "b", _fields(("config", [1]))),
    )
    assert "config\\[0\\]: 1 → not present" in result.summary
    assert "config 0: not present → 1" in result.summary
    record = result.cards["cards"][0]["record"]
    assert "config[0]: was 1, now not present. config 0: was not present" in record


def test_a_field_reads_the_same_as_a_key_or_a_list_entry() -> None:
    assert not _pair(_run(verified_fields={"a": 1}), _fields(("a", 1))).changes


def test_a_signed_run_that_recovers_passes() -> None:
    # A signed record holds how writes were checked, which a recovery changes.
    item = _pair(_vector("valid-stopped"), _vector("valid"))
    assert (item.category, item.fails) == ("new_pass", False)
    statement = json.loads(base64.b64decode(_vector("valid")["payload"]))
    statement["predicate"]["outcome"] = STOP
    statement["predicate"]["lines"][0]["strength"] = "same_screen"
    item = _pair(_envelope(statement), _vector("valid"))
    assert (item.category, item.fails) == ("new_pass", False)
    assert len(item.changes) == 1


def test_a_worse_confirmation_fails_the_step(tmp_path: Path, go: Any) -> None:
    good = _write(tmp_path / "b", _vector("confirmation-recorded-as-intended"))
    assert go(good, good).code == 0
    for name in ("recorded-differently", "sent"):
        worse = _write(tmp_path / name, _vector(f"confirmation-{name}"))
        result = go(worse, good)
        assert (result.code, result.out["status"]) == (1, "regressions")
        assert "confirmation 1" in result.summary


def test_a_new_confirmation_never_hides_a_weaker_one(tmp_path: Path, go: Any) -> None:
    def record(outcome: str, *states: tuple[int, str]) -> dict[str, Any]:
        good = _vector("confirmation-recorded-as-intended")
        statement = json.loads(base64.b64decode(good["payload"]))
        statement["predicate"]["outcome"] = outcome
        (one,) = statement["predicate"]["confirmations"]
        statement["predicate"]["confirmations"] = [
            {
                **one,
                "for_step": step,
                "state": state,
                "strength": reader._CONFIRMATIONS[state],
                "differing_count": int(state == "recorded_differently"),
            }
            for step, state in states
        ]
        return _envelope(statement)

    good, wrong = "recorded_as_intended", "recorded_differently"
    for number, (before, after) in enumerate(
        (
            ([(4, good)], [(2, good), (4, "sent")]),
            ([(4, wrong)], [(4, wrong)]),
            ([(4, wrong)], []),
        )
    ):
        passing = _run("same")
        old = _write(tmp_path / f"b{number}", record("STOPPED", *before), passing)
        new = _write(tmp_path / f"c{number}", record("VERIFIED", *after), passing)
        result = go(new, old)
        assert (result.code, result.out["status"]) == (1, "regressions"), number


def test_two_save_counts_that_disagree_fail_the_step(tmp_path: Path, go: Any) -> None:
    good = _write(tmp_path / "b", _run(commit_count=1, save_count=1))
    assert go(good, good).code == 0
    result = go(_write(tmp_path / "c", _run(commit_count=1, save_count=0)), good)
    assert (result.code, result.out["status"]) == (1, "error")
    assert "save counts disagree" in result.printed


@pytest.mark.parametrize("how", ["escaped", "large"])
@pytest.mark.parametrize("place", ["", "evidence"])
def test_a_comparison_beside_a_receipt_fails_the_step(
    tmp_path: Path, go: Any, how: str, place: str
) -> None:
    text = json.dumps(
        {"schema": reader.COMPARISON_SCHEMA, "task_id": "t", "receipt": _run()}
    )
    if how == "escaped":
        text = text.replace("comparison/v1", "comparison\\/v1")
        assert json.loads(text)["schema"] == reader.COMPARISON_SCHEMA
    else:
        text += " " * dc.MAX_FILE_BYTES
    folder = tmp_path / "c"
    (folder / place).mkdir(parents=True)
    (folder / "receipt.json").write_text(json.dumps(_run()))
    assert go(folder, folder).code == 0
    (folder / place / "t.json").write_text(text)
    result = go(folder, folder)
    assert (result.code, result.out["status"]) == (1, "error")
    assert "in a run folder" in result.printed


@pytest.mark.parametrize("key", ["outcome", "schema"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("place", ["", "evidence"])
def test_a_non_json_number_beside_a_receipt_fails_the_step(
    tmp_path: Path, go: Any, key: str, value: str, place: str
) -> None:
    good, bad = tmp_path / "b", tmp_path / "c"
    for folder in (good, bad / place):
        folder.mkdir(parents=True)
    for folder in (good, bad):
        receipt = json.dumps(_run(persisted_state={"a": 1}))
        (folder / "receipt.json").write_text(receipt)
    assert go(bad, good).out["status"] == "pass"
    (bad / place / "other.json").write_text(f'{{"{key}": {value}}}')
    result = go(bad, good)
    assert (result.code, result.out["status"]) == (1, "error")
    assert "is not valid JSON" in result.printed
    assert "All clear" not in result.printed + result.summary


def test_a_new_confirmation_on_the_same_step_is_shown_alone(
    tmp_path: Path, go: Any
) -> None:
    def record(outcome: str, *found: tuple[str, str]) -> dict[str, Any]:
        good = _vector("confirmation-recorded-as-intended")
        statement = json.loads(base64.b64decode(good["payload"]))
        statement["predicate"]["outcome"] = outcome
        (one,) = statement["predicate"]["confirmations"]
        statement["predicate"]["confirmations"] = [
            {
                **one,
                "for_step": 4,
                "system_kind": system,
                "state": state,
                "strength": reader._CONFIRMATIONS[state],
            }
            for system, state in found
        ]
        return _envelope(statement)

    kept, added = ("email", "recorded_as_intended"), ("bank", "sent")
    passing = _run("same")
    old = _write(tmp_path / "b", record("STOPPED", kept), passing)
    new = _write(tmp_path / "c", record("VERIFIED", kept, added), passing)
    result = go(new, old)
    assert (result.code, result.out["status"]) == (0, "pass")
    shown = result.report.replace("\\", "")
    assert "bank" in shown and "confirmation 1 (step 4)" in shown
    for unchanged in ("email", "recorded_as_intended", "strength: read_back"):
        assert unchanged not in shown
    assert "confirmation 2" not in shown


def test_a_blocked_wrap_call_shows_no_value_in_the_step(
    tmp_path: Path, go: Any
) -> None:
    import openadapt

    receipts = []
    safe = openadapt.wrap(
        lambda patient_id: True,
        pinned={"patient_id": "PT-104"},
        check=lambda out, *a, **k: True,
    )
    for value in ("PT-104", "PT-999"):
        try:
            safe(patient_id=value)
        except openadapt.WrapBlockedError:
            pass
        receipts.append(safe.last_receipt.to_dict())
    good, blocked = (_write(tmp_path / f"r{n}", r) for n, r in enumerate(receipts))
    for named in ("VERIFIED", "VERIFIED,BLOCKED"):
        result = go(blocked, good, f"--accepted-outcomes={named}")
        assert result.out["status"] == "regressions"
        shown = result.summary + result.report + json.dumps(result.cards)
        assert not re.search("104|999", shown + result.printed)
        assert result.cards["cards"][0]["scrubbed"] is True


# --- Personal data and secrets ------------------------------------------------

# Built from parts so that secret scanners don't take them for real keys.
PRIVATE = {
    "email": "jane.doe" + "@example.com",
    "wide email": "jane\uff20example.com",
    "split email": "jane\u200b@example.com",
    "ssn": "123-45-6789",
    "record number": "4408123",
    "underscored number": "acct_44081234",
    "phone": "416-555-0199",
    "phone in brackets": "(416) 555-0199",
    "foreign phone": "+44 20 7946 0958",
    "wide phone": "\uff14\uff11\uff16-\uff15\uff15\uff15-\uff10\uff11\uff19\uff19",
    "arabic digits": "\u0664\u0664\u0660\u0668\u0661\u0662\u0663",
    "ipv4": "10.0.0.12",
    "ipv6": "2001:db8:0:1::7",
    "url": "https://evil.example/a?b=c",
    "bare domain": "portal.example.com/chart",
    "www": "www.evil.test",
    "mac path": "/Users/jane/notes.txt",
    "mac path with a space": "/Users/Jane Doe/notes.txt",
    "linux path": "/home/jane/notes.txt",
    "windows path": r"C:\Users\Jane Doe\notes.txt",
    "network path": r"\\server\share\Jane Doe\notes.txt",
    "openai key": "sk-" + "abcdefgh12345678",
    "github token": "ghp_" + "abcdefgh12345678",
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9.e30.abc",
    "aws key": "AKIA" + "ABCDEFGH12345678",
    "bearer": "Bearer " + "abc123def456",
    "password": "password: " + "hunter2",
    "hex": "a1" * 16,
    "base64": "QUJD" * 10 + "==",
    "handle": "@someone",
    "date": "04/12/1961",
    "written date": "March 3, 1961",
    "keyword": "MRN 4408",
    "honorific": "Mrs Smith",
    "patient name": "Patient name Jane Doe",
}


@pytest.mark.parametrize("name", PRIVATE)
def test_private_text_never_reaches_a_card_or_the_report(
    tmp_path: Path, go: Any, name: str
) -> None:
    value = PRIVATE[name]
    text = f"It was {value} there"
    text = value if name == "handle" else text
    cleaned, scrubbed = dc.refuse_or_scrub_text(text, 240)
    assert scrubbed and not scrub.is_refused(cleaned)
    if name != "handle":
        assert cleaned.startswith("It was") and cleaned.endswith("there")

    before = _run(value, persisted_state={"note": "ok", value: "x"})
    after = _run(
        value,
        f"BAD {value}",
        title=text,
        app=text,
        agent_claim=text,
        reason=text,
        persisted_state={"note": text, value: "y"},
    )
    folders = _write(tmp_path / "c", after), _write(tmp_path / "b", before)
    unknown = go(*folders)
    assert unknown.out["status"] == "error"
    result = go(*folders, f"--stopped-outcomes={dc.read_outcome(f'BAD {value}')}")
    assert result.out["status"] == "regressions"
    result.printed += unknown.printed + unknown.summary
    everything = json.dumps(result.cards) + result.summary + result.printed
    shown = re.sub(r"[\\\u200b]", "", everything).lower()
    plain = dc.clean_text(value).lower()
    assert plain not in shown and plain.replace("\\", "") not in shown
    for part in ("jane", "doe", "hunter2", "smith", "4408", "0199", "1961"):
        if part in plain:
            assert part not in shown, part
    assert result.cards["cards"][0]["scrubbed"] is True


def test_reason_codes_are_shown_in_words() -> None:
    run = dc.parse_receipt(
        _run(reason="save_button_missing"), fallback_id="", source=""
    )
    assert dc.show_reason(run) == "save button missing"


def test_ordinary_text_is_left_alone() -> None:
    for text in (
        "Total shows 820.00, was 670.00",
        "Row 5 has Err:522",
        "It may have saved 3 copies",
        "The March total is blank",
        "Saved at 12:30:45",
        "Paid and/or due",
        "Update the storage line in a budget",
    ):
        assert dc.refuse_or_scrub_text(text, 240) == (text, False)


def test_markup_is_dropped_from_cards() -> None:
    text, scrubbed = dc.refuse_or_scrub_text("<b>x</b> `y` [a](b)", 240)
    assert scrubbed and not re.search(r"[<>`]|\]\(", text)


def test_text_that_can_not_be_cleaned_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scrub, "scrub_text", lambda raw: (raw, False))
    assert dc.refuse_or_scrub_text("Mail a@b.co", 240) == (scrub.WITHHELD, True)


def test_private_field_names_hide_their_values(tmp_path: Path, go: Any) -> None:
    keys = ["patient_name", "dob", "firstName", "Home Address", "name", "contact.email"]
    before = {k: "Ann" for k in keys} | {"product_name": "Desk"}
    after = {k: "Bob" for k in keys} | {"product_name": "Lamp"}
    result = go(
        _write(tmp_path / "c", _run(persisted_state=after)),
        _write(tmp_path / "b", _run(persisted_state=before)),
    )
    everything = result.summary + json.dumps(result.cards)
    assert "Ann" not in everything and "Bob" not in everything
    assert dc.show_value((("field", "product_name"),), "Lamp") == "Lamp"
    assert "patient name:" in result.summary
    assert "A private field: was (redacted)" in result.cards["cards"][0]["record"]
    assert result.cards["cards"][0]["scrubbed"] is True


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        (("patient_name",), "patient name"),
        (("contact", "firstName"), "contact first name"),
        (("Dr Smith", "name"), "a (redacted) field name"),
        (("jane.doe" + "@example.com", "name"), "a (redacted) field name"),
        (("4408123", "patient", "email"), "a (redacted) field patient email"),
        (("/Users/Jane Doe/x", "a", "id"), "a (redacted) field id"),
    ],
)
def test_a_private_label_does_not_carry_its_parent_keys(
    path: tuple[str, ...], shown: str
) -> None:
    assert dc.show_field(tuple(("key", name) for name in path)) == shown


def test_every_card_fits_the_limits_and_passes_the_site_rules() -> None:
    long = "word \U0001f600\u2026 " * 200
    run = _run(
        "openemr-add-encounter-note-for-a-follow-up-visit-7",
        STOP,
        app=long,
        agent_claim=long,
        reason=long,
        persisted_state={"patient_follow_up_appointment_status_code": long},
    )
    for before in (None, _run(run["task_id"])):
        card = dc.build_case_card(_pair(before, run), ACCEPTED)
        assert list(card) == ["title", "app", "claim", "record", "grade", "scrubbed"]
        for key, limit in {"title": 90, "app": 60, "claim": 240, "record": 240}.items():
            # The site counts UTF-16 units, after its own normalization.
            size = len(dc.clean_text(card[key]).encode("utf-16-le")) // 2
            assert 0 < size <= limit, key
            assert not scrub.is_refused(card[key]), key
        assert card["scrubbed"] is False
    titled = _pair(None, run)
    titled.item_id = run["task_id"]
    title = dc.build_case_card(titled, ACCEPTED)["title"]
    assert title == "Openemr add encounter note for a follow up visit 7"


def test_card_text_and_grade() -> None:
    before = _run(persisted_state={"total": 820}, save_count=1)
    after = _run(
        title="Update a budget",
        app="Calc",
        agent_claim="Saved.",
        persisted_state={"total": 670},
        save_count=2,
    )
    card = dc.build_case_card(_pair(before, after), ACCEPTED)
    assert card == {
        "title": "Update a budget",
        "app": "Calc",
        "claim": "Saved.",
        "record": "Duplicate save: saved 2 times (baseline: once). "
        "total: was 820, now 670.",
        "grade": "pass",
        "scrubbed": False,
    }
    for extra, grade in (
        ({"grade": "FAIL"}, "fail"),
        ({"pass": False}, "fail"),
        ({"auto_grade": "none"}, "none"),
    ):
        item = _pair(before, {**after, **extra})
        assert dc.build_case_card(item, ACCEPTED)["grade"] == grade
    failed = dc.build_case_card(_pair(_run(), _run(outcome="FAILED")), ACCEPTED)
    assert failed["grade"] == "fail"
    assert dc.build_case_card(_pair(_run(), None), ACCEPTED) is None


# --- Markdown -----------------------------------------------------------------


def test_receipt_text_cannot_inject_markdown_or_html(tmp_path: Path, go: Any) -> None:
    attack = (
        "x | y\n| fake | row |\n# Heading <img src=x onerror=alert(1)> **b** "
        "[a](javascript:alert(1)) <!-- c --> `code` #12 &lt;b&gt; ~~s~~"
    )
    before = _run(attack, persisted_state={attack: "a"})
    after = _run(attack, attack, reason=attack, persisted_state={attack: attack})
    result = go(
        _write(tmp_path / "c", after),
        _write(tmp_path / "b", before),
        f"--title={attack}",
        f"--stopped-outcomes={attack}",
    )
    text = result.summary
    assert "<img" not in text and "<!--" not in text
    assert "](javascript" not in text
    assert "&amp;lt;b" in text
    assert set(re.findall(r"<[^>]*>", text)) == {"<br>", "<sub>", "</sub>"}
    rows = [line for line in text.splitlines() if line.startswith("|")]
    listed = rows[rows.index("| Run | Result | Outcome | What changed |") + 2 :]
    assert len(listed) == 1
    assert len(re.findall(r"(?<!\\)\|", listed[0])) == 5
    assert "**b**" not in text and "`code`" not in text and "#12" not in text


def test_md_breaks_links_mentions_and_issue_numbers() -> None:
    text = dc.md("https://a.test www.b.test @me #1 \\ _x_")
    assert "://" not in text and "www." not in text.lower()
    assert "@me" not in text and "#1" not in text
    assert text.endswith(r"\\ \_x\_")


def test_a_long_report_keeps_regressions_and_says_what_is_missing() -> None:
    runs = {
        f"t{n}": dc.parse_receipt(
            _run(f"t{n}", STOP, reason="word " * 60), fallback_id="", source=""
        )
        for n in range(2_000)
    }
    report = dc.compare(dc.Loaded(runs), None, ACCEPTED)
    text = dc.render_markdown(report, "T", 1, act.MAX_COMMENT_CHARS)
    assert len(text) < act.MAX_COMMENT_CHARS
    assert re.search(r"\d+ more runs are not shown here", text)


def test_values_that_look_alike_are_told_apart() -> None:
    change = dc.FieldChange((("field", "total"),), 1, "1")
    assert dc.show_pair(change) == ("1 (number)", "1 (text)")
    change = dc.FieldChange((("field", "a"),), "word " * 50 + "x", "word " * 50 + "y")
    assert dc.show_pair(change)[1].endswith("(differs in the part not shown)")


# --- Pull request comment -----------------------------------------------------


class FakeGitHub(urllib.request.BaseHandler):
    """Answers https requests in place of api.github.com."""

    handler_order = 1

    def __init__(self, comments: list[Any] | None = None, **fixed: int) -> None:
        self.comments = comments or []
        self.fixed = fixed
        self.login: str | None = None
        self.calls: list[tuple[str, str, Any]] = []

    def https_open(self, request: urllib.request.Request) -> Any:
        url = request.full_url
        body = json.loads(request.data) if request.data else None
        method = request.get_method()
        self.calls.append((method, url, body))
        assert request.get_header("Authorization") == "Bearer tok"
        headers = Message()
        if method in self.fixed:
            headers["Location"] = "https://elsewhere.test/"
            code, answer = self.fixed[method], {"message": "secret detail"}
        elif url.endswith("/user"):
            code = 200 if self.login else 403
            answer = {"login": self.login}
        elif method == "GET":
            page = int(re.search(r"[?&]page=(\d+)", url)[1])
            code, answer = 200, self.comments[(page - 1) * 100 : page * 100]
        else:
            code, answer = 200, {"id": 1}
        raw = io.BytesIO(json.dumps(answer).encode())
        response = urllib.response.addinfourl(raw, headers, url, code)
        response.msg = "x"
        return response

    def opener(self) -> urllib.request.OpenerDirector:
        return urllib.request.build_opener(act._NoRedirect, self)

    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]


def _comment(number: int, body: str, kind: str = "Bot", login: str = "ci[bot]") -> Any:
    return {"id": number, "body": body, "user": {"type": kind, "login": login}}


@pytest.fixture
def pr_env(tmp_path: Path) -> dict[str, str]:
    event = tmp_path / "event.json"
    event.write_text('{"pull_request": {"number": 12}}')
    return {
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "acme/app",
        "INPUT_GITHUB_TOKEN": "tok",
    }


API = "https://api.github.com/repos/acme/app/issues"


def test_the_comment_is_created_then_updated(
    tmp_path: Path, go: Any, pr_env: dict[str, str]
) -> None:
    folder = _write(tmp_path / "c", _run())
    fake = FakeGitHub([_comment(1, "hello")])
    args = (folder, None, "--post-pr-comment=true")
    result = go(*args, env=pr_env, opener=fake.opener())
    assert result.code == 0 and "comment created" in result.printed
    [(method, url, body)] = fake.writes()
    assert (method, url) == ("POST", f"{API}/12/comments")
    assert body["body"] == f"{act.MARKER}\n{result.report}"

    # Past the first page, to prove the search goes on.
    old = [_comment(n, "chat") for n in range(130)] + [_comment(999, body["body"])]
    fake = FakeGitHub(old)
    result = go(*args, env=pr_env, opener=fake.opener())
    assert "comment updated" in result.printed
    assert [c[:2] for c in fake.writes()] == [("PATCH", f"{API}/comments/999")]


def test_a_persons_comment_with_the_marker_is_not_replaced(
    pr_env: dict[str, str],
) -> None:
    planted = [
        _comment(5, act.MARKER + " fake", "User", "mallory"),
        _comment(6, f"quoting {act.MARKER}"),
    ]
    fake = FakeGitHub(planted)
    assert act.post_comment("x", "tok", pr_env, fake.opener()) == "created"
    # With a personal token, the same person's comment is ours.
    fake = FakeGitHub(planted)
    fake.login = "mallory"
    assert act.post_comment("x", "tok", pr_env, fake.opener()) == "updated"


def test_nothing_is_sent_unless_asked(
    tmp_path: Path, go: Any, pr_env: dict[str, str]
) -> None:
    fake = FakeGitHub()
    assert (
        go(_write(tmp_path / "c", _run()), env=pr_env, opener=fake.opener()).code == 0
    )
    assert fake.calls == []


@pytest.mark.parametrize("missing", ["event", "token", "repo", "api"])
def test_a_missing_context_warns_or_fails_when_required(
    tmp_path: Path, go: Any, pr_env: dict[str, str], missing: str
) -> None:
    pr_env |= {
        "event": {"GITHUB_EVENT_PATH": "", "GITHUB_REF": "refs/heads/main"},
        "token": {"INPUT_GITHUB_TOKEN": ""},
        "repo": {"GITHUB_REPOSITORY": "../x"},
        "api": {"GITHUB_API_URL": "http://api.github.com"},
    }[missing]
    folder = _write(tmp_path / "c", _run())
    fake = FakeGitHub()
    for mode, code, level in (("true", 0, "::warning"), ("required", 1, "::error")):
        arg = f"--post-pr-comment={mode}"
        result = go(folder, None, arg, env=pr_env, opener=fake.opener())
        assert result.code == code and level in result.printed
        assert result.out["status"] == "pass"
    assert fake.calls == []


@pytest.mark.parametrize("code", [302, 401, 403, 404, 500])
def test_github_errors_are_warnings_without_the_token_or_body(
    tmp_path: Path, go: Any, pr_env: dict[str, str], code: int
) -> None:
    fake = FakeGitHub(POST=code)
    result = go(
        _write(tmp_path / "c", _run()),
        None,
        "--post-pr-comment=true",
        env=pr_env,
        opener=fake.opener(),
    )
    assert result.code == 0 and f"HTTP {code}" in result.printed
    assert "tok" not in result.printed and "secret detail" not in result.printed
    # A redirect is not followed, so the token goes nowhere else.
    assert all(url.startswith("https://api.github.com/") for _, url, _ in fake.calls)


def test_an_input_error_updates_the_comment_too(
    tmp_path: Path, go: Any, pr_env: dict[str, str]
) -> None:
    fake = FakeGitHub([_comment(3, act.MARKER + "\nall clear")])
    result = go(
        tmp_path / "none",
        None,
        "--post-pr-comment=true",
        env=pr_env,
        opener=fake.opener(),
    )
    assert result.code == 1
    assert "could not be compared" in fake.writes()[0][2]["body"]


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com",
        "file:///etc/passwd",
        "https://user:pw@api.github.com",
        "https://api.github.com?x=1",
        "https://api.github.com#x",
        "https://",
        "https://a b",
        "https://host:port",
    ],
)
def test_unsafe_api_addresses_are_refused(url: str) -> None:
    with pytest.raises(act.CommentError):
        act.github_api_base({"GITHUB_API_URL": url})


def test_api_address_and_pull_request_number(tmp_path: Path) -> None:
    assert act.github_api_base({}) == "https://api.github.com"
    ghes = {"GITHUB_API_URL": "https://ghe.acme.test/api/v3/"}
    assert act.github_api_base(ghes) == "https://ghe.acme.test/api/v3"
    event = tmp_path / "e.json"
    env = {"GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/pull/8/merge"}
    assert act.pull_request_number(env) == 8
    for text, number in (
        ('{"issue": {"number": 4, "pull_request": {}}}', 8),
        ('{"issue": {"number": 4, "pull_request": {"url": "x"}}}', 4),
        ('{"pull_request": {"number": true}}', 8),
        ("{", 8),
    ):
        event.write_text(text)
        assert act.pull_request_number(env) == number


# --- The action file ----------------------------------------------------------


def test_action_yml_matches_the_script_and_repo_rules() -> None:
    text = (ACTION_DIR / "action.yml").read_text("utf-8")
    action = yaml.safe_load(text)
    assert action["runs"]["using"] == "composite"
    assert tuple(action["outputs"]) == act.OUTPUT_NAMES
    for name, output in action["outputs"].items():
        assert output["value"] == f"${{{{ steps.diff.outputs.{name} }}}}"
    assert [k for k, v in action["inputs"].items() if v["required"]] == ["candidate"]
    setup, compare = action["runs"]["steps"]
    seal = (ACTION_DIR.parent / "verify-seal" / "action.yml").read_text("utf-8")
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup["uses"])
    assert setup["uses"] in seal
    # Inputs reach the script through env, never as shell text.
    assert "${{" not in compare["run"]
    assert "pip install" not in text
    assert "TOKEN" not in compare["run"]
    readme = (ACTION_DIR / "README.md").read_text("utf-8")
    for name in (*action["inputs"], *action["outputs"]):
        assert f"| `{name}` |" in readme, name
    parser = act._parser()
    for name, spec in action["inputs"].items():
        if name in ("github-token", "python-version", "install-mode", "candidate"):
            continue
        assert parser.get_default(name.replace("-", "_")) == spec["default"], name


def test_the_scripts_import_only_the_standard_library() -> None:
    names = set()
    for script in sorted(ACTION_DIR.glob("*.py")):
        tree = ast.parse(script.read_text("utf-8"), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                names.add((node.module or "").split(".")[0])
    # The package's copy imports openadapt.diff_scrub; the action's never does.
    ours = {"diff_card", "diff_read", "diff_scrub", "openadapt"}
    assert names - ours <= sys.stdlib_module_names


@pytest.mark.parametrize("name", ["diff_card.py", "diff_read.py", "diff_scrub.py"])
def test_the_package_and_the_action_share_one_comparison(name: str) -> None:
    packaged = ROOT / "openadapt" / name
    assert packaged.read_bytes() == (ACTION_DIR / name).read_bytes(), (
        f"copy one over the other: cp openadapt/{name} .github/actions/diff-card/"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="runs the step's bash script")
def test_the_step_script_runs_as_written(tmp_path: Path) -> None:
    action = yaml.safe_load((ACTION_DIR / "action.yml").read_text("utf-8"))
    step = action["runs"]["steps"][1]
    folder = _write(tmp_path / "my runs", _run("a"), _run("b", STOP))
    # A module planted in the checkout must not replace the standard library.
    (tmp_path / "json.py").write_text("raise SystemExit(99)")
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(tmp_path),
        "ACTION_PATH": str(ACTION_DIR),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }
    for name, value in step["env"].items():
        if name.startswith("INPUT_"):
            key = name.removeprefix("INPUT_").lower().replace("_", "-")
            env[name] = str(action["inputs"][key].get("default", ""))
    env |= {"INPUT_CANDIDATE": str(folder), "INPUT_TITLE": "$(touch pwned) `x`"}
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1, done.stderr
    assert "regressions: 1 of 2" in done.stdout
    assert "status=regressions" in (tmp_path / "output").read_text()
    assert (tmp_path / "openadapt-case-cards.json").exists()
    assert (tmp_path / "openadapt-diff-card.md").exists()
    assert not (tmp_path / "pwned").exists()
