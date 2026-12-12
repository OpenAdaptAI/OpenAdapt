"""Codex R67: an encrypted attach replaces only the report it read; a header
replaced for a commit is kept on disk until the commit is whole, so a crash
or a failed restore never leaves a bundle unreadable or its refused bytes
published; a report rewritten in place after the swap survives its
rollback; a pinned resume recovers only through its pinned directory; an
active writer undoes a write its lock refused on the way out; the report's
identity comes from the descriptor that read it; and a Windows backup is
opened sharing delete while its own staging link is removed."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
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
from .test_execute_key_role_r63 import _RESTORED, _bundle  # noqa: E402
from .test_execute_key_role_r65 import (  # noqa: E402
    _PAYLOAD,
    _cut_first_backup,
    _once,
    _refused,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FAILED = json.dumps({"run_id": "r", "execution_outcome": "FAILED"}).encode()


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _header_spares(root: Path) -> list[str]:
    return [n for n in os.listdir(root) if n.startswith(f".{sealed_set.HEADER}.")]


# 1. P1: an encrypted attach never overwrites a report saved after it read.


def test_an_encrypted_attach_never_overwrites_a_newer_report(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    real = cloud_seal._keep_once

    def keep_once(*args: Any, **kwargs: Any) -> Any:
        kept = real(*args, **kwargs)
        # The backup kept; a newer FAILED report is committed meanwhile.
        sealed_set.write_bytes(run / "report.json", _FAILED)
        return kept

    monkeypatch.setattr(cloud_seal, "_keep_once", keep_once)
    result = _attach(run)
    assert result == cloud_seal.AttachResult(False, "report_replaced", "e1")
    assert sealed_set.read_bytes(run / "report.json") == _FAILED


def test_an_encrypted_attach_with_no_race_still_attaches(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    report = json.loads(sealed_set.read_bytes(run / "report.json"))
    assert report["cloud_execution_id"] == "e1"


# 2. P1: the prior header stays on disk until the commit is whole.


_CUT_AFTER_HEADER = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import receipt_record, sealed_set

    run, outside = Path(sys.argv[1]), Path(sys.argv[2])
    real = os.replace

    def replace(src, dst, *a, **k):
        if dst == sealed_set.HEADER and k.get("dst_dir_fd") is not None:
            run.rename(outside)  # the run moved aside, an empty one there
            run.mkdir()
            real(src, dst, *a, **k)
            os._exit(67)  # cut off right after the header's rename
        return real(src, dst, *a, **k)

    os.replace = replace
    receipt_record.save_report_bytes(run, run / "report.json", b'{"q": 1}')
    sys.exit(4)
    """
)


@_POSIX
def test_a_crash_right_after_the_header_rename_recovers_on_reopen(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    run.mkdir(parents=True)
    outside = tmp_path / "outside"
    done = subprocess.run(
        [sys.executable, "-c", _CUT_AFTER_HEADER, str(run), str(outside)],
        env=dict(os.environ),
    )
    assert done.returncode == 67
    assert len(_header_spares(bundle)) == 1  # the prior header, on disk
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert "qualification/test/report.json" not in opened.files()
    assert opened.read_bytes("workflow.json") == b"{}"
    assert _header_spares(bundle) == []


@_POSIX
def test_a_failed_header_restore_never_exposes_the_refused_bytes(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    receipt_record.save_report_bytes(run, run / "report.json", b'{"first": 1}')
    outside = tmp_path / "outside"
    before = (run / "report.json.enc").read_bytes()
    real = os.replace
    replaced: list[str] = []

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if dst == sealed_set.HEADER and kwargs.get("dst_dir_fd") is not None:
            replaced.append(os.fspath(src))
            if len(replaced) == 1:
                run.rename(outside)  # the run moved right before the rename
                run.mkdir()
            else:  # the prior header's restore runs out of space
                raise OSError(errno.ENOSPC, "no space left", dst)
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises((receipt_record.ReceiptRecordError, OSError)):
        receipt_record.save_report_bytes(run, run / "report.json", _PAYLOAD)
    monkeypatch.undo()
    assert len(replaced) == 2
    # The old payload is back at its name or kept under its spare name.
    assert before in [(outside / n).read_bytes() for n in os.listdir(outside)]
    os.rmdir(run)
    outside.rename(run)  # the run back at its name
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert opened.read_bytes("qualification/test/report.json") == b'{"first": 1}'
    assert _header_spares(bundle) == []


@_POSIX
def test_a_header_restored_from_its_spare_needs_no_space(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    receipt_record.save_report_bytes(run, run / "report.json", b'{"first": 1}')
    outside = tmp_path / "outside"
    real_replace, real_write = os.replace, sealed_set._atomic_write
    moved: list[bool] = []

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if dst == sealed_set.HEADER and kwargs.get("dst_dir_fd") is not None:
            if not moved and not os.fspath(src).endswith(".rollback"):
                moved.append(True)
                run.rename(outside)
                run.mkdir()
        return real_replace(src, dst, *args, **kwargs)

    def atomic_write(path: Path, data: bytes, **kwargs: Any) -> None:
        if moved:  # the disk is full once the new header is in place
            raise OSError(errno.ENOSPC, "no space left", os.fspath(path))
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(sealed_set, "_atomic_write", atomic_write)
    assert _refused(run, run / "report.json") == "run_replaced"
    monkeypatch.undo()
    assert _header_spares(bundle) == []  # restored by a rename
    os.rmdir(run)
    outside.rename(run)
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert opened.read_bytes("qualification/test/report.json") == b'{"first": 1}'


def test_a_whole_commit_leaves_no_header_spare(tmp_path, encrypted, monkeypatch):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    receipt_record.save_report_bytes(run, run / "report.json", _PAYLOAD)
    assert _header_spares(bundle) == []
    opened = sealed_set.SealedSet.open(bundle, key)
    assert opened.read_bytes("qualification/test/report.json") == _PAYLOAD


# 3. P1: a report rewritten in place after the swap survives its rollback.


@_POSIX
def test_a_report_rewritten_in_place_after_the_swap_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    real = private_file.rename_exchange

    def race() -> None:
        (run / "report.json").write_bytes(_RESTORED)  # in place, same inode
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


# 4. P2: a pinned resume recovers only through its pinned directory.


@_POSIX
def test_a_pinned_resume_never_cleans_another_writers_live_spare(
    tmp_path, encrypted, monkeypatch
):
    first = _encrypted_run(tmp_path, "run")
    second = _encrypted_run(tmp_path, "second")
    untouched = (first / "report.json.enc").read_bytes()
    saved = (second / "report.json.enc").read_bytes()
    aside = tmp_path / "aside"
    real_header, real_write = sealed_set._require_header, sealed_set._atomic_write
    seen: list[list[str]] = []

    def require_header(root: Path, identity: Any) -> None:
        real_header(root, identity)
        if root == first and not aside.exists():
            first.rename(aside)  # the second writer's run at the first's name
            second.rename(first)

    def interleave() -> None:
        live = _spares(second)
        assert live  # the second writer's spare, live under its lock
        monkeypatch.setattr(sealed_set, "_require_header", require_header)
        try:
            assert _refused(first, first / "report.json") == "run_replaced"
        finally:
            monkeypatch.setattr(sealed_set, "_require_header", real_header)
            if aside.exists():
                first.rename(second)
                aside.rename(first)
        seen.append(_spares(second))
        assert _spares(second) == live  # untouched

    fire = _once(interleave)

    def atomic_write(path: Path, data: bytes, **kwargs: Any) -> None:
        if path.name == "report.json.enc" and kwargs.get("dir_fd") is not None:
            fire()  # the second writer paused before its payload's rename
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(sealed_set, "_atomic_write", atomic_write)
    receipt_record.save_report_bytes(second, second / "report.json", _PAYLOAD)
    monkeypatch.undo()
    assert seen  # the race ran
    # The second writer finished its save; the first run is as it was.
    assert (second / "report.json.enc").read_bytes() != saved
    assert (first / "report.json.enc").read_bytes() == untouched
    assert _spares(first) == [] and _spares(second) == []


# 5. P2: an active writer undoes a write its lock refused on the way out.


@_POSIX
@pytest.mark.parametrize("existing", [False, True])
def test_an_active_writer_undoes_a_write_refused_as_its_lock_exits(
    tmp_path, encrypted, monkeypatch, existing
):
    bundle, run, key = _bundle(tmp_path)
    moved = tmp_path / "moved-bundle"
    rel = "qualification/test/report.json"
    real = sealed_set.SealedSetWriter._write_pinned
    fire = _once(lambda: bundle.rename(moved))

    def write_pinned(self, rel, *args, **kwargs):  # type: ignore[no-untyped-def]
        done = real(self, rel, *args, **kwargs)
        if rel.endswith("report.json"):
            fire()  # written and checked; the bundle moves before the lock exits
        return done

    with sealed_set.writing(bundle, "bundle", key, resume=True) as writer:
        run.mkdir(parents=True)
        if existing:
            receipt_record.save_report_bytes(run, run / "report.json", b'{"a": 1}')
        hashes = dict(writer._hashes)
        monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_pinned", write_pinned)
        assert _refused(run, run / "report.json") == "run_replaced"
        monkeypatch.undo()
        assert writer._hashes == hashes
        moved.rename(bundle)  # moved back before the writer finalizes
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    if existing:
        assert opened.read_bytes(rel) == b'{"a": 1}'
    else:
        assert rel not in opened.files()
    assert _PAYLOAD not in [opened.read_bytes(r) for r in opened.files()]


# 6. P2: the report's identity comes from the descriptor that read it.


@_POSIX
def test_a_byte_identical_report_renamed_in_after_the_read_survives(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    name = (
        "read_in_run_with_stat"
        if hasattr(receipt_record, "read_in_run_with_stat")
        else "read_in_run"
    )
    real = getattr(receipt_record, name)
    copy = tmp_path / "copy.json"
    copy.write_bytes(raw)
    restored = os.stat(copy).st_ino

    def rename_in() -> None:
        os.replace(copy, run / "report.json")  # same bytes, another inode

    fire = _once(rename_in)

    def read(path: Path) -> Any:
        found = real(path)
        if sys._getframe(1).f_code.co_name == "_attach_receipt_locked":
            fire()  # the attach read report.json; a copy is renamed over it
        return found

    monkeypatch.setattr(receipt_record, name, read)
    result = _attach(run)
    assert result == cloud_seal.AttachResult(False, "report_replaced", "e1")
    assert os.stat(run / "report.json").st_ino == restored
    assert (run / "report.json").read_bytes() == raw


# 7. P2: a Windows backup is opened sharing delete while its link is removed.

#: FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE.
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 1, 2, 4


def _sharing_win32(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[Any]:
    """A pywin32 double opening ``target`` (a real descriptor) that keeps
    Windows' sharing rules: an open needs every open handle to share its
    access, and a rename or delete of any name of a file needs every open
    handle on it to share delete (``PermissionError`` otherwise)."""

    class PyWinError(Exception):
        def __init__(self, winerror: int) -> None:
            super().__init__(winerror)
            self.winerror = winerror

    opened: list[tuple[int, int, int]] = []  # (fd, share, inode)

    class Handle(_FakeHandle):
        """Its descriptor closed by ``Close`` unless detached."""

        detached = False

        def Close(self) -> None:  # noqa: N802 - pywin32's name
            super().Close()
            if not self.detached:
                os.close(self.fd)

        def Detach(self) -> int:  # noqa: N802 - pywin32's name
            self.detached = True
            return super().Detach()

    def live(inode: int) -> list[int]:
        shares = []
        for fd, share, ino in opened:
            try:
                if os.fstat(fd).st_ino == ino == inode:
                    shares.append(share)
            except OSError:
                continue
        return shares

    def create(path, access, share, attrs, disposition, flags, template):  # type: ignore[no-untyped-def]
        if access & 0x40000000:
            raise PyWinError(5)  # read-write denied: read-only next
        inode = os.stat(target).st_ino
        if any(not s & _SHARE_READ for s in live(inode)) or not share & _SHARE_READ:
            raise PyWinError(32)  # ERROR_SHARING_VIOLATION
        fd = os.open(target, os.O_RDONLY)
        opened.append((fd, share, inode))
        return Handle(fd)

    def information(handle: Any) -> tuple[int, ...]:
        fd = handle.fd if isinstance(handle, _FakeHandle) else handle
        found = os.fstat(fd)
        return (0, 0, 0, 0, found.st_dev, 0, 0, found.st_nlink, 0, found.st_ino)

    def guarded(name: str, dir_fd: Any = None) -> None:
        try:
            inode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino
        except OSError:
            return
        if any(not s & _SHARE_DELETE for s in live(inode)):
            raise PermissionError(errno.EACCES, "open without FILE_SHARE_DELETE", name)

    real_rename, real_unlink = private_file.rename_no_replace, os.unlink

    def rename_no_replace(source: str, dest: str, *, dir_fd: Any = None) -> None:
        guarded(source, dir_fd)
        real_rename(source, dest, dir_fd=dir_fd)

    def unlink(name: Any, *, dir_fd: Any = None) -> None:
        guarded(name, dir_fd)
        real_unlink(name, dir_fd=dir_fd)

    modules = {
        "win32con": types.SimpleNamespace(
            GENERIC_READ=0x80000000,
            GENERIC_WRITE=0x40000000,
            FILE_SHARE_READ=_SHARE_READ,
            FILE_SHARE_WRITE=_SHARE_WRITE,
            FILE_SHARE_DELETE=_SHARE_DELETE,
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
    monkeypatch.setattr(private_file, "rename_no_replace", rename_no_replace)
    monkeypatch.setattr(os, "unlink", unlink)
    real = private_file._windows

    def windows() -> bool:
        here = sys._getframe(1).f_code.co_name in ("opened", "_open_backup")
        return here or real()

    monkeypatch.setattr(private_file, "_windows", windows)
    return opened


@_POSIX
def test_a_windows_backup_drops_its_staging_link_sharing_delete(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    with receipt_record.receipt_lock(run):
        opened = _sharing_win32(monkeypatch, backup)
        descriptor, existing, found = cloud_seal._open_backup(backup)
        try:
            # The handle held shares read alone, the one that removed the
            # staging link shared delete.
            assert opened[0][1] == _SHARE_READ | _SHARE_DELETE
            assert opened[-1][:2] == (descriptor, _SHARE_READ)
        finally:
            os.close(descriptor)
    assert existing == raw and found.st_nlink == 1
    assert os.stat(backup).st_nlink == 1
    assert [n for n in os.listdir(run) if n.endswith(".tmp")] == []


@_POSIX
def test_a_windows_backup_with_a_foreign_link_still_refuses_sharing(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    other = tmp_path / "someone-elses.json"
    os.link(backup, other)
    with receipt_record.receipt_lock(run):
        _sharing_win32(monkeypatch, backup)
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal._open_backup(backup)
    assert refused.value.code == "backup_unreadable"
    assert other.read_bytes() == raw and os.stat(other).st_nlink == 2
