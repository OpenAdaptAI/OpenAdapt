"""The accounting: one disposition for every arrival, and nothing left over."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Mapping
from enum import Enum
from typing import Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)


class Disposition(str, Enum):
    """The six places an arrival can end up. There is no seventh."""

    NEWLY_CONFIRMED = "newly_confirmed"
    ALREADY_SATISFIED = "already_satisfied"
    VALIDLY_CLOSED_OR_REPEAT = "validly_closed_or_repeat"
    OPEN_WITHIN_DEADLINE = "open_within_deadline"
    OVERDUE_UNCONFIRMED = "overdue_unconfirmed"
    NEEDS_REVIEW = "needs_review"


#: The two dispositions that say the work is in the destination. Spot checks
#: sample these: a wrong one is the miss nobody would otherwise look for.
CONFIRMED_DISPOSITIONS = (Disposition.NEWLY_CONFIRMED, Disposition.ALREADY_SATISFIED)
#: Dispositions under which a worker's "done" has nothing to support it.
UNSUPPORTED_DISPOSITIONS = frozenset(
    {
        Disposition.OVERDUE_UNCONFIRMED,
        Disposition.OPEN_WITHIN_DEADLINE,
        Disposition.NEEDS_REVIEW,
    }
)

FieldAnswer = Literal[
    "match",
    "differs",
    "unclear",
    "missing_in_destination",
    "missing_in_arrival",
    "not_compared",
]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DispositionCounts(Mapping[Disposition, int]):
    """Counts nobody can change after they were checked. Unlike a
    ``MappingProxyType`` it can be copied and pickled with its report."""

    __slots__ = ("_pairs",)

    def __init__(self, counts: Mapping[Disposition, int]) -> None:
        self._pairs = tuple(counts.items())

    def __getitem__(self, key: Disposition) -> int:
        for place, count in self._pairs:
            if place == key:
                return count
        raise KeyError(key)

    def __iter__(self) -> Iterator[Disposition]:
        return (place for place, _ in self._pairs)

    def __len__(self) -> int:
        return len(self._pairs)

    def __repr__(self) -> str:
        return f"DispositionCounts({dict(self._pairs)!r})"


class FieldComparison(_Closed):
    name: str
    required: bool
    arrived: Optional[str]
    seen: Optional[str]
    answer: FieldAnswer


class AccountedItem(_Closed):
    """One arrival, its one disposition, and what was looked at to decide."""

    #: Position in the arrival list, from 1. Two rows can share an id.
    row: int
    obligation_id: str
    disposition: Disposition
    reason: str
    explanation: str
    owner: Optional[str] = None
    received_at: Optional[str] = None
    deadline: Optional[str] = None
    lookup_keys: dict[str, str] = Field(default_factory=dict)
    fields: tuple[FieldComparison, ...] = ()
    #: Required fields that don't match, for any reason.
    differing_fields: tuple[str, ...] = ()
    destination_status: str
    #: One label per matched destination row, for people to read. A blank or
    #: repeated id is labelled with its row number.
    matched_record_ids: tuple[str, ...] = ()
    #: The same rows' own ids in the destination; None is a blank id.
    original_record_ids: tuple[Optional[str], ...] = ()
    observed_at: Optional[str] = None
    evidence_ref: Optional[str] = None
    evidence_sha256: Optional[str] = None
    notes: tuple[str, ...] = ()


class Accounting(_Closed):
    """Phase 1: the arrival list against the destination. No worker's own
    account of its work is read, or can be passed in."""

    title: str
    judged_at: str
    received: int
    counts_by_disposition: Mapping[Disposition, int]
    items: tuple[AccountedItem, ...]
    #: Destination records that belong to no arrival. None when the
    #: destination couldn't be listed in full, which is not the same as none.
    unmatched_destination_records: Optional[tuple[str, ...]]
    unmatched_note: Optional[str] = None
    #: Records that may belong to an arrival, but not for certain. None when
    #: the destination couldn't be listed in full.
    uncertain_destination_records: Optional[tuple[str, ...]] = None

    @field_validator("counts_by_disposition")
    @classmethod
    def _freeze(cls, counts: Mapping[Disposition, int]) -> DispositionCounts:
        return DispositionCounts(counts)

    @field_serializer("counts_by_disposition")
    def _plain(self, counts: Mapping[Disposition, int]) -> dict[Disposition, int]:
        return dict(counts)

    @model_validator(mode="after")
    def _adds_up(self) -> "Accounting":
        counted = Counter(item.disposition for item in self.items)
        if dict(self.counts_by_disposition) != {d: counted[d] for d in Disposition}:
            raise ValueError("the counts don't match the items")
        if sum(self.counts_by_disposition.values()) != self.received:
            raise ValueError("the dispositions don't add up to the arrivals")
        if [item.row for item in self.items] != list(range(1, self.received + 1)):
            raise ValueError("an arrival is missing or counted twice")
        return self


class WorkerClaim(_Closed):
    obligation_id: str = Field(min_length=1)
    worker_kind: str = "not stated"
    claimed_status: str
    claimed_at: Optional[str] = None


class JudgedClaim(_Closed):
    row: int
    claim: WorkerClaim
    disposition: Disposition
    #: The worker said it was done, and the destination doesn't show it.
    false_completion_claim: bool


class WorkerOverlay(_Closed):
    """Phase 2: what workers said, beside what phase 1 found."""

    claims: tuple[JudgedClaim, ...]
    #: Arrivals with at least one false completion claim.
    false_completion_items: int
    #: Claims about ids that aren't in the arrival list.
    claims_without_arrival: tuple[WorkerClaim, ...] = ()


class SpotCheckStratum(_Closed):
    disposition: Disposition
    population: int
    sampled: int
    checked: int = 0
    misses: int = 0
    #: This group's own limit. None until every sampled item has an answer.
    upper_error_bound_95: Optional[float] = None


class SpotCheck(_Closed):
    """A person's look at a random sample of the confirmed items."""

    spot_check_status: Literal["unmeasured", "incomplete", "measured"] = "unmeasured"
    seed: int
    #: Confirmed items the sample was drawn from.
    population: int
    sample_ids: tuple[str, ...]
    strata: tuple[SpotCheckStratum, ...]
    checked: int = 0
    misses: int = 0
    missed_ids: tuple[str, ...] = ()
    #: Sampled items without a "correct" or "wrong" from a person.
    unresolved_ids: tuple[str, ...] = ()
    #: Of the items a person checked, the share that was wrong.
    measured_miss_rate: Optional[float] = None
    #: One-sided 95% upper bound on the miss rate over all confirmed items.
    #: None unless every group was sampled and every sampled item answered.
    upper_error_bound_95: Optional[float] = None


class WorkAccountingReport(_Closed):
    schema_version: Literal["openadapt.work-accounting/v1"] = (
        "openadapt.work-accounting/v1"
    )
    accounting: Accounting
    worker_overlay: Optional[WorkerOverlay] = None
    spot_check: SpotCheck
    #: SHA-256 of this report's canonical JSON without this field.
    report_sha256: str = ""

    @property
    def counts_by_disposition(self) -> Mapping[Disposition, int]:
        return self.accounting.counts_by_disposition

    @property
    def false_completion_items(self) -> int:
        overlay = self.worker_overlay
        return 0 if overlay is None else overlay.false_completion_items

    @property
    def needs_attention(self) -> bool:
        """Something is overdue, needs review, was falsely called done, or was
        found wrong by a person."""

        counts = self.counts_by_disposition
        return (
            counts[Disposition.OVERDUE_UNCONFIRMED]
            + counts[Disposition.NEEDS_REVIEW]
            + self.false_completion_items
            + self.spot_check.misses
        ) > 0

    def content_sha256(self) -> str:
        body = self.model_dump(mode="json", exclude={"report_sha256"})
        text = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()

    def with_digest(self) -> "WorkAccountingReport":
        """This report with its digest filled in."""

        return self.model_copy(update={"report_sha256": self.content_sha256()})
