"""Prove an action whose record leaves the list once it is done.

Sending a message, submitting a request or clearing an item from a queue
writes no value the saved record can show afterwards: the item simply leaves
the open list. Such an instruction compiles no ``write`` obligation, so a
read-back can never show the save and the fresh-view rule
(:mod:`openadapt.transducer_fresh_view`) refuses every one of them, including
finished work.

This module adds the check a careful person makes instead:

1. At submit time the screen showed an explicit confirmation (a banner text
   or a sent or confirmation ID, optionally with a timestamp).
2. A fresh reload of the *same* list shows the pinned item gone while the
   list itself is still there, with no error banner.

Each of those is checked here from what the verifier reports; the runtime
still requires its own observer to see the reload happen.

The list check (:func:`evaluate_list_clearance`) is also the only valid
reading of a "row disappeared" signal. Rows vanish for many reasons that are
not a clearance: the agent opened a detail page or got sent to a login page
(the whole list is gone), a search filter hid them, or the page failed to
load. So a clearance counts only when:

- the before and after views share the same normalized route (scheme, host,
  path and query; a fragment or trailing slash does not matter);
- every pinned item was on the list before and is absent after;
- the list container is still present after, and when the list held other
  items before, at least one of them is still there.

Pinned items must be named in the instruction, so a verifier can't pick
whichever row happened to vanish.

Effects are compiled from plain English action verbs (``send``, ``submit``,
``clear`` ...) with no per-app vocabulary. They are required only when the
instruction names no value to write; a write task is still verified by its
written values.

A verifier reports one proof per effect under ``confirmation_proof`` (a
mapping or a list of them)::

    {
        "effect": "clear",
        "confirmation": {"text": "...", "id": "...", "timestamp": "..."},
        "reload": {
            "pinned_id": "<an ID named in the instruction>",
            "before": {"url": "...", "item_ids": [...]},
            "after": {"url": "...", "item_ids": [...], "list_present": True},
            "error_banners": 0,
        },
    }

Two effects may share a reload but never a confirmation text or ID: one
banner does not confirm two actions. Every proof a result offers must hold,
so a bad proof is never hidden behind a good one or behind ``verified``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

__all__ = [
    "ClearanceVerdict",
    "EffectObligation",
    "compile_effect_obligations",
    "confirmation_proofs",
    "evaluate_confirmation_proof",
    "evaluate_list_clearance",
    "normalize_route",
    "proof_refusal",
]

# Verbs whose effect leaves no written value on the record. Each maps to the
# canonical effect a proof names.
_EFFECT_VERBS: dict[str, str] = {
    "send": "send",
    "resend": "send",
    "fax": "send",
    "email": "send",
    "transmit": "send",
    "forward": "send",
    "submit": "submit",
    "resubmit": "submit",
    "file": "submit",
    "clear": "clear",
    "remove": "remove",
    "delete": "remove",
    "archive": "remove",
    "dismiss": "remove",
    "approve": "approve",
    "reject": "reject",
    "deny": "reject",
    "cancel": "cancel",
    "withdraw": "cancel",
    "sign": "sign",
}
# A verb counts when it starts a clause (the start of a sentence or after
# ``,``, ``;``, ``and``, ``then``, ``please`` or ``to``) or is followed by a
# determiner, so a noun use ("the email said", "file: x.pdf") is not an
# action. The object runs to the end of the clause.
_EFFECT_RX = re.compile(
    r"\b(?P<verb>" + "|".join(sorted(_EFFECT_VERBS, key=len, reverse=True)) + r")"
    r"\s+(?!(?:sent|was|were|is|are|has|have|had|in|into|on|out|up|off)\b)"
    r"(?P<obj>(?:(?!\b(?:and|then|after|before|once|when)\b)[^.;,:\n]){1,60})",
    re.I,
)
_CLAUSE_START = re.compile(
    r"(?:^|[.;,!?(\n]|\b(?:and|then|please|to|after|before|once|when|you))\s*$", re.I
)
_DETERMINER = re.compile(
    r"^(?:the|a|an|this|that|these|those|its|their|it|all|each|every)\b", re.I
)
# Screen-housekeeping objects: clearing a search box or deleting typed text is
# not a regulated action.
_HOUSEKEEPING = re.compile(
    r"\b(?:search|filter|field|box|input|text|selection|cache|cookies?)\b", re.I
)


@dataclass(frozen=True)
class EffectObligation:
    """One action the instruction asks for that writes no value."""

    effect: str
    phrase: str


@dataclass(frozen=True)
class ClearanceVerdict:
    ok: bool
    reason: str
    effects: tuple[str, ...] = ()
    missing: list[str] = field(default_factory=list)


def compile_effect_obligations(instruction: str) -> list[EffectObligation]:
    """The value-less actions ``instruction`` asks for, one per canonical
    effect, in order of first mention."""

    out: list[EffectObligation] = []
    seen: set[str] = set()
    for m in _EFFECT_RX.finditer(instruction or ""):
        obj = m.group("obj").strip()
        before = (instruction or "")[: m.start()]
        if not (_CLAUSE_START.search(before) or _DETERMINER.match(obj)):
            continue
        if _HOUSEKEEPING.search(obj):
            continue
        verb = m.group("verb").lower()
        effect = _EFFECT_VERBS[verb]
        if effect in seen:
            continue
        seen.add(effect)
        out.append(EffectObligation(effect, f"{verb} {obj}"))
    return out


def normalize_route(url: Any) -> str:
    """``url`` reduced to the view it shows: lower-cased scheme and host, the
    path without a trailing slash, and sorted query parameters. The fragment
    is dropped. Empty when ``url`` is not a URL."""

    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    path = re.sub(r"/+$", "", parts.path) or "/"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}" + (
        f"?{query}" if query else ""
    )


def _ids(raw: Any) -> list[str] | None:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return None
    return [str(x).strip() for x in raw if str(x).strip()]


def _whole_token(value: str, text: str) -> bool:
    return (
        re.search(
            rf"(?<![\w-]){re.escape(value.strip().lower())}(?![\w-])",
            str(text or "").lower(),
        )
        is not None
    )


def _contains_id(ids: Sequence[str], pinned: str) -> bool:
    """``pinned`` is one of ``ids``, or a whole token of one (a row keyed
    ``row-ABC-1`` holds ``ABC-1``)."""

    rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(pinned)}(?![A-Za-z0-9])", re.I)
    return any(i == pinned or rx.search(i) for i in ids)


def evaluate_list_clearance(
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    pinned_ids: Sequence[str],
) -> ClearanceVerdict:
    """Whether ``after`` shows ``pinned_ids`` cleared from the list ``before``
    showed. Each view is ``{"url": ..., "item_ids": [...]}``; ``after`` also
    needs ``"list_present": True`` (the list container rendered)."""

    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return ClearanceVerdict(False, "the clearance has no before and after view")
    pinned = [str(p).strip() for p in pinned_ids if str(p).strip()]
    if not pinned:
        return ClearanceVerdict(False, "the clearance names no pinned item")
    route_before = normalize_route(before.get("url"))
    route_after = normalize_route(after.get("url"))
    if not route_before or route_before != route_after:
        return ClearanceVerdict(
            False,
            "the before and after views are different pages "
            f"({route_before or '?'} vs {route_after or '?'}), so a missing row "
            "is navigation, not a clearance",
        )
    before_ids = _ids(before.get("item_ids"))
    after_ids = _ids(after.get("item_ids"))
    if before_ids is None or after_ids is None:
        return ClearanceVerdict(False, "the clearance has no item list to compare")
    if after.get("list_present") is not True:
        return ClearanceVerdict(
            False, "the list itself is gone after the reload, not just the item"
        )
    not_before = [p for p in pinned if not _contains_id(before_ids, p)]
    if not_before:
        return ClearanceVerdict(
            False,
            "the pinned item was not on the list before: " + ", ".join(not_before),
            missing=not_before,
        )
    still = [p for p in pinned if _contains_id(after_ids, p)]
    if still:
        return ClearanceVerdict(
            False, "the pinned item is still on the list: " + ", ".join(still),
            missing=still,
        )  # fmt: skip
    others = [i for i in before_ids if not any(_contains_id([i], p) for p in pinned)]
    if others and not any(i in after_ids for i in others):
        return ClearanceVerdict(
            False,
            "every other item vanished too, so the list did not reload the same view",
        )
    return ClearanceVerdict(
        True, f"{', '.join(pinned)} cleared from {route_after}; the list is still there"
    )


def confirmation_proofs(result: Any) -> list[Mapping[str, Any]]:
    """The ``confirmation_proof`` entries a verifier result carries (one
    mapping or a list of them)."""

    if not isinstance(result, Mapping):
        return []
    raw = result.get("confirmation_proof")
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [p for p in raw if isinstance(p, Mapping)]
    return []


def _proof_effect(proof: Mapping[str, Any]) -> str:
    raw = str(proof.get("effect") or "").strip().lower()
    return _EFFECT_VERBS.get(raw, raw)


def _confirmation_key(proof: Mapping[str, Any]) -> set[tuple[str, str]] | None:
    """What the submit screen showed (text, ID, timestamp), or ``None`` when
    it showed nothing."""

    conf = proof.get("confirmation")
    if not isinstance(conf, Mapping):
        return None
    key = {
        (k, re.sub(r"\s+", " ", str(conf.get(k) or "")).strip().lower())
        for k in ("text", "id", "timestamp")
    }
    key = {(k, v) for k, v in key if v}
    return key or None


def _check_one(proof: Mapping[str, Any], instruction: str) -> ClearanceVerdict:
    if not _proof_effect(proof):
        return ClearanceVerdict(False, "the proof names no effect")
    # A timestamp alone can't tell two actions apart; it may only add to a
    # banner text or a confirmation ID.
    if not any(k != "timestamp" for k, _ in _confirmation_key(proof) or ()):
        return ClearanceVerdict(
            False, "no confirmation (banner text or ID) was seen at submit time"
        )
    reload = proof.get("reload")
    if not isinstance(reload, Mapping):
        return ClearanceVerdict(False, "the proof has no reload of the list")
    banners = reload.get("error_banners", 0)
    if isinstance(banners, bool) or not isinstance(banners, int) or banners != 0:
        return ClearanceVerdict(False, "the reloaded list shows an error banner")
    pinned_raw = reload.get("pinned_ids", reload.get("pinned_id"))
    pinned = [pinned_raw] if isinstance(pinned_raw, str) else _ids(pinned_raw) or []
    unnamed = [p for p in pinned if not _whole_token(p, instruction)]
    if unnamed:
        return ClearanceVerdict(
            False,
            "the pinned item is not named in the instruction: " + ", ".join(unnamed),
        )
    verdict = evaluate_list_clearance(reload.get("before"), reload.get("after"), pinned)
    if not verdict.ok:
        return verdict
    return ClearanceVerdict(True, verdict.reason, (_proof_effect(proof),))


def evaluate_confirmation_proof(
    effects: Sequence[EffectObligation],
    result: Any,
    instruction: str,
) -> ClearanceVerdict:
    """Whether ``result``'s confirmation proofs cover every one of
    ``effects``. Every proof given must hold, so a bad one is never hidden by
    a good one."""

    needed = [e.effect for e in effects]
    if not needed:
        return ClearanceVerdict(False, "the instruction asks for no value-less action")
    proofs = confirmation_proofs(result)
    if not proofs:
        return ClearanceVerdict(
            False, "no confirmation proof for: " + ", ".join(needed), missing=needed
        )
    covered: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for proof in proofs:
        verdict = _check_one(proof, instruction)
        if not verdict.ok:
            return verdict
        # One banner or one confirmation ID can't confirm two actions. A
        # timestamp may repeat (two actions in the same second).
        key = {kv for kv in _confirmation_key(proof) or () if kv[0] != "timestamp"}
        if key & seen:
            return ClearanceVerdict(
                False, "two effects cite the same confirmation; each needs its own"
            )
        seen |= key
        covered.update(verdict.effects)
    missing = [e for e in needed if e not in covered]
    if missing:
        return ClearanceVerdict(
            False, "no confirmation proof for: " + ", ".join(missing), missing=missing
        )
    return ClearanceVerdict(
        True,
        f"confirmed at submit time and cleared on a reload of the same list for "
        f"{', '.join(needed)}",
        tuple(needed),
    )


def proof_refusal(result: Any, instruction: str) -> str | None:
    """Why a confirmation proof ``result`` carries fails, or ``None`` when it
    carries none or every one holds. A result that offers a proof is held to
    it, whatever else it says."""

    for proof in confirmation_proofs(result):
        verdict = _check_one(proof, instruction)
        if not verdict.ok:
            return verdict.reason
    return None
