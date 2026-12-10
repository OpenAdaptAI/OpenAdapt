"""Codex R64: an encrypted payload is written only through handles on the
run pinned (a run put at its name, or a run of a bundle replaced, is never
written into nor authenticated); a backup repair without an atomic swap
refuses before anything is linked or replaced, so a completed restore
survives and a crash leaves no second name; a retry whose report already
holds a receipt keeps only a complete backup and never writes the attached
report into it, while a report bound to its execution but not yet attached
is still a first attach; a child forked inside a receipt or mutation lock
neither enters nor releases its parent's; and an empty spare never brings
back an empty file its owner removed."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Callable

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    cloud_seal,
    private_file,
    receipt_record,
    sealed_maintenance,
    sealed_set,
)
from openadapt_flow.sealed_maintenance import (  # noqa: E402
    MaintenanceError,
    mutation_lock,
)

from .test_execute_key_role_r58 import _attach_run  # noqa: E402
from .test_execute_key_role_r60 import RECEIPT, _attach, _spares  # noqa: E402
from .test_execute_key_role_r62 import _tree  # noqa: E402
from .test_execute_key_role_r63 import (  # noqa: E402
    _RESTORED,
    _bundle,
    _partial_backup,
    _restore_into,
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


def _on_first_payload_write(
    monkeypatch: pytest.MonkeyPatch, race: Callable[[], None]
) -> list[bool]:
    """Run ``race`` once, as a sealed writer starts writing a payload."""
    real, done = sealed_set.SealedSetWriter._write_locked, []

    def write(self, rel, data, entry, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not done:
            done.append(True)
            race()
        return real(self, rel, data, entry, *args, **kwargs)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_locked", write)
    return done


def _displaced(run: Path) -> list[str]:
    return [n for n in os.listdir(run) if n.endswith(".displaced.tmp")]


# 1. P1: the payload goes only through handles on the run pinned.


@_POSIX
def test_a_run_replaced_as_its_payload_is_written_is_untouched(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    second = _encrypted_run(tmp_path, "second")
    before = _tree(second)

    def swap() -> None:
        run.rename(tmp_path / "moved")
        second.rename(run)

    done = _on_first_payload_write(monkeypatch, swap)
    payload = json.dumps({"run_id": "new", "execution_outcome": "VERIFIED"}).encode()
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.save_report_bytes(run, run / "report.json", payload)
    assert done and refused.value.code == "run_replaced"
    assert _tree(run) == before  # the second run, untouched
    sealed_set.open_set(run).verify_all()
    moved = sealed_set.open_set(tmp_path / "moved")
    moved.verify_all()
    assert moved.read_bytes("report.json") == original
    assert _spares(tmp_path / "moved") == []


@_POSIX
def test_a_bundle_run_replaced_as_its_payload_is_written_refuses(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    moved = bundle / "qualification" / "moved"

    def replace_run() -> None:
        run.rename(moved)
        run.mkdir()

    done = _on_first_payload_write(monkeypatch, replace_run)
    payload = json.dumps({"run_id": "q", "execution_outcome": "VERIFIED"}).encode()
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.save_report_bytes(run, run / "report.json", payload)
    assert done and refused.value.code == "run_replaced"
    assert os.listdir(run) == []  # the replacement, never written into
    assert os.listdir(moved) == []  # the run pinned, rolled back
    run.rmdir()
    moved.rename(run)
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert "qualification/test/report.json" not in opened.files()


# 2 and 5. P1/P2: a backup repair without an atomic swap refuses first.


def _no_exchange_then(
    monkeypatch: pytest.MonkeyPatch, race: Callable[[], None]
) -> None:
    """No atomic swap here; ``race`` runs once, right as the swap is refused."""
    fired: list[bool] = []

    def unsupported(*_a: Any, **_k: Any) -> None:
        if not fired:
            fired.append(True)
            race()
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(private_file, "rename_exchange", unsupported)


@_POSIX
def test_a_restore_after_the_backup_is_linked_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    restore, restored = _restore_into(run, backup), []
    real_link = os.link

    def link(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        # A restore renamed over the backup right after a second name is
        # linked to it, right before it would be replaced.
        real_link(src, dst, *a, **k)
        if os.fspath(dst).endswith(".displaced.tmp") and not restored:
            restored.append(True)
            restore()

    monkeypatch.setattr(
        private_file,
        "rename_exchange",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "x")),
    )
    monkeypatch.setattr(os, "link", link)
    result = _attach(run)
    if restored:  # never lost, whatever the outcome
        assert backup.read_bytes() == _RESTORED
    assert result == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert not restored  # refused before any second name
    assert backup.read_bytes() == raw[:7]
    assert (run / "report.json").read_bytes() == raw
    assert _displaced(run) == [] and _spares(run) == []


@_POSIX
def test_a_restore_as_the_swap_is_refused_survives(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    _no_exchange_then(monkeypatch, _restore_into(run, backup))
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == _RESTORED
    assert os.stat(backup).st_nlink == 1
    assert (run / "report.json").read_bytes() == raw
    assert _displaced(run) == [] and _spares(run) == []


_CUT_REPAIR = textwrap.dedent(
    """
    import errno, os, sys
    from pathlib import Path
    from openadapt_flow import cloud_seal, private_file

    def unsupported(*_a, **_k):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    real_link = os.link

    def link(src, dst, *a, **k):
        real_link(src, dst, *a, **k)
        if os.fspath(dst).endswith(".displaced.tmp"):
            os._exit(65)  # the second name made, nothing replaced yet

    private_file.rename_exchange = unsupported
    os.link = link
    try:
        cloud_seal.attach_receipt(Path(sys.argv[1]), {"execution_id": "e1"}, "e1")
    except cloud_seal.CloudSealError as exc:
        sys.exit(0 if exc.code == "backup_unreadable" else 3)
    sys.exit(4)
    """
)


@_POSIX
def test_an_exit_during_a_repair_without_a_swap_leaves_a_retry_free(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    done = subprocess.run(
        [sys.executable, "-c", _CUT_REPAIR, str(run)], env=dict(os.environ)
    )
    assert done.returncode == 0  # refused cleanly, never cut off mid-repair
    assert _displaced(run) == []
    assert os.stat(backup).st_nlink == 1
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert backup.read_bytes() == raw


def test_a_report_without_a_swap_refuses_with_no_second_name(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    links: list[str] = []
    real_link = os.link

    def link(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        links.append(os.fspath(dst))
        real_link(src, dst, *a, **k)

    monkeypatch.setattr(
        private_file,
        "rename_exchange",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "x")),
    )
    monkeypatch.setattr(os, "link", link)
    # R65: never replaced without an atomic swap; refused, untouched.
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert not [n for n in links if n.endswith(".displaced.tmp")]
    assert (run / "report.pre-seal.json").read_bytes() == raw
    assert (run / "report.json").read_bytes() == raw
    assert _displaced(run) == [] and _spares(run) == []


@_POSIX
def test_a_backup_widened_after_a_report_replace_puts_the_report_back(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    real_replace = os.replace

    def replace(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        real_replace(src, dst, *a, **k)
        if os.fspath(dst).endswith("report.json") and os.fspath(src).endswith(".tmp"):
            os.chmod(backup, 0o644)  # right after the report took its name

    monkeypatch.setattr(
        private_file,
        "rename_exchange",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "x")),
    )
    monkeypatch.setattr(os, "replace", replace)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.json").read_bytes() == raw  # the original, whole
    assert _displaced(run) == [] and _spares(run) == []


# 3 and 6. P1/P2: a retry keeps only a complete backup; a report bound but
# not attached is a first attach.


def test_a_backup_truncated_during_a_retry_refuses(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    assert _attach(run).attached
    backup = run / "report.pre-seal.json"
    real = cloud_seal._existing_backup

    def existing(path: Path) -> Any:
        found = real(path)
        if path == backup:
            with open(backup, "r+b") as fh:
                fh.truncate(0)  # the same file, emptied after it was read
        return found

    monkeypatch.setattr(cloud_seal, "_existing_backup", existing)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == b""  # never the attached report
    assert json.loads((run / "report.json").read_bytes())["execute_receipt"] == RECEIPT


def test_an_unreadable_backup_on_a_retry_refuses(tmp_path):
    run, raw = _attach_run(tmp_path)
    assert _attach(run).attached
    backup = run / "report.pre-seal.json"
    backup.write_bytes(b"{")
    os.chmod(backup, 0o600)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == b"{"


def test_an_encrypted_unreadable_backup_on_a_retry_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    assert _attach(run).attached
    sealed_set.write_bytes(run / "report.pre-seal.json", b"{")
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert sealed_set.read_bytes(run / "report.pre-seal.json") == b"{"
    sealed_set.open_set(run).verify_all()


def test_a_report_bound_but_not_attached_is_a_first_attach(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    raw = json.dumps(
        {"run_id": "r", "execution_outcome": "VERIFIED", "cloud_execution_id": "e1"}
    ).encode()
    (run / "report.json").write_bytes(raw)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == raw


# 4. P1: a forked child neither enters nor releases its parent's locks.


def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    real = sealed_maintenance.file_lock

    def file_lock(path: Path, *, wait_s: float = 10.0, dir_fd: Any = None) -> Any:
        return real(path, wait_s=min(wait_s, 0.3), dir_fd=dir_fd)

    monkeypatch.setattr(sealed_maintenance, "file_lock", file_lock)


def _busy_code(enter: Callable[[], Any]) -> int:
    """0 when ``enter`` waits out the lock, 2 when it got in."""
    try:
        with enter():
            return 2
    except MaintenanceError as exc:
        return 0 if str(exc) == "mutation_lock_busy" else 3
    except BaseException:
        return 4


@_FORK
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_waits_on_its_parents_receipt_lock(tmp_path, monkeypatch):
    run, _raw = _attach_run(tmp_path)
    _short_waits(monkeypatch)
    with receipt_record.receipt_lock(run):
        pid = os.fork()
        if pid == 0:  # the child: nothing of pytest's
            os._exit(_busy_code(lambda: receipt_record.receipt_lock(run)))
        _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    with receipt_record.receipt_lock(run):  # released once the parent leaves
        pass


def _child_leaves_then_tries(root: Path, hold: Callable[[], Any]) -> int:
    """Fork inside ``hold``; the child leaves the inherited hold normally,
    then tries a fresh one while the parent is still inside."""
    parent = os.getpid()
    try:
        with hold():
            pid = os.fork()
            if pid:
                _, status = os.waitpid(pid, 0)
                return os.waitstatus_to_exitcode(status)
    except BaseException:
        if os.getpid() != parent:
            os._exit(5)
        raise
    if os.getpid() == parent:  # pragma: no cover - the parent returned above
        raise AssertionError("parent left without its child's status")
    os._exit(_busy_code(hold))


@_FORK
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_leaving_a_mutation_lock_keeps_its_parents(
    tmp_path, monkeypatch
):
    root = tmp_path / "set"
    root.mkdir()
    _short_waits(monkeypatch)
    assert _child_leaves_then_tries(root, lambda: mutation_lock(root)) == 0
    with mutation_lock(root, wait_s=0.3):
        pass


@_FORK
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_leaving_a_receipt_lock_keeps_its_parents(tmp_path, monkeypatch):
    run, _raw = _attach_run(tmp_path)
    _short_waits(monkeypatch)
    hold = lambda: receipt_record.receipt_lock(run)  # noqa: E731
    assert _child_leaves_then_tries(run, hold) == 0
    with receipt_record.receipt_lock(run):
        pass


# 7. P2: an empty spare never brings back an empty file its owner removed.


def test_an_empty_spare_never_recreates_a_removed_empty_lock(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    lock = run / ".durable_state.lock"
    assert sealed_set.write_bytes(lock, b"")
    lock.unlink()  # its owner removes it; the index still lists it
    (run / "..durable_state.lock.0123456789ab.rollback").write_bytes(b"")
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert not lock.exists()
    assert _spares(run) == []


def test_an_empty_spare_beside_its_empty_lock_is_removed(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    lock = run / ".durable_state.lock"
    assert sealed_set.write_bytes(lock, b"")
    (run / "..durable_state.lock.0123456789ab.rollback").write_bytes(b"")
    sealed_set.open_set(run).verify_all()
    assert lock.exists() and lock.read_bytes() == b""
    assert _spares(run) == []
