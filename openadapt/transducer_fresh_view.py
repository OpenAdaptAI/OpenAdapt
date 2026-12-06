"""Decide whether a read-back may verify a save.

A save is VERIFIED only when the saved record was seen again in a fresh view
and that view shows every value the instruction asked to be written:

1. The view is fresh. Either the read-back records the server fetch that
   produced it (``fresh_view={"kind": "server_reload", "fetches": [...]}``,
   each fetch with a URL and a 2xx status), or it was read in a separate
   session (``fresh_view={"kind": "separate_session", "session": "<id>"}``),
   or the pinned record was reopened on screen after the save the way a
   careful person checks it (``reopened_record``, see
   :func:`evaluate_reopened_record`). A same-screen read of the form that
   was just filled, an optimistic UI, a toast or a wire receipt is not a
   fresh view. OpenAdapt checks the shape of server-fetch evidence, not how
   it was gathered: the caller that reloads the record is the one that must
   observe the fetch (for example from the browser's network events).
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
from typing import Any, Literal

from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

__all__ = [
    "FreshView",
    "SaveEvidenceVerdict",
    "evaluate_reopened_record",
    "evaluate_save_evidence",
    "fresh_view_of",
    "has_whole_token",
    "readback_refusal",
    "value_in_confirmed_writes",
]


@dataclass(frozen=True)
class FreshView:
    kind: Literal["server_reload", "separate_session", "reopened_record"]
    evidence: tuple[str, ...]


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


def fresh_view_of(result: Any) -> FreshView | None:
    """The fresh view a read-back declares, or ``None`` when it declares none
    or its evidence is malformed. A ``reopened_record`` view is never taken
    from a read-back: only :func:`evaluate_reopened_record` grants one."""

    if not isinstance(result, Mapping):
        return None
    view = result.get("fresh_view")
    if not isinstance(view, Mapping):
        return None
    kind = view.get("kind")
    if kind == "server_reload":
        fetches = view.get("fetches")
        if not isinstance(fetches, Sequence) or isinstance(fetches, (str, bytes)):
            return None
        good = tuple(
            f"{f.get('method') or 'GET'} {f.get('url')} {int(f.get('status'))}"
            for f in fetches
            if isinstance(f, Mapping)
            and str(f.get("url") or "").strip()
            and _status_ok(f.get("status"))
        )
        return FreshView("server_reload", good) if good else None
    if kind == "separate_session":
        session = str(view.get("session") or view.get("session_id") or "").strip()
        return FreshView("separate_session", (session,)) if session else None
    return None


def readback_refusal(result: Any) -> str | None:
    """Why ``result`` can't stand for the saved record at all (no read-back,
    the check refused, a toast, an editable form), or ``None``."""

    if not isinstance(result, Mapping):
        return "the check returned no read-back of the saved record"
    if result.get("verified") is False:
        why = str(result.get("reason") or "").strip()
        return "the check refused" + (f": {why[:300]}" if why else "")
    if result.get("is_toast") is True or result.get("toast") is True:
        return "the read-back is a toast, not the record"
    if result.get("is_editable") is True or result.get("editable") is True:
        return "the read-back is an editable form"
    return None


def evaluate_save_evidence(
    obligations: Sequence[CompiledFieldObligation], result: Any
) -> SaveEvidenceVerdict:
    """Whether ``result`` (a verifier's answer or a verification frame) may
    verify a save against ``obligations``."""

    refusal = readback_refusal(result)
    if refusal is not None:
        return SaveEvidenceVerdict(False, refusal)
    view = fresh_view_of(result)
    if view is None:
        return SaveEvidenceVerdict(
            False,
            "the read-back is not a fresh view: no server fetch or separate session "
            "was recorded for it",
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
