"""Codex R58: the terminal candidate is fenced as the bytes the replayer
saved and installed as the bytes publication verified; the FAILED correction
checks report.json is still the original before writing a byte; a Cloud
backup is never repaired through another name (a hard link, a reparse
point), at mode 000, under a shared Windows ACL, or replaced when it is no
regular file, and one kept must still be there when report.json is
replaced; a plaintext lock file without a handle is made only in the run
classified; reentry never gives a path that names another directory; a
restored Seal anchor blocks a fresh Seal; and a FIFO Seal anchor fails CLI
and ordinary verification at once."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import threading
import types
from pathlib import Path
from typing import Any, Callable

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    _receipt_settlement,
    cloud_seal,
    offline_seal,
    private_file,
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


def _report(name: str) -> bytes:
    from openadapt_flow.ir import RunReport

    return RunReport.model_validate({**REPORT, "workflow_name": name}).report_bytes()


def _barrier(run: Path) -> dict:  # type: ignore[type-arg]
    return json.loads((run / receipt_record.SETTLEMENT_BARRIER).read_text())


def _published(run: Path, attempt: str = "a1") -> str:
    """A terminal report installed, its barrier raised, its pause consumed."""
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    store = CheckpointStore(run)
    raw = _report("resumed")
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    receipt_record.save_report_bytes(run, candidate, raw)
    receipt_record.publish_resumed_report(
        run,
        candidate,
        lambda _pinned: store.clear_pending(),
        attempt=attempt,
        report_sha256=_tag(raw),
    )
    return _tag(raw)


def _in_thread(call: Callable[[], Any], unblock: Path) -> list[Any]:
    """``call``'s outcome, run where a blocking read can't stall the suite."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(call())
        except BaseException as exc:  # noqa: BLE001 - recorded for the test
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    if worker.is_alive():  # unblock the reader so the suite can go on
        os.close(os.open(unblock, os.O_WRONLY | os.O_NONBLOCK))
    assert not worker.is_alive(), "blocked on the FIFO"
    return outcome


# 1. P1: terminal preparation fences the bytes saved, never another's.


def _preparing_coordinator(run: Path, fenced: list[str]):  # type: ignore[no-untyped-def]
    from openadapt_flow.runtime.durable.continuation import ContinuationCoordinator

    def prepare(_manifest, **kwargs):  # type: ignore[no-untyped-def]
        fenced.append(kwargs["report_sha256"])

    written: list[Any] = []
    fake = types.SimpleNamespace(
        run_dir=run,
        store=types.SimpleNamespace(
            state_lock=contextlib.nullcontext, read_manifest=lambda: object()
        ),
        _validate_owned=lambda _token: types.SimpleNamespace(
            phase="continuing", reject_requested=False, model_copy=lambda **kw: kw
        ),
        _write=written.append,
        _nonce_digest=lambda nonce: nonce,
        authority=types.SimpleNamespace(prepare_terminal=prepare),
    )
    token = types.SimpleNamespace(attempt_id="a1", owner_nonce="n")
    return ContinuationCoordinator.prepare_terminal.__get__(fake), token


def test_a_candidate_replaced_before_prepare_refuses(tmp_path):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    store = CheckpointStore(run)
    store.write_pending(_pending("continuing"))
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    saved_a = _report("A")
    receipt_record.save_report_bytes(run, candidate, saved_a)
    receipt_record.save_report_bytes(run, candidate, _report("B"))  # another writer
    fenced: list[str] = []
    prepare, token = _preparing_coordinator(run, fenced)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        prepare(token, candidate, expected_report_sha256=_tag(saved_a))
    assert refused.value.code == "settlement_mismatch"
    assert fenced == []  # nothing fenced
    assert store.read_pending() is not None  # the pause never consumed


def test_the_guard_saves_and_fences_the_same_bytes(tmp_path, monkeypatch):
    from openadapt_flow.runtime.durable.continuation import ContinuationGuard

    run = _plain_run(tmp_path)
    fenced: list[str] = []
    prepare, token = _preparing_coordinator(run, fenced)
    guard = ContinuationGuard.__new__(ContinuationGuard)
    guard.token = token  # type: ignore[assignment]
    guard.coordinator = types.SimpleNamespace(  # type: ignore[assignment]
        prepare_terminal=lambda _t, path, **kw: prepare(token, path, **kw)
    )
    saved_a = _report("A")
    candidate, digest = guard.prepare_terminal(run, saved_a)
    assert digest == _tag(saved_a) == fenced[0]
    assert candidate.read_bytes() == saved_a

    real_save = receipt_record.save_report_bytes

    def save_then_replaced(run_dir: Path, path: Path, payload: bytes) -> None:
        real_save(run_dir, path, payload)
        real_save(run_dir, path, _report("B"))  # B replaces A between the two

    monkeypatch.setattr(receipt_record, "save_report_bytes", save_then_replaced)
    monkeypatch.setattr(_receipt_run_dir, "save_report_bytes", save_then_replaced)
    with pytest.raises(receipt_record.ReceiptRecordError, match="settlement_mismatch"):
        guard.prepare_terminal(run, saved_a)
    assert fenced == [_tag(saved_a)]  # B never fenced


def test_the_replayer_fences_the_bytes_it_saved():
    import inspect

    from openadapt_flow.runtime import replayer

    source = inspect.getsource(replayer)
    assert (
        "prepare_terminal(\n                    run_dir, finalized.report_bytes()"
        in (source)
    )
    assert 'filename=".report.terminal-candidate.json"' not in source


# 2. P1: publication installs the very bytes it verified.


def test_a_candidate_swapped_during_the_barrier_write_is_never_installed(
    tmp_path, monkeypatch
):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    store = CheckpointStore(run)
    store.write_pending(_pending("continuing"))
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    verified = _report("A")
    receipt_record.save_report_bytes(run, candidate, verified)
    real_publish = receipt_record.publish_file

    def barrier_then_restore(path: Path, data: bytes, **kwargs: Any) -> bool:
        published = real_publish(path, data, **kwargs)
        if path.name == receipt_record.SETTLEMENT_BARRIER:
            candidate.write_bytes(_report("restored"))  # a filesystem restore
        return published

    monkeypatch.setattr(receipt_record, "publish_file", barrier_then_restore)
    monkeypatch.setattr(_receipt_run_dir, "publish_file", barrier_then_restore)
    receipt_record.publish_resumed_report(
        run,
        candidate,
        lambda _pinned: store.clear_pending(),
        attempt="a1",
        report_sha256=_tag(verified),
    )
    assert (run / "report.json").read_bytes() == verified  # only those bytes
    assert not candidate.exists()
    assert store.read_pending() is None
    assert _barrier(run)["report_sha256"] == _tag(verified)


def test_an_encrypted_publication_installs_the_verified_bytes(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    verified = _report("A")
    receipt_record.save_report_bytes(run, candidate, verified)
    receipt_record.publish_resumed_report(
        run, candidate, lambda _p: None, attempt="a1", report_sha256=_tag(verified)
    )
    assert sealed_set.read_bytes(run / "report.json") == verified
    assert not sealed_set.is_file(candidate)


# 3. P1: the FAILED correction checks report.json before writing a byte.


def _correcting(run: Path, bound: list[bytes]):  # type: ignore[no-untyped-def]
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


def test_a_report_saved_before_the_correction_is_never_overwritten(
    tmp_path, monkeypatch
):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    settled = _published(run)
    newer = (run / "report.json").read_bytes() + b"\n"
    (run / "report.json").write_bytes(newer)  # another writer, just before
    written: list[bytes] = []
    real_save = receipt_record.save_report_bytes
    monkeypatch.setattr(
        receipt_record,
        "save_report_bytes",
        lambda run_dir, path, payload: (
            written.append(payload),
            real_save(run_dir, path, payload),
        ),
    )
    monkeypatch.setattr(
        _receipt_run_dir,
        "save_report_bytes",
        lambda run_dir, path, payload: (
            written.append(payload),
            real_save(run_dir, path, payload),
        ),
    )
    failed = RunReport.model_validate({**REPORT, "execution_outcome": "FAILED"})
    bound: list[bytes] = []
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        _correcting(run, bound)(
            original_report_sha256=settled,
            corrected_report_json=failed.report_bytes(),
        )
    assert refused.value.code == "settlement_mismatch"
    assert written == [] and bound == []  # not a byte of the correction
    assert (run / "report.json").read_bytes() == newer  # left intact
    assert _barrier(run)["report_sha256"] == settled  # the barrier kept


def test_the_correction_checks_writes_and_rebinds_in_one_hold(tmp_path, monkeypatch):
    run = _plain_run(tmp_path)
    settled = _published(run)
    corrected = _report("failed-correction")
    holds: list[int] = []
    real_check = receipt_record._check_settlement

    def check(pinned: Path, *args: Any) -> None:
        holds.append(len(receipt_record._held()))
        real_check(pinned, *args)

    monkeypatch.setattr(_receipt_settlement, "_check_settlement", check)
    digest = receipt_record.correct_resumed_report(
        run, attempt="a1", original_sha256=settled, corrected=corrected
    )
    assert digest == _tag(corrected)
    assert len(holds) == 2 and all(holds)  # before and after, both held
    assert (run / "report.json").read_bytes() == corrected
    assert _barrier(run)["report_sha256"] == digest


# 4-6. P1/P2: a Cloud backup is never repaired through another name, and
# one kept must still be there when report.json is replaced.


def _attach_run(tmp_path: Path) -> tuple[Path, bytes]:
    run = tmp_path / "run"
    run.mkdir()
    raw = json.dumps({"run_id": "r", "execution_outcome": "VERIFIED"}).encode()
    (run / "report.json").write_bytes(raw)
    return run, raw


@_POSIX
def test_a_hard_linked_empty_backup_refuses_untouched(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")
    other = tmp_path / "someone-elses.json"
    os.link(backup, other)  # st_nlink == 2
    mode = os.stat(other).st_mode & 0o777
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert other.read_bytes() == b"" and os.stat(other).st_mode & 0o777 == mode
    assert (run / "report.json").read_bytes() == raw


@_POSIX
def test_a_mode_000_backup_a_privileged_process_opens_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")
    os.chmod(backup, 0)
    real_open = private_file.open_binary

    def as_root(path, flags, mode=None, *, dir_fd=None):  # type: ignore[no-untyped-def]
        # Root opens a mode-000 file: simulated by opening it readable, then
        # putting its mode back, so fstat sees 000 on an open descriptor.
        if not os.fsdecode(path).endswith(backup.name):
            return real_open(path, flags, mode, dir_fd=dir_fd)
        target = backup
        os.chmod(target, 0o600)
        try:
            return real_open(path, flags, mode, dir_fd=dir_fd)
        finally:
            os.chmod(target, 0)

    monkeypatch.setattr(private_file, "open_binary", as_root)
    try:
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
        assert refused.value.code == "backup_unreadable"
        assert os.stat(backup).st_mode & 0o777 == 0  # never fchmod-ed
    finally:
        os.chmod(backup, 0o600)
    assert backup.read_bytes() == b""
    assert (run / "report.json").read_bytes() == raw


@_POSIX
@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_a_non_regular_backup_refuses_and_a_restore_is_kept(
    tmp_path, monkeypatch, kind
):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    if kind == "symlink":
        backup.symlink_to(tmp_path / "missing.json")
    elif kind == "fifo":
        os.mkfifo(backup)
    else:
        backup.mkdir()
    complete = b'{"run_id": "a complete backup restored"}\n'
    real_open = cloud_seal._open_backup

    def open_then_restored(path: Path):  # type: ignore[no-untyped-def]
        try:
            return real_open(path)
        finally:
            if backup.is_dir() and not backup.is_symlink():
                backup.rmdir()
            else:
                backup.unlink()
            backup.write_bytes(complete)  # restored right after the look

    monkeypatch.setattr(cloud_seal, "_open_backup", open_then_restored)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert backup.read_bytes() == complete  # never clobbered
    assert (run / "report.json").read_bytes() == raw


@_POSIX
@pytest.mark.parametrize("how", ["deleted", "replaced"])
def test_an_equal_backup_gone_after_the_read_refuses(tmp_path, monkeypatch, how):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)  # an earlier attach's backup: the same bytes
    real_open = cloud_seal._open_backup

    def open_then_gone(path: Path):  # type: ignore[no-untyped-def]
        opened = real_open(path)
        backup.unlink()
        if how == "replaced":
            backup.write_bytes(raw)  # the same bytes, another file
        return opened

    monkeypatch.setattr(cloud_seal, "_open_backup", open_then_gone)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert (run / "report.json").read_bytes() == raw  # never replaced


def test_an_equal_backup_still_there_attaches(tmp_path):
    run, raw = _attach_run(tmp_path)
    (run / "report.pre-seal.json").write_bytes(raw)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"
    assert (run / "report.pre-seal.json").read_bytes() == raw


class _FakeHandle:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.closed = False

    def Close(self) -> None:  # noqa: N802 - pywin32's name
        self.closed = True

    def Detach(self) -> int:  # noqa: N802 - pywin32's name
        return self.fd


def _fake_win32(
    monkeypatch: pytest.MonkeyPatch,
    *,
    attributes: int = 0,
    links: int = 1,
    error: Any = None,
    fd: int = -1,
) -> dict[str, Any]:
    """pywin32 and msvcrt stand-ins recording every CreateFile call."""
    seen: dict[str, Any] = {"calls": [], "handles": []}

    class PyWinError(Exception):
        def __init__(self, winerror: int) -> None:
            super().__init__(winerror)
            self.winerror = winerror

    def create(path, access, share, attrs, disposition, flags, template):  # type: ignore[no-untyped-def]
        seen["calls"].append(
            {"path": path, "access": access, "share": share, "flags": flags}
        )
        if error is not None:
            raise PyWinError(error)
        handle = _FakeHandle(fd)
        seen["handles"].append(handle)
        return handle

    win32con = types.SimpleNamespace(
        GENERIC_READ=0x80000000,
        GENERIC_WRITE=0x40000000,
        FILE_SHARE_READ=1,
        FILE_SHARE_WRITE=2,
        FILE_SHARE_DELETE=4,
        OPEN_EXISTING=3,
        FILE_ATTRIBUTE_NORMAL=0x80,
    )
    win32file = types.SimpleNamespace(
        CreateFile=create,
        GetFileInformationByHandle=lambda _h: (attributes, 0, 0, 0, 0, 0, 0, links),
        FILE_FLAG_OPEN_REPARSE_POINT=0x200000,
        FILE_FLAG_BACKUP_SEMANTICS=0x2000000,
    )
    msvcrt = types.SimpleNamespace(open_osfhandle=lambda raw, _flags: raw)
    for name, module in (
        ("win32con", win32con),
        ("win32file", win32file),
        ("msvcrt", msvcrt),
        ("pywintypes", types.SimpleNamespace(error=PyWinError)),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return seen


@pytest.mark.parametrize(
    "attributes,links", [(0x400, 1), (0, 2)], ids=["reparse_point", "two_links"]
)
def test_a_windows_backup_through_a_link_refuses(
    tmp_path, monkeypatch, attributes, links
):
    seen = _fake_win32(monkeypatch, attributes=attributes, links=links, fd=99)
    with pytest.raises(private_file.PrivateFileError):
        private_file.open_existing_windows(str(tmp_path / "b.json"), write=True)
    assert seen["handles"][0].closed  # nothing read or written through it
    assert seen["calls"][0]["flags"] & 0x200000  # never through a reparse point


def test_a_windows_backup_with_a_shared_acl_refuses(tmp_path, monkeypatch):
    target = tmp_path / "b.json"
    target.write_bytes(b"")
    fd = os.open(target, os.O_RDWR)
    _fake_win32(monkeypatch, fd=fd)
    checked: list[int] = []

    def shared(descriptor: int, path: str) -> None:
        checked.append(descriptor)
        raise private_file.PrivateFileError(13, f"{path}: its DACL is not owner-only")

    monkeypatch.setattr(private_file, "_require_owner_only", shared)
    with pytest.raises(private_file.PrivateFileError):
        private_file.open_existing_windows(str(target), write=True)
    assert checked == [fd]
    with pytest.raises(OSError):
        os.fstat(fd)  # closed before a byte was written


def test_a_windows_backup_refusal_maps_to_backup_unreadable(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")

    def refused(path: str, *, write: bool, **_kw: Any) -> int:
        raise private_file.PrivateFileError(13, f"{path}: its DACL is not owner-only")

    with receipt_record.receipt_lock(run):
        monkeypatch.setattr(private_file, "_windows", lambda: True)
        monkeypatch.setattr(private_file, "open_existing_windows", refused)
        with pytest.raises(cloud_seal.CloudSealError) as outcome:
            cloud_seal._open_backup(backup)
    assert outcome.value.code == "backup_unreadable"
    assert backup.read_bytes() == b""


# 7. P2: without a handle the plaintext lock file is made only in the run
# classified; on Windows the run is pinned against renames.


@_POSIX
def test_an_unpinned_lock_never_lands_in_a_swapped_sealed_bundle(
    tmp_path, encrypted, monkeypatch
):
    @contextlib.contextmanager
    def no_handle(_run: Path, *_late):  # type: ignore[no-untyped-def]
        yield None  # the Windows branch: no dir_fd

    run = _plain_run(tmp_path)
    source = _encrypted_run(tmp_path, "sealed-source")
    moved = tmp_path / "run-moved"
    original = receipt_record._take_receipt_lock

    def swap_then_take(path: Path, sealed: bool, *rest):  # type: ignore[no-untyped-def]
        os.rename(run, moved)
        os.rename(source, run)  # a sealed bundle at the run's name
        return original(path, sealed, *rest)

    monkeypatch.setattr(_receipt_run_dir, "_pin_directory", no_handle)
    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", swap_then_take)
    before = sorted(os.listdir(source))
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run):
            pass
    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", original)
    assert refused.value.code == "run_replaced"
    assert sorted(os.listdir(run)) == before
    assert receipt_record.LOCK_FILE not in os.listdir(run)
    sealed_set.open_set(run).verify_all()


def test_windows_pins_the_run_without_delete_sharing(tmp_path, monkeypatch):
    seen = _fake_win32(monkeypatch, fd=7)
    with private_file.pin_windows_directory(tmp_path):
        call = seen["calls"][0]
        assert not seen["handles"][0].closed  # held for the whole context
    assert seen["handles"][0].closed
    assert call["share"] == 1 | 2  # read and write, never delete
    assert call["flags"] & 0x2000000 and call["flags"] & 0x200000


def test_windows_refuses_a_run_that_cannot_be_pinned(tmp_path, monkeypatch):
    _fake_win32(monkeypatch, attributes=0x400)
    with pytest.raises(private_file.PrivateFileError):
        with private_file.pin_windows_directory(tmp_path):
            pass
    _fake_win32(monkeypatch, error=32)  # in use: no pin, no unpinned lock
    with pytest.raises(private_file.PrivateFileError):
        with private_file.pin_windows_directory(tmp_path):
            pass
    _fake_win32(monkeypatch, error=2)  # not there yet: nothing held
    with private_file.pin_windows_directory(tmp_path / "missing"):
        pass


def test_windows_checks_refuse_without_pywin32(tmp_path, monkeypatch):
    for name in ("pywintypes", "win32con", "win32file"):
        monkeypatch.setitem(sys.modules, name, None)  # import fails
    with pytest.raises(private_file.PrivateFileError):
        with private_file.pin_windows_directory(tmp_path):
            pass
    with pytest.raises(private_file.PrivateFileError):
        private_file.open_existing_windows(str(tmp_path / "b.json"), write=True)


def test_the_windows_lock_holds_the_pin_and_gives_no_dir_fd(tmp_path, monkeypatch):
    pinned: list[Path] = []

    @contextlib.contextmanager
    def pin(path: Path):  # type: ignore[no-untyped-def]
        pinned.append(path)
        yield

    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(private_file, "pin_windows_directory", pin)
    with receipt_record._pin_directory(tmp_path) as handle:
        assert handle is None
    assert pinned == [tmp_path]


# 8. P2: reentry never gives a path that now names another directory.


@_POSIX
def test_reentry_by_a_moved_name_refuses_a_replaced_saved_path(tmp_path):
    run = _plain_run(tmp_path)
    moved = tmp_path / "moved"
    entered: list[Path] = []
    with receipt_record.receipt_lock(run) as held:
        os.rename(run, moved)
        run.mkdir()  # another directory at the saved name
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            with receipt_record.receipt_lock(moved) as inner:
                entered.append(inner)
        assert refused.value.code == "run_replaced"
        assert held == Path(os.path.realpath(run))
        run.rmdir()
        os.rename(moved, run)  # put back, so the hold releases cleanly
    assert entered == []


@_POSIX
def test_reentry_without_a_handle_by_a_moved_name_refuses(tmp_path, monkeypatch):
    @contextlib.contextmanager
    def no_handle(_run: Path, *_late):  # type: ignore[no-untyped-def]
        yield None

    monkeypatch.setattr(_receipt_run_dir, "_pin_directory", no_handle)
    run = _plain_run(tmp_path)
    with receipt_record.receipt_lock(run):
        os.rename(run, tmp_path / "moved")
        shutil.copytree(tmp_path / "moved", run)
        with pytest.raises(receipt_record.ReceiptRecordError, match="run_replaced"):
            with receipt_record.receipt_lock(tmp_path / "moved"):
                pass
        shutil.rmtree(run)
        os.rename(tmp_path / "moved", run)  # put back for a clean release


# 9. P2: a restored Seal anchor without its Seal blocks a fresh Seal.


@_POSIX
@pytest.mark.parametrize("replace_unanchored", [False, True])
def test_a_restored_anchor_without_its_seal_refuses_a_fresh_seal(
    tmp_path, home, replace_unanchored
):
    from openadapt_flow import seal_anchor
    from openadapt_flow.offline_seal import signer_for

    from .test_seal_anchor import FakeRekor

    rekor = FakeRekor()
    run = _plain_run(tmp_path)
    signer = signer_for(home)
    offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    seal_anchor.anchor_seal(
        run / "seal.json", signer, log_keys=[rekor.log], submit=rekor.submit, env={}
    )
    assert (run / "seal.anchor.json").exists()
    os.unlink(run / "seal.json")  # restored: report.json and the anchor only
    with pytest.raises(offline_seal.LocalSealError) as refused:
        offline_seal.seal_run(
            run,
            home=home,
            signer=signer,
            enqueue=False,
            authorization=("sha256:" + "cd" * 32, "item-9"),
            replace_unanchored=replace_unanchored,
        )
    assert refused.value.code == "already_anchored"
    assert not (run / "seal.json").exists()


def test_an_anchored_seal_retry_still_returns_it(tmp_path, home):
    from openadapt_flow import seal_anchor
    from openadapt_flow.offline_seal import signer_for

    from .test_seal_anchor import FakeRekor

    rekor = FakeRekor()
    run = _plain_run(tmp_path)
    signer = signer_for(home)
    first = offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    seal_anchor.anchor_seal(
        run / "seal.json", signer, log_keys=[rekor.log], submit=rekor.submit, env={}
    )
    again = offline_seal.seal_run(run, home=home, signer=signer, enqueue=False)
    assert again == first


# 10. P2: a FIFO Seal anchor fails CLI and ordinary verification at once.


def _sealed_run(tmp_path: Path, home: Path) -> tuple[Path, list[Any]]:
    from openadapt_types.seal import parse_key_registry

    from openadapt_flow.offline_seal import public_key_entry

    run = _plain_run(tmp_path)
    offline_seal.seal_run(run, home=home, enqueue=False)
    registry = parse_key_registry([public_key_entry(home)])
    assert offline_seal.verify_run(run, registry).ok
    return run, registry


@_POSIX
def test_cli_verify_with_a_fifo_anchor_returns_at_once(tmp_path, home, capsys):
    from openadapt_flow import cli_local_seal
    from openadapt_flow.offline_seal import public_key_entry

    run, _registry = _sealed_run(tmp_path, home)
    keys = tmp_path / "site-keys.json"
    keys.write_text(json.dumps({"keys": [public_key_entry(home)]}))
    os.mkfifo(run / "seal.anchor.json")
    parser = argparse.ArgumentParser()
    cli_local_seal.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(
        ["local-seal", "--home", str(home), "verify", str(run), "--keys", str(keys)]
        + ["--require-anchor"]
    )
    outcome = _in_thread(lambda: args.func(args), run / "seal.anchor.json")
    assert outcome and outcome[0] not in (0, None)  # refused, never blocked
    assert not isinstance(outcome[0], BaseException) or isinstance(
        outcome[0], SystemExit
    )


@_POSIX
def test_verify_run_with_a_fifo_anchor_fails_at_once(tmp_path, home):
    run, registry = _sealed_run(tmp_path, home)
    os.mkfifo(run / "seal.anchor.json")
    outcome = _in_thread(
        lambda: offline_seal.verify_run(run, registry), run / "seal.anchor.json"
    )
    assert outcome and outcome[0].ok is False
    assert outcome[0].reason == "anchor_malformed"


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_verify_run_with_a_non_regular_anchor_fails(tmp_path, home, kind):
    run, registry = _sealed_run(tmp_path, home)
    anchor = run / "seal.anchor.json"
    if kind == "symlink":
        target = tmp_path / "anchor-elsewhere.json"
        target.write_text("{}")
        anchor.symlink_to(target)
    else:
        anchor.mkdir()
    assert offline_seal.verify_run(run, registry).ok is False


def test_verify_run_without_an_anchor_is_unchanged(tmp_path, home):
    run, registry = _sealed_run(tmp_path, home)
    assert offline_seal.verify_run(run, registry).ok
