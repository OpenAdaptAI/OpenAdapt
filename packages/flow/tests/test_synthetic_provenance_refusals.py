"""Where a run's synthetic provenance can't be known, no machine key signs it.

A durable manifest can be the only record that a run was on a synthetic app,
so one that is there but unreadable refuses the Seal key rather than reading
as "not synthetic". The local-seal CLI refuses before it opens any key; a
resume scopes the synthetic flag to its own run; and one encrypted run the
configured key can't open is one error line in the on-prem sweep.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("cryptography")

from openadapt_flow.offline_seal import (  # noqa: E402
    LocalSealError,
    ManifestUnreadable,
    run_is_synthetic,
    seal_run,
)
from openadapt_flow.receipt_record import receipt_after_run  # noqa: E402
from openadapt_flow.runtime.durable.checkpoint import (  # noqa: E402
    CHECKPOINTS_DIRNAME,
    MANIFEST_FILENAME,
    CheckpointStore,
    RunManifest,
)

from .test_handoff import REPORT  # noqa: E402


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)
    monkeypatch.delenv("OPENADAPT_RECEIPT", raising=False)
    return home


def _run(root: Path, name: str) -> Path:
    """A run folder whose report does not say it was synthetic."""
    run = root / name
    run.mkdir()
    (run / "report.json").write_text(json.dumps(REPORT, indent=2))
    return run


def _corrupt_manifest(run: Path, how: str) -> None:
    checkpoints = run / CHECKPOINTS_DIRNAME
    checkpoints.mkdir(exist_ok=True)
    if how == "json":
        (checkpoints / MANIFEST_FILENAME).write_text("{not json")
    elif how == "invalid":
        (checkpoints / MANIFEST_FILENAME).write_text('{"synthetic_app": "maybe"}')
    elif how == "encrypted":  # an encrypted manifest that no key opens
        (checkpoints / f"{MANIFEST_FILENAME}.enc").write_bytes(b"\x00garbage")
    # There, but read as nothing: still not "no manifest".
    elif how == "null":
        (checkpoints / MANIFEST_FILENAME).write_text("null")
    elif how == "directory":
        (checkpoints / MANIFEST_FILENAME).mkdir()
    elif how in NOT_BOOLEAN:  # a valid manifest but for a non-boolean flag
        (checkpoints / MANIFEST_FILENAME).write_text(
            json.dumps(
                {
                    "workflow_name": "w",
                    "bundle_dir": "b",
                    "synthetic_app": NOT_BOOLEAN[how],
                }
            )
        )
    else:  # a link to nowhere
        assert how == "dangling"
        (checkpoints / MANIFEST_FILENAME).symlink_to(checkpoints / "gone.json")


#: ``synthetic_app`` values that are not ``true`` or ``false``: lax parsing
#: would read "false" or 0 as a real run and pick the machine key.
NOT_BOOLEAN = {"string_false": "false", "string_true": "true", "zero": 0, "one": 1}
HOWS = [
    "json",
    "invalid",
    "encrypted",
    "null",
    "directory",
    "dangling",
    *NOT_BOOLEAN,
]


@pytest.mark.parametrize("how", HOWS)
def test_an_unreadable_manifest_never_reads_as_not_synthetic(tmp_path, how):
    run = _run(tmp_path, "run")
    _corrupt_manifest(run, how)
    with pytest.raises(ManifestUnreadable):
        run_is_synthetic(run, (run / "report.json").read_bytes())


@pytest.mark.parametrize("how", HOWS)
def test_seal_run_refuses_a_run_whose_manifest_is_unreadable(home, tmp_path, how):
    run = _run(tmp_path, "run")
    _corrupt_manifest(run, how)
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "manifest_unreadable"
    assert not (run / "seal.json").exists()


@pytest.mark.parametrize("how", HOWS)
def test_receipt_after_run_refuses_a_run_whose_manifest_is_unreadable(
    home, tmp_path, how
):
    from openadapt_flow.receipt_record import after_run_notes

    run = _run(tmp_path, "run")
    _corrupt_manifest(run, how)
    assert receipt_after_run(run) == "receipt not written: manifest_unreadable"
    assert not (run / "receipt.json").exists()
    assert after_run_notes(run) == [
        "offline seal not written: manifest_unreadable",
        "receipt not written: manifest_unreadable",
    ]
    assert not (run / "seal.json").exists()
    assert not home.exists()  # no machine key was made for it


@pytest.mark.parametrize("demo", [False, True])
def test_the_receipt_line_names_the_key_that_signed(home, tmp_path, monkeypatch, demo):
    """Provenance that changes once the receipt is signed never relabels it."""
    from openadapt_flow import receipt_record
    from openadapt_flow.offline_seal import demo_signer_for, signer_for

    run = _run(tmp_path, "run")
    if demo:
        (run / ".synthetic_app").write_text("")
    write = receipt_record._write_locked

    def then_change(*args, **kwargs):
        signed = write(*args, **kwargs)
        if demo:
            (run / ".synthetic_app").unlink()
        else:
            _corrupt_manifest(run, "json")
        return signed

    monkeypatch.setattr(receipt_record, "_write_locked", then_change)
    line = receipt_after_run(run)
    assert line is not None and line.endswith("receipt.json"), line
    assert ("demo key" in line) is demo, line
    envelope = json.loads((run / "receipt.json").read_text())
    key = demo_signer_for(home) if demo else signer_for(home)
    assert [s["keyid"] for s in envelope["signatures"]] == [key.key_id]


def test_an_unreadable_manifest_says_nothing_for_a_mode_that_is_off(
    home, tmp_path, monkeypatch
):
    from openadapt_flow.receipt_record import after_run_notes

    run = _run(tmp_path, "run")
    _corrupt_manifest(run, "json")
    monkeypatch.setenv("OPENADAPT_RECEIPT", "off")
    assert after_run_notes(run) == ["offline seal not written: manifest_unreadable"]
    monkeypatch.setenv("OPENADAPT_LOCAL_SEAL", "off")
    assert after_run_notes(run) == []


def test_no_manifest_still_leaves_the_report_to_decide(home, tmp_path):
    run = _run(tmp_path, "real")
    assert not run_is_synthetic(run, (run / "report.json").read_bytes())
    assert seal_run(run, home=home)


@pytest.mark.parametrize("case", ["unreadable_report", "synthetic", "manifest"])
def test_local_seal_run_refuses_without_opening_or_making_a_key(
    tmp_path, monkeypatch, capsys, case
):
    from openadapt_flow.__main__ import main

    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)

    def no_key(*_a, **_k):
        raise AssertionError("a key was opened for a run it can't seal")

    monkeypatch.setattr("openadapt_flow.offline_seal.signer_for", no_key)
    monkeypatch.setattr("openadapt_flow.offline_seal.demo_signer_for", no_key)
    run = _run(tmp_path, "run")
    if case == "unreadable_report":
        (run / "report.json").unlink()
        (run / "report.json").mkdir()  # there, but not readable as a file
        code = "report_unreadable"
    elif case == "synthetic":
        report = {**REPORT, "synthetic_app": True}
        (run / "report.json").write_text(json.dumps(report))
        code = "synthetic_run"
    else:
        _corrupt_manifest(run, "json")
        code = "manifest_unreadable"
    seal_home = tmp_path / "seal-home"
    assert main(["local-seal", "--home", str(seal_home), "run", str(run)]) == 1
    assert code in capsys.readouterr().err
    assert not seal_home.exists()
    assert not (run / "seal.json").exists()


def test_seal_run_opens_its_key_only_once_the_run_is_sealable(home, tmp_path):
    from openadapt_flow.offline_seal import signer_for

    opened: list[str] = []

    def factory():
        opened.append("opened")
        return signer_for(home)

    demo = _run(tmp_path, "demo")
    (demo / ".synthetic_app").write_text("")
    with pytest.raises(LocalSealError):
        seal_run(demo, home=home, signer_factory=factory)
    assert opened == []
    assert seal_run(_run(tmp_path, "real"), home=home, signer_factory=factory)
    assert opened == ["opened"]


def _resume_module(monkeypatch, *, synthetic_manifest: bool, refuse: bool):
    """resume() up to its lease, which records the replayer's flag and stops."""
    import importlib
    from contextlib import contextmanager

    resume_mod = importlib.import_module("openadapt_flow.runtime.durable.resume")
    seen: list[bool] = []
    replayer = SimpleNamespace(synthetic_app=False)
    kind = "cloud_runner" if refuse else "customer_local"

    class Store:
        def read_pending(self):
            return SimpleNamespace(status="pending")

        def read_manifest(self):
            return SimpleNamespace(
                delivery_authority_kind=kind, synthetic_app=synthetic_manifest
            )

    class Coordinator:
        def __init__(self, *_a, **_k):
            self.store = Store()

        @contextmanager
        def lease(self, **_k):
            seen.append(replayer.synthetic_app)
            yield "token"

    monkeypatch.setattr(
        "openadapt_flow.runtime.durable.continuation.ContinuationCoordinator",
        Coordinator,
    )
    monkeypatch.setattr(resume_mod, "was_compensated", lambda _r: False)
    monkeypatch.setattr(resume_mod, "_resume_under_lease", lambda *_a, **_k: "done")
    return resume_mod, replayer, seen


@pytest.mark.parametrize("refuse", [False, True])
def test_a_synthetic_resume_never_marks_the_replayers_later_runs(
    tmp_path, monkeypatch, refuse
):
    from openadapt_flow.runtime.durable.approval import ApprovalRequired

    resume_mod, replayer, seen = _resume_module(
        monkeypatch, synthetic_manifest=True, refuse=refuse
    )
    run = tmp_path / "paused"
    run.mkdir()
    if refuse:
        with pytest.raises(ApprovalRequired):
            resume_mod.resume(run, replayer)
        assert seen == []
    else:
        assert resume_mod.resume(run, replayer) == "done"
        assert seen == [True]  # the resumed run itself was synthetic
    assert replayer.synthetic_app is False  # a later real run is not


def test_a_real_resume_leaves_the_replayer_real(tmp_path, monkeypatch):
    resume_mod, replayer, seen = _resume_module(
        monkeypatch, synthetic_manifest=False, refuse=False
    )
    run = tmp_path / "paused"
    run.mkdir()
    assert resume_mod.resume(run, replayer) == "done"
    assert seen == [False] and replayer.synthetic_app is False


def test_the_manifest_omits_a_false_synthetic_app_on_pydantic_before_2_12():
    """Pydantic 2.5-2.11 can't drop a field by value: a false flag must still
    be left out, or every resumed manifest's continuation digest changes."""
    from openadapt_flow.ir import RunReport

    for model in (RunManifest, RunReport):
        field = model.model_fields["synthetic_app"]
        assert getattr(field, "exclude_if", None) is None, model
    plain = RunManifest(workflow_name="w", bundle_dir="b")
    assert "synthetic_app" not in plain.model_dump()
    assert "synthetic_app" not in plain.model_dump_json()
    flagged = RunManifest(workflow_name="w", bundle_dir="b", synthetic_app=True)
    assert flagged.model_dump()["synthetic_app"] is True
    report = RunReport(workflow_name="w", started_at="t", results=[])
    assert "synthetic_app" not in json.loads(report.report_bytes())
    assert "synthetic_app" not in report.model_dump()
    flagged_report = RunReport(
        workflow_name="w", started_at="t", results=[], synthetic_app=True
    )
    assert json.loads(flagged_report.report_bytes())["synthetic_app"] is True
    assert "synthetic_app" in RunManifest.model_json_schema()["properties"]
    import pydantic

    # RunReport's schema needs 2.12+: other fields of it use exclude_if.
    if tuple(int(n) for n in pydantic.VERSION.split(".")[:2]) >= (2, 12):
        assert "synthetic_app" in RunReport.model_json_schema()["properties"]


def test_the_manifest_round_trips_a_synthetic_flag(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    store = CheckpointStore(run)
    store.write_manifest(RunManifest(workflow_name="w", bundle_dir="b"))
    assert store.read_manifest().synthetic_app is False
    # As stored: plaintext, or decrypted when at-rest encryption is on.
    raw = store._read_json(run / CHECKPOINTS_DIRNAME / MANIFEST_FILENAME)
    assert raw is not None and "synthetic_app" not in raw


def test_a_wrong_key_encrypted_run_is_one_sweep_error(home, tmp_path, monkeypatch):
    """The configured key doesn't open one set: report it, seal the next run."""
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.onprem_service import seal_unsealed_runs

    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.MODE_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "at-rest-home"))
    at_rest._reset_for_tests()
    try:
        runs = tmp_path / "runs"
        runs.mkdir()
        wrong = runs / "a-wrong-key"
        monkeypatch.setenv(crypto.ENV_KEY, "the-key-it-was-sealed-with")
        with sealed_set.writing(wrong, "run", crypto.resolve_key(None)):
            sealed_set.write_bytes(wrong / "report.json", json.dumps(REPORT).encode())
        monkeypatch.setenv(crypto.ENV_KEY, "another-deployment-key")
        with pytest.raises(crypto.CryptoError):
            sealed_set.open_set(wrong)
        real = _run(runs, "b-real")
        sealed, errors = seal_unsealed_runs(runs, home)
        assert sealed == 1, errors
        assert len(errors) == 1 and errors[0].startswith("a-wrong-key: "), errors
        assert (real / "seal.json").is_file()
        assert not (wrong / "seal.json").exists()
    finally:
        at_rest._reset_for_tests()
