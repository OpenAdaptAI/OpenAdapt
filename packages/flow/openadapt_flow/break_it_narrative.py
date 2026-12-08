"""Print the ``tutorial --break-it`` story from the halted run's own evidence.

``openadapt-flow tutorial --break-it`` reruns the certified bundle against a
save that drops the typed note. This module prints what that run saw on
screen, what reading the record back found, and what the engine did.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from openadapt_flow.tutorial import BreakItResult


def print_break_it_narrative(broken: BreakItResult) -> None:
    """Tell the caught-fault story from the halted run's own evidence.

    Every fact printed here was read back from the broken run's report or the
    fault server's ground-truth store by ``run_tutorial``; nothing is scripted.
    """
    claim = (
        "every on-screen check passed, including the saved message"
        if broken.screen_claimed_success
        else "the saved message did not appear"
    )
    if broken.screen_claim_text:
        claim += f'\n                       (observed on screen: "{broken.screen_claim_text}")'
    print(
        "\n--- break-it: the same certified bundle, with a save that drops the note ---"
    )
    print(
        f"\n  Injected fault:      {broken.fault!r} -- the app saves the encounter "
        "but drops the typed note"
    )
    print(f"  On screen:           {claim}")
    print(
        "  The verifier found:  "
        f"{broken.effects_refuted}/{broken.effects_required} declared effect(s) "
        "REFUTED by reading the record\n"
        "                       back: "
        f"{broken.system_of_record_records} encounter(s), "
        f"{broken.notes_as_typed} with the note as typed"
    )
    print(
        f"  The engine did:      {broken.execution_outcome} at the consequential "
        "step instead of claiming\n"
        f"                       success (transaction: {broken.transaction_outcome}, "
        f"billable: {'yes' if broken.transaction_billable else 'no'})"
    )
    from openadapt_flow.plain_outcome import plain_result

    plain = plain_result(broken.transaction_outcome, broken.execution_outcome)
    print(f"  Result:              {plain.label}. {plain.meaning}")
    if broken.system_of_record_records and not broken.notes_as_typed:
        found = "the encounter with its note blank"
    else:
        found = "something other than what was typed"
    print(
        "\n  The screen looked the same as a good save. The record read back held"
        f"\n  {found}, so the engine stopped instead of reporting done."
    )
    print(f"\n  Engine's own words:  {broken.halt_reason}")
    print(
        "\nCaught-fault evidence (local report, NOT a success receipt):\n"
        f"  {broken.report_path}"
    )
    print(
        "\nNo shareable receipt for the halted run: only VERIFIED runs may use "
        "the\nsuccess rail. The halt itself is the demonstration."
    )
    from openadapt_flow.cli_hints import command

    print(
        "\nSee both runs side by side on one page:\n"
        f"  {command('demo')}\n"
        "\nNext: record your own workflow:\n"
        f"  {command('record --backend web --url https://your-test-app.example --out my-task')}"
    )
