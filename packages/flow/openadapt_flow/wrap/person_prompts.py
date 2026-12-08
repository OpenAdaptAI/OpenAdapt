"""The one admit question ``wrap --person`` asks after the agent's first run.

Before the run the person allowed the agent to do the task once
(:mod:`openadapt_flow.wrap.person_authorization`). After it, compile-agent
needs three things from them: the record checks confirmed, the steps
reviewed, and the program admitted after its canary. ``wrap`` asks one
question for all three, "admit this program if its test save verifies?",
and shows the checks, the steps and the canary result as information:

- the save gate during the run allows the one save the person allowed,
  after the right-record check passes, and refuses any further save;
- confirming the checks asks the admit question;
- the step review and the admission go through on that answer, and the
  admission is reached only after the canary ended VERIFIED.

When the checks were confirmed on an earlier attempt, the question is asked
at the step review instead, so every run that admits asks it once.
Everything goes to stderr, so stdout stays the run's JSON result.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

QUESTION = "Admit this program if its test save verifies? [y/N] "


@dataclass
class PersonPrompts:
    """The callbacks compile-agent calls, for one ``wrap --person`` run."""

    person: str
    ask: Callable[[str], str]
    out: Callable[[str], None] = field(
        default=lambda line: print(line, file=sys.stderr)
    )
    agreed: Optional[bool] = None
    saves: int = 0

    def _question(self) -> bool:
        if self.agreed is None:
            self.agreed = self.ask(QUESTION).strip().lower() in ("y", "yes")
        return self.agreed

    def hold(self, request: Any) -> bool:
        """The save gate during run 1: the one save the person allowed."""

        self.saves += 1
        what = f"{request.control!r} with {', '.join(request.identity)} on screen"
        if self.saves > 1:
            self.out(f"Refused a second save ({what}): you allowed one.")
            return False
        self.out(f"The agent pressed {what}.")
        return True

    def offer(self, proposed: dict[str, Any]) -> Optional[str]:
        """Confirm the record checks: this is where the admit question is asked."""

        self.out("")
        self.out("The agent's save was read back. From now on a run is VERIFIED only")
        self.out("when a new record matches:")
        for effect in proposed["effects"]:
            for name, value in effect["match"].items():
                self.out(f"  {name} = {value}")
        params = ", ".join(proposed["params"]) or "none"
        self.out(f"Inputs each run supplies: {params}")
        return self.person if self._question() else None

    def review(self, stage: str, shown: dict[str, Any]) -> bool:
        """The step review and the admission, on the one answer."""

        if stage == "review":
            self.out("The program's steps:")
            for step in shown["steps"]:
                self.out(f"  {step.get('action')} {step.get('intent') or ''}".rstrip())
            if self.agreed is None:
                return self._question()
            if self.agreed:
                self.out("Running a test save before admitting it...")
            return bool(self.agreed)
        for canary in shown["canaries"]:
            stamp = canary.get("stamp") or {}
            # The suffix tells the person which record the test save made.
            suffix = (
                f" ({stamp['param']} ends in {stamp['suffix']})"
                if stamp.get("param") and stamp.get("suffix")
                else ""
            )
            self.out(
                f"Test save: {canary['status']}, receipt "
                f"{canary['receipt_outcome']}{suffix}"
            )
        if self.agreed:
            self.out("Admitting it.")
        return bool(self.agreed)
