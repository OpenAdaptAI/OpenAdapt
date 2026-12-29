"""Read one agent run receipt, and put its fields into words that are safe to show.

``diff_card.py`` compares what this module reads. Like that file and
``diff_scrub.py``, it exists twice, under ``openadapt/`` and
``.github/actions/diff-card/``, and a test keeps the two copies identical.
Standard library only. It reads receipts; it does not check their signatures.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

if __package__:
    from openadapt.diff_scrub import (
        LABEL_WORDS,
        PRIVATE_KEY_NAME,
        REDACTED,
        clean_text,
        clip,
        scrub_text,
    )
else:  # The GitHub Action runs these files with no package around them.
    from diff_scrub import (
        LABEL_WORDS,
        PRIVATE_KEY_NAME,
        REDACTED,
        clean_text,
        clip,
        scrub_text,
    )

CARD_SCHEMA = "openadapt.receipt-card/v1"
COMPARISON_SCHEMA = "openadapt.comparison/v1"
WRAP_SCHEMA = "openadapt.wrap_receipt/v1"
TRANSFER_SCHEMA = "openadapt.cross-app-transfer/v1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
PREDICATE_TYPE = "https://openadapt.ai/record/run/v1"

DEFAULT_ACCEPTED = "VERIFIED"
# Outcomes OpenAdapt's own tools use for a run that must not count as a pass.
# Anything that is in neither set is an error, never a silent stop.
KNOWN_STOPS = frozenset(
    "STOPPED FAILED FAIL UNKNOWN HALTED HALT BLOCKED REFUSED REFUTED UNCERTAIN"
    " UNCHECKED ERROR DUPLICATE UNCONFIRMED_WRITE COMPLETED_UNVERIFIED"
    " RECONCILIATION_REQUIRED BLOCKED_PRECOMMIT HALTED_BEFORE_EFFECT"
    " REJECTED_POLICY ROLLED_BACK ROLLED_BACK_VERIFIED".split()
)
# A run whose record was reopened by the caller's reader, with no other check.
READ_BACK = "READ_BACK"
NOT_DONE = "NOT_DONE"


class DiffCardError(Exception):
    """The inputs can't be compared. The message is safe to print."""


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
NOTHING_PRIVATE: PrivatePaths = frozenset()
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
    private: PrivatePaths = NOTHING_PRIVATE
    # How each write was checked. This is not what was saved.
    checks: Mapping[FieldPath, Any] | None = None
    saves: int | None = None
    # For a format with its own outcome words: does this one count as a pass?
    # None leaves it to the accepted outcomes.
    passed: bool | None = None
    # No check graded this run. Its record can only be compared with another's.
    ungraded: bool = False
    # The saved values came from the caller's own reader.
    caller_values: bool = False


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


def show_name(name: str) -> str:
    """A file name or ID for a message, with anything private cut out."""
    return repr(clip(scrub_text(name, keep_long_words=is_slug(name))[0], 120))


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
        if PRIVATE_KEY_NAME.fullmatch(words):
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


def read_outcome(raw: str) -> str:
    # Scrub before changing case: some of the patterns are case-sensitive.
    text, _ = scrub_text(raw, keep_long_words=is_slug(raw))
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


# ``openadapt.wrap()`` outcomes other than "confirmed". None of them is a pass.
_WRAP_STOPS = frozenset({"refuted", "uncertain", "blocked", "unchecked", "error"})


def _read_wrap(data: Mapping[str, Any]) -> dict[str, Any]:
    """A receipt from ``openadapt.wrap()``. It holds no saved values."""
    word = _first_text(data, "outcome")
    how = _first_text(data, "checked_how") or "unchecked"
    passed = word == "confirmed" and how != "unchecked"
    if word != "confirmed" and word not in _WRAP_STOPS:
        raise ValueError(f"unknown wrap outcome {show_name(word)}")
    label = word.upper()
    if word == "confirmed" and not passed:
        label += " (UNCHECKED)"
    private: set[FieldPath] = set()
    # A pass for another record, or by a weaker check, is not the same pass.
    seen = {"checked how": how, "identity": data.get("identity") or {}}
    checks = dict(_flatten(seen, private)) if passed else None
    return {
        "outcome": label,
        "passed": passed,
        "checks": checks,
        "private": frozenset(private),
        "title": _first_text(data, "action"),
    }


_TRANSFER_STOP = re.compile(r"(?:blocked|failed|refused)_[a-z_]+")


def _read_transfer(data: Mapping[str, Any]) -> dict[str, Any]:
    """A cross-app filing receipt.

    ``staged_pending_human_sign`` covers two different results: a draft that was
    saved, reopened and matched, and a form that was filled in and never saved.
    Only the first is a pass, and the outcome always says which one it was.
    """
    status, tier, readback = (
        data.get(k) for k in ("status", "authority_tier", "readback")
    )
    if tier not in ("read_only", "stage_draft", "commit_final"):
        raise ValueError(f"unknown authority_tier {show_name(str(tier))}")
    if readback not in ("not_attempted", "matched", "mismatch", "unavailable"):
        raise ValueError(f"unknown readback {show_name(str(readback))}")
    needs = {
        "committed_final": "commit_final",
        "staged_pending_human_sign": "stage_draft",
    }
    if (
        not isinstance(status, str)
        or status not in (*needs, "read_only")
        and not _TRANSFER_STOP.fullmatch(status)
    ):
        raise ValueError(f"unknown filing status {show_name(str(status))}")
    passed = readback == "matched" and needs.get(status) == tier
    label = status.upper()
    if status in needs or readback != "not_attempted":
        label += f" ({str(readback).upper()})"
    checks = None
    if passed:
        checks = {
            (("field", name),): data.get(key)
            for name, key in (
                ("filing", "status"),
                ("authority tier", "authority_tier"),
                ("readback", "readback"),
                ("target record", "target_primary_id_sha256"),
                ("filed document", "artifact_sha256"),
            )
        }
    return {"outcome": label, "passed": passed, "checks": checks}


def _read_comparison(
    document: Mapping[str, Any], *, fallback_id: str, source: str
) -> Receipt:
    """A file from ``openadapt.diff_receipt.write_comparison``.

    It holds the producer's receipt unchanged, and what the caller added to it.
    """
    own_id = _read_id({"task_id": document.get("task_id")})
    if not own_id:
        raise ValueError("a comparison needs a task_id")
    inner = document.get("receipt")
    private: set[FieldPath] = set()
    state = _read_state({"reopened_record": document.get("reopened_record")}, private)
    if inner is not None:
        if isinstance(inner, dict) and inner.get("schema") == COMPARISON_SCHEMA:
            raise ValueError("a comparison can't hold another comparison")
        run = parse_receipt(inner, fallback_id=fallback_id, source=source)
    elif state:
        claim = document.get("agent_claim")
        run = Receipt(
            item_id=own_id,
            has_own_id=True,
            source=source,
            outcome=NOT_DONE if claim is False else READ_BACK,
            passed=claim is not False,
            ungraded=True,
        )
    else:
        raise ValueError("a comparison needs a receipt or a reopened_record")
    saves = _read_saves(document)
    return replace(
        run,
        item_id=own_id,
        has_own_id=True,
        app=_first_text(document, "app") or run.app,
        claim=_read_claim(document) or run.claim,
        state=run.state if state is None else state,
        private=run.private | private,
        saves=run.saves if saves is None else saves,
        caller_values=state is not None,
    )


def parse_receipt(document: Any, *, fallback_id: str, source: str) -> Receipt:
    """Read one receipt in any supported format. Raises ValueError if it isn't one."""
    if not isinstance(document, dict):
        raise ValueError("a receipt must be a JSON object")
    if document.get("schema") == COMPARISON_SCHEMA:
        return _read_comparison(document, fallback_id=fallback_id, source=source)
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
    own_id = _read_id(data)
    run = Receipt(
        item_id=own_id or fallback_id,
        has_own_id=bool(own_id),
        source=source,
        outcome=read_outcome(outcome),
        title=_first_text(data, "title", "task_title", "task") or program_name,
        app=_first_text(data, "app", "application"),
        claim=_read_claim(data),
        grade=_read_grade(data),
        reason=_first_text(data, "reason", "reason_code"),
        state=state,
        private=frozenset(private),
        checks=_read_run_lines(data) if signed else None,
        saves=_read_saves(data),
    )
    if not signed and data.get("schema") == WRAP_SCHEMA:
        return replace(run, **_read_wrap(data))
    if not signed and data.get("schema_version") == TRANSFER_SCHEMA:
        return replace(run, **_read_transfer(data))
    return run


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


# --------------------------------------------------------------------------
# Showing values
# --------------------------------------------------------------------------

_SLUG_WORD = re.compile(r"[^\W\d_]{0,24}\d{0,6}[^\W\d_]{0,3}")


def is_slug(text: str) -> bool:
    """Words joined by punctuation, so a long one is a name and not a key."""
    return all(_SLUG_WORD.fullmatch(word) for word in re.split(r"[\s_./:-]+", text))


def in_words(text: str) -> str:
    return re.sub(r"[\s_./:-]+", " ", text).strip()


def id_is_safe(item_id: str) -> bool:
    words = in_words(item_id)
    slug = is_slug(item_id)
    return (
        bool(words)
        and not scrub_text(item_id, keep_long_words=slug)[1]
        and not scrub_text(words)[1]
        and clean_text(item_id) == item_id
    )


def _split_at_private(
    path: FieldPath, private: PrivatePaths = NOTHING_PRIVATE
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
    return bool(name) and set(_key_words(name).split("_")) <= LABEL_WORDS


def show_outcome(run: Receipt) -> str:
    return clip(run.outcome, 60)


def show_reason(run: Receipt) -> str:
    """The reason, with a code such as ``save_button_missing`` put into words."""
    # Scrub first: splitting an address or a path into words would hide it.
    text, _ = scrub_text(run.reason, keep_long_words=is_slug(run.reason))
    if re.fullmatch(r"\w+", text):
        text, _ = scrub_text(in_words(text))
    return clip(text, 200)


def _show_step(kind: str, value: str | int) -> str:
    # config[0] is a list position, "config 0" a key and "config #2" a repeat.
    if kind == "index":
        return f"[{value}]"
    if kind == "occ":
        return f" #{value}"
    return f" {clean_text(in_words(str(value)))}"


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
        words, scrubbed = scrub_text(in_words(name))
        if scrubbed or not words or scrub_text(name, keep_long_words=is_slug(name))[1]:
            return f"a {REDACTED} field"
    text = "".join(_show_step(*step) for step in path)
    return re.sub(r" +", " ", text).strip()


def show_field(path: FieldPath, private: PrivatePaths = NOTHING_PRIVATE) -> str:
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
    private: PrivatePaths = NOTHING_PRIVATE,
) -> str:
    if value is ABSENT:
        return "not present"
    if value == "" and isinstance(value, str):
        return "empty"
    if _split_at_private(path, private) is not None:
        return REDACTED
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return clip(scrub_text(text)[0], limit) or "empty"


def describe_state(state: Mapping[FieldPath, Any], private: PrivatePaths) -> str:
    return "; ".join(
        f"{show_field(p, private)}: {show_value(p, v, private=private)}"
        for p, v in state.items()
    )
