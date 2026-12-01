"""The post-save screen check: what a careful person sees after a save.

After pressing Save, a person checks their own work: the form closed, no error
appeared, and every value they meant to enter is on the screen. This module
turns two snapshots of the page (one just before the save, one after it
settled) into :class:`~openadapt_flow.ir.PostSaveScreenEvidence`: counts and
booleans only, never a value or page text.

The snapshots come from a backend that can read the page
(:meth:`~openadapt_flow.backends.playwright_backend.PlaywrightBackend.post_save_view`).
A backend without that capability gets no check, and a save without one never
earns the ``post_save_screen`` basis.

The rules, each failing closed:

- **Intended values** are what the run typed or chose for this save: every
  type or select step since the previous save, with its run input (secret
  inputs are left out, since a screen never shows them). No intended value
  means no check.
- **A field read** is a value bound to its label, alone on a line, or in a
  table cell or ``dd`` under its label, judged by the shared strict matcher
  (:func:`openadapt_types.evidence.match_field`). Text inside a banner, toast
  or status message is not a field read. A value read under its label with a
  different value counts as read but not matched.
- **A match must be new**: the value shows in more places after the save than
  before it, so a record that was already on screen proves nothing.
- **Left edit mode**: no visible editable control still holds an intended
  value.
- **Error shown**: an error region appeared or changed, a control became
  ``aria-invalid``, or a new line carries a failure word. A missing failure
  word is not proof: the region and ``aria-invalid`` signals carry the check
  in any language.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Optional, Sequence

from openadapt_flow.ir import ActionKind, PostSaveScreenEvidence

__all__ = [
    "intended_values",
    "observe",
]

#: Failure words on a line that appeared after the save. Only ever used to
#: say an error is shown (never to say none is).
_FAILURE = re.compile(
    r"\b(?:error|errors|failed|failure|invalid|rejected|denied|declined|unable|"
    r"cannot|could not|couldn't|timed out|time out|try again|required|not saved|"
    r"was not|were not)\b",
    re.IGNORECASE,
)


def _norm(text: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split()).casefold()


def intended_values(
    steps: Sequence[Any], save_index: int, params: Mapping[str, Any]
) -> list[tuple[Optional[str], str]]:
    """``(label, value)`` for each value typed or chosen for the save at
    ``save_index``: type and select steps after the previous save.

    A step counts as a save when it declares effects. Secret steps and empty
    values are left out.
    """

    from openadapt_flow.runtime.authorization import runtime_param_text

    start = 0
    for i in range(save_index - 1, -1, -1):
        if getattr(steps[i], "effects", None):
            start = i + 1
            break
    out: list[tuple[Optional[str], str]] = []
    for step in steps[start:save_index]:
        if step.action not in (ActionKind.TYPE, ActionKind.SELECT_OPTION):
            continue
        if getattr(step, "secret", False):
            continue
        if step.param is not None:
            if step.param not in params:
                continue
            value = runtime_param_text(params[step.param])
        else:
            value = step.text or ""
        if value.strip():
            label = getattr(step, "field_label", None)
            out.append(
                (label if isinstance(label, str) and label.strip() else None, value)
            )
    return out


def _count(
    view: Mapping[str, Any], label: Optional[str], value: str
) -> tuple[int, int]:
    """``(matches, mismatches)`` of one value in a view's field reads."""

    from openadapt_types.evidence import Verdict, evaluate_field, match_field

    matches = mismatches = 0
    for head, cell in view.get("pairs") or ():
        if label is not None and _norm(head) == _norm(label):
            verdict = match_field(value, str(cell))
            if verdict is Verdict.MATCH:
                matches += 1
            elif verdict is Verdict.MISMATCH:
                mismatches += 1
    for line in view.get("lines") or ():
        evidence = evaluate_field(value, str(line), label=label)
        if evidence.verdict is Verdict.MATCH:
            matches += 1
        elif evidence.verdict is Verdict.MISMATCH and evidence.basis == "label":
            # The line shows this field's label with another value.
            mismatches += 1
    return matches, mismatches


def _in_status(view: Mapping[str, Any], value: str) -> bool:
    wanted = _norm(value)
    return any(
        wanted and wanted in _norm(line) for line in view.get("status_lines") or ()
    )


def _error_shown(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    old_errors = {_norm(t) for t in before.get("error_texts") or ()}
    if any(
        _norm(t) not in old_errors for t in after.get("error_texts") or () if _norm(t)
    ):
        return True
    if int(after.get("invalid_controls") or 0) > int(
        before.get("invalid_controls") or 0
    ):
        return True
    old_lines = {
        _norm(t)
        for t in (*(before.get("lines") or ()), *(before.get("status_lines") or ()))
    }
    for line in (*(after.get("lines") or ()), *(after.get("status_lines") or ())):
        if _norm(line) not in old_lines and _FAILURE.search(str(line)):
            return True
    return False


def observe(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    intended: Sequence[tuple[Optional[str], str]],
) -> Optional[PostSaveScreenEvidence]:
    """The post-save screen check from the page before and after the save.

    None when there is nothing to check (no intended value) or either view is
    missing: the backend could not read the page, so no check ran.
    """

    if (
        not intended
        or not isinstance(before, Mapping)
        or not isinstance(after, Mapping)
    ):
        return None
    read = matched = banner = 0
    for label, value in intended:
        after_matches, after_mismatches = _count(after, label, value)
        before_matches, _ = _count(before, label, value)
        if after_matches > before_matches:
            read += 1
            matched += 1
        elif after_mismatches or after_matches:
            # Shown under its label with another value, or only where it
            # already was before the save: read, not matched.
            read += 1
        elif _in_status(after, value):
            banner += 1
    editable = {_norm(v) for v in after.get("editable_values") or () if _norm(v)}
    still_editing = any(_norm(value) in editable for _, value in intended)
    return PostSaveScreenEvidence(
        fields_intended=len(intended),
        fields_read=read,
        fields_matched=matched,
        left_edit_mode=not still_editing,
        error_shown=_error_shown(before, after),
        banner_only=read == 0 and banner > 0,
    )
