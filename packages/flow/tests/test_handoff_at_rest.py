"""Handoffs from an encrypted run (``OPENADAPT_FLOW_AT_REST=strict``).

A real sealed run folder, the receipt written by the same hook the CLI calls
after a run (``receipt_after_run``), and the handoff built and checked the way
``get_handoff`` and ``verify_handoff`` do. The receipt must be the same as for
a plaintext run of the same report, and nothing but the allow-listed receipt
files may sit on disk in plaintext.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Iterator

import pytest

pytest.importorskip("cryptography")

from openadapt_types import receipt as r  # noqa: E402

from openadapt_flow import at_rest, crypto, sealed_set  # noqa: E402
from openadapt_flow import handoff as h
from openadapt_flow.agent.bridge import BridgeError  # noqa: E402
from openadapt_flow.agent.handoff_tools import HandoffTools  # noqa: E402
from openadapt_flow.offline_seal import signer_for  # noqa: E402
from openadapt_flow.receipt_record import public_reveal, receipt_after_run  # noqa: E402
from tests.test_handoff import REPORT  # noqa: E402

#: A marker in the report's text that must never reach disk in plaintext.
MARKER = "Type the triage note"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.MODE_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
        "OPENADAPT_POLICY",
        "OPENADAPT_RECEIPT",
        "OPENADAPT_SEAL_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "at-rest-home"))
    at_rest._reset_for_tests()
    yield {"OPENADAPT_SEAL_HOME": str(home)}
    at_rest._reset_for_tests()


def _report_bytes(**changes: Any) -> bytes:
    return json.dumps({**REPORT, **changes}, indent=2).encode("utf-8")


def _sealed_run(root: Path, name: str = "run-handoff-1", **changes: Any) -> Path:
    run = root / name
    with sealed_set.writing(run, "run", crypto.resolve_key(None)):
        sealed_set.write_bytes(run / "report.json", _report_bytes(**changes))
    assert sealed_set.is_sealed(run)
    return run


def _plain_run(root: Path, name: str = "run-handoff-1", **changes: Any) -> Path:
    run = root / name
    run.mkdir(parents=True)
    (run / "report.json").write_bytes(_report_bytes(**changes))
    return run


def _finished(mode: str = "production") -> Any:
    """``record_for``: the stored record of a finished run in ``mode``."""
    return lambda run_id: {"run_id": run_id, "state": "finished", "mode": mode}


def _statement(receipt: dict[str, Any]) -> dict[str, Any]:
    envelope = receipt["envelope"] if r.is_receipt_card(receipt) else receipt
    return json.loads(base64.b64decode(envelope["payload"]))


def _without_salts(statement: dict[str, Any]) -> dict[str, Any]:
    """The statement with its salted commitments left out (salts are random)."""
    predicate = dict(statement["predicate"])
    predicate.pop("disclosure", None)
    return {**statement, "predicate": predicate}


def _registry(signer: Any) -> list[r.RoleKey]:
    return r.parse_registry(
        {
            "schema": r.REGISTRY_SCHEMA,
            "keys": [{**signer.registry_entry(), "role": "this_computer"}],
        }
    )


def _assert_no_plaintext_leak(run: Path) -> None:
    opened = sealed_set.open_set(run)
    opened.verify_all()
    for path in run.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(run).as_posix()
        kind = sealed_set.classify("run", rel)
        if kind is not None and kind.classification == "structural":
            continue
        assert MARKER.encode() not in path.read_bytes(), rel


@pytest.mark.parametrize("public", [False, True])
def test_a_strict_run_gets_the_same_receipt_and_a_handoff_that_verifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    public: bool,
) -> None:
    signer = signer_for(Path(env["OPENADAPT_SEAL_HOME"]))

    plain = _plain_run(tmp_path / "plain")
    note = receipt_after_run(plain, env=env)
    assert note is not None and note.startswith("receipt:"), note

    monkeypatch.setenv(at_rest.MODE_ENV, "strict")
    at_rest._reset_for_tests()
    assert at_rest.strict()
    sealed = _sealed_run(tmp_path / "sealed")
    note = receipt_after_run(sealed, env={**env, at_rest.MODE_ENV: "strict"})
    assert note is not None and note.startswith("receipt:"), note

    # The receipt files the docs allow in plaintext are plaintext; the report
    # is not.
    assert (sealed / r.RECEIPT_FILE).is_file()
    assert not (sealed / "report.json").is_file()
    _assert_no_plaintext_leak(sealed)

    # Same statement whether the run is encrypted or not.
    plain_receipt = h.receipt_for_run(plain, public=public)
    sealed_receipt = h.receipt_for_run(sealed, public=public)
    assert _without_salts(_statement(sealed_receipt)) == _without_salts(
        _statement(plain_receipt)
    )
    assert _statement(sealed_receipt)["subject"][0]["digest"]["sha256"] == (
        hashlib.sha256(_report_bytes()).hexdigest()
    )
    if public:
        # The card is sealed with the run on disk and opened in memory; it
        # opens the same fields either way.
        assert (sealed / f"{r.CARD_FILE}.enc").is_file()
        assert not (sealed / r.CARD_FILE).exists()
        assert sorted(sealed_receipt["openings"]) == sorted(plain_receipt["openings"])

    # get_handoff through the tool the bridge calls, then verify_handoff.
    tools = HandoffTools()
    result = {"outcome": "done", "run_id": sealed.name, "mode": "production"}
    doc = tools.get(
        sealed.name,
        public=public,
        result_for=lambda _run_id: result,
        run_dir_for=lambda _run_id: sealed,
        record_for=_finished(),
    )
    verdict = h.verify_handoff(doc, _registry(signer))
    assert verdict.ok, verdict.to_dict()
    assert verdict.integrity == "intact"
    assert verdict.outcome == "VERIFIED"
    assert verdict.payload["bound"] is True

    # Building the handoff wrote nothing new in plaintext.
    _assert_no_plaintext_leak(sealed)


def test_a_strict_run_without_the_at_rest_key_refuses_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    """Without the key nothing authenticates which run's report the plaintext
    receipt.json is over, so it is refused rather than attached unbound."""
    monkeypatch.setenv(at_rest.MODE_ENV, "strict")
    at_rest._reset_for_tests()
    sealed = _sealed_run(tmp_path / "sealed")
    assert receipt_after_run(sealed, env={**env, at_rest.MODE_ENV: "strict"})

    # Another computer, or this one after the key moved: no at-rest key.
    monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "empty-at-rest-home"))
    at_rest._reset_for_tests()

    def get(public: bool) -> dict[str, Any]:
        return HandoffTools().get(
            sealed.name,
            public=public,
            result_for=lambda _run_id: {"outcome": "done", "mode": "production"},
            run_dir_for=lambda _run_id: sealed,
            record_for=_finished(),
        )

    # receipt.json is plaintext on disk, but the report it must match is not
    # readable without the key: refused, with a closed code underneath.
    with pytest.raises(BridgeError) as caught:
        get(False)
    assert str(caught.value).startswith(
        "no handoff for this run: this run's report can't be read"
    )
    with pytest.raises(h.HandoffError) as direct:
        h.receipt_for_run(sealed)
    assert direct.value.code == "run_report_unreadable"
    # The card is sealed with the run: without the key, a clear refusal.
    with pytest.raises(BridgeError) as caught:
        get(True)
    assert str(caught.value) == (
        "no handoff for this run: receipt.card.json is not a readable receipt"
    )


def test_a_tampered_receipt_in_a_strict_run_is_refused_not_passed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    monkeypatch.setenv(at_rest.MODE_ENV, "strict")
    at_rest._reset_for_tests()
    sealed = _sealed_run(tmp_path / "sealed")
    assert receipt_after_run(sealed, env={**env, at_rest.MODE_ENV: "strict"})
    # Plant ciphertext where a plaintext receipt is expected: the handoff
    # refuses; it never passes the bytes on.
    (sealed / r.RECEIPT_FILE).write_bytes(b'{"ciphertext": "AAAA"}')
    with pytest.raises(BridgeError, match="no handoff for this run"):
        HandoffTools().get(
            sealed.name,
            public=False,
            result_for=lambda _run_id: {"outcome": "done", "mode": "production"},
            run_dir_for=lambda _run_id: sealed,
            record_for=_finished(),
        )


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("public", [False, True])
def test_a_receipt_from_another_run_signed_by_the_same_key_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    strict: bool,
    public: bool,
) -> None:
    """Two runs, two different reports, one key: each receipt is genuine, but
    a receipt moved into the other run's folder must not travel with it."""
    signer = signer_for(Path(env["OPENADAPT_SEAL_HOME"]))
    run_env = dict(env)
    if strict:
        monkeypatch.setenv(at_rest.MODE_ENV, "strict")
        at_rest._reset_for_tests()
        run_env[at_rest.MODE_ENV] = "strict"
    make = _sealed_run if strict else _plain_run
    first = make(tmp_path / "a", "run-a", run_id="run-a")
    second = make(
        tmp_path / "b",
        "run-b",
        run_id="run-b",
        started_at="2026-11-22T04:05:06Z",
        workflow_name="Another workflow",
    )
    for run in (first, second):
        assert receipt_after_run(run, env=run_env)

    def get(run: Path) -> dict[str, Any]:
        return HandoffTools(signer=signer).get(
            run.name,
            public=public,
            result_for=lambda _run_id: {"outcome": "done", "mode": "production"},
            run_dir_for=lambda _run_id: run,
            record_for=_finished(),
        )

    # Each run's own receipt hands off and verifies.
    for run in (first, second):
        assert h.verify_handoff(get(run), _registry(signer)).ok

    # Move run-b's receipt into run-a's folder: same key, wrong run.
    name = r.CARD_FILE if public else r.RECEIPT_FILE
    if public and strict:
        # The card is sealed with the run: move it through the sealed set.
        sealed_set.write_bytes(first / name, sealed_set.read_bytes(second / name))
    else:
        (first / name).write_bytes((second / name).read_bytes())
    with pytest.raises(BridgeError) as caught:
        get(first)
    assert str(caught.value) == (
        "no handoff for this run: the receipt in that run folder is for a "
        "different run's report"
    )
    with pytest.raises(h.HandoffError) as direct:
        h.receipt_for_run(first, public=public)
    assert direct.value.code == "receipt_run_mismatch"


def test_an_encrypted_tutorial_run_s_card_opens_the_same_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    """The card opens the program name only for the synthetic tutorial, and
    reads the signed report to decide; an encrypted report must decide the same."""
    report = json.dumps({"governed_approval_source": "openadapt-flow-tutorial"})
    summary = json.dumps({"provenance": "synthetic-tutorial"})

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "report.json").write_text(report)
    (plain / "run-summary.json").write_text(summary)

    monkeypatch.setenv(at_rest.MODE_ENV, "strict")
    at_rest._reset_for_tests()
    sealed = tmp_path / "sealed"
    with sealed_set.writing(sealed, "run", crypto.resolve_key(None)):
        sealed_set.write_text(sealed / "report.json", report)
        sealed_set.write_text(sealed / "run-summary.json", summary)

    assert public_reveal(plain) == ["flow_version", "program_name"]
    assert public_reveal(sealed) == public_reveal(plain)
