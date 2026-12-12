"""``openadapt quickstart``: show OpenAdapt a task, run it, stop and restart it.

The first command anyone runs. It demonstrates one task in a synthetic clinic
app (MockMed), compiles it into a program, runs the program on a new note and
checks the save the way a careful person does: the form closed with no error,
then the record reopened in the app shows the typed note. One more run, on a
server that drops the note while the app still says saved, stops at the
reopened record. Then it starts a batch of two notes, stops the runner
process hard after note 1 saves, and restarts it: the restart reads the write
ledger on disk, skips note 1, and saves only note 2.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from typing import IO, Any, Callable, Optional

from openadapt.quickstart.scene import MOCKMED
from openadapt.quickstart.story import (
    YOUR_APP_URL,
    NextSteps,
    Outcome,
    display_path,
    run_story,
)


def next_steps(
    hint: Callable[[str], str],
    quote: Callable[[object], str],
    agent_serves_tutorial: bool,
    *,
    keep: Optional[str] = None,
    shadow: Optional[Callable[[], Optional[str]]] = None,
    offer_publish: Optional[
        Callable[[list[Path], Callable[[str], None], Callable[[str], str]], bool]
    ] = None,
) -> Callable[[Outcome], NextSteps]:
    """The finale's commands, spelled by the launcher's ``hint`` helper.

    ``keep`` and ``shadow`` apply under ``uvx``: the install command, and a
    check (run once, at the finale) for an older ``openadapt`` on PATH.
    ``offer_publish`` is given only in a terminal outside CI, with an engine
    that can build public Seals. At the finale it asks once whether to put
    the checked run's Seal online. The offer appears only
    when Cloud accepts hosted Seals.
    """

    def build(outcome: Outcome) -> NextSteps:
        # Runs on the synthetic app are signed with the demo key, which verify
        # trusts only when its registry is named.
        keys = getattr(outcome.seal, "keys", None)
        pin = f" --keys {quote(display_path(keys))}" if keys is not None else ""
        verify = None
        if outcome.seal is not None:
            verify = hint(f"verify {quote(display_path(outcome.root))}{pin}")
        if agent_serves_tutorial:
            # Without --bundles, `agent serve` is the sandbox: the same
            # command the README and llms.txt give for Claude Code.
            agent = hint("agent serve")
        else:
            agent = hint(
                f"agent serve --bundles {quote(display_path(outcome.root / 'bundle'))}"
            )
        return NextSteps(
            verify=verify,
            verify_run=lambda run: hint(f"verify {quote(display_path(run))}{pin}"),
            record=hint(f"record --backend web --url {YOUR_APP_URL} --out my-task"),
            agent=agent,
            keep=keep,
            shadow=shadow() if shadow is not None else None,
            offer_publish=offer_publish,
        )

    return build


def run_quickstart(
    root: Path,
    *,
    visible: bool,
    last_act: bool,
    verbose: bool,
    steps: Callable[[Outcome], NextSteps],
    stream: Optional[IO[str]] = None,
    interactive: Optional[bool] = None,
    openemr: Optional[Path] = None,
    open_seal: bool = False,
) -> Outcome:
    """Run the quickstart into ``root`` and print it to ``stream``.

    ``openemr`` is a clone's ``packages/flow`` folder: the three acts then run
    on OpenEMR in Docker instead of the bundled MockMed. ``open_seal``
    (``--open``) opens the Seal page in the browser at the end; otherwise the
    finale only prints a link to it.
    """

    from openadapt.quickstart.engine import FlowEngine, display_available, open_page
    from openadapt.quickstart.view import make_view

    stream = stream or sys.stdout
    if interactive is None:
        from openadapt.seal_publish import in_ci

        interactive = bool(
            not in_ci() and sys.stdin.isatty() and getattr(stream, "isatty", bool)()
        )
    engine: Any
    if openemr is not None:
        from openadapt.quickstart.openemr import OpenEMREngine

        engine = OpenEMREngine(root, visible=visible, flow=openemr)
    else:
        # A person watching gets a short pause between demonstrated actions;
        # a hidden browser runs at full speed.
        engine = FlowEngine(root, visible=visible, pace_s=0.3 if visible else 0.0)
    view = make_view(stream, scene=getattr(engine, "scene", MOCKMED))
    notices = getattr(view, "collect_notices", None)
    with notices() if notices is not None else contextlib.nullcontext():
        try:
            return run_story(
                engine,
                view,
                next_steps=steps,
                last_act=last_act,
                interactive=interactive,
                verbose=verbose,
                # Only on request (--open), and only when this output is the
                # terminal a person is reading: a captured or redirected
                # stream never opens a browser.
                open_page=(
                    open_page
                    if open_seal and _shown(stream, display_available)
                    else None
                ),
            )
        finally:
            close = getattr(view, "close", None)
            if close is not None:
                close()


def _shown(stream: IO[str], display_available: Callable[[], bool]) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty()) and display_available()


__all__ = ["next_steps", "run_quickstart"]
