"""Wrapping the same task twice against the same app, end to end.

Everything is real: the bundled clinic app over HTTP, headless Chromium, an
outside command driving it through the MCP endpoint, the read-back, compile,
canary and admission by a registered admitter key. The app is never reset
between wraps, as on a staging server, and it does not dedupe saves (see
``_task_file``).

- By default a canary whose values an earlier record already has gets a
  short suffix on its note, so the second wrap's canary is the only record
  that matches it and both wraps admit. The first canary is saved as written.
- With ``"unique_canaries": false`` the second canary finds the first one's
  record too and halts: the record check still wants exactly one.
- Retrying that draft through the CLI only admits it (no new save with the
  caller's inputs): ``status: admitted``, ``verified: false``, exit 0.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest

pytest.importorskip("playwright")
pytest.importorskip("mcp")
pytest.importorskip("uvicorn")

from openadapt_flow.integrations.agents.recording import load_task  # noqa: E402
from openadapt_flow.mockmed.fault_server import serve  # noqa: E402
from openadapt_flow.teach_authorization_fixture import LocalAuthorizer  # noqa: E402
from openadapt_flow.tutorial import _http_json  # noqa: E402
from openadapt_flow.wrap import WrappedTask  # noqa: E402
from openadapt_flow.wrap.process import ProcessAgent  # noqa: E402

pytestmark = pytest.mark.timeout(1200)
AGENT = Path(__file__).resolve().parents[2] / "examples" / "wrap_command" / "agent.py"
INSTRUCTION = (
    "Open the referral for Jane Sample, start a Triage encounter, and save "
    "this note: {note}"
)
CANARY = "Synthetic canary note"


@pytest.fixture()
def clinic() -> Iterator[str]:
    base, _db, stop = serve()
    yield base.rstrip("/")
    stop()


@pytest.fixture()
def admit_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any]:
    from openadapt_flow.jit import authority

    monkeypatch.setenv(authority.KEY_PASSPHRASE_ENV, "e2e passphrase")
    key_dir = tmp_path / "keys"
    pem = tmp_path / "keyfiles" / "ci.pem"
    authority.register_principal(
        key_dir,
        role="admitter_key",
        principal_id="ci:wrap-canary",
        public_key_hex=authority.generate_encrypted_key(pem),
    )
    return pem, authority.principal_from_key(authority.load_encrypted_key(pem), key_dir)


@pytest.fixture()
def signer(tmp_path: Path) -> LocalAuthorizer:
    """The person who signs each run 1's teach authorization, with the
    approver roster in the same key directory as the admitter key."""
    return LocalAuthorizer(tmp_path / "keys", "ci:wrap-canary-approver")


def _task_file(path: Path, base: str, cache: Path, **extra: Any) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema": "openadapt.wrap-task/v1",
                "instruction": INSTRUCTION,
                "parameters": ["note"],
                # Not ?idempotency=demo: that mode dedupes every save after
                # the first on one fixed key, so without a reset no second
                # canary lands. The clinical policies require that key, so
                # this task uses the bundled permissive policy; the canary's
                # record check is the same under every policy.
                "url": f"{base}/?fault=ok#tasks",
                "policy": "permissive",
                "verifier": {
                    "kind": "rest",
                    "base_url": base,
                    "records_path": "/api/db",
                    "records_key": "records",
                    "records_complete": True,
                },
                "expect": {"patient_id": "p1", "type": "Triage"},
                "on_screen": ["Jane Sample", "MRN P1"],
                "canary_params": [{"note": CANARY}],
                "cache_dir": str(cache),
                **extra,
            }
        )
    )
    return path


def _wrap(
    tmp_path: Path,
    task_file: Path,
    admitter: Any,
    signer: LocalAuthorizer,
    note: str,
    name: str,
) -> dict[str, Any]:
    """One wrap through the library, under a teach authorization for it."""
    from openadapt_flow.teach_scope import origin_of

    setup = load_task(
        task_file,
        offer=lambda proposal: "ci:wrap-canary-reviewer",
        admitter=admitter,
        key_dir=tmp_path / "keys",
    )
    statement = signer.issue(
        tmp_path / f"teach-authorization-{name}",
        {
            "task": {
                "task_id": setup.cache.task_id(setup.instruction, {"note": note}),
                "summary": "Save a note",
            },
            "purposes": ["teach", "repair"],
            "origins": [str(origin_of(setup.cache.common["url"]))],
            "inputs": {"note": {"value": note}},
            "constants": [{"value": "Jane Sample"}, {"value": "MRN P1"}],
            "writes": {
                "record_kind": "encounter",
                "identity": {
                    "patient_id": {"value": "p1"},
                    "type": {"value": "Triage"},
                },
                "fields": {},
            },
        },
    )
    setup.cache.common["teach_authorization"] = signer.authority(statement)
    task = WrappedTask(
        cache=setup.cache,
        agent=ProcessAgent([sys.executable, str(AGENT)], timeout_s=300),
        instruction=setup.instruction,
        parameters=setup.parameters,
        runs_dir=tmp_path / f"runs-{name}",
    )
    return task.call(name, {"note": note})


def _notes(base: str) -> list[str]:
    return [r["note"] for r in _http_json(f"{base}/api/db")["records"]]


def test_two_wraps_of_one_task_both_admit_without_a_reset(
    clinic: str,
    tmp_path: Path,
    admit_key: tuple[Path, Any],
    signer: LocalAuthorizer,
) -> None:
    _pem, admitter = admit_key
    _http_json(f"{clinic}/api/reset", method="POST", body={})
    for n, note in enumerate(["Follow-up in two weeks", "Recheck knee in ten days"]):
        task_file = _task_file(
            tmp_path / f"task-{n}.json", clinic, tmp_path / f"cache-{n}"
        )
        result = _wrap(tmp_path, task_file, admitter, signer, note, f"wrap-{n}")
        assert result["status"] == "admitted" and result["verified"] is True, result
    canaries = [note for note in _notes(clinic) if note.startswith(CANARY)]
    # The first canary saved the value as written; the second found that
    # record already there, so its value got a suffix.
    assert len(canaries) == 2 and canaries[0] == CANARY, canaries
    assert (
        canaries[1].startswith(CANARY + " oa") and len(canaries[1]) == len(CANARY) + 9
    )


def test_same_values_still_halt_and_a_cli_retry_admits_with_exit_zero(
    clinic: str,
    tmp_path: Path,
    admit_key: tuple[Path, Any],
    signer: LocalAuthorizer,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openadapt_flow import at_rest
    from openadapt_flow.approval_mode.approver_roster import ROOT_ENV
    from openadapt_flow.wrap import cli

    pem, admitter = admit_key
    _http_json(f"{clinic}/api/reset", method="POST", body={})
    first = _task_file(
        tmp_path / "first.json",
        clinic,
        tmp_path / "cache-first",
        unique_canaries=False,
    )
    result = _wrap(tmp_path, first, admitter, signer, "Follow-up in two weeks", "first")
    assert result["status"] == "admitted", result
    assert _notes(clinic).count(CANARY) == 1

    # The staging case: the same canary values again, on the same app.
    second = _task_file(
        tmp_path / "second.json",
        clinic,
        tmp_path / "cache-second",
        unique_canaries=False,
    )
    note = "Recheck knee in ten days"
    result = _wrap(tmp_path, second, admitter, signer, note, "second")
    # Run 1 saved and was read back, so this exits 0; status tells the rest.
    assert result["status"] == "canary_failed" and result["verified"] is True, result
    assert _notes(clinic).count(CANARY) == 2
    halts = [
        path
        for path in (tmp_path / "cache-second").rglob("*.json")
        if "records match the target selector but exactly 1 was expected"
        in path.read_text(errors="replace")
    ]
    assert halts, "the second canary halted for another reason"
    capsys.readouterr()

    # Retry the kept draft through the CLI with the default (suffixed)
    # canary. Run 1 already saved, so this call only admits.
    _task_file(tmp_path / "second.json", clinic, tmp_path / "cache-second")
    # Admission checks run 1's teach authorization again: pin its roster.
    monkeypatch.setenv(ROOT_ENV, signer.root)
    at_rest._reset_for_tests()
    code = cli.main(
        [
            "--task",
            str(second),
            "--param",
            "note=" + note,
            "--key-dir",
            str(tmp_path / "keys"),
            "--admit-key",
            str(pem),
            "--runs-dir",
            str(tmp_path / "runs-cli"),
            "--",
            sys.executable,
            str(AGENT),
        ]
    )
    captured = capsys.readouterr()
    retry = json.loads(captured.out.strip().splitlines()[-1])
    assert retry["status"] == "admitted" and retry["verified"] is False, (
        retry,
        captured.err[-3000:],
    )
    assert code == 0
    assert "saved nothing with your inputs" in captured.err
    plaintext = [
        line
        for line in captured.err.splitlines()
        if line.startswith("WARNING") and "plaintext" in line
    ]
    assert len(plaintext) <= 1, plaintext
    # The retry's canary got a suffix; the run-1 note was not saved again.
    notes = _notes(clinic)
    assert notes.count(note) == 1
    assert [n for n in notes if n.startswith(CANARY + " oa")], notes
