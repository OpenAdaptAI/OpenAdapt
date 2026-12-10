"""Codex R52: a link that reaches a directory inside a sealed set (not only
its root) writes through the set, never in plaintext; ``redact-report``
holds the receipt lock for its whole transaction; an attended rejection
commits ``status="rejected"`` and its terminal report in one hold of that
lock (reentrant, so the report save inside it never deadlocks); a plaintext
run takes the same lock file beside the run as an encrypted one; a writer is
unregistered by the root it was registered under, wherever an alias points
by then; and no public card, Cloud attach or sealed-set read blocks on a
FIFO."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    offline_seal,
    receipt_record,
    sealed_maintenance,
    sealed_set,
)

from .test_execute_key_role_r48 import _plain_run  # noqa: E402
from .test_execute_key_role_r49 import _in_thread  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _key() -> str:
    from openadapt_flow import crypto

    return crypto.resolve_key(None)


def _held(run: Path):
    """A thread holding ``run``'s receipt lock until the event is set."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with receipt_record.receipt_lock(run):
            held.set()
            assert release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(10)
    return holder, release


# 1. P1: a link to a directory inside a set reaches the set, never plaintext;
# a link inside the set still refuses.


@_POSIX
@pytest.mark.parametrize("state", ["finished", "writing"])
@pytest.mark.parametrize("relative", [False, True])
def test_a_link_to_a_directory_in_the_set_writes_through_it(
    tmp_path, encrypted, state, relative
):
    run = tmp_path / "run"
    alias = tmp_path / "alias_steps"
    frame = b"\x89PNG frame"

    def attempt() -> None:
        (run / "steps").mkdir(exist_ok=True)
        alias.symlink_to(
            Path("run") / "steps" if relative else run / "steps",
            target_is_directory=True,
        )
        assert sealed_set.sealed_root(alias / "frame.png") == run.resolve()
        assert sealed_set.is_sealed_path(alias / "frame.png")
        sealed_set.write_bytes(alias / "frame.png", frame)
        assert not (run / "steps" / "frame.png").exists()  # ciphertext only
        assert sealed_set.read_bytes(alias / "frame.png") == frame

    if state == "finished":
        _encrypted_run(tmp_path, "run")
        attempt()
    else:
        with sealed_set.writing(run, "run", _key()):
            sealed_set.write_bytes(run / "report.json", b"{}")
            attempt()
    assert sealed_set.open_set(run).read_bytes("steps/frame.png") == frame


@_POSIX
def test_a_link_chain_through_an_escaping_link_in_the_set_refuses(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    outside = tmp_path / "outside"
    outside.mkdir()
    (run / "steps").symlink_to(outside, target_is_directory=True)
    alias = tmp_path / "alias_steps"
    alias.symlink_to(run / "steps", target_is_directory=True)
    for path in (run / "steps" / "frame.png", alias / "frame.png"):
        with pytest.raises(sealed_set.SealedSetError):
            sealed_set.write_bytes(path, b"\x89PNG plaintext frame")
    assert list(outside.iterdir()) == []  # not one plaintext byte outside


@_POSIX
def test_a_link_loop_above_any_set_refuses(tmp_path):
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.sealed_root(tmp_path / "a" / "x.png")


# 2. P1: redact-report holds the receipt lock for its whole transaction.


def test_redact_run_waits_for_the_receipt_lock(tmp_path):
    from openadapt_flow.report_redaction import redact_run

    run = tmp_path / "run"
    run.mkdir()
    token = "ghp_" + "a1B2c3D4e5" * 4
    (run / "report.json").write_text(
        json.dumps({"note": f"Authorization: Bearer {token}"}, indent=2)
    )
    before = (run / "report.json").read_bytes()
    holder, release = _held(run)
    outcome: list[object] = []
    redactor = threading.Thread(
        target=lambda: outcome.append(redact_run(run)), daemon=True
    )
    redactor.start()
    redactor.join(1.0)
    assert redactor.is_alive()  # waits for the Seal in flight
    assert (run / "report.json").read_bytes() == before  # nothing replaced
    assert not (run / "private").exists()
    release.set()
    holder.join(10)
    redactor.join(20)
    assert outcome and getattr(outcome[0], "changed", None) is True
    assert token not in (run / "report.json").read_text()


def test_redact_run_never_blocks_on_a_fifo_report(tmp_path):
    from openadapt_flow.report_redaction import RedactRunError, redact_run

    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs here")
    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text("{}")
    os.mkfifo(run / "report.pre-seal.json")
    outcome = _in_thread(lambda: redact_run(run), 5)
    assert outcome != "blocked"  # the FIFO is never opened under the lock
    assert not isinstance(outcome, Exception) or isinstance(outcome, RedactRunError)


# 3. P1: no signer slips between status="rejected" and the terminal report.


def test_the_receipt_lock_is_reentrant_in_one_thread(tmp_path):
    run = _plain_run(tmp_path)

    def nested() -> str:
        with receipt_record.receipt_lock(run):
            with receipt_record.receipt_lock(run / ".." / run.name):
                pass
            with receipt_record.receipt_lock(run):
                return "ok"

    assert _in_thread(nested, timeout=10) == "ok"
    # Released in full: another thread takes it at once.
    assert _in_thread(lambda: nested(), timeout=10) == "ok"


def test_a_signer_cannot_slip_between_rejection_and_terminal_report(tmp_path):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable import attended

    run = tmp_path / "run"
    RunReport(workflow_name="w", started_at="t").save(run)
    seen: list[bytes] = []
    signer_started = threading.Event()

    def sign() -> None:
        signer_started.set()
        with receipt_record.receipt_lock(run):
            seen.append((run / "report.json").read_bytes())

    signer = threading.Thread(target=sign, daemon=True)

    def cas_pending(*_args) -> None:
        # status="rejected" is committed: a signer starts right now.
        signer.start()
        assert signer_started.wait(10)
        signer.join(0.5)
        assert signer.is_alive()  # it waits for the terminal report

    checkpoints = types.SimpleNamespace(
        cas_pending=cas_pending, model_digest=lambda pending: "digest"
    )
    checkpoints.bound_to = lambda _run: checkpoints
    pending = types.SimpleNamespace(model_copy=lambda update: None)
    outcome = _in_thread(
        lambda: attended._terminate_rejected_run(run, checkpoints, pending), 20
    )
    assert isinstance(outcome, str)
    signer.join(20)
    assert seen and json.loads(seen[0])["canceled"] is True  # never the old one


# 4. P2: a plaintext run's receipt lock is one file (R53: inside the run), whatever
# each process's lock directory, TMPDIR or HOME, and without a directory lock.

_HOLD = textwrap.dedent(
    """
    import contextlib
    import sys
    from pathlib import Path
    from openadapt_flow import receipt_record, sealed_maintenance

    if sys.argv[2] == "windows":  # no POSIX directory lock here either
        sealed_maintenance._root_directory_lock = (
            lambda root, deadline: contextlib.nullcontext()
        )
    with receipt_record.receipt_lock(Path(sys.argv[1])):
        print("held", flush=True)
        sys.stdin.readline()
    """
)


@_POSIX
@pytest.mark.parametrize("directory_lock", ["posix", "windows"])
def test_two_environments_take_one_plaintext_receipt_lock(
    tmp_path, monkeypatch, directory_lock
):
    import tempfile

    run = _plain_run(tmp_path)
    places = {}
    for side in ("service", "cli"):
        for what in ("locks", "tmp", "home"):
            places[side, what] = tmp_path / side / what
            if what != "locks":  # made private by the lock code itself
                places[side, what].mkdir(parents=True)
    env = {
        **os.environ,
        "OPENADAPT_SEALED_LOCK_DIR": str(places["service", "locks"]),
        "TMPDIR": str(places["service", "tmp"]),
        "HOME": str(places["service", "home"]),
    }
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(offline_seal.__file__).parents[1]), env.get("PYTHONPATH", "")]
    )
    if directory_lock == "windows":
        # What Windows has: no POSIX directory lock on the run.
        monkeypatch.setattr(
            sealed_maintenance,
            "_root_directory_lock",
            lambda root, deadline: contextlib.nullcontext(),
        )
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(run), directory_lock],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "held\n"
        monkeypatch.setenv("OPENADAPT_SEALED_LOCK_DIR", str(places["cli", "locks"]))
        monkeypatch.setenv("TMPDIR", str(places["cli", "tmp"]))
        monkeypatch.setenv("HOME", str(places["cli", "home"]))
        monkeypatch.setattr(tempfile, "tempdir", None)
        blocked = _in_thread(
            lambda: receipt_record.receipt_lock(run).__enter__(), timeout=1.5
        )
        assert blocked == "blocked"  # the service's lock, though nothing is shared
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(20) == 0
        with receipt_record.receipt_lock(run):
            pass
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
    # R53: a plaintext run's lock is inside it (only the run need be writable).
    assert (run / receipt_record.LOCK_FILE).is_file()
    assert not (run.parent / f".{run.name}.receipt.lock").exists()


# 5. P2: retargeting an alias mid-write leaves no stale writer registered.


@_POSIX
def test_a_retargeted_alias_unregisters_the_original_writer(tmp_path, encrypted):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    with contextlib.suppress(Exception):  # the finalize may refuse: moved
        with sealed_set.writing(alias, "run", _key()) as writer:
            assert sealed_set.active_writer(first) is writer
            alias.unlink()
            alias.symlink_to(second, target_is_directory=True)
    assert sealed_set.active_writer(first) is None
    assert sealed_set.active_writer(second) is None
    assert writer not in sealed_set._WRITERS.values()


# 6. P2: neither a public card nor a Cloud attach blocks on a FIFO.

_FIFO = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")


@_FIFO
@pytest.mark.parametrize("name", ["run-summary.json", "receipt.json"])
def test_the_run_summary_read_never_blocks_on_a_fifo(tmp_path, name):
    from openadapt_flow.receipt import read_run_summary

    run = tmp_path / "run"
    run.mkdir()
    os.mkfifo(run / name)
    assert _in_thread(lambda: read_run_summary(run), 5) is None


@_FIFO
def test_a_public_card_under_the_lock_never_blocks_on_a_fifo(tmp_path):
    run = _plain_run(tmp_path)
    os.mkfifo(run / "run-summary.json")

    def card() -> object:
        with receipt_record.receipt_lock(run):
            from openadapt_flow.receipt import read_run_summary

            return read_run_summary(run)

    assert _in_thread(card, 5) is None


@_FIFO
def test_a_cloud_attach_never_blocks_on_a_fifo_report(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    os.mkfifo(run / "report.json")
    outcome = _in_thread(
        lambda: cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1"), 5
    )
    assert isinstance(outcome, OSError)
    result = _in_thread(
        lambda: cloud_seal.attach_from_cloud(
            run,
            execution_id="e1",
            env={"OPENADAPT_EXECUTE_API_KEY": "k"},
            transport=lambda *a, **k: None,
        ),
        5,
    )
    assert getattr(result, "code", None) == "report_unreadable"


def test_a_cloud_attach_keeps_the_prior_report_bytes(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    original = json.dumps({"execution_outcome": "VERIFIED"}).encode()
    (run / "report.json").write_bytes(original)
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert (run / "report.pre-seal.json").read_bytes() == original
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"


# 7. P2: no sealed-set read, writer or finished set, blocks on a FIFO at a
# ciphertext entry.


@_FIFO
def test_a_ciphertext_fifo_never_blocks_a_writer_read(tmp_path, encrypted):
    run = tmp_path / "run"
    with pytest.raises(sealed_set.SealedSetError):
        with sealed_set.writing(run, "run", _key()) as writer:
            sealed_set.write_bytes(run / "report.json", b'{"a": 1}')
            physical = run / sealed_set._physical(
                "report.json", writer._codecs["report.json"]
            )
            physical.unlink()
            os.mkfifo(physical)
            assert isinstance(
                _in_thread(lambda: writer.read_bytes("report.json"), 5), OSError
            )
            outcome = _in_thread(lambda: receipt_record.report_bytes_or_refuse(run), 5)
            assert outcome != "blocked" and isinstance(outcome, Exception)

            def locked() -> object:
                with receipt_record.receipt_lock(run):
                    return receipt_record.report_bytes_or_refuse(run)

            assert isinstance(_in_thread(locked, 5), Exception)
            raise sealed_set.SealedSetError("checked")


@_FIFO
def test_a_ciphertext_fifo_never_blocks_a_finished_set_read(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    opened = sealed_set.open_set(run)
    physical = run / sealed_set._physical("report.json", opened.codec("report.json"))
    physical.unlink()
    os.mkfifo(physical)
    assert isinstance(_in_thread(lambda: opened.read_bytes("report.json"), 5), OSError)
    assert isinstance(
        _in_thread(lambda: sealed_set.read_bytes(run / "report.json"), 5), Exception
    )


def test_every_remaining_run_report_writer_takes_the_receipt_lock():
    """The audit's direct writers of a signable ``report.json`` (a hook run,
    a transaction phase) and the dispatch's clearing of an earlier one."""
    import inspect

    from openadapt_flow import report_redaction
    from openadapt_flow.execute import dispatch
    from openadapt_flow.hooks import engine as hooks_engine
    from openadapt_flow.txplan import engine as txplan_engine

    # R53: each writes through the physical run the lock pinned.
    for module in (hooks_engine, txplan_engine, dispatch):
        assert "with receipt_lock(run_dir) as pinned:" in inspect.getsource(module)
    assert "with receipt_lock(run) as pinned:" in inspect.getsource(report_redaction)
