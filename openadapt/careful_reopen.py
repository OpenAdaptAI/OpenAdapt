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
  out; it is never guessed.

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
"""

from __future__ import annotations

import enum
import hashlib
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from openadapt.write_lens import (
    LensSnapshot,
    LensVerdict,
    ReadbackCoverageError,
    WriteLens,
    check_readback_coverage,
)

__all__ = [
    "CarefulReopenCheck",
    "ReopenOutcome",
    "ReopenStatus",
]

Reader = Callable[[Sequence[str] | None], Mapping[str, Any] | None]


def _fold(text: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


# What capture_before hands back when it could not snapshot: no sibling check.
NOT_CHECKED: None = None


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
    #: SHA-256 of the folded field values read, so a receipt can name what
    #: was seen without holding it.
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
    and refuses a save that changed a field it didn't mean to.
    """

    def __init__(
        self,
        reader: Reader,
        *,
        reads: Collection[str] | None = None,
        separate_session: bool = False,
        watch_siblings: bool = True,
    ) -> None:
        if not callable(reader):
            raise TypeError("reader must be callable")
        if isinstance(reads, str):
            raise TypeError("reads must be a collection of field names")
        self.reader = reader
        self.reads = None if reads is None else frozenset(str(r) for r in reads)
        self.separate_session = bool(separate_session)
        self.watch_siblings = bool(watch_siblings)
        self._lens = WriteLens()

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

        return cls(reader, reads=selectors, watch_siblings=watch_siblings)

    # -- snapshot -------------------------------------------------------------
    def capture_before(self, intended: Collection[str] = ()) -> LensSnapshot | None:
        """Snapshot every field the reader can see, before the edit.

        Returns None (no sibling check) when sibling watching is off, the
        reader can't reopen the record yet (a record not created yet), or
        it raises.
        """
        if not self.watch_siblings:
            return None
        try:
            fields = self.reader(None)
        except Exception:
            return NOT_CHECKED
        if not isinstance(fields, Mapping) or not fields:
            return None
        wanted = {_fold(i) for i in intended}
        return self._lens.capture_before(
            {str(k): v for k, v in fields.items()},
            intended_keys=tuple(str(k) for k in fields if _fold(k) in wanted),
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
        identity: Sequence[str] = (),
        before: LensSnapshot | None = None,
    ) -> ReopenOutcome:
        """Reopen the record and compare it with ``writes``.

        ``writes`` maps each field the instruction asked to write to its
        value. Each value in ``identity`` must be the whole value of some
        field read, so a right value on the wrong record never verifies. ``before`` is the snapshot from
        :meth:`capture_before`.
        """
        wants = [_Want(str(k), str(v), "write") for k, v in writes.items()]
        if not wants:
            return self.not_checked(
                "the instruction names no value to write, so a reopen can't show the save"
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
        names = [w.label for w in wants]
        if before is not None:
            names += [k for k in sorted(before.sibling_keys) if k not in names]
        try:
            # The pinned record's identity can sit in any field: read them all.
            seen = self.reader(None if identity else tuple(names))
        except Exception as exc:
            return self.not_checked(
                f"the record could not be reopened: {type(exc).__name__}"
            )
        if not isinstance(seen, Mapping):
            return self.not_checked("the record could not be reopened")
        seen = {str(k): str(v) for k, v in seen.items()}
        by_fold = {_fold(k): k for k in seen}
        digest = hashlib.sha256(
            "\n".join(f"{_fold(k)}={_fold(v)}" for k, v in sorted(seen.items())).encode(
                "utf-8"
            )
        ).hexdigest()

        matched: list[str] = []
        mismatched: list[str] = []
        unread: list[str] = []
        resolved: dict[str, str] = {}
        for want in wants:
            key = want.label if want.label in seen else by_fold.get(_fold(want.label))
            if key is None:
                unread.append(want.label)
                continue
            resolved[key] = want.value
            if _fold(seen[key]) == _fold(want.value):
                matched.append(want.label)
            else:
                mismatched.append(want.label)
        values = {_fold(v) for v in seen.values()}
        missing_identity = [i for i in identity if _fold(i) and _fold(i) not in values]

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
        if unread or missing_identity or (lens is not None and not lens.ok):
            parts = []
            if unread:
                parts.append("not read: " + ", ".join(sorted(unread)))
            if missing_identity:
                parts.append("the reopened record doesn't show the pinned record")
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

    def not_checked(self, reason: str) -> ReopenOutcome:
        return ReopenOutcome(ReopenStatus.CANNOT_SEE, self.check_level, reason=reason)


@dataclass
class _EpisodeReopen:
    """Per-episode state the transducer keeps for the reopen check."""

    before: LensSnapshot | None = None
    captured: bool = False
    outcome: ReopenOutcome | None = None
