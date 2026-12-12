"""Codex R57: a fail-closed correction is bound only as the exact bytes the
replayer wrote; a terminal candidate changed after it was prepared refuses
before it is installed or its pause consumed; an anchored Seal stays
anchored when a partial restore drops its anchor; reentry without a handle
compares the identity the hold took; every settlement barrier names its
attempt; the plaintext lock file is made through the held handle; an alias
first used on reentry stays bound; reentry checks sealed-set boundaries; a
Cloud backup is repaired only through the descriptor it was read from; a
volume-root side lock makes no lock file; and a FIFO anchor fails receipt
verification."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import threading
import types
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    _receipt_settlement,
    offline_seal,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
from .test_execute_key_role_r55 import _pending  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("OPENADAPT_NO_OUTBOUND", raising=False)
    return home


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _tag(raw: bytes) -> str:
    return receipt_record._sha256_tag(raw)


def _candidate(run: Path) -> Path:
    from openadapt_flow.ir import RunReport

    resumed = RunReport.model_validate({**REPORT, "workflow_name": "resumed"})
    return resumed.save(run, filename=receipt_record.TERMINAL_CANDIDATE)


def _published(run: Path, attempt: str = "a1") -> str:
    """A terminal report installed, its barrier raised, its pause consumed."""
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    store = CheckpointStore(run)
    candidate = _candidate(run)
    digest = _tag(candidate.read_bytes())
    receipt_record.publish_resumed_report(
        run,
        candidate,
        lambda _pinned: store.clear_pending(),
        attempt=attempt,
        report_sha256=digest,
    )
    return digest


def _barrier(run: Path) -> dict:  # type: ignore[type-arg]
    return json.loads((run / receipt_record.SETTLEMENT_BARRIER).read_text())


# 1. P1: the FAILED correction is bound only as the bytes the replayer wrote.


def _coordinator(run: Path, bound: list[bytes]):  # type: ignore[no-untyped-def]
    """A completed continuation's coordinator over ``run``: its owner and
    manifest check out, and its authority records what it binds."""
    from openadapt_flow.runtime.durable.continuation import ContinuationCoordinator

    def correct(_manifest, **kwargs):  # type: ignore[no-untyped-def]
        bound.append(kwargs["corrected_report_json"])

    fake = types.SimpleNamespace(
        run_dir=run,
        store=types.SimpleNamespace(
            state_lock=contextlib.nullcontext, read_manifest=lambda: object()
        ),
        _validate_owned=lambda _token: types.SimpleNamespace(phase="completed"),
        authority=types.SimpleNamespace(correct_terminal_projection_failure=correct),
    )
    token = types.SimpleNamespace(attempt_id="a1")
    method = ContinuationCoordinator.correct_terminal_projection_failure
    return lambda **kwargs: method(fake, token, **kwargs)  # type: ignore[arg-type]


def test_a_report_saved_over_the_correction_keeps_the_barrier(tmp_path, monkeypatch):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    settled = _published(run)
    failed = RunReport.model_validate({**REPORT, "execution_outcome": "FAILED"})
    raw = failed.report_bytes()
    real_save = receipt_record.save_report_bytes

    def save_then_concurrent(run_dir: Path, path: Path, payload: bytes) -> None:
        real_save(run_dir, path, payload)
        # Another writer saves the same JSON one newline apart.
        (run / "report.json").write_bytes(payload + b"\n")

    monkeypatch.setattr(receipt_record, "save_report_bytes", save_then_concurrent)
    monkeypatch.setattr(_receipt_run_dir, "save_report_bytes", save_then_concurrent)
    bound: list[bytes] = []
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        _coordinator(run, bound)(
            original_report_sha256=settled, corrected_report_json=raw
        )
    assert refused.value.code == "settlement_mismatch"
    assert bound == []  # never bound as the authoritative correction
    assert _barrier(run)["report_sha256"] == settled  # the barrier kept
    assert (run / "report.json").read_bytes() == raw + b"\n"


def test_the_correction_written_is_the_one_bound_and_settled(tmp_path):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    settled = _published(run)
    raw = RunReport.model_validate(
        {**REPORT, "execution_outcome": "FAILED"}
    ).report_bytes()
    bound: list[bytes] = []
    digest = _coordinator(run, bound)(
        original_report_sha256=settled, corrected_report_json=raw
    )
    assert digest == _tag(raw) and bound == [raw]
    assert (run / "report.json").read_bytes() == raw
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()


def test_the_replayer_hands_over_the_correction_bytes():
    import inspect

    from openadapt_flow.runtime import replayer

    source = inspect.getsource(replayer)
    assert "corrected_report_json=finalized.report_bytes()" in source
    assert "corrected_report_path" not in source


# 2. P1: a candidate changed after it was prepared refuses before anything.


def test_a_candidate_changed_after_prepare_refuses_first(tmp_path):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    store = CheckpointStore(run)
    store.write_pending(_pending("continuing"))
    original_report = (run / "report.json").read_bytes()
    candidate = _candidate(run)
    prepared = _tag(candidate.read_bytes())  # what prepare_terminal fenced
    candidate.write_bytes(candidate.read_bytes() + b" ")  # changed afterwards
    consumed: list[Path] = []
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.publish_resumed_report(
            run,
            candidate,
            consumed.append,
            attempt="a1",
            report_sha256=prepared,
        )
    assert refused.value.code == "settlement_mismatch"
    assert consumed == []  # the pause never consumed
    assert store.read_pending() is not None
    assert (run / "report.json").read_bytes() == original_report  # never promoted
    assert candidate.exists()
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()


def test_the_guard_publishes_with_its_attempt_and_prepared_digest(
    tmp_path, monkeypatch
):
    from openadapt_flow.runtime.durable.continuation import ContinuationGuard

    seen: list[dict] = []  # type: ignore[type-arg]
    monkeypatch.setattr(
        receipt_record,
        "publish_resumed_report",
        lambda *args, **kwargs: seen.append(kwargs),
    )
    monkeypatch.setattr(
        _receipt_settlement,
        "publish_resumed_report",
        lambda *args, **kwargs: seen.append(kwargs),
    )
    guard = ContinuationGuard.__new__(ContinuationGuard)
    guard.token = types.SimpleNamespace(attempt_id="a7")  # type: ignore[assignment]
    run = _plain_run(tmp_path)
    guard.publish_terminal(run, run / "c", lambda _p: None, report_sha256="sha256:x")
    assert seen == [{"attempt": "a7", "report_sha256": "sha256:x"}]


# 3. P1: an anchor a partial restore dropped still blocks replacing the Seal.


@_POSIX
@pytest.mark.parametrize(
    "dropped,code",
    [
        ("seal.anchor.json", "already_anchored"),  # structural: the index alone
        # A sealed member gone fails the set's own check before that.
        ("receipt.anchor.json", "report_unreadable"),
    ],
)
def test_an_anchored_encrypted_run_restored_without_its_anchor_refuses(
    tmp_path, home, encrypted, monkeypatch, dropped, code
):
    from openadapt_flow import seal_anchor
    from openadapt_flow.offline_seal import signer_for

    from .test_seal_anchor import FakeRekor

    rekor = FakeRekor()
    run = _encrypted_run(tmp_path, "run")
    signer = signer_for(home)
    offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    receipt_record.write_receipt_record(run, signer=signer)
    kwargs = dict(log_keys=[rekor.log], submit=rekor.submit, env={})
    if dropped.startswith("seal"):
        seal_anchor.anchor_seal(run / "seal.json", signer, **kwargs)
    else:
        seal_anchor.anchor_receipt(run / "receipt.json", signer, **kwargs)
    assert offline_seal.recorded_in_index(run / dropped)
    # The partial restore: every file on disk for the anchor is gone, while
    # the authenticated index still records it.
    for name in os.listdir(run):
        if name.startswith(dropped):
            os.unlink(run / name)
    seal_before = (run / "seal.json").read_bytes()
    with pytest.raises(offline_seal.LocalSealError) as refused:
        offline_seal.seal_run(
            run,
            home=home,
            signer=signer,
            enqueue=False,
            authorization=("sha256:" + "ab" * 32, "item-2"),
            replace_unanchored=True,
        )
    assert refused.value.code == code
    assert (run / "seal.json").read_bytes() == seal_before


def test_redaction_refuses_an_anchor_its_sealed_index_records(tmp_path, monkeypatch):
    from openadapt_flow import report_redaction

    run = _plain_run(tmp_path)
    monkeypatch.setattr(
        offline_seal,
        "recorded_in_index",
        lambda path: Path(path).name == "seal.anchor.json",
    )
    with pytest.raises(report_redaction.RedactRunError, match="seal.anchor.json"):
        report_redaction.redact_run(run)


# 4. P1: without a handle, reentry compares the identity the hold took.


@_POSIX
def test_reentry_without_a_handle_refuses_a_replaced_run(
    tmp_path, encrypted, monkeypatch
):
    @contextlib.contextmanager
    def no_handle(_run: Path, *_late):  # type: ignore[no-untyped-def]
        yield None  # the Windows branch: no dir_fd

    monkeypatch.setattr(_receipt_run_dir, "_pin_directory", no_handle)
    run = _encrypted_run(tmp_path, "run")
    entered: list[Path] = []
    with receipt_record.receipt_lock(run):
        os.rename(run, tmp_path / "run-moved")
        shutil.copytree(tmp_path / "run-moved", run)  # a copy at its name
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            with receipt_record.receipt_lock(run) as inner:
                entered.append(inner)
        assert refused.value.code == "run_replaced"
        with pytest.raises(receipt_record.ReceiptRecordError, match="run_replaced"):
            receipt_record.held_sealed(Path(os.path.realpath(run)))
    assert entered == []


# 5. P2: every settlement barrier names its attempt from creation.


def test_the_barrier_names_its_attempt_from_creation(tmp_path):
    run = _plain_run(tmp_path)
    settled = _published(run, attempt="a1")
    assert _barrier(run)["attempt"] == "a1"
    for attempt in (None, ""):
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            receipt_record.settle_resumed_report(
                run,
                report_sha256=settled,
                attempt=attempt,  # type: ignore[arg-type]
            )
        assert refused.value.code == "settlement_mismatch"
    assert (run / receipt_record.SETTLEMENT_BARRIER).exists()
    receipt_record.settle_resumed_report(run, report_sha256=settled, attempt="a1")
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()


def test_a_publication_without_an_attempt_refuses(tmp_path):
    run = _plain_run(tmp_path)
    candidate = _candidate(run)
    with pytest.raises(receipt_record.ReceiptRecordError, match="settlement_mismatch"):
        receipt_record.publish_resumed_report(
            run,
            candidate,
            lambda _p: None,
            attempt=None,  # type: ignore[arg-type]
            report_sha256=_tag(candidate.read_bytes()),
        )
    assert candidate.exists()
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()


def test_the_replayer_publishes_through_the_guard():
    import inspect

    from openadapt_flow.runtime import replayer

    tail = inspect.getsource(replayer).split("prepare_terminal(")[1][:600]
    assert "publish_terminal(" in tail and "report_sha256=report_sha256" in tail


# 6. P2: the plaintext lock file is made through the held handle.


@_POSIX
def test_a_sealed_set_swapped_in_before_locking_gets_no_lock_file(
    tmp_path, encrypted, monkeypatch
):
    run = _plain_run(tmp_path)
    source = _encrypted_run(tmp_path, "sealed-source")
    moved = tmp_path / "run-moved"
    original = receipt_record._take_receipt_lock

    def swap_then_take(path: Path, sealed: bool, *rest):  # type: ignore[no-untyped-def]
        os.rename(run, moved)
        os.rename(source, run)  # a finished sealed set at the run's name
        return original(path, sealed, *rest)

    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", swap_then_take)
    before = sorted(os.listdir(source))
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run):
            pass
    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", original)
    assert refused.value.code == "run_replaced"
    assert sorted(os.listdir(run)) == before  # zero files in the sealed set
    assert receipt_record.LOCK_FILE not in os.listdir(run)
    sealed_set.open_set(run).verify_all()  # still verifies cleanly
    assert (moved / receipt_record.LOCK_FILE).exists()  # in the run held


# 7. P2: an alias first used on reentry stays bound to that run.


@_POSIX
def test_an_alias_first_used_on_reentry_stays_bound(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    run_a = _plain_run(first)
    run_b = _plain_run(second)
    alias = tmp_path / "alias"
    alias.symlink_to(run_a, target_is_directory=True)
    entered: list[Path] = []
    with receipt_record.receipt_lock(run_a), receipt_record.receipt_lock(run_b):
        with receipt_record.receipt_lock(alias) as held_a:
            assert held_a == Path(os.path.realpath(run_a))
            alias.unlink()
            alias.symlink_to(run_b, target_is_directory=True)
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                with receipt_record.receipt_lock(alias) as inner:
                    entered.append(inner)
            assert refused.value.code == "run_replaced"
        # Its context ended: the alias is bound to no hold any longer.
        with receipt_record.receipt_lock(alias) as now_b:
            assert now_b == Path(os.path.realpath(run_b))
    assert entered == []


# 8. P2: reentry checks the sealed-set boundary first.


@_POSIX
def test_reentry_through_dotdot_in_a_sealed_set_refuses(tmp_path, encrypted):
    sealed = _encrypted_run(tmp_path, "sealed")
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(sealed_set.SealedSetError):
        with receipt_record.receipt_lock(sealed / ".." / "run"):
            pass
    with receipt_record.receipt_lock(run):
        with pytest.raises(sealed_set.SealedSetError):
            with receipt_record.receipt_lock(sealed / ".." / "run"):
                pass


# 9. P2: a Cloud backup is repaired only through the descriptor it was read from.


@_POSIX
def test_a_backup_restored_after_the_read_is_never_overwritten(tmp_path, monkeypatch):
    from openadapt_flow import cloud_seal

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root opens a mode 000 file")
    run = tmp_path / "run"
    run.mkdir()
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")  # an interrupted attach's empty backup
    distinct = b'{"run_id": "another complete report"}\n'
    restored = run / "restored.json"
    restored.write_bytes(distinct)
    os.chmod(restored, 0)
    real_open = cloud_seal._open_backup

    def read_then_restore(path: Path):  # type: ignore[no-untyped-def]
        opened = real_open(path)
        os.replace(restored, backup)  # a mode-000 backup restored at its name
        return opened

    monkeypatch.setattr(cloud_seal, "_open_backup", read_then_restore)
    try:
        with receipt_record.receipt_lock(run):
            with pytest.raises(cloud_seal.CloudSealError) as refused:
                cloud_seal._keep_once(backup, b'{"run_id": "original"}\n', first=True)
        assert refused.value.code == "backup_unreadable"
        assert os.stat(backup).st_mode & 0o777 == 0  # untouched
        os.chmod(backup, 0o600)
        assert backup.read_bytes() == distinct
    finally:
        for path in (backup, restored):
            if path.exists():
                os.chmod(path, 0o600)


@_POSIX
def test_an_empty_backup_is_repaired_by_a_fresh_file(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b'{"run_id": "orig')  # a truncated prefix
    os.chmod(backup, 0o644)
    inode = os.stat(backup).st_ino
    original = b'{"run_id": "original"}\n'
    with receipt_record.receipt_lock(run):
        cloud_seal._keep_once(backup, original, first=True)
    assert backup.read_bytes() == original
    # R59: never written into the file opened (a name linked to it would
    # get the report): a fresh owner-only file renamed over it.
    assert os.stat(backup).st_ino != inode
    assert os.stat(backup).st_mode & 0o777 == 0o600


@_POSIX
def test_a_mode_000_backup_refuses_untouched(tmp_path):
    from openadapt_flow import cloud_seal

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root opens a mode 000 file")
    run = tmp_path / "run"
    run.mkdir()
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")
    os.chmod(backup, 0)
    try:
        with receipt_record.receipt_lock(run):
            with pytest.raises(cloud_seal.CloudSealError) as refused:
                cloud_seal._keep_once(backup, b'{"run_id": "original"}\n', first=True)
        assert refused.value.code == "backup_unreadable"
        assert os.stat(backup).st_mode & 0o777 == 0
    finally:
        os.chmod(backup, 0o600)
    assert backup.read_bytes() == b""


# 10. P2: a volume-root side lock refuses before any lock file is made.


@_POSIX
def test_a_volume_root_side_lock_makes_no_lock_file(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir(mode=0o700)
    monkeypatch.setenv("OPENADAPT_SEALED_LOCK_DIR", str(lock_dir))
    with pytest.raises(sealed_set.SealedSetError):
        with sealed_set.side_lock("/", "receipt"):
            pass
    assert os.listdir(lock_dir) == []


# 11. P2: a FIFO at receipt.anchor.json fails receipt verification at once.


@_POSIX
def test_a_fifo_receipt_anchor_fails_verification(tmp_path, home):
    from openadapt_types.receipt import RoleKey

    from openadapt_flow.offline_seal import signer_for

    run = _plain_run(tmp_path)
    signer = signer_for(home)
    receipt_record.write_receipt_record(run, signer=signer)
    entry = signer.registry_entry()
    registry = [RoleKey(entry["key_id"], entry["public_key"], "this_computer")]
    assert receipt_record.verify_run_receipt(run, registry).ok
    os.mkfifo(run / "receipt.anchor.json")
    outcome: list[object] = []
    worker = threading.Thread(
        target=lambda: outcome.append(receipt_record.verify_run_receipt(run, registry)),
        daemon=True,
    )
    worker.start()
    worker.join(10)
    if worker.is_alive():  # unblock the reader so the suite can go on
        os.close(os.open(run / "receipt.anchor.json", os.O_WRONLY | os.O_NONBLOCK))
    assert not worker.is_alive(), "verification blocked on the FIFO"
    assert outcome and outcome[0].ok is False  # type: ignore[attr-defined]


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_a_non_regular_receipt_anchor_fails_verification(tmp_path, home, kind):
    from openadapt_types.receipt import RoleKey

    from openadapt_flow.offline_seal import signer_for

    run = _plain_run(tmp_path)
    signer = signer_for(home)
    receipt_record.write_receipt_record(run, signer=signer)
    entry = signer.registry_entry()
    registry = [RoleKey(entry["key_id"], entry["public_key"], "this_computer")]
    anchor = run / "receipt.anchor.json"
    if kind == "symlink":
        anchor.symlink_to(run / "missing.json")
    else:
        anchor.mkdir()
    assert receipt_record.verify_run_receipt(run, registry).ok is False
