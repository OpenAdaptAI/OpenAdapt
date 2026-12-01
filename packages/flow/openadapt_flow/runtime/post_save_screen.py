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

- **Intended values** are the edits the run delivered since the previous save
  it executed (type and select steps, secret inputs left out), with the label
  of the field each went into. A value with no label can't be read field by
  field, so it counts as not read.
- **One record.** Every intended value must be read in the same record
  observation: one line (``Type: Triage | Note: <note>``), one table row
  (cells under their column headers) or one definition list. A line read is
  the value bound to its label by the shared strict matcher
  (:func:`openadapt_types.evidence.evaluate_field`); a value merely found in
  longer text, or a line without the label, is not a read. The backend leaves
  out banners, toasts and status messages, and text that isn't on screen.
- **New since the save.** The record must not have been on screen before the
  save, and no record may have shown every intended value before it, in any
  form: a record that was already showing proves nothing.
- **Left edit mode.** No editable control that held an intended value before
  the save is still showing (even if it was cleared), and no editable control
  holds one after it.
- **Error shown.** Any visible error region (``role=alert``, an id or class
  naming an error), any ``aria-invalid`` control, or a new line, table cell or
  status message with a failure word (outside the saved values themselves). A missing failure word is not proof: the
  region and ``aria-invalid`` signals carry the check in any language.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Optional, Sequence

from openadapt_flow.ir import PostSaveScreenEvidence

__all__ = ["observe"]

#: Failure words on a line or status message that appeared after the save.
#: Only ever used to say an error is shown (never to say none is).
_FAILURE = re.compile(
    r"\b(?:error|errors|failed|failure|fail|invalid|rejected|denied|declined|"
    r"unable|cannot|could not|couldn't|timed out|time out|try again|required|"
    r"unsuccessful|not successful|not saved|was not|were not|problem)\b",
    re.IGNORECASE,
)


def _norm(text: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split()).casefold()


def _pairs(record: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for pair in record.get("pairs") or ():
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            out.append((str(pair[0]), str(pair[1])))
    return out


def _signature(record: Mapping[str, Any]) -> str:
    if record.get("kind") == "line":
        return "line|" + _norm(record.get("text"))
    return f"{record.get('kind')}|" + "|".join(
        f"{_norm(h)}={_norm(v)}" for h, v in _pairs(record)
    )


def _read(
    record: Mapping[str, Any], label: Optional[str], value: str
) -> Optional[bool]:
    """True: the record shows ``value`` under ``label``. False: it shows that
    label with another value. None: the record doesn't show the field."""

    from openadapt_types.evidence import Verdict, evaluate_field, match_field

    if label is None:
        return None
    if record.get("kind") == "line":
        evidence = evaluate_field(value, str(record.get("text") or ""), label=label)
        if evidence.basis != "label":
            return None
        if evidence.verdict is Verdict.MATCH:
            return True
        if evidence.verdict is Verdict.MISMATCH:
            return False
        return None
    found: Optional[bool] = None
    for head, cell in _pairs(record):
        if _norm(head) != _norm(label):
            continue
        verdict = match_field(value, cell)
        if verdict is Verdict.MATCH:
            return True
        if verdict is Verdict.MISMATCH:
            found = False
    return found


def _texts(record: Mapping[str, Any]) -> list[str]:
    if record.get("kind") == "line":
        return [str(record.get("text") or "")]
    return [cell for _, cell in _pairs(record)]


def _error_shown(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    intended: Sequence[tuple[Optional[str], str]],
) -> bool:
    if any(_norm(t) for t in after.get("error_texts") or ()):
        return True
    if int(after.get("invalid_controls") or 0) > 0:
        return True
    values = [_norm(v) for _, v in intended if _norm(v)]

    def failure(text: str) -> bool:
        # The saved values themselves ("No problem") are not error text; a
        # value is left out only as whole words, so a short value can't
        # erase part of a failure message.
        rest = _norm(text)
        for value in values:
            rest = re.sub(r"(?<!\w)" + re.escape(value) + r"(?!\w)", " ", rest)
        return bool(_FAILURE.search(rest))

    old = {_signature(r) for r in before.get("records") or () if isinstance(r, Mapping)}
    old_status = {_norm(t) for t in before.get("status_texts") or ()}
    for record in after.get("records") or ():
        if not isinstance(record, Mapping) or _signature(record) in old:
            continue
        if any(failure(text) for text in _texts(record)):
            return True
    for text in after.get("status_texts") or ():
        if _norm(text) not in old_status and failure(str(text)):
            return True
    return False


def _still_editing(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    intended: Sequence[tuple[Optional[str], str]],
) -> bool:
    values = [_norm(v) for _, v in intended if _norm(v)]

    def holds(item: Mapping[str, Any]) -> bool:
        current = _norm(item.get("value"))
        if not current:
            return False
        if item.get("rich"):
            return any(v in current for v in values)
        return current in values

    editing = {
        str(item.get("key"))
        for item in before.get("editables") or ()
        if isinstance(item, Mapping) and holds(item)
    }
    for item in after.get("editables") or ():
        if not isinstance(item, Mapping):
            continue
        if str(item.get("key")) in editing or holds(item):
            return True
    return False


def observe(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    intended: Sequence[tuple[Optional[str], str]],
) -> Optional[PostSaveScreenEvidence]:
    """The post-save screen check from the page before and after the save.

    None when there is nothing to check (no intended value), either view is
    missing (the backend could not read the page), or the shared matcher is
    not installed (an ``openadapt-types`` older than 0.25).
    """

    if (
        not intended
        or not isinstance(before, Mapping)
        or not isinstance(after, Mapping)
    ):
        return None
    try:
        import openadapt_types.evidence  # noqa: F401
    except ImportError:  # pragma: no cover - openadapt-types before 0.25
        return None
    before_records = [r for r in before.get("records") or () if isinstance(r, Mapping)]
    old = {_signature(r) for r in before_records}
    # A record that already showed every intended value before the save, in
    # any form, proves nothing about this save.
    if any(
        all(_read(r, label, value) is True for label, value in intended)
        for r in before_records
    ):
        shown_before = [True] * len(intended)
    else:
        shown_before = [False] * len(intended)
    best_read = best_matched = 0
    for record in after.get("records") or ():
        if not isinstance(record, Mapping) or _signature(record) in old:
            continue
        reads = [
            None if was_shown else _read(record, label, value)
            for (label, value), was_shown in zip(intended, shown_before)
        ]
        read = sum(r is not None for r in reads)
        matched = sum(r is True for r in reads)
        if (matched, read) > (best_matched, best_read):
            best_read, best_matched = read, matched
    banner = best_read == 0 and any(
        _norm(value) and _norm(value) in _norm(text)
        for _, value in intended
        for text in after.get("status_texts") or ()
    )
    return PostSaveScreenEvidence(
        fields_intended=len(intended),
        fields_read=best_read,
        fields_matched=best_matched,
        left_edit_mode=not _still_editing(before, after, intended),
        error_shown=_error_shown(before, after, intended),
        banner_only=banner,
    )
