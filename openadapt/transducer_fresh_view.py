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

   When the instruction also asks for actions whose record leaves the list
   once done (send, submit, clear ...), each action the written values
   can't show needs a confirmation proof as well: a confirmation seen at
   submit time and an observed reload of the same list showing the pinned
   item gone (:mod:`openadapt.transducer_confirmation_proof`).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from openadapt.transducer_confirmation_proof import (
    EffectObligation,
    effects_to_prove,
    evaluate_confirmation_proof,
    proof_refusal,
)
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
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
    if result.get("verified") is False:
        # The check's own words may quote a URL or a record; they never
        # reach the agent, a log or a receipt.
        return "the check refused"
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
    effects: Sequence[EffectObligation] = (),
    instruction: str = "",
    commit_indices: Collection[int] | None = None,
) -> SaveEvidenceVerdict:
    """Whether ``result`` (a verifier's answer or a verification frame) may
    verify a save against ``obligations``. ``observed`` holds the fetches the
    runtime's observer saw while that check ran; a ``fresh_view`` entry in
    ``result`` is ignored. ``effects`` are the instruction's value-less
    actions: each one the written values can't show
    (:func:`effects_to_prove`) needs a confirmation proof whose reload the
    observer saw and that names one of ``commit_indices``, on top of the
    read-back of any written values."""

    refusal = readback_refusal(result) or proof_refusal(result, instruction)
    if refusal is not None:
        return SaveEvidenceVerdict(False, refusal)
    view = fresh_view_from_observed(observed, agent_session=agent_session)
    if view is None:
        return SaveEvidenceVerdict(
            False,
            "the read-back is not a fresh view: the runtime observed no server read "
            "while the check ran",
        )
    required = [o for o in obligations if o.required]
    writes = any(o.kind == "write" for o in required)
    to_prove = effects_to_prove(effects, writes, [o.expected_value for o in required])
    proof_reason = ""
    if to_prove:
        proof = evaluate_confirmation_proof(
            to_prove,
            result,
            instruction,
            observed=observed,
            commit_indices=commit_indices,
        )
        if not proof.ok:
            return SaveEvidenceVerdict(
                False,
                ("the written values can't show every action, and " if writes else "")
                + proof.reason,
                view,
                missing=list(proof.missing),
            )
        if not writes:
            return SaveEvidenceVerdict(True, proof.reason, view)
        proof_reason = f"; {proof.reason}"
    text = result.get("readback_text")
    if not isinstance(text, str) or not text.strip():
        return SaveEvidenceVerdict(False, "the fresh view has no read-back text", view)
    if not writes:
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
        f"{len(required)} required value(s)" + proof_reason,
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
    token = re.compile(rf"(?<![\w.-]){re.escape(want)}(?![\w-]|\.\w)")
    return token.search(_norm(text)) is not None


def value_in_confirmed_writes(
    expected: str, confirmed: Sequence[str], pinned: Sequence[str] = ()
) -> bool:
    """``expected`` is a pinned identity value, or sits whole inside a value
    the agent wrote and later saw on a saved screen: ``units 1`` is not met
    by ``units 12``."""

    want = _norm(expected)
    if not want:
        return False
    if any(want == _norm(p) for p in pinned):
        return True
    return any(has_whole_token(want, v) for v in confirmed)


def evaluate_reopened_record(
    obligations: Sequence[CompiledFieldObligation],
    readback_text: str,
    confirmed: Sequence[str],
    pinned: Sequence[str],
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
    no record to reopen, so this never verifies.
    """

    pins = [str(p).strip() for p in pinned if str(p).strip()]
    if not pins:
        return SaveEvidenceVerdict(False, "no record identity was pinned to reopen")
    saved = _norm(readback_text or "")
    if not saved or not all(has_whole_token(p, saved) for p in pins):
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
