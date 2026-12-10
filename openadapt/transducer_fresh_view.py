"""Decide whether a read-back may verify a save.

A save is VERIFIED only when the saved record was seen again in a fresh view
and that view shows every value the instruction asked to be written:

1. The view is fresh, and the runtime saw it happen. Either, while the
   check that produced the read-back ran, the runtime's own fetch observer
   (attached at wrap time, ``fetch_observer=``) recorded at least one read
   (``GET``) the server answered with a 2xx status, not from a cache (a
   fetch from a session other than the agent's counts as a separate
   session); or the runtime itself saw the pinned record reopened on screen
   after the save the way a careful person checks it (``reopened_record``,
   see :func:`evaluate_reopened_record`). Anything a caller puts in the
   read-back itself, such as a ``fresh_view`` entry, is ignored: a
   same-screen read of the form that was just filled, an optimistic UI, a
   toast, a wire receipt or a fabricated fetch list never makes a view
   fresh. Without an observer, only the reopened record can verify a save.
2. The read-back is not an editable form or a toast, and the verifier that
   produced it did not refuse (``verified`` is not ``False``).
3. At least one required ``write`` obligation exists, and every required
   obligation (the written values and the identity of the record they go to)
   is proven on the read-back by the shared strict matcher (on a reopened
   record, each written value must be one the agent saved and then saw
   again there). Facts only mentioned in the instruction or in a document
   are not required, so they can neither block nor grant VERIFIED.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from openadapt.transducer_fields import (
    current_fields,
    holds_reader_mark,
    mask_uris_but,
    shows_whole_uri,
    uris_of,
    without_history_fields,
    without_sub_entities,
)
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
    field_values_only,
    identity_contradicted,
    identity_scope,
)
from openadapt.transducer_quantity import (
    _norm_value,
    _squash,
    _unquoted,
    has_own_url,
    has_quantity,
    money_count,
    quantity_count,
    url_key,
    url_text_count,
    urls_shown,
)

__all__ = [
    "FetchObserver",
    "FreshView",
    "ObservedFetch",
    "SaveEvidenceVerdict",
    "evaluate_reopened_record",
    "evaluate_save_evidence",
    "fresh_view_from_observed",
    "has_whole_token",
    "readback_refusal",
    "value_in_confirmed_writes",
]


@dataclass(frozen=True)
class FreshView:
    kind: Literal["server_reload", "separate_session", "reopened_record"]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class ObservedFetch:
    """One request the runtime's fetch observer saw, with its wall-clock time
    (``time.time()``) and the session that sent it."""

    method: str
    url: str
    status: int
    at: float
    from_cache: bool = False
    session: str = ""


@runtime_checkable
class FetchObserver(Protocol):
    """Reports the requests it saw between two ``time.time()`` instants.

    ``agent_session`` names the agent's own session; a fetch from any other
    session is a separate-session read.
    """

    agent_session: str

    def fetches_between(self, start: float, end: float) -> Sequence[ObservedFetch]: ...


@dataclass
class SaveEvidenceVerdict:
    ok: bool
    reason: str
    fresh_view: FreshView | None = None
    verified_ids: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _status_ok(status: Any) -> bool:
    try:
        return 200 <= int(status) < 300
    except (TypeError, ValueError):
        return False


# Background loads of page assets, never a read of a record.
_STATIC_ASSET_SUFFIXES = (
    ".js",
    ".mjs",
    ".cjs",
    ".css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".webp",
    ".avif",
    ".bmp",
    ".tif",
    ".tiff",
    ".cur",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp4",
    ".webm",
    ".mp3",
    ".wav",
    ".ogg",
    ".wasm",
)


def _is_static_asset(url: str) -> bool:
    try:
        path = urlsplit(url.strip()).path
    except ValueError:
        return False
    return path.lower().endswith(_STATIC_ASSET_SUFFIXES)


def fresh_view_from_observed(
    fetches: Sequence[ObservedFetch] | None, *, agent_session: str = ""
) -> FreshView | None:
    """A fresh view from fetches the runtime observed, or ``None``.

    Only reads (``GET``) answered 2xx, not from a cache and not of a static
    asset (a script, stylesheet, image or font) count. Any of them from a
    session other than ``agent_session`` makes it a separate session.
    """

    good = [
        f
        for f in fetches or ()
        if isinstance(f, ObservedFetch)
        and f.method.upper() == "GET"
        and _status_ok(f.status)
        and not f.from_cache
        and f.url.strip()
        and not _is_static_asset(f.url)
    ]
    if not good:
        return None
    evidence = tuple(f"{f.method.upper()} {f.url} {int(f.status)}" for f in good)
    if any(f.session and f.session != agent_session for f in good):
        return FreshView("separate_session", evidence)
    return FreshView("server_reload", evidence)


def readback_refusal(result: Any) -> str | None:
    """Why ``result`` can't stand for the saved record at all (no read-back,
    the check refused, a toast, an editable form), or ``None``."""

    if not isinstance(result, Mapping):
        return "the check returned no read-back of the saved record"
    if result.get("verified", True) is not True:  # ``"false"``, ``0``, ``None``
        why = str(result.get("reason") or "").strip()
        return "the check refused" + (f": {why[:300]}" if why else "")
    if result.get("is_toast") or result.get("toast"):
        return "the read-back is a toast, not the record"
    if result.get("is_editable") or result.get("editable"):
        return "the read-back is an editable form"
    return None


def evaluate_save_evidence(
    obligations: Sequence[CompiledFieldObligation],
    result: Any,
    observed: Sequence[ObservedFetch] | None = None,
    *,
    agent_session: str = "",
) -> SaveEvidenceVerdict:
    """Whether ``result`` (a verifier's answer or a verification frame) may
    verify a save against ``obligations``. ``observed`` holds the fetches the
    runtime's observer saw while that check ran; a ``fresh_view`` entry in
    ``result`` is ignored."""

    refusal = readback_refusal(result)
    if refusal is not None:
        return SaveEvidenceVerdict(False, refusal)
    view = fresh_view_from_observed(observed, agent_session=agent_session)
    if view is None:
        return SaveEvidenceVerdict(
            False,
            "the read-back is not a fresh view: the runtime observed no server read "
            "while the check ran",
        )
    text = result.get("readback_text")
    if not isinstance(text, str) or not text.strip():
        return SaveEvidenceVerdict(False, "the fresh view has no read-back text", view)
    required = [o for o in obligations if o.required]
    if not any(o.kind == "write" for o in required):
        return SaveEvidenceVerdict(
            False,
            "the instruction names no value to write, so a read-back can't show the save",
            view,
        )
    diff = diff_readback_against_obligations(required, text)
    if not diff.all_verified:
        missing = [f"{o.label}: {o.expected_value}" for o in diff.missing_obligations]
        return SaveEvidenceVerdict(
            False,
            "the fresh view doesn't show " + "; ".join(missing[:6]),
            view,
            list(diff.verified_ids),
            missing,
        )
    return SaveEvidenceVerdict(
        True,
        f"a fresh {view.kind.replace('_', ' ')} of the saved record shows all "
        f"{len(required)} required value(s)",
        view,
        list(diff.verified_ids),
    )


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def has_whole_token(value: str, text: str) -> bool:
    """``value`` appears in ``text`` as a whole token (both normalized): MRN
    ``12`` is not found inside ``MRN 123``, nor ``units 1`` inside ``units 12``."""

    want = _norm(value)
    if not want:
        return False
    if not shows_whole_uri(value, text):
        return False  # ``https://kb.test/file`` is never ``https://kb.test/file.``
    if has_own_url(value):
        # Each URL in it stands alone, its path, query and fragment in their
        # own case (``https://a.test/Case`` is not ``https://a.test/case``):
        # :func:`~openadapt.transducer_quantity.urls_shown`.
        if not urls_shown(value, text):
            return False
        if url_key(value):
            return True
        # The text around it too, each URL compared in place in its own
        # case (:func:`~openadapt.transducer_quantity.url_text_count`):
        # ``Open https://a.test/Case`` is never ``Open https://a.test/case
        # (see https://a.test/Case)``, nor the start of ``Open
        # https://a.test/Case/x``; a quantity beside it too, never ``Send 5
        # kg to https://a.test/Path`` in ``Send 5 kg to
        # https://a.test/Path?x=1 then see https://a.test/Path``.
        if not url_text_count(value, text):
            return False
        if not has_quantity(value):
            return True
    else:
        # Never inside a URL (``https://a.test/?id=123456``): a link's
        # parameter is no value written. A URI the value is or holds
        # (``mailto:help@example.test``, ``tel:123456``, ``urn:example:ABC``)
        # shows whole, in its own case, but for its scheme, and so does one
        # a URL is part of (``data:text/plain,https://a.test/Case``).
        wanted = uris_of(value)
        if not wanted <= uris_of(text):
            return False
        text = mask_uris_but(text, wanted)
        if wanted:
            # Each URI compared in place in its own case, read whole
            # (:func:`~openadapt.transducer_quantity.url_text_count`): ``Move
            # urn:example:ABC to urn:example:abc`` is never ``Move
            # urn:example:abc to urn:example:ABC``, nor ``Move
            # urn:example:ABC! to urn:example:ABC`` the start of ``Move
            # urn:example:ABC! to urn:example:ABC! then see urn:example:ABC``,
            # with a quantity beside it or not.
            if not url_text_count(value, text):
                return False
            if not has_quantity(value):
                return True
    if has_quantity(value):
        # A unit after a number, in its own case, read whole: ``\u2212123 mg
        # per shipment`` is not ``\u2212123 Mg per shipment``, nor ``123 Mg``
        # part of ``1,123 Mg`` (:func:`quantity_count`).
        return quantity_count(value, text) > 0
    return _token_in(want, _norm(text))


def _word(ch: str) -> bool:
    """``ch`` is a word character, as ``\\w`` reads one."""
    return ch.isalnum() or ch == "_"


def _token_in(want: str, text: str) -> bool:
    """``want`` appears in ``text`` with no word character, ``.`` or ``-``
    right before it, nor a word character, ``-``, or ``.`` then a word
    character right after it: compared as strings, never compiled as a
    pattern, so no value is kept in :mod:`re`'s cache."""
    at = text.find(want)
    while at >= 0:
        end = at + len(want)
        before = text[at - 1] if at else ""
        after, then = text[end : end + 1], text[end + 1 : end + 2]
        if not (
            (before and (_word(before) or before in ".-"))
            or (after and (_word(after) or after == "-"))
            or (after == "." and then and _word(then))
        ):
            return True
        at = text.find(want, at + 1)
    return False


def value_in_confirmed_writes(
    expected: str, confirmed: Sequence[str], pinned: Sequence[str] = ()
) -> bool:
    """``expected`` is a pinned identity value, or sits whole inside a value
    the agent wrote and later saw on a saved screen: ``units 1`` is not met
    by ``units 12``. One holding what the reader writes into the text
    (:func:`~openadapt.transducer_fields.holds_reader_mark`) is never met:
    a screen never shows the reader's marks, nor is one met by a confirmed
    value holding one."""

    want = _norm(expected)
    if not want or holds_reader_mark(expected):
        return False
    # Nor is one met by a confirmed value holding one (``Active\x00B`` for
    # ``Active``): no screen showed it.
    confirmed = [v for v in confirmed if not holds_reader_mark(v)]
    # A pin as values compare, a URI in its own case (:func:`_norm_value`):
    # ``urn:example:abc`` is never ``urn:example:ABC``.
    if any(_norm_value(_squash(expected)) == _norm_value(_squash(p)) for p in pinned):
        return True
    if not any(ch.isalnum() for ch in expected):
        # Punctuation alone (``/``): exactly that, never ``/!``.
        core = _unquoted(_squash(expected))
        return any(_unquoted(_squash(v)) == core for v in confirmed)
    # ``expected`` as written, a unit's case kept (:func:`has_whole_token`),
    # or one amount spelled two ways, alone or in running text (``\u20ac5.00``
    # and ``Paid \u20ac5.00`` for ``5.00 EUR``), as
    # :func:`~openadapt.transducer_obligations.field_value_matches` reads it.
    # A ``+`` written before the number is part of the value (``+\u20ac123.00``
    # is not ``\u20ac123.00``), one in an exponent never (``1e+2 EUR``):
    # :func:`~openadapt.transducer_quantity.money_count`.
    return any(
        has_whole_token(expected, v) or money_count(expected, v) for v in confirmed
    )


def evaluate_reopened_record(
    obligations: Sequence[CompiledFieldObligation],
    readback_text: str,
    confirmed: Sequence[str],
    pinned: Sequence[str] | Mapping[str, str],
) -> SaveEvidenceVerdict:
    """Whether the pinned record, reopened on screen after the save, verifies it.

    This is the check a careful operator does: after the save the form is
    closed, the screen shows the record the caller pinned (every pinned
    identity value), and each value the instruction asked to be written is
    seen there again. ``confirmed`` are the values the agent typed into the
    saved form and later saw on such a screen, either whole in its saved
    text or in the same field of a form the read-back provider marks
    ``reopened`` (loaded again after the save and untouched since); a pinned
    identity value never stands for a written one. The caller passes only a
    read-back that :func:`readback_refusal` accepts; a form still
    holding typed values, a value typed after the save, or a fact only
    mentioned in a document never counts. Without a pinned identity there is
    no record to reopen, so this never verifies. ``pinned`` given by key
    (``{"patient": "Ada Quill", "date_of_birth": "1959-08-03"}``) lets a
    label naming one key head the record with another pinned value
    (``Ada Quill DOB: 1959-08-03``: :func:`~openadapt.
    transducer_obligations.field_values_only`); a list of values never.
    """

    keyed = (
        {str(k): str(v) for k, v in pinned.items()}
        if isinstance(pinned, Mapping)
        else {}
    )
    values = keyed.values() if isinstance(pinned, Mapping) else pinned
    pins = [str(p).strip() for p in values if str(p).strip()]
    if not pins:
        return SaveEvidenceVerdict(False, "no record identity was pinned to reopen")
    saved = _norm(readback_text or "")
    # The text as shown, a unit's case kept (:func:`has_whole_token`), but
    # for its past fields (``Previous Ref = urn:example:ABC``), which name
    # no record now. A pin shows in a field's value or in text no field
    # holds, never in a label (``Batch ID: B`` shows no ``Batch``), but a
    # heading before a label naming its value's key (``Ada Quill DOB:
    # 1959-08-03``): :func:`~openadapt.transducer_obligations.field_values_only`.
    # A sub-entity's own identity (``Owner``'s ``ID: S02`` beside ``A01``)
    # names no record beside the one it is of (:func:`~openadapt.
    # transducer_fields.without_sub_entities`), nor shows a pin for it.
    current = without_history_fields(
        current_fields(without_sub_entities(readback_text or ""))
    )
    # Values as they compare, a URI in its own case (:func:`_norm_value`):
    # ``Batch ID: urn:demo:x`` is another record than ``urn:demo:X``.
    shown = field_values_only(
        current,
        keyed,
        lambda v, p: _norm_value(_squash(v)) == _norm_value(_squash(p)),
    )
    # A pin holding what the reader writes into the text (the barrier
    # between fields' values ``\x00``, a URI's mask ``\x01``) is never read
    # off it: shown nowhere.
    if not saved or not all(
        not holds_reader_mark(p) and has_whole_token(p, shown) for p in pins
    ):
        return SaveEvidenceVerdict(False, "the screen doesn't show the pinned record")
    view = FreshView("reopened_record", tuple(pins))
    required = [o for o in obligations if o.required]
    if not any(o.kind == "write" for o in required):
        return SaveEvidenceVerdict(
            False,
            "the instruction names no value to write, so a read-back can't show the save",
            view,
        )
    verified: list[str] = []
    missing: list[str] = []
    for ob in required:
        if ob.kind == "write":
            # A written value is proven only by a confirmed write: a pinned
            # MRN ``5`` never stands for ``Dose = 5``.
            ok = value_in_confirmed_writes(ob.expected_value, confirmed)
        elif ob.kind == "record_identity":
            # A pin stands for it as a token only in text no field holds
            # (:func:`~openadapt.transducer_obligations.identity_scope`); in
            # a field, only as the whole value of one that may show it, as
            # the fresh view reads it (``Ref: N7``, never ``Customer Ref: N7
            # West``, ``Note: A`` for ``with Ref 'A'`` nor ``Note: Alpha``
            # for ``named 'Alpha'`` and ``Set Note to 'Alpha'``); and never
            # where a current field names another record (``Ref:
            # urn:example:abc`` for a pinned ``urn:example:ABC``).
            pinned_here = value_in_confirmed_writes(
                ob.expected_value, (), pins
            ) and has_whole_token(
                ob.expected_value, identity_scope(ob, current, required)
            )
            ok = (
                pinned_here
                or diff_readback_against_obligations(
                    [ob], readback_text, written=required
                ).all_verified
            ) and not identity_contradicted(ob, readback_text)
        else:
            ok = (
                value_in_confirmed_writes(ob.expected_value, (), pins)
                or diff_readback_against_obligations([ob], readback_text).all_verified
            )
        if ok:
            verified.append(ob.field_id)
        else:
            missing.append(f"{ob.label}: {ob.expected_value}")
    if missing:
        return SaveEvidenceVerdict(
            False,
            "the reopened record doesn't show " + "; ".join(missing[:6]),
            view,
            verified,
            missing,
        )
    return SaveEvidenceVerdict(
        True,
        f"the pinned record, reopened after the save, shows all {len(required)} "
        "required value(s)",
        view,
        verified,
    )
