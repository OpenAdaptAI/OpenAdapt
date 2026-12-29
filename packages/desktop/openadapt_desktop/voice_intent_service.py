"""Turn a request from the person's agent into a proposal a person can start.

Two requests arrive here over the owner-only local socket: a structured one
(``invoke_workflow``) and the text of something a person said
(``propose_voice_command``). Either one can only leave a proposal. Nothing in
this module starts a run, approves a save, or calls code that does. A person
opens the proposal in the window, checks the values, and starts it there, and
each save still waits for that person.

Only a workflow a person approved can be proposed, and Flow recomputes that
approval from the locked workflow each time. The words a person said are never
stored, logged or returned. Proposals are kept in memory and expire.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature

INTENT_SCHEMA = "openadapt.intent/v1"

READ_ONLY = "read_only"
STAGE_DRAFT = "stage_draft"
COMMIT_FINAL = "commit_final"
#: What a request may do, from least to most.
AUTHORITIES = (READ_ONLY, STAGE_DRAFT, COMMIT_FINAL)

READY = "ready_for_confirmation"
CLARIFY = "clarify"
REFUSED = "refused"

PROPOSAL_TTL_S = 15 * 60
MAX_PROPOSALS = 50
MAX_TRANSCRIPT_CHARS = 512
MAX_RECORD_TEXT_CHARS = 1024

_SHA256 = re.compile(r"[0-9a-f]{64}")
_INTENT_KEYS = frozenset({"schema", "workflow_id", "params", "authority", "surface_context"})
_CONTEXT_KEYS = frozenset({"record_text", "record_sha256"})

_NEEDS = {
    READ_ONLY: "only reads",
    STAGE_DRAFT: "saves a draft",
    COMMIT_FINAL: "makes a final save",
}


class IntentRefused(ValueError):
    """The request can't become a proposal."""


class IntentUnclear(ValueError):
    """The request needs one more answer. The message is the question."""


@dataclass(frozen=True)
class _Approved:
    """One workflow a person approved, checked again just now."""

    workflow_id: str
    name: str
    workflow: Any
    policy: Any
    declared: list[dict[str, Any]]
    writes: frozenset[str]


def _plain(name: str) -> str:
    return " ".join(name.replace("_", " ").split())


def _authority(raw: Any) -> str:
    if raw is None:
        return READ_ONLY
    if raw not in AUTHORITIES:
        raise IntentRefused("authority must be read_only, stage_draft or commit_final.")
    return str(raw)


def _record_digest(context: Any) -> str | None:
    """The digest of the record the request is about, or ``None``.

    The record's text is hashed here and dropped. Only the digest is used.
    """

    if context is None:
        return None
    if not isinstance(context, Mapping) or set(context) - _CONTEXT_KEYS:
        raise IntentRefused("surface_context can hold only record_text or record_sha256.")
    if len(context) > 1:
        raise IntentRefused("Send record_text or record_sha256, not both.")
    if "record_sha256" in context:
        digest = context["record_sha256"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise IntentRefused("record_sha256 must be 64 lowercase hex characters.")
        return digest
    if "record_text" in context:
        text = context["record_text"]
        if not isinstance(text, str) or len(text) > MAX_RECORD_TEXT_CHARS:
            raise IntentRefused("record_text must be short text.")
        normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
        if normalized:
            return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return None


def _check_value(spec: dict[str, Any], limits: Any, value: Any) -> None:
    """Hold one value to its declared type, choices and range."""

    name = _plain(str(spec["name"]))
    kind = spec.get("type")
    text = str(value).strip()
    if not text:
        return
    choices = [str(item) for item in spec.get("choices") or []]
    if choices and str(value) not in choices:
        raise IntentUnclear(f"Which {name} should I use? Choose from: {', '.join(choices)}.")
    if kind == "number":
        try:
            number = float(text)
        except ValueError:
            number = float("nan")
        if number != number or number in (float("inf"), float("-inf")):
            raise IntentUnclear(f"Which number should I use for {name}?")
        low = getattr(limits, "minimum", None)
        high = getattr(limits, "maximum", None)
        if (low is not None and number < low) or (high is not None and number > high):
            raise IntentUnclear(f"Which {name} should I use, from {low} to {high}?")
    elif kind == "boolean" and text.casefold() not in {"true", "false"}:
        raise IntentUnclear(f"Should {name} be true or false?")
    elif kind == "date":
        try:
            date.fromisoformat(text)
        except ValueError:
            raise IntentUnclear(f"Which {name} should I use, as YYYY-MM-DD?") from None


class VoiceIntentService:
    """Validates requests and holds the proposals waiting for a person."""

    def __init__(self, dispatcher: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._dispatcher = dispatcher
        self._clock = clock
        self._lock = threading.Lock()
        self._proposals: OrderedDict[str, dict[str, Any]] = OrderedDict()

    # ------------------------------------------------------------ workflows

    def _load_approved(self, workflow_id: str, row: Mapping[str, Any]) -> _Approved:
        """Open one workflow and recompute its approval, or refuse it."""

        from openadapt_flow.qualification import (
            current_certification_matches,
            qualification_action_requirements,
        )
        from openadapt_flow.run_gate import is_consequential
        from openadapt_flow.traversal import iter_workflow_steps

        from openadapt_desktop import qualification

        name = str(row.get("workflow_name") or "")
        not_approved = IntentRefused(
            "A person hasn't approved this workflow yet. "
            "Finish Check it in OpenAdapt Desktop first."
        )
        if str(row.get("status") or "") != "certified":
            raise not_approved
        bundle = self._dispatcher._qualification_bundle_dir(workflow_id)
        if not (Path(bundle) / "workflow.json.enc").is_file():
            raise not_approved
        workflow = qualification._load(
            bundle, key=self._dispatcher._qualification_bundle_key(workflow_id)
        )
        policy = qualification._policy(None, workflow=workflow)
        if not current_certification_matches(workflow, policy=policy):
            raise not_approved
        writes, _identity = qualification_action_requirements(workflow)
        writes = set(writes) | {
            step.id for step in iter_workflow_steps(workflow) if is_consequential(step, workflow)
        }
        return _Approved(
            workflow_id=workflow_id,
            name=name or _plain(str(workflow.name)),
            workflow=workflow,
            policy=policy,
            declared=qualification.declared_parameters(workflow),
            writes=frozenset(writes),
        )

    def _catalog(self) -> list[_Approved]:
        """The newest approved version of each recorded workflow."""

        found: list[_Approved] = []
        seen: set[str] = set()
        rows = self._dispatcher.services.db.list_bundles(limit=1000)
        rows.sort(key=lambda row: int(row.get("version") or 1), reverse=True)
        for row in rows:
            workflow_id = str(row.get("bundle_id") or "")
            family = str(row.get("capture_id") or workflow_id)
            if family in seen:
                continue
            try:
                approved = self._load_approved(workflow_id, row)
            except Exception:
                # An unapproved or unreadable workflow can't be proposed.
                continue
            seen.add(family)
            found.append(approved)
        return found

    def _pack(self, approved: _Approved) -> Any | None:
        """Flow's voice grammar for a workflow, or ``None`` if it can't have one."""

        try:
            return flow_feature("voice_intent").build_voice_pack(
                approved.workflow, policy=approved.policy
            )
        except ValueError:
            return None

    def _needed(self, approved: _Approved, pack: Any | None) -> str:
        """What the workflow does. Read from the workflow, never the request."""

        if not approved.writes:
            return READ_ONLY
        return STAGE_DRAFT if pack is not None and pack.card.stop_at else COMMIT_FINAL

    # ------------------------------------------------------------- requests

    def invoke_workflow(self, request: Mapping[str, Any], *, requested_by: str) -> dict[str, Any]:
        """Propose one named workflow with exact values."""

        unknown = set(request) - _INTENT_KEYS
        if unknown:
            raise IntentRefused("Unknown field in the request: " + ", ".join(sorted(unknown)) + ".")
        if request.get("schema", INTENT_SCHEMA) != INTENT_SCHEMA:
            raise IntentRefused(f"The request must use {INTENT_SCHEMA}.")
        if request.get("authority") is None:
            raise IntentRefused(
                "Say what the request may do: read_only, stage_draft or commit_final."
            )
        authority = _authority(request["authority"])
        record = _record_digest(request.get("surface_context"))
        workflow_id = request.get("workflow_id")
        row = (
            self._dispatcher.services.db.get_bundle(workflow_id)
            if isinstance(workflow_id, str) and workflow_id
            else None
        )
        if row is None:
            raise IntentRefused(
                "OpenAdapt has no workflow with that id. Call list_workflows for the ids."
            )
        approved = self._load_approved(str(workflow_id), row)
        try:
            pack = self._pack(approved) if approved.writes else None
        except FlowFeatureUnavailable:
            # Without it Desktop can't show the save is only a draft, so the
            # workflow counts as making the final save.
            pack = None
        return self._propose(
            approved,
            request.get("params"),
            authority=authority,
            needed=self._needed(approved, pack),
            source="agent_request",
            requested_by=requested_by,
            record=record,
        )

    def propose_voice_command(
        self,
        transcript: Any,
        *,
        surface_context: Any = None,
        authority: Any = None,
        requested_by: str,
    ) -> dict[str, Any]:
        """Match what a person said to one approved workflow, or ask."""

        voice = flow_feature("voice_intent")
        allowed = _authority(authority)
        record = _record_digest(surface_context)
        if not isinstance(transcript, str) or not transcript.strip():
            raise IntentUnclear("What should OpenAdapt do?")
        if len(transcript) > MAX_TRANSCRIPT_CHARS:
            raise IntentUnclear("Can you say that in one short sentence?")
        packs = [
            (approved, pack)
            for approved in self._catalog()
            if (pack := self._pack(approved)) is not None
        ]
        intent = voice.parse_voice_intent(
            transcript,
            [pack for _approved, pack in packs],
            expected_patient_banner_hash=record or "",
        )
        if intent.status == "rejected_negation":
            raise IntentRefused(
                "The command says not to do something, or to stop, so OpenAdapt proposed nothing."
            )
        if not packs:
            raise IntentRefused(
                "No approved workflow can take a voice command yet. "
                "Approve one in OpenAdapt Desktop first."
            )
        if intent.status != "matched":
            raise IntentUnclear(intent.question or "Which approved workflow should I use?")
        chosen = [
            (approved, pack)
            for approved, pack in packs
            if pack.workflow_id == intent.workflow_id
            and pack.contract_sha256 == intent.workflow_contract_sha256
        ]
        if len(chosen) != 1:
            raise IntentUnclear("Which of the matching workflows should I use?")
        approved, pack = chosen[0]
        values = {
            name: str(value).lower() if isinstance(value, bool) else value
            for name, value in intent.params.items()
        }
        return self._propose(
            approved,
            values,
            authority=allowed,
            needed=self._needed(approved, pack),
            source="voice",
            requested_by=requested_by,
            record=record,
        )

    def _values(self, approved: _Approved, raw: Any) -> dict[str, Any]:
        """The exact inputs ``run_item`` would take, or a refusal or question."""

        from openadapt_desktop.work_items import WorkItemError, validate_inputs

        if raw is not None and not isinstance(raw, Mapping):
            raise IntentRefused("params must be a set of named values.")
        given = dict(raw or {})
        specs = approved.workflow.param_specs
        for name in given:
            if getattr(specs.get(name), "intake_field", None):
                raise IntentRefused(
                    f"{_plain(str(name))} comes from a trusted source, not from a request."
                )
        given = {**self._dispatcher._fixed_values(approved.workflow_id), **given}
        open_inputs = [spec for spec in approved.declared if not spec.get("secret")]
        missing = [str(spec["name"]) for spec in open_inputs if str(spec["name"]) not in given]
        try:
            # Placeholders let an unknown or protected input be refused even
            # when another one is still missing. They are never kept.
            checked = validate_inputs({**given, **dict.fromkeys(missing, 0)}, approved.declared)
        except WorkItemError as exc:
            raise IntentRefused(str(exc)) from None
        for spec in open_inputs:
            name = str(spec["name"])
            if name not in missing:
                _check_value(spec, getattr(specs.get(name), "voice", None), checked[name])
        if missing:
            raise IntentUnclear(
                "What should I use for " + ", ".join(_plain(name) for name in missing) + "?"
            )
        return checked

    def _propose(
        self,
        approved: _Approved,
        raw_values: Any,
        *,
        authority: str,
        needed: str,
        source: str,
        requested_by: str,
        record: str | None,
    ) -> dict[str, Any]:
        if AUTHORITIES.index(needed) > AUTHORITIES.index(authority):
            raise IntentRefused(
                f"This workflow {_NEEDS[needed]}, but the request allows only {authority}."
            )
        values = self._values(approved, raw_values)
        now = self._clock()
        shown = ", ".join(f"{_plain(name)}: {value}" for name, value in values.items())
        proposal: dict[str, Any] = {
            "proposal_id": f"proposal-{uuid.uuid4().hex}",
            "status": READY,
            "summary": f"{approved.name}{f' ({shown})' if shown else ''}. "
            f"This workflow {_NEEDS[needed]}. Nothing has run.",
            "workflow_id": approved.workflow_id,
            "workflow_name": approved.name,
            "params": values,
            "authority": needed,
            "requires_human_click": True,
            "saves": bool(approved.writes),
            "source": source,
            "requested_by": requested_by,
            "record_sha256": record,
            "created_at": _iso(now),
            "expires_at": _iso(now + PROPOSAL_TTL_S),
        }
        with self._lock:
            self._drop_expired(now)
            self._proposals[proposal["proposal_id"]] = {**proposal, "_until": now + PROPOSAL_TTL_S}
            while len(self._proposals) > MAX_PROPOSALS:
                self._proposals.popitem(last=False)
        self._dispatcher.emit("intent_proposals_changed", {"proposal_id": proposal["proposal_id"]})
        return {"ok": True, **proposal}

    # ------------------------------------------------------------- the list

    def _drop_expired(self, now: float) -> None:
        for key in [k for k, item in self._proposals.items() if item["_until"] <= now]:
            del self._proposals[key]

    def list_proposals(self) -> list[dict[str, Any]]:
        """Proposals waiting for a person, newest first."""

        with self._lock:
            self._drop_expired(self._clock())
            return [
                {key: value for key, value in item.items() if key != "_until"}
                for item in reversed(self._proposals.values())
            ]

    def dismiss(self, proposal_id: str) -> bool:
        with self._lock:
            return self._proposals.pop(proposal_id, None) is not None


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _no_proposal(status: str, message: str, authority: Any) -> dict[str, Any]:
    result = {
        "ok": status != REFUSED,
        "proposal_id": None,
        "status": status,
        "summary": message,
        "authority": authority if authority in AUTHORITIES else READ_ONLY,
        "requires_human_click": True,
    }
    result["question" if status == CLARIFY else "error"] = message
    return result


def _answer(authority: Any, request: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one request and turn every failure into a refusal or a question."""

    try:
        return request()
    except IntentUnclear as exc:
        return _no_proposal(CLARIFY, str(exc), authority)
    except (IntentRefused, FlowFeatureUnavailable) as exc:
        return _no_proposal(REFUSED, str(exc), authority)
    except Exception as exc:
        # The message or traceback could hold the words or values. Log neither.
        logger.warning("A workflow request failed: {kind}", kind=type(exc).__name__)
        return _no_proposal(
            REFUSED, "OpenAdapt couldn't read this workflow, so it proposed nothing.", authority
        )


def voice_intent_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for requests from the person's agent and their proposals."""

    service = VoiceIntentService(dispatcher)
    dispatcher.voice_intents = service

    def _requester(params: dict[str, Any]) -> str:
        return "agent" if params.pop("requested_by", None) == "agent" else "person"

    def propose_voice_command(**params: Any) -> dict[str, Any]:
        requested_by = _requester(params)
        return _answer(
            params.get("authority"),
            lambda: service.propose_voice_command(
                params.get("transcript"),
                surface_context=params.get("surface_context"),
                authority=params.get("authority"),
                requested_by=requested_by,
            ),
        )

    def invoke_workflow(**params: Any) -> dict[str, Any]:
        requested_by = _requester(params)
        return _answer(
            params.get("authority"),
            lambda: service.invoke_workflow(params, requested_by=requested_by),
        )

    def list_intent_proposals(**params: Any) -> dict[str, Any]:
        return {"ok": True, "proposals": service.list_proposals()}

    def dismiss_intent_proposal(**params: Any) -> dict[str, Any]:
        if service.dismiss(str(params.get("proposal_id") or "")):
            return {"ok": True, "proposals": service.list_proposals()}
        return {
            "ok": False,
            "error": "That proposal is already gone.",
            "proposals": service.list_proposals(),
        }

    return {
        "propose_voice_command": propose_voice_command,
        "invoke_workflow": invoke_workflow,
        "list_intent_proposals": list_intent_proposals,
        "dismiss_intent_proposal": dismiss_intent_proposal,
    }
