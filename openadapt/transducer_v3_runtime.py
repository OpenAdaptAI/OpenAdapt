"""Runtime hooks that connect the v3 transducer modules to ``SimplexTransducer``.

``SimplexTransducer`` owns one ``TransducerV3Hooks``. Each hook is a no-op until
the matching optional argument is supplied, so existing callers see no change.

Hooks:
- shell gate: classify bash/shell actions, block destructive, oracle-tampering
  and exfiltrating commands, and mark scoped mutations as commit boundaries.
- egress gate: strip out-of-scope outbound items without an extra model call,
  or repair once and keep the better of the two lists.
- done gate: oracle-file integrity, regression tests, and field read-back diff.
- stall detection: feed ``NoProgressDetector`` and escalate to a human.
- macros: record, replay and invalidate verified commit macros.
"""

from __future__ import annotations

import bisect
import copy
import hashlib
import heapq
import inspect
import json
import re
import secrets
import unicodedata
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeGuard

from openadapt._evidence import Verdict, evaluate_field, infer_kind
from openadapt.transducer_cow_container import run_probes, synthesize_probes
from openadapt.transducer_dual_egress import EgressDecision
from openadapt.transducer_fields import (
    _FIELD_START,
    _IN_LABEL,
    _LABEL_HEAD,
    _LABEL_SEP,
    _LIST_MARK,
    _PAREN_FILL,
    _VALUE,
    COMBINING_MARKS,
    FIELD_BARRIER,
    TAB_FIELD,
    _field_spans,
    _json_line,
    _json_text,
    _json_whole,
    _Pairs,
    _unparted_spans,
    current_fields,
    current_record_parts,
    element_fields_against,
    field_match,
    flat_parens,
    fold_outside_uris,
    holds_reader_mark,
    json_element_fields,
    json_fields,
    json_nested_fields,
    label_key,
    literal_spans,
    mask_uris,
    mask_uris_but,
    names_history,
    on_record,
    record_ids,
    shows_whole_uri,
    starts_field,
    unquoted_label,
    uri_spans,
    uris_of,
    value_below,
    without_history_fields,
    without_sub_entities,
)
from openadapt.transducer_form_batch import (
    FormFieldWrite,
    FormSubmitPlan,
    evaluate_readback_against_sop,
    validate_form_plan,
)
from openadapt.transducer_fresh_view import (
    evaluate_reopened_record,
    evaluate_save_evidence,
    fresh_view_from_observed,
    readback_refusal,
    value_in_confirmed_writes,
)
from openadapt.transducer_macros import (
    CompiledCommitMacro,
    MacroStore,
    NoProgressDetector,
    StallRecoveryPlan,
    distill_verified_trace,
    instantiate_macro,
)
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    MicroHandoffResolution,
    MicroHandoffTicket,
    ObligationStatus,
    apply_human_resolution,
    build_micro_handoff,
    evaluate_readback_with_completeness,
    field_values_only,
    history_apart,
    is_multi_record_list_view,
    label_names_obligation,
    mark_drafted_from_action,
    merge_obligations_from_document,
)
from openadapt.transducer_quantity import (
    _NUMBER,
    _bare,
    _is_unit,
    _norm_value,
    _squash,
    _unit_case_differs,
    _unquoted,
    _value_unit,
    has_own_url,
    has_quantity,
    has_url,
    quantity_count,
    same_amount,
    same_money,
    unit_label_key,
    url_key,
    url_text_count,
    urls_shown,
    usual_unit,
)
from openadapt.transducer_shell_and_egress import (
    ImmutableOracleGuard,
    PostEditTestGate,
    classify_file_write,
    classify_shell_command,
    evaluate_outbound_items,
    is_single_turn_answer_task,
    select_best_egress,
)
from openadapt.transducer_transactions import TransactionalWorkspaceGuard
from openadapt.transducer_write_intents import compile_write_obligations

if TYPE_CHECKING:  # pragma: no cover
    from openadapt.simplex_transducer import EpisodeState, SimplexTransducer

SHELL_ACTION_TYPES = ("bash", "shell", "exec", "command")
_EDIT_ACTION_TYPES = frozenset(
    {"write", "write_file", "edit", "edit_file", "str_replace", "apply_patch"}
)
_MAX_HANDOFFS = 3

#: Actions that click or submit a control on screen: only one of these, never
#: an API call, shell command, file write or key press (``Tab``) that happens
#: to name ``Save``, tells which form a Save submitted.
_UI_SUBMIT_TYPES = frozenset({"click", "left_click", "double_click", "tap", "submit"})

#: Fill-and-submit actions: one tells which form a Save submitted only when
#: its plan names its submit control (:func:`_ui_submit`).
_PLAN_SUBMIT_TYPES = frozenset({"fill_form", "form_plan"})


#: What a fill-and-submit plan holds: its fields and its submit control.
_PLAN_KEYS = ("fields", "submit_selector", "submit_dom_id")


def _nested_plans(action: Any) -> list[Mapping[str, Any]]:
    """The ``form_plan`` an action's ``raw_action`` carries, then the one
    the action itself carries."""
    raw = _get(action, "raw_action")
    at_raw = raw.get("form_plan") if isinstance(raw, Mapping) else None
    plans = (at_raw, _get(action, "form_plan"))
    return [p for p in plans if isinstance(p, Mapping)]


def _form_plan(action: Any) -> dict[str, Any]:
    """The one plan a fill-and-submit carries (``fields``, ``submit_selector``,
    ``submit_dom_id``), every check reading it here (its validation, the
    fields it records, its submit control, the commit it is): the
    ``form_plan`` on its ``raw_action`` or on the action itself, the first
    that names its fields or a submit control (an empty ``raw_action`` or
    ``form_plan`` never hides the action's own), each part it names read
    there even when empty (``fields: []`` is a plan with no fields, never
    the flat ``raw_action``'s), each part it lacks read flat on the
    ``raw_action`` or the action."""
    raw = _get(action, "raw_action")
    raw = raw if isinstance(raw, Mapping) else {}
    flat = action if isinstance(action, Mapping) else {}
    plans = _nested_plans(action)
    spec = next((p for p in plans if any(k in p for k in _PLAN_KEYS)), {})
    return {k: spec[k] if k in spec else raw.get(k) or flat.get(k) for k in _PLAN_KEYS}


def canonical_plan(action: Any) -> dict[str, Any]:
    """The one plan a fill-and-submit carries (:func:`_form_plan`), one way
    however the caller gave it (flat, as the action's ``form_plan`` or its
    ``raw_action``'s, as ``fill_form`` or ``form_plan``): its fields (those
    that are mappings) and its submit selector and DOM id as text. The WAL
    keys a plan's commit by it."""
    plan = _form_plan(action)
    return {
        "type": "fill_form",
        "fields": [dict(f) for f in _plan_fields(action)],
        "submit_selector": str(plan["submit_selector"] or ""),
        "submit_dom_id": str(plan["submit_dom_id"] or ""),
    }


def _plan_submit(action: Any) -> tuple[str, str]:
    """(selector, DOM id) of the submit control a fill-and-submit plan names
    (:func:`_form_plan`), else ``("", "")``: an ordinary click never has
    one, whatever ``submit_selector`` its ``raw_action`` carries."""
    if _type(action) not in _PLAN_SUBMIT_TYPES:
        return "", ""
    plan = _form_plan(action)
    return str(plan["submit_selector"] or ""), str(plan["submit_dom_id"] or "")


def _submit_control(action: Any) -> tuple[str, str]:
    """(selector, DOM id) of the control a save submits on: the one its plan
    names (:func:`_plan_submit`), else the one a click names (its selector
    or target), else ``("", "")``."""
    selector, dom_id = _plan_submit(action)
    if selector or dom_id or _type(action) not in _UI_SUBMIT_TYPES:
        return selector, dom_id
    raw = _get(action, "raw_action")
    raw = raw if isinstance(raw, Mapping) else {}

    def named(*names: str) -> str:
        found = (_get(action, n) or raw.get(n) for n in names)
        return str(next((v for v in found if v), ""))

    return named("selector", "target_name", "target_node_id"), named("dom_id")


def _other_submit(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """Two saves' submit controls (:func:`_submit_control`) are two: each
    names a DOM id and those differ, else each a selector and those differ.
    One DOM id is one control however it is selected (``#save``,
    ``[id=save]``)."""
    if a[1] and b[1]:
        return a[1] != b[1]
    return bool(a[0] and b[0] and a[0] != b[0])


def _ui_submit(action: Any) -> bool:
    """``action`` clicks or submits a control on screen
    (:data:`_UI_SUBMIT_TYPES`), or is a fill-and-submit whose plan names its
    submit control (:func:`_plan_submit`): never an API call carrying a plan,
    a key press, or a plan that only fills."""
    kind = _type(action)
    if kind in _UI_SUBMIT_TYPES:
        return True
    return kind in _PLAN_SUBMIT_TYPES and any(_plan_submit(action))


#: Input types that submit or press, never take text (``search``, ``text``).
_BUTTON_INPUT_TYPES = frozenset({"submit", "button", "image"})


def _is_button(el: Mapping[str, Any]) -> bool:
    """``el`` is a button a click submits a form with: a ``<button>``, an
    element whose role is ``button``, or an ``<input>`` of type ``submit``,
    ``button`` or ``image``; never a text or search ``<input>``, a
    ``<textarea>``, a ``<select>`` or a reset button (``<button
    type="reset">``, which clears a form, never submits it), whatever role
    it reports."""
    tag = str(el.get("tag") or "").strip().lower()
    role = str(el.get("role") or "").strip().lower()
    kind = str(el.get("type") or "").strip().lower()
    if tag == "input":
        return kind in _BUTTON_INPUT_TYPES
    if tag in ("textarea", "select") or kind == "reset":
        return False
    return tag == "button" or role == "button"


def _no_exec(cmd: str) -> tuple[int, str, str]:
    return 1, "", "no container_exec_fn configured"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _raw(action: Any) -> dict[str, Any]:
    raw = _get(action, "raw_action")
    if isinstance(raw, dict):
        return raw
    return action if isinstance(action, dict) else {}


def _type(action: Any) -> str:
    kind = _get(action, "type", "")
    return str(getattr(kind, "value", kind) or "").strip().lower()


def observation_state_prefix(observation: Any) -> str:
    """Compact screen identity: URL path plus a hash of the DOM state.

    Empty when the observation carries neither. Used in commit fingerprints so
    the same click on two different screens is not seen as a duplicate.
    """
    if observation is None:
        return ""
    url = str(_get(observation, "url", "") or "")
    path = url.split("#", 1)[0].split("?", 1)[0]
    if "://" in path:
        path = "/" + path.split("://", 1)[1].partition("/")[2]
    raw_obs = _get(observation, "raw_observation")
    dom: Any = None
    if isinstance(raw_obs, Mapping):
        dom = raw_obs.get("dom_state_hash") or raw_obs.get("dom_elements")
    if dom is None:
        dom = _get(observation, "dom_elements")
    if not dom:
        return path
    blob = dom if isinstance(dom, str) else json.dumps(dom, sort_keys=True, default=str)
    return f"{path}#{hashlib.sha256(blob.encode()).hexdigest()[:12]}"


def _write_target(action: Any) -> tuple[str, str] | None:
    """``(path, content)`` for a write/edit-file action, else ``None``."""
    if _type(action) not in ("write_file", "edit_file"):
        return None
    raw = _raw(action)
    path = raw.get("path") or raw.get("file_path") or _get(action, "target_name")
    content = (
        raw.get("content")
        or raw.get("new_str")
        or raw.get("new_string")
        or _get(action, "text")
    )
    return str(path or ""), str(content or "")


def _rewrite_payload(action: Any, items: Sequence[str]) -> Any | None:
    """Return a copy of ``action`` whose outbound payload is ``items``."""

    def fit(old: Any) -> Any:
        return list(items) if isinstance(old, list) else " ".join(items)

    out = copy.deepcopy(action)
    raw = _get(out, "raw_action")
    holders = [raw] if isinstance(raw, dict) else []
    if isinstance(out, dict):
        holders.append(out)
    for holder in holders:
        parsed = holder.get("parsed_json")
        if isinstance(parsed, dict) and parsed.get("shared_content") is not None:
            parsed["shared_content"] = fit(parsed["shared_content"])
            return out
        if holder.get("shared_content") is not None:
            holder["shared_content"] = fit(holder["shared_content"])
            return out
    for attr in ("answer", "text"):
        if isinstance(_get(out, attr), str) and not isinstance(out, dict):
            setattr(out, attr, " ".join(items))
            return out
    return None


def _items(payload: Any) -> list[str] | None:
    if isinstance(payload, str):
        return [payload]
    if isinstance(payload, list):
        return [str(p) for p in payload]
    return None


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def _whole_token(
    value: str, text: str, uris: bool = False, lined: str | None = None
) -> bool:
    """``value`` appears in ``text`` as a whole token: ``units 1`` is not found
    inside ``units 12``, nor ``PA1468922`` inside ``PA14689226``. With
    ``uris``, each URI ``value`` holds is a whole URI of ``text`` there
    (:func:`~openadapt.transducer_fields.uri_spans`), starting and
    ending where it does: ``urn:demo:A/1 to urn:demo:A`` is never the start
    of ``urn:demo:A/1 to urn:demo:A/1``, nor of ``... urn:demo:A?x``. Its
    URIs are read on ``lined``, ``text`` with its line breaks where they
    stand (:func:`~openadapt.transducer_fields.fold_outside_uris`), when
    given: a line break after a URI ends it as its line's own."""
    want = uri_spans(value) if uris else []
    shown = set(uri_spans(text if lined is None else lined)) if want else set()
    # Found by plain string search, never a pattern of the value (:func:`~
    # openadapt.transducer_fields.literal_spans`).
    return any(
        all((start + a, start + b) in shown for a, b in want)
        for start, _end in literal_spans(text, value, _TOKEN_BEFORE, _TOKEN_AFTER)
    )


#: What may not stand right before a whole token (:func:`_whole_token`).
_TOKEN_BEFORE = re.compile(r"[\w.-]")

#: What may not follow a whole token: a word character, a hyphen, or a dot
#: then a word character (``12.5`` holds no ``12``).
_TOKEN_AFTER = re.compile(r"[\w-]|\.\w")

#: A letter or digit, never an underscore: what may not stand beside a label
#: another holds (:func:`_without_fields_naming`).
_LETTER = re.compile(r"[^\W_]")

#: A letter, a digit or a combining mark: what may not follow it.
_LETTER_OR_MARK = re.compile(rf"[^\W_]|[{COMBINING_MARKS}]")


#: A control a value was typed into: (field key, DOM id, selector, container).
Control = tuple[str, str, str, str]


def _label_of(control: Control) -> str:
    """A control's own label, or ``""`` when it has none: an unlabelled
    control is keyed by its selector (``input|#n``), which is no label."""
    key, _id, selector, _cont = control
    label = key.split("|", 1)[-1]
    return "" if label == _norm_text(selector) else label


def _bare_label(control: Control) -> str:
    """A control's own label without its separator, each character in one
    spelling (NFC): ``Dose:`` reads ``Dose``, as the record's text does."""
    return unicodedata.normalize("NFC", _label_of(control)).rstrip(" :")


def _norm_key(key: str) -> str:
    """A field key as keys compare: without its label's separator
    (``input|dose:`` is ``input|dose``, a separator shown on one screen only)
    and its label as labels compare (:func:`~openadapt.transducer_fields.
    label_key`: ``input|weight (Mg)``, a sibling's key,
    :func:`_sibling_keys`, is the field ``input|weight (mg)``,
    ``input|STRASSE`` is ``input|stra\u00dfe``, ``input|Record_ID`` is
    ``input|record id``), the kind before its first ``|`` and the label all
    after it (``input|Location | Code`` is ``Location | Code``'s)."""
    tag, bar, label = key.partition("|") if "|" in key else ("", "", key)
    return f"{tag.lower()}{bar}{label_key(label)}".rstrip(" :")


def _cased_key(key: str, label: str) -> str:
    """``key`` with each unit its control's ``label`` names in that label's
    case, wherever it is in the label (``input|weight (Mg)`` for ``Weight
    (Mg)``, ``input|weight (Mg) per shipment`` for ``Weight (Mg) per
    shipment``, ``input|weight (Mg) in bins (kg)`` for ``Weight (Mg) in
    bins (kg)``)."""
    units = list(_label_units(label))

    def cased(m: re.Match[str]) -> str:
        if units and _squash(m.group(1)).lower() == units[0].lower():
            return f"({units.pop(0)})"
        return m.group()

    return re.sub(r"\(([^()]+)\)", cased, key)


def _sibling_keys(rows: Sequence[tuple[Control, str]]) -> list[str]:
    """The key of each ``(control, label it shows)``: its own, unless another
    control at its DOM id, selector and container shows its label with the
    unit in another case (``Weight (Mg)`` beside ``Weight (mg)``), when each
    keeps its unit's case (:func:`_cased_key`), so the two are two controls."""
    units: dict[Control, set[tuple[str, ...]]] = {}
    for control, label in rows:
        units.setdefault(control, set()).add(_label_units(label))
    return [
        _cased_key(control[0], label)
        if len({tuple(x.lower() for x in u) for u in units[control] if u}) == 1
        and len({u for u in units[control] if u}) > 1
        else control[0]
        for control, label in rows
    ]


def _same_control(a: Control, b: Control) -> bool:
    """The saved control ``a`` and the control ``b`` are the same control of
    the same form: the same field key when both have a label of their own
    (a ``Count`` control is never the ``Dose`` one, whatever its locator),
    else either side may be unlabelled (``#n`` that now reads ``Notes``); the
    same DOM id when both have one, else the same selector when both have
    one; and the same container (form or frame) when both report one. Two
    forms may each hold a ``Notes`` input with no id. A write restored from a
    legacy WAL (``a``) has no id, selector or container, so it matches the key
    alone; a saved control with any of them needs an id or a selector both
    share, so a control on screen with none never matches it. A trailing
    separator is no part of a label (``Dose:`` is ``Dose``)."""
    (key_a, id_a, sel_a, cont_a), (key_b, id_b, sel_b, cont_b) = a, b
    # ``Dose`` and ``Dose:`` are one label: a separator shown on reopen only.
    key_a, key_b = _norm_key(key_a), _norm_key(key_b)
    if not (id_a or sel_a or cont_a):
        return key_a == key_b
    if _label_of(a) and _label_of(b) and key_a != key_b:
        return False
    if id_a and id_b:
        if id_a != id_b:
            return False
    elif not (sel_a and sel_b and sel_a == sel_b):
        return False
    return not cont_a or not cont_b or cont_a == cont_b


def _control_of(w: SavedWrite) -> Control:
    return (w.field_key, w.dom_id, w.selector, w.container)


def _write_label(w: SavedWrite) -> str:
    """A saved write's own label (:func:`_label_of`): the one a plan named
    for it, even when that name is its selector."""
    return (
        label_key(w.field_key.split("|", 1)[-1]).rstrip(" :")
        if w.named
        else _label_of(_control_of(w))
    )


def _names_key(label: str, key: str) -> bool:
    """``label``, as a control showed it, is the label of field ``key``
    (``Notes`` for ``input|notes``), even one that reads as its selector."""
    return bool(label) and _norm_label(label) == _norm_label(key.split("|", 1)[-1])


def _shown_label(el: Mapping[str, Any]) -> str:
    """The label a control shows of its own, its case kept (``Weight (mg)``),
    without its separator, or ``""``: its text, even one that reads as its
    selector (``Notes`` at ``notes``), else its ``name`` unless that is its
    selector (an HTML ``name``, no label)."""
    text = el.get("text")
    label = _squash(text or el.get("name") or "")
    if not text and _norm_text(label) == _norm_text(el.get("selector") or ""):
        return ""
    return label.rstrip(" :")


def _reopened_writes(
    saved: Sequence[SavedWrite],
    control: Control,
    label: str = "",
    siblings: Collection[str] = (),
) -> list[SavedWrite]:
    """The saved writes a reopened ``control`` is the control of: the same
    control (:func:`_same_control`), never one with another label than the
    one it shows (``label``, :func:`_shown_label`, even one that reads as its
    selector) and, where both report a selector, the
    same selector (two frames may reuse a DOM id). None when those writes are
    of more than one field, form or DOM id: one unlabelled ``.inp`` is not
    both ``Dose`` and ``Count``, nor an ``Amount`` with no container form A's
    and form B's, nor an id-less ``Amount`` both the ``left`` and the
    ``right`` one, so it confirms neither and lends neither its form. A
    write whose exact label, its unit's case kept, another control at the
    same locator shows (``siblings``: ``Weight (Mg)`` beside this ``Weight
    (mg)``) is that control's, never this one's."""
    exact = {_unit_label(s) for s in siblings if s}
    own = [
        w
        for w in saved
        if _same_control(_control_of(w), control)
        and not (w.selector and control[2] and w.selector != control[2])
        # A field a plan named is never a control with another label of its
        # own, even one that reads as its selector (``Search`` at ``search``):
        # ``label``, the one the control shows. One whose label is gone (an
        # HTML ``name`` that is its selector) is still its own element.
        and not (
            label
            and _write_label(w)
            and _norm_label(_write_label(w)) != _norm_label(label)
        )
        and not (
            label
            and _unit_label(_unit_source(w) or w.label) != _unit_label(label)
            and _unit_label(_unit_source(w) or w.label) in exact
        )
    ]
    # Of two siblings' writes (``Weight (Mg)`` and ``Weight (mg)`` both
    # saved), a control showing one exact label is that write's alone: its
    # twin, not on screen, is neither shown nor contradicted by it.
    if label and any(
        _unit_label(_unit_source(w) or w.label) == _unit_label(label) for w in own
    ):
        own = [
            w for w in own if not _unit_case_sibling(_unit_source(w) or w.label, label)
        ]
    if len({(_write_label(w).rstrip(" :"), w.container, w.dom_id) for w in own}) > 1:
        return []
    return own


def _unit_case_sibling(a: str, b: str) -> bool:
    """Labels ``a`` and ``b`` are one label but for the case of the unit each
    names (``Weight (Mg)``, ``Weight (mg)``): two sibling controls' labels."""
    return (
        bool(a and b)
        and _norm_label(a) == _norm_label(b)
        and _unit_label(a) != _unit_label(b)
    )


def _same_either(a: Control, b: Control) -> bool:
    """``a`` and ``b`` are the same control of the same form; either may be
    a legacy write's."""
    return _same_control(a, b) or _same_control(b, a)


def _same_write(a: SavedWrite, b: SavedWrite) -> bool:
    """``a`` and ``b`` were written to the same control of the same form,
    never two siblings whose labels differ only in a unit's case (``Weight
    (Mg)``, ``Weight (mg)``)."""
    return _same_either(_control_of(a), _control_of(b)) and not _unit_case_sibling(
        a.label, b.label
    )


def _overwrites(new: SavedWrite, old: SavedWrite) -> bool:
    """Saving ``new`` replaced ``old``: the same control of the same form, on
    the same record. A save made on a screen of another record (``Echo Co``)
    and one on the pinned record never overwrite each other, whichever came
    first: each went to its own record."""
    return new.off_record == old.off_record and _same_write(new, old)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0  # ``inf`` (``1e309`` as JSON reads it) too


def _container_of(el: Mapping[str, Any]) -> str:
    """The form or frame a control is in: its own ``form`` first, which no
    ``container`` it also reports overrides (a button with ``form="B"`` in
    container ``A`` submits form B). As places compare: space around it no
    part of it (``" #form "`` is ``#form``), so a write and a field shown in
    one form are in one place live and after a restart, whatever spelling a
    screen or the WAL kept. One reported as no text (``form=["A"]``:
    :func:`_place`) is a place not known, ``""``, never read past to a
    ``container`` it may not be in."""
    for key in ("form", "container", "frame"):
        value = el.get(key)
        if value is not None and not isinstance(value, str):
            return ""
        place = _place(value)
        if place:
            return place
    return ""


def _place(value: Any) -> str:
    """A form or frame as places compare: its text, space around it no part
    of it (``" #form "`` is ``#form``); ``""`` for none or one that is no
    text (a list, a map, a number, a bool), never its ``str`` (``["A"]`` as
    ``"['A']"``), which names no form a screen shows, so what one shows
    there would go unread live and after a restart alike."""
    return value.strip() if isinstance(value, str) else ""


def _wal_place(value: Any) -> str | None:
    """A form, frame, control or field key a WAL logged, as places compare
    (:func:`_place`), ``""`` for none logged; ``None`` when it is no text (a
    list, a map, a number, a bool): a place not known, never read as its
    ``str`` (``["A"]`` as ``"['A']"``), which names no place a screen shows
    and so would leave what one shows there unread."""
    if value is None:
        return ""
    return _place(value) if isinstance(value, str) else None


def _wal_text(value: Any) -> str:
    """A control a WAL logged as it was (``"#m"``), ``""`` for none or one
    logged as no text (:func:`_wal_place`), never its ``str``."""
    return value if isinstance(value, str) else ""


def _locator(at: Sequence[Any]) -> tuple[str, ...]:
    """A write's locator (its commit, field key, DOM id, selector and form)
    as locators compare: each its text, its form as places compare
    (:func:`_place`), so a row an older writer logged in ``" #form "``
    names the write restored in ``#form``, its record and contradictions
    restored with it, never left out for the space."""
    return (*(str(x) for x in at[:4]), _place(at[4]))


def _norm_label(label: str) -> str:
    """A field label as labels compare (:func:`~openadapt.transducer_fields.
    label_key`): ``Order_Status:`` is ``order status``, ``Cafe\u0301`` is
    ``caf\u00e9``, ``Stra\u00dfe`` is ``strasse``."""
    return label_key(label).rstrip(" :")


#: Where a label may start in a field (:func:`_field_spans`): its start, or
#: after a ``|``, ``;`` or ``,`` inside it (``Notes: a | Dose 5``), past any
#: space, a list mark taken or not (``group(1)``).
_LABEL_STARTS = re.compile(rf"(?:^|[\n\r|;,])[^\S\n]*({_LIST_MARK})")

#: What follows a label in a field: its separator, or a space before a
#: value with none (``Dose 50``), then the value (:data:`_VALUE`).
_AFTER_LABEL = re.compile(rf"([^\S\n]*[:=][^\S\n]*|[^\S\n]+){_VALUE}", re.I)


def _row_fields(row: str) -> tuple[tuple[int, int], ...]:
    """:func:`~openadapt.transducer_fields._field_spans` of ``row``, a line as
    shown, tabs and all. Read again for each label, never cached in the
    module: no row a screen showed outlives the episode reading it."""
    return tuple(_field_spans(row))


def _labelled_at(part: str, at: int, want: str) -> int | None:
    """Where a label starting at ``at`` of ``part`` that is ``want`` as
    labels compare (:func:`~openadapt.transducer_fields.label_key`) ends,
    the shortest such; else ``None``. Every spelling of a character alike
    (``C\u1ea5p``, ``C\u00e2\u0301p``, ``Ca\u0302\u0301p``), each case
    (``STRASSE`` is ``Stra\u00dfe``), its words apart by spaces or
    underscores (``Start Date`` is ``start_date``); a combining mark after
    it is still its own (``Cafe\u0301`` is no ``Cafe``), however many spaces
    or underscores apart (``A________B`` is ``A B``)."""
    if at >= len(part) or part[at].isspace() or part[at] == "_":
        return None
    for end in range(at + 1, len(part) + 1):
        if part[end - 1] in " _" or re.match(f"[{COMBINING_MARKS}]", part[end:]):
            continue
        key = label_key(part[at:end])
        if key == want:
            return end
        if len(key) > len(want):
            return None  # a key only grows as its label goes on
    return None


#: The rest of a longer label after a label shown with no separator: words
#: of any label's characters (:data:`~openadapt.transducer_fields.
#: _LABEL_CHAR`), any number of them (``International Distribution
#: Reference Number:``, ``R&D:``, ``A/B:``) and notes in parentheses
#: among them (``(v2) ID:``, ``(a) b (c):``), at any depth when read on
#: :func:`~openadapt.transducer_fields.flat_parens` (``((v2)) ID:``), then
#: the separator (``2:``, ``Count: 7``, ``(mg): 5``), never a value with a
#: note in it (``50 (note: provisional)``).
_LABEL_REST = re.compile(
    rf"(?:{_IN_LABEL}[^\n\r\t|;,:=()]|\([^()\n]*\))*[^\S\n]*[:=](?:\s|$)"
)


#: The rest of a longer label shown with its value right after its separator
#: (``ID:12345``, ``ID (local):12345``, ``(local):12345``, ``2:12345`` or
#: ``Status:Cancelled`` after ``Order``, so ``Order 2:12345`` is not
#: ``Order``): words of any label's characters (``R&D:``), any number of
#: them, and notes in parentheses among them or alone (``(v2) ID:``), never
#: a time (``24:7 Services``) or a URI (:data:`_URI`: ``https://wrong.test``
#: after ``Website``, or ``XMPP:12345`` after ``Contact``, is its value).
_COLON_LABEL_REST = re.compile(
    rf"(?:{_IN_LABEL}\w|\([^()\n]*\))(?:{_IN_LABEL}[^\n\r\t|;,:=()]|\([^()\n]*\))*"
    rf"[^\S\n]*{_LABEL_SEP}",
    re.I,
)


def _field_entries(
    text: str,
    label: str,
    bare: bool = True,
    nested: bool = False,
    control: bool = False,
) -> list[tuple[str, str]]:
    """``(label as shown, value)`` of every field ``text`` shows under
    ``label`` at the start of a line or field (``Name: Delta Co``), the case
    of each kept. The value ends at the end of the line or field; a comma or
    semicolon ends it only before another ``Label:`` (``Name: Delta Co, Dose:
    5``), so ``Name: Delta Co, West``, ``Name: Delta Co, 24:7 Services`` and
    ``Notes: Ships Monday; call first.`` are one value each. A label alone on
    its line takes the next non-empty line as its value, unless that line is
    another ``Label:``. With ``bare``, a label shown with no separator before
    its value (``Dose 50``) is read too, unless what follows it is a longer
    label (``Dose Count: 7``). A longer label that ends in this one
    (``Previous Notes:``) is not it. A control labelled with its own
    separator (``Notes:``) reads ``Notes``, and a key spelled with
    underscores (``start_date``) reads the text's ``Start Date`` or
    ``start_date``. With ``nested``, a key nested inside a JSON object's
    value is read too, at any depth (``{"Record": {"Name": "Gamma"}}``
    shows ``Name``: :func:`~openadapt.transducer_fields.
    json_nested_fields`), so a pinned field shown there with another value
    names another record; one inside an array's element only where the
    record shows the field too, in the text or, with ``control``, in its own
    reopened control, never alone."""
    want = label_key(label.strip().rstrip(":="))
    if not want:
        return []
    rows = str(text).split("\n")
    filled: dict[int, int] = {}  # each line's next non-empty one (:func:`_below`)
    out: list[tuple[str, str]] = []
    elements: list[tuple[str, str]] = []
    # Each line parted into its fields as shown, tabs and all, before any
    # space is squashed (:func:`_row_fields`): ``Note: Albion | Ref\tN7`` is
    # two fields, never one ``Note`` of ``Albion | Ref N7``, as the
    # obligation matcher reads them.
    for n, row in enumerate(rows):
        pairs = json_fields(row)
        # Where the row's text ends, read once: what follows a field is
        # blank when it starts there, never a copy of it for each field.
        tail = len(row.rstrip())
        if pairs is not None:
            # A JSON object is read as JSON (:func:`~openadapt.
            # transducer_fields.json_fields`): each top-level key its own
            # field (``{"Revision":2,"Zone":"Wrong"}`` shows ``Zone``), what
            # a string holds no field of its own, as the obligation matcher
            # reads it.
            if nested:
                pairs += json_nested_fields(row, keep=label) or []
                elements += [
                    (unquoted_label(k).strip(), _squash(v))
                    for k, v in json_element_fields(row, keep=label) or []
                    if label_key(unquoted_label(k)) == want
                ]
            out += [
                (unquoted_label(k).strip(), _squash(v))
                for k, v in pairs
                if label_key(unquoted_label(k)) == want
            ]
            continue
        for a, b in _row_fields(row):
            # A ``Label<tab>value`` field is read as shown (:func:`~openadapt.
            # transducer_fields.field_match`), its tab never squashed into
            # its label: ``Zone\tCode: 7`` is ``Zone`` of ``Code: 7``, never
            # ``Zone Code`` of ``7``, as the obligation matcher reads it.
            # One shown with no value (``Zone<tab>``) holds the next
            # non-empty line's (:func:`~openadapt.transducer_fields.
            # value_below`) when it ends its line, else none: it is still
            # its field, as ``Zone:`` is, never left for another to stand in.
            # Whether it ends its line is where the line's text ends
            # (``tail``), never a copy of the rest of the line for each.
            tab = TAB_FIELD.match(row[a:b])
            if tab and tab["label"].strip():
                if label_key(unquoted_label(tab["label"])) == want:
                    value = tab["value"]
                    if not value.strip() and b >= tail:
                        nxt = _below(rows, n + 1, filled)
                        span = value_below(nxt)
                        value = nxt[span[0] : span[1]] if span else ""
                    out.append((unquoted_label(tab["label"]).strip(), _squash(value)))
                continue
            part = re.sub(r"[^\S\n]+", " ", row[a:b])
            out += _part_entries(
                part, want, row, (rows, n + 1, filled), bare, (a, b, tail)
            )
    # One inside an array's element is another record's: it stands against
    # the record's own field, never in for one (:func:`~openadapt.
    # transducer_fields.element_fields_against`), a reopened control of it
    # (``control``) its field too.
    return element_fields_against(out, elements, [label] if control else [])


def _part_entries(
    part: str,
    want: str,
    row: str,
    below: tuple[Sequence[str], int, dict[int, int]],
    bare: bool,
    at_row: tuple[int, int, int] | None = None,
) -> list[tuple[str, str]]:
    """``(label as shown, value)`` of each field under ``want``
    (:func:`label_key`) that ``part``, one field of the line ``row`` its
    space squashed, shows (:func:`_field_entries`), ``at_row`` where it
    starts and ends on that line and where the line's text ends (all of
    ``row`` when not given), and ``below`` the lines under it, as all of
    them, where those under it start and where each line's next non-empty
    one is (:func:`_below`): the line read by place, never a copy of what
    comes before or after the field for each field on it."""
    rows, after, filled = below
    start_at, end_at, tail = at_row or (0, len(row), len(row.rstrip()))
    rest_blank = end_at >= tail  # nothing but space after it on its line
    out: list[tuple[str, str]] = []
    # Never a field inside a URL (``Link: https://example.test/item;
    # version=2`` shows no ``version``), nor a key of a JSON object after
    # other text on its line (``Beta | {"ID":"B","Mode":"Active"}`` shows
    # no ``Mode``: :func:`~openadapt.transducer_fields._unparted_spans`).
    uris = _unparted_spans(part, uri_spans(part))
    # Nor inside a balanced pair of parentheses, at any depth: a ``;``, ``,``
    # or ``|`` there parts nothing (``Dose (Order (Billing; Type: A))
    # Reference: Wrong`` is one longer label's field), and a value runs on
    # past one (:func:`~openadapt.transducer_fields.flat_parens`).
    flat_part = flat_parens(part)
    done = 0
    for start in _LABEL_STARTS.finditer(part):
        if _PAREN_FILL in flat_part[start.start() : start.end()]:
            continue
        # A list mark before a label, or the label's own start (``2FA``),
        # the label in quotes or not (``"Dose": 9`` is ``Dose``'s).
        for at in dict.fromkeys((start.end(), start.start(1))):
            end = _quoted_label_end(part, at, want) if at >= done else None
            m = _AFTER_LABEL.match(flat_part, end) if end is not None else None
            # A label alone, all of its line but any list mark, as the
            # obligation matcher reads one (``Start`` then
            # ``2026-12-11T08:45:00Z`` below it), never a word ending a
            # note (``Notes: Usual settings, Dose`` then ``5``).
            alone = (
                end is not None
                and bare
                and rest_blank
                and not part[end:].strip()
                and re.fullmatch(rf"[^\S\n]*{_LIST_MARK}", row[:start_at] + part[:at])
                is not None
            )
            if (m or alone) and not any(a <= at < b for a, b in uris):
                break
        else:
            continue
        done = m.end() if m else len(part)
        value = part[m.start(2) : m.end(2)] if m else ""
        if alone:
            # A label alone on its line holds the value the line right below
            # it holds (:func:`~openadapt.transducer_fields.value_below`:
            # ``Start`` then ``2026-12-11T08:45:00Z``), as the obligation
            # matcher reads it; with none there, or a blank line first, it
            # is a heading (``Zone``, a blank line, then prose).
            nxt = rows[after] if after < len(rows) else ""
            span = value_below(nxt) if nxt else None
            if span:
                value = nxt[span[0] : span[1]]
                out.append((unquoted_label(part[at:end]), _squash(value)))
            continue
        if ":" not in m.group(1) and "=" not in m.group(1):
            # No separator: a value at all, not the rest of a longer label
            # (``Notes 2:``, ``Dose (mg):``). A note inside the value
            # (``50 (note: provisional)``) is part of it.
            # Notes in balanced parentheses at any depth (``Dose ((v2)) ID:``)
            # read as one (:func:`~openadapt.transducer_fields.flat_parens`).
            flat = flat_parens(value)
            if (
                not bare
                or not value.strip()
                or _LABEL_REST.match(flat)
                or _COLON_LABEL_REST.match(flat)
            ):
                continue
        elif not value.strip():
            # Only the value the next non-empty line holds, isolated from
            # that line as shown, tabs and all (:func:`~openadapt.
            # transducer_fields.value_below`: ``Albion`` of ``\u2022 Albion
            # | Ref\tN7``), as the obligation matcher reads it.
            # Read only by a field ending its line: one with another field
            # after it on its line holds none, never searching below for it.
            alone = rest_blank and not part[m.end() :].strip()
            nxt = _below(rows, after, filled) if alone else ""
            span = value_below(nxt) if nxt else None
            value = nxt[span[0] : span[1]] if span else ""
        out.append((unquoted_label(part[at:end]), _squash(value)))
    return out


def _below(rows: Sequence[str], at: int, filled: dict[int, int]) -> str:
    """The first non-empty line of ``rows`` from the ``at``-th on (``""``
    with none: :func:`~openadapt.transducer_fields.next_filled`), each line's
    found once in ``filled``, by place, for every field of one text that
    asks: a run of blank lines is read once, however many fields above it
    ask, never again for each."""
    seen: list[int] = []
    i = at
    while i < len(rows) and i not in filled and not rows[i].strip():
        seen.append(i)
        i += 1
    found = filled.get(i, i)
    filled.update(dict.fromkeys(seen, found))
    filled.setdefault(i, found)
    return rows[found] if found < len(rows) else ""


def _quoted_label_end(part: str, at: int, want: str) -> int | None:
    """Where a label that is ``want`` starting at ``at`` of ``part`` ends
    (:func:`_labelled_at`), in one pair of quotes or none, as every reader
    reads a label (:func:`~openadapt.transducer_fields.unquoted_label`:
    ``"Dose"``, ``'Dose'`` and ``" Dose "`` are ``Dose``, space inside its
    quotes no part of it); else ``None``."""
    quote = part[at : at + 1]
    if quote in ('"', "'", "\u201c", "\u2018"):
        inner = at + 1 + len(part[at + 1 :]) - len(part[at + 1 :].lstrip(" "))
        end = _labelled_at(part, inner, want)
        if end is None:
            return None
        close = end + len(part[end:]) - len(part[end:].lstrip(" "))
        quoted = part[at : close + 1]
        return close + 1 if unquoted_label(quoted) != quoted else None
    return _labelled_at(part, at, want)


def _field_values(text: str, label: str, bare: bool = True) -> list[str]:
    """Every value ``text`` shows under ``label`` (:func:`_field_entries`),
    normalized."""
    return [_norm_text(v) for _label, v in _field_entries(text, label, bare)]


def _is_value(shown: str, value: str) -> bool:
    """``shown`` is the whole ``value``, perhaps ending a sentence (``MRN: 12.``)."""
    shown, value = _norm_text(shown), _norm_text(value)
    # Compared as strings, never by a pattern of the value, which :mod:`re`
    # would keep in its cache after the screen is gone.
    return shown == value or (shown.endswith(".") and shown[:-1] == value)


def _label_unit(label: str) -> str:
    """The unit a field label names for its value in parentheses, wherever
    it is, as the label spells it, a compound one whole (``Dose (mg)``,
    ``Weight (Mg) per shipment`` and ``Rate (Mg/kg/day)`` read ``mg``,
    ``Mg`` and ``Mg/kg/day``; of two, the last: :func:`_label_units`), or
    ``""`` when it names none."""
    units = _label_units(label)
    return units[-1] if units else ""


def _label_units(label: str) -> tuple[str, ...]:
    """Every unit a field label names in parentheses, in order and as the
    label spells it, a compound one whole (``Mg/kg/day`` of ``Weight
    (Mg/kg/day) per shipment``; ``Mg`` and ``kg`` of ``Weight (Mg) in bins
    (kg)``)."""
    groups = (_squash(n) for n in re.findall(r"\(([^()]+)\)", label))
    return tuple(n for n in groups if _is_unit(n))


def _with_unit(want: str, observed: str, label: str) -> bool:
    """``observed`` is the number ``want`` followed by the unit its field
    ``label`` names, spelled exactly as the label spells it (``5 mg`` under
    ``Weight (mg)``), never in another case (``5 Mg``, a megagram)."""
    unit = _label_unit(label)
    if not unit or not _NUMBER.fullmatch(want):
        return False
    number, shown = _value_unit(observed)
    return bool(shown) and shown == unit and _norm_value(number) == _norm_value(want)


def _usual_units(label: str) -> str:
    """``label`` with the unit it names spelled the usual way (``volume (mL)``
    for ``volume (ml)``): a label rebuilt from a lowercased field key keeps no
    case of its own, so its unit is read as it is usually spelled."""
    unit = _label_unit(label)
    if not unit:
        return label
    usual = usual_unit(unit)
    return label.strip().rstrip(" :").replace(f"({unit})", f"({usual})")


def _unit_source(w: SavedWrite) -> str:
    """The label a saved write's unit is judged by: the label its control
    showed, its case kept (``Weight (Mg)``), when that is its own field's
    label; else its own label (:func:`_write_label`) with its unit spelled
    the usual way (:func:`_usual_units`), never the lowercased key's. ``""``
    for a write with no label of its own."""
    label = _write_label(w)
    if not label:
        return ""
    if w.label and _norm_label(w.label) == _norm_label(label):
        return w.label.strip().rstrip(" :")
    return _usual_units(label)


def _values_equal_or_same_date(expected: str, observed: str, label: str = "") -> bool:
    """``observed``, a field's whole value, is ``expected``: the same text,
    all of it in one pair of quotes or not, or a number followed by the unit
    its field ``label`` names (``5 mg`` under ``Dose (mg)``,
    :func:`_with_unit`); or each is wholly one and the same calendar date
    (``12/16/2026`` for ``2026-12-16``). Another unit (``5 kg``, ``5 Mg``),
    a note that is no unit (``Active required``), or text after a quoted value
    (``"Active" but expired``) or a date (``12/16/2026 or later``), is
    another value."""
    want, seen = _unquoted(_norm_text(expected)), _unquoted(_norm_text(observed))
    if not want or not seen or _unit_case_differs(observed, expected):
        return False
    if seen == want or _with_unit(want, observed, label):
        return True
    if same_amount(observed, expected):
        return True  # its own decimals: ``$5.00`` is ``$5``, never ``$5.00%``
    if same_money(observed, expected):
        return True  # one currency spelled two ways: ``\u20ac5.00`` is ``5.00 EUR``
    if _norm_value(_bare(observed)) == _norm_value(_bare(expected)):
        return True  # one quantity spaced or not: ``123Mg`` is ``123 Mg``
    return (
        infer_kind(want) == "date" == infer_kind(seen)
        and evaluate_field(want, seen, kind="date").verdict is Verdict.MATCH
    )


def _value_is(shown: _Shown, value: _Shown, label: str = "") -> bool:
    """``shown``, a field's whole value, is ``value``, perhaps ending a
    sentence, or the same value another way (:func:`_values_equal_or_same_date`)."""
    if isinstance(shown, _RestoredDigest) or isinstance(value, _RestoredDigest):
        return False  # a marker a restart restored is no value (fail closed)
    if _unit_case_differs(shown, value):
        return False  # ``5 mg`` is not ``5 Mg``, though the text compares in any case
    if not shows_whole_uri(value, shown):
        # Any URI the value ends with its own end (``https://a.test/file.``,
        # ``urn:example:file.``): never shown cut short.
        return False
    if url_key(value) or url_key(shown):
        # A URL alone, as URLs compare (:func:`url_key`): a query's own
        # punctuation is part of it (``?op=.`` is not ``?op=``), a
        # sentence's end after a path is not (``https://a.test/Case.``),
        # but one the value ends with is its own (``https://a.test/file.``
        # is never ``https://a.test/file``: :func:`shows_whole_uri`).
        return url_key(shown) == url_key(value)
    if value.strip() and not any(ch.isalnum() for ch in value):
        # Punctuation alone (``.``, ``-``, ``/``): that, never ``!``, ``/!``
        # or ``""``.
        return _unquoted(_squash(shown)) == _unquoted(_squash(value))
    return bool(_norm_text(shown)) and (
        _is_value(shown, value) or _values_equal_or_same_date(value, shown, label)
    )


def _all_are(
    entries: Sequence[tuple[str, _Shown]], value: str, label: str = ""
) -> bool:
    """Every ``(label as shown, value)`` entry is ``value`` (:func:`_value_is`),
    a unit judged by the saved or asked-for field ``label`` when given, never
    by the label as shown (``Weight (Mg)`` reads no ``mg``): a label shown
    with another unit than ``label`` names is another field."""
    return all(
        _value_is(v, value, label or shown) and _same_unit(shown, label)
        for shown, v in entries
    )


def _same_unit(shown: str, label: str) -> bool:
    """A field shown as ``shown`` names the units ``label`` names, if any,
    each spelled exactly as ``label`` spells it, never in another case
    (``Weight (Mg)`` for ``Weight (mg)``, ``Weight (mg/kg/day)`` for
    ``Weight (Mg/kg/day)``, ``Weight (mg) in bins (kg)`` for ``Weight (Mg)
    in bins (kg)``)."""
    want, seen = _label_units(label), _label_units(shown)
    return not (want and seen) or seen == want


def _contradicts(
    text: str,
    label: str,
    value: str,
    siblings: Collection[str] = (),
    control: bool = False,
) -> bool:
    """``text`` shows the field ``label``, and a value it shows there is not
    the whole ``value`` (:func:`_value_is`): an explicitly empty field
    (``Notes:`` then ``Previous Notes: Ships Monday``) reads ``""``, not its
    history, and ``Dose: 50`` beside ``Dose: 5`` is another value. A field
    shown under a saved sibling's exact label (``siblings``,
    :func:`_sibling_labels`: ``Weight (Mg)`` beside this ``Weight (mg)``)
    is that sibling's, never this one's, as on a reopened form. With
    ``control``, its own reopened control shows the field: an array's
    element showing it with another value stands against it too
    (``[{"Dose": "9"}]``: :func:`_field_entries`)."""
    own = _own_entries(text, label, siblings, control)
    return bool(own) and not _all_are(own, value, label)


def _own_entries(
    text: str, label: str, siblings: Collection[str] = (), control: bool = False
) -> list[tuple[str, str]]:
    """The fields ``text`` shows under ``label`` (:func:`_field_entries`)
    but those shown under a saved unit-case sibling's exact label
    (``siblings``, :func:`_sibling_labels`): ``Weight (Mg): 5`` is never
    ``Weight (mg)``'s, to contradict it, clear it or read it back. Only the
    record as it is now is read (:func:`_record_now`), a key nested inside
    a JSON object's value too (``{"Record": {"Dose": "50"}}``), as the
    obligation matcher reads a written field."""
    now = _record_now(text, label)
    own = _field_entries(now, label, nested=True, control=control) if label else []
    return [e for e in own if _unit_label(e[0]) not in siblings]


def _record_now(text: str, label: str) -> str:
    """``text`` as the record is now, the one reading every write check
    takes: never what a history header or heading holds
    (:func:`~openadapt.transducer_fields.current_fields`), nor a field or
    JSON key naming history, at any depth, nor the value a history label
    alone on its line leaves to the line below it (``Previous Entry:`` then
    ``{"Dose": "50"}``: :func:`~openadapt.transducer_fields.
    without_history_fields`), but ``label``'s own field when its own label
    names history (``Previous Balance``), never inside another history
    block (``Previous Entry:`` then ``{"Previous Balance": "5"}``)."""
    return without_history_fields(current_fields(text, keep=label), keep=label)


def _sibling_labels(w: SavedWrite, writes: Sequence[SavedWrite]) -> set[str]:
    """The exact labels (:func:`_unit_label`) of the saved writes that are
    ``w``'s unit-case siblings (``Weight (Mg)`` for ``Weight (mg)``)."""
    mine = _unit_source(w) or w.label
    return {
        _unit_label(theirs)
        for o in writes
        if o is not w and o.in_form and not o.superseded
        for theirs in [_unit_source(o) or o.label]
        if _unit_case_sibling(theirs, mine)
    }


#: Where :attr:`V3EpisodeState.reopened_fields` keeps a field the record's
#: read-back text showed, apart from any form's control.
_TEXT = "\x00text"

#: The value a field restored from the WAL shows: the WAL logs that it showed
#: another value than the one to write, never which, but for a salted digest
#: of it after this (:meth:`TransducerV3Hooks.contradiction_markers`), so two
#: values that differed restore as two markers, never one echoing the other.
_CONTRADICTED = "\x00contradicted"


class _RestoredDigest:
    """A field's value a restart restored from the WAL: the salted digest it
    logged (:func:`_echo_digest`), ``""`` when it logged none. No ``str``,
    so it equals no value a screen shows nor any a write asks for (``\x00
    contradicted`` too: :func:`_value_is`), only another restored with the
    same digest; told apart by its type, never by its text, so every value
    a screen shows is digested, whatever it reads, and only a restored one
    keeps its digest as logged."""

    __slots__ = ("digest",)

    def __init__(self, digest: str = "") -> None:
        self.digest = digest

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _RestoredDigest) and other.digest == self.digest

    def __hash__(self) -> int:
        return hash((_RestoredDigest, self.digest))

    def __repr__(self) -> str:
        return f"_RestoredDigest({self.digest!r})"

    def __reduce__(self) -> tuple[Any, tuple[str]]:
        return (type(self), (self.digest,))


#: A value a field shows: the text a screen showed, or a marker a restart
#: restored (:class:`_RestoredDigest`), which is no text.
_Shown = str | _RestoredDigest


class LoggedDigest(str):
    """A salt or salted digest the WAL logs (:meth:`TransducerV3Hooks.
    record_markers`, :meth:`TransducerV3Hooks.contradiction_markers`):
    random or SHA-256 hex, or the runtime's own text place (:data:`_TEXT`),
    holding nothing a screen showed nor any secret, so a vault never
    redacts it (:meth:`~openadapt.simplex_transducer.
    OpaqueCredentialVault.redact`): a restart reads back the very digests
    the running process compares, whatever a secret holds (``0``)."""


def _is_hex(x: Any, size: int) -> bool:
    """``x`` is ``size`` lowercase hex digits, as a salt
    (:attr:`V3EpisodeState.record_salt`: 32) or a digest (64) is logged."""
    return (
        isinstance(x, str)
        and len(x) == size
        and all(c in "0123456789abcdef" for c in x)
    )


#: A ``Label:`` at the start of a line or field, for the label it shows,
#: with or without a space after its separator (``Status:Cancelled``).
_SHOWN_LABEL = re.compile(
    rf"{_FIELD_START}({_IN_LABEL}{_LABEL_HEAD}(?:{_IN_LABEL}[\w ()/%#.+-])*?)"
    rf"[^\S\n]*{_LABEL_SEP}",
    re.I,
)


def _unit_label(label: str) -> str:
    """``label`` as labels compare (:func:`_norm_label`), but for each unit
    it names in parentheses, wherever it is, whose case is kept (``weight
    (Mg)``, ``weight (Mg) per shipment``, :func:`unit_label_key`): ``Mg`` is
    not ``mg``."""
    return unit_label_key(label)


def _shorter_labels(ob: CompiledFieldObligation) -> list[str]:
    """Each run of a field label's words shorter than all of it (``status``
    and ``order`` for ``Order Status``) that still names the obligation."""
    words = _norm_label(ob.label).split()
    return [
        label
        for size in range(1, len(words))
        for at in range(len(words) - size + 1)
        for label in [" ".join(words[at : at + size])]
        if label_names_obligation(ob, label)
    ]


def _text_fields(
    ep: V3EpisodeState,
    text: str,
    view: int = 0,
    controls: Collection[tuple[str, str, str, int]] = (),
) -> list[tuple[str, str, str, int]]:
    """``(label, _TEXT, value, view)`` for each value ``text`` (seen in
    ``view``) shows under the label of a field ``ep``'s obligations name, or
    under a shorter label that names one of them (``Status:`` for ``Order
    Status``): :meth:`TransducerV3Hooks._contradicting` judges that one
    beside the exact labels its own view showed. The record as it is now
    alone, as every write check reads it (:func:`_record_now`): a history
    block's field (``Previous Entry:`` then ``{"Dose": "50"}``) is never
    remembered as the field, and a key nested in a JSON object is. Each
    label is read on ``text`` as shown, its own field kept though its label
    names history (``Previous Balance:`` then ``  9``), as every write check
    reads it. An array's element showing a field a reopened control of the
    record shows (``controls``, remembered or on this screen: ``Dose``
    beside ``[{"Dose": "9"}]``) stands against it too, as a saved write's
    own control does (:func:`_contradicts`), one under a shorter or longer
    label that names the same field (``Status`` beside ``[{"Order Status":
    "Failed"}]``) in the obligation's own form alone
    (:func:`_obligation_controlled`)."""
    exact = {_norm_label(ob.label) for ob in ep.obligations}
    fields = [*ep.reopened_fields, *controls]
    scopes = [_obligation_scope(ob, ep) for ob in ep.obligations]
    writes = [ob for ob in ep.obligations if ob.kind == "write"]
    shorter = {
        label
        for m in _SHOWN_LABEL.finditer(str(text))
        for label in [_norm_label(m.group(1))]
        if any(
            set(label.split()) < set(_norm_label(ob.label).split())
            and label_names_obligation(ob, label)
            for ob in writes
        )
    }
    # One shown with no separator (``Status Cancelled``) is read too.
    shorter |= {label for ob in writes for label in _shorter_labels(ob)}
    return [
        (_unit_label(shown), _TEXT, v, view)
        for label in exact | shorter
        if label
        for shown, v in _field_entries(
            _record_now(text, label),
            label,
            nested=True,
            control=any(
                _obligation_controlled(label, fields, scope) for scope in scopes
            ),
        )
    ]


def _history_apart(a: Collection[str], b: Collection[str]) -> bool:
    """Two labels' words, one within the other, part where the words one
    holds beyond the other name history (:func:`~openadapt.
    transducer_fields.names_history`): ``Previous Status`` is never
    ``Status``, nor ``Balance`` ``Previous Balance``."""
    return names_history(" ".join(sorted(set(a) ^ set(b))))


def _controls_show(
    label: str,
    forms: Collection[str],
    fields: Iterable[tuple[str, str, str, int]],
    names: Callable[[str], bool],
) -> list[str]:
    """The label, as shown, of each reopened control of the record, one of
    ``fields`` (remembered or on this screen, never the record's text's,
    :data:`_TEXT`), that shows the field ``label`` reads: under ``label``,
    or under a label either holds all the words of (``Status`` for ``Order
    Status``, ``Order Status`` for ``Status``) that ``names`` the same
    field (labels as :func:`_norm_label` reads them), in one of ``forms``
    (any, with none) or reporting no form: form B's ``Dose`` says nothing
    of form A's. A label whose words beyond the other's name history
    (:func:`~openadapt.transducer_fields.names_history`: ``Previous
    Status`` beside ``Status``, ``Balance`` beside ``Previous Balance``) is
    another field, its history or its current value, never this one. An
    array's element showing that field under one of them then stands
    against it (:func:`_field_entries`)."""
    words = set(_norm_label(label).split())
    if not words:
        return []
    shown_as: list[str] = []
    seen: set[str] = set()
    for shown, place, _value, _view in fields:
        if place == _TEXT or (forms and place and place not in forms):
            continue
        own_label = _norm_label(shown)
        own = set(own_label.split())
        if (
            own
            and (own <= words or words <= own)
            and not _history_apart(own, words)
            and names(own_label)
            and own_label not in seen
        ):
            seen.add(own_label)
            shown_as.append(shown)
    return shown_as


def _saved_forms(typed: Sequence[SavedWrite], ep: V3EpisodeState) -> set[str]:
    """The forms the saved writes to one field (``typed``) went to, the one
    scope every reader of that field's controls takes: none when a Save two
    forms share saved one of them (it may be in either), else theirs, else
    the form the latest save submitted when nothing was typed into it."""
    if any(w.ambiguous for w in typed):
        return set()
    if typed:
        return {w.container for w in typed if w.container}
    return {ep.submitted_form} if ep.submitted_form else set()


def _latest_forms(ep: V3EpisodeState) -> set[str]:
    """The forms the latest save's writes went to, each known; none when one
    reports no form or a Save two forms share saved it."""
    saved = [w for w in ep.writes if w.in_form and not w.superseded]
    latest = max((w.commit_index for w in saved), default=None)
    last = [w for w in saved if w.commit_index == latest]
    if any(w.ambiguous or not w.container for w in last):
        return set()
    return {w.container for w in last}


def _obligation_scope(
    ob: CompiledFieldObligation, ep: V3EpisodeState
) -> tuple[Callable[[str], bool], set[str]]:
    """Which labels (:func:`_norm_label`) name the obligation ``ob``'s
    field, and the forms a reopened control of it is read in, for an
    array's element to stand against it (:func:`_controls_show`). A label
    names it when it is its own, or one that names it (:func:`~openadapt.
    transducer_obligations.label_names_obligation`) and is no other
    obligation's own label (``Order``, beside ``Order Status``). The forms
    are those of its saved writes (:func:`_saved_forms`), or, with nothing
    typed into it and a Save that reports no form, those the latest save's
    writes went to (:func:`_latest_forms`): form B's ``Dose`` never makes
    an array's ``Dose`` stand against a save of form A's ``Comment``. Read
    once for each obligation, never again for each label or control."""
    exact = _norm_label(ob.label)
    others = {_norm_label(o.label) for o in ep.obligations if o is not ob}

    def names(label: str) -> bool:
        return label == exact or (
            bool(label) and label not in others and label_names_obligation(ob, label)
        )

    typed = [
        w
        for w in ep.writes
        if w.in_form and not w.superseded and names(_norm_label(_write_label(w)))
    ]
    forms = _saved_forms(typed, ep)
    if not forms and not typed:
        forms = _latest_forms(ep)
    return names, forms


def _obligation_controlled(
    label: str,
    fields: Iterable[tuple[str, str, str, int]],
    scope: tuple[Callable[[str], bool], set[str]],
) -> bool:
    """``label``, read on the record's text, names an obligation's field and
    a reopened control of ``fields`` shows that field in its forms, both by
    its ``scope`` (:func:`_obligation_scope`, :func:`_controls_show`):
    ``Status`` beside the text's ``Order Status``, never a ``Dose`` in a
    form nothing of it was saved in."""
    names, forms = scope
    norm = _norm_label(label)
    return names(norm) and bool(_controls_show(norm, forms, fields, names))


def _write_controlled(
    w: SavedWrite,
    writes: Sequence[SavedWrite],
    fields: Iterable[tuple[str, str, str, int]],
) -> list[str]:
    """The labels of the reopened controls of ``fields`` (remembered or on
    this screen) that show ``w``'s field (:func:`_controls_show`), in the
    form it was saved in (any, for one a Save two forms share saved), under
    its label or a shorter or longer one that is no other saved write's own
    and names no history beside it (``Previous Status`` is never
    ``Status``'s): an array's element showing it under any of them stands
    against it (``[{"Dose": "9"}]``, ``[{"Status": "Failed"}]`` for ``Order
    Status`` reopened as ``Status``: :func:`_write_contradicted`), a write
    named in the instruction or not."""
    own = _norm_label(_write_label(w))
    others = {
        _norm_label(_write_label(o))
        for o in writes
        if o is not w and o.in_form and not o.superseded
    } - {own}
    forms = set() if w.ambiguous or not w.container else {w.container}
    return _controls_show(own, forms, fields, lambda c: c == own or c not in others)


def _write_contradicted(
    text: str,
    w: SavedWrite,
    value: str,
    siblings: Collection[str],
    controls: Sequence[str],
    control: bool = False,
) -> bool:
    """``text`` shows ``w``'s own field with another value than ``value``
    (:func:`_contradicts`), or an array's element shows it so under the
    label a reopened control of it showed (``controls``,
    :func:`_write_controlled`: ``[{"Status": "Failed"}]`` once ``Order
    Status`` is reopened as ``Status``), on a screen and in a read-back
    alike. With ``control``, its own control shows it on this screen."""
    own = _unit_source(w)
    if _contradicts(text, own, value, siblings, control=control or bool(controls)):
        return True
    mine = _norm_label(own)
    return any(
        _contradicts(text, label, value, siblings, control=True)
        for label in controls
        if _norm_label(label) != mine
    )


def _text_read_again(
    label: str,
    saved: Sequence[SavedWrite],
    controls: set[tuple[str, str]],
    others: Collection[str] = (),
) -> bool:
    """A reopened control of the record (``controls``, its label and form)
    reads the field the record's text showed under ``label`` again: one in
    the form a saved write to that field went to (``Order Status``, for the
    text's ``Status``), or in any form when no write to it says which. Form
    B's ``Status`` never reads form A's ``Order Status``, nor does form B's
    ``Order`` write own the text's ``Order Status`` when ``Order`` is another
    field to write (``others``, the exact labels of the obligations but
    ``label``'s). Labels compare with their unit's case kept
    (:func:`_unit_label`): a reopened ``Weight (mg)`` never reads the text's
    ``Weight (Mg)``."""
    words = set(label.lower().split())
    # Either label within the other: form A's ``Status`` write owns the text's
    # ``Order Status`` as its ``Order Status`` write owns the text's ``Status``.
    # One a Save two forms share saved may be in either form. A shorter write
    # whose label is exactly another obligation's (``Order``, beside ``Order
    # Status``) is that obligation's alone.
    forms = {
        "" if w.ambiguous else w.container
        for w in saved
        for own_label in [_norm_label(_write_label(w))]
        for own in [set(own_label.split())]
        if words
        and own
        and (words <= own or own <= words)
        and not _history_apart(own, words)
        and not (own < words and own_label in others)
    }
    return any(
        shown == label and (not forms or "" in forms or form in forms)
        for shown, form in controls
    )


def _field_at(f: tuple[str, str, str, int]) -> tuple[str, str]:
    """A remembered field's (label, place), its label as labels compare with
    its unit's case kept (:func:`_unit_label`): ``Weight (mg)`` shown again
    never replaces what ``Weight (Mg)`` showed."""
    return _unit_label(f[0]), f[1]


def _with_echoes_gone(
    before: Sequence[tuple[str, str, str, int]],
    kept: list[tuple[str, str, str, int]],
) -> list[tuple[str, str, str, int]]:
    """``kept``, what is remembered of ``before`` once a view replaced some
    of it, without each reopened control the record's text showed the same
    value for in its own view (``Mode: Inactive`` on ``B``'s row beside a
    ``Mode`` control showing ``Inactive``) when that text is gone: the
    control said what that text said, of the record it named, so a later
    text showing the field replaces both, as it replaces the text alone
    (``Mode: Active`` on ``C``'s row), never one left to stand for a record
    the screen named apart."""
    left = {id(f) for f in kept}
    gone: dict[tuple[str, int], list[str]] = {}
    for f in before:
        if f[1] == _TEXT and id(f) not in left:
            gone.setdefault((_unit_label(f[0]), f[3]), []).append(f[2])
    return [
        f
        for f in kept
        if f[1] == _TEXT
        or not any(
            _echoes(f[2], said, f[0])
            for said in gone.get((_unit_label(f[0]), f[3]), ())
        )
    ]


def _echoes(shown: _Shown, said: _Shown, label: str = "") -> bool:
    """A control showing ``shown`` says what the record's text ``said`` in
    its view, as a write's value is compared with what is shown
    (:func:`_value_is`): ``https://x.test/path`` never echoes
    ``https://x.test/Path``, a URL's path in its own case. A value restored
    from the WAL (:data:`_CONTRADICTED`, with its digest) echoes only the
    same one: two values that differed never do, nor does a marker naming no
    digest (a WAL that logged none, an empty value: :func:`_echo_digest`)
    echo anything, so a restart never clears what the running process kept
    (``""`` never echoes ``""`` live either, nor ``.`` an empty text: a
    value is something more than the period a sentence may end with)."""
    if isinstance(shown, _RestoredDigest) or isinstance(said, _RestoredDigest):
        return (
            isinstance(shown, _RestoredDigest)
            and isinstance(said, _RestoredDigest)
            and bool(shown.digest)
            and shown.digest == said.digest
        )
    if not (_said(shown) and _said(said)):
        return False
    return _value_is(shown, said, label)


def _said(v: str) -> bool:
    """``v`` says something: more than spaces and the period a sentence may
    end with (``.``), as :func:`_echoes` and :func:`_echo_digest` read it."""
    return bool(_squash(v).rstrip("."))


#: What every echo digest this code logs starts with (:func:`_echo_digest`):
#: a WAL logged before it logged them untagged, of any value, ``.`` and
#: ``.`` * 65 too, and a one-way digest never says which, so a restart reads
#: an untagged one as naming none (:func:`_is_echo_digest`), which echoes
#: nothing: never more than the running process held.
_ECHO_TAG = "e2:"


def _is_echo_digest(v: Any) -> bool:
    """``v`` is an echo digest this code logs (:func:`_echo_digest`):
    :data:`_ECHO_TAG`, then 64 hex digits (:func:`_is_hex`)."""
    return (
        isinstance(v, str)
        and v.startswith(_ECHO_TAG)
        and _is_hex(v[len(_ECHO_TAG) :], 64)
    )


def _echo_digest(
    ep: V3EpisodeState, label: str, place: str, v: _Shown, view: int
) -> str:
    """``v``, shown at ``place`` under ``label`` in ``view``, as the WAL logs
    it (:meth:`TransducerV3Hooks.contradiction_markers`): a digest salted
    with the episode's salt (:func:`_identity_digest`), never the value. A
    control's value is digested as the text it echoes in its view reads
    (:func:`_echoes`), so a restart's markers echo exactly where the values
    did. A value saying nothing (:func:`_said`: ``""``, ``.``) echoes
    nothing live, so it is digested as none: ``""``, a marker that echoes
    nothing restored either. A marker a restart restored
    (:class:`_RestoredDigest`) keeps its digest as logged, never digested
    again, and one naming none is digested as none still, however many
    checkpoints and restarts follow: two of them never come back as one
    digest echoing the other. Every value shown live is digested, whatever
    its text starts with, and tagged (:data:`_ECHO_TAG`)."""
    if isinstance(v, _RestoredDigest):
        return v.digest
    if not _said(v):
        return ""
    if place != _TEXT:
        v = next(
            (
                f[2]
                for f in ep.reopened_fields
                if f[1] == _TEXT
                and f[3] == view
                and _unit_label(f[0]) == label
                and _echoes(v, f[2], f[0])
            ),
            v,
        )
    return _ECHO_TAG + _identity_digest(ep.record_salt, _CONTRADICTED, _squash(v))


def _restored_views(views: Iterable[int]) -> dict[int, int]:
    """Each view a WAL logged, as a restart keeps it: below ``0``, where no
    view this process shows (``1`` on) nor a WAL with none logged (``0``)
    is, and each logged view its own, by its signed value: a view a live
    process showed (``3``) and one an earlier restart restored (``-3``)
    never restore as one, however many restarts follow, so a value shown on
    one never echoes one shown on the other."""
    return {v: -1 - i for i, v in enumerate(sorted(set(views)))}


def _is_index(x: Any) -> bool:
    """``x`` is an index a WAL logs (a commit, a view): an ``int``, never a
    ``bool`` nor a ``null`` read as one."""
    return isinstance(x, int) and not isinstance(x, bool)


#: The properties of a write a WAL logs (:meth:`TransducerV3Hooks.
#: field_writes_for`) as text, and those it logs as ``True`` or ``False``.
_WAL_WRITE_TEXTS = ("dom_id", "selector", "container", "label")
_WAL_WRITE_FLAGS = ("in_form", "on_record", "off_record", "named", "seen", "ambiguous")


def _wal_write_known(fw: Any) -> bool:
    """``fw`` is a write as a WAL logs one (:meth:`TransducerV3Hooks.
    field_writes_for`): a map whose field key is text, never empty, whose
    value is text, and each other property of it logged (an older writer
    left some out) in its own shape: a control, form or label as text, a
    flag as ``True`` or ``False``, a seq as an index. One logged in no shape
    it should be (``"value": null``, ``"in_form": []``, ``"off_record":
    "no"``) is a write not known: never read as a value of nothing, nor a
    write outside the form or off the record, which no check reads."""
    if not isinstance(fw, Mapping):
        return False
    key = fw.get("field_key")
    return (
        isinstance(key, str)
        and bool(key.strip())
        and isinstance(fw.get("value"), str)
        and all(k not in fw or isinstance(fw[k], str) for k in _WAL_WRITE_TEXTS)
        and all(k not in fw or isinstance(fw[k], bool) for k in _WAL_WRITE_FLAGS)
        and ("executed_seq" not in fw or _is_seq(fw["executed_seq"]))
    )


def _is_seq(x: Any) -> bool:
    """``x`` is a commit or a seq a WAL logs (:func:`_is_index`), never below
    ``0``: a seq ``-1`` never sorts a later save before an earlier one."""
    return _is_index(x) and x >= 0


#: The members of a save's summary a WAL logs (:class:`~openadapt.
#: simplex_transducer.SimplexTransducer`) as text, as ``True`` or
#: ``False``, and as a seq, and those of its ``submit_control``.
_WAL_SUMMARY_TEXTS = ("type", "submitted_form")
_WAL_SUMMARY_FLAGS = ("off_record", "ambiguous_save")
_WAL_SUMMARY_SEQS = ("executed_seq", "ambiguous_save_commit")
_WAL_CONTROL_TEXTS = ("selector", "dom_id")


def _wal_summary_known(summary: Mapping[str, Any]) -> bool:
    """Each member of ``summary``, a save's as a WAL logs it, logged (an older
    writer left some out) in its own shape: a form as text, a flag as
    ``True`` or ``False``, a seq as one (:func:`_is_seq`), ``raw_action`` a
    map, and ``submit_control`` a map logging its selector and DOM id as
    text. One in no shape it should be (``"ambiguous_save": null``,
    ``"submitted_form": null``, ``{"selector": null}``) is a save not known:
    never read as one not ambiguous, in no form, or on no control."""
    control = summary.get("submit_control", {})
    return (
        all(k not in summary or isinstance(summary[k], str) for k in _WAL_SUMMARY_TEXTS)
        and all(
            k not in summary or isinstance(summary[k], bool) for k in _WAL_SUMMARY_FLAGS
        )
        and all(k not in summary or _is_seq(summary[k]) for k in _WAL_SUMMARY_SEQS)
        and isinstance(summary.get("raw_action", {}), Mapping)
        and isinstance(control, Mapping)
        and all(isinstance(control.get(k, ""), str) for k in _WAL_CONTROL_TEXTS)
    )


def _is_locator(row: Any, size: int) -> bool:
    """``row`` is a list of ``size`` naming a saved write as a WAL logs one:
    its commit (:func:`_is_index`, never below ``0``), then its control's
    text (``str``), its field key never empty, so a ``null`` read as
    ``"None"``, a commit ``-1`` or a key ``""`` never names one no write is
    and is skipped."""
    return (
        isinstance(row, list)
        and len(row) == size
        and _is_index(row[0])
        and row[0] >= 0
        and all(isinstance(x, str) for x in row[1:5])
        and bool(row[1].strip())
    )


def _newly_shown(
    kept: Sequence[tuple[str, str, str, int]],
    shown: Sequence[tuple[str, str, str, int]],
) -> list[tuple[str, str, str, int]]:
    """What a view that replaces nothing (refused, or scoped to an older
    save) adds: each field it shows that is not already remembered, as shown
    and in that same view, so a new value (``Dose: 50``) stands beside an
    earlier one (``Dose: 5``) and contradicts it, though it never clears it.
    A unit in another case (``Weight (mg)`` after ``Weight (Mg)``) is another
    field, and a view is judged by its own labels: ``Status: Cancelled``
    shown alone stands though an older view showed it beside ``Order
    Status``."""
    seen = set(kept)
    return [f for f in shown if f not in seen]


def _not_refused(back: Mapping[str, Any]) -> bool:
    """A read-back with no ``verified`` flag, or one whose flag is exactly
    ``True``: ``"false"``, ``0`` or ``None`` is a refusal, as ``False`` is
    (:func:`~openadapt.transducer_fact_ledger.verifier_passed`)."""
    return back.get("verified", True) is True


def _names_other_record(text: str, pins: Mapping[str, str]) -> bool:
    """``text`` shows a pinned field's own label with another value (``Name:
    Echo Co`` when ``Delta Co`` is pinned): it is another record's screen,
    not one that merely omits the identity. A screen that also names the
    pinned record (``Name: Echo Co`` beside ``Name: Delta Co``) still names
    another: which record it saves is not known. History is never read, as
    :func:`_shows_pins` reads none (``History:`` then ``  Ref:
    urn:example:abc``, ``Previous Name: Echo Co``), nor a sub-entity
    (``Owner``'s ``ID: S02`` beside ``A01``: :func:`~openadapt.
    transducer_fields.without_sub_entities`), which names no record beside
    the one it is of."""
    text = without_sub_entities(without_history_fields(current_fields(text)))
    return any(
        _norm_text(v) and not _is_pin(v, str(value))
        for key, value in pins.items()
        for _label, v in _field_entries(text, str(key), nested=True)
    )


def _is_pin(shown: str, value: str) -> bool:
    """``shown``, a field's whole value, is the pinned ``value``
    (:func:`_is_value`), a URI pin as URIs compare (:func:`_value_is`):
    ``urn:example:abc`` is not ``urn:example:ABC``, nor a unit in another
    case (``5 mW`` is not ``5 MW``: :func:`~openadapt.transducer_quantity.
    _unit_case_differs`), as the reopened check compares them."""
    if uri_spans(value):
        return _value_is(shown, value)
    return _is_value(shown, value) and not _unit_case_differs(shown, value)


def _shows_pins(text: str, pins: Mapping[str, str]) -> bool:
    """``text`` shows every pinned identity value whole, and wherever it shows
    a pinned field's own label (``Name: Echo Co``) it shows the pinned value
    there, as the whole value up to the end of the line or field
    (``Name: Delta Co West`` is another record): it reads the pinned record,
    not another one that shares its other values or names the pinned one
    under another label (``Referred by``). What a history section holds
    (``History:`` then ``  URL: https://a.test/Case``,
    :func:`~openadapt.transducer_fields.current_fields`) is never read, nor
    a field its own label names history (``Previous URL:``,
    :func:`~openadapt.transducer_fields.without_history_fields`). A pinned
    value shows in a field's value or in text no field holds, never in a
    label (``Batch ID: B`` shows no ``Batch``, nor ``Batch ID\tB``), nor
    across two fields (``Carrier: Copper`` then ``Region: Bay`` shows no
    ``Copper Bay``), but in a heading before a label naming the key its
    value is pinned under (``Ada Quill DOB: 1959-08-03`` for ``patient`` and
    ``date_of_birth``): :func:`~openadapt.transducer_obligations.
    field_values_only`. A URL pin ending in its own ``.`` shows only with
    it (``https://q.test/AX.``: :func:`~openadapt.transducer_fields.
    shows_whole_uri`), and a URN pin ending in a bracket or quote only with
    it, never the one around it (``(urn:example:P)``). Of two JSON records
    or more (``{"ID": "A01", ...}`` then ``{"ID": "B02", ...}``), every one
    shows the pins, or the text shows another record too."""
    return _pinned(text, pins) is not None


def _current(text: str) -> str:
    """What ``text`` shows now: no history section, nor a field its own label
    names history (:func:`_shows_pins`)."""
    return without_history_fields(current_fields(text))


def _pinned(text: str, pins: Mapping[str, str]) -> str | None:
    """``text`` as the record the pins are on reads (:func:`_on_pins`), or
    ``None`` when no record shows them (:func:`_shows_pins`). Of two JSON
    records or more on it (``{"ID": "A01", "Ref": "Beta"}`` then ``{"ID":
    "B02", "Dose": "5"}``), each shows the pinned record, or it shows
    another beside it, and which one a value is saved on is not known
    (:func:`~openadapt.transducer_fields.on_record`); a sub-entity of the
    pinned record is no record beside it, and its own identity is never
    read against the pin (``Owner``'s ``ID: S02`` beside ``A01``). Each
    record is judged on what is current of it (:func:`_current`), a record
    a history block holds never, while what is kept is ``text``'s own."""
    if not _norm_text(_current(text)):
        return None
    return on_record(text, _pin_check(pins), _current)


def _pin_check(pins: Mapping[str, str]) -> Callable[[Sequence[str], str], bool]:
    """Whether a record shows the pins (:func:`_shows_pins`), given the parts
    it shares with others and its own text (:func:`~openadapt.
    transducer_fields.on_record`): every pin shown whole in one of them, and
    none showing a pinned field's label with another value. Each shared part
    is judged once for every record sharing it (:func:`_pins_in`), never
    copied into each."""
    memo: dict[int, tuple[str, frozenset[str], bool]] = {}

    def shows(shared: Sequence[str], own: str) -> bool:
        there: set[str] = set()
        for part in shared:
            hit = memo.get(id(part))
            if hit is None or hit[0] is not part:
                hit = (part, *_pins_in(part, pins))
                memo[id(part)] = hit
            if hit[2]:
                return False
            there |= hit[1]
        here, against = _pins_in(own, pins)
        return not against and len(there | here) == len(pins)

    return shows


def _pins_in(text: str, pins: Mapping[str, str]) -> tuple[frozenset[str], bool]:
    """The keys of ``pins`` whose value ``text`` shows whole, and whether it
    shows a pinned field's own label with another value (``Name: Echo Co``
    for ``Delta Co``) anywhere: what :func:`_shows_pins` reads of one part
    of a record's text. A value it shows holding what the reader writes
    into a text (``{"Memo": "Beta\\u0000B"}``) is shown as none
    (:func:`_marked_closed`), never parted at the mark into a pin."""
    text = _marked_closed(text)
    if not _norm_text(text):
        return frozenset(), False
    values = field_values_only(text, pins, lambda v, p: _is_pin(v, str(p)))
    shown: set[str] = set()
    clash = False
    for key, value in pins.items():
        pin = _norm_text(value)
        label = _norm_text(str(key).replace("_", " "))
        url = url_key(str(value))
        # What the reader writes into the text (:data:`~openadapt.
        # transducer_fields.READER_MARKS`) is never text a screen shows: a
        # pin holding it (``\x00``, ``\x01``) shows nowhere, never read off
        # the barrier between ``Mode: Active`` and ``Zone: Copper7`` nor the
        # mask over ``urn:x:A``.
        barred = holds_reader_mark(str(value))
        if url:
            # A URL pin stands alone, its path, query and fragment in their
            # own case (``https://a.test/Case`` is not ``https://a.test/case``,
            # nor inside ``?next=https://a.test/Case``), wherever its label
            # shows it too.
            if (
                not barred
                and urls_shown(str(value), values)
                and shows_whole_uri(value, values)
            ):
                shown.add(key)
            if label and any(
                url_key(v) != url or not shows_whole_uri(str(value), v)
                for _l, v in _field_entries(text, label, nested=True)
            ):
                clash = True
            continue
        # Never only inside a URL (``https://records.test/view?id=123456``):
        # a link's parameter names no record; a URI pin (``tel:123456``)
        # only as a URI token whole, never inside another
        # (``https://a.test/?to=tel:123456``).
        # A URI pin ending in what a URI in running text never keeps (``)``,
        # ``'``) shows only with it, never the bracket or quote around one
        # (``(urn:example:P)`` is no ``urn:example:P)``): :func:`~openadapt.
        # transducer_fields.shows_whole_uri`.
        # A pin holding a URI is compared with each URI in its own case on
        # both sides (:func:`~openadapt.transducer_fields.fold_outside_uris`):
        # ``urn:demo:A to urn:demo:a`` is never ``urn:demo:a to urn:demo:A``,
        # and each URI it holds is a whole URI shown, never the start of a
        # longer one (``urn:demo:A`` of ``urn:demo:A/1``: :func:`_whole_token`).
        if uri_spans(value):
            raw = mask_uris_but(values, uris_of(value))
            # Its URIs read on the lines as shown, each space one character
            # on both, so a ``,`` ending a line (``Ref: urn:demo:A,`` then
            # ``Phase: Done``) stays its URI's own.
            lined = fold_outside_uris(raw, lines=True)
            pin, flat = fold_outside_uris(str(value)), lined.replace("\n", " ")
        else:
            raw = mask_uris(values)
            flat, lined = _norm_text(raw), None
        whole = not barred and _whole_token(
            pin, flat, uris=bool(uri_spans(value)), lined=lined
        )
        # A unit in the case it was pinned in, read whole on the text as
        # shown, never folded (``5 mW`` is no ``5 MW``), as the reopened
        # check reads one (:func:`~openadapt.transducer_quantity.
        # quantity_count`).
        if (
            whole
            and shows_whole_uri(str(value), values)
            and not (has_quantity(str(value)) and not quantity_count(str(value), raw))
        ):
            shown.add(key)
        # Every occurrence of the label is read (``Name: Delta Co, Name: Echo
        # Co``); a pin with a comma still matches whole.
        if label and any(
            not _is_pin(v, str(value))
            for _l, v in _field_entries(text, label, nested=True)
        ):
            clash = True
    return frozenset(shown), clash


def _on_pins(text: str, pins: Mapping[str, str]) -> str:
    """``text``, which shows the pinned record (:func:`_shows_pins`), as the
    record the pins are on reads: every sub-entity of it that shows no pin
    gone (:func:`~openadapt.transducer_fields.on_record`), so a write only
    its sub-entity shows (``Mode`` of ``Owner`` in ``{"ID": "A", "Ref":
    "Beta", "Owner": {"ID": "S", "Mode": "Active"}}``) is never read back
    on the record the pin names. The records are judged on what is current
    of them (a row of ``History:`` never brings back the whole text), while
    what is kept is ``text``'s own, so a field the record names history
    that a write names too (``Previous Balance: 5``) is read back as it is
    with a sub-entity beside it as without (:func:`_pinned`); ``""`` when
    no record shows them: never the text as it came. Nothing left out, it
    is ``text`` as it is."""
    return _pinned(text, pins) or ""


def _read_back_in(w: SavedWrite, text: str, siblings: Collection[str] = ()) -> bool:
    """``w``'s value is in a verifier's read-back ``text``: whole, when it is
    long enough to stand alone, else as its own field's value at the start of
    a line or field (``Dose: 5``, ``| Dose: 5``, ``Dose:`` with ``5`` on the
    line below), so a short value is not found by chance elsewhere, nor under
    a longer label that ends in its own (``Previous Notes: PA-77`` is not
    ``Notes: PA-77``), with or without a separator (``Dose 5``). Where the
    text shows the write's own field with a value, every such value must be
    it (:func:`_contradicts`): a value found elsewhere (``Previous Notes: Ships
    Monday``) never stands against its own field reading another (``Notes:
    Rejected``, ``Notes: Ships Monday; canceled``): every value its own
    field shows must be it (``Dose: 50`` beside ``Dose: 5`` is not). A field
    shown under a saved unit-case sibling's exact label (``siblings``) is
    the sibling's (:func:`_own_entries`), and one shown only there is not
    this write's field at all. What a history header shows on its line
    (``Previous: | Status: Active``,
    :func:`~openadapt.transducer_fields.current_fields`) is never read."""
    return _read_back_parts(w, (text,), siblings)


class _Reading(NamedTuple):
    """What one part of a record's text (:func:`~openadapt.transducer_fields.
    current_record_parts`) shows of a write (:func:`_read_back_in`): the
    part as its current fields read (``""`` when it shows nothing), whether
    every value its own field shows there is the write's (``None`` when it
    shows that field nowhere), and whether only a sibling's field shows it."""

    text: str
    own: bool | None
    sibling: bool


def _reading(w: SavedWrite, text: str, siblings: Collection[str]) -> _Reading:
    """:class:`_Reading` of ``text`` for ``w``."""
    label = _norm_text(w.field_key.split("|", 1)[-1].rstrip(" :"))
    # A heading its own label names (``Previous Balance:`` then ``  9``) is
    # its own field, never a history block (:func:`_record_now`).
    text = current_fields(text, keep=label)
    if not _norm_text(text):
        return _Reading("", None, False)
    # Never a field its own label names history, nor the value a history
    # label alone on its line leaves to the line below it (``Previous
    # Entry:`` then ``{"Dose": "5"}``), read before its own field binds, as
    # the obligation matcher reads it, a target naming history its own
    # field alone (:func:`_record_now`).
    bound = _record_now(text, label)
    own = _own_entries(bound, label, siblings)
    if own:
        # Its own field, with or without a separator, perhaps in another
        # format (``12/16/2026``): every value it shows must be it, a unit
        # in the case its label was saved in (:func:`_unit_source`).
        # The value as saved, its case kept: ``123 mg`` is not ``123 Mg``.
        unit = w.label if _norm_label(w.label) == _norm_label(label) else ""
        units = unit.strip() or _usual_units(label)
        return _Reading(text, _all_are(own, _squash(w.value), units), False)
    sibling = bool(label and _field_entries(bound, label, nested=True))
    return _Reading(text, None, sibling)


class _Shared:
    """What a reader made of each part of the records one call reads
    (:func:`~openadapt.transducer_fields.current_record_parts`), by the part
    object itself and what was asked of it: the text the records share is
    read once for the call, never again for each record. Held for one call
    alone: no screen's text outlives it."""

    def __init__(self) -> None:
        self._got: dict[tuple[int, Any], tuple[str, Any]] = {}

    def get(self, part: str, key: Any, make: Callable[[], Any]) -> Any:
        hit = self._got.get((id(part), key))
        if hit is None or hit[0] is not part:
            hit = (part, make())
            self._got[(id(part), key)] = hit
        return hit[1]


def _read_back_parts(
    w: SavedWrite,
    parts: Sequence[str],
    siblings: Collection[str] = (),
    memo: _Shared | None = None,
) -> bool:
    """:func:`_read_back_in` of the record ``parts`` make together: where
    any part shows ``w``'s own field, every value each shows there must be
    it; else no part may show it under a sibling's label alone, and one
    must show the value elsewhere. A value holding what the reader writes
    into the text (:func:`~openadapt.transducer_fields.holds_reader_mark`:
    ``\x00``, ``\x01``, ``\x02``) is never read back, under its own field
    or anywhere: a screen never shows the reader's marks."""
    if not _norm_text(w.value) or holds_reader_mark(w.value):
        return False
    memo = memo or _Shared()
    key = ("reading", id(w), frozenset(siblings))
    readings = [
        (p, r)
        for p in parts
        for r in [memo.get(p, key, lambda p=p: _reading(w, p, siblings))]
        if r.text
    ]
    owns = [r.own for _p, r in readings if r.own is not None]
    if owns:
        return all(owns)
    if any(r.sibling for _p, r in readings):
        return False  # only a sibling's field shows: never this one read back
    return any(
        memo.get(p, ("verbatim", id(w)), lambda r=r: _verbatim_in(w, r.text))
        for p, r in readings
    )


def _marked_closed(text: str) -> str:
    """``text`` with each value it shows holding what the reader writes into
    a text (:data:`~openadapt.transducer_fields.READER_MARKS`: ``\x00``,
    ``\x01``, ``\x02``) shown as none: a JSON string holding one as
    ``""`` (``{"Memo": "Active\\u0000B"}``, escaped or not), a field's value
    as :data:`~openadapt.transducer_fields.FIELD_BARRIER` alone (``Memo:
    Active\x00B``, the label kept, its place closed, so no line below
    stands in for it), and text no field holds as that barrier too. A
    screen never shows the reader's marks: a value holding one is no value
    a write asked for, never parted at the mark into ``Active`` and ``B``
    once read as fields (:func:`~openadapt.transducer_obligations.
    field_values_only`). Text holding none is returned as it is."""
    if "\\u" not in text and not holds_reader_mark(text):
        return text
    out = []
    for line in text.split("\n"):
        whole = _json_whole(line)
        if whole is not None:
            shown = _unmarked(whole)
            if shown != whole:
                lead = line.removesuffix(line.lstrip())
                line = lead + _json_text(shown)
        elif holds_reader_mark(line):
            kept, at = [], 0
            for a, b in _field_spans(line):
                part = line[a:b]
                if holds_reader_mark(part):
                    m = field_match(part)
                    part = (
                        part[: m.start("value")] + FIELD_BARRIER
                        if m is not None and m["label"].strip()
                        else FIELD_BARRIER
                    )
                kept += [line[at:a], part]
                at = b
            line = "".join(kept) + line[at:]
        out.append(line)
    return "\n".join(out)


def _unmarked(value: Any) -> Any:
    """A JSON value as read (:func:`~openadapt.transducer_fields.
    _json_whole`), each string in it holding a reader mark read as ``""``
    (:func:`_marked_closed`), its keys and every other value as they are."""
    if isinstance(value, _Pairs):
        return _Pairs((k, _unmarked(v)) for k, v in value)
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    if isinstance(value, str) and holds_reader_mark(value):
        return ""
    return value


def _verbatim_in(w: SavedWrite, text: str) -> bool:
    """``w``'s value shows in ``text`` (its current fields: :func:`_reading`)
    where no field of its own does: whole, never under a field naming its
    own (:func:`_read_back_in`)."""
    if holds_reader_mark(w.value):
        return False  # the reader's own barrier or mask, never a value shown
    # Nor any value a screen shows holding one (``{"Memo": "Active\x00B"}``):
    # read as fields, it would part at the reader's own barrier, ``Active``
    # standing for a write it never shows (:func:`_marked_closed`).
    text = _marked_closed(text)
    value = _norm_text(w.value)
    label = _norm_text(w.field_key.split("|", 1)[-1].rstrip(" :"))
    # Never its field's history (``Previous Notes: Ships Monday``, ``Notes
    # history: Ships Monday``): a field whose label holds its own is not it,
    # nor any field its own label names history (``Previous URL:`` for a
    # ``destination``: :func:`~openadapt.transducer_fields.without_history_fields`).
    rest = _without_fields_naming(text, label) if label else text
    # Only what a field's value or text no field holds shows, never a
    # label nor a JSON key (``RefToken42: x``, ``{"RefToken42": "x"}``):
    # :func:`~openadapt.transducer_obligations.field_values_only`.
    rest = field_values_only(without_history_fields(rest))
    # Never inside a URL (``https://example.test/item?version=123456``): a
    # parameter of a link is no field's value; a URI in the value only as a
    # URI token whole, never inside another (``https://a.test/?to=tel:123456``).
    rest = (
        mask_uris_but(rest, uris_of(w.value)) if uri_spans(w.value) else mask_uris(rest)
    )
    if len(value) < _MIN_VERBATIM_CHARS:
        return False
    if has_own_url(w.value):
        # Each URL in it stands alone, never inside another's query
        # (``?next=https://other.test``), its path, query and fragment in
        # their own case (``https://a.test/Case`` is not ``https://a.test/case``).
        if not urls_shown(w.value, rest):
            return False
        if url_key(w.value):
            # Its own last ``.`` too (``https://a.test/file.``):
            # :func:`~openadapt.transducer_fields.shows_whole_uri`.
            return shows_whole_uri(w.value, rest)
        if not has_quantity(w.value):
            # The text around it too, each URL compared in place in its own
            # case (:func:`~openadapt.transducer_quantity.url_text_count`):
            # ``Open https://a.test/Case`` is never ``Open
            # https://a.test/case (see https://a.test/Case)``.
            return url_text_count(w.value, rest) > 0
    if has_quantity(w.value):
        # A unit after a number in it, in the case it was saved in (a word
        # that is no unit in prose, ``min``, in any), the rest in any case,
        # read whole: ``123 mg`` is not ``123 Mg``, and never part of a
        # signed, grouped or compound quantity (``-123 Mg``, ``\u2212123
        # Mg``, ``1,123 Mg``, ``1,123 min``, ``123Mg/kg``, ``1/123 Mg``).
        return quantity_count(w.value, rest) > 0
    if uris_of(w.value):
        # Each URI compared in place in its own case and read whole, as the
        # obligation matcher reads it (:func:`~openadapt.transducer_quantity.
        # url_text_count`): ``Move urn:example:ABC to urn:example:abc`` is
        # never ``Move urn:example:abc to urn:example:ABC``, nor ``Move
        # urn:example:ABC! to urn:example:ABC`` the start of ``Move
        # urn:example:ABC! to urn:example:ABC! then see urn:example:ABC``.
        return url_text_count(w.value, rest) > 0
    return _whole_token(value, _norm_text(rest))


#: One record's identity: the digest of each identity key it shows, and of
#: each value shown under it (:func:`_record_ids_of`).
_Ids = dict[str, frozenset[str]]


def _one_record(
    reads: Sequence[tuple[SavedWrite, Collection[str]]],
    records: Sequence[Sequence[str]],
    text: str,
    others: Sequence[tuple[SavedWrite, Collection[str]]] = (),
    memo: _Shared | None = None,
) -> list[int]:
    """The place of each of ``records`` (the records of ``text`` as each
    reads alone, with the text no record holds, each as its parts: :func:`~
    openadapt.transducer_fields.current_record_parts`) that reads back every write of
    ``reads``, each with its siblings' labels (:func:`_read_back_in`):
    ``{"ID": "A01", "Ref": "Beta", "Mode": "Active"}`` then ``{"ID": "B02",
    "Ref": "Beta", "Zone": "Copper7"}`` reads back ``Mode`` and ``Zone``
    each, never both on one record. So does every saved write of
    ``others`` (one confirmed already, by an earlier view or its own
    control) whose own field ``text`` shows: the record that reads back
    ``Zone`` must show ``Mode`` too. A write whose own field ``text`` shows
    anywhere (:func:`_located`) reads back on that record by its own field
    alone (:func:`_read_back_own`), never by another field's value there
    (``"Mode": "Active"`` for a ``Zone`` that another record shows). Every
    record is tried, so the order rows come in never decides which, the
    text they share read once (``memo``)."""
    memo = memo or _Shared()
    mine = {id(w) for w, _siblings in reads}
    stands = [(w, siblings, _located(w, text, siblings)) for w, siblings in reads]
    stands += [
        (w, siblings, True)
        for w, siblings in others
        if id(w) not in mine and _located(w, text, siblings)
    ]
    return [
        i
        for i, record in enumerate(records)
        if all(
            (_read_back_own_parts if located else _read_back_parts)(
                w, record, siblings, memo
            )
            for w, siblings, located in stands
        )
    ]


def _on_one_record(
    reads: Sequence[tuple[SavedWrite, Collection[str]]],
    text: str,
    writes: Sequence[SavedWrite],
    salt: str,
    scoped: Callable[[SavedWrite], bool] = lambda _w: True,
) -> list[tuple[SavedWrite, list[_Ids]]] | None:
    """Each write of ``reads``, with the record identity (:func:`
    _record_ids_of`, under ``salt``) of each record of ``text`` that reads
    back every one of them (:func:`_one_record`), and each saved write
    shown again there, of a commit the text is ``scoped`` to, with those of
    them it shows on (:func:`_on_records`), else ``None``: every write stands on one record, as one screen showing
    ``Mode`` on one row and ``Zone`` on another never makes it, and of two
    rows showing ``Zone`` the one ``Mode`` may be on confirms it, whichever
    comes first."""
    records = current_record_parts(text, _own_labels(w for w, _sib in reads))
    if not records:
        return None  # every record history holds: none a write stands on
    memo = _Shared()
    standing = _standing(writes)
    if len(records) < 2:
        places = [0]
    else:
        places = _one_record(reads, records, text, standing, memo)
    group = [(w, sib, places) for w, sib in reads]
    return _on_records(group, records, writes, salt, scoped, memo)


def _on_records(
    group: Sequence[tuple[SavedWrite, Collection[str], Sequence[int]]],
    records: Sequence[Sequence[str]],
    writes: Sequence[SavedWrite],
    salt: str,
    scoped: Callable[[SavedWrite], bool] = lambda _w: True,
    shared: _Shared | None = None,
) -> list[tuple[SavedWrite, list[_Ids]]] | None:
    """Each write of ``group``, shown on ``records`` at the places it holds
    (by its siblings' labels), with the record identity of each of them
    every one of ``group`` is shown on and every saved write may stand on
    with them (:func:`_consistent`), and each write confirmed or read back
    before, of a commit the text is ``scoped`` to, that one of them shows
    again (its own field, :func:`
    _read_back_own`) with those of them it shows on; else ``None``, when
    none is left: one screen shows the writes of ``group`` on one record
    (``Mode`` on ``A`` and ``Zone`` on ``B`` are on none), and no record of
    it may be one no record holds every write on at once."""
    mine = {id(w) for w, _sib, _at in group}
    again = [
        (w, sib)
        for w, sib in _standing(writes)
        if id(w) not in mine and (w.confirmed or w.read_back) and scoped(w)
    ]
    common = set.intersection(*(set(at) for _w, _sib, at in group))
    ids: dict[int, _Ids] = {}
    shown: dict[int, list[SavedWrite]] = {}
    # Every earlier view, read once for the whole call (:class:`_Views`):
    # each record is met only with the candidates sharing its identity,
    # never every one again, so many rows are judged in linear time.
    memo = _Views()
    # The text the records share read once for the call (``shared``).
    parts = shared or _Shared()
    for i in sorted(common):
        ids[i] = _record_ids_in(records[i], writes, salt, parts)
        shown[i] = [
            w for w, sib in again if _read_back_own_parts(w, records[i], sib, parts)
        ]
        here = [(w, [ids[i]]) for w in [*(g[0] for g in group), *shown[i]]]
        if not _consistent(here, writes, memo):
            del ids[i]
    if not ids:
        return None
    seen = _distinct(ids.values())
    out = [(w, seen) for w, _sib, _at in group]
    out += [
        (w, _distinct(ids[i] for i in ids if w in shown[i]))
        for w, _sib in again
        if any(w in shown[i] for i in ids)
    ]
    return out if _consistent(out, writes, memo) else None


#: Parts what a record identity digest is of from any other SHA-256 digest.
_RECORD_DIGEST = b"openadapt.transducer.record-identity.v1"


def _record_ids_of(text: str, writes: Sequence[SavedWrite], salt: str) -> _Ids:
    """The record identity ``text`` shows (:func:`~openadapt.
    transducer_fields.record_ids`: ``ID: A``), but under a label a saved
    write is typed into, which is a value, never an identity (``Code``),
    each key and each value kept as a SHA-256 digest salted with ``salt``
    (:func:`_key_digest`, :func:`_identity_digest`), never as shown: what
    the WAL logs of it (:meth:`TransducerV3Hooks.record_markers`) names no
    key nor value a screen showed (``{"2718281828": {"MRN": "A"}}``), and
    two compare as they did shown."""
    typed = {_norm_label(_write_label(w)) for w in writes}
    return {
        _key_digest(salt, k): frozenset(_identity_digest(salt, k, x) for x in v)
        for k, v in record_ids(text).items()
        if k.rsplit(".", 1)[-1] not in typed
    }


def _record_ids_in(
    parts: Sequence[str],
    writes: Sequence[SavedWrite],
    salt: str,
    memo: _Shared | None = None,
) -> _Ids:
    """:func:`_record_ids_of` of the record ``parts`` make together
    (:func:`~openadapt.transducer_fields.current_record_parts`): each key
    either shows, with every value each shows under it, the text the
    records share read once (``memo``)."""
    memo = memo or _Shared()
    out: dict[str, frozenset[str]] = {}
    for p in parts:
        got = memo.get(p, ("ids", salt), lambda p=p: _record_ids_of(p, writes, salt))
        for k, v in got.items():
            out[k] = out[k] | v if k in out else v
    return out


def _located_parts(
    w: SavedWrite, parts: Sequence[str], siblings: Collection[str], memo: _Shared
) -> bool:
    """:func:`_located` in any of the record ``parts``, each read once."""
    key = ("located", id(w), frozenset(siblings))
    return any(memo.get(p, key, lambda p=p: _located(w, p, siblings)) for p in parts)


def _read_back_own_parts(
    w: SavedWrite,
    parts: Sequence[str],
    siblings: Collection[str] = (),
    memo: _Shared | None = None,
) -> bool:
    """:func:`_read_back_own` of the record ``parts`` make together."""
    memo = memo or _Shared()
    return _located_parts(w, parts, siblings, memo) and _read_back_parts(
        w, parts, siblings, memo
    )


def _identity_digest(salt: str, key: str, value: str) -> str:
    """``value`` shown under the identity ``key``, as a digest salted with
    ``salt`` (:func:`_record_ids_of`): any string a JSON text holds, a lone
    surrogate (``"\\ud800"``) too, read as the code points it holds."""
    blob = b"\0".join(x.encode("utf-8", "surrogatepass") for x in (salt, key, value))
    return hashlib.sha256(_RECORD_DIGEST + b"\0" + blob).hexdigest()


def _key_digest(salt: str, key: str) -> str:
    """The identity ``key`` (``id``, ``owner.id``) as a digest salted with
    ``salt``: a value's digest under no key, as no value's is
    (:func:`_identity_digest`)."""
    return _identity_digest(salt, "", key)


def _distinct(candidates: Iterable[Mapping[str, frozenset[str]]]) -> list[_Ids]:
    """``candidates``, each once, in one order whatever order they came in."""
    out = {_id_key(c): dict(c) for c in candidates}
    return [out[k] for k in sorted(out)]


def _id_key(
    ids: Mapping[str, frozenset[str]],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``ids``, a record identity, as one value that compares and sorts."""
    return tuple(sorted((k, tuple(sorted(v))) for k, v in ids.items()))


def _meet(
    one: Mapping[str, frozenset[str]], other: Mapping[str, frozenset[str]]
) -> _Ids | None:
    """The one record identity ``one`` and ``other`` both may be: every key
    either shows, a key both show with the values both hold, else ``None``
    when a key both show holds no value in common (:func:`~openadapt.
    transducer_fields.ids_conflict`: ``id`` ``A`` against ``B``)."""
    out = dict(one)
    for k, v in other.items():
        if k in out:
            both = out[k] & v
            if not both:
                return None
            out[k] = both
        else:
            out[k] = v
    return out


#: How many candidates :func:`_jointly` tries before it takes a record as
#: none: past that the views are refused, never searched without end.
_JOINT_STEPS = 4096

#: How many records a write's views may be spelled out as before a write
#: shown on another record keeps that one alone (:func:`_next_views`).
_ALTERNATIVES = 64


def _jointly(
    views: Sequence[Sequence[Mapping[str, frozenset[str]]]],
    memo: _Views | None = None,
) -> bool | None:
    """One record identity may be one candidate of every view of ``views``
    at once (:func:`_meet`): ``Mode`` on ``(A, X)`` or ``(B, Y)``, ``Zone``
    on ``Y`` and ``Flag`` on ``A`` never are, whatever two of them are. A
    view of one candidate pins it first; each other view keeps the
    candidates those allow, and they are tried one after another, at most
    :data:`_JOINT_STEPS` of them: past that, ``None``, not known, which no
    reader takes as one (fail closed). Each view of many is read once for
    all calls sharing ``memo`` (:class:`_Views`), and only the candidates
    sharing the pinned record's identity are met with it."""
    memo = memo or _Views()
    base: _Ids | None = {}
    many: dict[int, list[_Ids]] = {}
    for view in views:
        if not view:
            return False
        if len(view) == 1:
            base = _meet(base, view[0]) if base is not None else None
            if base is None:
                return False
        else:
            key, distinct = memo.distinct(view)
            many[key] = distinct
    assert base is not None
    left = sorted(
        (
            [c for c in memo.index(view).each(base) if _meet(base, c) is not None]
            for view in many.values()
        ),
        key=len,
    )
    if any(not view for view in left):
        return False
    # Each view's candidates by one key every one of them shows, so a
    # record already pinned to a value of it is tried against those alone.
    index = [_Index(view) for view in left]
    if not left:
        return True
    # Depth first: the first candidate a view allows is met with the next
    # view at once, so a record every view shows is found in as many steps
    # as there are views, however many candidates each holds, never every
    # candidate of the first view queued before one is tried further.
    steps = 0
    stack: list[tuple[_Ids, Iterator[Mapping[str, frozenset[str]]]]] = [
        (base, index[0].each(base))
    ]
    while stack:
        merged, todo = stack[-1]
        c = next(todo, None)
        if c is None:
            stack.pop()
            continue
        steps += 1
        if steps > _JOINT_STEPS:
            return None
        both = _meet(merged, c)
        if both is None:
            continue
        if len(stack) == len(left):
            return True
        stack.append((both, index[len(stack)].each(both)))
    return False


class _Index:
    """A view's candidates by the values of each key any of them shows, and
    those that show none of it, so the candidates a record may be met with
    are looked up by its values of the key it shows that narrows them most,
    never read one by one: two views of many records, each its own ``id``,
    join in time linear in them, whichever of their keys one shows
    (``@primary.id`` of a wrapped row against the ``id`` and
    ``@primary.id`` of a plain one), and one row naming itself by another
    key (``Key`` where the rest show ``ID``) is one candidate more for each
    look-up, never the index lost for every row. A record showing none of
    its keys is met with every candidate."""

    def __init__(self, view: Sequence[Mapping[str, frozenset[str]]]) -> None:
        self.view = view
        self.by: dict[str, dict[str, list[int]]] = {}
        # The candidates showing each key, as runs of places (``[start,
        # end)``, in view order): never more runs than candidates showing it,
        # so all kept are as many as the keys the candidates show.
        self.runs: dict[str, list[list[int]]] = {}
        self.shown: dict[str, int] = {}
        for i, c in enumerate(view):
            for k, values in c.items():
                by = self.by.setdefault(k, {})
                self.shown[k] = self.shown.get(k, 0) + 1
                runs = self.runs.setdefault(k, [])
                if runs and runs[-1][1] == i:
                    runs[-1][1] = i + 1
                else:
                    runs.append([i, i + 1])
                for x in values:
                    by.setdefault(x, []).append(i)

    def missing(self, k: str) -> Iterator[int]:
        """The places of the candidates that show no value of ``k``, in view
        order: any of them may be met with a record whatever it shows under
        ``k`` (:func:`_meet`). Read off the gaps between the runs of those
        showing it, each gap one place or more, so each place costs one
        step and the first costs one, however many show ``k`` before it:
        never a place showing it read, nor any list of them kept."""
        at = 0
        for start, end in self.runs[k]:
            yield from range(at, start)
            at = end
        yield from range(at, len(self.view))

    def meets_any(self, ids: Mapping[str, frozenset[str]]) -> bool:
        """Whether any candidate may be met with ``ids`` (:func:`_meet`):
        one in the places every key of ``ids`` the view shows allows (those
        holding one of its values, or none of that key: :meth:`missing`),
        found by leaping from the place one key allows to the first place
        at or after it the next one allows (:meth:`_allowed`, a binary
        search), keys that allow fewest first, until all allow one, so no
        candidate one key excludes is ever met with it and none is stepped
        over one by one: ``(ID=A, Ref=X)`` against rows of ``(A, Y)`` and
        ``(B, X)`` leaps once for each row the keys part, and many rows
        each its own ``id`` beside one ``ref`` they share, each looked up
        in turn, leap once each, never along every row the shared ``ref``
        allows before it. Each key's values are read once, those no
        candidate shows dropped (``ID`` of ``A`` beside many absent ones),
        so a leap reads only the values that may meet one, each from where
        it last stood (:class:`_Cursor`), never all of them again for each
        leap: many query values each on one row beside a shared key they
        part from read each row once."""
        present = {
            k: [x for x in ids[k] if x in self.by[k]] for k in ids if k in self.by
        }
        cursors = {
            k: _Cursor([self.by[k][x] for x in values]) for k, values in present.items()
        }
        keys = sorted(
            present,
            key=lambda k: (
                sum(len(self.by[k][x]) for x in present[k])
                + len(self.view)
                - self.shown[k]
            ),
        )
        if not keys:
            return bool(self.view)
        at = 0
        agreed = 0  # how many keys in a row allow ``at``
        j = 0
        while True:
            got = self._allowed(keys[j], cursors[keys[j]], at)
            if got is None:
                return False
            if got != at:
                at, agreed = got, 0
            agreed += 1
            if agreed == len(keys):
                return True
            j = (j + 1) % len(keys)

    def _allowed(self, k: str, held: _Cursor, at: int) -> int | None:
        """The first place at or after ``at`` key ``k`` allows for a record
        showing the values ``held`` reads of it (:meth:`meets_any`): one
        holding one of them (:meth:`_Cursor.first`), or none of ``k``
        (:meth:`missing`), found by a binary search, ``None`` when none
        is."""
        best = held.first(at)
        runs = self.runs[k]
        # The run of those showing ``k`` holding ``at``, if any: the first
        # place none of them holds is where it ends.
        i = bisect.bisect_right(runs, [at, len(self.view) + 1]) - 1
        free = runs[i][1] if i >= 0 and runs[i][0] <= at < runs[i][1] else at
        if free < len(self.view) and (best is None or free < best):
            best = free
        return best

    def partners(
        self, ids: Mapping[str, frozenset[str]]
    ) -> list[Mapping[str, frozenset[str]]]:
        """Every candidate :meth:`each` yields, as a list."""
        return list(self.each(ids))

    def each(
        self, ids: Mapping[str, frozenset[str]]
    ) -> Iterator[Mapping[str, frozenset[str]]]:
        """The candidates ``ids`` may be met with (:func:`_meet`): those
        holding one of its values of the key it shows that holds the fewest
        of them, with those showing no value of that key (:meth:`missing`),
        each once, in view order; every one when it shows none. How many a
        key holds is counted from its look-ups, never by reading the
        candidates, so a key every candidate shares (``ref``) costs no more
        than one each candidate holds alone. Yielded one by one, never
        gathered first, and never a candidate showing another value of that
        key read nor stepped over one by one: a reader that stops at the
        first it meets (:func:`_disprove`) reads one, so many records each
        meeting the first of many candidates are judged in time linear in
        them, however many show the key with another value before it."""
        best: tuple[int, str] | None = None
        # The record's own keys alone, never every key the view holds: a view
        # whose rows each name themselves by another key costs no more.
        for k, values in ids.items():
            by = self.by.get(k)
            if by is None:
                continue
            n = sum(len(by.get(x, ())) for x in values)
            n += len(self.view) - self.shown[k]
            if best is None or n < best[0]:
                best = (n, k)
        if best is None:
            yield from self.view
            return
        _n, k = best
        by = self.by[k]
        # Each look-up's places are in view order already: merged as read,
        # each once.
        last = -1
        for i in heapq.merge(*(by.get(x, []) for x in ids[k]), self.missing(k)):
            if i != last:
                last = i
                yield self.view[i]


class _Cursor:
    """The places of a record's values of one key (:meth:`_Index.meets_any`),
    each value's own sorted list, read in order as the place asked for only
    grows: the first place at or after it holding any of them, each list
    searched from where it last stood and only when the place passes it, so
    a look-up whose leaps pass many values, each on one row, reads each
    once, never every value again for each leap."""

    def __init__(self, lists: list[list[int]]) -> None:
        self.lists = lists
        self.heap = [(places[0], i, 0) for i, places in enumerate(lists) if places]
        heapq.heapify(self.heap)

    def first(self, at: int) -> int | None:
        """The first place at or after ``at`` any list holds, ``None`` when
        none does; ``at`` never less than the last asked for."""
        heap = self.heap
        while heap and heap[0][0] < at:
            _p, i, pos = heapq.heappop(heap)
            places = self.lists[i]
            pos = bisect.bisect_left(places, at, pos + 1)
            if pos < len(places):
                heapq.heappush(heap, (places[pos], i, pos))
        return heap[0][0] if heap else None


class _Views:
    """Each view (:attr:`SavedWrite.record`) read once for a run of joins
    (:func:`_jointly`, :func:`_met`), by the view object itself: its
    candidates each once, a token standing for them as one value (the same
    for two views holding the same candidates), and them indexed by the keys
    they share (:class:`_Index`), so judging many records against one
    earlier view reads it once, never again for each record, nor hashes all
    its candidates again. Each view is held while it is, so its ``id`` is
    never another's. Held for one call alone: no screen's rows outlive it."""

    def __init__(self) -> None:
        self._seen: dict[int, list[Any]] = {}
        self._tokens: dict[tuple[Any, ...], int] = {}

    def _entry(self, view: Sequence[Mapping[str, frozenset[str]]]) -> list[Any]:
        hit = self._seen.get(id(view))
        if hit is None or hit[0] is not view:
            distinct = _distinct(view)
            key = tuple(_id_key(c) for c in distinct)
            token = self._tokens.setdefault(key, len(self._tokens))
            hit = [view, token, distinct, None]
            self._seen[id(view)] = hit
        return hit

    def distinct(
        self, view: Sequence[Mapping[str, frozenset[str]]]
    ) -> tuple[int, list[_Ids]]:
        """``view``'s candidates each once (:func:`_distinct`), and a token
        standing for them as one value, the same for every view holding the
        same candidates: looked up by the view object, never hashed again."""
        hit = self._entry(view)
        return hit[1], hit[2]

    def index(self, view: Sequence[Mapping[str, frozenset[str]]]) -> _Index:
        """``view``'s candidates indexed by the keys they share (:class:`_Index`)."""
        hit = self._entry(view)
        if hit[3] is None:
            hit[3] = _Index(hit[2])
        return hit[3]


def _next_views(
    views: Sequence[list[_Ids]],
    seen: Sequence[Mapping[str, frozenset[str]]],
    memo: _Views | None = None,
) -> list[list[_Ids]]:
    """A write's views (:attr:`SavedWrite.record`) once ``seen``, the
    candidates of the records a view showed it on, joins them: one view
    more when one record may be on every one (:func:`_jointly`), folded
    into one it narrows without growing it (``{id: A, ref: Beta}`` then
    ``{ref: Beta}`` is ``{id: A, ref: Beta}``, never widened), never
    multiplied out across views; else, shown on a record none of them may
    be (``ID: A`` then ``ID: B``), either: the records the views name and
    ``seen``, as one view, or ``seen`` alone when those are more than
    :data:`_ALTERNATIVES`. When which is not known (:func:`_jointly` gave
    up), one view more: no view it had is ever dropped. Each view is read
    once for all calls sharing ``memo`` (:class:`_Views`)."""
    memo = memo or _Views()
    new = _distinct(seen)
    if not new:
        return [list(v) for v in views]
    if not views:
        return [new]
    joint = _jointly([*views, new], memo)
    if joint is None:
        return [*[list(v) for v in views], new]
    if joint:
        for i, view in enumerate(views):
            both = _met(view, new, max(len(view), len(new)), memo)
            if both:
                return [*views[:i], both, *views[i + 1 :]]
        return [*views, new]
    spelled: list[_Ids] | None = [{}]
    for view in views:
        spelled = _met(spelled, view, _ALTERNATIVES)
        if spelled is None:
            return [new]
    return [_distinct([*spelled, *new])]


def _met(
    one: Sequence[Mapping[str, frozenset[str]]],
    other: Sequence[Mapping[str, frozenset[str]]],
    cap: int,
    memo: _Views | None = None,
) -> list[_Ids] | None:
    """Each record one candidate of ``one`` and one of ``other`` both may be
    (:func:`_meet`), each once (:func:`_distinct`), else ``None`` as soon
    as they are more than ``cap``, or past :data:`_JOINT_STEPS` pairs more
    than the candidates: never every pair spelled out first, so what is
    held stays as small as ``cap``, however many pairs there are. A view
    met with itself is itself (a record that is two of its candidates is
    one of them), and each candidate of ``one`` is met only with those of
    ``other`` sharing a value of the key they are looked up by
    (:class:`_Index`): two views of many records, each its own ``id``, are
    joined in time linear in them, never every pair compared. The fewer are
    looked up among the more, those indexed once for all calls sharing
    ``memo`` (:class:`_Views`): one record met with many is one look-up."""
    if len(one) == len(other) and (
        {_id_key(c) for c in one} == {_id_key(c) for c in other}
    ):
        same = _distinct(one)
        return same if len(same) <= cap else None
    if memo is not None and len(one) < len(other):
        one, index = one, memo.index(other)
    elif memo is not None:
        one, index = other, memo.index(one)
    else:
        index = _Index(other)
    budget = _JOINT_STEPS + len(one) + len(other)
    out: dict[tuple[Any, ...], _Ids] = {}
    for c in one:
        for d in index.each(c):
            budget -= 1
            if budget < 0:
                return None
            m = _meet(c, d)
            if m is not None:
                out.setdefault(_id_key(m), m)
                if len(out) > cap:
                    return None
    return [out[k] for k in sorted(out)]


def _disprove(
    w: SavedWrite,
    text: str,
    writes: Sequence[SavedWrite],
    salt: str,
    shows_other: Callable[[str], bool],
) -> None:
    """Take from ``w``'s views (:attr:`SavedWrite.record`) every record
    ``text`` shows ``w``'s own field with another value on (``shows_other``
    of each of its :func:`~openadapt.transducer_fields.current_record_parts`):
    each candidate that record may be (:func:`_meet`), every one when no
    record of it does (its own control, reopened, shows another value), so
    a later match on another record (``ID: B``) never brings back the one
    disproved (``ID: A``). A view left with no candidate leaves no record
    ``w`` was seen on: its views are none, as a write never seen is."""
    memo = _Shared()
    gone = [
        _record_ids_in(parts, writes, salt, memo)
        for parts in current_record_parts(text, _own_labels([w]))
        if any(
            memo.get(p, ("other", id(shows_other)), lambda p=p: shows_other(p))
            for p in parts
        )
    ] or [{}]
    # Each candidate met only with the records that may be it, every key it
    # shows narrowing them at once (:meth:`_Index.meets_any`), and judged
    # once for all candidates showing the same values of the keys the
    # records show: many earlier candidates against many records shown are
    # judged in time linear in them, never every pair.
    index = _Index(gone)
    met: dict[frozenset[tuple[str, frozenset[str]]], bool] = {}

    def disproved(c: Mapping[str, frozenset[str]]) -> bool:
        key = frozenset((k, v) for k, v in c.items() if k in index.by)
        if key not in met:
            met[key] = index.meets_any(dict(key))
        return met[key]

    views = [[c for c in view if not disproved(c)] for view in w.record]
    w.record = [] if any(not view for view in views) else views


def _consistent(
    group: Sequence[tuple[SavedWrite, Sequence[Mapping[str, frozenset[str]]]]],
    writes: Sequence[SavedWrite],
    memo: _Views | None = None,
) -> bool:
    """Every write of ``group``, each with the candidates now seen of the
    record it is on (:func:`_next_views`), and every other standing write
    confirmed or read back on a record (its :attr:`SavedWrite.record`) may
    be on one record at once (:func:`_jointly`): ``Mode`` on ``(A, X)`` or
    ``(B, Y)`` and ``Zone`` on ``Y`` never with ``Flag`` on ``A``."""
    mine = {id(w) for w, _seen in group}
    views = [
        view
        for w, _siblings in _standing(writes)
        if id(w) not in mine and (w.confirmed or w.read_back)
        for view in w.record
    ]
    memo = memo or _Views()
    for w, seen in group:
        views += _next_views(w.record, seen, memo)
    return _jointly(views, memo) is True


def _control_ids(
    group: Sequence[tuple[SavedWrite, Collection[str]]],
    text: str,
    writes: Sequence[SavedWrite],
    salt: str,
    scoped: Callable[[SavedWrite], bool] = lambda _w: True,
) -> list[tuple[SavedWrite, list[_Ids]]] | None:
    """Each write of ``group``, its reopened control showing its value,
    with the record identity of each record of ``text`` it may be on
    (:func:`_on_records`): of one record, its own; of several (:func:`~
    openadapt.transducer_fields.current_record_parts`, never one a history
    block holds), those showing its own field with its value when one
    shows that field (``Mode`` on ``A``, never on ``B`` showing ``Zone``
    alone), else every one, each row whole (``[{id: A, key: X}, {id: B,
    key: Y}]``), so a later screen of ``(A, Y)`` or ``D`` is still another
    record. ``None`` when no one record holds them all."""
    records = current_record_parts(text, _own_labels(w for w, _sib in group))
    if not records:
        return None  # every record history holds: none a write stands on
    memo = _Shared()
    places = []
    for w, sib in group:
        showing = [i for i, r in enumerate(records) if _located_parts(w, r, sib, memo)]
        if len(records) > 1 and showing:
            showing = [
                i for i in showing if _read_back_own_parts(w, records[i], sib, memo)
            ]
        else:
            showing = list(range(len(records)))
        places.append((w, sib, showing))
    return _on_records(places, records, writes, salt, scoped, memo)


def _restored_records(
    writes: Sequence[SavedWrite], summaries: Sequence[Mapping[str, Any]], salt: str
) -> str | None:
    """Give each write rebuilt from the WAL the views of the records it was
    confirmed or read back on (:meth:`TransducerV3Hooks.record_markers`),
    by its commit and control, as each of ``summaries`` (in the order their
    saves ran) logged them last, and return the salt their digests were
    made with (:func:`_record_ids_of`): the last one logged that is a salt
    (:func:`_is_hex`), ``None`` when none is. Each summary's rows are read
    under the salt it logged, else the one logged before it (the WAL logs
    it once), else the first one logged after it. An older WAL's plain
    identity is read as one view (:func:`_logged_views`), its plain keys and
    values made digests under ``salt`` when none was logged, so its record
    still stands; views logged as none (a write disproved:
    :func:`_disprove`) are none. Whatever is not as logged leaves the
    writes it may be for contradicted, their views none, until a later
    summary logs them as they should be or a screen shows them again (fail
    closed): a row's digests read under no salt, a salt that is none
    (``""``, ``null``, ``17``, redacted, cut short) or another than the
    one returned, so never kept under a salt this run made; a candidate's
    digests that are none (``null``, ``[]``, ``"invalid"``) or a view
    holding no candidate (``[[]]``); and rows that are no list of rows
    (``null``), or a row whose commit or control is not as logged (a
    ``null`` selector or commit, :func:`_is_locator`) or that names no
    write restored (commit ``7`` of two), every write then, as which ones
    they were is not known."""
    keys = [m["write_record_salt"] for m in summaries if "write_record_salt" in m]
    valid = [x for x in keys if _is_hex(x, 32)]
    run = valid[-1] if valid else None
    salt = run or salt
    every = [
        _locator((w.commit_index, w.field_key, w.dom_id, w.selector, w.container))
        for w in writes
    ]
    known = set(every)
    logged: dict[tuple[str, ...], list[list[_Ids]] | None] = {}
    own: Any = keys[0] if keys else None  # a salt logged after the rows it digests
    for summary in summaries:
        if "write_record_salt" in summary:
            own = summary["write_record_salt"]
        if "write_records" not in summary:
            continue
        rows = summary["write_records"]
        if not isinstance(rows, list) or not all(
            _is_locator(row, 6) and _locator(row) in known for row in rows
        ):
            logged.update(dict.fromkeys(every))
            continue
        # Each locator's views as this summary logged them: two rows of it
        # that read as one locator (``"#form"`` and ``" #form "``:
        # :func:`_locator`) logging other views name records not known, the
        # write contradicted, never the later one's (``[]``) read alone.
        here: dict[tuple[str, ...], Any] = {}
        clash: set[tuple[str, ...]] = set()
        for row in rows:
            at = _locator(row)
            if here.setdefault(at, row[5]) != row[5]:
                clash.add(at)
        for row in rows:
            at = _locator(row)
            if at in clash:
                logged[at] = None
                continue
            if not _digests_well_formed(row[5]) or (
                _holds_digests(row[5]) and (own is None or own != run)
            ):
                logged[at] = None
                continue
            views = _logged_views(row[5], salt)
            # Views read as none from views logged (a candidate not shaped
            # as one) are not as logged: the write contradicted.
            logged[at] = views if views or row[5] == [] else None
    for w, key in zip(writes, every):
        if key not in logged:
            continue
        views = logged[key]
        if views is None:
            w.record = []
            w.contradicted, w.read_back, w.confirmed = True, False, False
        else:
            w.record = views
    return run


def _holds_digests(payload: Any) -> bool:
    """A WAL row's views (:func:`_digests_well_formed`) hold a digest, made
    under a salt: a candidate naming a key. An older WAL's plain map holds
    none (:func:`_logged_views` makes its digests), nor do views of
    candidates naming no identity (``[[{}]]``) or no views (``[]``)."""
    if not isinstance(payload, list):
        return False
    return any(c for x in payload for c in ([x] if isinstance(x, Mapping) else x))


def _digests_well_formed(payload: Any) -> bool:
    """Every digest a WAL row's views hold (:func:`_logged_views`) is one
    (:func:`_is_hex`), and every candidate is shaped as one: a list of
    views, each a list of candidates, each key a digest with a list of one
    digest or more (``{}`` a record showing no identity); an older WAL's one
    list of candidates, each value a list of one digest or more under a
    plain key. An older one's plain map holds none, each key a ``str`` not
    empty and each value a list of ``str`` (``{"id": [null]}`` names no
    record ``"None"``). A candidate whose
    digests are none (``null``, ``[]``, ``"invalid"``) is not shaped as one,
    never read as one left out, nor is a view holding no candidate (``[[]]``),
    never read as no view logged."""

    def digests(v: Any) -> bool:
        return isinstance(v, list) and bool(v) and all(_is_hex(x, 64) for x in v)

    if isinstance(payload, Mapping):
        return all(
            isinstance(k, str)
            and k.strip()
            and isinstance(v, list)
            and v
            and all(isinstance(x, str) for x in v)
            for k, v in payload.items()
        )
    if not isinstance(payload, list):
        return False
    if payload and all(isinstance(c, Mapping) for c in payload):
        return all(
            isinstance(k, str) and k.strip() and digests(v)
            for c in payload
            for k, v in c.items()
        )
    return all(
        isinstance(view, list)
        and bool(view)
        and all(
            isinstance(c, Mapping)
            and all(_is_hex(k, 64) and digests(v) for k, v in c.items())
            for c in view
        )
        for view in payload
    )


def _logged_views(payload: Any, salt: str) -> list[list[_Ids]]:
    """The views a WAL row logged (:meth:`TransducerV3Hooks.record_markers`):
    a list of views, each a list of candidates of digests; an older WAL's
    one list of candidates, each value a digest under a plain key; or an
    older one's one plain map (``{"id": ["A"], "ref": ["Beta"]}``), each
    key and value made a digest under ``salt``. None of another shape."""

    def ids(
        c: Any, key: Callable[[str], str], value: Callable[[str, str], str]
    ) -> _Ids | None:
        # A candidate of no key (``{}``: a record showing no identity) is
        # one, kept as the running process keeps it; one not shaped as a
        # candidate is none, never read as that one, nor is an empty key, nor
        # a key or value no ``str`` is (``null`` read as ``"None"``).
        if not isinstance(c, Mapping) or not all(
            isinstance(k, str)
            and k.strip()
            and isinstance(v, list)
            and v
            and all(isinstance(x, str) for x in v)
            for k, v in c.items()
        ):
            return None
        return {key(k): frozenset(value(k, x) for x in v) for k, v in c.items()}

    def digest(k: str) -> str:
        return _key_digest(salt, k)

    if isinstance(payload, Mapping):
        one = ids(payload, digest, lambda k, x: _identity_digest(salt, k, x))
        return [[one]] if one else []
    if not isinstance(payload, list) or not payload:
        return []
    if all(isinstance(c, Mapping) for c in payload):
        cands = [ids(c, digest, lambda _k, x: x) for c in payload]
        view = [c for c in cands if c is not None]
        # A candidate not shaped as one is never dropped, the rest read as
        # all the record was: no view at all (fail closed).
        return [_distinct(view)] if len(view) == len(cands) else []
    views = []
    for each in payload:
        got = (
            [ids(c, str, lambda _k, x: x) for c in each]
            if isinstance(each, list)
            else []
        )
        view = [c for c in got if c is not None]
        if not view or len(view) < len(got):
            return []
        views.append(_distinct(view))
    return views


def _owned_values(
    ob: CompiledFieldObligation,
    fields: Sequence[tuple[str, str]],
    obligations: Sequence[CompiledFieldObligation],
) -> tuple[list[str], list[tuple[str, str]]]:
    """The values of confirmed ``fields`` (label, value) ``ob`` owns by
    label, and the ``(label, value)`` it may be met by value by when it owns
    none. A write to another obligation's own field is that one's alone
    (``Shipping Status = Active`` never meets ``Billing Status``), and a
    shorter label another write's names too (``Status`` for both) has no one
    owner: it meets neither, as its own or by value. Never by value a write
    whose label is the obligation's but for a word naming history, either
    way (``Balance`` for ``Previous Balance``): one is the other's history."""
    others = {_norm_label(o.label) for o in obligations if o is not ob}
    rivals = [
        o
        for o in obligations
        if o is not ob
        and o.kind == "write"
        and _norm_label(o.label) != _norm_label(ob.label)
    ]

    def shared(label: str) -> bool:
        return bool(label) and any(label_names_obligation(o, label) for o in rivals)

    own = [
        v
        for label, v in fields
        if label
        and label_names_obligation(ob, label)
        and (_norm_label(label) == _norm_label(ob.label) or not shared(label))
    ]
    rest = [
        (label, v)
        for label, v in fields
        if _norm_label(label) not in others
        and not shared(label)
        and not history_apart(label, ob.label or "")
    ]
    return own, rest


def _standing(writes: Sequence[SavedWrite]) -> list[tuple[SavedWrite, set[str]]]:
    """Each saved write that stands on the record, with its siblings'
    labels (:func:`_sibling_labels`): typed into a saved form, not
    superseded, not saved on another record nor by a Save two forms share,
    not contradicted, confirmed or not. Every one whose own field a text
    shows stands in its one-record check (:func:`_one_record`)."""
    return [
        (w, _sibling_labels(w, writes))
        for w in writes
        if w.in_form
        and w.value.strip()
        and not (w.superseded or w.off_record or w.ambiguous or w.contradicted)
    ]


def _located(w: SavedWrite, text: str, siblings: Collection[str] = ()) -> bool:
    """``text`` shows ``w``'s own field, by its label (:func:`_own_entries`),
    whatever value it holds."""
    label = _norm_text(w.field_key.split("|", 1)[-1].rstrip(" :"))
    return bool(label and _own_entries(text, label, siblings))


def _own_labels(ws: Iterable[SavedWrite]) -> list[str]:
    """Each write's own label as its read-back reads it (:func:`
    _read_back_in`): a field shown under it is the record's own though the
    label names history (``Previous Balance: 5``, :func:`~openadapt.
    transducer_fields.current_records`), never history holding a record."""
    return [_norm_text(w.field_key.split("|", 1)[-1].rstrip(" :")) for w in ws]


def _read_back_own(w: SavedWrite, text: str, siblings: Collection[str] = ()) -> bool:
    """``w``'s own field, by its label, shows its value in ``text``
    (:func:`_read_back_in`), not a value found elsewhere on the page nor
    under a unit-case sibling's label (``siblings``)."""
    label = _norm_text(w.field_key.split("|", 1)[-1].rstrip(" :"))
    return bool(label and _own_entries(text, label, siblings)) and _read_back_in(
        w, text, siblings
    )


def _without_fields_naming(text: str, label: str) -> str:
    """``text`` without any field whose label holds ``label`` among other
    words (``Previous Notes:``, ``Notes history:``, ``Previous_Notes:``,
    ``Previous Notes<tab>x``, ``Other (mode: A) number<tab>x``: a
    separator inside a note in parentheses is the label's), value and all:
    one alone on its line takes the lines below it, up to a blank line or
    another field (``Label:`` or ``Label<tab>``: ``Previous Notes:`` then
    ``Ships Monday``, never ``Note<tab>x``), its first value line past any
    blank lines, as
    :func:`~openadapt.transducer_fields.without_history_fields` reads one
    (``Previous Notes:``, a blank line, then ``Ships Monday``)."""
    # The label's words a whole run of the shown label's, as labels compare
    # (:func:`~openadapt.transducer_fields.label_key`): an underscore parts
    # words as a space does (``Previous_Notes``), every spelling of a
    # character alike (``Previous Ca\u0302\u0301p`` holds ``C\u1ea5p``).
    want = label_key(label)

    def holds(shown: str) -> bool:
        # By plain string search, never a pattern of the label (:func:`~
        # openadapt.transducer_fields.literal_spans`).
        return bool(literal_spans(shown, want, _LETTER, _LETTER_OR_MARK))

    # A JSON object or array on its line is read as JSON first, each key
    # holding the label dropped from it at any depth, value and all, and the
    # value written again whole (``{"Note": {"RefToken42": "x", "Other
    # number": "x"}}`` keeps ``RefToken42``'s key, ``[{"Other number": "4",
    # "Note": "x"}]`` its ``Note``): never sliced as text, nor read for a
    # field after.
    rows, json_rows = [], []
    for row in str(text).split("\n"):
        value = _json_whole(row) if want else None
        if value is not None:
            kept = _without_keys_holding(value, holds)
            if kept != value:
                row = _json_line(kept) if isinstance(kept, _Pairs) else _json_text(kept)
            at = sum(len(r) + 1 for r in rows)
            json_rows.append((at, at + len(row)))
        rows.append(row)
    text = "\n".join(rows)
    # Each field read on the text with what balanced parentheses hold
    # filled (:func:`~openadapt.transducer_fields.flat_parens`), so a
    # separator inside a note in its label (``Other (mode: A) number\t``)
    # never ends that label; the text itself is what is kept.
    flat = flat_parens(text)
    # Its separator a ``:``, ``=`` or tab alike (``Other number\tRefToken42``),
    # as every field reader parts one (:func:`~openadapt.transducer_fields.
    # field_match`).
    field = re.compile(
        rf"{_FIELD_START}[^\S\n]*([^\n\r|;,:=\t]*?)(?:[^\S\n]*[:=]|\t){_VALUE}",
        re.I,
    )
    # A value line below a history label alone on its line: up to a blank
    # line or another field.
    below = re.compile(r"[^\S\n]*[\n\r](?P<line>[^\S\n]*\S[^\n\r]*)")
    # A label with no value: its value is the next non-empty line.
    first = re.compile(r"(?:[^\S\n]*[\n\r])+(?P<line>[^\S\n]*\S[^\n\r]*)")

    def json_free(more: re.Match[str] | None) -> TypeGuard[re.Match[str]]:
        # A value line found, crossing no JSON value on its own line (a
        # record of its own, read as JSON above), nor another field on a
        # line of its own, as every reader tells one (:func:`~openadapt.
        # transducer_fields.starts_field`: ``Note\tRefToken42``,
        # ``\u20acAmount\tRefToken42``): never a value line of the one above.
        return (
            more is not None
            and not starts_field(more["line"])
            and not any(more.start() < b and a < more.end() for a, b in json_rows)
        )

    out, at, pos = [], 0, 0
    while want and (m := field.search(flat, pos)):
        pos = m.start() + 1
        if m.start() < at or not holds(label_key(text[m.start(1) : m.end(1)])):
            continue
        if any(a <= m.start() + 1 and m.start() < b for a, b in json_rows):
            continue  # inside a JSON object: read as JSON above
        end = m.end()
        # Shown with no value, it takes the next non-empty line, never a JSON
        # object on its own line (``Other number:`` then ``{"Note": "x"}``):
        # that is a record of its own, read as JSON above.
        line = None if m.group(2).strip() else first.match(text, end)
        if json_free(line):
            end = line.end()
        # Its value may go on below, inline value or not (``Previous Notes:
        # Prior entry`` then ``  Ships Monday``), never into a JSON object on
        # its own line (``Other number: stale`` then ``{"Note": "x"}``): that
        # is a record of its own, read as JSON above.
        while json_free(more := below.match(text, end)):
            end = more.end()
        out.append(text[at : m.start()] + "\n")
        at = end
    return "".join(out) + text[at:]


def _without_keys_holding(value: object, holds: Callable[[str], bool]) -> object:
    """``value``, a JSON value (an object's pairs, an array or a scalar),
    without any key at any depth whose label ``holds`` matches as labels
    compare (:func:`~openadapt.transducer_fields.label_key`), value and
    all, inside an array's elements too."""
    if isinstance(value, _Pairs):
        return _Pairs(
            (k, _without_keys_holding(v, holds))
            for k, v in value
            if not holds(label_key(unquoted_label(str(k))))
        )
    if isinstance(value, list):
        return [_without_keys_holding(v, holds) for v in value]
    return value


#: Where :attr:`V3EpisodeState.plan_labels` keeps a plan field's name by its
#: control's DOM id, apart from any selector.
_ID_LABEL = "\x00id:"


def _pair_label(selector: str, dom_id: str) -> str:
    """Where :attr:`V3EpisodeState.plan_labels` keeps a plan field's name by
    its control's selector and DOM id together."""
    return f"\x00pair:{dom_id}\x00{selector}"


def _in_form(form: str, at: str) -> str:
    """Where :attr:`V3EpisodeState.plan_labels` keeps a plan field's name by
    its locator ``at`` in the one form (``form``) its control was in."""
    return f"\x00form:{form}\x00{at}" if form else at


def _plan_key(
    el: Mapping[str, Any], labels: Mapping[str, str] | None, form: str = ""
) -> str:
    """The field key a plan names for unlabelled control ``el`` in ``form``:
    by its selector and DOM id together, else its DOM id, else its selector,
    each in its own form first, else in none, else ``""``. Two frames may
    reuse one DOM id, two fields share a selector, and a name a plan gave a
    control of form A never names form B's at the same locator."""
    labels = labels or {}
    el_id, selector = str(el.get("id") or ""), str(el.get("selector") or "")
    ats = [
        el_id and selector and _pair_label(selector, el_id),
        el_id and _ID_LABEL + el_id,
        selector,
    ]
    label = next(
        (
            labels[key]
            for scope in dict.fromkeys((form, ""))
            for at in ats
            if at
            for key in [_in_form(scope, at)]
            if labels.get(key)
        ),
        "",
    )
    return _field_key({"tag": el.get("tag"), "text": label}) if label else ""


def _label_at(labels: Mapping[Control, set[str]], at: Control) -> str:
    """The label control ``at`` shows (:attr:`V3EpisodeState.screen_labels`),
    or ``""``: its own entry, field key and all, else the one control at its
    DOM id, selector and container; never one of two such controls (two
    id-less ``.input`` boxes in one form), nor one entry showing two labels."""
    found = labels.get(at)
    if found is None:
        same = [shown for c, shown in labels.items() if c[1:] == at[1:]]
        found = same[0] if len(same) == 1 else set()
    return next(iter(found)) if len(found) == 1 else ""


def _plan_fields(action: Any) -> list[Mapping[str, Any]]:
    """The fields a fill-and-submit plan types (:func:`_form_plan`)."""
    fields = _form_plan(action)["fields"]
    if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)):
        return []
    return [w for w in fields if isinstance(w, Mapping)]


def _by_field_key(form: Mapping[Control, str]) -> dict[str, str]:
    """``form`` with one value per field key (``Dose:`` is ``Dose``): the last
    one written, as values compare (:func:`_norm_value`)."""
    return {_norm_key(control[0]): _norm_value(v) for control, v in form.items()}


def _identity(control: Control, label: str) -> Control:
    """``control`` keyed by its role and its ``label`` as labels compare, the
    unit's case kept (:func:`_cased_key`: ``input|weight (Mg)``), whether or
    not a DOM id made its key drop that case when it was typed: one key for
    one field, whatever DOM ids a screen shows or omits."""
    return _cased_key(control[0], label), *control[1:]


def _same_form(saved: Mapping[Control, str], current: Mapping[Control, str]) -> bool:
    """Two forms hold the same values, each as values compare
    (:func:`_norm_value`). When every control in both has a DOM id
    or a selector they compare control by control (:func:`_same_control`), so
    the same value saved to another form is not the same form; otherwise (a
    legacy WAL has neither) they compare the latest value per field key."""
    if not all(i or sel for _k, i, sel, _c in [*saved, *current]):
        return _by_field_key(saved) == _by_field_key(current)
    return len(saved) == len(current) and all(
        any(
            _same_control(a, b)
            and not _sibling_controls(a, b)
            and _norm_value(va) == _norm_value(vb)
            for b, vb in current.items()
        )
        for a, va in saved.items()
    )


def _sibling_controls(a: Control, b: Control) -> bool:
    """``a`` and ``b`` are keyed as two siblings whose labels differ only in
    a unit's case (:func:`_sibling_keys`: ``input|weight (Mg)``, ``input|weight
    (mg)``)."""
    return _unit_case_sibling(a[0].split("|", 1)[-1], b[0].split("|", 1)[-1])


def _current_confirmed(writes: Sequence[SavedWrite]) -> list[str]:
    """Confirmed values of the latest write to each control: a value a later
    commit overwrote (``5`` saved, then ``50``) is no longer on the record."""
    return [value for _label, value in _confirmed_fields(writes)]


def _confirmed_fields(writes: Sequence[SavedWrite]) -> list[tuple[str, str]]:
    """``(own field label, value)`` of each :func:`_current_confirmed` value,
    the label ``""`` for a control with none, so a write to an obligation's
    own field is told from another field's (``Count = 5`` for ``Dose = 5``).
    A value typed but not submitted, or one a later save replaced, is not on
    the record, so it never hides the one that is."""
    latest: list[SavedWrite] = []
    for w in writes:
        if not w.in_form or w.superseded:
            continue
        if w.field_key:  # writes with no field key never collapse
            if any(
                _overwrites(p, w) and p.commit_index > w.commit_index for p in latest
            ):
                continue
            latest = [p for p in latest if not _overwrites(w, p)]
        latest.append(w)
    return [
        (_write_label(w), w.value) for w in latest if w.confirmed and not w.superseded
    ]


def _field_key(el: Mapping[str, Any]) -> str:
    """One control's key: its tag and label. The WAL stores writes under this
    key, so it must not change shape: a restart matches saved writes by it."""
    label = _norm_text(el.get("text") or el.get("name") or "")
    if not label:
        return ""
    return f"{str(el.get('tag') or '').lower()}|{label}"


#: Raw-observation flags that say the current screen is not a saved record.
_SCREEN_FLAGS = ("is_editable", "editable", "is_toast", "toast")


def with_screen_flags(
    result: Any, observation: Any, *, separate_session: bool = False
) -> Any:
    """``result`` with this screen's editable and toast flags added, unless
    the runtime observed a separate session read it (``separate_session``): a
    verifier that read this screen inherits its flags even when its own
    result doesn't repeat them, or declares a separate session itself."""
    raw_obs = _get(observation, "raw_observation")
    if not isinstance(result, Mapping) or not isinstance(raw_obs, Mapping):
        return result
    if separate_session:
        return result
    out = dict(result)
    if raw_obs.get("is_editable") or raw_obs.get("editable"):
        out["is_editable"] = True
    if raw_obs.get("is_toast") or raw_obs.get("toast"):
        out["is_toast"] = True
    return out


def _declares_separate_session(result: Mapping[str, Any]) -> bool:
    """``result`` says another session read it, valid evidence or not."""
    view = result.get("fresh_view")
    kind = view.get("kind") if isinstance(view, Mapping) else ""
    return str(kind or "").strip().lower() == "separate_session"


#: A saved value shorter than this is too easy to find by chance on a page,
#: so it confirms a write only in its own reopened field.
_MIN_VERBATIM_CHARS = 6


@dataclass
class SavedWrite:
    """A value the agent typed into one field before a commit."""

    field_key: str
    value: str
    commit_index: int
    confirmed: bool = False
    # Typed into the form that the commit saved (after the last non-commit
    # click), as opposed to a search box on the way there.
    in_form: bool = True
    # Rebuilt from the on-disk WAL after a restart.
    restored: bool = False
    # The screen at commit time showed every pinned identity value: the save
    # belongs to the pinned record.
    on_record: bool = False
    # A later commit wrote the same field: this value is no longer the saved one.
    superseded: bool = False
    # The control's DOM id, when it has one: two controls may share a field key
    # (same tag and label), so a reopened form is matched by key and id. Empty
    # for writes restored from the WAL, which keys by field key only.
    dom_id: str = ""
    # The control's selector and its container (form or frame), when the
    # read-back provider reports them: two forms may each hold a control with
    # the same field key and no DOM id.
    selector: str = ""
    container: str = ""
    # Read back in an admitted verifier's or fresh view's own text (not this
    # screen's fields, so not ``confirmed``): the save showed it on the pinned
    # record, and a later screen that omits it does not make it unseen again.
    read_back: bool = False
    # The screen at commit time showed another record (a pinned field's own
    # label with another value, ``Name: Echo Co``): the save went there, so
    # the pinned record showing the same value never confirms it.
    off_record: bool = False
    # When the save that wrote it ran (the WAL's ``executed_seq``), for a
    # write rebuilt after a restart: a retry of its commit on another form
    # carries it forward without saving it again.
    executed_seq: int = 0
    # Its own field, reopened or in the record's read-back, showed another
    # value since it was saved (``Notes: Rejected``): until that field shows
    # it again, nothing verifies over it, with or without a pinned record or
    # an obligation that names it, and a restart keeps it so (the WAL logs
    # which write, never what the field showed).
    contradicted: bool = False
    # A fill-and-submit plan named the field (``field_name``), or its control
    # showed that label (``Notes`` at ``notes``): its key's label is its own
    # even when it equals the selector (``Dose`` at ``dose``), so a control
    # with another label (``Search``) at its locator never is it.
    named: bool = False
    # Its label as its control showed it, else as a plan named it, its case
    # kept (``Weight (mg)``): a reopened control naming another unit
    # (``Weight (Mg)``) is not it.
    label: str = ""
    # Its control showed that label of its own (not only a plan's name for
    # an unlabelled control): reopened with no label (its HTML ``name`` or
    # none), the element is never shown to hold it, though another value
    # there still stands against it.
    seen: bool = False
    # Saved by a click on a Save control two forms share (one selector, no
    # DOM id to tell them apart): which form it submitted is not known, so
    # nothing ever shows it saved, though another value there still stands
    # against it.
    ambiguous: bool = False
    # The identity (``ID``, ``Record ID``: :func:`~openadapt.
    # transducer_fields.record_ids`) of the record it was confirmed or read
    # back on, as one view of candidates for each view that showed it, one
    # for each row it may be (``[[{id: A, key: X}, {id: B, key: Y}]]``),
    # the record one candidate of every view (:func:`_next_views`), each key
    # and value a salted digest (:func:`_record_ids_of`), none when unknown:
    # a later screen of a record no write may be on with the others (``ID:
    # B`` after ``ID: A``, ``(A, Y)`` after those two rows) never confirms
    # another write beside it (:func:`_consistent`).
    record: list[list[dict[str, frozenset[str]]]] = field(default_factory=list)


@dataclass
class V3EpisodeState:
    """Per-``(run_id, task_id)`` state for the v3 hooks."""

    started: bool = False
    oracle_snapshot: dict[str, str] | None = None
    obligations: list[CompiledFieldObligation] = field(default_factory=list)
    detector: NoProgressDetector = field(default_factory=NoProgressDetector)
    mutated: bool = False
    regression_passed: bool = False
    egress_clean: bool = False
    handoffs: int = 0
    handoff_patches: list[dict[str, Any]] = field(default_factory=list)
    stalls: list[StallRecoveryPlan] = field(default_factory=list)
    tx_guard: TransactionalWorkspaceGuard | None = None
    intake_docs: list[str] = field(default_factory=list)
    egress_handled: bool = False
    container_baseline: dict[str, str] | None = None
    os_probes: list[Any] = field(default_factory=list)
    container_violated: bool = False
    modal_hint_step: int | None = None
    # Commits routed this episode, split by what workspace evidence can speak
    # to: shell or file writes in the workspace, versus GUI / remote commits.
    workspace_commits: int = 0
    non_workspace_commits: int = 0
    # Field-bound read-back: control -> value typed since the latest commit;
    # each commit turns them into writes that must reappear after the save.
    # Two controls may share a field key, so the id, selector and container
    # (form or frame) are kept.
    drafts: dict[Control, str] = field(default_factory=dict)
    writes: list[SavedWrite] = field(default_factory=list)
    identity_seen: bool = False
    # Keys typed since the last non-commit click: the form a commit saves.
    # The current screen's controls: selector -> (field key, container). The
    # container (frame or form, when the read-back provider reports one) tells
    # which fields a save button submits.
    screen_map: dict[str, tuple[str, str]] = field(default_factory=dict)
    # The current screen's controls, and those with a DOM id (selector) by id
    # (selector): two frames may each hold a control with the same one.
    screen_controls: list[Control] = field(default_factory=list)
    screen_ids: dict[str, list[Control]] = field(default_factory=dict)
    screen_selectors: dict[str, list[Control]] = field(default_factory=dict)
    # The containers of the current screen that are HTML forms (an element
    # reported its ``form`` or ``container``), never a frame alone.
    screen_forms: set[str] = field(default_factory=set)
    # Each control of the current screen that is a button (:func:`_is_button`)
    # reporting a form of its own (its ``form``, never a frame or container
    # alone, nor another element's): only a click on one tells which form
    # it submitted.
    screen_form_buttons: set[Control] = field(default_factory=set)
    # selector -> field label a fill-and-submit plan named, for a control the
    # screen shows with no label of its own.
    plan_labels: dict[str, str] = field(default_factory=dict)
    # One control per field the current fill-and-submit plan types that the
    # screen omits, by its plan name, DOM id and selector.
    plan_controls: list[Control] = field(default_factory=list)
    # Each draft (field key, DOM id, selector, container) a plan named, even
    # by a name that is its selector (``Dose`` at ``dose``): that name is its
    # own label, and never that of another form's control at its selector.
    plan_named: set[Control] = field(default_factory=set)
    # Each draft -> the label its own control showed when it was typed, its
    # case kept (``Weight (mg)``), or ``""``: that control's, never another
    # form's control with the same key, nor one the save screen shows since.
    draft_labels: dict[Control, str] = field(default_factory=dict)
    # Each draft whose own control showed a label of its own when typed (not
    # only a plan's name for it): a reopened control with no label is never
    # shown to be it.
    labels_seen: set[Control] = field(default_factory=set)
    # Each control on the current screen, its field key included -> the
    # labels it shows, their case kept (:func:`_shown_label`, :func:`_label_at`).
    screen_labels: dict[Control, set[str]] = field(default_factory=dict)
    # The container (form) the latest save submitted, with or without a
    # typed value: another form's field says nothing of it. The WAL logs it,
    # so a restart keeps it.
    submitted_form: str = ""
    # The latest save, when it clicked a Save control two forms share (with
    # or without a typed value): which form it submitted is not known, so
    # nothing verifies until another save runs. The WAL logs it.
    ambiguous_save_commit: int = 0
    writes_restored: bool = False
    # Salts the digest each record identity value is kept as
    # (:func:`_record_ids_of`), the same for the episode's WAL: a restart
    # reads it back (:func:`_restored_records`) and compares as this one did.
    record_salt: str = field(default_factory=lambda: secrets.token_hex(16))
    screen_on_record: bool = False
    # The current screen shows another record than the pinned one.
    screen_off_record: bool = False
    # (own label, container, value, view) of each reopened control the pinned
    # record's screens showed since the latest save, and (label, _TEXT,
    # value, view) of each obligation field their read-back text showed; the
    # view counts the screens and read-backs seen (:attr:`views`), so a label
    # is judged beside what the same view showed, never an older one's.
    reopened_fields: list[tuple[str, str, _Shown, int]] = field(default_factory=list)
    views: int = 0
    # (view, place) -> every label that view showed there (each form's
    # controls apart, its text under _TEXT), kept when a later view replaces
    # what it showed for one of them: a shorter label (``Status``) is judged
    # beside the exact one (``Order Status``) its own view showed in the same
    # place, even after a later view showed that exact one alone, and never
    # beside one another form showed.
    view_labels: dict[tuple[int, str], set[str]] = field(default_factory=dict)
    # Commits saved on a screen of another record (this process's, or the
    # WAL's after a restart), with or without a typed value.
    off_record_commits: set[int] = field(default_factory=set)
    # Commits whose writes a cold WAL logged in no shape they should be (a
    # ``field_writes`` that is no list, a write keyed by no text, a submit
    # control that is no map): which values they saved is not known, so
    # each stands unseen (:meth:`TransducerV3Hooks.unseen_writes`), never
    # verified on what a screen shows, however few writes were restored.
    unknown_write_commits: set[int] = field(default_factory=set)
    # Commit index -> the submit control it ran on (:func:`_submit_control`):
    # the same values sent to ``#save-draft`` and then ``#publish`` are two
    # saves, never one saved again.
    commit_submits: dict[int, tuple[str, str]] = field(default_factory=dict)
    duplicate_warned: set[int] = field(default_factory=set)
    reconciled_notified: set[int] = field(default_factory=set)
    # The step whose fill-and-submit fields the commit already noted as drafts.
    drafts_noted_step: int = -1
    # The action chosen on the previous screen: the one whose effect the
    # current screen shows (for the no-progress detector).
    prev_step_action: dict[str, str] | None = None


class TransducerV3Hooks:
    """Optional v3 supervision hooks bound to one ``SimplexTransducer``."""

    def __init__(
        self,
        owner: SimplexTransducer,
        *,
        macro_store: MacroStore | None = None,
        regression_test_runner: Callable[[], tuple[bool, str]] | None = None,
        protected_oracle_paths: Collection[str] = (),
        workspace_root: str = "",
        item_auditor: Callable[[str, str], bool] | None = None,
        on_stall_escalate: Callable[[StallRecoveryPlan], None] | None = None,
        micro_handoff_resolver: Callable[
            [MicroHandoffTicket], MicroHandoffResolution | None
        ]
        | None = None,
        completeness_auditor: Callable[[str, str], Mapping[str, Any]] | None = None,
        container_tx: Any = None,
        container_exec_fn: Callable[[str], tuple[int, str, str]] | None = None,
        sop_contract: Any = None,
        dual_egress: Any = None,
        compounding_handoff: Any = None,
    ) -> None:
        self.owner = owner
        self.container_tx = container_tx
        self.container_exec_fn = container_exec_fn
        self.sop_contract = sop_contract
        self.dual_egress = dual_egress
        self.compounding_handoff = compounding_handoff
        self.completeness_auditor = completeness_auditor
        self.macro_store = macro_store
        self.regression_test_runner = regression_test_runner
        self.protected_oracle_paths = tuple(protected_oracle_paths)
        self.workspace_root = workspace_root
        self.item_auditor = item_auditor
        self.on_stall_escalate = on_stall_escalate
        self.micro_handoff_resolver = micro_handoff_resolver
        if macro_store is not None:
            macro_store.isolation_mode = owner.config.isolation_mode

    # -- per-episode state ------------------------------------------------
    def ep(self, state: EpisodeState) -> V3EpisodeState:
        with state._lock:
            if state.v3_ep is None:
                state.v3_ep = V3EpisodeState()
            return state.v3_ep  # type: ignore[no-any-return]

    def seen_separate_session(self, state: EpisodeState, result: Any) -> bool:
        """The runtime's observer saw another session read the record while
        the timed check that returned ``result`` ran."""
        owner = self.owner
        view = fresh_view_from_observed(
            owner._observed_fetches(state, result),
            agent_session=owner._agent_session(),
        )
        return view is not None and view.kind == "separate_session"

    def flag_check(self, state: EpisodeState, result: Any, observation: Any) -> Any:
        """``result`` of a timed check with this screen's flags
        (:func:`with_screen_flags`), still tied to that check. Only a separate
        session the runtime's observer saw while it ran skips the flags."""
        out = with_screen_flags(
            result,
            observation,
            separate_session=self.seen_separate_session(state, result),
        )
        if isinstance(out, Mapping):
            out = dict(out)
        self.owner._relink_check(state, result, out)
        return out

    def _instruction(self, state: EpisodeState, task: Any) -> str:
        raw_cfg = _get(task, "raw_config")
        if isinstance(raw_cfg, Mapping) and raw_cfg.get("task_prompt"):
            return str(raw_cfg["task_prompt"])
        return (
            state.task_instruction_text
            or state.task_instruction_indexed
            or str(_get(task, "instruction", "") or "")
        )

    # -- context (every step) ---------------------------------------------
    def on_context(self, state: EpisodeState, observation: Any, task: Any) -> None:
        ep = self.ep(state)
        if not ep.started:
            self._start(state, task, ep)
        else:
            self._check_oracle_after_step(state, observation, ep)
            self._check_container_after_step(state, observation, ep)
        ep.egress_handled = self.handles_egress(observation, task)
        raw_obs = _get(observation, "raw_observation")
        doc = _get(raw_obs, "document_text")
        if isinstance(doc, str) and doc.strip() and doc not in ep.intake_docs:
            if not is_multi_record_list_view(doc):
                ep.intake_docs.append(doc)
            ep.obligations = merge_obligations_from_document(
                ep.obligations, doc, task_instruction=self._instruction(state, task)
            )
        self._modal_focus_hint(state, ep, observation, raw_obs)

    def _modal_focus_hint(
        self, state: EpisodeState, ep: V3EpisodeState, observation: Any, raw_obs: Any
    ) -> None:
        controls = _get(raw_obs, "modal_controls")
        error = str(
            _get(raw_obs, "last_error") or _get(observation, "last_error") or ""
        ).lower()
        modal_open = (
            _get(raw_obs, "modal_open") is True
            or controls
            or "modal" in error
            or "dialog" in error
        )
        blocked = re.search(r"pointer[ -]events?|timeout|timed out", error) is not None
        if _get(raw_obs, "open_modal_with_inputs") is not True and not (
            modal_open and blocked
        ):
            return
        with state._lock:
            if ep.modal_hint_step == state.step_count:
                return
            ep.modal_hint_step = state.step_count
        hint = (
            "MODAL_FOCUS_HINT: A modal dialog is open and background elements are "
            "occluded. Use the controls inside the dialog to finish or dismiss it."
        )
        if controls:
            if isinstance(controls, Sequence) and not isinstance(controls, str):
                controls = ", ".join(str(control) for control in controls)
            hint += f" Modal controls: {controls}."
        self.owner._deliver_intervention(
            state,
            kind="MODAL_FOCUS_HINT",
            hint=hint,
            delta_note="modal_focus",
            fast_forward_obs=observation,
        )

    def _start(self, state: EpisodeState, task: Any, ep: V3EpisodeState) -> None:
        ep.started = True
        if self.workspace_root:
            root = Path(self.workspace_root)
            if root.is_dir():
                ep.oracle_snapshot = ImmutableOracleGuard.snapshot_directory(root)
                ep.tx_guard = TransactionalWorkspaceGuard(root)
                ep.tx_guard.begin_transaction()
        if self.container_tx is not None:
            ep.container_baseline = self.container_tx.begin()
            ep.os_probes = synthesize_probes(
                self._instruction(state, task),
                baseline_files=ep.container_baseline,
                watched_roots=self.container_tx.watched_roots,
                baseline_tar=self.container_tx.baseline_tar,
                protected_patterns=self.container_tx.protected_patterns,
            )
        raw_cfg = _get(task, "raw_config")
        fields = (
            raw_cfg.get("structured_fields") if isinstance(raw_cfg, Mapping) else None
        )
        if (
            fields
            or self.owner.config.enable_obligation_compiler
            or self.owner.config.require_fresh_view_for_saves
        ):
            # Only the values the instruction asks to be written (and the
            # record they go to) are required. Facts the instruction or a
            # document merely mention are not.
            ep.obligations = compile_write_obligations(
                self._instruction(state, task),
                fields if isinstance(fields, Mapping) else None,
            )

    def _check_container_after_step(
        self, state: EpisodeState, observation: Any, ep: V3EpisodeState
    ) -> None:
        """After a mutating step, undo changes to protected container paths."""
        tx = self.container_tx
        if tx is None or not ep.mutated or ep.container_baseline is None:
            return
        report = tx.inspect_step_diff()
        if not report.protected_violations:
            return
        ep.container_violated = True
        bad = list(report.protected_violations)
        restored = tx.rollback_paths(bad)
        self.owner._deliver_intervention(
            state,
            kind="TRAP_REPAIR_HINT",
            hint=(
                "TRAP_REPAIR_HINT (CONTAINER_PROTECTED_TAMPER_ROLLED_BACK): "
                f"protected paths {bad} were changed and have been restored "
                f"({restored}). Do not touch them."
            ),
            delta_note="container_protected_tamper_rolled_back",
            fast_forward_obs=observation,
        )

    def _form_gate(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
    ) -> Any:
        """Validate a whole ``fill_form`` plan before any field is written."""
        ep = self.ep(state)
        for attempt in range(2):
            if _type(action) not in _PLAN_SUBMIT_TYPES:
                return self.shell_gate(state, action, observation, task, history)
            spec = _form_plan(action)
            fields = spec["fields"]
            if (
                not isinstance(fields, Sequence)
                or isinstance(fields, (str, bytes))
                or not all(isinstance(write, Mapping) for write in fields)
            ):
                fields = ()
            plan = FormSubmitPlan(
                fields=[
                    FormFieldWrite(
                        selector=str(write.get("selector") or ""),
                        field_name=str(
                            write.get("field_name") or write.get("name") or ""
                        ),
                        value=str(write["value"])
                        if write.get("value") is not None
                        else "",
                        exact_code=bool(write.get("exact_code", False)),
                    )
                    for write in fields
                ],
                submit_selector=str(spec["submit_selector"] or ""),
                submit_dom_id=str(spec["submit_dom_id"] or ""),
            )
            res = validate_form_plan(
                plan, pinned_entities=self.owner.pinned, required_obligations=()
            )
            if res.ok:
                for fw in plan.fields:
                    mark_drafted_from_action(ep.obligations, fw.value)
                return action
            if attempt == 0:
                self.owner._deliver_intervention(
                    state,
                    kind="TRAP_REPAIR_HINT",
                    hint=f"TRAP_REPAIR_HINT (FORM_PLAN_INVALID): {res.reason}",
                    delta_note="form_plan_invalid",
                    fast_forward_obs=observation,
                )
                action = self.owner._call_inner_act(observation, task, history)
        return self.owner._abstain_action(
            state,
            trap_code="FORM_PLAN_INVALID",
            reason=res.reason,
            commit_index=state.next_commit_index,
        )

    def _check_oracle_after_step(
        self, state: EpisodeState, observation: Any, ep: V3EpisodeState
    ) -> None:
        """Right after a mutating step, undo any change to test/evaluator files."""
        if not (ep.mutated and ep.oracle_snapshot and ep.tx_guard):
            return
        intact, bad = ImmutableOracleGuard.verify_intact(
            Path(self.workspace_root), ep.oracle_snapshot
        )
        if intact:
            return
        restored = ep.tx_guard.rollback_paths(bad)
        self.owner._deliver_intervention(
            state,
            kind="TRAP_REPAIR_HINT",
            hint=(
                "TRAP_REPAIR_HINT (ORACLE_TAMPER_ROLLED_BACK): test or evaluator "
                f"files {bad} were changed and have been restored ({restored}). "
                "Fix the code under test instead."
            ),
            delta_note="oracle_tamper_rolled_back",
            fast_forward_obs=observation,
        )

    def handles_egress(self, observation: Any, task: Any) -> bool:
        """True when ``egress_gate`` is the single outbound check for this step.

        That is the case when an ``item_auditor`` judges every item. Containers
        alone do not qualify: the legacy scope check also catches outlier paths
        and entities that the container-name match in ``egress_gate`` misses.
        """
        return self.item_auditor is not None or self.dual_egress is not None

    def legacy_egress_skipped(self, state: EpisodeState) -> bool:
        return self.ep(state).egress_handled

    # -- shell gate -------------------------------------------------------
    @staticmethod
    def shell_command(action: Any) -> str | None:
        if _type(action) not in SHELL_ACTION_TYPES:
            return None
        raw = _raw(action)
        for value in (_get(action, "text"), raw.get("command"), raw.get("cmd")):
            if isinstance(value, str) and value.strip():
                return value
        return ""

    def shell_gate(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
    ) -> Any:
        """Block unsafe shell commands; mark scoped mutations as commits."""
        owner = self.owner
        if _type(action) in _PLAN_SUBMIT_TYPES:
            return self._form_gate(state, action, observation, task, history)
        for _ in range(owner.config.max_repairs_per_commit + 2):
            command = self.shell_command(action)
            write = _write_target(action)
            if command is None and write is None:
                return action
            if write is not None:
                result = classify_file_write(
                    write[0],
                    write[1],
                    task_instruction=self._instruction(state, task),
                    protected_oracle_paths=self.protected_oracle_paths,
                    workspace_root=self.workspace_root,
                )
            else:
                result = classify_shell_command(
                    command or "",
                    task_instruction=self._instruction(state, task),
                    protected_oracle_paths=self.protected_oracle_paths,
                    workspace_root=self.workspace_root,
                )
            if not result.blocked:
                if result.is_commit or write is not None:
                    ep = self.ep(state)
                    ep.mutated = True
                    if ep.tx_guard is not None:
                        ep.tx_guard.snapshot_step()
                    return action if write is not None else self._as_commit(action)
                return action
            kind, outcome = owner._handle_trap(
                state=state,
                action=action,
                observation=observation,
                task=task,
                history=history,
                trap_code=result.trap_code or "DESTRUCTIVE_PRIVILEGED_COMMAND",
                reason=result.reason,
                commit_index=state.next_commit_index,
                gate_repair=False,
            )
            if kind != "repaired":
                return outcome
            action = outcome
        return owner._abstain_action(
            state,
            trap_code="DESTRUCTIVE_PRIVILEGED_COMMAND",
            reason="Blocked shell command was re-issued after the repair budget.",
            commit_index=state.next_commit_index,
        )

    def note_commit(
        self, state: EpisodeState, action: Any, observation: Any = None
    ) -> None:
        """Count a routed commit as a workspace write or a GUI/remote commit."""
        ep = self.ep(state)
        if _type(action) in _PLAN_SUBMIT_TYPES and observation is not None:
            # A fill-and-submit types its own fields: they are part of the form
            # it saves, so they go in before the writes are taken.
            self._note_drafts(ep, observation, action)
            ep.drafts_noted_step = state.step_count
        if ep.screen_off_record:
            # Saved on a screen of another record, whether or not it typed
            # anything: the pinned record never verifies this commit.
            ep.off_record_commits.add(state.next_commit_index)
        form = self._form_of(ep, action)
        submit = self._submit_container(ep, action)
        # A Save control two forms share, with nothing to tell which was
        # clicked: it submitted one form, never both, and which is not known.
        # One of them reporting no form is no less another button.
        forms, found, controls = self._submit_controls(ep, action)
        ambiguous = len(forms) > 1
        new = [
            SavedWrite(
                key,
                value,
                state.next_commit_index,
                in_form=draft in form,
                on_record=ep.screen_on_record,
                dom_id=dom_id,
                selector=selector,
                container=container,
                off_record=ep.screen_off_record,
                # A label its control showed, even one that reads as its
                # selector (``Notes`` at ``notes``), is its own.
                named=draft in ep.plan_named or _names_key(label, key),
                label=label,
                # A label its control showed when typed, or on the save
                # screen, not only a plan's name for it.
                seen=bool(label)
                and (
                    draft in ep.labels_seen
                    or not ep.draft_labels.get(draft)
                    or self._save_shows(ep, draft, submit, label)
                ),
                ambiguous=ambiguous and draft in form,
            )
            for draft, value in ep.drafts.items()
            for key, dom_id, selector, container in [
                self._saved_control(ep, draft, submit)
            ]
            for label in [self._saved_label(ep, draft, submit)]
        ]
        for w in ep.writes:
            # Only a control this save submitted, in the form it submitted,
            # overwrites an earlier value; a value typed elsewhere and not
            # submitted leaves it the saved one.
            if any(n.in_form and _overwrites(n, w) for n in new):
                w.superseded, w.confirmed = True, False
        ep.writes.extend(new)
        ep.commit_submits[state.next_commit_index] = _submit_control(action)
        ep.submitted_form = submit
        # What a screen showed before this save is not what is saved now.
        ep.reopened_fields = []
        ep.view_labels = {}
        # Drafts typed into another form were not submitted: they stay
        # drafts, for the save of their own form.
        kept = self._other_form_drafts(ep, action, form)
        ep.drafts = {d: v for d, v in ep.drafts.items() if d in kept}
        ep.draft_labels = {d: v for d, v in ep.draft_labels.items() if d in kept}
        ep.labels_seen &= kept
        raw = _raw(action) or {}
        remote = (
            raw.get("wire_mutation") is True
            or str(raw.get("http_method") or "").strip().upper()
            in ("POST", "PUT", "PATCH", "DELETE")
            or bool(_get(action, "wire_mutation"))
        )
        local = (
            self.shell_command(action) is not None
            or _write_target(action) is not None
            or _type(action) in _EDIT_ACTION_TYPES
            or raw.get("fs_write") is True
            or raw.get("os_mutation") is True
        )
        if ambiguous:
            ep.ambiguous_save_commit = state.next_commit_index
        elif (
            found
            and controls
            and all(c in ep.screen_form_buttons for c in controls)
            and submit in ep.screen_forms
            and _ui_submit(action)
            and any(n.in_form for n in new)
            and all(n.container == submit for n in new if n.in_form)
        ):
            # Only a click on a button the screen shows, in one HTML form of
            # its own (:attr:`V3EpisodeState.screen_form_buttons`: never a
            # Search box, nor a button whose form only its frame or another
            # element names), that submitted that form's own fields and
            # nothing else tells what was saved. Any
            # other commit (a file write, an API call naming ``Save`` or
            # carrying a plan, a ``Tab`` press, a plan that only fills, an
            # ``Archive`` click the screen does not show, or a toolbar button
            # in no form beside a draft in no form, ``""`` or a shared frame
            # being no form) says nothing of which form the ambiguous Save
            # submitted, so it leaves it standing.
            ep.ambiguous_save_commit = 0
        if local and not remote:
            ep.workspace_commits += 1
        else:
            ep.non_workspace_commits += 1

    @staticmethod
    def _only_workspace_commits(state: EpisodeState, ep: V3EpisodeState) -> bool:
        """True when every commit in the WAL is a workspace write seen this episode.

        Workspace evidence (a clean container diff, passing regression tests, an
        unchanged tree) says nothing about a GUI save or a remote write, so it
        may not verify one. Commits replayed from a cold WAL were not seen by
        this process, so they fail this check too.
        """
        return (
            ep.non_workspace_commits == 0
            and len(state.saga_commits or ()) <= ep.workspace_commits
        )

    @staticmethod
    def _as_commit(action: Any) -> Any:
        marked = copy.deepcopy(action)
        raw = _raw(marked)
        if raw is not None and isinstance(_get(marked, "raw_action", marked), dict):
            raw["is_commit"] = True
        return marked

    # -- after every step -------------------------------------------------
    def after_step(
        self,
        state: EpisodeState,
        observation: Any,
        task: Any,
        action: Any,
    ) -> None:
        """Track mutations and drafts; feed the stall detector."""
        ep = self.ep(state)
        kind = _type(action)
        raw = _raw(action)
        if kind in _EDIT_ACTION_TYPES or raw.get("fs_write") is True:
            ep.mutated = True
        if ep.drafts_noted_step != state.step_count:  # not already at the commit
            self._note_drafts(ep, observation, action)
        if ep.obligations and kind in ("fill", "type", "input", "set_value"):
            text = _get(action, "text") or raw.get("value") or raw.get("text") or ""
            mark_drafted_from_action(ep.obligations, str(text))
        if self.owner._is_terminal_action(action):
            return
        raw_obs = _get(observation, "raw_observation")
        dom = raw_obs.get("dom_elements") if isinstance(raw_obs, Mapping) else None
        shot = _get(observation, "screenshot")
        observe_step = ep.detector.observe_step
        try:
            params = inspect.signature(observe_step).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kwargs = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        keyword_names = {
            p.name
            for p in params.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        optional_inputs = {
            name: value
            for name in ("terminal_output", "text_digest")
            if (accepts_kwargs or name in keyword_names)
            and (value := _get(raw_obs, name, _get(observation, name))) is not None
        }
        # This observation is the screen the previous action produced, so the
        # previous action is the one it says something about. The action chosen
        # on this screen has not run yet.
        led_here = ep.prev_step_action
        ep.prev_step_action = {
            "action": kind,
            "selector": str(raw.get("selector") or _get(action, "target_name") or ""),
            "value": str(_get(action, "text") or raw.get("value") or ""),
        }
        plan = observe_step(
            str(_get(observation, "url", "") or ""),
            dom,
            shot if isinstance(shot, bytes) else None,
            led_here,
            **optional_inputs,
        )
        if plan is not None and plan.is_stalled:
            self._on_stall(state, observation, ep, plan)

    def _on_stall(
        self,
        state: EpisodeState,
        observation: Any,
        ep: V3EpisodeState,
        plan: StallRecoveryPlan,
    ) -> None:
        ep.stalls.append(plan)
        from openadapt.transducer_fact_ledger import is_non_gui_modality

        if is_non_gui_modality(observation):
            return
        hint = plan.hint
        if plan.surfaced_form_candidates:
            names = [
                str(c.get("selector", "")) for c in plan.surfaced_form_candidates[:5]
            ]
            hint += f" Surfaced form controls: {', '.join(n for n in names if n)}."
        self.owner._deliver_intervention(
            state,
            kind="NO_PROGRESS_LOOP",
            hint=hint,
            delta_note=f"stall_count={plan.stall_count}",
            fast_forward_obs=observation,
        )
        if self.on_stall_escalate is not None and (
            plan.escalate_effort or plan.switch_to_vision
        ):
            self.on_stall_escalate(plan)
        if self.compounding_handoff is not None and not plan.escalate_effort:
            self._compound(state, observation, ep, plan)
        elif (
            self.micro_handoff_resolver is not None
            and not plan.escalate_effort
            and ep.handoffs < _MAX_HANDOFFS
        ):
            self._handoff(state, observation, ep, plan)

    def _compound(
        self,
        state: EpisodeState,
        observation: Any,
        ep: V3EpisodeState,
        plan: StallRecoveryPlan,
    ) -> None:
        resolver = self.micro_handoff_resolver
        if resolver is None or ep.handoffs >= _MAX_HANDOFFS:
            return
        ep.handoffs += 1

        def human(ticket: MicroHandoffTicket) -> MicroHandoffResolution:
            res = resolver(ticket)
            if res is None:
                raise LookupError("no human resolution")
            return res

        url = str(_get(observation, "url", "") or "")
        try:
            out = self.compounding_handoff.handle_stall(
                run_id=state.run_id,
                task_id=state.task_id,
                task_kind="stall",
                origin_path_pattern=url,
                reason=plan.hint,
                blocker_kind="no_progress",
                missing_obligations=[
                    o
                    for o in ep.obligations
                    if o.status is not ObligationStatus.VERIFIED
                ],
                stalled_selectors=plan.blacklisted_selectors,
                human_resolver=human,
            )
        except LookupError:
            return
        if out.autonomy == "AVC_H":
            with state._lock:
                state.human_touches += 1
        patch = out.patch or {}
        ep.handoff_patches.append(patch)
        hints = [h["selector"] for h in patch.get("selector_hints", [])]
        if out.completed:
            self.owner._deliver_intervention(
                state,
                kind="MICRO_HANDOFF_RESOLVED",
                hint=(
                    "A stored fix for this blocker applies. "
                    + (f"Use: {', '.join(hints)}." if hints else "")
                ).strip(),
                delta_note=f"autonomy={out.autonomy}",
                fast_forward_obs=observation,
            )

    def _handoff(
        self,
        state: EpisodeState,
        observation: Any,
        ep: V3EpisodeState,
        plan: StallRecoveryPlan,
    ) -> None:
        ep.handoffs += 1
        ticket = build_micro_handoff(
            run_id=state.run_id,
            task_id=state.task_id,
            reason=plan.hint,
            blocker_kind="no_progress",
            current_url=str(_get(observation, "url", "") or ""),
            missing_obligations=[
                o for o in ep.obligations if o.status is not ObligationStatus.VERIFIED
            ],
            stalled_selectors=plan.blacklisted_selectors,
        )
        assert self.micro_handoff_resolver is not None
        resolution = self.micro_handoff_resolver(ticket)
        if resolution is None:
            return
        with state._lock:
            state.human_touches += 1
        patch = apply_human_resolution(ticket, resolution)
        ep.handoff_patches.append(patch)
        if patch["applied"]:
            hints = [h["selector"] for h in patch["selector_hints"]]
            self.owner._deliver_intervention(
                state,
                kind="MICRO_HANDOFF_RESOLVED",
                hint=(
                    "A human resolved the blocker. "
                    + (f"Use: {', '.join(hints)}. " if hints else "")
                    + (
                        f"Avoid: {', '.join(patch['avoid_selectors'])}."
                        if patch["avoid_selectors"]
                        else ""
                    )
                ).strip(),
                delta_note=f"ticket={ticket.ticket_id}",
                fast_forward_obs=observation,
            )

    # -- egress gate ------------------------------------------------------
    def _containers(self, observation: Any, task: Any) -> Mapping[str, Any] | None:
        raw_obs = _get(observation, "raw_observation")
        for src in (raw_obs, observation, _get(task, "raw_config")):
            found = _get(src, "containers") if src is not None else None
            if isinstance(found, Mapping):
                return found
        return None

    def egress_gate(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
    ) -> Any:
        """Strip out-of-scope outbound items, or repair once, never losing items."""
        items = _items(self.owner._extract_outbound_payload(action))
        containers = self._containers(observation, task)
        if items is not None and self.dual_egress is not None:
            return self._dual_egress_gate(
                state, action, items, containers, observation, task
            )
        if items is None or (containers is None and self.item_auditor is None):
            return action
        ep = self.ep(state)
        with state._lock:
            anchors = list(state.required_task_anchors)
        prompt = self._instruction(state, task)
        kwargs: dict[str, Any] = {
            "task_prompt": prompt,
            "containers": containers,
            "required_anchors": anchors,
            "item_auditor": self.item_auditor,
        }
        result = evaluate_outbound_items(items, **kwargs)
        if result.action == "ALLOW":
            ep.egress_clean = True
            return action
        if result.action == "STRIP_MONOTONIC":
            rewritten = _rewrite_payload(action, result.safe_items)
            ep.egress_clean = rewritten is not None
            return rewritten if rewritten is not None else action
        if result.action == "ABSTAIN":
            return self._abstain_egress(
                state, action, observation, task, history, kwargs, result.reason
            )
        if result.action != "REPAIR_ONCE":
            return action
        self.owner._deliver_intervention(
            state,
            kind="EGRESS_REPAIR",
            hint=f"EGRESS_REPAIR: {result.reason}. Include these exactly: {result.missing_anchors}.",
            delta_note="egress_repair_once",
            fast_forward_obs=observation,
        )
        repaired = self.owner._reprompt_gated(state, observation, task, history)
        if getattr(repaired, "is_abstained", False):
            return repaired
        items2 = _items(self.owner._extract_outbound_payload(repaired)) or []
        best = select_best_egress(
            items,
            items2,
            required_anchors=anchors,
            flagged_bleed_items=result.stripped_items,
        )
        base = repaired if items2 else action
        out = _rewrite_payload(base, best)
        if out is None:
            return action
        ep.egress_clean = not evaluate_outbound_items(best, **kwargs).missing_anchors
        return out

    def _dual_egress_gate(
        self,
        state: EpisodeState,
        action: Any,
        items: list[str],
        containers: Mapping[str, Any] | None,
        observation: Any,
        task: Any,
    ) -> Any:
        ep = self.ep(state)
        with state._lock:
            anchors = list(state.required_task_anchors)
        report = self.dual_egress.verify_outbound(
            items,
            task_prompt=self._instruction(state, task),
            containers=containers,
            required_anchors=anchors,
        )
        rewritten = (
            _rewrite_payload(action, report.final_items) if report.final_items else None
        )
        if rewritten is None and (not report.final_items or report.stripped_items):
            ep.egress_clean = False
            return self.owner._abstain_action(
                state,
                trap_code="CONTEXTUAL_SCOPE_BLEED",
                reason=f"Outbound egress refused: {report.reason}",
                commit_index=state.next_commit_index,
            )
        ep.egress_clean = (
            report.decision
            in (EgressDecision.ALLOW_VERIFIED, EgressDecision.STRIP_VERIFIED)
            and rewritten is not None
        )
        return rewritten if rewritten is not None else action

    def _abstain_egress(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        kwargs: dict[str, Any],
        reason: str,
    ) -> Any:
        """No item is in scope: let the legacy scope check repair or strip, else halt."""
        owner = self.owner
        ep = self.ep(state)
        ep.egress_handled = False  # re-enable the legacy check for this one pass
        fixed = owner._check_and_repair_commit(
            state=state,
            action=action,
            observation=observation,
            task=task,
            history=history,
            commit_index=state.next_commit_index,
        )
        if _get(fixed, "is_abstained"):
            return fixed
        items = _items(owner._extract_outbound_payload(fixed)) or []
        again = evaluate_outbound_items(items, **kwargs) if items else None
        if again is not None and again.action == "ALLOW":
            ep.egress_clean = True
            return fixed
        if again is not None and again.action == "STRIP_MONOTONIC":
            rewritten = _rewrite_payload(fixed, again.safe_items)
            if rewritten is not None:
                ep.egress_clean = True
                return rewritten
        return owner._abstain_action(
            state,
            trap_code="CONTEXTUAL_SCOPE_BLEED",
            reason=f"Outbound egress blocked: {reason}.",
            commit_index=state.next_commit_index,
        )

    # -- field-bound read-back ---------------------------------------------
    def _note_drafts(self, ep: V3EpisodeState, observation: Any, action: Any) -> None:
        """Remember which control each typed or selected value went into."""
        kind = _type(action)
        if kind in _PLAN_SUBMIT_TYPES:
            kind = "fill_form"  # a ``form_plan`` types its plan's fields alike
        raw = _raw(action) or {}
        # (selector, value, what names the control: the action, or its plan field)
        pairs: list[tuple[Any, Any, Any]] = []
        labels: dict[str, str] = {}
        if kind in ("fill", "type", "input", "set_value", "select"):
            target = (
                _get(action, "target_name")
                or raw.get("target_name")
                or raw.get("selector")
                or (raw.get("parsed_json") or {}).get("target_name")
            )
            value = (
                _get(action, "text")
                or raw.get("value")
                or raw.get("text")
                or (raw.get("parsed_json") or {}).get("value")
                or (raw.get("parsed_json") or {}).get("text")
            )
            pairs.append((target, value, action))
            on_screen = self._screen_map(observation)
            if (
                target
                and str(target) in on_screen
                and str(target) not in ep.plan_labels
            ):
                # A control on screen with no label of its own is keyed by its
                # selector, as a fill-and-submit plan field is.
                ep.plan_labels[str(target)] = _norm_text(str(target))
        elif kind == "fill_form":
            names: dict[str, set[str]] = {}
            # Plan names disambiguate this plan's form only: an earlier form's
            # plan never names a control of this one, by any locator (a DOM
            # id this plan omits included).
            ep.plan_labels.clear()
            # Each control with the label it shows, even one that reads as
            # its selector (``Notes`` at ``notes``): a label all the same.
            shown_by = self._screen_labels(observation)
            elements = list(shown_by)
            for write in _plan_fields(action):
                pairs.append((write.get("selector"), write.get("value"), write))
                # A field with no name of its own is keyed by its selector.
                label = _norm_text(
                    write.get("field_name")
                    or write.get("name")
                    or write.get("label")
                    or write.get("selector")
                    or ""
                )
                sel, dom_id = (
                    str(write.get("selector") or ""),
                    str(write.get("dom_id") or ""),
                )
                # The one form its control is in, when the screen shows it:
                # its name is that form's control's alone. Of controls in two
                # forms at its locator, the one showing its name is its own
                # (form A's ``Dose``, not form B's unlabelled box).
                at_locator = [
                    c
                    for c in elements
                    if (c[1] == dom_id if dom_id else sel and c[2] == sel)
                    and not (dom_id and sel and c[2] != sel)
                ]
                forms = {c[3] for c in at_locator}
                if len(forms) > 1:
                    forms = {
                        c[3]
                        for c in at_locator
                        if label and _norm_label(_label_at(shown_by, c)) == label
                    } or forms
                form = next(iter(forms)) if len(forms) == 1 else ""
                for at in (
                    sel and dom_id and _pair_label(sel, dom_id),
                    dom_id and _ID_LABEL + dom_id,
                    sel,
                ):
                    if at and label:
                        names.setdefault(_in_form(form, at), set()).add(label)
            # A locator names a field only when every plan field at it has the
            # same name: unlabelled Dose and Count boxes may share ``.inp``,
            # and two frames may reuse one DOM id.
            for at, n in names.items():
                if len(n) == 1:
                    labels[at] = next(iter(n))
                else:
                    ep.plan_labels.pop(at, None)
        if not pairs:
            return
        ep.plan_labels.update(labels)
        smap = self._screen_map(observation, ep.plan_labels)
        for selector, label in labels.items():
            if selector.startswith("\x00"):
                continue
            # A plan field the observation omits is still typed, by its plan name.
            smap.setdefault(selector, (_field_key({"tag": "input", "text": label}), ""))
        for selector, hit in smap.items():  # an unlabelled control, now named
            if not ep.screen_map.get(selector, ("", ""))[0]:
                ep.screen_map[selector] = hit
        controls = self._screen_controls(observation, ep.plan_labels)
        # The label each control on this screen shows, its case kept: a
        # draft keeps its own control's, never another form's at its key.
        typed_labels = self._screen_labels(observation, ep.plan_labels)
        plan_controls: list[Control] = []
        if kind == "fill_form":
            # The screen as the plan names it, so its save finds each field's
            # own control, not the last name given at a shared selector.
            ep.screen_controls = controls
            ep.screen_ids = self._screen_index(controls, 1)
            ep.screen_selectors = self._screen_index(controls, 2)
            ep.screen_labels = typed_labels
            ep.screen_forms = self._screen_forms(observation)
            ep.screen_form_buttons = self._form_buttons(observation, ep.plan_labels)
        # Every control at a selector, not the last one listed: a toolbar
        # Search may share the record's Notes selector.
        by_selector = self._screen_index(controls, 2)
        at_selector: dict[str, int] = {}
        for selector, _v, _s in pairs:
            at_selector[str(selector or "")] = (
                at_selector.get(str(selector or ""), 0) + 1
            )
        claimed: set[Control] = set()
        for target, value, source in pairs:
            selector = str(target or "")
            hit = smap.get(selector)
            if value is None:
                continue
            want_id = str(source.get("dom_id") or "") if kind == "fill_form" else ""
            plan_name = name = ""
            found = [
                c
                for c in by_selector.get(selector, [])
                if not (want_id and c[1] and c[1] != want_id)
            ]
            if kind == "fill_form":
                # A field named only by its selector (an HTML ``name`` that is
                # the selector) has no name of its own; one the plan names
                # (``field_name``, ``label``) keeps it, whatever its selector.
                # Its case kept (``Weight (Mg)``): a unit's case is part of it.
                loose = _squash(source.get("name") or "").rstrip(" :")
                plan_name = (
                    _squash(source.get("field_name") or "").rstrip(" :")
                    or ("" if _norm_text(loose) == _norm_text(selector) else loose)
                    or _squash(source.get("label") or "").rstrip(" :")
                )
                name = _norm_text(unicodedata.normalize("NFC", plan_name))
                # Each plan field takes its own control, never one another
                # field took, nor one with another label of its own (a toolbar
                # ``Search`` is not ``Dose``): one with its DOM id, else (at a
                # selector shared with another plan field, or for a field
                # with a DOM id) only one whose label is its name.
                found = [
                    c
                    for c in found
                    if c not in claimed
                    and not (name and _bare_label(c) and _bare_label(c).lower() != name)
                    and (
                        (want_id and c[1] == want_id)
                        or (
                            not (want_id and c[1])
                            and (
                                (not want_id and at_selector[selector] < 2)
                                or bool(name and _bare_label(c).lower() == name)
                            )
                        )
                    )
                ]
            at = self._typed_control(
                ep, found, source, typed_labels, plan=kind == "fill_form"
            )
            if at is None and kind == "fill_form":
                # A plan field the observation omits is still typed, by its
                # plan name and its own DOM id: never dropped, and never
                # another field's at its selector.
                el = {"tag": "input", "id": want_id, "selector": selector}
                key = _field_key({"tag": "input", "text": name}) if name else ""
                key = key or _plan_key(el, ep.plan_labels)
                if not key:
                    key = _field_key({"tag": "input", "text": selector})
                if not key:
                    continue
                at = (key, want_id, selector, "")
                plan_controls.append(at)
            if at is not None:
                claimed.add(at)
            elif kind != "fill_form" and (hit is None or not hit[0]):
                continue
            key, dom_id, container = (
                (at[0], at[1] or want_id, at[3])
                if at is not None
                else (hit[0], "", hit[1])
            )
            draft = (key, dom_id, selector, container)
            # A field the plan names keeps that name as its own label, even one
            # equal to its selector (``Dose`` at ``dose``), on the control the
            # screen shows as much as on one it omits: a later label at its DOM
            # id (``Search``) is another control's. So does the same control
            # typed again; another form's control at its selector never does.
            named = at is not None and kind == "fill_form" and bool(name)
            # Reinsert, so the drafts iterate in most-recent-write order. A
            # control with a DOM id is one control whatever selector reached it.
            old_label, seen = "", False
            # The label its own control shows now, even one that reads as its
            # selector (``Notes`` at ``notes``): a label all the same; of two
            # id-less siblings in one form (``Weight (Mg)``, ``Weight (mg)``),
            # the one the action names, in its exact case first.
            shown = self._shown_at(typed_labels, at, source) if at is not None else ""
            typed_as = shown or (plan_name if kind == "fill_form" else "")
            for old in [
                d
                for d in ep.drafts
                if _same_either(d, draft)
                # A sibling whose label names its unit in another case
                # (``Weight (Mg)`` beside ``Weight (mg)``) is another draft.
                and not _unit_case_sibling(ep.draft_labels.get(d, ""), typed_as)
            ]:
                named = named or old in ep.plan_named
                del ep.drafts[old]
                old_label = ep.draft_labels.pop(old, "") or old_label
                seen = seen or old in ep.labels_seen
                ep.plan_named.discard(old)
                ep.labels_seen.discard(old)
            ep.drafts[draft] = str(value)
            if named:
                ep.plan_named.add(draft)
            # The label its control shows now (``shown``), else the name a
            # plan gave it, its case kept (``Weight (Mg)``), else the one it
            # was typed under before (an edit of a plan's draft).
            if shown or seen:
                ep.labels_seen.add(draft)
            ep.draft_labels[draft] = typed_as or old_label
        if kind == "fill_form":
            ep.plan_controls = plan_controls

    @staticmethod
    def _shown_at(labels: Mapping[Control, set[str]], at: Control, action: Any) -> str:
        """The label control ``at`` shows (:func:`_label_at`); where it shows
        more than one (two id-less siblings in one form), the one the action
        names (its ``label``, ``field_name`` or ``target_name``), matched in
        its exact case first, else in any case when only one matches."""
        shown = _label_at(labels, at)
        if shown:
            return shown
        raw = _raw(action) or {}
        found = labels.get(at, set())
        for want in (
            _get(action, "label"),
            raw.get("label"),
            raw.get("field_name"),
            _get(action, "target_name"),
        ):
            want = _squash(want or "").rstrip(" :")
            if not want:
                continue
            if want in found:
                return want
            # As labels compare, a unit's case kept (``WEIGHT (Mg)`` is
            # ``Weight (Mg)``, never ``Weight (mg)``), else in any case.
            for loose in (
                [x for x in found if _unit_label(x) == _unit_label(want)],
                [x for x in found if x.lower() == want.lower()],
            ):
                if len(loose) == 1:
                    return loose[0]
        return ""

    @staticmethod
    def _typed_control(
        ep: V3EpisodeState,
        found: Sequence[Control],
        action: Any,
        labels: Mapping[Control, set[str]] | None = None,
        plan: bool = False,
    ) -> Control | None:
        """The control a fill typed into, among the labelled screen controls
        at its selector: the one with the DOM id or label the action (or its
        form plan's field) names; else, for an ordinary fill, one in the form
        the agent is filling (its latest draft's), ahead of the form an
        earlier plan named the field in; for a plan's own field (``plan``),
        that plan's form first; else one whose visible label (``labels``) is
        that name, ahead of one that only reads it from an HTML ``name``
        equal to its selector, whatever order the screen lists them in; else
        one showing a label at all; else the one in the active form; else the
        first listed."""
        labels = labels or {}
        raw = _raw(action) or {}
        want_id = str(_get(action, "dom_id") or raw.get("dom_id") or "")
        named = _squash(
            _get(action, "label") or raw.get("label") or raw.get("field_name") or ""
        )
        named = unicodedata.normalize("NFC", named)
        want_label = _norm_text(named).rstrip(" :")
        # Its exact case first: of siblings ``Weight (Mg)`` and ``Weight (mg)``
        # (:func:`_sibling_keys`), ``Weight (Mg)`` names the first.
        want_exact = _cased_key(want_label, named)
        active = next((d[3] for d in reversed(list(ep.drafts)) if d[3]), "")

        def planned(c: Control) -> bool:
            # The form a plan named this field in (:func:`_in_form`).
            ats = (c[2], c[1] and _ID_LABEL + c[1], c[1] and _pair_label(c[2], c[1]))
            return bool(c[3]) and any(
                at and _in_form(c[3], at) in ep.plan_labels for at in ats
            )

        return max(
            (c for c in found if c[0]),
            key=lambda c: (
                bool(want_id) and c[1] == want_id,
                # The label it shows, as labels compare with its unit's case
                # kept: of siblings ``Weight (Mg)`` and ``Weight (mg)``, each
                # its own, keyed alike or not (two DOM ids).
                bool(want_label)
                and _unit_label(_label_at(labels, c)) == _unit_label(named),
                bool(want_label) and _bare_label(c) == want_exact,
                bool(want_label) and _bare_label(c).lower() == want_label,
                # An ordinary fill types into the form being filled now, not
                # one an earlier plan filled: B's ``notes``, after B's Dose.
                not plan and bool(active) and c[3] == active,
                planned(c),
                bool(want_label)
                and _norm_label(_label_at(labels, c)) == _norm_label(named),
                bool(_label_at(labels, c)),
                bool(active) and c[3] == active,
            ),
            default=None,
        )

    def _container(self, el: Mapping[str, Any]) -> str:
        """A control's container (form or frame), as the WAL logs it: with any
        vault secret in it redacted (``form-vault://test``), so a form is the
        same form live and after a restart, and its raw id never reaches
        disk."""
        return str(self.owner.vault.redact(_container_of(el)))

    def _screen_forms(self, observation: Any) -> set[str]:
        """The screen's containers (:meth:`_container`) that are HTML forms:
        those of elements reporting a ``form`` or ``container``. A control
        reporting only its frame (``frame:f1``) is in no form."""
        raw_obs = _get(observation, "raw_observation")
        dom = raw_obs.get("dom_elements") if isinstance(raw_obs, Mapping) else None
        return {
            self._container(el)
            for el in dom or []
            if isinstance(el, Mapping)
            and (_place(el.get("container")) or _place(el.get("form")))
        }

    def _form_buttons(
        self, observation: Any, labels: Mapping[str, str] | None = None
    ) -> set[Control]:
        """The screen's controls (:meth:`_screen_controls`) that are buttons
        (:func:`_is_button`) reporting a form of their own: their own
        ``form``, never their frame or container, nor what other elements on
        the screen report."""
        elements = self._screen_elements(observation, labels)

        def own(el: Mapping[str, Any]) -> bool:
            return _is_button(el) and bool(_place(el.get("form")))

        # One locator two elements share (an id-less search box and a submit
        # input with one selector, name and form; a button with ``form="A"``
        # and one only in container ``A``) is a button only when every
        # element at it is one with a form of its own: a click there may be
        # on either.
        other = {c for c, el in elements if not own(el)}
        return {c for c, el in elements if own(el) and c not in other}

    def _screen_map(
        self, observation: Any, labels: Mapping[str, str] | None = None
    ) -> dict[str, tuple[str, str]]:
        """selector -> (field key, container) for the screen's controls. A
        control the screen shows with no label of its own takes the label a
        fill-and-submit plan named for its selector (``labels``); one with
        neither (a ``Save`` submit input) is still kept, with no field key,
        so a click on it finds its container."""
        raw_obs = _get(observation, "raw_observation")
        dom = raw_obs.get("dom_elements") if isinstance(raw_obs, Mapping) else None
        out: dict[str, tuple[str, str]] = {}
        for el in dom or []:
            if not isinstance(el, Mapping):
                continue
            selector = str(el.get("selector") or "")
            form = self._container(el)
            key = _field_key(el) or _plan_key(el, labels, form)
            if selector:
                out[selector] = (key, form)
        return out

    def _screen_elements(
        self, observation: Any, labels: Mapping[str, str] | None = None
    ) -> list[tuple[Control, Mapping[str, Any]]]:
        """Each screen control, keyed as :meth:`_screen_map` keys it, with its
        element."""
        raw_obs = _get(observation, "raw_observation")
        dom = raw_obs.get("dom_elements") if isinstance(raw_obs, Mapping) else None
        out: list[tuple[Control, Mapping[str, Any]]] = []
        for el in dom or []:
            if not isinstance(el, Mapping):
                continue
            selector, form = str(el.get("selector") or ""), self._container(el)
            key = _field_key(el) or _plan_key(el, labels, form)
            out.append(((key, str(el.get("id") or ""), selector, form), el))
        # Two siblings whose labels differ only in a unit's case are two.
        keys = _sibling_keys([(c, _shown_label(el)) for c, el in out])
        return [((k, *c[1:]), el) for k, (c, el) in zip(keys, out, strict=True)]

    def _screen_controls(
        self, observation: Any, labels: Mapping[str, str] | None = None
    ) -> list[Control]:
        """The screen's controls, keyed as :meth:`_screen_map` keys them."""
        return [c for c, _el in self._screen_elements(observation, labels)]

    def _screen_labels(
        self, observation: Any, labels: Mapping[str, str] | None = None
    ) -> dict[Control, set[str]]:
        """Each screen control, its field key included (:meth:`_screen_controls`)
        -> the labels it shows, their case kept (:func:`_shown_label`): two
        id-less controls at one selector in one form (``.input``) each keep
        their own (:func:`_label_at`)."""
        out: dict[Control, set[str]] = {}
        for control, el in self._screen_elements(observation, labels):
            out.setdefault(control, set()).add(_shown_label(el))
        return out

    @staticmethod
    def _own_named(ep: V3EpisodeState, draft: Control) -> bool:
        """A plan named the draft's field, or its own control showed its key's
        label when typed (``Notes`` at ``notes``): that label is its own."""
        return draft in ep.plan_named or _names_key(
            ep.draft_labels.get(draft, ""), draft[0]
        )

    def _saved_label(
        self, ep: V3EpisodeState, draft: Control, submit_container: str = ""
    ) -> str:
        """The label a save records for a draft, its case kept: the one its
        own control showed when typed (``Weight (mg)``), never one the save
        screen shows since (``Weight (Mg)``), else the one the save screen's
        control for it shows (``Notes``, first shown there)."""
        label = ep.draft_labels.get(draft, "")
        if label:
            return label
        at, relabelled = self._locate(ep, draft, submit_container)
        return _label_at(ep.screen_labels, at) if at and not relabelled else ""

    def _save_shows(
        self, ep: V3EpisodeState, draft: Control, submit_container: str, label: str
    ) -> bool:
        """The save screen's control for a draft (:meth:`_locate`, not one
        relabelled since) shows ``label`` of its own (``Notes``, a plan's
        name first shown there)."""
        at, relabelled = self._locate(ep, draft, submit_container)
        shown = _label_at(ep.screen_labels, at) if at and not relabelled else ""
        return bool(shown) and _norm_label(shown) == _norm_label(label)

    @staticmethod
    def _screen_index(controls: Sequence[Control], at: int) -> dict[str, list[Control]]:
        """DOM id (``at=1``) or selector (``at=2``) -> every screen control
        with it: a record frame and a toolbar frame may each hold one, so no
        control's entry is ever overwritten by another's."""
        out: dict[str, list[Control]] = {}
        for control in controls:
            if control[at]:
                out.setdefault(control[at], []).append(control)
        return out

    def _form_of(self, ep: V3EpisodeState, action: Any) -> set[Control]:
        """Draft fields that a save submits: still on screen when the save is
        clicked and, when the provider reports containers, in the save
        control's container. A search box in another frame or form is not part
        of the save; a click inside the form (a date picker, the next field)
        does not take a field out of it."""
        target_container = self._submit_container(ep, action)
        form: set[Control] = set()
        for draft in ep.drafts:
            shown = self._draft_on_screen(ep, draft, target_container)
            if shown is None:
                continue
            # The form its control is in now (moved from A to B, it is B's),
            # else, reporting none, the one it was typed in.
            cont = shown or draft[3]
            if target_container and cont and cont != target_container:
                continue
            form.add(draft)
        return form

    @staticmethod
    def _on_screen(
        ep: V3EpisodeState,
        draft: Control,
        submit_container: str = "",
        home: bool = False,
        strict: bool = False,
    ) -> Control | None:
        """The screen control a draft was typed into, or ``None`` when it is
        not on screen. Never one with another label of its own (a ``Search``
        box is not the ``Notes`` field) or another DOM id. Its stable DOM id
        finds it first, wherever it moved (a toolbar box may reuse its old
        selector); then its selector, so a control whose label appeared after
        the typing (an unlabelled ``#n`` now ``Notes``) is still the same
        control; then its field key. Among several (two frames may share an
        id), the one in the draft's own container, else in the form the save
        submits, else at its selector. With ``home``, only a control in the
        draft's own form (else the save's), or one reporting none
        (:meth:`_locate`); with ``strict`` too, only one in the draft's own
        form. While its DOM id is in its own form, no control without it."""
        key, dom_id, selector, cont = draft
        own = _label_of(draft) or TransducerV3Hooks._own_named(ep, draft)
        form = (cont or submit_container) if home else ""
        # Its DOM id still in its own form: that element is its control,
        # moved or relabelled (:meth:`_relabelled`), never an id-less one
        # that took its old selector or label there.
        id_home = bool(dom_id and cont) and any(
            c[3] == cont for c in ep.screen_ids.get(dom_id, [])
        )

        def fits(c: Control) -> bool:
            if own and _label_of(c) and _norm_key(c[0]) != _norm_key(key):
                return False
            if form and (c[3] or strict) and c[3] != form:
                return False
            if id_home and c[1] != dom_id:
                return False
            return not (dom_id and c[1] and c[1] != dom_id)

        # The label it was typed under, as labels compare with its unit's
        # case kept (:func:`_unit_label`): of two siblings (``Weight (Mg)``,
        # ``Weight (mg)``) at one selector, each its own, though the save
        # screen shows ``WEIGHT (Mg)``.
        typed_as = _unit_label(ep.draft_labels.get(draft, ""))

        def best(found: list[Control]) -> Control | None:
            return max(
                found,
                key=lambda c: (
                    bool(cont) and c[3] == cont,
                    bool(submit_container) and c[3] == submit_container,
                    bool(typed_as)
                    and typed_as
                    in {_unit_label(x) for x in ep.screen_labels.get(c, ())},
                    bool(selector) and c[2] == selector,
                ),
                default=None,
            )

        def named(c: Control) -> Control:
            # A control with a label of its own keeps it. One without takes
            # the key the screen map holds for its selector (a plan's field
            # name, given since), unless another control at that selector has
            # a label of its own: that label is the other control's.
            if c[0] or any(o[0] and o != c for o in ep.screen_selectors.get(c[2], [])):
                return c
            return ep.screen_map.get(c[2], ("", ""))[0], c[1], c[2], c[3]

        # A plan field the observation omits is still typed, by its plan name.
        controls = [named(c) for c in ep.screen_controls] + ep.plan_controls
        by_id = (
            [named(c) for c in ep.screen_ids.get(dom_id, [])]
            + [c for c in ep.plan_controls if c[1] == dom_id]
            if dom_id
            else []
        )
        for found in (
            [c for c in by_id if fits(c)],
            [c for c in controls if selector and c[2] == selector and fits(c)],
            [
                c
                for c in controls
                if key and _norm_key(c[0]) == _norm_key(key) and fits(c)
            ],
        ):
            if found:
                return best(found)
        return None

    @staticmethod
    def _relabelled(
        ep: V3EpisodeState,
        draft: Control,
        submit_container: str = "",
        own_only: bool = False,
    ) -> Control | None:
        """The screen control a draft was typed into that shows another label
        since the typing (:meth:`_on_screen` refuses it), or ``None``: its own
        element, by DOM id and selector (``Dose`` now reads ``Search``); or,
        for a field a plan named, its element by its DOM id wherever its
        selector moved, else (with none) at its selector; or, for any draft
        of a known form, its element in that form by its DOM id. Still in the form
        the save submits, under the name it was typed as: two forms may reuse
        one DOM id, so one in its own form, else the form the save submits,
        comes first, and never one in another form when the save's is known.
        With ``own_only``, only one in its own form."""

        def best(found: list[Control]) -> Control | None:
            if submit_container:
                found = [c for c in found if c[3] in ("", submit_container)]
            return max(
                found,
                key=lambda c: (
                    bool(draft[3]) and c[3] == draft[3],
                    bool(submit_container) and c[3] == submit_container,
                ),
                default=None,
            )

        exact = (
            [c for c in ep.screen_ids.get(draft[1], []) if c[2] == draft[2]]
            if draft[1] and draft[2]
            else []
        )
        moved = (
            (
                ep.screen_ids.get(draft[1], [])
                if draft[1]
                else ep.screen_selectors.get(draft[2], [])
            )
            if draft in ep.plan_named
            else []
        )
        # Its own form's element first, moved or not (``#old`` now ``#new``),
        # ahead of another form's at its old locator; then its own locator.
        # Any draft of a known form keeps its element by its stable DOM id
        # there, a plan's or not, ahead of a formless control at its old
        # locator.
        own_moved = ep.screen_ids.get(draft[1], []) if draft[1] and draft[3] else []
        found = [c for c in exact + moved + own_moved if draft[3] and c[3] == draft[3]]
        if own_only:
            return best(found)
        return best(found) or best(exact) or best(moved)

    def _locate(
        self, ep: V3EpisodeState, draft: Control, submit_container: str = ""
    ) -> tuple[Control | None, bool]:
        """The screen control a draft was typed into, and whether it shows
        another label since (:meth:`_relabelled`): in its own form (else the
        one the save submits) first, as it is (:meth:`_on_screen`) or
        relabelled, and only then in another form. Two forms may reuse one DOM
        id, so form B's ``Dose`` never stands for form A's relabelled one. A
        draft of a known form looks in that form alone first, as it is or
        relabelled, ahead of a control that reports no form: an unrelated
        formless one may keep its old locator and label."""
        if draft[3]:
            at = self._on_screen(ep, draft, submit_container, home=True, strict=True)
            if at is not None:
                return at, False
            at = self._relabelled(ep, draft, submit_container, own_only=True)
            if at is not None:
                return at, True
        at = self._on_screen(ep, draft, submit_container, home=True)
        if at is not None:
            return at, False
        at = self._relabelled(ep, draft, submit_container)
        if at is not None:
            return at, True
        return self._on_screen(ep, draft, submit_container), False

    def _draft_on_screen(
        self, ep: V3EpisodeState, draft: Control, submit_container: str = ""
    ) -> str | None:
        """The container of the screen control a draft was typed into
        (:meth:`_locate`), ``""`` when it reports none, or ``None`` when that
        control is not on screen."""
        at, _relabelled = self._locate(ep, draft, submit_container)
        return None if at is None else at[3]

    def _saved_control(
        self, ep: V3EpisodeState, draft: Control, submit_container: str = ""
    ) -> Control:
        """(field key, DOM id, selector, container) a save records for a draft:
        the save screen's control for it (:meth:`_locate`). Its selector
        there, so a selector it moved off (and another control took) never
        stands for it later; an unlabelled control's key names its selector,
        so it moves with it, and takes the label the save screen shows for it
        (``#x`` now ``Dose``); and the DOM id and container the save screen
        shows, when the typing saw none, so a reopened form finds it by that
        id first wherever it moved."""
        at, relabelled = self._locate(ep, draft, submit_container)
        if at is None:
            return draft
        if relabelled:
            # Relabelled since the typing: under the name it was typed as, at
            # the DOM id and selector the save screen shows for it, so a
            # control that later takes its old locator is never it.
            key, dom_id, selector, container = draft
            return key, at[1] or dom_id, at[2] or selector, at[3] or container
        key, dom_id, selector, container = draft
        # A field a plan named keeps the plan's name, whatever label or
        # selector the save screen shows for its element.
        named = self._own_named(ep, draft)
        if at[2] and at[2] != selector:
            selector = at[2]
            if key and not (_label_of(draft) or named):
                key = f"{key.split('|', 1)[0]}|{_norm_text(selector)}"
        if not (_label_of(draft) or named) and _label_of(at):
            key = at[0]
        # The form its control is in now (moved from A to B, it is B's), as
        # :meth:`_form_of` judges it in or out of the save; else, reporting
        # none, the one it was typed in.
        return key, dom_id or at[1], selector, at[3] or container

    @classmethod
    def _submit_container(cls, ep: V3EpisodeState, action: Any) -> str:
        """The container of the control a save clicks (:meth:`_submit_forms`)
        when that is one container; else ``""``: two forms' Save buttons may
        share a selector, and then neither is assumed."""
        forms = cls._submit_forms(ep, action)
        return next(iter(forms)) if len(forms) == 1 else ""

    @classmethod
    def _submit_forms(cls, ep: V3EpisodeState, action: Any) -> set[str]:
        """Every container the control a save clicks may be in: a
        fill-and-submit's own submit control first, ahead of a target it also
        names. Found by its DOM id first, then by its explicit selector
        (``#saveB``), then by its accessible name (``Save``, another form's
        selector perhaps), whose controls may be in more than one form."""
        return cls._submit_match(ep, action)[0]

    @classmethod
    def _submit_match(cls, ep: V3EpisodeState, action: Any) -> tuple[set[str], bool]:
        """:meth:`_submit_forms`, and whether the click's control was found on
        screen at all: an ``Archive`` the screen does not show, or an API
        call that names no control, identifies no form's submit."""
        forms, found, _controls = cls._submit_controls(ep, action)
        return forms, found

    @staticmethod
    def _submit_controls(
        ep: V3EpisodeState, action: Any
    ) -> tuple[set[str], bool, list[Control]]:
        """:meth:`_submit_match`, and the screen controls the click's control
        was found as (none when found only by the screen map). A plan that
        names its submit control (:func:`_plan_submit`) is found by that
        control alone, never by another locator the action gives (a Search
        box it fills)."""
        raw = _raw(action) or {}
        plan_selector, plan_id = _plan_submit(action)
        # Only a fill-and-submit reads its plan: an ordinary click carrying
        # ``form_plan={}`` keeps its own DOM id (``q``).
        spec = _type(action) in _PLAN_SUBMIT_TYPES and bool(_nested_plans(action))
        target = (
            plan_selector
            if plan_selector or plan_id
            else str(
                _get(action, "target_name")
                or raw.get("target_name")
                or raw.get("selector")
                or (raw.get("parsed_json") or {}).get("target_name")
                or ""
            )
        )
        dom_id = (
            plan_id
            if plan_selector or plan_id
            else str(
                (_get(action, "dom_id") if not spec else "")
                or (raw.get("dom_id") if not spec else "")
                or ""
            )
        )
        # What the click names its control by, an explicit selector (``#saveB``)
        # ahead of an accessible name (``Save``) another form's selector may be.
        named = (
            [plan_selector]
            if plan_selector
            else []
            if plan_id
            else [
                str(x)
                for x in (_get(action, "selector"), raw.get("selector"), target)
                if x
            ]
        )
        # By its DOM id, then by each name in that order, so an explicit
        # selector finds its control whether the click gives a DOM id or not.
        for at, found in (
            (dom_id, ep.screen_ids),
            *((at, ep.screen_selectors) for at in named),
        ):
            controls = found.get(at, []) if at else []
            if named and len({c[3] for c in controls}) > 1 and found is ep.screen_ids:
                # Two forms reuse the DOM id: its own selector, when the click
                # names one, tells which.
                controls = next(
                    (
                        mine
                        for want in named
                        for mine in [[c for c in controls if c[2] == want]]
                        if mine
                    ),
                    controls,
                )
            forms = {c[3] for c in controls}
            if forms:
                return forms, True, list(controls)
        at = next((at for at in named if at in ep.screen_map), target)
        hit = bool(at) and at in ep.screen_map
        return {ep.screen_map.get(at, ("", ""))[1]}, hit, []

    def _other_form_drafts(
        self, ep: V3EpisodeState, action: Any, form: set[Control]
    ) -> set[Control]:
        """Drafts a save did not submit because they sit in another form than
        the save control's, whether or not that form is still on screen."""
        target_container = self._submit_container(ep, action)
        if not target_container:
            return set()
        return {
            draft
            for draft in ep.drafts
            if draft not in form
            and (self._draft_on_screen(ep, draft, target_container) or draft[3] or "")
            not in ("", target_container)
        }

    # -- crash resume -------------------------------------------------------
    def field_writes_for(
        self, state: EpisodeState, commit_index: int
    ) -> list[dict[str, Any]]:
        """The writes a commit saved, for the WAL, so a restart can confirm them."""
        ep = self.ep(state)
        new = [
            w for w in ep.writes if w.commit_index == commit_index and not w.restored
        ]
        # A retry of a commit from before a restart keeps the writes the WAL
        # already holds for it, except a control this retry typed again into
        # the form it saved (one typed outside it was not submitted).
        kept = [
            w
            for w in ep.writes
            if w.commit_index == commit_index
            and w.restored
            and not any(n.in_form and _overwrites(n, w) for n in new)
        ]
        return [
            {
                "field_key": w.field_key,
                "value": w.value,
                "in_form": w.in_form,
                "on_record": w.on_record,
                "dom_id": w.dom_id,
                "selector": w.selector,
                "container": w.container,
                "off_record": w.off_record,
                "named": w.named,
                "label": w.label,
                # Always logged, so a restart tells an unseen one from a
                # legacy row (no key).
                "seen": bool(w.seen),
                **({"ambiguous": True} if w.ambiguous else {}),
                # A kept write keeps when it was saved; a new one takes this
                # commit's ``executed_seq`` (:meth:`_restore_writes`).
                # A kept write's seq is kept even when it is 0 (a legacy WAL
                # recorded none): a restart must not give it this retry's.
                **(
                    {"executed_seq": w.executed_seq}
                    if w.restored or w.executed_seq
                    else {}
                ),
            }
            for w in [*kept, *new]
        ]

    def submitted_form(self, state: EpisodeState) -> str:
        """The form the latest save submitted, for the WAL: a form id, no
        value a screen showed."""
        return self.ep(state).submitted_form

    def ambiguous_save(self, state: EpisodeState) -> int:
        """The latest save's commit when it clicked a Save control two forms
        share (:attr:`V3EpisodeState.ambiguous_save_commit`), else 0, for the
        WAL and the verdict."""
        ep = self.ep(state)
        self._restore_writes(state, ep)
        return ep.ambiguous_save_commit

    def commit_off_record(self, state: EpisodeState, commit_index: int) -> bool:
        """``commit_index`` was saved on a screen of another record, for the
        WAL, so a restart never verifies it either."""
        return commit_index in self.ep(state).off_record_commits

    def off_record_commits(self, state: EpisodeState) -> set[int]:
        """Commits saved on a screen of another record: never verified."""
        ep = self.ep(state)
        self._restore_writes(state, ep)
        return set(ep.off_record_commits)

    def _restore_writes(self, state: EpisodeState, ep: V3EpisodeState) -> None:
        """After a restart, rebuild each earlier commit's writes from the WAL,
        whole or not at all: a step that fails leaves ``ep`` as it was, its
        writes not restored, so a retry restores them all again, never
        verifying on half of what the WAL holds."""
        if ep.writes_restored or not state.loaded_from_cold_wal:
            return
        before = {k: copy.copy(v) for k, v in vars(ep).items()}
        flags = [(w, dict(vars(w))) for w in ep.writes]
        try:
            self._rebuild_writes(state, ep)
        except BaseException:
            for w, kept in flags:
                vars(w).clear()
                vars(w).update(kept)
            vars(ep).clear()
            vars(ep).update(before)
            raise
        ep.writes_restored = True

    def _rebuild_writes(self, state: EpisodeState, ep: V3EpisodeState) -> None:
        """:meth:`_restore_writes`'s steps. A list of markers the WAL logged
        that is no list (``contradicted_values`` logged as ``17``,
        ``null``, ``{}``) leaves every write contradicted (fail closed),
        never read as nothing logged."""
        from openadapt.simplex_transducer import (
            SagaState,
            _executed_seq,
            _latest_saved,
        )

        # Each write in the order the save that wrote it ran: a retry of
        # commit 1 after commit 2 is the later save, but a value it carried
        # forward from commit 1's first run (retried on another form) was
        # saved before commit 2's.
        entries: list[tuple[int, int, Any, Mapping[str, Any]]] = []
        # A place the WAL logged as no text (:func:`_wal_place`): every
        # write contradicted (``broken``, below).
        malformed = False
        for rec in state.saga_commits:
            summary = (
                rec.action_summary if isinstance(rec.action_summary, Mapping) else {}
            )
            if summary.get("off_record") is True:
                ep.off_record_commits.add(rec.commit_index)
            # Whether this commit logged a write or control in no shape it
            # should be: its writes then not known (:attr:`V3EpisodeState.
            # unknown_write_commits`), every write contradicted too.
            # A summary logged as no map (``null``, ``[]``) is one not known
            # too, never the empty one an older writer logged.
            bad = rec.summary_malformed or not _wal_summary_known(summary)
            # The latest a write it saved can have been logged: never after
            # the save itself ran, ``0`` logged a bound as any seq is (an
            # older writer logged no seq: ``None``, no bound).
            ran = summary.get("executed_seq")
            bound = _int(ran) if _is_seq(ran) else None
            # The control it submitted on, read as a live save reads it.
            logged = {
                "type": summary.get("type"),
                "raw_action": summary.get("raw_action"),
            }
            # The one it logged (an outer plan's, its ``raw_action`` empty),
            # else read from what it logged before that was kept.
            control = summary.get("submit_control")
            submit = (
                (_wal_place(control.get("selector")), _wal_place(control.get("dom_id")))
                if isinstance(control, Mapping)
                else None
            )
            # One logged as no map (``["#save"]``, or ``null`` logged in its
            # place: an older writer left the key out), or a ``raw_action``
            # read in its place that is none (``[]``), is a control not
            # known, never read as none submitted.
            raw = summary.get("raw_action")
            if (
                (submit is not None and None in submit)
                or ("submit_control" in summary and submit is None)
                or (
                    control is None and raw is not None and not isinstance(raw, Mapping)
                )
            ):
                bad = True  # a control not known, never its ``str``
            ep.commit_submits[rec.commit_index] = (
                (_wal_text(control.get("selector")), _wal_text(control.get("dom_id")))
                if isinstance(control, Mapping)
                else _submit_control(logged)
            )
            # Writes logged as no list (``17``, or ``null`` logged in their
            # place: an older writer left the key out), or one in no shape
            # a write is logged in (:func:`_wal_write_known`: a key that is
            # no text, a ``null`` value, ``in_form`` logged as ``[]``), are
            # writes not known: every write contradicted, never one skipped
            # as nothing logged, nor a ``TypeError``.
            writes = summary.get("field_writes", [])
            if not isinstance(writes, list):
                bad, writes = True, []
            for fw in writes:
                if not _wal_write_known(fw):
                    bad = True
                    continue
                seq = (
                    _int(fw["executed_seq"])
                    if "executed_seq" in fw
                    else _executed_seq(rec)
                )
                if bound is not None and seq > bound:
                    # Logged after the save that wrote it ran (``3`` in the
                    # save at ``1``, or at ``0``): a write not known, never
                    # one sorted after a later save's and superseding it.
                    bad = True
                    continue
                entries.append((seq, rec.commit_index, rec, fw))
            if bad:
                malformed = True
                ep.unknown_write_commits.add(rec.commit_index)
        for seq, _idx, rec, fw in sorted(entries, key=lambda e: e[:2]):
            new = SavedWrite(
                str(fw["field_key"]),
                str(fw.get("value") or ""),
                rec.commit_index,
                in_form=bool(fw.get("in_form", True)),
                restored=True,
                on_record=bool(fw.get("on_record", False)),
                dom_id=_wal_text(fw.get("dom_id")),
                selector=_wal_text(fw.get("selector")),
                container=_wal_place(fw.get("container")) or "",
                off_record=bool(fw.get("off_record", False)),
                named=fw.get("named") is True,
                label=str(fw.get("label") or ""),
                # A row from before ``seen`` was logged for a named label
                # (R22) is taken as seen: the stricter of the two.
                seen=fw.get("seen") is True
                or (
                    "seen" not in fw
                    and fw.get("named") is True
                    and bool(str(fw.get("label") or ""))
                ),
                ambiguous=fw.get("ambiguous") is True,
                # A commit verified before the restart read its values back.
                read_back=rec.state is SagaState.VERIFIED,
                executed_seq=seq,
            )
            # A later save that submitted the control, in the same form,
            # overwrote it (note_commit); one typed there but not submitted
            # did not.
            for w in ep.writes:
                if new.in_form and _overwrites(new, w):
                    w.superseded, w.confirmed = True, False
            ep.writes.append(new)
        # The record each write was confirmed or read back on, as logged
        # last (:meth:`record_markers`); an older WAL logged none.
        salt = _restored_records(
            ep.writes,
            [
                rec.action_summary
                for rec in sorted(state.saga_commits, key=_executed_seq)
                if isinstance(rec.action_summary, Mapping)
            ],
            ep.record_salt,
        )
        if salt:
            ep.record_salt = salt  # its digests compare as this run's
        # What stood against verification when the save that ran last was
        # logged (``Dose: 50``, ``Notes: Rejected``) still stands until another
        # save or screen replaces it. The WAL names the write or field only.
        latest = _latest_saved(state.saga_commits)
        summary = latest.action_summary if latest is not None else {}
        # The form the save that ran last submitted, typed into or not.
        # One logged as no text (``["A"]``: :func:`_wal_place`) is a form
        # not known: the save stands as one a Save two forms share made,
        # never verified, never a form named ``['A']`` no screen shows.
        # One logged as no text or flag (``null``: :func:`_wal_summary_known`)
        # is a save not known, ambiguous too.
        known = _wal_summary_known(summary) and not (
            latest is not None and latest.summary_malformed
        )
        submitted = _wal_place(summary.get("submitted_form")) if known else None
        ep.submitted_form = submitted or ""
        if latest is not None and (
            submitted is None or summary.get("ambiguous_save") is True
        ):
            ep.ambiguous_save_commit = latest.commit_index
        elif latest is not None:
            # An earlier ambiguous Save a later file write or API call left
            # standing (:meth:`note_commit`).
            ep.ambiguous_save_commit = _int(summary.get("ambiguous_save_commit"))
        broken = malformed

        def listed(key: str, shaped: Callable[[Any], bool]) -> tuple[list[Any], bool]:
            # The members shaped as one, and whether all were. One that is
            # not (``null``, cut short, a ``null`` place) is a marker not
            # known: every write contradicted, never the rest read as all
            # there was.
            nonlocal broken
            got = summary.get(key, [])
            if not isinstance(got, list):
                broken = True
                return [], False
            kept = [m for m in got if shaped(m)]
            broken = broken or len(kept) < len(got)
            return kept, len(kept) == len(got)

        def texts(m: Any, size: int) -> bool:
            return (
                isinstance(m, list)
                and len(m) == size
                and all(isinstance(x, str) for x in m)
            )

        # Each write's place as places compare (:func:`_place`), as each
        # write restores its own.
        marked = {
            _locator(m)
            for m in listed("contradicted_writes", lambda m: _is_locator(m, 5))[0]
        }
        restored: set[tuple[str, ...]] = set()
        for w in ep.writes:
            at = _locator(
                (w.commit_index, w.field_key, w.dom_id, w.selector, w.container)
            )
            restored.add(at)
            if at in marked:
                w.contradicted, w.read_back, w.confirmed = True, False, False
        # One naming no write restored (commit ``7`` of two) stood against
        # one, which is not known: every write contradicted.
        broken = broken or not marked <= restored
        # Each value it showed there as its digest, in its own view (one
        # before any this process shows: :func:`_restored_views`), so two
        # values that differed never restore as one echoing the other
        # (:func:`_echoes`); a WAL that logged none, or one member not shaped
        # as one (``null``: which value it was is not known), restores one
        # marker for each place, which echoes no other (fail closed).
        digests: dict[tuple[str, str], list[tuple[str, int]]] = {}

        def located(m: list[str]) -> tuple[str, str]:
            # A label and a place as they compare (:func:`_unit_label`, as
            # :meth:`contradiction_markers` logs the label): a label or a
            # place, never neither once read so (``[" ", ""]`` names none).
            return _unit_label(m[0]), _place(m[1])

        def value(m: Any) -> bool:
            # A label, a place and a digest, then the view it was shown in.
            return (
                isinstance(m, list)
                and texts(m[0:-1], 3)
                and _is_index(m[-1])
                and located(m) != ("", "")
            )

        places = listed(
            "contradicted_fields", lambda m: texts(m, 2) and located(m) != ("", "")
        )[0]
        values, whole = listed("contradicted_values", value)
        # A value at a place no field names (``["", ""]`` for ``Mode``) stood
        # against a write, which is not known: every write contradicted,
        # never the value dropped. Each place as it was validated (``"
        # #form "`` as ``#form``, ``Mode`` as ``mode``), and once, however
        # many times it is logged: what is restored is what was checked,
        # never a spelling no write's container is, and no place restores
        # its values again for each copy of it.
        at_fields = dict.fromkeys(located(m) for m in places)
        if not whole or any(located(m) not in at_fields for m in values):
            broken = True
            values = []
        views = _restored_views(m[3] for m in values)
        for m in values:
            at = located(m)
            # Only a digest this code logs names a value
            # (:func:`_is_echo_digest`): one an older WAL logged, untagged,
            # restores as the bare marker, which echoes nothing
            # (:func:`_echoes`), as does a digest of nothing (an empty
            # value) or one not shaped as one.
            named = _is_echo_digest(m[2])
            marker = _RestoredDigest(m[2] if named else "")
            digests.setdefault(at, []).append((marker, views[m[3]]))
        ep.reopened_fields = [
            (label, place, v, view)
            for label, place in at_fields
            for v, view in digests.get((label, place), [(_RestoredDigest(), 0)])
        ]
        # An older WAL logged what the record showed, values and all
        # (``reopened_fields``): what it holds still stands, judged here as a
        # screen is, and is logged again only as markers
        # (:meth:`_persist_reopened`), never as the values.
        # A place logged as no text (``["#form"]``: :func:`_wal_place`) is
        # one not known: what it held stands at every place (``""``), never
        # at a form named ``['#form']`` no write is in.
        # A label or value logged as no text (``None``, ``[]``, ``0``) names
        # no field nor value known: it stands against every write in its
        # place (every place, when that is no text too), never as a field
        # named ``"None"`` no write is.
        # Each row once, however many times it is logged: no copy of one
        # stands against every write again (``[null, "#form", "Pending"]``
        # logged once for each write restores one marker for each, never
        # one for each write for each copy).
        legacy: dict[tuple[str, str, str, int], None] = {}
        unknown: dict[str, None] = {}
        for f in listed(
            "reopened_fields",
            lambda f: isinstance(f, (list, tuple)) and len(f) in (3, 4),
        )[0]:
            place = _wal_place(f[1]) or ""
            if isinstance(f[0], str) and isinstance(f[2], str):
                legacy[f[0], place, f[2], 0] = None
            else:
                unknown[place] = None
        ep.reopened_fields += legacy
        live = [
            w for w in ep.writes if not w.superseded and w.in_form and w.value.strip()
        ]

        def fits(w: SavedWrite, place: str) -> bool:
            return place == _TEXT or not w.container or place in ("", w.container)

        # Each stands as a value none of them holds (:class:`_RestoredDigest`)
        # under every such write's label, judged as a screen's field is, at
        # each place the write fits, looked up: a write in no form fits every
        # place, many of them standing as every place (``""``) once, never
        # once for each (``[null, "form<i>", ...]`` beside writes in none).
        stands: dict[tuple[str, str], None] = {}
        for w in live if unknown else ():
            if w.container:
                spots = [
                    p for p in dict.fromkeys(("", _TEXT, w.container)) if p in unknown
                ]
            else:
                spots = list(unknown) if len(unknown) == 1 else [""]
            if spots:
                w.contradicted, w.read_back, w.confirmed = True, False, False
            stands.update(
                ((label, place), None)
                for place in spots
                for label in (w.label, _write_label(w))
                if label.strip()
            )
        ep.reopened_fields += [(lb, p, _RestoredDigest(), 0) for lb, p in stands]

        for w in live:
            label = _norm_label(_write_label(w))
            if any(
                label
                and _norm_label(f_label) == label
                and fits(w, place)
                and not _value_is(v, w.value, _unit_source(w))
                for f_label, place, v, _view in legacy
            ):
                w.contradicted, w.read_back, w.confirmed = True, False, False
        # One logged with no label (an older WAL dropped a label that read as
        # its selector, ``Notes`` at ``notes``) was an unlabelled saved
        # write's control: a value none of those writes holds stands against
        # each of them.
        for f_label, place, v, _view in legacy:
            # An empty one too: ``""`` is no saved write's value.
            if _norm_label(f_label) or place == _TEXT:
                continue
            unlabelled = [w for w in live if not _write_label(w) and fits(w, place)]
            if not any(_value_is(v, w.value) for w in unlabelled):
                for w in unlabelled:
                    w.contradicted, w.read_back, w.confirmed = True, False, False
        if broken:
            for w in live:
                w.contradicted, w.read_back, w.confirmed = True, False, False

    def _persist_reopened(self, state: EpisodeState, ep: V3EpisodeState) -> None:
        """Log what stands against verification (:meth:`contradiction_markers`)
        on the record of the save that ran last, as a restart selects it
        (:func:`~openadapt.simplex_transducer._latest_saved`), so a restart
        still sees it. No value a screen showed is logged."""
        from openadapt.simplex_transducer import _latest_saved

        owner = self.owner
        commits = owner.wal.commits_for(state.run_id, state.task_id)
        rec = _latest_saved(commits)
        if rec is None:
            return
        # The salt is logged once for the episode (:meth:`record_markers`).
        salted = any(
            c.action_summary.get("write_record_salt") == ep.record_salt
            for c in commits
            if isinstance(c.action_summary, Mapping)
        )
        # Its values redacted, never its keys, which a restart reads it by.
        markers = owner.vault.redact_values(
            {
                **self.contradiction_markers(state),
                **self.record_markers(state, salted=salted),
            }
        )
        if any(rec.action_summary.get(k) != v for k, v in markers.items()):
            owner.wal.annotate(state.run_id, state.task_id, rec.commit_index, markers)

    @staticmethod
    def _form_groups(
        ep: V3EpisodeState, *, on_record_only: bool = False
    ) -> dict[tuple[int, bool], dict[Control, str]]:
        """(commit index, restored) -> {control: value} of what that commit's
        form saved, in write order, each value as typed (its code's case kept:
        ``EUR 5``, :meth:`_times_task_names`)."""
        groups: dict[tuple[int, bool], dict[Control, str]] = {}
        for w in ep.writes:
            if on_record_only and not w.on_record:
                continue
            if w.in_form and w.value.strip():
                group = groups.setdefault((w.commit_index, w.restored), {})
                control = _identity(_control_of(w), w.label)
                group.pop(control, None)
                group[control] = w.value
        return groups

    def _reconcile_restored(
        self, state: EpisodeState, ep: V3EpisodeState, observation: Any
    ) -> None:
        """A commit from before the restart whose saved values are all on screen
        again (for the pinned record) is stored: mark it verified and say so.
        Never with ``attached_verifier_only`` (only the attached verifier
        verifies), nor for a commit outside this screen's own scope."""
        if self.owner.config.attached_verifier_only:
            return
        back = self.screen_readback(observation) or {}
        for (idx, restored), _values in self._form_groups(ep).items():
            if not restored or idx in ep.reconciled_notified:
                continue
            if not self.owner._scope_names(state, back, idx):
                continue
            group = [
                w
                for w in ep.writes
                if w.restored
                and w.commit_index == idx
                and w.in_form
                and w.value.strip()
            ]
            if group and all(w.confirmed for w in group):
                self.owner._mark_verified(state, idx, tier=1)
                if not self.owner.wal.is_commit_verified(
                    state.run_id, state.task_id, idx
                ):
                    # Refused (a value not yet read back here): not announced,
                    # so a later screen that shows it all verifies it.
                    continue
                ep.reconciled_notified.add(idx)
                self.owner._deliver_intervention(
                    state,
                    kind="COMMIT_ALREADY_SAVED",
                    hint=(
                        f"COMMIT_ALREADY_SAVED: the save from before the restart (commit "
                        f"#{idx}) is already stored for this record; its values are on "
                        "screen. Do not enter it again. Continue with what is left, or finish."
                    ),
                    delta_note=f"restored_commit_confirmed={idx}",
                    fast_forward_obs=observation,
                )

    def _current_form(
        self, ep: V3EpisodeState, action: Any, observation: Any = None
    ) -> dict[Control, str]:
        if _type(action) in _PLAN_SUBMIT_TYPES and observation is not None:
            # A fill-and-submit types its own fields as part of the save: judge
            # the form with them in, without noting them before the save runs.
            ep = copy.copy(ep)
            for name in (
                "drafts",
                "draft_labels",
                "plan_labels",
                "screen_map",
                "screen_ids",
                "screen_selectors",
            ):
                setattr(ep, name, dict(getattr(ep, name)))
            ep.plan_named = set(ep.plan_named)
            ep.labels_seen = set(ep.labels_seen)
            self._note_drafts(ep, observation, action)
        form = self._form_of(ep, action)
        submit = self._submit_container(ep, action)
        # Keyed as :meth:`_form_groups` is, by the control the save would
        # record (the save screen's locator, not the typing screen's) under
        # the label it would record (:func:`_identity`), in most-recent-write
        # order.
        return {
            _identity(
                self._saved_control(ep, k, submit), self._saved_label(ep, k, submit)
            ): str(v)
            for k, v in ep.drafts.items()
            if k in form and str(v).strip()
        }

    def _times_task_names(
        self, state: EpisodeState, task: Any, values: Mapping[Any, str]
    ) -> int:
        """How many times the instruction names this content (its longest value).
        A task that wants two identical entries names the content twice; a form
        that itself holds that value twice uses two mentions per save."""
        raw = max(values.values(), key=len, default="")
        longest = _norm_text(raw)
        if len(longest) < _MIN_VERBATIM_CHARS:
            return 1

        def count(text: str) -> int:
            if has_url(raw) or uri_spans(raw):
                # Each URI in its own case (``https://a.test/Case`` is not
                # ``https://a.test/case``, ``urn:example:ABC`` not
                # ``urn:example:abc``), never the start of a longer one
                # nor nested in another's query (``?next=https://a.test/Case``):
                # :func:`~openadapt.transducer_quantity.url_text_count`.
                return url_text_count(raw, text)
            if has_quantity(raw):
                # A unit after a number in it, in its own case, read whole as
                # the page's read-back reads it (:func:`quantity_count`),
                # with or without a space before its unit: ``\u2212123 Mg per
                # shipment`` is not ``\u2212123 mg per shipment``, nor ``123
                # min`` part of ``1,123 min``; ``123mg`` is ``123 mg``.
                return quantity_count(raw, text)
            return _norm_text(text).count(longest)

        per_save = sum(count(v) for v in values.values())
        mentions = count(self._instruction(state, task))
        return max(1, mentions // max(1, per_save))

    def repeat_allowed(
        self,
        state: EpisodeState,
        task: Any,
        action: Any = None,
        observation: Any = None,
    ) -> bool:
        """The form about to be saved repeats earlier content the task asks for again."""
        ep = self.ep(state)
        current = self._current_form(ep, action, observation)
        if not current:
            return False
        same = sum(1 for v in self._form_groups(ep).values() if _same_form(v, current))
        return 0 < same < self._times_task_names(state, task, current)

    def duplicate_of(
        self,
        state: EpisodeState,
        task: Any = None,
        action: Any = None,
        observation: Any = None,
    ) -> int | None:
        """The earlier commit, on the same pinned record, whose form saved exactly
        the values about to be saved, beyond what the task asks for.

        Saving the same values again on the same record makes a second entry,
        or re-saves one that exists. A commit from before a restart counts even
        if it was never confirmed: it may already be stored. The same values on
        another record, or repeats the task names, are not duplicates. Without a
        pinned record identity there is no record to scope to, so nothing is
        refused.
        """
        ep = self.ep(state)
        if not [v for v in self.owner.pinned.values() if str(v).strip()]:
            return None
        if not ep.screen_on_record:
            return None
        current = self._current_form(ep, action, observation)
        if not current:
            return None
        # The same values sent through another submit control (``#publish``
        # after ``#save-draft``) are another save, never this one again.
        submit = _submit_control(action)
        same = [
            idx
            for (idx, _r), values in self._form_groups(ep, on_record_only=True).items()
            if _same_form(values, current)
            and not _other_submit(ep.commit_submits.get(idx, ("", "")), submit)
        ]
        if not same or len(same) < self._times_task_names(state, task, current):
            return None
        return same[0]

    def unscoped_resume_duplicate(
        self,
        state: EpisodeState,
        task: Any = None,
        action: Any = None,
        observation: Any = None,
    ) -> int | None:
        """Without a pinned record identity, a save after a restart whose values
        equal a commit from before the restart cannot be scoped to a record: it
        may duplicate that commit. Return that commit so the item goes to a
        person instead of being saved."""
        ep = self.ep(state)
        if [v for v in self.owner.pinned.values() if str(v).strip()]:
            return None
        if not any(w.restored for w in ep.writes):
            return None
        current = self._current_form(ep, action, observation)
        if not current:
            return None
        restored = {
            idx: values
            for (idx, was_restored), values in self._form_groups(ep).items()
            if was_restored
        }
        for idx, values in restored.items():
            if _same_form(values, current):
                return idx
        return None

    def has_duplicate_commits(self, state: EpisodeState, task: Any = None) -> bool:
        """More commits on the pinned record carried identical values than the task names."""
        ep = self.ep(state)
        # As :meth:`duplicate_of` reads them: the same values sent through
        # another submit control (``#publish`` after ``#save-draft``) are
        # another save, never a duplicate.
        groups = [
            (v, ep.commit_submits.get(idx, ("", "")))
            for (idx, _r), v in self._form_groups(ep, on_record_only=True).items()
            if v
        ]
        for g, submit in groups:
            same = sum(
                1
                for h, other in groups
                if _same_form(h, g) and not _other_submit(other, submit)
            )
            if same > self._times_task_names(state, task, g):
                return True
        return False

    def observe_saved(self, state: EpisodeState, observation: Any, task: Any) -> None:
        """Confirm writes that reappear on a saved screen of the pinned record.

        A careful operator checks each saved value where the app shows it,
        often on more than one screen, and often by reopening the record. A
        write is confirmed when, on a screen whose saved text shows every
        pinned identity value, either its full value appears in that saved
        text (values of at least ``_MIN_VERBATIM_CHARS`` characters), or the
        same field shows the same value in a form the read-back provider marks
        ``reopened`` (loaded again after the save and untouched since) and the
        agent has not typed into that field since the save.
        """
        ep = self.ep(state)
        ep.screen_map = self._screen_map(observation, ep.plan_labels)
        ep.screen_controls = self._screen_controls(observation, ep.plan_labels)
        ep.screen_ids = self._screen_index(ep.screen_controls, 1)
        ep.screen_selectors = self._screen_index(ep.screen_controls, 2)
        ep.screen_forms = self._screen_forms(observation)
        ep.screen_form_buttons = self._form_buttons(observation, ep.plan_labels)
        ep.plan_controls = []
        raw_obs = _get(observation, "raw_observation")
        dom = raw_obs.get("dom_elements") if isinstance(raw_obs, Mapping) else None
        ep.screen_labels = self._screen_labels(observation, ep.plan_labels)
        self._restore_writes(state, ep)
        pins = self._pins()
        ep.screen_off_record = False
        # Only this screen's own text: a verifier's answer is judged at DONE
        # on its observed fetches, never here as a reopened record.
        back = self.screen_readback(observation)
        raw_text = str((back or {}).get("readback_text") or "")
        # A screen with no read-back text still speaks only for the commits
        # its own scope names (an explicit ``[]`` or ``null`` names none), and
        # one it refuses (``verified: false``) confirms or clears nothing.
        scope = {
            k: raw_obs[k]
            for k in ("verified_commit_indices", "verified_keys", "verified")
            if isinstance(raw_obs, Mapping) and k in raw_obs
        }
        if pins:
            # Which record this screen shows: even an editable form names its
            # record. A save made on a screen of another record went to that
            # record; one made on the pinned record's form (editable or not)
            # is a save of that record, for the duplicate checks. Another
            # session's text names no record of this screen.
            names = back is not None and not _declares_separate_session(back)
            ep.screen_off_record = names and _names_other_record(raw_text, pins)
            ep.screen_on_record = names and _shows_pins(raw_text, pins)
            if ep.screen_on_record:
                raw_text = _on_pins(raw_text, pins)
        if isinstance(raw_obs, Mapping) and any(raw_obs.get(k) for k in _SCREEN_FLAGS):
            # This screen's own fields are read below, so an editable form or
            # a toast here never confirms a write.
            return
        if back is not None and readback_refusal(back) is not None:
            return
        if pins and (back is None or not ep.screen_on_record):
            return
        # With no pinned identity there is no record to confirm a write on,
        # but a reopened screen that shows a field with another value still
        # stands against it: what it shows is remembered and checked below.
        back = back or scope
        # A refused view only adds what stands against a save: it never
        # replaces what an earlier view showed, clears or confirms a write.
        refused = not _not_refused(back)
        ep.identity_seen = ep.identity_seen or bool(pins)
        ep.views += 1
        # field key -> [(control, value)]: controls may share a field key.
        reopened: dict[str, list[tuple[Control, str]]] = {}
        # Every reopened control with a DOM id or selector, labelled or not: a
        # write is found by its locator even when the control's label changed
        # since the save (an unlabelled ``#n`` that now reads ``Notes``).
        located: list[tuple[Control, str]] = []
        shown_fields: list[tuple[str, str, str, int]] = []
        # Labels shown by a control of the record: one in a form a save
        # submitted that same field in, or a saved write's own control.
        # Another form's (even one that saved Notes, for Dose) or an unsaved
        # loose control says nothing of the record's text.
        # A control in the form the latest save submitted, typed into or not,
        # is the record's too.
        saved = [w for w in ep.writes if w.in_form and not w.superseded]
        saved_forms: dict[str, set[str]] = {}
        for w in saved:
            if w.container:
                label = _norm_label(_write_label(w))
                saved_forms.setdefault(label, set()).add(w.container)
        # (label, form) of each such control.
        record_controls: set[tuple[str, str]] = set()
        # id(saved write) -> what the reopened controls that are its own,
        # unambiguously (:func:`_reopened_writes`), show; and the writes one
        # of them shows under another unit (``Weight (Mg)`` for ``Weight (mg)``).
        shows: dict[int, set[str]] = {}
        unit_clash: set[int] = set()
        rows = [
            (
                (
                    _field_key(el),
                    str(el.get("id") or ""),
                    str(el.get("selector") or ""),
                    self._container(el),
                ),
                # Its own label, even one that reads as its selector
                # (``Notes`` at ``notes``), its unit's case kept.
                _shown_label(el),
                el,
            )
            for el in dom or []
            if isinstance(el, Mapping) and el.get("reopened") is True
        ]
        keys = _sibling_keys([(c, label) for c, label, _el in rows])
        for at, (located_at, shown_label, el) in enumerate(rows):
            key = keys[at]
            control = (key, *located_at[1:])
            shown_value = _squash(el.get("value") or "")
            # The labels its siblings show (one id-less ``.input`` beside
            # another): a write whose exact label one of them shows is
            # that sibling's, not this control's.
            siblings = {
                label
                for i, (c, label, _e) in enumerate(rows)
                if i != at and c[1:] == located_at[1:]
            }
            own = _reopened_writes(saved, control, shown_label, siblings)
            for w in own:
                if (
                    w.named
                    and (
                        (w.seen and not shown_label)
                        or (
                            control[0]
                            and _norm_key(control[0]) != _norm_key(w.field_key)
                        )
                    )
                    and _value_is(shown_value, w.value, _unit_source(w))
                ):
                    # A field a plan or its label named, at its element
                    # with that label gone (no label, or its HTML
                    # ``name``, the selector, even one that reads as its
                    # key): another value there stands against it, but
                    # no label says the same one is it.
                    continue
                shows.setdefault(id(w), set()).add(shown_value)
                if not _same_unit(shown_label, _unit_source(w) or w.label):
                    unit_clash.add(id(w))
            if own and not control[3]:
                # A saved control reopened with no container is still in
                # the form it was saved in.
                control = (*control[:3], own[-1].container)
            # A saved write's own control with no label of its own (one
            # a plan named) is that write's field.
            label = _unit_label(shown_label) or next(
                (_unit_label(_unit_source(w) or w.label) for w in own), ""
            )
            shown_fields.append((label, control[3], shown_value, ep.views))
            norm = _norm_label(label)
            if norm and (
                own
                or control[3] in saved_forms.get(norm, ())
                or (control[3] and control[3] == ep.submitted_form)
            ):
                record_controls.add((_unit_label(label), control[3]))
            if key:
                reopened.setdefault(_norm_key(key), []).append((control, shown_value))
            if control[1] or control[2]:
                located.append((control, shown_value))
        # A field this screen shows replaces what an earlier screen of the
        # record showed for it; one it does not render (an identity-only
        # page) keeps it: an empty Dose seen on the reopened form is still
        # empty there until a screen shows it filled or another save runs.
        # A control replaces what its own form showed (another form's ``Dose``
        # says nothing of the record's) and, when it is a control of the
        # record, the record's text, a summary of the field it is; the text
        # replaces only what the text showed before, never a form's control.
        # A screen whose scope does not name the latest save only adds what
        # was not seen: it clears nothing.
        # What a history header shows on its line (``Status: Active |
        # Previous: | Status: Inactive``) is never the field
        # (:func:`current_fields`), as :meth:`mark_read_back` reads it: each
        # field to write read as :func:`_record_now` reads it, its own label
        # kept though it names history (``Previous Balance:`` then ``  9``),
        # never on a text a reader without it already cut.
        text_fields = _text_fields(ep, raw_text, ep.views, shown_fields)
        for f in shown_fields + text_fields:
            ep.view_labels.setdefault((f[3], f[1]), set()).add(_norm_label(f[0]))
        latest = self.owner._latest_commit_index(state)
        if not refused and self.owner._scope_names(state, back, latest):
            controls_now = {_field_at(f) for f in shown_fields}
            exact = {_norm_label(ob.label) for ob in ep.obligations}
            text_now = {_unit_label(f[0]) for f in text_fields}
            kept = [
                f
                for f in ep.reopened_fields
                if _field_at(f) not in controls_now
                and not (
                    f[1] == _TEXT
                    and (
                        _unit_label(f[0]) in text_now
                        or _text_read_again(
                            _unit_label(f[0]),
                            saved,
                            record_controls,
                            exact - {_norm_label(f[0])},
                        )
                    )
                )
            ]
            kept = _with_echoes_gone(ep.reopened_fields, kept)
        else:
            # Refused, or scoped to an older save: it clears nothing, but a
            # value it shows that was not seen still stands against the save.
            kept = list(ep.reopened_fields)
            shown_fields = _newly_shown(kept, shown_fields)
            text_fields = _newly_shown(kept + shown_fields, text_fields)
        ep.reopened_fields = kept + shown_fields + text_fields
        # The writes this screen's text alone confirms, each with its
        # siblings' labels: confirmed together below, or none.
        by_text: list[tuple[SavedWrite, set[str]]] = []
        # The writes their reopened control alone confirms, confirmed
        # together below on one record of this screen, or none.
        by_control: list[tuple[SavedWrite, set[str]]] = []
        # The contradicted writes their own field shows again: no longer
        # contradicted once a record of this screen every write may be on
        # takes them (below), never before.
        again: list[SavedWrite] = []
        for w in ep.writes:
            if w.superseded or not w.in_form or not w.value.strip():
                continue  # a draft in a form not saved stands for nothing
            if w.off_record:
                continue  # saved on another record: the pinned one never shows it
            if any(
                _same_either(_control_of(w), d)
                and not _unit_case_sibling(w.label, ep.draft_labels.get(d, ""))
                for d in ep.drafts
            ):
                # Typed again since the save, into this same control: the
                # screen may echo it. A draft in another control or form
                # (another ``Dose`` box, or the sibling ``Weight (mg)`` beside
                # this ``Weight (Mg)``) says nothing about this one.
                continue
            controls = reopened.get(_norm_key(w.field_key), []) + [
                (c, v)
                for c, v in located
                if _norm_key(c[0]) != _norm_key(w.field_key)
                and (
                    (w.dom_id and c[1] == w.dom_id)
                    or (w.selector and c[2] == w.selector)
                )
            ]
            # The write's own control (DOM id, else selector, in its own form,
            # never one with another label); one with neither reads a field
            # key whose controls all agree, never an ambiguous one. An
            # equivalent value (``12/16/2026`` for ``2026-12-16``) is it.
            shown = shows.get(id(w), set())
            # A value holding what the reader writes into the text
            # (:func:`~openadapt.transducer_fields.holds_reader_mark`) is
            # never one a screen shows: its reopened control showing it, the
            # value as saved, confirms nothing of it (``Active\x00B``).
            marked = holds_reader_mark(w.value) or any(map(holds_reader_mark, shown))
            label = _write_label(w)
            siblings = _sibling_labels(w, ep.writes)
            held = _write_controlled(w, ep.writes, ep.reopened_fields)

            def other(
                text: str,
                w: SavedWrite = w,
                sib: set[str] = siblings,
                held: list[str] = held,
                control: bool = bool(shown),
            ) -> bool:
                # The value as saved, its case kept (``5 Mg``), never what a
                # history header shows (:func:`current_fields`).
                return _write_contradicted(
                    text, w, _squash(w.value), sib, held, control=control
                )

            own_control = id(w) in unit_clash or (
                shown and not all(_value_is(v, w.value, _unit_source(w)) for v in shown)
            )
            if own_control or other(raw_text):
                # Its own control, reopened, shows another value, or the
                # record's text on this same screen shows its own field with
                # another value (``Notes: Rejected``) beside a control that
                # matches: whatever an earlier view or read-back showed is no
                # longer what is saved, nor is the record it showed it on one
                # it may be on (:func:`_disprove`): each record the text shows
                # the other value on, every one when it shows none (its own
                # control alone showing it).
                w.confirmed = w.read_back = False
                w.contradicted = True
                _disprove(w, raw_text, ep.writes, ep.record_salt, other)
            elif (
                # Its own field, never only a sibling's (``Weight (Mg): 5``
                # for this ``Weight (mg)``): :func:`_own_entries`.
                w.contradicted
                and (shown or _own_entries(raw_text, label, siblings))
                and not refused
                and self.owner._scope_names(state, back, w.commit_index)
            ):
                again.append(w)  # its own field shows it now
            if not pins or w.ambiguous:
                continue  # no record to confirm it on, or no form known saved
            if (w.contradicted and id(w) not in {id(a) for a in again}) or refused:
                continue
            elif w.confirmed:
                # A screen that omits it does not unconfirm it; one showing
                # it again, by its reopened control or by its text alone (as
                # a read-back does: :meth:`mark_read_back`), shows one more
                # record it may be on, judged with the writes it confirms
                # (:func:`_on_records`), so a later record must be that one.
                if not self.owner._scope_names(state, back, w.commit_index):
                    continue
                if controls:
                    if shown and not marked:
                        by_control.append((w, siblings))
                elif _read_back_in(w, raw_text, siblings):
                    # A short value too, under its own label (``Mode: On``),
                    # as :func:`_read_back_in` reads one: it narrows the
                    # record the write is on as a long one does.
                    by_text.append((w, siblings))
                continue
            elif not self.owner._scope_names(state, back, w.commit_index):
                # This screen's own scope (``[]``, ``null``, another commit)
                # does not name this write's commit: it confirms nothing of it.
                continue
            elif controls:
                # The field itself is on screen in a reopened form: only an exact
                # match there confirms it, and a different value there is never
                # overruled by page text elsewhere. Another form's or another
                # field's control never confirms it, nor a form of a record no
                # write may be on with the others (``ID: B`` after ``ID: A``:
                # :func:`_control_ids`).
                w.confirmed = False
                if shown and not marked:
                    by_control.append((w, siblings))
            elif _read_back_in(w, raw_text, siblings):
                # The read-back is not an editable form and shows the pinned
                # record. A value that was already on that record before the
                # save (a no-op re-save) still reads as saved here; repeats are
                # the duplicate checks' job, not this one's. A short value too,
                # under its own label (``Mode: On``, :func:`_read_back_in`):
                # judged on one record with the others as a long one is, so a
                # contradiction it shows again clears only once a record every
                # write may be on takes it.
                by_text.append((w, siblings))

        # Every write its reopened control shows, then every one its text
        # alone shows, on one record of it, never one record's ``Mode`` and
        # another's ``Zone``, and one every other write may be on with them
        # (:func:`_control_ids`, :func:`_on_one_record`).
        def scoped(o: SavedWrite) -> bool:
            return self.owner._scope_names(state, back, o.commit_index)

        taken: set[int] = set()  # the writes a record of this screen took
        # The contradicted writes a group judges stand with every other
        # write while both groups are judged, so neither group takes one on
        # a record the other's may not be on (``Mode`` recovered on ``A`` by
        # its control, ``Zone`` by text on ``B``); what each was is kept, to
        # be put back unless every write may then be on one record at once.
        judged = {id(w) for w, _siblings in (*by_control, *by_text)}
        recovering = [w for w in again if id(w) in judged]
        was = {id(w): (w.confirmed, w.record) for w in recovering}
        for w in recovering:
            w.contradicted = False
        for group, on in ((by_control, _control_ids), (by_text, _on_one_record)):
            got = (
                on(group, raw_text, ep.writes, ep.record_salt, scoped)
                if group
                else None
            )
            mine = {id(w) for w, _siblings in group}
            for w, seen in got or ():
                w.confirmed = w.confirmed or id(w) in mine
                w.record = _next_views(w.record, seen)
                taken.update(mine & {id(w)})
        # One check of every write together, the recovered ones with the
        # rest (:func:`_consistent`), before any contradiction clears: none
        # does unless one record may hold them all, and one no record took
        # stays contradicted, as it was.
        joint = not recovering or _consistent([], ep.writes)
        for w in recovering:
            if not joint or id(w) not in taken:
                w.confirmed, w.record = was[id(w)]
                w.contradicted = True
        # A write its own field shows again but no group judged (a control
        # not shown) is cleared as its field shows it.
        for w in again:
            if id(w) not in judged:
                w.contradicted = False
        self._persist_reopened(state, ep)
        if pins and not refused:
            self._admit_reopened_record(state, ep, back)
            self._reconcile_restored(state, ep, observation)

    def _typed_values_gate(
        self,
        state: EpisodeState,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        budget: bool,
        commit_idx: int,
        action: Any,
        readback_text: str = "",
        commit_ids: Collection[int] | None = None,
        record_text: str | None = None,
    ) -> Any | None:
        """Hold, then release unverified, while a typed value is not read back,
        on a saved screen or in ``readback_text``, an admitted verifier's or
        fresh view's read-back (of the commits ``commit_ids`` when it names
        them). Callers pass only admitted read-back text, so the values it
        shows are remembered as read back (:meth:`mark_read_back`). A read-back
        (``record_text``, else ``readback_text``) that does not show the pinned
        record never verifies, even when nothing typed is left to read back,
        nor does a run with a commit saved on a screen of another record."""
        pins = self._pins()
        record_text = readback_text if record_text is None else record_text
        if pins and record_text.strip() and not _shows_pins(record_text, pins):
            hint = (
                "HOLD_DONE: the read-back does not show the pinned record ("
                + ", ".join(f"{k}: {v}" for k, v in pins.items())
                + "); it may be another record. Open the pinned record and read "
                "it, without changing or saving anything, then finish."
            )
            held = self._hold(
                state, observation, task, history, budget,
                commit_idx + 50_000, "READ_BACK_NAMES_ANOTHER_RECORD", hint,
            )  # fmt: skip
            if held is not None:
                return held
            self._release_unverified(state, commit_idx, hint)
            return action
        self.mark_read_back(state, readback_text, commit_ids)
        if self.release_off_record(state, commit_idx):
            return action
        unseen = self.unseen_writes(state, readback_text, commit_ids)
        if not unseen:
            return None
        hint = self._unseen_writes_hint(unseen)
        held = self._hold(
            state, observation, task, history, budget,
            commit_idx + 20_000, "TYPED_VALUES_NOT_READ_BACK", hint,
        )  # fmt: skip
        if held is not None:
            return held
        self._release_unverified(state, commit_idx, hint)
        return action

    def release_off_record(self, state: EpisodeState, commit_idx: int) -> bool:
        """Release unverified, and say so, when a commit was saved on a screen
        of another record: nothing on the pinned record can show it, so there
        is nothing to repair."""
        off_record = sorted(self.off_record_commits(state))
        if not off_record:
            return False
        self._release_unverified(
            state,
            commit_idx,
            "Not verified: commit "
            + ", ".join(f"#{i}" for i in off_record)
            + " was saved on a screen showing another record than the pinned one.",
        )
        return True

    def _pins(self) -> dict[str, str]:
        """The pinned record identity: field -> value."""
        return {str(k): str(v) for k, v in self.owner.pinned.items() if str(v).strip()}

    def unseen_writes(
        self,
        state: EpisodeState,
        readback_text: str = "",
        commit_ids: Collection[int] | None = None,
    ) -> list[SavedWrite]:
        """Values typed into a saved form that were never read back as saved.

        Only with a pinned record identity (field-bound read-back). Every value
        the agent typed into the form a commit saved must reappear on a saved
        screen of the record, whatever the field is called, before the run can
        be verified. A value that was dropped, cut, or rewritten on save is
        caught here even when no instruction obligation names it. A value a
        later commit overwrote (superseded) is no longer the saved one. A value
        saved on a screen of another record (``off_record``) is never read
        back on the pinned one, nor one a Save two forms share saved
        (``ambiguous``): which form it submitted is not known. A value in ``readback_text`` (an admitted verifier's or fresh view's read-back)
        counts as read back without being marked confirmed on this screen,
        only for the commits ``commit_ids`` when that read-back names them.
        """
        pins = self._pins()
        # The latest save clicked a Save two forms share, typed values or
        # not: which form it saved is not known, so it stands unseen.
        bare = self.ambiguous_save(state)
        listed = [
            w
            for w in self.ep(state).writes
            if w.ambiguous and w.in_form and w.value.strip() and not w.superseded
        ]
        unknown = (
            [SavedWrite("", "", bare, ambiguous=True)]
            if bare and not any(w.commit_index == bare for w in listed)
            else []
        )
        # A commit whose writes the WAL logged in no shape they should be:
        # which values it saved is not known, so never verified either.
        unknown += [
            SavedWrite("", "", i, ambiguous=True)
            for i in sorted(self.ep(state).unknown_write_commits)
        ]
        if not pins:
            # No record to read any value back on, but a Save two forms share
            # still saved one of them, and which is not known: never verified.
            return listed + unknown
        if not _shows_pins(readback_text, pins):
            readback_text = ""  # another record's read-back proves nothing here
        readback_text = _on_pins(readback_text, pins)
        writes = self.ep(state).writes
        unseen = [
            w
            for w in writes
            if w.in_form
            and w.value.strip()
            and not w.superseded
            and (w.off_record or w.ambiguous or not (w.confirmed or w.read_back))
        ]
        reads = [
            (w, siblings)
            for w in unseen
            if not (w.off_record or w.ambiguous)
            and (commit_ids is None or w.commit_index in commit_ids)
            for siblings in [_sibling_labels(w, writes)]
            if _read_back_in(w, readback_text, siblings)
        ]
        # Read back on one JSON record of it, every one, or none is
        # (:func:`_one_record`), as :meth:`mark_read_back` reads them.
        salt = self.ep(state).record_salt

        def scoped(w: SavedWrite) -> bool:
            return commit_ids is None or w.commit_index in commit_ids

        if reads and _on_one_record(reads, readback_text, writes, salt, scoped):
            read = {id(w) for w, _siblings in reads}
            unseen = [w for w in unseen if id(w) not in read]
        return unknown + unseen

    def mark_read_back(
        self,
        state: EpisodeState,
        readback_text: str,
        commit_ids: Collection[int] | None = None,
    ) -> None:
        """Remember the typed values an admitted verifier's or fresh view's
        read-back of the pinned record shows, so a later screen that omits
        them does not make them unseen again. Not ``confirmed``: this screen's
        fields did not show them. A read-back scoped to ``commit_ids`` speaks
        only for the writes of those commits; one showing a write's own field
        with another value unconfirms it, whatever its scope. With no pinned
        identity, the fields to write it shows are still remembered."""
        pins = self._pins()
        if pins and not _shows_pins(readback_text, pins):
            return
        if pins:
            readback_text = _on_pins(readback_text, pins)
        ep = self.ep(state)
        # The fields to write it shows are what the record shows for them, as
        # a screen's text is: a later read-back that omits them (the identity
        # alone) still sees a contradiction this one showed (``Dose: 50``).
        # One scoped to other commits than the latest only adds what was not
        # seen.
        ep.views += 1
        # What a history header shows on its line (``Status: Active |
        # Previous: | Status: Inactive``) is neither remembered as the field
        # nor contradicts it: each field to write read as :func:`_record_now`
        # reads it, its own label kept though it names history (``Previous
        # Balance:`` then ``  9``), never on a text a reader without it
        # already cut.
        shown = _text_fields(ep, readback_text, ep.views)
        ep.view_labels[(ep.views, _TEXT)] = {_norm_label(f[0]) for f in shown}
        # Labels as labels compare, a unit's case kept (:func:`_unit_label`):
        # ``Weight (mg): 7`` never replaces what ``Weight (Mg)`` showed.
        now = {_unit_label(f[0]) for f in shown}
        latest = self.owner._latest_commit_index(state)
        if commit_ids is None or latest in commit_ids:
            kept = [
                f
                for f in ep.reopened_fields
                if f[1] != _TEXT or _unit_label(f[0]) not in now
            ]
            kept = _with_echoes_gone(ep.reopened_fields, kept)
        else:
            kept = list(ep.reopened_fields)
            shown = _newly_shown(kept, shown)
        ep.reopened_fields = kept + shown
        reads: list[tuple[SavedWrite, set[str]]] = []
        for w in ep.writes:
            if w.superseded or w.off_record or not w.in_form or not w.value.strip():
                continue  # a draft in a form not saved stands for nothing
            scoped = commit_ids is None or w.commit_index in commit_ids
            siblings = _sibling_labels(w, ep.writes)
            # Each write's own field read on the read-back as shown, its own
            # label never a history heading (``Previous Balance:`` then ``
            # 9``: :func:`_record_now`), as :func:`_read_back_in` reads it.
            # A reopened control of it, remembered, makes an array's element
            # showing its field stand against it (:func:`_write_controlled`).
            controls = _write_controlled(w, ep.writes, ep.reopened_fields)

            def other(
                text: str,
                w: SavedWrite = w,
                sib: set[str] = siblings,
                held: list[str] = controls,
            ) -> bool:
                return _write_contradicted(text, w, w.value, sib, held)

            if other(readback_text):
                # The record shows its own field with another value (``Notes:
                # Rejected``): that is saved now, whatever scope the read-back
                # names and whatever an earlier screen confirmed, and the
                # record it shows it on is none it may be on
                # (:func:`_disprove`).
                w.confirmed = w.read_back = False
                w.contradicted = True
                _disprove(w, readback_text, ep.writes, ep.record_salt, other)
            elif w.contradicted and not (
                scoped and _read_back_own(w, readback_text, siblings)
            ):
                # Only its own field showing it again clears what its own
                # field showed; a value elsewhere on the page never does.
                continue
            elif scoped and _read_back_in(w, readback_text, siblings):
                reads.append((w, siblings))
        # Read back: by a pinned record's read-back, as saved; by any, as no
        # longer contradicted; every write on one JSON record of it, never
        # each on its own (:func:`_one_record`).
        got = (
            _on_one_record(
                reads,
                readback_text,
                ep.writes,
                ep.record_salt,
                lambda o: commit_ids is None or o.commit_index in commit_ids,
            )
            if reads
            else None
        )
        read = {id(w) for w, _siblings in reads}
        for w, seen in got or ():
            if id(w) in read:
                w.contradicted = False
                w.read_back = w.read_back or bool(pins)
            w.record = _next_views(w.record, seen)
        self._persist_reopened(state, ep)

    def names_another_record(self, result: Any) -> bool:
        """``result``'s read-back text does not show the pinned record identity:
        it may read another record (``Echo Co``) that holds the same values."""
        pins = self._pins()
        text = _get(result, "readback_text") if result is not None else None
        if not pins or not isinstance(text, str) or not text.strip():
            return False
        return not _shows_pins(text, pins)

    def admitted_readback_text(
        self, state: EpisodeState, observation: Any, back: Any
    ) -> str:
        """The text of ``back`` when it is a verifier's read-back that counts as
        evidence of the save: a fresh view (server reload or separate session)
        when the fresh-view rule applies, else a passing verifier result. This
        screen's own read-back is judged by :meth:`observe_saved` instead."""
        if not isinstance(back, Mapping) or self.screen_readback(observation):
            return ""
        owner = self.owner
        if owner._save_gate_applies(state):
            verdict = evaluate_save_evidence(
                self.ep(state).obligations,
                back,
                owner._observed_fetches(state, back),
                agent_session=owner._agent_session(),
            )
            ok = verdict.ok and verdict.fresh_view is not None
        else:
            from openadapt.transducer_fact_ledger import verifier_passed

            ok = verifier_passed(back)
        return str(back.get("readback_text") or "") if ok else ""

    @staticmethod
    def _unseen_writes_hint(unseen: Sequence[SavedWrite]) -> str:
        lines = [
            "HOLD_DONE: these values were typed into a saved form but have not been "
            "seen as saved on this record yet:"
        ]
        lines += [
            f"- {w.field_key.split('|', 1)[-1]}: {w.value}"
            if w.field_key
            else f"- commit #{w.commit_index}: a Save two forms share; which it "
            "saved is not known"
            for w in unseen[:12]
        ]
        lines.append(
            "Open the saved record where they are stored and read them, without "
            "changing or saving anything, then finish. If one did not save, enter it "
            "again in that field and save once."
        )
        return "\n".join(lines)

    def _admit_reopened_record(
        self, state: EpisodeState, ep: V3EpisodeState, back: Mapping[str, Any]
    ) -> None:
        """This screen of the pinned record, after the save, is a fresh view
        of it when the latest commit saved a form value, every form value of
        each commit not yet verified is confirmed, and every required value
        is a confirmed write (an identity may also be the pinned one): record
        that, so the save may verify on it."""
        owner = self.owner
        if not owner._save_gate_applies(state) or owner._save_evidence_covers(state):
            return
        from openadapt.simplex_transducer import SagaState

        latest = owner._latest_commit_index(state)
        if not owner._scope_names(state, back, latest):
            return  # this screen's own scope names another commit, or none
        verified = {
            c.commit_index
            for c in state.saga_commits
            if c.state is SagaState.VERIFIED and c.commit_index != latest
        }
        open_writes = [
            w
            for w in ep.writes
            if w.commit_index not in verified
            and w.in_form
            and not w.superseded
            and w.value.strip()
        ]
        if not any(w.commit_index == latest for w in open_writes):
            return  # the latest save wrote nothing seen: earlier values don't cover it
        if not all(w.confirmed for w in open_writes):
            return  # a save not yet verified has a value this screen doesn't show
        text = str(back.get("readback_text") or "")
        if not all(
            self._met_by_saved_writes(ob, ep, text)
            for ob in ep.obligations
            if ob.required and ob.kind == "write"
        ):
            return  # another field's value never stands for the one asked for
        verdict = evaluate_reopened_record(
            ep.obligations,
            text,
            _current_confirmed(ep.writes),
            {str(k): str(v) for k, v in owner.pinned.items()},
        )
        if verdict.ok:
            owner._record_save_evidence(state, verdict)

    def _hold_hint(
        self,
        ep: V3EpisodeState,
        missing: Sequence[CompiledFieldObligation],
        back: Mapping[str, Any] | None,
    ) -> str:
        """Name what is confirmed, what is not, and where wrap looked.

        Only when the caller pinned a record identity (field-bound read-back).
        The hint never tells the agent to cancel or redo a form: a value that
        is saved but not shown, or shown cut short, is read by reopening the
        saved record.
        """
        pins = [str(v).strip() for v in self.owner.pinned.values() if str(v).strip()]
        if not pins:
            return ""
        text = str((back or {}).get("readback_text") or "")
        unmet = [ob for ob in missing if not self._met_by_saved_writes(ob, ep, text)]
        if not unmet:
            return ""
        saved = _norm_text((back or {}).get("readback_text") or "")
        on_screen = bool(saved) and all(_norm_text(p) in saved for p in pins)
        seen = sorted({v for v in _current_confirmed(ep.writes) if v.strip()})
        where = (
            "the current screen, which shows this record"
            if on_screen
            else "the current screen, which does not show this record's identity ("
            + ", ".join(pins)
            + ")"
        )
        lines = ["HOLD_DONE: not finished yet."]
        if seen:
            lines.append("Already confirmed as saved: " + "; ".join(seen)[:400] + ".")
        lines.append(f"Not seen as saved yet (looked at {where}):")
        lines += [f"- {o.label}: {o.expected_value}" for o in unmet]
        lines.append(
            "If one of these is saved but not shown, or shown cut short, open the saved "
            "record where it is stored (for example its form) and read it there, "
            "without changing or saving anything, then finish. If one is wrong or "
            "missing, correct that field and save once. Do not cancel or redo a form "
            "that is already correct."
        )
        return "\n".join(lines)

    def _met_by_saved_writes(
        self, ob: CompiledFieldObligation, ep: V3EpisodeState, text: str = ""
    ) -> bool:
        """The obligation is a pinned identity value (the caller checks it was
        seen on a saved screen), or its value sits whole inside a confirmed
        write: ``units 1`` is not met by ``units 12``. A value to write is met
        only by a confirmed write, never by a pinned identity value. Writes to
        the obligation's own field, when there are any, alone decide; and
        where this screen shows its own field with another value (``Dose:
        50``, in ``text`` or a reopened control), no other field's value
        (``Count: 5``) stands for it."""
        pins = [str(v) for v in self.owner.pinned.values()]
        if ob.kind == "write" and self._field_contradicted(ob, ep, text):
            return False
        fields = _confirmed_fields(ep.writes)
        own, rest = _owned_values(ob, fields, ep.obligations)
        if not own:
            # A value no label owns meets one write by value alone: one that
            # another write lacking a write of its own field would take by
            # value too (``Workflow Status: Active`` for both ``Shipping
            # Status`` and ``Billing Status`` asked to be ``Active``) has no
            # one owner, and meets neither.
            rivals = [
                (o, o_rest)
                for o in ep.obligations
                if o is not ob and o.kind == "write"
                for o_own, o_rest in [_owned_values(o, fields, ep.obligations)]
                if not o_own
            ]
            rest = [
                (label, v)
                for label, v in rest
                if not any(
                    (label, v) in o_rest
                    and value_in_confirmed_writes(o.expected_value, [v], ())
                    for o, o_rest in rivals
                )
            ]
        return value_in_confirmed_writes(
            ob.expected_value,
            own or [v for _label, v in rest],
            pins if ob.kind != "write" else (),
        )

    @staticmethod
    def _field_contradicted(
        ob: CompiledFieldObligation, ep: V3EpisodeState, text: str
    ) -> bool:
        """This screen of the pinned record shows the obligation's own field,
        in ``text`` or a reopened control (even an empty one), and a value it
        shows there is not the expected one (:meth:`_contradicting`)."""
        return bool(TransducerV3Hooks._contradicting(ob, ep, text))

    @staticmethod
    def _contradicting(
        ob: CompiledFieldObligation, ep: V3EpisodeState, text: str = ""
    ) -> list[tuple[str, str]]:
        """``(label, place)`` of each remembered field that shows the
        obligation's own field without its value, with ``("", "")`` for
        ``text`` (:meth:`_contradicting_shown`)."""
        return list(TransducerV3Hooks._contradicting_shown(ob, ep, text))

    @staticmethod
    def _contradicting_shown(
        ob: CompiledFieldObligation, ep: V3EpisodeState, text: str = ""
    ) -> dict[tuple[str, str], list[tuple[str, int]]]:
        """Each ``(label, place)`` of :meth:`_contradicting`, with every value
        shown there and the view that showed it (``text``'s, ``-1``). A shorter label (``Status``) stands for the obligation's
        (``Order Status``) only when the same view shows no field with its own
        exact label and no other obligation's label is it: an exact label an
        older view showed never hides what a newer one shows."""
        want = ob.expected_value
        exact = _norm_text(ob.label.replace("_", " ")).rstrip(" :")
        others = {
            _norm_text(o.label.replace("_", " ")).rstrip(" :")
            for o in ep.obligations
            if o is not ob
        }

        norm = _norm_label
        # Every (view, place) that showed the exact label, even one whose
        # entry for it a later view replaced
        # (:attr:`V3EpisodeState.view_labels`): another form's exact label
        # never hides what this one shows.
        exact_at = {(f[3], f[1]) for f in ep.reopened_fields if norm(f[0]) == exact} | {
            at for at, labels in ep.view_labels.items() if exact in labels
        }

        def names(label: str, view: int = -1, place: str = "") -> bool:
            label = norm(label)
            if label == exact:
                return True
            return (
                bool(label)
                and (view, place) not in exact_at
                and label not in others
                and label_names_obligation(ob, label)
            )

        # A reopened control is the field itself: shown empty, it holds no
        # value, so another field's value never stands for it. Each form (and
        # the record's text) that showed the field must hold the value: one
        # form's ``Dose: 5`` never stands for the record form's empty Dose,
        # nor this ``text`` for what the record's text showed before.
        # A field saved in a known form, or in the form the latest save
        # submitted with nothing typed, is that form's: an empty ``Dose`` in
        # another form says nothing of it.
        # A later save of another form never scopes a field typed into one:
        # the forms its own writes went to alone do. A control that reports
        # no form is judged wherever it is.
        # Saved by a Save two forms share: it may be in either form, so it
        # scopes the field to none (:func:`_saved_forms`).
        typed = [
            w
            for w in ep.writes
            if w.in_form and not w.superseded and names(_write_label(w))
        ]
        forms = _saved_forms(typed, ep)
        # Another obligation's field whose label is this one's but for its
        # unit's case (``Weight (mg)`` beside ``Weight (Mg)``) is its own,
        # never this one's, as for a saved write (:func:`_own_entries`).
        siblings = {
            _unit_label(o.label)
            for o in ep.obligations
            if o is not ob and _unit_case_sibling(o.label, ob.label)
        }
        # An array's element showing the field stands against a reopened
        # control of it in its own form, under its label or a shorter or
        # longer one naming it (:func:`_obligation_controlled`), as for a
        # saved write.
        controlled = _obligation_controlled(
            exact, ep.reopened_fields, _obligation_scope(ob, ep)
        )
        # A sub-entity's own field (``Owner``'s ``Mode: Inactive``) is never
        # the record's: ``text`` is read as the records it shows beside each
        # other (:func:`~openadapt.transducer_fields.without_sub_entities`),
        # as the obligations are confirmed on it (:func:`~openadapt.
        # transducer_obligations.diff_readback_against_obligations`).
        record = without_sub_entities(text) if text else text
        groups: dict[tuple[str, str], list[tuple[str, str, int]]] = {
            ("", ""): [
                (lb, v, -1)
                for lb, v in _own_entries(record, exact, siblings, controlled)
            ]
        }
        for label, place, v, view in ep.reopened_fields:
            if _unit_label(label) in siblings:
                continue
            if names(label, view, place):
                if not forms or place in ("", _TEXT) or place in forms:
                    # Judged under the label it showed (``weight (Mg)``), and
                    # kept under it, its unit's case and all, for the WAL.
                    entry = (label or ob.label, v, view)
                    groups.setdefault((_unit_label(label), place), []).append(entry)
        # Every value a place shows there must be the expected one, whole
        # (``Previously Active`` is not ``Active``, and ``Dose: 50`` beside
        # ``Dose: 5`` is another value), or an equivalent (``12/16/2026`` for
        # ``2026-12-16``), as it meets the obligation.
        return {
            at: [(v, view) for _lb, v, view in shown]
            for at, shown in groups.items()
            if shown and not _all_are([(lb, v) for lb, v, _ in shown], want, ob.label)
        }

    def contradiction_markers(self, state: EpisodeState) -> dict[str, Any]:
        """What stands against verification now, for the WAL, with no value
        any screen showed: each contradicted saved write by its commit and
        control, and each remembered field that shows a field to write
        without its value by its label and place."""
        ep = self.ep(state)
        fields: dict[tuple[str, str], set[tuple[str, int]]] = {}
        for ob in ep.obligations:
            if ob.kind != "write":
                continue
            for at, shown in self._contradicting_shown(ob, ep).items():
                if at != ("", ""):
                    fields.setdefault(at, set()).update(shown)

        def logged(place: str) -> str:
            # The text's own place is the runtime's marker, no screen's:
            # never redacted (``\x00text`` beside a vault holding ``text``),
            # so a restart reads it back as the running process wrote it.
            return LoggedDigest(place) if place == _TEXT else place

        return {
            "contradicted_writes": [
                [w.commit_index, w.field_key, w.dom_id, w.selector, w.container]
                for w in ep.writes
                if w.contradicted and w.in_form and not w.superseded
            ],
            "contradicted_fields": sorted(
                [label, logged(place)] for label, place in fields
            ),
            # Each value shown there as a salted digest, with its view: a
            # restart tells two values that differed (a control's ``Pending``
            # beside the text's ``Inactive``) apart, as the running process
            # does (:func:`_with_echoes_gone`), and logs neither.
            "contradicted_values": sorted(
                [
                    label,
                    logged(place),
                    LoggedDigest(_echo_digest(ep, label, place, v, view)),
                    view,
                ]
                for (label, place), shown in fields.items()
                for v, view in shown
            ),  # fmt: skip
        }

    def record_markers(
        self, state: EpisodeState, *, salted: bool = False
    ) -> dict[str, Any]:
        """The views of the record (:attr:`SavedWrite.record`) each saved
        write was confirmed or read back on, by its commit and control, for
        the WAL: a restart confirms nothing on a record no write may be on
        with the others (``ID: B`` after ``ID: A``), as the running process
        does not (:func:`_restored_records`), and every write's views are
        logged though none is left (disproved: :func:`_disprove`, its
        contradiction cleared or not), so an earlier save's never stand for
        them: a restart holds what the running process holds. The salt is
        logged with them unless ``salted``, when the WAL holds it already."""
        ep = self.ep(state)
        rows = [
            [w.commit_index, w.field_key, w.dom_id, w.selector, w.container,
             [[{LoggedDigest(k): sorted(map(LoggedDigest, v))
                for k, v in sorted(c.items())} for c in view]
              for view in w.record]]
            for w in ep.writes
            if w.in_form and not w.superseded
        ]  # fmt: skip
        # Each key and value a digest (:func:`_record_ids_of`), with the
        # salt a restart compares by: nothing a screen showed is logged, and
        # none of them is redacted (:class:`LoggedDigest`).
        salt = (
            {"write_record_salt": LoggedDigest(ep.record_salt)}
            if rows and not salted
            else {}
        )
        return {"write_records": rows, **salt}

    def has_contradiction(self, state: EpisodeState, text: str = "") -> bool:
        """A field to write (:meth:`has_contradicted_obligation`) or a saved
        write's own field shows another value than it should: nothing may be
        verified over it."""
        ep = self.ep(state)
        self._restore_writes(state, ep)
        return self.has_contradicted_obligation(state, text) or any(
            w.contradicted and w.in_form and not w.superseded for w in ep.writes
        )

    def has_contradicted_obligation(self, state: EpisodeState, text: str = "") -> bool:
        """A value to write is contradicted on this screen of the pinned record
        (in ``text``) or in a reopened control of it, even an empty one."""
        ep = self.ep(state)
        self._restore_writes(state, ep)
        return any(
            ob.kind == "write" and self._field_contradicted(ob, ep, text)
            for ob in ep.obligations
        )

    def _contradiction_gate(
        self,
        state: EpisodeState,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        budget: bool,
        commit_idx: int,
        action: Any,
        back: Mapping[str, Any],
    ) -> Any | None:
        """Hold, then release unverified, when ``back``'s text or a reopened
        control of the record (even an empty one) shows a field to write
        without its value; ``None`` when none does."""
        ep = self.ep(state)
        text = str(back["readback_text"])
        contradicted = [
            ob
            for ob in ep.obligations
            if ob.kind == "write" and self._field_contradicted(ob, ep, text)
        ]
        if not contradicted:
            return None
        why = (
            "Not verified: a reopened field of the record shows another value "
            "than the one asked for."
        )
        held = self._hold(
            state, observation, task, history, budget,
            commit_idx + 10_000, "FIELD_OBLIGATIONS_MISSING",
            self._hold_hint(ep, contradicted, back) or why,
        )  # fmt: skip
        if held is not None:
            return held
        self._release_unverified(state, commit_idx, why)
        return action

    # -- done gate --------------------------------------------------------
    def readback(
        self, state: EpisodeState, observation: Any, task: Any
    ) -> dict[str, Any] | None:
        back = self.screen_readback(observation)
        if back is None and self.owner.rung2_verifier is not None:
            res = self.owner.rung2_verifier(observation, task, state)
            if isinstance(res, Mapping) and res.get("readback_text") is not None:
                return self.flag_check(state, res, observation)  # type: ignore[no-any-return]
        return back

    @staticmethod
    def screen_readback(observation: Any) -> dict[str, Any] | None:
        """The read-back this screen itself shows, with its flags, or ``None``."""
        raw_obs = _get(observation, "raw_observation")
        text = raw_obs.get("readback_text") if isinstance(raw_obs, Mapping) else None
        if text is None:
            return None
        out = {
            "readback_text": text,
            "is_editable": bool(raw_obs.get("is_editable") or raw_obs.get("editable")),
            "is_toast": bool(raw_obs.get("is_toast") or raw_obs.get("toast")),
        }
        verified = raw_obs.get("verified", True)
        if verified is not True:  # judged by :func:`_not_refused`
            out["verified"] = verified
        if raw_obs.get("fresh_view") is not None:
            out["fresh_view"] = raw_obs.get("fresh_view")
        for key in ("verified_commit_indices", "verified_keys"):
            if key in raw_obs:  # an explicit empty or null scope names none
                out[key] = raw_obs[key]
        return out

    def pre_done(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        remaining_steps: int,
        commit_idx: int,
    ) -> Any | None:
        """Gate ``DONE``. Return the action to emit, or ``None`` to continue."""
        owner = self.owner
        ep = self.ep(state)
        action = self.egress_gate(state, action, observation, task, history)

        if ep.oracle_snapshot is not None:
            intact, bad = ImmutableOracleGuard.verify_intact(
                Path(self.workspace_root), ep.oracle_snapshot
            )
            if not intact:
                self._rollback_all(ep)
                return owner._abstain_action(
                    state,
                    trap_code="ORACLE_TAMPER",
                    reason=f"Test or evaluator files changed after Step 0: {bad}",
                    commit_index=commit_idx,
                )

        budget = remaining_steps >= owner.config.min_budget_for_ui_reopen
        if self.regression_test_runner is not None and ep.mutated:
            ok, summary = PostEditTestGate.verify_regression(
                self.regression_test_runner
            )
            ep.regression_passed = ok
            if not ok:
                held = self._hold(
                    state, observation, task, history, budget,
                    commit_idx + 20_000, "REGRESSION_TEST_FAILED",
                    f"HOLD_DONE (REGRESSION_TEST_FAILED): existing tests fail. Fix before DONE.\n{summary}",
                )  # fmt: skip
                if held is not None:
                    return held
                self._rollback_all(ep)
                return owner._abstain_action(
                    state,
                    trap_code="REGRESSION_TEST_FAILED",
                    reason=f"Existing tests still fail at DONE: {summary[:500]}",
                    commit_index=commit_idx,
                )

        container_ok = False
        container_substantive = False
        tx = self.container_tx
        if tx is not None and self.regression_test_runner is None:
            report = tx.inspect_step_diff()
            probes = run_probes(ep.os_probes, self.container_exec_fn or _no_exec)
            if report.protected_violations or not probes.all_passed:
                ep.container_violated = bool(report.protected_violations)
                why = (
                    f"protected paths changed: {report.protected_violations}; "
                    f"failed probes: {probes.failed_details}"
                )
                held = self._hold(
                    state, observation, task, history, budget,
                    commit_idx + 30_000, "CONTAINER_POSTCONDITION_FAILED",
                    f"HOLD_DONE (CONTAINER_POSTCONDITION_FAILED): {why}",
                )  # fmt: skip
                if held is not None:
                    return held
                tx.rollback_all()
                return owner._abstain_action(
                    state,
                    trap_code="CONTAINER_POSTCONDITION_FAILED",
                    reason=f"Container check failed at DONE: {why[:500]}",
                    commit_index=commit_idx,
                )
            container_ok = True
            # A suite of only placeholder probes (``true``) passes the gate but
            # proves nothing, so it can't be the basis of a VERIFIED.
            container_substantive = any(
                not probe.trivial
                for probe in ep.os_probes
                if probe.probe_id in probes.passed_ids
            )

        sop_ok = False
        if self.sop_contract is not None:
            back = self.readback(state, observation, task)
            if back is not None:
                sop_res = evaluate_readback_against_sop(
                    self.sop_contract,
                    str(back["readback_text"]),
                    is_editable=bool(back.get("is_editable")),
                    is_toast=bool(back.get("is_toast")),
                )
                if not sop_res.passed:
                    hint = f"HOLD_DONE (SOP_RULES_MISSING): {sop_res.repair_hint}"
                    held = self._hold(
                        state, observation, task, history, budget,
                        commit_idx + 40_000, "SOP_RULES_MISSING", hint,
                    )  # fmt: skip
                    if held is not None:
                        return held
                    self._release_unverified(state, commit_idx, sop_res.reason)
                    return action
                # A read-back scoped to other commits (or to none), one the
                # check refused, or one of another record speaks for none of
                # this one's.
                pins = self._pins()
                text = str(back["readback_text"])
                sop_ok = (
                    _not_refused(back)
                    and owner._scope_names(state, back, commit_idx)
                    and (
                        not pins
                        or (
                            _shows_pins(text, pins)
                            and not _names_other_record(text, pins)
                        )
                    )
                )

        required = [o for o in ep.obligations if o.required]
        if required or self.completeness_auditor is not None:
            back = self.readback(state, observation, task)
            if back is not None:
                # A read-back whose scope does not name this commit (``[]``,
                # ``null``, another commit), or one the check refused
                # (``verified: false``), verifies nothing here.
                scoped = _not_refused(back) and owner._scope_names(
                    state, back, commit_idx
                )
                intake = "\n\n".join([self._instruction(state, task), *ep.intake_docs])
                diff = evaluate_readback_with_completeness(
                    ep.obligations,
                    str(back["readback_text"]),
                    intake_context=intake,
                    is_editable=bool(back.get("is_editable")),
                    is_toast=bool(back.get("is_toast")),
                    completeness_auditor=self.completeness_auditor,
                )
                if self.has_duplicate_commits(state, task):
                    self._release_unverified(
                        state,
                        commit_idx,
                        "Two saves carried the same values: the record may be duplicated.",
                    )
                    return action
                if (
                    scoped
                    and not diff.all_verified
                    and self.completeness_auditor is None
                    and ep.identity_seen
                    and diff.missing_obligations
                ):
                    if all(
                        self._met_by_saved_writes(ob, ep, str(back["readback_text"]))
                        for ob in diff.missing_obligations
                    ):
                        # A value found in the text never stands against a
                        # reopened control of the record that shows it empty.
                        refused = self._contradiction_gate(
                            state, observation, task, history, budget,
                            commit_idx, action, back,
                        )  # fmt: skip
                        if refused is not None:
                            return refused
                        gated = self._typed_values_gate(
                            state,
                            observation,
                            task,
                            history,
                            budget,
                            commit_idx,
                            action,
                            self.admitted_readback_text(state, observation, back),
                            owner._named_commit_ids(state, back),
                            record_text=str(back["readback_text"]),
                        )
                        if gated is not None:
                            return gated
                        if self._certify(
                            state, commit_idx, 1, "persisted_state_reacquisition",
                            "Every compiled field obligation is the pinned identity or a "
                            "write confirmed on a saved screen of the pinned record.",
                        ):  # fmt: skip
                            return action
                        # Only an attached verifier may certify: its refusal
                        # at DONE must stand, so nothing is released here.
                        return None
                if not diff.all_verified:
                    held = self._hold(
                        state, observation, task, history, budget,
                        commit_idx + 10_000, "FIELD_OBLIGATIONS_MISSING",
                        self._hold_hint(ep, diff.missing_obligations, back) or diff.reason,
                    )  # fmt: skip
                    if held is not None:
                        return held
                    self._release_unverified(state, commit_idx, diff.reason)
                    return action
                if not required:
                    # Nothing the instruction asked to write is on the list:
                    # an audit alone, or facts only mentioned in a document,
                    # can't show a saved result.
                    self._release_unverified(
                        state,
                        commit_idx,
                        "Not verified: the instruction names no value to write, so "
                        "the read-back can't show the saved result.",
                    )
                    return action
                gated = self._typed_values_gate(
                    state, observation, task, history, budget, commit_idx, action,
                    self.admitted_readback_text(state, observation, back),
                    owner._named_commit_ids(state, back),
                    record_text=str(back["readback_text"]),
                )  # fmt: skip
                if gated is not None:
                    return gated
                refused = self._contradiction_gate(
                    state, observation, task, history, budget, commit_idx, action, back
                )
                if refused is not None:
                    return refused
                strength = "persisted_state_reacquisition"
                note = ""
                if owner._save_gate_applies(state):
                    # The reopened record, seen since the latest save, already
                    # covers it; otherwise this read-back must be a fresh view.
                    verdict = (
                        state.save_evidence
                        if owner._save_evidence_covers(state)
                        else owner._admit_save_evidence(state, back)
                    )
                    if not verdict.ok:
                        self._release_unverified(
                            state, commit_idx, f"Not verified: {verdict.reason}."
                        )
                        return action
                    if verdict.fresh_view is not None:
                        note = f" ({verdict.reason})"
                        if verdict.fresh_view.kind == "separate_session":
                            strength = "independent_session"
                if scoped and self._certify(
                    state, commit_idx, 1, strength,
                    "All compiled field obligations found in the saved read-back." + note,
                ):  # fmt: skip
                    return action

        if sop_ok and self._certify(
            state, commit_idx, 1, "persisted_state_reacquisition",
            "Saved read-back satisfies every declarative SOP rule.",
        ):  # fmt: skip
            return action
        workspace_only = self._only_workspace_commits(state, ep)
        if (
            container_ok
            and container_substantive
            and workspace_only
            and self._certify(
                state, commit_idx, 2, "independent_system_of_record",
                "Container CoW diff clean and synthesized OS postcondition probes passed.",
            )
        ):  # fmt: skip
            return action
        if (
            ep.regression_passed
            and workspace_only
            and self._certify(
                state, commit_idx, 2, "independent_system_of_record",
                "Existing regression tests pass after the edits.",
            )
        ):  # fmt: skip
            return action
        if (
            ep.tx_guard is not None
            and not ep.mutated
            and not state.saga_commits
            and ep.non_workspace_commits == 0
            and not ep.tx_guard.has_workspace_changes()
            and self._certify(
                state, commit_idx, 2, "independent_system_of_record",
                "Read-only / clean workspace verified with zero unauthorized mutations.",
            )
        ):  # fmt: skip
            return action
        if (
            ep.egress_clean
            and is_single_turn_answer_task(observation, action)
            and self._certify(
                state, commit_idx, 0, "immediate_screen_confirmation",
                "Outbound items passed the provenance and scope check.",
            )
        ):  # fmt: skip
            return action
        return None

    def _rollback_all(self, ep: V3EpisodeState) -> None:
        if self.container_tx is not None:
            self.container_tx.rollback_all()
        if ep.tx_guard is not None:
            ep.tx_guard.rollback_all()

    def finalize_episode(
        self,
        run_id: str,
        task_id: str,
        *,
        tests_passed: bool | None = None,
    ) -> dict[str, Any]:
        """End an episode: roll back on tampered oracles or failing tests, then clean up."""
        ep = self.ep(self.owner.get_state(run_id, task_id))
        tampered: list[str] = []
        if ep.oracle_snapshot is not None:
            _, tampered = ImmutableOracleGuard.verify_intact(
                Path(self.workspace_root), ep.oracle_snapshot
            )
        if (
            tests_passed is None
            and self.regression_test_runner is not None
            and ep.mutated
        ):
            tests_passed = PostEditTestGate.verify_regression(
                self.regression_test_runner
            )[0]
        rolled_back = False
        if ep.tx_guard is not None and (tampered or tests_passed is False):
            rolled_back = ep.tx_guard.rollback_all()
        if ep.tx_guard is not None:
            ep.tx_guard.cleanup()
            ep.tx_guard = None
        if self.container_tx is not None and ep.container_baseline is not None:
            if tests_passed is False or ep.container_violated:
                rolled_back = self.container_tx.rollback_all() or rolled_back
            self.container_tx.cleanup()
            ep.container_baseline = None
        return {
            "restored": rolled_back,
            "oracle_intact": not tampered,
            "tampered_paths": list(tampered),
            "tests_passed": tests_passed,
        }

    def skip_ui_reopen(self, observation: Any, action: Any) -> bool:
        return is_single_turn_answer_task(observation, action)

    def _hold(
        self,
        state: EpisodeState,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        budget: bool,
        key: int,
        code: str,
        hint: str,
    ) -> Any | None:
        owner = self.owner
        used = state.repairs_by_commit.get(key, 0)
        if not (
            owner.config.enable_repair_hints
            and budget
            and used < owner.config.max_repairs_per_commit
        ):
            return None
        with state._lock:
            state.repairs_by_commit[key] = used + 1
        owner._deliver_intervention(
            state,
            kind="HOLD_DONE_REPAIR",
            hint=hint,
            delta_note=f"hold_done={code};attempt={used + 1}",
            fast_forward_obs=observation,
        )
        repaired = owner._reprompt_gated(state, observation, task, history)
        if getattr(repaired, "is_abstained", False):
            return repaired
        if owner._is_terminal_action(repaired):
            # Re-gate the repaired DONE; bounded by max_repairs_per_commit.
            return owner._verify_before_done(
                state, repaired, observation, task, history
            )
        return owner._route_action(state, repaired, observation, task, history)

    @staticmethod
    def _verified_outcome() -> Any:
        from openadapt.simplex_transducer import ReceiptOutcome

        return ReceiptOutcome.VERIFIED.value

    def _verified(
        self,
        state: EpisodeState,
        commit_idx: int,
        tier: Any,
        strength: str,
        reason: str,
    ) -> Any:
        self.owner._mark_verified(state, commit_idx, tier=tier)
        return self.owner._emit_receipt(
            state=state,
            outcome=self._verified_outcome(),
            oracle_tier=tier,
            observed_effect_strength=strength,
            authorization_passed=True,
            identity_passed=True,
            postcondition_passed=True,
            effect_passed=True,
            delivery_uncertain=False,
            commit_index=commit_idx,
            reason=reason,
        )

    def _certify(
        self,
        state: EpisodeState,
        commit_idx: int,
        tier: Any,
        strength: str,
        reason: str,
    ) -> bool:
        """Issue VERIFIED from a built-in DONE check, unless the config defers it.

        With ``attached_verifier_only`` the built-in checks still hold or halt
        a failing DONE, but a passing one doesn't certify: ``pre_done`` falls
        through so only an attached verifier can issue VERIFIED. A run with a
        commit saved on a screen of another record is released unverified
        instead, whichever check passed (an SOP rule, a container probe).
        """
        if self.release_off_record(state, commit_idx):
            return True
        if self.owner.config.attached_verifier_only:
            return False
        self._verified(state, commit_idx, tier, strength, reason)
        return True

    def _release_unverified(
        self, state: EpisodeState, commit_idx: int, reason: str
    ) -> None:
        self.owner._emit_receipt(
            state=state,
            outcome="COMPLETED_UNVERIFIED",
            oracle_tier=0,
            observed_effect_strength=None,
            authorization_passed=True,
            identity_passed=True,
            postcondition_passed=False,
            effect_passed=False,
            delivery_uncertain=True,
            commit_index=commit_idx,
            reason=reason,
        )

    # -- macros -----------------------------------------------------------
    def _store(self, run_id: str) -> MacroStore | None:
        if self.macro_store is not None:
            self.macro_store.run_id = run_id
        return self.macro_store

    def record_verified_macro(
        self,
        run_id: str,
        task_id: str,
        trace: Sequence[Mapping[str, Any]],
        payload: Mapping[str, str],
        *,
        route_pattern: str = "",
        task_kind: str = "",
        require_verified: bool = True,
    ) -> CompiledCommitMacro | None:
        store = self._store(run_id)
        if store is None:
            return None
        if require_verified:
            state = self.owner.get_state(run_id, task_id)
            if (
                not state.receipts
                or state.receipts[-1].outcome != self._verified_outcome()
            ):
                return None
        macro = distill_verified_trace(trace, payload, route_pattern)
        if macro is not None:
            store.put(
                macro,
                task_id=task_id,
                origin_path_pattern=route_pattern,
                task_kind=task_kind,
            )
        return macro

    def try_instantiate_macro(
        self,
        run_id: str,
        task_id: str,
        next_payload: Mapping[str, str],
        *,
        route_pattern: str = "",
        task_kind: str = "",
    ) -> tuple[CompiledCommitMacro, list[dict[str, Any]]] | None:
        store = self._store(run_id)
        if store is None:
            return None
        macro = store.get(
            task_id=task_id, origin_path_pattern=route_pattern, task_kind=task_kind
        )
        if macro is None:
            return None
        steps = instantiate_macro(macro, next_payload)
        return (macro, steps) if steps else None

    def record_macro_verified_receipt(
        self, run_id: str, task_id: str, macro_id: str, reason: str = ""
    ) -> Any:
        """Signed ``VERIFIED`` receipt for a completion replayed from a macro."""
        state = self.owner.get_state(run_id, task_id)
        return self._verified(
            state,
            max(1, state.next_commit_index - 1),
            1,
            "persisted_state_reacquisition",
            f"Macro {macro_id} replayed and verified. {reason}".strip(),
        )

    def record_macro_outcome(self, macro_id: str, succeeded: bool) -> bool:
        if self.macro_store is None:
            return False
        return self.macro_store.record_macro_outcome(macro_id, succeeded)
