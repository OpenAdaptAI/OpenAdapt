"""Codex R66: a pinned resume never gives a directory put at its name a
header, whenever it is put there; a commit checks its run of a bundle again
once its index is on disk, putting the prior header back when the run moved;
a report restored right before or right after report.json's swap survives
the attach; an active writer rolls back a refused write, so finalizing it
never publishes the bytes refused; a staging link is removed only by a name
proven to be the backup's; a Windows backup's own staging link is removed
before its links are counted; and a fork while a lock descriptor is being
opened never leaves the child an untracked copy of it."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    cloud_seal,
    private_file,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r58 import _attach_run, _FakeHandle  # noqa: E402
from .test_execute_key_role_r60 import _attach, _spares  # noqa: E402
from .test_execute_key_role_r63 import _RESTORED, _bundle, _raced  # noqa: E402
from .test_execute_key_role_r65 import (  # noqa: E402
    _PAYLOAD,
    _cut_first_backup,
    _once,
    _refused,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FORK = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


# 1. P1: a pinned resume never gives a run put at its name a header.


@_POSIX
def test_a_run_replaced_as_the_resume_initializes_gets_no_header(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    moved = tmp_path / "moved"
    real = sealed_set.SealedSetWriter._initialize

    def replace_run() -> None:
        run.rename(moved)
        run.mkdir()  # empty, at the run's name

    fire = _once(replace_run)

    def initialize(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        fire()  # the constructor checked the pin; the writer now opens
        return real(self, *args, **kwargs)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "_initialize", initialize)
    assert _refused(run, run / "report.json") == "run_replaced"
    assert os.listdir(run) == []  # no .openadapt-sealed.json
    opened = sealed_set.open_set(moved)
    opened.verify_all()
    assert opened.read_bytes("report.json") == original


@_POSIX
def test_a_pinned_resume_of_an_empty_directory_refuses(tmp_path, encrypted):
    empty = tmp_path / "empty"
    empty.mkdir()
    found = os.stat(empty)
    with pytest.raises(sealed_set.SealedSetReplaced):
        sealed_set.SealedSetWriter(
            empty, "run", None, resume=True, root_identity=(found.st_dev, found.st_ino)
        )
    assert os.listdir(empty) == []


# 2. P1: a run of a bundle moved right before the header's rename.


def _on_header_replace(monkeypatch: pytest.MonkeyPatch, race: Any) -> None:
    """Run ``race`` once, right before a pinned header's staged rename."""
    real = os.replace
    fire = _once(race)

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if dst == sealed_set.HEADER and kwargs.get("dst_dir_fd") is not None:
            fire()
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)


@_POSIX
def test_a_bundle_run_moved_before_the_header_rename_refuses(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    run.mkdir(parents=True)
    outside = tmp_path / "outside"

    def move_out() -> None:
        run.rename(outside)
        run.mkdir()

    _on_header_replace(monkeypatch, move_out)
    assert _refused(run, run / "report.json") == "run_replaced"
    monkeypatch.undo()
    assert os.listdir(run) == []  # the replacement, never written into
    assert os.listdir(outside) == []  # the run pinned, rolled back
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()  # the prior index, whole: nothing missing
    assert "qualification/test/report.json" not in opened.files()
    assert opened.read_bytes("workflow.json") == b"{}"


@_POSIX
def test_a_bundle_report_saved_twice_survives_a_move_before_the_header(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    receipt_record.save_report_bytes(run, run / "report.json", b'{"first": 1}')
    outside = tmp_path / "outside"

    def move_out() -> None:
        run.rename(outside)
        run.mkdir()

    _on_header_replace(monkeypatch, move_out)
    assert _refused(run, run / "report.json") == "run_replaced"
    monkeypatch.undo()
    os.rmdir(run)
    outside.rename(run)  # the run back at its name
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert opened.read_bytes("qualification/test/report.json") == b'{"first": 1}'


# 3. P1: a report.json restored around the swap survives the attach.


def _restore_report(run: Path) -> Any:
    def restore() -> None:
        staged = run / "staged-report"
        staged.write_bytes(_RESTORED)
        os.replace(staged, run / "report.json")

    return restore


@_POSIX
def test_a_report_restored_before_the_swap_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    # Right after the last check before the swap, a restore is renamed in.
    _raced(monkeypatch, "report.json", _restore_report(run))
    result = _attach(run)
    assert result == cloud_seal.AttachResult(False, "report_replaced", "e1")
    assert (run / "report.json").read_bytes() == _RESTORED
    assert _spares(run) == []


@_POSIX
def test_a_report_restored_after_the_swap_survives_its_rollback(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    real = private_file.rename_exchange
    restore = _restore_report(run)

    def race() -> None:
        restore()  # a different report.json, renamed in after the swap
        os.rename(run / "report.pre-seal.json", run / "archived.pre-seal.json")

    fire = _once(race)

    def exchange(source: str, target: str, **kwargs: Any) -> None:
        real(source, target, **kwargs)
        if target.endswith("report.json"):
            fire()

    monkeypatch.setattr(private_file, "rename_exchange", exchange)
    result = _attach(run)
    assert result == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.json").read_bytes() == _RESTORED
    # The original report the swap displaced is kept, never removed.
    kept = [n for n in os.listdir(run) if (run / n).read_bytes() == raw]
    assert len(kept) == 2  # the archived backup and the displaced original


@_POSIX
def test_a_report_with_no_race_still_attaches(tmp_path):
    run, raw = _attach_run(tmp_path)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == raw
    assert _spares(run) == []


# 4. P2: an active writer rolls back a refused write.


@_POSIX
@pytest.mark.parametrize("existing", [False, True])
def test_an_active_writer_never_finalizes_a_refused_write(
    tmp_path, encrypted, monkeypatch, existing
):
    bundle, run, key = _bundle(tmp_path)
    outside = tmp_path / "outside"
    rel = "qualification/test/report.json"
    real = sealed_set._atomic_write

    def move_out() -> None:
        run.rename(outside)
        run.mkdir()

    fire = _once(move_out)

    def atomic_write(path: Path, data: bytes, **kwargs: Any) -> None:
        if path.name == "report.json.enc" and kwargs.get("dir_fd") is not None:
            fire()  # as the payload starts to be written
        return real(path, data, **kwargs)

    with sealed_set.writing(bundle, "bundle", key, resume=True) as writer:
        run.mkdir(parents=True)
        if existing:
            receipt_record.save_report_bytes(run, run / "report.json", b'{"a": 1}')
        hashes = dict(writer._hashes)
        monkeypatch.setattr(sealed_set, "_atomic_write", atomic_write)
        assert _refused(run, run / "report.json") == "run_replaced"
        monkeypatch.undo()
        assert writer._hashes == hashes
        assert [n for n in os.listdir(outside) if "rollback" in n] == []
        os.rmdir(run)
        outside.rename(run)  # moved back before the writer finalizes
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    if existing:
        assert opened.read_bytes(rel) == b'{"a": 1}'
    else:
        assert rel not in opened.files()
    assert _PAYLOAD not in [opened.read_bytes(r) for r in opened.files()]


# 5. P2: a file renamed onto a staging name is never removed.


@_POSIX
def test_a_file_renamed_onto_a_staging_name_survives_cleanup(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    staging = [n for n in os.listdir(run) if n.endswith(".tmp")]
    assert len(staging) == 1
    stranger = tmp_path / "stranger"
    stranger.write_bytes(b"someone else's file")
    real = os.path.samestat

    def rename_in() -> None:
        os.rename(stranger, run / staging[0])

    fire = _once(rename_in)

    def samestat(a: os.stat_result, b: os.stat_result) -> bool:
        same = real(a, b)
        if same and sys._getframe(1).f_code.co_name == "drop_staging_links":
            fire()  # the link is confirmed; then another file takes its name
        return same

    monkeypatch.setattr(os.path, "samestat", samestat)
    _attach(run)
    assert (run / staging[0]).read_bytes() == b"someone else's file"
    assert backup.read_bytes() == raw


@_POSIX
def test_a_proven_staging_link_is_still_removed(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    descriptor = os.open(backup, os.O_RDONLY)
    try:
        private_file.drop_staging_links(run, backup.name, descriptor)
    finally:
        os.close(descriptor)
    assert os.stat(backup).st_nlink == 1
    assert [n for n in os.listdir(run) if n.endswith(".tmp")] == []


# 6. P2: Windows removes a backup's own staging link before counting links.


def _linked_win32(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """A pywin32 double opening ``target`` (a real descriptor) whose
    ``GetFileInformationByHandle`` reports its real number of links."""

    class PyWinError(Exception):
        winerror = 5

    def create(path, access, share, attrs, disposition, flags, template):  # type: ignore[no-untyped-def]
        if access & 0x40000000:
            raise PyWinError()  # read-write denied: read-only next
        return _FakeHandle(os.open(target, os.O_RDONLY))

    def information(handle: Any) -> tuple[int, ...]:
        fd = handle.fd if isinstance(handle, _FakeHandle) else handle
        return (0, 0, 0, 0, 0, 0, 0, os.fstat(fd).st_nlink)

    modules = {
        "win32con": types.SimpleNamespace(
            GENERIC_READ=0x80000000,
            GENERIC_WRITE=0x40000000,
            FILE_SHARE_READ=1,
            OPEN_EXISTING=3,
            FILE_ATTRIBUTE_NORMAL=0x80,
        ),
        "win32file": types.SimpleNamespace(
            CreateFile=create,
            GetFileInformationByHandle=information,
            FILE_FLAG_OPEN_REPARSE_POINT=0x200000,
        ),
        "msvcrt": types.SimpleNamespace(
            open_osfhandle=lambda raw, _f: raw, get_osfhandle=lambda fd: fd
        ),
        "pywintypes": types.SimpleNamespace(error=PyWinError),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(private_file, "_require_owner_only", lambda *_a: None)
    real = private_file._windows

    def windows() -> bool:
        here = sys._getframe(1).f_code.co_name in ("opened", "_open_backup")
        return here or real()

    monkeypatch.setattr(private_file, "_windows", windows)


@_POSIX
def test_a_windows_backup_with_its_staging_link_is_opened(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    with receipt_record.receipt_lock(run):
        _linked_win32(monkeypatch, backup)
        descriptor, existing, found = cloud_seal._open_backup(backup)
        os.close(descriptor)
    assert existing == raw and found.st_nlink == 1
    assert os.stat(backup).st_nlink == 1
    assert [n for n in os.listdir(run) if n.endswith(".tmp")] == []


@_POSIX
def test_a_windows_backup_with_a_foreign_link_still_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    other = tmp_path / "someone-elses.json"
    os.link(backup, other)
    with receipt_record.receipt_lock(run):
        _linked_win32(monkeypatch, backup)
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal._open_backup(backup)
    assert refused.value.code == "backup_unreadable"
    assert other.read_bytes() == raw and os.stat(other).st_nlink == 2


def test_open_existing_windows_still_refuses_extra_links_by_default(
    tmp_path, monkeypatch
):
    target = tmp_path / "linked.json"
    target.write_bytes(b"{}")
    os.link(target, tmp_path / "second.json")
    _linked_win32(monkeypatch, target)
    with pytest.raises(private_file.PrivateFileError):
        private_file.open_existing_windows(os.fspath(target), write=False)
    descriptor = private_file.open_existing_windows(
        os.fspath(target), write=False, allow_extra_links=True
    )
    try:
        with pytest.raises(private_file.PrivateFileError):
            private_file.require_sole_name_windows(descriptor, os.fspath(target))
    finally:
        os.close(descriptor)


# 7. P2: a fork while a lock descriptor is opened leaves the child none.


_FORK_WHILE_OPENING = textwrap.dedent(
    """
    import os, sys, threading, time
    from pathlib import Path
    from openadapt_flow import sealed_maintenance
    from openadapt_flow.sealed_maintenance import MaintenanceError, mutation_lock

    target, result = Path(sys.argv[1]), Path(sys.argv[2])
    opened, go, held = threading.Event(), threading.Event(), threading.Event()
    real_open = sealed_maintenance.open_binary

    def open_binary(*args, **kwargs):
        descriptor = real_open(*args, **kwargs)
        if not opened.is_set():
            opened.set()  # opened, not yet tracked
            go.wait(10)
        return descriptor

    sealed_maintenance.open_binary = open_binary

    def worker():
        with mutation_lock(target, wait_s=5):
            held.set()
            time.sleep(60)

    threading.Thread(target=worker, daemon=True).start()
    opened.wait(10)
    threading.Timer(0.05, go.set).start()
    parent = os.getpid()
    pid = os.fork()
    if pid:
        held.wait(10)
        os._exit(0)  # dies holding the lock
    deadline = time.monotonic() + 20
    while os.getppid() == parent and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        with mutation_lock(target, wait_s=2):
            outcome = "entered"
    except MaintenanceError as exc:
        outcome = str(exc)
    result.write_text(outcome)
    os._exit(0)
    """
)


@_POSIX
@_FORK
def test_a_fork_while_a_lock_is_opened_leaves_the_child_no_copy(tmp_path):
    target = tmp_path / "set"
    target.mkdir()
    result = tmp_path / "result.txt"
    done = subprocess.run(
        [sys.executable, "-c", _FORK_WHILE_OPENING, str(target), str(result)],
        env=dict(os.environ),
        timeout=60,
    )
    assert done.returncode == 0
    deadline = time.monotonic() + 30
    while not result.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert result.read_text() == "entered"
