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
from openadapt_flow.compile_agent.pipeline import (
    CONFIRMED_FILE,
    RUN1_VALUES_FILE,
    FirstRunCompiler,
    _canary_stamp_param,
    _canary_would_collide,
    _write_run1_values,
)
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


# -- 1. a suffix only when an earlier record could match ------------------------------


def test_a_suffix_is_needed_only_when_a_record_already_matches(tmp_path: Path) -> None:
    path = _confirmed(
        tmp_path,
        {
            "list": {"literal": "demo"},
            "note": {"param": "note"},
            "state": {"param": "state", "map": {"Ohio": "OH"}},
        },
    )
    row = {"note": "Canary  note", "state": "Ohio"}
    # Nothing there yet (a first wrap): the values are saved as written.
    assert not _canary_would_collide(path, [], row)
    assert not _canary_would_collide(
        path, [{"list": "demo", "note": "Follow-up"}, {"list": "other"}], row
    )
    # An earlier canary's record (case and spacing aside) would match too.
    assert _canary_would_collide(path, [{"list": "demo", "note": "canary note"}], row)
    # Another list's record never matches the claim's literal.
    assert not _canary_would_collide(path, [{"list": "x", "note": "Canary note"}], row)


def test_a_stored_number_collides_with_the_same_value_as_decimal_text(
    tmp_path: Path,
) -> None:
    # The SQL record check reads "2.00" as the stored number 2
    # (record_matches(text_numbers=True)), so the canary needs its suffix.
    path = _confirmed(tmp_path, {"qty": {"param": "qty"}, "note": {"param": "note"}})
    row = {"qty": "2.00", "note": "Canary note"}
    assert _canary_would_collide(path, [{"qty": 2, "note": "Canary note"}], row)
    assert _canary_would_collide(path, [{"qty": 2.0, "note": "canary note"}], row)
    assert not _canary_would_collide(path, [{"qty": 3, "note": "Canary note"}], row)
    # Text stored as text stays exact, as in the check.
    assert not _canary_would_collide(path, [{"qty": "2", "note": "Canary note"}], row)


def test_what_it_cannot_judge_counts_as_a_possible_match(tmp_path: Path) -> None:
    path = _confirmed(tmp_path, {"note": {"param": "note"}})
    assert _canary_would_collide(path, None, {"note": "a"})  # no read
    assert _canary_would_collide(tmp_path / "missing.yaml", [], {"note": "a"})
    routed = tmp_path / "routed.yaml"
    routed.write_text(
        yaml.safe_dump(
            {
                "effects": [
                    {
                        "kind": "record_written",
                        "expected_count": 1,
                        "probe": "surface=a|x",
                        "match": {"note": {"param": "note"}},
                    }
                ]
            }
        )
    )
    assert _canary_would_collide(routed, [], {"note": "a"})


class _Jit:
    def __init__(self) -> None:
        self.saved: list[dict] = []

    def canary_params(self, params, *, principal_id):  # noqa: ANN001
        self.saved.append(dict(params))

    def admit_with_key(self, admitter):  # noqa: ANN001
        return {"outcome": "admitted", "manifest": {"digest": "d"}}


class _Result:
    status = "VERIFIED"
    model_calls = 0
    halt_reason = None
    detail = None


def _compiler(tmp_path: Path, records: list[dict]) -> tuple[FirstRunCompiler, _Jit]:
    """An admit() with its collaborators stubbed: the canary saves nothing."""

    compiler = object.__new__(FirstRunCompiler)
    jit = _Jit()
    out = tmp_path / "task-key" / "compiled"
    out.mkdir(parents=True)
    _confirmed(out, {"list": {"literal": "demo"}, "note": {"param": "note"}})
    (out / "verify.yaml").rename(out / CONFIRMED_FILE)
    _write_run1_values(out / RUN1_VALUES_FILE, {"note": "run 1's note"})

    class Task:
        key = "task-key"
        params = {"note": "str", "password": "str"}

        @staticmethod
        def validate(row):  # noqa: ANN001
            return {k: str(v) for k, v in row.items()}

    class Observer:
        system_of_record = records

    def governed(kind, values, run):  # noqa: ANN001
        run()
        return _Result(), {"receipt": {"outcome": "verified"}}, None

    compiler.__dict__.update(
        cache_dir=tmp_path,
        task=Task,
        observer=Observer,
        expect={"list": "demo"},
        _jit=lambda: jit,
        _confirmed_config=lambda: None,
        _public_params=lambda: ["note"],
        _governed=governed,
        _result=lambda status, detail, **kw: {"status": status, **kw},
    )
    return compiler, jit


def test_admit_suffixes_a_public_input_when_an_earlier_canary_matches(
    tmp_path: Path,
) -> None:
    compiler, jit = _compiler(tmp_path, [{"list": "demo", "note": "canary"}])
    row = {"note": "canary", "password": "a long sign-in value"}
    out = compiler.admit(admitter=object(), canary_params=[row], unique_canaries=True)
    assert out["status"] == "admitted"
    [saved] = jit.saved
    assert saved["note"].startswith("canary oa") and len(saved["note"]) == 15
    assert saved["password"] == row["password"]  # a secret never changes
    [canary] = out["admission"]["canaries"]
    assert canary["stamp"] == {"param": "note", "suffix": saved["note"][-8:]}


def test_admit_saves_the_values_as_written_with_no_earlier_match(
    tmp_path: Path,
) -> None:
    compiler, jit = _compiler(tmp_path, [{"list": "demo", "note": "other"}])
    out = compiler.admit(
        admitter=object(), canary_params=[{"note": "canary"}], unique_canaries=True
    )
    assert jit.saved == [{"note": "canary"}]
    assert "stamp" not in out["admission"]["canaries"][0]


def test_admit_keeps_the_values_when_the_option_is_off(tmp_path: Path) -> None:
    compiler, jit = _compiler(tmp_path, [{"list": "demo", "note": "canary"}])
    compiler.admit(admitter=object(), canary_params=[{"note": "canary"}])
    assert jit.saved == [{"note": "canary"}]


def test_the_terminal_canary_line_names_the_suffix(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from openadapt_flow.compile_agent.cli import _terminal_review

    review = _terminal_review(lambda prompt: "ok")
    shown = {
        "canaries": [
            {
                "status": "VERIFIED",
                "receipt_outcome": "VERIFIED",
                "stamp": {"param": "note", "suffix": "oa1b2c3d"},
            }
        ]
    }
    assert review("admit", shown)
    assert "note ends in oa1b2c3d" in capsys.readouterr().out


def test_the_person_review_canary_line_names_the_suffix() -> None:
    from openadapt_flow.wrap.person_prompts import PersonPrompts

    shown_lines: list[str] = []
    prompts = PersonPrompts(
        person="Pat Example", ask=lambda prompt: "y", out=shown_lines.append
    )
    prompts.agreed = True
    shown = {
        "canaries": [
            {
                "status": "VERIFIED",
                "receipt_outcome": "VERIFIED",
                "stamp": {"param": "note", "suffix": "oa1b2c3d"},
            }
        ]
    }
    assert prompts.review("admit", shown)
    assert any("note ends in oa1b2c3d" in line for line in shown_lines)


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
    # An earlier run made the save: never suggest saving again.
    assert "check the app before you save" in err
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
