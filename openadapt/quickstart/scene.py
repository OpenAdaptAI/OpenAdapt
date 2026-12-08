"""The words that differ between the quickstart's apps.

MockMed (the default) checks each save on screen and in the reopened record,
catches a save that only looks fine, and ends with a crash and a restart: the
runner is stopped partway through a batch of two notes and started again, and
it saves neither note twice. OpenEMR's Act 3 is a referral that matches an existing chart: the
program stops before saving. Everything else in the story and the views is
shared; a :class:`Scene` holds what is not.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from openadapt.quickstart.engine import BreakFacts, RunFacts


@dataclass(frozen=True)
class Scene:
    """One app's words for the three acts."""

    #: The headline under the command.
    intro: str
    #: What the spinner says while the app starts.
    starting: str
    #: Act 1's subtitle (before ", in a hidden browser" when Act 1 is live).
    act1_where: str
    #: Act 2's inputs, plural ("notes": "the program on 5 new notes").
    inputs_noun: str
    #: A checked run's status; empty for the engine's own word ("VERIFIED").
    checked_in: str
    #: Act 3's step line.
    act3_title: str
    #: Act 3's subtitle.
    act3_subtitle: str
    #: The line before Act 3 runs.
    act3_setup: str
    #: The prompt before Act 3 runs, on a terminal.
    confirm_prompt: str
    #: What the spinner says while Act 3 runs.
    act3_running: str
    #: One run's engine detail for ``--verbose``; formatted with the run's
    #: fields (see :meth:`run_detail`).
    run_detail_template: str = (
        "run {index}: execution {execution}, transaction {transaction}, profile "
        "standard, policy screen-write, checks {confirmed}/{required} confirmed "
        "on screen and in the reopened record; report {report}"
    )
    #: What one record is called ("record": "0 new records").
    record_noun: str = "record"
    #: True when Act 1 demonstrates in a browser now; False when it shows the
    #: recorded demonstration a certified program was compiled from.
    act1_live: bool = True
    #: How Act 1 ends, given the program's step count.
    compiled_template: str = "Compiled into a program: {steps} steps."
    #: The first step's line once the app is up, and its dim detail.
    ready: str = "Clinic app ready"
    ready_detail: str = "on this computer"
    #: The record's name in the read-back card ("The reopened record").
    record_title: str = "The reopened record"
    #: True to show a checked run as rows (Typed, After the save, Reopened
    #: the record, Verdict), the same rows as the run against a faulty server.
    verdict_rows: bool = False
    #: How Act 2's total names checked runs ("4 of 5 saved and checked");
    #: empty for the engine's own word.
    checked_total: str = "saved and checked"
    #: The Act 2 card's title when every run checked out; empty for the
    #: engine's own word.
    clean_title: str = "Saved and checked"
    #: The heading over the fields the card reads back; empty for the default.
    readback_title: str = ""
    #: The act with a save that only looks fine; empty when the app has none.
    looks_fine_title: str = ""
    #: What is different about that save, said before it runs.
    looks_fine_setup: str = ""
    #: What the spinner says while it runs.
    looks_fine_running: str = ""

    # The rest is for an Act 3 that stops before a save (OpenEMR's).

    #: OpenAdapt's verdict when Act 3 stopped at the check it sets off.
    stopped: str = "Stopped"
    #: What Act 3's screen showed when its text couldn't be read, said only
    #: when the run observed it (see :meth:`screen_line`).
    screen_default: str = ""
    #: What the screen row says when the run didn't observe what this act
    #: expects.
    screen_unread: str = "not read (see the screenshot in the report)"
    #: The part of the 1280x800 screenshot Act 3 shows (left, top, right,
    #: bottom).
    screen_crop: tuple[int, int, int, int] = (0, 0, 640, 320)
    #: Why OpenAdapt stopped, when the run shows it stopped at this act's
    #: check and nothing was saved.
    why_stopped: str = ""
    #: Why, when it stopped at this act's check but a record was saved.
    why_saved_anyway: str = ""
    #: The one-line summary when the run showed all of it.
    aha_stopped: str = ""

    def compiled_line(self, steps: int) -> str:
        return self.compiled_template.format(steps=steps)

    def run_detail(self, run: "RunFacts") -> str:
        return self.run_detail_template.format(
            index=run.index,
            execution=run.execution_outcome,
            transaction=run.transaction_outcome,
            confirmed=run.effects_confirmed,
            required=run.effects_required,
            records=run.records,
            report=run.report_md,
        )

    def database_line(self, broken: "BreakFacts") -> str:
        count = broken.new_records
        return f"{count} new {self.record_noun}" + ("" if count == 1 else "s")

    def screen_words(self, broken: "BreakFacts") -> str:
        """What the screen showed: the text read off it, else only what the
        run observed, else that it wasn't read."""

        if broken.screen_text:
            return broken.screen_text
        if broken.stop_attributed and self.screen_default:
            return self.screen_default
        if getattr(broken, "not_ready", False):
            return "never reached: the run stopped before its first click"
        return self.screen_unread

    def screen_line(self, broken: "BreakFacts") -> str:
        """:meth:`screen_words`, with text read off the screen in quotes."""

        if broken.screen_text:
            return f'"{broken.screen_text}"'
        return self.screen_words(broken)

    def verdict(self, broken: "BreakFacts") -> str:
        """OpenAdapt's verdict when it stopped (``stopped`` only if attributed)."""

        if broken.stop_attributed and broken.new_records == 0:
            return self.stopped
        return "Stopped"

    def why_line(self, broken: "BreakFacts") -> str:
        if not broken.stopped:
            return "OpenAdapt did not stop. Treat this build as broken."
        if getattr(broken, "not_ready", False) and not broken.stop_attributed:
            # Stopped before the first click: say why in plain words rather
            # than that this act's check didn't run.
            return getattr(broken, "explanation", "") or (
                "OpenAdapt stopped before its first click because the screen "
                "never finished drawing, so this run doesn't reach the save. "
                "Nothing was saved."
            )
        if not broken.stop_attributed:
            if broken.new_records:
                return (
                    f"OpenAdapt stopped, but a new {self.record_noun} was saved. "
                    "Check it."
                )
            return (
                "OpenAdapt stopped, but not at the check this act sets off, so "
                "this run doesn't show that check. The report says why it stopped."
            )
        if broken.new_records == 0:
            return self.why_stopped
        return self.why_saved_anyway

    def aha_line(self, broken: "BreakFacts") -> Optional[str]:
        """The one-line summary, only when the run showed all of it."""

        if not (broken.stopped and broken.stop_attributed and broken.new_records == 0):
            return None
        return self.aha_stopped or None

    def break_detail(self, broken: "BreakFacts") -> list[str]:
        """Act 3's engine detail, for ``--verbose``."""

        first = f"case {broken.fault!r}: OpenEMR already has a chart with this name" + (
            ", and its duplicate check listed a match"
            if broken.stop_attributed
            else "; the halt doesn't show the duplicate check listing it"
        )
        ran = (
            " (the save step never ran)"
            if broken.transaction_outcome == "HALTED_BEFORE_EFFECT"
            else ""
        )
        return [
            first,
            f"execution {broken.execution_outcome}, transaction "
            f"{broken.transaction_outcome}, record checks "
            f"{broken.effects_required} declared{ran}",
            f"engine: {broken.halt_reason}",
            f"report {broken.report_md}",
        ]


MOCKMED = Scene(
    intro=(
        "OpenAdapt turns a task you show it into a program and checks every "
        "save it makes. Here a script stands in for you, in a demo clinic app."
    ),
    starting="Starting the synthetic clinic app",
    act1_where="in the demo clinic app",
    inputs_noun="notes",
    # A checked run shows the engine's own word (see view.checked_phrase).
    checked_in="",
    checked_total="",
    clean_title="",
    readback_title="Reopened the record",
    verdict_rows=True,
    looks_fine_title="Run it against a faulty server",
    looks_fine_setup=("The demo server drops the note but still reports success."),
    looks_fine_running="Saving, then reopening the record",
    act3_title="Kill the runner mid-batch, then restart it",
    act3_subtitle="the runner is killed after note 1 of 2 and restarted",
    act3_setup=("A batch of 2 notes. The runner is killed after note 1 is saved."),
    confirm_prompt="Press Enter to start the batch",
    act3_running="Running the batch, stopping the runner, restarting it",
)

OPENEMR = Scene(
    intro=(
        "show OpenAdapt a task in OpenEMR, run it, then watch it stop before saving a "
        "duplicate chart."
    ),
    starting="Starting OpenEMR",
    act1_where="a referral as it was demonstrated in OpenEMR 8.0.0.3",
    inputs_noun="referrals",
    checked_in="checked in OpenEMR's record",
    act3_title="Try a referral that matches a chart",
    act3_subtitle="a referral that matches an existing chart",
    act3_setup=(
        "OpenEMR already has a chart for Rosa Delgado. The next referral is a "
        "Rosa Delgado with another birth date."
    ),
    confirm_prompt="Press Enter to run the program on that referral",
    act3_running="Running the program on the referral, then reading OpenEMR's charts",
    run_detail_template=(
        "run {index}: execution {execution}, transaction {transaction}, record "
        "checks {confirmed}/{required} confirmed through OpenEMR's REST API, "
        "{records} chart(s) for this referral in OpenEMR's database; report {report}"
    ),
    record_noun="chart",
    stopped="Stopped before saving: possible duplicate",
    act1_live=False,
    compiled_template=(
        "The program compiled from it: {steps} steps, certified under clinical-write."
    ),
    why_stopped=(
        "OpenEMR's duplicate check found an existing chart. The program saves "
        "only when it finds none, so it stopped before saving."
    ),
    why_saved_anyway="OpenAdapt stopped, but a new chart is in OpenEMR. Check it.",
    aha_stopped=(
        "The demonstration clicked Confirm Create New Patient here. Replaying "
        "those clicks would have saved a possible duplicate. OpenAdapt stopped."
    ),
    screen_default="OpenEMR's duplicate check, listing a matching chart",
    screen_crop=(204, 30, 1078, 262),
    ready="OpenEMR ready",
    ready_detail="OpenEMR 8.0.0.3 in Docker, synthetic data",
    record_title="OpenEMR's record",
)

SCENES = {"mockmed": MOCKMED, "openemr": OPENEMR}


__all__ = ["MOCKMED", "OPENEMR", "SCENES", "Scene"]
