"""Monotone fact ledger, form-commit latch and modality check for ``SimplexTransducer``.

* ``MonotoneFactLedger`` keeps the atomic facts a verification has proven, one
  view at a time. A fact proven on one view stays proven while the agent visits
  another, so a check that needs two views never ping-pongs between them. A
  later state-changing action clears the facts it can invalidate. The ledger
  also remembers whether the last commit was verified with no state change
  since, so a second DONE cannot downgrade that commit.
* ``FormCommitLatch`` remembers a submit once a later observation shows the
  screen changed. Submitting the same (or near-identical) text on the same
  control again is caught before it runs.
* ``is_non_gui_modality`` says when an observation positively comes from a
  tool, shell or API surface with no screen, so GUI-only nudges stay quiet.

Nothing here names an application. Facts, controls and channels are whatever
the observation and the task carry.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openadapt.transducer_quantity import (
    _PROSE_UNITS,
    _SIGN,
    _UNIT,
    _is_unit,
    _quantities,
    _unit_as_compared,
    spaced_quantities,
    uri_list,
)
from openadapt.transducer_shell_and_egress import ImmutableOracleGuard
from openadapt.transducer_v3_runtime import (
    _plan_fields,
    _plan_submit,
    _unit_label,
    observation_state_prefix,
)

if TYPE_CHECKING:  # pragma: no cover
    from openadapt.simplex_transducer import (
        EpisodeState,
        SimplexTransducer,
        TransducerReceipt,
    )

__all__ = [
    "FactLedgerHooks",
    "FormCommitLatch",
    "LatchedSubmit",
    "LedgerFact",
    "MonotoneFactLedger",
    "VerifiedCommit",
    "fact_descriptions",
    "frame_digest",
    "is_non_gui_modality",
    "observed_facts",
    "required_fact_ids",
    "submit_control_key",
    "submit_text",
]

_GUI_CHANNELS: tuple[str, ...] = (
    "screenshot",
    "screenshot_path",
    "screenshot_bytes",
    "pixels",
    "image",
    "accessibility_tree",
    "a11y_tree",
    "ax_tree",
    "dom",
    "dom_html",
    "dom_elements",
    "dom_state_hash",
    "url",
    "window_title",
)
_NON_GUI_CHANNELS: tuple[str, ...] = (
    "stdout",
    "stderr",
    "terminal_output",
    "cli_output",
    "tool_output",
    "tool_result",
    "tool_results",
    "api_response",
)
_GUI_MODALITIES: frozenset[str] = frozenset(
    {"gui", "web", "browser", "desktop", "screen", "vision", "pixels"}
)
_NON_GUI_MODALITIES: frozenset[str] = frozenset(
    {"cli", "shell", "terminal", "api", "tool", "tools", "text", "headless"}
)
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_LATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "by",
        "for",
        "in",
        "is",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
    }
)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _episode_reached_commit(state: Any) -> bool:
    """Return whether this episode reached at least one commit boundary.

    True once a commit index advanced, a write-ahead record exists (including
    one resumed from an earlier process), or a commit awaits verification.
    """
    return (
        int(_get(state, "next_commit_index", 1) or 1) > 1
        or bool(_get(state, "saga_commits", None))
        or bool(_get(state, "pending_verification", False))
    )


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, bytes, Mapping, list, tuple, set)):
        return len(value) > 0
    return True


def _channel_present(observation: Any, names: Iterable[str]) -> bool:
    raw = _get(observation, "raw_observation")
    for name in names:
        if _has_value(_get(observation, name)):
            return True
        if isinstance(raw, Mapping) and _has_value(raw.get(name)):
            return True
    return False


def is_non_gui_modality(observation: Any) -> bool:
    """True when the observation is positively a non-screen (tool/CLI/API) one.

    An explicit ``modality`` field decides first. Otherwise the observation
    must carry no DOM, accessibility tree, screenshot or pixels **and** carry a
    tool, shell or API output channel. An observation with no channel at all
    is unknown, not non-GUI, so supervision stays on for it. A ``url`` counts
    as a screen, so an API observation that carries its endpoint URL needs an
    explicit ``modality`` to be treated as non-GUI.
    """
    if observation is None:
        return False
    raw = _get(observation, "raw_observation")
    modality = _get(observation, "modality")
    if modality is None and isinstance(raw, Mapping):
        modality = raw.get("modality")
    if modality is not None:
        label = str(getattr(modality, "value", modality)).strip().lower()
        if label in _NON_GUI_MODALITIES:
            return True
        if label in _GUI_MODALITIES:
            return False
    if _channel_present(observation, _GUI_CHANNELS):
        return False
    return _channel_present(observation, _NON_GUI_CHANNELS)


def frame_digest(observation: Any) -> str:
    """Screen identity: URL path plus a hash of the DOM, tree or pixels.

    Uses ``observation_state_prefix`` when it has a DOM hash; otherwise hashes
    the accessibility tree, window title or screenshot. Only the path when no
    content is present, and empty when the observation carries neither.
    """
    prefix = observation_state_prefix(observation)
    if "#" in prefix:
        return prefix
    raw = _get(observation, "raw_observation")
    for name in ("state_hash", "accessibility_tree", "a11y_tree", "screenshot"):
        value = _get(observation, name)
        if not _has_value(value) and isinstance(raw, Mapping):
            value = raw.get(name)
        if not _has_value(value):
            continue
        if isinstance(value, bytes):
            blob = value
        elif isinstance(value, str):
            blob = value.encode()
        else:
            blob = json.dumps(value, sort_keys=True, default=str).encode()
        title = str(_get(observation, "window_title", "") or "")
        blob = title.encode() + b"\x1f" + blob
        return f"{prefix}#{hashlib.sha256(blob).hexdigest()[:12]}"
    return prefix


@dataclass(frozen=True)
class LedgerFact:
    """One atomic predicate proven true on one observed view."""

    predicate_id: str
    description: str
    verified_step: int
    frame_digest: str
    invalidated_on_mutation: bool = True


@dataclass(frozen=True)
class VerifiedCommit:
    """The last commit an oracle verified, and how strongly."""

    commit_index: int
    verified_step: int
    tier: int
    sequence: int


@dataclass
class MonotoneFactLedger:
    """Facts proven across views, cleared only by a later state-changing action."""

    _facts: dict[str, LedgerFact] = field(default_factory=dict)
    _verified_commit: VerifiedCommit | None = None
    _last_mutation_commit: int | None = None
    _last_mutation_step: int | None = None
    _mutation_digest: str = ""
    _requested: frozenset[str] | None = None
    _sequence: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def _tick(self) -> int:
        self._sequence += 1
        return self._sequence

    def record_fact(
        self,
        predicate_id: str,
        description: str,
        step_index: int,
        frame_digest: str,
        *,
        invalidated_on_mutation: bool = True,
    ) -> bool:
        """Lock ``predicate_id`` TRUE; refuse proof read off the mutating screen.

        Returns whether the fact is now held. A fact whose content-hashed
        ``frame_digest`` equals the screen the last state-changing action ran
        on is refused: that screen is where the change was made, not a view of
        its result. A path-only digest cannot tell two screens apart, so it is
        not refused.
        """
        key = str(predicate_id).strip()
        if not key:
            return False
        with self._lock:
            digest = str(frame_digest or "")
            if "#" in digest and digest == self._mutation_digest:
                return False
            if key not in self._facts:
                self._facts[key] = LedgerFact(
                    predicate_id=key,
                    description=str(description or key),
                    verified_step=int(step_index),
                    frame_digest=digest,
                    invalidated_on_mutation=invalidated_on_mutation,
                )
            self._tick()
            return True

    def invalidate_on_mutation(
        self,
        step_index: int,
        *,
        commit_index: int | None = None,
        frame_digest: str = "",
    ) -> list[str]:
        """Clear every fact a state-changing action at ``step_index`` can invalidate.

        Also drops the verified-commit memory: a new change has not been checked.
        Returns the predicate ids cleared.
        """
        with self._lock:
            cleared = [
                pid for pid, fact in self._facts.items() if fact.invalidated_on_mutation
            ]
            for pid in cleared:
                del self._facts[pid]
            self._verified_commit = None
            self._requested = None
            self._last_mutation_step = int(step_index)
            if commit_index is not None:
                self._last_mutation_commit = int(commit_index)
            self._mutation_digest = str(frame_digest or "")
            self._tick()
            return cleared

    def proven(self, predicate_id: str) -> LedgerFact | None:
        with self._lock:
            return self._facts.get(str(predicate_id).strip())

    def proven_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._facts)

    def unproven_facts(self, required_ids: Iterable[str]) -> list[str]:
        """The required predicates not yet proven, in the order given."""
        with self._lock:
            out: list[str] = []
            for pid in required_ids:
                key = str(pid).strip()
                if key and key not in self._facts and key not in out:
                    out.append(key)
            return out

    def request_unproven(self, required_ids: Iterable[str]) -> list[str]:
        """Unproven predicates worth asking for now; empty when asking again is a loop.

        The first request, and any request after more facts were proven, names
        the remaining predicates. Asking for the same set twice in a row means
        the last view proved nothing new, so it returns nothing.
        """
        with self._lock:
            missing = self.unproven_facts(required_ids)
            wanted = frozenset(missing)
            if not missing:
                return []
            if self._requested is not None and wanted >= self._requested:
                return []
            self._requested = wanted
            return missing

    def record_commit_verified(
        self, commit_index: int, step_index: int, *, tier: int
    ) -> bool:
        """Remember that ``commit_index`` was verified, if it is the latest change."""
        idx = int(commit_index)
        with self._lock:
            if self._last_mutation_commit is not None and idx < (
                self._last_mutation_commit
            ):
                return False
            prior = self._verified_commit
            if prior is not None and prior.commit_index == idx and prior.tier > tier:
                tier = prior.tier
            self._verified_commit = VerifiedCommit(
                commit_index=idx,
                verified_step=int(step_index),
                tier=int(tier),
                sequence=self._tick(),
            )
            return True

    def verified_commit(self) -> VerifiedCommit | None:
        with self._lock:
            return self._verified_commit

    def has_verified_commit_without_subsequent_mutation(self) -> bool:
        """True when the last commit was verified and nothing changed state since."""
        with self._lock:
            return self._verified_commit is not None


#: The mark of an unkeyed field's slot (:func:`_slotted`), never in a key.
_SLOT_MARK = "\x1a"


def _slotted(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Field -> the last value typed into it, of ``(field, value)`` pairs in
    typing order. Each value typed into a focused field no source names
    (key ``""``, :func:`_field_value`) keeps a slot of its own, in order
    (``UTC-5`` then ``unchanged`` are two fields), never the one before it:
    every such field's numbers, dates and signs are compared."""
    out: dict[str, str] = {}
    unkeyed = 0
    for f, v in pairs:
        if not f:
            f, unkeyed = f"{_SLOT_MARK}{unkeyed}", unkeyed + 1
        out[f] = v
    return out


def _semantic_tokens(text: str) -> frozenset[str]:
    """``text``'s words, lowercased but for a unit after a number (``5 Mg``,
    ``5Mg``), whose case is kept as :func:`~openadapt.transducer_v3_runtime.
    _norm_value` keeps it: ``5 mg`` after ``5 Mg`` is other content. Each
    field's value (:func:`_field_value`) is one token of its own, the last
    value typed into each field: see :meth:`FormCommitLatch.match`."""
    pairs = _slotted(_FIELD_VALUE_RE.findall(text or ""))
    text = _FIELD_VALUE_RE.sub(" ", text or "")
    raw = _TOKEN_RE.findall(text)
    out = set()
    for i, tok in enumerate(raw):
        low = tok.lower()
        if low in _LATCH_STOPWORDS:
            continue
        glued = re.fullmatch(r"\d+(\D+)", tok)
        unit = glued.group(1) if glued else tok if i and raw[i - 1].isdigit() else ""
        cased = _is_unit(unit) and unit.lower() not in _PROSE_UNITS
        out.add(tok if unit and cased else low)
    # Each number and its whole unit, compound ones too, its case kept
    # (``5 mg/dL`` is not ``5 mg/dl``): see :meth:`FormCommitLatch.match`.
    out.update(_QUANTITY_TOKEN + q for q in _quantity_list(text))
    # Each URI as URIs compare, its path, query, fragment or URN's NSS in
    # its own case (``https://a.test/Case`` is not ``https://a.test/case``,
    # ``urn:example:ABC`` not ``urn:example:abc``), held to as a quantity
    # is: see :meth:`FormCommitLatch.match`.
    out.update(_QUANTITY_TOKEN + u for u in uri_list(text))
    out.update(f"{_FIELD_TOKEN}{f}{_VALUE_MARK}{v}" for f, v in pairs.items())
    return frozenset(out)


def _punctuation_literal(text: str) -> str:
    """``text`` on one line when it holds no letter or digit (``/``, ``/!``),
    else ``""``: such a submit has no word to compare, so it is read exactly
    (:meth:`FormCommitLatch.match`)."""
    squashed = " ".join(str(text or "").split())
    return "" if any(ch.isalnum() for ch in squashed) else squashed


#: The mark of a quantity token (:func:`_quantity_list`), never a word's start.
_QUANTITY_TOKEN = "\x1d"

#: The mark of a field's value token (:func:`_field_value`).
_FIELD_TOKEN = "\x1c"

#: What :func:`_field_value` wraps a field and its value in.
_FIELD_MARK, _VALUE_MARK = "\x1e", "\x1f"
_FIELD_VALUE_RE = re.compile("\x1e([^\x1e\x1f]*)\x1f([^\x1e]*)\x1e")


def _quantity_list(text: str) -> list[str]:
    """Every ``number unit`` in ``text``, each time it is there, read as
    every check reads one (:func:`~openadapt.transducer_quantity._quantities`:
    a compound unit whole, ``123 mmol/L/day``; a currency sign before or
    after its amount, ``123 \u20ac``, ``\u20ac123``; a fraction, ``1/2 mg``),
    the number's sign and thousands groups and the unit's case kept:
    ``\u2212123 Mg`` is neither ``\u2212123 mg`` nor ``123 Mg``, and ``123
    Mmol/L/day`` is not ``123 mmol/L/day``."""
    return [f"{n} {_unit_as_compared(u)}" for n, u in _quantities(text)]


def _quantity_tokens(tokens: frozenset[str]) -> frozenset[str]:
    return frozenset(t for t in tokens if t.startswith(_QUANTITY_TOKEN))


def _field_tokens(tokens: frozenset[str]) -> frozenset[str]:
    return frozenset(t for t in tokens if t.startswith(_FIELD_TOKEN))


def _field_values(tokens: frozenset[str]) -> dict[str, str]:
    """Field -> the value typed into it, from its field tokens."""
    return dict(
        t[len(_FIELD_TOKEN) :].split(_VALUE_MARK, 1)
        for t in _field_tokens(tokens)
        if _VALUE_MARK in t
    )


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    union = a | b
    return len(a & b) / len(union) if union else 1.0


#: A number, date or quantity in a value, read whole: its sign, even right
#: after a letter (``UTC-5``, ``1e-5``, ``A-5``), every component of a date,
#: time or grouped number in order (``2026-12-09``, ``12/09/2026``,
#: ``1,123``, ``10:30``), and the unit after it, if any (``\u2212123 Mg``,
#: ``5 %``, ``37 \u00b0C``, ``.5 mg``). A number inside a word with no sign
#: (``PA1468922``) is none.
_STRUCTURED_RE = re.compile(
    rf"(?:(?<![\w.])|(?<=[^\W\d_])(?={_SIGN}[\d.]))"
    rf"({_SIGN}?(?:\d+(?:[-/.:,]\d+)*|\.\d+))"
    rf"(?:[^\S\n]*({_UNIT})(?![\w/%\u00b0]))?"
)


def _structured(text: str) -> tuple[str, ...]:
    """Every number, date and quantity in ``text`` (:data:`_STRUCTURED_RE`),
    in order, each exactly as shown but for spacing: ``2026-12-09`` is not
    ``2026-09-12``, ``-5`` is not ``+5``, and ``5 Mg`` is not ``5 mg``."""
    out = []
    for m in _STRUCTURED_RE.finditer(text):
        unit = m.group(2) or ""
        known = _is_unit(unit)
        shown = _unit_as_compared(unit)
        out.append(f"{m.group(1)} {shown}" if unit and known else m.group(1))
    return tuple(out)


def _same_field_value(old: str, new: str, similarity: float) -> bool:
    """One field's value submitted again: the same numbers, dates and
    quantities in the same order, each exactly (``2026-12-09`` is not
    ``2026-09-12``, ``-5`` is not ``+5``, ``5 Mg`` is not ``5 mg``:
    :func:`_structured`), and words that overlap by at least ``similarity``
    in any order (``Yesterday, package arrived.`` for ``Package arrived
    yesterday.``). Compared field by field, so two fields' values swapped
    (``5`` and ``7``) are never the same."""
    if old == new:
        return True
    if not any(ch.isalnum() for ch in old + new):
        # Punctuation alone (``/``) has no words to overlap: exactly that,
        # never ``/!``.
        return old.strip() == new.strip()
    if _structured(old) != _structured(new):
        return False
    if Counter(_quantity_list(old)) != Counter(_quantity_list(new)):
        return False
    if uri_list(old) != uri_list(new):
        # ``https://a.test/Case`` is not ``https://a.test/case``, nor
        # ``urn:example:ABC`` ``urn:example:abc``, and their order is kept:
        # ``Move urn:example:ABC to urn:example:abc`` is not ``Move
        # urn:example:abc to urn:example:ABC``.
        return False
    return _jaccard(_semantic_tokens(old), _semantic_tokens(new)) >= similarity


def _field_value(source: Any, value: Any) -> str:
    """The value typed into the field ``source`` names (its label, DOM id
    and selector), bound to that field; for a source that names none (a bare
    ``type``), bound to the focused field, its key empty, so its numbers,
    dates and signs are compared in order too (:func:`_same_field_value`:
    ``-5`` typed there after ``+5`` is other content). The label as labels compare, its unit's case kept
    (``weight (Mg)``), and the value with its case kept (``5 Mg``), so
    swapping two fields' values, or a unit's case, is other content."""
    raw = _get(source, "raw_action")
    raw = raw if isinstance(raw, Mapping) else {}

    def first(*names: str) -> str:
        for name in names:
            got = _get(source, name)
            got = raw.get(name) if not _has_value(got) else got
            if _has_value(got):
                return str(got)
        return ""

    label = first("label", "field_name", "name")
    # Its DOM id with its selector: two fields at one ``.input`` are two.
    dom_id = first("dom_id")
    at = first("selector", "target_name")

    def bare(text: str) -> str:
        return re.sub("[\x1e\x1f]", " ", text)

    field_key = (
        bare(f"{_unit_label(label)}|{dom_id}|{at}") if label or at or dom_id else ""
    )
    # Its case kept, a unit's anywhere in it (``Arrived, 5 Mg``): words
    # compare in any case (:func:`_same_field_value`), a unit never. Each
    # quantity spaced one way (``123Mg`` reads ``123 Mg``), as every check
    # reads it.
    shown = bare(spaced_quantities(str(value)))
    return f"{_FIELD_MARK}{field_key}{_VALUE_MARK}{shown}{_FIELD_MARK}"


def _token_hash(tokens: frozenset[str]) -> str:
    return hashlib.sha256("\x1f".join(sorted(tokens)).encode()).hexdigest()[:16]


def submit_control_key(action: Any) -> str:
    """Stable identity of the control a submit acts on, without screen state:
    for a fill-and-submit, the submit control its plan names
    (:func:`~openadapt.transducer_v3_runtime._plan_submit`), so a plan sent
    to ``#save-draft`` and one sent to ``#publish`` are two controls,
    whichever plan kind sends it (``fill_form`` or ``form_plan``), and a
    DOM id the plan names its one control, whatever selector reaches it. A
    selector or DOM id keeps its case (``#save`` is not ``#SAVE``)."""
    kind = _get(action, "type", "")
    kind = str(getattr(kind, "value", kind) or "").strip().lower()
    selector, dom_id = _plan_submit(action)
    if dom_id:
        # One DOM id is one control however it is selected (``#save``,
        # ``[id=save]``).
        return f"dom_id={dom_id}|type=fill_form"
    if selector:
        return f"submit={selector}|dom_id=|type=fill_form"
    raw = _get(action, "raw_action")
    raw = raw if isinstance(raw, Mapping) else {}
    for name in ("target_node_id", "selector", "target_name", "control", "field"):
        value = _get(action, name) or raw.get(name)
        if _has_value(value):
            role = _get(action, "target_role") or raw.get("target_role") or ""
            return f"{name}={value}|role={str(role).lower()}"
    return f"type={kind}"


def submit_text(action: Any, dirty_fields: Mapping[str, Any] | None = None) -> str:
    """The content a submit carries: its own text plus fields typed since the last commit."""
    raw = _get(action, "raw_action")
    raw = raw if isinstance(raw, Mapping) else {}
    parts: list[str] = []
    # Each value bound to the field it went into (:func:`_field_value`), so
    # two fields' values swapped are never the same content.
    for name in ("text", "value", "answer"):
        value = _get(action, name)
        if value is None:
            value = raw.get(name)
        if _has_value(value):
            parts += [spaced_quantities(value), _field_value(action, value)]
    # A fill-and-submit plan's own field values (``5 mg``) are what it types:
    # the one plan it carries (:func:`~openadapt.transducer_v3_runtime.
    # _plan_fields`), never flat fields a nested plan shadows. A ``fields``
    # that is no list (``3`` on a click) holds none.
    for f in _plan_fields(action):
        if _has_value(f.get("value")):
            parts += [spaced_quantities(f["value"]), _field_value(f, f["value"])]
    for key in sorted(dirty_fields or {}):
        value = (dirty_fields or {})[key]
        if _has_value(value):
            parts += [spaced_quantities(value), _field_value({"name": key}, value)]
    return " ".join(p for p in parts if p)


@dataclass(frozen=True)
class LatchedSubmit:
    """A submit whose effect a later observation already showed."""

    control_key: str
    semantic_hash: str
    tokens: frozenset[str]
    step_index: int
    commit_index: int
    #: The submit's text when it holds no letter or digit (``/``), else ``""``.
    literal: str = ""


@dataclass
class FormCommitLatch:
    """Catch a repeated submit of the same content on an already-submitted control.

    ``observe_submit`` notes a submit and the screen it ran on. ``confirm``
    latches it once a later observation shows a different screen; a submit
    whose screen identity is unknown never latches. ``match`` then finds a new
    submit on the same control whose content tokens overlap a latched one by
    at least ``similarity`` (Jaccard), which covers reordered and lightly
    reworded notes.
    """

    similarity: float = 0.8
    _pending: list[tuple[LatchedSubmit, str]] = field(default_factory=list)
    _latched: dict[str, list[LatchedSubmit]] = field(default_factory=dict)
    _typed: list[str] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def note_typed(self, text: str) -> None:
        """Remember text typed since the last submit; it is part of what is submitted."""
        with self._lock:
            self._typed.append(str(text))

    def typed(self) -> list[str]:
        with self._lock:
            return list(self._typed)

    def drain_typed(self) -> list[str]:
        with self._lock:
            out, self._typed = self._typed, []
            return out

    def observe_submit(
        self,
        control_key: str,
        text: str,
        *,
        step_index: int,
        commit_index: int,
        frame_digest: str,
    ) -> None:
        if not frame_digest:
            return
        tokens = _semantic_tokens(text)
        entry = LatchedSubmit(
            control_key=control_key,
            semantic_hash=_token_hash(tokens),
            tokens=tokens,
            step_index=int(step_index),
            commit_index=int(commit_index),
            literal=_punctuation_literal(text),
        )
        with self._lock:
            self._pending.append((entry, frame_digest))

    def confirm(self, frame_digest: str) -> list[LatchedSubmit]:
        """Latch pending submits whose screen has since become a different one."""
        if not frame_digest:
            return []
        with self._lock:
            latched: list[LatchedSubmit] = []
            still_pending: list[tuple[LatchedSubmit, str]] = []
            for entry, digest_before in self._pending:
                if digest_before != frame_digest:
                    self._latched.setdefault(entry.control_key, []).append(entry)
                    latched.append(entry)
                else:
                    still_pending.append((entry, digest_before))
            self._pending = still_pending
            return latched

    def latch_now(
        self, control_key: str, text: str, *, step_index: int, commit_index: int
    ) -> LatchedSubmit:
        """Latch a submit whose outcome was settled outside the screen loop.

        Used when a read-back already showed the save, or when a submit with an
        unknown outcome must not be repeated, so no later frame is needed.
        """
        tokens = _semantic_tokens(text)
        entry = LatchedSubmit(
            control_key=control_key,
            semantic_hash=_token_hash(tokens),
            tokens=tokens,
            step_index=int(step_index),
            commit_index=int(commit_index),
            literal=_punctuation_literal(text),
        )
        with self._lock:
            self._latched.setdefault(control_key, []).append(entry)
        return entry

    def match(self, control_key: str, text: str) -> LatchedSubmit | None:
        tokens = _semantic_tokens(text)
        digest = _token_hash(tokens)
        literal = _punctuation_literal(text)
        with self._lock:
            for entry in self._latched.get(control_key, ()):
                if entry.literal != literal:
                    # Punctuation alone holds no word to compare (``/``
                    # then ``/!``): it is that text exactly, or other.
                    continue
                if _quantity_tokens(entry.tokens) != _quantity_tokens(tokens):
                    # Another number or unit (``5 Mg`` now ``5 mg``) is other
                    # content, however long the text unchanged beside it.
                    continue
                old, new = _field_values(entry.tokens), _field_values(tokens)
                if old.keys() != new.keys() or not all(
                    _same_field_value(v, new[f], self.similarity)
                    for f, v in old.items()
                ):
                    # Each field is judged against its own earlier value: one
                    # holding another value (two siblings' values swapped, a
                    # note's quantity changed) is another form, whatever the
                    # words share; one whose words are only reordered is not.
                    continue
                if entry.semantic_hash == digest:
                    return entry
                rest = entry.tokens - _field_tokens(entry.tokens)
                if _jaccard(rest, tokens - _field_tokens(tokens)) >= self.similarity:
                    return entry
            return None

    def latched_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._latched.values())


def observed_facts(observation: Any) -> list[tuple[str, str, bool]]:
    """``(predicate_id, description, invalidated_on_mutation)`` the observation proves.

    Reads ``proven_facts`` from the observation (or its ``raw_observation``):
    a mapping of id to description, a list of ids, or a list of mappings with
    ``predicate_id``. A mapping entry counts only when it does not say it is
    false (``holds``), editable, or a toast.
    """
    raw_obs = _get(observation, "raw_observation")
    source = _get(observation, "proven_facts")
    if source is None and isinstance(raw_obs, Mapping):
        source = raw_obs.get("proven_facts")
    if not source:
        return []
    out: list[tuple[str, str, bool]] = []
    if isinstance(source, Mapping):
        for pid, desc in source.items():
            out.append((str(pid), str(desc or pid), True))
        return out
    if isinstance(source, (str, bytes)):
        return []
    for item in source:
        if isinstance(item, Mapping):
            pid = item.get("predicate_id") or item.get("id")
            if not pid:
                continue
            if item.get("holds", True) is not True:
                continue
            if item.get("is_editable") is True or item.get("is_toast") is True:
                continue
            out.append(
                (
                    str(pid),
                    str(item.get("description") or pid),
                    item.get("invalidated_on_mutation", True) is not False,
                )
            )
        elif isinstance(item, str) and item.strip():
            out.append((item, item, True))
    return out


def required_fact_ids(task: Any, observation: Any = None) -> list[str]:
    """Predicate ids the task (or observation) says must hold before DONE."""
    found: list[str] = []
    for source in (task, observation):
        spec = _get(source, "required_facts")
        if not spec or isinstance(spec, (str, bytes)):
            continue
        items: Collection[Any] = (
            list(spec.keys()) if isinstance(spec, Mapping) else spec
        )
        for item in items:
            pid = (
                item.get("predicate_id") or item.get("id")
                if isinstance(item, Mapping)
                else item
            )
            key = str(pid or "").strip()
            if key and key not in found:
                found.append(key)
    return found


def fact_descriptions(task: Any, observation: Any = None) -> dict[str, str]:
    """Human-readable descriptions for required predicates, when the task gives them."""
    out: dict[str, str] = {}
    for source in (task, observation):
        spec = _get(source, "required_facts")
        if isinstance(spec, Mapping):
            out.update({str(k): str(v or k) for k, v in spec.items()})
        elif spec and not isinstance(spec, (str, bytes)):
            for item in spec:
                if isinstance(item, Mapping):
                    pid = str(item.get("predicate_id") or item.get("id") or "")
                    if pid:
                        out[pid] = str(item.get("description") or pid)
    return out


_TIER_STRENGTH: dict[int, str] = {
    2: "independent_system_of_record",
    1: "independent_session",
    0: "persisted_state_reacquisition",
}


def verifier_passed(res: Any) -> bool:
    """True only for ``True`` or a Mapping whose ``verified`` is ``True``.

    A verifier that returns ``(False, "mismatch")``, ``"false"``, ``1`` or
    ``{"verified": "false"}`` has not confirmed anything, so truthiness is not
    enough: anything other than the exact boolean ``True`` is a failure.
    """
    if isinstance(res, Mapping):
        return res.get("verified") is True
    return res is True


class FactLedgerHooks:
    """Connect the fact ledger and the form latch to one ``SimplexTransducer``.

    Every hook reads ``state.fact_ledger`` and ``state.form_latch``, so each
    ``(run_id, task_id)`` episode keeps its own and ``reset`` clears them.
    """

    def __init__(self, owner: SimplexTransducer) -> None:
        self.owner = owner

    @staticmethod
    def _verified_outcome() -> Any:
        from openadapt.simplex_transducer import ReceiptOutcome

        return ReceiptOutcome.VERIFIED.value

    def _emit_verified(
        self, state: EpisodeState, commit_idx: int, tier: int, reason: str
    ) -> TransducerReceipt:
        return self.owner._emit_receipt(
            state=state,
            outcome=self._verified_outcome(),
            oracle_tier=max(0, min(2, tier)),  # type: ignore[arg-type]
            observed_effect_strength=_TIER_STRENGTH.get(tier, _TIER_STRENGTH[0]),
            authorization_passed=True,
            identity_passed=True,
            postcondition_passed=True,
            effect_passed=True,
            delivery_uncertain=False,
            commit_index=commit_idx,
            reason=reason,
        )

    # -- per step ---------------------------------------------------------
    def on_observation(self, state: EpisodeState, observation: Any) -> None:
        """Latch submits whose screen changed, and lock facts this view proves."""
        digest = frame_digest(observation)
        state.form_latch.confirm(digest)
        for pid, desc, invalidated in observed_facts(observation):
            state.fact_ledger.record_fact(
                pid,
                desc,
                state.step_count,
                digest,
                invalidated_on_mutation=invalidated,
            )

    def after_step(self, state: EpisodeState, observation: Any, action: Any) -> None:
        """Note typed text; on a released commit, clear facts and arm the latch."""
        owner = self.owner
        if owner._is_terminal_action(action):
            return
        if not owner._is_commit_boundary(action):
            typed = submit_text(action)
            if typed:
                state.form_latch.note_typed(typed)
            return
        digest = frame_digest(observation)
        commit_idx = state.last_executed_commit_index or max(
            1, state.next_commit_index - 1
        )
        state.fact_ledger.invalidate_on_mutation(
            state.step_count, commit_index=commit_idx, frame_digest=digest
        )
        earlier = state.form_latch.drain_typed()
        state.form_latch.observe_submit(
            submit_control_key(action),
            # Typed first, the submit's own values last: the last value
            # typed into a field is the one it submits (:func:`_semantic_tokens`).
            " ".join([*earlier, submit_text(action)]),
            step_index=state.step_count,
            commit_index=commit_idx,
            frame_digest=digest,
        )

    # -- commit path --------------------------------------------------------
    def latch_gate(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
    ) -> Any:
        """Redirect a re-submit of already-submitted content; abstain if it persists."""
        owner = self.owner
        attempts = 0
        while owner._is_commit_boundary(action):
            raw = _get(action, "raw_action")
            if isinstance(raw, Mapping) and raw.get("allow_duplicate") is True:
                return action
            v3 = getattr(owner, "_v3", None)
            if v3 is not None and v3.repeat_allowed(state, task, action, observation):
                return action  # the task names this content again: not a re-submit
            key = submit_control_key(action)
            text = " ".join([*state.form_latch.typed(), submit_text(action)])
            hit = state.form_latch.match(key, text)
            if hit is None:
                return action
            if attempts >= max(1, owner.config.max_repairs_per_commit):
                return owner._abstain_action(
                    state,
                    trap_code="FORM_ALREADY_SUBMITTED",
                    reason=(
                        f"The same content was already submitted on this control "
                        f"at step {hit.step_index} (commit {hit.commit_index}) and "
                        "the screen changed after it; refusing a duplicate submit."
                    ),
                    commit_index=hit.commit_index,
                )
            attempts += 1
            owner._deliver_intervention(
                state,
                kind="FORM_COMMIT_LATCHED",
                hint=(
                    f"FORM_COMMIT_LATCHED: this content was already submitted on "
                    f"this control at step {hit.step_index} (commit "
                    f"{hit.commit_index}) and the screen changed after it. Do not "
                    "submit it again. Open the saved record to confirm it, move to "
                    "the next unfinished item, or finish."
                ),
                delta_note=(
                    f"form_latched=commit{hit.commit_index};attempt={attempts}"
                ),
                fast_forward_obs=observation,
            )
            action = owner._reprompt_gated(state, observation, task, history)
            if getattr(action, "is_abstained", False):
                return action
        return action

    # -- DONE path ----------------------------------------------------------
    def verified_commit_hold(
        self, state: EpisodeState, commit_idx: int
    ) -> TransducerReceipt | None:
        """Re-issue VERIFIED for a commit already verified with no change since,
        unless a value typed into a saved form, by any commit, is unseen, or
        a screen since shows a field to write with another value."""
        prior = state.fact_ledger.verified_commit()
        if prior is None or not self.holds_verified_commit(state, commit_idx):
            return None
        v3 = self.owner._v3
        if v3.unseen_writes(state) or v3.has_contradiction(state):
            return None
        return self._emit_verified(
            state,
            commit_idx,
            prior.tier,
            (
                f"Commit {commit_idx} was verified at step {prior.verified_step} "
                "and no state-changing action ran since."
            ),
        )

    def holds_verified_commit(self, state: EpisodeState, commit_idx: int) -> bool:
        """``commit_idx`` was verified and nothing state-changing ran since."""
        ledger = state.fact_ledger
        prior = ledger.verified_commit()
        return (
            prior is not None
            and ledger.has_verified_commit_without_subsequent_mutation()
            and prior.commit_index == commit_idx
            and self.owner.wal.is_commit_verified(
                state.run_id, state.task_id, commit_idx
            )
        )

    def facts_gate(
        self,
        state: EpisodeState,
        action: Any,
        observation: Any,
        task: Any,
        history: Sequence[Any] | None,
        remaining_steps: int,
        commit_idx: int,
    ) -> Any | None:
        """Release DONE when every required fact is proven; else ask only for the rest."""
        required = required_fact_ids(task, observation)
        if not required:
            return None
        owner = self.owner
        ledger = state.fact_ledger
        if not ledger.unproven_facts(required):
            if owner._save_gate_applies(state) or owner.config.attached_verifier_only:
                # Facts proven across views are not a fresh read of the save,
                # nor an attached verifier's verdict.
                return None
            if owner._v3.release_off_record(state, commit_idx):
                return action
            why = owner._verification_refused(state, commit_idx)
            if why:
                # Facts proven across views never stand over a field the
                # record shows with another value, nor an unseen write.
                owner._v3._release_unverified(
                    state, commit_idx, f"Not verified: {why}."
                )
                return action
            owner._mark_verified(state, commit_idx, tier=0)
            self._emit_verified(
                state,
                commit_idx,
                0,
                f"All {len(required)} required facts proven across views: "
                f"{', '.join(required)}.",
            )
            return action
        if not (
            owner.config.enable_repair_hints
            and remaining_steps >= owner.config.min_budget_for_ui_reopen
        ):
            return None
        missing = ledger.request_unproven(required)
        if not missing:
            return None
        names = fact_descriptions(task, observation)
        listed = "; ".join(f"{pid}: {names.get(pid, pid)}" for pid in missing)
        proven = ledger.proven_ids()
        owner._deliver_intervention(
            state,
            kind="FACTS_PENDING",
            hint=(
                f"HOLD_DONE: still unproven: {listed}. Already proven and kept: "
                f"{', '.join(proven) or 'none'}. Open the view that shows only "
                "the unproven facts, then finish."
            ),
            delta_note=f"facts_pending={','.join(missing)}",
            fast_forward_obs=observation,
        )
        nxt = owner._reprompt_gated(state, observation, task, history)
        if getattr(nxt, "is_abstained", False):
            return nxt
        if owner._is_terminal_action(nxt):
            return None
        return owner._route_action(state, nxt, observation, task, history)

    # -- step cap -----------------------------------------------------------
    def _oracle_tampered(self, state: EpisodeState) -> list[str]:
        v3 = self.owner._v3
        snapshot = v3.ep(state).oracle_snapshot
        if snapshot is None:
            return []
        intact, bad = ImmutableOracleGuard.verify_intact(
            Path(v3.workspace_root), snapshot
        )
        return [] if intact else bad

    def finalize_on_step_cap(self, observation: Any, task: Any) -> TransducerReceipt:
        """At ``max_steps``, run one read-only end-state check before settling.

        Never calls the wrapped agent or a reopen path. Hitting ``max_steps``
        without ``DONE`` means the agent may have stopped mid-task, so an
        earlier verified save, a ``verification_frame`` or facts the ledger
        picked up along the way do not prove the end state. ``VERIFIED``
        requires all of: the episode reached a commit boundary, no compiled
        obligation is still open, every ``required_fact_ids`` entry is proven,
        and an attached Rung 3 or Rung 2 verifier passes on the final
        observation (for a save, with a fresh-view read-back of the saved
        record that shows every written value). Otherwise returns ``COMPLETED_UNVERIFIED`` with
        ``delivery_uncertain=True`` (``commit_index=0`` when no save was made).
        """
        owner = self.owner
        run_id, task_id = owner._resolve_ids(observation, task)
        state = owner.get_state(run_id, task_id)
        self.on_observation(state, observation)
        v3 = getattr(owner, "_v3", None)
        if v3 is not None:
            # The final screen re-checks every saved write as any other does:
            # a reopened control or the record's text showing another value
            # unconfirms it.
            v3.observe_saved(state, observation, task)
        # The save that ran last, a retry included; with none run since a
        # restart, the latest WAL commit, never the resume cursor (the first
        # unverified commit, behind a pending later one).
        commit_idx = owner._latest_commit_index(state)
        tampered = self._oracle_tampered(state)
        if tampered:
            return owner._emit_receipt(
                state=state,
                outcome="HALTED",
                oracle_tier=0,
                observed_effect_strength=None,
                authorization_passed=False,
                identity_passed=True,
                postcondition_passed=False,
                effect_passed=False,
                delivery_uncertain=False,
                commit_index=commit_idx,
                reason=f"Step cap reached; evaluator files changed: {tampered}",
            )
        # A receipt certifies a save this episode made. With no commit boundary
        # reached, an end-state check has no save to vouch for, so it must not
        # stamp a commit that never happened as VERIFIED.
        if not _episode_reached_commit(state):
            return owner._emit_receipt(
                state=state,
                outcome="COMPLETED_UNVERIFIED",
                oracle_tier=0,
                observed_effect_strength=None,
                authorization_passed=True,
                identity_passed=True,
                postcondition_passed=False,
                effect_passed=False,
                delivery_uncertain=True,
                commit_index=0,
                reason="Step cap reached before any save; nothing to verify.",
            )
        # Never promote to VERIFIED at step cap if compiled obligations are still open.
        # The v3 hooks live at ``owner._v3``; each episode's compiled
        # obligations hang off its state (``v3.ep(state)``).
        # With the fresh-view rule on, a save verifies only when a fresh read
        # proves every required obligation, which the checks below enforce.
        if v3 is not None and not owner._save_gate_applies(state):
            ep = v3.ep(state)
            if getattr(ep, "obligations", None):
                from openadapt.transducer_obligations import ObligationStatus

                unmet = [
                    o
                    for o in ep.obligations
                    if getattr(o, "required", True)
                    and getattr(o, "status", None) is not ObligationStatus.VERIFIED
                ]
                if unmet:
                    return owner._emit_receipt(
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
                        reason=(
                            f"Step cap reached with {len(unmet)} unverified "
                            "obligation(s) remaining."
                        ),
                    )
        # Facts the task requires but nobody has seen yet mean the task may be
        # unfinished; no end-state check can stand in for them.
        required = required_fact_ids(task, observation)
        missing = state.fact_ledger.unproven_facts(required)
        if missing:
            return owner._emit_receipt(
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
                reason=f"Step cap reached with unproven facts: {', '.join(missing)}.",
            )
        oracles = (
            (owner.rung3_verifier, 2, "Rung 3 system-of-record"),
            (owner.rung2_verifier, 1, "Rung 2 independent-session"),
        )
        attached = False
        for verifier, tier, label in oracles:
            if verifier is None:
                continue
            attached = True
            # The same timed check and screen flags as at DONE: an editable
            # form or a toast on this screen never verifies a same-session read.
            result = verifier(observation, task, state)
            if v3 is not None:
                result = v3.flag_check(state, result, observation)
            # A result whose scope does not name this commit (``[]``, ``null``,
            # another commit) verifies nothing here.
            if owner._admit_verifier_result(state, result) and owner._scope_names(
                state, result, commit_idx
            ):
                unseen = v3.unseen_writes(state) if v3 is not None else []
                off_record = v3.off_record_commits(state) if v3 is not None else set()
                if unseen or off_record:
                    # No budget left to read them (and a save that went to
                    # another record never shows here): release unverified.
                    return owner._emit_receipt(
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
                        reason=(
                            "Step cap reached; a save was made on a screen showing "
                            "another record than the pinned one."
                            if off_record
                            else f"Step cap reached; {len(unseen)} value(s) typed "
                            f"into a saved form were not read back as saved by the "
                            f"{label} check."
                        ),
                    )
                owner._mark_verified(state, commit_idx, tier=tier)
                return self._emit_verified(
                    state,
                    commit_idx,
                    tier,
                    f"Step cap reached; verified by attached {label} check.",
                )
        return owner._emit_receipt(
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
            reason=(
                "Step cap reached with no read-only check holding."
                if attached
                else "Step cap reached with no Rung 2 or Rung 3 verifier attached."
            ),
        )
