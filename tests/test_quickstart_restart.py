"""Act 3 on MockMed: the batch, the hard stop after note 1, the restart.

These tests stand in for the browser runs; the real run is covered by
``test_real_quickstart`` (opt in with ``OPENADAPT_REAL_QUICKSTART=1``).
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from openadapt.quickstart import restart
from openadapt.quickstart.restart import (
    RESTART_NOTES,
    BatchWorker,
    NoteRun,
    crash_and_restart,
    ledger_key,
)


def _run(run_dir: Path, index: int, note: str, **overrides) -> NoteRun:
    run = NoteRun(
        index=index,
        note=note,
        run_dir=run_dir,
        execution_outcome="VERIFIED",
        transaction_outcome="VERIFIED",
        checked=True,
        skipped=False,
        ledger_outcome="VERIFIED",
        actions=6,
        model_calls=0,
        seconds=1.0,
    )
    return replace(run, **overrides)


class FakeWorker:
    def __init__(self, events):
        self.events = events

    def first_note(self, jobs, bundle_dir, ledger_path):
        index, note, _url, run_dir, key = jobs[0]
        self.events.append(("worker", index, key, ledger_path))
        return _run(Path(run_dir), index, note)

    def kill(self):
        self.events.append(("kill",))
        return True

    def close(self):
        self.events.append(("close",))


def _serve(urls):
    def serve():
        url = f"http://127.0.0.1:{9000 + len(urls)}/"
        urls.append(url)
        return url, None, lambda: urls.append(f"stopped {url}")

    return serve


def test_the_restart_reuses_the_ledger_after_the_worker_is_killed(
    tmp_path, monkeypatch
):
    events: list = []
    seen_ledgers: set[Path] = set()

    def run_note(*, base_url, run_dir, index, note, ledger_path, key, **_kw):
        seen_ledgers.add(ledger_path)
        events.append(("here", index, key))
        # The engine's ledger decides: note 1's key is already reserved.
        if index == 1:
            return _run(run_dir, index, note, skipped=True, checked=False, actions=0)
        return _run(run_dir, index, note)

    monkeypatch.setattr(restart, "run_note", run_note)
    monkeypatch.setattr(restart, "note_count", lambda url, note: 1)
    root = tmp_path / "qs"
    urls: list[str] = []
    facts = crash_and_restart(
        root=root,
        workflow=object(),
        bundle_dir=root / "bundle",
        visible=False,
        worker=FakeWorker(events),
        serve=_serve(urls),
    )
    ledger = root / "restart" / "ledger" / "writes.sqlite"
    assert events == [
        ("worker", 1, ledger_key("qs", 1), ledger),
        ("kill",),
        ("here", 1, ledger_key("qs", 1)),
        ("here", 2, ledger_key("qs", 2)),
        ("close",),
    ]
    assert seen_ledgers == {ledger}
    assert facts.held and facts.copies == [1, 1]
    assert facts.notes == list(RESTART_NOTES)
    # Each note had its own database, and both were stopped afterwards.
    assert sum(1 for url in urls if url.startswith("stopped")) == 2


def test_a_duplicate_in_the_database_is_not_held(tmp_path, monkeypatch):
    monkeypatch.setattr(
        restart,
        "run_note",
        lambda **kw: (
            _run(kw["run_dir"], kw["index"], kw["note"], skipped=True)
            if kw["index"] == 1
            else _run(kw["run_dir"], kw["index"], kw["note"])
        ),
    )
    counts = iter([2, 1])
    monkeypatch.setattr(restart, "note_count", lambda url, note: next(counts))
    facts = crash_and_restart(
        root=tmp_path / "qs",
        workflow=object(),
        bundle_dir=tmp_path,
        visible=False,
        worker=FakeWorker([]),
        serve=_serve([]),
    )
    assert facts.copies == [2, 1]
    assert not facts.held


def test_no_worker_means_the_act_is_skipped(tmp_path):
    facts = crash_and_restart(
        root=tmp_path,
        workflow=object(),
        bundle_dir=tmp_path,
        visible=False,
        worker=None,
        serve=_serve([]),
    )
    assert facts.error and not facts.held and not facts.before


def _sleeper(conn, visible, browser=""):  # pragma: no cover - child process
    os.setpgrp()
    conn.send(("ready",))
    conn.recv()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_kill_stops_the_worker_with_sigkill(monkeypatch):
    monkeypatch.setattr(restart, "_worker_main", _sleeper)
    worker = BatchWorker(visible=False)
    try:
        assert worker._recv(30)[0] == "ready"
        assert worker.kill() is True
        assert worker.process.exitcode == -signal.SIGKILL
    finally:
        worker.close()
    assert multiprocessing.active_children() == [] or not worker.process.is_alive()


def test_saved_once_needs_the_skip_not_just_one_record_each():
    """MockMed drops a resend whose key it already has, so [1, 1] alone can't
    show "appears once": the line needs note 1 skipped with no actions."""

    from openadapt.quickstart.restart import RestartFacts
    from openadapt.quickstart.restart_view import copies_line

    here = Path("run")
    resent = RestartFacts(notes=list(RESTART_NOTES), ledger=Path("ledger"))
    resent.killed = True
    resent.before = [_run(here, 1, RESTART_NOTES[0])]
    # The restart ran note 1 again (6 actions) instead of skipping it.
    resent.after = [
        _run(here, 1, RESTART_NOTES[0]),
        _run(here, 2, RESTART_NOTES[1]),
    ]
    resent.copies = [1, 1]
    assert not resent.held
    assert "appears once" not in copies_line(resent)
    assert copies_line(resent) == "note 1: 1 encounter, note 2: 1 encounter"

    held = replace(
        resent,
        after=[
            _run(here, 1, RESTART_NOTES[0], skipped=True, actions=0),
            _run(here, 2, RESTART_NOTES[1]),
        ],
    )
    assert held.held
    assert copies_line(held).startswith("each note appears once (")
