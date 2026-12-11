"""Compile only the values an instruction asks to be written or set.

A task prompt often carries more than the work: a pasted letter, a form, call
notes, a referral. Every date, amount, code and ID in that text is a fact the
agent may read, not a value it must save. Treating those facts as things the
saved record must show blocks correct saves (the record never holds them) and,
worse, lets a read-back that happens to show them stand in for the save.

:func:`compile_write_obligations` reads the instruction for write intents only,
with no per-app vocabulary:

- ``set``/``change``/``update``/``make``/``switch``/``move``/``correct``/
  ``amend`` ... ``<Label>`` ... ``to <value>`` (an old value in
  ``from <value> to <value>`` is not a write), and a following ``and <Label>
  to <value>`` in the same sentence;
- ``<Label> should be / must be / needs to be / is set to <value>``;
- ``enter/type/put/write/input/fill in/add <value> in/into/as/for <Label>``
  and ``enter/... <Label> (exactly) as <value>``, and a following ``and
  <Label> <value>`` in the same sentence;
- ``select/choose/pick <value> as/for/in <Label>``;
- ``with <Label> <value>, <Label> <value> and <Label> <value>``;
- numbered or bulleted ``<Label>: <value>`` lines right under a line that asks
  for a write (``create``, ``fill``, ``set``, ``enter``, ``update``, ``add``,
  ``record``, ``use``);
- ``check``/``tick`` (value ``1``) and ``uncheck``/``untick`` (value ``0``)
  ``<Label>``.

Values must be quoted (``'x'`` or ``"x"``), a date (``2026-12-16``,
``12/16/2026``) or a plain number, except in the numbered or bulleted lines,
where the rest of the line is the value. An
apostrophe inside a word (``customer's``) never opens a quote.

The record a write targets is compiled too, as a ``record_identity``
obligation: ``<noun> named/called <value>``, ``with code/ID/number/name
<value>``, ``whose <Label> is <value>``, ``for company/organization <value>``
and ``the <noun> <value>``. It must be the whole value of some field on the
fresh read-back, so a correct save on the wrong record never verifies.

Plain declarative text (a letter's ``our new number is ...``, a form's
``Phone: ...`` lines without a numbered list under a write request) compiles
to nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from openadapt.transducer_fields import COMBINING_MARKS, label_key
from openadapt.transducer_obligations import CompiledFieldObligation
from openadapt.transducer_quantity import _norm_value, _squash, unit_label_key

__all__ = ["compile_write_obligations"]

_WRITE_VERBS = r"(?:set|change|update|make|switch|move|correct|amend)"
_ENTER_VERBS = r"(?:enter|type|put|write|input|fill\s+in|add)"
_SELECT_VERBS = r"(?:select|choose|pick)"
#: A verb that starts a clause of its own, never a checkbox's label: what
#: comes after ``and`` beginning with one (``and read the Sync field``,
#: ``and open the Sync box``) is another step, no checkbox the command
#: before goes on to.
_ACTION_VERBS = (
    rf"(?:{_WRITE_VERBS}|{_ENTER_VERBS}|{_SELECT_VERBS}|fill|clear|edit|read"
    r"|open|view|inspect|verify|confirm|copy|get|note|record|save|submit"
    r"|click|press|close|cancel|delete|remove|navigate|go|find|search|review"
    r"|print|send|create|toggle|enable|disable|upload|download|log|sign)"
)
#: Every determiner, possessive and quantifier a noun phrase starts with
#: (``the``, ``their``, ``those``, ``each``, ``every``, ``either``,
#: ``another``, ``any``), in any case.
_DETERMINERS = (
    r"(?i:the|an?|this|that|these|those|my|your|his|her|its|our|their|each"
    r"|every|either|neither|another|any|some|all|both|no|several|many|few|such)"
)


def _char_class(chars: list[str]) -> str:
    """``chars``, in order, as one character class, each run of
    consecutive characters a range (``a-z``)."""
    runs: list[list[str]] = []
    for ch in chars:
        if runs and ord(ch) == ord(runs[-1][-1]) + 1:
            runs[-1].append(ch)
        else:
            runs.append([ch])
    ranges = [re.escape(r[0]) + (f"-{re.escape(r[-1])}" if r[1:] else "") for r in runs]
    return f"[{''.join(ranges)}]"


#: Any lowercase letter, of any script, as ``str.islower`` reads one
#: (``\u00fc`` of ``\u00fcber``, never only ``[a-z]``): no cased letter is
#: past U+1FFFF.
_LOWER = _char_class([c for c in map(chr, range(0x20000)) if c.islower()])

#: A clause another verb starts after a checkbox's ``and``, never a checkbox
#: label the same command goes on to: told by its shape, in its own case, as
#: a verb is written mid-sentence. An action verb in lowercase (``read the
#: Sync field``, ``read Sync box``, ``compare the Sync field``), one in any
#: case before a word in lowercase, as a verb's object starts (``Read the
#: Sync field``, ``Read one Sync field``, ``Read more than one Sync field``,
#: ``Open only the Sync box``) or a determiner in any case, or any lowercase
#: word before one (``inspect the Sync box``); never a label in its own
#: capitals (``Read Receipts box``, ``Open Orders box``). A verb is a word
#: of its own, a space after it: one a hyphen joins to the next is a
#: modifier (``read-only mode box``, ``check-in box``).
_OTHER_VERB_CLAUSE = (
    rf"(?-i:(?:{_ACTION_VERBS}|compare)(?=\s)"
    rf"|(?i:{_ACTION_VERBS}|compare)[^\S\n]+(?:{_LOWER}|{_DETERMINERS}\b)"
    rf"|(?!{_DETERMINERS}\b){_LOWER}+[^\S\n]+{_DETERMINERS}\b)"
)
#: ``check`` as a verb: never the first word of the noun ``check box``.
_CHECK = r"check(?![^\S\n]+box\b)"
# "and the balance exceeds 500" or "and the balance over 500" compares a value;
# it is not a field to write. A comparison word right before the value counts
# ("over 500"), but not one that starts a label ("the Over Limit Fee 25").
_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|equals|exceeds?|totals|matches|contains|includes"
    r"|reaches|remains|stays|than|at\s+(?:least|most))\b"
    r"|\b(?:over|under|above|below)\s*$",
    re.I,
)
_LIST_CUE = re.compile(
    r"\b(?:create|fill|set|enter|update|add|record|register|use|new|following|values?|fields?)\b",
    re.I,
)
# An opening quote follows the start, a space or an opening bracket; a closing
# quote is followed by a non-word character. "customer's" never opens a quote.
_QUOTED = re.compile(
    r"""(?:(?<=^)|(?<=[\s(\[{:,]))(?P<q>['"])(?P<v>[^'"\n]{1,240}?)(?P=q)(?![\w])"""
)
_PH = r"⟦(?P<{name}>\d+)⟧"
_DATE = r"(?P<{name}>\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}/\d{{4}})(?![\w/-])"
_NUM = r"(?P<{name}>[-+]?\d[\d,]*(?:\.\d+)?)(?=\s*(?:[.,;:!?)]|$|\band\b|\bthen\b))"
_LIST_LINE = re.compile(
    r"^\s*(?:\d{1,2}[.)]|[-*•])\s*(?P<label>[^:\n]{1,60}?)\s*:\s*(?P<v>.+?)\s*$"
)
_CLAUSE_SPLIT = re.compile(
    r"(?:(?<!\bto)(?<!\bbe)(?<!\bas):\s+|;\s*|,\s+and\s+|,\s+then\s+|\s+and\s+|\s+then\s+|\s+\(|\)\s*)",
    re.I,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_LEADING = re.compile(
    r"^(?:(?:the|its|their|his|her|this|that|a|an|it|also|then|and|please|"
    r"new|record'?s?)\s+)+",
    re.I,
)
#: A word of a label or noun, its combining marks part of it (``Cafe\u0301``,
#: ``\u0915\u093e``): none is ``\w``, yet each is part of the word it marks.
_W = rf"[\w{COMBINING_MARKS}]"
#: The first character of a field's label: a letter or a digit (``2FA``,
#: ``Option 1\ufe0f\u20e3``), every pattern that reads a label alike; a
#: label holds a letter somewhere (:func:`_clean_label`), never a number alone.
_LABEL_LEAD = r"[^\W_]"
#: A noun before a value (``record``, ``Cafe\u0301``): letters and their marks.
_NOUN = rf"[^\W\d_](?:[^\W\d_]|[{COMBINING_MARKS}])*"
_TRAILING = re.compile(r"\s+(?:field|value|box|checkbox|check\s+box|setting)s?$", re.I)
_OWNER = re.compile(rf"^.*?\b{_W}+'s\s+", re.I)
_OF_RECORD = re.compile(
    rf"\s+(?:of|for|on)\s+(?:(?:the|this|that|its|their|a|an)\b|{_NOUN}\s+⟦\d+⟧).*$",
    re.I,
)
_CREATE_BEFORE_WITH = re.compile(
    r"\b(?:create|add|register|new|set\s+up|make|set|update|change|fill)\b", re.I
)
#: Words for parts of a screen, not records: "the button 'Save'", "the value 'x'".
_UI_NOUNS = (
    "value|text|phrase|word|button|tab|link|option|menu|field|label|section|page|list"
)
#: Words that name a record's identity field after ``with`` ("with ID 'A'",
#: "with Ref 'A'", "with record number 'A'").
_ID_NOUNS = "code|id|number|name|ref|reference|key|uri|urn|mrn"
_PRONOUN_START = frozenset(
    {"our", "my", "your", "we", "us", "i", "you", "they", "them"}
)


def _protect(text: str) -> tuple[str, list[str]]:
    """Replace each quoted value with a placeholder; return text and values."""

    values: list[str] = []

    def sub(m: re.Match[str]) -> str:
        values.append(m.group("v").strip())
        return f"⟦{len(values) - 1}⟧"

    return _QUOTED.sub(sub, text), values


#: A word of a checkbox's label: any characters but space, a clause's ``,``
#: or ``;`` or a placeholder, never ending a sentence (``TLS 1.3+``, ``C++``,
#: ``(v2)``).
_BOX_WORD = r"[^\s,;⟦]*[^\s,;⟦.!?]"

#: The noun a checkbox's label may end at (``the Terms and Conditions
#: box``, ``... field``), one set for every pattern that reads one.
_BOX_NOUN = r"(?:checkbox|check\s+box|box|field)"

#: An ``and``/``then`` before another command (``and uncheck``, ``then
#: uncheck``, ``and set Zone to``): never inside one checkbox's label
#: (``Check Alerts then uncheck Sync field`` is two). A checkbox verb is a
#: command by itself, a whole word (``and Marketing`` is no ``mark``); any
#: other verb only with the value it writes in its own clause (``and set
#: Zone to``, ``and enter 'x'``), its target ending in a checkbox noun only
#: right before that ``to`` (``and set Mode field to 'X'``), never past one
#: otherwise, so a label's own word (``the Search and Update box and set
#: Mode to 'X'``, ``the Search and Update field and the Sync box``) is
#: never one.
_AND_COMMAND = (
    rf"(?:and[^\S\n]+then|and|then)[^\S\n]+"
    rf"(?:(?:(?:un)?(?:{_CHECK}|tick|mark)|toggle)\b"
    rf"|(?:clear|enable|disable|{_WRITE_VERBS}|{_ENTER_VERBS}|{_SELECT_VERBS}|fill)"
    rf"[^\S\n]+(?:⟦|(?:(?!\b{_BOX_NOUN}\b)[^.,;!?\n]"
    rf"|\b{_BOX_NOUN}\b(?=[^\S\n]+(?:to|as|into|in)\b))*?"
    rf"\b(?:to|as|into|in)\b))"
)

#: The end of a checkbox's clause right after its noun: a sentence or clause
#: mark, the line's end, or a word that starts what follows (``box and
#: ...``, ``box to agree``), never more of a label (``the Track and Field
#: Events box`` names one box).
_BOX_END = (
    r"(?=[^\S\n]*(?:[.,;:!?)\n]|$)"
    r"|[^\S\n]+(?:and|then|or|to|for|on|in|of|under|next|before|after)\b)"
)

#: A noun that only ever names a checkbox, never a word of its label as
#: ``field`` may be (``the Track and Field of Play box``).
_BOX_ONLY_NOUN = r"(?:checkbox|check\s+box|box)"

#: A checkbox noun that ends its clause outright: one that only ever names a
#: checkbox (:data:`_BOX_ONLY_NOUN`) before any end (:data:`_BOX_END`), or
#: ``field`` before a sentence or clause mark, the line's end or a word that
#: starts another clause (``the Search and Update field and the Sync box``),
#: never before a word that goes on naming it (``the Track and Field of
#: Play box``).
_CLAUSE_NOUN = (
    rf"(?:{_BOX_ONLY_NOUN}\b{_BOX_END}"
    r"|field\b(?=[^\S\n]*(?:[.,;:!?)\n]|$)|[^\S\n]+(?:and|then|or|to)\b))"
)

#: A checkbox named before its ``box`` (``check the Option (v2) box``), no
#: second command inside its label (:data:`_AND_COMMAND`), its noun the last
#: one that ends its clause (:data:`_BOX_END`: ``the Track and Field of Play
#: box`` names one box), never past one that ends a clause itself (``the
#: Alerts box and the Sync box`` names ``Alerts``, ``the Search and Update
#: field and the Sync box`` ``Search and Update``: :data:`_CLAUSE_NOUN`).
#: The next checkbox the same command goes on to is named so too, after
#: its noun and ``and``, ``the`` or none after it (``the Terms and
#: Conditions`` of ``the Alerts box and the Terms and Conditions box``,
#: ``Terms and Conditions`` of ``the Alerts box and Terms and Conditions
#: box``, ``Read Receipts`` of ``the Alerts box and Read Receipts box``),
#: never a clause of another verb (:data:`_OTHER_VERB_CLAUSE`: ``and read
#: the Sync field``, ``and compare the Sync field``).
_BOX_LABEL = re.compile(
    rf"\b((?:(?:un)?(?:{_CHECK}|tick)(?:ing)?\s+(?:the\s+)?"
    rf"|{_BOX_NOUN}[^\S\n]+and[^\S\n]+(?:the[^\S\n]+)?(?!{_OTHER_VERB_CLAUSE})))"
    rf"(?P<label>(?={_LABEL_LEAD}){_BOX_WORD}"
    rf"(?:[^\S\n]+(?!{_AND_COMMAND}|{_CLAUSE_NOUN}){_BOX_WORD})*)"
    rf"(?=[^\S\n]+{_BOX_NOUN}\b{_BOX_END})",
    re.I,
)


def _protect_box_labels(text: str, values: list[str]) -> str:
    """``text`` with each checkbox label a clause break would part
    (:data:`_CLAUSE_SPLIT`: ``Option (v2)``, ``Terms and Conditions``) put
    in ``values`` and replaced with its placeholder, as a quoted one is
    (:func:`_protect`): ``box`` ends it, so it is read whole."""

    def sub(m: re.Match[str]) -> str:
        label = m.group("label")
        if not _CLAUSE_SPLIT.search(label) or not _clean_label(label):
            return m.group()
        values.append(label)
        return f"{m.group(1)}⟦{len(values) - 1}⟧"

    return _BOX_LABEL.sub(sub, text)


def _value(m: re.Match[str], values: list[str], name: str = "v") -> str | None:
    ph = m.groupdict().get(f"{name}_ph")
    if ph is not None:
        return values[int(ph)]
    date = m.groupdict().get(f"{name}_date")
    if date is not None:
        return date
    num = m.groupdict().get(f"{name}_num")
    return num.replace(",", "") if num and "," in num and "." not in num else num


def _val_rx(name: str = "v") -> str:
    return (
        f"(?:{_PH.format(name=name + '_ph')}|{_DATE.format(name=name + '_date')}"
        f"|{_NUM.format(name=name + '_num')})"
    )


def _clean_label(
    raw: str, values: list[str] | None = None, trailing: bool = True
) -> str | None:
    """``raw`` as a field's label, or ``None``. With ``trailing``, one
    control noun ending it is dropped (``Notes field``); without, the
    caller has already dropped the one it ends in, and the label is kept
    whole (``Track and Field`` of ``the Track and Field box``)."""
    label = raw.strip().strip(",:;.-").strip()
    old_value = r"(?:⟦\d+⟧|\d[\d/.,-]*)"
    from_tail = re.search(rf"\bfrom\s+(?:the\s+)?{old_value}\s+(?P<l>.+)$", label, re.I)
    if from_tail:
        label = from_tail.group("l")
    label = re.sub(rf"\s+from\s+(?:the\s+)?{old_value}.*$", "", label, flags=re.I)
    label = _OWNER.sub("", label)
    label = _OF_RECORD.sub("", label)
    label = _LEADING.sub("", label)
    if trailing:
        label = _TRAILING.sub("", label)
    label = label.strip().strip(",:;.-").strip()
    only = re.fullmatch(r"⟦(\d+)⟧", label)
    if only and values is not None:
        label = values[int(only.group(1))]  # a quoted label: "the 'Level' value"
    if (
        not label
        or "⟦" in label
        or not re.match(_LABEL_LEAD, label)
        or not re.search(r"[^\W\d_]", label)
    ):
        return None
    words = label.split()
    if len(words) > 5 or words[0].lower() in _PRONOUN_START:
        return None
    return label


def _sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]


def compile_write_obligations(
    task_instruction: str,
    structured_fields: Mapping[str, Any] | None = None,
) -> list[CompiledFieldObligation]:
    """Obligations for the values the instruction asks to be written or set,
    plus the identity of the record they go to. Facts that are only mentioned
    (a pasted document's dates, amounts, IDs, phone numbers) compile to
    nothing."""

    out: list[CompiledFieldObligation] = []
    seen: set[tuple[str, str, str]] = set()

    def add(kind: str, label: str, value: str | None, fallback: bool = False) -> None:
        if value is None:
            return
        # A quoted value is all its own, a trailing ``.`` too (``with Ref
        # 'https://a.test/?op=.'``): every identity is quoted.
        value = str(value).strip()
        if not value:
            return
        # A label in one spelling of each character (NFC), its value never:
        # ``Zone e\u0301 Code`` is ``Zone \u00e9 Code``.
        label = unicodedata.normalize("NFC", label)
        # Labels and values as each compares: a unit's case kept in both
        # (``Weight (Mg)`` is not ``Weight (mg)``, ``5 Mg`` not ``5 mg``), a
        # URI's too, the rest in any case (``status`` is ``Status``).
        key = (kind, unit_label_key(label), _norm_value(_squash(value)))
        if key in seen:
            return
        seen.add(key)
        out.append(
            CompiledFieldObligation(
                field_id=f"{kind}:{label}:{value}",
                kind=kind,
                label=label,
                expected_value=value,
                exact_match=True,
                fallback=fallback,
            )
        )

    for key, val in (structured_fields or {}).items():
        if val is None or isinstance(val, (Mapping, list, tuple, set, bool)):
            continue
        add("write", str(key), str(val))

    # The instruction as typed: a quoted value is never respelled
    # (``'https://r.test/Cafe\u0301'`` is not ``'https://r.test/Caf\u00e9'``).
    text = task_instruction or ""
    protected, values = _protect(text)
    protected = _protect_box_labels(protected, values)

    # Numbered or bulleted "Label: value" lines under a write request.
    lines = protected.splitlines()
    cue_open = False
    for line in lines:
        m = _LIST_LINE.match(line)
        if m:
            if cue_open:
                label = _clean_label(m.group("label"), values)
                # A sentence's period ends an unquoted value, never a quoted
                # one's own (``'https://a.test/P?op=.'``).
                raw = m.group("v").strip().rstrip(".")
                for i, v in enumerate(values):
                    raw = raw.replace(f"⟦{i}⟧", v)
                if label:
                    add("write", label, raw.strip())
            continue
        if line.strip():
            cue_open = bool(_LIST_CUE.search(line))

    set_rx = re.compile(rf"\b(?:to|be)\s*:?\s+{_val_rx()}", re.I)
    verb_rx = re.compile(rf"\b{_WRITE_VERBS}\b", re.I)
    should_rx = re.compile(
        rf"^(?P<label>.+?)\s+(?:field\s+)?(?:should|must|needs\s+to|has\s+to)\s+be"
        rf"(?:\s+(?:set|changed|updated)\s+to)?\s*:?\s+{_val_rx()}",
        re.I,
    )
    is_set_rx = re.compile(
        rf"^(?P<label>.+?)\s+(?:field\s+)?(?:is|gets)\s+(?:set|changed|updated)\s+to"
        rf"\s*:?\s+{_val_rx()}",
        re.I,
    )
    enter_rx = re.compile(
        rf"\b{_ENTER_VERBS}\s+{_val_rx()}\s+(?:in|into|as|for|under)\s+(?P<label>.+)$",
        re.I,
    )
    # "enter the comments exactly as: 'x'": the label follows the verb. A
    # leading "two entries, each with" is not part of the label.
    enter_as_rx = re.compile(
        rf"\b{_ENTER_VERBS}\s+(?P<label>.+?)\s+(?:exactly\s+)?as\s*:?\s+{_val_rx()}$",
        re.I,
    )
    # "... and the start date 2026-12-16" right after a write in the sentence.
    # The label must open with "the"/"its"/...: "and call extension 4421" is
    # another step, not a field.
    continued_rx = re.compile(
        rf"^(?:the|its|their|his|her|a|an)\s+"
        rf"(?P<label>{_LABEL_LEAD}[\w{COMBINING_MARKS} /&.-]{{0,60}}?)"
        rf"\s+(?:as\s*:?\s+|of\s+)?{_val_rx()}$",
        re.I,
    )
    select_rx = re.compile(
        rf"\b{_SELECT_VERBS}\s+{_val_rx()}\s+(?:as|for|in)\s+(?P<label>.+)$", re.I
    )
    # A checkbox's label: words of any characters but space (``TLS 1.3+``,
    # ``C++``, ``A/B``, ``Option (v2)``), the clause already parted at its
    # sentence and clause breaks; :func:`_clean_label` wants a letter in it.
    check_rx = re.compile(
        rf"\b(?P<un>un)?(?:{_CHECK}|tick)(?:ing)?\s+(?:the\s+)?"
        rf"(?:⟦(?P<ph>\d+)⟧|(?P<label>{_LABEL_LEAD}\S*(?:\s+\S+)*?))"
        rf"(?:\s+(?P<noun>{_BOX_NOUN}))?\s*$",
        re.I,
    )
    # Another checkbox the same command goes on to (``Check the Search and
    # Update field and the Sync box``): a clause that is only a label and
    # its checkbox noun, right after a checkbox's, ``the`` before it or
    # none, never a clause another verb starts (``read the Sync field``).
    box_rx = re.compile(
        rf"^(?:the\s+)?(?!{_OTHER_VERB_CLAUSE})"
        rf"(?:⟦(?P<ph>\d+)⟧|(?P<label>{_LABEL_LEAD}\S*(?:\s+\S+)*?))"
        rf"\s+{_BOX_NOUN}\s*$",
        re.I,
    )
    with_pair_rx = re.compile(
        rf"(?P<label>{_LABEL_LEAD}[\w{COMBINING_MARKS}/&.-]*"
        rf"(?:\s+{_LABEL_LEAD}[\w{COMBINING_MARKS}/&.-]*){{0,4}})\s+{_val_rx()}"
    )

    for sentence in _sentences(protected):
        clauses = [c for c in _CLAUSE_SPLIT.split(sentence) if c and c.strip()]
        writing = False
        with_list = False
        checked: str | None = None  # the value the checkbox before set
        for clause in clauses:
            clause = clause.strip().rstrip(".!?,;").strip()
            hit = False
            m = should_rx.search(clause) or is_set_rx.search(clause)
            if m:
                label = _clean_label(m.group("label"), values)
                if label:
                    add("write", label, _value(m, values))
                    hit = True
            if not hit:
                m = enter_rx.search(clause) or select_rx.search(clause)
                if m:
                    label = _clean_label(m.group("label"), values)
                    if label:
                        add("write", label, _value(m, values))
                        hit = True
            if not hit:
                m = enter_as_rx.search(clause)
                if m:
                    raw = re.split(r",|\bwith\b", m.group("label"), flags=re.I)[-1]
                    label = _clean_label(raw, values)
                    if label:
                        add("write", label, _value(m, values))
                        hit = True
            if not hit:
                # "set A to x, B to y": the first label follows the verb, each
                # later one follows the previous value.
                start = 0
                for n, m in enumerate(set_rx.finditer(clause)):
                    before = clause[start : m.start()]
                    start = m.end()
                    verbs = list(verb_rx.finditer(before))
                    if verbs:
                        label = _clean_label(before[verbs[-1].end() :], values)
                    elif writing or hit or n > 0:
                        label = _clean_label(before.strip(" ,"), values)
                    else:
                        label = None
                    if label:
                        add("write", label, _value(m, values))
                        hit = True
                    elif not hit:
                        break
            if not hit and writing:
                m = continued_rx.search(clause)
                if m and not _PREDICATE.search(m.group("label")):
                    label = _clean_label(m.group("label"), values)
                    if label:
                        add("write", label, _value(m, values))
                        hit = True
            box = None
            if not hit:
                m = check_rx.search(clause)
                if m:
                    box = "0" if m.group("un") else "1"
                elif checked is not None:
                    # A checkbox the one before goes on to, by the same
                    # command (``... and the Sync box``).
                    m, box = box_rx.search(clause), checked
                if m:
                    label = (
                        values[int(m.group("ph"))]
                        if m.group("ph")
                        else m.group("label")
                    )
                    # At most one control noun ends a checkbox's label: one
                    # already dropped (``box`` of ``the Track and Field
                    # box``, or one a placeholder's label ended at) leaves
                    # the rest whole (``Track and Field``).
                    dropped = bool(m.group("ph") or m.groupdict().get("noun"))
                    dropped = dropped or m.re is box_rx
                    label = _clean_label(label or "", trailing=not dropped)
                    if label:
                        add("write", label, box)
                        hit = True
            checked = box if hit and box is not None else None
            with_at = re.search(r"\bwith\b", clause, re.I)
            if not hit and (
                with_list
                or (with_at and _CREATE_BEFORE_WITH.search(clause[: with_at.start()]))
            ):
                tail = re.split(r"\bwith\b", clause, maxsplit=1, flags=re.I)
                segment = tail[1] if len(tail) == 2 else clause
                for part in re.split(r",\s*", segment):
                    pm = with_pair_rx.search(part.strip())
                    if pm and pm.start() == 0:
                        label = _clean_label(pm.group("label"), values)
                        if label:
                            add("write", label, _value(pm, values))
                            hit = True
                with_list = with_list or hit
            writing = hit
            if not hit:
                with_list = False

    # The record the writes go to.
    ident_rxs = (
        re.compile(
            rf"\b{_NOUN}\s+(?:named|called|titled)\s+{_PH.format(name='v_ph')}", re.I
        ),
        re.compile(
            rf"\bwith\s+(?P<id_label>(?:{_W}+\s+)?(?:{_ID_NOUNS}))\s+"
            rf"{_PH.format(name='v_ph')}",
            re.I,
        ),
        re.compile(
            rf"\bfor\s+(?!(?:{_UI_NOUNS})\b){_NOUN}\s+{_PH.format(name='v_ph')}", re.I
        ),
        re.compile(
            rf"\bwhose\s+(?P<id_label>(?:{_W}| ){{1,40}}?)\s+is\s+"
            rf"{_PH.format(name='v_ph')}",
            re.I,
        ),
        re.compile(
            rf"\bfor\s+(?:company|organization|organisation)\s+{_PH.format(name='v_ph')}",
            re.I,
        ),
        re.compile(
            rf"\bthe\s+(?!(?:{_UI_NOUNS})\b){_NOUN}\s+{_PH.format(name='v_ph')}", re.I
        ),
    )
    # Values as they compare, a URI in its own case (``urn:example:ABC`` is
    # never a written ``urn:example:abc``), each under the field written.
    written = {
        (_label_key(o.label), _norm_value(_squash(o.expected_value)))
        for o in out
        if o.kind == "write"
    }
    # Each identity once per field the instruction names for it (``Ref`` of
    # ``whose Ref is 'urn:example:ABC'``, ``Record ID`` of ``with Record ID
    # 'A'``), so a read-back's own field showing another record refutes it,
    # and ``Ref`` and ``Key`` both of ``with Ref 'A' whose Key is 'A'``. Only
    # that field's own write of the value stands for it: ``Set Note to
    # 'Alpha'`` never does for ``with Ref 'Alpha'``. A value the instruction
    # gives no field for is the ``record``'s, a fallback, never an own field
    # (``Record: 123`` names no other record than ``named 'Alpha'``), kept
    # whatever a write holds (``Set Note to 'urn:example:A'`` never stands
    # for ``named 'urn:example:A'``), but where a named field holds it.
    identities: dict[tuple[str, str], tuple[str, str]] = {}
    for rx in ident_rxs:
        for m in rx.finditer(protected):
            value = values[int(m.group("v_ph"))]
            named = m.groupdict().get("id_label")
            label = _identity_label(named) if named else None
            key = _norm_value(_squash(value))
            if label:
                if (_label_key(label), key) not in written:
                    identities.pop(("", key), None)
                    identities.setdefault((_label_key(label), key), (label, value))
            elif not any(k == key for _l, k in identities):
                identities[("", key)] = ("record", value)
    for (field, _key), (label, value) in identities.items():
        add("record_identity", label, value, fallback=not field)
    return out


def _label_key(label: str) -> str:
    """``label`` as labels compare (:func:`~openadapt.transducer_fields.
    label_key`)."""
    return label_key(label)


def _identity_label(raw: str) -> str | None:
    """The field an identity is named by (:func:`_clean_label`), a leading
    ``Record`` kept (``Record ID``, ``Record Locator``, ``Record ID field``
    reads ``Record ID``): that is the field's name, never only ``ID``."""
    label = _clean_label(raw)
    whole = _TRAILING.sub("", " ".join(raw.split())).strip()
    if label:
        named = re.search(rf"\brecord\s+{re.escape(label)}$", whole, re.I)
        if named:
            return whole[named.start() :]
    return label
