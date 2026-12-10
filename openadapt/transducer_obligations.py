"""Spec-to-contract obligations and structured human handoff.

Obligations are extracted from a task prompt or structured intake fields with
no per-app code. A run may only be called verified when every required
obligation appears in a non-editable, non-toast read-back.
"""

from __future__ import annotations

import enum
import re
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from openadapt._evidence import (
    EvidenceKind,
    FieldEvidence,
    Verdict,
    evaluate_field,
    has_negation_or_modal,
    occurrences,
)
from openadapt.transducer_fields import (
    _LIST_MARK,
    COMBINING_MARKS,
    FIELD_BARRIER,
    FIELD_PART,
    HISTORY_LABEL_WORDS,
    IDENTITY_WORDS,
    URI_MASK,
    _field_spans,
    _own_uri_end,
    _replace_uris,
    current_fields,
    element_fields_against,
    field_match,
    history_header,
    holds_reader_mark,
    iso_span,
    iter_uri_spans,
    json_element_fields,
    json_field_leaves,
    json_fields,
    json_nested_fields,
    json_record_parts,
    label_fold,
    label_key,
    literal_spans,
    mask_uris,
    names_a_field,
    names_history,
    next_filled,
    quoted_empty,
    shows_whole_uri,
    split_lines,
    unquoted_label,
    uris_of,
    value_below,
    without_history_fields,
    without_sub_entities,
)
from openadapt.transducer_quantity import (
    _PRODUCT,
    _SPACED_JOIN,
    _amount,
    _bare,
    _is_unit,
    _norm_value,
    _squash,
    _unit_as_compared,
    _unit_case_differs,
    _unquoted,
    _value_unit,
    amount_in_other_unit,
    currency_of,
    quantity_count,
    same_money,
    suffixed_amount,
    unit_case_conflict,
    unit_label_key,
    uri_list,
)

__all__ = [
    "CompiledFieldObligation",
    "MicroHandoffResolution",
    "MicroHandoffTicket",
    "ObligationDiffResult",
    "ObligationStatus",
    "apply_human_resolution",
    "build_hold_done_prompt",
    "build_micro_handoff",
    "compile_obligations_from_spec",
    "diff_readback_against_obligations",
    "evaluate_readback_with_completeness",
    "identity_contradicted",
    "is_multi_record_list_view",
    "label_names_obligation",
    "mark_drafted_from_action",
    "merge_obligations_from_document",
]


class ObligationStatus(enum.Enum):
    PENDING = "pending"
    DRAFTED = "drafted"
    PENDING_EFFECT = "pending_effect"
    VERIFIED = "verified"
    MISSING = "missing"


@dataclass
class CompiledFieldObligation:
    field_id: str
    kind: str
    label: str
    expected_value: str
    exact_match: bool = True
    required: bool = True
    status: ObligationStatus = ObligationStatus.PENDING
    observed_value: str = ""
    #: A ``record_identity`` the instruction named no field for (``named
    #: 'Alpha'``), labelled ``record``: no field on a read-back is its own.
    fallback: bool = False


@dataclass
class ObligationDiffResult:
    all_verified: bool
    verified_ids: list[str]
    missing_obligations: list[CompiledFieldObligation]
    coverage_ratio: float
    reason: str


_ID_RE = re.compile(
    r"\b(?:REF|CLM|PA|ORD|MRN|POL|DEN|FAX|AUTH)-[A-Za-z0-9][A-Za-z0-9-]*\b"
)
_STRUCTURED_ID_RE = re.compile(
    r"(?<![\w-])([A-Za-z][A-Za-z0-9]*)-([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)(?![\w-])"
)
_NPI_RE = re.compile(r"\bNPI\s*[:#]?\s*(\d{10})\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_US_DATE_RE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b")
_AMOUNT_RE = re.compile(r"\$\d[\d,]*(?:\.\d{2})?")
_QUOTED_RE = re.compile(r'"([^"\n]+)"')
_CPT_CTX_RE = re.compile(r"(?:CPT|procedure|HCPCS)\D{0,25}?\b(\d{5})\b", re.IGNORECASE)
_HCPCS_RE = re.compile(r"\b[A-V]\d{4}\b")
_ICD_RE = re.compile(r"\b[A-TV-Z]\d{2}(?:\.[0-9A-Za-z]{1,4})?\b")

#: How each obligation kind compares (``openadapt._evidence``). A kind not
#: listed is guessed from the value's shape.
_EVIDENCE_KINDS: dict[str, EvidenceKind] = {
    "identifier": "code",
    "cpt": "code",
    "hcpcs": "code",
    "icd10": "code",
    "amount": "currency",
    "date": "date",
    "phrase": "text",
    "narrative_criterion": "text",
}


def _norm(text: str) -> str:
    return " ".join(str(text).lower().split())


def _evidence_kind(ob: CompiledFieldObligation) -> EvidenceKind:
    return _EVIDENCE_KINDS.get(ob.kind, "auto")


def _labels(ob: CompiledFieldObligation) -> list[str]:
    """The label as written and with ``_`` read as a space, without a
    ``(document)`` source note; a unit it names in parentheses is part of it
    (``Weight (Mg)``), so such a label is given whole first, then without
    its unit (``Weight``)."""

    whole = (ob.label or "").strip()
    note = re.search(r"\s*\(([^)]*)\)\s*$", whole)
    base = whole[: note.start()].strip() if note else whole
    kept = whole if note and _is_unit(" ".join(note.group(1).split())) else ""
    out: list[str] = []
    for label in (kept, kept.replace("_", " "), base, base.replace("_", " ")):
        if label and label not in out:
            out.append(label)
    return out


def _has_unit_note(label: str) -> bool:
    """``label`` names a unit in parentheses anywhere (``Weight (Mg) per
    shipment``): its case is part of it."""
    return any(_is_unit(n) for n in _label_notes(label))


def _bind_labels(ob: CompiledFieldObligation) -> list[str]:
    """:func:`_labels` without a trailing unit, as the shared matcher binds
    a label (``Weight`` of ``Weight (Mg)``)."""
    return [
        label
        for label in _labels(ob)
        if not re.search(r"\(([^)]*)\)\s*$", label) or not _has_unit_note(label)
    ]


#: Kinds whose label comes from the prompt ("date", "CPT code", an ID's own
#: prefix), not from the page. Their value must be the whole value of some
#: ``Label: value`` field on the page instead.
_PROMPT_LABEL_KINDS = frozenset(
    {
        "identifier",
        "cpt",
        "hcpcs",
        "icd10",
        "amount",
        "date",
        "phrase",
        "narrative_criterion",
    }
)
#: A ``Label:`` / ``Label =`` on the page: up to four words, before a colon,
#: an equals sign or a hash.
_PAGE_LABEL_RE = re.compile(
    r"(?<![\w-])([^\W\d_][\w./#-]*(?:[ ][^\W\d_][\w./#-]*){0,3})[\"']?[ \t]*[:=#]"
)


#: The page-label words that name each prompt kind. A value whose label came
#: from the prompt verifies on a page field only when every word of that
#: field's label is here, in the obligation's own label, or (for an ID) names
#: the ID's prefix. ``Copay:``, ``Balance due:``, ``Filter:``, ``Expected:``,
#: ``Due:`` and ``Prev claim:`` don't name the obligation.
_KIND_LABEL_WORDS: dict[str, frozenset[str]] = {
    "amount": frozenset(
        {
            "amount",
            "charge",
            "charges",
            "total",
            "fee",
            "fees",
            "price",
            "cost",
            "billed",
        }
    ),
    "date": frozenset({"date", "service", "visit", "encounter", "dos", "of"}),
    "cpt": frozenset({"cpt", "code", "procedure", "proc", "px"}),
    "hcpcs": frozenset({"hcpcs", "code", "procedure", "proc", "px", "supply"}),
    "icd10": frozenset({"icd", "code", "diagnosis", "diag", "dx"}),
    "identifier": frozenset({"id", "number", "num", "ref", "reference", "record"}),
    "phrase": frozenset(
        {
            "note",
            "notes",
            "comment",
            "comments",
            "text",
            "description",
            "reason",
            "narrative",
            "summary",
            "remark",
            "remarks",
            "memo",
            "message",
            "details",
        }
    ),  # fmt: skip
}
_KIND_LABEL_WORDS["narrative_criterion"] = _KIND_LABEL_WORDS["phrase"]


#: What each listed ID prefix (``_ID_RE``) is called on a page. A page label
#: names an ID only through its prefix itself, these words, or the generic ID
#: words, never by sharing letters: ``Claimant ID``, ``Maternal MRN`` and
#: ``Mother Record Number`` name another record.
_PREFIX_WORDS: dict[str, frozenset[str]] = {
    "REF": frozenset({"reference"}),
    "CLM": frozenset({"claim"}),
    "PA": frozenset({"prior", "authorization", "auth"}),
    "ORD": frozenset({"order"}),
    "MRN": frozenset({"medical", "record", "number"}),
    "POL": frozenset({"policy"}),
    "DEN": frozenset({"denial"}),
    "FAX": frozenset({"fax"}),
    "AUTH": frozenset({"authorization", "auth"}),
}


#: Words in front of a free-text label's head noun that point at another
#: record or at text that isn't the saved value: ``Previous Notes``, ``Draft
#: Comment``, ``Expected Summary``. A label with one of them never names a
#: phrase obligation through its head noun.
_OTHER_RECORD_MODIFIERS = frozenset(
    {
        "previous", "prior", "old", "older", "original", "former", "last",
        "earlier", "draft", "pending", "proposed", "suggested", "expected",
        "example", "sample", "template", "default", "rejected", "deleted",
        "archived", "superseded", "merged", "parent", "linked", "related",
        "other", "unsaved", "new",
    }
)  # fmt: skip
_FREE_TEXT_KINDS = frozenset({"phrase", "narrative_criterion"})


def _label_names_obligation(ob: CompiledFieldObligation, label: str) -> bool:
    """Every word of the page label names the obligation: a word of its kind
    (``_KIND_LABEL_WORDS``), of its own label, or, for an ID, its prefix or
    a listed name for it (``_PREFIX_WORDS``).

    A free-text obligation (a quoted phrase) is also named by a compound
    field label whose head noun, its last word, is a free-text word
    (``Customer Details``, ``Clinical Notes``, ``Appeal Reason``), as long as
    no word before the head points at another record or an unsaved state
    (``Previous Notes``, ``Draft Comment``). Free-text fields are usually
    named for what they describe, so requiring every word to be a kind word
    rejected correct saves. Amounts, dates, codes and IDs keep the full rule.

    A label whose words beyond the obligation's own, or the obligation's
    beyond its, name history (:func:`~openadapt.transducer_fields.
    names_history`) is another field: ``Balance`` never names ``Previous
    Balance``, nor ``Old Status`` ``Status``.
    """

    words = re.findall(r"[a-z]+", _abbreviated_label(label))
    if not words:
        return False
    own = set(re.findall(r"[a-z]+", (ob.label or "").lower()))
    if names_history(" ".join(sorted(set(words) ^ own))):
        return False
    allowed = _KIND_LABEL_WORDS.get(ob.kind, frozenset()) | set(
        re.findall(r"[a-z]+", (ob.label or "").lower())
    )
    prefix = _id_prefix(ob)
    if prefix is not None:
        allowed |= {prefix.lower()} | _PREFIX_WORDS.get(prefix, frozenset())
    if set(words) <= allowed:
        return True
    if ob.kind not in _FREE_TEXT_KINDS or len(words) > 4:
        return False
    head, modifiers = words[-1], set(words[:-1])
    return (
        head in _KIND_LABEL_WORDS["phrase"] and not modifiers & _OTHER_RECORD_MODIFIERS
    )


def label_names_obligation(ob: CompiledFieldObligation, label: str) -> bool:
    """A field ``label`` names the obligation ``ob`` (:func:`_label_names_obligation`)."""

    return _label_names_obligation(ob, label)


def history_apart(label: str, other: str) -> bool:
    """``label`` and ``other`` name one field but for words naming history
    that one holds and the other does not, either way (``Balance`` and
    ``Previous Balance``, ``Old Status`` and ``Status``): one is the other's
    history, so neither ever stands for the other, by label or by value."""

    words = set(re.findall(r"[a-z]+", label.lower()))
    others = set(re.findall(r"[a-z]+", other.lower()))
    apart = words ^ others
    return bool(words & others) and bool(apart & HISTORY_LABEL_WORDS)


def _abbreviated_label(label: str) -> str:
    """``Claim No.`` / ``Claim #`` read as ``claim number``."""

    return re.sub(r"\bno\b\.?|#", " number ", label.lower())


def _label_lines(label: str, text: str) -> list[str]:
    """Each line of ``text`` showing ``label``, in any case, as a field's
    label: found by plain string search (:func:`~openadapt.transducer_fields.
    literal_spans`), never a pattern of what a screen labelled."""
    return [
        line
        for line in split_lines(text)
        if literal_spans(line, label, _WORD_DASH, fold=True, then=_LABEL_END)
    ]


#: A word character or a hyphen: what may not stand before a label, nor
#: beside a value a task names (:func:`_label_lines`, ``in_scope``).
_WORD_DASH = re.compile(r"[\w-]")

#: A label's end: a quote, then its separator (:func:`_label_lines`).
_LABEL_END = re.compile(r"[\"']?[ \t]*[:=#]")


def _without_value(line: str, value: str) -> str:
    """``line`` with each place showing ``value``, in any case, a space,
    leftmost first and never overlapping: found by plain string search, as
    :func:`_label_lines` finds a label."""
    out, at = [], 0
    for a, b in literal_spans(line, value, fold=True):
        if a >= at and b > a:
            out.append(line[at:a] + " ")
            at = b
    return "".join(out) + line[at:]


def _labelled_by_page(ob: CompiledFieldObligation, text: str) -> bool:
    """The value is the whole bound value of a ``Label: value`` field whose
    label names the obligation (``Charge:`` for an amount, ``Visit date:`` for
    a date, ``Claim ID:`` for ``CLM-1234``), on a line with no negation,
    failure or modal word (``Error``, ``not found``, ``Unable``, ``pending``).

    A page label is evidence of position, so it must also name what the value
    is: ``Copay: $250.00`` doesn't verify a charge, and ``Due: 2026-11-29``
    doesn't verify a visit date. An ID whose only label is its own prefix
    (``CLM``) must be the value of the one field on the page that holds an
    ID with that prefix: with two such fields (a worklist, a header for
    another record) it can't verify.
    """

    kind = _evidence_kind(ob)
    labels = dict.fromkeys(m.group(1).strip() for m in _PAGE_LABEL_RE.finditer(text))
    scanned = _label_scan_text(ob.expected_value, text)
    results = {
        label: _bound_field(ob.expected_value, scanned, label, kind) for label in labels
    }
    prefix = _id_prefix(ob)
    if prefix is not None:
        carrying = [
            label
            for label, result in results.items()
            if prefix
            in {p for value in result.bound_values for p, _ in _structured_ids(value)}
        ]
        if len(carrying) != 1:
            return False
        results = {carrying[0]: results[carrying[0]]}
    for label, result in results.items():
        if result.basis != "label" or result.verdict is not Verdict.MATCH:
            continue
        if not _label_names_obligation(ob, label):
            continue
        lines = _label_lines(label, text)
        refusing = [
            line
            for line in lines
            if has_negation_or_modal(_without_value(line, ob.expected_value))
        ]
        if lines and not refusing:
            return True
    return False


def _id_prefix(ob: CompiledFieldObligation) -> str | None:
    """The prefix of a structured-ID obligation (``CLM`` for ``CLM-1234``)."""

    if ob.kind != "identifier":
        return None
    match = _STRUCTURED_ID_RE.fullmatch(ob.expected_value.strip())
    return match.group(1).upper() if match else None


def _other_ids_with_prefix(ob: CompiledFieldObligation, text: str) -> bool:
    """Another ID with the same prefix is on the page (a worklist, a header
    for a different record): the read-back can't show which one was saved."""

    match = _STRUCTURED_ID_RE.fullmatch(ob.expected_value.strip())
    if match is None:
        return False
    prefix = match.group(1).upper()
    want = ob.expected_value.strip().lower()
    return any(
        p == prefix and value.lower() != want for p, value in _structured_ids(text)
    )


def _bound_field(
    expected: str, text: str, label: str | None, kind: EvidenceKind = "auto"
) -> FieldEvidence:
    """The shared matcher's reading of ``expected`` in ``text`` under
    ``label``, each line read as its fields (:func:`~openadapt.
    transducer_fields.field_match`), as every field reader reads it: a
    field under another label, ``Label<tab>value`` or ``Label: value``, is
    blanked whole (:func:`_blank`), so ``label`` never binds inside its
    value (``Carrier\t\tZone ID: 7`` and ``Carrier: Copper\tZone ID: 7``
    are ``Carrier``'s, ``Zone\tCode: 7`` is ``Zone``'s, never ``Zone
    Code``'s), and a ``Label: value`` field under ``label`` is read whole,
    a tab inside its value that value's own (``"Zone Code": Ready
    Zone\tCode`` reads ``Ready Zone Code``, ``"Zone": Ready\tState:
    Closed`` reads ``Ready State: Closed``, never ``Ready``). What is no
    field is never blanked: a JSON object, whose own keys the matcher reads
    (``{"Tag": "Blue", "Zone": "Wrong"}`` shows ``Zone``), a URI
    (``urn:demo:A``) or a time (``10:30``): a label holds a letter."""

    def key(shown: str) -> str:
        # ``Claim #`` is ``Claim``'s, ``"Zone Code"`` and ``{"Dose"`` their
        # label's: what wraps a label is no part of it, but for a label
        # that is all symbol (``#``), which is itself.
        folded = label_key(shown)
        return re.sub(r"^\W+|\W+$", "", folded) or folded.strip()

    # Each value of a field under ``label`` the matcher would part again at
    # a separator inside it once its tab is a space (``Ready\tState:
    # Closed``), read whole here.
    whole: list[str] = []
    # Each value an array's element shows under ``label`` (:func:`~openadapt.
    # transducer_fields.json_element_fields`): another record's, standing
    # against a value the record shows, never in for one.
    stops: list[str] = []
    if label:
        lines = []
        for line in text.split("\n"):
            iso = iso_span(line)
            if iso:
                # An ISO-8601 date and time first on its line is a value
                # whole after any list mark (``\u2022 2026-W50-5T08:45:00Z``,
                # ``1. 2026-W50-5T08:45:00Z | Mode: Live`` below ``Start``),
                # as every field reader reads one (:func:`~openadapt.
                # transducer_fields.iso_span`): it ends where its field
                # does, the ``,`` or ``;`` after it a ``|`` the matcher
                # ends any value at (``2026-W50-5T08:45:00Z, Mode: Live``).
                a, b = iso
                spans = _field_spans(line)
                nxt = spans[1][0] if len(spans) > 1 else len(line)
                line = (
                    " " * a + line[a:b] + re.sub(r"[,;]", "|", line[b:nxt]) + line[nxt:]
                )
            pairs = json_fields(line)
            if pairs is not None:
                # A JSON object is read as JSON: each top-level key its own
                # field, and each nested inside its value, at any depth,
                # what a string holds no field of its own.
                pairs += json_nested_fields(line, keep=label) or []
                whole += [v for k, v in pairs if key(k) == key(label)]
                stops += [
                    v
                    for k, v in json_element_fields(line, keep=label) or []
                    if key(k) == key(label)
                ]
                lines.append(_blank(line, 0, len(line)))
                continue
            out, at = [], 0
            for a, b in _field_spans(line):
                if line[a:b].lstrip().startswith("{"):
                    continue
                m = field_match(mask_uris(line[a:b]))
                if m is None or not names_a_field(m["label"]):
                    continue
                if key(m["label"]) != key(label):
                    part = _blank(line[a:b], 0, b - a)
                elif m.re is FIELD_PART:
                    v, w = m.span("value")
                    value = line[a + v : a + w]
                    tabbed = re.sub(r"[ \t]*\t[ \t]*", " ", value)
                    empty = quoted_empty(tabbed)
                    if empty or re.search(r"[:=]", mask_uris(tabbed)):
                        # Read whole: a separator inside it, tab or space
                        # before it (``Ready State: Closed``), or quotes
                        # around nothing (``"Zone": ""``).
                        whole.append(tabbed)
                        part = _blank(line[a:b], 0, b - a)
                    else:
                        part = line[a : a + v] + tabbed + line[a + w : b]
                else:
                    continue
                out += [line[at:a], part]
                at = b
            lines.append("".join([*out, line[at:]]))
        text = "\n".join(lines)
    result = evaluate_field(expected, text, label=label, kind=kind)
    if stops and (whole or result.basis == "label"):
        whole += stops
    if not whole:
        return result
    labelled = result.basis == "label"
    bound = (*(result.bound_values if labelled else ()), *whole)
    verdicts = {result.verdict} if labelled else set()
    verdicts |= {evaluate_field(expected, v, kind=kind).verdict for v in whole}
    if verdicts == {Verdict.MATCH}:
        verdict = Verdict.MATCH
    elif len(set(bound)) > 1 or Verdict.AMBIGUOUS in verdicts:
        verdict = Verdict.AMBIGUOUS  # one label, two values
    else:
        verdict = Verdict.MISMATCH
    return FieldEvidence(verdict, "label", result.kind, bound)


def _label_scan_text(expected: str, text: str) -> str:
    """``text`` as a label scan reads it: each URL masked, one
    :data:`~openadapt.transducer_fields.URI_MASK` for each character (:func:`~openadapt.transducer_fields.mask_uris`), so a label
    shown only inside one (``Link: https://example.test/item;version=2``,
    ``...;next=https://other.test``) is no field of its own, even when a URL
    is expected. Only a URL that is ``expected`` itself stays, so the field
    showing it reads it whole. What a history section holds (``History:``
    then ``  Status: Inactive``,
    :func:`~openadapt.transducer_fields.current_fields`) is never scanned:
    a past value never verifies a write."""
    want = _norm_value(_bare(expected))

    def scanned(line: str) -> str:
        if json_fields(line) is not None:
            # A JSON object's strings are read decoded and whole
            # (:func:`~openadapt.transducer_fields.json_fields`): a URI
            # inside one is that value's own (``{"Note": "See
            # https://a.test/x"}``), never a place a label shows.
            return line
        if not iter_uri_spans(expected):
            return mask_uris(line)
        return _replace_uris(
            line, lambda uri: uri if _norm_value(uri) == want else URI_MASK * len(uri)
        )

    return "\n".join(scanned(line) for line in current_fields(text).split("\n"))


def _value_in_text(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
    owned: bool = False,
) -> bool:
    """True only when ``text`` proves the value (the shared strict matcher).

    The value must be bound to the obligation's label (``Dose: 5 mg``), be
    the whole read-back, or, for a kind whose label came from the prompt, be
    the whole value of some ``Label: value`` field on the page. A value merely
    found in longer text, a label with two values, a value inside a longer
    token (``250`` in ``$1,250.00``) or an ID next to another ID with the
    same prefix is not proof. Callers that only need to locate a value use
    :func:`_value_located`. ``written`` are the instruction's other
    obligations, whose writes never prove a fallback identity
    (:func:`_identity_proven`), nor a write of another label
    (:func:`_write_value_proven`). ``text`` may be one record of the whole
    read-back (:func:`~openadapt.transducer_fields.json_records`); ``owned``
    says the whole read-back shows a write's own label, which then owns it
    on every record of it (:func:`_shows_own_label`).
    """

    if not ob.expected_value:
        return False
    if holds_reader_mark(ob.expected_value):
        # What the reader writes into the text (a barrier, a URI's mask) is
        # never a value shown: ``Ref = "\x00"`` is never read off ``Mode:``
        # blanked.
        return False
    if ob.kind == "write":
        return _write_value_proven(ob, text, written, owned)
    if ob.kind == "record_identity":
        return _identity_proven(ob, text, written)
    if ob.kind == "identifier" and _other_ids_with_prefix(ob, text):
        return False
    kind = _evidence_kind(ob)
    if ob.kind in _PROMPT_LABEL_KINDS:
        # The prompt's label ("date") would bind inside "Service date".
        whole = evaluate_field(ob.expected_value, text, kind=kind)
        return whole.verdict is Verdict.MATCH or _labelled_by_page(ob, text)
    scanned = _label_scan_text(ob.expected_value, text)
    results = [
        _bound_field(ob.expected_value, scanned, label, kind)
        for label in _bind_labels(ob) or [None]
    ]
    bound = {r.verdict for r in results if r.basis == "label"}
    if bound:
        return bound == {Verdict.MATCH}
    return results[0].verdict is Verdict.MATCH


_LABEL_STOPWORDS = frozenset(
    {"the", "of", "for", "and", "in", "on", "to", "a", "an", "no", "id"}
)


def _field_parts(
    text: str, nested: bool = False, keep: str = ""
) -> list[tuple[str, str]]:
    """``(label, value)`` for every ``Label: value`` or ``Label = value``
    field of a read-back, each of several on one line apart where the
    runtime's field reader parts them
    (:func:`~openadapt.transducer_fields.split_fields`: ``Weight (Mg): 5 |
    Tag: X, Weight (Mg): 9``, ``Notes: X; Tag: Y``), a value whole up to the
    next field (``Notes: Ships Monday; call at 10:30``, ``Notes: Ready | on
    hold``, ``Notes: Open https://example.test/item;version=2``), a label
    without its list mark (``1. Total: 9`` is ``Total``'s). A history header
    on a line (``Previous: | Status: Active``, ``Prior values | Status:
    Active``, :func:`~openadapt.transducer_fields.history_header`) makes
    every field after it on that line its history, never the record's
    current state, and so does a history heading alone on its line for the
    lines it holds below it (``History:`` then ``  Status: Inactive``,
    :func:`~openadapt.transducer_fields.current_fields`). A label ending its
    line with no value takes the next non-empty line as its value, unless
    that line is another ``Label:``, as the runtime's field reader does
    (``Total:`` then ``\u2013 $.50``, ``Notes:`` then ``\u2022 Ships
    Monday``: :data:`~openadapt.transducer_fields._NEXT_LINE_VALUE`). A
    ``Label<tab>value`` field is one field, read first, as the line is
    shown, up to the next field on its line
    (:func:`~openadapt.transducer_fields.field_match`: ``Customer Ref\tN7``,
    ``Note\turn:example:AX``, ``Carrier\tCopper | Ref: N7``), never the
    value of a label above it (``Note:`` then ``Ref\tQ8``), and a ``:``
    inside a URI is no separator (``See urn:example:AX`` is no field). With
    ``nested``, each key nested inside a JSON object's value is a field
    too, at any depth (``{"Record": {"Name": "Gamma"}}`` shows ``Name``:
    :func:`~openadapt.transducer_fields.json_nested_fields`), where a field
    showing another value names another record, and so does one inside an
    array's element where the record shows a field of its label (:func:`~
    openadapt.transducer_fields.element_fields_against`), ``keep`` (a field asked for
    whose own label names history: ``Previous Balance``) kept there as
    :func:`~openadapt.transducer_fields.without_history_fields` keeps it."""

    out: list[tuple[str, str]] = []
    elements: list[tuple[str, str]] = []
    shown = current_fields(text, keep=keep).split("\n")
    for n, raw in enumerate(shown):
        pairs = json_fields(raw)
        if pairs is not None:
            if nested:
                pairs += json_nested_fields(raw, keep=keep) or []
                elements += [
                    (_squash(unquoted_label(k)), _squash(v))
                    for k, v in json_element_fields(raw, keep=keep) or []
                ]
            out += [(_squash(unquoted_label(k)), _squash(v)) for k, v in pairs]
            continue
        spans = _field_spans(raw)
        for i, (a, b) in enumerate(spans):
            part = raw[a:b]
            if history_header(part, keep):
                break  # the rest of the line is history
            m = field_match(part)
            if not m or _in_uri(part, m) or not names_a_field(m["label"]):
                continue
            value = _squash(m.group("value"))
            # ``"Zone": ""`` shows ``Zone`` empty, never the line below.
            empty = quoted_empty(value)
            if empty:
                value = ""
            if not value and not empty and i == len(spans) - 1:
                # Only the value the next line holds, isolated as every
                # reader isolates it (:func:`~openadapt.transducer_fields.
                # value_below`: ``Albion`` of ``\u2022 Albion | Ref\tN7``),
                # never that whole line flattened.
                nxt = next_filled(shown, n + 1)
                span = value_below(nxt)
                value = _squash(nxt[span[0] : span[1]]) if span else ""
            out.append((_squash(unquoted_label(m.group("label"))), value))
    # A field of an array's element is another record's: it stands against
    # the record's own field of its label, never in for one.
    return element_fields_against(out, elements)


def _label_units(label: str) -> set[str]:
    """Every unit a label names in parentheses (``Mg`` of ``Weight (Mg)``,
    ``Mg`` and ``kg`` of ``Weight (Mg) in bins (kg)``), as values compare."""

    return {_unit_as_compared(n) for n in _label_notes(label) if _is_unit(n)}


#: A word of a label, each letter with its combining marks (``Cafe\u0301``,
#: ``\u0915\u0932\u093e``): a vowel sign is part of its word, so ``\u0915\u0932\u093e``
#: is never ``\u0915\u0932``.
_LABEL_WORD = re.compile(rf"(?:[^\W_][{COMBINING_MARKS}]*)+")


def _label_words(label: str) -> list[str]:
    """The words of ``label`` (:data:`_LABEL_WORD`), in one spelling of each
    character and one case, as every label compares (:func:`~openadapt.
    transducer_fields.label_fold`: ``e\u0301`` reads ``\u00e9``,
    ``Stra\u00dfe`` ``strasse``)."""
    return _LABEL_WORD.findall(label_fold(label))


def _label_tokens(label: str) -> set[str]:
    return {w for w in _label_words(label) if len(w) > 1 and w not in _LABEL_STOPWORDS}


def _own_write_label(ob: CompiledFieldObligation, label: str) -> bool:
    """A read-back field ``label`` is ``ob``'s own as labels compare, each
    unit in parentheses in its own case wherever it is (``weight (Mg) per
    shipment``; ``Weight (mg) per shipment`` is another field's), as the
    shared matcher binds a label (``ID`` for ``Set ID``)."""
    return unit_label_key(label) in {unit_label_key(lb) for lb in _labels(ob)}


def _write_field(ob: CompiledFieldObligation, label: str) -> bool:
    """A read-back field ``label`` is one :func:`_write_value_proven` reads
    ``ob``'s written value from: its own (:func:`_own_write_label`), or one
    sharing a word with its label (``Note`` for ``Delivery Note``,
    ``Billing Currency`` for ``Default Currency``), never its history
    (``Previous Weight (Mg)``), nor its current field when its own label
    names history (``Balance`` for ``Previous Balance``), nor one naming another unit or note anywhere
    in it, in any case (``Weight (mg)`` or ``Weight (mg) per shipment`` for
    ``Weight (Mg)``). The same fields never show a fallback identity
    (:func:`_not_identity_field`): what they show is the value written."""
    if _own_write_label(ob, label):
        return True
    wanted = set().union(*(_label_tokens(lb) for lb in _bind_labels(ob)))
    words = _label_tokens(label)
    # A word naming history on either side alone (``Balance`` for
    # ``Previous Balance``, ``Previous Balance`` for ``Balance``) is
    # another field: its history, or what is current beside it.
    if (
        not wanted & words
        or (words ^ _label_tokens(ob.label or "")) & HISTORY_LABEL_WORDS
    ):
        return False
    notes = _label_notes(ob.label or "")
    return not notes or _label_notes(label) in (set(), notes)


def _write_value_proven(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
    owned: bool = False,
) -> bool:
    """A written value is proven by the read-back's field for its label
    (:func:`_write_verdict`)."""
    return _write_verdict(ob, text, written, owned) is True


def _write_verdict(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
    owned: bool = False,
) -> bool | None:
    """:func:`_write_verdicts`, a fallback label's verdict (``Billing
    Currency`` for ``Default Currency``) folded: ``True`` when one label
    proves it."""
    got = _write_verdicts(ob, text, written, owned)
    return any(got.values()) if isinstance(got, dict) else got


def _write_verdicts(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
    owned: bool = False,
) -> bool | None | dict[str, bool]:
    """Whether the read-back's field for a written value's label proves it
    (``True``), shows another value (``False``), or ``text`` shows no field
    it reads at all (``None``): one part of a record (:func:`~openadapt.
    transducer_fields.json_record_parts`) saying nothing of a write never
    stands against another part that proves it, while one showing its
    field with another value always does.

    When the instruction's label binds on the read-back (``Tax ID: X``), every
    bound value must equal the expected value under the strict matcher. When it
    doesn't (the page calls the field ``Billing Currency`` where the
    instruction said ``Default Currency``, or ``Customer Details`` where it
    said ``details``), the value must be the whole value of a field whose
    label shares a word with the instruction's label. A value found inside a
    longer field, or only under an unrelated label, is not proof, so ``5``
    never verifies against ``Dose: 50 mg``.

    One field proves one write: a field under another write's own label
    (``written``: ``Shipping Status`` beside ``Billing Status``) is that
    write's, never the shared-word fallback of this one, nor is a shorter
    label two writes share a word with (``Status`` for both), and once the whole
    read-back (of which ``text`` is one record) shows this write's own label
    (``owned``), only its own label proves it on any record of it, as the
    whole read-back owns the fields: record A's ``Shipping Status`` never
    stands in for the ``Billing Status`` record B shows.

    A verdict by a fallback label is given by label (:func:`unit_label_key`
    to whether every value under it is the written one), so the parts of a
    record (:func:`diff_readback_against_obligations`) are judged as the
    record whole is: by one label proved on every part showing it, never
    one part's ``Billing Currency`` and another's ``Payment Currency``.
    """

    # Never a field its own label names history, nor the value a history
    # label alone on its line leaves to the line below it (``Previous
    # Entry:`` then ``{"Dose": "5"}``), read before any write binds, what a
    # history header or heading holds read out first (:func:`~openadapt.
    # transducer_fields.current_fields`); a label naming history itself
    # (``Previous Balance``) keeps its own field and no other history
    # (:func:`~openadapt.transducer_fields.without_history_fields`), as the
    # runtime reads a write.
    keep = ob.label or ""
    text = without_history_fields(current_fields(text, keep=keep), keep=keep)
    # A key nested inside a JSON object's value is a field too, at any depth
    # (``{"Record": {"Dose": "50"}}``), as every write and identity check
    # reads one (:func:`_field_parts`).
    lines = _field_parts(text, nested=True, keep=ob.label or "")
    # The units the obligation's own label names (``Mg`` of ``Weight
    # (Mg)``), which a field matched by a shorter label must show too.
    own_units = _label_units(ob.label or "")
    # Labels as labels compare, each unit in parentheses in its own case
    # wherever it is (``weight (Mg) per shipment``): ``Weight (mg) per
    # shipment`` is another field's.
    exact = [(lb, v) for lb, v in lines if _own_write_label(ob, lb)]
    if exact:
        # Each field up to the next one on its line (:func:`_field_parts`),
        # and every one of them must be it (``Weight (Mg): 9`` beside or
        # after ``Weight (Mg): 5`` is not), a unit it shows the one its
        # label names (``5 mg`` is never ``Weight (Mg)``'s ``5``).
        for label, value in exact:
            # The units its label shows, else the obligation's (``Weight:
            # 5 kg`` matched as ``Weight`` is still ``Weight (Mg)``'s).
            units = _label_units(label) or own_units
            if not _whole_line_value_matches(ob.expected_value, value, units=units):
                return False
        # Every other form of the label agrees too: ``"Zone": Wrong`` or
        # ``{"Zone": "Wrong"}`` under ``Zone: Ready`` is another value.
        return not _other_form_contradicts(ob, text, {lb for lb, _v in exact})
    proven = _bound_write_proven(ob, text, own_units)
    if proven is not None:
        return proven
    if owned:
        return None  # the whole read-back shows it under its own label
    # Every line of one label must hold the value: ``Weight (Mg): 9`` stands
    # against ``Weight (Mg): 5``, whichever comes first, and so does an empty
    # one (``Zone<tab>| Rack: x`` shows ``Zone`` empty). A field another
    # write may read too, by its own label or a shared word (``Status`` for
    # ``Shipping Status`` and ``Billing Status``), has no one owner, and is
    # never this one's.
    mine = unit_label_key(ob.label or "")
    rivals = [
        o
        for o in written
        if o is not ob and o.kind == "write" and unit_label_key(o.label or "") != mine
    ]
    by_label: dict[str, list[str]] = {}
    for label, value in lines:
        if _write_field(ob, label) and not any(_write_field(o, label) for o in rivals):
            by_label.setdefault(unit_label_key(label), []).append(value)
    proved: dict[str, bool] = {}
    for label, values in by_label.items():
        proved[label] = True
        for value in values:
            if not _whole_line_value_matches(
                ob.expected_value, value, strict=True, units=own_units
            ):
                proved[label] = False
                break
    return proved or None


def _shows_own_label(ob: CompiledFieldObligation, text: str) -> bool:
    """``text`` shows a field under ``ob``'s own label (:func:`_own_write_label`),
    the record as it is now, read as :func:`_write_value_proven` reads it."""
    keep = ob.label or ""
    now = without_history_fields(current_fields(text, keep=keep), keep=keep)
    return any(
        _own_write_label(ob, lb) for lb, _v in _field_parts(now, nested=True, keep=keep)
    )


def _other_form_contradicts(
    ob: CompiledFieldObligation, text: str, labels: Collection[str]
) -> bool:
    """A form of one of ``labels`` other than as shown, quoted or a JSON
    key (``"Zone": Wrong``, ``{"Tag": "Blue", "Zone": "Wrong"}``), binds a
    value in ``text`` (:func:`_bound_field`) that is not ``ob``'s written
    one. Each field shown under one of ``labels`` itself is read by its own
    rule, so it is blanked first (:func:`_blank`)."""
    shown = {unit_label_key(lb) for lb in labels}
    rows = []
    for line in text.split("\n"):
        gone = [
            (a, b)
            for a, b in _field_spans(line)
            for m in [field_match(line[a:b])]
            if m is not None and unit_label_key(m["label"]) in shown
        ]
        rows.append(_blanked(line, gone))
    scanned = _label_scan_text(ob.expected_value, "\n".join(rows))
    for label in labels:
        if _has_unit_note(label):
            continue  # the shared matcher binds a label in any case: ``(mg)``
        result = _bound_field(ob.expected_value, scanned, label)
        if result.basis == "label" and result.verdict is not Verdict.MATCH:
            return True
    return False


def _bound_write_proven(
    ob: CompiledFieldObligation, text: str, own_units: Collection[str]
) -> bool | None:
    """Whether every value the shared matcher binds to one of ``ob``'s
    labels in ``text`` (:func:`_bound_field`: ``Zone: x``, ``"Zone": x``,
    ``{"Zone": "x"}`` alike) is its written value, a unit's case kept
    (``\u2212123 Mg per shipment`` is not ``\u2212123 mg per shipment``), a
    unit it shows one the obligation's label names (``Weight: 5 kg`` is
    never ``Weight (Mg)``'s ``5``); ``None`` when none binds."""
    for label in _bind_labels(ob):
        if _has_unit_note(label):
            continue  # the shared matcher binds a label in any case: ``(mg)``
        scanned = _label_scan_text(ob.expected_value, text)
        result = _bound_field(ob.expected_value, scanned, label)
        if result.basis == "label":
            bound = result.bound_values
            return result.verdict is Verdict.MATCH and not any(
                _unit_case_differs(v, ob.expected_value)
                or _other_unit(ob.expected_value, v, own_units)
                or not shows_whole_uri(ob.expected_value, v)
                for v in bound
            )
    return None


def _label_notes(label: str) -> set[str]:
    """Every note in parentheses in a label, wherever it is (``Mg`` of
    ``Weight (Mg)`` and of ``Weight (Mg) per shipment``), its case kept."""
    return {" ".join(n.split()) for n in re.findall(r"\(([^()]*)\)", label)}


def _whole_line_value_matches(
    expected: str, value: str, strict: bool = False, units: Collection[str] = ()
) -> bool:
    """``value`` (a whole field value) is ``expected``, allowing only unit words
    after a number (``5 mg`` for ``5``), never only with ``strict``, and
    with ``units`` (those its label names) only one of them (``5 Mg`` under
    ``Weight (Mg)``, never ``5 mg`` or ``5 kg``); a unit after a number in
    either keeps its case (``\u2212123 Mg per shipment`` is not
    ``\u2212123 mg per shipment``, quoted or ending a sentence or not:
    :func:`~openadapt.transducer_quantity._unit_case_differs`)."""

    if expected.strip() and not value.strip():
        return False  # an empty field never shows a value
    if expected.strip() and not any(ch.isalnum() for ch in expected):
        # Punctuation alone (``.``, ``-``, ``/``): that, never ``/!`` or ``""``.
        return _unquoted(_squash(value)) == _unquoted(_squash(expected))
    if _inside_quantity(expected, value):
        return False  # ``\u20ac123.00%``, ``\u20ac123.00/kg``: another quantity
    if _unit_case_differs(value, expected) or unit_case_conflict(expected, value):
        # A unit in another case, in the whole line or in whatever part of
        # it a match below takes for the value (``\u2212123 Mg per shipment |
        # Tag: X``, ``"\u2212123 Mg per shipment" but expired``).
        return False
    if _other_unit(expected, value, units):
        return False  # ``5 mg``, ``5 kg`` or ``5 mmol`` under ``Weight (Mg)``
    if _own_uri_end(expected):
        # A URI with its own last ``.`` or ``)``, quoted or not
        # (``'https://kb.test/file.'``, ``https://kb.test/file.``): that whole
        # URI, never ``https://kb.test/file`` nor ``https://kb.test/file.csv``.
        if not shows_whole_uri(expected, value):
            return False
    elif not uris_of(expected) <= uris_of(value):
        return False  # ``urn:example:abc`` is never ``urn:example:ABC``
    want, seen = currency_of(_bare(expected)), currency_of(_bare(value))
    if want and seen and want != seen:
        return False  # ``USD 5.00`` or ``$5.00`` is never ``5.00 EUR``
    if want and not seen and _value_unit(_bare(value))[1]:
        return False  # ``5.00%`` or ``5.00 kg`` is never ``5.00 EUR``
    if want and seen:
        # Each an amount alone: one currency spelled two ways (``\u20ac5.00``
        # is ``5.00 EUR``), its ``+`` part of it (``EUR +5`` is never ``5
        # EUR``), never anything looser below.
        return same_money(value, expected)
    if _norm_value(_bare(value)) == _norm_value(_bare(expected)):
        return True  # one quantity spaced or not: ``123Mg`` is ``123 Mg``
    if "|" in value and "|" not in expected:
        return False  # ``Ready | on hold`` is one value, never ``Ready``
    if evaluate_field(expected, value).verdict is Verdict.MATCH:
        return True
    if strict:
        return False
    if re.search(r";|\s{2,}", value):
        return False
    found = evaluate_field(expected, f"Field: {value}", label="Field")
    # The value bound is the whole field, never a quoted part of it before a
    # qualifier (``"Ready" (old)``, ``"urn:example:ABC" (old)``).
    whole = _norm_value(_unquoted(_squash(value)))
    return found.verdict is Verdict.MATCH and all(
        _norm_value(_unquoted(_squash(b))) == whole for b in found.bound_values
    )


#: What follows a quantity inside a longer one (:func:`_inside_quantity`):
#: a suffix, a unit, a product or a spaced join.
_SUFFIX = re.compile(rf"[\w%/\u00b5\u03bc\u03a9]|{_PRODUCT}|{_SPACED_JOIN}", re.I)


def _inside_quantity(expected: str, value: str) -> bool:
    """``expected``, a quantity alone (``\u20ac123.00``, ``125.0 N``), shows in
    ``value`` only inside a longer one (``\u20ac123.00%``, ``\u20ac123.00k``,
    ``\u20ac123.00 / kg``, ``125.0 N\u00b7m``): a suffix or unit right after
    it makes it another, whatever a looser match below would take."""
    core = _bare(expected)
    if not _value_unit(core)[1] or quantity_count(core, value):
        return False
    if _amount(core):
        # One worth however its decimals are spelled (``$5`` for ``$5.00``,
        # as the matcher below reads it): a suffix after it (``$5%``,
        # ``$5.00 %``) still makes it another, and so does its number under
        # another unit with no currency sign (``5%``, ``5 mg``, ``5 \u20ac``).
        return suffixed_amount(core, value) or amount_in_other_unit(core, value)
    # By plain string search, never a pattern of the value (:func:`~
    # openadapt.transducer_fields.literal_spans`).
    return bool(literal_spans(_squash(value), core, fold=True, then=_SUFFIX))


def _other_unit(expected: str, value: str, units: Collection[str]) -> bool:
    """``value`` shows a unit after its number (``5 mmol``, ``5 Mg/kg/day``)
    that is none of ``units``, those a label names, for an ``expected`` that
    names none: ``5 kg`` is never ``Weight (Mg)``'s ``5``."""
    _number, unit = _value_unit(value)
    return bool(units and unit and not _value_unit(expected)[1]) and (
        _unit_as_compared(unit) not in units
    )


def field_value_matches(expected: str, value: str) -> bool:
    """``value``, a field's whole value on a read-back, is ``expected`` as the
    obligation matcher reads it (``12/16/2026`` for ``2026-12-16``, ``5 mg``
    for ``5``)."""

    return _whole_line_value_matches(expected, value)


def _identity_proven(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
) -> bool:
    """The record's identity is the whole value of some field on the read-back,
    a URI in it as URIs compare and a unit in its own case
    (:func:`~openadapt.transducer_quantity._unit_case_differs`):
    ``urn:example:abc`` is not ``urn:example:ABC``. A past field (``Previous
    Ref = urn:example:ABC``, :func:`~openadapt.transducer_fields.
    without_history_fields`) names no record now, and the identity's own
    field showing another value (``Ref: urn:example:abc``) refutes it. A
    fallback identity (``named 'Alpha'``) is never shown by a field one of
    ``written``, the instruction's writes, names (``Note: Alpha`` for ``Set
    Note to 'Alpha'``): that is the value written, not the record's name."""

    want = ob.expected_value
    text = without_history_fields(current_fields(text))
    if identity_contradicted(ob, text):
        return False
    other = _not_identity_field(ob, written)
    # Each field nested inside a JSON object's value too (``{"Entry":
    # {"Ref": "Beta"}}``), as :func:`identity_contradicted` reads them.
    parts = [
        (lb, v)
        for lb, v in _field_parts(text, nested=True)
        if not (other and other(lb, v))
    ]
    if other and not ob.fallback:
        text = _unlabeled(text)  # its own fields are ``parts``
    elif other:
        text = _unlabeled(text, other, layouts=True)
    return _shows_identity(want, text) or any(
        value.strip() and _shows_identity(want, value) for _l, value in parts
    )


def _not_identity_field(
    ob: CompiledFieldObligation, written: Sequence[CompiledFieldObligation] = ()
) -> Callable[[str], bool] | None:
    """Which field labels never show ``ob``'s identity, if any. One the
    instruction names a field for (``with Ref 'A'``) shows in a field whose
    label holds every word of its own (``Ref``, ``Record ID`` for ``ID``,
    never ``Billing Code`` for ``Shipping Code`` nor ``Parent ID`` for
    ``Record ID``) or in text no field holds (a heading, ``Record #A``),
    never in another field (``Note: A``); a ``record`` one in any. A
    fallback one (``named 'Alpha'``) never in a field one of ``written``
    writes into (:func:`_writes_into`: ``Note: Alpha`` for ``Set Note to
    'Alpha'`` or ``Set Delivery Note to 'Alpha'``, ``ID: Alpha`` for ``Set
    ID to 'Alpha'``, ``Delivery Note: Alpha`` for ``Set Shipping Note to
    'Alpha'``, never ``Account Name: North`` for ``Set Account Status to
    'Processed'``). Each takes a field's label and, where shown, its value."""
    own = set() if ob.fallback else _identity_label_tokens(ob.label or "")
    if not own <= {"record"}:
        return lambda label, _value=None: not own <= _identity_label_tokens(label)
    mine = [w for w in written if w.kind == "write" and w.label]
    if not (ob.fallback and mine):
        return None
    return lambda label, value=None: any(_writes_into(w, label, value) for w in mine)


def _writes_into(
    w: CompiledFieldObligation, label: str, value: str | None = None
) -> bool:
    """A read-back field ``label`` may hold ``w``'s written value: one the
    write reader reads it from (:func:`_write_field`) whose words are all
    the write's own or hold all of them (``Note`` or ``Delivery Note`` for
    ``Delivery Note``, ``Delivery Note`` for ``Note``, ``ID`` for ``ID``),
    or one showing it, its ``value`` the value written (``Delivery Note:
    Albion`` for ``Set Shipping Note to 'Albion'``: that is the write read
    back), never one that only shares a word with it and names another
    field with another value (``Account Name: North`` for ``Account
    Status``)."""
    if not _write_field(w, label):
        return False
    if _own_write_label(w, label):
        return True
    if value is not None and field_value_matches(w.expected_value, value):
        return True
    words = _label_tokens(label)
    wanted = set().union(*(_label_tokens(lb) for lb in _bind_labels(w)))
    return bool(words and wanted) and (words <= wanted or wanted <= words)


def identity_scope(
    ob: CompiledFieldObligation,
    text: str,
    written: Sequence[CompiledFieldObligation] = (),
) -> str:
    """``text`` with every field blanked, label and value, and so each a
    write fills for a fallback identity in any layout the write reader
    binds (:func:`_unlabeled`): where a pinned value may stand for ``ob``
    whole token alone, text no field holds (a heading, ``Record #A``). A
    field's value shows it only whole (:func:`_identity_proven`: never ``N7``
    of ``Customer Ref: N7 West``), and a label never (``Batch ID: B`` shows
    no ``Batch``)."""
    other = _not_identity_field(ob, written)
    if other and ob.fallback:
        text = _unlabeled(text, other, layouts=True)
    return _unlabeled(text)


def field_values_only(
    text: str,
    pins: Mapping[str, str] | None = None,
    same: Callable[[str, str], bool] | None = None,
) -> str:
    """``text`` with every field's label blanked, a tab field's too
    (``Batch ID\tB``), its value and text no field holds kept
    (:func:`_unlabeled`): where a pinned value may show, never a label
    (``Batch ID: B`` shows no ``Batch``, whatever else is pinned; ``ID:
    Batch`` and a heading ``Batch`` do). A blanked label leaves a barrier
    (:data:`~openadapt.transducer_fields.FIELD_BARRIER`), so two fields'
    values never read as one (``Carrier: Copper`` then ``Region: Bay``
    shows no ``Copper Bay``, nor ``Copper | Bay``). One label alone is part
    heading: where the words ending it name the key of ``pins`` its value
    is pinned under, whole or by their initials, and the words before them
    are another pinned value (``Ada Quill DOB: 1959-08-03`` for ``patient``
    ``Ada Quill`` and ``date_of_birth`` ``1959-08-03``), those words are
    text no field holds (:func:`_pinned_heading`). A label naming the key
    of a pin (``Batch ID`` for ``id``) shown again with another value, as
    ``same`` compares them (``Batch ID: B`` and ``Batch ID: C``, ``Batch
    ID: urn:demo:X`` and ``Batch ID: urn:demo:x``), in any spelling of it
    (``Caf\u00e9 ID`` and ``Cafe\u0301 ID``: :func:`_label_key`), names no
    one record: nothing then shows a pin (``""``), whatever else would
    (``Name: Batch``, ``Note: B``). So does a label that is a pinned key
    itself, as labels compare (``ID`` for ``id``), shown once with another
    value than that key's pin (``ID: C`` beside ``Note: B`` for ``id``
    ``B``): the record's own field names another record, as the runtime
    reads every field under a pinned key's label. A shown value is a pin as
    ``same`` compares them, else in one case and spacing."""
    keyed = {str(k): str(v) for k, v in (pins or {}).items()}
    alike = same or (lambda shown, pin: _squash(shown).lower() == _squash(pin).lower())
    own = {_label_key(k): v for k, v in keyed.items()}
    shown: dict[str, list[str]] = {}
    for lb, v in _field_parts(text, nested=True) if keyed else []:
        shown.setdefault(_label_key(lb), []).append(v)
    if any(
        (
            _names_pinned_key(name, keyed)
            and any(not alike(v, vals[0]) for v in vals[1:])
        )
        or (name in own and any(_contradicts_pin(v, own[name], alike) for v in vals))
        for name, vals in shown.items()
    ):
        return ""

    def heading(label: str, value: str) -> int:
        return _pinned_heading(label, value, keyed, alike)

    return _unlabeled(text, lambda _l, _v: False, values=True, heading=heading)


def _contradicts_pin(shown: str, pin: str, same: Callable[[str, str], bool]) -> bool:
    """``shown``, a field's value under a pinned key's own label, is another
    value than ``pin`` as ``same`` compares them, perhaps ending a sentence
    (``MRN: 12.``, ``Ref: urn:example:A.``), but for a URI pin that asks
    for its own last ``.`` and is not shown with it (:func:`~openadapt.
    transducer_fields.shows_whole_uri`: ``https://r.test/x/..`` is no
    ``https://r.test/x/.``); an empty field contradicts nothing."""
    value = _squash(shown)
    period = shows_whole_uri(pin, value) and same(value.removesuffix("."), pin)
    return bool(value) and not (same(value, pin) or period)


def _label_key(label: str) -> str:
    """``label`` as a read-back's labels compare, displayed or a pin's key
    alike (:func:`~openadapt.transducer_fields.label_key`: ``Cafe\u0301 ID``
    is ``Caf\u00e9 ID``, ``Record_ID`` is ``record id`` as ``record_id`` is,
    ``Stra\u00dfe`` is ``STRASSE``)."""
    return label_key(label)


def _names_pinned_key(label: str, pins: Mapping[str, str]) -> bool:
    """``label`` ends with the words naming the key of one of ``pins``, whole
    or by their initials (``Batch ID`` for ``id``, ``Ada Quill DOB`` for
    ``date_of_birth``), as :func:`_pinned_heading` reads a key, each word in
    one spelling (:func:`_label_words`: a key ``Cafe\u0301`` names
    ``Caf\u00e9``)."""
    words = _label_words(label)
    for key in pins:
        names = _label_words(key)
        initials = ["".join(n[0] for n in names)] if len(names) > 1 else None
        if names and (words[-len(names) :] == names or words[-1:] == initials):
            return True
    return False


def _pinned_heading(
    label: str, value: str, pins: Mapping[str, str], same: Callable[[str, str], bool]
) -> int:
    """How many characters at the start of ``label``, a field's label whose
    value is ``value``, are a heading, not the label: words that are one
    pinned value whole (``same``), before words naming the key another is
    pinned under, ``value`` (``Ada Quill`` of ``Ada Quill DOB`` for
    ``date_of_birth``, ``DOB`` its initials; ``Ada Quill Date of Birth``
    too); else ``0``. ``Batch ID`` for ``code`` ``B`` holds none: ``ID``
    names no ``code``."""
    for key, pin in pins.items():
        if not same(value, pin):
            continue
        names = _label_words(key)
        initials = "".join(n[0] for n in names) if len(names) > 1 else None
        for gap in re.finditer(r"\s+", label):
            words = _label_words(label[gap.end() :])
            if words != names and words != [initials]:
                continue
            head = label[: gap.start()]
            if any(k != key and same(head, p) for k, p in pins.items()):
                return gap.start()
    return 0


def _in_uri(part: str, m: re.Match[str]) -> bool:
    """The separator of ``m``, :data:`~openadapt.transducer_fields.FIELD_PART`
    matched on ``part``, is inside a URI of it: ``https:`` or ``urn:`` is no
    label (``https://a.test/P`` alone on its line, ``See urn:example:AX``)."""
    return any(
        u < m.start("value") and v > m.end("label") for u, v in iter_uri_spans(part)
    )


def _blank(line: str, a: int, b: int) -> str:
    """``line`` with ``line[a:b]`` blanked: a barrier
    (:data:`~openadapt.transducer_fields.FIELD_BARRIER`) then a space for
    each other character, so what stands either side of it never reads as
    one run of words (``Copper`` then ``Bay`` is never ``Copper Bay`` nor
    ``Copper | Bay``), nor a URI before it as running on into it."""
    return _blanked(line, [(a, b)])


def _blanked(line: str, spans: Sequence[tuple[int, int]]) -> str:
    """``line`` with each of ``spans`` (in order, apart) blanked as
    :func:`_blank` blanks one, the line built once however many fields on
    it go (``Mode: Active | Mode: Active | ...``), never again for each."""
    out, at = [], 0
    for a, b in spans:
        if b > a:
            out += [line[at:a], FIELD_BARRIER, " " * (b - a - 1)]
            at = b
    return "".join([*out, line[at:]]) if out else line


#: A label alone on its line (``Note``), after any list mark: its value is
#: the next non-empty line, where ``blank`` names it a field.
_BARE_LABEL = re.compile(rf"^[ \t]*{_LIST_MARK}(?P<label>[^\t:=\n]+?)[ \t]*$")


def _unlabeled(
    text: str,
    blank: Callable[[str, str | None], bool] | None = None,
    values: bool = False,
    layouts: bool = False,
    heading: Callable[[str, str], int] | None = None,
) -> str:
    """``text`` with every ``Label: value`` field blanked
    (:data:`~openadapt.transducer_fields.FIELD_PART`), and every
    ``Label<tab>value`` one, read first, up to the next field on its line
    (:func:`~openadapt.transducer_fields.field_match`: ``Customer Ref\tN7
    West``, ``Note\turn:example:AX``), or only those ``blank`` takes, given
    the label and the value shown, each a barrier then a space for each
    other character (:func:`_blank`),
    and so the value on the next non-empty line of one shown with none on
    its own (``Note:`` then ``A``, or ``A | Status: Ready``:
    :func:`~openadapt.transducer_fields.value_below`): what is left is text
    no such field holds. A ``Label:`` inside a URI is none
    (:func:`_in_uri`). With ``values``, every other field keeps only its
    value, its label blanked too, but for as many characters at its start
    as ``heading`` takes as a heading, given its label and value
    (:func:`_pinned_heading`). With ``layouts``, a field ``blank`` takes is
    blanked shown as a label alone on its line, with its value the next
    one, too (``Note`` then ``Albion``), as the write reader binds it."""
    lines = []
    below = False  # a field above left its value to this line
    rows = split_lines(text)
    ahead = 0  # the next non-empty line, each found once whatever asks

    def shown_below(n: int) -> str | None:
        # The value the next non-empty line shows (:func:`~openadapt.
        # transducer_fields.value_below`), read only for a label left with
        # none, never a copy of the lines after each one.
        nonlocal ahead
        ahead = max(ahead, n + 1)
        while ahead < len(rows) and not rows[ahead].strip():
            ahead += 1
        nxt = rows[ahead] if ahead < len(rows) else ""
        span = value_below(nxt)
        return nxt[span[0] : span[1]].strip() if span else None

    for n, line in enumerate(rows):
        if below and line.strip():
            below = False
            span = value_below(line)
            if span:
                line = _blank(line, *span)
        pairs = json_field_leaves(line)
        if pairs is not None:
            # A JSON object is read as JSON (:func:`~openadapt.
            # transducer_fields.json_fields`): its keys are its labels,
            # never text a pinned value shows in (``{"Note": "x", "Beta":
            # "y"}`` shows no ``Beta``), each value kept as every other
            # field's is, a barrier before each. With ``values``, only the
            # scalars a value holds at any depth, never a nested object's
            # key (``{"Note": {"Beta": "x"}}`` shows ``x`` alone:
            # :func:`~openadapt.transducer_fields.json_field_leaves`).
            kept = [
                [f"{k}: {v}"] if not values else leaves
                for k, v, leaves in pairs
                if blank is not None and not blank(unquoted_label(k).strip(), v)
            ]
            lines.append("".join(FIELD_BARRIER + v for vs in kept for v in vs))
            continue
        if layouts and blank is not None and not field_match(line):
            m = _BARE_LABEL.match(line)
            if m and m["label"].strip() and blank(m["label"].strip(), shown_below(n)):
                below = True
                lines.append(_blank(line, 0, len(line)))
                continue
        # Each field's span to blank, the line built once with them all
        # (:func:`_blanked`), never again for each field on it.
        gone: list[tuple[int, int]] = []
        for a, b in _field_spans(line):
            m = field_match(line[a:b])
            if not m or _in_uri(line[a:b], m) or _iso_part(line[a:b]):
                # ``https:`` of a URI is no label, nor ``2026-12-11T08`` of
                # an ISO-8601 date and time shown alone.
                continue
            label, value = m["label"].strip(), m["value"]
            # A label ending its line with no value shows the one below it
            # (``Delivery Note:`` then ``Albion``).
            shown = value if value.strip() else shown_below(n) if b == len(line) else ""
            if blank is None or blank(label, shown):
                gone.append((a, b))
                below = not value.strip() and b == len(line)
            elif values:
                keep = heading(label, value) if heading else 0
                start = a + m.start("label") + keep if keep else a
                gone.append((start, a + m.start("value")))
        lines.append(_blanked(line, gone))
    return "\n".join(lines)


def _iso_part(part: str) -> bool:
    """``part``, one field of a line, is one ISO-8601 date and time alone,
    after any list mark (:func:`~openadapt.transducer_fields.iso_span`:
    ``2026-12-11T08:45:00Z``, ``- 2026-W50-5T08:45:00Z``): a value whole,
    never a ``Label: value``."""
    return iso_span(part) is not None


def _shows_identity(want: str, value: str) -> bool:
    return (
        evaluate_field(want, value).verdict is Verdict.MATCH
        and not _unit_case_differs(value, want)
        and shows_whole_uri(want, value)
    )


#: Words a label names a record's identity with (``Ref``, ``Record ID``,
#: ``URN``).
_IDENTITY_WORDS = IDENTITY_WORDS


def _identity_label_tokens(label: str) -> set[str]:
    """:func:`_label_tokens`, but ``id`` kept, an ``ID`` label names a field,
    and so is a one-character qualifier, any letter in either case or a
    digit (``A`` of ``Zone A Code``, ``x`` of ``Zone x Code``, ``\u03b1`` of
    ``Zone \u03b1 Code``, ``2`` of ``Line 2 Ref``): ``Zone B Code``, ``Zone
    Y Code`` and ``Zone \u03b2 Code`` are other fields; ``e\u0301`` reads
    ``\u00e9`` (NFC), and every word keeps the marks NFC leaves on it
    (:data:`_LABEL_WORD`: ``\u0915\u093c`` of ``Zone \u0958 Code`` is not
    ``\u0915``, nor ``\u0915\u0932\u093e`` of ``Zone \u0915\u0932\u093e
    Code`` ``\u0915\u0932``)."""
    words = set(_label_words(label))
    one = {w for w in words if len(re.sub(f"[{COMBINING_MARKS}]", "", w)) == 1}
    return _label_tokens(label) | (words & {"id"}) | one


def identity_contradicted(ob: CompiledFieldObligation, text: str) -> bool:
    """A current field of the read-back (never a past one: ``Previous Ref =
    urn:example:ABC``, :func:`~openadapt.transducer_fields.
    without_history_fields`) names another record than ``ob``'s identity:
    its own field, the one its label names (``Ref``, ``ID``, ``Record``),
    empty or showing another value (``Ref:``, ``Record: Beta``). Where its
    own field shows it, that field is the record's, whatever another field
    holds (``Parent ID: urn:example:abc``). A fallback identity, one the
    instruction gave no field for (``record``), has no own field (``Record:
    123`` beside ``Name: Alpha`` names no other record). With no own field
    shown, any field for a fallback identity,
    and any identity-bearing field (:data:`_IDENTITY_WORDS`) for one it did,
    showing one of its URIs in another case (``ID: urn:example:abc`` beside
    ``Note: urn:example:ABC``) names another record. A sub-entity's own
    identity (``Owner``'s ``ID: S02`` beside ``A01``) names none: it is read
    without them (:func:`~openadapt.transducer_fields.without_sub_entities`)."""

    want = ob.expected_value
    if not want:
        return False
    own = set() if ob.fallback else _identity_label_tokens(ob.label or "")
    text = without_sub_entities(text)
    parts = _field_parts(without_history_fields(current_fields(text)), nested=True)
    mine = [v for label, v in parts if own and _identity_label_tokens(label) == own]
    if mine:
        return not all(v.strip() and _shows_identity(want, v) for v in mine)
    generic = own <= {"record"}
    wanted = uri_list(want)
    return any(
        (generic or _identity_label_tokens(label) & _IDENTITY_WORDS)
        and any(
            u != w and u.lower() == w.lower() for u in uri_list(value) for w in wanted
        )
        for label, value in parts
    )


def _value_located(ob: CompiledFieldObligation, text: str) -> bool:
    """The value appears in ``text`` as whole tokens. Locates, never proves."""

    if not ob.expected_value:
        return False
    return occurrences(ob.expected_value, text, kind=_evidence_kind(ob)) > 0


def compile_obligations_from_spec(
    task_instruction: str,
    structured_fields: Mapping[str, Any] | None = None,
) -> list[CompiledFieldObligation]:
    """Extract every typed fact (IDs, dates, amounts, codes, quoted phrases)
    from a spec or prompt.

    These are facts the text mentions, not values a run must save: a pasted
    letter's dates and amounts come out too. The runtime compiles save
    obligations with
    :func:`openadapt.transducer_write_intents.compile_write_obligations` and
    uses this function only for document facts, which are never required.
    """
    out: list[CompiledFieldObligation] = []
    seen: set[tuple[str, str]] = set()

    def add(
        kind: str, label: str, value: str, *, exact: bool, field_id: str = ""
    ) -> None:
        value = str(value).strip()
        if not value or (kind, value) in seen:
            return
        seen.add((kind, value))
        out.append(
            CompiledFieldObligation(
                field_id=field_id or f"{kind}:{value}",
                kind=kind,
                label=label,
                expected_value=value,
                exact_match=exact,
            )
        )

    for key, val in (structured_fields or {}).items():
        if val is None or isinstance(val, (Mapping, list, tuple, set)):
            continue
        sval = str(val).strip()
        if not sval or isinstance(val, bool):
            continue
        has_code = bool(
            _ID_RE.fullmatch(sval)
            or _HCPCS_RE.fullmatch(sval)
            or _ICD_RE.fullmatch(sval)
        )
        add(
            "field",
            str(key),
            sval,
            exact=has_code or sval.isdigit(),
            field_id=f"field:{key}",
        )

    text = task_instruction or ""
    consumed: list[tuple[int, int]] = []

    def free(span: tuple[int, int]) -> bool:
        return not any(span[0] < e and s < span[1] for s, e in consumed)

    for m in _QUOTED_RE.finditer(text):
        consumed.append(m.span())
        add("phrase", "required phrase", m.group(1), exact=False)
    for m in _ID_RE.finditer(text):
        if free(m.span()):
            consumed.append(m.span())
            add("identifier", m.group(0).split("-")[0], m.group(0), exact=True)
    for m in _NPI_RE.finditer(text):
        if free(m.span(1)):
            consumed.append(m.span(1))
            add("identifier", "NPI", m.group(1), exact=True)
    for rx in (_ISO_DATE_RE, _US_DATE_RE):
        for m in rx.finditer(text):
            if free(m.span()):
                consumed.append(m.span())
                add("date", "date", m.group(0), exact=False)
    for m in _AMOUNT_RE.finditer(text):
        if free(m.span()):
            consumed.append(m.span())
            add("amount", "amount", m.group(0), exact=True)
    for m in _CPT_CTX_RE.finditer(text):
        if free(m.span(1)):
            consumed.append(m.span(1))
            add("cpt", "CPT code", m.group(1), exact=True)
    for m in _HCPCS_RE.finditer(text):
        if free(m.span()):
            consumed.append(m.span())
            add("hcpcs", "HCPCS code", m.group(0), exact=True)
    for m in _ICD_RE.finditer(text):
        if free(m.span()):
            consumed.append(m.span())
            add("icd10", "ICD-10 code", m.group(0), exact=True)
    return out


def _ob_key(ob: CompiledFieldObligation) -> tuple[str, str]:
    return (ob.kind, _norm(ob.expected_value))


def _structured_ids(text: str) -> Iterator[tuple[str, str]]:
    for match in _STRUCTURED_ID_RE.finditer(text):
        prefix, suffix = match.groups()
        if prefix.isupper() or any(char.isdigit() for char in suffix):
            yield prefix.upper(), match[0]


def is_multi_record_list_view(text: str) -> bool:
    """Identify worklists by four distinct IDs sharing one structured prefix."""
    ids_by_prefix: dict[str, set[str]] = {}
    for prefix, value in _structured_ids(text):
        ids = ids_by_prefix.setdefault(prefix, set())
        ids.add(value.lower())
        if len(ids) >= 4:
            return True
    return False


def merge_obligations_from_document(
    existing: list[CompiledFieldObligation],
    document_text: str,
    *,
    source_label: str = "document",
    structured_fields: Mapping[str, Any] | None = None,
    task_instruction: str = "",
) -> list[CompiledFieldObligation]:
    """Add facts visible in a mid-episode document to ``existing``.

    A document's dates, amounts, codes and IDs are facts the agent may read,
    not values the run must save, so each one is added with
    ``required=False``: it is tracked, but it never blocks a run and never
    counts toward verifying one. Values the instruction asks to be written
    come from :func:`openadapt.transducer_write_intents.compile_write_obligations`.
    Existing obligations keep their status; duplicates (same kind and
    case-insensitive value) are not added. Returns a new list.
    On worklists, only values already in scope are added.
    """
    merged = list(existing)
    seen = {_ob_key(o) for o in merged}
    candidates = compile_obligations_from_spec(document_text, structured_fields)
    if is_multi_record_list_view(document_text):
        existing_values = {value for _, value in seen}
        instruction = _norm(task_instruction)

        def in_scope(value: str) -> bool:
            value = _norm(value)
            return bool(value) and (
                value in existing_values
                or bool(literal_spans(instruction, value, _WORD_DASH, _WORD_DASH))
            )

        candidates = [ob for ob in candidates if in_scope(ob.expected_value)]
        candidates.extend(
            CompiledFieldObligation(f"identifier:{value}", "identifier", prefix, value)
            for prefix, value in _structured_ids(document_text)
            if in_scope(value)
        )
    for ob in candidates:
        key = _ob_key(ob)
        if key in seen:
            continue
        seen.add(key)
        if source_label and source_label not in ob.label:
            ob.label = f"{ob.label} ({source_label})"
        ob.required = False
        merged.append(ob)
    return merged


def mark_drafted_from_action(
    obligations: Sequence[CompiledFieldObligation], action_text_or_value: str
) -> list[str]:
    """Mark pending obligations present in an input action as DRAFTED."""
    marked: list[str] = []
    for ob in obligations:
        if ob.status in (
            ObligationStatus.PENDING,
            ObligationStatus.MISSING,
        ) and _value_located(ob, action_text_or_value or ""):
            ob.status = ObligationStatus.DRAFTED
            marked.append(ob.field_id)
    return marked


def build_hold_done_prompt(missing: Sequence[CompiledFieldObligation]) -> str:
    lines = [
        "HOLD_DONE: do not finish yet. These required values are not visible in the saved result:"
    ]
    lines += [f"- {o.label}: {o.expected_value}" for o in missing]
    lines.append(
        "If a value is wrong or missing, correct that field and save once. If it is "
        "saved but not shown on this screen (or shown cut short), open the saved "
        "record to show it, without changing or re-saving it, then finish. Do not "
        "cancel or redo a form that is already correct."
    )
    return "\n".join(lines)


class _Table:
    """Each label's state on one run of :class:`_Fold` at a time, shared by
    every run from the same first part: moved from the run it stands for
    to another by undoing each part down to the run both start with, then
    adding each part up to the other (:meth:`move`), so a run one part
    longer, or a label read on the run just folded, costs its own part
    alone, never a walk down the whole run (labels cycled many times)."""

    def __init__(self) -> None:
        #: Each label's state on the run at :attr:`at`, ``None`` for none.
        self.states: dict[str, bool] = {}
        self.at: _Fold | None = None

    def move(self, to: _Fold | None) -> None:
        """Stand for run ``to``: each part between the two runs read once."""
        at, down = self.at, []

        def depth(fold: _Fold | None) -> int:
            return -1 if fold is None else fold.depth

        while at is not to:
            if depth(at) >= depth(to):
                assert at is not None
                for label, before in at.before.items():
                    if before is None:
                        self.states.pop(label, None)
                    else:
                        self.states[label] = before
                at = at.parent
            else:
                assert to is not None
                down.append(to)
                to = to.parent
        for fold in reversed(down):
            self.states.update(fold.states)
        self.at = down[0] if down else at


class _Fold:
    """The fallback labels a run of parts records share shows for a write
    (:func:`diff_readback_against_obligations`), each with whether every
    value it shows on them is the written one: the run before it
    (``parent``) and one part more (``labels``), so a run is read once,
    only its last part's labels, never again the run before it (the text
    every record shares, many labels of it, beside many records each under
    a heading of its own). Each label's state on the run is read from one
    table every run from the same first part shares (:class:`_Table`),
    never down the run to the part that last showed it."""

    def __init__(self, parent: _Fold | None, labels: dict[str, bool]) -> None:
        self.parent = parent
        self.labels = labels
        self.depth: int = parent.depth + 1 if parent else 0
        #: Each run one part longer, by that part (its ``id``), folded once.
        self.after: dict[int, _Fold] = {}
        #: The labels' state shared by every run from the same first part.
        self.table: _Table = parent.table if parent else _Table()
        self.table.move(parent)
        #: Each of this part's labels' state on the run before it, and on
        #: this run: what :meth:`_Table.move` undoes and adds.
        self.before: dict[str, bool | None] = {
            label: self.table.states.get(label) for label in labels
        }
        self.states: dict[str, bool] = {}
        #: Every label any run from the same first part shows: one none
        #: shows is shown on no run, read without going down any.
        self.shown: set[str] = parent.shown if parent else set()
        #: How many labels the run proves: shown, and the written value on
        #: every part showing it.
        self.proved: int = parent.proved if parent else 0
        for label, ok in labels.items():
            before = self.before[label]
            after = ok if before is None else before and ok
            self.states[label] = after
            self.proved += (after is True) - (before is True)
        self.shown.update(labels)
        self.table.move(self)

    def state(self, label: str) -> bool | None:
        """Whether ``label`` shows the written value on every part of the
        run showing it, ``None`` when none does: read from the table every
        run from the same first part shares, moved to this run
        (:meth:`_Table.move`), so labels cycled many times over headings
        stacked many times are each read in time linear in them."""
        if label not in self.shown:
            return None
        self.table.move(self)
        return self.table.states.get(label)


def diff_readback_against_obligations(
    obligations: Sequence[CompiledFieldObligation],
    readback_text: str,
    *,
    is_editable: bool = False,
    is_toast: bool = False,
    written: Sequence[CompiledFieldObligation] = (),
) -> ObligationDiffResult:
    """Compare a read-back to obligations; verified only at 100% coverage.

    Each value must be proven by the shared strict matcher: bound to its
    label or the whole read-back, never only found somewhere in the text.
    A write, one of ``obligations`` or of ``written``, never proves a
    fallback identity (:func:`_identity_proven`).
    """
    required = [o for o in obligations if o.required]
    if is_toast or is_editable:
        what = "a toast" if is_toast else "an editable field"
        return ObligationDiffResult(
            all_verified=False,
            verified_ids=[],
            missing_obligations=list(required),
            coverage_ratio=0.0,
            reason=f"read-back is {what}, not committed state; {build_hold_done_prompt(required)}",
        )
    verified: list[str] = []
    missing: list[CompiledFieldObligation] = []
    writes = [*obligations, *written]
    text = readback_text or ""
    # Of two JSON records or more (:func:`~openadapt.transducer_fields.
    # json_record_parts`), one alone, with the text no record holds, shows
    # every value: the identity and each write, never one record's write and
    # another's (``{"ID": "A01", "Dose": "5"}`` then ``{"ID": "B02", "Mode":
    # "Ready"}``), while what any record shows still stands against it.
    # A sub-entity (``Owner`` of ``A01``) is no record beside the one it is
    # of: its own identity (``ID: S02``) never stands against the pin, nor
    # its own field (``Owner``'s ``Mode: Inactive``) against the record's
    # write (``Mode: Active``), nor is it ever the record picked, its label
    # ever the record's own. Every step reads the records the text shows
    # beside each other alone (:func:`~openadapt.transducer_fields.
    # without_sub_entities`), as the runtime reads a pin: the record picked,
    # the labels it owns and every value proved on it.
    identities = [o for o in required if o.kind == "record_identity"]
    beside = without_sub_entities(text)
    records = json_record_parts(beside)
    many = len(records) > 1
    # Which writes the read-back shows under their own label, read once:
    # each is then proven on a record by that label alone.
    owned = (
        {id(o) for o in required if o.kind == "write" and _shows_own_label(o, beside)}
        if many
        else set()
    )
    # What each part shows, read once: the text records share (one string
    # for all of them) is judged once, never again for each record.
    proved: dict[tuple[int, int], bool | None | dict[str, bool]] = {}
    # Of each run of parts records share, for each write, the fallback
    # labels proved on them (their every value the written one) and those
    # contradicted: folded once, never again for each record.
    folded: dict[int, dict[int, _Fold]] = {}
    # Each obligation on each record's parts, judged once.
    judged: dict[tuple[int, ...], bool] = {}

    def on(o: CompiledFieldObligation, parts: tuple[str, ...]) -> bool:
        # A write is proved on a record when a part of it proves it and none
        # shows its field with another value (:func:`_write_verdict`): the
        # shared ``Billing Currency: EUR`` never stands for a record's own
        # ``"Billing Currency": "USD"``, as the two read together would not.
        # A fallback label (``Billing Currency`` for ``Default Currency``)
        # proves it only as the record whole would: one label whose every
        # value on every part is the written one (:func:`_write_verdicts`),
        # never one part's label and another part's other label.
        def one(p: str) -> bool | None | dict[str, bool]:
            key = (id(p), id(o))
            if key not in proved:
                proved[key] = (
                    _write_verdicts(o, p, writes, id(o) in owned)
                    if o.kind == "write" and o.expected_value
                    else _value_in_text(o, p, writes, id(o) in owned)
                )
            return proved[key]

        key = (id(o), *(id(p) for p in parts))
        if key not in judged:
            # Records sharing every part (rows a history block holds, each
            # read as the text no record holds) are judged once.
            judged[key] = judge(o, parts, [one(p) for p in parts])
        return judged[key]

    def judge(
        o: CompiledFieldObligation,
        parts: tuple[str, ...],
        got: list[bool | None | dict[str, bool]],
    ) -> bool:
        if o.kind != "write" or True in got or False in got:
            return True in got and (o.kind != "write" or False not in got)
        # The parts it shares folded once, each run of them from the first
        # one more part on the run before it (:class:`_Fold`), then its own
        # labels alone read against them: a label proves when it is shown
        # and contradicted on none, so many records beside many shared
        # labels, each under a heading of its own, are judged in time linear
        # in them, the labels of a part every record shares read once. A
        # label folds alike in any order, so the parts run from the one
        # showing most labels down: a shared envelope of many labels is
        # folded first, once, whatever its place among a record's parts,
        # never again under each sibling group read before it.
        shares = [g if isinstance(g, dict) else {} for g in got[:-1]]
        order = sorted(range(len(shares)), key=lambda i: -len(shares[i]))
        # Each run is keyed by the run before it and its one part more
        # (:attr:`_Fold.after`), never by every part of it again: as many
        # keys as folds, each of one part, however long the run (history
        # headings stacked many times over an archived row).
        fold: _Fold | None = None
        for i in order:
            after = fold.after if fold else folded.setdefault(id(o), {})
            if id(parts[i]) not in after:
                after[id(parts[i])] = _Fold(fold, shares[i])
            fold = after[id(parts[i])]
        mine = got[-1] if isinstance(got[-1], dict) else {}
        if fold is None:
            return any(mine.values())
        if any(ok and fold.state(lb) is not False for lb, ok in mine.items()):
            return True
        return fold.proved > sum(
            1 for lb, ok in mine.items() if not ok and fold.state(lb)
        )

    def shown(parts: tuple[str, ...]) -> tuple[bool, int]:
        return all(on(o, parts) for o in identities), sum(
            on(o, parts) for o in required
        )

    own = max(records, key=shown) if many else None
    for ob in required:
        if _value_in_text(ob, beside, writes) and (own is None or on(ob, own)):
            ob.status = ObligationStatus.VERIFIED
            ob.observed_value = ob.expected_value
            verified.append(ob.field_id)
        else:
            if ob.status is ObligationStatus.VERIFIED:
                ob.observed_value = ""
            ob.status = (
                ObligationStatus.PENDING_EFFECT
                if ob.status
                in (ObligationStatus.DRAFTED, ObligationStatus.PENDING_EFFECT)
                else ObligationStatus.MISSING
            )
            missing.append(ob)
    ratio = 1.0 if not required else len(verified) / len(required)
    ok = not missing
    return ObligationDiffResult(
        all_verified=ok,
        verified_ids=verified,
        missing_obligations=missing,
        coverage_ratio=ratio,
        reason="all required obligations verified"
        if ok
        else build_hold_done_prompt(missing),
    )


@dataclass
class MicroHandoffTicket:
    ticket_id: str
    run_id: str
    task_id: str
    reason: str
    blocker_kind: str
    current_url: str
    missing_obligations: list[str]
    stalled_selectors: list[str]
    suggested_human_action: str
    created_at: str


@dataclass
class MicroHandoffResolution:
    ticket_id: str
    resolved: bool
    human_action: dict[str, Any] | None = None
    learned_selector: str = ""
    notes: str = ""


def build_micro_handoff(
    *,
    run_id: str,
    task_id: str,
    reason: str,
    blocker_kind: str,
    current_url: str = "",
    missing_obligations: Sequence[CompiledFieldObligation | str] = (),
    stalled_selectors: Sequence[str] = (),
    suggested_human_action: str = "",
) -> MicroHandoffTicket:
    """Create a narrow ticket naming exactly what the human must do."""
    missing = [
        o if isinstance(o, str) else f"{o.label}: {o.expected_value}"
        for o in missing_obligations
    ]
    action = suggested_human_action or (
        "Complete these values in the page, then mark resolved: " + "; ".join(missing)
        if missing
        else "Clear the blocker in the page, then mark resolved."
    )
    return MicroHandoffTicket(
        ticket_id=f"handoff-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        task_id=task_id,
        reason=reason,
        blocker_kind=blocker_kind,
        current_url=current_url,
        missing_obligations=missing,
        stalled_selectors=list(stalled_selectors),
        suggested_human_action=action,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def apply_human_resolution(
    ticket: MicroHandoffTicket, resolution: MicroHandoffResolution
) -> dict[str, Any]:
    """Turn a human fix into an app-cartridge hint patch for the next run."""
    if resolution.ticket_id != ticket.ticket_id:
        raise ValueError("resolution does not match ticket")
    patch: dict[str, Any] = {
        "ticket_id": ticket.ticket_id,
        "task_id": ticket.task_id,
        "resolved": resolution.resolved,
        "applied": False,
        "selector_hints": [],
        "blocker_kind": ticket.blocker_kind,
        "url": ticket.current_url,
        "avoid_selectors": [],
        "notes": resolution.notes,
    }
    if not resolution.resolved:
        return patch
    if resolution.learned_selector:
        patch["selector_hints"].append(
            {
                "selector": resolution.learned_selector,
                "blocker_kind": ticket.blocker_kind,
                "obligations": list(ticket.missing_obligations),
            }
        )
        patch["avoid_selectors"] = [
            s for s in ticket.stalled_selectors if s != resolution.learned_selector
        ]
    if resolution.human_action:
        patch["human_action"] = dict(resolution.human_action)
    patch["applied"] = bool(patch["selector_hints"] or resolution.human_action)
    return patch


def evaluate_readback_with_completeness(
    obligations: Sequence[CompiledFieldObligation],
    readback_text: str,
    *,
    intake_context: str = "",
    is_editable: bool = False,
    is_toast: bool = False,
    completeness_auditor: Callable[[str, str], Mapping[str, Any]] | None = None,
) -> ObligationDiffResult:
    """Deterministic read-back diff plus an optional independent completeness audit."""
    base = diff_readback_against_obligations(
        obligations, readback_text, is_editable=is_editable, is_toast=is_toast
    )
    if is_toast or is_editable:
        return base
    if completeness_auditor is None or not intake_context:
        return base
    try:
        verdict = completeness_auditor(intake_context, readback_text)
        complete = bool(verdict.get("complete", False))
        items = [
            str(m).strip() for m in (verdict.get("missing") or []) if str(m).strip()
        ]
        reason = str(verdict.get("reason", ""))
    except Exception as exc:  # refuse when the audit cannot be trusted
        return ObligationDiffResult(
            all_verified=False,
            verified_ids=base.verified_ids,
            missing_obligations=base.missing_obligations,
            coverage_ratio=base.coverage_ratio,
            reason=f"completeness audit failed ({type(exc).__name__}); cannot verify",
        )
    if complete and not items:
        return base
    narrative = [
        CompiledFieldObligation(
            field_id=f"narrative_criterion:{i}:{item}",
            kind="narrative_criterion",
            label="clinical_completeness",
            expected_value=item,
            exact_match=False,
            required=True,
            status=ObligationStatus.MISSING,
        )
        for i, item in enumerate(items)
    ]
    missing = list(base.missing_obligations) + narrative
    if not missing:
        return ObligationDiffResult(
            all_verified=False,
            verified_ids=base.verified_ids,
            missing_obligations=[],
            coverage_ratio=base.coverage_ratio,
            reason=f"completeness audit says incomplete: {reason or 'no detail'}",
        )
    total = len(base.verified_ids) + len(missing)
    return ObligationDiffResult(
        all_verified=False,
        verified_ids=base.verified_ids,
        missing_obligations=missing,
        coverage_ratio=len(base.verified_ids) / total if total else 0.0,
        reason=build_hold_done_prompt(missing),
    )
