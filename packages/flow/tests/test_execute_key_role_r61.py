"""Codex R61: an encrypted commit cut off before or after its index is
written recovers on the next open or write (the file the index authenticates
is put back, a spare already superseded is removed, and neither a spare nor
a staging file is ever indexed); a set on a file system without hard links
keeps its spare as an owner-only copy; a plaintext backup repair refuses
once its name is another file, even one renamed in after the bytes were
read; a kept backup written in place, or made readable by others, after it
was read refuses before ``report.json`` is replaced; an encrypted backup a
restore made meanwhile is never overwritten (the existence check runs in
the writer's own mutation-lock hold); a late encrypted run is held through
its handle; and ``run_replaced`` is a failed ``AttachResult``."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    cloud_seal,
    crypto,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r58 import _attach_run  # noqa: E402
from .test_execute_key_role_r60 import (  # noqa: E402
    RECEIPT,
    _attach,
    _index_fails,
    _spares,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


_CRASH = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    root, when = Path(sys.argv[1]), sys.argv[2]
    real = sealed_set._atomic_write

    def write(path, data, **kw):
        if path.name == sealed_set.HEADER and when == "before":
            os._exit(61)
        real(path, data, **kw)
        if path.name == sealed_set.HEADER and when == "after":
            os._exit(61)

    sealed_set._atomic_write = write
    sealed_set.write_bytes(root / "report.json", b'{"uncommitted": true}')
    """
)


def _crash(run: Path, when: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", _CRASH, str(run), when], env=dict(os.environ)
    )
    assert done.returncode == 61


def _rollbacks(run: Path) -> list[str]:
    return [n for n in os.listdir(run) if n.endswith(".rollback")]


def _indexed_spares(run: Path) -> list[str]:
    opened = sealed_set.open_set(run)
    return [n for n in opened.indexed if n.endswith((".rollback", ".tmp"))]


# 1. P1: a commit cut off before or after its index recovers.


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_commit_cut_off_around_its_index_recovers(tmp_path, encrypted, when):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    _crash(run, when)
    assert len(_rollbacks(run)) == 1  # the spare the crash left
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert not any(n.endswith(".rollback") for n in reopened.indexed)
    expected = original if when == "before" else b'{"uncommitted": true}'
    assert reopened.read_bytes("report.json") == expected
    if when == "after":  # the uncommitted report is not VERIFIED: restore it
        sealed_set.write_bytes(run / "report.json", original)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert _rollbacks(run) == []
    assert _indexed_spares(run) == []
    sealed_set.open_set(run).verify_all()
    report = json.loads(sealed_set.read_bytes(run / "report.json"))
    assert report["execute_receipt"] == RECEIPT


def test_a_write_after_a_crash_before_the_index_restores_the_spare(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    original = (run / "report.json.enc").read_bytes()
    _crash(run, "before")
    assert (run / "report.json.enc").read_bytes() != original
    sealed_set.write_bytes(run / "report.pre-seal.json", b"{}")  # any write
    assert _rollbacks(run) == []
    assert (run / "report.json.enc").read_bytes() == original
    assert _indexed_spares(run) == []
    sealed_set.open_set(run).verify_all()


def test_a_spare_neither_version_matches_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    (run / ".report.json.enc.0123456789ab.rollback").write_bytes(
        crypto.encrypt_bytes(b"planted", "k", aad=b"x")
    )
    (run / "report.json.enc").write_bytes(crypto.encrypt_bytes(b"other", "k", aad=b"x"))
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.open_set(run).verify_all()


def test_a_staging_file_is_never_indexed(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    staged = run / ".report.json.enc.0123456789ab.tmp"
    staged.write_bytes((run / "report.json.enc").read_bytes())  # a cut-off write
    sealed_set.open_set(run).verify_all()
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert not staged.exists()
    assert _indexed_spares(run) == []


# 2. P1: a file system without hard links keeps a copied spare.


def test_a_set_without_hard_links_still_attaches(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    no_links = OSError(errno.EOPNOTSUPP, "no hard links")
    with patch.object(os, "link", side_effect=no_links):
        assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert _spares(run) == []
    sealed_set.open_set(run).verify_all()


def test_an_index_failure_without_hard_links_restores_the_old_file(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    original = (run / "report.json.enc").read_bytes()
    monkeypatch.setattr(
        os, "link", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "x"))
    )
    seen = _index_fails(monkeypatch, 2)
    assert _attach(run) == cloud_seal.AttachResult(False, "report_unreadable", "e1")
    assert seen == [2]  # the index failed after the copied spare was kept
    assert (run / "report.json.enc").read_bytes() == original
    assert _spares(run) == []
    sealed_set.open_set(run).verify_all()


@_POSIX
def test_a_copied_spare_is_owner_only(tmp_path, encrypted, monkeypatch):
    run = _encrypted_run(tmp_path, "run")
    target = run / "report.json.enc"
    modes: list[int] = []
    real_write = sealed_set.SealedSetWriter._write_locked

    def write(self, rel, data, entry, *args):  # type: ignore[no-untyped-def]
        modes.extend(os.stat(run / n).st_mode & 0o777 for n in _rollbacks(run))
        real_write(self, rel, data, entry, *args)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_locked", write)
    with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "x")):
        sealed_set.write_bytes(run / "report.json", b"{}")
    assert modes == [0o600]
    assert target.exists() and _rollbacks(run) == []


# 3. P1: a repair refuses a backup renamed in after its bytes were read.


@_POSIX
def test_a_backup_renamed_in_after_the_repair_read_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw[:7])
    os.chmod(backup, 0o600)
    inode = os.stat(backup).st_ino
    restored = json.dumps({"run_id": "restored", "execution_outcome": "X"}).encode()
    staged = run / "staged-restore"
    staged.write_bytes(restored)
    real_read, reads = os.read, [0]

    def read(fd: int, n: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            reads[0] += 1
            if reads[0] == 4:  # chunk 2 of the repair's own read
                os.replace(staged, backup)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", read)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == restored
    assert (run / "report.json").read_bytes() == raw


# 4. P2: a kept backup written in place after it was read refuses.


@_POSIX
@pytest.mark.parametrize("nth", [2, 3, 4])
def test_a_kept_backup_written_in_place_refuses(tmp_path, monkeypatch, nth):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    inode = os.stat(backup).st_ino
    restored = json.dumps({"run_id": "restored", "execution_outcome": "X"}).encode()
    real_read, reads = os.read, [0]

    def read(fd: int, n: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            reads[0] += 1
            if reads[0] == nth:
                backup.write_bytes(restored)  # the same inode
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", read)
    result = _attach(run)
    assert not result.attached
    assert result.code in ("backup_unreadable", "backup_mismatch")
    assert backup.read_bytes() == restored
    assert (run / "report.json").read_bytes() == raw


# 5. P2: a backup made readable by others after it was read.


@_POSIX
@pytest.mark.parametrize("nth", [2, 3, 4])
def test_a_backup_widened_after_its_read_never_attaches_readable(
    tmp_path, monkeypatch, nth
):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    inode = os.stat(backup).st_ino
    real_read, reads = os.read, [0]

    def read(fd: int, n: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            reads[0] += 1
            if reads[0] == nth:
                os.chmod(backup, 0o644)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", read)
    result = _attach(run)
    mode = os.stat(backup).st_mode & 0o777
    if result.attached:
        assert mode == 0o600
    else:
        assert result.code == "backup_unreadable"
        assert (run / "report.json").read_bytes() == raw


@_POSIX
def test_a_backup_widened_right_before_the_replace_refuses(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    kept = cloud_seal._keep_once(backup, raw)
    os.chmod(backup, 0o644)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal._require_kept(backup, kept)
    assert refused.value.code == "backup_unreadable"


# 6. P1: an encrypted backup restored meanwhile is never overwritten.


def test_an_encrypted_backup_restored_meanwhile_survives(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    backup = run / "report.pre-seal.json"
    restored = b'{"run_id":"restored","execution_outcome":"VERIFIED"}'
    real_write, real_is_file, raced = sealed_set.write_bytes, sealed_set.is_file, []

    def restore_once() -> None:
        if not raced:
            raced.append(True)
            real_write(backup, restored)  # another writer, just before ours

    def is_file(path):  # type: ignore[no-untyped-def]
        found = real_is_file(path)
        if Path(path) == backup and not found:
            restore_once()
        return found

    def write_bytes(path, data, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path).name == backup.name:
            restore_once()
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(sealed_set, "is_file", is_file)
    monkeypatch.setattr(sealed_set, "write_bytes", write_bytes)
    result = _attach(run)
    assert raced
    assert result == cloud_seal.AttachResult(False, "backup_mismatch", "e1")
    assert real_write is not write_bytes
    monkeypatch.undo()
    _encrypted_env(tmp_path, monkeypatch)
    assert sealed_set.read_bytes(backup) == restored
    sealed_set.open_set(run).verify_all()


def test_write_bytes_without_overwrite_keeps_an_existing_file(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    assert sealed_set.write_bytes(run / "report.json", b"{}", overwrite=False) is False
    assert sealed_set.read_bytes(run / "report.json") == original
    other = run / "report.pre-seal.json"
    assert sealed_set.write_bytes(other, b"{}", overwrite=False) is True
    assert sealed_set.read_bytes(other) == b"{}"
    sealed_set.open_set(run).verify_all()


def test_an_active_writer_without_overwrite_keeps_an_existing_file(tmp_path, encrypted):
    run = tmp_path / "run"
    with sealed_set.writing(run, "run", crypto.resolve_key(None)) as writer:
        writer.write("report.json", b"{}")
        assert writer.write("report.json", b"[]", overwrite=False) is False
        assert (
            sealed_set.write_bytes(run / "report.json", b"[]", overwrite=False) is False
        )
        assert writer.read_bytes("report.json") == b"{}"


# 7. P2: a late encrypted run is held; run_replaced is a result.


@_POSIX
def test_a_late_encrypted_run_is_held_through_its_handle(
    tmp_path, encrypted, monkeypatch
):
    staging = _encrypted_run(tmp_path, "staging")
    late = tmp_path / "late"
    real_identity, moved = receipt_record._run_identity, []

    def arrives(path: Path, handle=None):  # type: ignore[no-untyped-def]
        found = real_identity(path, handle)
        if not moved:
            moved.append(True)
            staging.rename(late)  # right after it was found missing
        return found

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", arrives)
    with receipt_record.receipt_lock(late) as pinned:
        handle = receipt_record.held_directory(pinned)
        assert handle is not None
        assert os.path.samestat(os.fstat(handle), os.stat(late))
        assert receipt_record.held_sealed(pinned)


@_POSIX
def test_a_run_replaced_during_attach_is_a_failed_result(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    real_identity, rotated = receipt_record._run_identity, []

    def rotate(path: Path, handle=None):  # type: ignore[no-untyped-def]
        if handle is not None and not rotated:
            rotated.append(True)
            run.rename(tmp_path / "moved")
            run.mkdir()
        return real_identity(path, handle)

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", rotate)
    assert _attach(run) == cloud_seal.AttachResult(False, "run_replaced", "e1")
    assert rotated


def test_a_run_replaced_while_the_report_is_read_is_a_failed_result(
    tmp_path, monkeypatch
):
    run, _raw = _attach_run(tmp_path)

    def replaced(_path: Path) -> bytes:
        raise receipt_record.ReceiptRecordError("run_replaced", "moved")

    monkeypatch.setattr(receipt_record, "read_in_run", replaced)
    monkeypatch.setattr(_receipt_run_dir, "read_in_run", replaced)
    assert _attach(run) == cloud_seal.AttachResult(False, "run_replaced", "e1")
