"""Propose and apply small edits to a recorded workflow, as a new candidate.

Flow owns the rules. ``compiler.cleanup`` suggests steps that look like
mistakes in the recording, and ``compiler.patch`` decides which edits are
allowed. This module turns both into plain rows for the window and saves an
accepted edit as a new local version. The recording and the version it came
from are never written to, and a candidate has no approval: it goes through
Check it again before it can run.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature
from openadapt_desktop.private_fs import ensure_private_dir, make_private_file

CANDIDATE_SCHEMA = "openadapt.desktop.workflow-candidate/v1"

_WHY = {
    "overwrite_input": "You typed something here, then replaced it.",
    "modal_cancel_pair": "You opened this and closed it again without using it.",
    "tab_backtrack": "You opened this tab, then went back.",
    "narrated_mistake_candidate": "You said this step was a mistake while recording.",
    "protected_read_only_check": "This looks like a check you made on purpose.",
    "undone_detour": "You opened another screen, then came back. It may have been a check.",
}
_VERBS = {
    "click": "Click",
    "double_click": "Double-click",
    "right_click": "Right-click",
    "select_option": "Choose",
    "hover": "Point at",
}


class PatchRefused(ValueError):
    """An edit was refused and nothing was saved."""


def _label(step: Any) -> str:
    anchor = step.anchor
    structural = anchor.structural if anchor is not None else None
    for text in (
        structural.name if structural is not None else None,
        anchor.ocr_text if anchor is not None else None,
        step.field_label,
    ):
        if text and text.strip():
            return " ".join(text.split())
    return ""


def describe_step(step: Any) -> str:
    """One plain sentence for a step. A recorded value is never included."""

    action = step.action.value
    label = _label(step)
    if action == "type":
        what = f"the {step.param.replace('_', ' ')}" if step.param else "a fixed value"
        where = step.field_label or label
        return f"Type {what} in “{where}”" if where else f"Type {what}"
    if action in {"key", "hotkey"}:
        keys = [*(getattr(step, "modifiers", None) or []), step.key or ""]
        pressed = " + ".join(str(key) for key in keys if key)
        return f"Press {pressed}" if pressed else "Press a key"
    if action == "scroll":
        return "Scroll the page"
    if action == "wait":
        return "Wait for the screen to settle"
    if action in _VERBS:
        return f"{_VERBS[action]} “{label}”" if label else f"{_VERBS[action]} a spot on the screen"
    words = action.replace("_", " ").capitalize()
    return f"{words}: “{label}”" if label else words


def _badge(step: Any, workflow: Any) -> str | None:
    """Why a protected step matters, as one of five words the window knows."""

    from openadapt_flow import risk
    from openadapt_flow.run_gate import is_consequential

    needs_approval = getattr(risk, "requires_per_save_approval", None)
    if needs_approval is not None and needs_approval(step):
        return "approval"
    if is_consequential(step, workflow):
        return "save"
    if step.identity_armed or (step.anchor is not None and step.anchor.structured_identity):
        return "record_check"
    return "check"


class WorkflowPatchService:
    """Reads a workflow for the step editor and saves accepted edits."""

    def __init__(self, dispatcher: Any) -> None:
        self._dispatcher = dispatcher

    # -------------------------------------------------------------- reading

    def _recording(self, row: Mapping[str, Any]) -> Path | None:
        """The recording this workflow came from, if it is still here.

        A recording that is here but can't be read raises: without it the
        checks it shows would go unprotected.
        """

        from openadapt_flow import sealed_set

        capture_id = row.get("capture_id")
        capture = self._dispatcher.services.db.get_capture(str(capture_id)) if capture_id else None
        path = capture and (capture.get("capture_path") or capture.get("capture_dir"))
        if not path or not Path(path).is_dir():
            return None
        recording = Path(path)
        return recording if sealed_set.is_file(recording / "events.jsonl") else None

    def _open(self, workflow_id: str) -> tuple[Path, str | None, Any, Path | None]:
        from openadapt_desktop import qualification

        row = self._dispatcher.services.db.get_bundle(workflow_id)
        if row is None:
            raise PatchRefused(f"Unknown workflow {workflow_id}")
        bundle = self._dispatcher._qualification_bundle_dir(workflow_id)
        key = self._dispatcher._qualification_bundle_key(workflow_id)
        return bundle, key, qualification._load(bundle, key=key), self._recording(row)

    @staticmethod
    def _refusal(patching: Any, workflow: Any, ops: tuple[Any, ...], recording: Path | None) -> str:
        """Flow's own reason for refusing these edits, or an empty string."""

        try:
            patching.PatchSafetyLinter.check(
                workflow,
                patching.WorkflowPatch.for_workflow(workflow, ops, recording=recording),
                recording=recording,
            )
        except ValueError as exc:
            return str(exc)
        return ""

    def _only_unreviewed(self, patching: Any, workflow: Any) -> set[str]:
        """Steps Flow protects only because nobody has said what they do.

        Flow keeps a step until a person confirms it only reads. Saying it is a
        check would be untrue, so ask Flow again without the review records.
        """

        project = workflow.qualification
        if project is None:
            return set()
        waiting = {
            step_id
            for step_id, item in project.action_classifications.items()
            if item.classification.value == "unknown"
        }
        plain = type(workflow).model_validate(
            {**workflow.model_dump(), "qualification": None, "manifest": None}
        )
        return {
            step.id
            for step in plain.steps
            if step.id in waiting
            and "protected step"
            not in self._refusal(patching, plain, (patching.PruneStep(step_id=step.id),), None)
        }

    def _recorded_checks(self, recording: Path | None) -> set[str]:
        """Steps the recording shows are checks or saves, by the same rules Flow applies."""

        if recording is None:
            return set()
        from openadapt_flow.compiler.distill import _load as load_events
        from openadapt_flow.narration import step_id_for_event

        cleanup = flow_feature("compiler.cleanup")
        events = load_events(recording)
        positions = cleanup.protected_positions(events) | cleanup.network_writes(recording, events)
        return {step_id_for_event(events[position]["i"]) for position in positions}

    def _suggestions(
        self, patching: Any, workflow: Any, recording: Path | None
    ) -> list[dict[str, Any]]:
        """Flow's cleanup proposals as edits, checked by Flow before they are offered."""

        if recording is None:
            return []
        from openadapt_flow.narration import step_id_for_event

        present = {step.id for step in workflow.steps}
        rows: list[dict[str, Any]] = []
        for proposal in flow_feature("compiler.cleanup").propose_cleanup(recording):
            kept = {step_id_for_event(index) for index in proposal.keep}
            involved = [step_id_for_event(index) for index in proposal.events]
            involved = [step_id for step_id in involved if step_id in present]
            removes = [step_id for step_id in involved if step_id not in kept]
            if not removes:
                continue
            row: dict[str, Any] = {
                "id": f"suggestion-{len(rows) + 1}",
                "kind": proposal.kind,
                "why": _WHY.get(proposal.kind, "This may not be needed."),
                "step_ids": involved,
                "advisory": proposal.advisory_only,
                "op": None,
                "refusal": "",
            }
            if not proposal.advisory_only:
                op = (
                    patching.CollapseBacktrack(step_ids=tuple(removes))
                    if len(removes) > 1
                    else patching.PruneStep(step_id=removes[0])
                )
                row["refusal"] = self._refusal(patching, workflow, (op,), recording)
                if row["refusal"]:
                    row["advisory"] = True
                else:
                    row["op"] = op.model_dump(mode="json")
            rows.append(row)
        return rows

    def propose_workflow_cleanup(self, workflow_id: str) -> dict[str, Any]:
        """The step list, which steps are protected, and suggested edits."""

        patching = flow_feature("compiler.patch")
        flow_feature("compiler.cleanup")
        _bundle, _key, workflow, recording = self._open(workflow_id)
        if workflow.steps or workflow.program:
            # A keep changes nothing, so a refusal is about the whole workflow.
            any_step = workflow.steps[0].id if workflow.steps else "none"
            blocked = self._refusal(
                patching, workflow, (patching.KeepStep(step_id=any_step),), None
            )
        else:
            blocked = "This workflow has no steps to edit."
        if blocked:
            return {
                "ok": True,
                "workflow_id": workflow_id,
                "editable": False,
                "reason": blocked,
                "steps": [],
                "suggestions": [],
                "base": None,
                "has_recording": recording is not None,
            }
        recorded_checks = self._recorded_checks(recording)
        unreviewed = self._only_unreviewed(patching, workflow) - recorded_checks
        steps = []
        for index, step in enumerate(workflow.steps):
            refusal = self._refusal(
                patching, workflow, (patching.PruneStep(step_id=step.id),), None
            )
            protected = step.id in recorded_checks or "protected step" in refusal
            if step.id in recorded_checks and not refusal:
                refusal = f"Cannot change protected step {step.id}"
            steps.append(
                {
                    "id": step.id,
                    "index": index,
                    "text": describe_step(step),
                    "protected": protected,
                    "badge": None
                    if not protected
                    else "unreviewed"
                    if step.id in unreviewed
                    else _badge(step, workflow),
                    # Why this one step can't be removed on its own.
                    "refusal": refusal,
                }
            )
        base = patching.WorkflowPatch.for_workflow(
            workflow, (patching.KeepStep(step_id=workflow.steps[0].id),), recording=recording
        ).model_dump(mode="json")
        base.pop("ops")
        return {
            "ok": True,
            "workflow_id": workflow_id,
            "editable": True,
            "reason": "",
            "steps": steps,
            "suggestions": self._suggestions(patching, workflow, recording),
            # The exact version, approval state and recording the person saw.
            # The window sends this back, so an edit to a changed one is refused.
            "base": base,
            "has_recording": recording is not None,
        }

    # -------------------------------------------------------------- writing

    def apply_workflow_patch(self, workflow_id: str, raw_patch: Any) -> dict[str, Any]:
        """Save the edited workflow as a new candidate, or refuse with Flow's reason."""

        from pydantic import ValidationError

        patching = flow_feature("compiler.patch")
        if not isinstance(raw_patch, Mapping):
            raise PatchRefused("The edits must be a workflow patch.")
        try:
            patch = patching.WorkflowPatch.model_validate_json(json.dumps(dict(raw_patch)))
        except ValidationError as exc:
            # Name the field, not its content: an edit can hold recorded text.
            first = exc.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in first["loc"]) or "patch"
            raise PatchRefused(f"The edits aren't valid at {where}: {first['msg']}") from None
        except (TypeError, ValueError):
            raise PatchRefused("The edits aren't valid JSON.") from None
        if all(op.op == "keep_step" for op in patch.ops):
            raise PatchRefused("Nothing changes. Pick at least one edit.")

        bundle, key, workflow, recording = self._open(workflow_id)
        try:
            candidate = patching.apply_patch(workflow, patch, recording=recording)
        except ValueError as exc:
            raise PatchRefused(str(exc)) from None
        patch_json = json.dumps(
            patch.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        patch_sha256 = hashlib.sha256(patch_json.encode("utf-8")).hexdigest()
        candidate_id, version = self._save_candidate(
            workflow_id, bundle, key, candidate.workflow, patch_json, patch_sha256
        )
        return {
            "ok": True,
            "workflow_id": workflow_id,
            "candidate_id": candidate_id,
            "version": version,
            "steps": len(candidate.workflow.steps),
            "patch_sha256": patch_sha256,
            "requires_requalification": True,
        }

    def _save_candidate(
        self,
        workflow_id: str,
        source: Path,
        key: str | None,
        workflow: Any,
        patch_json: str,
        patch_sha256: str,
    ) -> tuple[str, int]:
        from openadapt_desktop.bundle_keys import copy_bundle_key, delete_bundle_key
        from openadapt_desktop.qualification_lifecycle import copy_bundle_version

        dispatcher = self._dispatcher
        # A folder nothing else uses. From here on this attempt owns it, and it
        # removes only what it created itself.
        candidate_id, version, destination, row = dispatcher._reserve_bundle_version(workflow_id)
        encrypted = (source / "workflow.json.enc").is_file()
        record = dispatcher._candidate_record_path(candidate_id)
        created_key = created_record = False
        try:
            copy_bundle_version(source, destination, reserved=True)
            if encrypted:
                copy_bundle_key(workflow_id, candidate_id)
                created_key = True
            _write_candidate(workflow, destination, encrypted=encrypted, key=key)
            saved = type(workflow).load(destination, key=key)
            if [step.id for step in saved.steps] != [step.id for step in workflow.steps]:
                raise PatchRefused("The candidate didn't save correctly.")
            _write_record(
                record,
                {
                    "schema": CANDIDATE_SCHEMA,
                    "candidate_id": candidate_id,
                    "parent_id": workflow_id,
                    "patch": json.loads(patch_json),
                    "patch_sha256": patch_sha256,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            created_record = True
            dispatcher._register_bundle_version(
                bundle_id=candidate_id,
                version=version,
                destination=destination,
                source={**row, "steps": len(workflow.steps)},
                status="qualification_pending",
            )
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            if created_record:
                record.unlink(missing_ok=True)
            if created_key:
                delete_bundle_key(candidate_id)
            raise
        return candidate_id, version


def _write_candidate(
    candidate: Any, destination: Path, *, encrypted: bool, key: str | None
) -> None:
    """Put the edited steps into the copied version and seal it again.

    Flow reseals only a workflow it loaded and checked, because that object
    carries the verified pictures. So load the copy and let Flow derive the
    edited one from it, which also ends the approval the copy came with.
    """

    copied = type(candidate).load(destination, key=key)
    target = flow_feature("bundle_validation").derive_verified_workflow(
        copied,
        update={
            name: value
            for name, value in candidate.model_dump(mode="python").items()
            if name not in {"manifest", "encrypted", "schema_version"}
        },
    )
    target.save(destination, encrypt=encrypted, key=key if encrypted else None)

    # The copy still has the readable rendering of the version it came from.
    # Flow refuses to share a bundle whose rendering doesn't match its steps.
    from openadapt_flow import sealed_set
    from openadapt_flow.compiler.codegen import render_workflow_py

    rendering = destination / "workflow.py"
    if sealed_set.is_file(rendering):
        sealed_set.write_text(rendering, render_workflow_py(target), key=key)


def _write_record(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a new record, or leave none. An existing record is never touched."""

    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        make_private_file(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise


def workflow_patch_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for the step editor. The window's wire only."""

    service = WorkflowPatchService(dispatcher)

    def _answer(workflow_id: str, request: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return request()
        except (PatchRefused, FlowFeatureUnavailable) as exc:
            return {"ok": False, "workflow_id": workflow_id, "error": str(exc)}
        except Exception as exc:
            logger.warning("The step editor failed: {kind}", kind=type(exc).__name__)
            return {
                "ok": False,
                "workflow_id": workflow_id,
                "error": "OpenAdapt couldn't read this workflow or its recording. Nothing changed.",
            }

    def propose_workflow_cleanup(**params: Any) -> dict[str, Any]:
        workflow_id = str(params.get("workflow_id") or "")
        return _answer(workflow_id, lambda: service.propose_workflow_cleanup(workflow_id))

    def apply_workflow_patch(**params: Any) -> dict[str, Any]:
        workflow_id = str(params.get("workflow_id") or "")
        return _answer(
            workflow_id, lambda: service.apply_workflow_patch(workflow_id, params.get("patch"))
        )

    return {
        "propose_workflow_cleanup": propose_workflow_cleanup,
        "apply_workflow_patch": apply_workflow_patch,
    }
