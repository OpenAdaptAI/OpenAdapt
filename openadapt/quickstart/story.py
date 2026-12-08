"""The quickstart: show it once, run it, catch a bad save, stop and restart it.

On MockMed, after the program's first run, one run saves on an app that drops
the note but still says it saved: the reopened record catches it. The last act
stops the runner partway through a batch and restarts it
(:mod:`openadapt.quickstart.restart`). On OpenEMR the last act runs a referral
that matches an existing chart, where the program stops before saving.

This module decides what happens and in what order. The engine adapter
(:mod:`openadapt.quickstart.engine`) does the work and measures it; the view
(:mod:`openadapt.quickstart.view`) decides how it looks. Every number a view
prints arrives here from the engine, so a change in what a run did changes the
output.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Protocol, Sequence

from openadapt.quickstart.engine import (
    RUN_NOTES,
    BreakFacts,
    CatchFacts,
    DemoStep,
    RunFacts,
    SealFacts,
    SealPages,
)
from openadapt.quickstart.scene import MOCKMED, Scene

if TYPE_CHECKING:
    from openadapt.quickstart.restart import RestartFacts

#: The placeholder app address in the "try it on your own app" command.
YOUR_APP_URL = "https://your-app.example"
#: One-line Python drop-in for Playwright/CUA agents via ``openadapt-verify``.
VERIFY_SNIPPET = (
    'with checked_write("verify.yaml", values): ...  # from openadapt_verify'
)
#: Where the finale points for Seals of real runs, after the person's own.
REAL_SEALS_URL = "https://openadapt.ai/seals"


def display_path(path: Path, cwd: Optional[Path] = None) -> Path:
    """``path`` relative to the current folder when it is inside it.

    Commands printed with it work from the folder the quickstart ran in.
    """

    base = (cwd or Path.cwd()).resolve()
    try:
        return path.resolve().relative_to(base)
    except ValueError:
        return path


class Engine(Protocol):
    """What the story needs from the engine (a fake one in tests)."""

    root: Path
    visible: bool
    #: The app's words (MockMed's when an engine has none).
    scene: Scene
    #: Act 2's inputs, one run each.
    inputs: Sequence[str]

    def __enter__(self) -> "Engine": ...

    def __exit__(self, *exc: object) -> None: ...

    def record(self, on_step: Callable[[DemoStep], None]) -> list[DemoStep]: ...

    def compile(self) -> int: ...

    @property
    def program_name(self) -> str: ...

    def note_param(self) -> bool: ...

    def start_workers(self) -> None: ...

    @property
    def parallel(self) -> int: ...

    def run_all(
        self, notes: Sequence[str], on_finish: Callable[[RunFacts], None]
    ) -> None: ...

    def before_prompt(self) -> None: ...

    def seal(self, runs: list[RunFacts]) -> Optional[SealFacts]: ...

    # Act 3 is one of two kinds. MockMed's engine has ``prepare_restart()``
    # and ``crash_restart() -> RestartFacts``; OpenEMR's has ``break_it() ->
    # BreakFacts``, ``read_screen(broken)`` and ``write_page(first, broken)``.
    # The story finds them with getattr, as it does ``seal_pages(runs,
    # command)``.


@dataclass
class NextSteps:
    """The commands the finale prints, each spelled to work as printed."""

    verify: Optional[str]
    record: str
    agent: str
    #: One-line drop-in snippet for Playwright/CUA scripts (``openadapt-verify``).
    verify_snippet: str = VERIFY_SNIPPET
    #: Under ``uvx`` only: the command that installs this version for good.
    keep: Optional[str] = None
    #: Under ``uvx`` only: a warning when the shell's ``openadapt`` is another
    #: version, which the plain commands would reach instead.
    shadow: Optional[str] = None
    #: The command that checks one run folder, for its Seal page.
    verify_run: Optional[Callable[[Path], str]] = None
    #: In a terminal and outside CI only: asks once whether to publish the
    #: public Seal of the checked run, and does so on a yes. Called as
    #: ``offer_publish(run_dirs, say, ask)``; returns False, having said
    #: nothing, when hosted Seals are not live.
    offer_publish: Optional[
        Callable[[list[Path], Callable[[str], None], Callable[[str], str]], bool]
    ] = None


@dataclass
class Outcome:
    """Everything one quickstart showed, for the finale and the tests."""

    root: Path
    demo_steps: list[DemoStep] = field(default_factory=list)
    program_steps: int = 0
    program_name: str = ""
    act1_seconds: float = 0.0
    runs: list[RunFacts] = field(default_factory=list)
    act2_seconds: float = 0.0
    #: MockMed: the save that only looks fine (the app drops the note).
    catch: Optional[CatchFacts] = None
    #: OpenEMR's Act 3: the referral that matches an existing chart.
    broken: Optional[BreakFacts] = None
    #: MockMed's Act 3: the batch, the hard stop and the restart.
    restart: Optional["RestartFacts"] = None
    seal: Optional[SealFacts] = None
    #: The Seal page (``seal.html``) of the first checked run.
    seal_pages: SealPages = field(default_factory=SealPages)
    seal_page_opened: bool = False
    page: Optional[Path] = None
    page_opened: bool = False
    total_seconds: float = 0.0
    #: What each run's record check reads back: ``(field, literal, param)``
    #: from the compiled bundle (empty when the engine can't say).
    readback: list[tuple[str, Optional[str], Optional[str]]] = field(
        default_factory=list
    )

    @property
    def checked(self) -> int:
        return sum(1 for run in self.runs if run.checked)

    @property
    def model_calls(self) -> int:
        calls = sum(run.model_calls for run in self.runs)
        if self.catch is not None:
            calls += self.catch.model_calls
        if self.broken is not None:
            calls += self.broken.model_calls
        if self.restart is not None:
            calls += self.restart.model_calls
        return calls

    @property
    def cost_usd(self) -> float:
        return sum(run.cost_usd for run in self.runs)


class View(Protocol):
    def intro(self, root: Path, visible: bool) -> None: ...

    def starting(self) -> Any: ...

    def setup_progress(self, text: str, milestone: bool) -> None: ...

    def setup_done(self, text: str) -> None: ...

    def act(self, number: int, title: str, subtitle: str) -> None: ...

    def demo_step(self, step: DemoStep) -> None: ...

    def compiling(self) -> Any: ...

    def compiled(self, outcome: Outcome) -> None: ...

    def running(self, total: int, parallel: int) -> Any: ...

    def progress(self, finished: int, total: int, checked: int) -> None: ...

    def run_row(self, run: RunFacts, total: int) -> None: ...

    def runs_total(self, outcome: Outcome) -> None: ...

    def act3_setup(self) -> None: ...

    def confirm(self, prompt: str) -> None: ...

    def act3_running(self) -> Any: ...

    def break_result(self, broken: BreakFacts) -> None: ...

    def looks_fine_running(self) -> Any: ...

    def looks_fine_result(self, facts: CatchFacts) -> None: ...

    def restart_result(self, facts: "RestartFacts") -> None: ...

    def finale(self, outcome: Outcome, steps: NextSteps) -> None: ...

    def detail(self, lines: list[str]) -> None: ...


def _engine_detail_run(run: RunFacts, scene: Scene) -> list[str]:
    return [scene.run_detail(run)]


def run_story(
    engine: Engine,
    view: View,
    *,
    next_steps: Callable[[Outcome], NextSteps],
    last_act: bool = True,
    interactive: bool = False,
    verbose: bool = False,
    open_page: Optional[Callable[[Path], bool]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Outcome:
    """Run the three acts against ``engine`` and show them through ``view``."""

    outcome = Outcome(root=engine.root)
    scene = getattr(engine, "scene", MOCKMED)
    started = clock()
    paused = 0.0
    view.intro(engine.root, engine.visible)
    set_progress = getattr(engine, "set_progress", None)
    if set_progress is not None:
        set_progress(view.setup_progress)
    with view.starting():
        engine.__enter__()
    try:
        ready = getattr(engine, "setup_summary", None)
        if ready:
            view.setup_done(ready)
        # Act 1: show it once. Act 2's workers, and Act 3's, get ready
        # meanwhile.
        engine.start_workers()
        prepare_restart = getattr(engine, "prepare_restart", None)
        if last_act and prepare_restart is not None:
            prepare_restart()
        view.act(1, "Record the task", _act1_subtitle(engine.visible, scene))
        act_start = clock()
        outcome.demo_steps = engine.record(view.demo_step)
        with view.compiling():
            outcome.program_steps = engine.compile()
        outcome.program_name = engine.program_name
        outcome.act1_seconds = clock() - act_start
        fields = getattr(engine, "readback_fields", None)
        if fields is not None:
            try:
                outcome.readback = list(fields())
            except Exception:  # noqa: BLE001 - the card then shows counts only
                outcome.readback = []
        view.compiled(outcome)
        if verbose:
            view.detail(
                [
                    "recording "
                    f"{getattr(engine, 'recording_dir', engine.root / 'recording')}",
                    f"program {engine.root / 'bundle'} "
                    + getattr(
                        engine,
                        "program_detail",
                        "(certified under clinical-write; record checks mined "
                        "from the demonstration)",
                    ),
                ]
            )

        # Act 2: run it.
        inputs = getattr(engine, "inputs", RUN_NOTES)
        total = len(inputs)
        view.act(
            2,
            "Run it",
            _act2_subtitle(total, engine.note_param(), engine.parallel, scene),
        )
        act_start = clock()

        def finished(run: RunFacts) -> None:
            outcome.runs.append(run)
            view.run_row(run, total)
            if verbose:
                view.detail(_engine_detail_run(run, scene))
            view.progress(len(outcome.runs), total, outcome.checked)

        expect = getattr(view, "expect_runs", None)
        if expect is not None:
            expect(list(inputs))
        with view.running(total, engine.parallel):
            engine.run_all(inputs, finished)
        outcome.act2_seconds = clock() - act_start
        view.runs_total(outcome)
        # A run that stopped before its first click, even on its second try,
        # never reached the save. Say why in plain words; when no run got a
        # ready screen, Act 3 would only stop the same way, so it is skipped.
        unready = [run for run in outcome.runs if run.not_ready]
        skip_break = bool(outcome.runs) and len(unready) == len(outcome.runs)
        if unready:
            note = getattr(view, "not_ready", None)
            if note is not None:
                note(unready[0].explanation, last_act and skip_break)
        # Sign the checked runs' reports while Act 3 runs; the finale waits.
        sealing = _in_background(lambda: engine.seal(list(outcome.runs)))

        # A save that only looks fine (MockMed): the app keeps the record but
        # drops the note and still says it saved.
        act = 3
        looks_fine = getattr(engine, "looks_fine", None)
        if looks_fine is not None and scene.looks_fine_title and not skip_break:
            view.act(act, scene.looks_fine_title, scene.looks_fine_setup)
            with view.looks_fine_running():
                outcome.catch = looks_fine()
            view.looks_fine_result(outcome.catch)
            if verbose:
                view.detail(_catch_detail(outcome.catch))
            act += 1

        # Last: stop it mid-batch and restart it (MockMed), or a referral
        # that matches an existing chart (OpenEMR).
        paging = None
        if last_act and not skip_break:
            view.act(act, scene.act3_title, scene.act3_subtitle)
            view.act3_setup()
            if interactive:
                waited = clock()
                engine.before_prompt()
                view.confirm(scene.confirm_prompt)
                paused += clock() - waited
            crash_restart = getattr(engine, "crash_restart", None)
            if crash_restart is not None:
                with view.act3_running():
                    outcome.restart = crash_restart()
                view.restart_result(outcome.restart)
                if verbose:
                    from openadapt.quickstart.restart_view import detail_lines

                    view.detail(detail_lines(outcome.restart))
            else:
                paging = _break_act(engine, view, outcome, scene, verbose)

        outcome.seal = sealing.result()
        if paging is not None:
            outcome.page = paging.result()
    finally:
        engine.__exit__(None, None, None)
    steps = next_steps(outcome)
    if outcome.seal is not None:
        _write_seal_pages(engine, outcome, steps)
        # The person's own Seal opens; the side-by-side page stays a path.
        page = outcome.seal_pages.verified
        if page is not None and open_page is not None:
            outcome.seal_page_opened = bool(open_page(page))
    outcome.total_seconds = clock() - started - paused
    view.finale(outcome, steps)
    return outcome


def _catch_detail(facts: CatchFacts) -> list[str]:
    check = facts.check
    return [
        f"execution {facts.execution_outcome}, transaction "
        f"{facts.transaction_outcome}, checked {check.checked_how}, fields "
        f"{check.fields_matched}/{check.fields_intended} matched "
        f"({check.fields_read} read), form closed {check.left_edit_mode}, "
        f"error shown {check.error_shown}, escalated {facts.escalated}",
        f"report {facts.report_md}",
    ]


def _break_act(
    engine: Any, view: View, outcome: Outcome, scene: Scene, verbose: bool
) -> Any:
    """OpenEMR's Act 3: run the referral that matches a chart; show the stop.

    Returns the side-by-side page's future, or None.
    """

    paging = None
    with view.act3_running():
        outcome.broken = engine.break_it()
        broken = outcome.broken
        if outcome.runs:
            # The page needs only the runs; build it while the screenshot
            # is read.
            first = outcome.runs[0]
            paging = _in_background(lambda: engine.write_page(first, broken))
        broken.screen_text = engine.read_screen(broken)
    view.break_result(outcome.broken)
    if verbose:
        view.detail(scene.break_detail(outcome.broken))
    return paging


def _write_seal_pages(engine: Engine, outcome: Outcome, steps: NextSteps) -> None:
    """Write the Seal page of the first checked run, when the engine can.

    A page that can't be written leaves no page line; the Seals still count.
    """

    seal_pages = getattr(engine, "seal_pages", None)
    if seal_pages is None:
        return
    try:
        outcome.seal_pages = seal_pages(list(outcome.runs), steps.verify_run)
    except Exception:  # noqa: BLE001 - the runs and their Seals stand without a page
        outcome.seal_pages = SealPages()


def _in_background(work: Callable[[], Any]) -> Any:
    """Start ``work`` on a thread; ``.result()`` waits and re-raises."""

    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quickstart")
    future = executor.submit(work)
    executor.shutdown(wait=False)
    return future


def _act2_subtitle(
    total: int, varied: bool, parallel: int, scene: Scene = MOCKMED
) -> str:
    # An engine that can't give a run its own note replays the demonstrated
    # one, and the header says so.
    if total == 1:
        noun = scene.inputs_noun.removesuffix("s")
        return f"the program on a new {noun}" if varied else "the program once"
    noun = scene.inputs_noun
    what = (
        f"the program on {total} new {noun}" if varied else f"the program {total} times"
    )
    if parallel >= total:
        return f"{what}, all at once"
    if parallel > 1:
        return f"{what}, {parallel} at a time"
    return what


def _act1_subtitle(visible: bool, scene: Scene = MOCKMED) -> str:
    if not scene.act1_live:
        return scene.act1_where
    where = "watch the browser window" if visible else "in a hidden browser"
    return f"{scene.act1_where}, {where}"


__all__ = [
    "VERIFY_SNIPPET",
    "YOUR_APP_URL",
    "display_path",
    "Engine",
    "NextSteps",
    "Outcome",
    "REAL_SEALS_URL",
    "View",
    "run_story",
]
