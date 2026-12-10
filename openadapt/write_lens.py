"""Check that a save changed only the fields it meant to change.

A save can land the intended value and still clobber a field next to it: a
form that resubmits a stale copy of a sibling field, a default that
overwrites what was there, a script that clears a section. A check that
reads back only the written fields can't see that. :class:`WriteLens` reads
the record before the edit and again after, the way a careful person
compares the record before and after their change:

1. :meth:`WriteLens.capture_before` keeps a keyed digest of every field
   read before the edit. Digests are HMAC-SHA256 under 32 random bytes made
   per snapshot, so the snapshot holds no raw values and can't be reversed
   by hashing candidates.
2. :meth:`WriteLens.verify_after` takes the fields read from the reopened
   record and the values the run meant to write. Every intended field must
   hold its value, and every other field read before must be unchanged.
   A changed sibling gives ``SIBLING_FIELD_MUTATED`` with the field names;
   a field that was not read again gives ``FIELD_NOT_READ``. Neither passes.

:func:`check_readback_coverage` is the static half: a verifier that does not
read back every written field is refused before it runs.

Values are compared after the same folding ``openadapt.auto_compile`` uses
(NFKC, case-folded, runs of white space collapsed). Field names are matched
exactly. Nothing here names an application.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import secrets
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

__all__ = [
    "LensCode",
    "LensSnapshot",
    "LensVerdict",
    "ReadbackCoverageError",
    "WriteLens",
    "check_readback_coverage",
]


def _fold(text: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


class LensCode(str, enum.Enum):
    """Outcome of :meth:`WriteLens.verify_after`, most severe first."""

    SIBLING_FIELD_MUTATED = "SIBLING_FIELD_MUTATED"
    INTENDED_WRITE_MISMATCH = "INTENDED_WRITE_MISMATCH"
    FIELD_NOT_READ = "FIELD_NOT_READ"
    OK = "OK"


@dataclass(frozen=True)
class LensSnapshot:
    """Keyed digests of the fields read before an edit.

    ``digests`` maps each field read before the edit, except the ones the
    edit meant to change, to the HMAC of its folded value. ``intended_keys``
    are the fields the edit meant to change. ``unread_before`` names fields
    that should have been read before the edit and were not: a sibling with
    no baseline can't be shown unchanged, so each counts as not read.
    """

    digests: Mapping[str, str]
    intended_keys: frozenset[str]
    _key: bytes = field(repr=False, compare=False)
    unread_before: tuple[str, ...] = ()

    @property
    def sibling_keys(self) -> frozenset[str]:
        return frozenset(self.digests)

    def digest(self, value: object) -> str:
        return hmac.new(
            self._key, _fold(value).encode("utf-8"), hashlib.sha256
        ).hexdigest()


@dataclass(frozen=True)
class LensVerdict:
    """What the reopened record showed against the snapshot and the writes."""

    code: LensCode
    mismatched_writes: tuple[str, ...] = ()
    mutated_siblings: tuple[str, ...] = ()
    unread_fields: tuple[str, ...] = ()
    checked_siblings: int = 0

    @property
    def ok(self) -> bool:
        return self.code is LensCode.OK

    @property
    def reason(self) -> str:
        if self.ok:
            return (
                "every written field holds its value and "
                f"{self.checked_siblings} other field(s) are unchanged"
            )
        parts = []
        if self.mutated_siblings:
            parts.append("changed but not written: " + ", ".join(self.mutated_siblings))
        if self.mismatched_writes:
            parts.append("holds another value: " + ", ".join(self.mismatched_writes))
        if self.unread_fields:
            parts.append("not read back: " + ", ".join(self.unread_fields))
        return "; ".join(parts)

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "mismatched_writes": list(self.mismatched_writes),
            "mutated_siblings": list(self.mutated_siblings),
            "unread_fields": list(self.unread_fields),
            "checked_siblings": self.checked_siblings,
        }


class ReadbackCoverageError(ValueError):
    """A verifier does not read back every field the run writes."""

    def __init__(self, missing: Collection[str]) -> None:
        self.missing = tuple(sorted(missing))
        super().__init__(
            "the read-back omits written field(s): " + ", ".join(self.missing)
        )


def check_readback_coverage(
    written_keys: Collection[str], verified_keys: Collection[str]
) -> None:
    """Refuse a verifier whose read-back omits a written field.

    Raises :class:`ReadbackCoverageError` naming every written field that
    ``verified_keys`` does not include. Run it when the verifier is attached,
    before any save, so a check that can't see a field never runs.
    """
    if isinstance(written_keys, str) or isinstance(verified_keys, str):
        raise TypeError("pass collections of field names, not a string")
    missing = set(written_keys) - set(verified_keys)
    if missing:
        raise ReadbackCoverageError(missing)


class WriteLens:
    """Before/after comparison of one record around one edit."""

    def capture_before(
        self,
        fields: Mapping[str, object],
        intended_keys: Collection[str],
        *,
        unread: Collection[str] = (),
    ) -> LensSnapshot:
        """Digest every field of ``fields`` that is not in ``intended_keys``.

        ``unread`` names fields that should have been read and were not;
        :meth:`verify_after` reports each as not read.
        """
        if isinstance(intended_keys, str) or isinstance(unread, str):
            raise TypeError("pass collections of field names, not a string")
        key = secrets.token_bytes(32)
        intended = frozenset(str(k) for k in intended_keys)
        snap = LensSnapshot({}, intended, key)
        digests = {
            str(name): snap.digest(value)
            for name, value in fields.items()
            if str(name) not in intended
        }
        missing = tuple(sorted({str(k) for k in unread} - set(digests) - intended))
        return LensSnapshot(digests, intended, key, missing)

    def verify_after(
        self,
        reopened_fields: Mapping[str, object],
        expected_writes: Mapping[str, object],
        before: LensSnapshot,
    ) -> LensVerdict:
        """Compare the reopened record with the writes and the snapshot.

        A field in ``expected_writes`` is an intended write even if the
        snapshot did not mark it so; every other field the snapshot holds is
        a sibling that must be unchanged.
        """
        seen = {str(k): v for k, v in reopened_fields.items()}
        mismatched: list[str] = []
        unread: list[str] = []
        for name, want in expected_writes.items():
            name = str(name)
            if name not in seen:
                unread.append(name)
            elif _fold(seen[name]) != _fold(want):
                mismatched.append(name)
        writes = {str(k) for k in expected_writes} | before.intended_keys
        mutated: list[str] = []
        checked = 0
        for name, digest in before.digests.items():
            if name in writes:
                continue
            if name not in seen:
                unread.append(name)
                continue
            checked += 1
            if not hmac.compare_digest(before.digest(seen[name]), digest):
                mutated.append(name)
        unread.extend(n for n in before.unread_before if n not in writes)
        if mutated:
            code = LensCode.SIBLING_FIELD_MUTATED
        elif mismatched:
            code = LensCode.INTENDED_WRITE_MISMATCH
        elif unread:
            code = LensCode.FIELD_NOT_READ
        else:
            code = LensCode.OK
        return LensVerdict(
            code,
            tuple(sorted(mismatched)),
            tuple(sorted(mutated)),
            tuple(sorted(unread)),
            checked,
        )
