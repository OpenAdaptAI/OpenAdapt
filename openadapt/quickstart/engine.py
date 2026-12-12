"""Drive the engine's bundled tutorial pieces and return what each run showed.

Every number the quickstart prints comes from here, and everything here comes
from the engine's own artifacts: the recorder's ``events.jsonl``, the compiled
workflow, each run's report, and Act 3's write ledger. Nothing is scripted
output, and nothing reads the demo app's database.

The demonstration is the tutorial's own (:mod:`openadapt_flow.tutorial`). It
is compiled the way a customer without database access gets it
(:mod:`openadapt.quickstart.screen_check`): each save is checked the way a
careful person checks it, on the screen after the save and then in the
record reopened. Runs go through the unchanged run gate, which refuses to
start a program it can't check, under the ``screen-write`` policy and the
Standard profile. The program runs on a new note (the demonstration typed
another), and the check reads that run's note (``bind_effect_params``).
Act 3 (stop the runner mid-batch, restart it) is
:mod:`openadapt.quickstart.restart`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import inspect
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from openadapt.quickstart.scene import MOCKMED
from openadapt.quickstart.screen_check import ScreenCheck

if TYPE_CHECKING:
    from openadapt.quickstart.restart import RestartFacts

#: Synthetic notes for the five runs. None of them is clinical advice.
RUN_NOTES = (
    "Follow-up in two weeks",
    "Recheck blood pressure next month",
    "Refer to physical therapy",
    "Repeat labs before next visit",
    "No change to the care plan",
)

#: How often the step ticker reads the recorder's event log, in seconds.
_TICK_S = 0.05

#: Seed for a reproducible compile of the bundled tutorial. The tutorial's
#: data is synthetic, so a public constant is safe here, and it makes every
#: quickstart compile the same program with the same content digest (OpenAdapt
#: Cloud pins that digest to list a published tutorial Seal). Never reuse it
#: for a real recording: anyone who knows it can test guesses against the
#: bundle's salted hashes.
TUTORIAL_REPRODUCIBLE_SEED = b"openadapt-quickstart-mockmed-tutorial-v1"


@dataclass
class DemoStep:
    """One action of the demonstration, as the recorder logged it."""

    label: str
    seconds: float


@dataclass
class RunFacts:
    """One run of the program, read from its own report."""

    index: int
    note: str
    run_dir: Path
    execution_outcome: str
    transaction_outcome: Optional[str]
    checked: bool
    #: Records the app holds after the run, when an engine reads them (the
    #: OpenEMR variant); 0 for MockMed, which is checked on screen only.
    records: int
    model_calls: int
    cost_usd: float
    effects_required: int
    effects_confirmed: int
    seconds: float
    #: What the save's check read on screen, from the run's report.
    check: ScreenCheck = field(default_factory=ScreenCheck)
    #: The engine's plain-language result for this run ("Done and checked",
    #: "Stopped before saving", ...), from its transaction outcome.
    plain_label: str = ""
    #: True when this run is a repeat: its first try, in a worker, stalled
    #: and was stopped, or its first try never got a ready screen.
    repeated: bool = False
    #: True when the run stopped before its first action because the app's
    #: screen never finished drawing (see :func:`starting_state_not_ready`).
    not_ready: bool = False
    #: Why it stopped, in plain words, when ``not_ready``.
    explanation: str = ""

    @property
    def report_md(self) -> Path:
        return self.run_dir / "REPORT.md"


#: The engine's words for a run its readiness gate stopped before step one.
_NOT_READY_MARK = "starting state not ready"


def says_verified(value: object) -> bool:
    """True when an outcome the engine already settled reads ``VERIFIED``.

    The act only reads verdicts the replayer, the record check and the ledger
    settled; it never decides one. One comparison, used everywhere.
    """

    return str(value) == "VERIFIED"


def checked_word() -> str:
    """The engine's own word for a checked run, from its vocabulary."""

    from openadapt_flow.execution_profiles import ExecutionOutcome

    return ExecutionOutcome.VERIFIED.value


def starting_state_not_ready(
    execution_outcome: object, transaction_outcome: object, halt_reason: object
) -> bool:
    """True when a run stopped before its first action, on an unready screen.

    The readiness gate halts a run whose starting screen never settles (still
    loading, animating, or, for a visible window, not drawing at all). Only
    ``HALTED_BEFORE_EFFECT`` counts: that outcome proves nothing was written,
    so running again in a fresh folder is safe.
    """

    return (
        str(execution_outcome) == "HALTED"
        and transaction_outcome == "HALTED_BEFORE_EFFECT"
        and _NOT_READY_MARK in str(halt_reason or "")
    )


def not_ready_explanation(visible: bool) -> str:
    """Why a run stopped before its first click, in plain words."""

    if visible:
        return (
            "The browser window never finished drawing, so OpenAdapt stopped "
            "before its first click and saved nothing. A window that is "
            "covered or on another desktop doesn't draw. Run it again without "
            "--watch, or keep the window in view."
        )
    return (
        "The app's page never finished loading, so OpenAdapt stopped before "
        "its first click and saved nothing. Run it again; if it happens "
        "again, the report says what kept changing."
    )


@dataclass
class BreakFacts:
    """OpenEMR's Act 3: the run on a referral that matches an existing chart."""

    run_dir: Path
    fault: str
    execution_outcome: str
    transaction_outcome: Optional[str]
    screen_showed_success: bool
    screen_text: Optional[str]
    screenshot: Optional[Path]
    new_records: int
    effects_required: int
    effects_refuted: int
    halt_reason: str
    model_calls: int
    seconds: float
    #: True only when the run's own evidence shows it stopped at the check
    #: this act sets off (the record check refuting the save, or the app's
    #: own check the program waits on). A stop for any other reason, or one
    #: whose cause the evidence doesn't show, stays False, and the views then
    #: describe a generic stop instead of the demonstration.
    stop_attributed: bool = False
    #: True when this run stopped before its first action because the app's
    #: screen never finished drawing, even on a second try.
    not_ready: bool = False
    #: Why it stopped, in plain words, when ``not_ready``.
    explanation: str = ""
    result: Any = field(default=None, repr=False)

    @property
    def stopped(self) -> bool:
        return self.execution_outcome == "HALTED"

    @property
    def report_md(self) -> Path:
        return self.run_dir / "REPORT.md"


@dataclass
class CatchFacts:
    """The save that only looks fine: the app drops the note but says saved.

    Everything comes from the run's own report: how it ended, what the save's
    screen showed, what the reopened record showed, and whether the run left
    the decision to a person.
    """

    run_dir: Path
    note: str
    execution_outcome: str
    transaction_outcome: Optional[str]
    check: ScreenCheck
    #: The run left a pending decision for a person.
    escalated: bool
    model_calls: int
    seconds: float
    #: The screen after the save showed the typed note (read off the screen
    #: the run stopped on, before the record was reopened).
    screen_showed_note: bool = False
    #: That screen said the encounter was saved.
    screen_said_saved: bool = False

    @property
    def stopped(self) -> bool:
        return self.execution_outcome == "HALTED"

    @property
    def caught(self) -> bool:
        """Stopped at the reopened record, not for some other reason.

        True only when the save's screen looked right (the form closed, no
        error) and the reopened record was read and fell short.
        """

        return (
            self.stopped
            and self.check.screen_ok
            and self.check.reopened
            and self.check.fields_intended > 0
            and self.check.fields_matched < self.check.fields_intended
        )

    @property
    def verified(self) -> bool:
        return says_verified(self.execution_outcome)

    @property
    def report_md(self) -> Path:
        return self.run_dir / "REPORT.md"


@dataclass
class SealFacts:
    """Offline Seals over the verified runs' reports."""

    key_id: str
    sealed: int
    #: The key registry that pins the demo key, for runs on the synthetic app:
    #: ``openadapt verify --keys`` trusts the demo key only when it is named.
    keys: Optional[Path] = None
    #: The run folders counted in ``sealed``, as checked when they were
    #: counted: the Seal page is one of these, never a run re-checked later.
    verified_runs: tuple[Path, ...] = field(default=(), compare=False)


@dataclass
class SealPages:
    """The offline Seal page the finale wrote (``seal.html`` in a run folder)."""

    #: The first checked run's page: the one the finale opens.
    verified: Optional[Path] = None


def demo_step_label(event: dict[str, Any]) -> Optional[str]:
    """A short label for one recorded action, from what the recorder logged."""

    kind = event.get("kind")
    if kind == "type":
        text = str(event.get("text") or "")
        return f'Type "{text}"' if text else "Type"
    if kind in ("click", "double_click"):
        structural = event.get("structural") or {}
        name = str(structural.get("name") or "").strip()
        return f"Click {name}" if name else "Click"
    if kind == "key":
        return f"Press {event.get('key') or 'a key'}"
    return None


class StepTicker:
    """Read the recorder's ``events.jsonl`` while it is being written.

    The recorder appends one line per committed action, so a second thread
    that tails the file reports each step as it happens without any change to
    the engine.
    """

    def __init__(self, events: Path, on_step: Callable[[DemoStep], None]) -> None:
        self._events = events
        self._on_step = on_step
        self._offset = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="quickstart-ticker")
        self._thread.daemon = True
        self.steps: list[DemoStep] = []

    def __enter__(self) -> "StepTicker":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()
        self._drain()

    def _loop(self) -> None:
        while not self._stop.wait(_TICK_S):
            self._drain()

    def _drain(self) -> None:
        from openadapt_flow import sealed_set

        # The recording is encrypted as it is written; the recorder runs in
        # this process, so this reads its event log in memory.
        try:
            raw = sealed_set.read_bytes(self._events)
        except (OSError, sealed_set.SealedSetError):
            return
        text = raw[self._offset :].decode("utf-8", errors="replace")
        complete, _, _partial = text.rpartition("\n")
        if not complete and not text.endswith("\n"):
            return
        self._offset += len((complete + "\n").encode("utf-8"))
        for line in complete.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            label = demo_step_label(event)
            if label is None:
                continue
            step = DemoStep(label=label, seconds=float(event.get("t") or 0.0))
            self.steps.append(step)
            self._on_step(step)


def _accepts(function: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def _compiler_accepts(name: str) -> bool:
    """Whether the installed compiler takes keyword ``name``.

    ``compile_recording`` forwards ``**kwargs``, so the check reads the inner
    compiler's signature. An older openadapt-flow without the keyword compiles
    as before.
    """
    try:
        _compile = importlib.import_module("openadapt_flow.compiler.compile")
    except ImportError:
        return False
    inner = getattr(_compile, "_compile_recording", None)
    return inner is not None and _accepts(inner, name)


def _effect_counts(report: Any) -> tuple[int, int]:
    envelope = getattr(report, "outcome_envelope", None)
    if envelope is None:
        return 0, 0
    return int(envelope.required_contracts.effect), int(
        envelope.passed_contracts.effect
    )


def run_program(
    *,
    base_url: str,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    index: int,
    note: Optional[str],
    visible: bool,
) -> RunFacts:
    """Run the compiled program once on a fresh copy of the clinic app.

    ``note`` is this run's input; None replays the demonstrated note. The
    facts come from the run's own report: its outcome and what the save's
    check read on the screen and in the reopened record.
    """

    from openadapt_flow.plain_outcome import plain_result
    from openadapt_flow.report import render_run_report
    from openadapt_flow.tutorial import TUTORIAL_NOTE

    from openadapt.quickstart.screen_check import (
        all_saves_reopened,
        read_report,
        run_checked,
        screen_check,
    )

    if note is None:
        note = str(workflow.params.get("note", TUTORIAL_NOTE))
    started = time.monotonic()
    report = run_checked(
        base_url=base_url,
        workflow=workflow,
        bundle_dir=bundle_dir,
        run_dir=run_dir,
        params={"note": note},
        visible=visible,
    )
    seconds = time.monotonic() - started
    try:
        render_run_report(run_dir)
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass  # REPORT.md is a convenience; report.json is the record
    required, confirmed = _effect_counts(report)
    if says_verified(report.execution_outcome):
        _write_run_summary(report, run_dir)
    data = read_report(run_dir)
    check = screen_check(data)
    checked = (
        says_verified(report.execution_outcome)
        and says_verified(report.transaction_outcome)
        and required > 0
        and confirmed == required
        and all_saves_reopened(data)
        and check.reopened_ok
    )
    facts = RunFacts(
        index=index,
        note=note,
        run_dir=run_dir,
        execution_outcome=str(report.execution_outcome),
        transaction_outcome=report.transaction_outcome,
        checked=checked,
        records=0,
        model_calls=int(report.model_calls),
        cost_usd=float(getattr(report, "est_model_cost_usd", 0.0) or 0.0),
        effects_required=required,
        effects_confirmed=confirmed,
        seconds=seconds,
        plain_label=plain_result(
            report.transaction_outcome, report.execution_outcome
        ).label,
        not_ready=starting_state_not_ready(
            report.execution_outcome,
            report.transaction_outcome,
            getattr(getattr(report, "halt", None), "reason", ""),
        ),
        check=check,
    )
    if facts.not_ready:
        facts.explanation = not_ready_explanation(visible)
    return facts


def _write_run_summary(report: Any, run_dir: Path) -> None:
    """Write the run's summary card (``run-summary.json``) the finale reads."""

    from openadapt_flow.receipt import _build_tutorial_receipt, write_receipt

    enabled = True
    try:
        from openadapt_flow.receipt_record import mode_enabled

        enabled = mode_enabled()
    except ImportError:
        pass
    if enabled:
        try:
            write_receipt(_build_tutorial_receipt(report), run_dir)
        except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
            pass  # the card is a convenience; report.json stands


def _squash(text: str) -> str:
    """Lower case, no spaces: OCR'd screen text drops some of them."""

    return "".join(str(text).lower().split())


def run_looks_fine(
    *,
    base_url: str,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    note: str,
    visible: bool,
) -> CatchFacts:
    """Run the program once more, on an app that drops the note but says saved.

    The same program, gate and check as every other run; only the app differs
    (:data:`~openadapt.quickstart.screen_check.LOOKS_FINE_ENTRY`).
    """

    from openadapt_flow.report import render_run_report

    from openadapt.quickstart.screen_check import (
        LOOKS_FINE_ENTRY,
        escalated,
        read_report,
        run_checked,
        screen_check,
    )

    started = time.monotonic()
    report = run_checked(
        base_url=base_url,
        workflow=workflow,
        bundle_dir=bundle_dir,
        run_dir=run_dir,
        params={"note": note},
        entry_query=LOOKS_FINE_ENTRY,
        visible=visible,
    )
    seconds = time.monotonic() - started
    try:
        render_run_report(run_dir)
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    data = read_report(run_dir)
    seen = _squash(" ".join((data.get("halt") or {}).get("observed_texts") or []))
    return CatchFacts(
        run_dir=run_dir,
        note=note,
        execution_outcome=str(report.execution_outcome),
        transaction_outcome=report.transaction_outcome,
        check=screen_check(data),
        screen_showed_note=bool(note) and _squash(note) in seen,
        screen_said_saved="saved" in seen,
        escalated=escalated(run_dir),
        model_calls=int(report.model_calls),
        seconds=seconds,
    )


def _artifact_is_file(path: Path) -> bool:
    """Whether a run file exists, encrypted or not."""
    from openadapt_flow import sealed_set

    try:
        return sealed_set.is_file(path)
    except sealed_set.SealedSetError:
        return False


class FlowEngine:
    """The bundled tutorial, one stage per call, inside one browser process."""

    #: Act 2's inputs: one new note per run. One run keeps the quickstart as
    #: fast as the engine's own tutorial; Act 2's worker processes start only
    #: for more than one.
    inputs = RUN_NOTES[:1]
    scene = MOCKMED

    def __init__(self, root: Path, *, visible: bool, pace_s: float = 0.0) -> None:
        self.root = root
        self.visible = visible
        self.pace_s = pace_s
        self.recording_dir = root / "recording"
        self.bundle_dir = root / "bundle"
        self.workflow: Any = None
        self._stack = contextlib.ExitStack()
        self._base_url: Optional[str] = None
        self._pool: Any = None
        self._starter: Any = None
        self._restart_worker: Any = None
        self._progress: Callable[[str, bool], None] = lambda _text, _milestone: None
        self._sealed: Optional[SealFacts] = None  # the last seal(), for seal_pages

    # -- lifetime ---------------------------------------------------------

    def set_progress(self, progress: Callable[[str, bool], None]) -> None:
        """Report startup stages while the runtime and browser come up."""
        self._progress = progress

    def _start_runtime(self) -> "FlowEngine":
        self._progress("[1/4] Loading OpenAdapt runtime", True)
        from openadapt_flow import _prewarm
        from openadapt_flow.backends._browser_process import shared_browser
        from openadapt_flow.mockmed.fault_server import serve

        # Load OCR while the browser starts; compiling and every run use it.
        self._progress("[2/4] Prewarming OCR engine", True)
        _prewarm.start()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self._progress("[3/4] Starting browser engine", True)
            self._stack.enter_context(shared_browser(headless=not self.visible))
            self._progress("[4/4] Starting synthetic clinic app", True)
            base_url, _db, stop = serve()
            self._stack.callback(stop)
        except BaseException:
            self._stack.close()
            raise
        self._base_url = base_url
        return self

    def __enter__(self) -> "FlowEngine":
        return self._start_runtime()

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    # -- act 1 ------------------------------------------------------------

    def record(self, on_step: Callable[[DemoStep], None]) -> list[DemoStep]:
        """Demonstrate the task in the browser, reporting each step."""

        from openadapt_flow.tutorial import record_tutorial

        assert self._base_url is not None
        with StepTicker(self.recording_dir / "events.jsonl", on_step) as ticker:
            record_tutorial(
                self._base_url,
                self.recording_dir,
                headed=self.visible,
                presentation_delay_s=self.pace_s,
            )
        return ticker.steps

    def compile(self) -> int:
        """Compile and certify the recording; return the program's step count."""

        from openadapt_flow.tutorial import TUTORIAL_WORKFLOW_NAME

        from openadapt.quickstart.screen_check import compile_checked

        reproducible: dict[str, Any] = {}
        if _compiler_accepts("reproducible_seed"):
            reproducible["reproducible_seed"] = TUTORIAL_REPRODUCIBLE_SEED
        self.workflow = compile_checked(
            self.recording_dir,
            self.bundle_dir,
            TUTORIAL_WORKFLOW_NAME,
            **reproducible,
        )
        return len(self.workflow.steps)

    @property
    def program_name(self) -> str:
        return str(getattr(self.workflow, "name", "") or "")

    def readback_fields(self) -> list[tuple[str, Optional[str], Optional[str]]]:
        """The fields each run's check reads in the reopened record.

        One ``(label, literal, param)`` per field the save's check reads: a
        fixed value, or the run input it is bound to. Empty when the bundle
        has no such check or can't be read.
        """

        return readback_fields(self.bundle_dir / "workflow.json")

    def note_param(self) -> bool:
        """True: each run is given its own note (the check reads that note)."""

        return True

    # -- act 2 ------------------------------------------------------------

    def run(
        self, index: int, note: Optional[str], folder: Optional[str] = None
    ) -> RunFacts:
        """Run the program once, in this process, on a fresh copy of the app."""

        assert self._base_url is not None and self.workflow is not None
        return run_program(
            base_url=self._base_url,
            workflow=self.workflow,
            bundle_dir=self.bundle_dir,
            run_dir=self.root / (folder or f"run-{index}"),
            index=index,
            note=note,
            visible=self.visible,
        )

    def start_workers(self) -> None:
        """Start the worker processes for Act 2 while Act 1 is still running."""

        import threading

        from openadapt.quickstart.workers import (
            WorkerPool,
            worker_browser,
            worker_count,
        )

        count = min(worker_count(), len(self.inputs))
        if count <= 1 or self._starter is not None:
            return

        def start() -> None:
            # Checking for the bundled browser takes about a second, so it
            # happens here, off the main thread, once for every worker.
            browser = worker_browser(self.visible)
            if browser is not None:
                self._pool = WorkerPool(count, visible=self.visible, browser=browser)

        self._starter = threading.Thread(target=start, name="quickstart-workers")
        self._starter.start()
        self._stack.callback(self._close_pool)

    def _close_pool(self) -> None:
        if self._starter is not None:
            self._starter.join()
        if self._pool is not None:
            self._pool.close()

    def _started_pool(self) -> Any:
        if self._starter is not None:
            self._starter.join()
        return self._pool

    @property
    def parallel(self) -> int:
        """How many runs can go at once: the workers that didn't give up."""

        pool = self._started_pool()
        return max(1, pool.usable()) if pool is not None else 1

    def run_all(
        self, notes: Sequence[str], on_finish: Callable[[RunFacts], None]
    ) -> None:
        """Run the program once per note, in the worker processes when started.

        Each run is a complete checked run in its own browser, against its own
        copy of the clinic app. A run a worker can't take (a worker
        that failed to start, or one that stalled) runs here instead, so every
        note still gets its own checked run.
        """

        assert self.workflow is not None
        varied = self.note_param()
        jobs = [
            (index, note if varied else None, f"run-{index}")
            for index, note in enumerate(notes, 1)
        ]
        retry: list[tuple[int, Optional[str], str]] = []

        def finish(run: RunFacts) -> None:
            # A run that never got a ready screen wrote nothing; it runs once
            # more, here, in a new folder, and only that try is reported.
            if run.not_ready and not run.repeated:
                retry.append(
                    (run.index, jobs[run.index - 1][1], f"{run.run_dir.name}-retry")
                )
                return
            on_finish(run)

        leftover = jobs
        pool = self._started_pool()
        if pool is not None:
            leftover = pool.run(
                jobs,
                bundle_dir=self.bundle_dir,
                root=self.root,
                on_finish=finish,
            )
            # Act 2 is their only job: let them shut down during Act 3.
            pool.release()
        for index, note, folder in leftover:
            run = self.run(index, note, folder)
            run.repeated = folder != f"run-{index}"
            finish(run)
        for index, note, folder in retry:
            run = self.run(index, note, folder)
            run.repeated = True
            on_finish(run)

    # -- the save that only looks fine ------------------------------------

    #: The note of the run whose app drops it but says saved.
    looks_fine_note = RUN_NOTES[1]

    def looks_fine(self) -> CatchFacts:
        """Run the program on an app that drops the note but says it saved."""

        assert self._base_url is not None and self.workflow is not None
        return run_looks_fine(
            base_url=self._base_url,
            workflow=self.workflow,
            bundle_dir=self.bundle_dir,
            run_dir=self.root / "run-looks-fine",
            note=self.looks_fine_note,
            visible=self.visible,
        )

    # -- act 3 ------------------------------------------------------------

    def before_prompt(self) -> None:
        """Give the keyboard back to the terminal before asking for Enter.

        On macOS a visible browser takes focus when its window opens and keeps
        it after the window closes, so Enter would go to the browser. The
        terminal app's bundle ID is in the environment macOS gives programs
        it starts; ``open -b`` brings that app forward without a permission
        prompt. Elsewhere, or without the ID, nothing happens.
        """

        return_focus_to_terminal(visible=self.visible)

    def prepare_restart(self) -> None:
        """Start Act 3's batch worker now, so it is ready when Act 3 begins."""

        from openadapt.quickstart.restart import BatchWorker
        from openadapt.quickstart.workers import worker_browser

        if self._restart_worker is not None:
            return
        try:
            browser = worker_browser(self.visible) or ""
            self._restart_worker = BatchWorker(visible=self.visible, browser=browser)
        except Exception:  # noqa: BLE001 - Act 3 then says it was skipped
            self._restart_worker = None
            return
        self._stack.callback(self._restart_worker.close)

    def crash_restart(self) -> "RestartFacts":
        """Act 3: stop the runner hard after note 1 of a batch, then restart it.

        See :mod:`openadapt.quickstart.restart`.
        """

        from openadapt_flow.mockmed.fault_server import serve

        from openadapt.quickstart.restart import crash_and_restart

        assert self.workflow is not None
        if self._restart_worker is None:
            self.prepare_restart()
        worker, self._restart_worker = self._restart_worker, None
        return crash_and_restart(
            root=self.root,
            workflow=self.workflow,
            bundle_dir=self.bundle_dir,
            visible=self.visible,
            worker=worker,
            serve=serve,
        )

    # -- finale -----------------------------------------------------------

    def seal(self, runs: list[RunFacts]) -> Optional[SealFacts]:
        """Sign each checked run's report with this computer's Seal key.

        Engines without offline Seals return None, and the quickstart prints
        no Seal and no command to check one.
        """

        # MockMed is the bundled synthetic app: its receipts get the demo key.
        self._sealed = None
        sealed = seal_runs(runs, synthetic=True)
        if sealed is None:
            return None
        keys = self.root / DEMO_KEYS_FILE
        keys.write_text(json.dumps(demo_key_registry(), indent=2) + "\n")
        self._sealed = dataclasses.replace(sealed, keys=keys)
        return self._sealed

    def seal_pages(
        self,
        runs: list[RunFacts],
        command: Optional[Callable[[Path], str]] = None,
    ) -> SealPages:
        """Write the Seal page of the first checked run.

        Only a run the last :meth:`seal` counted gets a page; without one, none. Each page is the offline viewer with
        that run's files in it (:mod:`openadapt.seal_view`); nothing leaves
        this computer. Engines without offline Seals get no pages.
        """

        try:
            from openadapt.seal_view import bundle_graph, write_seal_page
        except ImportError:
            return SealPages()
        program = bundle_graph(self.bundle_dir)
        about = {"app": "MockMed, a synthetic clinic app", "job": "Add a triage note"}

        def page(run_dir: Path, kicker: str) -> Path:
            return write_seal_page(
                run_dir,
                program=program,
                about={**about, "kicker": kicker},
                host={
                    "footer": (
                        "A run of the program you compiled, on your computer, in "
                        "MockMed with synthetic data. MockMed is synthetic, so the "
                        "receipt is signed with your computer's demo key and "
                        "checked here against that key. This page makes no "
                        "network requests; nothing was uploaded."
                    ),
                },
                commands=command(run_dir) if command else None,
                synthetic=True,
            )

        pages = SealPages()
        # Runs finish in any order; the page is the first checked run of the
        # exact runs ``seal`` counted, not re-checked here: a receipt that
        # arrived since never picks the page. A MockMed run has only its
        # demo-signed receipt.json, no seal.json.
        counted = set(self._sealed.verified_runs) if self._sealed else set()
        signed = [run for run in runs if run.checked and run.run_dir in counted]
        first = min(signed, key=lambda r: r.index, default=None)
        if first is not None:
            pages.verified = page(first.run_dir, f"Run {first.index} of {len(runs)}")
        return pages


def seal_runs(runs: list[RunFacts], *, synthetic: bool = False) -> Optional[SealFacts]:
    """Sign each checked run's report with this computer's Seal key.

    ``synthetic``: the runs were on the bundled synthetic app, so their
    receipts are signed with the demo key (see :func:`write_run_receipts`).
    """

    try:
        from openadapt_flow.offline_seal import seal_home, seal_run
        from openadapt_flow.receipt_record import mode_enabled
    except ImportError:
        return None
    if synthetic:
        try:
            from openadapt_flow.offline_seal import demo_signer_for
        except ImportError:
            # An older openadapt-flow has no demo key: a synthetic run is
            # never signed with this computer's Seal key instead.
            return None
    # Every run gets a receipt, whatever its outcome; signing isn't grading.
    write_run_receipts([run.run_dir for run in runs], synthetic=synthetic)
    checked = [run for run in runs if run.checked]
    if synthetic:
        if not mode_enabled():
            # Receipts off: nothing signed now, and no key storage is opened
            # or created, even beside a receipt left from an earlier run.
            return None
        # No legacy seal.json: it has only this computer's Seal key, and a run
        # on a synthetic app is never signed with that key. The receipt is it,
        # counted only when the demo key signed it: a receipt another key
        # signed earlier was kept, not replaced.
        checked = demo_signed_runs(checked)
        if not checked:
            return None
        return SealFacts(
            key_id=demo_signer_for(seal_home()).key_id,
            sealed=len(checked),
            verified_runs=tuple(run.run_dir for run in checked),
        )
    if not checked:
        return None
    key_id = ""
    for run in checked:
        # The configured Seal key, or one generated under the Seal home on
        # first use (the offline-Seal default).
        seal = seal_run(run.run_dir, home=seal_home(), enqueue=False)
        key_id = str(seal.key_id)
    return SealFacts(
        key_id=key_id,
        sealed=len(checked),
        verified_runs=tuple(run.run_dir for run in checked),
    )


#: Written beside the quickstart's runs: the demo key, pinned with role ``demo``.
DEMO_KEYS_FILE = "demo-keys.json"


def demo_key_registry() -> dict[str, Any]:
    """An ``openadapt.receipt-keys/v1`` registry with this computer's demo key."""
    from openadapt_flow.offline_seal import demo_signer_for, seal_home
    from openadapt_types.receipt import REGISTRY_SCHEMA

    entry = demo_signer_for(seal_home()).registry_entry()
    return {"schema": REGISTRY_SCHEMA, "keys": [{**entry, "role": "demo"}]}


def demo_signed_runs(runs: list[RunFacts]) -> list[RunFacts]:
    """The runs whose ``receipt.json`` verifies under this computer's demo key.

    With no receipt to check (receipts off), no key is opened or created.
    """
    with_receipts = [
        run for run in runs if (Path(run.run_dir) / "receipt.json").is_file()
    ]
    if not with_receipts:
        return []
    try:
        from openadapt_flow.receipt_record import verify_run_receipt
        from openadapt_types.receipt import parse_registry
    except ImportError:
        return []
    demo = parse_registry(demo_key_registry())
    return [r for r in with_receipts if verify_run_receipt(r.run_dir, demo).ok]


def is_signed_run(run_dir: Path) -> bool:
    """The run has a ``seal.json`` or a signed ``receipt.json`` (record/run/v1)."""

    run_dir = Path(run_dir)
    try:
        if _artifact_is_file(run_dir / "seal.json"):
            return True
    except ImportError:  # the launcher without Flow: plain files only
        if (run_dir / "seal.json").is_file():
            return True
    try:
        return b'"payloadType"' in (run_dir / "receipt.json").read_bytes()
    except OSError:
        return False


def write_run_receipts(run_dirs: list[Path], *, synthetic: bool = False) -> int:
    """Write each run's ``receipt.json`` (record/run/v1); returns how many exist.

    ``synthetic``: the runs were on the bundled synthetic app, not a real one,
    so the demo key signs, never this computer's Seal key.
    """

    try:
        from openadapt_flow.receipt_record import mode_enabled, receipt_after_run
    except ImportError:
        return 0
    if not mode_enabled():
        return 0
    flags: dict[str, Any] = {}
    if _accepts(receipt_after_run, "synthetic"):
        flags["synthetic"] = synthetic
    elif synthetic:
        # An older openadapt-flow can only sign with this computer's Seal key,
        # never right for a run on a synthetic app.
        return 0
    written = 0
    for run_dir in run_dirs:
        if not _artifact_is_file(Path(run_dir) / "report.json"):
            continue
        try:
            note = receipt_after_run(Path(run_dir), **flags)
        except Exception:  # noqa: BLE001 - a receipt failure never ends the finale
            continue
        if note and note.startswith(("receipt: ", "receipt (demo key")):
            written += 1
    return written


def return_focus_to_terminal(
    *, visible: bool, platform: Optional[str] = None, environ=None, run=None
) -> bool:
    """Bring the terminal app forward on macOS after a visible browser ran."""

    import os
    import subprocess
    import sys

    env = os.environ if environ is None else environ
    bundle = env.get("__CFBundleIdentifier", "")
    if not visible or (platform or sys.platform) != "darwin" or not bundle:
        return False
    try:
        (run or subprocess.run)(["open", "-b", bundle], check=False, timeout=5)
    except Exception:  # noqa: BLE001 - focus is a convenience only
        return False
    return True


def readback_fields(
    workflow_json: Path,
) -> list[tuple[str, Optional[str], Optional[str]]]:
    """``(label, literal, param)`` for each field the save's check reads."""

    from openadapt_flow import sealed_set

    try:
        workflow = json.loads(sealed_set.read_text(workflow_json))
    except (OSError, ValueError, sealed_set.SealedSetError):
        return []
    for step in workflow.get("steps") or []:
        for effect in step.get("effects") or []:
            readback = effect.get("readback") or {}
            fields = []
            for item in readback.get("fields") or []:
                value = item.get("value") or {}
                literal = value.get("literal")
                param = value.get("param")
                fields.append(
                    (
                        str(item.get("label") or item.get("name") or ""),
                        None if literal is None else str(literal),
                        None if param is None else str(param),
                    )
                )
            if fields:
                return fields
    return []


def display_available(
    *, platform: Optional[str] = None, environ=None, isatty=None
) -> bool:
    """True when a browser window (or tab) is likely to reach a person.

    The same rule as ``openadapt flow demo``: output on a terminal, and a
    display (X11 or Wayland, or a local macOS or Windows session, not SSH).
    """

    import os
    import sys

    env = os.environ if environ is None else environ
    tty = isatty() if isatty is not None else sys.stdout.isatty()
    if not tty:
        return False
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return True
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        return False
    return (platform or sys.platform) in ("darwin", "win32")


def open_page(page: Path) -> bool:
    from openadapt_flow.demo_proof import open_page as opener

    return opener(page)


__all__ = [
    "RUN_NOTES",
    "BreakFacts",
    "CatchFacts",
    "DemoStep",
    "FlowEngine",
    "RunFacts",
    "SealFacts",
    "SealPages",
    "StepTicker",
    "demo_step_label",
    "display_available",
    "open_page",
    "readback_fields",
    "return_focus_to_terminal",
]
