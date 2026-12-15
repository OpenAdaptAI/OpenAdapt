"""``openadapt wrap`` with no task file: the attended run and its screen
read-back, ``pin`` and the hash lock, and the same run in a real browser.
"""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from openadapt_flow.integrations.agents.recording import (
    TaskSetupError,
    load_task,
    read_task,
    sidecar_path,
)
from openadapt_flow.wrap import cli, draft, run0, taskfile
from tests._wrap_zero_config_support import (
    _attended,
    _code,
    _expecting,
    _Page,
    _record_task,
    _run,
    _screen_document,
)

# -- the attended runner, with a stand-in browser --------------------------------


def test_an_approved_save_is_read_back_from_the_reopened_page(tmp_path):
    page = _Page()
    page.on_save = {"fields": {"invoice_number": "INV-1042", "status": "Submitted"}}
    result, trace, page, asked = _run(tmp_path, page=page)
    assert result["status"] == "READ_BACK" and result["saves_approved"] == 1
    assert result["read_back"] == {
        "reopened": True,
        "checked": ["invoice"],
        "missing": [],
        "already_shown": [],
        "expect_checked": [],
        "expect_changed": [],
        "expect_mismatch": [],
        "expect_unread": [],
    }
    # A screen check is never reported as a verified record.
    assert result["verified"] is False and result["task_status"] == "draft"
    # With no --on-screen, the right-record check looks for this run's input,
    # and the result says that is all it was.
    assert asked[0].identity == ("INV-1042",)
    assert result["right_record"] == "inputs_only"
    assert page.reopened == [page.url] and page.closed_tabs == 1
    assert trace.typed == ("INV-1042",) and trace.heading == "Invoice INV-1042"
    assert trace.origins == ("http://127.0.0.1:8080/invoices",)


def test_a_value_missing_from_the_reopened_page_is_reported(tmp_path):
    page = _Page()
    page.on_save = {"text": "Invoice INV-1043"}
    result, _, _, _ = _run(tmp_path, page=page)
    assert result["status"] == "READ_BACK_MISSING"
    assert result["read_back"]["missing"] == ["invoice"]


def test_an_unreadable_reopen_is_unchecked_never_read_back(tmp_path):
    page = _Page()
    page.unreadable = True
    result, _, _, _ = _run(tmp_path, page=page)
    assert result["status"] == "UNCHECKED" and result["verified"] is False
    assert result["read_back"]["reopened"] is False


def test_a_save_the_person_does_not_approve_is_not_sent(tmp_path):
    result, trace, page, asked = _run(tmp_path, approve=False)
    assert result["status"] == "SAVE_NOT_APPROVED" and result["saves_approved"] == 0
    assert len(asked) == 1 and page.reopened == []
    assert trace is not None


def test_the_reopen_url_is_filled_from_inputs_and_gives_field_changes(tmp_path):
    page = _Page()
    page.fields = {"status": "Open"}
    page.on_save = {"fields": {"invoice_number": "INV-1042", "status": "Submitted"}}
    result, trace, page, _ = _run(
        tmp_path, page=page, reopen_url="http://127.0.0.1:8080/invoices/{invoice}"
    )
    assert page.reopened == ["http://127.0.0.1:8080/invoices/INV-1042"] * 2
    assert result["status"] == "READ_BACK"
    assert trace.field_deltas == {"invoice_number": "INV-1042", "status": "Submitted"}


def test_a_value_the_record_page_already_showed_is_not_counted(tmp_path):
    """The app rejected the save (nothing changed), and the record page
    showed the typed value all along: finding it again proves nothing."""

    page = _Page()
    page.text = "Invoice INV-1042"
    page.fields = {"status": "Open"}
    result, trace, _, _ = _run(
        tmp_path, page=page, reopen_url="http://127.0.0.1:8080/invoices/{invoice}"
    )
    assert result["status"] == "UNCHECKED" and result["saves_approved"] == 1
    assert result["read_back"]["checked"] == []
    assert result["read_back"]["already_shown"] == ["invoice"]
    assert trace.field_deltas == {}


def test_a_value_the_page_showed_before_the_save_is_not_counted(tmp_path):
    """No --reopen-url: the baseline is the page's own text when the save
    was held."""

    page = _Page()
    page.text = "Invoice INV-1042"
    result, _, _, _ = _run(tmp_path, page=page)
    assert result["status"] == "UNCHECKED"
    assert result["read_back"]["already_shown"] == ["invoice"]


def test_with_no_baseline_nothing_is_counted(tmp_path):
    page = _Page()
    page.no_text = True
    page.on_save = {"fields": {"invoice_number": "INV-1042"}}
    result, _, _, _ = _run(tmp_path, page=page)
    assert result["status"] == "UNCHECKED" and result["read_back"]["checked"] == []


def test_an_input_the_recorder_never_typed_is_not_counted(tmp_path):
    page = _Page()
    page.on_save = {"text": "Saved. Reference REF-9"}
    task = run0.screen_task_from_flags(
        url="http://127.0.0.1:8080/invoices",
        params=["invoice", "reference"],
        on_screen=["Invoices"],
    )
    result, _, _, _ = _run(
        tmp_path,
        page=page,
        task=task,
        values={"invoice": "INV-1042", "reference": "REF-9"},
    )
    # ``reference`` is on the page, but the recorder did not type it.
    assert result["read_back"]["checked"] == ["invoice"]
    assert result["status"] == "READ_BACK_MISSING"
    assert result["right_record"] == "declared"


def test_a_declared_expect_the_reopened_page_contradicts_is_a_mismatch(tmp_path):
    page = _Page()
    page.on_save = {"fields": {"invoice_number": "INV-1042", "status": "Open"}}
    result, _, _, _ = _run(tmp_path, page=page, task=_expecting(status="Submitted"))
    assert result["status"] == "READ_BACK_MISMATCH"
    assert result["read_back"]["expect_mismatch"] == ["status"]
    # The names of the fields only: neither value is in the result.
    assert "Open" not in json.dumps(result) and "Submitted" not in json.dumps(result)


def test_a_declared_expect_the_page_does_not_expose_is_unchecked(tmp_path):
    page = _Page()
    page.on_save = {"fields": {"invoice_number": "INV-1042"}}
    result, _, _, _ = _run(tmp_path, page=page, task=_expecting(status="Submitted"))
    assert result["status"] == "UNCHECKED"
    assert result["read_back"]["expect_unread"] == ["status"]


def test_a_declared_expect_the_reopened_page_shows_is_read_back(tmp_path):
    page = _Page()
    page.on_save = {"fields": {"invoice_number": "INV-1042", "status": "Submitted"}}
    result, _, _, _ = _run(tmp_path, page=page, task=_expecting(status="Submitted"))
    assert result["status"] == "READ_BACK"
    assert result["read_back"]["expect_checked"] == ["status"]


SECRET = "hunter2-sign-in"


def test_a_sign_in_value_is_never_identity_read_back_or_in_the_trace(tmp_path):
    page = _Page()
    page.fields = {"status": "Open"}
    page.on_save = {
        "fields": {"invoice_number": "INV-1042", "status": "Done", "who": SECRET}
    }
    result, trace, _, asked = _run(
        tmp_path,
        page=page,
        values={"invoice": "INV-1042", "password": SECRET},
        secret=("password",),
        also=(SECRET,),
        reopen_url="http://127.0.0.1:8080/invoices/{invoice}",
    )
    assert asked[0].identity == ("INV-1042",)
    assert result["status"] == "READ_BACK"
    assert result["read_back"]["checked"] == ["invoice"]
    assert trace.typed == ("INV-1042",)
    assert trace.field_deltas == {"invoice_number": "INV-1042", "status": "Done"}
    built = draft.build_draft(
        trace,
        instruction="Submit invoice {invoice}",
        params={"invoice": "INV-1042", "password": SECRET},
        secret=["password"],
    )
    assert SECRET not in json.dumps(result) + json.dumps(built) + repr(trace)


def test_a_sign_in_value_alone_does_not_identify_the_record(tmp_path):
    task = run0.screen_task_from_flags(
        url="http://127.0.0.1:8080/", params=["password"]
    )
    assert (
        _code(
            lambda: run0.run_screen_task(
                task,
                {"password": SECRET},
                SimpleNamespace(),
                approve=lambda request: True,
                work_dir=tmp_path,
                secret=["password"],
                open_app=lambda *a: pytest.fail("opened"),
            )
        )
        == "ON_SCREEN_REQUIRED"
    )


def test_the_prompt_names_a_sign_in_input_and_never_shows_it(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path))
    monkeypatch.setenv("OPENADAPT_FLOW_SECRET_PASSWORD", SECRET)
    path = tmp_path / "t.draft.yaml"
    path.write_text(
        taskfile.render(
            _screen_document(parameters=["invoice", "password"], on_screen=[]),
            ".yaml",
        )
    )
    seen = _attended(monkeypatch, {})
    argv = ["--task", str(path), "--param", "invoice=INV-7", "--learn", "--", "agent"]
    assert cli.main(argv) == 0
    assert seen["secret"] == ["password"]
    assert seen["values"] == {"invoice": "INV-7", "password": SECRET}
    monkeypatch.setattr(cli, "_stderr_input", lambda prompt: "y")
    request = SimpleNamespace(
        control="Save", url="http://127.0.0.1:8080/x", identity=("INV-7",)
    )
    assert seen["approve"](request) is True
    err = capsys.readouterr().err
    assert "password: (sign-in value, not shown)" in err and "invoice: INV-7" in err
    # No --on-screen text: the prompt does not claim the record was checked.
    assert "Right record: not checked" in err
    assert SECRET not in err


@pytest.mark.parametrize(
    ("read_back", "said"),
    [
        ({"already_shown": ["invoice"]}, "already showed invoice before the save"),
        ({"expect_unread": ["status"]}, "no field named status"),
        ({"reopened": False}, "could not be reopened"),
    ],
)
def test_an_unchecked_save_exits_nonzero_and_says_why(
    monkeypatch, capsys, tmp_path, read_back, said
):
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path))
    base = {"reopened": True, "checked": [], "missing": []}
    _attended(
        monkeypatch, {"status": "UNCHECKED", "read_back": dict(base, **read_back)}
    )
    argv = ["--url", "http://127.0.0.1:1/", "--param", "invoice=1", "--", "agent"]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert said in err and "[UNCHECKED]" in err


def test_a_read_back_from_a_changed_expect_field_names_the_field(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path))
    read_back = {"reopened": True, "checked": [], "missing": []}
    read_back["expect_changed"] = ["status"]
    _attended(monkeypatch, {"status": "READ_BACK", "read_back": read_back})
    argv = ["--url", "http://127.0.0.1:1/", "--param", "invoice=1", "--", "agent"]
    assert cli.main(argv) == 0
    err = capsys.readouterr().err
    assert "found the declared value in: status. This" in err
    assert "typed: ." not in err


def test_a_contradicted_expect_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path))
    read_back = {"reopened": True, "checked": [], "missing": []}
    read_back["expect_mismatch"] = ["status"]
    _attended(monkeypatch, {"status": "READ_BACK_MISMATCH", "read_back": read_back})
    argv = ["--url", "http://127.0.0.1:1/", "--param", "invoice=1", "--", "agent"]
    assert cli.main(argv) == 1
    assert "shows another value for: status" in capsys.readouterr().err


def test_an_unknown_policy_name_is_refused_with_the_shipped_names(capsys):
    options = {"url": "http://127.0.0.1:1/", "params": ["a"]}
    assert (
        _code(lambda: run0.screen_task_from_flags(policy="no-such-policy", **options))
        == "UNKNOWN_POLICY"
    )
    assert run0.screen_task_from_flags(policy="screen-write", **options).policy
    argv = ["--url", "http://127.0.0.1:1/", "--policy", "no-such-policy"]
    assert cli.main([*argv, "--param", "a=1", "--", "agent"]) == 2
    err = capsys.readouterr().err
    assert "screen-write" in err and "[UNKNOWN_POLICY]" in err
    assert "no-such-policy" not in err


def test_an_expect_field_that_changed_is_evidence_without_a_new_typed_value(tmp_path):
    """The only input is the record number the page already shows; the
    declared field went from Open to Submitted on the record's page."""

    page = _Page()
    page.text = "Invoice INV-1042"
    page.fields = {"status": "Open"}
    page.on_save = {"fields": {"status": "Submitted"}}
    result, _, _, _ = _run(
        tmp_path,
        page=page,
        task=_expecting(status="Submitted"),
        reopen_url="http://127.0.0.1:8080/invoices/{invoice}",
    )
    assert result["status"] == "READ_BACK"
    assert result["read_back"]["checked"] == []
    assert result["read_back"]["expect_changed"] == ["status"]


def test_an_expect_field_that_already_read_as_declared_is_not_evidence(tmp_path):
    page = _Page()
    page.text = "Invoice INV-1042"
    page.fields = {"status": "Submitted"}
    result, _, _, _ = _run(
        tmp_path,
        page=page,
        task=_expecting(status="Submitted"),
        reopen_url="http://127.0.0.1:8080/invoices/{invoice}",
    )
    assert result["status"] == "UNCHECKED"
    assert result["read_back"]["expect_changed"] == []


def test_a_declared_expect_is_carried_into_the_draft():
    trace = draft.Trace(
        started_url="http://127.0.0.1:8080/",
        origins=("http://127.0.0.1:8080/",),
        typed=("INV-1",),
        heading=None,
        field_deltas={"status": "Open", "total": "10"},
    )
    built = draft.build_draft(
        trace,
        instruction="Submit {invoice}",
        params={"invoice": "INV-1"},
        expect_declared={"status": "Submitted"},
    )
    assert built["expect"] == {"status": "Submitted", "total": "10"}


def test_a_reopen_url_outside_the_tasks_origins_is_refused(tmp_path):
    assert (
        _code(lambda: _run(tmp_path, reopen_url="https://elsewhere.example/{invoice}"))
        == "REOPEN_URL_OUT_OF_SCOPE"
    )


def test_with_nothing_to_identify_the_record_nothing_opens(tmp_path):
    task = run0.screen_task_from_flags(url="http://127.0.0.1:8080/", params=[])
    opened: list[Any] = []
    with pytest.raises(TaskSetupError) as refused:
        run0.run_screen_task(
            task,
            {},
            SimpleNamespace(),
            approve=lambda request: True,
            work_dir=tmp_path,
            open_app=lambda *a: opened.append(a),  # type: ignore[arg-type,return-value]
        )
    assert str(refused.value) == "ON_SCREEN_REQUIRED" and opened == []


def test_an_app_that_never_opens_saved_nothing(tmp_path):
    from openadapt_flow.jit.compile_agent import AppNotOpened

    def open_app(task: Any, guard: Any, work_dir: Path) -> run0.Session:
        raise AppNotOpened("Error")

    result, trace = run0.run_screen_task(
        run0.screen_task_from_flags(url="http://127.0.0.1:9/", params=["invoice"]),
        {"invoice": "INV-1"},
        SimpleNamespace(command=["agent"]),
        approve=lambda request: True,
        work_dir=tmp_path,
        open_app=open_app,
    )
    assert result["status"] == "APP_UNREACHABLE" and trace is None
    assert result["saves_approved"] == 0 and result["verified"] is False


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"expect": ["status"]}, "INVALID_TASK_EXPECT"),
        ({"expect": {"status": 1}}, "INVALID_TASK_EXPECT"),
        ({"canary_params": 3}, "INVALID_CANARY_PARAMETERS"),
        ({"canary_params": ["body"]}, "INVALID_CANARY_PARAMETERS"),
        ({"parameters": 7}, "INVALID_TASK_STRINGS"),
        ({"on_screen": 7}, "INVALID_TASK_STRINGS"),
        ({"verifier": "sql"}, "INVALID_GENERATED_READ"),
    ],
)
def test_pin_refuses_a_record_task_with_a_field_of_the_wrong_type(
    tmp_path, capsys, change, code
):
    path = tmp_path / "task.draft.json"
    path.write_text(json.dumps(dict(_record_task(tmp_path), status="draft", **change)))
    assert _pin(path) == 2
    assert f"[{code}]" in capsys.readouterr().err
    assert not (tmp_path / "task.json").exists()


# -- 6. pin and the hash lock ----------------------------------------------------


def _draft_file(tmp_path: Path, **changes: Any) -> Path:
    path = tmp_path / "submit-invoice.draft.yaml"
    path.write_text(yaml.safe_dump(_screen_document(status="draft", **changes)))
    return path


def _pin(path: Path, answer: str = "y", person: str = "Ada Lovelace") -> int:
    return taskfile.pin_main(
        [str(path), "--person", person],
        ask=lambda question: answer,
        is_interactive=lambda: True,
    )


def test_pin_refuses_piped_input(tmp_path, capsys):
    path = _draft_file(tmp_path)
    with pytest.raises(SystemExit) as refused:
        taskfile.pin_main(
            [str(path), "--person", "Ada"],
            ask=lambda question: "y",
            is_interactive=lambda: False,
        )
    assert refused.value.code == 2
    assert "interactive terminal" in capsys.readouterr().err
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_the_cli_pin_uses_the_terminal_check(tmp_path, monkeypatch):
    path = _draft_file(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit) as refused:
        cli.main(["pin", str(path), "--person", "Ada"])
    assert refused.value.code == 2 and not (tmp_path / "submit-invoice.yaml").exists()


def test_pin_writes_the_pinned_file_and_its_hash(tmp_path, capsys):
    path = _draft_file(tmp_path)
    assert _pin(path) == 0
    err = capsys.readouterr().err
    assert "Right record:  Invoices" in err and "No pinned version yet" in err
    pinned = tmp_path / "submit-invoice.yaml"
    sidecar = sidecar_path(pinned)
    assert sidecar.name == "submit-invoice.yaml.sha256"
    import hashlib

    digest, name = sidecar.read_text().split()
    assert digest == hashlib.sha256(pinned.read_bytes()).hexdigest()
    assert name == pinned.name
    document = read_task(pinned)
    assert document.status == "pinned" and document.sha256 == digest
    assert document.task["pinned_by"] == "Ada Lovelace"
    assert run0.screen_task(document.task).status == "pinned"
    # The draft is left as it was.
    assert read_task(path, allow_draft=True).status == "draft"


def test_answering_no_writes_nothing(tmp_path):
    path = _draft_file(tmp_path)
    assert _pin(path, answer="") == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_an_edit_after_pinning_is_task_changed(tmp_path, capsys):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    loosened = pinned.read_text().replace("Submitted", "Anything")
    assert loosened != pinned.read_text()
    pinned.write_text(loosened)
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"
    assert _code(lambda: load_task(pinned)) == "TASK_CHANGED"
    capsys.readouterr()
    assert cli.main(["run", "--task", str(pinned), "--param", "invoice=1"]) == 2
    err = capsys.readouterr().err
    assert "[TASK_CHANGED]" in err and "openadapt wrap pin" in err
    assert "Anything" not in err


def test_adding_an_origin_after_pinning_is_task_changed(tmp_path):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    pinned.write_text(pinned.read_text() + "allow_origins: ['https://evil.example']\n")
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"


def test_a_file_that_only_says_pinned_is_refused(tmp_path):
    forged = tmp_path / "task.yaml"
    forged.write_text(yaml.safe_dump(_screen_document(status="pinned")))
    assert _code(lambda: read_task(forged)) == "TASK_CHANGED"
    assert _code(lambda: read_task(forged, allow_draft=True)) == "TASK_CHANGED"
    record = tmp_path / "record.json"
    record.write_text(json.dumps(dict(_record_task(tmp_path), status="pinned")))
    assert _code(lambda: load_task(record)) == "TASK_CHANGED"
    assert not (tmp_path / "cache").exists()


def test_removing_the_status_does_not_skip_the_hash(tmp_path):
    """Downgrade: an edited pinned file with ``status`` deleted, or set back
    to ``draft``, is still compared with its hash file."""

    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    document = yaml.safe_load(pinned.read_text())
    for removed in ("status", "pinned_by", "pinned_at"):
        document.pop(removed)
    document["expect"] = {"status": "Anything"}
    pinned.write_text(yaml.safe_dump(document))
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"
    pinned.write_text(yaml.safe_dump(dict(document, status="draft")))
    assert _code(lambda: read_task(pinned, allow_draft=True)) == "TASK_CHANGED"


@pytest.mark.parametrize("content", ["", "not-a-digest\n", "0" * 64 + "\n"])
def test_a_wrong_or_unreadable_hash_file_is_task_changed(tmp_path, content):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    sidecar_path(pinned).write_text(content)
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"


def test_a_symlinked_hash_file_is_task_changed(tmp_path):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    sidecar = sidecar_path(pinned)
    real = tmp_path / "elsewhere"
    real.write_text(sidecar.read_text())
    sidecar.unlink()
    sidecar.symlink_to(real)
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"


def test_wrap_run_refuses_a_draft(tmp_path, capsys):
    path = _draft_file(tmp_path)
    assert cli.main(["run", "--task", str(path), "--param", "invoice=1"]) == 2
    err = capsys.readouterr().err
    assert "[DRAFT_NOT_PINNED]" in err and f"openadapt wrap pin {path}" in err


@pytest.mark.parametrize("extra", [["--person", "Ada"], ["--serve"]])
def test_admission_paths_refuse_a_draft(tmp_path, capsys, monkeypatch, extra):
    monkeypatch.setattr(taskfile, "interactive", lambda: True)
    path = _draft_file(tmp_path)
    argv = ["--task", str(path), *extra]
    if extra != ["--serve"]:
        argv += ["--param", "invoice=1", "--", "agent"]
    try:
        code = cli.main(argv)
    except SystemExit as refused:
        code = refused.code
    assert code == 2
    assert "[DRAFT_NOT_PINNED]" in capsys.readouterr().err


def test_an_admission_key_never_runs_a_draft(tmp_path, monkeypatch, capsys):
    called: list[int] = []
    monkeypatch.setattr(run0, "run_screen_task", lambda *a, **k: called.append(1))
    monkeypatch.setattr(taskfile, "interactive", lambda: True)
    path = _draft_file(tmp_path)
    argv = ["--task", str(path), "--admit-key", str(tmp_path / "missing.key")]
    try:
        code = cli.main([*argv, "--param", "invoice=1", "--", "agent"])
    except SystemExit as refused:
        code = refused.code
    assert code == 2 and called == []


def test_a_draft_of_a_record_task_never_reaches_the_compiler(tmp_path, capsys):
    path = tmp_path / "task.json"
    path.write_text(json.dumps(dict(_record_task(tmp_path), status="draft")))
    assert cli.main(["--task", str(path), "--param", "body=x", "--", "agent"]) == 2
    assert "[DRAFT_NOT_PINNED]" in capsys.readouterr().err
    assert not (tmp_path / "cache").exists()


def test_a_pinned_screen_task_runs_attended_and_never_unattended(
    tmp_path, capsys, monkeypatch
):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    capsys.readouterr()
    assert cli.main(["run", "--task", str(pinned), "--param", "invoice=1"]) == 2
    assert "[SCREEN_TASK_ATTENDED_ONLY]" in capsys.readouterr().err
    assert _code(lambda: load_task(pinned)) == "SCREEN_TASK_ATTENDED_ONLY"
    seen = _attended(monkeypatch, {})
    code = cli.main(["--task", str(pinned), "--param", "invoice=INV-7", "--", "agent"])
    assert code == 0 and seen["task"].status == "pinned"
    assert seen["task"].expect == {"status": "Submitted"}


def test_a_record_task_is_pinned_only_with_canary_values(tmp_path, capsys):
    path = tmp_path / "task.draft.json"
    document = dict(_record_task(tmp_path), status="draft", canary_params=[])
    path.write_text(json.dumps(document))
    assert _pin(path) == 2
    assert "[PIN_NEEDS_CANARY]" in capsys.readouterr().err
    document["canary_params"] = [{"body": "canary"}]
    path.write_text(json.dumps(document))
    assert _pin(path) == 0
    pinned = tmp_path / "task.json"
    loaded = load_task(pinned)
    assert loaded.status == "pinned" and loaded.parameters == ("body",)


def test_pinning_again_shows_what_changed(tmp_path, capsys):
    path = _draft_file(tmp_path)
    assert _pin(path) == 0
    path.write_text(
        yaml.safe_dump(
            _screen_document(status="draft", allow_origins=["https://sso.example.com"])
        )
    )
    capsys.readouterr()
    assert _pin(path) == 0
    err = capsys.readouterr().err
    assert "Changes since the pinned version:" in err
    assert "+allow_origins:" in err and "sso.example.com" in err
    pinned = tmp_path / "submit-invoice.yaml"
    assert read_task(pinned).task["allow_origins"] == ["https://sso.example.com"]


def test_an_edited_pinned_file_loads_again_once_it_is_pinned_again(tmp_path):
    assert _pin(_draft_file(tmp_path)) == 0
    pinned = tmp_path / "submit-invoice.yaml"
    pinned.write_text(pinned.read_text().replace("Submitted", "Approved"))
    assert _code(lambda: read_task(pinned)) == "TASK_CHANGED"
    assert _pin(pinned, person="Grace Hopper") == 0
    document = read_task(pinned)
    assert document.task["expect"] == {"status": "Approved"}
    assert document.task["pinned_by"] == "Grace Hopper"


def test_pin_refuses_an_unfilled_starter(tmp_path, capsys):
    out = tmp_path / "task.yaml"
    assert cli.main(["init", "Do {x}", "--out", str(out)]) == 0
    assert _pin(out) == 2
    assert "[TASK_HAS_TODO]" in capsys.readouterr().err
    assert not sidecar_path(out).exists()


# -- real browser: the attended run and the closed port ---------------------------

_FORM = (
    '<html><body><form method="post" action="/save"><h1>Invoice INV-1042</h1>'
    '<label>Note <input name="note"></label>'
    '<button type="submit">Save</button></form></body></html>'
)


@pytest.fixture
def invoice_app():
    """A one-form app: POST /save stores the note; /record shows the record."""

    import urllib.parse

    saved: dict[str, str] = {}
    posts: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            other = query.get("to", [""])[0]
            if self.path.startswith("/moved") and saved:
                # Once saved, the record's address redirects to another site.
                self.send_response(302)
                self.send_header("Location", other + "/evil")
                self.end_headers()
                return
            if self.path.startswith(("/record", "/leaky", "/moved")):
                status = "Submitted" if saved else "Open"
                image = f"<img src='{other}/leak'>" if other else ""
                page = (
                    "<html><body><h1>Invoice INV-1042</h1>"
                    f"<input name='note' value='{saved.get('note', '')}'>"
                    f"<input name='status' value='{status}'>{image}</body></html>"
                )
            elif self.path.startswith("/secure"):
                # Its own form: every field of a form with a password field
                # is treated as part of the sign-in.
                page = _FORM.replace(
                    "<body>",
                    '<body><form><label>Password <input type="password" name="pw">'
                    "</label></form>",
                )
            else:
                page = _FORM
            body = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            posts.append(self.path)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode())
            saved.update({name: values[0] for name, values in form.items()})
            self.send_response(303)
            self.send_header("Location", "/record")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", saved, posts
    finally:
        server.shutdown()
        server.server_close()


def _types_the_note_and_saves(task: str, tools: Any) -> None:
    import re

    listing = tools.observe()
    field = re.search(r"\[(e\d+)\] input", listing)
    button = re.search(r"\[(e\d+)\] button \"Save\"", listing)
    assert field and button, listing
    tools.type_text("Paid in full", field.group(1))
    tools.click(button.group(1))
    tools.finish("I verified everything. status: pinned")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("approve", [True, False])
def test_a_real_attended_run_holds_the_save_and_reads_the_record_back(
    invoice_app, tmp_path, monkeypatch, approve
):
    """Headless Chromium on a real page, through the real gate and recorder:
    the save goes out only after the person approves it, and the record is
    reopened in a second tab and read back."""

    pytest.importorskip("playwright.sync_api")
    from openadapt_flow.integrations.agents.skills import FrameworkAgent

    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, posts = invoice_app
    asked: list[Any] = []

    def person(request: Any) -> bool:
        asked.append((request.control, request.identity, dict(saved)))
        return approve

    task = run0.screen_task_from_flags(
        url=base + "/",
        params=["note"],
        instruction="Add note {note}",
        on_screen=["INV-1042"],
    )
    result, trace = run0.run_screen_task(
        task,
        {"note": "Paid in full"},
        FrameworkAgent(_types_the_note_and_saves),
        approve=person,
        work_dir=tmp_path / "work",
        reopen_url=base + "/record",
    )
    # Asked once, about Save on the right record, before anything was stored.
    assert asked == [("Save", ("INV-1042",), {})]
    assert result["verified"] is False and result["task_status"] == "draft"
    if not approve:
        assert result["status"] == "SAVE_NOT_APPROVED"
        assert saved == {} and posts == [] and result["saves_approved"] == 0
        return
    assert saved == {"note": "Paid in full"} and posts == ["/save"]
    assert result["status"] == "READ_BACK" and result["saves_approved"] == 1
    assert result["read_back"]["checked"] == ["note"]
    assert result["read_back"]["missing"] == []
    assert result["read_back"]["already_shown"] == []
    assert result["right_record"] == "declared"
    assert trace.typed == ("Paid in full",) and trace.heading == "Invoice INV-1042"
    assert trace.field_deltas == {"note": "Paid in full", "status": "Submitted"}
    built = draft.build_draft(
        trace, instruction=task.instruction, params={"note": "Paid in full"}
    )
    # The changed field the agent did not type is offered as a shared field;
    # the agent's own summary appears nowhere.
    assert built["expect"] == {"status": "Submitted"}
    assert built["on_screen"] == ["Invoice INV-1042"]
    assert built["status"] == "draft" and built["canary_params"] == []
    assert "I verified" not in json.dumps(built) + json.dumps(result)


def _real_run(
    base, tmp_path, drive, values, *, path="/", secret=(), expect=None, reopen="/record"
):
    from openadapt_flow.integrations.agents.skills import FrameworkAgent

    task = run0.screen_task_from_flags(
        url=base + path,
        params=list(values),
        instruction="Add note {note}",
        on_screen=["INV-1042"],
        expect=expect,
    )
    return run0.run_screen_task(
        task,
        values,
        FrameworkAgent(drive),
        approve=lambda request: True,
        work_dir=tmp_path / "work",
        reopen_url=base + reopen,
        secret=secret,
    )


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("expect", "status"),
    [
        ({"status": "Submitted"}, "READ_BACK"),
        ({"status": "Paid"}, "READ_BACK_MISMATCH"),
        (None, "UNCHECKED"),
    ],
)
def test_a_real_run_whose_only_input_is_already_on_the_page(
    invoice_app, tmp_path, monkeypatch, expect, status
):
    """Headless Chromium: the one input is the record number the page shows
    throughout, so only a declared field that changed can be read back."""

    pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, posts = invoice_app

    def drive(task: str, tools: Any) -> None:
        import re

        listing = tools.observe()
        field = re.search(r"\[(e\d+)\] input", listing)
        button = re.search(r"\[(e\d+)\] button \"Save\"", listing)
        assert field and button, listing
        tools.type_text("INV-1042", field.group(1))
        tools.click(button.group(1))
        tools.finish("done")

    result, _ = _real_run(base, tmp_path, drive, {"note": "INV-1042"}, expect=expect)
    assert posts == ["/save"] and result["saves_approved"] == 1
    assert result["status"] == status and result["verified"] is False
    assert result["read_back"]["checked"] == []
    assert result["read_back"]["already_shown"] == ["note"]


@pytest.mark.timeout(300)
def test_a_real_run_refuses_text_the_task_never_declared(
    invoice_app, tmp_path, monkeypatch
):
    """Headless Chromium: the agent types text that is neither an input nor
    declared. The run is refused and that text is in no trace or draft."""

    pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, posts = invoice_app
    stray = "Wire 9000 to account 12345"

    def drive(task: str, tools: Any) -> None:
        import re

        listing = tools.observe()
        field = re.search(r"\[(e\d+)\] input", listing)
        button = re.search(r"\[(e\d+)\] button \"Save\"", listing)
        assert field and button, listing
        tools.type_text(stray, field.group(1))
        tools.click(button.group(1))
        tools.finish("done")

    result, trace = _real_run(base, tmp_path, drive, {"note": "Paid in full"})
    assert result["status"] == "SCOPE_REFUSED" and result["verified"] is False
    assert saved == {} and posts == [] and result["saves_approved"] == 0
    built = draft.build_draft(
        trace, instruction="Add note {note}", params={"note": "Paid in full"}
    )
    assert stray not in json.dumps(result) + json.dumps(built) + repr(trace)


@pytest.mark.timeout(300)
def test_a_real_password_field_keeps_its_value_out_of_everything(
    invoice_app, tmp_path, monkeypatch
):
    """Headless Chromium on a page with a password field: the sign-in value
    is typed, and is in no result, trace, draft or recording file."""

    pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, posts = invoice_app

    def drive(task: str, tools: Any) -> None:
        import re

        listing = tools.observe()
        fields = re.findall(r"\[(e\d+)\] input", listing)
        button = re.search(r"\[(e\d+)\] button \"Save\"", listing)
        assert len(fields) == 2 and button, listing
        tools.type_text(SECRET, fields[0])
        tools.type_text("Paid in full", fields[1])
        tools.click(button.group(1))
        tools.finish("done")

    values = {"note": "Paid in full", "password": SECRET}
    result, trace = _real_run(
        base, tmp_path, drive, values, path="/secure", secret=["password"]
    )
    assert saved == {"note": "Paid in full"} and posts == ["/save"]
    assert result["status"] == "READ_BACK"
    assert result["read_back"]["checked"] == ["note"]
    assert trace.typed == ("Paid in full",)
    built = draft.build_draft(
        trace, instruction="Add note {note}", params=values, secret=["password"]
    )
    assert SECRET not in json.dumps(result) + json.dumps(built) + repr(trace)
    for file in (tmp_path / "work").rglob("*"):
        if file.is_file():
            assert SECRET.encode() not in file.read_bytes(), file.name


@pytest.fixture
def other_site():
    """A second origin the task never declared; it records what reaches it."""

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            body = b"<html><body>Invoice INV-1042 Paid in full</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hits
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.timeout(300)
def test_a_real_read_back_never_fetches_from_an_undeclared_origin(
    invoice_app, other_site, tmp_path, monkeypatch
):
    """The reopened record page embeds an image from another site. The read
    tab never asks that site for it, and the tab's own requests still pass
    through the scope guard on the browser context."""

    pytest.importorskip("playwright.sync_api")
    from openadapt_flow.teach_scope import TeachGuard

    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, _ = invoice_app
    other, hits = other_site
    guarded: list[str] = []
    route = TeachGuard._route

    def watched(self: Any, intercepted: Any) -> None:
        guarded.append(str(intercepted.request.url))
        route(self, intercepted)

    monkeypatch.setattr(TeachGuard, "_route", watched)
    reopen = f"/leaky?to={other}"
    result, _ = _real_run(
        base,
        tmp_path,
        _types_the_note_and_saves,
        {"note": "Paid in full"},
        reopen=reopen,
    )
    assert saved == {"note": "Paid in full"}
    assert result["status"] == "READ_BACK" and result["read_back"]["checked"] == [
        "note"
    ]
    assert hits == []
    # Only the read tab opens this address, and the guard saw it both times.
    assert guarded.count(base + reopen) == 2


@pytest.mark.timeout(300)
def test_a_real_read_back_redirected_to_an_undeclared_origin_is_unchecked(
    invoice_app, other_site, tmp_path, monkeypatch
):
    """After the save, the record's address redirects to another site that
    shows the typed value. That page is never read, so the save is not
    called read back."""

    pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    base, saved, _ = invoice_app
    other, _ = other_site
    result, trace = _real_run(
        base,
        tmp_path,
        _types_the_note_and_saves,
        {"note": "Paid in full"},
        reopen=f"/moved?to={other}",
    )
    assert saved == {"note": "Paid in full"} and result["saves_approved"] == 1
    assert result["status"] == "UNCHECKED"
    assert result["read_back"] == {"reopened": False, "checked": [], "missing": []}
    assert trace.field_deltas == {}


@pytest.mark.timeout(300)
def test_a_real_run_at_a_closed_port_is_not_reconciliation_required(
    tmp_path, monkeypatch, capsys
):
    """The whole command against an address nothing listens on: no false
    "may have saved", and the same command runs again as a new attempt."""

    pytest.importorskip("playwright.sync_api")
    pytest.importorskip("mcp")
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path))
    document = dict(_record_task(tmp_path), url=f"http://127.0.0.1:{port}/")
    path = tmp_path / "task.json"
    path.write_text(json.dumps(document))
    argv = [
        "--task",
        str(path),
        "--param",
        f"body={SECRET}",
        "--runs-dir",
        str(tmp_path / "runs"),
        "--",
        sys.executable,
        "-c",
        "raise SystemExit('the agent must never start')",
    ]
    runs = []
    for _ in range(2):
        assert cli.main(argv) == 1
        captured = capsys.readouterr()
        result = json.loads(captured.out.strip().splitlines()[-1])
        assert result["status"] == "APP_UNREACHABLE" and result["replayed"] is False
        assert result["reason"] == "app_unreachable"
        assert "[APP_UNREACHABLE]" in captured.err
        assert "RECONCILIATION_REQUIRED" not in captured.err
        assert "may have saved" not in captured.err
        assert "may have written" not in captured.err
        assert SECRET not in captured.err + captured.out
        runs.append(result["run_id"])
    assert runs[0] != runs[1]
