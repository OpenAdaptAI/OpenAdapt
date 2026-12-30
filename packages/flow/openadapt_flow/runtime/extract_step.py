"""Run an EXTRACT step: read the page's rows into ``StepResult.extraction``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Optional

from openadapt_flow.records.web import ExtractHalt, extract_records

if TYPE_CHECKING:
    from openadapt_flow.ir import Step, StepResult, Workflow


def act(
    replayer: Any,
    step: "Step",
    workflow: "Workflow",
    params: Mapping[str, Any],
    result: "StepResult",
) -> Optional[str]:
    """Read the rows; return why not. Zero model calls."""

    spec = step.extract
    if spec is None:
        result.failure_category = "runtime_failure"
        return f"Step '{step.id}' ({step.intent}) does not say what to extract"

    def authorize() -> Optional[str]:
        refusal = replayer._delivery_authorization_refusal(
            workflow, params, step, result
        )
        if refusal is None:
            result.delivery_attempted = True
        return refusal

    def check_active() -> Optional[str]:
        from openadapt_flow.runtime.human_yield import check_step_yield

        if check_step_yield(replayer._yield_monitor, step) is not None:
            return "execution stopped"
        return replayer._managed_dispatch_refusal()

    try:
        extraction = extract_records(
            replayer.backend,
            spec,
            params=params,
            run_id=replayer._run_id,
            timeout_s=step.timeout_s,
            authorize=authorize,
            check_active=check_active,
        )
    except ExtractHalt as exc:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            f"Step '{step.id}' ({step.intent}) could not read the page "
            f"({exc}). Halting for a person"
        )
    result.extraction = extraction
    result.actuation = "read"
    # A later step's read_gate sees these values. One record answers to its
    # field names; rows of a list carry their row number, so a gate that names
    # a field never takes some other row's value.
    for number, record in enumerate(extraction.rows, start=1):
        for read in record.fields:
            name = read.field
            if spec.rows != "single":
                name = f"{extraction.schema_name}[{number}].{read.field}"
            replayer._field_reads[name] = read.model_copy(update={"field": name})
    return None
