"""The careful-person reopen check that ``openadapt.wrap(agent)`` runs itself.

After a save, a careful operator reopens the record and reads each field they
changed. :class:`CarefulReopenCheck` is that check, run by the harness and
not by the agent: the harness asks a reader for the fields, field by field,
and compares each with the value the instruction asked to be written. The
reader never sees the expected values, so it can't echo them back.

A reader is any callable ``reader(fields) -> Mapping[str, str] | None``:

- ``fields`` is a tuple of field names to read, or ``None`` for every field
  the reader can see (used before the edit to snapshot sibling fields);
- it returns each field's own value as the reopened record shows it, or
  ``None`` when the record can't be reopened. A field it can't read is left
  out; it is never guessed. Before the edit, a record that does not exist
  yet (the run creates it) is said with :data:`RECORD_ABSENT`; ``None``
  there means the record could not be read.

:meth:`CarefulReopenCheck.from_page` builds a reader over a Playwright page:
it opens the record in a new tab of the same browser session and reads each
field from its own element (``openadapt.auto_compile.PlaywrightDriver``).

The outcome is ``VERIFIED`` (every written field holds its value, and, when a
snapshot was taken, every other field is unchanged), ``MISMATCH`` (a field
holds another value, or a sibling changed: ``openadapt.write_lens``), or
``CANNOT_SEE`` (the record could not be reopened, or a needed field was not
read). Only ``VERIFIED`` lets a receipt say ``VERIFIED``, at check level
``reopened`` (basis ``reopened_record``), or ``separate_session`` when the
reader reads in a separately signed-in session. Nothing here names an
application.

The record's identity is checked field by field too: each identity value
must be the whole value of its own field (the field its label names, or a
field declared in ``identity_fields``). A value seen only in some other
field, such as a note that mentions the name, says nothing about which
record was reopened, and a missing or ambiguous identity field gives
``CANNOT_SEE``.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import secrets
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from openadapt.write_lens import (
    LensSnapshot,
    LensVerdict,
    ReadbackCoverageError,
    WriteLens,
    check_readback_coverage,
)

__all__ = [
    "RECORD_ABSENT",
    "BaselineUnread",
    "CarefulReopenCheck",
    "ReopenOutcome",
    "ReopenStatus",
]

Reader = Callable[[Sequence[str] | None], Mapping[str, Any] | None]


def _fold(text: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def _resolve(seen: Mapping[str, str], label: str) -> str | None:
    """The key of ``seen`` that holds field ``label``: the exact name, else
    the one name that folds like it. None when no name folds like it, or
    when names that fold like it (the exact one included) hold different
    values: the field is ambiguous."""
    keys = [k for k in seen if _fold(k) == _fold(label)]
    if not keys or len({_fold(seen[k]) for k in keys}) > 1:
        return None
    return label if label in seen else keys[0]


def _ambiguous(seen: Mapping[str, str], label: str) -> bool:
    keys = [k for k in seen if _fold(k) == _fold(label)]
    return len({_fold(seen[k]) for k in keys}) > 1


# What capture_before hands back when there is nothing to snapshot (sibling
# watching is off, or the record does not exist yet): no sibling check.
NOT_CHECKED: None = None


class _RecordAbsent:
    def __repr__(self) -> str:
        return "RECORD_ABSENT"


#: What a reader returns before the edit when the record does not exist yet,
#: so there are no siblings to watch. It must be said explicitly: ``None``
#: (could not read) is not evidence that the record is absent.
RECORD_ABSENT: Any = _RecordAbsent()


@dataclass(frozen=True)
class BaselineUnread:
    """capture_before could not read the record before the edit.

    Unlike :data:`NOT_CHECKED` (no record yet), the record may exist and a
    sibling the save changes can't be ruled out, so the check that follows
    can't verify.
    """

    reason: str

    @classmethod
    def not_checked(cls, reason: str) -> BaselineUnread:
        return cls(reason)


class ReopenStatus(str, enum.Enum):
    @staticmethod
    def _generate_next_value_(name: str, start: int, count: int, last: list) -> str:
        return name

    VERIFIED = enum.auto()
    MISMATCH = enum.auto()
    CANNOT_SEE = enum.auto()


@dataclass(frozen=True)
class ReopenOutcome:
    """One run of the reopen check."""

    status: ReopenStatus
    check_level: str
    basis: str = ""
    matched: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    lens: LensVerdict | None = None
    reason: str = ""
    #: HMAC-SHA256 of the folded field values read, under a random key kept
    #: by the check, so a receipt can name what was seen without holding it
    #: and nobody can test guesses against it.
    read_digest: str = ""

    @property
    def verified(self) -> bool:
        return self.status is ReopenStatus.VERIFIED


@dataclass(frozen=True)
class _Want:
    label: str
    value: str
    kind: str  # "write" or "identity"


class CarefulReopenCheck:
    """Reopen the saved record and read each written field.

    ``reads`` optionally declares the field names the reader can read; when
    given, a run whose instruction writes a field outside it is refused
    before the reader is called (:func:`check_readback_coverage`).
    ``separate_session`` says the reader reads in a separately signed-in
    session, which lifts the check level to ``separate_session``.
    ``watch_siblings`` (default True) snapshots every field before the edit
    and refuses a save that changed a field it didn't mean to; with
    ``reads`` declared, the snapshot must cover every declared field.
    ``identity_fields`` names the fields that show which record is open
    (for example ``("Name", "MRN")``); an identity value whose label names
    no field read must be the whole value of one of them.
    """

    def __init__(
        self,
        reader: Reader,
        *,
        reads: Collection[str] | None = None,
        separate_session: bool = False,
        watch_siblings: bool = True,
        identity_fields: Collection[str] = (),
    ) -> None:
        if not callable(reader):
            raise TypeError("reader must be callable")
        if isinstance(reads, str) or isinstance(identity_fields, str):
            raise TypeError("pass collections of field names, not a string")
        self.reader = reader
        self.reads = None if reads is None else frozenset(str(r) for r in reads)
        self.separate_session = bool(separate_session)
        self.watch_siblings = bool(watch_siblings)
        self.identity_fields = tuple(str(f) for f in identity_fields)
        self._lens = WriteLens()
        self._digest_key = secrets.token_bytes(32)

    @classmethod
    def from_page(
        cls,
        page: Any,
        *,
        reopen_url: str | Callable[[Mapping[str, Any]], str],
        fields: Mapping[str, str],
        params: Mapping[str, Any] | None = None,
        timeout_ms: float = 5000,
        watch_siblings: bool = True,
        identity_fields: Collection[str] = (),
    ) -> CarefulReopenCheck:
        """A check that reopens the record in a new tab of ``page``'s browser.

        ``fields`` maps each field name (as the instruction labels it) to
        the selector of its element on the reopened record; ``reopen_url``
        is a format string or callable filled from ``params`` (for example
        the record's pinned identity), as in ``PlaywrightDriver``.
        """
        from openadapt.auto_compile import PlaywrightDriver, ReopenedRecord

        selectors = {str(k): str(v) for k, v in fields.items()}
        driver = PlaywrightDriver(
            page,
            timeout_ms=timeout_ms,
            reopen_url=reopen_url,
            reopen_fields=selectors,
        )
        frozen = dict(params or {})

        by_fold = {_fold(k): k for k in selectors}

        def reader(names: Sequence[str] | None) -> Mapping[str, str] | None:
            wanted = list(selectors) if names is None else list(names)
            keys = [by_fold.get(_fold(n)) for n in wanted]
            got = driver.read_reopened(frozen, {k: k for k in keys if k is not None})
            if isinstance(got, ReopenedRecord):
                return dict(got.fields)
            return dict(got) if isinstance(got, Mapping) else None

        return cls(
            reader,
            reads=selectors,
            watch_siblings=watch_siblings,
            identity_fields=identity_fields,
        )

    # -- snapshot -------------------------------------------------------------
    def capture_before(
        self, intended: Collection[str] = ()
    ) -> LensSnapshot | BaselineUnread | None:
        """Snapshot every field the reader can see, before the edit.

        Returns None (no sibling check) when sibling watching is off or the
        reader answers :data:`RECORD_ABSENT`: the record does not exist yet.
        A reader that raises, answers None, or returns something other than
        a mapping of fields gives :class:`BaselineUnread`, and so does an
        empty read: the record may exist, so a changed sibling can't be
        ruled out. With ``reads`` declared, a declared field missing from
        the snapshot (other than one the edit writes) counts as not read.
        """
        if not self.watch_siblings:
            return NOT_CHECKED
        try:
            fields = self.reader(None)
        except Exception as exc:
            return BaselineUnread.not_checked(
                f"the record could not be read before the edit: {type(exc).__name__}"
            )
        if fields is RECORD_ABSENT:
            return NOT_CHECKED
        if fields is None:
            return BaselineUnread.not_checked(
                "the record could not be reopened before the edit"
            )
        if not isinstance(fields, Mapping) or not fields:
            return BaselineUnread.not_checked(
                "the record showed no fields before the edit"
            )
        wanted = {_fold(i) for i in intended}
        seen = {str(k): v for k, v in fields.items()}
        folded = {_fold(k) for k in seen}
        missing = (
            ()
            if self.reads is None
            else tuple(
                r
                for r in self.reads
                if _fold(r) not in folded and _fold(r) not in wanted
            )
        )
        return self._lens.capture_before(
            seen,
            intended_keys=tuple(k for k in seen if _fold(k) in wanted),
            unread=missing,
        )

    # -- the check ------------------------------------------------------------
    @property
    def check_level(self) -> str:
        return "separate_session" if self.separate_session else "reopened"

    @property
    def basis(self) -> str:
        return "separate_session" if self.separate_session else "reopened_record"

    def check(
        self,
        writes: Mapping[str, str],
        *,
        identity: Mapping[str, str] | None = None,
        before: LensSnapshot | BaselineUnread | None = None,
    ) -> ReopenOutcome:
        """Reopen the record and compare it with ``writes``.

        ``writes`` maps each field the instruction asked to write to its
        value. ``identity`` maps each identity label (a pinned key such as
        ``name``, or a generic label such as ``record``) to the value the
        reopened record must show in that field, or, when no field read
        carries the label, in one of ``identity_fields``; so a right value
        on the wrong record never verifies. ``before`` is the snapshot from
        :meth:`capture_before`.
        """
        if isinstance(identity, str) or (
            identity is not None and not isinstance(identity, Mapping)
        ):
            raise TypeError("identity must map each identity label to its value")
        wants = [_Want(str(k), str(v), "write") for k, v in writes.items()]
        if not wants:
            return self.not_checked(
                "the instruction names no value to write, so a reopen can't show the save"
            )
        if isinstance(before, BaselineUnread):
            return self.not_checked(
                f"{before.reason}, so a changed field can't be ruled out"
            )
        if self.reads is not None:
            # Field names fold like values: an instruction's "Dose" is the
            # reader's "dose".
            reads = {_fold(r) for r in self.reads}
            try:
                check_readback_coverage({_fold(w.label) for w in wants}, reads)
            except ReadbackCoverageError:
                missing = sorted(w.label for w in wants if _fold(w.label) not in reads)
                return self.not_checked(str(ReadbackCoverageError(missing)))
        ids = {str(k): str(v) for k, v in (identity or {}).items() if _fold(v)}
        names = [w.label for w in wants]
        extra = [*ids, *self.identity_fields]
        if before is not None:
            extra += sorted(before.sibling_keys | set(before.unread_before))
        names += [k for k in extra if k not in names]
        try:
            seen = self.reader(tuple(names))
        except Exception as exc:
            return self.not_checked(
                f"the record could not be reopened: {type(exc).__name__}"
            )
        if not isinstance(seen, Mapping):
            return self.not_checked("the record could not be reopened")
        seen = {str(k): str(v) for k, v in seen.items()}
        digest = self._digest(seen)

        matched: list[str] = []
        mismatched: list[str] = []
        unread: list[str] = []
        resolved: dict[str, str] = {}
        for want in wants:
            key = _resolve(seen, want.label)
            if key is None:
                unread.append(want.label)
                continue
            resolved[key] = want.value
            if _fold(seen[key]) == _fold(want.value):
                matched.append(want.label)
            else:
                mismatched.append(want.label)
        identity_problems = self._identity_problems(seen, ids)

        lens: LensVerdict | None = None
        if before is not None:
            lens = self._lens.verify_after(seen, resolved, before)

        if mismatched or (lens is not None and lens.mutated_siblings):
            parts = []
            if mismatched:
                parts.append("holds another value: " + ", ".join(sorted(mismatched)))
            if lens is not None and lens.mutated_siblings:
                parts.append(
                    "changed but not written: " + ", ".join(lens.mutated_siblings)
                )
            return ReopenOutcome(
                ReopenStatus.MISMATCH,
                self.check_level,
                "",
                tuple(matched),
                tuple(sorted(mismatched)),
                tuple(sorted(unread)),
                lens,
                "the reopened record " + "; ".join(parts),
                digest,
            )
        if unread or identity_problems or (lens is not None and not lens.ok):
            parts = []
            if unread:
                parts.append("not read: " + ", ".join(sorted(unread)))
            parts.extend(identity_problems)
            if lens is not None and lens.unread_fields:
                parts.append(
                    f"{len(lens.unread_fields)} field(s) seen before the edit "
                    "not read again"
                )
            return ReopenOutcome(
                ReopenStatus.CANNOT_SEE,
                self.check_level,
                "",
                tuple(matched),
                (),
                tuple(sorted(unread)),
                lens,
                "; ".join(parts),
                digest,
            )
        reason = f"the reopened record holds all {len(matched)} written value(s)"
        if lens is not None:
            reason += f" and {lens.checked_siblings} other field(s) are unchanged"
        return ReopenOutcome(
            ReopenStatus.VERIFIED,
            self.check_level,
            self.basis,
            tuple(matched),
            (),
            (),
            lens,
            reason,
            digest,
        )

    def _identity_problems(
        self, seen: Mapping[str, str], identity: Mapping[str, str]
    ) -> list[str]:
        """Why the reopened record doesn't show it is the pinned record, one
        reason per identity value; empty when every value is in its field."""
        problems: list[str] = []
        declared = [k for k in (_resolve(seen, f) for f in self.identity_fields) if k]
        unclear = [f for f in self.identity_fields if _ambiguous(seen, f)]
        for label, value in identity.items():
            if _ambiguous(seen, label):
                problems.append(f"more than one field is labelled {label!r}")
                continue
            key = _resolve(seen, label)
            if key is not None:
                if _fold(seen[key]) != _fold(value):
                    problems.append(
                        f"the reopened record's {label!r} field shows another record"
                    )
                continue
            if unclear:
                problems.append(
                    f"more than one field is labelled {unclear[0]!r}, so it can't "
                    "identify the record"
                )
            elif not declared:
                problems.append(
                    f"no field read shows the record's {label!r}, so the reopened "
                    "record can't be shown to be the pinned one"
                )
            elif not any(_fold(seen[k]) == _fold(value) for k in declared):
                problems.append(
                    "the reopened record's identity fields show another record"
                )
        return problems

    def _digest(self, seen: Mapping[str, str]) -> str:
        canonical = json.dumps(
            sorted([_fold(k), _fold(v)] for k, v in seen.items()),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hmac.new(
            self._digest_key, canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def not_checked(self, reason: str) -> ReopenOutcome:
        return ReopenOutcome(ReopenStatus.CANNOT_SEE, self.check_level, reason=reason)


@dataclass
class _EpisodeReopen:
    """Per-episode state the transducer keeps for the reopen check.

    ``outcome`` is the latest check, run for commit ``commit_index`` at step
    ``step``: a later commit, or a later step, runs the check again.
    """

    before: LensSnapshot | BaselineUnread | None = None
    captured: bool = False
    outcome: ReopenOutcome | None = None
    commit_index: int = -1
    step: int = -1
    #: The mismatch seen for each commit. It vetoes every path that would
    #: verify that commit until a later reopen reads the record and finds it
    #: corrected; a reopen that can't read the record doesn't lift it.
    refuted: dict[int, ReopenOutcome] = field(default_factory=dict)
