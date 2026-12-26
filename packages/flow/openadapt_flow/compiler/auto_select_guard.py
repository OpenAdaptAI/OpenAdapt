"""Compiler guard against transient auto-selected row headers (rdp_avc_real Cause 2).

When an application's Search action automatically highlights/selects the first
matching row in a list, a screen-change miner can compile the auto-selected
row's header text (for example ``"Patient: Neil Sorenson"`` or
``"Ticket #1042"``) as a ``TEXT_PRESENT`` postcondition on the Search step.
When a later run has a decoy or newly-arrived record above the target row,
Search auto-selects the decoy, the transient header check fails, and the run
stops falsely even though the **next step** explicitly clicks the target row
using its parameterized identity.

This general-purpose pass prunes only that exact defect class:

* Step ``i`` is a non-consequential step (not marked consequential / no
  verified write effect) that has a ``TEXT_PRESENT`` postcondition whose text
  contains a parameterized or recorded row-identity value, AND
* Step ``i + 1`` explicitly selects a row/item via ``target_param`` (or
  carries its own record-specific identity/postcondition check for the same
  parameter value).

Safety invariants preserved:
* Never removes postconditions from consequential/write steps.
* Never removes ``exact=True`` empty-result guards (``empty_result_guard``).
* Never removes postconditions unless the immediately following step
  explicitly selects or verifies the target record.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from openadapt_flow.ir import Postcondition, PostconditionKind, Step, Workflow


@dataclass(frozen=True)
class PrunedAutoSelectCheck:
    """Audit record for one pruned transient auto-selected header check."""

    step_index: int
    step_id: str
    removed_text: str
    superseded_by_step_id: str


def _is_consequential_step(step: Step) -> bool:
    """Return True if ``step`` may perform a consequential write."""
    if getattr(step, "consequential", False):
        return True
    if getattr(step, "requires_approval", False):
        return True
    if getattr(step, "effects", None):
        return True
    return False


def _next_step_selects_target(next_step: Step) -> bool:
    """Return True when ``next_step`` explicitly selects a parameterized target."""
    return bool(getattr(next_step, "target_param", None))


def _text_mentions_any(text: str, needles: Iterable[str]) -> bool:
    low = text.lower()
    for needle in needles:
        n = needle.strip().lower()
        if len(n) >= 3 and n in low:
            return True
    return False


def prune_transient_autoselect_checks(
    workflow: Workflow,
    *,
    recorded_param_values: Optional[Iterable[str]] = None,
) -> tuple[Workflow, list[PrunedAutoSelectCheck]]:
    """Return a copy of ``workflow`` with transient auto-select header checks pruned.

    ``recorded_param_values`` are the concrete demonstration values (e.g.
    ``["Neil Sorenson", "TKT-1042"]``) that appeared in the recording. Any
    non-exact ``TEXT_PRESENT`` postcondition on step ``i`` mentioning one of
    those values (or a ``{param}`` placeholder) is pruned **only** when step
    ``i`` is non-consequential and step ``i + 1`` explicitly selects the target
    record.
    """
    steps = list(workflow.steps)
    if len(steps) < 2:
        return workflow, []

    needles: list[str] = list(recorded_param_values or ())
    raw_specs = getattr(workflow, "param_specs", None) or {}
    if isinstance(raw_specs, dict):
        for name, spec in raw_specs.items():
            if name:
                needles.append("{" + str(name) + "}")
            example = getattr(spec, "example", None)
            if isinstance(example, str) and example.strip():
                needles.append(example.strip())
    else:
        for spec in raw_specs:
            name = getattr(spec, "name", None)
            if name:
                needles.append("{" + str(name) + "}")
            example = getattr(spec, "example", None)
            if isinstance(example, str) and example.strip():
                needles.append(example.strip())

    pruned: list[PrunedAutoSelectCheck] = []
    updated_steps: list[Step] = []

    for idx, step in enumerate(steps):
        if (
            idx + 1 >= len(steps)
            or _is_consequential_step(step)
            or getattr(step, "target_param", None)
        ):
            updated_steps.append(step)
            continue

        next_step = steps[idx + 1]
        if not _next_step_selects_target(next_step):
            updated_steps.append(step)
            continue

        kept: list[Postcondition] = []
        changed = False
        for pc in step.expect:
            if (
                pc.kind == PostconditionKind.TEXT_PRESENT
                and not pc.exact
                and pc.text
                and _text_mentions_any(pc.text, needles)
            ):
                pruned.append(
                    PrunedAutoSelectCheck(
                        step_index=idx,
                        step_id=step.id,
                        removed_text=pc.text,
                        superseded_by_step_id=next_step.id,
                    )
                )
                changed = True
            else:
                kept.append(pc)

        if changed:
            updated_steps.append(step.model_copy(update={"expect": kept}))
        else:
            updated_steps.append(step)

    if not pruned:
        return workflow, []
    return workflow.model_copy(update={"steps": updated_steps}), pruned
