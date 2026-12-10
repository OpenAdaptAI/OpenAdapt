"""Codex R65: a resumed writer checks its run is the one pinned before a
header is read or written, and never gives a directory put at its name a
header; a run of a bundle is reached without making a directory, and
checked at its name again before its payload and its index are written; a
backup repair on Windows refuses like any other without an atomic swap; a
report is never replaced without an atomic swap, so a crash never loses the
original and a failed check never recreates an archived report; a backup
whose only second name is its own staging file, left by a cut-off first
attach, is attached once that name is removed; and a forked worker holds
none of its parent's lock descriptors, so it takes the lock once the
parent dies."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
import time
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
from openadapt_flow.sealed_maintenance import mutation_lock  # noqa: E402

from .test_execute_key_role_r58 import _attach_run  # noqa: E402
from .test_execute_key_role_r60 import RECEIPT, _attach, _spares  # noqa: E402
from .test_execute_key_role_r62 import _tree  # noqa: E402
from .test_execute_key_role_r63 import (  # noqa: E402
    _RESTORED,
    _bundle,
    _partial_backup,
    _raced,
    _restore_into,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FORK = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
_PAYLOAD = json.dumps({"run_id": "q", "execution_outcome": "VERIFIED"}).encode()


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _once(race: Callable[[], None]) -> Callable[[], bool]:
    """``race`` wrapped to run once; the wrapper says whether it ran now."""
    done: list[bool] = []

    def fire() -> bool:
        if done:
            return False
        done.append(True)
        race()
        return True

    return fire


def _refused(run: Path, path: Path) -> str:
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.save_report_bytes(run, path, _PAYLOAD)
    return refused.value.code


# 1. P1: a resumed writer never gives a run put at its name a header.


@_POSIX
def test_a_resumed_writer_never_seals_an_empty_replacement(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    original = sealed_set.read_bytes(run / "report.json")
    moved = tmp_path / "moved"
    real = sealed_set.SealedSetWriter.__init__

    def replace_run() -> None:
        run.rename(moved)
        run.mkdir()  # empty, at the run's name

    fire = _once(replace_run)

    def init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        fire()  # after the identity check, right before the writer opens
        return real(self, *args, **kwargs)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "__init__", init)
    assert _refused(run, run / "report.json") == "run_replaced"
    assert os.listdir(run) == []  # no .openadapt-sealed.json, nothing at all
    assert not sealed_set.is_sealed(run)
    opened = sealed_set.open_set(moved)
    opened.verify_all()
    assert opened.read_bytes("report.json") == original


# 2 and 5. P1/P2: a run of a bundle, checked at its name to its index.


@_POSIX
def test_a_bundle_run_moved_out_before_the_index_refuses(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    run.mkdir(parents=True)
    outside = tmp_path / "outside"
    real = sealed_set.SealedSetWriter._write_header

    def move_out() -> None:
        run.rename(outside)
        run.mkdir()

    fire = _once(move_out)

    def write_header(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if args and args[0] is not None:  # a commit's, pinned
            fire()  # every file hashed, right before the header is written
        return real(self, *args, **kwargs)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_header", write_header)
    assert _refused(run, run / "report.json") == "run_replaced"
    assert os.listdir(run) == []  # the replacement, never written into
    assert os.listdir(outside) == []  # the run pinned, rolled back
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()  # no index naming a report not at its path
    assert "qualification/test/report.json" not in opened.files()


@_POSIX
def test_a_bundle_run_moved_out_under_an_active_writer_refuses(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    outside = tmp_path / "outside"
    real = sealed_set.SealedSetWriter._write_locked

    def move_out() -> None:
        run.rename(outside)
        run.mkdir()

    fire = _once(move_out)

    def write(self, rel, data, entry, *args, **kwargs):  # type: ignore[no-untyped-def]
        if rel.startswith("qualification/"):
            fire()
        return real(self, rel, data, entry, *args, **kwargs)

    with sealed_set.writing(bundle, "bundle", key, resume=True):
        run.mkdir(parents=True)
        monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_locked", write)
        assert _refused(run, run / "report.json") == "run_replaced"
        monkeypatch.undo()
        assert os.listdir(run) == [] and os.listdir(outside) == []
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert "qualification/test/report.json" not in opened.files()


@_POSIX
def test_a_replaced_parent_of_a_bundle_run_gets_no_directory(
    tmp_path, encrypted, monkeypatch
):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    run.mkdir(parents=True)
    qualification = bundle / "qualification"
    real = sealed_set._pinned_payload

    def replace_parent() -> None:
        qualification.rename(tmp_path / "qualification-moved")
        qualification.mkdir()  # empty: no run below it

    fire = _once(replace_parent)

    def pinned_payload(*args: Any, **kwargs: Any) -> Any:
        fire()
        return real(*args, **kwargs)

    monkeypatch.setattr(sealed_set, "_pinned_payload", pinned_payload)
    assert _refused(run, run / "report.json") == "run_replaced"
    assert os.listdir(qualification) == []  # no "test" made in the replacement
    assert os.listdir(tmp_path / "qualification-moved" / "test") == []
    sealed_set.SealedSet.open(bundle, key).verify_all()


# 3. P1: a backup repair on Windows refuses like any other without a swap.


#: Where the repair asks whether it runs on Windows: the backup repair and
#: its last check, and the swap itself (its own Windows branch). Everything
#: else (staging files, reads) stays POSIX, so the run is real.
_WINDOWS_HERE = frozenset({"_keep_plaintext", "still_sole", "rename_exchange"})


def _as_windows_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    real = private_file._windows

    def windows() -> bool:
        return sys._getframe(1).f_code.co_name in _WINDOWS_HERE or real()

    monkeypatch.setattr(private_file, "_windows", windows)


@_POSIX
def test_a_restore_after_the_last_check_survives_a_windows_repair(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    _as_windows_repair(monkeypatch)
    # Right after the last check before the rename (where the Windows handle
    # used to be let go), a complete restore is renamed into place.
    _raced(monkeypatch, backup.name, _restore_into(run, backup))
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert backup.read_bytes() == _RESTORED
    assert os.stat(backup).st_nlink == 1
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


def test_windows_has_no_atomic_exchange(tmp_path, monkeypatch):
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    with pytest.raises(OSError) as raised:
        private_file.rename_exchange(str(tmp_path / "a"), str(tmp_path / "b"))
    assert raised.value.errno in private_file.NO_EXCHANGE


# 4 and 6. P1/P2: a report is never replaced without an atomic swap.


def _no_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        private_file,
        "rename_exchange",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "x")),
    )


_CUT_PUBLISH = textwrap.dedent(
    """
    import errno, os, sys
    from pathlib import Path
    from openadapt_flow import cloud_seal, private_file

    run = Path(sys.argv[1])

    def unsupported(*_a, **_k):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    real_replace = os.replace

    def replace(src, dst, *a, **k):
        if not os.fspath(dst).endswith("report.json"):
            return real_replace(src, dst, *a, **k)
        # Every check passed: the backup goes, the report is published,
        # and the process exits before anything else.
        os.unlink(run / "report.pre-seal.json")
        real_replace(src, dst, *a, **k)
        os._exit(66)

    private_file.rename_exchange = unsupported
    os.replace = replace
    try:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    except cloud_seal.CloudSealError as exc:
        sys.exit(0 if exc.code == "backup_unreadable" else 3)
    sys.exit(4)
    """
)


@_POSIX
def test_an_exit_after_a_report_replace_without_a_swap_never_loses_it(tmp_path):
    run, raw = _attach_run(tmp_path)
    done = subprocess.run(
        [sys.executable, "-c", _CUT_PUBLISH, str(run)], env=dict(os.environ)
    )
    assert done.returncode == 0  # refused before report.json was replaced
    assert (run / "report.json").read_bytes() == raw  # the original, whole
    assert _spares(run) == []
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == raw


@_POSIX
def test_a_report_archived_after_a_replace_without_a_swap_is_not_recreated(
    tmp_path, monkeypatch
):
    run, raw = _attach_run(tmp_path)
    real_replace, replaced = os.replace, []

    def replace(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        real_replace(src, dst, *a, **k)
        if os.fspath(dst).endswith("report.json"):
            replaced.append(True)
            os.rename(run / "report.json", run / "archived.json")
            os.rename(run / "report.pre-seal.json", run / "archived.pre-seal.json")

    _no_exchange(monkeypatch)
    monkeypatch.setattr(os, "replace", replace)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert not replaced  # never replaced without a swap
    assert (run / "report.json").read_bytes() == raw
    assert not (run / "archived.json").exists()
    assert (run / "report.pre-seal.json").read_bytes() == raw
    assert _spares(run) == []


@_POSIX
def test_a_report_with_a_swap_still_attaches(tmp_path):
    run, raw = _attach_run(tmp_path)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert json.loads((run / "report.json").read_bytes())["execute_receipt"] == RECEIPT
    assert (run / "report.pre-seal.json").read_bytes() == raw


# 7. P2: a backup's own staging link, left by a cut-off attach, is removed.


_CUT_BACKUP = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import cloud_seal

    real_link = os.link

    def link(src, dst, *a, **k):
        real_link(src, dst, *a, **k)
        if os.fspath(dst).endswith("report.pre-seal.json"):
            os._exit(67)  # the backup published, its staging name not removed

    os.link = link
    cloud_seal.attach_receipt(Path(sys.argv[1]), {"execution_id": "e1"}, "e1")
    sys.exit(4)
    """
)


def _cut_first_backup(run: Path) -> Path:
    done = subprocess.run(
        [sys.executable, "-c", _CUT_BACKUP, str(run)], env=dict(os.environ)
    )
    assert done.returncode == 67
    backup = run / "report.pre-seal.json"
    assert os.stat(backup).st_nlink == 2
    return backup


@_POSIX
def test_a_backup_left_with_its_staging_link_attaches(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert os.stat(backup).st_nlink == 1
    assert backup.read_bytes() == raw
    assert _spares(run) == []


@_POSIX
def test_a_backup_with_a_foreign_link_still_refuses(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    other = tmp_path / "someone-elses.json"
    os.link(backup, other)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert other.read_bytes() == raw and os.stat(other).st_nlink == 2
    assert (run / "report.json").read_bytes() == raw


@_POSIX
def test_an_unrelated_staging_shaped_file_is_kept(tmp_path):
    run, raw = _attach_run(tmp_path)
    backup = _cut_first_backup(run)
    stranger = run / f".report.pre-seal.json.1.{'0' * 16}.tmp"
    stranger.write_bytes(b"not the backup")
    assert _attach(run).attached
    assert stranger.read_bytes() == b"not the backup"
    assert os.stat(backup).st_nlink == 1


# 8. P2: a forked worker takes the lock once its parent dies.


_ORPHAN = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    from openadapt_flow import receipt_record, sealed_maintenance
    from openadapt_flow.sealed_maintenance import MaintenanceError, mutation_lock

    kind, target, result = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    real = sealed_maintenance.file_lock

    def file_lock(path, *, wait_s=10.0, dir_fd=None):
        return real(path, wait_s=min(wait_s, 0.5), dir_fd=dir_fd)

    sealed_maintenance.file_lock = file_lock

    def hold():
        if kind == "mutation":
            return mutation_lock(target, wait_s=0.5)
        return receipt_record.receipt_lock(target)

    def attempt():
        try:
            with hold():
                return "entered"
        except MaintenanceError as exc:
            return str(exc)

    ready_r, ready_w = os.pipe()
    with hold():
        parent = os.getpid()
        pid = os.fork()
        if pid:
            os.read(ready_r, 1)  # the child has tried once
            os._exit(0)  # dies holding the lock
        while_alive = attempt()
        os.write(ready_w, b"1")
        deadline = time.monotonic() + 20
        while os.getppid() == parent and time.monotonic() < deadline:
            time.sleep(0.02)
        after = attempt()
        result.write_text(while_alive + " " + after)
        os._exit(0)
    """
)


@_POSIX
@_FORK
@pytest.mark.parametrize("kind", ["mutation", "receipt"])
def test_a_worker_takes_the_lock_once_its_parent_dies(tmp_path, kind):
    if kind == "mutation":
        target = tmp_path / "set"
        target.mkdir()
    else:
        target, _raw = _attach_run(tmp_path)
    result = tmp_path / "result.txt"
    done = subprocess.run(
        [sys.executable, "-c", _ORPHAN, kind, str(target), str(result)],
        env=dict(os.environ),
    )
    assert done.returncode == 0
    deadline = time.monotonic() + 30
    while not result.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert result.read_text() == "mutation_lock_busy entered"


@_POSIX
@_FORK
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_child_leaving_an_inherited_hold_never_closes_a_reused_fd(tmp_path):
    root = tmp_path / "set"
    root.mkdir()
    probe = tmp_path / "probe"
    probe.write_bytes(b"probe")
    with mutation_lock(root):
        pid = os.fork()
        if pid == 0:
            try:
                # The inherited lock descriptors are closed already: a file
                # opened now may take one of their numbers.
                fds = [os.open(probe, os.O_RDONLY) for _ in range(4)]
                held = set(sealed_maintenance._LOCK_FDS)
                code = 0 if not held else 6
            except BaseException:
                os._exit(7)
    if pid == 0:
        try:
            # Left the inherited hold above: none of its files closed.
            ok = all(os.read(fd, 5) == b"probe" for fd in fds)
            os._exit(code if ok else 8)
        except BaseException:
            os._exit(9)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    with mutation_lock(root, wait_s=0.3):
        pass


@_POSIX
def test_a_parent_keeps_tracking_its_own_lock_descriptors(tmp_path):
    root = tmp_path / "set"
    root.mkdir()
    before = set(sealed_maintenance._LOCK_FDS)
    with mutation_lock(root):
        assert len(sealed_maintenance._LOCK_FDS - before) == 2  # file and root
    assert sealed_maintenance._LOCK_FDS == before


def test_a_save_into_a_pinned_encrypted_run_still_works(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    before = _tree(run)
    receipt_record.save_report_bytes(run, run / "report.json", _PAYLOAD)
    assert _tree(run) != before
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert opened.read_bytes("report.json") == _PAYLOAD
