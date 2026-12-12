"""A run's receipt, report and manifest refuse before any key decides.

A receipt that isn't a well-formed run receipt refuses ``receipt_unreadable``
before the machine key is opened, and one sweep line never stops the sweep;
an authorized retry still checks the key it would sign with; and a resume
never reads an unreadable report, a second manifest or a manifest with a
repeated key as "not synthetic".
"""

from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("cryptography")

from openadapt_types import receipt as r  # noqa: E402

from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    ManifestUnreadable,
    seal_run,
    signer_for,
)
from openadapt_flow.receipt_record import write_receipt_record  # noqa: E402
from openadapt_flow.run_authorization import seal_authorized  # noqa: E402
from openadapt_flow.runtime.durable.checkpoint import (  # noqa: E402
    CHECKPOINTS_DIRNAME,
    MANIFEST_FILENAME,
    CheckpointStore,
    RunManifest,
)

from .test_handoff import REPORT  # noqa: E402
from .test_run_authorization import Person, _clean_env, _run, _setup  # noqa: E402,F401
from .test_synthetic_provenance_edges import DUPLICATE  # noqa: E402
from .test_synthetic_provenance_refusals import _run as _plain_run  # noqa: E402


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


def _authorized(tmp_path: Path):
    person = Person()
    home, signer, statement, _ = _setup(tmp_path, person)
    person.sign(statement)
    return home, signer


# -- 1. an authorized retry checks the key it would sign with ------------------


@pytest.mark.parametrize("how", ["factory", "signer"])
def test_an_authorized_retry_refuses_an_out_of_scope_key(tmp_path, how):
    home, signer = _authorized(tmp_path)
    run = _run(tmp_path, "r3")
    seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    sealed = (run / SEAL_FILE).read_bytes()
    other = signer_for(tmp_path / "other-home")
    assert other.key_id != signer.key_id
    kwargs = {"signer_factory": lambda: other} if how == "factory" else {}
    with pytest.raises(LocalSealError) as exc:
        seal_authorized(
            run,
            tmp_path / "auth",
            "r3",
            other if how == "signer" else None,
            home=home,
            **kwargs,
        )
    assert exc.value.code == "auth_scope_mismatch"
    assert (run / SEAL_FILE).read_bytes() == sealed
    # The key in scope still gets its Seal back.
    again = seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    assert again.scope_item == "r3"


# -- 2. receipts: one structural check, before any key -------------------------


def _with_statement(envelope: dict, change) -> dict:
    statement = json.loads(base64.b64decode(envelope["payload"]))
    change(statement)
    payload = json.dumps(statement).encode()
    return {**envelope, "payload": base64.b64encode(payload).decode()}


def test_a_receipt_subject_with_no_digest_is_one_sweep_error(home, tmp_path):
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    broken = _plain_run(runs, "a-null-digest")
    real = _plain_run(runs, "b-real")
    receipt = write_receipt_record(broken, signer=signer_for(tmp_path / "other"))

    def null_digest(statement):
        statement["subject"][0]["digest"] = None

    (broken / "receipt.json").write_text(
        json.dumps(_with_statement(receipt, null_digest))
    )
    assert seal_unsealed_runs(runs, home) == (1, ["a-null-digest: receipt_unreadable"])
    assert (real / SEAL_FILE).is_file()
    assert not (broken / SEAL_FILE).exists()


@pytest.mark.parametrize("entry", [None, "x", [1]])
def test_report_subject_match_never_raises_on_a_bad_subject(entry):
    statement = {"subject": [{"name": "report.json", "digest": entry}, entry]}
    assert r.report_subject_match(statement, file_bytes=b"{}") is None


def _structurally_bad(envelope: dict, how: str) -> dict:
    if how == "signature_entry":
        return {**envelope, "signatures": [{"keyid": "k"}]}
    if how == "signature_not_object":
        return {**envelope, "signatures": ["k"]}
    if how == "extra_field":
        return {**envelope, "extra": 1}
    if how == "oversized":
        payload = base64.b64decode(envelope["payload"])
        padded = payload + b" " * (r.MAX_PAYLOAD_BYTES + 1)
        return {**envelope, "payload": base64.b64encode(padded).decode()}
    assert how == "schema"
    return _with_statement(envelope, lambda s: s["predicate"].pop("outcome"))


BAD = ["signature_entry", "signature_not_object", "extra_field", "oversized", "schema"]


@pytest.mark.parametrize("how", BAD)
@pytest.mark.parametrize("authorized", [False, True])
def test_a_structurally_bad_receipt_refuses_before_any_key(
    tmp_path, monkeypatch, capsys, how, authorized
):
    from openadapt_flow.__main__ import main

    def no_key(*_a, **_k):
        raise AssertionError("a key was opened for a receipt that can't be sealed")

    _authorized(tmp_path)
    run = _run(tmp_path, "r3")
    report = json.loads((run / "report.json").read_text())
    (run / "report.json").write_text(json.dumps({**report, "results": []}))
    receipt = write_receipt_record(run, signer=signer_for(tmp_path / "other"))
    bad = _structurally_bad(receipt, how)
    (run / "receipt.json").write_text(json.dumps(bad))
    # The subject still names exactly these report bytes.
    if how != "oversized":
        statement = json.loads(base64.b64decode(bad["payload"]))
        digest = (run / "report.json").read_bytes()
        assert r.report_subject_match(statement, file_bytes=digest) == "report.json"
    monkeypatch.setattr("openadapt_flow.cli_local_seal._signer", no_key)
    monkeypatch.setattr("openadapt_flow.offline_seal.signer_for", no_key)
    with pytest.raises(LocalSealError) as exc:
        if authorized:
            seal_authorized(run, tmp_path / "auth", "r3", signer_factory=no_key)
        else:
            seal_run(run, signer_factory=no_key)
    assert exc.value.code == "receipt_unreadable"
    cli_home = tmp_path / "cli-home"
    argv = ["local-seal", "--home", str(cli_home), "run", str(run)]
    if authorized:
        argv += ["--authorization", str(tmp_path / "auth"), "--item", "r3"]
    assert main(argv) == 1
    assert "receipt_unreadable" in capsys.readouterr().err
    assert not cli_home.exists()
    assert not (run / SEAL_FILE).exists()


# -- 3-5. resume never reads unknown provenance as "not synthetic" -------------


def _resume_up_to_lease(monkeypatch, store_key=None):
    import importlib

    resume_mod = importlib.import_module("openadapt_flow.runtime.durable.resume")
    leased: list[str] = []

    class Coordinator:
        def __init__(self, run_dir, *, key=None):
            self.store = CheckpointStore(run_dir, key=key)
            self.store.read_pending = lambda: SimpleNamespace(status="pending")

        @contextmanager
        def lease(self, **_k):
            leased.append("lease")
            yield "token"

    monkeypatch.setattr(
        "openadapt_flow.runtime.durable.continuation.ContinuationCoordinator",
        Coordinator,
    )
    monkeypatch.setattr(resume_mod, "was_compensated", lambda _r: False)
    monkeypatch.setattr(resume_mod, "_resume_under_lease", lambda *_a, **_k: "done")
    return resume_mod, leased


def _encrypted_env(tmp_path: Path, monkeypatch) -> None:
    from openadapt_flow import at_rest, crypto, sealed_set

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


def test_resume_refuses_a_report_it_cant_decrypt(tmp_path, monkeypatch):
    """Only the report said synthetic; its ciphertext no longer opens."""
    from openadapt_flow import at_rest, crypto, sealed_set

    _encrypted_env(tmp_path, monkeypatch)
    try:
        key = "the-deployment-key"
        monkeypatch.setenv(crypto.ENV_KEY, key)
        run = tmp_path / "paused"
        report = {**REPORT, "synthetic_app": True}
        with sealed_set.writing(run, "run", crypto.resolve_key(None)):
            sealed_set.write_bytes(run / "report.json", json.dumps(report).encode())
        CheckpointStore(run, key=key).write_manifest(
            RunManifest(workflow_name="w", bundle_dir="b")  # says not synthetic
        )
        assert CheckpointStore(run, key=key).read_manifest().synthetic_app is False
        (physical,) = [p for p in run.iterdir() if p.name.startswith("report.json")]
        data = bytearray(physical.read_bytes())
        data[-1] ^= 0xFF
        physical.write_bytes(bytes(data))
        resume_mod, leased = _resume_up_to_lease(monkeypatch)
        replayer = SimpleNamespace(synthetic_app=False)
        with pytest.raises(ManifestUnreadable):
            resume_mod.resume(run, replayer, key=key)
        assert leased == [] and replayer.synthetic_app is False
    finally:
        at_rest._reset_for_tests()


def test_resume_of_an_unfinished_set_with_no_report_goes_on(tmp_path, monkeypatch):
    """A paused run's set isn't finished yet; no report bytes means no report."""
    from openadapt_flow import at_rest, crypto, sealed_set

    _encrypted_env(tmp_path, monkeypatch)
    try:
        key = "the-deployment-key"
        monkeypatch.setenv(crypto.ENV_KEY, key)
        run = tmp_path / "paused"
        with pytest.raises(RuntimeError, match="paused"):
            with sealed_set.writing(run, "run", crypto.resolve_key(None)):
                sealed_set.write_bytes(run / "notes.txt", b"partial")
                raise RuntimeError("paused before the set was finished")
        with pytest.raises(sealed_set.SealedSetError):
            sealed_set.read_bytes(run / "report.json")
        CheckpointStore(run, key=key).write_manifest(
            RunManifest(workflow_name="w", bundle_dir="b", synthetic_app=True)
        )
        resume_mod, leased = _resume_up_to_lease(monkeypatch)
        seen: list[bool] = []
        replayer = SimpleNamespace(synthetic_app=False)
        monkeypatch.setattr(
            resume_mod,
            "_resume_under_lease",
            lambda *_a, **_k: seen.append(replayer.synthetic_app) or "done",
        )
        assert resume_mod.resume(run, replayer, key=key) == "done"
        assert leased == ["lease"] and seen == [True]
    finally:
        at_rest._reset_for_tests()


def _both_manifests(run: Path, monkeypatch) -> None:
    from openadapt_flow import crypto

    monkeypatch.setenv(crypto.ENV_KEY, "the-deployment-key")
    CheckpointStore(run).write_manifest(RunManifest(workflow_name="w", bundle_dir="b"))
    plain = RunManifest(workflow_name="w", bundle_dir="b")
    (run / CHECKPOINTS_DIRNAME / MANIFEST_FILENAME).write_text(plain.model_dump_json())


@pytest.mark.parametrize("synthetic_by", ["report", "marker"])
def test_resume_refuses_two_manifests_even_when_synthetic(
    tmp_path, monkeypatch, synthetic_by
):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = tmp_path / "paused"
    run.mkdir()
    if synthetic_by == "report":
        report = {**REPORT, "synthetic_app": True}
        (run / "report.json").write_text(json.dumps(report))
    else:
        (run / ".synthetic_app").write_text("")
    _both_manifests(run, monkeypatch)
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


@pytest.mark.parametrize("encrypted", [False, True])
def test_resume_refuses_a_manifest_with_a_repeated_key(
    tmp_path, monkeypatch, encrypted
):
    from openadapt_flow import crypto

    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = tmp_path / "paused"
    run.mkdir()
    checkpoints = run / CHECKPOINTS_DIRNAME
    if encrypted:
        monkeypatch.setenv(crypto.ENV_KEY, "the-deployment-key")
        store = CheckpointStore(run)
        store.write_manifest(RunManifest(workflow_name="w", bundle_dir="b"))
        (checkpoints / f"{MANIFEST_FILENAME}.enc").write_bytes(
            crypto.encrypt_bytes(
                DUPLICATE,
                store.key,
                aad=crypto.CHECKPOINT_AAD,
                salt=store._container_salt(),
                keys=store._keys(),
            )
        )
    else:
        checkpoints.mkdir()
        (checkpoints / MANIFEST_FILENAME).write_bytes(DUPLICATE)
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False
