"""Quantities in field values: a number (a fraction too) and the unit after
it, or a currency sign and the amount after it.

One reading for every check that compares a typed or saved value with what a
page shows or a task asks for (the runtime's read-back, its count of the
task's mentions and its duplicate check, the obligation matcher and the form
latch): a unit's case is part of it (``\u2212123 Mg per shipment`` is not
``\u2212123 mg per shipment``), a quantity is read whole (``123 Mg`` is not
inside ``1,123 Mg``), and quotes or a sentence end around a value change
nothing. A word that is no unit in prose (``5 in stock``) compares in any
case.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from fractions import Fraction
from itertools import accumulate
from typing import Any

from openadapt.transducer_fields import (
    _KNOWN_SCHEME,
    _URI_TRAIL,
    LINE_BREAKS,
    _own_uri_end,
    _uri_as_compared,
    iter_uri_spans,
    label_fold,
    shows_whole_uri,
    stands_alone,
    uri_ends_as_asked,
    wrapper_closes,
)


def _squash(text: Any) -> str:
    """``text`` on one line, its case kept: a unit's case is part of it."""
    return re.sub(r"\s+", " ", str(text)).strip()


def _tabs_kept(text: Any) -> str:
    """``text`` as :func:`_squash` reads it, but each tab kept, so a
    ``Label<tab>value`` field still reads as one."""
    return re.sub(r"[^\S\t]+", " ", str(text)).strip()


def _unquoted(value: str) -> str:
    """``value`` without a pair of quotes around all of it (``"Active"``,
    ``"it's ready"``); one with text after its closing quote (``"Active"
    but expired``), or another of its quotes inside, keeps them."""
    m = re.fullmatch(r'"([^"]*)"|\'([^\']*)\'', value)
    return (
        (m.group(1) if m.group(1) is not None else m.group(2)).strip() if m else value
    )


#: Units a field label may name for a number (``Dose (mg)``), lowercase, each
#: with its usual spelling where case tells it from another (``mL``; ``Mg``,
#: a megagram, is not ``mg``). A note in parentheses (``Status (required)``)
#: is no unit.
_UNITS: dict[str, str] = {
    **{u: u for u in (
        "mg g kg mcg µg ug ng lb lbs oz cc mm cm m km in ft mi ms s sec min h "
        "hr hrs d day days wk wks week weeks mo month months yr yrs year years "
        "% units unit bpm kcal cal mg/kg mcg/kg mg/day $ € £ ¥"
    ).split()},
    **{u.lower(): u for u in (
        "mL L dL cL IU mmHg mmol/L mg/dL mL/h mL/hr mL/min °C °F USD EUR GBP CAD "
        "KB MB GB TB kWh W kW V A Hz"
    ).split()},
}  # fmt: skip

#: SI prefixes (``M`` mega, ``m`` milli, ``\u00b5``/``\u03bc``/``u`` micro).
_SI_PREFIXES = "Y Z E P T G M k h da d c m \u00b5 \u03bc u n p f a z y".split()

#: SI base, derived and common scientific units a prefix may go before.
_SI_BASES = (
    "g L l m s A K mol cd Hz N Pa J W C V F \u03a9 ohm S Wb T H lm lx Bq Gy Sv "
    "kat bar eV b B eq Eq U IU cal Wh Ah"
).split()

#: Spellings a prefix and a unit make that are words or abbreviations in
#: running text (``5 as needed``, ``5 ea``, ``5 pt font``, ASCII ``um``),
#: exactly as spelled here: no unit. ``\u00b5m`` and ``\u03bcm`` still are,
#: and so are ``mA`` and ``MA`` (``ma`` alone is a word).
_NOT_SI_UNITS = frozenset(
    "a aa ab ac ad ah al am an as at ca ct da dab dam dan das dat ea eh en es "
    "et ha hm ma na pc pt th tv uh um un us ya yt".split()
)

#: Every SI unit, prefixed or not (``mW``, ``MW``, ``mmol``, ``kPa``,
#: ``MeV``, ``\u00b5L``, ``mA``), lowercase: one is a unit in any case but
#: the word spellings of :data:`_NOT_SI_UNITS`, its case compared apart
#: (``mW`` is not ``MW``, :func:`_unit_as_compared`).
_SI_UNITS = frozenset(
    unit.lower()
    for base in _SI_BASES
    for unit in (base, *(prefix + base for prefix in _SI_PREFIXES))
)


#: ISO 4217 currency codes, every active one (funds and precious metals
#: included, ``XTS`` and ``XXX`` not: no currency), a unit only in capitals
#: (``5.00 EUR``, ``EUR 5.00``, ``KWD 5.000``): ``5 try`` or ``5 pen`` is
#: prose.
_CURRENCY_CODES = frozenset(
    "AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB "
    "BOV BRL BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CLF CLP CNY COP COU CRC "
    "CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD "
    "GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS "
    "KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK "
    "MNT MOP MRU MUR MVR MWK MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB "
    "PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP "
    "SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH "
    "UGX USD USN UYI UYU UYW UZS VED VES VND VUV WST XAD XAF XAG XAU XBA XBB "
    "XBC XBD XCD XCG XDR XOF XPD XPF XPT XSU XUA YER ZAR ZMW ZWG".split()
)


#: :data:`_CURRENCY_CODES` as one alternation, in capitals.
_CODES = "(?-i:" + "|".join(sorted(_CURRENCY_CODES)) + ")"


def _is_unit_part(part: str) -> bool:
    """``part`` is one unit (:data:`_UNITS`, :data:`_SI_UNITS`), in any case
    but a word's own spelling (:data:`_NOT_SI_UNITS`: ``ma``, never ``mA``),
    or a currency code in capitals (:data:`_CURRENCY_CODES`)."""
    if part in _CURRENCY_CODES or part.lower() in _UNITS:
        return True
    return part.lower() in _SI_UNITS and part not in _NOT_SI_UNITS


def usual_unit(unit: str) -> str:
    """``unit`` spelled the usual way (``mL`` for ``ml``, ``mg/dL`` for
    ``mg/dl``), each part of a compound one apart; one with no usual
    spelling (``mw``: ``mW`` or ``MW``) as it is."""
    whole = _UNITS.get(unit.lower())
    return whole or "/".join(_UNITS.get(p.lower(), p) for p in unit.split("/"))


#: Words :data:`_UNITS` holds that are no unit in prose, or whose case never
#: tells one unit from another (``5 in stock``, ``5 IN STOCK``; ``5 min``,
#: ``5 MIN``): they compare in any case. Every other unit keeps its case
#: (``Mg``/``mg``, ``mL``/``ML``, ``Ms``/``ms``, ``%``, ``\u00b0C``).
_PROSE_UNITS = frozenset(
    "in at on to of or by as is it no so up an be do go if my us we am pm per "
    "for sec min hr hrs day days wk wks week weeks mo month months yr yrs year "
    "years unit units ft mi lb lbs oz cc bpm".split()
)


def _unit_as_compared(unit: str) -> str:
    """``unit`` as values compare: its case kept, but for a word that is no
    unit in prose (:data:`_PROSE_UNITS`), with no space around its bars or
    products (``mg / kg`` is ``mg/kg``, never ``Mg / kg``)."""
    return unit.lower() if unit.lower() in _PROSE_UNITS else _joined(unit)


#: A sign a quantity may carry (``-5``, ``\u22125``, ``\u00b15``).
_SIGN = "[-+\u2212\u2013\u2014\u00b1]"


def _quantity_number(sign: str, spaced: bool = False) -> str:
    """A whole quantity's number (:data:`_QUANTITY_NUMBER`) its ``sign`` may
    go before, a space apart too with ``spaced`` (``+ 5``)."""
    gap = r"[^\S\n]*" if spaced else ""
    return (
        rf"(?:{sign}{gap})?(?:\d+/\d+(?!\d|/\d)"
        r"|(?:(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:\.\d+)?|\.\d+)"
        r"(?:[eE][-+\u2212]?\d+)?)"
    )


#: A whole quantity's number: its sign, thousands groups, decimals and
#: exponent with it (``\u2212123``, ``1,123``, ``1,234,567.89``, ``.5``,
#: ``1.5e3``, ``1.5e\u22123``), or a fraction (``1/2``, never a date's
#: ``12/16/2026``), one decimal point at most (``1.2.3`` is none). The runtime's values and the form latch read a number the same
#: way, so ``\u2212123 Mg`` and ``1.5e3 Mg`` keep their unit's case
#: wherever they are compared.
_QUANTITY_NUMBER = _quantity_number(_SIGN)

#: A whole number (:data:`_QUANTITY_NUMBER`): the only value a unit may follow.
_NUMBER = re.compile(_QUANTITY_NUMBER)

#: Where a quantity found in running text may start: never inside a longer
#: number or word, nor after a sign, a space apart or not, thousands
#: separator or fraction bar (``-123 Mg``, ``\u2212 123 Mg``, ``\u2013 123
#: Mg``, ``\u00b1123 Mg``, ``1,123 Mg``, ``1/123 Mg``), each of which makes it another
#: quantity. A comma after a word is a list's (``123 Mg,123 Mg``), never a
#: thousands separator.
#: A sign that stays its number's a space apart (``\u2212 123``, ``\u2013
#: 123``): :data:`_SIGN` but for an em dash, which a space apart is prose's
#: (``Total \u2014 123.00 \u20ac``).
_SPACED_SIGN = "[-+\u2212\u2013\u00b1]"

#: A currency amount's number, its sign a space apart or not (``EUR + 5``,
#: ``\u20ac - 5``): never an em dash, which before an amount is prose's
#: (``Total \u2014 \u20ac123.00``, ``\u2014\u20ac123.00``).
_AMOUNT_NUMBER = _quantity_number(_SPACED_SIGN, spaced=True)


def _tight(number: str) -> str:
    """``number`` with no space between its sign and its digits (``+ 5``
    reads ``+5``): one amount however it is spaced, its ``+`` its own
    (:func:`_plus_signed`)."""
    return re.sub(rf"^({_SPACED_SIGN})[^\S\n]+", r"\1", number)


#: A quantity's number, its sign a space apart or not (``+ 5 MW``, ``\u2212
#: 123 Mg``, ``+5 MW``, :data:`_QUANTITY_NUMBER`), read as one
#: (:func:`_tight`): ``+ 5 MW`` keeps its unit's case and is never part of a
#: rate (``+ 5 MW / 10 kg``) as ``+5 MW`` is, nor another quantity's ``5 MW``.
_SIGNED_NUMBER = _quantity_number(rf"(?:{_SPACED_SIGN}[^\S\n]+|{_SIGN})")


def _number_pattern(number: str) -> str:
    """``number`` (:func:`_tight`) as a pattern, its exponent letter in either
    case and its sign a space apart or not (``+ 5`` for ``+5``)."""
    sign = re.match(_SPACED_SIGN, number)
    head = rf"{re.escape(sign.group())}[^\S\n]*" if sign else ""
    rest = number[1:] if sign else number
    return head + re.escape(_number_as_compared(rest)).replace("e", "[eE]")


_QUANTITY_START = (
    r"(?<![\w./+\-\u2212\u2013\u2014\u00b1])(?<!\d,)"
    rf"(?<!{_SPACED_SIGN}[^\S\n])"
)

#: A currency sign, and a character a unit is spelled with.
_CURRENCY = "$\u20ac\u00a3\u00a5"
_UNIT_CHAR = rf"(?:[^\W\d_]|[%\u00b0{_CURRENCY}])"

#: What joins the parts of a compound unit: a bar (``mg/kg``) or a product
#: sign (``N\u00b7m``, ``N\u22c5m``, ``N\u2022m``, ``N*m``, ``N\u00d7m``).
_PRODUCT = "[\u00b7\u22c5\u2022*\u00d7]"
_UNIT_JOIN = f"(?:/|{_PRODUCT})"


def _unit_alternation() -> str:
    """Every unit (:data:`_UNITS`, :data:`_SI_UNITS`) as one pattern, in any
    case but a word's own spelling (:data:`_NOT_SI_UNITS`: ``as``, never
    ``As``), longest first, never the start of a longer word."""
    units = sorted({*_UNITS, *_SI_UNITS}, key=lambda u: (-len(u), u))
    words = sorted(_NOT_SI_UNITS - set(_UNITS), key=lambda u: (-len(u), u))
    alt, no = ("|".join(map(re.escape, group)) for group in (units, words))
    return rf"(?!(?-i:{no})(?!\w))(?i:{alt})(?![\w\u00b5\u03bc\u03a9])"


#: A bar or product a space apart, then a unit, perhaps after a number
#: (``125.0 N \u00b7 m``, ``\u20ac123.00 / kg``, ``5 mg / day``, ``5 mg /
#: 100 mL``): the quantity before it is part of a compound one or a
#: concentration, its denominator a leading decimal, a fraction or neither
#: (``5 mg / .5 L``, ``123 mg / 1/2 L``), in thousands groups (``123 mg /
#: 1,000,000 L``), perhaps with an exponent (``123 mg / 1e3 L``), its unit
#: any ISO 4217 code too (``5 EUR / 100 KWD``), or an amount after its
#: currency sign or code, signed or not (``12.00 EUR / $100``, ``12.00 EUR /
#: -$100``, ``12.00 EUR / $-100``, ``12 EUR / -USD 100``, ``12 EUR / USD
#: -100``, ``12 EUR / \u00b1GBP 10``: :data:`_SPACED_SIGN`), a number before a code or unit signed or
#: not too (``12.00 EUR / -100 USD``, ``5 mg / -100 mL``). Prose after a bar or a bullet
#: (``125.0 N / next line``, ``5 mg \u2022 Route: oral``, ``5 mg / 100
#: patients``) is none.
_SPACED_JOIN = (
    rf"[^\S\n]*{_UNIT_JOIN}[^\S\n]*(?:(?:{_SPACED_SIGN}?[^\S\n]*(?:\d+/\d+|\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?"
    r"|\d+(?:[.,]\d+)?|\.\d+)"
    rf"(?:[eE][-+\u2212]?\d+)?[^\S\n]*)?(?:{_unit_alternation()}"
    rf"|{_CODES}(?![^\W\d_]))"
    rf"|{_SPACED_SIGN}?[^\S\n]*(?:[{_CURRENCY}]|{_CODES}(?![^\W\d_]))[^\S\n]*"
    rf"{_SPACED_SIGN}?[^\S\n]*\.?\d)"
)

#: Where a quantity found in running text ends, after its unit: never inside
#: a longer or compound unit (``123 Mg/kg``, ``125.0 N\u00b7m``, ``123
#: Mg-h``, ``123 Mg.m``), though a sentence may end right after it (``123
#: Mg.``), or a footnote mark (``123 Mg*``). The page's read-back and the
#: count of the task's mentions both end it here.
_QUANTITY_END = rf"(?![\w/-]|{_PRODUCT}{_UNIT_CHAR}|\.\w|{_SPACED_JOIN}|[^\S\n]*%)"

#: A whole unit, a compound one whole however many parts it has, joined by
#: bars or products, a space apart or not when a unit follows (``Mg/kg/day``,
#: ``N\u00b7m``, ``kW*h``, ``mg / kg``, ``N \u00b7 m``).
_UNIT = (
    rf"{_UNIT_CHAR}+(?:(?:{_UNIT_JOIN}|[^\S\n]*{_UNIT_JOIN}[^\S\n]*"
    rf"(?={_unit_alternation()})){_UNIT_CHAR}+)*"
)


def _joined(unit: str) -> str:
    """``unit`` with no space around its bars or products (``mg / kg`` reads
    ``mg/kg``), each part's case kept."""
    return re.sub(rf"[^\S\n]*({_UNIT_JOIN})[^\S\n]*", r"\1", unit)


def _unit_pattern(unit: str) -> str:
    """``unit`` as a pattern, a space apart or not around its bars or
    products (``mg / kg`` for ``mg/kg``), each part in its own case."""
    parts = re.split(rf"({_UNIT_JOIN})", _joined(unit))
    return r"[^\S\n]*".join(map(re.escape, parts))


#: A number and the unit after it anywhere in a value, with or without a
#: space, a compound unit whole however many parts it has (``\u2212123 Mg
#: per shipment``, ``1,123 Mg``, ``5 mg/dL``, ``123 Mg/kg/day``, ``123 \u20ac
#: per shipment``), bounded as :data:`_QUANTITY_START` and
#: :data:`_QUANTITY_END` bound it.
_EMBEDDED_QUANTITY = re.compile(
    rf"{_QUANTITY_START}({_SIGNED_NUMBER})[^\S\n]*({_UNIT}){_QUANTITY_END}"
)

#: A quantity read as one part of a concentration may be (``5 mg`` and ``100
#: mL`` of ``5 mg / 100 mL``, and of ``5 mg/100 mL``), each part's unit in
#: its own case: bounded as :data:`_QUANTITY_END` bounds one, but for a bar
#: and another quantity after it, a space apart or not; the denominator may
#: start right after its numerator's unit or currency sign and bar (``5
#: mg/100 mL``, ``5 \u20ac/100 mL``).
_QUANTITY_PART = re.compile(
    rf"(?:{_QUANTITY_START}|(?<=[^\W\d_]/|[{_CURRENCY}]/))"
    rf"({_SIGNED_NUMBER})[^\S\n]*({_UNIT})"
    rf"(?![\w-]|/(?![^\S\n]*\.?\d)|{_PRODUCT}{_UNIT_CHAR}|\.\w)"
)

#: A concentration's numerator, a number and its unit, a compound one whole
#: (``5 kg\u00b7m / ``, ``5 N * m / ``), or a currency amount, its sign or
#: code before or after it, then its bar a space apart (``5 mg / ``, ``$5
#: /``, ``EUR 5 / ``, ``5 \u20ac / ``), ending where a quantity starts: that
#: quantity is the denominator (``100 mL`` of ``5 mg / 100 mL``), never one
#: alone.
_NUMERATOR_BAR = re.compile(
    rf"(?:{_SIGNED_NUMBER}[^\S\n]*{_unit_alternation()}"
    rf"(?:[^\S\n]*{_UNIT_JOIN}[^\S\n]*{_unit_alternation()})*"
    rf"|(?:[{_CURRENCY}]|{_CODES}(?![^\W\d_]))[^\S\n]*{_AMOUNT_NUMBER}"
    rf"|{_SIGNED_NUMBER}[^\S\n]*(?:[{_CURRENCY}]|{_CODES}(?![^\W\d_])))"
    r"[^\S\n]*/[^\S\n]*$"
)


def _denominator(text: str, start: int) -> bool:
    """The quantity at ``start`` in ``text`` is a concentration's denominator
    (:data:`_NUMERATOR_BAR`: ``100 mL`` of ``5 mg / 100 mL``)."""
    return _NUMERATOR_BAR.search(text, max(0, start - 64), start) is not None


#: An amount with its currency sign before it (``\u20ac123.00``,
#: ``\u2212\u20ac123.00``, ``-$5``), its sign before or after the currency
#: sign part of it and its number read whole (``$1,123.00``, ``\u20ac123.005``),
#: nothing after it that scales it or makes it a rate or product
#: (``\u20ac123.00k``, ``\u20ac123.00/kg``, ``\u20ac123.00 / kg``,
#: ``\u20ac123.00\u00b7kg``, ``\u20ac123.00%``, ``\u20ac123.00 %``):
#: ``\u20ac123.00`` is never inside any of them.
_PREFIX_QUANTITY = re.compile(
    rf"{_QUANTITY_START}({_SPACED_SIGN}?)[^\S\n]?([{_CURRENCY}])[^\S\n]*"
    rf"({_AMOUNT_NUMBER})"
    rf"(?![\w/%\u00b5\u03bc\u03a9]|{_PRODUCT}{_UNIT_CHAR}|[.,]\d|{_SPACED_JOIN}"
    r"|[^\S\n]*%)"
)

#: An amount with a currency code in capitals before it (``EUR 5.00``,
#: ``-EUR 5``, ``EUR \u22125``, :data:`_CURRENCY_CODES`), bounded as
#: :data:`_PREFIX_QUANTITY` bounds one: its code is its unit, so ``EUR
#: 5.00`` is never ``$5.00``.
_CODE_QUANTITY = re.compile(
    rf"{_QUANTITY_START}({_SPACED_SIGN}?)[^\S\n]?"
    rf"({_CODES})(?![^\W\d_])[^\S\n]*({_AMOUNT_NUMBER})"
    rf"(?![\w/%\u00b5\u03bc\u03a9]|{_PRODUCT}{_UNIT_CHAR}|[.,]\d|{_SPACED_JOIN}"
    r"|[^\S\n]*%)"
)

#: A currency amount (:data:`_PREFIX_QUANTITY`), its number read whole, with
#: something right after it that scales it or makes it a rate, product or
#: percentage (``$5%``, ``$5.00 %``, ``$5.00k``, ``$5 / kg``).
_SUFFIXED_AMOUNT = re.compile(
    rf"{_QUANTITY_START}({_SPACED_SIGN}?)[^\S\n]?([{_CURRENCY}])[^\S\n]*"
    rf"({_AMOUNT_NUMBER})(?![\d.,]\d|\d)"
    rf"(?=[\w/%\u00b5\u03bc\u03a9]|{_PRODUCT}{_UNIT_CHAR}|{_SPACED_JOIN}"
    r"|[^\S\n]*%)"
)


def _is_unit(unit: str) -> bool:
    """``unit`` is a unit (:data:`_UNITS`, an SI unit with or without its
    prefix: :data:`_SI_UNITS`), in any case, or a compound one of which a
    leading run or any part is (``mg/dL``, ``mmol/L/day``, ``Mg/kg/day``):
    its case is compared apart (:func:`_norm_value`)."""
    unit = _joined(unit)
    parts = re.split(_UNIT_JOIN, unit)
    runs = accumulate(unit.split("/"), lambda run, part: f"{run}/{part}")
    return any(map(_is_unit_part, (*runs, *parts)))


def _prefix_amount(match: re.Match[str]) -> str:
    """A currency amount (:data:`_PREFIX_QUANTITY`) as amounts compare: its
    sign, before or after its currency sign, first and a minus one way, then
    its currency sign and its number (``\u20ac\u2212123.00``,
    ``\u2013\u20ac123.00`` and ``-\u20ac123.00`` all read ``-\u20ac123.00``)."""
    return "".join(_amount_parts(match))


def _amount_parts(match: re.Match[str]) -> tuple[str, str, str]:
    """``(sign, currency, number)`` of a currency amount
    (:data:`_PREFIX_QUANTITY`), its sign first and a minus one way."""
    sign, currency, number = match.groups()
    number = _tight(number)
    if not sign and re.match(_SPACED_SIGN, number):
        sign, number = number[0], number[1:]
    sign = re.sub("[\u2212\u2013]", "-", sign)
    return sign, currency, _number_as_compared(number)


def _amount_key(match: re.Match[str]) -> tuple[str, str, Fraction | str]:
    """A currency amount (:data:`_PREFIX_QUANTITY`) as its worth compares:
    its own decimals are the same amount (``$5.00`` is ``$5``, ``\u20ac123``
    is ``\u20ac123.00``), never another (``\u20ac123.005``)."""
    sign, currency, number = _amount_parts(match)
    return sign, currency, _amount_of(number)


def same_amount(shown: str, value: str) -> bool:
    """``shown`` and ``value`` are each a currency amount alone, of one
    worth (:func:`_amount_key`: ``$5.00`` for ``$5``), never one with a
    suffix (``$5.00%``, ``$5.00k``): the runtime's read-back and the
    obligation matcher read an amount's decimals alike."""
    found = [
        _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(_squash(t))))
        for t in (shown, value)
    ]
    return all(found) and len({_amount_key(m) for m in found if m}) == 1


def suffixed_amount(value: str, text: str) -> bool:
    """``value``, a currency amount alone, shows in ``text`` with a suffix
    after it (:data:`_SUFFIXED_AMOUNT`), however its decimals are spelled
    (``$5%`` for ``$5.00``, ``$5.00 %`` for ``$5``): that is another
    quantity."""
    m = _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(_bare(value))))
    if not m:
        return False
    want = _amount_key(m)
    return any(_amount_key(f) == want for f in _SUFFIXED_AMOUNT.finditer(_squash(text)))


def amount_in_other_unit(value: str, text: str) -> bool:
    """``value``, a currency amount alone, shows its worth in ``text`` only
    under another unit or currency, its own sign never there (``5%``, ``5
    mg``, ``5 \u20ac`` for ``$5.00``): that is another quantity, whatever
    a match of its number alone would take."""
    m = _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(_bare(value))))
    if not m:
        return False
    sign, currency, number = _amount_parts(m)
    worth = _amount_of(f"{sign}{number}")
    return any(
        _currency_code(u) != _currency_code(currency) and _amount_of(n) == worth
        for n, u in _quantities(text)
    )


def _number_as_compared(number: str) -> str:
    """``number`` as values compare: its exponent letter in one case
    (``1.5E3`` reads ``1.5e3``)."""
    return number.replace("E", "e")


def _unit_case_differs(shown: str, value: str) -> bool:
    """``shown`` and ``value`` are one text but for the case of a unit after
    a number in it (``5 mg``, ``5 Mg``, ``\u2212123 Mg per shipment``, ``5
    mg / kg``) or of a URL's path, query or fragment (``https://a.test/Case``,
    ``https://a.test/case``), either quoted or ending a sentence
    (``"\u2212123 Mg per shipment."``, :func:`_bare`): ``Mg``, a megagram,
    is not ``mg``, whatever case the rest compares in (:func:`_norm_value`)."""
    a, b = _norm_value(_bare(shown)), _norm_value(_bare(value))
    return a != b and a.lower() == b.lower()


def _value_unit(text: str) -> tuple[str, str]:
    """``(number, unit)`` of a value that is a number and a unit, with or
    without a space between (``5 mg``, ``5Mg``, ``5 Mg/kg/day``), or a
    currency amount, its sign the number's (``\u20ac5``, ``\u2212$5``:
    :data:`_PREFIX_QUANTITY`), perhaps ending a sentence, the unit's case
    kept; else ``("", "")``."""
    value = _unquoted(_squash(text))
    # Its sign a space before its number its own (``+ 5 MW``, ``+ 5 EUR``):
    # ``+5``, never ``5`` (:data:`_SIGNED_NUMBER`).
    m = re.fullmatch(rf"({_SIGNED_NUMBER})[^\S\n]*({_UNIT})\.?", value)
    if m and _is_unit(m.group(2)):
        return _tight(m.group(1)), _joined(m.group(2))
    amount = _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", value))
    if amount:
        sign, currency, number = amount.groups()
        return _tight(f"{sign}{number}"), currency
    coded = _CODE_QUANTITY.fullmatch(re.sub(r"\.$", "", value))
    if coded:
        sign, code, number = coded.groups()
        return _tight(f"{sign}{number}"), code
    return "", ""


#: The ISO 4217 code a currency sign stands for where only one currency
#: spells it (``\u20ac``, ``\u00a3``): ``$`` and ``\u00a5`` each stand for
#: several (``USD``, ``CAD``, ``AUD``; ``JPY``, ``CNY``), so they stay as
#: they are and never match a code.
_SIGN_CODES = {"\u20ac": "EUR", "\u00a3": "GBP"}


def _currency_code(unit: str) -> str:
    """``unit``, a currency sign or code, as currencies compare: a sign one
    currency alone spells as its code (:data:`_SIGN_CODES`: ``\u20ac`` is
    ``EUR``), any other as it is."""
    return _SIGN_CODES.get(unit, unit)


def currency_of(text: str) -> str:
    """The currency of a value that is an amount alone, its sign or ISO 4217
    code before or after its number (``$`` of ``$5.00``, ``EUR`` of ``5.00
    EUR``, ``EUR 5.00``, ``\u20ac5.00`` and ``5 \u20ac``), as currencies
    compare (:func:`_currency_code`); else ``""``."""
    unit = _value_unit(text)[1]
    if unit in _CURRENCY_CODES or (unit and unit in _CURRENCY):
        return _currency_code(unit)
    return ""


def _plus_signed(number: str) -> bool:
    """``number`` (an amount's, its sign first: :func:`_value_unit`) has a
    ``+`` written before it, part of the value as typed (``+\u20ac100``),
    never one in its exponent (``1e+2``)."""
    return number.startswith("+")


def same_money(shown: str, value: str) -> bool:
    """``shown`` and ``value`` are each an amount alone of one currency
    (:func:`currency_of`) and one worth, however each spells it:
    ``\u20ac5.00`` is ``5.00 EUR``, never ``$5.00`` or ``USD 5.00``. A
    ``+`` before either number is part of it (:func:`_plus_signed`):
    ``+\u20ac100`` is ``+1e+2 EUR``, never ``1e+2 EUR``."""
    (a, unit_a), (b, unit_b) = (_value_unit(_bare(t)) for t in (shown, value))
    want = currency_of(_bare(value))
    return (
        bool(want and unit_a and unit_b)
        and currency_of(_bare(shown)) == want
        and _amount_of(a) == _amount_of(b)
        and _plus_signed(a) == _plus_signed(b)
    )


def money_count(value: str, text: str) -> int:
    """How many times running ``text`` shows ``value``, an amount alone of one
    currency (:func:`currency_of`), at its worth however each spells it, its
    sign or code before or after its number (``Paid \u20ac5.00`` for ``5.00
    EUR``, ``\u20ac1e+2`` for ``100 EUR``), never a concentration's
    denominator (:func:`_denominator`). A ``+`` before the number is part
    of it, one in an exponent never (``+\u20ac100`` is not ``1e+2 EUR``)."""
    core = _bare(value)
    want = currency_of(core)
    if not want:
        return 0
    number = _value_unit(core)[0]
    worth, plus = _amount_of(number), _plus_signed(number)
    # Never inside a URI (``https://a.test/?price=\u20ac5``): a link's
    # parameter is no amount shown, as :func:`spaced_quantities` reads one.
    squashed = _without_uris(_squash(text))
    found = [
        (m.start(), _tight(m.group(1)), m.group(2))
        for m in _EMBEDDED_QUANTITY.finditer(squashed)
    ] + [
        (m.start(), "".join(_amount_parts(m)[::2]), m.group(2))
        for pattern in (_PREFIX_QUANTITY, _CODE_QUANTITY)
        for m in pattern.finditer(squashed)
    ]
    return sum(
        _currency_code(unit) == want
        and _amount_of(n) == worth
        and _plus_signed(n) == plus
        and not _denominator(squashed, at)
        for at, n, unit in found
    )


def _amount(text: str) -> str:
    """A value that is a currency amount alone (``\u20ac123.00``,
    ``\u2212\u20ac123.00.``), as amounts compare (:func:`_prefix_amount`); else
    ``""``."""
    m = _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(_squash(text))))
    return _prefix_amount(m) if m else ""


def _quantities(text: str) -> list[tuple[str, str]]:
    """``(number, unit)`` of each quantity in ``text`` (:func:`_value_unit`
    for a value that is one, else each one in it: :data:`_EMBEDDED_QUANTITY`,
    a currency amount's sign first: :data:`_PREFIX_QUANTITY`), the unit's
    case kept, the number as numbers compare."""
    number, unit = _value_unit(text)
    if unit:
        return [(_number_as_compared(number), unit)]
    squashed = _squash(text)
    found = [
        (m.start(), _number_as_compared(_tight(m.group(1))), _joined(m.group(2)))
        for m in _EMBEDDED_QUANTITY.finditer(squashed)
        if _is_unit(m.group(2))
    ] + [
        (m.start(), f"{m.group(1)}{_number_as_compared(m.group(3))}", m.group(2))
        for pattern in (_PREFIX_QUANTITY, _CODE_QUANTITY)
        for m in pattern.finditer(squashed)
    ]
    return [(n, u) for _at, n, u in sorted(found)]


def _norm_value(text: str) -> str:
    """``text`` as values compare across saves (:func:`_norm_text`), but for
    each unit after a number in it, whose case is kept (``5 Mg``, ``\u2212123
    Mg per shipment``, each part of ``5 mg / 100 mL``): ``5 mg`` saved after
    ``5 Mg`` is another value, never a duplicate. A word that is no unit in
    prose (``5 in stock``, :data:`_PROSE_UNITS`) compares in any case. A
    currency amount alone reads as amounts compare, its sign first
    (``\u2212\u20ac123.00``: :func:`_amount`). Each URI is one token, read
    first (:func:`uri_as_compared`): nothing in its query (``?size=5MB&Mode=A``)
    is a quantity, and all after its scheme keeps its case (``urn:example:ABC``
    is not ``urn:example:abc``) but a host's or mail domain's."""
    amount = _amount(text)
    if amount:
        return amount
    number, unit = _value_unit(text)
    if unit:
        return f"{_number_as_compared(number)} {_unit_as_compared(unit)}"
    return _norm_running(text)


def _norm_running(text: str, fold: bool = True) -> str:
    """Running ``text`` as :func:`_norm_value` reads it, each URI
    (:func:`~openadapt.transducer_fields.iter_uri_spans`) as URIs compare and
    each quantity spaced one way, the rest in one case, or as it is without
    ``fold``: :func:`_folded_index` maps a place in one to that place in the
    other."""
    return "".join(f if fold else c for c, f in _norm_pieces(text))


def _norm_pieces(text: str) -> list[tuple[str, str]]:
    """``(as it is, in one case)`` of each piece of running ``text`` as
    :func:`_norm_running` reads it: a URI or a quantity one way both, the
    text between them folded."""
    return [(c, f) for c, f, _uri in _norm_parts(text)]


def _lined(text: str, tabs: bool = False) -> str:
    """``text`` squashed as :func:`_squash` does, but each run of space
    holding a line break one ``\n``, and with ``tabs`` one holding a tab one
    ``\t``: one length, so a place in one is that place in the other, and a
    ``Label<tab>value`` field still reads as one (``Reaction: :( |
    Ref\turn:demo:AX)``: :func:`~openadapt.transducer_fields.wrapper_closes`)."""

    def run(m: re.Match[str]) -> str:
        if set(LINE_BREAKS).intersection(m.group()):
            return "\n"
        return "\t" if tabs and "\t" in m.group() else " "

    return re.sub(r"\s+", run, str(text)).strip()


def _norm_parts(text: str) -> list[tuple[str, str, bool]]:
    """:func:`_norm_pieces`, each marked whether it is a URI. Each URI is
    read on ``text``'s own lines before they are joined into one
    (:func:`~openadapt.transducer_fields.iter_uri_spans`): a line's end
    ends a value there, so ``urn:example:file,`` of ``Ref:
    urn:example:file,`` then ``Status: Ready`` keeps its own ``,``, after
    any line break ``str.splitlines`` knows (``\r``, ``\u2028``, ``\x85``),
    and a tab field's label apart from its URI (``Ref\turn:demo:Z,`` keeps
    its ``,`` as ``Ref: urn:demo:Z,`` does)."""
    lined = _lined(text, tabs=True)
    squashed, out, at = re.sub(r"[\n\t]", " ", lined), [], 0
    for a, b in iter_uri_spans(lined):
        uri = uri_as_compared(squashed[a:b])
        out += [(c, f, False) for c, f in _quantity_pieces(squashed[at:a])]
        out.append((uri, uri, True))
        at = b
    return [*out, *((c, f, False) for c, f in _quantity_pieces(squashed[at:]))]


def _quantity_pieces(text: str) -> list[tuple[str, str]]:
    """:func:`_norm_pieces` of ``text``, holding no URL: each unit after a
    number (:data:`_QUANTITY_PART`), each part of a concentration too, in
    its own case both ways."""
    out, at = [], 0
    for m in _QUANTITY_PART.finditer(text):
        if _is_unit(m.group(2)):
            number = _number_as_compared(_tight(m.group(1)))
            unit = _unit_as_compared(m.group(2))
            between, quantity = text[at : m.start()], f"{number} {unit}"
            out += [(between, between.lower()), (quantity, quantity)]
            at = m.end()
    return [*out, (text[at:], text[at:].lower())]


def _folded_index(pieces: Sequence[tuple[str, str]]) -> list[int]:
    """For each place in ``pieces`` folded (:func:`_norm_pieces`), and its
    end, that place as it is: folding may lengthen a character (``\u0130``
    reads ``i\u0307``), so the two need not be one length."""
    index, at = [], 0
    for cased, folded in pieces:
        if len(cased) == len(folded):
            index += range(at, at + len(cased))
        else:
            for i, ch in enumerate(cased):
                index += [at + i] * len(ch.lower())
        at += len(cased)
    return [*index, at]


#: A URL whole: its scheme, its authority (``user@host:port``), then its
#: path, query and fragment.
_URL = re.compile(r"(?<![\w.+-])([a-z][a-z0-9+.-]*://)([^/?#\s]*)(\S*)", re.I)


def url_as_compared(url: str) -> str:
    """``url`` as URLs compare (RFC 3986): its scheme and host in one case,
    its user, port, path, query and fragment as they are
    (``HTTPS://A.TEST/Case`` reads ``https://a.test/Case``, never
    ``https://a.test/case``)."""
    m = _URL.fullmatch(url)
    if not m:
        return url
    user, at, host = m.group(2).rpartition("@")
    return f"{m.group(1).lower()}{user}{at}{host.lower()}{m.group(3)}"


def _ends_prose(text: str, start: int) -> bool:
    """A URI token at ``start`` that ends ``text`` unquoted ends running prose
    (``See https://a.test/Case!``), so a ``!`` or ``?`` after it is that
    sentence's end: never where it is all of ``text`` or a field's value
    (``https://a.test/?op=read!``, ``URL: https://a.test/?op=!``), whose
    ``!`` or ``?`` is its own."""
    before = text[:start].rstrip()
    return bool(before) and re.search(r"[\w)\]}]$", before) is not None


def _ends_prose_line(text: str, token: str) -> bool:
    """:func:`_ends_prose` for ``token``, a URI token ending ``text``, read on
    its own line, never on ``text`` flattened: ``URL\nhttps://a.test/?op=read!``
    shows the URL alone, its ``!`` its own."""
    # Every line break ``str.splitlines`` knows (``\u2028``, ``\u2029``,
    # ``\x0b``, ``\x0c``, ``\x85`` too) ends a line.
    line = _squash((str(text).strip().splitlines() or [""])[-1])
    return _ends_prose(line, len(line) - len(token))


def uri_as_compared(uri: str) -> str:
    """``uri`` as URIs compare (RFC 3986, RFC 8141): a URL as
    :func:`url_as_compared` reads it; any other its scheme in one case and a
    ``mailto`` address's domain too, the rest as it is (``URN:example:ABC``
    reads ``urn:example:ABC``, ``mailto:Help@EXAMPLE.test`` reads
    ``mailto:Help@example.test``)."""
    return url_as_compared(uri) if _URL.fullmatch(uri) else _uri_as_compared(uri)


def url_key(value: str) -> str:
    """``value``, one URL alone, perhaps quoted or ending a sentence, as URLs
    compare (:func:`url_as_compared`); else ``""``: never a compact row of
    two (``https://a.test/A|urn:demo:N7``), each URI of which
    (:func:`~openadapt.transducer_fields.iter_uri_spans`) shows in its own
    place and order, as text compares, nor one with more after it than
    what a URI's end never keeps (:data:`~openadapt.transducer_fields.
    _URI_TRAIL`: ``https://r.test/A|ready`` is no ``https://r.test/A``)."""
    core = _bare(value)
    spans = iter_uri_spans(core)
    single = (
        len(spans) == 1
        and spans[0][0] == 0
        and (spans[0][1] == len(core) or _URI_TRAIL.fullmatch(core, spans[0][1]))
    )
    return url_as_compared(core) if single and _URL.fullmatch(core) else ""


def urls_shown(value: str, text: str) -> bool:
    """Each URI in ``value``, a URL or a URN alike, stands alone in
    ``text``, each read whole as every check reads one (:func:`~openadapt.transducer_fields.
    iter_uri_spans`), after a space, an opening bracket or quote or a
    separator (:func:`~openadapt.transducer_fields.stands_alone`), as URLs compare
    (:func:`url_as_compared`): ``https://a.test/Case`` is not
    ``https://a.test/case``, nor inside ``?next=https://a.test/Case``,
    ``/https://a.test/Case`` or another URI
    (``data:text/plain,https://a.test/Case``), nor ``"https://a.test/P,"``,
    whose quotes make the ``,`` its own; each of a compact row too
    (``Site:https://a.test/P|Ref:https://b.test/A,``). A ``!`` or ``?``
    ending running prose ends its sentence (``See https://a.test/Case!``),
    never a query's own value (``?op=!`` is not ``?op=``). A URL ``value``
    is all of with its own last ``.`` (:func:`~openadapt.transducer_fields.
    _own_uri_end`: ``https://q.test/File.``) shows with it, quoted
    (``'https://q.test/File.'``) or not (:func:`~openadapt.
    transducer_fields.shows_whole_uri`), on one URL that stands alone,
    never its end from another inside a path (``https://q.test/File`` then
    ``/https://q.test/File.``)."""
    shown = set()
    own = _own_uri_end(value)
    own_shown = False  # one standalone URL shows it with its own end
    # Each line read apart, as a field's value shows a URL whole (``Ref:
    # https://a.test/P,`` holds ``https://a.test/P,``: :func:`~openadapt.
    # transducer_fields.iter_uri_spans`). A tab is kept: it parts a
    # ``Label<tab>value`` field from the one before it (``Reaction: :( |
    # Ref\thttps://r.test/AX)``), as :func:`~openadapt.transducer_fields.
    # wrapper_closes` reads the URI's own field.
    lines = [line for line in map(_tabs_kept, str(text).splitlines()) if line]
    for i, squashed in enumerate(lines):
        for start, end in iter_uri_spans(squashed):
            token = squashed[start:end]
            if not stands_alone(squashed, start):
                continue  # inside a path, never one alone
            shown.add(uri_as_compared(token))
            own_shown = own_shown or bool(
                own and uri_ends_as_asked(own, squashed, start, end)
            )
            last = i == len(lines) - 1 and end == len(squashed)
            if last and _ends_prose_line(text, token):
                # Unquoted, ending running prose, a ``!`` or ``?`` ends its
                # sentence; anywhere else it is the URL's own
                # (``"https://a.test/?op=read!"``, ``https://a.test/?op=read!``).
                bare = token.rstrip("!?")
                if not bare.endswith(_QUERY_ENDS):
                    shown.add(url_as_compared(bare))
    if own:
        # Shown whole with its own end (``'https://q.test/File.'``, ``See
        # https://q.test/File.``) on that same standalone URL.
        return own_shown
    core = _bare(value)
    # Every top-level URI of it, a URN as a URL, each read whole as in
    # ``text`` (:func:`~openadapt.transducer_fields.iter_uri_spans`): one
    # inside another URI of it (``data:text/plain,https://a.test/Case``) is
    # part of that one, and a compact pair two, each shown
    # (``https://a.test/A|urn:demo:N7`` is never ``https://a.test/A``).
    return shows_whole_uri(value, text) and all(
        uri_as_compared(core[a:b]) in shown for a, b in iter_uri_spans(core)
    )


#: Where a URL's query or fragment leaves a value empty: punctuation right
#: after one is that value (``?op=.``, ``?op=!``), never a sentence's end.
_QUERY_ENDS = ("=", "&", "?", "#")


def url_text_count(value: str, text: str) -> int:
    """How many times ``text`` shows ``value``, which holds a URI in running
    text (``Open https://a.test/Case``, ``Save urn:example:ABC``), each URI
    compared in place in its own case (:func:`_norm_value`), the rest in
    any case: never ``Open https://a.test/case (see https://a.test/Case)``
    nor ``urn:example:abc``, nor the start of ``Open
    https://a.test/Case/x``, nor one nested inside another URI
    (``https://b.test/?next=https://a.test/Case``,
    ``https://b.test/?refs=first,https://a.test/Case``,
    ``data:text/plain,https://a.test/Case``): each URI is read as a whole
    token first. A query left empty keeps the punctuation after it
    (``?op=.`` is not ``?op=``) but no closing quote, bracket or separator
    at its token's very end (``"https://a.test/?op="``): ``?op=;active=true``
    is another query. A URI ``value`` is all of with its own last ``.`` or
    ``)`` (:func:`~openadapt.transducer_fields._own_uri_end`:
    ``https://a.test/file.``) shows only with that end, never as
    ``https://a.test/file`` nor ``https://a.test/file.csv``, nor with the
    quote or bracket closing what wraps it for that end (:func:`_owns_end`:
    ``'urn:example:AX'`` is no ``urn:example:AX'``). Each URI of ``text``
    is read on its own line (:func:`_norm_parts`)."""
    own = _own_uri_end(value)
    core = own or _bare(value)
    ncore = _norm_value(core)
    uris = iter_uri_spans(ncore)
    starts = bool(uris) and uris[0][0] == 0
    ends = [ncore[a:b] for a, b in uris if b == len(ncore)]
    start = r"(?<![^\s(\[{<\"'`:|,;])" if starts else r"(?<![\w.-])"
    if ends and ends[0].endswith(_QUERY_ENDS):
        # ``?op=`` then ``.`` is ``?op=.``, another URL; a quote, bracket or
        # separator closes it only where its token ends (``?op=;active=true``
        # is another URL), perhaps before a sentence's end outside it
        # (``"https://a.test/?op=".``).
        end = r"(?=(?:[\"')\]}>,;]*|[\"')\]}>]+[.,;:!?]+)(?:\s|$))"
    elif ends:
        # A ``!`` or ``?`` right after the URI is its own (``"urn:example:ABC!".``
        # and ``urn:example:ABC! then`` are not ``urn:example:ABC``), as
        # :func:`_bare` reads one, but unquoted at the text's very end
        # (``See urn:example:ABC!``); a sentence's end after a quote is not.
        # A ``!`` or ``?`` after a sentence's ``,`` is no end either
        # (``urn:example:ABC,!`` is another URI): only after a closer.
        end = (
            r"(?=(?:[.,;:]*[)\]}>'\"][.,;:!?)\]}>'\"]*|[.,;:]+)?(?:\s|$)"
            r"|[!?]+$)"
        )
    else:
        end = r"(?![\w-]|\.\w)"
    normed = _norm_value(text)
    # The quantities of the value, each where it reads whole in it
    # (:func:`_whole_quantities`), found in the text's own case, so an
    # amount's code (``/ USD 100``) still reads as one, wherever folding
    # moved it (``\u0130\u015flem ... EUR 5 %``: :func:`_folded_index`).
    parts, cpieces = _norm_parts(text), _norm_pieces(core)
    pieces = [(c, f) for c, f, _uri in parts]
    cased = "".join(c for c, _f in pieces)
    ccore = "".join(c for c, _f in cpieces)
    # The text as shown, each line and tab field apart, where a wrapper's
    # closer is read (:func:`_owns_end`), each URI where it stands there
    # (``placed``), never at a place in ``cased``, whose quantities are
    # spaced one way (``5 mg / kg`` reads ``5 mg/kg``).
    shown = _lined(text, tabs=True)
    if "".join(f for _c, f in pieces) == normed:
        at = _folded_index(pieces)
        # Each URI as :func:`_norm_parts` read it, on its own line, where
        # it is folded, and nothing in one a quantity.
        tokens, masked, pos, placed = set(), "", 0, {}
        lined_uris = iter(iter_uri_spans(_lined(text, tabs=True)))
        for c, f, uri in parts:
            if uri:
                tokens.add((pos, pos + len(f)))
                placed[pos] = next(lined_uris)
            masked += "\x00" * len(c) if uri else c
            pos += len(f)
    else:  # not running text (an amount alone): one place each way
        cased, at, shown = normed, list(range(len(normed) + 1)), normed
        tokens, masked = set(iter_uri_spans(normed)), _without_uris(cased)
        placed = {a: (a, b) for a, b in tokens}
    if "".join(f for _c, f in cpieces) != ncore:
        ccore = ncore
    quantities = _whole_quantities(_without_uris(ccore))
    ends_at = dict(tokens)
    count = 0
    for m in re.finditer(rf"{start}{re.escape(ncore)}{end}", normed):
        rest = normed[m.end() :]
        prose_end = bool(ends) and re.fullmatch(r"[!?]+", rest) is not None
        if prose_end and not _ends_prose_line(text, normed[m.start() + uris[-1][0] :]):
            # A ``!`` or ``?`` after it ends the text: a sentence's end only
            # after running prose (:func:`_ends_prose`), else the URI's own.
            continue
        # Each URI of it is a whole URI there (:func:`~openadapt.
        # transducer_fields.iter_uri_spans`), never the start of a longer
        # one (``https://a.test/P?x=1``, ``'urn:example:ABC,'``), nor inside
        # another (``data:text/plain,https://a.test/Case``); a sentence's
        # ``!`` or ``?`` after the last aside.
        # A value's own last ``.`` (``https://a.test/file.``) its URI's there
        # too, quoted or not, but never with more after it.
        if not all(
            _owns_end(shown, placed, m, a, b, ends_at)
            if own and b == uris[-1][1]
            else (m.start() + a, m.start() + b) in tokens
            or (
                prose_end and b == len(ncore) and (m.start() + a, len(normed)) in tokens
            )
            for a, b in uris
        ):
            continue
        # And each quantity of it whole on this same occurrence: never after
        # a sign (``\u22125 kg to https://a.test/P``), nor a rate's numerator
        # (``https://a.test/P for 5 kg / 10 mL``), nor its denominator.
        here = at[m.start()]
        if quantities and at[m.end()] - here != len(ccore):
            continue  # its own case another length there: never the same
        if all(
            (q := pattern.match(masked, here + a)) is not None
            and q.end() == here + b
            and not _denominator(masked, here + a)
            for pattern, a, b in quantities
        ):
            count += 1
    return count


def _owns_end(
    shown: str,
    placed: Mapping[int, tuple[int, int]],
    m: re.Match[str],
    a: int,
    b: int,
    ends_at: Mapping[int, int],
) -> bool:
    """The URI token at ``m.start() + a`` of the folded text ``m`` matched
    ends between the value's URI ``(a, b)`` and the end of its match ``m``:
    what ``m`` reads past it is the value's own last ``.`` or ``)``
    (:func:`~openadapt.transducer_fields._own_uri_end`), never the quote or
    bracket closing what wraps the token (:func:`~openadapt.
    transducer_fields.wrapper_closes`: ``'urn:example:AX'`` holds no
    ``urn:example:AX'``), read on ``shown``, the text with its lines and
    tab fields apart, at the token's own span there (``placed``, by its
    folded start): no place in a text spaced another way (``5 mg / kg``
    read ``5 mg/kg``) ever indexes it."""
    at = m.start() + a
    end = ends_at.get(at, -1)
    if not m.start() + b <= end <= m.end():
        return False
    if end == m.end():
        return True
    start, stop = placed[at]
    return not wrapper_closes(shown, start, stop, stop + m.end() - end)


def _whole_quantities(text: str) -> list[tuple[re.Pattern[str], int, int]]:
    """``(pattern, start, end)`` of each quantity ``text`` reads whole: a
    number and its unit (:data:`_EMBEDDED_QUANTITY`), its sign a space
    before it or not (:data:`_SIGNED_NUMBER`: ``+ 5 EUR``), or an
    amount after its currency sign or code (:data:`_PREFIX_QUANTITY`,
    :data:`_CODE_QUANTITY`), never a concentration's denominator
    (:func:`_denominator`)."""
    return [
        (pattern, m.start(), m.end())
        for pattern in (_EMBEDDED_QUANTITY, _PREFIX_QUANTITY, _CODE_QUANTITY)
        for m in pattern.finditer(text)
        if (pattern is not _EMBEDDED_QUANTITY or _is_unit(m.group(2)))
        and not _denominator(text, m.start())
    ]


def uri_list(text: str) -> list[str]:
    """Every URI in ``text`` (:func:`~openadapt.transducer_fields.
    iter_uri_spans`: ``https://a.test/Case``, ``urn:example:ABC``,
    ``mailto:Help@example.test``), each time it is there, as URIs compare
    (:func:`uri_as_compared`)."""
    squashed = _squash(text)
    return [uri_as_compared(squashed[a:b]) for a, b in iter_uri_spans(squashed)]


def url_list(text: str) -> list[str]:
    """Every URL in ``text`` (:data:`_URL`), each time it is there, as URLs
    compare (:func:`url_as_compared`)."""
    return [url_as_compared(m.group()) for m in _URL.finditer(str(text))]


def has_url(value: str) -> bool:
    """``value`` holds a URL (:data:`_URL`)."""
    return _URL.search(str(value)) is not None


def has_own_url(value: str) -> bool:
    """``value`` holds a URL (:data:`_URL`) that is no part of another URI
    token in it (``data:text/plain,https://a.test/Case`` holds none: its
    URI is the ``data:`` one, compared whole,
    :func:`~openadapt.transducer_fields.iter_uri_spans`)."""
    squashed = _squash(value)
    enclosing = iter_uri_spans(squashed)
    return any(
        not any(a < m.start() < b for a, b in enclosing)
        for m in _URL.finditer(squashed)
    )


def _bare(text: str) -> str:
    """``text`` on one line (:func:`_squash`) without the quotes around all
    of it or the sentence end after it (``"\u2212123 Mg per shipment."``
    reads ``\u2212123 Mg per shipment``), its case kept. A URI ending it
    (:data:`_TAIL_URI`: ``https://a.test/?op=!``, ``urn:example:ABC!``)
    loses only a period: a ``!`` or ``?`` is its own, and so is a period
    right after a query's ``=``, ``&``, ``?`` or ``#`` (``?op=.``)."""
    once = _unquoted(_squash(text))
    if re.search(r"://\S*[=&?#]\.$", once):
        return once
    end = r"\.$" if _TAIL_URI.search(once) else r"[.!?]$"
    return _unquoted(re.sub(end, "", once).rstrip())


#: A URI token ending a text, a URL or a known scheme's
#: (:data:`~openadapt.transducer_fields._KNOWN_SCHEME`: ``urn:``,
#: ``mailto:``, ``doi:``), its last character a ``!`` or ``?``.
_TAIL_URI = re.compile(
    rf"(?<!\S)(?:[a-z][a-z0-9+.-]*://|{_KNOWN_SCHEME}:)\S*[!?]$", re.I
)


def _units(text: str) -> list[str]:
    """Each unit of a quantity in ``text`` (:func:`_quantities`), a word
    that is no unit in prose (``min``, ``in`` of ``5 in stock``) and a
    currency sign before its amount (``\u20ac123.00``) included, its case
    kept."""
    return [unit for _number, unit in _quantities(text)]


def _cased_units(text: str) -> list[str]:
    """Each unit after a number in ``text`` whose case is part of it
    (``Mg``, ``mL``, ``%``), never a word that is no unit in prose (``in``
    of ``5 in stock``, :data:`_PROSE_UNITS`)."""
    return [u for u in _units(text) if u.lower() not in _PROSE_UNITS]


def _without_uris(text: str) -> str:
    """``text`` with each URI in it (:func:`~openadapt.transducer_fields.
    iter_uri_spans`, ``data:text/plain,'$1234.00'`` whole) a run of NULs as
    long, never spaces: nothing in one is a quantity (``?price=\u20ac5``),
    nor does an amount join across it (``5 https://a.test/ EUR`` is no ``5
    EUR``)."""
    out, at = [], 0
    for a, b in iter_uri_spans(text):
        out += [text[at:a], "\x00" * (b - a)]
        at = b
    return "".join([*out, text[at:]])


def spaced_quantities(text: str) -> str:
    """``text`` with each quantity in it spaced one way, its number then one
    space then its unit, each case kept (``Dose 123Mg`` reads ``Dose 123
    Mg``): every check reads ``123Mg`` as ``123 Mg``, never as ``123 mg``.
    A URI stays as it is (``?size=5MB&Mode=A``, ``urn:example:5MB:Alpha``,
    :func:`~openadapt.transducer_fields.iter_uri_spans`): nothing in it is
    a quantity."""
    squashed, out, at = _squash(text), [], 0
    for a, b in iter_uri_spans(squashed):
        out += [_spaced(squashed[at:a]), squashed[a:b]]
        at = b
    return "".join([*out, _spaced(squashed[at:])])


def _spaced(text: str) -> str:
    """``text``, holding no URI, each quantity in it spaced one way
    (:func:`spaced_quantities`)."""
    out, at = [], 0
    for m in _EMBEDDED_QUANTITY.finditer(text):
        if _is_unit(m.group(2)):
            number = _tight(m.group(1))
            out += [text[at : m.start()], f"{number} {_joined(m.group(2))}"]
            at = m.end()
    return "".join([*out, text[at:]])


def _spaced_pattern(core: str) -> str:
    """``core`` as a pattern, each quantity in it with or without a space
    between its number and its unit (``123mg per shipment`` for ``123 mg per
    shipment``), every other character as it is."""
    squashed, out, at = _squash(core), [], 0
    for m in _EMBEDDED_QUANTITY.finditer(squashed):
        if _is_unit(m.group(2)):
            number = _number_pattern(_tight(m.group(1)))
            unit = _unit_pattern(m.group(2))
            out += [re.escape(squashed[at : m.start()]), rf"{number}[^\S\n]*{unit}"]
            at = m.end()
    return "".join([*out, re.escape(squashed[at:])])


def quantity_count(value: str, text: str) -> int:
    """How many times running ``text`` shows ``value``, a value holding a
    unit after a number (:func:`_cased_units`), whole and with each such
    unit in its own case, the rest in any case: never inside a signed,
    grouped or compound quantity (``-123 Mg``, ``1,123 Mg``, ``123 Mg/kg``,
    :data:`_QUANTITY_START`, :data:`_QUANTITY_END`) nor a part of a
    concentration (``5 mg`` or ``100 mL`` of ``5 mg / 100 mL``,
    :func:`_denominator`), and quoted or ending a
    sentence alike (:func:`_bare`). The page's read-back, the count of the
    task's mentions and the obligation matcher all read it here."""
    core = _bare(value)
    squashed = _squash(text)
    if not iter_uri_spans(core):
        # Never inside a URI (``https://a.test/?price=\u20ac5``), nor across
        # one (``5 https://a.test/ EUR``), as :func:`money_count` reads it.
        squashed = _without_uris(squashed)
    amount = _PREFIX_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(core)))
    if amount:
        # A currency amount alone, its sign part of it: ``\u20ac123.00`` is
        # never ``\u2212\u20ac123.00``, ``$1,123.00`` or ``\u20ac123.005``;
        # its own decimals are the same amount (``$5.00`` for ``$5``).
        want = _amount_key(amount)
        return sum(
            _amount_key(m) == want and not _denominator(squashed, m.start())
            for m in _PREFIX_QUANTITY.finditer(squashed)
        )
    coded = _CODE_QUANTITY.fullmatch(re.sub(r"\.$", "", _unquoted(core)))
    if coded:
        # An amount after its currency code (``EUR 5.00``), read as an amount
        # after its currency sign is.
        want = _amount_key(coded)
        return sum(
            _amount_key(m) == want and not _denominator(squashed, m.start())
            for m in _CODE_QUANTITY.finditer(squashed)
        )
    number, unit = _value_unit(core)
    if unit:
        # With or without a space: ``12345Mg`` is ``12345 Mg``.
        flags = re.I if unit.lower() in _PROSE_UNITS else 0
        found = (
            rf"{_QUANTITY_START}{_number_pattern(number)}[^\S\n]*{_unit_pattern(unit)}"
            rf"{_QUANTITY_END}"
        )
        return sum(
            not _denominator(squashed, m.start())
            for m in re.finditer(found, squashed, flags)
        )
    want = _norm_value(core)
    found = rf"{_QUANTITY_START}{_spaced_pattern(core)}{_QUANTITY_END}"
    return sum(
        _norm_value(m.group()) == want and not _denominator(squashed, m.start())
        for m in re.finditer(found, squashed, re.I)
    )


def has_quantity(value: str) -> bool:
    """``value`` holds a unit after a number, in whatever case it compares
    (``123 min``, ``5 in stock``, ``5 Mg``, :func:`_units`): it is found in
    running text only whole, as :func:`quantity_count` reads it, never
    inside a signed, grouped or compound quantity (``1,123 min``), nor a
    part of a concentration, spaced or tight (``5 mg/100 mL``,
    :data:`_QUANTITY_PART`), in another case."""
    core = _bare(value)
    return bool(_units(core)) or any(
        _is_unit(m.group(2)) for m in _QUANTITY_PART.finditer(_squash(core))
    )


def _amount_of(number: str) -> Fraction | str:
    """``number`` as amounts compare (``5.0`` is ``5``, ``1,000`` is
    ``1000``, ``1/2`` is ``0.5``, ``\u22125`` is ``-5``), or as it is
    when it is none (``\u00b15``)."""
    text = re.sub("[\u2212\u2013\u2014]", "-", number).replace(",", "")
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return number


def _cased_quantities(text: str) -> set[tuple[Fraction | str, str]]:
    """``(amount, unit)`` of each quantity in ``text`` (:func:`_quantities`)
    whose unit's case is part of it, never a word that is no unit in prose
    (``5 in stock``, :data:`_PROSE_UNITS`)."""
    return {
        (_amount_of(n), u)
        for n, u in _quantities(text)
        if u.lower() not in _PROSE_UNITS
    }


def unit_case_conflict(value: str, text: str) -> bool:
    """``text`` shows a quantity of ``value`` (:func:`_cased_quantities`)
    with its amount but its unit only in another case (``Dose: "5 Mg"
    instead of 1 mg`` for ``5 mg``, ``\u2212123 Mg per shipment | Tag: 1 mg``
    for ``\u2212123 mg per shipment``): whatever part of ``text`` a matcher
    takes for the value, it is another, even beside the value in its own
    case (``Dose: "5 Mg" instead of 5 mg``). Each quantity is paired with
    its own: another amount in the unit's own case (``1 mg``) never stands
    for it, and a value holding one amount in two cases (``Load 5 Mg;
    unload 5 mg``) shown as it is never conflicts with itself."""
    want = _cased_quantities(_bare(value))
    shown = _cased_quantities(_squash(text))
    for amount, folded in {(n, u.lower()) for n, u in want}:
        asked = {u for n, u in want if n == amount and u.lower() == folded}
        seen = {u for n, u in shown if n == amount and u.lower() == folded}
        # Any spelling the value never asked for (``"5 Mg" instead of 5
        # mg``), or one it asks for missing while another shows.
        if seen and (not seen <= asked or not asked <= seen):
            return True
    return False


def unit_label_key(label: str) -> str:
    """``label`` as labels compare (one line, one spelling of each character,
    NFC: ``Cafe\u0301`` is ``Caf\u00e9``, in any case as every label folds
    (:func:`~openadapt.transducer_fields.label_fold`: ``STRASSE`` is
    ``Stra\u00dfe``), without its separator), but for each unit it names in
    parentheses, wherever it is, whose case is kept: ``Weight (Mg) per
    shipment`` reads ``weight (Mg) per shipment``, never the ``Weight (mg)
    per shipment`` field's key."""
    label = unicodedata.normalize("NFC", str(label))
    text, out, at = _squash(label.replace("_", " ")).rstrip(" :="), [], 0
    for m in re.finditer(r"\(([^()]+)\)", text):
        unit = _squash(m.group(1))
        if _is_unit(unit):
            out += [label_fold(text[at : m.start()]), f"({unit})"]
            at = m.end()
    return "".join([*out, label_fold(text[at:])])


def has_cased_quantity(value: str) -> bool:
    """``value`` holds a unit after a number whose case is part of it
    (:func:`_cased_units`): it is found in running text only as
    :func:`quantity_count` reads it."""
    return bool(_cased_units(_bare(value)))
