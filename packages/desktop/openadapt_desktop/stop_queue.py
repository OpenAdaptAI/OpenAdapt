"""The stop-review queue: every stop as one card a person answers in one tap.

A run that stops for a person used to mean minutes: open the item, open the
app, look the record up, compare, then pick an action. A card puts the
question, the evidence side by side (the item's own values next to the record
or the form, with the differences marked) and the choices with what each one
does, in one place.

The queue presents and collects; it never decides. Each card's id is a digest
of everything it shows. An answer names the card ids the person saw, and the
dispatcher rebuilds the cards from the stores before it acts: a card that
changed, expired or is gone, or a choice the card doesn't offer, changes
nothing.

Cards come from three places:

* ``approve_save``: a run waiting before a save (Flow's ``each_item`` gate).
  The answer goes to Flow's ``item-approval`` with Desktop's approver key
  (Touch ID on a Mac), as Run it always has.
* ``same_record``, ``confirm_save``, ``halted``: stopped items in Needs you.
  The answer is the item's existing action (skip, done by hand, confirmed
  saved, run again, ...), with the same evidence checks. Desktop signs a
  decision receipt over the card ids and the choice with the approver key
  first, so every answer names a registered approver.
* ``resume_checkpoint``: an item whose run a person, a call or another program
  interrupted before anything was saved. Its answers are the ``halted`` ones
  while Flow can't continue such a run, and the card says so.
* ``rearm_problems_only``: a task whose "only ask about problems" switch went
  off, when a signed re-arm is available.
* ``exception``: a card any agent's run opened in Flow's exception registry
  (a one-time code prompt, an unexpected dialog, a sign-in mid-task, a stall,
  a possible duplicate, an ambiguous record, a task it can't finish). The
  answer is the closed answer, signed with the approver key and written as
  the card's answer file (:mod:`openadapt_desktop.exception_queue`); the
  waiting run checks the signature itself.

Similar cards share a ``batch_key``. A batch is answered with one choice and
one signature, and each card in it is still checked on its own.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

CARD_SCHEMA = "openadapt.desktop-stop-card/v1"
DECISION_SCHEMA = "openadapt.desktop-stop-decision/v1"
#: What the approver key signs for a queue answer (other than a save
#: approval, which Flow signs as its own answer).
DECISION_DOMAIN = b"openadapt-desktop.stop-decision/v1\x00"
#: The most cards one batch answer covers.
MAX_BATCH = 25

#: A duplicate check that found a possible match, as Flow words the failure.
_DUPLICATE_MARKERS = ("no_duplicate_candidate", "possible duplicate", "duplicate")


@dataclass(frozen=True)
class Choice:
    id: str
    label: str
    #: What happens, in the words the card shows next to the button.
    consequence: str
    #: The work-item action, the approval decision, or "none" (changes nothing).
    action: str
    #: The decline reason an approval choice carries.
    reason: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "consequence": self.consequence,
        }


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _label(name: str) -> str:
    text = name.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


# -- choices -------------------------------------------------------------------------

_LEAVE = Choice(
    "leave",
    "Not sure, leave it",
    "Nothing changes. The stop stays in the queue.",
    "none",
)

_ITEM_CHOICES: dict[str, dict[str, Choice]] = {
    "same_record": {
        "skip": Choice(
            "same",
            "Same record: don't add it",
            "Nothing is saved. The item closes as skipped.",
            "skip",
        ),
        "done_by_person": Choice(
            "different_by_hand",
            "Different record: I entered it by hand",
            "The item closes as done by a person. OpenAdapt saves nothing.",
            "done_by_person",
        ),
        "decline": Choice(
            "decline",
            "This item shouldn't be done",
            "Nothing is saved. The item closes as declined.",
            "decline",
        ),
    },
    "confirm_save": {
        "confirmed_saved": Choice(
            "saved",
            "I checked: it saved correctly",
            "The item closes as saved.",
            "confirmed_saved",
        ),
        "retry_after_check": Choice(
            "not_saved_retry",
            "I checked: nothing saved, run it again",
            "OpenAdapt runs the item again, with every check.",
            "retry_after_check",
        ),
        "done_by_person": Choice(
            "fixed_by_hand",
            "I fixed it by hand",
            "The item closes as done by a person.",
            "done_by_person",
        ),
    },
    "halted": {
        "retry": Choice(
            "retry",
            "Run it again",
            "OpenAdapt runs the item again, with every check. Nothing was saved.",
            "retry",
        ),
        "skip": Choice(
            "skip",
            "Skip it",
            "Nothing is saved. The item closes as skipped.",
            "skip",
        ),
        "decline": Choice(
            "decline",
            "This item shouldn't be done",
            "Nothing is saved. The item closes as declined.",
            "decline",
        ),
        "done_by_person": Choice(
            "by_hand",
            "I did it by hand",
            "The item closes as done by a person.",
            "done_by_person",
        ),
    },
}

_APPROVAL_CHOICES = (
    Choice(
        "approve",
        "Approve and save",
        "OpenAdapt checks the form again, saves, then checks the record.",
        "approve",
    ),
    Choice(
        "wrong_values",
        "Don't save: wrong values",
        "Nothing is saved. The item stops for you.",
        "decline",
        "wrong_values",
    ),
    Choice(
        "wrong_record",
        "Don't save: wrong record",
        "Nothing is saved. The item stops for you.",
        "decline",
        "wrong_record",
    ),
    Choice(
        "screen_problem",
        "Don't save: something's wrong on screen",
        "Nothing is saved. The item stops for you.",
        "decline",
        "screen_problem",
    ),
)

#: Actions that also mean "I looked at the record": a card offers them only
#: as a statement of what the person found there.
RECORD_CHECK_ACTIONS = frozenset({"confirmed_saved", "retry_after_check", "done_by_person"})


# -- cards ---------------------------------------------------------------------------


def _is_duplicate_stop(item: dict) -> bool:
    reason = _norm(item.get("halt_reason"))
    return item.get("halt_kind") == "wrong_record" or any(
        marker in reason for marker in _DUPLICATE_MARKERS
    )


def item_kind(item: dict) -> str | None:
    """Which card an open Needs-you item becomes, or None."""

    actions = item.get("actions") or []
    if not actions or item.get("source") not in {None, "item"}:
        return None
    if not item.get("nothing_written"):
        return "confirm_save"
    if _is_duplicate_stop(item):
        return "same_record"
    return "halted"


def _differences(source: list[dict], record: list[dict]) -> list[dict]:
    on_file = {row["field"]: row["value"] for row in record}
    out = []
    for row in source:
        if row["field"] not in on_file:
            continue
        same = _norm(row["value"]) == _norm(on_file[row["field"]])
        out.append(
            {
                "field": row["field"],
                "label": _label(row["field"]),
                "source": row["value"],
                "record": on_file[row["field"]],
                "same": same,
            }
        )
    return out


def _candidate(row: Any, source: list[dict]) -> dict[str, Any]:
    """One possible match: its text, and per field whether it equals the item.

    A row Flow read as plain text has no fields; the card shows its text.
    """

    if not isinstance(row, dict):
        return {"text": str(row)[:300], "fields": []}
    values = {str(k): str(v) for k, v in row.items() if v is not None}
    fields = [
        {
            "field": entry["field"],
            "label": entry["label"],
            "value": values[entry["field"]],
            "same": _norm(values[entry["field"]]) == _norm(entry["value"]),
        }
        for entry in source
        if entry["field"] in values
    ]
    text = ", ".join(f["value"] for f in fields) or ", ".join(values.values())
    return {"text": text[:300], "fields": fields}


def _item_evidence(item: dict, kind: str) -> dict[str, Any]:
    inputs = item.get("inputs") if isinstance(item.get("inputs"), dict) else {}
    source = [
        {"field": str(k), "label": _label(str(k)), "value": str(v)}
        for k, v in sorted(inputs.items())
    ]
    record: list[dict] = []
    for diff in item.get("field_diffs") or []:
        record.append({"field": diff["field"], "value": diff.get("on_file", "")})
        if not any(row["field"] == diff["field"] for row in source):
            source.append(
                {
                    "field": diff["field"],
                    "label": _label(diff["field"]),
                    "value": diff.get("typed", ""),
                }
            )
    candidates = item.get("candidates") if isinstance(item.get("candidates"), list) else []
    evidence: dict[str, Any] = {
        "source": source,
        "record": record,
        "differences": _differences(source, record),
        # Rows the app listed as possible matches, when Flow recorded them.
        "candidates": [_candidate(row, source) for row in candidates[:10]],
        "reason": str(item.get("halt_reason") or "")[:500],
        "step": str(item.get("halt_step") or "")[:300],
        "expected": str(item.get("expected") or "")[:300],
        "observed": str(item.get("observed") or "")[:300],
        "screenshot": {"item_id": item["item_id"]} if item.get("run_id") else None,
    }
    return evidence


_QUESTIONS = {
    "same_record": "Same record?",
    "confirm_save": "Did it save?",
    "halted": "What should happen to this item?",
}

_SUMMARIES = {
    "same_record": (
        "OpenAdapt stopped before saving: the app may already have this record. "
        "Compare the item with what the app shows."
    ),
    "confirm_save": (
        "The save may have gone through, but OpenAdapt couldn't confirm it. "
        "Look at the record, then say what you found."
    ),
    "halted": "OpenAdapt stopped before saving. Nothing was written.",
}


def _seal(card: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in card.items() if k != "card_id"}
    return {**body, "card_id": _digest(body)}


def card_for_item(item: dict) -> dict[str, Any] | None:
    """One Needs-you item as a card, or None when it isn't a stop."""

    kind = item_kind(item)
    if kind is None:
        return None
    table = _ITEM_CHOICES[kind]
    choices = [table[a] for a in item["actions"] if a in table]
    if not choices:
        return None
    evidence = _item_evidence(item, kind)
    question = _QUESTIONS[kind]
    if kind == "same_record" and any(
        "dob" in row["field"].lower() or "name" in row["field"].lower()
        for row in evidence["source"]
    ):
        question = "Same person?"
    public_choices = [c.public() for c in [*choices, _LEAVE]]
    if question == "Same person?":
        for choice in public_choices:
            choice["label"] = choice["label"].replace(" record", " person")
    card = {
        "schema": CARD_SCHEMA,
        "kind": kind,
        "source": {"type": "item", "id": item["item_id"], "run_id": item.get("run_id")},
        "workflow_id": item.get("workflow_id") or "",
        "task_name": item.get("task_name") or "",
        "label": item.get("label") or "",
        "question": question,
        "summary": _SUMMARIES[kind],
        "evidence": evidence,
        "choices": public_choices,
        "expires_at": None,
        "created_at": item.get("created_at"),
        "batch_key": f"{kind}:{item.get('workflow_id') or ''}:{_reason_class(item)}",
        # The status the card was built from: an answer after it changed
        # finds a different card id and does nothing.
        "status": item.get("status"),
    }
    return _seal(card)


def _reason_class(item: dict) -> str:
    if _is_duplicate_stop(item):
        return "duplicate"
    return str(item.get("halt_kind") or "other")


def card_for_approval(state: dict) -> dict[str, Any] | None:
    """A run waiting before a save (``get_item_approval``) as a card."""

    request = state.get("request") if isinstance(state, dict) else None
    if not state.get("waiting") or not isinstance(request, dict):
        return None
    source = [
        {
            "field": str(row.get("name")),
            "label": _label(str(row.get("name"))),
            "value": str(row.get("value") or ""),
        }
        for row in request.get("values") or []
        if isinstance(row, dict)
    ]
    can_approve = bool(request.get("screenshot"))
    choices = [c for c in _APPROVAL_CHOICES if can_approve or c.action != "approve"]
    card = {
        "schema": CARD_SCHEMA,
        "kind": "approve_save",
        "source": {
            "type": "approval",
            "id": request.get("request_id"),
            "request_sha256": request.get("request_sha256"),
            "workflow_id": state.get("workflow_id"),
        },
        "workflow_id": state.get("workflow_id") or "",
        "task_name": state.get("task_name") or "",
        "label": "Practice item" if state.get("kind") == "practice" else "",
        "question": "Approve this save?",
        "summary": (
            "OpenAdapt filled in the form and stopped before saving. Compare the "
            "item's values with the form."
        ),
        "evidence": {
            "source": source,
            "record": [],
            "differences": [],
            "candidates": [],
            "reason": "",
            "step": str(request.get("step_intent") or "")[:300],
            "expected": "",
            "observed": "",
            # The form about to be saved: the dispatcher's approval screenshot.
            "screenshot": {"approval": request.get("request_id")} if can_approve else None,
        },
        "choices": [c.public() for c in [*choices, _LEAVE]],
        "expires_at": request.get("answer_by"),
        "created_at": None,
        # One run waits at a time; save approvals are answered one by one,
        # each with its own signature.
        "batch_key": None,
        "status": "waiting",
    }
    return _seal(card)


def card_for_resume(state: dict) -> dict[str, Any] | None:
    """A paused run waiting for explicit human authorization to resume.

    Surfaces why execution paused (physical human-yield, active call/mic
    capture, manual pause, or emergency stop), the isolated VDI session ID,
    the last validated checkpoint ID, and any prompt-injection flags from
    ``ApprovalProvenance`` so the operator explicitly authorizes resume.

    ``resume_unavailable`` says why the run can't be continued. The card then
    needs no checkpoint and offers what can be done with its ``item`` instead.
    """
    if isinstance(state, dict) and state.get("paused") and state.get("resume_unavailable"):
        return _card_for_interrupted_item(state)
    checkpoint = state.get("checkpoint") if isinstance(state, dict) else None
    if not state.get("paused") or not isinstance(checkpoint, dict):
        return None
    reason = str(state.get("pause_reason") or "human_yield")
    checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
    session_id = str(checkpoint.get("session_id") or state.get("session_id") or "")
    bundle_version = str(checkpoint.get("bundle_version") or "")
    if not checkpoint_id:
        return None

    provenance = state.get("provenance") if isinstance(state.get("provenance"), dict) else {}
    flagged = list(provenance.get("flagged_instructions") or [])
    hard_stop = bool(state.get("hard_stop") or reason == "emergency_stop")

    choices = [
        Choice(
            id="resume_from_checkpoint",
            label="Authorize & resume from checkpoint"
            if not flagged
            else "Acknowledge flagged text & resume",
            consequence=(
                "Re-verify the live window and continue from the last validated checkpoint."
            ),
            action="resume",
        ),
        Choice(
            id="abort_run",
            label="Abort run (keep checkpoint)",
            consequence=(
                "Stop this run without injecting further input; the checkpoint stays on disk."
            ),
            action="abort",
        ),
        _LEAVE,
    ]
    summary_parts = [
        f"Paused ({reason}) at validated checkpoint {checkpoint_id}.",
    ]
    if session_id:
        summary_parts.append(f"Session: {session_id}.")
    if hard_stop:
        summary_parts.append("Emergency stop triggered; verify the screen before resuming.")
    if flagged:
        summary_parts.append(
            f"Warning: {len(flagged)} line(s) of screen/ticket text read like "
            "instructions to an agent."
        )

    card = {
        "schema": CARD_SCHEMA,
        "kind": "resume_checkpoint",
        "source": {
            "type": "resume",
            "id": checkpoint_id,
            "session_id": session_id,
            "bundle_version": bundle_version,
            "workflow_id": state.get("workflow_id"),
            "pause_reason": reason,
            "hard_stop": hard_stop,
        },
        "workflow_id": state.get("workflow_id") or "",
        "task_name": state.get("task_name") or "",
        "label": "Emergency stop" if hard_stop else "Paused",
        "question": "Resume this workflow from the last validated checkpoint?",
        "summary": " ".join(summary_parts),
        "evidence": {
            "source": [],
            "record": [],
            "differences": [],
            "candidates": [],
            "reason": reason,
            "step": str(checkpoint.get("step_id") or "")[:300],
            "expected": str(checkpoint.get("expected_summary") or ""),
            "observed": str(state.get("detail") or ""),
            "flagged_instructions": flagged,
            "screenshot": None,
        },
        "choices": [c.public() for c in choices],
        "expires_at": state.get("expires_at"),
        "created_at": state.get("paused_at"),
        "batch_key": None,
        "status": "waiting",
    }
    return _seal(card)


_INTERRUPTED_BECAUSE = {
    "human_yield": "You moved the mouse or typed, so OpenAdapt stopped.",
    "call_pause": "A microphone or call was active, so OpenAdapt stopped.",
    "manual_pause": "The run was paused by hand.",
    "emergency_stop": "The emergency stop was used.",
    "preempted": "The run was interrupted before its next step.",
}

_RUN_FROM_START = Choice(
    "retry",
    "Run it again from the start",
    "OpenAdapt runs the whole item again, with every check. Nothing was saved.",
    "retry",
)


def _card_for_interrupted_item(state: dict) -> dict[str, Any] | None:
    """An interrupted item whose run can't go on from where it stopped."""

    item = state.get("item")
    if not isinstance(item, dict) or not item.get("nothing_written"):
        return None
    reason = str(state.get("pause_reason") or "preempted")
    table = {**_ITEM_CHOICES["halted"], "retry": _RUN_FROM_START}
    choices = [table[action] for action in item.get("actions") or [] if action in table]
    if not choices:
        return None
    because = _INTERRUPTED_BECAUSE.get(reason, _INTERRUPTED_BECAUSE["preempted"])
    return _seal(
        {
            "schema": CARD_SCHEMA,
            "kind": "resume_checkpoint",
            "source": {
                "type": "resume",
                "id": item["item_id"],
                "item_id": item["item_id"],
                "run_id": item.get("run_id"),
                "workflow_id": item.get("workflow_id"),
                "pause_reason": reason,
                "hard_stop": reason == "emergency_stop",
                "resumable": False,
            },
            "workflow_id": item.get("workflow_id") or "",
            "task_name": item.get("task_name") or "",
            "label": item.get("label") or "",
            "question": "What should happen to this item?",
            "summary": f"{because} Nothing was saved. {state['resume_unavailable']}",
            "evidence": _item_evidence(item, "halted"),
            "choices": [c.public() for c in [*choices, _LEAVE]],
            "expires_at": None,
            "created_at": item.get("created_at"),
            "batch_key": None,
            "status": item.get("status"),
        }
    )


def card_for_rearm(switch: dict) -> dict[str, Any] | None:
    """A task whose problems-only switch went off, when Flow offers a re-arm.

    ``switch["rearm"]`` is Flow's offer (``approval_mode.rearm_offer``): the
    exact request the person's key signs, plus the clean items by name. The
    card shows all of it, and its id covers the request, so a re-arm can only
    sign what the person saw.
    """

    offer = switch.get("rearm")
    if switch.get("state") != "off" or not isinstance(offer, dict):
        return None
    request = offer["request"]
    clean = [str(name) for name in offer.get("clean_items") or []]
    card = {
        "schema": CARD_SCHEMA,
        "kind": "rearm_problems_only",
        "source": {"type": "switch", "id": switch["workflow_id"], "request": request},
        "workflow_id": switch["workflow_id"],
        "task_name": switch.get("task_name") or "",
        "label": "",
        "question": 'Turn "only ask about problems" back on?',
        "summary": (
            f"It went off: {request['cause']} Since then, the last "
            f"{len(request['clean_run_refs'])} items were saved and checked in a "
            "row. Turn it back on only if the reason it went off is fixed."
        ),
        "evidence": {
            "source": [
                {"field": "cause", "label": "Why it went off", "value": request["cause"]},
                {"field": "off_at", "label": "When", "value": str(offer.get("off_at") or "")},
                {
                    "field": "clean_items",
                    "label": "Checked items since",
                    "value": ", ".join(clean) or f"{len(request['clean_run_refs'])} items",
                },
            ],
            "record": [],
            "differences": [],
            "candidates": [],
            "reason": str(request.get("off_reason") or ""),
            "step": str(switch.get("off_step") or ""),
            "expected": "",
            "observed": "",
            "screenshot": None,
        },
        "choices": [
            Choice(
                "rearm",
                "Turn it back on",
                "Saves without a problem go through without asking. Any problem "
                "still comes to you, and turns it off again.",
                "rearm",
            ).public(),
            _LEAVE.public(),
        ],
        "expires_at": None,
        "created_at": offer.get("off_at"),
        "batch_key": None,
        "status": "off",
    }
    return _seal(card)


# -- exception cards -------------------------------------------------------------

#: Per kind: the question, and the closed answers with what each one does.
#: Desktop shows its own words for each answer, and only answers the run's
#: own card offers.
_EXCEPTION_QUESTIONS = {
    "second_factor": "The app wants a one-time code",
    "unexpected_dialog": "A dialog is in the way",
    "session_expired": "The app signed out partway through",
    "timeout_or_stall": "The run has stalled",
    "possible_duplicate": "Is this record already in the app?",
    "ambiguous_record": "Which record is it?",
    "cannot_complete": "The run can't finish this item",
}

_EXCEPTION_SKIP = Choice(
    "skip", "Skip this item", "Nothing is saved. The run moves to the next item.", "exception:skip"
)
_EXCEPTION_ABORT = Choice(
    "abort", "Stop the run", "Nothing more is saved. The whole run stops.", "exception:abort"
)

_EXCEPTION_CHOICES: dict[str, tuple[Choice, ...]] = {
    "second_factor": (
        Choice(
            "done_by_person",
            "I entered the code in the browser",
            "You type the code in the live browser yourself, then the run goes on. "
            "OpenAdapt never sees the code.",
            "exception:done_by_person",
        ),
        _EXCEPTION_SKIP,
        _EXCEPTION_ABORT,
    ),
    "unexpected_dialog": (
        Choice(
            "done_by_person",
            "I dealt with the dialog",
            "You close or answer it yourself, then the run goes on.",
            "exception:done_by_person",
        ),
        Choice(
            "continue",
            "It's harmless, go on",
            "The run goes on with the dialog as it is. Every check still runs.",
            "exception:continue",
        ),
        _EXCEPTION_SKIP,
        _EXCEPTION_ABORT,
    ),
    "session_expired": (
        Choice(
            "done_by_person",
            "I signed in again",
            "You sign in yourself in the live browser, then the run goes on. "
            "OpenAdapt never sees the password.",
            "exception:done_by_person",
        ),
        _EXCEPTION_SKIP,
        _EXCEPTION_ABORT,
    ),
    "timeout_or_stall": (
        Choice(
            "continue",
            "Keep waiting",
            "The run tries the step again, with every check.",
            "exception:continue",
        ),
        _EXCEPTION_SKIP,
        _EXCEPTION_ABORT,
    ),
    "possible_duplicate": (
        Choice(
            "skip",
            "Same record: don't add it",
            "Nothing is saved. The item closes as skipped.",
            "exception:skip",
        ),
        Choice(
            "continue",
            "Different record: go on",
            "The run goes on to fill the form. The save still needs every check.",
            "exception:continue",
        ),
        Choice(
            "done_by_person",
            "I'll do this one by hand",
            "OpenAdapt saves nothing. The item closes as done by a person.",
            "exception:done_by_person",
        ),
        _EXCEPTION_ABORT,
    ),
    "ambiguous_record": (
        Choice(
            "done_by_person",
            "I opened the right record",
            "You open the right record yourself, then the run goes on from there.",
            "exception:done_by_person",
        ),
        _EXCEPTION_SKIP,
        Choice(
            "decline",
            "This item shouldn't be done",
            "Nothing is saved. The item closes as declined.",
            "exception:decline",
        ),
    ),
    "cannot_complete": (
        Choice(
            "done_by_person",
            "I did it by hand",
            "OpenAdapt saves nothing. The item closes as done by a person.",
            "exception:done_by_person",
        ),
        _EXCEPTION_SKIP,
        _EXCEPTION_ABORT,
    ),
}

#: Card kinds that are exception cards (one card kind, many exception kinds).
EXCEPTION_KIND = "exception"


def exception_choices(kind: str) -> list[dict[str, str]]:
    """The answers a card of this kind offers, in Flow's card format."""

    return [
        {"id": c.id, "label": c.label, "consequence": c.consequence}
        for c in _EXCEPTION_CHOICES[kind]
    ]


def card_for_exception(raw: dict) -> dict[str, Any] | None:
    """A card from Flow's exception registry as a queue card, or None.

    ``raw`` is a card :func:`openadapt_desktop.exception_queue.open_cards`
    already checked. Its summary was scrubbed by the run before it was
    written. Each exception is answered on its own: no batch.
    """

    kind = raw.get("kind") if isinstance(raw, dict) else None
    table = _EXCEPTION_CHOICES.get(str(kind))
    if table is None:
        return None
    offered = {c.get("id") for c in raw.get("choices") or [] if isinstance(c, dict)}
    choices = [c for c in table if c.id in offered]
    if not choices:
        return None
    card = {
        "schema": CARD_SCHEMA,
        "kind": EXCEPTION_KIND,
        "exception_kind": kind,
        "source": {
            "type": "exception",
            "id": raw["card_id"],
            "run_ref": raw["run_ref"],
        },
        "workflow_id": "",
        "task_name": str(raw.get("task_id") or raw["run_ref"]),
        "label": "",
        "question": _EXCEPTION_QUESTIONS[str(kind)],
        "summary": str(raw.get("summary") or ""),
        "evidence": {
            "source": [],
            "record": [],
            "differences": [],
            "candidates": [],
            "reason": "",
            "step": "",
            "expected": "",
            "observed": "",
            "screenshot": None,
        },
        "choices": [c.public() for c in [*choices, _LEAVE]],
        "expires_at": raw.get("deadline_at"),
        "created_at": raw.get("opened_at"),
        "batch_key": None,
        "status": "waiting",
    }
    return _seal(card)


def choice_for(card: dict, choice_id: str) -> Choice | None:
    """The full choice behind a card's button, or None if it doesn't offer it."""

    if choice_id not in {c["id"] for c in card.get("choices") or []}:
        return None
    if choice_id == _LEAVE.id:
        return _LEAVE
    if card["kind"] == "approve_save":
        return next((c for c in _APPROVAL_CHOICES if c.id == choice_id), None)
    if card["kind"] == "rearm_problems_only":
        return Choice("rearm", "", "", "rearm") if choice_id == "rearm" else None
    if card["kind"] == "resume_checkpoint":
        if choice_id == "resume_from_checkpoint":
            return Choice("resume_from_checkpoint", "", "", "resume")
        if choice_id == "abort_run":
            return Choice("abort_run", "", "", "abort")
        return next((c for c in _ITEM_CHOICES["halted"].values() if c.id == choice_id), None)
    if card["kind"] == EXCEPTION_KIND:
        table = _EXCEPTION_CHOICES.get(str(card.get("exception_kind")), ())
        return next((c for c in table if c.id == choice_id), None)
    table = _ITEM_CHOICES.get(card["kind"], {})
    return next((c for c in table.values() if c.id == choice_id), None)


def expired(card: dict, *, now: datetime | None = None) -> bool:
    deadline = card.get("expires_at")
    if not deadline:
        return False
    try:
        at = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except ValueError:
        return True  # unreadable deadline: treat as expired, change nothing
    if at.tzinfo is None:
        return True
    return (now or datetime.now(timezone.utc)) >= at


def decision_message(card_ids: Iterable[str], choice_id: str, *, decided_at: str) -> bytes:
    """The bytes the approver key signs for one (batch) answer."""

    return DECISION_DOMAIN + _canonical(
        {
            "schema": DECISION_SCHEMA,
            "card_ids": sorted(card_ids),
            "choice": choice_id,
            "decided_at": decided_at,
        }
    )


def sort_cards(cards: list[dict]) -> list[dict]:
    """Waiting saves and exceptions first (they expire), then the oldest stop."""

    # A run holding on an exception waits with a deadline, like a save.
    order = {
        "approve_save": 0,
        EXCEPTION_KIND: 0,
        "confirm_save": 1,
        "same_record": 2,
        "resume_checkpoint": 3,
        "halted": 3,
    }
    return sorted(
        cards,
        key=lambda c: (order.get(c["kind"], 4), str(c.get("created_at") or "")),
    )


__all__ = [
    "CARD_SCHEMA",
    "DECISION_DOMAIN",
    "DECISION_SCHEMA",
    "EXCEPTION_KIND",
    "MAX_BATCH",
    "RECORD_CHECK_ACTIONS",
    "Choice",
    "card_for_approval",
    "card_for_exception",
    "card_for_item",
    "card_for_rearm",
    "card_for_resume",
    "choice_for",
    "decision_message",
    "exception_choices",
    "expired",
    "item_kind",
    "sort_cards",
]
