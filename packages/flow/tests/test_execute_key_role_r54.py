"""Codex R54: a durable resume installs its terminal report before it
consumes the pause, in one receipt-lock hold, and a terminal candidate left
in the run refuses signing; a pause record that is JSON ``null``, a
directory or unreadable is unknown state, never "settled"; the receipt lock
checks the caller's name against sealed sets before resolving it; it holds
the run directory open and publishes through that handle, so a run renamed
away and replaced is never written into; an attended rejection commits in
the run the lock pinned and a saved report is noted there; a link to a
sealed drive root finds the set; a nested encrypted run's lock is outside
every enclosing set; redaction refuses an anchored receipt and moves the
public card aside; and a Cloud attach stages its backup and report
owner-only before their first byte, never leaving an empty backup."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    offline_seal,
    receipt_record,
    report_writes,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
from .test_execute_key_role_r49 import _in_thread  # noqa: E402
from .test_execute_key_role_r53 import (  # noqa: E402
    _junctions,
    _retarget_on_lock,
    _two_runs,
)
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_TOKEN = "ghp_" + "a1B2c3D4e5" * 4


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _pending(status: str = "pending"):
    from openadapt_flow.runtime.durable.checkpoint import PendingEscalation

    return PendingEscalation(
        workflow_name="w",
        step_index=1,
        step_id="s2",
        category="effect_escalated",
        proposed_options=["Abort the run"],
        status=status,
    )


def _refusals(run: Path, home: Path) -> tuple[str, str]:
    """The codes a receipt and a Seal on ``run`` refuse with."""
    with pytest.raises(receipt_record.ReceiptRecordError) as receipt:
        receipt_record.write_receipt_record(run, home=home)
    with pytest.raises(offline_seal.LocalSealError) as seal:
        offline_seal.seal_run(run, home=home)
    assert not (run / "receipt.json").exists() and not (run / "seal.json").exists()
    return receipt.value.code, seal.value.code


# 1. P1: a durable resume never leaves the pre-resume report signable.


def test_the_resume_promotes_before_it_consumes_the_pause(tmp_path, home):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    store = CheckpointStore(run)
    store.write_pending(_pending("continuing"))
    resumed = RunReport.model_validate({**REPORT, "workflow_name": "resumed"})
    candidate = resumed.save(run, filename=receipt_record.TERMINAL_CANDIDATE)
    seen: list[object] = []

    def complete(pinned: Path) -> None:
        assert pinned == Path(os.path.realpath(run))  # the run the hold pinned
        # Already installed: the pause is never cleared over the old report.
        seen.append(json.loads((run / "report.json").read_text())["workflow_name"])
        # And no signer reads between the two: it waits for the hold.
        seen.append(
            _in_thread(lambda: receipt_record.write_receipt_record(run, home=home), 1)
        )
        store.clear_pending()

    digest = receipt_record._sha256_tag(candidate.read_bytes())
    receipt_record.publish_resumed_report(
        run, candidate, complete, attempt="a1", report_sha256=digest
    )
    assert seen == ["resumed", "blocked"]
    assert not candidate.exists()
    # Unsigned until the ledger projection settles (R55).
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")
    receipt_record.settle_resumed_report(run, report_sha256=digest, attempt="a1")
    receipt_record.write_receipt_record(run, home=home)
    offline_seal.seal_run(run, home=home)
    digest = __import__("hashlib").sha256((run / "report.json").read_bytes())
    assert json.loads((run / "receipt.json").read_text())
    assert json.loads((run / "seal.json").read_text())["subject_sha256"] == (
        digest.hexdigest()
    )


def test_a_crash_after_the_pause_cleared_leaves_the_run_unsigned(tmp_path, home):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    # The pause is gone (cleared before a crash) but the terminal report was
    # never installed: report.json is still the pre-resume one.
    RunReport.model_validate({**REPORT, "workflow_name": "resumed"}).save(
        run, filename=receipt_record.TERMINAL_CANDIDATE
    )
    assert _refusals(run, home) == ("resume_unpublished", "resume_unpublished")


def test_an_encrypted_unpromoted_candidate_refuses(tmp_path, home, encrypted):
    run = _encrypted_run(tmp_path, "run")
    sealed_set.write_bytes(
        run / receipt_record.TERMINAL_CANDIDATE, json.dumps(REPORT).encode()
    )
    assert _refusals(run, home) == ("resume_unpublished", "resume_unpublished")


def test_the_replayer_settles_through_one_hold():
    import inspect

    from openadapt_flow.runtime import replayer

    source = inspect.getsource(replayer)
    assert "publish_terminal(\n" in source.split("prepare_terminal(")[1][:400]
    assert "durable_run.complete()\n" not in source.split("prepare_terminal(")[1][:400]


# 2. P1: a damaged pause record is unknown state, never "no pause".


@pytest.mark.parametrize("damage", ["null", "directory", "dangling_link"])
def test_a_damaged_pause_record_refuses(tmp_path, home, damage):
    from openadapt_flow.runtime.durable.checkpoint import PENDING_FILENAME

    run = _plain_run(tmp_path)
    record = run / PENDING_FILENAME
    if damage == "null":
        record.write_text("null")
    elif damage == "directory":
        record.mkdir()
    else:
        record.symlink_to(tmp_path / "nowhere")
    assert _refusals(run, home) == ("settlement_unknown", "settlement_unknown")


@pytest.mark.parametrize("damage", ["null", "directory"])
def test_a_damaged_encrypted_pause_record_refuses(tmp_path, home, damage):
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        PENDING_FILENAME,
    )

    run = _plain_run(tmp_path)
    record = run / (PENDING_FILENAME + ENC_SUFFIX)
    if damage == "null":
        record.write_text("null")
    else:
        record.mkdir()
    assert _refusals(run, home)[0] == "settlement_unknown"


def test_no_pause_record_at_all_is_settled(tmp_path, home):
    run = _plain_run(tmp_path)
    receipt_record.write_receipt_record(run, home=home)
    offline_seal.seal_run(run, home=home)


def test_a_cleared_pause_in_a_refinalized_encrypted_run_is_settled(
    tmp_path, home, encrypted
):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    # The pause is written and cleared on disk, adopted by the set in
    # between: gone from disk, it is "no pause", whatever the set adopted.
    run = _encrypted_run(tmp_path, "run")
    CheckpointStore(run).write_pending(_pending("rejected"))
    sealed_set.write_bytes(run / "x.json", b"{}")
    CheckpointStore(run).clear_pending()
    sealed_set.write_bytes(run / "y.json", b"{}")
    receipt_record.write_receipt_record(run, home=home)
    assert sealed_set.is_file(run / "receipt.json")


# 3. P1: the caller's name is checked against sealed sets before resolving.


@_POSIX
def test_a_link_inside_a_sealed_run_refuses_before_resolving(tmp_path, encrypted):
    from openadapt_flow.ir import RunReport

    run = _encrypted_run(tmp_path, "run")
    outside = tmp_path / "outside"
    outside.mkdir()
    (run / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(sealed_set.SealedSetError, match="symbolic link"):
        RunReport.model_validate(REPORT).save(run / "escape")
    with pytest.raises(sealed_set.SealedSetError):
        with receipt_record.receipt_lock(run / "escape"):
            pass
    assert list(outside.iterdir()) == []


def test_a_dotdot_out_of_a_sealed_run_refuses(tmp_path, encrypted):
    from openadapt_flow.ir import RunReport

    run = _encrypted_run(tmp_path, "run")
    escape = run / ".." / "plain"
    with pytest.raises(sealed_set.SealedSetError, match="'..' below sealed set"):
        RunReport.model_validate(REPORT).save(escape)
    with pytest.raises(sealed_set.SealedSetError):
        with receipt_record.receipt_lock(escape):
            pass
    assert not (tmp_path / "plain").exists()  # not even an empty directory


# 4. P1: a run replaced under the hold is never written into.


def _swap(run: Path) -> Path:
    moved = run.with_name(run.name + "-moved")
    os.rename(run, moved)
    run.mkdir()
    return moved


@_POSIX
def test_a_run_replaced_mid_hold_is_never_written_into(tmp_path):
    from openadapt_flow import cloud_seal
    from openadapt_flow.ir import RunReport
    from openadapt_flow.sealed_maintenance import MaintenanceError

    run = _plain_run(tmp_path)
    (run / "old.json").write_text("{}")
    report = RunReport.model_validate({**REPORT, "workflow_name": "saved"})
    operations = {
        "save": lambda pinned: report.save(pinned),
        "publish": lambda pinned: receipt_record.publish_file(
            pinned / "receipt.json", b"{}\n"
        ),
        "rename": lambda pinned: receipt_record.rename_in_run(
            pinned, "old.json", "renamed.json"
        ),
        "unlink": lambda pinned: receipt_record.unlink_in_run(pinned / "old.json"),
        "seal": lambda pinned: offline_seal._publish_seal(pinned / "seal.json", {}),
        "backup": lambda pinned: cloud_seal._keep_once(pinned / "b.json", b"1"),
    }
    with pytest.raises(MaintenanceError, match="source_directory_replaced"):
        # The run's own directory lock reports the replacement on release.
        with receipt_record.receipt_lock(run) as pinned:
            moved = _swap(run)
            for name, operation in operations.items():
                with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                    operation(pinned)
                assert refused.value.code == "run_replaced", name
    assert os.listdir(run) == []  # the replacement: not one byte
    assert sorted(os.listdir(moved)) == sorted(
        ["report.json", "old.json", receipt_record.LOCK_FILE]
    )


@_POSIX
def test_a_write_through_the_held_handle_lands_in_the_held_run(tmp_path):
    from openadapt_flow.private_file import write_private_atomically

    run = _plain_run(tmp_path)
    handle = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        moved = _swap(run)  # after any check, before the write
        assert write_private_atomically(run, "receipt.json", b"{}", dir_fd=handle)
        assert not write_private_atomically(
            run, "receipt.json", b"[]", dir_fd=handle, overwrite=False
        )
    finally:
        os.close(handle)
    assert os.listdir(run) == []
    assert (moved / "receipt.json").read_bytes() == b"{}"


@_POSIX
def test_reentry_after_a_replacement_refuses(tmp_path):
    from openadapt_flow.sealed_maintenance import MaintenanceError

    run = _plain_run(tmp_path)
    with pytest.raises(MaintenanceError, match="source_directory_replaced"):
        with receipt_record.receipt_lock(run) as pinned:
            _swap(run)
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                with receipt_record.receipt_lock(pinned):
                    pass  # never reached: nothing is read by the name
            assert refused.value.code == "run_replaced"
    assert os.listdir(run) == []


@_POSIX
def test_a_run_replaced_before_the_hold_refuses(tmp_path, monkeypatch):
    run = _plain_run(tmp_path)
    original = receipt_record._take_receipt_lock
    moved: list[Path] = []

    @contextlib.contextmanager
    def take(path: Path, sealed: bool, *rest):  # type: ignore[no-untyped-def]
        with original(path, sealed, *rest):
            moved.append(_swap(path))
            yield

    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", take)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        with receipt_record.receipt_lock(run):
            pass
    assert refused.value.code == "run_replaced"
    assert os.listdir(run) == []


@_POSIX
def test_an_encrypted_run_replaced_mid_hold_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    with receipt_record.receipt_lock(run) as pinned:
        _swap(run)
        with pytest.raises(receipt_record.ReceiptRecordError) as refused:
            receipt_record.publish_file(pinned / "receipt.json", b"{}")
    assert refused.value.code == "run_replaced"
    assert os.listdir(run) == []


# 5. P1: an attended rejection and the written-report note use the pinned run.


@_POSIX
def test_a_retargeted_alias_never_splits_a_rejection(tmp_path, monkeypatch):
    from openadapt_flow.runtime.durable import attended
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    first, second, alias = _two_runs(tmp_path, REPORT)
    pending = _pending()
    for run in (first, second):
        CheckpointStore(run).write_pending(pending)
    untouched = (second / "report.json").read_bytes()
    store = CheckpointStore(alias)  # built from the alias, before the lock
    _retarget_on_lock(monkeypatch, alias, second)
    assert attended._terminate_rejected_run(alias, store, pending)
    assert CheckpointStore(first).read_pending().status == "rejected"  # type: ignore[union-attr]
    assert json.loads((first / "report.json").read_text())["canceled"] is True
    assert CheckpointStore(second).read_pending().status == "pending"  # type: ignore[union-attr]
    assert (second / "report.json").read_bytes() == untouched


@_POSIX
def test_a_saved_report_is_noted_in_the_pinned_run(tmp_path, monkeypatch):
    from openadapt_flow.ir import RunReport

    first, second, alias = _two_runs(tmp_path, REPORT)
    _retarget_on_lock(monkeypatch, alias, second)
    report = RunReport.model_validate({**REPORT, "workflow_name": "noted"})
    with report_writes.invocation():
        report.save(alias)
        raw = (first / "report.json").read_bytes()
        assert report_writes.written_here(first, raw)
        assert not report_writes.written_here(second, raw)


# 6. P1: a link whose target is another anchor (``D:\``) finds a set there.


def test_a_junction_to_a_sealed_anchor_finds_the_set(tmp_path, monkeypatch):
    # The junction leads to another anchor (``D:\``) that is a set's root,
    # while the path's own anchor (``C:\``) is not. POSIX has one anchor, so
    # it counts as a root only once the walk has crossed the junction.
    anchor = os.path.realpath(Path(tmp_path).anchor)
    writer = object()
    monkeypatch.setitem(sealed_set._WRITERS, anchor, writer)
    alias = tmp_path / "alias"
    alias.mkdir()
    _junctions(monkeypatch, {alias: Path(anchor)})
    crossed: list[bool] = []
    real_target, real_root = sealed_set._link_target, sealed_set._set_root

    def link_target(step: str):  # type: ignore[no-untyped-def]
        found = real_target(step)
        if found is not None:
            crossed.append(True)
        return found

    def set_root(directory: str, writers: tuple[str, ...]):  # type: ignore[no-untyped-def]
        if directory == anchor and not crossed:
            return None  # C:\, the path's own anchor: no set
        return real_root(directory, writers)

    monkeypatch.setattr(sealed_set, "_link_target", link_target)
    monkeypatch.setattr(sealed_set, "_set_root", set_root)
    root, rel, found = sealed_set.resolve(alias / "r54-absent" / "report.json")
    assert crossed
    assert root == Path(anchor)
    assert rel == "r54-absent/report.json"
    assert found is writer


# 7. P2: a nested encrypted run's lock is outside every enclosing set.


def test_locking_a_nested_run_keeps_its_bundle_verifiable(tmp_path, encrypted):
    from openadapt_flow import crypto
    from openadapt_flow.sealed_maintenance import run_lock_path

    key = "synthetic-r54-bundle-key"
    bundle = tmp_path / "bundle"
    with sealed_set.writing(bundle, "bundle", key):
        sealed_set.write_bytes(bundle / "workflow.json", b"{}")
    run = bundle / "run"
    with sealed_set.writing(run, "run", crypto.resolve_key(None)):
        sealed_set.write_bytes(run / "report.json", json.dumps(REPORT).encode())
    sealed_set.SealedSet.open(bundle, key)  # verifies before
    lock = run_lock_path(run, "receipt")
    assert Path(os.path.realpath(bundle)) not in lock.parents
    with receipt_record.receipt_lock(run):
        pass
    sealed_set.SealedSet.open(bundle, key).verify_all()  # and after
    assert not (bundle / ".run.receipt.lock").exists()
    # Each nested run has its own lock file.
    other = bundle / "other"
    with sealed_set.writing(other, "run", crypto.resolve_key(None)):
        sealed_set.write_bytes(other / "report.json", json.dumps(REPORT).encode())
    assert run_lock_path(other, "receipt") != lock


def test_an_unnested_run_keeps_its_lock_beside_it(tmp_path, encrypted):
    from openadapt_flow.sealed_maintenance import run_lock_path

    run = _encrypted_run(tmp_path, "run")
    real = Path(os.path.realpath(run))
    assert run_lock_path(run, "receipt") == real.parent / ".run.receipt.lock"


# 8. P1: redaction refuses an anchored receipt and moves the card aside.


def _secret_run(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text(
        json.dumps({**REPORT, "note": f"Authorization: Bearer {_TOKEN}"}, indent=2)
    )
    return run


@pytest.mark.parametrize("anchor", ["seal.anchor.json", "receipt.anchor.json"])
def test_an_anchored_receipt_or_seal_refuses_redaction(tmp_path, anchor):
    from openadapt_flow.report_redaction import RedactRunError, redact_run

    run = _secret_run(tmp_path)
    before = (run / "report.json").read_bytes()
    (run / anchor).write_text("{}")
    with pytest.raises(RedactRunError, match=anchor):
        redact_run(run)
    assert (run / "report.json").read_bytes() == before
    assert not (run / "private").exists()


def test_redaction_moves_the_public_card_aside(tmp_path, home):
    from openadapt_flow.report_redaction import redact_run

    run = _secret_run(tmp_path)
    receipt_record.write_receipt_record(run, home=home)
    card = run / receipt_record.CARD_FILE
    assert card.is_file()
    stale = card.read_bytes()
    redaction = redact_run(run)
    assert redaction.kept is not None
    assert "receipt.card.json" in redaction.moved_seals
    assert not card.exists()
    assert (redaction.kept / "receipt.card.json").read_bytes() == stale
    receipt_record.write_receipt_record(run, home=home)
    assert _TOKEN not in card.read_text()


# 9. P2: an interrupted Cloud backup never leaves an empty backup.


def _verified_run(tmp_path: Path) -> tuple[Path, bytes]:
    run = tmp_path / "run"
    run.mkdir()
    original = json.dumps({"execution_outcome": "VERIFIED"}).encode()
    (run / "report.json").write_bytes(original)
    return run, original


class _Crash(BaseException):
    pass


@_POSIX
def test_a_crash_before_the_backup_publishes_leaves_none(tmp_path, monkeypatch):
    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)

    def crash(*_args: object, **_kwargs: object) -> None:
        raise _Crash()

    monkeypatch.setattr(os, "link", crash)
    with pytest.raises(_Crash):
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    monkeypatch.undo()
    assert not (run / "report.pre-seal.json").exists()
    assert (run / "report.json").read_bytes() == original
    assert [p for p in os.listdir(run) if p.endswith(".tmp")] == []
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original


@_POSIX
def test_a_backup_without_hard_links_is_still_kept_once(tmp_path, monkeypatch):
    import errno

    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)

    def no_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EPERM, "no hard links on this file system")

    monkeypatch.setattr(os, "link", no_links)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original  # kept
    assert [p for p in os.listdir(run) if p.endswith(".tmp")] == []


@_POSIX
def test_an_older_attach_empty_backup_is_replaced(tmp_path):
    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)
    (run / "report.pre-seal.json").write_bytes(b"")
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original


# 10. P1: the attached report is owner-only from its first byte.


@_POSIX
def test_the_attached_report_is_staged_owner_only(tmp_path, monkeypatch):
    from openadapt_flow import cloud_seal, private_file

    run, _original = _verified_run(tmp_path)
    created: dict[str, tuple[int, int]] = {}
    synced: dict[str, int] = {}
    real_open, real_fsync = private_file.open_binary, os.fsync

    def opened(path, flags, mode=None, *, dir_fd=None):  # type: ignore[no-untyped-def]
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if not flags & os.O_CREAT:
            return fd  # a read of a file made before: not its creation
        found = os.fstat(fd)
        created[os.path.basename(os.fspath(path))] = (
            stat.S_IMODE(found.st_mode),
            found.st_size,
        )
        return fd

    def fsync(fd: int) -> None:
        for name in os.listdir(run):
            if name.endswith(".tmp"):
                synced[name] = stat.S_IMODE(os.lstat(run / name).st_mode)
        real_fsync(fd)

    monkeypatch.setattr(private_file, "open_binary", opened)
    monkeypatch.setattr(os, "fsync", fsync)
    previous = os.umask(0o022)
    try:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    finally:
        os.umask(previous)
        monkeypatch.undo()
    staged = [name for name in created if name.startswith(".report.json.")]
    assert staged and all(created[name] == (0o600, 0) for name in staged)
    assert synced and all(mode == 0o600 for mode in synced.values())
    assert stat.S_IMODE((run / "report.json").stat().st_mode) == 0o600
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"
    assert not (run / "report.json.seal-tmp").exists()
