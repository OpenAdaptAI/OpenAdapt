"""Decide whether a read-back may verify a save.

A save is VERIFIED only when the saved record was seen again in a fresh view
and that view shows every value the instruction asked to be written:

1. The view is fresh, and the runtime saw it happen. While the check that
   produced the read-back ran, the runtime's own fetch observer (attached at
   wrap time, ``fetch_observer=``) recorded at least one read (``GET``) the
   server answered with a 2xx status, not from a cache. A fetch from a
   session other than the agent's counts as a separate session. Anything a
   caller puts in the read-back itself, such as a ``fresh_view`` entry, is
   ignored: a same-screen read, an optimistic UI, a toast, a wire receipt or
   a fabricated fetch list never makes a view fresh. Without an observer, no
   save verifies.
2. The read-back is not an editable form or a toast, and the verifier that
   produced it did not refuse (``verified`` is not ``False``).
3. At least one required ``write`` obligation exists, and every required
   obligation (the written values and the identity of the record they go to)
   is proven on the read-back by the shared strict matcher. Facts only
   mentioned in the instruction or in a document are not required, so they
   can neither block nor grant VERIFIED.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

__all__ = [
    "FetchObserver",
    "FreshView",
    "ObservedFetch",
    "SaveEvidenceVerdict",
    "evaluate_save_evidence",
    "fresh_view_from_observed",
]


@dataclass(frozen=True)
class FreshView:
    kind: Literal["server_reload", "separate_session"]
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


def fresh_view_from_observed(
    fetches: Sequence[ObservedFetch] | None, *, agent_session: str = ""
) -> FreshView | None:
    """A fresh view from fetches the runtime observed, or ``None``.

    Only reads (``GET``) answered 2xx and not from a cache count. Any of them
    from a session other than ``agent_session`` makes it a separate session.
    """

    good = [
        f
        for f in fetches or ()
        if isinstance(f, ObservedFetch)
        and f.method.upper() == "GET"
        and _status_ok(f.status)
        and not f.from_cache
        and f.url.strip()
    ]
    if not good:
        return None
    evidence = tuple(f"{f.method.upper()} {f.url} {int(f.status)}" for f in good)
    if any(f.session and f.session != agent_session for f in good):
        return FreshView("separate_session", evidence)
    return FreshView("server_reload", evidence)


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

    if not isinstance(result, Mapping):
        return SaveEvidenceVerdict(
            False, "the check returned no read-back of the saved record"
        )
    if result.get("verified") is False:
        why = str(result.get("reason") or "").strip()
        return SaveEvidenceVerdict(
            False, "the check refused" + (f": {why[:300]}" if why else "")
        )
    if result.get("is_toast") is True:
        return SaveEvidenceVerdict(False, "the read-back is a toast, not the record")
    if result.get("is_editable") is True or result.get("editable") is True:
        return SaveEvidenceVerdict(False, "the read-back is an editable form")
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
