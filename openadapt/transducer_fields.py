"""Where a field on a read-back starts and ends: one reading for every check.

A field starts at the start of a line or after a ``|``, ``;`` or ``,`` and
runs up to the next one. A ``,`` or ``;`` inside a value (``Ships Monday;
call at 10:30``, ``Ships Monday; see https://example.test``, ``Delta Co,
West``) ends it only before another ``Label:``, which never holds a time
or a URI. The runtime's field reader and the obligation matcher both read
fields here.
"""

from __future__ import annotations

import bisect
import heapq
import json
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Generic, TypeVar


def _combining_marks() -> str:
    """Every combining mark (Unicode ``Mn``, ``Mc`` and ``Me``) as the inside
    of a regex class, in ranges: the accent of a decomposed ``e\u0301``, the
    nukta of ``\u0915\u093c``, a vowel sign, the keycap of ``1\ufe0f\u20e3``.
    None is ``\\w``, yet each is part of the word it marks."""
    marks = [
        c for c in range(0x110000) if unicodedata.category(chr(c)) in ("Mn", "Mc", "Me")
    ]
    runs: list[list[int]] = []
    for c in marks:
        if runs and c == runs[-1][1] + 1:
            runs[-1][1] = c
        else:
            runs.append([c, c])
    return "".join(
        re.escape(chr(a)) + ("-" + re.escape(chr(b)) if b > a else "") for a, b in runs
    )


#: Every combining mark, for inside a regex class beside ``\w``: a label
#: word holds its marks (``Zone e\u0301 Code``, ``Zone \u0915\u093c Code``).
COMBINING_MARKS = _combining_marks()


def case_key(ch: str) -> str:
    """``ch`` as every character it is in some case reads (:func:`casefold_spans`):
    its uppercase's lowercase, folded, when each is one character (``ı``,
    ``I`` and ``i`` all ``i``; ``ς``, ``σ`` and ``Σ`` all ``σ``), else its
    case folding (``ß`` is ``ss``). Two characters equal, or equal lowered,
    uppercased or folded, always read the same: no pattern is compiled to
    match them in any case."""
    up = ch.upper()
    if len(up) == 1:
        low = up.lower()
        if len(low) == 1:
            return low.casefold()
    return ch.casefold()


def casefold_spans(text: str, secret: str) -> list[tuple[int, int]]:
    """``(start, end)`` of each whole-character span of ``text`` that is
    ``secret`` in any case, each character by :func:`case_key`
    (``SYNTHΣ9`` for ``Synthσ9``, ``STRASSE9`` for ``Straße9``, ``Iıdemo9``
    for ``ııdemo9``), left to right, overlapping ones too (``aba`` twice in
    ``ababa``)."""
    want = "".join(case_key(ch) for ch in secret)
    if not want:
        return []
    if text.isascii():
        # Each character keys to one, its lowercase: positions are kept.
        hay, found = text.lower(), []
        at = hay.find(want)
        while at != -1:
            found.append((at, at + len(want)))
            at = hay.find(want, at + 1)
        return found
    starts: dict[int, int] = {}
    ends: dict[int, int] = {}
    folded: list[str] = []
    pos = 0
    for i, ch in enumerate(text):
        f = case_key(ch)
        starts[pos] = i
        pos += len(f)
        ends[pos] = i + 1
        folded.append(f)
    hay = "".join(folded)
    spans: list[tuple[int, int]] = []
    at = hay.find(want)
    while at != -1:
        end = at + len(want)
        if at in starts and end in ends:
            spans.append((starts[at], ends[end]))
        at = hay.find(want, at + 1)
    return spans


#: A word character, as ``\b`` reads one (:func:`literal_spans`).
_WORD_CHAR = re.compile(r"\w")


def literal_spans(
    text: str,
    value: str,
    before: re.Pattern[str] | None = None,
    after: re.Pattern[str] | None = None,
    fold: bool = False,
    words: bool = False,
    then: re.Pattern[str] | None = None,
) -> list[tuple[int, int]]:
    """``(start, end)`` of each place ``text`` holds ``value``, left to
    right, overlapping ones too, found by plain string search (in any case,
    each character by :func:`case_key`, when ``fold``): never a pattern
    compiled of ``value``, which :mod:`re` would keep in its cache, holding
    what a screen, a task or a vault showed after it is gone. A place is
    kept only when the character before it does not match ``before`` and
    what follows it does not match ``after`` (constant patterns, each a
    lookbehind or lookahead a pattern of ``value`` would have held), what
    follows it matches ``then`` when given (a constant pattern too: a
    label's separator), and, with ``words``, when it starts and ends at a
    word boundary, as ``\\b`` reads one."""
    if fold:
        spans = casefold_spans(text, value)
    else:
        spans = []
        at = text.find(value)
        while at != -1:
            spans.append((at, at + len(value)))
            at = text.find(value, at + 1)

    def word(i: int) -> bool:
        return 0 <= i < len(text) and _WORD_CHAR.match(text, i) is not None

    return [
        (a, b)
        for a, b in spans
        if not (before is not None and a > 0 and before.match(text, a - 1, a))
        and not (after is not None and after.match(text, b))
        and (then is None or then.match(text, b) is not None)
        and not (words and (word(a - 1) == word(a) or word(b - 1) == word(b)))
    ]


def label_fold(text: str) -> str:
    """``text`` in one spelling and one case, the one way every check folds
    a label's characters: NFC (``Ca\u0302\u0301p``, ``C\u00e2\u0301p`` and
    ``C\u1ea5p`` alike), then full case folding (``Stra\u00dfe`` is
    ``strasse``, never ``stra\u00dfe`` by one check and ``strasse`` by
    another), then NFC again."""
    nfc = unicodedata.normalize("NFC", str(text))
    return unicodedata.normalize("NFC", nfc.casefold())


def label_key(label: str) -> str:
    """``label`` as a read-back's labels compare, displayed or a pin's key
    alike: folded (:func:`label_fold`), an underscore a space
    (``Record_ID`` is ``record id``), any spacing."""
    return " ".join(label_fold(label).replace("_", " ").split())


#: A list bullet, one class for every pattern that reads one.
_BULLET = r"[-*•·▪◦–—]"

#: A list bullet or number before a field (``• Name:``, ``1. Name:``, ``2) Name:``).
_LIST_MARK = rf"(?:(?:{_BULLET}|\d{{1,3}}[.)])[^\S\n]+)?"

#: A list mark alone before a tab (``-\tNote``, ``1.\tNote``): the space
#: after that mark, never a ``Label<tab>``'s label and separator.
_NO_MARK_TAB = rf"(?!(?:{_BULLET}|\d{{1,3}}[.)])[ ]*\t)"

#: The start of a line or field, where a label counts, after any list mark.
_FIELD_START = rf"(?:^|[\n\r|;,])[^\S\n]*{_LIST_MARK}"

#: Registered and widely used URI schemes (``sms:5550101``, ``xmpp:room``,
#: ``Matrix:room``, ``im:team@example.test``), in any case: every permanent
#: IANA scheme and the common provisional ones apps link with. A
#: ``scheme:rest`` token is a URI only for one of these or a ``://``, so any
#: other word before a colon (``Order Number:12345``, ``status:Cancelled``,
#: ``priority:High``) is a label's.
_URI_SCHEME_NAMES = (
    # Permanent (IANA, 2026-12; ``info``, historical since, kept).
    "aaa aaas about acap acct cap cid coap coap+tcp coap+ws coaps coaps+tcp "
    "coaps+ws crid data dav dict dns doi dtn example file ftp geo go gopher "
    "h323 http https iax icap im imap info ipn ipp ipps iris iris.beep "
    "iris.lwz iris.xpc iris.xpcs jabber ldap leaptofrogans mailto mid msrp "
    "msrps mt mtqp mupdate news nfs ni nih nntp opaquelocktoken pkcs11 pop "
    "pres reload rtsp rtsps rtspu service session shttp sieve sip sips sms "
    "snmp soap.beep soap.beeps stun stuns tag tel telnet tftp thismessage tip "
    "tn3270 turn turns tv urn vemmi vnc ws wss xcon xcon-userid xmlrpc.beep "
    "xmlrpc.beeps xmpp z39.50r z39.50s "
    # Provisional and widely used (``did``: W3C Decentralized Identifiers).
    "blob did discord facetime ftps git irc ircs ldaps magnet matrix sftp signal "
    "skype slack ssh teams tg whatsapp zoommtg"
).split()

#: :data:`_URI_SCHEME_NAMES` as one alternation, longest first.
_URI_SCHEMES = "|".join(
    re.escape(s) for s in sorted(set(_URI_SCHEME_NAMES), key=lambda s: (-len(s), s))
)

#: A known scheme (:data:`_URI_SCHEMES`) as a whole word right before its colon.
_KNOWN_SCHEME = rf"(?i:{_URI_SCHEMES})(?![A-Za-z0-9+.-])"

#: A URI token (``https://x.test``, ``custom://x``, ``xmpp:12345``,
#: ``XMPP:room``, ``mailto:team@example.test``), the one rule that tells a
#: value from a ``Label:``: a scheme, its rest right after its colon, that is
#: a ``://`` or a known scheme (:data:`_KNOWN_SCHEME`). Any other word is a
#: label's (``ID:12345``, ``Order Number:12345``, ``status:Cancelled``).
#: Every scheme starts with a letter, read first, so a place starting none
#: (a run of spaces) is passed at once, never tried against every scheme,
#: and is a run of scheme characters before a colon, read next, so a word
#: before none (``example`` of ``https://example.test``) is passed at once
#: too, never tried against each scheme in turn.
_URI = (
    r"(?=(?i:[a-z]))(?<![\w.+-])(?=(?i:[a-z][a-z0-9+.-]*+):)"
    r"(?:[A-Za-z][A-Za-z0-9+.-]*:(?=//)"
    rf"|{_KNOWN_SCHEME}:(?=[^\s:=]))"
)
#: A label's separator: a ``:`` that starts no ``://`` (``http://``), or any
#: ``=``, whatever follows it (``Location=//other.test``).
_LABEL_SEP = r"(?::(?!//)|=)"

#: How a label starts: a letter in any script or a digit, perhaps after a
#: ``%`` or ``#`` (``% Complete``, ``# Units``, ``\u00c9tage Code``, ``2nd
#: Previous Ref``).
_LABEL_HEAD = r"(?:[%#][^\S\n]*)?[^\W_]"

#: An ISO-8601 date before its time, in any of its forms: calendar
#: (``2026-12-10``, ``20261210``), week (``2026-W50-5``, ``2026W505``) or
#: ordinal (``2026-345``, ``2026345``), as :func:`iso_datetime` reads one.
_ISO_DATE = r"\d{4}-\d{1,2}-\d{1,2}|\d{8}|\d{4}-?W\d{2}(?:-?\d)?|\d{4}-?\d{3}"

#: A time (``10:30``, ``24:7``) or an ISO-8601 date and time in any form
#: (``2026-12-10T08:45:00Z``, ``2026-12-10 08:45``, ``2026-W50-5T08:45:00Z``,
#: ``20261211T08:45:00Z``, ``2026-345T08:45:00Z``: :data:`_ISO_DATE`):
#: never the end of a label.
_TIME = rf"(?<![\w.])(?:(?:{_ISO_DATE})[T ])?\d{{1,2}}[:=]\d{{1,2}}(?!\d)"


def iso_datetime(text: str) -> bool:
    """``text``, stripped, is one ISO-8601 date and time in any of its
    forms, as :func:`datetime.fromisoformat` reads one (calendar
    ``2026-12-10T08:45:00Z``, week ``2026-W50-5T08:45:00Z``, basic
    ``20261211T08:45:00Z``), an ordinal date too (``2026-345T08:45:00Z``,
    which it reads as its calendar date): a value, never a ``Label:``."""
    shown = text.strip()
    ordinal = re.fullmatch(r"(\d{4})-?(\d{3})([T ].*)", shown)
    if ordinal:
        try:
            day = datetime.strptime(ordinal[1] + ordinal[2], "%Y%j")
        except ValueError:
            return False
        shown = day.strftime("%Y-%m-%d") + ordinal[3]
    try:
        datetime.fromisoformat(shown)
    except ValueError:
        return False
    return ":" in shown


#: What each character of a label is not the start of: a URI or a time.
_IN_LABEL = rf"(?!{_URI}|{_TIME})"


#: A character of a label after its first: anything but a line break, a tab
#: or a separator (``|``, ``;``, ``,``, ``:``, ``=``), as a label at the start
#: of a line is read (:data:`FIELD_PART`): ``R&D ID``, ``Discount (%)``,
#: ``Patient's Name`` read alike there and after a ``|``.
_LABEL_CHAR = r"[^\n\r\t|;,:=]"

#: :data:`_LABEL_CHAR` but a space.
_LABEL_CHAR_NOT_SPACE = r"[^ \n\r\t|;,:=]"


#: The quotes a label may be shown in, each opener with its closer.
_LABEL_QUOTE_PAIRS = (
    ('"', '"'),
    ("'", "'"),
    ("\u201c", "\u201d"),
    ("\u2018", "\u2019"),
)


#: A run of symbols, no letter nor digit, quote, space or separator.
_SYMBOLS = r"[^\w\s|;,:=\"'\u201c\u201d\u2018\u2019]+"

#: A label of symbols alone, no letter nor digit (``#``, ``%``, ``\u2116``,
#: ``\u2605 \u2606``: a structured field may be named so,
#: :func:`names_a_field`), one run or several apart by spaces, as a label
#: at the start of a line is read; never a quote nor a separator.
_SYMBOL_LABEL = rf"{_SYMBOLS}(?:[^\S\n]+{_SYMBOLS})*"


#: The space after a label of letters and digits, before what ends it: a
#: tab or ``\r`` and any space after it, or none. Every other space is one of
#: the label's own characters (:data:`_LABEL_CHAR`), so a run of them is read
#: one way only, never tried as the label's and again as the space after it
#: (``| Note`` and 4,096 spaces before no separator).
_LABEL_TAIL = r"(?:[\t\r][^\S\n]*)?"


def _label_shown(
    in_label: str = _IN_LABEL, tail: str = _LABEL_TAIL, space: str = r"[^\S\n]*"
) -> str:
    """A label as every reader reads one, before a ``:`` or ``=`` and a tab
    alike (:data:`_LABEL_AHEAD`, :data:`_TAB_AHEAD`): a letter or digit and
    any of :data:`_LABEL_CHAR` after it, each not the start of what ``in_label``
    refuses, or symbols alone (:data:`_SYMBOL_LABEL`: ``#``, ``%``), in one
    pair of quotes, space inside them or none, or none (``"Dose"``,
    ``\u201cDose\u201d``, ``" Dose "``: :func:`unquoted_label`), with the
    space after it: ``tail`` after one of letters and digits
    (:data:`_LABEL_TAIL`), ``space`` after the others."""
    word = rf"{in_label}{_LABEL_HEAD}(?:{in_label}{_LABEL_CHAR})*?"
    # Unquoted, a label runs to its last character, as nothing ending it
    # (its tail, ``:``, ``=``) is one of them: read once, never backtracked,
    # a run of spaces at once (a space starts no URI nor time).
    bare = rf"{in_label}{_LABEL_HEAD}(?:[ ]++|{in_label}{_LABEL_CHAR_NOT_SPACE})*+"
    quoted = "|".join(
        rf"{re.escape(a)}[^\S\n]*(?:{word}{_LABEL_TAIL}|{_SYMBOL_LABEL}[^\S\n]*)"
        rf"{re.escape(b)}"
        for a, b in _LABEL_QUOTE_PAIRS
    )
    return rf"(?:(?:{quoted}|{_SYMBOL_LABEL}){space}|{bare}{tail})"


def _label_ahead(in_label: str = _IN_LABEL) -> str:
    """:data:`_LABEL_AHEAD`, each of its characters not the start of what
    ``in_label`` refuses: a label of any length, as a label shown at the
    start of a line is read (``Discount (%)``, ``Weight (Mg) per shipment
    in bins (kg)``, ``Zone`` and 36 spaces then ``Code``), its separator
    followed by any value or none (``Batch ID:'"C"'``, ``Tag:(C)``,
    ``Note:``): a URI or a time is never a label (``in_label``). A label
    in one pair of quotes, space inside them or none, is one too, as
    every reader reads a label (:func:`unquoted_label`: ``Tag: A |
    "Dose": 9``, ``Tag: A, \u201cDose\u201d: 9``, ``" Dose ": 9``), its
    closing quote right before its separator (``Ships Monday, "see Dose:
    5"`` starts none), and so is one of symbols alone (``Tag: A | #: 9``):
    :func:`_label_shown`."""
    return rf"[^\S\n]*{_LIST_MARK}{_label_shown(in_label)}{_LABEL_SEP}"


#: A ``Label:`` beginning with a letter (or ``%``/``#`` and a letter: ``%
#: Complete``), its separator followed by anything (``Dose: 5``, ``2. Dose:
#: 5``, ``Description:Ships Monday``, ``Order 2:12345``, ``order
#: status:Cancelled``, ``Total:-1``, ``R&D ID:'C'``), never a time (``24:7 Services``, ``call at 10:30``)
#: nor one holding a URI (:data:`_URI`: ``https://right.test``, ``contact
#: mailto:team@example.test``, ``Contact XMPP:room``).
_LABEL_AHEAD = _label_ahead()

#: A ``Label<tab>`` ahead, as :data:`TAB_FIELD` reads one, a label of any
#: length (``Previous Ref\tN7``), quoted or of symbols alone as a ``Label:``
#: is (:func:`_label_shown`: ``Tag: A | \u201cDose\u201d\t9``), never a tab
#: that only aligns a separator (``Ref\t: N7``).
_TAB_AHEAD = rf"[^\S\n]*{_LIST_MARK}{_NO_MARK_TAB}{_label_shown(tail='', space='[ ]*')}\t(?![ \t]*[:=])"

#: A comma or semicolon that starts another field (``, Dose: 5``, ``; Status:
#: Active``, ``; order status:Cancelled``), not one inside a free-text value
#: (``Ships Monday; call first.``, ``Ships Monday; contact mailto:a@b.test``,
#: ``Ships Monday; Contact XMPP:room``). After a semicolon, one word alone
#: before its separator always starts a field (``; priority:High``, ``;
#: route:oral``), but for a URI scheme (``; sms:5550101``, ``; xmpp:room``)
#: or a ``://``; a longer clause starts one only where its last word is no
#: URI (``; Contact XMPP:room`` stays in the value). A ``Label<tab>`` after
#: either starts one too, as after a ``|`` (:data:`_TAB_AHEAD`: ``Tag: A,
#: \u201cDose\u201d\t9``).
#: (:data:`_NEXT_FIELD_AHEAD` after either, :data:`_SEMI_FIELD_AHEAD`
#: after a semicolon alone, each read after the separator by
#: :data:`_FIELD_BREAK`.)
_NEXT_FIELD_AHEAD = rf"(?={_LABEL_AHEAD}|{_TAB_AHEAD})"
_SEMI_FIELD_AHEAD = (
    rf"(?=[^\S\n]*(?!{_KNOWN_SCHEME}:)[^\W\d_][\w{COMBINING_MARKS}-]*"
    rf"[^\S\n]*{_LABEL_SEP}"
    rf"(?=[^\s:=]))"
)
_NEXT_FIELD = rf"(?:;{_SEMI_FIELD_AHEAD}|[,;]{_NEXT_FIELD_AHEAD})"

#: A URI token whole (:data:`_URI`), ``;`` or ``,`` with no space after them
#: part of it, one or a run (``https://example.test/item;version=2``,
#: ``https://a.test/?to=first,,tel:123456``), one with a space after it not
#: (``see https://example.test, Dose: 5``): nothing inside one ever starts a
#: field.
_URI_TOKEN = r"(?:" + _URI + r")(?:[^\s|;,]|[;,]+(?=[^\s|;,]))*"

#: A ``|`` that starts another field: one before a ``Label:`` or ``Label =``,
#: or a ``Label<tab>value`` (``Carrier\tCopper | Previous Ref\tN7`` is two).
_BAR_FIELD = rf"\|{_NEXT_FIELD_AHEAD}"

#: A field value: up to the end of the line or the next field, a URI whole
#: (:data:`_URI_TOKEN`) and a ``|`` before no label part of it (``Notes:
#: Ready | on hold``).
_VALUE = rf"((?i:{_URI_TOKEN}|[^\n\r|;,]|(?!{_NEXT_FIELD})[;,]|(?!{_BAR_FIELD})\|)*)"

#: A dash before a number or amount: its sign (``\u2013 123.00 \u20ac``,
#: ``- $5``, ``\u2013 $.50``), never a list bullet. The space either side
#: of a currency sign is read one way only, never parted again between them
#: (``-`` then 4,096 spaces before no number).
_SIGN_DASH = r"[-\u2212\u2013][^\S\n]*+(?:[$\u20ac\u00a3\u00a5][^\S\n]*+)?\.?\d"

#: The value of a label alone on its line: the next non-empty line, after any
#: list bullet (``• Ships Monday``; a number, ``5.``, is a value, and so is a
#: signed one, ``\u2013 123.00 \u20ac``), unless that line is another
#: ``Label:``. The runtime's field reader and the obligation matcher
#: both read it here. The space before the line break is tried from its
#: first character alone, never again from each inside it.
_NEXT_LINE_VALUE = re.compile(
    rf"(?<![^\S\n])[^\S\n]*[\n\r]\s*?(?=\S)(?!{_LABEL_AHEAD})"
    rf"(?:(?!{_SIGN_DASH}){_BULLET}[^\S\n]+)?{_VALUE}",
    re.I,
)


#: Where one field on a line ends and the next begins, for a reader that
#: parts a line into its fields: a ``|`` before a ``Label:`` or ``Label =``
#: (:data:`_LABEL_AHEAD`), or a ``,`` or ``;`` that starts another field
#: (:data:`_NEXT_FIELD`): ``Weight (Mg): 5 | Tag: X, Weight (Mg): 9`` is
#: three fields, ``Notes: a | b``, ``Notes: Ships Monday; call at 10:30``
#: and ``Notes: Ships Monday; see https://example.test`` one each. Only
#: spaces before one are trimmed: a tab ending a field is its separator
#: (``Zone\t| Note: x`` shows ``Zone`` empty). A run of spaces is tried
#: from its first space alone, never again from each space inside it, so a
#: long run before no break is read once (``URL: ...`` then 4,096 spaces).
#: Its first character (a space, ``|``, ``;`` or ``,``) is read first, so
#: every other character is passed at once, never tried as a break's start.
_FIELD_BREAK = re.compile(
    rf"[ |;,](?<![ ].)(?:(?<=[ ])[ ]*+(?:{_BAR_FIELD}|{_NEXT_FIELD})"
    rf"|(?<=\|){_NEXT_FIELD_AHEAD}|(?<=;){_SEMI_FIELD_AHEAD}"
    rf"|(?<=[,;]){_NEXT_FIELD_AHEAD})[^\S\n]*",
    re.I,
)


def uri_spans(text: str) -> list[tuple[int, int]]:
    """Where each URI in ``text`` starts and ends, as every check reads one
    (:func:`iter_uri_spans`): nothing inside one is a field's start
    (``https://example.test/item;version=2`` shows no ``version``)."""
    return iter_uri_spans(text)


#: Where a URI starts (:data:`_URI`).
_URI_START = re.compile(_URI, re.I)

#: A URI's body after its start, unquoted: up to a space or ``|``, ``;`` or
#: ``,`` with no space after them part of it (:data:`_URI_TOKEN`), and a
#: quote inside it too (``data:text/plain,'$1234.00'``).
_URI_BODY = re.compile(r"(?:[^\s|;,]++|[;,]++(?=[^\s|;,]))*+")

#: Each period, separator, closing bracket or quote that may end an
#: unquoted URI's body but is never its own. A ``!`` or ``?`` is
#: (``urn:example:ABC!``); one ending running prose is a sentence's, as its
#: callers read it.
_URI_TRAIL_CHARS = ".,;:)]}>'\""

#: A run of :data:`_URI_TRAIL_CHARS` and nothing else, matched whole from
#: where a URI's span ends (``.`` after ``https://a.test/wiki/Item_(draft)``,
#: its kept ``)`` its own): a ``fullmatch`` reads it once, in linear time.
_URI_TRAIL = re.compile(r"[.,;:)\]}>'\"]+$")

#: Each closing bracket a URI may hold, and the one that opens it.
_URI_OPENERS = {")": "(", "]": "[", "}": "{"}

#: Every character ``str.splitlines`` ends a line at (``\r``, ``\u2028``,
#: ``\x85`` too): one ends a field's value wherever it is.
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"

#: What a blanked field leaves where its label stood (``Carrier: Copper``
#: then ``Region: Bay``): a control character no value holds, no space, so
#: what stands either side of it never reads as one run of words (``Copper
#: Bay``, nor ``Copper | Bay``), and the start of a field's value after it.
FIELD_BARRIER = "\x00"

#: Where a URI that is all of its field's value ends at the latest: a line
#: break, a ``|``, a blanked label (:data:`FIELD_BARRIER`), a ``;`` or
#: ``,`` and space before one (``Ref: https://r.test/K, Phase: Done`` with
#: ``Phase:`` blanked ends at ``K``), or a ``;`` or ``,`` with a space after
#: it that starts another field (``Ref: urn:example:A,; Stage: Ready``), as
#: :data:`_NEXT_FIELD` reads one.
_VALUE_STOP = re.compile(
    rf"[{LINE_BREAKS}|{FIELD_BARRIER}]"
    rf"|[;,](?=[^\S\n]+{FIELD_BARRIER})|(?=[;,][^\S{LINE_BREAKS}])(?i:{_NEXT_FIELD})"
)

#: The last of what ends what stands before a URI that is all of its
#: field's value (:func:`_whole_value_end`) in what it is searched over: a
#: line break, a ``|`` or a blanked label, each one before another passed
#: at once.
_LAST_HEAD_BREAK = re.compile(
    rf"[{LINE_BREAKS}|{FIELD_BARRIER}](?=[^{LINE_BREAKS}|{FIELD_BARRIER}]*+\Z)"
)

#: The last ``;`` or ``,`` in what it is searched over.
_LAST_SEMI = re.compile(r"[;,](?=[^;,]*+\Z)")

#: A space, or a character that may end a URI's value (:data:`_VALUE_STOP`).
_STOP_OR_SPACE = re.compile(rf"[\s|{FIELD_BARRIER};,]")

#: Anything but a space.
_NOT_SPACE = re.compile(r"\S")


#: A list bullet or number, the mark :data:`_LIST_MARK` reads before its space.
_MARK_TOKEN = rf"(?:{_BULLET}|\d{{1,3}}[.)])"

#: Where the label of a ``Label<tab>`` field may start after the space and
#: list mark before it (:data:`TAB_FIELD`, :data:`_VALUE_HEAD`), each place
#: ``[ \t]*{_LIST_MARK}`` would leave it, in the order it would, but
#: tried once for each run of places that read alike, never once for each
#: space: after a list mark's space (``- Note\t...``), before the last
#: space of it, a list mark's space before a tab in it (any reads as the
#: nearest does, but for one only space or tab follows), after no mark,
#: before the last space before the line's text, and before the last
#: space before a tab in the space before it. Every place inside one such
#: run starts a label of the same characters but the space before them, so
#: a long run of space or tabs before a label is read in time linear in it
#: (4,096 spaces then ``Ref\t: N7``), never tried at each space again.
_TAB_LEADS = "|".join(
    [
        rf"(?>[ \t]*+{_MARK_TOKEN}[^\S\n]++)",
        rf"(?>[ \t]*+{_MARK_TOKEN}[^\S\n]+(?=[^\S\n\t](?![^\S\n])))",
        rf"(?>[ \t]*+{_MARK_TOKEN}[^\S\n]+(?=[^\S\n\t]\t))",
        rf"(?>[ \t]*+{_MARK_TOKEN}[^\S\n]+?(?=[^\S\n\t]\t))",
        r"[ \t]*+",
        r"(?>[ \t]*(?= (?![ \t])))",
        r"(?>[ \t]*(?= \t))",
    ]
)


#: What may stand before a URI that is all of its line's value: nothing, or
#: a ``Label:`` or ``Label<tab>`` after any list mark (``Ref:
#: https://a.test/P,``, ``- Link: https://a.test/P;``, ``Ref\turn:demo:Z,``),
#: as :func:`field_match` reads one, read whole (``fullmatch``): space and
#: a list mark alone, no group; a label and its ``:`` or ``=`` before space
#: alone (group ``label``); or a label and its tab, never one that only
#: aligns a separator (``Ref\t: N7``) nor a list mark's own space
#: (``-\tNote``: :data:`_NO_MARK_TAB`), before space alone (group
#: ``tab``). Each read one way only: a label runs to its separator or tab
#: at once, its places tried once (:data:`_TAB_LEADS`), so space before a
#: label or after it (``Note`` and 4,096 spaces) is read once, never tried
#: as the label's and again as the space around it.
_VALUE_HEAD = re.compile(
    rf"[ \t]*{_LIST_MARK}|(?P<label>[^:=\n]+)[:=][ \t]*+"
    rf"|(?:{_TAB_LEADS}){_NO_MARK_TAB}(?P<tab>(?>[^\t:=\n]+))\t[ \t]*+"
)


def _whole_value_end(text: str, start: int, floor: int = 0) -> int | None:
    """Where the URI at ``start`` ends when it is all of a value: all of
    ``text`` or of its field's value, a field being a line or a part of one
    between ``|`` bars (any line break :data:`LINE_BREAKS` ends a line)
    or a blanked label (:data:`FIELD_BARRIER`), up to a ``;`` or ``,`` that
    starts another field (:data:`_VALUE_STOP`), or after a ``;`` or ``,``
    that starts a ``Label:`` (:data:`_VALUE_HEAD`: ``Phase: Done, Ref:
    https://r.test/K,`` as ``Phase: Done; Ref: https://r.test/K,``),
    nothing but space after it in that field and no
    space inside it; else ``None``. Such a URI was put there whole, so a
    ``,`` or ``;`` ending it is its own (``https://a.test/P,``, ``Ref:
    https://a.test/P,``, ``Status: Ready | Ref: https://a.test/P,``,
    ``Status: Done; Ref: urn:example:AX,``, ``Ref: urn:example:A,; Stage:
    Ready``): no list or clause goes on
    after it. A ``;`` before no label is a clause's (``Ships Monday; see
    https://a.test/P,``): the comma after it is that sentence's.

    ``floor``, when given, is just past the ``:`` ending the scheme of a
    URI before this one (:data:`_URI_START`), a character after it no space
    nor ``:`` nor ``=``: what stands before ``start`` reaching back past it
    holds that colon, so it is no ``Label:`` nor space alone
    (:data:`_VALUE_HEAD`) and is never searched again, and what follows
    ``start`` is read only up to the first space or field's end after it
    and the space after that. Each URI is so read in time linear in the
    text between it and the one before it, many on one line
    (``https://a.test/a https://a.test/a ...``) in time linear in the
    line, never each searching all of it again."""
    found = _LAST_HEAD_BREAK.search(text, floor, start)
    head = found.end() if found else 0
    held = not found and floor > 0  # back past the colon: no head
    comma = _LAST_SEMI.search(text, max(head, floor), start)
    semi = comma.end() if comma else 0
    if semi:
        field = _VALUE_HEAD.fullmatch(text, semi, start)
        if field and (field.group("label") or field.group("tab")):
            head, held = semi, False
    if held or not _VALUE_HEAD.fullmatch(text, head, start):
        return None
    at = start
    while True:
        # The first space, or character that may end the value, after it:
        # a ``;`` or ``,`` that starts no field is the value's own.
        m = _STOP_OR_SPACE.search(text, at)
        if m is None:
            return len(text)
        at = m.start()
        if _VALUE_STOP.match(text, at):
            return at
        if not text[at].isspace():
            at += 1
            continue
        # Space: the value ends here when nothing but space stands after it
        # up to where the field ends (a line break in the space, or one
        # right after it), else it holds space and is no URI whole.
        after = _NOT_SPACE.search(text, at)
        if after is None or _LINE_BREAK.search(text, at, after.start()):
            return at
        return at if _VALUE_STOP.match(text, after.start()) else None


def _trimmed_end(text: str, start: int, end: int) -> int:
    """``end`` of the URI ``text[start:end]`` without what ends its body
    but is never its own (:data:`_URI_TRAIL_CHARS`): a closing bracket only where
    the URI opens none for it (``(https://a.test/P)`` ends at ``P``,
    ``https://a.test/wiki/Item_(draft)`` keeps its ``)``), and a period
    only where no query's ``=``, ``&``, ``?`` or ``#`` leaves it a value
    (``?op=.``). Each bracket the URI holds is counted once, the count
    kept as ``end`` steps back, and each run of periods read once, so a
    long run of closers or periods ending it is read in time linear in it,
    never counted again for each of them."""
    # Where the run of such punctuation ending the URI starts, read back
    # from ``end`` once: never searched for again from each of its
    # characters, so a long run of closers is read in linear time.
    trail = end
    while trail > start and text[trail - 1] in _URI_TRAIL_CHARS:
        trail -= 1
    if trail == end:
        return end
    held = {c: text.count(c, start, end) for c in "()[]{}"}
    dots = end  # where the run of periods before ``end`` starts
    while end > trail:
        ch = text[end - 1]
        if ch in _URI_OPENERS:
            if held[_URI_OPENERS[ch]] > held[ch] - 1:
                break  # the URI opened it: its own
        elif ch == ".":
            if dots >= end:
                dots = end - 1
                while dots > start and text[dots - 1] == ".":
                    dots -= 1
            if text[dots - 1 : dots] and text[dots - 1] in "=&?#":
                break  # a query's empty value (``?op=.``)
        if ch in held:
            held[ch] -= 1
        end -= 1
    return end


def iter_uri_spans(text: str) -> list[tuple[int, int]]:
    """Where each URI in ``text`` starts and ends, the one reading every
    check takes a URI by. One right after an opening quote is all up to its
    closing quote, punctuation inside them its own and the quote never
    (``'urn:example:A,'`` holds ``urn:example:A,``, ``"urn:example:A"!``
    ``urn:example:A``). Any other runs to a space or ``|``
    (:data:`_URI_BODY`), quotes inside it its own
    (``data:text/plain,'$1234.00'``), without the period, separator,
    closing bracket or quote after it (:func:`_trimmed_end`), but for a
    bracket it opens (``https://a.test/wiki/Item_(draft)``) or a ``.``
    right after a query's ``=``, ``&``, ``?`` or ``#``: that value's own
    (``?op=.``). One that is all of a value, all of ``text`` or of its line
    after a ``Label:`` (:func:`_whole_value_end`), keeps a ``,`` or ``;``
    ending it too (``https://a.test/P,``, ``Ref: https://a.test/P,``); a
    period after it may still end a sentence (``https://a.test/Case.``),
    though one a value asks for is its own (:func:`shows_whole_uri`)."""
    spans: list[tuple[int, int]] = []
    at = 0
    floor = 0  # just past the colon of the URI before (:func:`_whole_value_end`)
    for m in _URI_START.finditer(text):
        start = m.start()
        if start < at:
            continue  # inside the URI before it (``?next=https://b.test``)
        below, floor = floor, m.end()
        quote = text[start - 1 : start]
        if quote in ("'", '"'):
            end = re.compile(rf"[^\s{quote}]*").match(text, start).end()
            if text[end : end + 1] == quote:
                spans.append((start, end))
                at = end
                continue
        whole = _whole_value_end(text, start, below)
        body = _URI_BODY.match(text, start).end() if whole is None else whole
        end = _trimmed_end(text, start, body)
        if whole is not None and re.fullmatch(r"[,;]+", text[end:whole]):
            end = whole  # a value's own ``,`` or ``;``
        spans.append((start, end))
        at = end
    return spans


def _own_uri_end(value: str) -> str:
    """``value``, as typed or asked for, when it is one URI and nothing else,
    perhaps quoted, ending with what a URI in running text never keeps
    (:func:`_trimmed_end`: the ``.`` of ``https://kb.test/file.``, the
    ``)`` of ``'https://kb.test/P)'``): all of it, that end its own; else
    ``""``. One URI only, its end only such punctuation (:data:`_URI_TRAIL`):
    ``https://a.test/A|https://b.test/B`` is two, no end of one."""
    m = re.fullmatch(r"\s*(['\"]?)(\S+?)\1\s*", str(value))
    token = m.group(2) if m else ""
    spans = iter_uri_spans(token)
    cut = (
        len(spans) == 1
        and spans[0][0] == 0
        and spans[0][1] < len(token)
        and _URI_TRAIL.fullmatch(token, spans[0][1]) is not None
    )
    return token if cut else ""


def wrapper_closes(text: str, a: int, b: int, end: int | None = None) -> bool:
    """``text[b:end]``, after the URI ``text[a:b]`` (:func:`iter_uri_spans`)
    and up to ``end`` (one past ``b`` by default), holds what closes what
    wraps it, after any punctuation: the quote it opens with
    (``'urn:example:AX'``), or a bracket still open before it in its field
    (:func:`_field_spans` of its line, a line ending at a blanked label
    too), right before it or with prose between (``(urn:example:AX)``,
    ``(see urn:example:AX)``, ``1) (see urn:example:AX)``:
    :func:`_open_depth`), one no bracket inside ``text[a:end]`` opens itself
    (``(urn:example:part.)``; ``Ref: urn:example:AX)`` opens none, ``Note:
    (done) | Ref: urn:example:AX)`` none still open, nor ``Reaction: :(;
    Ref: urn:example:AX)``, whose ``(`` is another field's). Such a closer
    is never the URI's own."""
    end = b + 1 if end is None else end
    before, tail = text[a - 1 : a] if a else "", text[b:end]
    if before in ("'", '"'):
        return before in tail
    head = max(text.rfind(c, 0, a) for c in LINE_BREAKS + FIELD_BARRIER) + 1
    stops = [text.find(c, a) for c in LINE_BREAKS + FIELD_BARRIER]
    line = text[head : min([s for s in stops if s >= 0], default=len(text))]
    start = max(s for s, _e in _field_spans(line) if s <= a - head)
    prefix, body = line[start : a - head], text[a:end]
    if any(q in tail for q in _open_quotes(prefix)):
        return True  # a quote its field opened before it (``'See urn:demo:X'``)
    return any(
        _open_depth(prefix, opener, closer)
        and closer in tail
        and body.count(closer) > body.count(opener)
        for closer, opener in _URI_OPENERS.items()
    )


#: What an opening quote follows, beyond the start of its field or a space.
_QUOTE_OPENS_AFTER = "([{:=,;"


def _open_quotes(text: str) -> set[str]:
    """The quotes (``'``, ``"``) ``text``, the start of a field, leaves
    open, read forward: one opens at the start or after a space or what
    :data:`_QUOTE_OPENS_AFTER` holds (``'See ``, ``Note: "See ``) and closes
    before no letter or digit; one inside a word is an apostrophe
    (``Bob's Ref: ``, ``'Don't see ``), opening nothing nor closing, and so
    is a plural's possessive one before more words inside a quote of
    several (``'See users' guide at ``: :func:`_possessive`). Its URIs are
    masked and its notes in parentheses flattened once (:func:`flat_parens`),
    and each word ahead of a possessive is read once, however many there
    are (:class:`_LabelScan`)."""
    opened: dict[str, int] = {}  # each open quote and where it opened
    scan = _LabelScan(text)
    space = -1  # where the last space read is
    for i, ch in enumerate(text):
        if ch.isspace():
            space = i
        if ch not in "'\"":
            continue
        prev, nxt = text[i - 1 : i], text[i + 1 : i + 2]
        if ch in opened:
            words = space > opened[ch]  # the quote holds more than one word
            if not (nxt.isalnum() or nxt == "_" or _possessive(scan, i, words)):
                del opened[ch]
        elif not prev or prev.isspace() or prev in _QUOTE_OPENS_AFTER:
            opened[ch] = i
    return set(opened)


#: A word ending in ``s`` right before a plural's possessive ``'``
#: (``users'``, ``MP3s'``).
_PLURAL_END = re.compile(r"\w[sS]")
#: Space after a quote on its line, then what follows it.
_AFTER_QUOTE = re.compile(r"[^\S\n]+(\S)")


class _LabelScan:
    """A text read for a label ahead of each of its quotes, once: its URIs
    masked (:func:`mask_uris`), its notes in parentheses flattened once over
    all of it (:func:`flat_parens`), the pairs each line holds found once
    for a quote inside a note (:class:`_ParenView`), and whether a label's
    end follows each word kept as it is read (:func:`_label_follows`), so a
    text with many possessives, inside notes or not, reads each word once.
    None of it is read before a quote asks."""

    def __init__(self, text: str) -> None:
        self.raw = text
        self.masked = ""
        self.flat: _ParenView | None = None
        self.lines: _ParenView | None = None
        # Whether a label's end follows each word, by where the words are
        # filled up to (:meth:`ahead`): one read once is never read again.
        self.memos: dict[int, dict[int, bool]] = {}
        # Where the line the last quote inside a note read ends, and from
        # where it was looked up: a quote after it on that same line reads
        # that end again, never the rest of the text searched once more.
        self.stop = (-1, -1)

    def ahead(self, i: int) -> tuple[re.Match[str] | None, bool]:
        """What follows the quote at ``i`` (:data:`_AFTER_QUOTE`) and
        whether a label's end does (:func:`_label_follows`), read on its
        line from there. One inside a note in parentheses (``'See (the
        users' guide)``) reads its own line from there alone, that note
        open there, never flattened as one note around it: as
        :func:`flat_parens` shows the rest of its line alone, each pair
        opened after it filled up to an opener no pair closes
        (:class:`_ParenView`)."""
        if self.flat is None:
            self.masked = mask_uris(self.raw)
            self.flat = _ParenView(flat_parens(self.masked))
        flat = self.flat
        if flat.text[i] != _PAREN_FILL:
            after = _AFTER_QUOTE.match(flat.text, i + 1)
            memo = self.memos.setdefault(-1, {})
            return after, after is not None and _label_follows(
                flat, i + 1, len(flat.text), memo=memo
            )
        if self.lines is None:
            self.lines = _ParenView(self.masked, LINE_BREAKS)
        start, end = self.stop
        if not start <= i + 1 <= end:
            stop = _LINE_BREAK.search(self.masked, i + 1)
            end = stop.start() if stop else len(self.masked)
            self.stop = (i + 1, end)
        limit = min(self.lines.loose_after(i), end)
        after = _AFTER_QUOTE.match(self.masked, i + 1, end)
        memo = self.memos.setdefault(limit, {})
        return after, after is not None and _label_follows(
            self.lines, i + 1, end, limit, memo
        )


class _ParenView:
    """A text read from any place on as :func:`flat_parens` shows the rest
    of its line alone: what each pair of parentheses opened from there
    holds shown as :data:`_PAREN_FILL`, a closer whose opener is before it
    kept, and none filled past an opener no pair closes, as one left open
    keeps :func:`flat_parens` from filling any after it. With no
    ``breaks``, ``text`` is already as read (:func:`flat_parens` over all
    of it) and nothing more is filled. The pairs are found once, each
    opener's closer (a pair never across a character of ``breaks``), and
    read from wherever a word starts, never a line flattened again for each
    quote."""

    def __init__(self, text: str, breaks: str = "") -> None:
        self.text = text
        self.close: dict[int, int] = {}
        self.loose: list[int] = []  # each opener no pair closes
        stack: list[int] = []
        for i, ch in enumerate(text if breaks else ""):
            if ch == "(":
                stack.append(i)
            elif ch == ")" and stack:
                self.close[stack.pop()] = i
            elif ch in breaks:
                self.loose += stack
                stack.clear()
        self.loose = sorted(self.loose + stack)
        self.opens = sorted(self.close)

    def loose_after(self, at: int) -> int:
        """Where the first opener no pair closes after ``at`` is, else the
        text's end: no pair past it is filled when read from ``at``."""
        k = bisect.bisect_right(self.loose, at)
        return self.loose[k] if k < len(self.loose) else len(self.text)

    def word(self, at: int, limit: int) -> str:
        """The text from ``at`` up to its first space, as read from there:
        each pair of parentheses opened before ``limit`` filled, one place
        for each character."""
        out: list[str] = []
        text, close = self.text, self.close
        while at < len(text):
            c = close.get(at) if at < limit else None
            if c is not None:
                out.append("(" + _PAREN_FILL * (c - at - 1) + ")")
                at = c + 1
                continue
            if text[at].isspace():
                break
            out.append(text[at])
            at += 1
        return "".join(out)

    def note(self, at: int, end: int, limit: int) -> int | None:
        """Where a note in parentheses at ``at`` ends (:data:`_LABEL_NOTE`),
        read from there: a filled pair's closer, else one read as shown;
        else ``None``."""
        c = self.close.get(at) if at < limit else None
        if c is not None:
            return c + 1
        m = _LABEL_NOTE.match(self.text, at, end)
        return m.end() if m else None

    def closer(self, at: int, end: int, limit: int, a: str, b: str) -> int:
        """Where the first ``a``, ``b``, line break or masked URI from
        ``at`` is, read from there (none inside a pair of parentheses
        filled up to ``limit``), when it is ``b``; else ``-1``."""
        stops = re.compile(f"[{re.escape(a + b)}\n{URI_MASK}]")
        opens, bound = self.opens, min(limit, end)
        k = bisect.bisect_left(opens, at)
        while at < end:
            o = opens[k] if k < len(opens) and opens[k] < bound else end
            m = stops.search(self.text, at, o)
            if m:
                return m.start() if m.group() == b else -1
            if o >= end:
                break
            at = self.close[o] + 1
            k = bisect.bisect_left(opens, at, k)
        return -1


def _possessive(scan: _LabelScan, i: int, words: bool) -> bool:
    """The ``'`` at ``i`` of ``scan``'s text, inside a quote, holding more
    than one word when ``words`` holds, is a plural's possessive
    apostrophe: right after a word ending in ``s`` (``users'``, ``MP3s'``,
    ``1990s'``) and before a space and more of its line, when what follows
    starts no field's label, however many words that quote holds (``'See
    users' guide``, ``'The MP3s' metadata``, ``'See the users' (revised)
    guide``, ``'Drivers' guide``, ``'Drivers' Guide to urn:demo:X'``, a
    URI's ``:`` no label's); never a quote closing what it opened before a
    label (``'Settings' (current)``, ``'tag' Ref:``, ``'tag' ref: x``,
    ``'tag' Ref<tab>x``, ``'Board Settings' Customer Order (Local)
    Reference Code:``) nor one ending its line (``'See users'``). Of one
    word, only a word after it (``'Settings' (current)`` closes)."""
    text = scan.raw
    if text[i] != "'" or i < 2 or _PLURAL_END.match(text, i - 2) is None:
        return False
    after, label = scan.ahead(i)
    if after is None or label:
        return False
    return words or after.group(1).isalpha()


#: One run of symbols a label's word may follow or stand alone in (``%``
#: of ``%Complete``, ``#``), never a quote, separator, masked URI nor a
#: note's filling (:data:`URI_MASK`, :data:`_PAREN_FILL`).
_LABEL_SYMBOLS = re.compile(r"[^\w\s|;,:=\"'\u201c\u201d\u2018\u2019\x01\x02]+")
#: One word of a label: a letter or digit, then anything but a space or
#: separator (``Ref``, ``Ref#1``).
_LABEL_TOKEN = re.compile(r"[^\W_][^\s:=|;,\x01]*")
#: A note in parentheses, read on :func:`flat_parens` (``(\x02\x02)``).
_LABEL_NOTE = re.compile(r"\([^()\n]*\)")
#: What ends a label: a tab, or a ``:`` or ``=`` after any space.
_LABEL_END = re.compile(r"\t|[^\S\n]*[:=]")
#: Space between a label's words, never a line break.
_LABEL_GAP = re.compile(r"[^\S\n]+")


def _label_follows(
    view: _ParenView,
    at: int,
    end: int,
    limit: int = 0,
    memo: dict[int, bool] | None = None,
) -> bool:
    """``view``'s text from ``at`` up to ``end``, what follows a quote on
    its line (read as :class:`_ParenView` shows it from there, as
    :func:`flat_parens` would), is space and then a field's label before
    its separator (``'tag' Ref:``, ``'tag' Customer Ref =``, ``'tag'
    Ref<tab>x``, ``'Settings' Customer Order (Local) Reference Code:``):
    words and symbols in any mix, apart or side by side (``# Units``,
    ``%Complete``, ``Ref #1``, ``\u2605 \u2606``), notes in parentheses
    among them past the first, or anything but a quote or line break in one
    pair of quotes (``\u201c% Complete\u201d``, ``"Ref #"``), as
    :func:`_label_shown` reads a label, none inside a masked URI. Read word
    by word, each character once, never by a pattern that may try a text's
    words many ways: it takes as long as the line is, however it ends.
    Each pair of parentheses opened before ``limit`` is filled. ``memo``
    keeps whether a label's end follows each word past the first, by where
    it starts, for every lookahead on one text filled up to one ``limit``
    (:class:`_LabelScan`): a word reads the same from wherever such a
    lookahead started, so one read once is never read again."""
    memo = {} if memo is None else memo
    text = view.text
    gap = _LABEL_GAP.match(text, at, end)
    if gap is None:
        return False
    at = gap.end()
    for a, b in _LABEL_QUOTE_PAIRS:
        if not text.startswith(a, at, end):
            continue
        # The first quote, line break or masked URI after it, which must be
        # its closer: read up to there alone.
        close = view.closer(at + 1, end, limit, a, b)
        if close > at + 1 and _LABEL_END.match(text, close + 1, end):
            return True
    first = True
    seen: list[int] = []  # where each word past the first read starts
    found = False
    while True:
        if not first and at in memo:
            found = memo[at]
            break
        if not first:
            seen.append(at)
        # One word of it: symbols, a word, or symbols and then a word
        # (``%Complete``); past the first, a note in parentheses too. Up to
        # where it ends, what follows is as shown (a space, a separator, an
        # opener's ``(``), but the inside of a note it opens.
        word = view.word(at, limit)
        symbols = _LABEL_SYMBOLS.match(word)
        size = symbols.end() if symbols else 0
        token = _LABEL_TOKEN.match(word, size)
        size = token.end() if token else size
        note = None if first else view.note(at, end, limit)
        ends = [
            e
            for e in (at + size, note)
            if e is not None and e > at and word[e - at : e - at + 1] != _PAREN_FILL
        ]
        if any(_LABEL_END.match(text, e, end) for e in ends):
            found = True
            break
        gap = next((g for e in ends if (g := _LABEL_GAP.match(text, e, end))), None)
        if gap is None:
            break
        at, first = gap.end(), False
    for start in seen:
        memo[start] = found
    return found


#: What :func:`flat_parens` shows for each character inside a balanced
#: pair of parentheses: no bracket, space, separator nor line break.
_PAREN_FILL = "\x02"


def flat_parens(text: str) -> str:
    """``text`` with what each balanced pair of parentheses on one line
    holds, nested ones too, shown as :data:`_PAREN_FILL`, one for each
    character, the outermost pair kept: ``Dose ((v2)) ID:`` reads ``Dose
    (\x02\x02\x02\x02) ID:``, so a pattern that reads one note in
    parentheses (``\\([^()\\n]*\\)``) reads a note of any depth, at
    the same places. A bracket no other closes on its line is kept."""
    out = list(text)
    stack: list[int] = []
    for i, ch in enumerate(text):
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            if not stack:
                out[start + 1 : i] = _PAREN_FILL * (i - start - 1)
        elif ch in "\n\r":
            stack.clear()
    return "".join(out)


def _open_depth(text: str, opener: str, closer: str) -> int:
    """How many ``opener`` brackets ``text`` leaves open, read forward, a
    closer with none open closing nothing: ``1) (see `` leaves one ``(``
    open, its list marker's ``)`` never closing the ``(`` after it."""
    depth = 0
    for ch in text:
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth = max(0, depth - 1)
    return depth


def shows_whole_uri(value: str, text: str) -> bool:
    """``text`` shows the URI ``value`` is all of with the end it asks for
    (:func:`_own_uri_end`) on one URI of it, never cut short nor running
    on past that end: ``https://kb.test/file`` and ``https://kb.test/file.csv``
    are not ``https://kb.test/file.``, nor together (``https://kb.test/file
    and https://kb.test/file.csv``), nor a quote or bracket closing what
    wraps one (:func:`wrapper_closes`: ``'urn:example:AX'`` is not
    ``urn:example:AX'``, ``(urn:example:AX)`` not ``urn:example:AX)``),
    that one URI standing alone (:func:`stands_alone`), never the end of a
    path (``/archive/urn:example:AX)``): two occurrences never make up one.
    A value that asks for no such end holds nothing this checks."""
    uri = _own_uri_end(value)
    return not uri or any(
        stands_alone(text, a) and uri_ends_as_asked(uri, text, a, b)
        for a, b in iter_uri_spans(text)
    )


def uri_ends_as_asked(uri: str, text: str, a: int, b: int) -> bool:
    """The URI ``text[a:b]`` (:func:`iter_uri_spans`) is ``uri``, one that
    asks for its own end (:func:`_own_uri_end`), with that end: its span
    ending at that end or before it, short of only what running text never
    keeps (the ``.`` of ``See https://kb.test/file.``), never running on
    past it (``https://kb.test/file.csv``, ``'https://kb.test/file.,'``),
    nor what it is short of the closer of its quotes or brackets
    (:func:`wrapper_closes`), nor that end going on (``Ref:
    https://r.test/x/..`` is no ``https://r.test/x/.``): after it comes the
    end of ``text``, a space, a separator (``|``, ``;``, ``,``) or a quote
    or bracket closing what wraps it (``(see https://r.test/x/.)``, ``"See
    https://r.test/x/."``: a quote its line left open before it)."""
    end = a + len(uri)
    after = text[end : end + 1]
    head = max(text.rfind(c, 0, a) for c in LINE_BREAKS) + 1
    ends = (
        not after
        or after.isspace()
        or after in "|" + FIELD_BARRIER
        or _CLAUSE_SEPARATOR.match(text, end) is not None
        or wrapper_closes(text, a, end, end + 1)
        or after in _open_quotes(text[head:a])
    )
    return (
        ends
        and (b == end or (b < end and not wrapper_closes(text, a, b, end)))
        and _uri_as_compared(text[a:end]) == _uri_as_compared(uri)
    )


#: A ``;`` or ``,`` that separates a clause or field going on after it on
#: its line (``See https://r.test/X., next item``), or before a blanked
#: label (:data:`FIELD_BARRIER`: ``Ref: https://r.test/X., Phase: Done``
#: with ``Phase:`` blanked), never one ending its line or field (``Ref:
#: https://r.test/X.,``), which is the URI's own.
_CLAUSE_SEPARATOR = re.compile(
    rf"[;,](?:[^\S{LINE_BREAKS}]+[^\s|{FIELD_BARRIER}]"
    rf"|[^\S{LINE_BREAKS}]*{FIELD_BARRIER})"
)


#: What a masked URI shows for each of its characters (:func:`mask_uris`):
#: a control character no value, label or punctuation holds, never a ``_``
#: a value may hold itself (``urn:demo:A to __________``).
URI_MASK = "\x01"


def mask_uris(text: str) -> str:
    """``text`` with each URI in it (:func:`iter_uri_spans`) masked, one
    :data:`URI_MASK` for each character, so a label scan finds no field
    inside one (``Link: https://example.test/item;version=2`` shows ``Link``
    alone) and no value reads one as text it holds."""
    return _replace_uris(text, lambda uri: URI_MASK * len(uri))


#: Every character the reader writes into text it reads: what parts two
#: fields' values (:data:`FIELD_BARRIER`), masks a URI (:data:`URI_MASK`)
#: and fills a note in parentheses (:data:`_PAREN_FILL`).
READER_MARKS = FIELD_BARRIER + URI_MASK + _PAREN_FILL


def holds_reader_mark(value: str) -> bool:
    """Whether ``value`` holds a character only the reader writes
    (:data:`READER_MARKS`): a pin, identity or write holding one is shown
    nowhere, never read off the barrier left by blanking ``Mode:`` nor the
    mask over ``urn:x:A``."""
    return any(c in value for c in READER_MARKS)


def _replace_uris(text: str, sub: Callable[[str], str]) -> str:
    """``text`` with each URI in it (:func:`iter_uri_spans`) as ``sub``
    makes it."""
    out, at = [], 0
    for a, b in iter_uri_spans(text):
        out += [text[at:a], sub(text[a:b])]
        at = b
    return "".join([*out, text[at:]])


def _uri_as_compared(token: str) -> str:
    """A URI (:func:`iter_uri_spans`) as URIs compare (RFC 3986, RFC 8141):
    its scheme in one case and so its host, a ``mailto`` address's domain
    or a URN's namespace, the rest as it is, punctuation inside it too
    (``MAILTO:help@EXAMPLE.test`` reads ``mailto:help@example.test``,
    ``HTTPS://A.TEST/Case`` reads ``https://a.test/Case``,
    ``URN:EXAMPLE:ABC`` reads ``urn:example:ABC``, never ``urn:example:ABC,``
    or ``urn:example:ABC!``)."""
    scheme, _colon, rest = token.partition(":")
    if rest.startswith("//"):
        authority, path = re.match(r"//([^/?#]*)(.*)", rest, re.S).groups()
        user, at, host = authority.rpartition("@")
        rest = f"//{user}{at}{host.lower()}{path}"
    elif scheme.lower() == "mailto":
        address, query = re.match(r"([^?]*)(.*)", rest, re.S).groups()
        local, at, domain = address.rpartition("@")
        rest = f"{local}{at}{domain.lower()}{query}"
    elif scheme.lower() == "urn":
        nid, colon, nss = rest.partition(":")
        rest = f"{nid.lower()}{colon}{nss}"
    return f"{scheme.lower()}:{rest}"


def fold_outside_uris(text: str, lines: bool = False) -> str:
    """``text`` in one case, its space squashed, but for each URI in it
    (:func:`iter_uri_spans`), kept as URIs compare (:func:`_uri_as_compared`):
    ``Route: urn:demo:a to urn:demo:A`` reads ``route: urn:demo:a to
    urn:demo:A``, never two of one URN. With ``lines``, a run of space
    holding a line break (:data:`LINE_BREAKS`) is one ``\n``, not one
    space, every other character where it is without: a URI ending its
    line still does (``Ref: urn:demo:A,`` then ``Phase: Done``)."""
    out, at = [], 0
    for a, b in iter_uri_spans(text):
        out += [text[at:a].lower(), _uri_as_compared(text[a:b])]
        at = b
    folded = "".join([*out, text[at:].lower()])
    if not lines:
        return " ".join(folded.split())
    breaks = re.compile(rf"[{LINE_BREAKS}]")
    return re.sub(
        r"\s+", lambda m: "\n" if breaks.search(m.group()) else " ", folded
    ).strip()


def uris_of(text: str) -> set[str]:
    """Each URI in ``text`` (:func:`iter_uri_spans`, ``mailto:``, ``tel:``,
    ``urn:`` and ``https://`` alike) as URIs compare."""
    return {_uri_as_compared(text[a:b]) for a, b in iter_uri_spans(text)}


#: What a URI that stands alone in running text may follow, beyond a space
#: or a blanked label (:data:`FIELD_BARRIER`): an opening bracket or quote
#: or a separator, never a path's ``/`` (``/https://other.test``,
#: ``/archive/urn:example:N7``).
_STANDS_AFTER = frozenset("([{<\"'`:|,;" + FIELD_BARRIER)


def stands_alone(text: str, a: int) -> bool:
    """The URI at ``a`` in ``text`` (:func:`iter_uri_spans`) stands alone:
    at the start, after a space or what :data:`_STANDS_AFTER` holds, never
    inside a path (``/archive/urn:example:N7``)."""
    return not a or text[a - 1].isspace() or text[a - 1] in _STANDS_AFTER


def mask_uris_but(text: str, keep: set[str]) -> str:
    """``text`` with each URI masked (:func:`mask_uris`) but those in
    ``keep`` (:func:`uris_of`) that stand alone (:func:`stands_alone`): a
    value that is a URI (``mailto:help@example.test``) is still found whole
    where it shows, never a parameter inside another nor the end of a path
    (``/archive/urn:example:N7``)."""
    out, at = [], 0
    for a, b in iter_uri_spans(text):
        uri = text[a:b]
        kept = _uri_as_compared(uri) in keep and stands_alone(text, a)
        out += [text[at:a], uri if kept else URI_MASK * len(uri)]
        at = b
    return "".join([*out, text[at:]])


def _label_note_opener(flat: str) -> list[int]:
    """For each character of ``flat``, a line as :func:`flat_parens` shows
    it, its URIs masked, where the outermost balanced pair of parentheses
    holding it opens, at any depth, a URI's own bracket closing none;
    ``-1`` outside any."""
    opener, at = [-1] * len(flat), -1
    for i, ch in enumerate(flat):
        if ch == _PAREN_FILL:
            opener[i] = at
        else:
            at = i
    return opener


#: What starts a value after a label (:func:`_field_spans`).
_LABEL_SEPARATOR = re.compile(r"[:=\t]")


def _field_spans(line: str) -> list[tuple[int, int]]:
    """Where each field of ``line`` starts and ends (:func:`split_fields`),
    never inside a URI nor inside a note in balanced parentheses, at any
    depth, that a label holds before its separator (``Dose (Order
    (Billing; Type: A)) Reference: Wrong`` is one field); one in a value
    parts it as ever (``Reaction: :(; Ref: urn:demo:AX)`` is two, and so
    is ``Reaction\trest (; Dose: 9)``, a tab field's). A value starts at a
    ``:``, ``=`` or tab outside any parentheses only: one inside a note
    (``Note (test: A) (inner; Dose: 9) Text: x``) is the label's, and a
    space or tab before the label, indenting it or after its list mark
    (``-\tNote (test: A) ...``), is none."""
    uris = _unparted_spans(line, uri_spans(line))
    flat = flat_parens(mask_uris(line)) if "(" in line else ""
    opener = _label_note_opener(flat) if flat else []
    spans, at = [], 0
    # Where the field at ``scan[0]`` has been read for a separator up to,
    # and where it holds its first one (``-1``: none yet): each field's
    # label read once, however many breaks one note holds (``X (; Type: a;
    # Type: a ...) Dose: x``), never copied.
    scan = [-1, 0, -1]
    # The first URI not ended before the break read: breaks come in order,
    # and so do URIs, so each URI is read once over the line, never again
    # at every break after it.
    ahead = iter(uris)
    uri = next(ahead, None)
    for m in _FIELD_BREAK.finditer(line):
        while uri is not None and uri[1] <= m.start():
            uri = next(ahead, None)
        if m.start() < at or (uri is not None and uri[0] <= m.start()):
            continue
        o = opener[m.start()] if opener else -1
        # Space before the label is none of its separators, nor the space
        # after a list mark: a leading tab only indents it (``\tNote (test:
        # A) (inner; Dose: 9) Text: x``, ``-\tNote (test: A) ...``).
        # Read only when the note opens in this field: one opened before it,
        # or outside any (``-1``), never reads the rest of the line.
        if o >= at:
            if scan[0] != at:
                scan = [at, _LEAD_MARK.match(flat, at).end(), -1]
            if scan[2] < 0 and scan[1] < o:
                sep = _LABEL_SEPARATOR.search(flat, scan[1], o)
                scan[1:] = [o, -1 if sep is None else sep.start()]
            if scan[2] < 0:
                continue  # inside a note of the label it is part of
        spans.append((at, m.start()))
        at = m.end()
    return [*spans, (at, len(line))]


#: Where a JSON value on a line may start: each ``{`` or ``[``, and each
#: string, number or literal after JSON space or the ``{``, ``[``, ``,`` or
#: ``:`` before a value, so no quote a backslash escapes or prose ends
#: (``5" pipe``) opens a string, and no digit inside a number starts one.
_JSON_START = re.compile(r'[{\[]|(?<![^ \t\n\r{\[,:])["\-0-9tfnNI]')

#: A JSON string as :func:`json.loads` reads it (``strict=False``): it
#: ends at the first quote no backslash escapes, so the strings
#: :data:`_JSON_START` opens never overlap.
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"')

#: A JSON number or literal as :func:`json.loads` reads it.
_JSON_SCALAR = re.compile(
    r"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?+(?:[eE][-+]?[0-9]++)?+"
    r"|true|false|null|NaN|-?Infinity"
)

_JSON_SPACE = re.compile(r"[ \t\n\r]*+")


def _json_object_spans(line: str) -> list[tuple[int, int]]:
    """Where each JSON object ``line`` holds, whole and valid
    (:func:`_json_pairs`), starts and ends, after other text too (``Beta |
    {"ID":"B","Mode":"Active"}``), however many unmatched braces, brackets
    or quotes come before it (``see {draft {"ID":"B"}``, ``Note: "see {" |
    {"ID":"B"}``), the one that starts first kept where two overlap.

    Each value, key and element is read once, from the end of the line
    back, by where it starts: what follows it is already read, so the line
    is read in linear time however its braces and quotes nest or fail."""
    if "{" not in line:
        return []
    starts = [m.start() for m in _JSON_START.finditer(line, line.find("{"))]
    # The end of the value, the object a key opens a member of, and the
    # array an element is part of, each starting at a position; -1: none.
    value: dict[int, int] = {}
    member: dict[int, int] = {}
    item: dict[int, int] = {}

    def after(i: int) -> int:
        return _JSON_SPACE.match(line, i).end()  # type: ignore[union-attr]

    for x in reversed(starts):
        ch = line[x]
        if ch == "{":
            j = after(x + 1)
            end = j + 1 if line[j : j + 1] == "}" else member.get(j, -1)
        elif ch == "[":
            j = after(x + 1)
            end = j + 1 if line[j : j + 1] == "]" else item.get(j, -1)
        else:
            m = (_JSON_STRING if ch == '"' else _JSON_SCALAR).match(line, x)
            end = m.end() if m else -1
        value[x] = end
        if end < 0:
            continue
        if ch == '"':
            j = after(end)
            v = after(j + 1) if line[j : j + 1] == ":" else -1
            k = after(value.get(v, -1)) if value.get(v, -1) >= 0 else -1
            close = line[k : k + 1] if k >= 0 else ""
            member[x] = (
                k + 1 if close == "}"
                else member.get(after(k + 1), -1) if close == ","
                else -1
            )  # fmt: skip
        k = after(end)
        close = line[k : k + 1]
        item[x] = (
            k + 1 if close == "]"
            else item.get(after(k + 1), -1) if close == ","
            else -1
        )  # fmt: skip
    spans: list[tuple[int, int]] = []
    for x in starts:
        if line[x] == "{" and value[x] > 0 and (not spans or x >= spans[-1][1]):
            spans.append((x, value[x]))
    return spans


def _unparted_spans(line: str, uris: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``uris``, the URIs of ``line``, with each JSON object it holds
    (:func:`_json_object_spans`), in order: where no field break parts it,
    a ``,`` between its keys none (``Beta | {"ID":"B","Mode":"Active"}`` is
    one field, as ``{"ID":"B","Mode":"Active"}`` is one record), the one
    that starts first kept where two overlap (a URI a string holds is the
    object's, an object a URI's path holds the URI's)."""
    if "{" not in line:
        return uris
    out: list[tuple[int, int]] = []
    for a, b in sorted(uris + _json_object_spans(line)):
        if not out or a >= out[-1][1]:
            out.append((a, b))
    return out


def split_fields(line: str) -> list[str]:
    """``line`` parted into its fields where :data:`_FIELD_BREAK` parts
    it, never inside a URI (:data:`_URI_TOKEN`: ``Notes: Open
    https://example.test/item;version=2`` is one field), as :data:`_VALUE`
    reads a value."""
    return [line[a:b] for a, b in _field_spans(line)]


#: A ``Label: value`` or ``Label = value`` field, after any list mark (``1.
#: Total: 9`` is ``Total``'s), a label of any length, as a line is parted
#: into its fields (:data:`_LABEL_AHEAD`).
#: Its label runs to its last character before the space and separator
#: after it, its value from the first after the space after the separator
#: to its last before the space ending the line, so a run of space inside
#: either is read once, never tried as the space around it at each of its
#: spaces (``Note`` and 4,096 spaces then ``end``), and a part holding no
#: separator, or a line break before the last, is none at once (4,096
#: spaces then ``x``).
FIELD_PART = re.compile(
    r"^(?=[^:=\n]*[:=][^\n]*$)"
    rf"[ \t]*{_LIST_MARK}(?P<label>[^:=\n]*?[^:=\n \t]|[ \t])[ \t]*[:=][ \t]*+"
    r"(?P<value>(?:.*[^ \t\n])?)[ \t]*$"
)

#: A ``Label<tab>value`` field (``Note\tAlbion``, ``Note\turn:example:AX``),
#: after any list mark: read before :data:`FIELD_PART`, as its label holds
#: no ``:`` or ``=`` and a colon in its value (a URI's) is no separator. A
#: tab that only aligns a separator (``Ref\t: N7``) is none: that is a
#: :data:`FIELD_PART`.
TAB_FIELD = re.compile(
    rf"^(?=[^\n]*$)(?:{_TAB_LEADS}){_NO_MARK_TAB}"
    r"(?P<label>[^\t:=\n]*?[^\t:=\n ]|[ ])[ ]*\t(?![ \t]*+[:=])[ \t]*+"
    r"(?P<value>(?:.*[^ \t\n])?)[ \t]*$"
)


def field_match(part: str) -> re.Match[str] | None:
    """``part``, one field of a line (:func:`split_fields`), read as a field:
    a ``Label<tab>value`` one first (:data:`TAB_FIELD`), else a ``Label:
    value`` one (:data:`FIELD_PART`), else ``None``. A tab field never runs
    past its field (``Carrier\tCopper | Previous Ref: N7`` is two)."""
    tab = TAB_FIELD.match(part)
    return tab if tab and tab["label"].strip() else FIELD_PART.match(part)


def names_a_field(label: str) -> bool:
    """``label``, read before a separator (:func:`field_match`), is a
    field's: it holds a letter, or is a symbol with no digit (``#``, ``%``,
    ``\u2116``: a structured field may be named so), and is no time
    (``10:30``) nor the start of an ISO-8601 date and time
    (``2026-12-10T08`` of ``2026-12-10T08:45:00Z``, ``2026-W50-5T08`` of
    ``2026-W50-5T08:45:00Z``: :data:`_TIME`, :func:`iso_datetime`)."""
    named = any(ch.isalpha() for ch in label) or (
        bool(label.strip()) and not any(ch.isdigit() for ch in label)
    )
    return (
        named
        and not re.match(rf"[^\S\n]*{_TIME}", f"{label}:00")
        and not iso_datetime(f"{label}:00")
    )


#: :data:`_LABEL_QUOTE_PAIRS`, each opener's closer.
_LABEL_QUOTES = dict(_LABEL_QUOTE_PAIRS)


def unquoted_label(label: str) -> str:
    """``label`` without one pair of quotes around all of it, as every
    reader reads a label: ``"Dose"``, ``'Zone'`` and ``\u201cWeight
    (Mg)\u201d`` are ``Dose``, ``Zone`` and ``Weight (Mg)``; a quote only
    at one end (``Bob's``) is part of it."""
    shown = label.strip()
    if len(shown) > 1 and _LABEL_QUOTES.get(shown[0]) == shown[-1]:
        return shown[1:-1].strip()
    return label


def quoted_empty(value: str) -> bool:
    """``value``, as shown after a label's separator, is one pair of quotes
    around nothing (``""``, ``''``, ``\u201c\u201d``): a value shown empty,
    never one left to the line below (``Zone: ""`` then ``Ready`` shows
    ``Zone`` empty, as ``Zone:`` then ``Ready`` does not)."""
    shown = value.strip()
    return (
        len(shown) > 1
        and _LABEL_QUOTES.get(shown[0]) == shown[-1]
        and (not shown[1:-1].strip())
    )


class _Pairs(list):  # type: ignore[type-arg]
    """A JSON object's ``(key, value)`` pairs in order, a repeated key
    kept (:func:`json_fields`)."""


class _Number(str):
    """A JSON number as its token is spelled (``1.0000000000000001``,
    ``1E5``), never rounded through a ``float`` (:func:`json_fields`)."""


def _json_text(value: object) -> str:
    """A JSON value as a field shows it: a string as itself, ``null`` as
    nothing, any other value as JSON (``2``, ``true``, ``{"a": 1}``), a
    number as spelled (:class:`_Number`) and a ``null`` inside another
    value as ``null`` (``[null]``, never ``[]``)."""
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, _Pairs):
        inner = ", ".join(f"{json.dumps(k)}: {_json_value(v)}" for k, v in value)
        return "{" + inner + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_json_value(v) for v in value) + "]"
    return json.dumps(value)


def _json_value(value: object) -> str:
    """A JSON value inside another as JSON spells it: a string quoted, a
    ``null`` as ``null`` (:func:`_json_text`)."""
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, str) or value is None:
        return json.dumps(value)
    return _json_text(value)


def _json_pairs(line: str) -> _Pairs | None:
    """The top-level ``(key, value)`` pairs of ``line`` when all of it is
    one JSON object, each number as spelled (:class:`_Number`); else
    ``None``."""
    value = _json_whole(line)
    return value if isinstance(value, _Pairs) else None


def _json_array(line: str) -> list[object] | None:
    """``line``, all of it one JSON array (``[{"Dose": "9"}]``), as read
    (:func:`_json_whole`); else ``None``. Each element is a record of its
    own: its fields stand against the record's, never prove one
    (:func:`json_element_fields`)."""
    value = _json_whole(line)
    return None if isinstance(value, _Pairs) or value is None else value


def _json_whole(line: str) -> _Pairs | list[object] | None:
    """``line``, all of it one JSON object or array, each object as its
    pairs (:class:`_Pairs`) and each number as spelled (:class:`_Number`);
    else ``None``."""
    shown = line.strip()
    if shown[:1] + shown[-1:] not in ("{}", "[]"):
        return None
    try:
        # A masked URI's characters (:data:`URI_MASK`) are still a string's.
        pairs = json.loads(
            shown,
            object_pairs_hook=_Pairs,
            parse_float=_Number,
            parse_int=_Number,
            strict=False,
        )
    except (ValueError, RecursionError):
        return None  # not JSON, or nested deeper than it reads
    return pairs if isinstance(pairs, (_Pairs, list)) else None


def json_fields(line: str) -> list[tuple[str, str]] | None:
    """``(key, value)`` of each top-level key of ``line`` when all of it is
    one JSON object (``{"Revision":2,"Zone":"Wrong"}`` shows ``Revision``
    ``2`` and ``Zone`` ``Wrong``), each value as a field shows it
    (:func:`_json_text`: ``1.0000000000000001`` as spelled, ``[null]``
    whole), a repeated key each time; else ``None``. What a string holds
    is that key's value, never a field of its own: ``{"Note": "{Zone:
    Ready; extra"}`` shows only ``Note``, and ``{"Note": "x | History: |
    Zone: Ready"}`` no history header nor ``Zone``. A line all of it one
    JSON array (``[{"Dose": "9"}]``) shows no field of its own, ``[]``:
    each element is a record of its own (:func:`json_element_fields`)."""
    if _json_array(line) is not None:
        return []
    pairs = _json_pairs(line)
    return None if pairs is None else [(str(k), _json_text(v)) for k, v in pairs]


def _json_leaves(value: object) -> Iterator[str]:
    """Each scalar a JSON value holds, at any depth, as a field shows it
    (:func:`_json_text`): a string, number or boolean, never ``null`` nor
    any object's key (``{"Beta": "x"}`` holds ``x`` alone), nor what a key
    naming history holds (:func:`_without_history_keys`), nor what an
    object inside an array holds: each such element is a record of its own
    (:func:`_nested_fields`: ``{"records": [{"Ref": "Beta"}]}`` holds no
    ``Beta``), while a list of scalars is its key's value (``{"Tags":
    ["x"]}`` holds ``x``)."""
    if isinstance(value, _Pairs):
        for _key, inner in _without_history_keys(value):
            yield from _json_leaves(inner)
    elif isinstance(value, list):
        for inner in value:
            if not isinstance(inner, _Pairs):
                yield from _json_leaves(inner)
    elif value is not None:
        yield _json_text(value)


def _without_history_keys(pairs: _Pairs, keep: str = "") -> _Pairs:
    """``pairs``, a JSON object's, without any key naming history at any
    depth, value and all, as a history heading on its own line is read
    (:func:`is_history_key`: ``{"Record": {"Name": "Gamma", "Previous Name":
    "Beta"}}`` and ``{"Record": {"Audit log": [{"Name": "Beta"}]}}`` hold no
    ``Beta``), but for one whose label is ``keep`` (:func:`label_key`), a
    field asked for that names history itself (``Previous Balance``)."""
    return _Pairs(
        (k, _history_free(v, keep))
        for k, v in pairs
        if not _drops_as_history(unquoted_label(str(k)), keep, is_history_key)
    )


def _drops_as_history(label: str, keep: str, names: Callable[[str], bool]) -> bool:
    """``label`` names history by ``names`` and is not ``keep``, the field
    asked for (:func:`label_key`): ``Previous Entry`` is dropped though
    ``Previous Balance`` is asked for, ``Previous Balance`` itself never."""
    return names(label) and not (keep and label_key(label) == label_key(keep))


def _history_free(value: object, keep: str = "") -> object:
    """``value``, a JSON value, without any object's key naming history at
    any depth (:func:`_without_history_keys`), but ``keep``."""
    if isinstance(value, _Pairs):
        return _without_history_keys(value, keep)
    if isinstance(value, list):
        return [_history_free(v, keep) for v in value]
    return value


def _nested_fields(value: object, keep: str = "") -> Iterator[tuple[str, str]]:
    """``(key, value)`` of each key of every object ``value``, a JSON
    value, holds below its own keys, at any depth of objects inside
    objects, each value as a field shows it (:func:`_json_text`), a key
    naming history and all it holds never (:func:`_without_history_keys`),
    but ``keep``. Never a key of an array's element: each element is a
    record of its own, its fields never joined to another's nor the
    record around it (``{"records": [{"Ref": "Beta"}, {"Dose": "5"}]}``
    shows no ``Ref`` nor ``Dose``)."""
    if isinstance(value, _Pairs):
        for k, inner in _without_history_keys(value, keep):
            yield str(k), _json_text(inner)
            yield from _nested_fields(inner, keep)


def json_nested_fields(line: str, keep: str = "") -> list[tuple[str, str]] | None:
    """``(key, value)`` of each key nested inside a top-level value of
    ``line`` when all of it is one JSON object (:func:`json_fields` reads
    the top-level ones), at any depth of objects inside objects, never an
    array's element's (:func:`_nested_fields`), a key naming history and
    all it holds never: ``{"Record": {"Name": "Gamma"}}`` shows ``Name``
    ``Gamma``, as a top-level ``Name`` would; else ``None``. ``keep``, a
    field asked for whose own label names history (``Previous Balance``),
    is kept outside any other history key (``{"Entry": {"Previous
    Balance": "9"}}``), as :func:`without_history_fields` keeps it. A
    JSON array alone on its line shows none (:func:`json_fields`)."""
    if _json_array(line) is not None:
        return []
    pairs = _json_pairs(line)
    if pairs is None:
        return None
    return [
        field
        for _k, v in _without_history_keys(pairs, keep)
        for field in _nested_fields(v, keep)
    ]


def _element_fields(
    value: object, keep: str = "", inside: bool = False
) -> Iterator[tuple[str, str]]:
    """``(key, value)`` of each key ``value``, a JSON value, holds inside an
    array's element (``inside``: within one already), at any depth, a key
    naming history and all it holds never, but ``keep``."""
    if isinstance(value, _Pairs):
        for k, inner in _without_history_keys(value, keep):
            if inside:
                yield str(k), _json_text(inner)
            yield from _element_fields(inner, keep, inside)
    elif isinstance(value, list):
        for inner in value:
            yield from _element_fields(inner, keep, True)


def json_element_fields(line: str, keep: str = "") -> list[tuple[str, str]] | None:
    """``(key, value)`` of each key inside an element of an array ``line``
    holds, at any depth, when all of it is one JSON object, a key naming
    history and all it holds never, but ``keep`` (as
    :func:`json_nested_fields`); else ``None``. Each element is a record of
    its own (``{"records": [{"Ref": "Beta"}, {"Dose": "5"}]}``): a field
    there stands against the record's own field of its label showing
    another value, never in for one (:func:`element_fields_against`), and
    so is each of a JSON array alone on its line (``[{"Dose": "9"}]``)."""
    array = _json_array(line)
    if array is not None:
        return list(_element_fields(array, keep))
    pairs = _json_pairs(line)
    if pairs is None:
        return None
    return [
        field
        for _k, v in _without_history_keys(pairs, keep)
        for field in _element_fields(v, keep)
    ]


def element_fields_against(
    fields: list[tuple[str, str]],
    elements: list[tuple[str, str]],
    shown_elsewhere: Collection[str] = (),
) -> list[tuple[str, str]]:
    """``fields``, the record's own, with each of ``elements``, fields of
    an array's elements (:func:`json_element_fields`), whose label one of
    ``fields`` shows too, or one of ``shown_elsewhere`` (the record's own
    reopened control: ``Dose`` showing ``5``), as labels compare
    (:func:`label_key`): such a field may stand against the record's own
    (``Dose: 5`` beside ``{"A": [{"Dose": "50"}]}``, a reopened ``Dose``
    beside ``[{"Dose": "9"}]``), never prove what the record shows alone."""
    shown = {label_key(unquoted_label(lb)) for lb, _v in fields}
    shown |= {label_key(unquoted_label(lb)) for lb in shown_elsewhere}
    return fields + [
        (lb, v) for lb, v in elements if label_key(unquoted_label(lb)) in shown
    ]


def json_field_leaves(line: str) -> list[tuple[str, str, list[str]]] | None:
    """``(key, value, leaves)`` of each top-level key of ``line`` when all of
    it is one JSON object, as :func:`json_fields` reads it, with the scalars
    its value holds at any depth (:func:`_json_leaves`): where a value alone
    may show, never a key (``{"Note": {"Beta": "x"}}`` shows ``x``, no
    ``Beta``), while ``value`` stays whole for comparing one field's value
    with another (``[null]``); else ``None``. A JSON array alone on its
    line shows none, nor any value alone (:func:`json_fields`)."""
    if _json_array(line) is not None:
        return []
    pairs = _json_pairs(line)
    if pairs is None:
        return None
    return [(str(k), _json_text(v), list(_json_leaves(v))) for k, v in pairs]


#: Words a label names a record's identity with (``Ref``, ``Record ID``,
#: ``URN``), as the obligation matcher reads an identity field.
IDENTITY_WORDS = frozenset(
    {"id", "ref", "reference", "record", "key", "code", "number", "uri", "urn", "mrn"}
)


def record_ids(text: str) -> dict[str, frozenset[str]]:
    """Each value ``text``, one record's (:func:`json_records`), shows under
    a label naming a record's identity alone (:data:`IDENTITY_WORDS`:
    ``ID``, ``Record ID``, ``Key``), keyed by where it sits: a field of a
    line by its label as labels compare (:func:`label_key`), its value on
    the line below when its line shows none (``ID:`` then ``A``), as every
    field reader reads one (:func:`value_below`); a JSON key by its path of
    labels from the record (:func:`_json_ids`: ``id`` of ``{"ID": "A"}``,
    ``owner.id`` of ``{"Owner": {"ID": "S"}}``), a scalar alone (never an
    object nor array spelled out). Spaces squashed and case kept; the
    record as it is now (:func:`current_fields`, no history field read).
    Two records showing one such key with no value in common are two
    records (``ID: A`` and ``ID: B``), whatever other key they share
    (:func:`ids_conflict`). An envelope's part of a record
    (:class:`EnvelopePart`) names what that envelope does for the record
    it holds."""
    if isinstance(text, EnvelopePart):
        return dict(text.ids)
    out: dict[str, set[str]] = {}
    rows = split_lines(without_history_fields(current_fields(text)))
    for n, line in enumerate(rows):
        for k, v in _line_ids(line, rows, n):
            out.setdefault(k, set()).add(v)
    return {k: frozenset(v) for k, v in out.items()}


def ids_conflict(
    one: Mapping[str, Collection[str]], other: Mapping[str, Collection[str]]
) -> bool:
    """``one`` and ``other``, record identities (:func:`record_ids`), are two
    records: a key both show holds no value in common (``id`` ``A`` against
    ``B``), whatever other key they share (``owner.id`` ``S``)."""
    return any(k in other and not set(v) & set(other[k]) for k, v in one.items())


def _identity_key(label: str) -> str:
    """``label`` as an identity key compares it (:func:`label_key`), else
    ``""`` when it names no record's identity alone (:data:`IDENTITY_WORDS`)."""
    key = label_key(unquoted_label(label)).strip(" :")
    return key if key and set(key.split()) <= IDENTITY_WORDS else ""


def _line_ids(line: str, rows: Sequence[str] = (), n: int = 0) -> list[tuple[str, str]]:
    """``(key, value)`` of each identity ``line`` shows (:func:`record_ids`):
    a JSON object's by path (:func:`_json_ids`), none of an array's, a
    field's by label, its value on the next non-empty line of ``rows``
    after ``n`` when its line ends with none (``ID:`` then ``A``)."""
    pairs = _json_whole(line)
    if isinstance(pairs, _Pairs):
        return list(_json_ids(pairs))
    if pairs is not None:
        return []
    out = []
    parts = split_fields(line)
    for i, part in enumerate(parts):
        m = field_match(part)
        key = _identity_key(m["label"]) if m is not None else ""
        if not key:
            continue
        value = m["value"]
        if not value.strip() and not quoted_empty(value) and i == len(parts) - 1:
            nxt = next_filled(rows, n + 1)
            span = value_below(nxt) if _json_whole(nxt) is None else None
            value = nxt[span[0] : span[1]] if span else ""
        # One pair of quotes around all of it is no part of it (``ID: "A"``
        # is ``A``, as ``{"ID": "A"}`` shows it): :func:`unquoted_label`.
        value = " ".join(unquoted_label(value).split())
        if value and not quoted_empty(value):
            # A plain line names the record it is on, as a JSON record names
            # its own (:func:`_json_ids`): ``ID: B`` is ``@primary.id``.
            out += [(key, value), (PRIMARY + key, value)]
    return out


def _json_ids(pairs: _Pairs) -> Iterator[tuple[str, str]]:
    """``(path, value)`` of each scalar identity a JSON object, one record's
    (:func:`json_records`), holds, at any depth, a key naming history and
    all it holds never, nor an array's element (each a record of its own):
    its path the labels of the keys down to it from the record
    (:func:`_identity_key` for the last one), always, whatever sits beside
    it (:func:`_json_id_leaves`): ``{"record": {"ID": "A"}}`` holds
    ``record.id`` ``A`` on every screen; an object or array never a value
    (``record`` holds no ``{"ID": "A"}``). The record is the deepest object
    naming an identity down the run of keys each holding the one object
    below it (:func:`_record_chain`): what an object above it names is its
    envelope's, keyed apart (``@envelope.id`` of ``{"ID": "E", "record":
    {"ID": "A"}}``), so an envelope's ``ID`` never stands for the record's,
    nor for a plain line's (``ID: A``), and the record's own identity is
    keyed under one key wherever it sits (:data:`PRIMARY`)."""
    pairs = _without_history_keys(pairs)
    chain = _record_chain(pairs)
    record, path = chain[-1]
    for node, above in chain[:-1]:
        for key, value in _own_ids(node):
            yield f"{ENVELOPE}{above}{key}", value
    yield from _json_id_leaves(record, path)
    for key, value in _own_ids(record):
        yield PRIMARY + key, value


#: What a record's own identity is keyed under, whatever path it sits at
#: (:func:`_json_ids`): ``@primary.id``, no label a screen shows. A plain
#: line names the record it is on so too (:func:`_line_ids`).
PRIMARY = "@primary."

#: What an envelope's identity is keyed under (:func:`_json_ids`): the
#: object above a record (``{"ID": "E", "record": {...}}``) names which
#: envelope, never which record, so no record's identity is compared with it.
ENVELOPE = "@envelope."


class EnvelopePart(str):
    """What an object above a record on its line keeps of its own
    (:meth:`_OneRecord.apart`: ``{"Ref": "Beta"}`` of ``{"Ref": "Beta",
    "a": {"ID": "A"}, "b": {"ID": "B"}}``), one string every record below
    it shares, read as text by every reader, with the identity it names for
    each record it holds (:func:`record_ids`): its envelope's
    (``@envelope.ref``, :func:`_json_ids`), never the record's own, as the
    record's line read whole names it."""

    ids: dict[str, frozenset[str]]

    def __new__(cls, text: str, ids: Mapping[str, frozenset[str]]) -> EnvelopePart:
        out = super().__new__(cls, text)
        out.ids = dict(ids)
        return out


def _record_chain(pairs: _Pairs) -> list[tuple[_Pairs, str]]:
    """Each object down the run of keys of ``pairs``, one record's JSON
    object, each holding the one object below it (``{"a": {...}}``,
    ``{"record": {...}}``), with the path of labels down to it, up to the
    deepest naming an identity of its own (:func:`_own_ids`), the record:
    sibling records (``{"a": {"ID": "A"}}`` and ``{"b": {"ID": "B"}}``,
    each projected alone: :func:`json_records`) are ``A`` and ``B``, an
    envelope beside its record (``{"ID": "E", "a": {"ID": "A"}}``) never
    the record, and a wrapped record (``{"record": {"ID": "A"}}``) is a
    plain line's ``ID: A``. A sub-entity (``{"ID": "A", "Mode": "x",
    "Owner": {"ID": "S"}}``) is a record of its own, read apart before this
    (:func:`_record_paths`). The object itself when none
    below it names one."""
    chain = [(pairs, "")]
    inner = _inner_objects(pairs)
    while len(inner) == 1:
        ((i, node),) = inner
        node_, above = chain[-1]
        down = label_key(unquoted_label(str(node_[i][0]))).strip(" :")
        chain.append((node, f"{above}{down}."))
        inner = _inner_objects(node)
    at = max((n for n, (node, _p) in enumerate(chain) if _own_ids(node)), default=0)
    return chain[: at + 1]


def _own_ids(node: _Pairs) -> list[tuple[str, str]]:
    """``(key, value)`` of each scalar identity ``node``, a JSON object,
    holds itself, none an object below it holds (``ID`` of ``{"ID": "A",
    "Owner": {...}}``)."""
    out = []
    for k, v in node:
        if isinstance(v, (_Pairs, list)) or v is None:
            continue
        key = _identity_key(str(k))
        value = " ".join(_json_text(v).split())
        if key and value:
            out.append((key, value))
    return out


def _sub_entities(node: _Pairs) -> list[int]:
    """The place of each object ``node``, a JSON object naming an identity
    and holding a field of its own, holds that is a record of its own beside
    it, a sub-entity (``Owner`` and ``Team`` of ``{"ID": "A", "Mode":
    "Active", "Owner": {"ID": "S"}, "Team": {"ID": "T"}}``, one of them or
    any number): it names an identity of its own too, under a key naming
    none (``record`` of ``{"ID": "E", "record": {"ID": "A"}}`` holds the
    record an envelope wraps). Neither one's fields are the other's
    (:func:`_project`), however many sub-entities sit beside each other. An
    object holding nothing of its own but what names it (``{"Ref": "Beta",
    "data": {"ID": "A", ...}}``, ``{"ID": "E", "a": {"ID": "A"}, "b":
    {"ID": "B"}}``) is an envelope, no record: what it wraps is the record,
    or each sibling it holds is (:func:`_json_ids`). A child holding one at
    any depth below objects naming none (``Owner`` of ``{"ID": "A", ...,
    "Owner": {"Details": {"ID": "S"}}}``: :func:`_names_below`) is one
    too: no wrapper hides where a record ends."""
    if not _own_ids(node):
        return []
    subs = [
        i
        for i, child in _inner_objects(node)
        if not _identity_key(str(node[i][0])) and _names_below(child)
    ]
    held = set(subs)
    own = any(j not in held and not _own_ids(_Pairs([kv])) for j, kv in enumerate(node))
    return subs if own else []


def _names_below(node: _Pairs) -> bool:
    """``node``, a JSON object, or an object it holds at any depth (never
    under a key naming history: :func:`_inner_objects`), names an identity
    of its own (:func:`_own_ids`): read once for each object, by a stack."""
    todo = [node]
    while todo:
        at = todo.pop()
        if _own_ids(at):
            return True
        todo.extend(v for _i, v in _inner_objects(at))
    return False


def _json_id_leaves(node: _Pairs, path: str) -> list[tuple[str, str]]:
    """:func:`_json_ids` below ``path``, the labels down to ``node``: the
    scalars ``node`` names an identity by, then what each object it holds
    names, under that object's key, one object or many: a key's path is
    the same on every screen, never moved by what sits beside it."""
    out = [(f"{path}{key}", value) for key, value in _own_ids(node)]
    for i, v in _inner_objects(node):
        down = label_key(unquoted_label(str(node[i][0]))).strip(" :")
        out += _json_id_leaves(v, f"{path}{down}.")
    return out


def _inner_objects(pairs: _Pairs) -> list[tuple[int, _Pairs]]:
    """The place and value of each key of ``pairs``, a JSON object's, that
    holds an object, but for one naming history (:func:`is_history_key`)."""
    return [
        (i, v)
        for i, (k, v) in enumerate(pairs)
        if isinstance(v, _Pairs) and not is_history_key(unquoted_label(str(k)))
    ]


def _record_paths(
    pairs: _Pairs, path: tuple[int, ...] = ()
) -> Iterator[tuple[int, ...]]:
    """Where each record ``pairs``, a JSON object's, is or holds sits, by
    the place of each key down to it: the object itself, whatever keys it
    holds, but for one holding two objects or more below its keys, through
    any run of keys each holding the one object below it (``{"response":
    {"data": {"a": {...}, "b": {...}}}}``), none under a key naming
    history: each of those is a record of its own, at any depth
    (``{"Request ID": "R01", "a": {"ID": "A01", ...}, "b": {...}}``), what
    the keys beside them and above them hold every one's, never one
    sibling's fields another's. An array's elements are none (each a record
    no field of which ever proves one: :func:`json_element_fields`). An
    object naming an identity of its own and holding a field of its own,
    with objects naming their own under keys naming no record (``{"ID":
    "A", "Mode": ..., "Owner": {"ID": "S"}, "Team": {"ID": "T"}}``:
    :func:`_sub_entities`, one of them or many), is a record and each of
    those another, each with its own fields alone (:func:`_project`): the
    record a screen names (:func:`on_record`) is read so too."""
    at, node = path, pairs
    inner = _inner_objects(node)
    while True:
        subs = _sub_entities(node)
        if subs:
            yield at
            for i in subs:
                yield from _record_paths(node[i][1], (*at, i))
            return
        if len(inner) != 1:
            break
        # A wrapper of one object (``{"response": {...}}``): the records
        # are wherever the objects below it part.
        ((i, node),) = inner
        at = (*at, i)
        inner = _inner_objects(node)
    if len(inner) < 2:
        yield path
        return
    for i, v in inner:
        yield from _record_paths(v, (*at, i))


def _project(
    pairs: _Pairs,
    keep: set[tuple[int, ...]],
    holds: set[tuple[int, ...]],
    records: Collection[tuple[int, ...]] = (),
    at: tuple[int, ...] = (),
) -> _Pairs:
    """``pairs``, a JSON object's at ``at``, with only the records at
    ``keep`` of those :func:`_record_paths` found, ``holds`` every place
    on the way down to one of them, itself too (:func:`_holding`): each
    object on the way down to a kept one keeps its own scalars and the one
    key on that way, never another record, nor any object that holds one,
    key, scalars and all (``{"a": {"Ref": "Beta", "r": {...}, "s":
    {...}}, "b": {...}}`` keeps no ``Ref`` for ``b``); what holds no record
    (a history key's object) stays. ``keep`` is read as the places on the
    way down to it too, once, so each key is judged by a look-up, never by
    reading every record's place again. A record holding another
    (``records``, every record's place: a sub-entity, :func:`_sub_entities`)
    keeps none of it, and nothing of its own on the way down to it (``ID``
    and ``Mode`` of ``{"ID": "A", "Mode": ..., "Owner": {...}}`` are never
    ``Owner``'s)."""
    return _projected(pairs, keep, _holding(keep), holds, set(records), at)


def _holding(paths: Iterable[tuple[int, ...]]) -> set[tuple[int, ...]]:
    """Every place on the way down to each of ``paths``, each of them too:
    whether a key holds one of them is one look-up."""
    out: set[tuple[int, ...]] = set()
    for path in paths:
        at: tuple[int, ...] = ()
        out.add(at)
        for i in path:
            at = (*at, i)
            out.add(at)
    return out


def _projected(
    pairs: _Pairs,
    keep: set[tuple[int, ...]],
    kept: set[tuple[int, ...]],
    holds: set[tuple[int, ...]],
    records: set[tuple[int, ...]],
    at: tuple[int, ...],
) -> _Pairs:
    """:func:`_project` with ``kept`` every place on the way down to a
    record of ``keep`` (:func:`_holding`)."""
    if at in keep and not any((*at, i) in holds for i in range(len(pairs))):
        return pairs
    # Another record on the way down to a kept one (a sub-entity's parent)
    # keeps nothing of its own: only the key on that way.
    other = at in records and at not in keep
    out = []
    for i, (k, v) in enumerate(pairs):
        if isinstance(v, _Pairs):
            path = (*at, i)
            if path in kept:
                out.append((k, _projected(v, keep, kept, holds, records, path)))
                continue
            if path in holds:
                continue  # another record, or an object holding one
        if not other:
            out.append((k, v))
    return _Pairs(out)


#: Each line holding JSON records, by its place: its object, where each
#: record it holds sits (:func:`_record_paths`) and every place on the way
#: down to one (:func:`_holding`).
_Found = dict[int, tuple[_Pairs, list[tuple[int, ...]], set[tuple[int, ...]]]]


def _records(
    text: str,
) -> tuple[list[str], _Found, list[tuple[int, tuple[int, ...]]], dict[int, list[int]]]:
    """``text``'s lines (:func:`split_lines`), the records each holds by its
    line (:data:`_Found`), every record's place, line and path, in order,
    and the lines each plain record holds below the line it starts on: every
    JSON object on a line of its own is one, whatever keys it holds, or each
    of the sibling objects it holds below its keys (:func:`_record_paths`),
    and so is every plain line naming a record apart from another one does
    (:func:`_plain_heads`: ``ID: A | Ref: Beta``, ``ID: A`` over the lines
    of its block, ``ID:`` then ``A``), JSON or plain, each holding the lines
    after it up to the next record (:func:`_blocks`). Where they sit is read
    once for each object, never again for each record projected out of it
    (:func:`_project`)."""
    rows = split_lines(text)
    found: _Found = {}
    for n, row in enumerate(rows):
        pairs = _json_pairs(row)
        if pairs is not None:
            paths = list(_record_paths(pairs))
            found[n] = (pairs, paths, _holding(paths))
    plain = _plain_heads(rows, found, lambda: _archived(text, rows, found))
    for n in plain:
        found[n] = (_Pairs(), [()], {()})
    found = dict(sorted(found.items()))
    places = [(n, path) for n, (_p, paths, _h) in found.items() for path in paths]
    rows = _without_held_leads(text, rows, plain)
    return rows, found, places, _blocks(rows, found, plain)


def _without_held_leads(text: str, rows: list[str], plain: list[int]) -> list[str]:
    """``rows``, but on each line of ``plain`` (a plain record's), what
    stands before its first field that the record as it is now leaves blank
    (:func:`_now_lines`): the value of a history header or label above, as
    whole reading takes it (``ID: A | Ref: Beta | History:`` then ``Beta |
    ID: B | Mode: Active`` leaves ``Beta`` to ``History:``), each character
    of it :data:`FIELD_BARRIER`, so the record the line starts never shows
    it as its own, and its indent and the ``|`` after it stay put."""
    cuts = {}
    for n in plain:
        row = rows[n]
        spans = _field_spans(row)
        if len(spans) > 1:
            cut = next((a for a, b in spans if field_match(row[a:b])), 0)
            if cut:
                cuts[n] = cut
    if not cuts:
        return rows
    now = _now_lines(text, rows)
    if len(now) != len(rows):
        return rows
    out = list(rows)
    for n, cut in cuts.items():
        # Only the lead is read: a history header later on the line
        # (``| History: | Note: gone``) may leave the rest of it shorter,
        # or none of it, never moving what stands before ``cut``, which
        # the record as it is now keeps in place or leaves blank.
        row, kept = rows[n], now[n][:cut].ljust(cut)
        if kept != row[:cut] and all(k in (c, " ") for c, k in zip(row, kept)):
            lead = (c if c == k else FIELD_BARRIER for c, k in zip(row, kept))
            out[n] = "".join(lead) + row[cut:]
    return out


def _archived(text: str, rows: list[str], found: _Found) -> set[int]:
    """The lines of ``rows`` history holds, read before any plain line is
    taken as a record (:func:`_plain_heads`): a JSON line, or a plain one, a
    heading naming history holds (:func:`_headings`, each such line read as
    a record's line is), and any line the record as it is now leaves blank
    (:func:`current_fields`, :func:`without_history_fields`) when its lines
    stay put, so an identity a history row names (``History:`` then ``
    {"Ref": "Old"}`` or ``  Ref: Old``) never parts a live line from the
    record beside it (``Ref: Beta`` over ``{"ID": "A"}``)."""
    if len(rows) < 2:
        return set()  # one line: no record beside another to part
    # Every line a record's might be, as :func:`_records` marks a plain
    # record's (a heading itself never: it holds the line below it).
    lines: _Found = {
        n: found.get(n) or (_Pairs(), [()], {()})
        for n, row in enumerate(rows)
        if row.strip() and (n in found or not _opens_block(row))
    }
    heads, _owned = _headings(rows, lines)
    history = _LineTest(rows, _heads_history_cut)  # each heading read once
    out = {n for n, ups in heads.items() if any(history(u) for u in ups)}
    now = _now_lines(text, rows)
    if len(now) == len(rows):
        out.update(
            n for n, row in enumerate(rows) if row.strip() and not now[n].strip()
        )
    return out


def _now_lines(text: str, rows: list[str]) -> list[str]:
    """The lines of ``text`` as the record is now (:func:`current_fields`,
    :func:`without_history_fields`), one for each of ``rows`` (its lines)
    when they stay put: a history block's last lines left blank are lines
    still (``History:`` then ``  Ref:`` then ``    Old``), never trimmed as
    a text's last line break is, so each line is read against its own.
    Each reader keeps one line for each line it reads (:func:`split_lines`),
    blank or not, so only blank last lines are ever fewer."""
    now = split_lines(without_history_fields(current_fields(text)))
    return now + [""] * (len(rows) - len(now))


def _plain_heads(
    rows: list[str],
    found: _Found,
    archived: Callable[[], Collection[int]] = lambda: (),
) -> list[int]:
    """The plain lines of ``rows`` that start a record of their own, as a
    JSON object on its line is one: each naming an identity
    (:func:`_line_ids`: ``ID: A | Ref: Beta | Mode: Active``, ``ID: A``
    alone, ``ID:`` with ``A`` on the line below) that names a record apart
    from one another line names, plain or JSON (:func:`ids_conflict`: ``ID:
    A`` beside ``ID: B``, or beside ``{"ID": "B"}``); none when no two do,
    so the lines of one record stay that record's whole, and a line every
    record shares (``Ref: Beta`` over rows of ``Ref`` ``Beta`` or none) is
    every one's. A line indented past the record open above it names a field
    of that record, never a record of its own, unless it names that record
    apart (:func:`_outer_heads`: ``  Key: X`` under ``ID: A`` is ``A``'s).
    A line history holds (``archived``, read when a plain line names an
    identity: :func:`_archived`) names none."""
    plain: dict[int, dict[str, set[str]]] = {}
    for n, row in enumerate(rows):
        if n in found or _json_whole(row) is not None:
            continue
        mine: dict[str, set[str]] = {}
        for k, v in _line_ids(without_history_fields(current_fields(row)), rows, n):
            mine.setdefault(k, set()).add(v)
        if mine:
            plain[n] = mine
    if not plain:
        return []
    past = archived()
    plain = {n: ids for n, ids in plain.items() if n not in past}
    if not plain:
        return []
    entries: list[tuple[int, dict[str, set[str]]]] = list(plain.items())
    whole: dict[int, dict[str, set[str]]] = {}  # each line of one JSON record
    for n, (pairs, paths, holds) in found.items():
        if n in past:
            continue
        # A sub-entity's identity (``Owner``'s ``"Ref": "Old"``) is its own,
        # read apart before any plain line is weighed against its line: it
        # never parts ``Ref: Beta`` from the record holding it.
        every = {(n, p) for p in paths}
        paths = [p for p in paths if not _below_another((n, p), every)]
        for path in paths:
            node = pairs
            for i in path:
                node = node[i][1]
            # Its own, never a sub-entity's it holds (:func:`_record_paths`).
            node = _Pairs(
                (k, v)
                for i, (k, v) in enumerate(node)
                if not (isinstance(v, _Pairs) and (*path, i) in holds)
            )
            ids: dict[str, set[str]] = {}
            for k, v in _json_ids(node):
                ids.setdefault(k, set()).add(v)
            if ids:
                entries.append((-1, ids))
            if len(paths) == 1:
                whole[n] = ids
    heads = {n for n in _apart(entries) if n >= 0}
    return _outer_heads(rows, heads, set(found), whole, plain)


def _outer_heads(
    rows: list[str],
    heads: set[int],
    objects: Collection[int],
    whole: Mapping[int, dict[str, set[str]]],
    plain: Mapping[int, dict[str, set[str]]],
) -> list[int]:
    """Each of ``heads``, plain lines naming records apart
    (:func:`_plain_heads`), but for one indented past a record open above
    it, a head or a JSON object of one record (``whole``, its identity by
    line), that it names nothing apart from (``plain``, a plain line's
    identity by line: ``ID: A`` then ``  Key: X``), blank lines between
    them or not: a field of that record. A line back at that record's
    indent or out ends it; one naming it apart (``ID: A`` then ``  ID: B``) is a record
    of its own, as one at its indent is, and so is every JSON object on a
    line of its own (``objects``)."""
    out: list[int] = []
    # The indent of the record open above and every identity it names.
    open_: tuple[int, dict[str, set[str]]] | None = None
    for n, row in enumerate(rows):
        if not row.strip():
            # The next line's indent says whether the record goes on past
            # it (``{"ID": "A"}``, a blank line, ``  Key: X``), as a JSON
            # record's block does (:func:`_indented_below`).
            continue
        m = _INDENTED.match(row)
        assert m is not None  # it matches any line, empty or not
        indent = len(m.group(1).expandtabs())
        mine = plain.get(n) or whole.get(n) or {}
        if (
            open_ is not None
            and n not in objects
            and indent > open_[0]
            and not ids_conflict(mine, open_[1])
        ):
            for k, v in mine.items():
                open_[1].setdefault(k, set()).update(v)
            continue  # a field of the record open above
        open_ = None
        if n in heads:
            out.append(n)
        if n in heads or n in whole:
            open_ = (indent, {k: set(v) for k, v in mine.items()})
    return out


def _apart(entries: list[tuple[int, dict[str, set[str]]]]) -> set[int]:
    """The place of each of ``entries`` (a line's, and its identity) that
    names a record apart from another one (:func:`ids_conflict`): under one
    key their values part. Each entry's values read once by key, one of one
    value against the others of one value by a look-up (``ID: A`` then
    ``ID: B``), so many rows are read in time linear in them."""
    by_key: dict[str, list[tuple[int, set[str]]]] = {}
    for at, (_n, ids) in enumerate(entries):
        for k, v in ids.items():
            by_key.setdefault(k, []).append((at, v))
    out: set[int] = set()
    for groups in by_key.values():
        singles = {next(iter(v)) for _at, v in groups if len(v) == 1}
        many = [(at, v) for at, v in groups if len(v) > 1]
        for at, v in groups:
            if len(v) == 1:
                (one,) = v
                hit = len(singles) > 1 or any(one not in m for _a, m in many)
            else:
                hit = any(x not in v for x in singles) or any(
                    a != at and not v & m for a, m in many
                )
            if hit:
                out.add(entries[at][0])
    return out


def _blocks(
    rows: list[str], found: _Found, plain: Collection[int]
) -> dict[int, list[int]]:
    """The lines each record of ``found`` holds below the line it starts on:
    a plain one's (at ``plain``: :func:`_plain_heads`) every line after it
    up to the next record's, a JSON line's the lines below it indented past
    it (:func:`_indented_below`), every sibling record's on it alike, but
    for a heading over the next record (:func:`_headings`), so ``Mode:
    Active`` under ``ID: A``, or ``  Mode: Active`` under ``{"ID": "A"}``
    (a blank line between them or not) or under ``{"a": {...}, "b":
    {...}}``, is those records' alone, never shared with ``C`` below them,
    and ``A`` under ``ID:`` is the line it names. A record history holds
    nested deeper in the block (:func:`_live_ends`: ``  History:`` then ``
    {"ID": "Y"}`` under ``ID: A`` or ``{"ID": "A"}``) never ends it: the
    lines after it are the block's still (``  Mode: Active`` is ``A``'s,
    never left to ``B`` below as no record's), while that record's line and
    what history holds with it (:func:`_history_held`) are never its."""
    starts = sorted(found)
    plain = set(plain)  # a look-up for each record, never a scan of them all
    heads, owned = _headings(rows, found)
    over = {up for ups in heads.values() for up in ups}
    past = _history_held(rows, heads, owned)
    out: dict[int, list[int]] = {}
    for n, end in zip(starts, _live_ends(rows, starts, past)):
        if n in plain:
            mine = [m for m in range(n + 1, end) if rows[m].strip()]
        else:
            mine = _indented_below(rows, n, end)
        mine = [m for m in mine if m not in over and m not in found and m not in past]
        if mine:
            out[n] = mine
    return out


def _history_held(
    rows: list[str],
    heads: Mapping[int, list[int]],
    owned: Mapping[int, list[int]],
) -> set[int]:
    """The lines of ``rows`` a heading naming history holds with a record
    (:func:`_headings`: the record's line under it, ``heads``, and each
    other line in its block, ``owned``): an archived record and what history
    holds beside it, read once for each heading."""
    history = _LineTest(rows, _heads_history_cut)
    return {
        n
        for held in (heads, owned)
        for n, ups in held.items()
        if any(history(u) for u in ups)
    }


def _live_ends(rows: list[str], starts: list[int], past: Collection[int]) -> list[int]:
    """Where the block of each record line of ``starts`` (in order) may run
    to (:func:`_blocks`): the next record's line, but for one history holds
    (``past``) nested deeper than it or at its indent (``  History:`` then
    ``    {"ID": "Y"}``, or ``History:`` then ``{"ID": "Y"}``, under ``ID:
    A``, or ``{"ID": "Y"}`` under ``ID: A | History:``), which never ends
    it. Read from the last up,
    each archived line kept while one shallower is asked: linear in them."""
    ends = [len(rows)] * len(starts)
    live = len(rows)  # the next record's line history holds none of
    # The archived lines below the one read, each shallower than the one
    # above it in the stack, the nearest last.
    deeper: list[tuple[int, int]] = []
    for i in range(len(starts) - 1, -1, -1):
        n = starts[i]
        indent = _line_place(rows[n])[0]
        while deeper and deeper[-1][0] >= indent:
            deeper.pop()
        ends[i] = min(live, deeper[-1][1]) if deeper else live
        if n in past:
            deeper.append((indent, n))
        else:
            live, deeper = n, []
    return ends


def _indented_below(rows: list[str], n: int, end: int) -> list[int]:
    """The non-empty lines of ``rows`` below line ``n`` and before ``end``
    indented past it, blank lines among them or not, up to one back at its
    indent or out: what a JSON object's line holds below it as its own
    (``  Mode: Active`` under ``{"ID": "A"}``, a blank line between them or
    not), never left to every record's text as what none holds."""

    def indent(row: str) -> int:
        m = _INDENTED.match(row)
        assert m is not None  # it matches any line, empty or not
        return len(m.group(1).expandtabs())

    top = indent(rows[n])
    out = []
    for m in range(n + 1, end):
        if not rows[m].strip():
            continue
        if indent(rows[m]) <= top:
            break
        out.append(m)
    return out


def _record_row(
    row: str,
    pairs: _Pairs,
    paths: list[tuple[int, ...]],
    holds: set[tuple[int, ...]],
    keep: set[tuple[int, ...]],
) -> str:
    """``row``, a line holding the records at ``paths`` (every place on the
    way down to one ``holds``), with only those at ``keep``
    (:func:`_project`): blank with none, as it is with all, at its own
    indent (:func:`_lead`)."""
    if not keep:
        return ""
    if len(keep) == len(paths):
        return row
    return _lead(row) + _json_line(_project(pairs, keep, holds, paths))


def _lead(row: str) -> str:
    """The space ``row`` starts with: a record read apart from its line
    (:func:`_record_row`, :meth:`_OneRecord.line`) stays where it was, so a
    row a history block holds (``History:`` then ``  {"ID": "A", ...,
    "Owner": {...}}``) stays history, never brought out to the record's
    current lines."""
    return row[: _LEAD_SPACE.match(row).end()]  # type: ignore[union-attr]


#: The space a line starts with, as :meth:`str.lstrip` strips it (``\s`` is
#: what :meth:`str.isspace` reads): read to its end alone, never the rest.
_LEAD_SPACE = re.compile(r"\s*")


class _OneRecord:
    """A line's JSON object (:func:`_json_pairs`) as each record it holds
    reads alone (:func:`_project` with that one kept), ``holds`` every
    place on the way down to one (:func:`_holding`): what each object on
    the way down keeps (its own scalars, and what holds no record) is read
    once for that object, never again for each record below it, so a line
    of many sibling records projects each by its own path alone
    (``{"r0": {...}, ..., "r3999": {...}}``), never by every sibling."""

    def __init__(
        self,
        pairs: _Pairs,
        holds: set[tuple[int, ...]],
        records: Collection[tuple[int, ...]] = (),
    ) -> None:
        self.pairs = pairs
        self.holds = holds
        # Every record's place: one on the way down to another (a
        # sub-entity's parent) keeps nothing of its own there.
        self.records = set(records)
        self.kept: dict[tuple[int, ...], tuple[list[int], list[str]]] = {}
        self.own: dict[tuple[int, ...], str | None] = {}
        # What each object keeps of its own, its identity named as the
        # record's (:meth:`apart`): read once.
        self.as_record: dict[tuple[int, ...], EnvelopePart] = {}

    def line(self, path: tuple[int, ...]) -> str:
        """The line with only the record at ``path``, as :func:`_project`
        writes it."""
        down: list[tuple[tuple[int, ...], _Pairs, int]] = []
        at: tuple[int, ...] = ()
        node = self.pairs
        for i in path:
            down.append((at, node, i))
            at, node = (*at, i), node[i][1]
        shown = _json_text(node)
        if any((*path, i) in self.holds for i in range(len(node))):
            # A record holding another (a sub-entity) keeps none of it.
            shown = "{" + ", ".join(self._kept(path, node)[1]) + "}"
        for at, node, i in reversed(down):
            places, parts = self._kept(at, node)
            if at in self.records:
                # Another record on the way (a sub-entity's parent): none of
                # its own (:func:`_project`).
                places, parts = [], []
            k = bisect.bisect_left(places, i)
            mine = f"{json.dumps(node[i][0])}: {shown}"
            shown = "{" + ", ".join([*parts[:k], mine, *parts[k:]]) + "}"
        return shown

    def apart(self, path: tuple[int, ...]) -> tuple[str, list[str]] | None:
        """The line with only the record at ``path`` and none of what each
        object on the way down keeps of its own (:meth:`_kept`), and what
        each keeps, each one object of the keys down to it (``{"Notice":
        ...}``, ``{"g": {"Note": ...}}``), the same string for every record
        below it (:class:`EnvelopePart`, an identity it names its
        envelope's: ``{"ID": "E", "Ref": ...}``): a line of many sibling
        records beside a long field shares that field once, never copied
        into each record's line. ``None`` when the parts would not read as
        the line does (:func:`_json_ids`): a key on the way naming history,
        an object on the way keeping another object beside the one below
        it, a record holding an identity below it, or one naming none of
        its own that holds one deeper in it."""
        down: list[tuple[tuple[int, ...], _Pairs, int]] = []
        at: tuple[int, ...] = ()
        node = self.pairs
        for i in path:
            if is_history_key(unquoted_label(str(node[i][0]))):
                return None
            down.append((at, node, i))
            at, node = (*at, i), node[i][1]
        shown = _json_text(node)
        record = node
        if any((*path, i) in self.holds for i in range(len(node))):
            places, parts = self._kept(path, node)
            shown = "{" + ", ".join(parts) + "}"
            record = _Pairs(node[i] for i in places)
        record = _without_history_keys(record)
        if len(_record_chain(record)) != 1:
            return None
        # Whether the record's identity is found yet, walking up: a record
        # naming none of its own (``{"Mode": ...}``) and holding none below
        # it is the deepest object above it naming one, whose identity is
        # then the record's own (:func:`_json_ids`), shared as such
        # (:attr:`as_record`), never copied into each record's line.
        named = bool(_own_ids(record))
        if not named and _json_id_leaves(record, ""):
            return None
        fields: list[str] = []
        for at, node, i in reversed(down):
            shown = "{" + f"{json.dumps(node[i][0])}: {shown}" + "}"
            if at in self.records:
                continue  # a sub-entity's parent: none of its own
            own = self._own(at, node)
            if own is None:
                return None
            if isinstance(own, EnvelopePart) and own.ids and not named:
                own, named = self.as_record[at], True
            if own:
                fields.append(own)
        return shown, fields

    def _own(self, at: tuple[int, ...], node: _Pairs) -> str | None:
        """What the object at ``at`` keeps of its own (:meth:`_kept`), as
        one object of the keys down to it (:class:`EnvelopePart`, with the
        identity it names as its envelope's), ``""`` when nothing, ``None``
        when it keeps an object (:func:`_inner_objects`), which parts the
        run of keys down to the record: read once."""
        if at in self.own:
            return self.own[at]
        places, parts = self._kept(at, node)
        out: str | None = ""
        kept = _Pairs(node[i] for i in places)
        if _inner_objects(kept):
            out = None
        elif parts:
            out = "{" + ", ".join(parts) + "}"
            keys = self.pairs
            wrap = []
            above = ""
            for i in at:
                wrap.append(json.dumps(keys[i][0]))
                down = label_key(unquoted_label(str(keys[i][0]))).strip(" :")
                above = f"{above}{down}."
                keys = keys[i][1]
            for key in reversed(wrap):
                out = "{" + f"{key}: {out}" + "}"
            ids: dict[str, set[str]] = {}
            mine: dict[str, set[str]] = {}
            for key, value in _own_ids(_without_history_keys(kept)):
                ids.setdefault(f"{ENVELOPE}{above}{key}", set()).add(value)
                # As the record (:func:`_json_ids`): by its path, and its own.
                mine.setdefault(f"{above}{key}", set()).add(value)
                mine.setdefault(f"{PRIMARY}{key}", set()).add(value)
            self.as_record[at] = EnvelopePart(
                out, {k: frozenset(v) for k, v in mine.items()}
            )
            out = EnvelopePart(out, {k: frozenset(v) for k, v in ids.items()})
        self.own[at] = out
        return out

    def _kept(self, at: tuple[int, ...], node: _Pairs) -> tuple[list[int], list[str]]:
        """The place and JSON of each key of ``node``, the object at ``at``,
        that holds no record nor any object holding one: read once."""
        if at not in self.kept:
            places, parts = [], []
            for i, (k, v) in enumerate(node):
                if isinstance(v, _Pairs) and (*at, i) in self.holds:
                    continue
                places.append(i)
                parts.append(f"{json.dumps(k)}: {_json_value(v)}")
            self.kept[at] = (places, parts)
        return self.kept[at]


def _heads_below(line: str) -> bool:
    """``line`` is a heading alone on its line that takes the next non-empty
    line as what it holds: a label with no value (``Notes:``, ``Audit
    log:``, ``Zone<tab>``) or a bare one naming history (``History``,
    :func:`_history_heading`), never a JSON object or array."""
    if (
        not line.strip()
        or len(_field_spans(line)) != 1
        or _json_whole(line) is not None
    ):
        return False
    m = field_match(line)
    return _history_heading(line) if m is None else not m["value"].strip()


def _line_place(row: str) -> tuple[int, bool]:
    """Where ``row`` sits in the blocks of the headings above it: its indent
    and whether it is a list item (``- Mode:``, ``1. Mode:``)."""
    m = _INDENTED.match(row)
    assert m is not None  # it matches any line, empty or not
    return len(m.group(1).expandtabs()), bool(m.group(2))


def _nests(outer: tuple[int, bool], inner: tuple[int, bool]) -> bool:
    """A line placed at ``inner`` (:func:`_line_place`) sits in the block of
    a heading placed at ``outer``, as :func:`current_fields` reads one:
    indented past it, or listed at its indent below one that is no list
    item itself (``History:`` then ``- Audit log:`` then ``- Mode:``, each
    item ``History``'s, never one item's under the other)."""
    return inner[0] > outer[0] or (inner[1] and inner[0] == outer[0] and not outer[1])


def _headings(
    rows: list[str], found: _Found
) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """The headings (:func:`_takes_next`: a line ending in a label shown
    with no value, ``Notes:`` or ``Note: x | Ref:``) that hold each line of
    ``found``, by its place: those right above it, blank lines between them or not
    (``History`` then ``{"Dose": "9"}``, ``Audit log:`` then ``History:``
    then it), and every heading whose block it is in, as
    :func:`current_fields` reads one: each line indented past the heading,
    or listed at its indent below one that is no list item itself, across
    blank lines, up to a line that is neither, so every row of ``History``
    then ``  {"ID": "Old1"}`` then ``  {"ID": "Old2", ...}`` is its, not
    the first alone, nested blocks each their own heading's and every
    heading's around it, with the headings stacked right above each, but
    for a history heading alone whose block holds nothing (``History:``
    stacked many times): held by the first record the heading below it
    holds alone, never copied into each, as it only ever goes with that
    heading. A line opens a block as :func:`current_fields` reads one
    (:func:`_opens_block`: ``History: | Note: archived`` as ``History:``
    alone). A record's line gone takes them with it, but for one another kept line
    is held by too (:func:`_alone`), none left to take the line after it
    as what it holds. With them, by its place, each other line in the
    block of a heading holding a record, the headings whose blocks it is in
    and that hold one (``History`` for ``  Mode: Active`` beside ``
    {"ID": "Old"}``): such a line is what those headings hold, gone with
    them (:func:`_owned_lines`)."""
    out: dict[int, list[int]] = {}
    inside: dict[int, list[int]] = {}
    # Each heading whose block is open: its indent, whether it is listed,
    # its line, and the headings stacked right above it (``run[:k]``).
    open_: list[tuple[int, bool, int, list[int], int]] = []
    run: list[int] = []  # the headings right above the line read, in order
    # A history heading alone whose block holds nothing, stacked right above
    # the next heading (``History:`` stacked many times): held by the first
    # record that heading holds alone, by that heading's line, never copied
    # into every record below. Such a heading only ever goes with the one it
    # is stacked over, and one gone beside it kept holds nothing that reads.
    spare: dict[int, list[int]] = {}
    history = _LineTest(rows, _heads_history_cut)
    for n, row in enumerate(rows):
        if not row.strip():
            continue
        indent, listed = _line_place(row)
        while open_ and not _nests(open_[-1][:2], (indent, listed)):
            open_.pop()
        if n in found:
            up = run[-1] if run else -1
            if up >= 0 and not _value_line(row) and history(up):
                # A record right below a line heading history, alone
                # (``History:``) or inline, a record's (``ID: A | History: |
                # Note: x``) or one with fields before its header (``ID: A |
                # Mode: Active | History:`` read as no record), that starts a
                # field of its own (``ID: B``) is no value of that header
                # (:func:`without_history_fields`): a record of its own.
                run = []
            mine = dict.fromkeys(reversed(run))
            for _i, _l, up, stacked, k in open_:
                mine.update(dict.fromkeys([up, *reversed(stacked[:k])]))
            for up in [up for up in mine if up in spare]:
                mine.update(dict.fromkeys(spare.pop(up)))
            if mine:
                out[n] = list(mine)
            run = []
            if history(n):
                # A record's line heading history inline (``ID: A |
                # History: | Note: x``) holds its block as one alone does,
                # and the line right below it at its indent too (``{"ID":
                # "Y"}``), as :func:`current_fields` reads it.
                open_.append((indent, listed, n, [], 0))
                run = [n]
            continue
        if open_:
            inside[n] = [up for _i, _l, up, _s, _k in open_]
        if _opens_block(row):
            # Each history heading right above whose block closes here holds
            # nothing of its own, however many are stacked (``Note: x |
            # History:`` then ``History:`` then this): stacked over this one
            # alone when this heads history too, held by the first record it
            # holds alone, never copied into each, else it holds nothing
            # (``History:`` or ``Note: x | History:`` over ``Details:``,
            # ``Note: x`` a field of the text, never history over the rows
            # ``Details:`` holds).
            closed: list[int] = []  # nearest first
            while (
                run
                and history(run[-1])
                and not _nests(_line_place(rows[run[-1]]), (indent, listed))
            ):
                closed.append(run.pop())
            # In order, the farthest heading's spare list grown in place, so
            # a chain of stacked headings (``Note: x | History:`` stacked
            # many times) appends each once, never copied at each heading.
            stack: list[int] = []
            for up in reversed(closed):
                held_up = spare.pop(up, None)
                if held_up is None:
                    stack.append(up)
                elif not stack:
                    stack = held_up
                    stack.append(up)
                else:
                    stack.extend(held_up)
                    stack.append(up)
            if stack and history(n):
                spare[n] = stack
            open_.append((indent, listed, n, run, len(run)))
            run.append(n)
        else:
            run = []
    holding = {up for ups in out.values() for up in ups}
    owned = {
        n: mine
        for n, ups in inside.items()
        if n not in holding
        for mine in [[up for up in ups if up in holding]]
        if mine
    }
    return out, owned


def _value_line(row: str) -> bool:
    """``row``, the next line under a label shown with no value, is that
    label's value alone as :func:`without_history_fields` reads one: a JSON
    object or array whole, else its first field when that is no field
    itself (:func:`value_below`) and no field after it is one either
    (``2025 | ID: B | Zone: Copper7`` starts a record of its own, ``ID``)."""
    if _json_whole(row) is not None:
        return True
    if value_below(row) is None:
        return False
    return not any(field_match(part) for part in split_fields(row)[1:])


def _alone(
    rows: list[str],
    found: _Found,
    keep: set[tuple[int, tuple[int, ...]]],
    blocks: Mapping[int, list[int]],
) -> str:
    """``rows`` joined again with only the records of ``found`` whose place
    ``keep`` holds: every other JSON object on a line of its own gone,
    line and all, with each heading holding it (:func:`_headings`) that
    holds no kept one, and every other sibling object on a kept one gone,
    with all it holds (:func:`_project`); what no record holds (text
    around them, the keys beside and above sibling objects) stays."""
    out = list(rows)
    heads, owned = _held(rows, found, blocks)
    before = _before_history(rows, found, heads)
    held: set[int] = set()
    gone: set[int] = set()
    lines: set[int] = set()  # the lines a record kept is on
    for n, (pairs, paths, holds) in found.items():
        mine = {p for p in paths if (n, p) in keep}
        out[n] = _record_row(rows[n], pairs, paths, holds, mine)
        (held if mine else gone).update(heads.get(n, []))
        if mine:
            lines.add(n)
        for m in blocks.get(n, ()) if not mine else ():
            out[m] = ""  # the lines a plain record gone holds go with it
    tops = _history_tops(rows, heads) if gone - held else set()
    owners: dict[int, int] | None = None
    for up in gone - held - set(found):
        # A record's own line goes or stays with it (``ID: A | History:``).
        # The fields before an inline history header stay, the line's own
        # (:func:`_before_history`), but for those of a record gone, and so
        # does a label left with no value before it, in place, closed by
        # :data:`FIELD_BARRIER` (``Mode: \x00`` of ``Mode: | History:``),
        # never the line gone with the block, so no value below (``Active``)
        # ever stands in for it on the record kept.
        line = _history_cut(rows[up]) if up in tops else None
        kept = "" if line is None else _live_prefix(line, "", True)
        if kept and up in before:
            owner = before[up][1]
        elif kept:
            owners = _owners(rows, found, heads) if owners is None else owners
            owner = owners.get(up)
        out[up] = kept if kept and (owner is None or owner in lines) else ""
    for n, ups in owned.items():
        if not held.issuperset(ups):
            out[n] = ""  # what a heading gone held goes with it
    return "\n".join(out)


def json_records(text: str) -> list[str]:
    """``text`` as each JSON record it holds reads alone (:func:`_records`:
    every JSON object on a line of its own, or each sibling object one holds
    below its keys), the others gone (:func:`_alone`), each with the
    headings holding it (:func:`_headings`: ``History`` then ``{"Dose":
    "9"}`` never left to take the next record as what it holds), so a value
    of one never stands in for another's: ``{"ID": "A01", "Dose": "5"}``
    then ``{"ID": "B02", "Mode": "Ready"}`` reads as two texts, each with
    one write; ``[text]`` when it holds fewer than two. The lines no record
    holds are read once, every record's text that and its own line alone,
    as long to read as the text is for each record. A sub-entity
    (:func:`_sub_entities`) is a record of its own."""
    rows, found, places, blocks = _records(text)
    if len(places) < 2:
        return [text]
    shared, owns = _record_lines(rows, found, places, blocks)
    return [_joined(rows, shared, own) for own in owns]


def _record_lines(
    rows: list[str],
    found: _Found,
    places: list[tuple[int, tuple[int, ...]]],
    blocks: Mapping[int, list[int]],
) -> tuple[list[int], list[dict[int, str]]]:
    """The lines every record of ``found`` (at ``places``) keeps, by place,
    and what each keeps of its own, by place (:func:`json_records`): the
    shared lines read once."""
    shared = _shared_lines(rows, found, blocks)
    heads, owned = _held(rows, found, blocks)
    below = _owned_lines(owned)
    before = _before_history(rows, found, heads)
    out = []
    alone: dict[int, _OneRecord] = {}
    leads: dict[int, str] = {}
    for n, path in places:
        pairs, paths, holds = found[n]
        if len(paths) == 1:
            own = {n: rows[n]}
        else:
            one = alone.get(n) or alone.setdefault(n, _OneRecord(pairs, holds, paths))
            if n not in leads:
                leads[n] = _lead(rows[n])  # read once for every record on it
            own = {n: leads[n] + one.line(path)}
        own.update((m, rows[m]) for m in blocks.get(n, ()))
        ups = heads.get(n, [])
        own.update((up, rows[up]) for up in ups)
        mine = set(ups)
        own.update(
            (k, rows[k])
            for up in ups
            for k in below.get(up, ())
            if mine.issuperset(owned[k])
        )
        own.update(
            (u, t)
            for u, (t, owner) in before.items()
            if u not in own and owner in (None, n)
        )
        out.append(own)
    return shared, out


def _before_history(
    rows: list[str], found: _Found, heads: Mapping[int, list[int]]
) -> dict[int, tuple[str, int | None]]:
    """The fields before the history header of each line that heads history
    inline (``Previous Balance: 5`` of ``Previous Balance: 5 | History:``:
    :func:`_heads_history`) and that no other heading holds, by place, as
    :func:`_live_prefix` keeps them, with the record whose block the line
    sits in (:func:`_owners`), ``None`` for none: the line's own, so the
    records of that block read them alone (``  Mode: Active | History:``
    under ``{"ID": "A"}`` is ``A``'s, never ``B``'s below the block), and
    every record reads those no record holds, those below the block too, as
    the whole text shows them, while the rows it holds are history."""
    owners: dict[int, int] | None = None
    out: dict[int, tuple[str, int | None]] = {}
    for u in sorted(_history_tops(rows, heads)):
        if u in found:
            continue  # a record's own line is its own (``ID: A | History:``)
        line = _history_cut(rows[u])
        text = "" if line is None else _live_prefix(line)
        if text.strip():
            if owners is None:
                owners = _owners(rows, found, heads)  # read once, for every line
            out[u] = (text, owners.get(u))
    return out


def _history_tops(rows: list[str], heads: Mapping[int, list[int]]) -> set[int]:
    """Each heading naming history (:func:`_heads_history_cut`) over a record
    of ``heads`` that sits in the block of no other heading naming history
    (:func:`_nests`, as :func:`current_fields` reads a block), past any
    ordinary heading holding it (``Details:`` over ``  Mode: Active |
    History:``): every one stacked at its own indent heads history of its
    own, its fields before the header current (``History:`` then ``Mode: |
    History:``, ``  History:`` then ``  Mode: Active | History:``), never
    only the first, while one inside another's block (``History:`` over ``
    Mode: Active | History:``, or ``- Mode: ...`` listed under it) is
    history whole, none below it ever current. One pass over the lines,
    each heading read once however many records it is over."""
    ups = {u for us in heads.values() for u in us}
    top: set[int] = set()
    # Each heading whose block is open: its place, and whether history holds
    # it (it names history, or one whose block it sits in does).
    open_: list[tuple[tuple[int, bool], bool]] = []
    for n, row in enumerate(rows) if ups else ():
        if not row.strip():
            continue
        at = _line_place(row)
        while open_ and not _nests(open_[-1][0], at):
            open_.pop()
        if not _opens_block(row):
            continue
        inside = bool(open_) and open_[-1][1]
        history = _heads_history_cut(row)
        if history and n in ups and not inside:
            top.add(n)
        open_.append((at, inside or history))
    return top


def _owners(
    rows: list[str],
    found: _Found,
    heads: Mapping[int, list[int]] | None = None,
) -> dict[int, int]:
    """The record of ``found`` whose block each other line of ``rows`` sits
    in, by place, as :func:`_blocks` reads one but for the headings it
    leaves out: a plain record's every line up to the next record, a JSON
    line's every one indented past it (:func:`_indented_below`), past any
    record nested deeper in its block and what that holds (``  History:``
    then ``    {"ID": "Y"}`` under ``{"ID": "A"}`` or ``ID: A | Ref:
    Beta``, then ``  Mode: Active | History:``, is ``A``'s still, never left
    to ``B`` below as no record's): a record history holds (``heads``, the
    headings over each: :func:`_headings`) nested deeper than a plain
    record or at its indent (``{"ID": "Y"}`` under ``ID: A | History:``)
    never ends it. Read in one pass however many lines ask."""
    if heads is None:
        heads = _headings(rows, found)[0]
    history = _LineTest(rows, _heads_history_cut)
    out: dict[int, int] = {}
    # Each JSON record whose block is open: its indent and its line.
    open_: list[tuple[int, int]] = []
    # A plain record holding every line to the next, and its indent.
    plain: tuple[int, int] | None = None
    for n, row in enumerate(rows):
        if not row.strip():
            continue
        indent = _line_place(row)[0]
        while open_ and indent <= open_[-1][0]:
            open_.pop()
        if n in found:
            pairs, paths, _holds = found[n]
            if (
                plain is not None
                and indent >= plain[1]
                and any(history(u) for u in heads.get(n, ()))
            ):
                pass  # archived in the plain record's block: it goes on
            elif not pairs and paths == [()] and _json_pairs(row) is None:
                plain, open_ = (n, indent), []
            else:
                plain = None
                open_.append((indent, n))
        elif plain is not None:
            out[n] = plain[0]
        elif open_:
            out[n] = open_[-1][1]
    return out


def _live_prefix(line: str, keep: str = "", in_place: bool = False) -> str:
    """The fields of ``line`` before its first history header
    (:func:`history_header`: ``Mode: Active`` of ``Mode: Active |
    History:``), ``line`` when it holds none, the header and what it holds
    gone: no label shown with no value (:func:`_takes_next`: ``Mode:`` of
    ``Mode: | History:``) is ever left ending the line, to take a line after
    the block as its value (``Mode: | History:`` then ``Audit log:`` and its
    block then ``Active``). Left ``in_place``, on its own line, such a label
    is shown with no value still, the header's place closed by
    :data:`FIELD_BARRIER` (``Mode: \x00``), as the line shows it, so a
    write there is never proved by a value standing alone below; read
    apart from its line (:func:`_before_history`), it is left out, the
    fields before it kept (``Mode: Active`` of ``Mode: Active | Note: |
    History:``): ``""`` when no other field is left."""
    spans = _field_spans(line)
    cut = next(
        (i for i, (a, b) in enumerate(spans) if history_header(line[a:b], keep)),
        len(spans),
    )
    end = cut
    while end and _takes_next(line[spans[end - 1][0] : spans[end - 1][1]]):
        end -= 1
    if in_place and end < cut:
        head = _trimmed(line[: spans[cut - 1][1]])
        return head + ("" if head.endswith("\t") else " ") + FIELD_BARRIER
    return line[: spans[end - 1][1]] if end else ""


def _shared_lines(
    rows: list[str], found: _Found, blocks: Mapping[int, list[int]]
) -> list[int]:
    """The lines every record of ``found`` keeps (:func:`_record_lines`),
    read once: what no record, no heading holding one, nor what such a
    heading holds is, a blank line none (a run of left-out lines is one:
    :func:`_joined`), nor a divider (``---``, ``* * *``: :func:`_divider`),
    which holds no field and parts the rows beside it, read as the blank
    line it stands for."""
    heads, owned = _held(rows, found, blocks)
    gone = set(found) | {up for ups in heads.values() for up in ups} | set(owned)
    gone.update(m for ms in blocks.values() for m in ms)
    return [
        n
        for n, row in enumerate(rows)
        if n not in gone and row.strip() and not _divider(rows, n)
    ]


def _record_parts(
    rows: list[str],
    found: _Found,
    places: list[tuple[int, tuple[int, ...]]],
    blocks: Mapping[int, list[int]],
    past: Collection[int] = (),
) -> list[tuple[str, ...]]:
    """Each record of ``found`` (at ``places``) as the parts it is read from
    (:func:`current_record_parts`): the text no record holds, the headings
    holding it with what they hold beside it (``Results:`` over ``  Seen
    by: x`` and many records), what the objects on the way down to it on its
    line keep of their own (``{"Notice": ...}`` beside many sibling records:
    :meth:`_OneRecord.apart`), each the same string for every record that
    shares it, and its own text: what records share is never copied into
    each, so reading many of them is linear in the text. A record a history
    block holds (``past``: :func:`_past`) is read as the text no record
    holds alone, what its whole text reads as once its lines, all history,
    are left out: no line an archived row keeps is ever a part of its own,
    so no field of it (``History:`` then ``  {"Ref": "Beta", "x": {...},
    "y": {...}}``, or ``Note: x | History:`` above it, every row it holds
    alike: :func:`_heads_history`) is read apart from what makes it
    history, and a long ``Note:`` the history heading holds is never copied
    into each archived row; each history heading holding it, with what it
    holds, is a part all rows under it share (:func:`_heading_part`), never
    copied into each subheading's (``Section1:``, ``Section2:``), so a
    field asked for whose label names history (``Previous Balance:`` then
    ``  5``) is read as in the whole text. A
    line whose label takes the next line as its value (``Ref:``, ``Note: x
    | Ref:``: :func:`_takes_next`) right above a record's row, with another
    line it holds below that row (``Ref:`` then ``  {"ID": "A"}`` then ``
    Beta``), takes the row as its value in the record's whole text, never
    ``Beta``: such a line heads what it holds (:func:`_headings`), and the
    records between the two share its part with :data:`_ROW_STAND_IN`
    standing for their row (:func:`_stand_in`), one part for all of them,
    each as long as the heading and what it holds. A plain row right below
    such a label (``Note: x | Ref:`` then ``  Beta | ID: A``) gives it its
    first field, as in the whole text: the label is kept with the row, and
    the heading's part keeps the fields before it (:func:`_label_cut`). A row read apart from
    its line's siblings is a part alone and keeps no indent; one standing
    in keeps no more than the deepest heading over it and two spaces
    (:func:`_kept_lead`)."""
    heads, owned = _held(rows, found, blocks)
    below = _owned_lines(owned)
    # The fields before an inline history header (``Previous Balance: 5 |
    # History:``) are text no record holds (:func:`_before_history`), or
    # the record's whose block that line sits in alone, beside its own line.
    shared_before: dict[int, str] = {}
    owned_before: dict[int, dict[int, str]] = {}
    for u, (t, owner) in _before_history(rows, found, heads).items():
        (shared_before if owner is None else owned_before.setdefault(owner, {}))[u] = t
    common = _joined(rows, _shared_lines(rows, found, blocks), shared_before)
    groups: dict[tuple[int, ...], tuple[str, list[int], int]] = {}
    stand_ins: dict[tuple[tuple[int, ...], int, str], str] = {}
    unlabeled: dict[tuple[tuple[int, ...], int], str] = {}
    alone: dict[int, _OneRecord] = {}
    below_line: dict[int, str] = {}
    leads: dict[tuple[int, int], str] = {}
    # Each line read once for what it is, however many records it is over.
    takes = _LineTest(rows, _takes_next)
    history = _LineTest(rows, _heads_history_cut)
    # Where each label line's fields part (:func:`_label_cut`), read once
    # however many rows or subheadings sit below it.
    cut = _LineTest(rows, _label_cut)
    # The label a line ends in, alone (``Ref:`` of ``Note: x | Ref:``), and
    # the history header a line heads history by (``History:`` of ``Note:
    # x | History:`` or ``History: | Ref:``), each at most one string however
    # many rows below take it, no space after it copied into each.
    label = _LineTest(rows, lambda row: _trimmed(row[_label_cut(row)[1] :]))
    header = _LineTest(rows, _history_label)
    # Whether a history heading is its header alone (``History:``, never
    # ``Note: x | History:``), read once however many archived rows below
    # it ask, a padded heading never stripped again for each.
    bare = _LineTest(rows, lambda row: _heads_history_cut(row) and _is_header(row))
    place = _LineTest(rows, _line_place)
    # Each line a heading holding a record holds, by the innermost heading
    # holding it, and each archived heading's part (:func:`_heading_part`).
    inner: dict[int, list[int]] = {}
    for k, us in owned.items():
        inner.setdefault(max(us), []).append(k)
    heading_parts: dict[tuple[int, int | None], str] = {}

    chains: dict[tuple[int, ...], list[str]] = {}

    def archived(ups: list[int], key: tuple[int, ...]) -> list[str]:
        # The history headings over an archived record, each a part of its
        # own with what it holds, every record under it sharing it, under
        # the nearest heading above it naming history alone, though it
        # names history itself but for its header alone (``History:`` over
        # ``  Mode: Active | History:``), so nothing inside the block is
        # ever read as current: never every heading above again for each
        # (``History:`` stacked many times). The heading above is the
        # nearest one naming history whose block the heading sits in
        # (:func:`_nests`, as the whole text reads one), past one stacked
        # over it at its own indent (``History:`` over ``  Audit log:`` then
        # ``  Mode: Active | History:`` is under ``History:``, never ``Audit
        # log:``, which holds no line at its indent, nor ``- Mode: ...``
        # under ``- Audit log:``, both items of ``History:``), else the
        # nearest above. A bare header holding nothing (``History:`` stacked
        # many times) shows nothing past the first: one part for them all.
        # Each chain is read once, however many archived rows it holds.
        if key in chains:
            return chains[key]
        mine = set(ups)
        out = []
        last: int | None = None  # the nearest heading above naming history
        # Those naming history whose blocks each later one sits in, the
        # nearest last: each pushed and popped once.
        around: list[tuple[tuple[int, bool], int]] = []
        empty = False  # a bare header holding nothing is a part already
        for u in sorted(ups):
            while around and not _nests(around[-1][0], place(u)):
                around.pop()
            over = around[-1][1] if around else last
            at = (u, None if bare(u) else over)
            alone = bare(u) and u not in inner
            if not (alone and empty):
                if at not in heading_parts:
                    heading_parts[at] = _heading_part(
                        rows, *at, mine, owned, inner, header
                    )
                out.append(heading_parts[at])
                empty = empty or alone
            if history(u):
                last = u
                around.append((place(u), u))
        chains[key] = out
        return out

    out: list[tuple[str, ...]] = []
    for n, path in places:
        pairs, paths, holds = found[n]
        ups = heads.get(n, [])
        key = tuple(ups)
        if n in past:
            # All of its own lines history: what its whole text reads as is
            # the text no record holds, the same part for every one, with
            # the history headings holding it and what they hold, each a
            # part of its own (:func:`_heading_part`), its row left out: a
            # field asked for whose label names history (``Previous
            # Balance:`` then ``  5``) is read there, as in its whole text,
            # and no other field they hold is ever current.
            named = any(history(u) for u in ups)
            out.append((common, *archived(ups, key)) if named else (common,))
            continue
        if key not in groups:
            # The headings holding it, and what they hold beside it when
            # each holds the record too, read as the record's text holds
            # them: one part every record under them shares, a long heading
            # never copied into each record's own text.
            mine = set(ups)
            held = {
                k: rows[k]
                for up in ups
                for k in below.get(up, ())
                if mine.issuperset(owned[k])
            }
            text_at = {**{up: rows[up] for up in ups}, **held}
            deepest = max((len(_lead(rows[u]).expandtabs()) for u in ups), default=-2)
            groups[key] = (_joined(rows, [], text_at), sorted(text_at), deepest + 2)
        group, lines, cap = groups[key]
        parts = [common]
        at = bisect.bisect_left(lines, n)
        # A label right above a plain row (``Note: x | Ref:`` over ``Beta |
        # ID: A``) takes the row's first field as its value, as in the
        # record's whole text: the label goes with the row, its own, and
        # what the heading shares keeps the fields before it alone, never
        # the label read apart with no value (:func:`_label_cut`), one part
        # for every plain row it is right above.
        bound = 0 < at and not pairs and takes(lines[at - 1])
        if bound:
            up = lines[at - 1]
            if (key, up) not in unlabeled:
                unlabeled[key, up] = _joined(rows, lines, {up: rows[up][: cut(up)[0]]})
            group = unlabeled[key, up]
        elif 0 < at < len(lines) and takes(lines[at - 1]):
            # A label right above the row, with a line it holds below it:
            # the row is its value, never that line (:func:`_stand_in`).
            lead = _lead_of(rows, n, cap, leads)
            hit = (key, lines[at - 1], lead)
            if hit not in stand_ins:
                stand_ins[hit] = _stand_in(rows, lines, n, lead)
            group = stand_ins[hit]
        if group:
            parts.append(group)
        if len(paths) == 1:
            own = {n: rows[n]}
            if bound:
                own[lines[at - 1]] = label(lines[at - 1])
            own.update((m, rows[m]) for m in blocks.get(n, ()))
            own.update(owned_before.get(n, {}))
        else:
            # Read apart, the row is a part alone, so it keeps no indent:
            # never one copied into each sibling record on it.
            one = alone.get(n) or alone.setdefault(n, _OneRecord(pairs, holds, paths))
            split = one.apart(path)
            if split is None:
                own = {n: one.line(path)}
            else:
                own = {n: split[0]}
                parts.extend(split[1])
            # What the line holds below it, every record on it alike: one
            # part they share, never copied into each.
            if n not in below_line:
                below_line[n] = _joined(
                    rows,
                    [],
                    {
                        **{m: rows[m] for m in blocks.get(n, ())},
                        **owned_before.get(n, {}),
                    },
                )
            if below_line[n]:
                parts.append(below_line[n])
        parts.append(_joined(rows, [], own))
        out.append(tuple(parts))
    return out


def _heading_part(
    rows: list[str],
    u: int,
    over: int | None,
    chain: Collection[int],
    owned: Mapping[int, list[int]],
    inner: Mapping[int, list[int]],
    header: Callable[[int], str],
) -> str:
    """The part of heading ``u`` of ``chain`` (the headings over an archived
    record: :func:`_record_parts`): its line and the lines it holds
    innermost (``inner``) that only headings of ``chain`` down to it hold
    (``owned``), under the label alone of ``over``, the nearest heading
    above it naming history, as the header it heads history by
    (:func:`_history_label`: ``History:`` of ``Note: x | History:`` or of
    ``History: | Ref:``, never ``Ref:``), so what it holds stays under the
    history above it (``History:`` over ``  Results:`` then ``    Mode:
    Active`` never reads ``Mode`` as current, nor ``History: | Ref:`` over
    ``  Details:`` then ``    Mode: Active``), while a long line one heading holds (``  Note:
    ...`` under ``History:``) is in that heading's part alone, never copied
    into each subheading's beside it (``  Section1:``, ``  Section2:``), nor
    each heading above copied again into each part below it (``History:``
    stacked many times). ``header`` is :func:`_history_label` of a line by
    its place, read once for every chain."""
    text_at = {} if over is None else {over: header(over)}
    text_at[u] = rows[u]
    text_at.update(
        (k, rows[k])
        for k in inner.get(u, ())
        if all(v in chain and v <= u for v in owned[k])
    )
    return _joined(rows, [], text_at)


#: What stands for a record's row in a part beside it (:func:`_stand_in`):
#: a JSON object, as the row is, so a label above takes no value from it,
#: whose one key names no field nor identity and whose line no value a pin
#: or write may ask for ever is (``{}`` is one: ``Ref: {}``).
_ROW_STAND_IN = json.dumps({"\x00": ""})


def _stand_in(rows: list[str], lines: list[int], n: int, lead: str) -> str:
    """The lines ``lines`` (the headings over a record and what they hold:
    :func:`_record_parts`) for the record on line
    ``n``, :data:`_ROW_STAND_IN` (at ``lead``) standing for its row: the
    label right above the row takes it as its value, as it takes the row in
    the record's whole text, so no value at all, never the line below it
    (``Ref:`` or ``Note: x | Ref:`` then ``  {"ID": "A"}`` then ``  Beta``
    shows no ``Ref: Beta`` on ``A``), and no field nor identity of its own
    is read from it. Every record between the label and that line shares
    it."""
    return _joined(rows, lines, {n: lead + _ROW_STAND_IN})


def _label_cut(line: str) -> tuple[int, int]:
    """Where the fields before ``line``'s last end, and where that last,
    a label shown with no value (:func:`_takes_next`: ``Ref:`` of ``Note: x
    | Ref:``), starts: what a plain row right below it gives its value to
    is kept with that row (:func:`_record_parts`), the fields before it
    with what the heading shares."""
    spans = _field_spans(line)
    a, b = spans[-1]
    start = a + len(line[a:b]) - len(line[a:b].lstrip())
    return (spans[-2][1] if len(spans) > 1 else 0), start


def _history_label(row: str) -> str:
    """The history header ``row`` heads history by alone, at its indent
    (:func:`_history_cut`: ``History:`` of ``Note: x | History:`` or of
    ``History: | Ref:``), no space after it: what an archived heading's part
    keeps of a heading above it naming history (:func:`_heading_part`)."""
    line = _history_cut(row)
    assert line is not None  # asked only of a line heading history
    return _lead(row) + _trimmed(line[_label_cut(line)[1] :])


def _trimmed(label: str) -> str:
    """``label``, a field shown with no value, without the space after it,
    but for a tab that parts a label from its value (``Ref<tab>``,
    ``Mode<tab>``: :data:`TAB_FIELD`), kept as one tab: such a label is
    still one shown with no value, as ``Ref:`` is, never a bare word
    (``Ref``) that takes no line below nor holds the barrier closing its
    place."""
    out = label.rstrip()
    return out + "\t" if "\t" in label[len(out) :] else out


def _is_header(row: str) -> bool:
    """``row``, a line heading history, is its history header alone
    (:func:`_history_label`: ``History:``, never ``Note: x | History:``)."""
    return row.strip() == _history_label(row).strip()


def _lead_of(
    rows: list[str], n: int, cap: int, leads: dict[tuple[int, int], str]
) -> str:
    """:func:`_kept_lead` of line ``n`` under ``cap``, read once for every
    record on it."""
    if (n, cap) not in leads:
        leads[n, cap] = _kept_lead(rows[n], cap)
    return leads[n, cap]


def _takes_next(line: str) -> bool:
    """``line`` ends in a label shown with no value, which takes the next
    non-empty line as its value (:func:`_heads_below`, or ``Note: x |
    Ref:``), never a JSON object or array."""
    if not line.strip() or _json_whole(line) is not None:
        return False
    a, b = _field_spans(line)[-1]
    m = field_match(line[a:b])
    if m is None:
        return _heads_below(line)
    return not m["value"].strip() and not quoted_empty(m["value"])


def _opens_block(line: str) -> bool:
    """``line`` is a heading over the lines below it, as :func:`current_fields`
    reads one: it ends in a label shown with no value (:func:`_takes_next`),
    or heads history once cut after its first history header
    (:func:`_heads_history_cut`: ``History: | Note: archived`` holds what
    is below it as ``History:`` alone does, whatever field follows), the
    one test every reader of headings and blocks asks."""
    return _takes_next(line) or _heads_history_cut(line)


_T = TypeVar("_T")


class _LineTest(Generic[_T]):
    """``test`` of each line of ``rows`` by its place, read once however
    many records ask (a long heading over many records)."""

    def __init__(self, rows: list[str], test: Callable[[str], _T]) -> None:
        self.rows = rows
        self.test = test
        self.seen: dict[int, _T] = {}

    def __call__(self, n: int) -> _T:
        if n not in self.seen:
            self.seen[n] = self.test(self.rows[n])
        return self.seen[n]


def _kept_lead(row: str, cap: int) -> str:
    """The indent a record read apart from ``row`` keeps (:func:`_record_parts`):
    its own (:func:`_lead`), but never more than ``cap``, the deepest
    heading over it and two spaces (none when no heading is over it), so a
    line of many sibling records indented far (``" " * 4096 + "{...}"``)
    never copies its indent into each."""
    lead = _lead(row)
    return lead if len(lead.expandtabs()) <= cap else " " * cap


def json_record_parts(text: str) -> list[tuple[str, ...]]:
    """:func:`json_records` of ``text``, each record as the parts it is read
    from (:func:`_record_parts`), what records share never copied into
    each: ``[(text,)]`` when it holds fewer than two."""
    rows, found, places, blocks = _records(text)
    if len(places) < 2:
        return [(text,)]
    past = _past(text, rows, found, blocks)
    return _record_parts(rows, found, places, blocks, past)


def current_records(text: str, keep: Collection[str] = ()) -> list[str]:
    """:func:`json_records` of ``text``, but for each record a history block
    holds (:func:`current_fields` and :func:`without_history_fields` leave
    its line blank: ``History:`` then ``  {"ID": "Old"}`` or ``{"ID":
    "Old"}``): what the record is now, never one it was, so a
    record of history names no record a write may be on. ``[text]`` when
    one is left, and none when history holds every one: the text whole,
    every record in it, is never read as one record. Each is judged by the
    headings holding its line (:func:`_headings`: ``History:`` over it, its
    block indented or not, first or last), never by how many lines a reader
    leaves, so a record of history never stays, and a record naming no
    identity (``{"Mode": "y"}``) is one still. A text holding no JSON
    record is one record when it shows any field left, or showed nothing
    to begin with (``""``, ``---``), and none when history held all it
    shows (``History:`` then ``  ID: A``: :func:`_live_left`). ``keep``,
    the labels of fields asked for: one whose own label names history
    (``Previous Balance: 5``) is a field of the record, as
    :func:`current_fields` keeps it, never history holding one."""
    rows, found, places, blocks = _records(text)
    if not places:
        live = not _shows(text) or _live_left(text, (), places, keep)
        return [text] if live else []
    past = _past(text, rows, found, blocks)
    if len(places) == 1:
        return [text] if _live_left(text, past, places, keep) else []
    texts = json_records(text)
    kept = [t for (n, _path), t in zip(places, texts) if n not in past]
    if not kept:
        return [text] if _live_left(text, past, places, keep) else []
    return [text] if len(kept) == 1 else kept


def _live_left(
    text: str,
    past: Collection[int],
    places: list[tuple[int, tuple[int, ...]]],
    keep: Collection[str] = (),
) -> bool:
    """Whether ``text`` holds one record still, none of ``places`` (its
    records) left but for those history holds (``past``): a live one when
    one is left (``ID: A | Mode: Active`` over ``History:`` then any number
    of archived rows, read as no record is, the text whole), never when
    history holds all it shows (``History:`` then ``  {"ID": "A"}``, ``---``
    then it: a divider is no record, :func:`_shows`), but for a field of
    ``keep`` its own label names history (``Previous Balance: 5``): the
    record's own field, as :func:`current_fields` reads it with that label
    kept, never one inside a history block (``History:`` then ``  Previous
    Balance: 5``)."""
    if any(n not in past for n, _path in places):
        return True
    return any(
        _shows(without_history_fields(current_fields(text, keep=k), keep=k))
        for k in dict.fromkeys(("", *keep))
    )


def _shows(text: str) -> bool:
    """``text`` shows something on a line but blank ones and dividers
    (:func:`_divider`: ``---``): what a record may be, its lines parted at
    any line break as every reader parts them (:func:`split_lines`), so
    ``---`` then ``===`` reads alike after ``\n``, ``\r`` or ``\u2028``."""
    rows = split_lines(text)
    return any(row.strip() and not _divider(rows, n) for n, row in enumerate(rows))


def current_record_parts(
    text: str, keep: Collection[str] = ()
) -> list[tuple[str, ...]]:
    """:func:`current_records` of ``text``, each record as the parts it is
    read from (:func:`_record_parts`): the text no record holds (one string,
    the same object for every record, so a reader judges it once), what it
    shares with the records beside it under a heading or on its line, each
    one string too, and the record's own text, never copied together for
    each record, so reading many records beside a long shared text is
    linear in the text (``[(text,)]`` when one is left, none when history
    holds every one: :func:`current_records`). A
    reader reads a record as the parts together (:func:`~openadapt.
    transducer_v3_runtime._record_ids_in`): what any shows, the record
    shows. ``keep``, the labels of fields asked for, as
    :func:`current_records` reads them."""
    rows, found, places, blocks = _records(text)
    if not places:
        live = not _shows(text) or _live_left(text, (), places, keep)
        return [(text,)] if live else []
    past = _past(text, rows, found, blocks)
    if len(places) == 1:
        return [(text,)] if _live_left(text, past, places, keep) else []
    kept = [
        parts
        for (n, _path), parts in zip(places, _record_parts(rows, found, places, blocks))
        if n not in past
    ]
    if not kept:
        return [(text,)] if _live_left(text, past, places, keep) else []
    return [(text,)] if len(kept) == 1 else kept


def _past(
    text: str, rows: list[str], found: _Found, blocks: Mapping[int, list[int]]
) -> set[int]:
    """The lines of the records of ``found`` a history block holds
    (:func:`current_records`): a heading naming history over it
    (:func:`_headings`), or, read as :func:`record_ids` reads a record, a
    row a history field above takes as its value, when its lines stay put."""
    heads, _owned = _held(rows, found, blocks)
    # Each heading read once, however many records it holds.
    history = {
        u: _heads_history_cut(rows[u]) for u in {u for v in heads.values() for u in v}
    }
    past = {n for n, ups in heads.items() if any(history[u] for u in ups)}
    now = _now_lines(text, rows)
    if len(now) == len(rows):
        past.update(n for n in found if not now[n].strip())
    return past


#: What a divider alone on its line is drawn with, one of them repeated.
_RULE_MARKS = frozenset("-=_*~#+.\u2500\u2501\u2550")


def _divider(rows: list[str], n: int) -> bool:
    """Line ``n`` of ``rows`` is a divider: one mark of :data:`_RULE_MARKS`
    twice or more and nothing else, spaces aside (``---``, ``* * *``,
    ``===``), never the value a label alone on the line above takes
    (``Separator:`` then ``/`` or ``--``: :func:`_heads_below`)."""
    marks = "".join(rows[n].split())
    if len(marks) < 2 or len(set(marks)) != 1 or marks[0] not in _RULE_MARKS:
        return False
    above = next((rows[m] for m in range(n - 1, -1, -1) if rows[m].strip()), "")
    return not (above and _heads_below(above))


def _held(
    rows: list[str], found: _Found, blocks: Mapping[int, list[int]]
) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """The headings holding each record of ``found`` and the lines each
    heading holding one holds (:func:`_headings`), but for a line a record's
    block holds (``blocks``): ``Results:`` over ``  ID: A`` then ``
    Mode: Active`` holds the heading line alone, ``Mode`` ``A``'s, never
    handed to ``B`` beside it with the heading both share."""
    heads, owned = _headings(rows, found)
    mine = {m for ms in blocks.values() for m in ms}
    return heads, {n: ups for n, ups in owned.items() if n not in mine}


def _owned_lines(owned: dict[int, list[int]]) -> dict[int, list[int]]:
    """Each line of ``owned`` (:func:`_headings`) by every heading holding
    it: what a record's text takes back with the headings holding it, when
    each heading holding that line holds the record too (``History`` then
    ``  Mode: Active`` with ``  {"ID": "Old"}``, never with ``{"ID":
    "A"}`` below the block)."""
    out: dict[int, list[int]] = {}
    for n, ups in owned.items():
        for up in ups:
            out.setdefault(up, []).append(n)
    return out


def _joined(rows: list[str], shared: list[int], own: dict[int, str]) -> str:
    """The lines at ``shared`` (in order) and ``own`` (by place) joined in
    place, each run of lines between them left out (blank lines, other
    records) written as one empty line: a record's text is as long as what
    it keeps, never one line for each sibling record it leaves out
    (``{"ID": 0}`` ... ``{"ID": 3999}``), while a label alone on its line
    takes the same next non-empty line as its value and a blank line still
    ends what a field holds below it."""
    lines: list[str] = []
    last = -1
    for n in heapq.merge(shared, sorted(own)):
        if n > last + 1 and lines:
            lines.append("")
        lines.append(own[n] if n in own else rows[n])
        last = n
    return "\n".join(lines)


def on_record(
    text: str,
    shows: Callable[[Sequence[str], str], bool],
    read: Callable[[str], str] = lambda t: t,
) -> str | None:
    """``text`` as the record ``shows`` reads (a pinned identity) is shown:
    when it holds two JSON records or more (:func:`json_records`: ``{"ID":
    "A01", "Ref": "Beta"}`` then ``{"Name": "Other", "Dose": "5"}``,
    ``{"a": {...}, "b": {...}}``), ``None`` when any record ``shows`` does
    not find in the text without the others stands beside the ones it finds,
    which one a value is on not known; else ``text`` as it is, or ``None``
    when ``shows`` does not find the one record it holds. A sub-entity of a
    record it finds (``Owner`` of ``{"ID": "A", "Mode": ..., "Owner": {"ID":
    "S"}}``: :func:`_sub_entities`) names no other record beside it, but is
    a record of its own, and gone, all it holds with it, whenever its parent
    is kept, though it shows the pins too (a ``Ref: Beta`` both share, or
    its own): a write it alone shows is never proved by the pin its parent
    shows, nor its own field or identity read against its parent's.
    ``shows`` is given the parts a record shares with others
    (:func:`_record_parts`: the text no record holds, what a heading holding
    it holds beside it, what the objects on its line keep), each one string,
    the same object for every record sharing it, so it is judged once, and
    the record's own text, never copied together for each record: judging
    many records beside a long shared text, or many under a heading holding
    many lines, is linear in the text. Each is given as ``read`` reads it
    (what is current of it, history left out), while what
    is kept is ``text``'s own lines (a field it names history and a write
    names too, ``Previous Balance``, stays); a record a history block holds
    (:func:`_past`) is never judged, and gone."""
    rows, found, places, blocks = _records(text)
    past = _past(text, rows, found, blocks) if len(places) > 1 else set()
    now = [at for at in places if at[0] not in past]
    if len(now) < 2:
        return text if shows((), read(text)) else None
    seen: dict[int, tuple[str, str]] = {}

    def once(part: str) -> str:
        # Each shared part read once, the same object for every record.
        hit = seen.get(id(part))
        if hit is None or hit[0] is not part:
            hit = seen[id(part)] = (part, read(part))
        return hit[1]

    kept = {
        at
        for at, parts in zip(places, _record_parts(rows, found, places, blocks))
        if at[0] not in past and shows([once(p) for p in parts[:-1]], read(parts[-1]))
    }
    # A record ``shows`` does not find is a sub-entity of one it finds when
    # a place above it on its line is kept: a look-up for each, never every
    # kept record read again.
    if any(at not in kept and not _below_another(at, kept) for at in now):
        return None
    # A sub-entity of a record kept is never kept beside it, though it shows
    # the pins too (a ``Ref: Beta`` both share, or its own): its fields are
    # its own, never its parent's, for a write or against one.
    top = {at for at in kept if not _below_another(at, kept)}
    if len(top) == len(now):
        return text
    return _alone(rows, found, top, blocks)


def _below_another(
    at: tuple[int, tuple[int, ...]], places: Collection[tuple[int, tuple[int, ...]]]
) -> bool:
    """A record's place ``at`` sits below another of ``places`` on its line:
    a look-up for each place above it."""
    n, path = at
    for k in range(len(path)):
        if (n, path[:k]) in places:
            return True
    return False


def without_sub_entities(text: str) -> str:
    """``text`` with every sub-entity (:func:`_sub_entities`) gone, all it
    holds with it: what the records a screen shows beside each other name,
    a sub-entity's own identity never one of them (``ID`` ``S`` of
    ``{"ID": "A", "Mode": ..., "Owner": {"ID": "S"}}`` names no record the
    screen shows beside ``A``)."""
    rows, found, places, blocks = _records(text)
    every = set(places)
    keep = {at for at in places if not _below_another(at, every)}
    if len(keep) == len(places):
        return text
    return _alone(rows, found, keep, blocks)


#: Reads one JSON value at a place in a text, a masked URI's characters
#: (:data:`URI_MASK`) still a string's (:func:`_json_pairs`).
_JSON_DECODER = json.JSONDecoder(strict=False)

#: Any space but a line break, then the ``{`` or ``[`` a JSON object or
#: array on its line opens with: Unicode space too (``\u00a0{``), as
#: :func:`_json_whole` strips it.
_JSON_OPEN = re.compile(rf"[^\S{LINE_BREAKS}]*[\[{{]")

#: Where a line ends: a ``\r\n``, or any line break ``str.splitlines``
#: ends one at (:data:`LINE_BREAKS`).
_LINE_BREAK = re.compile(rf"\r\n|[{LINE_BREAKS}]")


def split_lines(text: str) -> list[str]:
    """``text`` parted into its lines, the one way every line reader parts
    it: at a ``\r\n`` or any line break ``str.splitlines`` ends one at
    (:data:`LINE_BREAKS`), but for one inside a JSON object or array a line
    opens with, after any space (``\u00a0{``, ``[``): that value is read
    whole first (``json.JSONDecoder.raw_decode``) over the whole text, so
    ``{"Note": "x\u2028Name: Beta"}`` is one value, a ``\u2028`` inside its
    string no line break, and an object printed over many lines
    (``json.dumps(..., indent=2)``) one line, an array's elements never
    lines of their own (``[`` then ``{"Ref": "Beta"}`` then ``]``); what
    follows it before the next break is a line of its own (``] (1
    result)``), as is what follows that break (``\u2028Dose: 5``)."""
    text = str(text)
    lines: list[str] = []
    at = 0
    while True:
        start = at
        lead = _JSON_OPEN.match(text, at)
        if lead:
            try:
                obj, end = _JSON_DECODER.raw_decode(text, lead.end() - 1)
            except ValueError:
                obj = None
            if isinstance(obj, (dict, list)):
                at = end
                brk = _LINE_BREAK.search(text, at)
                if text[at : brk.start() if brk else len(text)].strip():
                    # What follows it on its line is a line of its own
                    # (``] (1 result)``): the value stays whole, read as JSON.
                    lines.append(text[start:at])
                    continue
        brk = _LINE_BREAK.search(text, at)
        if brk is None:
            lines.append(text[start:])
            break
        lines.append(text[start : brk.start()])
        at = brk.end()
    if lines and not lines[-1]:
        lines.pop()  # as ``str.splitlines`` drops a last line break
    return lines


def _json_line(pairs: list[tuple[str, object]]) -> str:
    """``pairs``, a JSON object's (:func:`_json_pairs`), as one JSON object
    on a line again, each value as spelled: :func:`json_fields` reads it
    back as it read them."""
    return "{" + ", ".join(f"{json.dumps(k)}: {_json_value(v)}" for k, v in pairs) + "}"


def names_history(label: str) -> bool:
    """``label`` names a field's own history
    (:data:`HISTORY_LABEL_WORDS`: ``Previous Name``, ``Was URL``)."""
    return bool(set(re.findall(r"[a-z0-9]+", label.lower())) & HISTORY_LABEL_WORDS)


#: Words that mark a field's history (``Previous Weight``, ``Old Dose``,
#: ``Original Notes``, ``Weight (Mg) history``): such a field never proves
#: the value saved now. ``Last`` is none (``Last Name`` is a name).
HISTORY_WORDS = frozenset(
    {
        "previous", "prior", "old", "older", "original", "former", "earlier",
        "past", "history", "historical", "archived", "baseline", "initial",
        "before",
    }
)  # fmt: skip


def history_header(part: str, keep: str = "") -> bool:
    """``part``, one field of a line (:func:`split_fields`), is a history
    header: a label alone, or with no value (``Previous:``, ``Prior
    values``, ``Audit log:``), naming history by the one rule a heading
    alone on its line and a JSON key are read by (:func:`is_history_key`),
    but for ``keep``, the field asked for (:func:`_drops_as_history`).
    Every field after one on its line is that history, never the record's
    current state. A tab field with a value is none, whatever its value
    (``State\tArchived``)."""
    m = field_match(part)
    header = part if m is None else "" if m["value"].strip() else m["label"]
    return _drops_as_history(unquoted_label(header).strip(), keep, is_history_key)


#: Words a heading alone on its line may name a history section by, beyond
#: :data:`HISTORY_WORDS` (``Audit log:``, ``Change log:``, ``Revisions:``).
_HISTORY_HEADING_WORDS = HISTORY_WORDS | {
    "audit", "log", "changelog", "changes", "revisions", "versions",
}  # fmt: skip

#: Words a heading over what it holds names history by, alone on its line or
#: a JSON key (:func:`is_history_key`): :data:`_HISTORY_HEADING_WORDS`, and
#: ``Was`` as a field's own label names it (``Was URL``).
_HISTORY_KEY_WORDS = _HISTORY_HEADING_WORDS | {"was"}

#: A line's indent, any space but a line break (``\u00a0Status:``), or a
#: list mark that starts it (``  Status:``, ``- Status:``, ``1. Status:``).
_INDENTED = re.compile(rf"([^\S\r\n]*)((?:{_BULLET}|\d{{1,3}}[.)])[^\S\r\n]+)?")


def is_history_key(label: str) -> bool:
    """``label``, a heading over what it holds (a ``Label:`` alone on its
    line, or a JSON object's key), names a history section
    (:data:`_HISTORY_KEY_WORDS`: ``History``, ``Previous Entry``, ``Audit
    log``, ``Revisions``, ``Change log``): the one rule a history heading
    and a JSON key are read by, at any depth (:func:`_without_history_keys`)."""
    return bool(set(re.findall(r"[a-z0-9]+", label.lower())) & _HISTORY_KEY_WORDS)


def _history_heading(line: str, keep: str = "") -> bool:
    """``line`` is a history section's heading alone on its line: a label
    alone, bare or with no value, naming history by the one rule a JSON key
    is read by (:func:`is_history_key`: ``History:``, ``Previous:``,
    ``Prior values``, ``Audit log``, ``Change log:``, ``Revisions``), but
    one whose label is ``keep``, the field asked for (``Previous
    Balance:``: :func:`_drops_as_history`). A JSON object or array alone
    on its line is a value, never a heading, whatever its strings name
    (``["Audit log"]``: :func:`_json_whole`)."""
    if len(_field_spans(line)) != 1 or not line.strip():
        return False
    if _json_whole(line) is not None:
        return False
    m = field_match(line)
    head = line if m is None else "" if m["value"].strip() else m["label"]
    return _drops_as_history(unquoted_label(head).strip(), keep, is_history_key)


def _heads_history(line: str, keep: str = "") -> bool:
    """``line`` heads a history block: a history heading alone on its line
    (:func:`_history_heading`), or a line whose last field is a history
    header shown with no value (:func:`history_header`: ``Note: x |
    History:``, a space after it or none), which holds every line indented
    below it as ``History:`` alone does, the second as the first, while the
    fields before it (``Note: x``, ``Previous Balance: 5``) are the line's
    own."""
    return _history_heading(line, keep) or _inline_history(line, keep)


def _history_cut(line: str, keep: str = "") -> str | None:
    """``line`` as :func:`current_fields` leaves it, cut after its first
    history header (``History: | Ref:`` read ``History:``), when that heads
    history (:func:`_heads_history`), else ``None``: what it holds is then
    history as under ``History:`` alone, never current under ``Ref:``."""
    if json_fields(line) is not None:
        return None
    spans = _field_spans(line)
    cut = next(
        (i for i, (a, b) in enumerate(spans) if history_header(line[a:b], keep)), None
    )
    line = line if cut is None else line[: spans[cut][1]]
    return line if _heads_history(line, keep) else None


def _heads_history_cut(line: str, keep: str = "") -> bool:
    """``line`` heads history as :func:`current_fields` reads it, cut after
    its first history header (:func:`_history_cut`)."""
    return _history_cut(line, keep) is not None


def _inline_history(line: str, keep: str = "") -> bool:
    """``line``'s last field, after another, is a history header shown with
    no value (``Note: x | History:``: :func:`_heads_history`)."""
    spans = _field_spans(line)
    if len(spans) < 2 or _json_whole(line) is not None:
        return False
    a, b = spans[-1]
    m = field_match(line[a:b])
    return m is not None and not m["value"].strip() and history_header(line[a:b], keep)


def current_fields(text: str, keep: str = "") -> str:
    """``text`` without the fields after a history header on each line
    (:func:`history_header`: ``Previous: | Status: Active`` reads
    ``Previous:``), the header kept, nor the lines a history heading alone
    on its line holds below it (:func:`_history_heading`: ``History:`` then
    ``  Status: Inactive`` or ``- Status: Inactive``), each indented past it
    or listed at its indent, across blank lines, up to a line that is
    neither (``- Status: Inactive`` back out of ``  History:``), each left
    blank, and the heading with them: none is left to take a line after
    them as its value, and what this returns reads the same again. A
    heading holding no such line stays, its value the next line's
    (:func:`without_history_fields`), but for one stacked right above a
    heading whose block goes (``History:`` then ``Audit log:`` then ``
    Dose: 2``): it goes too, blank lines between them or not, never left to
    take a line after them. ``keep``, a field asked for whose own label
    names history (``Previous Balance:`` then ``  9``), heads no history
    block nor header (:func:`_drops_as_history`). So a reader that drops a
    history field's lines below it still does: the runtime's read-back and
    the obligation matcher read the record's current state alike."""
    lines: list[str] = []
    heading: int | None = None  # the indent of the history heading above
    listed = False  # that heading starts with a list mark of its own
    head = 0  # where that heading's own line is in ``lines``
    kept = ""  # what of that line stays once its block goes
    # The last heading whose block went: every line from it up to the first
    # its sweep kept is blank now, so a later sweep up stops there, never
    # reading them, nor a long line above them, again for each row of a
    # block or each block below (``Note: ...`` over ``History:``).
    swept = -1
    for line in split_lines(text):
        m = _INDENTED.match(line)
        if heading is not None and not line.strip():
            # A blank line inside the block keeps it: the next line's
            # indent decides whether it is still the history's.
            lines.append(line)
            continue
        if heading is not None:
            indent = len(m.group(1).expandtabs())
            # Indented past it, or listed at its own indent below a heading
            # that is no list item itself; one back at its indent or out
            # (``- Status: Inactive`` after ``  History:``) is the record's.
            if indent > heading or (m.group(2) and indent == heading and not listed):
                # The heading goes with what it holds: no empty history
                # label left to take a line after the block as its value
                # (``History:``, ``  Dose: 2``, then ``{"Dose": "9"}``), and
                # a text read twice reads the same. So do the empty history
                # headings stacked right above it (``History:`` then
                # ``Audit log:``), none left to take that line either.
                # Of a header ending its line (``Note: x | History:``), the
                # fields before it stay, the line's own, and no heading
                # above is left without a line to take.
                lines[head] = kept
                # A header ending a line above them (``Note: x | History:``
                # then ``Audit log:``) goes too, the fields before it kept:
                # no history label is left pending to take the line after
                # the block.
                if not kept and swept != head:
                    up = head - 1
                    while up > swept:
                        row = lines[up]
                        if row.strip() and not _history_heading(row, keep):
                            if _inline_history(row, keep):
                                lines[up] = _live_prefix(row, keep, True)
                            break
                        lines[up] = "" if row.strip() else row
                        up -= 1
                    swept = head
                lines.append("")
                continue
        heading = None
        if json_fields(line) is not None:
            # A JSON object is read as JSON (:func:`json_fields`): what a
            # string holds is no history header (``{"Note": "x | History:
            # | Zone: Ready"}``), its own history keys dropped by
            # :func:`without_history_fields`. One printed over many lines
            # (``indent=2``) is written on one (:func:`one_line_json`).
            lines.append(one_line_json(line))
            continue
        spans = _field_spans(line)
        cut = next(
            (i for i, (a, b) in enumerate(spans) if history_header(line[a:b], keep)),
            None,
        )
        # The line as cut there: one left ending in a history header shown
        # with no value (``History: | Ref:`` read ``History:``) heads what
        # it holds as ``History:`` alone does, never its rows current.
        line = line if cut is None else line[: spans[cut][1]]
        if _heads_history(line, keep):
            heading = len(m.group(1).expandtabs())
            listed = bool(m.group(2))
            head = len(lines)
            kept = _live_prefix(line, keep, True)
        lines.append(line)
    return "\n".join(lines)


#: Words a field's own label names its history by (:data:`HISTORY_WORDS`,
#: and ``Was``: ``Was URL: https://a.test/Case``): the one set every reader
#: parts a label from its history by (:func:`names_history`, and both ways
#: a label asked for and one shown are compared), so none ever drifts.
HISTORY_LABEL_WORDS = HISTORY_WORDS | {"was"}


#: :data:`_LABEL_AHEAD` at the start of a line: a line that starts a field.
_STARTS_FIELD = re.compile(_LABEL_AHEAD, re.I)

#: A time or an ISO-8601 date and time anywhere in a text (:data:`_TIME`).
_TIME_IN = re.compile(_TIME)


def next_filled(rows: Sequence[str], at: int) -> str:
    """The first non-empty line of ``rows`` from the ``at``-th on (``""``
    with none), read in place: never a copy of the lines after one, so a
    reader asking on every line stays linear in them."""
    for i in range(at, len(rows)):
        if rows[i].strip():
            return rows[i]
    return ""


def value_below(line: str) -> tuple[int, int] | None:
    """Where ``line``, the next non-empty line under a ``Label:`` shown with
    no value, holds that value, as :data:`_NEXT_LINE_VALUE` reads it: its
    first field (:func:`_field_spans`), up to a ``|``, ``,`` or ``;`` that
    starts another (``A`` of ``A | Status: Ready``), after any list bullet
    (``Albion`` of ``\u2022 Albion``, but ``\u2013 123.00 \u20ac`` whole),
    unless that first field is a field itself (``Status: Ready``,
    ``Ref\tQ8``), never a tab field after it (``\u2022 Albion | Ref\tN7``
    holds ``Albion``); else ``None``. An ISO-8601 date and time in any form
    (:func:`iso_datetime`: ``2026-W50-5T08:45:00Z``) is a value whole,
    after any list mark too, up to another field after it (:func:`iso_span`:
    ``\u2022 2026-W50-5T08:45:00Z | Mode: Live``, ``1.
    2026-W50-5T08:45:00Z``: no date and time is signed)."""
    iso = iso_span(line)
    if iso:
        return iso
    if not line.strip() or starts_field(line):
        return None
    a, b = _field_spans(line)[0]
    bullet = _VALUE_BULLET.match(line, a, b)
    return (bullet.end() if bullet else a), b


def starts_field(line: str) -> bool:
    """``line`` starts a field of its own, the one reading every line
    reader tells one by: a ``Label:`` (:data:`_LABEL_AHEAD`), or its first
    field (:func:`_field_spans`) a field as :func:`field_match` reads it,
    by any of its separators (``:``, ``=``, a tab), its label one that
    names a field (:func:`names_a_field`: ``Note\tAlbion``,
    ``\u20acAmount: N7``, ``\u20acAmount=N7``, ``#Units\tQ8``), never a
    time (``10:30``) nor a URI (``https://a.test``, masked:
    :func:`mask_uris`), nor a value line of a label above it. A label
    never holds the start of a time, as none :data:`_LABEL_AHEAD` reads
    does (:data:`_IN_LABEL`): ``Call at 10:30 RefToken42`` is a value, its
    ``:`` between digits no separator."""
    if _STARTS_FIELD.match(line):
        return True
    a, b = _field_spans(line)[0]
    part = mask_uris(line[a:b])
    m = field_match(part)
    if m is None or any(t.start() < m.end("label") for t in _TIME_IN.finditer(part)):
        return False
    return names_a_field(unquoted_label(m["label"]).strip())


#: Space and a list mark before a value (``\u2022 ``, ``1. ``, ``2) ``).
_LEAD_MARK = re.compile(rf"[^\S\n]*{_LIST_MARK}")


def iso_span(line: str) -> tuple[int, int] | None:
    """Where ``line``'s first field (:func:`_field_spans`) is one ISO-8601
    date and time alone (:func:`iso_datetime`), after any list mark, bullet
    or number (``\u2022 2026-W50-5T08:45:00Z``, ``1.
    2026-W50-5T08:45:00Z``), up to another field after it on its line
    (``2026-W50-5T08:45:00Z | Mode: Live``), space around it not; else
    ``None``. The one reading every reader takes such a value by, a line
    below its label or a field of its own: a value whole, never a
    ``Label: value``."""
    head = _LEAD_MARK.match(line).end()
    end = _field_spans(line)[0][1]
    shown = line[head:end]
    if not iso_datetime(shown):
        return None
    return head + len(shown) - len(shown.lstrip()), head + len(shown.rstrip())


#: Space and a list bullet before a value shown below its label, as
#: :data:`_NEXT_LINE_VALUE` skips one, never a number's sign.
_VALUE_BULLET = re.compile(rf"[^\S\n]*(?!{_SIGN_DASH}){_BULLET}[^\S\n]+")


def one_line_json(line: str) -> str:
    """``line``, one JSON object or array (:func:`split_lines`), on one line: one
    printed over many lines (``indent=2``), a ``\n`` or ``\r`` in it,
    written again on one (:func:`_json_line`), every reader that parts a
    text at ``\n`` reading it whole; any other as it is (a ``\u2028``
    inside a string its own)."""
    value = _json_whole(line) if re.search(r"[\r\n]", line) else None
    if isinstance(value, _Pairs):
        return _json_line(value)
    return line if value is None else _json_text(value)


def without_history_fields(text: str, keep: str = "") -> str:
    """``text`` with each field whose own label names history blanked
    (:data:`HISTORY_LABEL_WORDS`: ``Previous URL: https://a.test/Case``,
    ``Former Name: Delta Co``), one space for each character, and so the
    value on the next non-empty line of one shown with none on its own
    (``Previous URL:`` then ``https://a.test/Case``, as
    :data:`_NEXT_LINE_VALUE` reads it), unless that line starts another
    field: a value shown only there names no record now. A tab field is
    read as a field too, up to the next field on its line
    (:func:`field_match`: ``Previous Ref\tN8``, ``Carrier\tCopper |
    Previous Ref: N7``). A JSON object's keys naming history go at any depth
    (:func:`_without_history_keys`). ``keep``, a field asked for whose own
    label names history (``Previous Balance``), is kept, field or key, and
    no other: another history label above it (``Previous Entry:`` then
    ``{"Previous Balance": "5"}``) still takes it with its own."""
    lines = []
    below = False  # a history field above left its value to this line
    for line in split_lines(text):
        pairs = _json_whole(line)
        if below and line.strip() and _history_heading(line, keep):
            # Another history heading stacked below it (``History`` then
            # ``Audit log``, bare or with a separator) is no value: the
            # history goes on to the line below both.
            lines.append(" " * len(line))
            continue
        if below and line.strip():
            below = False
            # A JSON object or array below is that field's value whole,
            # never parted at what a string holds (``Previous Name:`` then
            # ``{"Note": "x | Name: Beta"}``): its line blanked.
            span = (0, len(line)) if pairs is not None else value_below(line)
            if span:
                a, b = span
                line = line[:a] + " " * (b - a) + line[b:]
                pairs = None
        if pairs is not None and not isinstance(pairs, _Pairs):
            # A JSON array alone on its line, each element's history keys
            # dropped as an object's are, written on one line.
            kept_array = _history_free(pairs, keep)
            lines.append(_json_text(kept_array))
            continue
        if pairs is not None:
            # A JSON object is read as JSON first (:func:`json_fields`),
            # never parted at what a string holds (``{"Note": "x | History:
            # | Zone: Ready"}``): each key naming history dropped,
            # wherever it is (``{"Note": "x", "Previous Name": "Beta"}``).
            # Nested ones too, at every depth (``{"Record": {"Previous
            # Name": "Beta"}}``: :func:`_without_history_keys`).
            kept = _without_history_keys(pairs, keep)
            lines.append(_json_line(kept) if kept != pairs else one_line_json(line))
            continue
        if field_match(line) is None and _history_heading(line, keep):
            # A bare heading naming history alone on its line (``Audit log``
            # then ``{"Ref": "Beta"}``) heads the line below as one with a
            # separator does (``Audit log:``): read by the same rule.
            lines.append(" " * len(line))
            below = True
            continue
        spans = _field_spans(line)
        for i, (a, b) in enumerate(spans):
            m = field_match(line[a:b])
            # A label shown with no value heads what follows it, read by the
            # one rule a heading and a JSON key are (:func:`is_history_key`:
            # ``Audit log:`` then ``{"Ref": "Beta"}``).
            names = names_history if m and m["value"].strip() else is_history_key
            if m and _drops_as_history(unquoted_label(m["label"]), keep, names):
                # The separator before it too (``Status: Active | Previous
                # Status: Old`` leaves ``Status: Active``, no ``|`` its value).
                a = spans[i - 1][1] if i else a
                line = line[:a] + " " * (b - a) + line[b:]
                below = not m["value"].strip() and b == len(line)
        lines.append(line)
    return "\n".join(lines)
