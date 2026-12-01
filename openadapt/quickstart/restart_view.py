"""The words for Act 3 on MockMed (stop mid-batch, restart), for both views.

Every line is built from :class:`~openadapt.quickstart.restart.RestartFacts`,
so a run that goes another way prints what happened, not the plan.
"""

from __future__ import annotations

from typing import Any, Optional

from openadapt.quickstart.restart import NoteRun, RestartFacts, says_verified

#: Width of the note column, so the statuses line up.
NOTE_WIDTH = 34


def _seconds(value: float) -> str:
    return f"{value:.1f}s"


def note_status(run: NoteRun, marks: Any) -> str:
    """One note's result: checked, skipped by the ledger, or what stopped it."""

    if run.skipped:
        done = says_verified(run.ledger_outcome)
        why = (
            "logged as saved before the kill"
            if done
            else "logged as started before the kill"
        )
        return f"{marks.dot} SKIPPED: {why}"
    if run.checked:
        return f"{marks.ok} VERIFIED"
    return f"{marks.stop} STOPPED: {run.transaction_outcome or run.execution_outcome}"


def note_row(run: NoteRun, total: int, marks: Any) -> str:
    return (
        f"{run.index}/{total}  {run.note:<{NOTE_WIDTH}} "
        f"{note_status(run, marks)}  {_seconds(run.seconds)}"
    )


def stop_line(facts: RestartFacts, marks: Any) -> str:
    if not facts.killed:
        return f"{marks.no} The runner was still running; it was not stopped"
    count = len(facts.before)
    after = f"after note {count}" if count else "before any note"
    how = "with SIGKILL" if facts.signal else "hard"
    return f"{marks.stop} Runner killed {how} {after}, before note {count + 1}"


def copies_line(facts: RestartFacts) -> str:
    """How many encounters show each note on its reopened chart."""

    if not facts.copies:
        return "not reopened"
    if any(count is None for count in facts.copies):
        return "the chart couldn't be read"
    parts = []
    for index, count in enumerate(facts.copies, 1):
        noun = "encounter" if count == 1 else "encounters"
        parts.append(f"note {index}: {count} {noun}")
    # The demo app drops a save whose key it already holds, so a count of 1
    # alone can't rule out a resend. Say "once" only when the restart report
    # shows note 1 skipped with no actions (``held``).
    if facts.held and all(count == 1 for count in facts.copies):
        return "each note appears once"
    return ", ".join(parts)


def why_line(facts: RestartFacts) -> str:
    if facts.held:
        return (
            "OpenAdapt logs each note on disk before saving it and marks it "
            "done after checking it. After the restart, the log showed note 1 "
            "as done, so it was skipped."
        )
    if facts.restart_error:
        return (
            f"The restart stopped with an error ({facts.restart_error}). The "
            "reports say what each run did."
        )
    return "The restart didn't go as expected. The reports say what each run did."


def summary_line(facts: RestartFacts) -> Optional[str]:
    """The one-line summary, only when the run showed all of it."""

    if not facts.held:
        return None
    if facts.copies and all(count == 1 for count in facts.copies):
        return None  # "each note appears once" already says it
    return (
        "The runner was killed partway through the batch. On restart, "
        "OpenAdapt sent no save for note 1 and saved note 2."
    )


def skipped_line(facts: RestartFacts) -> str:
    return f"Skipped this part: {facts.error}."


def detail_lines(facts: RestartFacts) -> list[str]:
    """Act 3's engine detail, for ``--verbose``."""

    lines = [f"ledger {facts.ledger}"]
    for label, runs in (("before the stop", facts.before), ("restart", facts.after)):
        for run in runs:
            lines.append(
                f"{label}, note {run.index}: execution {run.execution_outcome}, "
                f"transaction {run.transaction_outcome}, idempotent replay "
                f"{run.skipped}, ledger outcome {run.ledger_outcome}, "
                f"{run.actions} actions; report {run.report_md}"
            )
    return lines


def plain_lines(facts: RestartFacts, marks: Any) -> list[str]:
    """Act 3's result as plain lines (the plain view indents them)."""

    if facts.error:
        return [skipped_line(facts)]
    total = len(facts.notes)
    lines = [note_row(run, total, marks) for run in facts.before]
    lines.append(stop_line(facts, marks))
    lines.append("After restart:")
    lines.extend(note_row(run, total, marks) for run in facts.after)
    lines.append(f"Reopened the records: {copies_line(facts)}")
    if not facts.held:
        lines.append(f"Why: {why_line(facts)}")
    return lines


__all__ = [
    "copies_line",
    "detail_lines",
    "note_row",
    "note_status",
    "plain_lines",
    "skipped_line",
    "stop_line",
    "summary_line",
    "why_line",
]
