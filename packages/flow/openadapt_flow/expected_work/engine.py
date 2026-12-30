"""Account for every arrival against what the destination shows.

Phase 1 (:func:`reconcile_arrivals`) walks the arrival list, never a worker's
log, so work that never started is counted like any other. Phase 2
(:func:`overlay_worker_claims`) lays workers' own claims beside the finished
accounting and can't change it.

Every doubt goes to ``needs_review``: a duplicate id, a record two arrivals
both claim, a field that is unclear, a destination that can't be read.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from openadapt_flow.expected_work.models import (
    UNSUPPORTED_DISPOSITIONS,
    AccountedItem,
    Accounting,
    Disposition,
    FieldAnswer,
    FieldComparison,
    JudgedClaim,
    WorkAccountingReport,
    WorkerClaim,
    WorkerOverlay,
)
from openadapt_flow.expected_work.readers import (
    DestinationObservation,
    DestinationReader,
    record_identity,
)
from openadapt_flow.expected_work.spec import (
    ExpectedWorkError,
    ExpectedWorkSpec,
    FieldSpec,
    as_text,
    lookup_keys,
)
from openadapt_flow.expected_work.spot_check import select_spot_check_sample
from openadapt_flow.runtime.effects.readback_values import ReadSource
from openadapt_flow.verdict import (
    Obligations,
    Observed,
    Result,
    Settlement,
    Subject,
    observe,
    settle,
)
from openadapt_flow.verdict_sites import verdict_site

DONE_CLAIMS = frozenset({"done", "completed", "success"})

_EXPLAIN = {
    "all_fields_match": "Found once in the destination, and every required "
    "field matches.",
    "already_there": "The matching record was in the destination before this "
    "item arrived.",
    "closed_at_intake": "Marked closed in the arrival list, so no entry is expected.",
    "repeat": "A repeat of {target}, which is accounted for on its own line.",
    "not_there_yet": "Not in the destination yet. It is still within its deadline.",
    "past_deadline": "Not in the destination, and the deadline has passed. The "
    "work may never have started.",
    "no_deadline": "Not in the destination, and the arrival has no readable "
    "deadline, so nobody can say whether it is late.",
    "repeated_id": "More than one arrival uses this id, and none is marked as a "
    "repeat. Someone must say which one counts.",
    "bad_repeat_link": "Marked as a repeat of {target}, but that link doesn't "
    "lead to one other arrival.",
    "no_lookup_key": "The arrival is missing a value needed to find its record, "
    "or the value can't be read.",
    "duplicate_records": "More than one record in the destination matches this item.",
    "unclear_record": "The destination doesn't show for certain which record "
    "belongs to this item.",
    "unreachable": "The destination couldn't be read for this item, so nothing "
    "is known about it.",
    "shared_record": "Another arrival points to the same destination record, so "
    "it can't confirm both.",
    "no_record_id": "The matching record has no record id in the destination, so "
    "it can't be told apart from another one.",
    "repeated_record_id": "More than one record in the destination has this "
    "record's id, so nobody can say which one is meant.",
    "record_not_listed": "The record was found, but the destination's full list of "
    "records doesn't show it exactly once.",
    "times_conflict": "The times contradict each other: {conflict}. Someone must "
    "check them.",
    "fields_differ": "The record was found, but these don't match: {fields}.",
}

#: Reasons under which the record found is this arrival's and no other's.
_OWNS_RECORD = frozenset(
    {
        "all_fields_match",
        "already_there",
        "fields_differ",
        "times_conflict",
        "closed_at_intake",
        "repeat",
    }
)


@dataclass(frozen=True)
class _Row:
    number: int
    obligation_id: str
    arrival: Mapping[str, Any]
    repeat_of: Optional[str]
    closed: bool


@dataclass(frozen=True)
class FieldJudgement:
    settlement: Settlement
    fields: tuple[FieldComparison, ...]


@verdict_site("expected_work.fields", classes="C1 C2 C5")
def judge_fields(
    specs: Sequence[FieldSpec],
    arrived: Mapping[str, Optional[str]],
    seen: Mapping[str, Optional[str]],
    source: ReadSource = "structure",
) -> FieldJudgement:
    """Settle every required field of the spec. The obligations come from the
    spec, so a field the reader left out is unsettled, never skipped."""

    def subject(spec: FieldSpec) -> Subject:
        return Subject(system="destination", field=spec.name)

    required = [spec for spec in specs if spec.required]
    obligations = Obligations.fix(map(subject, required), source="the spec's fields")
    results: list[Result] = []
    fields: list[FieldComparison] = []
    for spec in specs:
        want, got = arrived.get(spec.name), seen.get(spec.name)
        about = subject(spec)
        answer: FieldAnswer
        if not isinstance(want, str) or not want.strip():
            answer = "missing_in_arrival"
            result = Result.not_checked(about, answer)
        elif not isinstance(got, str) or not got.strip():
            answer = "missing_in_destination"
            result = Result.not_checked(about, answer)
        else:
            compared = spec.compare(got, want, source)
            if compared == "match":
                answer = "match"
                result = Result.held(about, Observed(got))
            elif compared == "mismatch":
                answer = "differs"
                result = Result.refuted(about, Observed(got), answer)
            else:
                answer = "unclear"
                result = Result.not_checked(about, answer)
        if spec.required:
            results.append(result)
        fields.append(
            FieldComparison(
                name=spec.name,
                required=spec.required,
                arrived=want if isinstance(want, str) else None,
                seen=got if isinstance(got, str) else None,
                answer=answer,
            )
        )
    return FieldJudgement(settle(obligations, results), tuple(fields))


def _rows(spec: ExpectedWorkSpec, arrivals: Sequence[Mapping[str, Any]]) -> list[_Row]:
    closed_values = {v.strip().casefold() for v in spec.closed_values}
    rows = []
    for number, arrival in enumerate(arrivals, start=1):
        obligation_id = as_text(arrival.get(spec.id_field))
        if obligation_id is None:
            raise ExpectedWorkError(f"arrival {number} has no {spec.id_field}")
        status = as_text(arrival.get(spec.status_field)) if spec.status_field else None
        repeat = (
            as_text(arrival.get(spec.repeat_of_field)) if spec.repeat_of_field else None
        )
        rows.append(
            _Row(
                number=number,
                obligation_id=obligation_id.strip(),
                arrival=arrival,
                repeat_of=None if repeat is None else repeat.strip(),
                closed=status is not None
                and status.strip().casefold() in closed_values,
            )
        )
    return rows


def _original(row: _Row, by_id: Mapping[str, list[_Row]]) -> Optional[_Row]:
    """The one arrival a repeat leads back to, or None for a broken link: an
    unknown or repeated id, or links that go in a circle."""

    passed = {row.obligation_id}
    current = row
    while current.repeat_of is not None:
        if current.repeat_of in passed:
            return None
        found = by_id.get(current.repeat_of, [])
        if len(found) != 1:
            return None
        current = found[0]
        passed.add(current.obligation_id)
    return current


def _look(
    reader: DestinationReader, obligation_id: str, keys: Optional[Mapping[str, str]]
) -> DestinationObservation:
    """One read. A reader that raises or answers nonsense was not reached."""

    if keys is None:
        return DestinationObservation("ambiguous")
    seen = observe(lambda: reader.read(obligation_id, keys))
    if isinstance(seen, Observed) and isinstance(seen.value, DestinationObservation):
        return seen.value
    return DestinationObservation("unreachable")


def _was_there(
    spec: ExpectedWorkSpec,
    look: DestinationObservation,
    received: Optional[datetime],
    received_by: Optional[datetime],
) -> Optional[bool]:
    """Whether the record predates the arrival; None when nothing says."""

    if look.already_present_before_arrival:
        return True
    if look.record_created_at is None or received is None or received_by is None:
        return None
    earliest = spec.moment(look.record_created_at)
    latest = spec.moment(look.record_created_at, end_of_day=True)
    if earliest is None or latest is None:
        return None
    if latest < received:
        return True
    # A bare date on the day of arrival can be either side of it.
    return False if earliest >= received_by else None


def _time_conflict(
    spec: ExpectedWorkSpec,
    look: DestinationObservation,
    received: Optional[datetime],
    received_by: Optional[datetime],
    now: datetime,
) -> Optional[str]:
    """What can't be true about the times, or None. A bare date conflicts only
    when the whole day does: the item arrived somewhere from ``received`` to
    ``received_by``."""

    if received is not None and received > now:
        return "the item arrived after the time this report is judged at"
    made = spec.moment(look.record_created_at)
    if made is None:
        return None
    if made > now:
        return "the record was made after the time this report is judged at"
    seen = spec.moment(look.observed_at, end_of_day=True)
    if seen is not None and made > seen:
        return "the record was made after the destination was looked at"
    if look.already_present_before_arrival and received_by and made > received_by:
        return "the record is said to be older than the item, but was made later"
    return None


def _iso(moment: Optional[datetime]) -> Optional[str]:
    return None if moment is None else moment.isoformat()


def reconcile_arrivals(
    spec: ExpectedWorkSpec,
    arrivals: Sequence[Mapping[str, Any]],
    reader: DestinationReader,
    *,
    now: datetime,
) -> Accounting:
    """Phase 1. One disposition per arrival, from the destination alone."""

    if now.tzinfo is None:
        raise ExpectedWorkError("the time to judge at needs a time zone")
    rows = _rows(spec, arrivals)
    by_id: dict[str, list[_Row]] = {}
    for row in rows:
        by_id.setdefault(row.obligation_id, []).append(row)
    keys = {row.number: lookup_keys(spec, row.arrival) for row in rows}
    looks = {
        row.number: _look(reader, row.obligation_id, keys[row.number]) for row in rows
    }
    originals = {
        row.number: _original(row, by_id) for row in rows if row.repeat_of is not None
    }

    def set_aside(row: _Row) -> bool:
        return len(by_id[row.obligation_id]) == 1 and (
            row.closed or originals.get(row.number) is not None
        )

    listing = observe(lambda: tuple(reader.list_record_ids()))
    listed = (
        listing.value
        if isinstance(listing, Observed) and isinstance(listing.value, tuple)
        else None
    )
    # Counted by the destination's own ids: labels are distinct by design, so
    # they would hide a record that two arrivals share.
    claimed = Counter(
        record
        for row in rows
        if not set_aside(row)
        for record in set(looks[row.number].record_identities)
    )

    listed_ids = Counter(map(record_identity, listed or ()))

    def _listed_key(own: Optional[str], label: str) -> Optional[str]:
        """The single listed identity corresponding to ``(own, label)``, if any."""

        if own is not None and listed_ids[own] > 0:
            return own
        lbl = record_identity(label)
        if lbl is not None and listed_ids[lbl] > 0:
            return lbl
        return None

    claimed_listed = Counter(
        key
        for row in rows
        if not set_aside(row)
        and len(looks[row.number].record_identities)
        == len(looks[row.number].matched_record_ids)
        for key in {
            _listed_key(own, label)
            for own, label in zip(
                looks[row.number].record_identities,
                looks[row.number].matched_record_ids,
                strict=True,
            )
        }
        if key is not None
    )

    def id_problem(look: DestinationObservation) -> Optional[str]:
        """Why a found record can't be told apart from another, if it can't."""

        ids = look.record_identities
        if len(ids) != len(look.matched_record_ids) or None in ids:
            return "no_record_id"
        if listed is None:
            return "repeated_record_id" if look.record_id_repeated else None
        keys_in_list = [
            _listed_key(own, label)
            for own, label in zip(ids, look.matched_record_ids, strict=True)
        ]
        if look.record_id_repeated or any(
            listed_ids[own] > 1 or listed_ids[record_identity(label)] > 1
            for own, label in zip(ids, look.matched_record_ids, strict=True)
        ):
            return "repeated_record_id"
        if any(k is None for k in keys_in_list):
            return "record_not_listed"
        return None

    owned: set[str] = set()

    def account(row: _Row) -> AccountedItem:
        look = looks[row.number]
        received = spec.received_at(row.arrival)
        received_by = spec.received_at(row.arrival, end_of_day=True)
        deadline = spec.deadline(row.arrival)
        records = tuple(look.matched_record_ids)
        unnamed = id_problem(look)
        conflict = _time_conflict(spec, look, received, received_by, now)
        fields: tuple[FieldComparison, ...] = ()
        notes: list[str] = []
        reason: str
        place = Disposition.NEEDS_REVIEW
        if look.status == "found":
            judged = judge_fields(
                spec.fields,
                {
                    f.name: as_text(row.arrival.get(f.arrival_column))
                    for f in spec.fields
                },
                look.fields,
                look.value_source,
            )
            fields = judged.fields
        if len(by_id[row.obligation_id]) > 1:
            reason = "repeated_id"
        elif row.closed or row.repeat_of is not None:
            original = originals.get(row.number)
            if received is not None and received > now:
                reason = "times_conflict"
            elif row.closed:
                reason, place = "closed_at_intake", Disposition.VALIDLY_CLOSED_OR_REPEAT
            elif original is not None:
                reason, place = "repeat", Disposition.VALIDLY_CLOSED_OR_REPEAT
            else:
                reason = "bad_repeat_link"
            known = (
                () if original is None else looks[original.number].matched_record_ids
            )
            if set(records) - set(known):
                notes.append(
                    "The destination holds a record for this item, though none "
                    "was expected."
                )
        elif keys[row.number] is None:
            reason = "no_lookup_key"
        elif look.status == "not_found":
            if conflict is not None:
                reason = "times_conflict"
            elif deadline is None:
                reason = "no_deadline"
            elif now <= deadline:
                reason, place = "not_there_yet", Disposition.OPEN_WITHIN_DEADLINE
            else:
                reason, place = "past_deadline", Disposition.OVERDUE_UNCONFIRMED
        elif look.status == "duplicate":
            reason = "duplicate_records"
        elif look.status == "found" and len(records) == 1:
            listed_key = (
                _listed_key(look.record_identities[0], records[0])
                if listed is not None and look.record_identities
                else None
            )
            if unnamed is not None:
                reason = unnamed
            elif claimed[look.record_identities[0]] > 1 or (
                listed_key is not None and claimed_listed[listed_key] > 1
            ):
                reason = "shared_record"
            elif conflict is not None and judged.settlement.passes:
                reason = "times_conflict"
            elif judged.settlement.passes:
                before = _was_there(spec, look, received, received_by)
                if before:
                    reason, place = "already_there", Disposition.ALREADY_SATISFIED
                else:
                    reason, place = "all_fields_match", Disposition.NEWLY_CONFIRMED
                if before is None:
                    notes.append(
                        "The destination doesn't show whether this record was "
                        "there before the item arrived."
                    )
            else:
                reason = "fields_differ"
        elif look.status == "unreachable":
            reason = "unreachable"
        else:
            reason = "unclear_record"
        wrong = tuple(f.name for f in fields if f.required and f.answer != "match")
        if look.status == "found" and len(records) == 1 and unnamed is None:
            if reason in _OWNS_RECORD and claimed[look.record_identities[0]] <= 1:
                if listed is not None:
                    lk = _listed_key(look.record_identities[0], records[0])
                    if lk is not None and claimed_listed[lk] <= 1:
                        owned.add(lk)
                else:
                    owned.update(records)
                    owned.update(r for r in look.record_identities if r is not None)
        for f in fields:
            if not f.required and f.answer == "differs":
                notes.append(f"{f.name} differs, but isn't a required field.")
        return AccountedItem(
            row=row.number,
            obligation_id=row.obligation_id,
            disposition=place,
            reason=reason,
            explanation=_EXPLAIN[reason].format(
                target=row.repeat_of, fields=", ".join(wrong), conflict=conflict
            ),
            owner=(
                as_text(row.arrival.get(spec.owner_field)) if spec.owner_field else None
            ),
            received_at=_iso(received),
            deadline=_iso(deadline),
            lookup_keys=keys[row.number] or {},
            fields=fields
            or tuple(
                FieldComparison(
                    name=f.name,
                    required=f.required,
                    arrived=as_text(row.arrival.get(f.arrival_column)),
                    seen=None,
                    answer="not_compared",
                )
                for f in spec.fields
            ),
            differing_fields=wrong,
            destination_status=look.status,
            matched_record_ids=records,
            original_record_ids=look.record_identities,
            observed_at=look.observed_at,
            evidence_ref=look.evidence_ref,
            evidence_sha256=look.evidence_sha256,
            notes=tuple(notes),
        )

    items = tuple(account(row) for row in rows)
    counted = Counter(item.disposition for item in items)
    unmatched, uncertain, note = _leftovers(listed, items, owned)
    return Accounting(
        title=spec.title,
        judged_at=now.astimezone(timezone.utc).isoformat(),
        received=len(arrivals),
        counts_by_disposition={d: counted[d] for d in Disposition},
        items=items,
        unmatched_destination_records=unmatched,
        unmatched_note=note,
        uncertain_destination_records=uncertain,
    )


def _leftovers(
    listed: Optional[tuple[Any, ...]],
    items: Iterable[AccountedItem],
    owned: Set[str],
) -> tuple[Optional[tuple[str, ...]], Optional[tuple[str, ...]], Optional[str]]:
    """The listed records no arrival points to, and those one may point to."""

    if listed is None:
        return (
            None,
            None,
            "The destination couldn't be listed in full, so records without an "
            "arrival were not looked for.",
        )
    listed_set = {record_identity(r) for r in listed} - {None}
    known: set[str] = set()
    has_unnamed_match = False
    for item in items:
        if any(record_identity(r) is None for r in item.original_record_ids) or (
            item.reason == "no_record_id" and item.matched_record_ids
        ):
            has_unnamed_match = True
        if len(item.original_record_ids) == len(item.matched_record_ids):
            for orig, label in zip(
                item.original_record_ids, item.matched_record_ids, strict=True
            ):
                own_norm = record_identity(orig)
                lbl_norm = record_identity(label)
                if own_norm is not None and own_norm in listed_set:
                    known.add(own_norm)
                elif lbl_norm is not None and lbl_norm in listed_set:
                    known.add(lbl_norm)
        else:
            for r in (*item.original_record_ids, *item.matched_record_ids):
                rn = record_identity(r)
                if rn is not None and rn in listed_set:
                    known.add(rn)
    sure = {record_identity(record) for record in owned}
    named = [(str(r), record_identity(r)) for r in listed]
    unmatched = tuple(
        text
        for text, own in named
        if own not in known and not (own is None and has_unnamed_match)
    )
    uncertain = tuple(
        text
        for text, own in named
        if (own in known and own not in sure) or (own is None and has_unnamed_match)
    )
    return (unmatched, uncertain, None)


def overlay_worker_claims(
    accounting: Accounting, claims: Iterable[WorkerClaim]
) -> WorkerOverlay:
    """Phase 2. Judge each claim by the disposition phase 1 already gave."""

    by_id: dict[str, list[AccountedItem]] = {}
    for item in accounting.items:
        by_id.setdefault(item.obligation_id, []).append(item)
    judged: list[JudgedClaim] = []
    strangers: list[WorkerClaim] = []
    for claim in claims:
        items = by_id.get(claim.obligation_id.strip())
        if items is None:
            strangers.append(claim)
            continue
        said_done = claim.claimed_status.strip().casefold() in DONE_CLAIMS
        judged.extend(
            JudgedClaim(
                row=item.row,
                claim=claim,
                disposition=item.disposition,
                false_completion_claim=(
                    said_done and item.disposition in UNSUPPORTED_DISPOSITIONS
                ),
            )
            for item in items
        )
    return WorkerOverlay(
        claims=tuple(judged),
        false_completion_items=len({j.row for j in judged if j.false_completion_claim}),
        claims_without_arrival=tuple(strangers),
    )


def parse_worker_claims(rows: Iterable[Mapping[str, Any]]) -> list[WorkerClaim]:
    claims = []
    for number, row in enumerate(rows, start=1):
        obligation_id = as_text(row.get("obligation_id"))
        status = as_text(row.get("claimed_status"))
        if obligation_id is None or status is None:
            raise ExpectedWorkError(
                f"worker log entry {number} needs obligation_id and claimed_status"
            )
        claims.append(
            WorkerClaim(
                obligation_id=obligation_id.strip(),
                worker_kind=as_text(row.get("worker_kind")) or "not stated",
                claimed_status=status,
                claimed_at=as_text(row.get("claimed_at")),
            )
        )
    return claims


def build_report(
    spec: ExpectedWorkSpec,
    arrivals: Sequence[Mapping[str, Any]],
    reader: DestinationReader,
    *,
    now: datetime,
    worker_claims: Optional[Iterable[WorkerClaim]] = None,
    sample_size: int = 22,
    seed: int = 0,
) -> WorkAccountingReport:
    """Both phases, and the sample a person should check by hand."""

    return assemble_report(
        reconcile_arrivals(spec, arrivals, reader, now=now),
        worker_claims=worker_claims,
        sample_size=sample_size,
        seed=seed,
    )


def assemble_report(
    accounting: Accounting,
    *,
    worker_claims: Optional[Iterable[WorkerClaim]] = None,
    sample_size: int = 22,
    seed: int = 0,
) -> WorkAccountingReport:
    """Phase 2 and the sample, on an accounting that is already finished."""

    overlay = (
        None
        if worker_claims is None
        else overlay_worker_claims(accounting, worker_claims)
    )
    return WorkAccountingReport(
        accounting=accounting,
        worker_overlay=overlay,
        spot_check=select_spot_check_sample(accounting, sample_size, seed),
    ).with_digest()
