#!/usr/bin/env python3
"""Compare OpenAdapt run receipts and report only the runs that changed.

Standard library only. Nothing is sent anywhere unless ``--post-pr-comment`` is
on, and then only to the GitHub API. This script reads receipts; it does not
check their signatures (``.github/actions/verify-seal`` does).

How a pair is sorted, where "accepted" means the outcome is in
``--accepted-outcomes``. ``*`` marks the ones that fail the check:

=============  =============  ==================================================
Baseline       Candidate      Category
=============  =============  ==================================================
accepted       accepted       ``unchanged_verified``, or ``changed_effect`` when
                              the saved values or the save count differ (``*``
                              unless it only saved fewer times, or recorded
                              values for the first time)
accepted       not accepted   ``new_regression`` ``*``
accepted       missing        ``new_regression`` ``*``
not accepted   accepted       ``new_pass``, or ``changed_effect`` ``*`` when a
                              recorded value or save count changed or was lost,
                              or on a duplicate save
not accepted   not accepted   ``still_stopped``, or ``changed_effect`` when the
                              saved values or the save count differ (``*`` as in
                              the first row)
not accepted   missing        ``still_stopped``
missing        accepted       ``new_pass``, or ``changed_effect`` ``*`` on a
                              duplicate save
missing        not accepted   ``new_regression`` ``*``
=============  =============  ==================================================

With no baseline at all, an accepted run that saved more than once is
``changed_effect`` and a run that isn't accepted is ``new_regression``. Both fail.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CARD_SCHEMA = "openadapt.receipt-card/v1"
CASE_SCHEMA = "openadapt.case-card/v1"
COMMONS_URL = "https://openadapt.ai/commons/case"
MARKER = "<!-- openadapt-diff-card -->"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
PREDICATE_TYPE = "https://openadapt.ai/record/run/v1"

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 10_000
# GitHub refuses a comment over 65,536 characters and a summary over 1 MiB.
MAX_COMMENT_CHARS = 60_000
MAX_SUMMARY_CHARS = 240_000

REGRESSION = "new_regression"
CHANGED = "changed_effect"
NEW_PASS = "new_pass"
STILL_STOPPED = "still_stopped"
UNCHANGED = "unchanged_verified"
SURFACED = (REGRESSION, CHANGED, NEW_PASS, STILL_STOPPED)

OUTPUT_NAMES = (
    "status",
    "total-items",
    "unchanged-verified",
    "changed-count",
    "regression-count",
    "changed-effect-count",
    "new-pass-count",
    "still-stopped-count",
    "review-reduction-ratio",
    "case-cards-path",
    "summary-markdown-path",
)


class DiffCardError(Exception):
    """The inputs can't be compared. The message is safe to print."""


# --------------------------------------------------------------------------
# Removing personal data and secrets
# --------------------------------------------------------------------------

REDACTED = "(redacted)"
WITHHELD = "Withheld: this text may hold personal data or a secret."
MAX_SCRUB_CHARS = 4_000

# Same characters as INVISIBLE in openadapt-web/lib/jobTextGuard.js.
_INVISIBLE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u00ad\u200b-\u200f"
    "\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_KEYWORD = (
    r"\b(?:MRN|SSN|DOB|NHS number|passport|date of birth|social security"
    r"|(?:patient|member|policy|account)(?:'s)? (?:name|id|number|no)\b)"
)
_TOKEN_PREFIX = (
    r"\b(?:sk-|gh[pousr]_|github_pat_|glpat-|xox[abeprs]-|xapp-|hf_|npm_|pypi-"
    r"|AIza|AKIA|ASIA|eyJ)[A-Za-z0-9_.-]{8,}"
)
_WEB_TLDS = (
    "com|net|org|io|ai|co|app|dev|xyz|ru|info|me|gg|ly|link|site|online|shop|top"
)
_MORE_TLDS = (
    "edu|gov|mil|uk|ca|de|fr|au|eu|cloud|tech|health|care|local|internal|example"
)
_CAPITALS = r"(?-i:(?: [A-Z][\w'-]*){0,3})"


def _ascii(pattern: str, flags: int = 0) -> re.Pattern[str]:
    # JavaScript's \b, \d and \w are ASCII only, so the ported rules are too.
    return re.compile(pattern, re.ASCII | flags)


# The refusals in openadapt-web: lib/jobTextGuard.js, then lib/commons/caseCard.mjs.
# /commons/case refuses a card that matches one, so an exported card never may.
_SITE_REFUSALS = (
    _ascii(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    _ascii(r"\b\d{3}-\d{2}-\d{4}\b"),
    _ascii(r"\b\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}\b"),
    _ascii(r"\d(?:[\s().-]?\d){6,}"),
    _ascii(
        r"(?:[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:javascript|vbscript|mailto|file):"
        r"|\bdata:[a-z]+/)",
        re.I,
    ),
    _ascii(r"[<>`]|\]\("),
    _ascii(r"(?:^|[^\w])@\w"),
    _ascii(_KEYWORD, re.I),
    _ascii(r"\b(?:Mr|Mrs|Ms|Dr)\.? [A-Z]"),
    _ascii(rf"\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?,? \d{{4}}\b", re.I),
    _ascii(rf"\b\d{{1,2}}(?:st|nd|rd|th)? {_MONTH}\.?,? \d{{4}}\b", re.I),
    _ascii(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    _ascii(r"\b(?:sk-|gh[pousr]_|github_pat_|xox[abprs]-|AKIA|eyJ)[A-Za-z0-9_-]{8,}"),
    _ascii(r"[A-Za-z0-9_+/=-]{32,}"),
    _ascii(r"\b(?:password|passcode|api key|secret|token)\s*(?:is\b|[:=])", re.I),
    _ascii(rf"\b[a-z0-9-]+\.(?:{_WEB_TLDS})\b", re.I),
)

_LONG_TOKEN = _ascii(r"[A-Za-z0-9_+/=-]{32,}")

# What gets cut out, in order. Each takes the whole value, not just the part
# that gives it away: a path with a space in a folder name goes in one piece.
_SCRUB = (
    _ascii(r"-----BEGIN .*?(?:-----END[^-]*-----|$)"),
    _ascii(r"[a-z][a-z0-9+.-]*://\S*", re.I),
    _ascii(r"\bwww\.\S*", re.I),
    _ascii(r"\b(?:javascript|vbscript|mailto|file):\S*|\bdata:[a-z]+/\S*", re.I),
    _ascii(
        rf"\b[A-Z]:[\\/](?:[^\\/,;:*?\"<>|]*[\\/])*[^\s,;]*{_CAPITALS}",
        re.I,
    ),
    _ascii(rf"\\\\[\w.$-]+(?:\\[^\\,;]*)*\\[^\s,;]*{_CAPITALS}"),
    _ascii(rf"/(?:Users|home|root)/(?:[^/,;]*/)*[^\s,;]*{_CAPITALS}", re.I),
    _ascii(r"(?<![\w/.])(?:~|\.{1,2})?/(?:[\w.@%+-]+/)+[\w.@%+-]*"),
    _ascii(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    _ascii(_TOKEN_PREFIX),
    _ascii(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.I),
    _ascii(
        r"\b(?:password|passcode|passwd|pwd|api[ _-]?key|secret|token)"
        r"\s*(?:is\b|[:=])\s*\S*",
        re.I,
    ),
    _ascii(r"(?<!\w)@\w[\w-]*"),
    _ascii(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    _ascii(r"(?<![\w:])(?:[0-9a-f]{0,4}:){3,7}[0-9a-f]{0,4}(?![\w:])", re.I),
    _ascii(r"\b\d{3}-\d{2}-\d{4}\b"),
    _ascii(rf"\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?,? \d{{4}}\b", re.I),
    _ascii(rf"\b\d{{1,2}}(?:st|nd|rd|th)? {_MONTH}\.?,? \d{{4}}\b", re.I),
    _ascii(r"[+(]{0,2}\d(?:[\s().+-]{0,2}\d){6,}"),
    _ascii(r"\b\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}\b"),
    re.compile(
        _KEYWORD + r"\S*(?:\s*(?:is|was|[:=#]))?"
        r"(?:(?-i:(?:\s*[A-Z][\w.'-]*){1,3})|\s*[^\s(]*)",
        re.I,
    ),
    re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof)\.? [A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2}"),
    _LONG_TOKEN,
    _ascii(
        rf"\b(?:[a-z0-9-]+\.)+(?:{_WEB_TLDS}|{_MORE_TLDS})\b(?:[:/?#]\S*)?",
        re.I,
    ),
)

# A value under one of these names is hidden whatever it looks like.
_PRIVATE_KEY_NAME = re.compile(
    r"(?:.*_)?(?:ssn|mrn|dob|birth_?date|date_of_birth|e_?mail|phone|mobile|fax"
    r"|address|street|zip|zip_code|post_?code|postal_code|passport|password|passcode"
    r"|secret|token|api_?key|insurance_id|member_id|patient_id|account_number"
    r"|policy_number|surname|last_?name|first_?name|full_?name|middle_?name"
    r"|given_?name|family_?name|maiden_?name|patient_?name|member_?name"
    r"|customer_?name|contact_?name|client_?name|guardian_?name)"
    r"|name|patient|e_?mail_.*|phone_.*|address_.*|street_.*"
)
_LABEL_WORDS = frozenset(
    "patient member customer contact client guardian first last full middle given"
    " family maiden name surname email phone mobile fax home work address street zip"
    " postal code date of birth dob ssn mrn passport password passcode insurance"
    " account policy number id".split()
)


def clean_text(raw: Any) -> str:
    """One line of plain text, normalized the way the website does it."""
    if not isinstance(raw, str):
        return ""
    text = unicodedata.normalize("NFKC", raw[:MAX_SCRUB_CHARS])
    text = "".join(
        str(unicodedata.decimal(ch)) if not ch.isascii() and ch.isdecimal() else ch
        for ch in text
        if not 0xD800 <= ord(ch) <= 0xDFFF
    )
    # Line breaks become spaces before the other control characters go, so two
    # lines never run together.
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+", " ", _INVISIBLE.sub("", text)).strip()


def scrub_text(raw: Any, *, keep_long_words: bool = False) -> tuple[str, bool]:
    """Cut out contact details, record numbers, paths, links and secrets."""
    text = clean_text(raw)
    before = text
    for pattern in _SCRUB:
        if keep_long_words and pattern is _LONG_TOKEN:
            continue
        text = pattern.sub(REDACTED, text)
    text = re.sub(r"\(redacted\)(?:\s*\(redacted\))+", REDACTED, text)
    return text, text != before


def _utf16_length(text: str) -> int:
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def clip(text: str, limit: int) -> str:
    """Shorten to ``limit`` as JavaScript counts it (UTF-16 units)."""
    if _utf16_length(text) <= limit:
        return text
    # Three dots, not one ellipsis: the site's NFKC step turns one into three.
    kept: list[str] = []
    size = 0
    for ch in text:
        size += _utf16_length(ch)
        if size > limit - 3:
            break
        kept.append(ch)
    return "".join(kept).rstrip() + "..."


def is_refused(text: str) -> bool:
    """True when /commons/case, or one of the extra rules here, refuses this."""
    return any(p.search(text) for p in _SITE_REFUSALS + _SCRUB)


def refuse_or_scrub_text(raw: Any, limit: int) -> tuple[str, bool]:
    """Text that is safe on a public card, and whether anything was removed.

    What can be cut out is cut out. If the result would still be refused, the
    whole text is replaced.
    """
    text, scrubbed = scrub_text(raw)
    plain = re.sub(r"\]\(", "] (", re.sub(r"[<>`]", " ", text))
    plain = re.sub(r"\s+", " ", plain).strip()
    scrubbed = scrubbed or plain != text
    clipped = clip(plain, limit)
    if is_refused(clipped):
        return clip(WITHHELD, limit), True
    return clipped, scrubbed


# --------------------------------------------------------------------------
# Reading receipts
# --------------------------------------------------------------------------

# One step into a saved record. The kind keeps apart steps that look the same:
#   ("field", name)   a named field: a top-level key, or a {"field", "value"} entry
#   ("occ", n)        the nth entry with that name in one list, from the second on
#   ("key", name)     a key of a nested object
#   ("index", n)      a position in a list, from 0
#   ("source", name)  the part of the receipt, when two parts disagree on a field
PathStep = tuple[str, "str | int"]
FieldPath = tuple[PathStep, ...]
_NAMED_STEPS = ("field", "key", "source")
# The objects in a record that say they hold a private field. All in them is private.
PrivatePaths = frozenset[FieldPath]
_NOTHING_PRIVATE: PrivatePaths = frozenset()
# {"field": "patient_name", "value": ...} names its own field with one of these.
_DESCRIPTOR_KEYS = frozenset({"field", "name", "key"})


@dataclass(frozen=True)
class Receipt:
    item_id: str
    has_own_id: bool
    source: str
    outcome: str
    title: str = ""
    app: str = ""
    claim: str = ""
    grade: str = ""
    reason: str = ""
    # None means the receipt recorded no saved values, which is not the same as {}.
    state: Mapping[FieldPath, Any] | None = None
    # The parts of ``state`` that must not be shown, whatever their own names are.
    private: PrivatePaths = _NOTHING_PRIVATE
    # True when ``state`` says how each write was checked, not what was saved.
    checks_only: bool = False
    saves: int | None = None


@dataclass
class Loaded:
    receipts: dict[str, Receipt]
    not_read: int = 0
    # True when the input was one file, not a folder.
    single_file: bool = False


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("the same key appears twice in one object")
        out[key] = value
    return out


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def loads_strict(raw: bytes) -> Any:
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_no_constants,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON (line {exc.lineno})") from None
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text") from None
    except RecursionError:
        raise ValueError("nested too deeply") from None


def _show(name: str) -> str:
    """A file name or ID for a message, with anything private cut out."""
    return repr(clip(scrub_text(name, keep_long_words=_is_slug(name))[0], 120))


def _key_words(key: str) -> str:
    """``firstName`` and ``First Name`` both become ``first_name``."""
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return re.sub(r"[\s-]+", "_", name).lower()


def _private_part(name: str) -> int:
    """Which dotted part of a name is the first private one, from 1. 0 if none is.

    Punctuation is ignored, so the screen label ``Patient Name:`` is private too.
    """
    for at, part in enumerate(name.split("."), start=1):
        words = re.sub(r"[\W_]+", "_", _key_words(part)).strip("_")
        if _PRIVATE_KEY_NAME.fullmatch(words):
            return at
    return 0


def _describes_private(value: Mapping[str, Any]) -> bool:
    """True for ``{"field": "patient_name", ...}``, whatever else is in it."""
    return any(
        isinstance(inner, str)
        and _key_words(key) in _DESCRIPTOR_KEYS
        and _private_part(inner) > 0
        for key, inner in value.items()
    )


def _flatten(
    value: Any, private: set[FieldPath], path: FieldPath = ()
) -> Iterator[tuple[FieldPath, Any]]:
    """Every value in a record with the path to it. No two paths are the same.

    The path to each object that describes a private field is added to ``private``.
    A list entry that is compared by its name has its place in the list added too.
    """
    if isinstance(value, dict) and value:
        if _describes_private(value):
            private.add(path)
        # At the top, {"a": 1} and [{"field": "a", "value": 1}] say the same thing.
        kind = "key" if path else "field"
        for key, inner in value.items():
            yield from _flatten(inner, private, (*path, (kind, key)))
    elif isinstance(value, list) and value:
        seen: dict[str, int] = {}
        for index, inner in enumerate(value):
            name = inner.get("field") if isinstance(inner, dict) else None
            if isinstance(name, str) and "value" in inner and len(inner) == 2:
                # A list can name one field twice. Number the entry before going
                # into it, so that its parts can't be mixed up with another's.
                seen[name] = count = seen.get(name, 0) + 1
                step: FieldPath = (("field", name),)
                if count > 1:
                    step += (("occ", count),)
                if _private_part(name):
                    # The other run may have this row without its name, and then
                    # only its place in the list says that it is private.
                    private |= {(*path, *step), (*path, ("index", index))}
                yield from _flatten(inner["value"], private, (*path, *step))
            else:
                yield from _flatten(inner, private, (*path, ("index", index)))
    elif path:
        yield path, value


def _read_state(
    data: Mapping[str, Any], private: set[FieldPath]
) -> dict[FieldPath, Any] | None:
    present = [
        k for k in ("persisted_state", "verified_fields") if data.get(k) is not None
    ]
    if not present:
        present = [
            k for k in ("reopened_record", "observed") if data.get(k) is not None
        ][:1]
    if not present:
        return None
    state: dict[FieldPath, Any] = {}
    for key in present:
        value = data[key]
        if not isinstance(value, (dict, list)):
            value = {"record": value}
        for path, leaf in _flatten(value, private):
            if path in state and not same_value(state[path], leaf):
                path = (("source", key), *path)
            state[path] = leaf
    return state


def _read_run_lines(predicate: Mapping[str, Any]) -> dict[FieldPath, Any] | None:
    """A signed run record holds no saved values, only how each write was checked."""
    lines = predicate.get("lines")
    if not isinstance(lines, list):
        return None
    state: dict[FieldPath, Any] = {}
    for index, line in enumerate(lines, start=1):
        if not isinstance(line, dict):
            raise ValueError("a line in the run record is not an object")
        check = f"{line.get('check')}, {line.get('strength')}".replace("_", " ")
        skipped = line.get("not_checked")
        if isinstance(skipped, list) and skipped:
            names = ", ".join(str(s).replace("_", " ") for s in skipped)
            check += f", not checked: {names}"
        name = f"write {index} (step {line.get('step')})"
        state[(("field", name),)] = check
    return state


def _first_text(data: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _read_id(data: Mapping[str, Any]) -> str:
    for key in ("task_id", "item_id", "workflow_id"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _read_saves(data: Mapping[str, Any]) -> int | None:
    counts = []
    for key in ("commit_count", "save_count"):
        value = data.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{key} must be a whole number, 0 or more")
        counts.append(value)
    return max(counts) if counts else None


def _read_claim(data: Mapping[str, Any]) -> str:
    for key in ("agent_claim", "claimed", "agent_claimed", "claim"):
        value = data.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            return "The task is done." if value else "The task is not done."
        if isinstance(value, (dict, list)):
            private: set[FieldPath] = set()
            state = dict(_flatten(value, private))
            return describe_state(state, frozenset(private))
        return str(value)
    return ""


def _read_grade(data: Mapping[str, Any]) -> str:
    for key in ("grade", "auto_grade", "official_verdict", "pass"):
        value = data.get(key)
        if isinstance(value, bool):
            return "pass" if value else "fail"
        if isinstance(value, str):
            word = value.strip().lower()
            if word in ("pass", "passed"):
                return "pass"
            if word in ("fail", "failed"):
                return "fail"
            if word == "none":
                return "none"
    return ""


def _read_outcome(raw: str) -> str:
    # Scrub before changing case: some of the patterns are case-sensitive.
    text, _ = scrub_text(raw, keep_long_words=_is_slug(raw))
    return text.upper().replace(REDACTED.upper(), REDACTED)


def _open_envelope(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    if envelope.get("payloadType") != PAYLOAD_TYPE:
        raise ValueError("the envelope's payloadType is not an in-toto statement")
    try:
        payload = base64.b64decode(envelope["payload"], validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ValueError("the envelope's payload is not base64") from None
    statement = loads_strict(payload)
    if not isinstance(statement, dict):
        raise ValueError("the envelope's payload is not a JSON object")
    if statement.get("predicateType") != PREDICATE_TYPE:
        raise ValueError("the envelope is not a record/run/v1 run record")
    predicate = statement.get("predicate")
    if not isinstance(predicate, dict):
        raise ValueError("the run record has no predicate")
    return predicate


def parse_receipt(document: Any, *, fallback_id: str, source: str) -> Receipt:
    """Read one receipt in any supported format. Raises ValueError if it isn't one."""
    if not isinstance(document, dict):
        raise ValueError("a receipt must be a JSON object")
    data: Mapping[str, Any] = document
    program_name = ""
    signed = False
    if document.get("schema") == CARD_SCHEMA and "envelope" in document:
        envelope = document["envelope"]
        if not isinstance(envelope, dict):
            raise ValueError("the card's envelope is not an object")
        data, signed = _open_envelope(envelope), True
        openings = document.get("openings")
        opened = openings.get("program_name") if isinstance(openings, dict) else None
        if isinstance(opened, dict):
            program_name = _first_text(opened, "value")
    elif "payload" in document and (
        "payloadType" in document or "signatures" in document
    ):
        data, signed = _open_envelope(document), True

    outcome = _first_text(data, "outcome") or _first_text(data, "status")
    if not outcome:
        raise ValueError("no outcome or status, so this is not a run receipt")
    private: set[FieldPath] = set()
    state = _read_state(data, private)
    checks_only = state is None and signed
    if checks_only:
        state = _read_run_lines(data)
    own_id = _read_id(data)
    return Receipt(
        item_id=own_id or fallback_id,
        has_own_id=bool(own_id),
        source=source,
        outcome=_read_outcome(outcome),
        title=_first_text(data, "title", "task_title", "task") or program_name,
        app=_first_text(data, "app", "application"),
        claim=_read_claim(data),
        grade=_read_grade(data),
        reason=_first_text(data, "reason", "reason_code"),
        state=state,
        private=frozenset(private),
        checks_only=checks_only,
        saves=_read_saves(data),
    )


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _checked_root(path_text: str, label: str, env: Mapping[str, str]) -> Path:
    path = Path(path_text)
    if not path.exists():
        raise DiffCardError(f"the {label} path does not exist")
    resolved = path.resolve()
    workspace = env.get("GITHUB_WORKSPACE", "").strip()
    if workspace:
        # A link committed to the repository must not lead out of the checkout.
        root = Path(os.path.abspath(workspace))
        if _inside(Path(os.path.abspath(path)), root) and not _inside(
            resolved, root.resolve()
        ):
            raise DiffCardError(
                f"the {label} path is a link to a place outside the workspace"
            )
    return path


def _find_files(
    root: Path, skip: frozenset[Path]
) -> tuple[list[tuple[Path, str]], int]:
    """Every receipt file under ``root`` with its fallback ID, and how many
    JSON files beside a ``receipt.json`` were left unread."""
    real_root = root.resolve()
    found: list[tuple[Path, str]] = []
    not_read = 0

    def walk(folder: Path, in_run_folder: bool) -> None:
        nonlocal not_read
        files: list[Path] = []
        folders: list[Path] = []
        for entry in sorted(folder.iterdir(), key=lambda p: p.name):
            name = entry.relative_to(root).as_posix()
            if entry.is_symlink():
                target = entry.resolve()
                if not _inside(target, real_root):
                    raise DiffCardError(f"{_show(name)} links outside the folder")
                if target.is_dir():
                    raise DiffCardError(f"{_show(name)} is a link to a folder")
                if entry.suffix.lower() == ".json" and not target.exists():
                    raise DiffCardError(f"{_show(name)} is a broken link")
            if entry.is_dir():
                folders.append(entry)
            elif entry.suffix.lower() == ".json" and entry.resolve() not in skip:
                files.append(entry)
        by_name = {f.name: f for f in files}
        receipt = by_name.get("receipt.json") or by_name.get("receipt.card.json")
        if receipt is not None:
            relative = folder.relative_to(root).as_posix()
            found.append((receipt, "receipt" if relative == "." else relative))
            not_read += len(files) - 1
        elif in_run_folder:
            not_read += len(files)
        else:
            for file in files:
                relative = file.relative_to(root).with_suffix("").as_posix()
                found.append((file, relative))
        if len(found) > MAX_FILES:
            raise DiffCardError(f"more than {MAX_FILES} receipts in one folder")
        for inner in folders:
            walk(inner, in_run_folder or receipt is not None)

    walk(root, False)
    return found, not_read


def _read_bytes(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError("not a regular file")
    with path.open("rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("larger than 5 MB")
    return raw


def load_receipts(
    path_text: str,
    label: str,
    *,
    env: Mapping[str, str] | None = None,
    skip: frozenset[Path] = frozenset(),
) -> Loaded:
    root = _checked_root(path_text, label, os.environ if env is None else env)
    not_read = 0
    if root.is_dir():
        files, not_read = _find_files(root, skip)
        if not files:
            raise DiffCardError(f"the {label} folder has no receipt JSON files")
        base = root
    else:
        base = root.parent
        if root.is_symlink() and not _inside(root.resolve(), base.resolve()):
            raise DiffCardError(f"the {label} file links outside its folder")
        files = [(root, root.stem)]

    receipts: dict[str, Receipt] = {}
    for file, fallback_id in files:
        source = file.relative_to(base).as_posix()
        try:
            receipt = parse_receipt(
                loads_strict(_read_bytes(file)), fallback_id=fallback_id, source=source
            )
        except (ValueError, RecursionError) as exc:
            detail = str(exc) or "nested too deeply"
            raise DiffCardError(f"{label} file {_show(source)}: {detail}") from None
        other = receipts.get(receipt.item_id)
        if other is not None:
            raise DiffCardError(
                f"{label} files {_show(other.source)} and {_show(source)} "
                f"have the same ID {_show(receipt.item_id)}"
            )
        receipts[receipt.item_id] = receipt
    return Loaded(receipts, not_read, single_file=not root.is_dir())


# --------------------------------------------------------------------------
# Comparing
# --------------------------------------------------------------------------


class _Absent:
    def __repr__(self) -> str:
        return "ABSENT"


ABSENT = _Absent()


def same_value(left: Any, right: Any) -> bool:
    """Exact JSON match, applied at every depth.

    ``1`` and ``"1"`` differ, and so do ``1`` and ``true``. Numbers compare by
    value, so ``1`` equals ``1.0`` and ``0.0`` equals ``-0.0``. NaN equals NaN,
    so that a record always matches itself.
    """
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            same_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right or (left != left and right != right)
    return type(left) is type(right) and left == right


@dataclass(frozen=True)
class FieldChange:
    path: FieldPath
    before: Any
    after: Any
    private: PrivatePaths = _NOTHING_PRIVATE


@dataclass
class Item:
    item_id: str
    number: int
    category: str
    baseline: Receipt | None
    candidate: Receipt | None
    changes: list[FieldChange] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # True when this item turns the status to "regressions".
    fails: bool = False


def diff_state(
    before: Mapping[FieldPath, Any] | None,
    after: Mapping[FieldPath, Any] | None,
    private: PrivatePaths = _NOTHING_PRIVATE,
) -> list[FieldChange]:
    """Every field that differs. A record that is gone has lost all its fields."""
    if before is None:
        return []
    after = after or {}
    changes = []
    for path in [*before, *(p for p in after if p not in before)]:
        left, right = before.get(path, ABSENT), after.get(path, ABSENT)
        if left is ABSENT or right is ABSENT or not same_value(left, right):
            changes.append(FieldChange(path, left, right, private))
    return changes


def is_duplicate_save(
    baseline: Receipt | None, candidate: Receipt, accepted: frozenset[str]
) -> bool:
    """The candidate saved more than once, and more often than the baseline allows.

    With no baseline run, or no count in it, one save is allowed. A baseline that
    wasn't accepted doesn't excuse an accepted run that saved twice.
    """
    allowed = 1
    if baseline is not None and (
        baseline.outcome in accepted or candidate.outcome not in accepted
    ):
        allowed = max(baseline.saves or 1, 1)
    return candidate.saves is not None and candidate.saves > allowed


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def classify_alone(
    candidate: Receipt, accepted: frozenset[str], *, item_id: str, number: int
) -> Item:
    """Sort a run that has nothing to be compared with."""
    ok = candidate.outcome in accepted
    duplicate = is_duplicate_save(None, candidate, accepted)
    category = REGRESSION if not ok else CHANGED if duplicate else UNCHANGED
    item = Item(item_id, number, category, None, candidate, fails=not ok or duplicate)
    if duplicate:
        item.notes.append(f"Duplicate save: saved {candidate.saves} times")
    return item


def classify(
    baseline: Receipt | None,
    candidate: Receipt | None,
    accepted: frozenset[str],
    *,
    item_id: str,
    number: int,
) -> Item:
    """Sort one pair. The table is in the module docstring."""
    was_ok = baseline is not None and baseline.outcome in accepted
    if candidate is None:
        category = REGRESSION if was_ok else STILL_STOPPED
        item = Item(item_id, number, category, baseline, None, fails=was_ok)
        item.notes.append("No candidate run")
        return item
    if baseline is None:
        item = classify_alone(candidate, accepted, item_id=item_id, number=number)
        if item.category == UNCHANGED:
            item.category = NEW_PASS
        item.notes.insert(0, "Not in the baseline")
        return item

    # What was saved is compared the same way whatever the two outcomes are.
    now_ok = candidate.outcome in accepted
    recovered = now_ok and not was_ok
    item = Item(item_id, number, UNCHANGED, baseline, candidate)
    # A place that is private in one run is private in both.
    private = baseline.private | candidate.private
    item.changes = diff_state(baseline.state, candidate.state, private)
    before, after = baseline.saves, candidate.saves
    # A run that recovers is expected to save fields that weren't there before,
    # and to have its writes checked differently.
    broken = any(not recovered or c.before is not ABSENT for c in item.changes)
    if recovered and baseline.checks_only and candidate.checks_only:
        broken = False
    differs = bool(item.changes)

    if is_duplicate_save(baseline, candidate, accepted):
        was = "not recorded" if before is None else _times(before)
        item.notes.append(f"Duplicate save: saved {after} times (baseline: {was})")
        broken = True
    elif before is None and after is not None:
        item.notes.append(f"Save count is recorded for the first time: {after}")
    elif before is not None and after is None:
        item.notes.append("Save count is no longer recorded")
        broken = True
    elif before is not None and after is not None and before != after:
        item.notes.append(f"Save count went from {before} to {after}")
        differs = True
        # Fewer saves with the same record is a fix, unless an accepted run has
        # none left. A first save is what a recovery is for.
        broken = broken or (after > before and not recovered)
        broken = broken or (after == 0 and now_ok)

    if baseline.state is not None and candidate.state is None:
        item.notes.append("Saved values are no longer recorded")
        broken = True
    elif baseline.state is None and candidate.state is not None:
        item.notes.append("Saved values are recorded for the first time")
        differs = True

    if was_ok and not now_ok:
        item.category, item.fails = REGRESSION, True
        return item
    item.fails = broken
    if broken or (differs and not recovered):
        item.category = CHANGED
    elif recovered:
        item.category = NEW_PASS
    elif not now_ok:
        item.category = STILL_STOPPED
    return item


@dataclass
class Report:
    items: list[Item]
    single_run: bool
    accepted: frozenset[str]
    not_read: int = 0

    def of(self, category: str) -> list[Item]:
        return [i for i in self.items if i.category == category]

    @property
    def surfaced(self) -> list[Item]:
        return [i for category in SURFACED for i in self.of(category)]

    @property
    def status(self) -> str:
        return "regressions" if any(i.fails for i in self.items) else "pass"

    @property
    def ratio(self) -> str:
        changed = len(self.surfaced)
        if not changed:
            return f"all clear ({len(self.items)} skipped)"
        return f"{len(self.items) / changed:.1f}x"


def compare(
    candidate: Loaded, baseline: Loaded | None, accepted: frozenset[str]
) -> Report:
    after = candidate.receipts
    if baseline is None:
        items = [
            classify_alone(after[k], accepted, item_id=k, number=n)
            for n, k in enumerate(sorted(after), start=1)
        ]
        return Report(items, True, accepted, candidate.not_read)

    before = baseline.receipts
    if baseline.single_file and candidate.single_file:
        # baseline.json and candidate.json name no task, so pair them. In a
        # folder the file name does say which run it is, so never do it there.
        (old,), (new,) = before.values(), after.values()
        if not old.has_own_id and not new.has_own_id:
            before, after = {old.item_id: old}, {old.item_id: new}
    items = [
        classify(before.get(k), after.get(k), accepted, item_id=k, number=n)
        for n, k in enumerate(sorted({*before, *after}), start=1)
    ]
    return Report(items, False, accepted, candidate.not_read + baseline.not_read)


# --------------------------------------------------------------------------
# Showing values
# --------------------------------------------------------------------------

_SLUG_WORD = re.compile(r"[^\W\d_]{0,24}\d{0,6}[^\W\d_]{0,3}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _is_slug(text: str) -> bool:
    """Words joined by punctuation, so a long one is a name and not a key."""
    return all(_SLUG_WORD.fullmatch(word) for word in re.split(r"[\s_./:-]+", text))


def _words(text: str) -> str:
    return re.sub(r"[\s_./:-]+", " ", text).strip()


def _id_is_safe(item_id: str) -> bool:
    words = _words(item_id)
    slug = _is_slug(item_id)
    return (
        bool(words)
        and not scrub_text(item_id, keep_long_words=slug)[1]
        and not scrub_text(words)[1]
        and clean_text(item_id) == item_id
    )


def display_id(item: Item) -> str:
    if _id_is_safe(item.item_id):
        return clip(item.item_id, 120)
    if _UUID.fullmatch(item.item_id) and not item.item_id[:8].isdigit():
        return f"{item.item_id[:8]}..."
    return f"item {item.number} (ID hidden)"


def _split_at_private(
    path: FieldPath, private: PrivatePaths = _NOTHING_PRIVATE
) -> tuple[FieldPath, FieldPath] | None:
    """The path down to its first private name, and the rest. None if it has none.

    Everything below a private name is private too, at any depth, and so is
    everything in an object listed in ``private``. A name with dots in it, such
    as ``contact.email``, is checked part by part.
    """
    # The part of the receipt goes in front only when two parts disagree.
    start = 1 if path and path[0][0] == "source" else 0
    for at, (kind, name) in enumerate(path):
        # "line #2" is next to the first "line", not inside it.
        if at >= start and kind != "occ" and path[start:at] in private:
            return path[:at], path[at:]
        if kind not in _NAMED_STEPS:
            continue
        end = _private_part(str(name))
        if end:
            parts = str(name).split(".")
            head = (*path[:at], (kind, ".".join(parts[:end])))
            rest = tuple(("key", p) for p in parts[end:])
            return head, (*rest, *path[at + 1 :])
    # A plain value can stand where the other run has a private object.
    return (path, ()) if path[start:] in private else None


def _is_label(name: str) -> bool:
    """``patient name`` alone is a label, not data."""
    return bool(name) and set(_key_words(name).split("_")) <= _LABEL_WORDS


def show_outcome(run: Receipt) -> str:
    return clip(run.outcome, 40)


def show_reason(run: Receipt) -> str:
    """The reason, with a code such as ``save_button_missing`` put into words."""
    # Scrub first: splitting an address or a path into words would hide it.
    text, _ = scrub_text(run.reason, keep_long_words=_is_slug(run.reason))
    if re.fullmatch(r"\w+", text):
        text, _ = scrub_text(_words(text))
    return clip(text, 200)


def _show_step(kind: str, value: str | int) -> str:
    # config[0] is a list position, "config 0" a key and "config #2" a repeat.
    if kind == "index":
        return f"[{value}]"
    if kind == "occ":
        return f" #{value}"
    return f" {clean_text(_words(str(value)))}"


def _field_words(path: FieldPath) -> str:
    names = [i for i, (kind, _) in enumerate(path) if kind in _NAMED_STEPS]
    if names:
        last = names[-1]
        label = str(path[last][1])
        if _is_label(label):
            # The label is safe to show. The keys above it may not be.
            parent = f"{_field_words(path[:last])} " if last else ""
            after = "".join(_show_step(*step) for step in path[last + 1 :])
            return parent + _key_words(label).replace("_", " ") + after
        # Check the names without the positions, which could split up a number.
        name = " ".join(str(path[i][1]) for i in names)
        words, scrubbed = scrub_text(_words(name))
        if scrubbed or not words or scrub_text(name, keep_long_words=_is_slug(name))[1]:
            return f"a {REDACTED} field"
    text = "".join(_show_step(*step) for step in path)
    return re.sub(r" +", " ", text).strip()


def show_field(path: FieldPath, private: PrivatePaths = _NOTHING_PRIVATE) -> str:
    """A field name in words, so a long snake_case name isn't taken for a key."""
    split = _split_at_private(path, private)
    if split is None:
        return clip(_field_words(path), 60)
    head, rest = split
    text = _field_words(head)
    for kind, value in rest:
        # A key below a private name can be data: {"patient": {"Ann Lee": 1}}.
        if kind in _NAMED_STEPS and value in ("field", "key", "value"):
            text += f" {value}"  # How the record is laid out, not data.
        elif kind in _NAMED_STEPS and not _is_label(str(value)):
            text += f" {REDACTED}"
        elif kind in _NAMED_STEPS:
            text += " " + _key_words(str(value)).replace("_", " ")
        else:
            text += _show_step(kind, value)
    return clip(text.strip(), 60)


def show_value(
    path: FieldPath,
    value: Any,
    limit: int = 120,
    private: PrivatePaths = _NOTHING_PRIVATE,
) -> str:
    if value is ABSENT:
        return "not present"
    if value == "" and isinstance(value, str):
        return "empty"
    if _split_at_private(path, private) is not None:
        return REDACTED
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return clip(scrub_text(text)[0], limit) or "empty"


def show_pair(change: FieldChange, limit: int = 120) -> tuple[str, str]:
    before = show_value(change.path, change.before, limit, change.private)
    after = show_value(change.path, change.after, limit, change.private)
    if before == after:
        kinds = [type(v).__name__ for v in (change.before, change.after)]
        if kinds[0] != kinds[1]:
            names = {"str": "text", "int": "number", "float": "number"}
            before, after = (
                f"{text} ({names.get(kind, kind)})"
                for text, kind in zip((before, after), kinds, strict=True)
            )
        elif before != REDACTED:
            after += " (differs in the part not shown)"
    return before, after


def describe_state(state: Mapping[FieldPath, Any], private: PrivatePaths) -> str:
    return "; ".join(
        f"{show_field(p, private)}: {show_value(p, v, private=private)}"
        for p, v in state.items()
    )


# --------------------------------------------------------------------------
# Case cards
# --------------------------------------------------------------------------


def _case_record(item: Item, run: Receipt) -> str:
    parts = []
    if item.category == REGRESSION:
        was = f", {item.baseline.outcome} before" if item.baseline else ""
        parts.append(f"The run ended {run.outcome}{was}.")
    parts += [f"{note}." for note in item.notes if note != "Not in the baseline"]
    for change in item.changes:
        before, after = show_pair(change, 60)
        name = show_field(change.path, change.private)
        if scrub_text(name)[1]:
            name = "A private field"  # The site refuses "patient name" as text.
        parts.append(f"{name}: was {before}, now {after}.")
    if item.category == REGRESSION and run.reason:
        parts.append(f"Reason: {show_reason(run)}.")
    if not item.changes:
        if run.state:
            parts.append(f"Saved record: {describe_state(run.state, run.private)}.")
        elif run.state is None:
            parts.append("No saved values were recorded.")
    return " ".join(parts)


def _case_grade(run: Receipt, accepted: frozenset[str]) -> str:
    if run.grade:
        return run.grade
    if run.outcome in accepted:
        return "pass"
    return "fail" if run.outcome in ("FAILED", "FAIL") else "none"


def build_case_card(item: Item, accepted: frozenset[str]) -> dict[str, Any] | None:
    """One card with only fields /commons/case accepts, or None if no run exists."""
    run = item.candidate
    if run is None:
        return None
    hidden = False
    title = run.title
    if not title:
        if _id_is_safe(item.item_id):
            title = _words(item.item_id)
            title = title[:1].upper() + title[1:]
        else:
            title, hidden = f"Agent run {item.number}", True
    raw = {
        "title": (title, 90),
        "app": (run.app or "App not recorded", 60),
        "claim": (run.claim or "No agent claim was recorded.", 240),
        "record": (_case_record(item, run), 240),
    }
    card: dict[str, Any] = {}
    for key, (text, limit) in raw.items():
        card[key], scrubbed = refuse_or_scrub_text(text, limit)
        if not card[key]:
            card[key], scrubbed = WITHHELD[:limit], True
        hidden = hidden or scrubbed or REDACTED in text
    card["grade"] = _case_grade(run, accepted)
    card["scrubbed"] = hidden
    return card


def build_case_cards(report: Report) -> dict[str, Any]:
    disputed = [i for i in report.surfaced if i.fails]
    cards = [build_case_card(i, report.accepted) for i in disputed]
    return {
        "schema": CASE_SCHEMA,
        "commons_url": COMMONS_URL,
        "cards": [c for c in cards if c is not None],
    }


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


def md(raw: str) -> str:
    """Text that can't format, link, mention anyone or leave its table cell."""
    text = clean_text(raw).replace("&", "&amp;")
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"[\\`*_{}\[\]()!|~]", r"\\\g<0>", text)
    # A zero-width space stops mentions, issue links and bare web links. "&#"
    # can't occur here: every "&" above is already "&amp;", "&lt;" or "&gt;".
    text = re.sub(r"[#@]", "\\g<0>\u200b", text)
    return re.sub(
        r"://|www\.", lambda m: m[0][0] + "\u200b" + m[0][1:], text, flags=re.I
    )


_LABELS = {
    REGRESSION: "New regression",
    CHANGED: "Changed record",
    NEW_PASS: "Now passes",
    STILL_STOPPED: "Still stopped",
}
_MAX_FIELDS = 6


def _row(item: Item, single_run: bool) -> str:
    label = _LABELS[item.category]
    if single_run:
        label = "Duplicate save" if item.category == CHANGED else "Not accepted"
    elif item.baseline is None and item.category == CHANGED:
        label = "New run, duplicate save"
    elif item.baseline is None and item.category == NEW_PASS:
        label = "New run, passes"
    elif item.candidate is None:
        label = "Run missing"
    now = md(show_outcome(item.candidate)) if item.candidate else "no run"
    if single_run:
        outcome = now
    else:
        was = md(show_outcome(item.baseline)) if item.baseline else "no run"
        outcome = now if was == now else f"{was} → {now}"

    details = [md(note) for note in item.notes]
    for change in item.changes[:_MAX_FIELDS]:
        before, after = show_pair(change)
        details.append(
            f"{md(show_field(change.path, change.private))}: {md(before)} → {md(after)}"
        )
    if len(item.changes) > _MAX_FIELDS:
        details.append(f"{len(item.changes) - _MAX_FIELDS} more fields changed")
    run = item.candidate
    if run is not None:
        if run.reason and item.category in (REGRESSION, STILL_STOPPED):
            details.append(f"Reason: {md(show_reason(run))}")
        if single_run and run.state:
            details.append(
                f"Saved record: {md(clip(describe_state(run.state, run.private), 300))}"
            )
    cell = "<br>".join(details) or "No saved values changed"
    return f"| {md(display_id(item))} | {label} | {outcome} | {cell} |"


def _render(report: Report, title: str, card_count: int, max_rows: int) -> str:
    total, surfaced = len(report.items), report.surfaced
    skipped = total - len(surfaced)
    icon = "✅" if report.status == "pass" else "❌"
    out = [f"### {icon} {md(clip(title, 200)) or 'OpenAdapt'}", ""]
    runs = "run" if total == 1 else "runs"
    need = "needs" if len(surfaced) == 1 else "need"
    if surfaced:
        rest = "with no duplicate save" if report.single_run else "and unchanged"
        out.append(
            f"**{len(surfaced)} of {total} {runs} {need} a look.** "
            f"{skipped} accepted {rest}, so you can skip them."
        )
    elif report.single_run:
        out.append(f"**All clear.** {total} {runs} read, all accepted.")
    else:
        out.append(f"**All clear.** {total} {runs} compared, none changed.")
    out.append("")
    if report.single_run:
        stats = [
            ("Runs read", total),
            ("Accepted", skipped),
            ("Not accepted", len(report.of(REGRESSION))),
            ("Duplicate saves", len(report.of(CHANGED))),
        ]
    else:
        stats = [("Runs compared", total), ("Accepted and unchanged", skipped)]
        stats += [
            ("New regressions", len(report.of(REGRESSION))),
            ("Changed records", len(report.of(CHANGED))),
            ("Now passing", len(report.of(NEW_PASS))),
            ("Still stopped", len(report.of(STILL_STOPPED))),
        ]
    out += ["| Result | Runs |", "| --- | ---: |"]
    out += [f"| {name} | {count} |" for name, count in stats]
    if not report.single_run:
        out.append(f"| Review reduction | {report.ratio} |")
    out.append("")
    if surfaced:
        out += [
            "| Run | Result | Outcome | What changed |",
            "| --- | --- | --- | --- |",
        ]
        out += [_row(item, report.single_run) for item in surfaced[:max_rows]]
        out.append("")
        if len(surfaced) > max_rows:
            out += [f"{len(surfaced) - max_rows} more runs are not shown here.", ""]
    if report.not_read:
        noun = "file" if report.not_read == 1 else "files"
        out += [
            f"{report.not_read} other JSON {noun} in run folders not read. "
            "Only `receipt.json` or `receipt.card.json` is read there.",
            "",
        ]
    if card_count:
        noun = "case card" if card_count == 1 else "case cards"
        out += [
            f"{card_count} {noun} ready. To ask other people to rule on a run, "
            f"read its card first, then paste it at [{COMMONS_URL}]({COMMONS_URL}).",
            "",
        ]
    out.append(
        "<sub>Signatures were not checked here. Values that look like personal "
        "data or secrets are redacted.</sub>"
    )
    return "\n".join(out) + "\n"


def render_markdown(
    report: Report, title: str, card_count: int, max_chars: int = MAX_SUMMARY_CHARS
) -> str:
    rows = max(len(report.surfaced), 1)
    while True:
        text = _render(report, title, card_count, rows)
        if len(text) <= max_chars or rows == 0:
            return text
        rows //= 2


def render_error(title: str, message: str) -> str:
    return (
        f"### ❌ {md(clip(title, 200)) or 'OpenAdapt'}\n\n"
        f"**The receipts could not be compared.** {md(message)}\n"
    )


# --------------------------------------------------------------------------
# Pull request comment
# --------------------------------------------------------------------------


class CommentError(Exception):
    """The comment wasn't posted. The message is safe to print."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would send the token on to wherever a redirect points.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_MAX_PAGES = 100
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def github_api_base(env: Mapping[str, str]) -> str:
    """``https://api.github.com``, or the runner's own ``GITHUB_API_URL``."""
    raw = env.get("GITHUB_API_URL", "").strip() or "https://api.github.com"
    try:
        parts = urllib.parse.urlsplit(raw)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise CommentError("GITHUB_API_URL is not a valid address") from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or re.search(r"[\s\\]", raw)
    ):
        raise CommentError("GITHUB_API_URL must be a plain https address")
    return raw.rstrip("/")


def pull_request_number(env: Mapping[str, str]) -> int | None:
    event_path = env.get("GITHUB_EVENT_PATH", "").strip()
    if event_path:
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            event = None
        if isinstance(event, dict):
            pull = event.get("pull_request")
            issue = event.get("issue")
            if not isinstance(pull, dict) and isinstance(issue, dict):
                pull = issue if issue.get("pull_request") else None
            number = pull.get("number") if isinstance(pull, dict) else None
            if isinstance(number, int) and not isinstance(number, bool) and number > 0:
                return number
    match = re.fullmatch(r"refs/pull/([1-9][0-9]*)/\w+", env.get("GITHUB_REF", ""))
    return int(match[1]) if match else None


class GitHub:
    def __init__(
        self,
        base: str,
        token: str,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self._base = base
        self._token = token
        self._opener = opener or urllib.request.build_opener(_NoRedirect)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            self._base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "User-Agent": "openadapt-diff-card",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self._opener.open(request, timeout=20) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            hint = ""
            if exc.code in (401, 403, 404):
                hint = "; the job needs `pull-requests: write`"
            raise CommentError(f"GitHub answered HTTP {exc.code}{hint}") from None
        except (OSError, ValueError) as exc:
            name = type(exc).__name__
            raise CommentError(f"GitHub could not be reached ({name})") from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise CommentError("GitHub's answer was too large")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise CommentError("GitHub's answer was not JSON") from None


def _find_comment(api: GitHub, repo: str, number: int) -> int | None:
    """Our earlier comment. The marker alone is not enough: anyone can type it."""
    own_login: str | None = None
    asked = False
    for page in range(1, _MAX_PAGES + 1):
        path = f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
        comments = api.call("GET", path)
        if not isinstance(comments, list):
            raise CommentError("GitHub's comment list was not a list")
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            body, user, found = (comment.get(k) for k in ("body", "user", "id"))
            if not isinstance(body, str) or not body.startswith(MARKER):
                continue
            if not isinstance(user, dict) or not isinstance(found, int):
                continue
            if user.get("type") == "Bot":
                return found
            if not asked:
                asked = True
                try:
                    me = api.call("GET", "/user")
                    own_login = me.get("login") if isinstance(me, dict) else None
                except CommentError:
                    pass  # The workflow token is a bot and can't read /user.
            if own_login and user.get("login") == own_login:
                return found
        if len(comments) < 100:
            return None
    raise CommentError("the pull request has too many comments to search")


def post_comment(
    markdown: str,
    token: str,
    env: Mapping[str, str],
    opener: urllib.request.OpenerDirector | None = None,
) -> str:
    """Update our comment on this pull request, or add it. Returns which."""
    number = pull_request_number(env)
    if number is None:
        raise CommentError("this run is not for a pull request")
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+", repo):
        raise CommentError("GITHUB_REPOSITORY is not set to owner/name")
    if not token or re.search(r"\s", token):
        raise CommentError("no usable github-token")
    api = GitHub(github_api_base(env), token, opener)
    body = {"body": f"{MARKER}\n{markdown}"}
    existing = _find_comment(api, repo, number)
    if existing is not None:
        api.call("PATCH", f"/repos/{repo}/issues/comments/{existing}", body)
        return "updated"
    api.call("POST", f"/repos/{repo}/issues/{number}/comments", body)
    return "created"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _annotate(level: str, message: str) -> None:
    text = _one_line(message).replace("%", "%25")
    print(f"::{level} title=OpenAdapt diff card::{text}")


def _append(env: Mapping[str, str], variable: str, text: str) -> None:
    path = env.get(variable, "").strip()
    if path:
        with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)


def _write_outputs(env: Mapping[str, str], values: Mapping[str, Any]) -> None:
    lines = []
    for name in OUTPUT_NAMES:
        # Only line breaks go: a path may hold two spaces in a row.
        value = re.sub(r"[\r\n]", "", str(values.get(name, "")))
        lines.append(f"{name}={value}\n")
    _append(env, "GITHUB_OUTPUT", "".join(lines))


def _write_file(path: Path, text: str, label: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise DiffCardError(f"could not write {label}: {exc.strerror}") from None


def _flag(value: str, name: str, choices: Sequence[str] = ("true", "false")) -> str:
    word = value.strip().lower()
    if word not in choices:
        raise DiffCardError(f"{name} must be one of: {', '.join(choices)}")
    return word


def _output_path(value: str, name: str) -> Path:
    if not value.strip() or re.search(r"[\r\n]", value):
        raise DiffCardError(f"{name} must be a file path")
    path = Path(value.strip())
    if path.is_dir():
        raise DiffCardError(f"{name} is a folder, not a file")
    return path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diff-card",
        description="Report only the OpenAdapt runs whose outcome or record changed.",
        allow_abbrev=False,
    )
    parser.add_argument("--candidate", required=True, help="Receipt file or folder.")
    parser.add_argument("--baseline", default="", help="Receipt file or folder.")
    parser.add_argument("--fail-on-regression", default="true", help="true or false.")
    parser.add_argument("--accepted-outcomes", default="VERIFIED")
    parser.add_argument(
        "--post-pr-comment", default="false", help="true, false or required."
    )
    parser.add_argument("--case-cards-output", default="openadapt-case-cards.json")
    parser.add_argument("--summary-output", default="openadapt-diff-card.md")
    parser.add_argument("--title", default="OpenAdapt Release Diff")
    return parser


def _comment(
    mode: str,
    markdown: str,
    env: Mapping[str, str],
    opener: urllib.request.OpenerDirector | None,
) -> bool:
    """Post if asked to. False only when posting was required and failed."""
    if mode == "false":
        return True
    try:
        done = post_comment(markdown, env.get("INPUT_GITHUB_TOKEN", ""), env, opener)
    except CommentError as exc:
        level = "error" if mode == "required" else "warning"
        _annotate(level, f"Pull request comment not posted: {exc}")
        return mode != "required"
    print(f"Pull request comment {done}.")
    return True


def run(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> int:
    env = os.environ if env is None else env
    args = _parser().parse_args(argv)
    mode = "false"
    summary_path: Path | None = None
    try:
        mode = _flag(
            args.post_pr_comment, "post-pr-comment", ("true", "false", "required")
        )
        gate = _flag(args.fail_on_regression, "fail-on-regression") == "true"
        accepted = frozenset(
            clean_text(word).upper()
            for word in args.accepted_outcomes.split(",")
            if word.strip()
        )
        if not accepted:
            raise DiffCardError("accepted-outcomes must name at least one outcome")
        cards_path = _output_path(args.case_cards_output, "case-cards-output")
        summary_file = _output_path(args.summary_output, "summary-output")
        written = frozenset({cards_path.resolve(), summary_file.resolve()})
        if len(written) == 1:
            raise DiffCardError("case-cards-output and summary-output are the same")
        inputs = {
            Path(p.strip()).resolve()
            for p in (args.candidate, args.baseline)
            if p.strip()
        }
        if written & inputs:
            raise DiffCardError("an output path would overwrite an input")
        summary_path = summary_file
        if not args.candidate.strip():
            raise DiffCardError("candidate is empty")

        # Skip our own files from an earlier run, in case they sit in the folder.
        baseline = None
        if args.baseline.strip():
            baseline = load_receipts(
                args.baseline.strip(), "baseline", env=env, skip=written
            )
        candidate = load_receipts(
            args.candidate.strip(), "candidate", env=env, skip=written
        )
        report = compare(candidate, baseline, accepted)
        cards = build_case_cards(report)
        count = len(cards["cards"])
        markdown = render_markdown(report, args.title, count)
        _write_file(
            cards_path,
            json.dumps(cards, indent=2, ensure_ascii=False) + "\n",
            "case-cards-output",
        )
        _write_file(summary_path, markdown, "summary-output")
    except Exception as exc:  # noqa: BLE001 - every failure must report an error status
        # Another exception's text could quote a receipt value, so name its type only.
        known = isinstance(exc, DiffCardError)
        message = str(exc) if known else f"unexpected {type(exc).__name__}"
        markdown = render_error(args.title, message)
        shown = ""
        if summary_path is not None:
            try:
                _write_file(summary_path, markdown, "summary-output")
                shown = str(summary_path)
            except DiffCardError:
                pass
        _write_outputs(env, {"status": "error", "summary-markdown-path": shown})
        _append(env, "GITHUB_STEP_SUMMARY", markdown)
        _annotate("error", message)
        _comment(mode, markdown, env, opener)
        return 1

    surfaced = len(report.surfaced)
    _write_outputs(
        env,
        {
            "status": report.status,
            "total-items": len(report.items),
            "unchanged-verified": len(report.items) - surfaced,
            "changed-count": surfaced,
            "regression-count": len(report.of(REGRESSION)),
            "changed-effect-count": len(report.of(CHANGED)),
            "new-pass-count": len(report.of(NEW_PASS)),
            "still-stopped-count": len(report.of(STILL_STOPPED)),
            "review-reduction-ratio": report.ratio,
            "case-cards-path": cards_path,
            "summary-markdown-path": summary_path,
        },
    )
    _append(env, "GITHUB_STEP_SUMMARY", markdown)
    print(f"{report.status}: {surfaced} of {len(report.items)} runs to review.")
    posted = _comment(
        mode,
        render_markdown(report, args.title, count, MAX_COMMENT_CHARS),
        env,
        opener,
    )
    if gate and report.status != "pass":
        _annotate(
            "error", "Runs regressed or changed what they saved. See the summary."
        )
        return 1
    return 0 if posted else 1


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(run())


if __name__ == "__main__":
    main()
