"""Compare agent run receipts and report only the runs that changed.

``openadapt diff`` and the ``diff-card`` GitHub Action both run this module. It
exists twice, as ``openadapt/diff_card.py`` and
``.github/actions/diff-card/diff_card.py``, and a test keeps the two files
identical byte for byte. Edit one, then copy it over the other. The same goes
for ``diff_read.py``, which reads a receipt, and ``diff_scrub.py``, which cuts
out personal data.

Standard library only, and no network calls. It reads receipts; it does not
check their signatures (``.github/actions/verify-seal`` does).

How a pair is sorted. "Accepted" means the outcome is a pass for that kind of
receipt (``_read_wrap`` and ``_read_transfer`` in ``diff_read.py``), or for any
other kind that it is named in the accepted outcomes. ``*`` marks the ones that
fail the check:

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

The saved values are those the producer recorded and those the caller's reader
saw, compared separately. A change in how a write was checked, or in what another
party's system confirmed, fails like a changed value. A recovered run may have
been checked differently, but fails if a confirmation is lost, weaker or wrong.

With no baseline at all, an accepted run that saved more than once is
``changed_effect`` and a run that isn't accepted is ``new_regression``. Both fail.

An outcome that is neither accepted nor a known stop is an error, and so is a
baseline in which no run was accepted: a wrong name in the settings would
otherwise turn every regression into ``still_stopped``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

if __package__:
    from openadapt.diff_read import (
        ABSENT,
        COMPARISON_SCHEMA,
        DEFAULT_ACCEPTED,
        FAILED_OUTCOMES,
        KNOWN_STOPS,
        NOTHING_PRIVATE,
        DiffCardError,
        FieldPath,
        PrivatePaths,
        Receipt,
        caller_path,
        confirmation_fields,
        confirmation_problems,
        describe_state,
        id_is_safe,
        in_words,
        loads_strict,
        no_constants,
        parse_receipt,
        read_outcome,
        same_value,
        saved_values,
        show_field,
        show_name,
        show_outcome,
        show_reason,
        show_value,
    )
    from openadapt.diff_scrub import (
        REDACTED,
        WITHHELD,
        clean_text,
        clip,
        refuse_or_scrub_text,
        scrub_text,
    )
else:  # The GitHub Action runs these files with no package around them.
    from diff_read import (
        ABSENT,
        COMPARISON_SCHEMA,
        DEFAULT_ACCEPTED,
        FAILED_OUTCOMES,
        KNOWN_STOPS,
        NOTHING_PRIVATE,
        DiffCardError,
        FieldPath,
        PrivatePaths,
        Receipt,
        caller_path,
        confirmation_fields,
        confirmation_problems,
        describe_state,
        id_is_safe,
        in_words,
        loads_strict,
        no_constants,
        parse_receipt,
        read_outcome,
        same_value,
        saved_values,
        show_field,
        show_name,
        show_outcome,
        show_reason,
        show_value,
    )
    from diff_scrub import (
        REDACTED,
        WITHHELD,
        clean_text,
        clip,
        refuse_or_scrub_text,
        scrub_text,
    )

CASE_SCHEMA = "openadapt.case-card/v1"
COMMONS_URL = "https://openadapt.ai/commons/case"

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 10_000
# A folder with one of these is a run folder: nothing else in it is a receipt.
RUN_RECEIPT_NAMES = ("receipt.json", "receipt.card.json")
# GitHub refuses a job summary over 1 MiB.
MAX_SUMMARY_CHARS = 240_000

REGRESSION = "new_regression"
CHANGED = "changed_effect"
NEW_PASS = "new_pass"
STILL_STOPPED = "still_stopped"
UNCHANGED = "unchanged_verified"
SURFACED = (REGRESSION, CHANGED, NEW_PASS, STILL_STOPPED)

NOT_COMPARED = "Saved values not compared (checks only)"


@dataclass
class Loaded:
    receipts: dict[str, Receipt]
    not_read: int = 0
    # True when the input was one file, not a folder.
    single_file: bool = False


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


def _check_left_out(file: Path, name: str) -> None:
    """Refuse a file beside a receipt that is, or could be, a comparison.

    It would not be compared, and the result it holds would go unseen.
    """
    advice = "Keep it apart from receipt.json"
    try:
        raw = read_bytes(file)
    except (OSError, ValueError) as exc:
        # An OSError quotes the full path, which may be private.
        detail = str(exc) if isinstance(exc, ValueError) else "can't be opened"
        raise DiffCardError(
            f"{show_name(name)} in a run folder can't be read ({detail}), so it could "
            f"be a comparison that would be missed. {advice}"
        ) from None
    try:
        # Decoded, because JSON can spell the same schema name in several ways.
        # Objects become lists of pairs, so that a repeated key hides nothing.
        document = json.loads(raw, object_pairs_hook=list, parse_constant=no_constants)
    except (ValueError, RecursionError):
        # A comparison is a JSON object. Text that doesn't start like one is not.
        if not raw.lstrip(b"\xef\xbb\xbf\xff\xfe\x00 \t\r\n").startswith(b"{"):
            return
        raise DiffCardError(
            f"{show_name(name)} in a run folder is not valid JSON, so it could be a "
            f"damaged comparison that would be missed. {advice}"
        ) from None
    # A pair is a tuple. The items of a JSON list never are.
    if isinstance(document, list) and ("schema", COMPARISON_SCHEMA) in document:
        raise DiffCardError(
            f"{show_name(name)} is a comparison in a run folder, where it "
            f"would not be read. {advice}"
        )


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
                    raise DiffCardError(f"{show_name(name)} links outside the folder")
                if target.is_dir():
                    raise DiffCardError(f"{show_name(name)} is a link to a folder")
                if entry.suffix.lower() == ".json" and not target.exists():
                    raise DiffCardError(f"{show_name(name)} is a broken link")
            if entry.is_dir():
                folders.append(entry)
            elif entry.suffix.lower() == ".json" and entry.resolve() not in skip:
                files.append(entry)
        by_name = {f.name: f for f in files}
        named = [by_name[n] for n in RUN_RECEIPT_NAMES if n in by_name]
        receipt = named[0] if named else None
        if receipt is not None or in_run_folder:
            for file in files:
                if file != receipt:
                    _check_left_out(file, file.relative_to(root).as_posix())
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


def read_bytes(path: Path) -> bytes:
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
                loads_strict(read_bytes(file)), fallback_id=fallback_id, source=source
            )
        except (ValueError, RecursionError) as exc:
            detail = str(exc) or "nested too deeply"
            raise DiffCardError(f"{label} file {show_name(source)}: {detail}") from None
        other = receipts.get(receipt.item_id)
        if other is not None:
            raise DiffCardError(
                f"{label} files {show_name(other.source)} and {show_name(source)} "
                f"have the same ID {show_name(receipt.item_id)}"
            )
        receipts[receipt.item_id] = receipt
    return Loaded(receipts, not_read, single_file=not root.is_dir())


# --------------------------------------------------------------------------
# Comparing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldChange:
    path: FieldPath
    before: Any
    after: Any
    private: PrivatePaths = NOTHING_PRIVATE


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
    private: PrivatePaths = NOTHING_PRIVATE,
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
    """The producer's own yes or no if it gave one, else the settings.

    A name in the accepted outcomes never turns a producer's no into a pass.
    """
    return run.outcome in accepted if run.passed is None else run.passed


def _values_compared(before: Receipt | None, after: Receipt) -> bool:
    """Both runs have saved values from the same source."""
    return before is not None and (
        bool(before.state and after.state)
        or bool(before.caller_state and after.caller_state)
    )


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
    # What the producer recorded and what the caller read are compared one by one,
    # so that neither can hide a change in the other.
    item.changes = diff_state(baseline.state, candidate.state, private)
    seen = diff_state(baseline.caller_state, candidate.caller_state, private)
    if baseline.state is not None or candidate.state is not None:
        seen = [replace(change, path=caller_path(change.path)) for change in seen]
    item.changes += seen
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
    confirmed = diff_state(*confirmation_fields(baseline, candidate))
    if confirmed:
        item.changes += confirmed
        broken = broken or not recovered
    if recovered:
        # Always, because a confirmation that was wrong and still is has no change.
        problems = confirmation_problems(baseline, candidate)
        item.notes += problems
        broken = broken or bool(problems)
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

    if after is not None and baseline.producer_saves is not None:
        if candidate.producer_saves is None:
            item.notes.append("The receipt no longer holds a save count")
            broken = True

    for was, now, whose in (
        (baseline.state, candidate.state, "Saved values"),
        (baseline.caller_state, candidate.caller_state, "The caller's saved values"),
    ):
        if was is not None and now is None:
            item.notes.append(f"{whose} are no longer recorded")
            broken = True
        elif was is None and now is not None:
            item.notes.append(f"{whose} are recorded for the first time")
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
            and not _values_compared(i.baseline, i.candidate)
            for i in self.items
            if i.baseline is not None or self.single_run
        )

    def of(self, category: str) -> list[Item]:
        return [i for i in self.items if i.category == category]

    @property
    def surfaced(self) -> list[Item]:
        return [i for category in SURFACED for i in self.of(category)]

    @property
    def regressed(self) -> bool:
        return any(i.fails for i in self.items)

    @property
    def status(self) -> str:
        return "regressions" if self.regressed else "pass"

    @property
    def same_label(self) -> str:
        """What can be said of the accepted runs that are not listed."""
        if self.not_compared:
            return "Accepted, same outcome"
        return "Accepted and unchanged"

    @property
    def ratio(self) -> str:
        changed = len(self.surfaced)
        if changed:
            return f"{len(self.items) / changed:.1f}x"
        word = "checks only" if self.not_compared else "all clear"
        return f"{word} ({len(self.items)} skipped)"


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
                f"{label} file {show_name(run.source)} has the outcome "
                f"{show_name(run.outcome)}, which is not a known pass or stop. Name it "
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
            found = ", ".join(sorted({show_name(r.outcome) for r in runs})[:5])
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


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def display_id(item: Item) -> str:
    if id_is_safe(item.item_id):
        return clip(item.item_id, 120)
    if _UUID.fullmatch(item.item_id) and not item.item_id[:8].isdigit():
        return f"{item.item_id[:8]}..."
    return f"item {item.number} (ID hidden)"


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
    if item.changes:
        return " ".join(parts)
    values = saved_values(run)
    if values:
        parts.append(f"Saved record: {describe_state(values, run.private)}.")
    elif run.state is None and run.caller_state is None:
        parts.append("No saved values were recorded.")
    return " ".join(parts)


def _case_grade(run: Receipt, accepted: frozenset[str]) -> str:
    if run.grade:
        return run.grade
    if run.ungraded:
        return "none"
    if is_accepted(run, accepted):
        return "pass"
    return "fail" if run.outcome in FAILED_OUTCOMES else "none"


def build_case_card(item: Item, accepted: frozenset[str]) -> dict[str, Any] | None:
    """One card with only fields /commons/case accepts, or None if no run exists."""
    run = item.candidate
    if run is None:
        return None
    # The record quotes a reason only for a regression.
    hidden = run.reason_hidden and item.category == REGRESSION
    title = run.title
    if not title:
        if id_is_safe(item.item_id):
            title = in_words(item.item_id)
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
        values = saved_values(run) if single_run else {}
        if values:
            record = clip(describe_state(values, run.private), 300)
            details.append(f"Saved record: {md(record)}")
    cell = "<br>".join(details) or "No saved values changed"
    return f"| {md(display_id(item))} | {label} | {outcome} | {cell} |"


def _render(report: Report, title: str, card_count: int, max_rows: int) -> str:
    total, surfaced = len(report.items), report.surfaced
    skipped = total - len(surfaced)
    unseen = report.not_compared
    icon = "❌" if report.regressed else "⚠️" if unseen else "✅"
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
        stats = [("Runs compared", total), (report.same_label, skipped)]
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
    supplied = sum(
        1 for run in ours if run is not None and run.caller_state is not None
    )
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
