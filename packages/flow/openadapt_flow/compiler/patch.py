"""Apply reviewed edits to a linear Flow candidate in memory.

Step IDs refer to the original compilation throughout a patch. Never renumber
them or edit the recording, asset files, or the active qualification in place.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from openadapt_flow import sealed_set
from openadapt_flow.compiler.annotate import is_credential_label
from openadapt_flow.compiler.cleanup import (
    network_writes,
    protected_positions,
    safety_label,
)
from openadapt_flow.ir import (
    ActionKind,
    Guard,
    ParamKind,
    ParamSpec,
    Postcondition,
    PostconditionKind,
    Predicate,
    PredicateKind,
    Step,
    Workflow,
)
from openadapt_flow.narration import step_id_for_event
from openadapt_flow.qualification import (
    _inferred_action_classification,
    _touch,
    workflow_contract_sha256,
)
from openadapt_flow.risk import DISMISS_PREFIX, step_text
from openadapt_flow.run_gate import is_consequential

Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
StepId = Annotated[str, Field(min_length=1, max_length=128)]
Text = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class _Frozen(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        strict=True,
        populate_by_name=True,
        serialize_by_alias=True,
    )


class _Single(_Frozen):
    step_id: StepId


class PruneStep(_Single):
    op: Literal["prune_step"] = "prune_step"


class KeepStep(_Single):
    op: Literal["keep_step"] = "keep_step"


class CollapseBacktrack(_Frozen):
    op: Literal["collapse_backtrack"] = "collapse_backtrack"
    step_ids: tuple[StepId, ...] = Field(min_length=2)


class ParameterizeLiteral(_Single):
    op: Literal["parameterize_literal"] = "parameterize_literal"
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    kind: Literal["string", "date", "number", "boolean", "enum"] = "string"
    choices: tuple[Text, ...] = ()


class MarkSave(_Single):
    op: Literal["mark_save"] = "mark_save"


class AddGuard(_Single):
    """A required screen predicate. A failed predicate can only halt."""

    op: Literal["add_guard"] = "add_guard"
    text: Text
    kind: Literal["text_present", "text_absent"] = "text_present"


class AddReadbackCheck(_Single):
    """An exact on-screen check. Independent effect requirements still apply."""

    op: Literal["add_readback_check"] = "add_readback_check"
    expected_text: Text


PatchOp = Annotated[
    PruneStep
    | KeepStep
    | CollapseBacktrack
    | ParameterizeLiteral
    | MarkSave
    | AddGuard
    | AddReadbackCheck,
    Field(discriminator="op"),
]


def recording_sha256(recording: Path) -> str:
    """Bind names and file contents, including the original frames and sidecars."""
    # Match sealed_set.list_files, which resolves the parent (including
    # /tmp on macOS) and keeps the recording entry's own name.
    root = recording.parent.resolve() / recording.name
    if not sealed_set.is_file(root / "events.jsonl"):
        raise ValueError("Recording has no trace")
    files = [
        (
            f.relative_to(root).as_posix(),
            hashlib.sha256(sealed_set.read_bytes(f)).hexdigest(),
        )
        for f in sealed_set.list_files(root)
    ]
    return hashlib.sha256(
        json.dumps(sorted(files), separators=(",", ":")).encode()
    ).hexdigest()


class WorkflowPatch(_Frozen):
    schema_id: Literal["openadapt.workflow-patch/v1"] = Field(
        default="openadapt.workflow-patch/v1", alias="schema"
    )
    base_contract_sha256: Digest
    base_revision_sha256: Digest | None = None
    base_recording_sha256: Digest | None = None
    ops: tuple[PatchOp, ...] = Field(min_length=1, max_length=1000)

    @classmethod
    def for_workflow(
        cls,
        workflow: Workflow,
        ops: tuple[PatchOp, ...],
        *,
        recording: Path | None = None,
    ) -> WorkflowPatch:
        return cls(
            base_contract_sha256=workflow_contract_sha256(workflow),
            base_revision_sha256=workflow.qualification.revision_digest()
            if workflow.qualification
            else None,
            base_recording_sha256=recording_sha256(recording) if recording else None,
            ops=ops,
        )


class PatchCandidate(_Frozen):
    patch: WorkflowPatch
    workflow: Workflow
    # Only qualification can issue a new certified contract.
    workflow_contract_sha256: None = None
    requires_requalification: Literal[True] = True


def _protected(workflow: Workflow, step: Step) -> bool:
    anchor = step.anchor
    if anchor and (
        anchor.identity_template
        or anchor.context_text
        or anchor.structured_identity
        or anchor.record_key
        or anchor.identifier_crop
        or anchor.identifier_region
        or anchor.form_identity
        or anchor.dialog_row
        or anchor.structured_row
        or (
            anchor.structural
            and (
                (anchor.structural.role or "").casefold()
                in {"dialog", "alert", "alertdialog"}
                or safety_label(anchor.structural.selector or "")
            )
        )
    ):
        return True
    project = workflow.qualification
    if project:
        classification = project.action_classifications.get(step.id)
        if (
            step.id in project.identity_policies
            or step.id in project.entity_labels
            or (classification and classification.classification.value != "read_only")
            or any(
                target.step_id == step.id
                for case in project.cases
                for target in case.action_targets
            )
            or any(
                case.fault_target and case.fault_target.step_id == step.id
                for case in project.cases
            )
        ):
            return True
    return bool(
        step.action
        not in {
            ActionKind.CLICK,
            ActionKind.DOUBLE_CLICK,
            ActionKind.TYPE,
            ActionKind.KEY,
            ActionKind.HOTKEY,
            ActionKind.SCROLL,
        }
        or step.identity_armed
        or step.target_param
        or step.guard
        or step.wait_until
        or step.read
        or step.read_gate
        or step.secret
        or step.param
        or step.one_time
        or step.dialog
        or step.surface
        or step.opens
        or step.closes_surface
        or step.choice
        or step.native_selection
        or step.hover
        or step.submit_binding
        or step.submit_binding_unbound_reason
        or step.api_binding
        or step.effects
        or any(pc.kind != PostconditionKind.REGION_STABLE for pc in step.expect)
        or step.risk_review_required
        or is_consequential(step, workflow)
        or (step.risk_explanation or "").startswith(DISMISS_PREFIX)
        or safety_label(step.id)
        or safety_label(step_text(step))
        or is_credential_label(step.field_label)
    )


class PatchSafetyLinter:
    """Validate all operations against the same unedited parent before applying any."""

    @staticmethod
    def check(
        workflow: Workflow, patch: WorkflowPatch, *, recording: Path | None = None
    ) -> None:
        if (
            workflow.program
            or workflow.subflows
            or workflow.surfaces
            or workflow.undo_steps
        ):
            raise ValueError("Only single-surface linear workflows can be patched")
        if (
            WorkflowPatch.for_workflow(workflow, patch.ops, recording=recording)
            != patch
        ):
            raise ValueError("Stale workflow, qualification revision or recording")
        steps = workflow.steps
        positions = {step.id: i for i, step in enumerate(steps)}
        if len(positions) != len(steps):
            raise ValueError("Ambiguous step IDs")
        protected = {s.id for s in steps if _protected(workflow, s)}
        if workflow.qualification:
            protected.update(p.step_id for p in workflow.qualification.effect_policies)
        # A visual assertion after a save may be its only verification.
        marked = {op.step_id for op in patch.ops if isinstance(op, MarkSave)}
        saved = False
        for step in steps:
            if saved and step.expect:
                protected.add(step.id)
            saved |= step.id in marked or is_consequential(step, workflow)
        if recording:
            from openadapt_flow.compiler.distill import _load

            events = _load(recording)
            if len({e["i"] for e in events}) != len(events):
                raise ValueError("Ambiguous source event IDs")
            for pos in protected_positions(events) | network_writes(recording, events):
                protected.add(step_id_for_event(events[pos]["i"]))

        touched: dict[str, set[str]] = {}
        removed: set[str] = set()
        for op in patch.ops:
            ids = op.step_ids if isinstance(op, CollapseBacktrack) else (op.step_id,)
            if any(k not in positions for k in ids):
                raise ValueError("Unknown step in patch")
            start = positions[ids[0]]
            if tuple(s.id for s in steps[start : start + len(ids)]) != ids:
                raise ValueError("Backtrack must be contiguous and in source order")
            for k in ids:
                actions = touched.setdefault(k, set())
                if op.op in actions or (
                    actions
                    and (actions | {op.op})
                    not in (
                        {"mark_save", "add_readback_check"},
                        {"parameterize_literal", "add_guard"},
                    )
                ):
                    raise ValueError("Conflicting patch operations")
                actions.add(op.op)
                if (
                    isinstance(op, (PruneStep, CollapseBacktrack, ParameterizeLiteral))
                    and k in protected
                ):
                    raise ValueError(f"Cannot change protected step {k}")
                if isinstance(op, (PruneStep, CollapseBacktrack)):
                    removed.add(k)
        if len(removed) == len(steps):
            raise ValueError("An empty workflow cannot be qualified")
        for i, step in enumerate(steps[:-1]):
            if step.id not in removed:
                continue
            if step.action in {ActionKind.CLICK, ActionKind.DOUBLE_CLICK}:
                following = next(
                    (s for s in steps[i + 1 :] if s.id not in removed), None
                )
                if following and following.action in {
                    ActionKind.TYPE,
                    ActionKind.KEY,
                    ActionKind.HOTKEY,
                    ActionKind.SELECT_OPTION,
                }:
                    raise ValueError("Cannot remove focus before keyboard input")


def apply_patch(
    workflow: Workflow, patch: WorkflowPatch, *, recording: Path | None = None
) -> PatchCandidate:
    """Return a draft. It has no manifest, previous test results or authority."""
    from openadapt_flow.compiler.compile import lint_param_leakage

    # Revalidate even model_copy(update=...) and constructed nested operations.
    patch = WorkflowPatch.model_validate_json(patch.model_dump_json())
    PatchSafetyLinter.check(workflow, patch, recording=recording)
    draft = Workflow.model_validate(workflow.model_dump())
    draft.manifest = None
    draft.registry = None
    by_id = {s.id: s for s in draft.steps}
    literals: list[str] = []
    for op in patch.ops:
        if isinstance(op, CollapseBacktrack):
            for k in op.step_ids:
                del by_id[k]
            continue
        step = by_id[op.step_id]
        if isinstance(op, PruneStep):
            del by_id[step.id]
        elif isinstance(op, ParameterizeLiteral):
            if step.action != ActionKind.TYPE or not step.text:
                raise ValueError("Expected a literal input")
            if (
                op.name in draft.params
                or op.name in draft.param_specs
                or op.name in draft.secret_params
                or safety_label(op.name)
                or is_credential_label(op.name)
            ):
                raise ValueError("Invalid or occupied input name")
            if (op.kind == "enum") != bool(op.choices) or (
                op.choices and step.text not in op.choices
            ):
                raise ValueError("Choices must cover the demonstrated enum value")
            draft.param_specs[op.name] = ParamSpec(
                name=op.name, type=ParamKind(op.kind), choices=list(op.choices)
            )
            literals.append(step.text)
            step.param, step.text, step.intent = op.name, None, f"Enter {op.name}"
        elif isinstance(op, MarkSave):
            if step.action not in {
                ActionKind.CLICK,
                ActionKind.DOUBLE_CLICK,
                ActionKind.KEY,
            }:
                raise ValueError("Expected a commit control")
            step.risk = "irreversible"
            step.risk_explanation = "Marked as a save during review"
        elif isinstance(op, AddGuard):
            if step.guard or step.api_binding:
                raise ValueError("Cannot replace or bypass a guard")
            step.guard = Guard(
                predicate=Predicate(kind=PredicateKind(op.kind), text=op.text)
            )
        elif isinstance(op, AddReadbackCheck):
            if not is_consequential(step, draft) or step.api_binding:
                raise ValueError("A screen check needs a preceding GUI save")
            step.expect.append(
                Postcondition(
                    kind=PostconditionKind.TEXT_PRESENT,
                    text=op.expected_text,
                    exact=True,
                )
            )
    draft.steps = list(by_id.values())
    if literals and lint_param_leakage(draft, tuple(literals)):
        raise ValueError(
            "A demonstrated literal remains in a check or anchor. Recompile the recording."
        )
    project = draft.qualification
    if project:
        _touch(project, project.revision_digest())
        for case in project.cases:
            case.results.clear()
        project.action_classifications = {
            s.id: _inferred_action_classification(s) for s in draft.steps
        }
    Workflow.model_validate(draft.model_dump())
    return PatchCandidate(patch=patch, workflow=draft)
