"""Compiler guard against transient auto-selected row headers (rdp_avc_real Cause 2).

When an application's Search action automatically highlights/selects the first
matching row in a list, a screen-change miner can compile the auto-selected
row's header text (for example ``"Patient: Neil Sorenson"`` or
``"Ticket #1042"``) as a ``TEXT_PRESENT`` postcondition on the Search step.
When a later run has a decoy or newly-arrived record above the target row,
Search auto-selects the decoy, the transient header check fails, and the run
stops falsely even though the **next step** explicitly clicks the target row
using its parameterized identity.

This general-purpose pass prunes only that exact defect class across both
linear ``workflow.steps`` and induced ``workflow.program`` / ``workflow.subflows``:

* Step ``i`` is a non-consequential step (per :func:`openadapt_flow.run_gate.is_consequential`,
  without unresolved ``risk_review_required``, ``effects``, or ``api_binding``)
  that has a non-exact ``TEXT_PRESENT`` postcondition whose text mentions the
  specific parameter value targeted by the immediately following step, AND
* Step ``i + 1`` explicitly selects a row/item via ``target_param``.

Safety invariants preserved:
* Never removes postconditions from consequential/write steps or steps requiring
  risk review.
* Never removes ``exact=True`` empty-result guards (``empty_result_guard``).
* Never removes postconditions tied to unrelated parameters.
* Never removes postconditions unless the immediately following step explicitly
  selects the target record via ``target_param``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional

from openadapt_flow.ir import (
    Postcondition,
    PostconditionKind,
    ProgramGraph,
    State,
    StateKind,
    Step,
    Workflow,
)
from openadapt_flow.run_gate import is_consequential


@dataclass(frozen=True)
class PrunedAutoSelectCheck:
    """Audit record for one pruned transient auto-selected header check."""

    step_index: int
    step_id: str
    removed_text: str
    superseded_by_step_id: str
    target_param: str = ""


def _is_consequential_step(step: Step, workflow: Optional[Workflow] = None) -> bool:
    """Return True if ``step`` may perform a consequential write or needs risk review."""
    if getattr(step, "consequential", False):
        return True
    if getattr(step, "requires_approval", False):
        return True
    if getattr(step, "risk", "reversible") == "irreversible":
        return True
    if getattr(step, "risk_review_required", False):
        return True
    if getattr(step, "effects", None):
        return True
    if getattr(step, "api_binding", None) is not None:
        return True
    if is_consequential(step, workflow, require_current_risk_certification=False):
        return True
    return False


def _next_step_target_param(next_step: Step) -> Optional[str]:
    """Return the target_param name if ``next_step`` explicitly selects a row/item."""
    tp = getattr(next_step, "target_param", None)
    return str(tp) if isinstance(tp, str) and tp.strip() else None


def _text_mentions_any(text: str, needles: Iterable[str]) -> bool:
    for needle in needles:
        n = needle.strip()
        if len(n) < 3:
            continue
        if n.startswith("{") and n.endswith("}"):
            if n.lower() in text.lower():
                return True
        else:
            pat = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
            if pat.search(text) is not None:
                return True
    return False


def _needles_for_param(
    workflow: Workflow,
    target_param: str,
    *,
    recorded_param_values: Optional[Iterable[str]] = None,
    recorded_param_values_by_param: Optional[Mapping[str, Iterable[str]]] = None,
) -> list[str]:
    """Collect candidate identity strings belonging specifically to ``target_param``."""
    needles: list[str] = ["{" + target_param + "}"]

    # Explicit per-parameter mapping takes precedence so unrelated params never match.
    if recorded_param_values_by_param is not None:
        for val in recorded_param_values_by_param.get(target_param, ()):
            if isinstance(val, str) and val.strip():
                needles.append(val.strip())
    elif recorded_param_values is not None:
        for val in recorded_param_values:
            if isinstance(val, str) and val.strip():
                needles.append(val.strip())

    raw_specs = getattr(workflow, "param_specs", None) or {}
    if isinstance(raw_specs, dict):
        spec = raw_specs.get(target_param)
        if spec is not None:
            example = getattr(spec, "example", None)
            if isinstance(example, str) and example.strip():
                needles.append(example.strip())
    else:
        for spec in raw_specs:
            if getattr(spec, "name", None) == target_param:
                example = getattr(spec, "example", None)
                if isinstance(example, str) and example.strip():
                    needles.append(example.strip())

    # Include concrete worklist column values from induced data_sources for target_param.
    data_sources = getattr(workflow, "data_sources", None) or {}
    if isinstance(data_sources, dict):
        for rel in data_sources.values():
            rows = getattr(rel, "rows", None) or ()
            for row in rows:
                if isinstance(row, Mapping) and target_param in row:
                    v = row[target_param]
                    if isinstance(v, str) and v.strip():
                        needles.append(v.strip())

    return needles


def _prune_step_against_next(
    workflow: Workflow,
    step_index: int,
    step: Step,
    next_step: Step,
    *,
    recorded_param_values: Optional[Iterable[str]] = None,
    recorded_param_values_by_param: Optional[Mapping[str, Iterable[str]]] = None,
) -> tuple[Step, list[PrunedAutoSelectCheck]]:
    if _is_consequential_step(step, workflow) or _next_step_target_param(step):
        return step, []
    target_param = _next_step_target_param(next_step)
    if not target_param:
        return step, []

    needles = _needles_for_param(
        workflow,
        target_param,
        recorded_param_values=recorded_param_values,
        recorded_param_values_by_param=recorded_param_values_by_param,
    )
    kept: list[Postcondition] = []
    pruned: list[PrunedAutoSelectCheck] = []
    for pc in step.expect:
        if (
            pc.kind == PostconditionKind.TEXT_PRESENT
            and not pc.exact
            and pc.text
            and _text_mentions_any(pc.text, needles)
        ):
            pruned.append(
                PrunedAutoSelectCheck(
                    step_index=step_index,
                    step_id=step.id,
                    removed_text=pc.text,
                    superseded_by_step_id=next_step.id,
                    target_param=target_param,
                )
            )
        else:
            kept.append(pc)
    if not pruned:
        return step, []
    return step.model_copy(update={"expect": kept}), pruned


def _prune_program(
    workflow: Workflow,
    program: ProgramGraph,
    *,
    recorded_param_values: Optional[Iterable[str]] = None,
    recorded_param_values_by_param: Optional[Mapping[str, Iterable[str]]] = None,
) -> tuple[ProgramGraph, list[PrunedAutoSelectCheck]]:
    updated_states: dict[str, State] = dict(program.states)
    pruned_all: list[PrunedAutoSelectCheck] = []
    modified = False

    for idx, (state_id, state) in enumerate(program.states.items()):
        if state.kind != StateKind.ACTION or state.step is None:
            continue
        if len(state.transitions) != 1 or state.transitions[0].guard is not None:
            continue
        nxt_state = program.states.get(state.transitions[0].target)
        if (
            nxt_state is None
            or nxt_state.kind != StateKind.ACTION
            or nxt_state.step is None
        ):
            continue
        new_step, pruned = _prune_step_against_next(
            workflow,
            idx,
            state.step,
            nxt_state.step,
            recorded_param_values=recorded_param_values,
            recorded_param_values_by_param=recorded_param_values_by_param,
        )
        if pruned:
            updated_states[state_id] = state.model_copy(update={"step": new_step})
            pruned_all.extend(pruned)
            modified = True

    if not modified:
        return program, []
    return program.model_copy(update={"states": updated_states}), pruned_all


def prune_transient_autoselect_checks(
    workflow: Workflow,
    *,
    recorded_param_values: Optional[Iterable[str]] = None,
    recorded_param_values_by_param: Optional[Mapping[str, Iterable[str]]] = None,
) -> tuple[Workflow, list[PrunedAutoSelectCheck]]:
    """Return a copy of ``workflow`` with transient auto-select header checks pruned.

    Operates on both linear ``workflow.steps`` and graph-structured
    ``workflow.program`` / ``workflow.subflows`` (where loop induction assigns
    ``step.target_param``). Any non-exact ``TEXT_PRESENT`` postcondition on
    non-consequential step ``i`` mentioning the parameter value targeted by
    step ``i + 1`` is pruned only when step ``i + 1`` explicitly selects the
    target record via ``target_param``.
    """
    pruned_all: list[PrunedAutoSelectCheck] = []
    updates: dict[str, object] = {}

    steps = list(workflow.steps)
    if len(steps) >= 2:
        updated_steps: list[Step] = []
        steps_changed = False
        for idx, step in enumerate(steps):
            if idx + 1 >= len(steps):
                updated_steps.append(step)
                continue
            new_step, pruned = _prune_step_against_next(
                workflow,
                idx,
                step,
                steps[idx + 1],
                recorded_param_values=recorded_param_values,
                recorded_param_values_by_param=recorded_param_values_by_param,
            )
            if pruned:
                steps_changed = True
                pruned_all.extend(pruned)
            updated_steps.append(new_step)
        if steps_changed:
            updates["steps"] = updated_steps

    if workflow.program is not None:
        new_prog, prog_pruned = _prune_program(
            workflow,
            workflow.program,
            recorded_param_values=recorded_param_values,
            recorded_param_values_by_param=recorded_param_values_by_param,
        )
        if prog_pruned:
            updates["program"] = new_prog
            pruned_all.extend(prog_pruned)

    if workflow.subflows:
        new_subflows = dict(workflow.subflows)
        sub_changed = False
        for sf_name, sf_prog in workflow.subflows.items():
            new_sf, sf_pruned = _prune_program(
                workflow,
                sf_prog,
                recorded_param_values=recorded_param_values,
                recorded_param_values_by_param=recorded_param_values_by_param,
            )
            if sf_pruned:
                new_subflows[sf_name] = new_sf
                pruned_all.extend(sf_pruned)
                sub_changed = True
        if sub_changed:
            updates["subflows"] = new_subflows

    if not updates:
        return workflow, []
    return workflow.model_copy(update=updates), pruned_all


__all__ = [
    "PrunedAutoSelectCheck",
    "prune_transient_autoselect_checks",
]
