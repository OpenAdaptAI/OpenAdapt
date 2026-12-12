"""Codex R63: an encrypted header is written only into the run pinned; a
platform without an atomic swap still checks the file displaced and puts it
back; a swap back that fails keeps the displaced file; a report already
attached is never kept as its own pre-seal backup; a marker cut off before
its bytes, or one beside a reinserted file an older index listed, is
recovered; a forked child never enters its parent's mutation lock, and a
case alias reenters its own; a report saved in a run inside a sealed bundle
is checked against its own directory; rotation and retention plan around a
hard-linked spare; a backup made mode 000 during a repair's swap is put
back; and a report archived right after its swap is never recreated."""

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
    sealed_set,
)
from openadapt_flow.sealed_maintenance import (  # noqa: E402
    MaintenanceError,
    mutation_lock,
)

from .test_execute_key_role_r58 import _attach_run  # noqa: E402
from .test_execute_key_role_r60 import RECEIPT, _attach, _spares  # noqa: E402
from .test_execute_key_role_r62 import (  # noqa: E402
    _case_insensitive,
    _crash,
    _tree,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_SPARE = ".report.pre-seal.json.enc.0123456789ab.rollback"


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _raced(
    monkeypatch: pytest.MonkeyPatch, name: str, race: Callable[[], None], nth: int = 1
) -> None:
    """Run ``race`` once, right after the ``nth`` run of the check made
    before ``name`` is replaced (``still_sole`` for the backup,
    ``_require_kept`` for the report) returns."""
    real = private_file.write_private_atomically

    def publish(directory, target, data, **kwargs):  # type: ignore[no-untyped-def]
        check, seen = kwargs.get("before_replace"), [0]
        if target == name and check is not None:

            def raced() -> None:
                check()
                seen[0] += 1
                if seen[0] == nth:
                    race()

            kwargs["before_replace"] = raced
        return real(directory, target, data, **kwargs)

    monkeypatch.setattr(private_file, "write_private_atomically", publish)


def _no_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(*_a: Any, **_k: Any) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(private_file, "rename_exchange", unsupported)


def _partial_backup(run: Path, raw: bytes) -> Path:
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw[:7])
    os.chmod(backup, 0o600)
    return backup


_RESTORED = json.dumps({"run_id": "restored", "execution_outcome": "X"}).encode()


def _restore_into(run: Path, backup: Path) -> Callable[[], None]:
    def restore() -> None:
        staged = run / "staged-restore"
        staged.write_bytes(_RESTORED)
        os.replace(staged, backup)

    return restore


# 1. P1: an encrypted header is written only into the run pinned.


@_POSIX
def test_a_run_replaced_as_the_header_is_written_is_untouched(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    second = _encrypted_run(tmp_path, "second")
    before = _tree(second)
    real, swapped = sealed_set.SealedSetWriter._write_header, []

    def write_header(self, root_identity=None, *args):  # type: ignore[no-untyped-def]
        if root_identity is not None and not swapped:
            swapped.append(True)
            run.rename(tmp_path / "moved")
            second.rename(run)
        return real(self, root_identity, *args)

    monkeypatch.setattr(sealed_set.SealedSetWriter, "_write_header", write_header)
    with pytest.raises((receipt_record.ReceiptRecordError, ValueError)):
        with receipt_record.receipt_lock(run) as pinned:
            receipt_record.publish_file(pinned / "report.pre-seal.json", b"{}")
    assert swapped
    assert _tree(run) == before  # the replacement, untouched
    moved = sealed_set.open_set(tmp_path / "moved")  # recovers the cut-off write
    moved.verify_all()
    assert "report.pre-seal.json" not in moved.files()
    assert _spares(tmp_path / "moved") == []


# 2. P1: no atomic swap still checks, and puts back, the file displaced.


@_POSIX
@pytest.mark.parametrize("nth", [1, 2])
def test_a_restore_survives_a_repair_without_a_swap(tmp_path, monkeypatch, nth):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    _no_exchange(monkeypatch)
    _raced(monkeypatch, backup.name, _restore_into(run, backup), nth)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    # R64: without a swap the repair refuses before a second check, so the
    # second check's race never runs and the partial backup is left as is.
    assert backup.read_bytes() == (_RESTORED if nth == 1 else raw[:7])
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


@_POSIX
@pytest.mark.parametrize("nth", [1, 2])
def test_a_widened_backup_refuses_a_report_without_a_swap(tmp_path, monkeypatch, nth):
    run, raw = _attach_run(tmp_path)
    backup = run / "report.pre-seal.json"
    backup.write_bytes(raw)
    os.chmod(backup, 0o600)
    _no_exchange(monkeypatch)
    _raced(monkeypatch, "report.json", lambda: os.chmod(backup, 0o644), nth)
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.json").read_bytes() == raw  # never left attached
    assert _spares(run) == []


def test_no_swap_and_no_hard_links_refuses_a_report_unreplaced(tmp_path, monkeypatch):
    # R65: a report is never replaced without an atomic swap (a crash
    # between the replace and its check would lose the original); refused
    # before report.json is touched.
    run, raw = _attach_run(tmp_path)
    _no_exchange(monkeypatch)
    monkeypatch.setattr(
        os, "link", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EPERM, "x"))
    )
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == raw
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


# 3. P1: a swap back that fails keeps the displaced file.


@_POSIX
def test_a_failed_swap_back_keeps_the_restore(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    real, calls = private_file.rename_exchange, [0]

    def exchange(source: str, target: str, *, dir_fd: Any = None) -> None:
        calls[0] += 1
        if calls[0] == 2:  # the swap back
            raise OSError(errno.EBUSY, "Device or resource busy", target)
        real(source, target, dir_fd=dir_fd)

    monkeypatch.setattr(private_file, "rename_exchange", exchange)
    _raced(monkeypatch, backup.name, _restore_into(run, backup))
    assert not _attach(run).attached
    assert calls[0] == 2
    kept = [p for p in run.iterdir() if p.is_file() and p.read_bytes() == _RESTORED]
    assert kept  # the completed restore, still on disk
    assert (run / "report.json").read_bytes() == raw


# 4. P1: a report already attached is never kept as its own backup.


def _attached(raw: bytes) -> bytes:
    report = json.loads(raw)
    report["cloud_execution_id"] = "e1"
    report["execute_receipt"] = RECEIPT
    return json.dumps(report).encode()


def test_a_retry_after_an_exit_past_the_report_swap_refuses(tmp_path):
    run, raw = _attach_run(tmp_path)
    (run / "report.json").write_bytes(_attached(raw))  # the swap, then the exit
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert not (run / "report.pre-seal.json").exists()
    (run / "report.pre-seal.json").write_bytes(b"")  # an empty one, no report
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == b""


def test_an_encrypted_retry_without_a_backup_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    raw = sealed_set.read_bytes(run / "report.json")
    sealed_set.write_bytes(run / "report.json", _attached(raw))
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert not sealed_set.exists(run / "report.pre-seal.json")
    sealed_set.open_set(run).verify_all()


def test_a_retry_with_the_first_backup_still_attaches(tmp_path):
    run, raw = _attach_run(tmp_path)
    assert _attach(run).attached
    assert _attach(run) == cloud_seal.AttachResult(True, "attached", "e1")
    assert (run / "report.pre-seal.json").read_bytes() == raw


# 5. P1: a marker cut off before its bytes is recovered.


def test_an_empty_marker_beside_no_file_is_removed(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    (run / _SPARE).write_bytes(b"")
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert _spares(run) == []
    assert "report.pre-seal.json" not in opened.files()


_CUT_MARKER = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    real = sealed_set._create_private

    def create(path, dir_fd):
        descriptor = real(path, dir_fd)
        os._exit(63)  # made, before its first byte

    sealed_set._create_private = create
    sealed_set.write_bytes(Path(sys.argv[1]) / "report.pre-seal.json", b"{}")
    """
)


def test_an_exit_while_the_marker_is_made_leaves_a_set_that_opens(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    done = subprocess.run(
        [sys.executable, "-c", _CUT_MARKER, str(run)], env=dict(os.environ)
    )
    assert done.returncode == 63
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert "report.pre-seal.json" not in opened.files()
    assert _spares(run) == []
    assert sealed_set.write_bytes(run / "report.pre-seal.json", b"{}")  # a retry
    sealed_set.open_set(run).verify_all()


def test_a_partial_marker_beside_a_file_still_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    (run / "report.pre-seal.json.enc").write_bytes(b"not ours")
    (run / _SPARE).write_bytes(b"")
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.open_set(run)


# 8. P2: a reinserted file an older index listed rolls back.


def test_a_reinserted_lock_cut_off_before_its_index_rolls_back(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    lock = run / ".durable_state.lock"
    assert sealed_set.write_bytes(lock, b"")
    lock.unlink()  # its owner removes it; the index still lists it
    _crash(run, ".durable_state.lock")
    assert lock.exists()  # the cut-off reinsertion
    opened = sealed_set.open_set(run)
    opened.verify_all()
    assert not lock.exists()
    assert _spares(run) == []
    assert sealed_set.write_bytes(lock, b"")  # a retry
    sealed_set.open_set(run).verify_all()


# 6 and 10. P1/P2: the mutation lock's reentry is this process's alone, and
# any spelling of the same directory.


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_never_enters_its_parents_lock(tmp_path):
    root = tmp_path / "set"
    root.mkdir()
    with mutation_lock(root):
        pid = os.fork()
        if pid == 0:  # the child: nothing of pytest's
            code = 1
            try:
                with mutation_lock(root, wait_s=0.3):
                    code = 2  # entered while the parent holds it
            except MaintenanceError as exc:
                code = 0 if str(exc) == "mutation_lock_busy" else 3
            except BaseException:
                code = 4
            os._exit(code)
        _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    with mutation_lock(root, wait_s=0.3):  # released once the parent leaves
        pass


def test_a_case_alias_reenters_its_own_lock(tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive file system")
    root = tmp_path / "CaseRoot"
    root.mkdir()
    with mutation_lock(root, wait_s=0.5):
        with mutation_lock(tmp_path / "caseroot", wait_s=0.5):
            pass
        with mutation_lock(root, wait_s=0.5):
            pass
    with mutation_lock(tmp_path / "caseroot", wait_s=0.5):
        pass


# 7. P2: a run inside a sealed bundle is checked against its own directory.


def _bundle(tmp_path: Path) -> tuple[Path, Path, str]:
    key = "synthetic-r63-bundle-key"
    bundle = tmp_path / "bundle"
    with sealed_set.writing(bundle, "bundle", key):
        sealed_set.write_bytes(bundle / "workflow.json", b"{}")
    return bundle, bundle / "qualification" / "test", key


def test_a_report_saved_in_a_finalized_bundle(tmp_path, encrypted, monkeypatch):
    bundle, run, key = _bundle(tmp_path)
    monkeypatch.setenv(sealed_set.RECORDING_ENV_KEY, key)
    payload = json.dumps({"run_id": "q", "execution_outcome": "VERIFIED"}).encode()
    receipt_record.save_report_bytes(run, run / "report.json", payload)
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert opened.read_bytes("qualification/test/report.json") == payload


def test_a_report_saved_beside_an_active_bundle_writer(tmp_path, encrypted):
    key = "synthetic-r63-bundle-key"
    bundle = tmp_path / "bundle"
    run = bundle / "qualification" / "test"
    payload = json.dumps({"run_id": "q", "execution_outcome": "VERIFIED"}).encode()
    with sealed_set.writing(bundle, "bundle", key):
        sealed_set.write_bytes(bundle / "workflow.json", b"{}")
        receipt_record.save_report_bytes(run, run / "report.json", payload)
    opened = sealed_set.SealedSet.open(bundle, key)
    opened.verify_all()
    assert opened.read_bytes("qualification/test/report.json") == payload


@_POSIX
def test_a_replaced_run_inside_a_bundle_still_refuses(tmp_path, encrypted):
    bundle, run, key = _bundle(tmp_path)
    with sealed_set.writing(bundle, "bundle", key, resume=True) as writer:
        writer.write("qualification/test/report.json", b"{}")
        with receipt_record.receipt_lock(run) as pinned:
            run.rename(bundle / "qualification" / "moved")
            run.mkdir()
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                receipt_record.publish_file(pinned / "report.json", b'{"x": 1}')
        assert refused.value.code == "run_replaced"
        assert not (run / "report.json.enc").exists()
        run.rmdir()
        (bundle / "qualification" / "moved").rename(run)
    sealed_set.SealedSet.open(bundle, key).verify_all()


# 9. P2: rotation and retention plan around a hard-linked spare.


def _link_spare(root: Path) -> Path:
    spare = root / ".report.json.enc.0123456789ab.rollback"
    os.link(root / "report.json.enc", spare)
    return spare


def test_rotation_plans_around_a_hard_linked_spare(tmp_path):
    from openadapt_flow.key_rotation import plan_rewrap

    from .test_key_rotation import NEW, OLD, fixture

    root = fixture(tmp_path, kind="run")
    spare = _link_spare(root)
    plan = plan_rewrap(root, old_key=OLD, new_key=NEW, key_id="synthetic-kek-r63")
    assert plan.files
    assert not spare.exists()
    assert os.stat(root / "report.json.enc").st_nlink == 1


def test_retention_plans_around_a_hard_linked_spare(tmp_path):
    from .test_retention import fixture, plan

    root, source_seal, registry = fixture(tmp_path)
    spare = _link_spare(root)
    assert plan(root, source_seal, registry).preview()["dry_run"]
    assert not spare.exists()
    assert os.stat(root / "report.json.enc").st_nlink == 1


# 11. P2: a backup made mode 000 during a repair's swap is put back.


@_POSIX
def test_a_backup_made_mode_000_during_the_swap_is_put_back(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    backup = _partial_backup(run, raw)
    _raced(monkeypatch, backup.name, lambda: os.chmod(backup, 0))
    assert _attach(run) == cloud_seal.AttachResult(False, "backup_unreadable", "e1")
    assert os.stat(backup).st_mode & 0o777 == 0
    os.chmod(backup, 0o600)
    assert backup.read_bytes() == raw[:7]
    assert (run / "report.json").read_bytes() == raw
    assert _spares(run) == []


# 12. P2: a report archived right after its swap is never recreated.


@_POSIX
def test_a_report_archived_after_its_swap_is_not_recreated(tmp_path, monkeypatch):
    run, raw = _attach_run(tmp_path)
    real = private_file.rename_exchange

    def exchange(source: str, target: str, *, dir_fd: Any = None) -> None:
        real(source, target, dir_fd=dir_fd)
        if target.endswith("report.json"):
            os.rename(run / "report.json", run / "archived.json")

    monkeypatch.setattr(private_file, "rename_exchange", exchange)
    _attach(run)
    assert not (run / "report.json").exists()  # never the old bytes again
    archived = json.loads((run / "archived.json").read_bytes())
    assert archived["execute_receipt"] == RECEIPT
    assert (run / "report.pre-seal.json").read_bytes() == raw
    assert _spares(run) == []
