"""Compare agent run receipts and report only the runs that changed.

``openadapt diff`` and the ``diff-card`` GitHub Action both run this module. It
exists twice, as ``openadapt/diff_card.py`` and
``.github/actions/diff-card/diff_card.py``, and a test keeps the two files
identical byte for byte. Edit one, then copy it over the other. The same goes
for ``diff_scrub.py``, which cuts out personal data.

Standard library only, and no network calls. It reads receipts; it does not
check their signatures (``.github/actions/verify-seal`` does).

How a pair is sorted. "Accepted" means the outcome is a pass for that kind of
receipt (``_WRAP_STOPS``, ``_read_transfer``) or is named in the accepted
outcomes. ``*`` marks the ones that fail the check:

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

An outcome that is neither accepted nor a known stop is an error, and so is a
baseline in which no run was accepted: a wrong name in the settings would
otherwise turn every regression into ``still_stopped``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

if __package__:
    from openadapt.diff_scrub import (
        LABEL_WORDS,
        PRIVATE_KEY_NAME,
        REDACTED,
        WITHHELD,
        clean_text,
        clip,
        refuse_or_scrub_text,
        scrub_text,
    )
else:  # The GitHub Action runs these files with no package around them.
    from diff_scrub import (
        LABEL_WORDS,
        PRIVATE_KEY_NAME,
        REDACTED,
        WITHHELD,
        clean_text,
        clip,
        refuse_or_scrub_text,
        scrub_text,
    )

CARD_SCHEMA = "openadapt.receipt-card/v1"
CASE_SCHEMA = "openadapt.case-card/v1"
COMMONS_URL = "https://openadapt.ai/commons/case"
COMPARISON_SCHEMA = "openadapt.comparison/v1"
WRAP_SCHEMA = "openadapt.wrap_receipt/v1"
TRANSFER_SCHEMA = "openadapt.cross-app-transfer/v1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
PREDICATE_TYPE = "https://openadapt.ai/record/run/v1"

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 10_000
# GitHub refuses a job summary over 1 MiB.
MAX_SUMMARY_CHARS = 240_000

REGRESSION = "new_regression"
CHANGED = "changed_effect"
NEW_PASS = "new_pass"
STILL_STOPPED = "still_stopped"
UNCHANGED = "unchanged_verified"
SURFACED = (REGRESSION, CHANGED, NEW_PASS, STILL_STOPPED)

NOT_COMPARED = "Saved values not compared (checks only)"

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


# ``openadapt.wrap()`` outcomes other than "confirmed". None of them is a pass.
_WRAP_STOPS = frozenset({"refuted", "uncertain", "blocked", "unchecked", "error"})


def _read_wrap(data: Mapping[str, Any]) -> dict[str, Any]:
    """A receipt from ``openadapt.wrap()``. It holds no saved values."""
    word = _first_text(data, "outcome")
    how = _first_text(data, "checked_how") or "unchecked"
    passed = word == "confirmed" and how != "unchecked"
    if word != "confirmed" and word not in _WRAP_STOPS:
        raise ValueError(f"unknown wrap outcome {_show(word)}")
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
        raise ValueError(f"unknown authority_tier {_show(str(tier))}")
    if readback not in ("not_attempted", "matched", "mismatch", "unavailable"):
        raise ValueError(f"unknown readback {_show(str(readback))}")
    needs = {
        "committed_final": "commit_final",
        "staged_pending_human_sign": "stage_draft",
    }
    if (
        not isinstance(status, str)
        or status not in (*needs, "read_only")
        and not _TRANSFER_STOP.fullmatch(status)
    ):
        raise ValueError(f"unknown filing status {_show(str(status))}")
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


def is_accepted(run: Receipt, accepted: frozenset[str]) -> bool:
    return bool(run.passed) or run.outcome in accepted


def _has_values(run: Receipt | None) -> bool:
    return run is not None and bool(run.state)


def is_duplicate_save(
    baseline: Receipt | None, candidate: Receipt, accepted: frozenset[str]
) -> bool:
    """The candidate saved more than once, and more often than the baseline allows.

    With no baseline run, or no count in it, one save is allowed. A baseline that
    wasn't accepted doesn't excuse an accepted run that saved twice.
    """
    allowed = 1
    if baseline is not None and (
        is_accepted(baseline, accepted) or not is_accepted(candidate, accepted)
    ):
        allowed = max(baseline.saves or 1, 1)
    return candidate.saves is not None and candidate.saves > allowed


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def classify_alone(
    candidate: Receipt, accepted: frozenset[str], *, item_id: str, number: int
) -> Item:
    """Sort a run that has nothing to be compared with."""
    ok = is_accepted(candidate, accepted) and not candidate.ungraded
    duplicate = is_duplicate_save(None, candidate, accepted)
    category = REGRESSION if not ok else CHANGED if duplicate else UNCHANGED
    item = Item(item_id, number, category, None, candidate, fails=not ok or duplicate)
    if duplicate:
        item.notes.append(f"Duplicate save: saved {candidate.saves} times")
    if candidate.ungraded:
        item.notes.append("No check graded this run and there is no baseline record")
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
    was_ok = baseline is not None and is_accepted(baseline, accepted)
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
    # A record nobody graded only passes against another one like it.
    lost_check = candidate.ungraded and not baseline.ungraded
    now_ok = is_accepted(candidate, accepted) and not lost_check
    recovered = now_ok and not was_ok
    item = Item(item_id, number, UNCHANGED, baseline, candidate)
    # A place that is private in one run is private in both.
    private = baseline.private | candidate.private
    item.changes = diff_state(baseline.state, candidate.state, private)
    before, after = baseline.saves, candidate.saves
    # A run that recovers is expected to save fields that weren't there before,
    # and to have its writes checked differently.
    broken = any(not recovered or c.before is not ABSENT for c in item.changes)
    if baseline.checks is not None and candidate.checks is not None:
        rechecked = diff_state(baseline.checks, candidate.checks, private)
        broken = broken or bool(rechecked and not recovered)
        item.changes += rechecked
    elif baseline.checks is not None and now_ok and not recovered:
        item.notes.append("How the write was checked is no longer recorded")
        broken = True
    differs = bool(item.changes)
    if lost_check:
        item.notes.append("No check graded this run")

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

    @property
    def not_compared(self) -> int:
        """Accepted runs whose saved values were not compared with anything."""
        return sum(
            i.candidate is not None
            and is_accepted(i.candidate, self.accepted)
            and not (_has_values(i.candidate) and _has_values(i.baseline))
            for i in self.items
            if i.baseline is not None or self.single_run
        )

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
            word = "checks only" if self.not_compared else "all clear"
            return f"{word} ({len(self.items)} skipped)"
        return f"{len(self.items) / changed:.1f}x"


def read_words(text: str) -> frozenset[str]:
    """Outcome names from a comma-separated setting."""
    return frozenset(read_outcome(w) for w in text.split(",") if w.strip())


def _refuse_unknown(
    receipts: Iterable[Receipt],
    label: str,
    accepted: frozenset[str],
    stopped: frozenset[str],
) -> None:
    for run in receipts:
        if run.passed is None and run.outcome not in accepted | stopped | KNOWN_STOPS:
            raise DiffCardError(
                f"{label} file {_show(run.source)} has the outcome "
                f"{_show(run.outcome)}, which is not a known pass or stop. Name it "
                "in accepted-outcomes if it is a pass, or in stopped-outcomes"
            )


def compare(
    candidate: Loaded,
    baseline: Loaded | None,
    accepted: frozenset[str],
    stopped: frozenset[str] = frozenset(),
    allow_empty_baseline: bool = False,
) -> Report:
    """Pair the runs and sort each pair. Raises DiffCardError on bad settings."""
    if accepted & stopped:
        raise DiffCardError("an outcome is both accepted and stopped")
    _refuse_unknown(candidate.receipts.values(), "candidate", accepted, stopped)
    after = candidate.receipts
    if baseline is not None:
        runs = baseline.receipts.values()
        _refuse_unknown(runs, "baseline", accepted, stopped)
        if not allow_empty_baseline and not any(is_accepted(r, accepted) for r in runs):
            found = ", ".join(sorted({_show(r.outcome) for r in runs})[:5])
            raise DiffCardError(
                f"no baseline run was accepted (outcomes: {found}), so a regression "
                "could not be seen. Check accepted-outcomes, or set "
                "allow-empty-baseline if this is expected"
            )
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
    return bool(name) and set(_key_words(name).split("_")) <= LABEL_WORDS


def show_outcome(run: Receipt) -> str:
    return clip(run.outcome, 60)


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
    if run.ungraded:
        return "none"
    if is_accepted(run, accepted):
        return "pass"
    return "fail" if run.outcome in ("FAILED", "FAIL", "REFUTED") else "none"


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


def result_label(item: Item, single_run: bool) -> str:
    if single_run:
        return "Duplicate save" if item.category == CHANGED else "Not accepted"
    if item.baseline is None and item.category == CHANGED:
        return "New run, duplicate save"
    if item.baseline is None and item.category == NEW_PASS:
        return "New run, passes"
    return "Run missing" if item.candidate is None else _LABELS[item.category]


def _row(item: Item, single_run: bool) -> str:
    label = result_label(item, single_run)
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
    unseen = report.not_compared
    icon = "❌" if report.status != "pass" else "⚠️" if unseen else "✅"
    out = [f"### {icon} {md(clip(title, 200)) or 'OpenAdapt'}", ""]
    runs = "run" if total == 1 else "runs"
    need = "needs" if len(surfaced) == 1 else "need"
    if report.single_run:
        gap = f"{NOT_COMPARED}: there is no baseline."
    elif unseen == total:
        gap = f"{NOT_COMPARED}."
    else:
        gap = f"{NOT_COMPARED} on {unseen} of {total} {runs}."
    if surfaced:
        rest = "with no duplicate save" if report.single_run else "and unchanged"
        advice = "." if unseen else ", so you can skip them."
        if unseen and not report.single_run:
            rest = "with the same outcome"
        out.append(
            f"**{len(surfaced)} of {total} {runs} {need} a look.** "
            f"{skipped} accepted {rest}{advice}" + (f" {gap}" if unseen else "")
        )
    elif unseen:
        verb = "read, all accepted" if report.single_run else "compared"
        same = "" if report.single_run else ", no outcome or check changed"
        out.append(f"**{gap}** {total} {runs} {verb}{same}.")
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
        label = "Accepted, same outcome" if unseen else "Accepted and unchanged"
        stats = [("Runs compared", total), (label, skipped)]
        stats += [
            ("New regressions", len(report.of(REGRESSION))),
            ("Other record changes", len(report.of(CHANGED))),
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
    ours = [i.candidate or i.baseline for i in report.items]
    supplied = sum(1 for run in ours if run is not None and run.caller_values)
    if supplied:
        noun = "run" if supplied == 1 else "runs"
        out += [
            f"The caller's own reader supplied the saved values in {supplied} {noun}.",
            "",
        ]
    if card_count:
        noun = "case card" if card_count == 1 else "case cards"
        out += [
            f"{card_count} {noun} ready. To ask other people to rule on a run, "
            f"read its card first, then import the file at "
            f"[{COMMONS_URL}]({COMMONS_URL}).",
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
# One comparison, from paths to files
# --------------------------------------------------------------------------


@dataclass
class Comparison:
    report: Report
    cards: dict[str, Any]
    markdown: str


def write_file(path: Path, text: str, label: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise DiffCardError(f"could not write {label}: {exc.strerror}") from None


def compare_paths(
    candidate: str,
    baseline: str,
    *,
    cards_path: Path,
    summary_path: Path,
    title: str,
    accepted_outcomes: str = DEFAULT_ACCEPTED,
    stopped_outcomes: str = "",
    allow_empty_baseline: bool = False,
    env: Mapping[str, str] | None = None,
) -> Comparison:
    """Compare two files or folders, then write the report and the case cards."""
    accepted = read_words(accepted_outcomes)
    if not accepted:
        raise DiffCardError("accepted-outcomes must name at least one outcome")
    # Skip our own files from an earlier run, in case they sit in the folder.
    written = frozenset({cards_path.resolve(), summary_path.resolve()})
    before = None
    if baseline:
        before = load_receipts(baseline, "baseline", env=env, skip=written)
    after = load_receipts(candidate, "candidate", env=env, skip=written)
    stopped = read_words(stopped_outcomes)
    report = compare(after, before, accepted, stopped, allow_empty_baseline)
    cards = build_case_cards(report)
    markdown = render_markdown(report, title, len(cards["cards"]))
    text = json.dumps(cards, indent=2, ensure_ascii=False) + "\n"
    write_file(cards_path, text, "the case cards")
    write_file(summary_path, markdown, "the report")
    return Comparison(report, cards, markdown)


def headline(report: Report) -> str:
    """The result in one line of plain text."""
    total = len(report.items)
    text = f"{report.status}: {len(report.surfaced)} of {total} runs to review."
    if report.not_compared:
        text += f" {NOT_COMPARED} on {report.not_compared} of {total}."
    return text


def check_output_paths(cards_path: Path, summary_path: Path, *inputs: str) -> None:
    written = {cards_path.resolve(), summary_path.resolve()}
    if len(written) == 1:
        raise DiffCardError("case-cards-output and summary-output are the same")
    if written & {Path(p).resolve() for p in inputs if p}:
        raise DiffCardError("an output path would overwrite an input")
