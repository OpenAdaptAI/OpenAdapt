"""Codex R56: a receipt lock binds sealed or plaintext, the directory it
holds and the lock it takes in one acquisition; a settlement barrier names
the run, attempt and report it settles; reentry follows what a name reaches
on disk, never a lexical spelling; anchors of an encrypted run stay in its
sealed set; Windows staging checks the DACL the volume enforced before its
first byte; the post-command Seal checks this invocation wrote the report
in the directory it holds; an unreadable Cloud backup is kept and refuses;
a bound store's first approval commits whole; a volume-root set's run lock
refuses; and a FIFO at an anchor's name never blocks."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import types
from pathlib import Path, PureWindowsPath

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    offline_seal,
    private_file,
    receipt_record,
    report_writes,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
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


def _refusals(run: Path, home: Path) -> tuple[str, str]:
    """The codes a receipt and a Seal on ``run`` refuse with."""
    with pytest.raises(receipt_record.ReceiptRecordError) as receipt:
        receipt_record.write_receipt_record(run, home=home)
    with pytest.raises(offline_seal.LocalSealError) as seal:
        offline_seal.seal_run(run, home=home)
    return receipt.value.code, seal.value.code


def _tag(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


# 1. P1: classification, directory and lock are bound in one acquisition.


@_POSIX
def test_a_sealed_dir_swapped_in_after_the_open_refuses(
    tmp_path, encrypted, monkeypatch
):
    run = _plain_run(tmp_path)
    source = _encrypted_run(tmp_path, "sealed-source")
    moved = tmp_path / "run-moved"
    real = Path(os.path.realpath(run))
    original = sealed_set.is_sealed_path
    swapped: list[bool] = []

    def swap_then_classify(path):  # type: ignore[no-untyped-def]
        result = original(path)
        if Path(path) == real and not swapped:
            swapped.append(True)
            os.rename(run, moved)  # the plaintext run the handle holds
            os.rename(source, run)  # a sealed run at its name
        return result

    monkeypatch.setattr(sealed_set, "is_sealed_path", swap_then_classify)
    before = sorted(os.listdir(source))
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run) as pinned:
            receipt_record.publish_file(pinned / "receipt.private.json", b"secret")
    monkeypatch.setattr(sealed_set, "is_sealed_path", original)
    assert swapped and refused.value.code == "run_replaced"
    assert sorted(os.listdir(run)) == before  # nothing written in the sealed run
    assert not (moved / "receipt.private.json").exists()


@_POSIX
def test_a_sealed_dir_swapped_in_before_the_open_is_written_sealed(
    tmp_path, encrypted, monkeypatch
):
    run = _plain_run(tmp_path)
    source = _encrypted_run(tmp_path, "sealed-source")
    moved = tmp_path / "run-moved"
    original = receipt_record._pin_directory

    def swap_then_pin(path: Path, *late):  # type: ignore[no-untyped-def]
        os.rename(run, moved)
        os.rename(source, run)
        return original(path, *late)

    monkeypatch.setattr(_receipt_run_dir, "_pin_directory", swap_then_pin)
    with receipt_record.receipt_lock(run) as pinned:
        monkeypatch.setattr(_receipt_run_dir, "_pin_directory", original)
        assert receipt_record.held_sealed(pinned) is True  # the directory held
        receipt_record.publish_file(pinned / "receipt.private.json", b"secret")
    assert not (run / "receipt.private.json").exists()  # never plaintext
    assert sealed_set.read_bytes(run / "receipt.private.json") == b"secret"
    assert not (moved / "receipt.private.json").exists()


@_POSIX
def test_a_sealed_dir_swapped_in_while_locking_refuses(
    tmp_path, encrypted, monkeypatch
):
    import contextlib

    run = _plain_run(tmp_path)
    source = _encrypted_run(tmp_path, "sealed-source")
    original = receipt_record._take_receipt_lock

    @contextlib.contextmanager
    def take(path: Path, sealed: bool, *rest):  # type: ignore[no-untyped-def]
        with original(path, sealed, *rest):
            os.rename(run, tmp_path / "run-moved")
            os.rename(source, run)
            yield

    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", take)
    before = sorted(os.listdir(source))
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run):
            pass
    assert refused.value.code == "run_replaced"
    assert sorted(os.listdir(run)) == before


# 2. P1: the settlement barrier is lowered only for the report it names.


def _published(run: Path, *, attempt="a1"):  # type: ignore[no-untyped-def]
    """A durable resume's terminal report installed with its barrier raised
    and its pause consumed; give the installed report's digest."""
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    store = CheckpointStore(run)
    resumed = RunReport.model_validate({**REPORT, "workflow_name": "resumed"})
    candidate = resumed.save(run, filename=receipt_record.TERMINAL_CANDIDATE)
    digest = _tag(candidate.read_bytes())
    receipt_record.publish_resumed_report(
        run,
        candidate,
        lambda _pinned: store.clear_pending(),
        attempt=attempt,
        report_sha256=digest,
    )
    return digest


def test_a_report_saved_before_settlement_keeps_the_barrier(tmp_path, home):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    settled = _published(run)
    barrier = json.loads((run / receipt_record.SETTLEMENT_BARRIER).read_text())
    found = os.stat(run)
    assert barrier == {
        "run": [found.st_dev, found.st_ino],
        "attempt": "a1",
        "report_sha256": settled,
    }
    # A concurrent save writes report B between promotion and settlement.
    RunReport.model_validate({**REPORT, "workflow_name": "other"}).save(run)
    other = _tag((run / "report.json").read_bytes())
    for digest in (settled, other):
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            receipt_record.settle_resumed_report(
                run, report_sha256=digest, attempt="a1"
            )
        assert refused.value.code == "settlement_mismatch"
    assert (run / receipt_record.SETTLEMENT_BARRIER).exists()
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")


def test_settlement_needs_the_attempt_bound(tmp_path, home):
    run = _plain_run(tmp_path)
    settled = _published(run)
    receipt_record.rebind_settlement(run, attempt="a1", report_sha256=settled)
    with pytest.raises(receipt_record.ReceiptRecordError, match="mismatch"):
        receipt_record.rebind_settlement(run, attempt="a2", report_sha256=settled)
    with pytest.raises(receipt_record.ReceiptRecordError, match="mismatch"):
        receipt_record.settle_resumed_report(run, report_sha256=settled, attempt="a2")
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")
    receipt_record.settle_resumed_report(run, report_sha256=settled, attempt="a1")
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()
    receipt_record.write_receipt_record(run, home=home)


def test_a_failed_correction_moves_the_barrier_only_to_report_json(tmp_path, home):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    settled = _published(run, attempt="a1")
    failed = RunReport.model_validate({**REPORT, "execution_outcome": "FAILED"})
    raw = failed.report_bytes()
    with pytest.raises(receipt_record.ReceiptRecordError, match="mismatch"):
        # The correction is not report.json yet: never bound.
        receipt_record.rebind_settlement(
            run, attempt="a1", report_sha256=_tag(raw), previous_sha256=settled
        )
    failed.save(run)
    corrected = _tag((run / "report.json").read_bytes())
    receipt_record.rebind_settlement(
        run, attempt="a1", report_sha256=corrected, previous_sha256=settled
    )
    assert (
        json.loads((run / receipt_record.SETTLEMENT_BARRIER).read_text())[
            "report_sha256"
        ]
        == corrected
    )
    with pytest.raises(receipt_record.ReceiptRecordError, match="mismatch"):
        receipt_record.settle_resumed_report(run, report_sha256=settled, attempt="a1")
    receipt_record.settle_resumed_report(run, report_sha256=corrected, attempt="a1")
    assert not (run / receipt_record.SETTLEMENT_BARRIER).exists()


# 3. P1: reentry follows what the name reaches on disk.


@_POSIX
def test_link_dotdot_locks_the_run_it_reaches(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    held = _plain_run(left)
    other = _plain_run(right)
    (right / "sub").mkdir()
    (left / "link").symlink_to(right / "sub", target_is_directory=True)
    given = Path(f"{left}/link/../run")  # the kernel reaches right/run
    with receipt_record.receipt_lock(held) as outer:
        with receipt_record.receipt_lock(given) as inner:
            assert inner == Path(os.path.realpath(other))
            assert inner != outer
            assert receipt_record.held_directory(inner) is not None
            assert (other / receipt_record.LOCK_FILE).exists()
        assert receipt_record.held_directory(outer) is not None  # still held


@_POSIX
def test_an_original_alias_with_a_retargeted_parent_refuses(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    _plain_run(first)
    _plain_run(second)
    via = tmp_path / "via"
    via.symlink_to(first, target_is_directory=True)
    entered: list[Path] = []
    with receipt_record.receipt_lock(via / "run"):
        via.unlink()
        via.symlink_to(second, target_is_directory=True)
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            with receipt_record.receipt_lock(via / "run") as inner:
                entered.append(inner)
        assert refused.value.code == "run_replaced"
    assert entered == []
    assert sorted(os.listdir(second / "run")) == ["report.json"]  # no lock


@_POSIX
def test_an_alias_retargeted_at_another_held_run_refuses(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    _plain_run(first)
    other = _plain_run(second)
    via = tmp_path / "via"
    via.symlink_to(first, target_is_directory=True)
    entered: list[Path] = []
    with receipt_record.receipt_lock(via / "run"):
        with receipt_record.receipt_lock(other):
            via.unlink()
            via.symlink_to(second, target_is_directory=True)
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                with receipt_record.receipt_lock(via / "run") as inner:
                    entered.append(inner)
            assert refused.value.code == "run_replaced"
    assert entered == []


# 4. P1: an encrypted run's anchors are written and read in its sealed set.


@_POSIX
def test_anchoring_an_encrypted_run_keeps_it_verifiable(
    tmp_path, home, encrypted, monkeypatch
):
    from openadapt_types.receipt import RoleKey

    from openadapt_flow import seal_anchor
    from openadapt_flow.offline_seal import signer_for

    from .test_seal_anchor import FakeRekor

    rekor = FakeRekor()
    monkeypatch.setattr(seal_anchor, "default_log_keys", lambda: [rekor.log])
    run = _encrypted_run(tmp_path, "run")
    signer = signer_for(home)
    offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    receipt_record.write_receipt_record(run, signer=signer)
    kwargs = dict(
        log_url="https://rekor.example",
        log_keys=[rekor.log],
        submit=rekor.submit,
        env={},
    )
    seal_anchor.anchor_seal(run / "seal.json", signer, **kwargs)
    seal_anchor.anchor_receipt(run / "receipt.json", signer, **kwargs)
    assert len(rekor.submitted) == 2
    reopened = sealed_set.open_set(run)
    for name in ("seal.anchor.json", "receipt.anchor.json"):
        assert reopened.is_file(name)  # recorded in the sealed index
    assert not (run / "receipt.anchor.json").exists()  # sealed, not plaintext
    reopened.verify_all()  # zero SealedSetError on reopening
    # Idempotent: the sealed anchors are read back and nothing is resubmitted.
    seal_anchor.anchor_seal(run / "seal.json", signer, **kwargs)
    seal_anchor.anchor_receipt(run / "receipt.json", signer, **kwargs)
    assert len(rekor.submitted) == 2
    entry = signer.registry_entry()
    registry = [RoleKey(entry["key_id"], entry["public_key"], "this_computer")]
    result = receipt_record.verify_run_receipt(run, registry)
    assert result.ok, result.detail
    assert result.signer_lines[-1].startswith("Logged publicly at ")
    anchor = seal_anchor.load_anchor(run / "seal.json")
    assert anchor is not None and "entry" in anchor


# 5. P1: Windows staging checks the DACL the volume enforced.


def _windows_staging(tmp_path: Path, monkeypatch, *, persists: bool, aces):  # type: ignore[no-untyped-def]
    """Stage ``b.json`` as on Windows, the file made for real, the volume
    and DACL Windows reports given; give what was written."""
    written: list[bytes] = []
    user = object()
    real_fdopen = os.fdopen

    def fdopen(fd: int, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        stream = real_fdopen(fd, *args, **kwargs)  # type: ignore[arg-type]
        write = stream.write
        stream.write = lambda data: written.append(data) or write(data)  # type: ignore[method-assign]
        return stream

    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(private_file, "_private_security_attributes", object)
    monkeypatch.setattr(
        private_file,
        "_open_new_windows",
        lambda path, _a: os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
    )
    monkeypatch.setattr(private_file, "_volume_persists_acls", lambda _fd: persists)
    monkeypatch.setattr(
        private_file,
        "_handle_dacl",
        lambda _fd: (
            True,
            [(kind, user if who == "me" else who) for kind, who in aces],
            user,
        ),
    )
    monkeypatch.setattr(private_file, "_current_user_sid", lambda: user)
    monkeypatch.setattr(os, "fdopen", fdopen)
    return written


def test_a_volume_without_persistent_acls_writes_nothing(tmp_path, monkeypatch):
    written = _windows_staging(tmp_path, monkeypatch, persists=False, aces=[(0, "me")])
    with pytest.raises(private_file.PrivateFileError):
        private_file.write_private_atomically(tmp_path, "b.json", b"secret")
    monkeypatch.undo()
    assert written == [] and os.listdir(tmp_path) == []


def test_a_dacl_granting_another_sid_writes_nothing(tmp_path, monkeypatch):
    written = _windows_staging(
        tmp_path, monkeypatch, persists=True, aces=[(0, "me"), (0, "Everyone")]
    )
    with pytest.raises(private_file.PrivateFileError):
        private_file.write_private_atomically(tmp_path, "b.json", b"secret")
    monkeypatch.undo()
    assert written == [] and os.listdir(tmp_path) == []


def test_an_enforced_owner_only_dacl_is_written(tmp_path, monkeypatch):
    written = _windows_staging(tmp_path, monkeypatch, persists=True, aces=[(0, "me")])
    assert private_file.write_private_atomically(tmp_path, "b.json", b"{}")
    monkeypatch.undo()
    assert written == [b"{}"]
    assert (tmp_path / "b.json").read_bytes() == b"{}"


def test_an_unverifiable_dacl_is_a_private_file_error(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("the Win32 modules are present")
    path = tmp_path / "b.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with pytest.raises(private_file.PrivateFileError):
            private_file._require_owner_only(descriptor, os.fspath(path))
    finally:
        os.close(descriptor)


# 6. P1: the post-command Seal checks ownership in the directory it holds.


def _swap_after_check(run: Path, monkeypatch) -> list[Path]:  # type: ignore[no-untyped-def]
    """Swap ``run`` for a byte-identical copy right after the outer
    ownership check; give where the original went."""
    real = report_writes.written_here
    moved: list[Path] = []

    def check_then_swap(run_dir, raw):  # type: ignore[no-untyped-def]
        found = real(run_dir, raw)
        if not moved:
            moved.append(run.with_name("run-moved"))
            os.rename(run, moved[0])
            shutil.copytree(moved[0], run)
        return found

    monkeypatch.setattr(report_writes, "written_here", check_then_swap)
    return moved


def test_a_byte_identical_folder_swapped_in_is_never_sealed(
    tmp_path, home, monkeypatch
):
    from openadapt_flow.ir import RunReport

    run = tmp_path / "run"
    args = types.SimpleNamespace(command="run", run_dir=str(run), demo_app=False)
    with report_writes.invocation():
        RunReport.model_validate(REPORT).save(run)
        moved = _swap_after_check(run, monkeypatch)
        notes = receipt_record.post_command_notes(args)
    assert moved and notes == ["offline seal not written: report_changed"]
    assert not (run / "seal.json").exists()
    assert not moved[0].joinpath("seal.json").exists()


def test_the_folder_written_is_sealed(tmp_path, home):
    from openadapt_flow.ir import RunReport

    run = tmp_path / "run"
    args = types.SimpleNamespace(command="run", run_dir=str(run), demo_app=False)
    with report_writes.invocation():
        RunReport.model_validate(REPORT).save(run)
        notes = receipt_record.post_command_notes(args)
    assert notes and notes[0].startswith("offline seal: ")
    assert (run / "seal.json").is_file()


# 7. P2: an unreadable Cloud backup is kept, and the attach refuses.


@_POSIX
def test_an_unreadable_backup_is_kept_and_refuses(tmp_path):
    from openadapt_flow import cloud_seal

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    run = tmp_path / "run"
    run.mkdir()
    backup = run / "report.pre-seal.json"
    distinct = b'{"run_id": "another complete report"}\n'
    backup.write_bytes(distinct)
    os.chmod(backup, 0)
    try:
        with receipt_record.receipt_lock(run):
            with pytest.raises(cloud_seal.CloudSealError) as refused:
                cloud_seal._keep_once(backup, b'{"run_id": "original"}\n', first=True)
        assert refused.value.code == "backup_unreadable"
        os.chmod(backup, 0o600)
        assert backup.read_bytes() == distinct
    finally:
        os.chmod(backup, 0o600)


# 8. P2: a bound store's first approval on a fresh run commits whole.


def test_a_bound_first_approval_writes_approval_and_history(tmp_path):
    from openadapt_flow.runtime.durable.approval import ApprovalRecord
    from openadapt_flow.runtime.durable.checkpoint import (
        APPROVAL_HISTORY_DIRNAME,
        CheckpointStore,
    )

    run = tmp_path / "run"
    run.mkdir()
    binding = "sha256:" + "ab" * 32
    approval = ApprovalRecord(approver="supervisor", pause_binding_sha256=binding)
    with receipt_record.receipt_lock(run) as pinned:
        store = CheckpointStore(run).bound_to(pinned)
        store.write_approval(approval)
        store.write_approval(approval)  # an exact retry is accepted
    reopened = CheckpointStore(run)
    assert reopened.read_approval() == approval
    # The history record is the store's own: ``.enc`` under the at-rest key.
    history = run / APPROVAL_HISTORY_DIRNAME / f"{'ab' * 32}.json"
    assert ApprovalRecord.model_validate(reopened._read_json(history)) == approval


def test_a_bound_read_under_an_absent_directory_is_none(tmp_path):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = tmp_path / "run"
    run.mkdir()
    with receipt_record.receipt_lock(run) as pinned:
        store = CheckpointStore(run).bound_to(pinned)
        assert store._read_file(run / "absent" / "x.json") is None
        store._remove(run / "absent" / "x.json")  # nothing there: no error


# 9. P2: a volume-root sealed set's run lock refuses.


def test_a_root_sealed_set_refuses_its_own_lock(monkeypatch):
    from openadapt_flow import sealed_maintenance

    real = sealed_set.is_sealed
    monkeypatch.setattr(
        sealed_set, "is_sealed", lambda path: Path(path) == Path("/") or real(path)
    )
    for run in ("/", "/nested-run"):
        with pytest.raises(sealed_set.SealedSetError):
            sealed_maintenance.run_lock_path(run, "receipt")


def test_a_drive_root_sealed_set_refuses_a_nested_run_lock(tmp_path, monkeypatch):
    from openadapt_flow import sealed_maintenance

    made: list[object] = []
    outer = PureWindowsPath("D:\\")
    monkeypatch.setattr(
        sealed_maintenance,
        "_outermost_enclosing_set",
        lambda found: outer if "nested-run" in os.fspath(found) else None,
    )
    monkeypatch.setattr(os, "mkdir", lambda *a, **k: made.append(a))
    with pytest.raises(sealed_set.SealedSetError):
        sealed_maintenance.run_lock_path("D:\\nested-run", "receipt")
    assert made == []  # no lock directory made anywhere


def test_a_run_beside_no_sealed_set_keeps_its_lock_beside_it(tmp_path):
    from openadapt_flow import sealed_maintenance

    run = _plain_run(tmp_path)
    real = Path(os.path.realpath(run))
    lock = sealed_maintenance.run_lock_path(run, "receipt")
    assert lock == real.parent / ".run.receipt.lock"


# 10. P2: a FIFO at an anchor's name fails at once, never blocks.


@_POSIX
@pytest.mark.parametrize("name", ["receipt.anchor.json", "seal.anchor.json"])
def test_a_fifo_at_an_anchor_name_never_blocks(tmp_path, home, name):
    from openadapt_flow import seal_anchor
    from openadapt_flow.offline_seal import signer_for

    from .test_seal_anchor import FakeRekor

    run = _plain_run(tmp_path)
    signer = signer_for(home)
    offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    receipt_record.write_receipt_record(run, signer=signer)
    os.mkfifo(run / name)
    rekor = FakeRekor()
    outcome: list[object] = []

    def anchor() -> None:
        assert seal_anchor._load_anchor_file(run / name) == {"schema": "unreadable"}
        target = run / name.replace(".anchor", "")
        anchor_one = (
            seal_anchor.anchor_receipt
            if name.startswith("receipt")
            else seal_anchor.anchor_seal
        )
        try:
            anchor_one(
                target, signer, log_keys=[rekor.log], submit=rekor.submit, env={}
            )
        except seal_anchor.AnchorError as exc:
            outcome.append(exc.code)

    worker = threading.Thread(target=anchor, daemon=True)
    worker.start()
    worker.join(10)
    if worker.is_alive():  # unblock the reader so the suite can go on
        fd = os.open(run / name, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        pytest.fail("reading the anchor FIFO blocked")
    assert outcome == ["anchor_exists"] and rekor.submitted == []
