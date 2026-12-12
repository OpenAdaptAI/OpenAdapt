"""Codex R60: an encrypted file and its sealed index are replaced whole or
not at all (an ``ENOSPC`` on the index puts the old ciphertext back, so the
set verifies and a retry attaches); a backup repair refuses when a restore
wrote into the partial backup meanwhile; the kept backup is checked again
after its bytes are read, and an encrypted ``before_replace`` runs inside the
sealed writer's mutation lock; a backup's mode changes only once it is kept
(a matching ``0444`` one is made owner-only, a mismatched one keeps its
mode); a Windows file another account owns is not owner-only; a run that
appears after the first pin attempt is pinned (POSIX) or refused
``run_replaced`` (Windows) before its lock file; ``seal.tsa.json`` is never
followed through a link and the idempotent timestamp returns the record it
checked; and a wrong passphrase is a failed ``AttachResult``."""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    cloud_seal,
    crypto,
    private_file,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r58 import _attach_run, _tag  # noqa: E402
from .test_execute_key_role_r59 import _stamped, _temporaries  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")

RECEIPT = {
    "schema_version": cloud_seal.RECEIPT_SCHEMA,
    "execution_id": "e1",
    "outcome": "verified",
    "seal_signature": {"schema": cloud_seal.SEAL_SIGNATURE_SCHEMA, "run_id": "e1"},
}


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("OPENADAPT_NO_OUTBOUND", raising=False)
    return home


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _attach(run: Path) -> cloud_seal.AttachResult:
    return cloud_seal.attach_from_cloud(
        run,
        execution_id="e1",
        api_key="k",
        cloud_url="https://cloud.example",
        env={},
        transport=lambda *_a: (200, json.dumps(RECEIPT).encode()),
        sleep=lambda _s: None,
    )


def _spares(run: Path) -> list[str]:
    return [n for n in os.listdir(run) if n.endswith((".rollback", ".tmp"))]


def _index_fails(monkeypatch: pytest.MonkeyPatch, nth: int) -> list[int]:
    """The ``nth`` write of the sealed-set header (its index) runs out of space."""
    real = sealed_set._atomic_write
    seen = [0]

    def write(path: Path, data: bytes, **kw: Any) -> None:
        if path.name == sealed_set.HEADER:
            seen[0] += 1
            if seen[0] == nth:
                raise OSError(errno.ENOSPC, "No space left on device", str(path))
        real(path, data, **kw)

    monkeypatch.setattr(sealed_set, "_atomic_write", write)
    return seen


# 1. P1: an ENOSPC on the index puts the old ciphertext back.


def test_enospc_on_the_second_index_write_leaves_a_verifying_set(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    _index_fails(monkeypatch, 2)  # the backup's index, then report.json's
    assert _attach(run) == cloud_seal.AttachResult(False, "report_unreadable", "e1")
    sealed_set.open_set(run).verify_all()  # report.json.enc is the old one again
    assert sealed_set.read_bytes(run / "report.json") == original
    assert _spares(run) == []
    monkeypatch.undo()
    _encrypted_env(tmp_path, monkeypatch)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    sealed_set.open_set(run).verify_all()
    report = json.loads(sealed_set.read_bytes(run / "report.json"))
    assert report["execute_receipt"] == RECEIPT
    assert sealed_set.read_bytes(run / "report.pre-seal.json") == original


def test_enospc_on_a_new_files_index_removes_that_file(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    _index_fails(monkeypatch, 1)  # the backup, a file the set did not hold
    assert _attach(run) == cloud_seal.AttachResult(False, "report_unreadable", "e1")
    assert not sealed_set.is_file(run / "report.pre-seal.json")
    assert not (run / ("report.pre-seal.json" + sealed_set.SEALED_SUFFIX)).exists()
    sealed_set.open_set(run).verify_all()
    assert _spares(run) == []


# 2. P1: a restore written into the partial backup while staging survives.


@_POSIX
def test_a_restore_written_into_the_partial_backup_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw[:10])  # an interrupted backup
    inode = os.stat(backup).st_ino
    restored = json.dumps({"run_id": "restored", "execution_outcome": "X"}).encode()
    real_create, staged = private_file._create_private, [0]

    def create(path: str, dir_fd):  # type: ignore[no-untyped-def]
        if ".report.pre-seal.json." in path:
            staged[0] += 1
            if staged[0] == 2:  # the repair being staged (after the open)
                with open(backup, "r+b") as same_inode:  # a restore completes
                    same_inode.write(restored)
        return real_create(path, dir_fd)

    monkeypatch.setattr(private_file, "_create_private", create)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert backup.read_bytes() == restored  # never replaced
    assert os.stat(backup).st_ino == inode
    assert (run / "report.json").read_bytes() == raw
    assert _temporaries(run) == []


# 3. P2: the kept backup is checked after its read; the encrypted check runs
# inside the sealed writer's mutation lock.


@_POSIX
def test_a_backup_removed_while_it_is_read_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    found = os.stat(backup)
    kept = (found, _tag(raw))
    real_read = cloud_seal._read_kept

    def read_then_removed(path: Path, identity):  # type: ignore[no-untyped-def]
        data = real_read(path, identity)
        os.unlink(path)  # gone once its bytes are read
        return data

    monkeypatch.setattr(cloud_seal, "_read_kept", read_then_removed)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal._require_kept(backup, kept)
    assert refused.value.code == "backup_unreadable"


@_POSIX
def test_a_backup_removed_during_the_final_read_leaves_report_json(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    real_read, reads = cloud_seal._read_kept, [0]

    def read_then_removed(path: Path, identity):  # type: ignore[no-untyped-def]
        data = real_read(path, identity)
        reads[0] += 1
        os.unlink(path)
        return data

    monkeypatch.setattr(cloud_seal, "_read_kept", read_then_removed)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert reads == [1]
    assert (run / "report.json").read_bytes() == raw
    assert _temporaries(run) == []


def test_an_encrypted_before_replace_runs_inside_the_mutation_lock(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    other = run / "report.pre-seal.json"
    blocked: list[bool] = []
    writers: list[threading.Thread] = []

    def check() -> None:
        writer = threading.Thread(
            target=sealed_set.write_bytes, args=(other, b"{}"), daemon=True
        )
        writer.start()
        writer.join(0.5)
        blocked.append(writer.is_alive())  # waiting on the set's lock
        writers.append(writer)

    with receipt_record.receipt_lock(run) as pinned:
        receipt_record.publish_file(
            pinned / "report.json", b'{"after": 1}', before_replace=check
        )
    assert blocked == [True]
    writers[0].join(15)
    assert not writers[0].is_alive()
    assert sealed_set.read_bytes(run / "report.json") == b'{"after": 1}'
    assert sealed_set.read_bytes(other) == b"{}"
    sealed_set.open_set(run).verify_all()


def test_an_encrypted_before_replace_that_refuses_writes_nothing(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")

    def refuse() -> None:
        raise cloud_seal.CloudSealError("backup_unreadable")

    with pytest.raises(cloud_seal.CloudSealError):
        with receipt_record.receipt_lock(run) as pinned:
            receipt_record.publish_file(
                pinned / "report.json", b"{}", before_replace=refuse
            )
    assert sealed_set.read_bytes(run / "report.json") == original
    sealed_set.open_set(run).verify_all()


# 4. P2: a backup's mode changes only once it is kept.


@_POSIX
def test_a_matching_0444_backup_is_made_owner_only(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o444)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert os.stat(backup).st_mode & 0o777 == 0o600
    assert backup.read_bytes() == raw
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"


@_POSIX
def test_a_matching_backup_that_cant_be_tightened_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o644)

    real_fchmod, inode = os.fchmod, os.stat(backup).st_ino

    def not_owner(fd: int, mode: int) -> None:
        if os.fstat(fd).st_ino == inode:  # another account owns the backup
            raise PermissionError(errno.EPERM, "not the owner")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", not_owner)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert os.stat(backup).st_mode & 0o777 == 0o644
    assert (run / "report.json").read_bytes() == raw


@_POSIX
def test_a_mismatched_0644_backup_keeps_its_mode(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    other = json.dumps({"run_id": "other", "execution_outcome": "VERIFIED"}).encode()
    backup.write_bytes(other)
    os.chmod(backup, 0o644)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_mismatch"
    assert os.stat(backup).st_mode & 0o777 == 0o644  # untouched
    assert backup.read_bytes() == other
    assert (run / "report.json").read_bytes() == raw


@_POSIX
def test_a_repaired_partial_backup_is_a_fresh_owner_only_file(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw[:5])
    os.chmod(backup, 0o644)
    before = os.stat(backup)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    after = os.stat(backup)
    assert after.st_ino != before.st_ino and after.st_mode & 0o777 == 0o600
    assert backup.read_bytes() == raw


# 5. P2: a Windows file another account owns is not owner-only.


def _security_double(monkeypatch: pytest.MonkeyPatch, owner: object, user: object):  # type: ignore[no-untyped-def]
    asked: list[int] = []

    class Dacl:
        def GetAceCount(self) -> int:
            return 1

        def GetAce(self, _index: int) -> tuple[Any, int, object]:
            return ((0, 0), 0x1F01FF, user)  # the service SID alone

    class Security:
        def GetSecurityDescriptorOwner(self) -> object:
            return owner

        def GetSecurityDescriptorControl(self) -> tuple[int, int]:
            return 0x1000, 1  # SE_DACL_PROTECTED

        def GetSecurityDescriptorDacl(self) -> Dacl:
            return Dacl()

    def info(_handle: object, _kind: int, flags: int) -> Security:
        asked.append(flags)
        return Security()

    win32security = types.SimpleNamespace(
        SE_FILE_OBJECT=1,
        OWNER_SECURITY_INFORMATION=1,
        DACL_SECURITY_INFORMATION=4,
        SE_DACL_PROTECTED=0x1000,
        GetSecurityInfo=info,
    )
    monkeypatch.setitem(sys.modules, "win32security", win32security)
    monkeypatch.setitem(
        sys.modules, "msvcrt", types.SimpleNamespace(get_osfhandle=lambda fd: fd)
    )
    monkeypatch.setattr(private_file, "_volume_persists_acls", lambda _fd: True)
    monkeypatch.setattr(private_file, "_current_user_sid", lambda: user)
    return asked


def test_a_windows_file_owned_by_another_sid_is_not_owner_only(tmp_path, monkeypatch):
    user, someone = object(), object()
    asked = _security_double(monkeypatch, owner=someone, user=user)
    path = tmp_path / "restored.json"
    path.write_bytes(b"{}")
    descriptor = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(private_file.PrivateFileError):
            private_file._require_owner_only(descriptor, os.fspath(path))
        assert asked == [1 | 4]  # owner and DACL, in one request
        _security_double(monkeypatch, owner=user, user=user)
        private_file._require_owner_only(descriptor, os.fspath(path))  # owned
    finally:
        os.close(descriptor)


# 6. P2: a run that appears after the first pin attempt.


@_POSIX
def test_a_late_posix_run_is_held_through_its_handle(tmp_path, monkeypatch):
    run = tmp_path / "run"
    real_identity = receipt_record._run_identity

    def made_then_identified(path: Path, handle=None):  # type: ignore[no-untyped-def]
        path.mkdir(exist_ok=True)  # made after the first pin found nothing
        return real_identity(path, handle)

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", made_then_identified)
    with receipt_record.receipt_lock(run) as pinned:
        handle = receipt_record.held_directory(pinned)
        assert handle is not None
        assert os.path.samestat(os.fstat(handle), os.stat(run))
    assert (run / receipt_record.LOCK_FILE).exists()


@_POSIX
def test_a_late_windows_run_that_cant_be_pinned_is_run_replaced(tmp_path, monkeypatch):
    run = tmp_path / "run"
    calls = [0]

    class PyWinError(Exception):
        def __init__(self, winerror: int) -> None:
            super().__init__(winerror)
            self.winerror = winerror

    def create(*_args: object) -> object:
        calls[0] += 1
        raise PyWinError(2 if calls[0] == 1 else 5)  # absent, then denied

    for name, module in (
        (
            "win32con",
            types.SimpleNamespace(
                GENERIC_READ=0x80000000,
                FILE_SHARE_READ=1,
                FILE_SHARE_WRITE=2,
                OPEN_EXISTING=3,
            ),
        ),
        (
            "win32file",
            types.SimpleNamespace(
                CreateFile=create,
                FILE_FLAG_OPEN_REPARSE_POINT=0x200000,
                FILE_FLAG_BACKUP_SEMANTICS=0x2000000,
            ),
        ),
        ("pywintypes", types.SimpleNamespace(error=PyWinError)),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    real_identity = receipt_record._run_identity

    def made_then_identified(path: Path, handle=None):  # type: ignore[no-untyped-def]
        path.mkdir(exist_ok=True)
        return real_identity(path, handle)

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", made_then_identified)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run):
            pass
    assert refused.value.code == "run_replaced"
    assert calls[0] == 2
    assert os.listdir(run) == []  # no lock file


# 7. P2: seal.tsa.json is never followed; the record checked is returned.


@_POSIX
def test_a_symlinked_timestamp_record_is_never_followed(tmp_path, home):
    from openadapt_flow.cli_local_seal import InputError, _check_verify_inputs

    seal, _fields, _tsa = _stamped(tmp_path, home)
    record = seal.with_name("seal.tsa.json")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP-SECRET-NOT-JSON")
    record.unlink()
    record.symlink_to(secret)
    args = argparse.Namespace(
        seal=None, require_anchor=False, require_timestamp=True, authorization=None
    )
    with pytest.raises(InputError) as refused:
        _check_verify_inputs(args, seal.parent)
    assert "TOP-SECRET" not in str(refused.value)
    assert "TOP" not in str(refused.value)


def test_the_idempotent_timestamp_returns_the_record_it_checked(
    tmp_path, home, monkeypatch
):
    from openadapt_flow import seal_timestamp

    seal, fields, tsa = _stamped(tmp_path, home)
    record_path = seal_timestamp.timestamp_path(seal)
    on_disk = json.loads(record_path.read_text())
    reads: list[str] = []
    real_read = seal_timestamp._read_stored

    def read_stored(path: Path) -> bytes:
        reads.append(Path(path).name)
        return real_read(path)

    def no_read_text(self: Path, *args: object, **kwargs: object) -> str:
        raise AssertionError(f"{self} reopened with read_text")

    monkeypatch.setattr(seal_timestamp, "_read_stored", read_stored)
    monkeypatch.setattr(Path, "read_text", no_read_text)
    again = seal_timestamp.timestamp_record(
        fields, record_path, tsa, trusted=[tsa.certificate], env={}
    )
    assert again == on_disk
    assert reads.count("seal.tsa.json") == 1  # read once, checked, returned


# 8. P2: a wrong passphrase is a failed AttachResult.


def test_a_wrong_passphrase_is_a_failed_attach_result(tmp_path, encrypted, monkeypatch):
    run = tmp_path / "run"
    monkeypatch.setenv(crypto.ENV_KEY, "passphrase-A-for-this-run")
    with sealed_set.writing(run, "run", "passphrase-A-for-this-run"):
        sealed_set.write_bytes(
            run / "report.json",
            json.dumps({"run_id": "r", "execution_outcome": "VERIFIED"}).encode(),
        )
    assert sealed_set.read_header(run)["version"] == 1
    monkeypatch.setenv(crypto.ENV_KEY, "passphrase-B-not-this-one")
    assert _attach(run) == cloud_seal.AttachResult(False, "report_unreadable", "e1")


def test_a_decryption_error_inside_the_locked_attach_is_a_result(tmp_path, monkeypatch):
    run, _raw = _attach_run(tmp_path)

    def undecryptable(*_args: object) -> None:
        raise crypto.DecryptionError("wrong passphrase")

    monkeypatch.setattr(cloud_seal, "attach_receipt", undecryptable)
    assert _attach(run) == cloud_seal.AttachResult(False, "report_unreadable", "e1")
