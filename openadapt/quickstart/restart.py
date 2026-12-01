"""Act 3 on MockMed: stop the runner partway through a batch, then restart it.

A batch of two new notes runs in a separate worker process. Each note's run
goes through the same governed path as Act 2 (the Standard run gate, the
record check against the app's database) and, in addition, through the
engine's at-most-once write ledger (``IdempotencyLedger``, kept on disk in the
output folder): the replayer reserves the note's key in the ledger before its
first action and records the outcome after the record check.

When note 1's run has returned, the worker is stopped with ``SIGKILL``
before it starts note 2. The batch then starts again in this process with the
same ledger. The replayer finds note 1's key already reserved and does not run
it (``idempotent_replay``); note 2 runs and saves. Last, each note's database
is read out of band and the note is counted there.

Each note has its own copy of the clinic's database, as each run in Act 2
does: the tutorial program writes one logical record per patient, so two
notes can't both be checked in one database. Every number shown comes from
the run reports, the ledger and the databases; nothing is scripted output.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import os
import signal
import time
from dataclasses import asdict, dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from openadapt.quickstart.engine import RUN_NOTES

#: The batch: two new notes, not ones Act 2 used.
RESTART_NOTES = RUN_NOTES[2:4]

#: How long the worker may take to get ready, and to run note 1.
READY_TIMEOUT_S = 120.0
RUN_TIMEOUT_S = 60.0

#: Where Act 3 writes, under the quickstart's output folder.
RESTART_DIR = "restart"


_log = logging.getLogger(__name__)


def says_verified(value: object) -> bool:
    """True when an outcome the engine already settled reads ``VERIFIED``.

    The act only reads verdicts the replayer, the record check and the ledger
    settled; it never decides one. One comparison, used everywhere.
    """

    return str(value) == "VERIFIED"


@dataclass
class NoteRun:
    """One note's run, read from its report, the ledger and its database."""

    index: int
    note: str
    run_dir: Path
    execution_outcome: str
    transaction_outcome: Optional[str]
    #: Saved, and the record check confirmed it in the database.
    checked: bool
    #: The replayer found this note's key in the ledger and did not run it.
    skipped: bool
    #: The outcome the ledger holds for this note's key after the run.
    ledger_outcome: Optional[str]
    #: Program actions this run performed (0 for a skipped note).
    actions: int
    model_calls: int
    seconds: float

    @property
    def report_md(self) -> Path:
        return self.run_dir / "REPORT.md"


@dataclass
class RestartFacts:
    """What Act 3 showed."""

    notes: list[str]
    ledger: Path
    #: The runs the first worker finished before it was stopped.
    before: list[NoteRun] = field(default_factory=list)
    #: True once the worker was stopped by SIGKILL (or, on Windows, killed).
    killed: bool = False
    #: The signal that stopped it ("SIGKILL"), or "" where there are none.
    signal: str = ""
    #: The runs after the restart, one per note.
    after: list[NoteRun] = field(default_factory=list)
    #: How many records hold each note, in that note's database.
    copies: list[int] = field(default_factory=list)
    seconds: float = 0.0
    #: Why the act couldn't run (no second process, for example), if so.
    error: Optional[str] = None
    #: What went wrong after the worker was stopped, if anything did.
    restart_error: Optional[str] = None

    @property
    def model_calls(self) -> int:
        return sum(run.model_calls for run in self.before + self.after)

    @property
    def held(self) -> bool:
        """Note 1 saved, the worker stopped, note 1 skipped, note 2 saved,
        and each note in its database exactly once."""

        if self.error or self.restart_error or not self.killed:
            return False
        if len(self.notes) != 2:
            return False
        if len(self.before) != 1 or len(self.after) != 2:
            return False
        first, (again, second) = self.before[0], self.after
        return (
            first.checked
            and again.skipped
            and again.actions == 0
            and says_verified(again.ledger_outcome)
            and second.checked
            and not second.skipped
            and self.copies == [1, 1]
        )

    @property
    def report_md(self) -> Path:
        runs = self.after or self.before
        return runs[-1].report_md if runs else self.ledger.parent


def ledger_key(batch: str, index: int) -> str:
    """The ledger key of one note in one batch."""

    return f"quickstart-batch/{batch}/note-{index}"


def _verifier(base_url: str) -> Any:
    """The tutorial's record check: it reads the app's database over HTTP."""

    from openadapt_flow import tutorial

    build = getattr(tutorial, "_build_demo_effect_verifier", None)
    if build is not None:
        return build(base_url)
    from openadapt_flow.deployment import EffectsConfig, build_effect_verifier
    from openadapt_flow.mockmed.fault_server import MOCKMED_RECORDS_READ_CONTRACT

    verifier = build_effect_verifier(
        EffectsConfig.model_validate(
            {
                **MOCKMED_RECORDS_READ_CONTRACT,
                "base_url": base_url,
                "timeout_s": 2.0,
                "poll_interval_s": 0.05,
            }
        )
    )
    if verifier is None:
        raise RuntimeError("the record contract built no verifier")
    return verifier


def note_count(base_url: str, note: str) -> int:
    """How many records in the database at ``base_url`` hold ``note``."""

    from openadapt_flow.tutorial import _records

    return sum(1 for record in _records(base_url) if record.get("note") == note)


def run_note(
    *,
    base_url: str,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    index: int,
    note: str,
    ledger_path: Path,
    key: str,
    visible: bool,
) -> NoteRun:
    """Run the program once for ``note`` under the ledger key ``key``.

    The tutorial's own run (the Standard run gate, the record check), with
    the engine's at-most-once ledger attached, and without resetting the
    database first.
    """

    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.deployment import DeploymentConfig, PolicySection
    from openadapt_flow.execution_profiles import (
        ExecutionProfile,
        execution_profile_contract,
    )
    from openadapt_flow.run_gate import build_runtime_authorization, evaluate_run_gate
    from openadapt_flow.runtime import Replayer
    from openadapt_flow.transaction import IdempotencyLedger
    from openadapt_flow.tutorial import TUTORIAL_ENTRY_QUERY, TUTORIAL_POLICY

    base = base_url.rstrip("/")
    entry_url = f"{base}/{TUTORIAL_ENTRY_QUERY}"
    verifier = _verifier(base_url)
    gate = evaluate_run_gate(
        workflow,
        bundle_dir=bundle_dir,
        deployment=DeploymentConfig(policy=PolicySection(policy=TUTORIAL_POLICY)),
        effect_verifier=verifier,
        profile_contract=execution_profile_contract(ExecutionProfile.STANDARD),
        effective_durable=True,
        effective_require_settled=True,
    )
    if not gate.passed:
        raise RuntimeError(
            f"the standard run gate refused the program:\n{gate.render()}"
        )
    params = {"note": note}
    authorization = build_runtime_authorization(
        workflow, gate, approval_source="openadapt-quickstart", params=params
    )
    ledger = IdempotencyLedger(ledger_path)
    started = time.monotonic()
    backend, close = PlaywrightBackend.launch(entry_url, headless=not visible)
    try:
        report = Replayer(
            backend,
            effect_verifier=verifier,
            governed_authorization=authorization,
            durable=True,
            require_settled=True,
            idempotency_ledger=ledger,
        ).run(
            workflow.model_copy(deep=True),
            params=params,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            execution_target_kind="web",
            execution_origin=base,
            execution_entry_url=entry_url,
            idempotency_key=key,
        )
    finally:
        close()
    seconds = time.monotonic() - started
    try:
        from openadapt_flow.report import render_run_report

        render_run_report(run_dir)
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        # REPORT.md is a convenience; report.json is the record either way.
        _log.debug("REPORT.md not rendered for %s: %s", run_dir, exc)
    record = ledger.lookup(key)
    ledger.close()
    envelope = getattr(report, "outcome_envelope", None)
    required = int(envelope.required_contracts.effect) if envelope else 0
    confirmed = int(envelope.passed_contracts.effect) if envelope else 0
    skipped = bool(getattr(report, "idempotent_replay", False))
    actions = sum(
        1
        for result in getattr(report, "results", []) or []
        if not str(getattr(result, "step_id", "")).startswith("<")
    )
    checked = (
        not skipped
        and says_verified(report.execution_outcome)
        and says_verified(report.transaction_outcome)
        and required > 0
        and confirmed == required
        and note_count(base_url, note) >= 1
    )
    return NoteRun(
        index=index,
        note=note,
        run_dir=run_dir,
        execution_outcome=str(report.execution_outcome),
        transaction_outcome=report.transaction_outcome,
        checked=checked,
        skipped=skipped,
        ledger_outcome=(record or {}).get("outcome"),
        actions=actions,
        model_calls=int(getattr(report, "model_calls", 0) or 0),
        seconds=seconds,
    )


def _worker_main(conn: Connection, visible: bool, browser: str = "") -> None:
    """The batch worker: get ready, run the batch's notes in order.

    After each note it reports the run and waits for the parent's word before
    the next one, so the parent can stop it between notes.
    """

    from openadapt.quickstart.workers import OCR_THREADS_ENV, WORKER_NICENESS

    # Its own process group, so one SIGKILL stops the worker together with
    # the browser driver and browser it starts.
    if hasattr(os, "setpgrp"):
        os.setpgrp()
    os.environ.setdefault(OCR_THREADS_ENV, "2")
    if browser:
        os.environ["OPENADAPT_FLOW_BROWSER"] = browser
    from openadapt.quickstart.notices import quiet_in_worker

    quiet_in_worker()
    if hasattr(os, "nice"):
        try:
            os.nice(WORKER_NICENESS)
        except OSError:
            pass
    try:
        from openadapt_flow import _prewarm
        from openadapt_flow.backends._browser_process import shared_browser
        from openadapt_flow.ir import Workflow

        _prewarm.start()
        with shared_browser(headless=not visible):
            conn.send(("ready",))
            message = conn.recv()
            if message[0] != "batch":
                return
            _, jobs, bundle_dir, ledger_path = message
            workflow = Workflow.load(Path(bundle_dir))
            for index, note, base_url, run_dir, key in jobs:
                run = run_note(
                    base_url=base_url,
                    workflow=workflow,
                    bundle_dir=Path(bundle_dir),
                    run_dir=Path(run_dir),
                    index=index,
                    note=note,
                    ledger_path=Path(ledger_path),
                    key=key,
                    visible=visible,
                )
                payload = asdict(run)
                payload["run_dir"] = str(run.run_dir)
                conn.send(("ran", payload))
                if conn.recv()[0] != "next":
                    return
    except (EOFError, KeyboardInterrupt, BrokenPipeError):
        return
    except Exception as exc:  # noqa: BLE001 - reported to the parent
        with contextlib.suppress(BrokenPipeError, OSError):
            conn.send(("broken", f"{type(exc).__name__}: {exc}"))
        # The parent shows the error; exit the worker without a traceback.
        raise SystemExit(1) from exc
    finally:
        conn.close()


class BatchWorker:
    """One worker process, started early so it is ready when Act 3 begins."""

    def __init__(self, *, visible: bool, browser: str = "") -> None:
        context = multiprocessing.get_context("spawn")
        self._conn, child = context.Pipe()
        self.process = context.Process(
            target=_worker_main, args=(child, visible, browser), daemon=True
        )
        self.process.start()
        child.close()

    def _recv(self, timeout: float) -> tuple[Any, ...]:
        if not self._conn.poll(timeout):
            return ("broken", f"no answer from the worker in {timeout:.0f}s")
        try:
            return tuple(self._conn.recv())
        except (EOFError, OSError):
            return ("broken", "the worker process exited")

    def first_note(
        self, jobs: Sequence[tuple[Any, ...]], bundle_dir: Path, ledger_path: Path
    ) -> NoteRun:
        """Send the batch and wait for its first note's run."""

        ready = self._recv(READY_TIMEOUT_S)
        if ready[0] != "ready":
            raise RuntimeError(str(ready[1]) if len(ready) > 1 else "not ready")
        self._conn.send(("batch", list(jobs), str(bundle_dir), str(ledger_path)))
        message = self._recv(RUN_TIMEOUT_S)
        if message[0] != "ran":
            raise RuntimeError(str(message[1]))
        fields = dict(message[1])
        fields["run_dir"] = Path(fields["run_dir"])
        return NoteRun(**fields)

    def kill(self) -> bool:
        """Stop the worker at once: SIGKILL where there is one."""

        if not self.process.is_alive():
            return False
        self._hard_stop()
        self.process.join(timeout=10)
        self._conn.close()
        return not self.process.is_alive()

    def _hard_stop(self) -> None:
        pid = self.process.pid
        if pid is None:
            return
        if hasattr(os, "killpg") and hasattr(signal, "SIGKILL"):
            try:
                os.killpg(pid, signal.SIGKILL)
                return
            except (ProcessLookupError, PermissionError):
                pass
        self.process.kill()  # SIGKILL, or TerminateProcess on Windows

    def close(self) -> None:
        # Also after kill(): anything left in the worker's group goes too.
        self._hard_stop()
        self.process.join(timeout=5)
        try:
            self._conn.close()
        except OSError:
            pass


def crash_and_restart(
    *,
    root: Path,
    workflow: Any,
    bundle_dir: Path,
    visible: bool,
    worker: Optional[BatchWorker],
    serve: Callable[[], tuple[str, Any, Callable[[], None]]],
    notes: Sequence[str] = RESTART_NOTES,
    clock: Callable[[], float] = time.monotonic,
) -> RestartFacts:
    """Run Act 3: the batch, the hard stop after note 1, the restart."""

    folder = root / RESTART_DIR
    ledger_path = folder / "ledger" / "writes.sqlite"
    facts = RestartFacts(notes=list(notes), ledger=ledger_path)
    started = clock()
    if worker is None:
        facts.error = "the second runner process didn't start"
        return facts
    stops: list[Callable[[], None]] = []
    try:
        urls = []
        for _ in notes:
            base_url, _db, stop = serve()
            stops.append(stop)
            urls.append(base_url)
        jobs = [
            (
                index,
                note,
                urls[index - 1],
                str(folder / f"note-{index}"),
                ledger_key(root.name, index),
            )
            for index, note in enumerate(notes, 1)
        ]
        try:
            facts.before.append(worker.first_note(jobs, bundle_dir, ledger_path))
        except RuntimeError as error:
            facts.error = f"the runner process didn't finish note 1: {error}"
            return facts
        facts.killed = worker.kill()
        facts.signal = "SIGKILL" if hasattr(signal, "SIGKILL") else ""
        # The restart: the same batch, the same ledger, in this process.
        try:
            for index, note, base_url, _run_dir, key in jobs:
                facts.after.append(
                    run_note(
                        base_url=base_url,
                        workflow=workflow,
                        bundle_dir=bundle_dir,
                        run_dir=folder / f"note-{index}-restart",
                        index=index,
                        note=note,
                        ledger_path=ledger_path,
                        key=key,
                        visible=visible,
                    )
                )
        except Exception as error:  # noqa: BLE001 - shown, and the act fails
            facts.restart_error = f"{type(error).__name__}: {error}"
        facts.copies = [note_count(url, note) for url, note in zip(urls, notes)]
    finally:
        worker.close()
        for stop in stops:
            stop()
        facts.seconds = clock() - started
    return facts


__all__ = [
    "RESTART_NOTES",
    "BatchWorker",
    "NoteRun",
    "RestartFacts",
    "crash_and_restart",
    "ledger_key",
    "note_count",
    "run_note",
]
