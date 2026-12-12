"""Codex R55: a durable resume stays unsigned behind a settlement barrier
until its pause is consumed and its ledger projection (or the fail-closed
correction) is bound; a pause record is read as a regular file only, never
through a link; the receipt lock finds a held run by the name given before
resolving it; a hold binds sealed or plaintext once, at acquisition; durable
state changes and report-write accounting follow the directory held, never
its name; a drive-relative Windows path finds its sealed ancestor; Windows
staging is owner-only from its first byte; a volume-root set's run lock is
outside it; anchoring holds the receipt lock against redaction; the
no-hard-link fallback never overwrites; and an interrupted Cloud backup is
checked against the original it should hold."""

from __future__ import annotations

import errno
import json
import ntpath
import os
import shutil
import sys
import threading
import types
from pathlib import Path, PureWindowsPath

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    offline_seal,
    private_file,
    receipt_record,
    report_writes,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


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


def _settlement_code(run: Path) -> str:
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.settled_pause(run)
    return refused.value.code


def _durable(run: Path, admitted):  # type: ignore[no-untyped-def]
    """A durable run's terminal commit (``DurableRun.complete``) for the
    pause ``admitted``, over ``run``'s checkpoint store."""
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore
    from openadapt_flow.runtime.durable.controller import DurableRun

    store = CheckpointStore(run)
    state = types.SimpleNamespace(
        store=store, _active_pause_digest=store.model_digest(admitted)
    )
    return types.MethodType(DurableRun.complete, state)


def _status(run: Path) -> object:
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    pending = CheckpointStore(run).read_pending()
    return None if pending is None else pending.status


# 1. P1: a failed terminal commit or an unsettled projection is never signed.


def test_a_failed_terminal_commit_leaves_the_run_unsigned(tmp_path, home):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.approval import StateDiverged
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    admitted = _pending("continuing")
    store = CheckpointStore(run)
    store.write_pending(admitted)
    resumed = RunReport.model_validate({**REPORT, "workflow_name": "resumed"})
    candidate = resumed.save(run, filename=receipt_record.TERMINAL_CANDIDATE)
    store.clear_pending()  # the admitted pause is missing at completion
    with pytest.raises(StateDiverged, match="disappeared"):
        receipt_record.publish_resumed_report(
            run,
            candidate,
            _durable(run, admitted),
            attempt="a1",
            report_sha256=receipt_record._sha256_tag(candidate.read_bytes()),
        )
    # Promotion installed report.json and removed the candidate, yet the
    # commit failed: the barrier still refuses every signer.
    assert not candidate.exists()
    assert json.loads((run / "report.json").read_text())["workflow_name"] == "resumed"
    assert _settlement_code(run) == "settlement_pending"
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")


def test_an_encrypted_settlement_barrier_refuses(tmp_path, home, encrypted):
    run = _encrypted_run(tmp_path, "run")
    digest = receipt_record._sha256_tag(sealed_set.read_bytes(run / "report.json"))
    sealed_set.write_bytes(run / receipt_record.SETTLEMENT_BARRIER, b"{}\n")
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")
    with pytest.raises(receipt_record.ReceiptRecordError, match="settlement_mismatch"):
        receipt_record.settle_resumed_report(run, report_sha256=digest, attempt="a1")
    with receipt_record.receipt_lock(run) as pinned:
        barrier = receipt_record._barrier(pinned, "a1", digest)
        receipt_record.publish_file(pinned / receipt_record.SETTLEMENT_BARRIER, barrier)
    assert _refusals(run, home) == ("settlement_pending", "settlement_pending")
    with pytest.raises(receipt_record.ReceiptRecordError, match="settlement_mismatch"):
        receipt_record.settle_resumed_report(run, report_sha256=digest, attempt="a2")
    receipt_record.settle_resumed_report(run, report_sha256=digest, attempt="a1")
    assert not sealed_set.is_file(run / receipt_record.SETTLEMENT_BARRIER)


def test_settlement_refuses_until_the_failed_projection_is_corrected(tmp_path):
    from openadapt_flow import sealed_set as _sealed
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable import resume
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore
    from openadapt_flow.runtime.replayer import Replayer

    from .test_durable_runtime import (
        FakeBackend,
        FakeSoRVerifier,
        _dirs,
        _resume_after_proven_no_input,
        _ResumeProjectionFailingLedger,
        _retry_approval,
        _three_step_workflow,
        _vision_ok,
    )

    seen: list[tuple[str, str]] = []

    class Observing(_ResumeProjectionFailingLedger):  # type: ignore[misc]
        def record_outcome(self, key, outcome, *, run_id):  # type: ignore[no-untyped-def]
            if _sealed.is_file(run_dir / receipt_record.SETTLEMENT_BARRIER):
                report = RunReport.model_validate_json(
                    _sealed.read_text(run_dir / "report.json")
                )
                seen.append((_settlement_code(run_dir), report.execution_outcome))
            return super().record_outcome(key, outcome, run_id=run_id)

    ledger = Observing(tmp_path / "ledger.sqlite")
    verifier = FakeSoRVerifier()
    verifier.refute.add((("step", "s2"),))
    workflow = _three_step_workflow(with_effects=True)
    bundle, run_dir = _dirs(tmp_path)
    workflow.save(bundle)
    _resume_after_proven_no_input(
        workflow,
        bundle,
        run_dir,
        FakeBackend(),
        verifier,
        params={"who": "alice"},
        ledger=ledger,
        key="durable-projection-key",
    )
    verifier.refute.clear()
    resumed = resume(
        run_dir,
        Replayer(
            FakeBackend(),
            vision=_vision_ok(),
            effect_verifier=verifier,
            idempotency_ledger=ledger,
            poll_interval_s=0.01,
        ),
        approval=_retry_approval(bundle),
    )
    # During the projection report.json still said COMPLETED_UNVERIFIED (or
    # another pre-correction outcome): settlement refused it.
    assert seen and all(code == "settlement_pending" for code, _ in seen)
    assert all(outcome != "FAILED" for _, outcome in seen)
    # Once the corrected FAILED report is published and bound, it settles.
    assert resumed.execution_outcome == "FAILED"
    assert not _sealed.is_file(run_dir / receipt_record.SETTLEMENT_BARRIER)
    assert receipt_record.settled_pause(run_dir) is None
    assert CheckpointStore(run_dir).read_pending() is None
    persisted = RunReport.model_validate_json(
        _sealed.read_text(run_dir / "report.json")
    )
    assert persisted.execution_outcome == "FAILED"


# 2. P1: a pause record is read as a regular file only, never through a link.


@_POSIX
def test_a_live_link_to_a_rejected_pause_is_unknown(tmp_path, home):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    (run / "report.json").write_text(json.dumps({**REPORT, "canceled": True}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    written = CheckpointStore(elsewhere).write_pending(_pending("rejected"))
    # Followed, it is a valid rejected record a canceled report would pass.
    assert CheckpointStore(elsewhere).read_pending().status == "rejected"
    (run / written.name).symlink_to(written)
    assert _settlement_code(run) == "settlement_unknown"
    assert _refusals(run, home) == ("settlement_unknown", "settlement_unknown")


@_POSIX
@pytest.mark.parametrize(
    "name", ["pending_escalation.json", "pending_escalation.json.enc"]
)
def test_a_fifo_at_either_pause_name_is_unknown(tmp_path, name):
    run = _plain_run(tmp_path)
    os.mkfifo(run / name)
    assert _settlement_code(run) == "settlement_unknown"  # and never blocks


# 3. P1: reentry finds the held run by the name given, before resolving it.


@_POSIX
def test_reentry_through_a_held_name_turned_link_refuses(tmp_path):
    from openadapt_flow.sealed_maintenance import MaintenanceError

    run = _plain_run(tmp_path)
    sibling = _plain_run(tmp_path, "sibling")
    entered: list[Path] = []
    with pytest.raises(MaintenanceError, match="source_directory_replaced"):
        with receipt_record.receipt_lock(run) as pinned:
            os.rename(run, tmp_path / "run-moved")
            run.symlink_to(sibling, target_is_directory=True)
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                with receipt_record.receipt_lock(pinned) as inner:
                    entered.append(inner)
            assert refused.value.code == "run_replaced"
    assert entered == []  # never the sibling
    assert sorted(os.listdir(sibling)) == ["report.json"]  # no lock taken there


@_POSIX
def test_reentry_by_the_original_name_through_a_linked_parent_refuses(tmp_path):
    from openadapt_flow.sealed_maintenance import MaintenanceError

    run = _plain_run(tmp_path)
    sibling = _plain_run(tmp_path, "sibling")
    via = tmp_path / "via"
    via.symlink_to(tmp_path, target_is_directory=True)
    given = via / "run"  # the original name, through a linked parent
    entered: list[Path] = []
    with pytest.raises(MaintenanceError, match="source_directory_replaced"):
        with receipt_record.receipt_lock(given):
            os.rename(run, tmp_path / "run-moved")
            run.symlink_to(sibling, target_is_directory=True)
            with pytest.raises(receipt_record.ReceiptRecordError) as refused:
                with receipt_record.receipt_lock(given) as inner:
                    entered.append(inner)
            assert refused.value.code == "run_replaced"
    assert entered == []
    assert sorted(os.listdir(sibling)) == ["report.json"]


def test_reentry_by_the_pinned_name_yields_the_outer_hold(tmp_path):
    run = _plain_run(tmp_path)
    with receipt_record.receipt_lock(run) as pinned:
        with receipt_record.receipt_lock(pinned) as inner:
            assert inner is pinned


# 4. P1: sealed or plaintext is bound once, at acquisition.


@_POSIX
def test_a_name_switched_to_plaintext_never_gets_plaintext(
    tmp_path, encrypted, monkeypatch
):
    run = _encrypted_run(tmp_path, "run")
    moved = tmp_path / "run-moved"
    real_held = receipt_record.held_directory

    def held_then_switch(path: Path):  # type: ignore[no-untyped-def]
        handle = real_held(path)
        if not moved.exists():
            os.rename(run, moved)
            run.mkdir()  # a plaintext directory at the sealed run's name
        return handle

    with receipt_record.receipt_lock(run) as pinned:
        monkeypatch.setattr(receipt_record, "held_directory", held_then_switch)
        monkeypatch.setattr(_receipt_run_dir, "held_directory", held_then_switch)
        with pytest.raises((receipt_record.ReceiptRecordError, PermissionError)):
            receipt_record.publish_file(pinned / "receipt.private.json", b"secret")
        monkeypatch.undo()
    assert not (moved / "receipt.private.json").exists()  # never in plaintext
    assert os.listdir(run) == []  # nor in the plaintext directory


def test_the_hold_records_its_mode(tmp_path, encrypted):
    sealed = _encrypted_run(tmp_path, "sealed")
    plain = _plain_run(tmp_path)
    with receipt_record.receipt_lock(sealed) as pinned:
        assert receipt_record.held_sealed(pinned) is True
    with receipt_record.receipt_lock(plain) as pinned:
        assert receipt_record.held_sealed(pinned) is False


# 5. P1: durable state and report-write accounting follow the run held.


def _replace_with_copy(run: Path) -> Path:
    """Rename ``run`` away and put a copy (same pause, same report) at its
    name; give where the original went."""
    moved = run.with_name(run.name + "-moved")
    os.rename(run, moved)
    shutil.copytree(moved, run, symlinks=True)
    return moved


@_POSIX
def test_an_attended_rejection_never_commits_in_a_replacement(tmp_path, monkeypatch):
    from openadapt_flow.runtime.durable import attended
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    pending = _pending("pending")
    CheckpointStore(run).write_pending(pending)
    real_bound = CheckpointStore.bound_to
    moved: list[Path] = []

    def bound_then_replaced(self, run_dir):  # type: ignore[no-untyped-def]
        store = real_bound(self, run_dir)
        moved.append(_replace_with_copy(run))
        return store

    monkeypatch.setattr(CheckpointStore, "bound_to", bound_then_replaced)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        attended._terminate_rejected_run(run, CheckpointStore(run), pending)
    monkeypatch.undo()
    assert refused.value.code == "run_replaced"
    assert _status(run) == "pending"  # the replacement: untouched
    assert _status(moved[0]) == "pending"  # nothing committed by a stale name


@_POSIX
def test_a_resume_never_completes_in_a_replacement(tmp_path, monkeypatch):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    admitted = _pending("continuing")
    CheckpointStore(run).write_pending(admitted)
    resumed = RunReport.model_validate({**REPORT, "workflow_name": "resumed"})
    candidate = resumed.save(run, filename=receipt_record.TERMINAL_CANDIDATE)
    complete = _durable(run, admitted)  # the controller's store: by name
    real_save = receipt_record.save_report_bytes
    moved: list[Path] = []

    def promote_then_replaced(pinned: Path, path: Path, data: bytes) -> None:
        real_save(pinned, path, data)  # report.json installed (R58: as bytes)
        moved.append(_replace_with_copy(run))

    monkeypatch.setattr(receipt_record, "save_report_bytes", promote_then_replaced)
    monkeypatch.setattr(_receipt_run_dir, "save_report_bytes", promote_then_replaced)
    with pytest.raises(receipt_record.ReceiptRecordError) as refused:
        receipt_record.publish_resumed_report(
            run,
            candidate,
            complete,
            attempt="a1",
            report_sha256=receipt_record._sha256_tag(candidate.read_bytes()),
        )
    monkeypatch.undo()
    assert refused.value.code == "run_replaced"
    assert _status(run) == "continuing"  # the replacement's pause: kept
    assert _status(moved[0]) == "continuing"


def test_a_complete_in_the_pinned_run_consumes_its_pause(tmp_path):
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run = _plain_run(tmp_path)
    admitted = _pending("continuing")
    CheckpointStore(run).write_pending(admitted)
    with receipt_record.receipt_lock(run) as pinned:
        _durable(run, admitted)(pinned)
    assert _status(run) is None


def test_a_new_directory_at_the_old_name_is_not_written_here(tmp_path):
    from openadapt_flow.ir import RunReport

    run = tmp_path / "run"
    with report_writes.invocation():
        RunReport.model_validate(REPORT).save(run)
        raw = (run / "report.json").read_bytes()
        assert report_writes.written_here(run, raw)
        moved = tmp_path / "run-moved"
        os.rename(run, moved)
        run.mkdir()
        (run / "report.json").write_bytes(raw)  # the same bytes, another folder
        assert not report_writes.written_here(run, raw)
        assert report_writes.written_here(moved, raw)  # the folder written


# 6. P1: a drive-relative Windows path finds its sealed ancestor.


def _windows_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sealed_set``'s view of a Windows host: cwd ``C:\\work``, drive D's
    own current directory ``D:\\bundle\\subdir``, a sealed set at
    ``D:\\bundle``, nothing else on disk."""
    header = ntpath.join("D:\\bundle", sealed_set.HEADER)
    drive_cwd = {"D:": "D:\\bundle\\subdir"}

    def missing(path: object, *args: object, **kwargs: object) -> object:
        raise FileNotFoundError(path)

    fake_path = types.SimpleNamespace(
        isabs=ntpath.isabs,
        join=ntpath.join,
        dirname=ntpath.dirname,
        splitdrive=ntpath.splitdrive,
        realpath=lambda p: drive_cwd.get(os.fspath(p), os.fspath(p)),
        isfile=lambda p: os.fspath(p) == header,
        samestat=os.path.samestat,
    )
    fake_os = types.SimpleNamespace(
        path=fake_path,
        fspath=os.fspath,
        pardir="..",
        getcwd=lambda: "C:\\work",
        lstat=missing,
        stat=missing,
        readlink=missing,
    )
    monkeypatch.setattr(sealed_set, "os", fake_os)
    monkeypatch.setattr(sealed_set, "PurePath", PureWindowsPath)


def test_a_drive_relative_path_finds_its_sealed_ancestor(monkeypatch):
    _windows_model(monkeypatch)
    absolute = sealed_set._locate("D:\\bundle\\subdir\\report.json")
    relative = sealed_set._locate("D:report.json")
    monkeypatch.undo()
    assert absolute == ("D:\\bundle", "subdir/report.json")
    assert relative == ("D:\\bundle", "subdir/report.json")


# 7. P1: Windows staging is owner-only before its first byte.


def test_windows_staging_builds_the_private_dacl_before_any_byte(tmp_path, monkeypatch):
    events: list[str] = []
    attributes = object()

    def private_attributes() -> object:
        assert os.listdir(tmp_path) == []  # nothing made yet
        events.append("dacl")
        return attributes

    def create_new(path: str, given: object) -> int:
        assert given is attributes
        assert not os.path.exists(path)
        events.append("create")
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    real_fdopen = os.fdopen

    def fdopen(fd: int, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        events.append("write")
        return real_fdopen(fd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(
        private_file, "_private_security_attributes", private_attributes
    )
    monkeypatch.setattr(private_file, "_create_new_windows", create_new)
    monkeypatch.setattr(os, "fdopen", fdopen)
    assert private_file.write_private_atomically(tmp_path, "b.json", b"{}")
    monkeypatch.undo()
    assert events == ["dacl", "create", "write"]
    assert (tmp_path / "b.json").read_bytes() == b"{}"


def test_windows_staging_without_a_private_dacl_makes_nothing(tmp_path, monkeypatch):
    created: list[str] = []

    def no_dacl() -> object:
        raise private_file.PrivateFileError(errno.EACCES, "no owner-only DACL")

    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(private_file, "_private_security_attributes", no_dacl)
    monkeypatch.setattr(
        private_file, "_create_new_windows", lambda path, _a: created.append(path)
    )
    with pytest.raises(private_file.PrivateFileError):
        private_file.write_private_atomically(tmp_path, "b.json", b"secret")
    monkeypatch.undo()
    assert created == [] and os.listdir(tmp_path) == []


def test_a_windows_dacl_that_cannot_be_built_is_a_private_file_error(monkeypatch):
    # Off Windows the Win32 modules are missing: building the descriptor
    # fails, and it fails closed as PrivateFileError (an OSError).
    if sys.platform == "win32":
        pytest.skip("the Win32 modules are present")
    with pytest.raises(private_file.PrivateFileError):
        private_file._private_security_attributes()


# 8. P2: a volume-root sealed set's run lock is outside it.


def test_a_root_sealed_set_refuses_a_lock_inside_it(tmp_path, monkeypatch):
    from openadapt_flow import sealed_maintenance

    monkeypatch.setattr(
        sealed_maintenance, "_outermost_enclosing_set", lambda _real: Path("/")
    )
    with pytest.raises(sealed_set.SealedSetError):
        sealed_maintenance.run_lock_path(tmp_path / "nested-run", "receipt")


def test_a_drive_root_sealed_set_refuses_any_lock(tmp_path, monkeypatch):
    # R56: no lock under a process's own temporary directory (two processes
    # with different TMP would take two); a drive-root set refuses.
    from openadapt_flow import sealed_maintenance

    run = tmp_path / "nested-run"
    run.mkdir()
    real = Path(os.path.realpath(run))
    outer = PureWindowsPath("D:\\")
    assert outer.parent == outer
    monkeypatch.setattr(
        sealed_maintenance,
        "_outermost_enclosing_set",
        lambda found: outer if found == real else None,
    )
    with pytest.raises(sealed_set.SealedSetError):
        sealed_maintenance.run_lock_path(run, "receipt")
    assert os.listdir(tmp_path) == ["nested-run"]


# 9. P2: anchoring holds the receipt lock against redaction.


def _anchor_setup(tmp_path: Path):  # type: ignore[no-untyped-def]
    from .test_seal_anchor import FakeRekor, _sealed

    run, signer, _registry = _sealed(tmp_path)
    return run, signer, FakeRekor()


def test_redaction_waits_for_and_then_refuses_a_pending_anchor(tmp_path, monkeypatch):
    from openadapt_flow import seal_anchor
    from openadapt_flow.report_redaction import RedactRunError, redact_run

    run, signer, rekor = _anchor_setup(tmp_path)
    original = (run / "report.json").read_bytes()
    outcome: list[object] = []
    worker: list[threading.Thread] = []
    real_prepare = seal_anchor._prepare_anchor

    def prepare_while_redacting(*args, **kwargs):  # type: ignore[no-untyped-def]
        def redact() -> None:
            try:
                outcome.append(redact_run(run))
            except Exception as exc:  # recorded for the assertions
                outcome.append(exc)

        thread = threading.Thread(target=redact, daemon=True)
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()  # blocked on the receipt lock the anchor holds
        worker.append(thread)
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(seal_anchor, "_prepare_anchor", prepare_while_redacting)
    anchor = seal_anchor.anchor_seal(
        run / offline_seal.SEAL_FILE,
        signer,
        log_keys=[rekor.log],
        submit=rekor.submit,
        env={},
    )
    worker[0].join(10)
    assert "entry" in anchor
    assert len(outcome) == 1 and isinstance(outcome[0], RedactRunError)
    assert "anchor" in str(outcome[0])
    assert (run / "report.json").read_bytes() == original  # never archived


def test_an_anchor_is_never_published_over_a_changed_run(tmp_path):
    from openadapt_flow import seal_anchor

    run, signer, rekor = _anchor_setup(tmp_path)
    out = seal_anchor.anchor_path(run / offline_seal.SEAL_FILE)

    def submit_while_rewritten(*args):  # type: ignore[no-untyped-def]
        out.unlink()  # the pending anchor is gone (a rewrite of the run)
        return rekor.submit(*args)

    with pytest.raises(seal_anchor.AnchorError) as refused:
        seal_anchor.anchor_seal(
            run / offline_seal.SEAL_FILE,
            signer,
            log_keys=[rekor.log],
            submit=submit_while_rewritten,
            env={},
        )
    assert refused.value.code == "anchor_changed"
    assert not out.exists()  # no proof published


# 10. P2: without hard links, a backup is kept by a rename that never replaces.


@_POSIX
def test_the_no_replace_rename_refuses_an_existing_file(tmp_path):
    (tmp_path / "staged").write_bytes(b"new")
    (tmp_path / "backup").write_bytes(b"complete")
    with pytest.raises(FileExistsError):
        private_file.rename_no_replace(
            os.fspath(tmp_path / "staged"), os.fspath(tmp_path / "backup")
        )
    handle = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(FileExistsError):
            private_file.rename_no_replace("staged", "backup", dir_fd=handle)
        private_file.rename_no_replace("staged", "fresh", dir_fd=handle)
    finally:
        os.close(handle)
    assert (tmp_path / "backup").read_bytes() == b"complete"
    assert (tmp_path / "fresh").read_bytes() == b"new"


@_POSIX
def test_no_links_and_no_atomic_rename_fails_closed(tmp_path, monkeypatch):
    replaced: list[object] = []

    def no_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EPERM, "no hard links on this file system")

    def no_rename(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, "no atomic no-replace rename here")

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(private_file, "rename_no_replace", no_rename)
    monkeypatch.setattr(os, "replace", lambda *a, **k: replaced.append(a))
    with pytest.raises(OSError):
        private_file.write_private_atomically(
            tmp_path, "report.pre-seal.json", b"{}", overwrite=False
        )
    monkeypatch.undo()
    assert replaced == []
    assert os.listdir(tmp_path) == []  # no backup, no staged file left


@_POSIX
def test_no_links_keeps_a_backup_restored_meanwhile(tmp_path, monkeypatch):
    def no_links(*_args: object, **_kwargs: object) -> None:
        # A backup restored between the failed link and the fallback.
        (tmp_path / "report.pre-seal.json").write_bytes(b"complete")
        raise OSError(errno.EPERM, "no hard links on this file system")

    monkeypatch.setattr(os, "link", no_links)
    assert not private_file.write_private_atomically(
        tmp_path, "report.pre-seal.json", b"other", overwrite=False
    )
    monkeypatch.undo()
    assert (tmp_path / "report.pre-seal.json").read_bytes() == b"complete"
    assert os.listdir(tmp_path) == ["report.pre-seal.json"]


# 11. P2: an older attach's backup is checked against the original.


def _verified_run(tmp_path: Path) -> tuple[Path, bytes]:
    run = tmp_path / "run"
    run.mkdir()
    original = json.dumps({"execution_outcome": "VERIFIED", "run_id": "r"}).encode()
    (run / "report.json").write_bytes(original)
    return run, original


def test_a_truncated_older_backup_is_replaced_whole(tmp_path):
    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)
    (run / "report.pre-seal.json").write_bytes(original[:5])
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"


def test_an_identical_older_backup_is_kept(tmp_path):
    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)
    (run / "report.pre-seal.json").write_bytes(original)
    before = os.stat(run / "report.pre-seal.json").st_ino
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original
    assert os.stat(run / "report.pre-seal.json").st_ino == before


def test_a_distinct_older_backup_refuses_the_attach(tmp_path):
    from openadapt_flow import cloud_seal

    run, original = _verified_run(tmp_path)
    other = json.dumps({"execution_outcome": "VERIFIED", "run_id": "other"}).encode()
    (run / "report.pre-seal.json").write_bytes(other)
    with pytest.raises(cloud_seal.CloudSealError) as refused:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert refused.value.code == "backup_mismatch"
    assert (run / "report.pre-seal.json").read_bytes() == other
    assert (run / "report.json").read_bytes() == original  # not attached
