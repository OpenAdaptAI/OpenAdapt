"""Codex R62: ``overwrite=False`` never replaces or deletes an existing file
(another case of its name on a case-insensitive disk, or one another
resumed writer wrote first); a first-time insertion cut off before its index
is rolled back on the next open or write; a commit whose rollback can't
finish keeps its spare, and one cut off after its index was written keeps
the new file; a plaintext backup repair swaps the backup out and puts back
one restored meanwhile; an encrypted repair overwrites only the bytes it
read; an encrypted publication never writes into a replacement run; a late
encrypted run is never held without its handle; a kept backup made readable
by others while ``report.json`` is replaced leaves the report as it was;
and rotation and retention recover a cut-off write in their own lock."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    cloud_seal,
    private_file,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r58 import _attach_run  # noqa: E402
from .test_execute_key_role_r60 import _attach, _spares  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
KEY = "synthetic-r62-recording-key"


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _passphrase(run: Path) -> object:
    return sealed_set._require_passphrase(run, "run", None)


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "Case-Probe"
    probe.write_bytes(b"")
    try:
        return (directory / "case-probe").exists()
    finally:
        probe.unlink()


# 1. P1: overwrite=False never replaces or deletes an existing file.


def test_another_case_of_an_existing_name_is_kept(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    if not _case_insensitive(run):
        pytest.skip("needs a case-insensitive file system")
    original = sealed_set.read_bytes(run / "report.json")
    assert sealed_set.write_bytes(run / "REPORT.JSON", b"{}", overwrite=False) is False
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert reopened.read_bytes("report.json") == original
    assert _spares(run) == []


def test_another_case_of_an_existing_name_is_never_written_over(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    if not _case_insensitive(run):
        pytest.skip("needs a case-insensitive file system")
    original = sealed_set.read_bytes(run / "report.json")
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.write_bytes(run / "REPORT.JSON", b"{}")
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert reopened.read_bytes("report.json") == original


def test_a_second_resumed_writer_keeps_what_the_first_wrote(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    passphrase = _passphrase(run)
    first = sealed_set.SealedSetWriter(run, "run", passphrase, resume=True)  # type: ignore[arg-type]
    second = sealed_set.SealedSetWriter(run, "run", passphrase, resume=True)  # type: ignore[arg-type]
    rel = "report.pre-seal.json"
    assert first.write(rel, b'{"first": 1}', overwrite=False) is True
    assert second.write(rel, b'{"second": 2}', overwrite=False) is False
    assert second.commit(rel, b'{"second": 2}', overwrite=False) is None
    first.finalize()
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert reopened.read_bytes(rel) == b'{"first": 1}'


# 2. P1: a first-time insertion cut off before its index rolls back.


_CRASH = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    root, rel, key = Path(sys.argv[1]), sys.argv[2], sys.argv[3] or None
    real = sealed_set._atomic_write

    def write(path, data, **kw):
        if path.name == sealed_set.HEADER:
            os._exit(62)
        real(path, data, **kw)

    sealed_set._atomic_write = write
    sealed_set.write_bytes(root / rel, b'{"uncommitted": true}', key=key)
    """
)


def _crash(root: Path, rel: str, key: str = "") -> None:
    done = subprocess.run(
        [sys.executable, "-c", _CRASH, str(root), rel, key], env=dict(os.environ)
    )
    assert done.returncode == 62


def test_a_new_recording_frame_cut_off_before_its_index_rolls_back(tmp_path):
    rec = tmp_path / "rec"
    with sealed_set.writing(rec, "recording", KEY) as writer:
        writer.write("frames/000.png", b"synthetic-pixels-0")
    _crash(rec, "frames/001.png", KEY)
    assert (rec / "frames" / "001.png.enc").exists()  # the cut-off insert
    opened = sealed_set.SealedSet.open(rec, KEY)
    opened.verify_all()
    assert opened.files() == ["frames/000.png"]
    assert not (rec / "frames" / "001.png.enc").exists()
    assert sealed_set.write_bytes(rec / "frames" / "001.png", b"retry", key=KEY)
    retried = sealed_set.SealedSet.open(rec, KEY)
    retried.verify_all()
    assert retried.read_bytes("frames/001.png") == b"retry"


def test_a_new_run_file_cut_off_before_its_index_leaves_nothing(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    _crash(run, "report.pre-seal.json")
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert "report.pre-seal.json" not in opened.files()
    assert not (run / "report.pre-seal.json.enc").exists()  # no external file
    assert _spares(run) == []
    assert not sealed_set.exists(run / "report.pre-seal.json")
    assert sealed_set.write_bytes(run / "report.pre-seal.json", b"{}")  # a retry
    sealed_set.open_set(run).verify_all()


# 3. P1: commit error handling keeps the version the header authenticates.


def test_a_rollback_that_cant_rename_keeps_its_spare(tmp_path, encrypted, monkeypatch):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    real_write, real_replace = sealed_set._atomic_write, os.replace

    def write(path: Path, data: bytes, **kw: Any) -> None:
        if path.name == sealed_set.HEADER:
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        real_write(path, data, **kw)

    def replace(src, dst, **kwargs):  # type: ignore[no-untyped-def]
        if os.fspath(src).endswith(".rollback"):
            raise OSError(errno.EBUSY, "Device or resource busy", os.fspath(src))
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(sealed_set, "_atomic_write", write)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError):
        sealed_set.write_bytes(run / "report.json", b'{"new": true}')
    monkeypatch.setattr(sealed_set, "_atomic_write", real_write)
    monkeypatch.setattr(os, "replace", real_replace)
    assert [n for n in os.listdir(run) if n.endswith(".rollback")]
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert reopened.read_bytes("report.json") == original
    assert _spares(run) == []


def test_an_interrupt_after_the_index_keeps_the_new_file(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    real_write = sealed_set._atomic_write

    def write(path: Path, data: bytes, **kw: Any) -> None:
        real_write(path, data, **kw)
        if path.name == sealed_set.HEADER:
            raise KeyboardInterrupt

    monkeypatch.setattr(sealed_set, "_atomic_write", write)
    with pytest.raises(KeyboardInterrupt):
        sealed_set.write_bytes(run / "report.json", b'{"new": true}')
    monkeypatch.setattr(sealed_set, "_atomic_write", real_write)
    reopened = sealed_set.open_set(run)
    reopened.verify_all()
    assert reopened.read_bytes("report.json") == b'{"new": true}'
    assert _spares(run) == []


# 4. P1: a plaintext backup repair never overwrites a completed restore.


def _after_backup_check(monkeypatch, name: str, race) -> None:  # type: ignore[no-untyped-def]
    """Run ``race`` right after the check that runs before ``name`` is
    replaced (``still_sole`` for the backup, ``_require_kept`` for the
    report) returns, before the bytes take the name."""
    real = private_file.write_private_atomically

    def publish(directory, target, data, **kwargs):  # type: ignore[no-untyped-def]
        check = kwargs.get("before_replace")
        if target == name and check is not None:

            def raced() -> None:
                check()
                race()

            kwargs["before_replace"] = raced
        return real(directory, target, data, **kwargs)

    monkeypatch.setattr(private_file, "write_private_atomically", publish)


@_POSIX
@pytest.mark.parametrize("how", ["renamed", "in_place"])
def test_a_backup_restored_right_before_the_repair_survives(tmp_path, monkeypatch, how):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw[:7])
    os.chmod(backup, 0o600)
    restored = json.dumps({"run_id": "restored", "execution_outcome": "X"}).encode()
    staged = run / "staged-restore"

    def restore() -> None:
        if how == "renamed":
            staged.write_bytes(restored)
            os.replace(staged, backup)
        else:
            with open(backup, "r+b") as fh:  # the same inode
                fh.write(restored)

    _after_backup_check(monkeypatch, backup.name, restore)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == restored
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


# 5. P1: an encrypted backup repair overwrites only the bytes it read.


def test_an_encrypted_repair_never_overwrites_a_restore(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    backup = run / "report.pre-seal.json"
    sealed_set.write_bytes(backup, b"{")
    restored = b'{"run_id":"restored","execution_outcome":"VERIFIED"}'
    real_existing = cloud_seal._existing_backup

    def existing(path: Path):  # type: ignore[no-untyped-def]
        found = real_existing(path)
        sealed_set.write_bytes(backup, restored)  # another writer, right after
        return found

    monkeypatch.setattr(cloud_seal, "_existing_backup", existing)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert sealed_set.read_bytes(backup) == restored
    sealed_set.open_set(run).verify_all()


# 6. P1: an encrypted publication never writes into a replacement run.


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


@_POSIX
def test_an_encrypted_publish_never_writes_into_a_replacement(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    second = _encrypted_run(tmp_path, "second")
    before = _tree(second)
    real_write, swapped = sealed_set.write_bytes, []

    def write_bytes(path, data, **kwargs):  # type: ignore[no-untyped-def]
        if not swapped:
            swapped.append(True)
            run.rename(tmp_path / "moved")
            second.rename(run)
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(sealed_set, "write_bytes", write_bytes)
    with receipt_record.receipt_lock(run) as pinned:
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            receipt_record.publish_file(pinned / "report.pre-seal.json", b"{}")
    assert refused.value.code == "run_replaced"
    assert swapped
    assert _tree(run) == before  # the replacement, untouched
    assert not sealed_set.exists(tmp_path / "moved" / "report.pre-seal.json")


# 7. P2: a late encrypted run is never held without its handle.


@_POSIX
def test_a_run_arriving_after_the_second_lookup_is_pinned_or_refused(
    tmp_path, encrypted, monkeypatch
):
    staging = _encrypted_run(tmp_path, "staging")
    late = tmp_path / "late"
    real_identity, calls = receipt_record._run_identity, [0]

    def arrives(path: Path, handle=None):  # type: ignore[no-untyped-def]
        found = real_identity(path, handle)
        calls[0] += 1
        if calls[0] == 2:
            staging.rename(late)  # right after the second lookup found nothing
        return found

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", arrives)
    try:
        with receipt_record.receipt_lock(late) as pinned:
            if receipt_record.held_sealed(pinned):
                handle = receipt_record.held_directory(pinned)
                assert handle is not None
                assert os.path.samestat(os.fstat(handle), os.stat(late))
    except receipt_record.ReceiptRecordError as exc:
        assert exc.code == "run_replaced"
    assert calls[0] >= 2


# 8. P2: a kept backup made readable by others never leaves report attached.


@_POSIX
def test_a_backup_widened_right_before_the_report_rename_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    _after_backup_check(monkeypatch, "report.json", lambda: os.chmod(backup, 0o644))
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


# 9. P1: rotation and retention recover a cut-off write in their own lock.


def _stage_leftover(root: Path) -> Path:
    staged = root / ".report.json.enc.0123456789ab.tmp"
    staged.write_bytes((root / "report.json.enc").read_bytes())
    return staged


def test_rotation_recovers_a_staging_file_in_its_own_lock(tmp_path):
    from openadapt_flow.key_rotation import plan_rewrap, rewrap

    from .test_key_rotation import NEW, OLD, fixture

    root = fixture(tmp_path, kind="run")
    plan = plan_rewrap(root, old_key=OLD, new_key=NEW, key_id="synthetic-kek-r62")
    staged = _stage_leftover(root)
    assert rewrap(plan, old_key=OLD, new_key=NEW)["dry_run"]
    assert not staged.exists()
    _stage_leftover(root)
    started = time.monotonic()
    assert rewrap(plan, old_key=OLD, new_key=NEW, commit=True)["rewrapped"]
    assert time.monotonic() - started < 5
    assert not staged.exists()
    sealed_set.SealedSet.open(root, NEW).verify_all()


def test_retention_recovers_a_staging_file_in_its_own_lock(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from openadapt_flow.retention_apply import prepare_retention
    from openadapt_flow.seal_keys import SoftwareSigner

    from .test_retention import fixture, plan
    from .test_retention_apply import PREPARED, PROTECT

    root, source_seal, registry = fixture(tmp_path)
    staged = _stage_leftover(root)
    source = plan(root, source_seal, registry, now=PREPARED)  # the dry run
    assert not staged.exists()
    _stage_leftover(root)
    started = time.monotonic()
    capsule = prepare_retention(
        source,
        registry,
        key="synthetic-retention-1900-only",
        protection_key=PROTECT,
        signer=SoftwareSigner(Ed25519PrivateKey.generate(), "generated"),
        now=PREPARED,
    )
    assert time.monotonic() - started < 5
    assert capsule.receipt.raw_files >= 1
    assert not staged.exists()
