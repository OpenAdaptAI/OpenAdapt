"""Codex R59: a Cloud backup repair never writes into the file opened (a
name linked to it, or a backup restored at its name, keeps its bytes); the
kept backup is checked right before report.json's rename, after staging;
terminal preparation checks the candidate and records ``terminal_prepared``
in one receipt-lock hold; a Windows backup opened read-only is still checked
owner-only; a Windows run made after the first pin attempt is pinned before
its lock file; a timestamp token is read from a regular file only, never
through a link or a FIFO; and attach_from_cloud works on an encrypted run."""

from __future__ import annotations

import argparse
import contextlib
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
    _receipt_settlement,
    cloud_seal,
    private_file,
    receipt_record,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
from .test_execute_key_role_r55 import _pending  # noqa: E402
from .test_execute_key_role_r58 import (  # noqa: E402
    _attach_run,
    _FakeHandle,
    _in_thread,
    _report,
    _tag,
)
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
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _temporaries(run: Path) -> list[str]:
    return [name for name in os.listdir(run) if name.endswith(".tmp")]


# 1. P1: a backup repair never writes into the file opened.


@_POSIX
def test_a_link_made_after_the_open_refuses_and_gets_no_report(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")
    snapshot = tmp_path / "snapshot.json"
    real_open = cloud_seal._open_backup

    def open_then_linked(path: Path):  # type: ignore[no-untyped-def]
        opened = real_open(path)
        os.link(backup, snapshot)  # a hard-linked snapshot, after the checks
        return opened

    monkeypatch.setattr(cloud_seal, "_open_backup", open_then_linked)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert snapshot.read_bytes() == b""  # not one report byte written into it
    assert backup.read_bytes() == b""
    assert (run / "report.json").read_bytes() == raw
    assert _temporaries(run) == []


@_POSIX
def test_a_mode_000_backup_restored_after_the_open_is_untouched(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b'{"run_id": "r", "exe')  # a truncated prefix
    restored = b"a backup restored meanwhile"
    real_open = cloud_seal._open_backup

    def open_then_restored(path: Path):  # type: ignore[no-untyped-def]
        opened = real_open(path)
        os.rename(backup, tmp_path / "aside.json")
        backup.write_bytes(restored)
        os.chmod(backup, 0)
        return opened

    monkeypatch.setattr(cloud_seal, "_open_backup", open_then_restored)
    try:
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
        assert refused.value.code == "backup_unreadable"
        assert os.stat(backup).st_mode & 0o777 == 0  # never chmod-ed
    finally:
        os.chmod(backup, 0o600)
    assert backup.read_bytes() == restored
    # The file opened, moved aside, never got a report byte written into it.
    assert (tmp_path / "aside.json").read_bytes() == b'{"run_id": "r", "exe'
    assert (run / "report.json").read_bytes() == raw
    assert _temporaries(run) == []


@_POSIX
def test_an_empty_backup_is_replaced_by_a_fresh_whole_copy(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"")
    before = os.stat(backup).st_ino
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert backup.read_bytes() == raw
    assert os.stat(backup).st_ino != before
    assert os.stat(backup).st_nlink == 1
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"


# 2. P1: the kept backup is checked after staging, right before the rename.


@_POSIX
def test_a_backup_moved_aside_while_report_json_is_staged_refuses(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)  # an equal backup
    real_create = private_file._create_private

    def create_then_moved(path: str, dir_fd):  # type: ignore[no-untyped-def]
        if ".report.json." in path:  # report.json being staged
            os.rename(backup, tmp_path / "aside.json")
        return real_create(path, dir_fd)

    monkeypatch.setattr(private_file, "_create_private", create_then_moved)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_unreadable"
    assert (run / "report.json").read_bytes() == raw  # never replaced
    assert not backup.exists()
    assert _temporaries(run) == []


def test_the_backup_check_runs_after_the_report_is_staged(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    (run / "report.pre-seal.json").write_bytes(raw)
    order: list[str] = []
    real_create, real_kept = private_file._create_private, cloud_seal._require_kept

    def create(path: str, dir_fd):  # type: ignore[no-untyped-def]
        order.append("stage " + os.path.basename(path).split(".")[1])
        return real_create(path, dir_fd)

    def kept(path: Path, what):  # type: ignore[no-untyped-def]
        order.append("check")
        return real_kept(path, what)

    monkeypatch.setattr(private_file, "_create_private", create)
    monkeypatch.setattr(cloud_seal, "_require_kept", kept)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    staged = len(order) - 1 - order[::-1].index("stage report")
    # Checked once staged, and again once swapped in where swaps exist.
    assert order[staged + 1 :] in (["check"], ["check", "check"])


# 3. P2: the candidate is checked and terminal_prepared recorded in one hold.


def _coordinator(run: Path, on_prepare: Any):  # type: ignore[no-untyped-def]
    from openadapt_flow.runtime.durable.continuation import ContinuationCoordinator

    fenced: list[str] = []
    written: list[Any] = []

    def prepare(_manifest, **kwargs):  # type: ignore[no-untyped-def]
        on_prepare()
        fenced.append(kwargs["report_sha256"])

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
    bound = ContinuationCoordinator.prepare_terminal.__get__(fake)
    return bound, token, fenced, written


def test_a_writer_waits_until_terminal_prepared_is_recorded(tmp_path):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    CheckpointStore(run).write_pending(_pending("continuing"))
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    saved_a, other_b = _report("A"), _report("B")
    receipt_record.save_report_bytes(run, candidate, saved_a)
    on_disk: list[str] = []
    writers: list[threading.Thread] = []

    def at_the_boundary() -> None:
        held = receipt_record._held_at(Path(os.path.realpath(run)))
        assert held is not None  # the candidate's run is still locked
        writer = threading.Thread(
            target=receipt_record.save_report_bytes,
            args=(run, candidate, other_b),
            daemon=True,
        )
        writer.start()
        writer.join(0.5)
        assert writer.is_alive()  # waiting on the hold, not saving
        writers.append(writer)
        on_disk.append(_tag(candidate.read_bytes()))

    prepare, token, fenced, written = _coordinator(run, at_the_boundary)
    assert prepare(token, candidate, expected_report_sha256=_tag(saved_a)) == _tag(
        saved_a
    )
    assert fenced == on_disk == [_tag(saved_a)]  # fenced what was on disk
    assert written == [{"update": {"phase": "terminal_prepared"}}]
    writers[0].join(15)
    assert candidate.read_bytes() == other_b  # saved once the hold was released


def test_a_candidate_replaced_inside_the_hold_refuses_unprepared(tmp_path, monkeypatch):
    run = _plain_run(tmp_path)
    candidate = run / receipt_record.TERMINAL_CANDIDATE
    saved_a = _report("A")
    receipt_record.save_report_bytes(run, candidate, saved_a)
    real = receipt_record.require_candidate

    def replaced_first(path: Path, digest: str) -> bytes:
        receipt_record.save_report_bytes(run, candidate, _report("B"))
        return real(path, digest)

    monkeypatch.setattr(receipt_record, "require_candidate", replaced_first)
    monkeypatch.setattr(_receipt_settlement, "require_candidate", replaced_first)
    prepare, token, fenced, written = _coordinator(run, lambda: None)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        prepare(token, candidate, expected_report_sha256=_tag(saved_a))
    assert refused.value.code == "settlement_mismatch"
    assert fenced == [] and written == []  # terminal_prepared never recorded


# 4. P2: a Windows backup opened read-only is still checked owner-only.


def _read_only_win32(
    monkeypatch: pytest.MonkeyPatch, target: Path
) -> list[dict[str, Any]]:
    """A pywin32 double that denies a read-write open and allows a read-only
    one of ``target`` (a real descriptor on it)."""
    calls: list[dict[str, Any]] = []

    class PyWinError(Exception):
        def __init__(self, winerror: int) -> None:
            super().__init__(winerror)
            self.winerror = winerror

    def create(path, access, share, attrs, disposition, flags, template):  # type: ignore[no-untyped-def]
        calls.append({"path": path, "access": access})
        if access & 0x40000000:
            raise PyWinError(5)  # access denied for writing
        return _FakeHandle(os.open(target, os.O_RDONLY))

    win32con = types.SimpleNamespace(
        GENERIC_READ=0x80000000,
        GENERIC_WRITE=0x40000000,
        FILE_SHARE_READ=1,
        FILE_SHARE_DELETE=4,
        OPEN_EXISTING=3,
        FILE_ATTRIBUTE_NORMAL=0x80,
    )
    win32file = types.SimpleNamespace(
        CreateFile=create,
        GetFileInformationByHandle=lambda _h: (0, 0, 0, 0, 0, 0, 0, 1),
        FILE_FLAG_OPEN_REPARSE_POINT=0x200000,
    )
    for name, module in (
        ("win32con", win32con),
        ("win32file", win32file),
        ("msvcrt", types.SimpleNamespace(open_osfhandle=lambda raw, _f: raw)),
        ("pywintypes", types.SimpleNamespace(error=PyWinError)),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return calls


def _dacl_checker(monkeypatch: pytest.MonkeyPatch, *, owner_only: bool) -> list[int]:
    checked: list[int] = []

    def check(descriptor: int, path: str) -> None:
        checked.append(descriptor)
        if not owner_only:
            raise private_file.PrivateFileError(13, f"{path}: not owner-only")

    monkeypatch.setattr(private_file, "_require_owner_only", check)
    return checked


def test_a_read_only_windows_backup_is_checked_owner_only(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)  # equal: kept, if it may be
    with receipt_record.receipt_lock(run):
        calls = _read_only_win32(monkeypatch, backup)
        checked = _dacl_checker(monkeypatch, owner_only=False)
        monkeypatch.setattr(private_file, "_windows", lambda: True)
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal._keep_plaintext(backup, raw, first=True)
    assert refused.value.code == "backup_unreadable"
    assert [c["access"] & 0x40000000 for c in calls] == [0x40000000, 0]
    assert len(checked) == 1  # the read-only open was checked too
    assert backup.read_bytes() == raw


def test_a_kept_windows_backup_is_rechecked_owner_only(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    found = os.stat(backup)
    kept = (found, _tag(raw))
    with receipt_record.receipt_lock(run):
        _read_only_win32(monkeypatch, backup)
        checked = _dacl_checker(monkeypatch, owner_only=True)
        monkeypatch.setattr(private_file, "_windows", lambda: True)
        cloud_seal._require_kept(backup, kept)  # owner-only: still the backup
        assert len(checked) == 1
        checked = _dacl_checker(monkeypatch, owner_only=False)
        with pytest.raises(cloud_seal.CloudSealError) as refused:
            cloud_seal._require_kept(backup, kept)
    assert refused.value.code == "backup_unreadable"
    assert len(checked) == 1


# 5. P2: a Windows run made after the first pin attempt is pinned before
# its lock file is made.


def _pinning_win32(monkeypatch: pytest.MonkeyPatch, *, absent_first: int):
    """A pywin32 double whose first ``absent_first`` opens find nothing."""
    seen: dict[str, Any] = {"calls": 0, "handles": []}

    class PyWinError(Exception):
        def __init__(self, winerror: int) -> None:
            super().__init__(winerror)
            self.winerror = winerror

    def create(path, access, share, attrs, disposition, flags, template):  # type: ignore[no-untyped-def]
        seen["calls"] += 1
        if seen["calls"] <= absent_first:
            raise PyWinError(2)
        assert share == 1 | 2  # read and write, never delete
        handle = _FakeHandle(-1)
        seen["handles"].append(handle)
        return handle

    win32con = types.SimpleNamespace(
        GENERIC_READ=0x80000000,
        FILE_SHARE_READ=1,
        FILE_SHARE_WRITE=2,
        OPEN_EXISTING=3,
    )
    win32file = types.SimpleNamespace(
        CreateFile=create,
        GetFileInformationByHandle=lambda _h: (0, 0, 0, 0, 0, 0, 0, 1),
        FILE_FLAG_OPEN_REPARSE_POINT=0x200000,
        FILE_FLAG_BACKUP_SEMANTICS=0x2000000,
    )
    for name, module in (
        ("win32con", win32con),
        ("win32file", win32file),
        ("pywintypes", types.SimpleNamespace(error=PyWinError)),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    return seen


@_POSIX
def test_a_windows_run_made_after_the_pin_attempt_is_pinned_first(
    tmp_path, monkeypatch
):
    run = tmp_path / "run"
    seen = _pinning_win32(monkeypatch, absent_first=1)
    real_identity, real_take = (
        receipt_record._run_identity,
        receipt_record._take_receipt_lock,
    )
    at_lock: list[tuple[int, bool]] = []

    def made_then_identified(path: Path, handle=None):  # type: ignore[no-untyped-def]
        path.mkdir(exist_ok=True)  # made after the first pin found nothing
        return real_identity(path, handle)

    def take(path: Path, *rest):  # type: ignore[no-untyped-def]
        open_handles = [h for h in seen["handles"] if not h.closed]
        at_lock.append((len(open_handles), (path / receipt_record.LOCK_FILE).exists()))
        return real_take(path, *rest)

    monkeypatch.setattr(_receipt_run_dir, "_run_identity", made_then_identified)
    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", take)
    with receipt_record.receipt_lock(run):
        assert [h.closed for h in seen["handles"]] == [False]  # held throughout
    assert at_lock == [(1, False)]  # pinned before the lock file was made
    assert seen["handles"][0].closed


@_POSIX
def test_a_windows_run_still_absent_gets_no_lock_file(tmp_path, monkeypatch):
    run = tmp_path / "missing"
    _pinning_win32(monkeypatch, absent_first=99)
    with pytest.raises(FileNotFoundError):
        with receipt_record.receipt_lock(run):
            pass
    assert not run.exists()


# 6. P2: a timestamp token is read from a regular file only.


def _stamped(tmp_path: Path, home: Path) -> tuple[Path, Any, Any]:
    pytest.importorskip("asn1crypto")
    from openadapt_flow.countersign.tsa import LocalTsa
    from openadapt_flow.offline_seal import seal_run
    from openadapt_flow.seal_timestamp import (
        seal_fields,
        timestamp_path,
        timestamp_record,
    )

    tsa = LocalTsa.generate()
    run = _plain_run(tmp_path)
    seal_run(run, home=home, enqueue=False)
    seal = run / "seal.json"
    timestamp_record(
        seal_fields(seal), timestamp_path(seal), tsa, trusted=[tsa.certificate], env={}
    )
    return seal, seal_fields(seal), tsa


def _verify(seal: Path, fields: Any, tsa: Any) -> Any:
    from openadapt_flow.seal_timestamp import timestamp_path, verify_record_timestamp

    return verify_record_timestamp(fields, timestamp_path(seal), [tsa.certificate])


def _cli_check(tmp_path: Path, seal: Path, tsa: Any) -> Any:
    from cryptography.hazmat.primitives import serialization

    from openadapt_flow.cli_local_seal import _check_timestamps

    cert = tmp_path / "tsa-cert.pem"
    cert.write_bytes(tsa.certificate.public_bytes(serialization.Encoding.PEM))
    return _check_timestamps(argparse.Namespace(tsa_cert=[str(cert)]), seal, None)


@_POSIX
def test_a_symlinked_token_is_never_followed(tmp_path, home):
    seal, fields, tsa = _stamped(tmp_path, home)
    assert _verify(seal, fields, tsa).ok
    token = seal.with_name("seal.tsr")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.rename(token, elsewhere / "seal.tsr")
    token.symlink_to(elsewhere / "seal.tsr")  # the same valid token, linked
    result = _verify(seal, fields, tsa)
    assert not result.ok and result.reason == "timestamp_malformed"
    failure, lines = _cli_check(tmp_path, seal, tsa)
    assert failure == "Seal timestamp_malformed" and lines == []


@_POSIX
def test_a_fifo_token_fails_at_once(tmp_path, home):
    seal, fields, tsa = _stamped(tmp_path, home)
    token = seal.with_name("seal.tsr")
    token.unlink()
    os.mkfifo(token)
    outcome = _in_thread(lambda: _verify(seal, fields, tsa), token)
    assert not outcome[0].ok and outcome[0].reason == "timestamp_malformed"
    outcome = _in_thread(lambda: _cli_check(tmp_path, seal, tsa), token)
    assert outcome[0] == ("Seal timestamp_malformed", [])


# 7. Baseline P2: attach_from_cloud attaches to an encrypted run.


def test_attach_from_cloud_on_an_encrypted_run(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    receipt = {
        "schema_version": cloud_seal.RECEIPT_SCHEMA,
        "execution_id": "e1",
        "outcome": "verified",
        "seal_signature": {"schema": cloud_seal.SEAL_SIGNATURE_SCHEMA, "run_id": "e1"},
    }
    asked: list[str] = []

    def transport(method: str, url: str, headers: Any) -> tuple[int, bytes]:
        asked.append(url)
        return 200, json.dumps(receipt).encode()

    result = cloud_seal.attach_from_cloud(
        run,
        execution_id="e1",
        api_key="k",
        cloud_url="https://cloud.example",
        env={},
        transport=transport,
        sleep=lambda _s: None,
    )
    assert result == cloud_seal.AttachResult(True, "attached", "e1")
    assert asked == ["https://cloud.example/api/v1/executions/e1/receipt"]
    report = json.loads(sealed_set.read_bytes(run / "report.json"))
    assert report["cloud_execution_id"] == "e1"
    assert report["execute_receipt"] == receipt
    assert sealed_set.read_bytes(run / "report.pre-seal.json") == original
    assert not (run / "report.json").exists()  # still sealed, never plaintext
    assert not (run / "report.pre-seal.json").exists()
    sealed_set.open_set(run).verify_all()
    assert json.loads(original)["run_id"] == REPORT["run_id"]
