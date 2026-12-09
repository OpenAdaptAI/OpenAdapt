"""Prove an action whose record leaves the list once it is done.

Sending a message, submitting a request or clearing an item from a queue
writes no value the saved record can show afterwards: the item simply leaves
the open list. Such an instruction compiles no ``write`` obligation, so a
read-back can never show the save and the fresh-view rule
(:mod:`openadapt.transducer_fresh_view`) refuses every one of them, including
finished work.

This module adds the check a careful person makes instead:

1. At submit time the screen showed an explicit confirmation (a banner text
   or a sent or confirmation ID, optionally with a timestamp), right after a
   commit the runtime recorded.
2. A fresh reload of the *same* list shows the pinned item gone while the
   list itself is still there, with no error banner.
3. The runtime's own observer saw that reload: a successful, uncached ``GET``
   of the list's route, from the session the proof names, while the check
   ran. A reload the verifier only reports does not count, and neither does
   a list whose view is named only in the URL fragment (the server never
   sees it).

The list check (:func:`evaluate_list_clearance`) is also the only valid
reading of a "row disappeared" signal. Rows vanish for many reasons that are
not a clearance: the agent opened a detail page or got sent to a login page
(the whole list is gone), a search filter hid them, or the page failed to
load. So a clearance counts only when:

- the before and after views share the same normalized route (scheme, host,
  path, query and fragment, since a hash route like ``#/queue/a`` names a
  view; only a trailing slash and the query order do not matter);
- every pinned item was on the list before and is absent after, matched by
  its exact ID;
- the list container is still present after, and when the list held other
  items before, at least one of them is still there.

Effects are compiled from plain English action verbs (``send``, ``submit``,
``clear`` ...) with no per-app vocabulary, one per requested action and
target: "clear A-1, then clear B-2" needs two proofs, one pinning ``A-1`` and
one pinning ``B-2``, each tied to its own recorded commit. A proof must pin
exactly the IDs its action names; an action that names none ("clear the old
entry") can't be proven this way, since nothing ties a vanished row to it. Submitting the form being saved ("submit the form"), or
submitting the record the values are written to, is shown by the written
values when the instruction writes some; every other action needs its own
proof whether or not values are written.

A verifier reports one proof per action under ``confirmation_proof`` (a
mapping or a list of them)::

    {
        "effect": "clear",
        "commit_index": 1,
        "confirmation": {"text": "...", "id": "...", "timestamp": "..."},
        "reload": {
            "pinned_id": "<the ID the action names>",
            "session": "<the session that reloaded the list>",
            "before": {"url": "...", "item_ids": [...]},
            "after": {"url": "...", "item_ids": [...], "list_present": True},
            "error_banners": 0,
        },
    }

Two actions may share a reload but never a confirmation text or ID: one
banner does not confirm two actions. Every proof a result offers must hold,
so a bad proof is never hidden behind a good one or behind ``verified``.

Reasons never quote a URL or an item ID: they reach the agent and the
intervention log, and a URL can carry a session token or a record number.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

__all__ = [
    "ClearanceVerdict",
    "EffectObligation",
    "compile_effect_obligations",
    "confirmation_proofs",
    "effects_to_prove",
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
# The form being edited: submitting it is how written values are saved, so
# those values show it.
_ON_FORM = re.compile(
    r"^(?:the|this|your|my)?\s*(?:form|changes|edits)\s*$",
    re.I,
)
# An ID an action names: a quoted value, a token holding both a letter and a
# digit, or a run of four or more digits. An amount ("$1,250.00") or a small
# number ("3") is a value, not an ID.
_ID = (
    r"'[^'\n]{1,60}'|\"[^\"\n]{1,60}\""
    r"|(?=[\w./#-]*[A-Za-z])(?=[\w./#-]*\d)[A-Za-z0-9][\w./#-]*"
    r"|\d{4,}(?![.,]?\d)"
)
_ID_RX = re.compile(rf"(?<![\w$-])(?:{_ID})")
# Further IDs listed after the first ("clear A-1, B-2 and C-3").
_MORE_IDS = re.compile(
    rf"^\s*(?:,\s*(?:and\s+)?|and\s+)(?P<id>{_ID})"
    r"(?=\s*(?:$|[.;,:\n)]|\b(?:and|then|from|to|in|on)\b))",
    re.I,
)


@dataclass(frozen=True)
class EffectObligation:
    """One action the instruction asks for that writes no value.

    ``targets`` are the canonical IDs the action names (empty when it names
    none); ``on_form`` marks an action on the form being saved."""

    effect: str
    phrase: str
    targets: tuple[str, ...] = ()
    on_form: bool = False


@dataclass(frozen=True)
class ClearanceVerdict:
    ok: bool
    reason: str
    effects: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    commits: tuple[int, ...] = ()


def canonical_id(raw: Any) -> str:
    """An item ID compared exactly: quotes and surrounding punctuation
    dropped, inner spaces collapsed, upper-cased."""

    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    text = text.strip("'\"").strip().rstrip(".,;:/#-")
    return text.upper()


def _targets(obj: str, rest: str) -> tuple[list[str], int]:
    """The IDs in ``obj`` plus any listed right after it in ``rest``, and how
    much of ``rest`` the list consumed."""

    ids = [canonical_id(m.group(0)) for m in _ID_RX.finditer(obj)]
    used = 0
    while m := _MORE_IDS.match(rest[used:]):
        ids.append(canonical_id(m.group("id")))
        used += m.end()
    return [i for i in dict.fromkeys(ids) if i], used


def compile_effect_obligations(instruction: str) -> list[EffectObligation]:
    """The value-less actions ``instruction`` asks for, one per action and
    target, in order of first mention."""

    text = instruction or ""
    out: list[EffectObligation] = []
    seen: set[tuple[str, ...]] = set()
    for m in _EFFECT_RX.finditer(text):
        obj = m.group("obj").strip()
        if not (_CLAUSE_START.search(text[: m.start()]) or _DETERMINER.match(obj)):
            continue
        if _HOUSEKEEPING.search(obj):
            continue
        verb = m.group("verb").lower()
        effect = _EFFECT_VERBS[verb]
        targets, _ = _targets(obj, text[m.end() :])
        # Only a repeat of the very same words is the same action: "send
        # packet A-1 to X, then resend packet A-1 to Y" is two.
        key = (verb, re.sub(r"\s+", " ", obj).lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(
            EffectObligation(
                effect,
                f"{verb} {obj}",
                tuple(targets),
                on_form=effect == "submit" and bool(_ON_FORM.match(obj)),
            )
        )
    return out


def effects_to_prove(
    effects: Sequence[EffectObligation],
    has_writes: bool,
    record_ids: Collection[str] = (),
) -> list[EffectObligation]:
    """The actions a confirmation proof must cover. When the instruction
    writes values, two kinds are shown by those values instead: an action on
    the form being saved ("submit the form"), and submitting the very record
    the values are written to ("file claim CLM-1 with amount 5", where
    ``record_ids`` holds the required values, ``CLM-1`` among them). Every
    other action (send, clear, approve ...) still needs its own proof."""

    if not has_writes:
        return list(effects)
    ids = {canonical_id(r) for r in record_ids}
    return [
        e
        for e in effects
        if not (
            e.on_form or (e.effect == "submit" and e.targets and set(e.targets) <= ids)
        )
    ]


def normalize_route(url: Any, *, keep_fragment: bool = True) -> str:
    """``url`` reduced to the view it shows: lower-cased scheme and host, the
    path without a trailing slash, sorted query parameters and, unless
    ``keep_fragment`` is false, the fragment (a hash route names a view).
    Empty when ``url`` is not a URL."""

    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    path = re.sub(r"/+$", "", parts.path) or "/"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    fragment = parts.fragment if keep_fragment else ""
    return (
        f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"
        + (f"?{query}" if query else "")
        + (f"#{fragment}" if fragment else "")
    )


def _ids(raw: Any) -> list[str] | None:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return None
    return [canonical_id(x) for x in raw if canonical_id(x)]


def _whole_token(value: str, text: str) -> bool:
    return (
        re.search(
            rf"(?<![\w-]){re.escape(value.strip().lower())}(?![\w-])",
            str(text or "").lower(),
        )
        is not None
    )


def _mentions(ids: Sequence[str], pinned: str) -> bool:
    """``pinned`` appears in one of ``ids`` as a whole token (a row keyed
    ``row-ABC-1`` still shows ``ABC-1``). Used only to decide an item is
    still listed, where a looser match can only refuse."""

    rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(pinned)}(?![A-Za-z0-9])", re.I)
    return any(i == pinned or rx.search(i) for i in ids)


def evaluate_list_clearance(
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    pinned_ids: Sequence[str],
) -> ClearanceVerdict:
    """Whether ``after`` shows ``pinned_ids`` cleared from the list ``before``
    showed. Each view is ``{"url": ..., "item_ids": [...]}``; ``after`` also
    needs ``"list_present": True`` (the list container rendered). Item IDs
    match exactly (:func:`canonical_id`)."""

    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return ClearanceVerdict(False, "the clearance has no before and after view")
    pinned = [canonical_id(p) for p in pinned_ids if canonical_id(p)]
    if not pinned:
        return ClearanceVerdict(False, "the clearance names no pinned item")
    route_before = normalize_route(before.get("url"))
    if not route_before or route_before != normalize_route(after.get("url")):
        return ClearanceVerdict(
            False,
            "the before and after views are different pages, so a missing row "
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
    if any(p not in before_ids for p in pinned):
        return ClearanceVerdict(False, "the pinned item was not on the list before")
    if any(_mentions(after_ids, p) for p in pinned):
        return ClearanceVerdict(False, "the pinned item is still on the list")
    others = [i for i in before_ids if i not in pinned]
    if others and not any(i in after_ids for i in others):
        return ClearanceVerdict(
            False,
            "every other item vanished too, so the list did not reload the same view",
        )
    return ClearanceVerdict(
        True, "the pinned item left the same list, which is still there"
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


def _pinned(proof: Mapping[str, Any]) -> list[str]:
    reload = proof.get("reload")
    if not isinstance(reload, Mapping):
        return []
    raw = reload.get("pinned_ids", reload.get("pinned_id"))
    pinned = [raw] if isinstance(raw, str) else _ids(raw) or []
    return [canonical_id(p) for p in pinned if canonical_id(p)]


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
    pinned = _pinned(proof)
    if any(not _whole_token(p, instruction) for p in pinned):
        return ClearanceVerdict(
            False, "the pinned item is not named in the instruction"
        )
    verdict = evaluate_list_clearance(reload.get("before"), reload.get("after"), pinned)
    if not verdict.ok:
        return verdict
    return ClearanceVerdict(True, verdict.reason, (_proof_effect(proof),))


def _reload_observed(proof: Mapping[str, Any], observed: Sequence[Any]) -> bool:
    """The runtime's observer saw a successful, uncached ``GET`` of the
    proof's reloaded route from the session the proof names (it must name
    one, so a read by some other session never stands in for it)."""

    reload = proof.get("reload")
    after = reload.get("after") if isinstance(reload, Mapping) else None
    route = normalize_route(
        after.get("url") if isinstance(after, Mapping) else "", keep_fragment=False
    )
    if not route:
        return False
    session = str(reload.get("session") or "") if isinstance(reload, Mapping) else ""
    if not session:
        return False
    for fetch in observed:
        try:
            status_ok = 200 <= int(getattr(fetch, "status", 0)) < 300
        except (TypeError, ValueError):
            status_ok = False
        if (
            str(getattr(fetch, "method", "")).upper() == "GET"
            and status_ok
            and not getattr(fetch, "from_cache", False)
            and normalize_route(getattr(fetch, "url", ""), keep_fragment=False) == route
            and str(getattr(fetch, "session", "")) == session
        ):
            return True
    return False


def _matches(obligation: EffectObligation, proof: Mapping[str, Any]) -> bool:
    if _proof_effect(proof) != obligation.effect:
        return False
    # An action that names no item ("clear the old entry") has no target a
    # list could show gone, so no proof covers it.
    return bool(obligation.targets) and sorted(set(_pinned(proof))) == sorted(
        set(obligation.targets)
    )


def evaluate_confirmation_proof(
    effects: Sequence[EffectObligation],
    result: Any,
    instruction: str,
    *,
    observed: Sequence[Any] | None = None,
    commit_indices: Collection[int] | None = None,
) -> ClearanceVerdict:
    """Whether ``result``'s confirmation proofs cover every one of
    ``effects``, each with its own proof.

    ``observed`` are the fetches the runtime's observer saw while the check
    ran; each proof's reload must be among them. ``commit_indices`` are the
    commits the runtime recorded; each proof must name one. Without either,
    nothing is proven. Every proof given must hold, so a bad one is never
    hidden by a good one."""

    needed = list(effects)
    names = [e.effect for e in needed]
    if not needed:
        return ClearanceVerdict(False, "the instruction asks for no value-less action")
    proofs = confirmation_proofs(result)
    if not proofs:
        return ClearanceVerdict(
            False,
            "no confirmation proof for: " + ", ".join(names),
            missing=tuple(names),
        )
    commits = set(commit_indices or ())
    if not commits:
        return ClearanceVerdict(
            False, "no commit was recorded, so no action was taken to confirm"
        )
    seen: set[tuple[str, str]] = set()
    cited: list[int] = []
    for proof in proofs:
        after = (proof.get("reload") or {}).get("after")
        if (
            isinstance(after, Mapping)
            and urlsplit(str(after.get("url") or "")).fragment
        ):
            # The server never sees a fragment, so an observed GET can't show
            # which hash-routed list rendered.
            return ClearanceVerdict(
                False,
                "the list's view is named only in the URL fragment, which the "
                "runtime can't observe being reloaded",
            )
        verdict = _check_one(proof, instruction)
        if not verdict.ok:
            return ClearanceVerdict(False, verdict.reason)
        # One banner or one confirmation ID can't confirm two actions. A
        # timestamp may repeat (two actions in the same second).
        key = {kv for kv in _confirmation_key(proof) or () if kv[0] != "timestamp"}
        if key & seen:
            return ClearanceVerdict(
                False, "two effects cite the same confirmation; each needs its own"
            )
        seen |= key
        commit = proof.get("commit_index")
        if isinstance(commit, bool) or commit not in commits:
            return ClearanceVerdict(
                False, "the confirmation is not tied to a commit the runtime recorded"
            )
        # Each action is its own click: one recorded commit can't stand for
        # two actions.
        if commit in cited:
            return ClearanceVerdict(
                False, "two effects cite the same commit; each action needs its own"
            )
        if not _reload_observed(proof, observed or ()):
            return ClearanceVerdict(
                False, "the runtime did not observe the reload of the list"
            )
        cited.append(int(commit))
    # Each action takes its own proof.
    unused = list(range(len(proofs)))
    missing: list[str] = []
    for obligation in needed:
        hit = next((i for i in unused if _matches(obligation, proofs[i])), None)
        if hit is None:
            missing.append(obligation.effect)
        else:
            unused.remove(hit)
    if missing:
        unnamed = [e.effect for e in needed if not e.targets]
        return ClearanceVerdict(
            False,
            "no confirmation proof for: "
            + ", ".join(missing)
            + (
                " (an action that names no item can't be shown gone from a list)"
                if unnamed
                else ""
            ),
            missing=tuple(missing),
        )
    return ClearanceVerdict(
        True,
        "confirmed at submit time and cleared on an observed reload of the same "
        f"list for {', '.join(names)}",
        tuple(names),
        commits=tuple(sorted(set(cited))),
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
