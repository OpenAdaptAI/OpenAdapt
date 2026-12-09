"""Edge cases where a run's synthetic provenance must refuse the machine key.

A checkpoint folder that can't be looked at, a second manifest beside a valid
one, and a report whose bytes one parser reads and another doesn't (a UTF-8
byte-order mark) are all "unknown", never "not synthetic".
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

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
from .test_synthetic_provenance_refusals import _run  # noqa: E402

BOM = b"\xef\xbb\xbf"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


def _refuses_everywhere(run: Path, home: Path, code: str) -> None:
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == code
    assert receipt_after_run(run) == f"receipt not written: {code}"
    assert not (run / "seal.json").exists()
    assert not (run / "receipt.json").exists()
    assert not home.exists()  # no machine key was opened or made


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX non-root"
)
def test_a_checkpoint_folder_that_cant_be_looked_at_refuses(home, tmp_path):
    run = _run(tmp_path, "run")
    checkpoints = run / CHECKPOINTS_DIRNAME
    checkpoints.mkdir()
    checkpoints.chmod(0o000)
    try:
        with pytest.raises(ManifestUnreadable):
            run_is_synthetic(run, (run / "report.json").read_bytes())
        _refuses_everywhere(run, home, "manifest_unreadable")
    finally:
        checkpoints.chmod(0o700)


def _plain_manifest(checkpoints: Path) -> None:
    manifest = RunManifest(workflow_name="w", bundle_dir="b")  # not synthetic
    (checkpoints / MANIFEST_FILENAME).write_text(manifest.model_dump_json())


@pytest.mark.parametrize(
    ("entry", "how"),
    [
        (f"{MANIFEST_FILENAME}.enc", "directory"),
        (f"{MANIFEST_FILENAME}.enc", "dangling"),
        (f"{MANIFEST_FILENAME}.enc", "file"),
        (MANIFEST_FILENAME, "directory"),
        (MANIFEST_FILENAME, "dangling"),
    ],
)
def test_a_second_manifest_entry_never_leaves_one_to_decide(
    home, tmp_path, monkeypatch, entry, how
):
    from openadapt_flow import crypto

    run = _run(tmp_path, "run")
    checkpoints = run / CHECKPOINTS_DIRNAME
    checkpoints.mkdir()
    if entry == MANIFEST_FILENAME:  # a valid encrypted one, not synthetic
        monkeypatch.setenv(crypto.ENV_KEY, "the-deployment-key")
        CheckpointStore(run).write_manifest(
            RunManifest(workflow_name="w", bundle_dir="b")
        )
        assert (checkpoints / f"{MANIFEST_FILENAME}.enc").is_file()
        assert CheckpointStore(run).read_manifest().synthetic_app is False
    else:
        _plain_manifest(checkpoints)
    path = checkpoints / entry
    if how == "directory":
        path.mkdir()
    elif how == "dangling":
        path.symlink_to(checkpoints / "gone.json")
    else:
        path.write_bytes(b"\x00garbage")
    with pytest.raises(ManifestUnreadable):
        run_is_synthetic(run, (run / "report.json").read_bytes())
    _refuses_everywhere(run, home, "manifest_unreadable")


def test_one_valid_plaintext_manifest_still_reads_as_not_synthetic(home, tmp_path):
    run = _run(tmp_path, "run")
    (run / CHECKPOINTS_DIRNAME).mkdir()
    _plain_manifest(run / CHECKPOINTS_DIRNAME)
    assert not run_is_synthetic(run, (run / "report.json").read_bytes())


def _bom_synthetic_run(tmp_path: Path) -> Path:
    run = _run(tmp_path, "run")
    report = {**REPORT, "synthetic_app": True}
    (run / "report.json").write_bytes(BOM + json.dumps(report).encode("utf-8"))
    return run


def test_a_byte_order_mark_report_never_opens_the_machine_key(
    home, tmp_path, monkeypatch, capsys
):
    from openadapt_flow.__main__ import main

    def no_key(*_a, **_k):
        raise AssertionError("the machine key was opened for a synthetic report")

    monkeypatch.setattr("openadapt_flow.offline_seal.signer_for", no_key)
    run = _bom_synthetic_run(tmp_path)
    _refuses_everywhere(run, home, "report_unreadable")
    seal_home = tmp_path / "cli-home"
    assert main(["local-seal", "--home", str(seal_home), "run", str(run)]) == 1
    assert "report_unreadable" in capsys.readouterr().err
    assert not seal_home.exists()


def _both_manifests(run: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An encrypted manifest that says real, and a plaintext one that says synthetic."""
    from openadapt_flow import crypto

    monkeypatch.setenv(crypto.ENV_KEY, "the-deployment-key")
    checkpoints = run / CHECKPOINTS_DIRNAME
    CheckpointStore(run).write_manifest(RunManifest(workflow_name="w", bundle_dir="b"))
    flagged = RunManifest(workflow_name="w", bundle_dir="b", synthetic_app=True)
    (checkpoints / MANIFEST_FILENAME).write_text(flagged.model_dump_json())
    assert (checkpoints / f"{MANIFEST_FILENAME}.enc").is_file()


def test_resume_refuses_a_second_manifest_beside_the_one_it_read(tmp_path, monkeypatch):
    """resume() reads the encrypted manifest; the plaintext one may say synthetic."""
    import importlib
    from contextlib import contextmanager
    from types import SimpleNamespace

    resume_mod = importlib.import_module("openadapt_flow.runtime.durable.resume")
    run = tmp_path / "paused"
    run.mkdir()
    _both_manifests(run, monkeypatch)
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
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


DUPLICATE = b'{"workflow_name": "w", "bundle_dir": "b", "synthetic_app": true, '
DUPLICATE += b'"synthetic_app": false}'


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_manifest_with_a_repeated_key_is_unreadable(
    home, tmp_path, monkeypatch, encrypted
):
    """Ordinary JSON keeps the last ``synthetic_app``; another reader the first."""
    run = _run(tmp_path, "run")
    checkpoints = run / CHECKPOINTS_DIRNAME
    checkpoints.mkdir()
    if encrypted:
        from openadapt_flow import crypto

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
        (checkpoints / MANIFEST_FILENAME).write_bytes(DUPLICATE)
    with pytest.raises(ValueError, match="duplicate JSON key"):
        CheckpointStore(run).read_manifest()
    with pytest.raises(ManifestUnreadable):
        run_is_synthetic(run, (run / "report.json").read_bytes())
    _refuses_everywhere(run, home, "manifest_unreadable")
