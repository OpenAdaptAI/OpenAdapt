"""Three edges of self-serve ``openadapt wrap`` found on staging (Nov 30).

1. Canary values are suffixed per attempt, so a second wrap of a task does
   not find the first canary's record too (the record check still wants
   exactly one).
2. ``status: admitted`` exits 0, with a line saying nothing was saved with
   the caller's inputs when ``verified`` is false.
3. A wrap run prints one plaintext-at-rest line, and the ledger still lists
   every write; strict mode still refuses.

The end-to-end runs on the real synthetic clinic app are in
``tests/e2e/test_wrap_canary_unique_e2e.py``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from openadapt_flow import at_rest, crypto, sealed_set
from openadapt_flow.compile_agent.pipeline import _canary_stamp_param
from openadapt_flow.integrations.agents.recording import TaskSetupError, load_task
from openadapt_flow.wrap.cli import _exit_status

# -- 3. one plaintext line per run ---------------------------------------------


@pytest.fixture
def default_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.MODE_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(at_rest.LEDGER_DIR_ENV, raising=False)
    home = tmp_path / "at-rest-home"
    monkeypatch.setenv(at_rest.HOME_ENV, str(home))
    at_rest._reset_for_tests()
    yield home
    at_rest._reset_for_tests()


def _ledger(home: Path) -> list[dict]:
    path = home / at_rest.LEDGER_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _warnings(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("WARNING")]


def test_a_run_prints_one_line_and_the_ledger_lists_every_write(
    default_mode: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with at_rest.one_warning_line():
        at_rest.unsealed_write("a JIT draft", tmp_path / "program")
        with at_rest.opted_out("a JIT draft"):
            assert at_rest.plaintext_allowed("a recording")
            assert at_rest.plaintext_allowed("a compiled bundle")
        at_rest.unsealed_write("a run directory", tmp_path / "runs" / "canary")
    lines = _warnings(capsys.readouterr().err)
    assert len(lines) == 1, lines
    assert "a JIT draft at" in lines[0]
    assert str(at_rest.ledger_path()) in lines[0]
    assert "strict" in lines[0]
    purposes = [row["purpose"] for row in _ledger(default_mode)]
    assert len(purposes) == 4, purposes
    assert purposes[1:3] == ["a recording", "a compiled bundle"]

    # After the run, each write warns on its own again.
    at_rest.unsealed_write("a report", tmp_path / "report")
    assert len(_warnings(capsys.readouterr().err)) == 1
    assert len(_ledger(default_mode)) == 5


def test_nested_blocks_still_print_one_line(
    default_mode: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with at_rest.one_warning_line():
        at_rest.unsealed_write("one", tmp_path / "a")
        with at_rest.one_warning_line():
            at_rest.unsealed_write("two", tmp_path / "b")
        at_rest.unsealed_write("three", tmp_path / "c")
    assert len(_warnings(capsys.readouterr().err)) == 1
    assert len(_ledger(default_mode)) == 3


def test_strict_mode_still_refuses_inside_a_run(
    default_mode: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(at_rest.MODE_ENV, "strict")
    with at_rest.one_warning_line():
        with pytest.raises(at_rest.AtRestRefused, match="strict"):
            at_rest.unsealed_write("a JIT draft", tmp_path / "program")
    assert _ledger(default_mode) == []
    assert _warnings(capsys.readouterr().err) == []


def test_a_write_the_ledger_cannot_record_is_still_refused_when_quiet(
    default_mode: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with at_rest.one_warning_line():
        at_rest.unsealed_write("first", tmp_path / "a")
        # The second write prints nothing, so its ledger line is its only
        # record: when that can't be written, the write is refused.
        blocked = tmp_path / "not-a-dir"
        blocked.write_text("")
        monkeypatch.setenv(at_rest.LEDGER_DIR_ENV, str(blocked))
        with pytest.raises(at_rest.AtRestRefused, match="ledger"):
            at_rest.unsealed_write("second", tmp_path / "b")
    assert len(_warnings(capsys.readouterr().err)) == 1


# -- 1. which canary input gets the suffix -----------------------------------------


def _confirmed(tmp_path: Path, match: dict) -> Path:
    path = tmp_path / "verify.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "effects": [
                    {
                        "kind": "record_written",
                        "expected_count": 1,
                        "count_new_only": True,
                        "match": match,
                    },
                    # A "nothing else changed" check never decides the suffix.
                    {
                        "kind": "record_written",
                        "expected_count": 0,
                        "match": {"code": {"param": "code"}},
                    },
                ]
            }
        )
    )
    return path


def test_the_suffix_goes_on_the_longest_plain_text_input(tmp_path: Path) -> None:
    path = _confirmed(
        tmp_path,
        {
            "list": {"literal": "demo"},
            "title": {"param": "title"},
            "body": {"param": "body", "stored": "upper"},
        },
    )
    row = {"title": "Canary", "body": "Synthetic canary body"}
    assert _canary_stamp_param(path, ["title", "body"], row) == "body"


def test_typed_secret_and_non_text_inputs_never_get_the_suffix(
    tmp_path: Path,
) -> None:
    path = _confirmed(
        tmp_path,
        {
            "state": {"param": "state", "map": {"Massachusetts": "MA"}},
            "due": {"param": "due", "kind": "date"},
            "email": {"param": "email"},
            "site": {"param": "site"},
            "count": {"param": "count"},
            "password": {"param": "password"},
        },
    )
    row = {
        "state": "Massachusetts",
        "due": "December 1 2026",
        "email": "canary@example.com",
        "site": "https://example.com/a",
        "count": "12",
        "password": "a long secret value here",
    }
    public = ["state", "due", "email", "site", "count"]
    assert _canary_stamp_param(path, public, row) is None


def test_an_input_bound_with_a_map_in_any_claim_is_not_stamped(
    tmp_path: Path,
) -> None:
    path = tmp_path / "verify.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "effects": [
                    {
                        "kind": "record_written",
                        "expected_count": 1,
                        "probe": "surface=a|x",
                        "match": {"label": {"param": "label"}},
                    },
                    {
                        "kind": "record_written",
                        "expected_count": 1,
                        "probe": "surface=b|x",
                        "match": {"label": {"param": "label", "map": {"A b": "1"}}},
                    },
                ]
            }
        )
    )
    assert _canary_stamp_param(path, ["label"], {"label": "A b"}) is None


def test_no_confirmed_checks_means_no_suffix(tmp_path: Path) -> None:
    assert (
        _canary_stamp_param(tmp_path / "missing.yaml", ["note"], {"note": "x"}) is None
    )


# -- 1. the task file turns it on by default -------------------------------------


@pytest.fixture
def task(tmp_path: Path) -> tuple[Path, dict]:
    database = tmp_path / "records.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE entries (id INTEGER PRIMARY KEY, project TEXT, body TEXT)"
        )
    document = {
        "instruction": "Save {body}",
        "parameters": ["body"],
        "url": "http://127.0.0.1:8080/",
        "verifier": {
            "kind": "sql",
            "sqlite_database": str(database),
            "sql_query": "SELECT id, project, body FROM entries",
        },
        "expect": {"project": "demo"},
        "on_screen": ["Demo"],
        "canary_params": [{"body": "canary"}],
        "cache_dir": "cache",
    }
    path = tmp_path / "task.json"
    path.write_text(json.dumps(document))
    return path, document


def test_a_wrap_task_suffixes_canaries_unless_it_opts_out(task) -> None:
    path, document = task
    setup = load_task(path)
    assert setup.cache.unique_canaries is True
    # Not part of which task this is: opting out reuses the same program.
    key = setup.cache.key(setup.instruction, {"body": ""})
    path.write_text(json.dumps({**document, "unique_canaries": False}))
    setup = load_task(path)
    assert setup.cache.unique_canaries is False
    assert setup.cache.key(setup.instruction, {"body": ""}) == key
    assert "unique_canaries" not in setup.cache.common


def test_unique_canaries_must_be_a_boolean(task) -> None:
    path, document = task
    path.write_text(json.dumps({**document, "unique_canaries": "no"}))
    with pytest.raises(TaskSetupError, match="INVALID_TASK_OPTIONS"):
        load_task(path)


# -- 2. exit status ------------------------------------------------------------------


def test_admitted_exits_zero_and_says_nothing_was_saved_with_the_inputs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _exit_status({"status": "admitted", "verified": False}) == 0
    err = capsys.readouterr().err
    assert "admitted" in err and "saved nothing with your inputs" in err
    # The earlier attempt's run 1 made the save: never suggest saving again.
    assert "earlier attempt" in err and "Check the app" in err
    assert "wrap run" not in err


def test_a_verified_run_exits_zero_quietly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _exit_status({"status": "admitted", "verified": True}) == 0
    assert _exit_status({"status": "VERIFIED", "verified": True}) == 0
    assert capsys.readouterr().err == ""


def test_a_read_back_run_1_exits_zero_before_admission() -> None:
    # ``verified`` is this call's own save; ``status`` says what became of it.
    assert _exit_status({"status": "draft", "verified": True}) == 0
    assert _exit_status({"status": "canary_failed", "verified": True}) == 0


@pytest.mark.parametrize(
    "result",
    [
        {"status": "draft", "verified": False},
        {"status": "canary_failed", "verified": False},
        {"status": "RECONCILIATION_REQUIRED", "verified": False},
        {"status": "CACHE_HALTED", "verified": False},
        {"status": "VERIFIED", "verified": "true"},
    ],
)
def test_everything_else_exits_one(result: dict) -> None:
    assert _exit_status(result) == 1
