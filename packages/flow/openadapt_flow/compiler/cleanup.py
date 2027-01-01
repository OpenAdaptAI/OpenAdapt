"""Review suggestions use source event numbers. They never authorize deletions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openadapt_flow import sealed_set
from openadapt_flow.narration import load_narration, step_id_for_event
from openadapt_flow.risk import is_write_shaped

Event = dict[str, Any]
CleanupKind = Literal[
    "overwrite_input",
    "modal_cancel_pair",
    "tab_backtrack",
    "narrated_mistake_candidate",
    "protected_read_only_check",
    "undone_detour",
]


@dataclass(frozen=True)
class CleanupProposal:
    kind: CleanupKind
    events: tuple[int, ...]
    keep: tuple[int, ...] = ()

    @property
    def advisory_only(self) -> bool:
        return self.kind in (
            "protected_read_only_check",
            "narrated_mistake_candidate",
            "undone_detour",
        )


_SAFETY = re.compile(
    r"\b(?:allerg\w*|alert\w*|warning\w*|hazard\w*|acknowledge\w*|override|"
    r"interaction\w*|contraindication\w*|duplicate\w*|mismatch|safety|identity|"
    r"mrn|dob|date of birth|patient|banner|verify|verification|read\s*back|"
    r"check|review|read|prior report|results?|ok|okay)\b",
    re.I,
)
_MISTAKE = re.compile(
    r"\b(?:oops|wrong (?:tab|field|date)|my bad|never mind|scratch that|go back|actually)\b",
    re.I,
)
_CLOSE = {"close", "dismiss", "back", "cancel"}
_NAVIGATION = {"tab", "menuitem", "link"}


def safety_label(text: str) -> bool:
    return bool(_SAFETY.search(text.replace("_", " ")))


def _name(event: Event) -> str:
    return (
        str((event.get("structural") or {}).get("name") or event.get("ocr_text") or "")
        .casefold()
        .strip()
    )


def _role(event: Event) -> str:
    return str((event.get("structural") or {}).get("role", "")).casefold()


def protected_event(event: Event) -> bool:
    if event.get("kind") in {"read", "extract"} or any(
        event.get(key)
        for key in (
            "identity_armed",
            "record_key",
            "context_text",
            "expect",
            "wait_until",
            "structured_identity",
            "identity_template",
            "target_param",
            "read",
            "read_gate",
            "guard",
            "effects",
            "submit_binding",
            "alert",
            "hazard",
            "readback",
            "protected",
            "required_read",
            "risk_review_required",
        )
    ):
        return True
    structural = event.get("structural") or {}
    labels = (
        _name(event),
        structural.get("selector"),
        event.get("intent"),
        event.get("ocr_text"),
        event.get("field_label"),
        event.get("param"),
    )
    if _role(event) in {"alert", "alertdialog", "dialog"}:
        return True
    for label in labels:
        if not label or not safety_label(str(label)):
            continue
        # "Create new patient" names a new record. Only a proven refused
        # save can participate in the existing correction rule.
        if re.fullmatch(r"create (?:new )?patient", str(label), re.I):
            from openadapt_flow.compiler.distill import _refused_save

            if _refused_save(event):
                continue
        return True
    return False


def _select_all(event: Event) -> bool:
    keys = str(event.get("key", "")).casefold().split("+")
    keys.extend(str(k).casefold() for k in event.get("modifiers", ()))
    return (
        event.get("kind") in {"key", "hotkey"}
        and len(keys) == 2
        and "a" in keys
        and bool(set(keys) & {"control", "ctrl", "meta", "cmd", "command"})
    )


def protected_positions(events: list[Event]) -> set[int]:
    blocked = set()
    for i, event in enumerate(events):
        if protected_event(event) or _name(event) in {"ok", "okay"}:
            blocked.add(i)
            if i and (_name(event) in {"ok", "okay"} or "acknowledge" in _name(event)):
                blocked.add(i - 1)
            # Preserve the return path too, even on identical frames.
            for j in range(i + 1, len(events)):
                if events[j].get("kind") not in {"scroll", "read", "extract"}:
                    if _closes(events[j]):
                        blocked.update(range(i, j + 1))
                    break
    return blocked


def _closes(event: Event) -> bool:
    return (event.get("kind") == "click" and _name(event) in _CLOSE) or (
        event.get("kind") == "key"
        and str(event.get("key")).casefold() in {"esc", "escape"}
    )


def network_writes(src: Path, events: list[Event]) -> set[int]:
    file = src / "network.jsonl"
    if not sealed_set.is_file(file):
        return set()
    from openadapt_flow.compiler.local_edit import _no_write

    network = [
        json.loads(line)
        for line in sealed_set.read_text(file).splitlines()
        if line.strip()
    ]
    if not all(isinstance(e.get("t"), (float, int)) for e in events):
        return set(range(len(events)))
    return {i for i in range(len(events)) if not _no_write(events, i, network)}


def analyze(src: Path, events: list[Event]) -> tuple[list[CleanupProposal], set[int]]:
    """Return proposals and the positions every automatic rule must preserve."""
    from openadapt_flow.compiler.distill import _control, _structure_changed

    proposals: list[CleanupProposal] = []
    protected = protected_positions(events)
    blocked = protected | network_writes(src, events)
    narration = load_narration(src)
    mistakes = (
        {line.step_id for line in narration.lines if _MISTAKE.search(line.text)}
        if narration
        else set()
    )

    def offer(
        kind: CleanupKind, start: int, end: int, keep: tuple[int, ...] = ()
    ) -> None:
        ids = tuple(e["i"] for e in events[start:end])
        proposals.append(CleanupProposal(kind, ids, keep))
        blocked.update(range(start, end))

    for i, event in enumerate(events):
        if step_id_for_event(event["i"]) in mistakes:
            proposals.append(
                CleanupProposal("narrated_mistake_candidate", (event["i"],))
            )
        if i in protected:
            if not i or i - 1 not in protected:
                end = i + 1
                while end in protected:
                    end += 1
                offer("protected_read_only_check", i, end)
            continue
        if i in blocked or _structure_changed(event):
            continue
        if (
            event["kind"] == "type"
            and event.get("text")
            and event.get("field_label")
            and i + 2 < len(events)
        ):
            select, last = events[i + 1 : i + 3]
            if (
                _select_all(select)
                and last["kind"] == "type"
                and last.get("text")
                and last.get("field_label") == event["field_label"]
                and _control(event) == _control(last)
                and all(
                    j not in blocked
                    and not _structure_changed(events[j])
                    and not events[j].get("secret")
                    and not events[j].get("param")
                    for j in range(i, i + 3)
                )
            ):
                # A prefilled field still needs select-all.
                offer("overwrite_input", i, i + 3, (select["i"], last["i"]))
        if event["kind"] != "click" or is_write_shaped(_name(event)):
            continue
        j = i + 1
        while (
            j < len(events)
            and events[j]["kind"] == "scroll"
            and j not in blocked
            and not _structure_changed(events[j])
        ):
            j += 1
        if j >= len(events) or j in blocked or _structure_changed(events[j]):
            continue
        nav = _role(event) in _NAVIGATION
        if _closes(events[j]) and (_name(event) or _role(event) or _name(events[j])):
            offer("tab_backtrack" if nav else "modal_cancel_pair", i, j + 1)
        elif (
            nav
            and _role(events[j]) == _role(event)
            and _name(events[j])
            and _name(events[j])
            in {str(name).casefold() for name in event.get("visible_before", ())}
        ):
            offer("tab_backtrack", i, j, (events[j]["i"],))

    for i, event in enumerate(events):
        # Pixels alone cannot distinguish a consultation from a wrong turn.
        if (
            _role(event) in _NAVIGATION
            or _select_all(event)
            or _closes(event)
            and _name(event)
        ):
            blocked.add(i)
    # Linked sidecars reference the original event numbers. Review changes
    # by stable step ID in a patch, without renumbering the recording.
    if narration or sealed_set.is_file(src / "check.json"):
        blocked.update(range(len(events)))
    return proposals, blocked


def propose_cleanup(recording: Path | str) -> list[CleanupProposal]:
    """Inspect a recording in memory. No frames or typed values enter the result."""
    from openadapt_flow.compiler.distill import _load, _plan

    src = Path(recording)
    return _plan(src, _load(src))[1]
