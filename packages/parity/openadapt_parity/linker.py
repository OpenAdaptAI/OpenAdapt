"""Group capture events from several roles into one case per unit of work.

A case is one policy, order, claim, patient or whatever else the data tracks.
``choose_keys`` decides which identifiers name a case, from ``LinkerConfig`` or
from the data. An event that carries a primary key joins that key's case. An
event without one can join through a reference, such as a ``case_ref``, that
leads to exactly one case. Otherwise it is scored against each case that shares a
grouping key with it, such as a producer or a batch, and has an event within
``LinkerConfig.window_days``. It joins the best case only if the score is high
enough and clearly ahead of the second-best case. Every other event is listed for
a person to resolve. Their answers come back as ``resolutions``, which are applied
before anything is inferred.

Some fields, such as a premium or an effective date, keep one value throughout a
case. The linker finds them by looking at events that carry a primary key, and
rules out any case whose value differs from the event's.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation
from itertools import pairwise
from typing import Any

from .io import SCHEMA_VERSION, InputError, utc_now

CASE_REF = "case_ref"
# An event with a malformed value for one of these is rejected, not just ignored.
CHECKED_KEYS = ("policy_id", "producer_id", "batch_id", CASE_REF)

# Key names without their "_id", "_number" or similar ending; see key_stem.
# Units of work, in the order they are preferred when the data has several.
CASE_STEMS = (
    "policy",
    "case",
    "claim",
    "order",
    "invoice",
    "ticket",
    "incident",
    "request",
    "work_order",
    "loan",
    "application",
    "enrollment",
    "shipment",
    "encounter",
    "referral",
    "prescription",
)
# People and accounts. They name the case only if the data has nothing finer.
HOLDER_STEMS = ("patient", "member", "customer", "client", "account")
# Shared by unrelated cases, so never a case. The first group is stronger evidence.
STRONG_GROUP_STEMS = (
    "producer",
    "agent",
    "broker",
    "provider",
    "vendor",
    "supplier",
    "carrier",
    "sponsor",
    "distributor",
)
WEAK_GROUP_STEMS = ("batch", "run", "file")
# Where or by whom work was done. These say nothing about the case.
CONTEXT_STEMS = (
    "session",
    "device",
    "user",
    "employee",
    "operator",
    "tenant",
    "org",
    "organization",
    "company",
    "branch",
    "office",
    "department",
    "facility",
    "warehouse",
    "region",
    "market",
    "state",
    "country",
)
EXCEPTION_TYPE_FIELDS = ("exception_code", "exception_type")
EXCEPTION_TEXT_FIELDS = ("exception_detail", "exception_reason", "exception")


@dataclass(frozen=True)
class LinkerConfig:
    """Keys, scoring weights and thresholds. The defaults favor review over linking.

    ``primary_keys`` name a case, most preferred first. Leave it empty to choose
    from the data. ``secondary_keys`` are shared by several cases: they count as
    evidence in a score and never name a case.
    """

    primary_keys: tuple[str, ...] = ()
    secondary_keys: tuple[str, ...] = ()
    explicit_confidence: float = 0.99
    # For an exact reference that leads to one case, such as a case_ref.
    case_ref_confidence: float = 0.95
    max_inferred_confidence: float = 0.94
    # For a shared producer, agent, customer or other key in CaseKeys.strong_groups.
    producer_weight: float = 0.50
    # For a shared batch or other key in CaseKeys.weak_groups.
    batch_weight: float = 0.20
    time_weight: float = 0.25
    session_weight: float = 0.10
    time_half_life_minutes: float = 60.0
    # An event is scored only against cases with a keyed event this close in time.
    window_days: float = 7.0
    min_score: float = 0.80
    min_margin: float = 0.20
    rival_penalty: float = 0.10
    review_below: float = 0.90
    # A field counts as constant if it agrees in this share of at least this many cases.
    constant_field_agreement: float = 0.99
    constant_field_min_cases: int = 20
    # An unfamiliar key can name a case only if its events per value fit this range.
    min_events_per_case: float = 1.5
    max_events_per_case: float = 50.0


@dataclass(frozen=True)
class CaseKeys:
    """What each identifier key is used for."""

    primary: tuple[str, ...]
    references: tuple[str, ...]
    strong_groups: tuple[str, ...]
    weak_groups: tuple[str, ...]


@dataclass(frozen=True)
class Event:
    event_id: str
    role: str
    app_name: str
    session_id: str
    timestamp: str
    time: datetime | None
    action_type: str
    identifiers: dict[str, str]
    fields: dict[str, Any]

    def values_of(self, key: str) -> set[str]:
        """Values of a grouping key, from identifiers and ``*key`` fields."""
        found = {
            value.strip()
            for name, value in self.fields.items()
            if name.endswith(key) and isinstance(value, str) and value.strip()
        }
        if key in self.identifiers:
            found.add(self.identifiers[key])
        return found

    @property
    def market(self) -> str | None:
        for key in ("market", "state"):
            value = self.fields.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @property
    def rules(self) -> list[str]:
        found: list[str] = []
        for key, value in self.fields.items():
            values: list[Any] = []
            if key == "rule_id" or key.endswith("_rule_id"):
                values = [value]
            elif key == "rule_ids" and isinstance(value, list):
                values = value
            for item in values:
                if isinstance(item, str) and item.strip() and item.strip() not in found:
                    found.append(item.strip())
        return found

    @property
    def amounts(self) -> dict[str, int]:
        """Money moved by the event, in cents: every ``*_amount`` field."""
        found: dict[str, int] = {}
        for key, value in self.fields.items():
            if key.endswith("_amount"):
                cents = to_cents(value)
                if cents is not None:
                    found[key] = cents
        return found


@dataclass
class _Link:
    event: Event
    confidence: float
    basis: str


# An identifier key and its value.
_Id = tuple[str, str]
# Values by grouping key.
_Groups = dict[str, set[str]]
# The same, in a form that can be a dictionary key.
_Signature = tuple[tuple[str, tuple[str, ...]], ...]


@dataclass
class _Case:
    key: str
    value: str
    case_id: str
    links: list[_Link] = field(default_factory=list)


def to_cents(value: Any) -> int | None:
    """Convert a decimal amount to cents. Return None instead of rounding."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        amount = Decimal(str(value).strip().replace(",", "").replace("$", ""))
        # Shift the decimal point: multiplying rounds a long number.
        cents = amount.scaleb(2, Context(prec=max(len(amount.as_tuple().digits), 1)))
    except InvalidOperation:
        return None
    if not cents.is_finite() or cents != cents.to_integral_value():
        return None
    return int(cents)


def parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Without a time zone the order relative to other machines is unknown.
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def parse_events(rows: Iterable[tuple[str, Any]]) -> list[Event]:
    """Validate ``(location, record)`` pairs from ``capture_events.jsonl``."""
    events: list[Event] = []
    problems: list[str] = []
    for where, row in rows:
        if not isinstance(row, dict):
            problems.append(f"{where}: expected a JSON object")
            continue
        bad = [
            key
            for key in ("event_id", "role", "timestamp")
            if not isinstance(row.get(key), str) or not row[key].strip()
        ]
        raw_ids = row.get("identifiers")
        raw_entities = row.get("entity_ids")
        raw_fields = row.get("fields")
        raw_ids = {} if raw_ids is None else raw_ids
        raw_entities = {} if raw_entities is None else raw_entities
        raw_fields = {} if raw_fields is None else raw_fields
        if not isinstance(raw_ids, dict):
            bad.append("identifiers")
            raw_ids = {}
        if not isinstance(raw_entities, dict):
            bad.append("entity_ids")
            raw_entities = {}
        if not isinstance(raw_fields, dict):
            bad.append("fields")
        identifiers: dict[str, str] = {}
        for source, raw in (("identifiers", raw_ids), ("entity_ids", raw_entities)):
            for key, value in raw.items():
                if value is None or not key.strip():
                    continue
                if isinstance(value, bool) or not isinstance(value, (str, int)):
                    # Other keys may hold anything a recorder adds, such as a list.
                    if key in CHECKED_KEYS:
                        bad.append(f"{source}.{key}")
                elif text := str(value).strip():
                    if identifiers.setdefault(key, text) != text:
                        bad.append(f"entity_ids.{key} (differs from identifiers)")
        if bad:
            problems.append(f"{where}: missing or invalid: {', '.join(bad)}")
            continue
        events.append(
            Event(
                event_id=row["event_id"].strip(),
                role=row["role"].strip(),
                app_name=str(row.get("app_name") or ""),
                session_id=str(row.get("session_id") or ""),
                timestamp=row["timestamp"],
                time=parse_time(row["timestamp"]),
                action_type=str(row.get("action_type") or ""),
                identifiers=identifiers,
                fields=raw_fields,
            )
        )
    if problems:
        raise InputError(problems)
    return events


def _flag(
    event: Event, reason: str, scores: list[tuple[float, _Case]] | None = None
) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "reason": reason,
        "role": event.role,
        "timestamp": event.timestamp,
        # Best first; the two lists line up.
        "candidate_case_ids": [case.case_id for _, case in scores or []],
        "candidate_scores": [round(score, 3) for score, _ in scores or []],
    }


def _malformed(line: int) -> dict[str, Any]:
    return {
        "event_id": f"line {line}",
        "reason": "malformed_json",
        "role": "",
        "timestamp": "",
        "candidate_case_ids": [],
        "candidate_scores": [],
    }


def parse_resolutions(rows: Iterable[tuple[str, Any]]) -> dict[str, str]:
    """Return the case ID a person chose for each event ID."""
    chosen: dict[str, str] = {}
    problems: list[str] = []
    for where, row in rows:
        values = [
            row.get(key) if isinstance(row, dict) else None
            for key in ("event_id", "case_id")
        ]
        event_id, case_id = (v.strip() if isinstance(v, str) else "" for v in values)
        if not event_id or not case_id:
            problems.append(f"{where}: event_id and case_id must be non-empty strings")
        elif chosen.setdefault(event_id, case_id) != case_id:
            problems.append(
                f"{where}: {event_id} is already resolved to {chosen[event_id]}"
            )
    if problems:
        raise InputError(problems)
    return chosen


def _field_values(events: Iterable[Event]) -> dict[str, set[str]]:
    values: defaultdict[str, set[str]] = defaultdict(set)
    for event in events:
        for key, value in event.fields.items():
            if value is not None and str(value).strip():
                values[key].add(str(value).strip())
    return values


def _constant_fields(groups: Iterable[list[Event]], config: LinkerConfig) -> set[str]:
    """Fields that keep one value within a case, judged from explicit links."""
    compared: Counter[str] = Counter()
    agreed: Counter[str] = Counter()
    for group in groups:
        recorded = Counter(key for event in group for key in _field_values([event]))
        for key, values in _field_values(group).items():
            if recorded[key] > 1:
                compared[key] += 1
                agreed[key] += len(values) == 1
    return {
        key
        for key, count in compared.items()
        if count >= config.constant_field_min_cases
        and agreed[key] / count >= config.constant_field_agreement
    }


@dataclass(frozen=True)
class _Known:
    """What a case's keyed events say about it, collected once."""

    constant: dict[str, set[str]]
    sessions: set[str]
    times: list[float]


def _known(anchors: list[Event], constant: set[str]) -> _Known:
    values = _field_values(anchors)
    return _Known(
        {key: values[key] for key in constant & values.keys()},
        {event.session_id for event in anchors if event.session_id},
        sorted(event.time.timestamp() for event in anchors if event.time),
    )


def _contradicts(values: dict[str, set[str]], known: _Known) -> bool:
    return any(
        key in values and not values[key] & found
        for key, found in known.constant.items()
    )


def _groups(events: Iterable[Event], keys: CaseKeys) -> _Groups:
    """The values of each grouping key that the events carry."""
    found: defaultdict[str, set[str]] = defaultdict(set)
    for event in events:
        for key in keys.strong_groups:
            found[key] |= event.values_of(key)
        for key in keys.weak_groups:
            if key in event.identifiers:
                found[key].add(event.identifiers[key])
    return {key: values for key, values in found.items() if values}


def _conflicts(event: _Groups, case: _Groups, keys: Iterable[str]) -> bool:
    """Whether both have a value for one of the keys, but none in common."""
    return any(
        key in event and key in case and not event[key] & case[key] for key in keys
    )


class _Candidates:
    """Finds the cases that share a grouping key with an event and conflict on none.

    Cases with the same grouping values are held together, sorted by time, so
    values are compared once per combination and not once per case.
    """

    def __init__(
        self, groups: dict[_Id, _Groups], known: dict[_Id, _Known], keys: CaseKeys
    ) -> None:
        self.keys = keys
        self.groups: dict[_Signature, _Groups] = {}
        self.cases: defaultdict[_Signature, set[_Id]] = defaultdict(set)
        self.index: defaultdict[_Id, set[_Signature]] = defaultdict(set)
        timelines: defaultdict[_Signature, list[tuple[float, _Id]]] = defaultdict(list)
        for identity, values in groups.items():
            signature = self._signature(values)
            self.groups[signature] = values
            self.cases[signature].add(identity)
            timelines[signature] += [(time, identity) for time in known[identity].times]
            for key, found in values.items():
                for value in found:
                    self.index[key, value].add(signature)
        self.times: dict[_Signature, list[float]] = {}
        self.order: dict[_Signature, list[_Id]] = {}
        for signature, timeline in timelines.items():
            timeline.sort()
            self.times[signature] = [time for time, _ in timeline]
            self.order[signature] = [identity for _, identity in timeline]
        self._matches: dict[_Signature, dict[_Signature, set[str]]] = {}

    @staticmethod
    def _signature(groups: _Groups) -> _Signature:
        return tuple((key, tuple(sorted(groups[key]))) for key in sorted(groups))

    def matches(self, groups: _Groups) -> dict[_Signature, set[str]]:
        """The combinations that fit the event, each with the keys they share."""
        wanted = self._signature(groups)
        if wanted not in self._matches:
            near = {
                signature
                for key, values in groups.items()
                for value in values
                for signature in self.index.get((key, value), ())
            }
            every = (*self.keys.strong_groups, *self.keys.weak_groups)
            self._matches[wanted] = {
                signature: groups.keys() & self.groups[signature].keys()
                for signature in near
                if not _conflicts(groups, self.groups[signature], every)
            }
        return self._matches[wanted]

    def within(self, signature: _Signature, time: float, window: float) -> set[_Id]:
        """Cases with a keyed event at most ``window`` seconds away."""
        times = self.times[signature]
        first = bisect_left(times, time - window)
        last = bisect_right(times, time + window)
        return set(self.order[signature][first:last])


def _score(
    session_id: str,
    time: float,
    shared: set[str],
    known: _Known,
    keys: CaseKeys,
    config: LinkerConfig,
) -> float:
    """Score one event against a case that shares grouping keys with it."""
    # Two shared keys of the same strength are one kind of evidence, not two.
    score = 0.0
    if shared & set(keys.strong_groups):
        score += config.producer_weight
    if shared & set(keys.weak_groups):
        score += config.batch_weight
    if session_id in known.sessions:
        score += config.session_weight
    after = bisect_left(known.times, time)
    seconds = min(abs(time - t) for t in known.times[max(after - 1, 0) : after + 1])
    minutes = seconds / 60
    closeness = 0.5 ** (minutes / config.time_half_life_minutes)
    return score + config.time_weight * float(closeness)


def _handoffs(links: list[_Link], case: _Case, keys: CaseKeys) -> list[dict[str, Any]]:
    handoffs: list[dict[str, Any]] = []
    order = dict.fromkeys(
        (
            case.key,
            *keys.primary,
            *keys.strong_groups,
            *keys.weak_groups,
            *keys.references,
        )
    )
    for before, after in pairwise(links):
        if before.event.role == after.event.role:
            continue
        handoff: dict[str, Any] = {
            "from_role": before.event.role,
            "to_role": after.event.role,
            "shared_key": case.key,
            "key_value": case.value,
        }
        shared = [
            key
            for key in order
            if key in before.event.identifiers
            and before.event.identifiers[key] == after.event.identifiers.get(key)
        ]
        if shared:
            handoff["shared_key"] = shared[0]
            handoff["key_value"] = before.event.identifiers[shared[0]]
        else:
            handoff["inferred"] = True
        handoffs.append(handoff)
    return handoffs


def _exceptions(links: list[_Link]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    recorded: set[tuple[str, str]] = set()
    roles_left: set[str] = set()
    previous: str | None = None
    for link in links:
        event = link.event
        kinds = [str(v) for k in EXCEPTION_TYPE_FIELDS if (v := event.fields.get(k))]
        texts = [str(v) for k in EXCEPTION_TEXT_FIELDS if (v := event.fields.get(k))]
        if kinds or texts:
            kind = kinds[0] if kinds else "recorded_exception"
            detail = texts[0] if texts else ""
            # Later roles see the same exception on screen; keep its first event.
            if (kind, detail) not in recorded:
                recorded.add((kind, detail))
                found.append(
                    {"type": kind, "event_id": event.event_id, "detail": detail}
                )
        if previous is not None and event.role != previous:
            roles_left.add(previous)
            if event.role in roles_left:
                found.append(
                    {
                        "type": "returned_to_role",
                        "event_id": event.event_id,
                        "detail": f"Work came back to {event.role} from {previous}",
                    }
                )
        previous = event.role
    markets = sorted({link.event.market for link in links if link.event.market})
    if len(markets) > 1:
        found.append(
            {
                "type": "conflicting_market",
                "event_id": links[0].event.event_id,
                "detail": f"One case appears in several markets: {', '.join(markets)}",
            }
        )
    return found


def _amount_at_risk(events: Sequence[Event], keys: CaseKeys) -> int:
    """Add up the payouts in a case, one per amount field and payee.

    The payee is the producer, or the agent, vendor or similar if the data has no
    producer. Several roles see the same payout, so its largest amount counts once.
    An amount with no payee adds to the total only if no payee has the same one.
    """
    paid = [event for event in events if event.amounts]
    payee_keys = (k for k in keys.strong_groups if key_stem(k) in STRONG_GROUP_STEMS)
    payee_key = next(
        (k for k in payee_keys if any(k in event.identifiers for event in paid)),
        "producer_id",
    )
    largest: defaultdict[str, dict[str | None, int]] = defaultdict(dict)
    seen: defaultdict[str, set[int]] = defaultdict(set)
    for event in paid:
        for name, cents in event.amounts.items():
            # override_amount goes to override_producer_id if the event names one.
            named = event.fields.get(f"{name.removesuffix('_amount')}_{payee_key}")
            if isinstance(named, str) and named.strip():
                payee: str | None = named.strip()
            else:
                payee = event.identifiers.get(payee_key)
            if payee is not None:
                seen[name].add(abs(cents))
            largest[name][payee] = max(largest[name].get(payee, 0), abs(cents))
    return sum(
        cents
        for name, payouts in largest.items()
        for payee, cents in payouts.items()
        if payee is not None or cents not in seen[name]
    )


def _emit_case(case: _Case, keys: CaseKeys, config: LinkerConfig) -> dict[str, Any]:
    links = sorted(
        case.links,
        key=lambda link: (
            link.event.time or datetime.min.replace(tzinfo=timezone.utc),
            link.event.event_id,
        ),
    )
    events = [link.event for link in links]
    confidence = min(link.confidence for link in links)
    exceptions = _exceptions(links)
    rules = list(dict.fromkeys(rule for event in events for rule in event.rules))
    pairs = sorted({(e.market, rule) for e in events if e.market for rule in e.rules})
    return {
        "case_id": case.case_id,
        "primary_key": case.value,
        "confidence": round(confidence, 3),
        "needs_human_review": confidence < config.review_below
        or any(item["type"] == "conflicting_market" for item in exceptions),
        "roles_involved": list(dict.fromkeys(event.role for event in events)),
        "handoffs": _handoffs(links, case, keys),
        "events": [event.event_id for event in events],
        "observed_rules": rules,
        "exceptions": exceptions,
        "details": {
            "primary_key_name": case.key,
            "amount_at_risk_cents": _amount_at_risk(events, keys),
            "observed_rule_markets": [
                {"market": market, "rule_id": rule} for market, rule in pairs
            ],
            "steps": [
                {
                    "event_id": link.event.event_id,
                    "session_id": link.event.session_id,
                    "timestamp": link.event.timestamp,
                    "role": link.event.role,
                    "app_name": link.event.app_name,
                    "action_type": link.event.action_type,
                    "rule_ids": link.event.rules,
                    "link_confidence": round(link.confidence, 3),
                    "link_basis": link.basis,
                }
                for link in links
            ],
        },
    }


def key_stem(key: str) -> str:
    """``orderNumber``, ``order_id`` and ``Order-No`` all become ``order``."""
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key.strip())
    snake = re.sub(r"[\s\-.]+", "_", snake).lower()
    return re.sub(r"_(id|no|num|number|ref|reference|key|code|uuid)$", "", snake)


def _choose_primary(events: Sequence[Event], config: LinkerConfig) -> list[str]:
    """Pick the keys that name a case when the caller has not."""
    counts: Counter[str] = Counter()
    values: defaultdict[str, set[str]] = defaultdict(set)
    for event in events:
        for key, value in event.identifiers.items():
            counts[key] += 1
            values[key].add(value)
    never = {*STRONG_GROUP_STEMS, *WEAK_GROUP_STEMS, *CONTEXT_STEMS}
    usable = [
        key
        for key in counts
        if key not in config.secondary_keys and key_stem(key) not in never
    ]
    holders = [key for key in usable if key_stem(key) in HOLDER_STEMS]
    primary = sorted(
        (key for key in usable if key != CASE_REF and key_stem(key) in CASE_STEMS),
        key=lambda key: (CASE_STEMS.index(key_stem(key)), -counts[key], key),
    )
    if not primary:
        # A case key repeats across the steps of a case, unlike an ID made for each
        # event, and has many values, unlike a shared group. A key that never
        # repeats is accepted only if no other key does.
        per_value = {key: counts[key] / len(values[key]) for key in usable}
        possible = [k for k in usable if per_value[k] <= config.max_events_per_case]
        pool = (
            [k for k in possible if per_value[k] >= config.min_events_per_case]
            or [k for k in possible if per_value[k] > 1]
            or possible
        )
        pool.sort(key=lambda k: (-len(values[k]), k in holders, -counts[k], k))
        primary = pool[:1]
    # Holders seen only apart from those keys belong to a separate line of work.
    for key in sorted(set(holders) - set(primary)):
        if not any(
            key in event.identifiers and any(k in event.identifiers for k in primary)
            for event in events
        ):
            primary.append(key)
    return primary


def _learned_references(
    events: Sequence[Event],
    primary: Sequence[str],
    assigned: set[str],
    config: LinkerConfig,
) -> list[str]:
    """Unfamiliar keys whose values nearly always stay within one case."""
    seen: defaultdict[_Id, list[_Id]] = defaultdict(list)
    for event in events:
        anchor = next((k for k in primary if k in event.identifiers), None)
        if anchor is None:
            continue
        for key, value in event.identifiers.items():
            if key not in assigned and key_stem(key) not in CONTEXT_STEMS:
                seen[key, value].append((anchor, event.identifiers[anchor]))
    compared: Counter[str] = Counter()
    agreed: Counter[str] = Counter()
    for (key, _), cases in seen.items():
        if len(cases) > 1:
            compared[key] += 1
            agreed[key] += len(set(cases)) == 1
    return sorted(
        key
        for key, count in compared.items()
        if count >= config.constant_field_min_cases
        and agreed[key] / count >= config.constant_field_agreement
    )


def choose_keys(
    events: Sequence[Event], config: LinkerConfig | None = None
) -> CaseKeys:
    """Decide what each identifier key is used for."""
    config = config or LinkerConfig()
    present = {key for event in events for key in event.identifiers}
    if both := sorted(set(config.primary_keys) & set(config.secondary_keys)):
        raise InputError([f"keys are both primary and secondary: {', '.join(both)}"])
    if config.primary_keys and events and not present & set(config.primary_keys):
        raise InputError(
            [
                f"no event carries a primary key: {', '.join(config.primary_keys)}. "
                f"Keys found: {', '.join(sorted(present)) or 'none'}"
            ]
        )
    primary = [*dict.fromkeys(config.primary_keys)] or _choose_primary(events, config)
    # producer_id counts even if it appears only among an event's fields.
    groups = [
        key
        for key in dict.fromkeys(
            ("producer_id", "batch_id", *config.secondary_keys, *sorted(present))
        )
        if key not in primary
    ]
    weak = [key for key in groups if key_stem(key) in WEAK_GROUP_STEMS]
    strong = [
        key
        for key in groups
        if key not in weak
        and (
            key in config.secondary_keys
            or key_stem(key) in (*STRONG_GROUP_STEMS, *HOLDER_STEMS)
        )
    ]
    references = [] if CASE_REF in (*primary, *strong) else [CASE_REF]
    assigned = {*primary, *strong, *weak, *references}
    references += _learned_references(events, primary, assigned, config)
    return CaseKeys(tuple(primary), tuple(references), tuple(strong), tuple(weak))


class _References:
    """Finds the cases that an event's exact references lead to.

    A reference seen on a case's own events leads to those cases. Otherwise it is
    followed through events that carry two references, so a ticket can reach an
    order by way of a quote. It never joins two cases: a reference that leads to
    several is ambiguous.
    """

    def __init__(self, keys: CaseKeys, cases: dict[_Id, _Case]) -> None:
        self.keys = (*keys.primary, *keys.references)
        self.cases = cases
        self.direct: defaultdict[_Id, set[_Id]] = defaultdict(set)
        self.neighbors: defaultdict[_Id, set[_Id]] = defaultdict(set)
        self.by_value: defaultdict[str, set[_Id]] = defaultdict(set)

    def of(self, event: Event) -> list[_Id]:
        return [(k, event.identifiers[k]) for k in self.keys if k in event.identifiers]

    def add_case_event(self, event: Event, case: _Id) -> None:
        self.by_value[case[1]].add(case)
        for reference in self.of(event):
            self.direct[reference].add(case)

    def add_unplaced_event(self, event: Event) -> None:
        references = self.of(event)
        for reference in references:
            self.neighbors[reference].update(references)

    def _named(self, reference: _Id) -> set[_Id]:
        named = set(self.direct.get(reference, ()))
        if reference[0] == CASE_REF:
            # A case_ref may repeat the case's own number.
            named |= self.by_value.get(reference[1], set())
        return named

    def lead_to(self, reference: _Id) -> set[_Id]:
        if named := self._named(reference):
            return named
        seen = {reference}
        queue = [reference]
        while queue:
            for near in self.neighbors.get(queue.pop(), set()) - seen:
                seen.add(near)
                if found := self._named(near):
                    named |= found
                else:
                    queue.append(near)
        return named


def _resolve(
    resolutions: Mapping[str, str],
    events: Mapping[str, Event],
    pending: list[Event],
    cases: dict[_Id, _Case],
    flagged: list[dict[str, Any]],
    config: LinkerConfig,
) -> list[Event]:
    """Link the events a person resolved, and return the ones still pending."""
    by_case_id = {case.case_id: case for case in cases.values()}
    keyed = {
        link.event.event_id: case for case in cases.values() for link in case.links
    }
    unusable = {item["event_id"]: item["reason"] for item in flagged}
    problems: list[str] = []
    resolved: set[str] = set()
    for event_id, case_id in resolutions.items():
        if event_id not in events:
            continue
        case = by_case_id.get(case_id)
        if event_id in unusable:
            problem = f"the event has {unusable[event_id]}; correct the event instead"
        elif case is None:
            problem = f"there is no case {case_id}"
        elif event_id in keyed:
            if keyed[event_id] is case:
                continue
            problem = (
                f"its {keyed[event_id].key} names {keyed[event_id].case_id}, "
                f"not {case_id}; correct the event instead"
            )
        else:
            link = _Link(
                events[event_id], config.explicit_confidence, "human_resolution"
            )
            case.links.append(link)
            resolved.add(event_id)
            continue
        problems.append(f"resolution of {event_id}: {problem}")
    if problems:
        raise InputError(problems)
    return [event for event in pending if event.event_id not in resolved]


def _case_id(key: str, value: str, taken: set[str]) -> str:
    """An ID no other case has. Values of two keys can be equal, or look like IDs."""
    case_id = f"CASE-{value}"
    if case_id in taken:
        case_id = f"CASE-{key}-{value}"
    while case_id in taken:
        # The length says where the key ends, so that "a-b" + "c" is not "a" + "b-c".
        case_id = f"CASE-{len(key)}:{key}-{case_id.removeprefix('CASE-')}"
    return case_id


def link_events(
    events: Iterable[Event],
    config: LinkerConfig | None = None,
    generated_at: str | None = None,
    *,
    resolutions: Mapping[str, str] | None = None,
    malformed_lines: Sequence[int] = (),
) -> dict[str, Any]:
    """Build the ``linked_cases.json`` document.

    ``resolutions`` maps event IDs to the case IDs a person chose. An event ID that
    is not in ``events`` is ignored, so one file can serve several exports.
    ``malformed_lines`` are input lines that could not be read; each is flagged.
    """
    config = config or LinkerConfig()
    if not config.window_days > 0:
        raise InputError(["the time window must be more than 0 days"])
    flagged: list[dict[str, Any]] = []
    unique: dict[str, Event] = {}
    counts: Counter[str] = Counter()
    for event in events:
        # An identical repeat is a re-upload. A different record under the same
        # ID means the ID cannot be trusted to name either one.
        if unique.get(event.event_id) == event:
            continue
        counts[event.event_id] += 1
        if counts[event.event_id] == 1:
            unique[event.event_id] = event
    keys = choose_keys(list(unique.values()), config)
    pending: list[Event] = []
    for event in unique.values():
        if counts[event.event_id] > 1:
            flagged.append(_flag(event, "conflicting_duplicate_event_id"))
        elif event.time is None:
            flagged.append(_flag(event, "invalid_timestamp"))
        else:
            pending.append(event)

    cases: dict[_Id, _Case] = {}
    case_ids: set[str] = set()
    references = _References(keys, cases)
    for position, key in enumerate(keys.primary):
        # The first key always names a case. A later one does so only for events
        # that nothing connects to a case found earlier.
        opening: list[Event] = []
        rest: list[Event] = []
        for event in pending:
            opens = key in event.identifiers and not (
                position and any(map(references.lead_to, references.of(event)))
            )
            (opening if opens else rest).append(event)
        # Sorted, so that the order of the events does not decide who gets which ID.
        for value in sorted({event.identifiers[key] for event in opening}):
            case_id = _case_id(key, value, case_ids)
            case_ids.add(case_id)
            cases[key, value] = _Case(key, value, case_id)
        for event in opening:
            identity = (key, event.identifiers[key])
            cases[identity].links.append(_Link(event, config.explicit_confidence, key))
            references.add_case_event(event, identity)
        pending = rest
        if position == 0:
            for event in pending:
                references.add_unplaced_event(event)

    # Only events with a primary key act as evidence, so one inferred or resolved
    # link can never justify another.
    anchors = {i: [link.event for link in case.links] for i, case in cases.items()}
    constant = _constant_fields(anchors.values(), config)
    case_groups = {i: _groups(group, keys) for i, group in anchors.items()}
    known = {i: _known(group, constant) for i, group in anchors.items()}
    candidates = _Candidates(case_groups, known, keys)
    window = config.window_days * 24 * 60 * 60
    if resolutions:
        pending = _resolve(resolutions, unique, pending, cases, flagged, config)

    for event in pending:
        assert event.time is not None  # Flagged above.
        time = event.time.timestamp()
        details = _field_values([event])
        groups = _groups([event], keys)
        if not event.identifiers and not groups:
            flagged.append(_flag(event, "missing_identifiers"))
            continue
        leads = [
            (key, found)
            for key, value in references.of(event)
            if (found := references.lead_to((key, value)))
        ]
        named = set.intersection(*(found for _, found in leads)) if leads else set()
        if len(named) == 1:
            identity = next(iter(named))
            case = cases[identity]
            if _conflicts(
                groups, case_groups[identity], keys.strong_groups
            ) or _contradicts(details, known[identity]):
                flagged.append(_flag(event, "conflicting_identifiers", [(0.0, case)]))
            else:
                case.links.append(_Link(event, config.case_ref_confidence, leads[0][0]))
            continue
        if leads and not named:
            rivals = [cases[i] for i in set().union(*(found for _, found in leads))]
            rivals.sort(key=lambda case: case.case_id)
            flagged.append(
                _flag(event, "conflicting_identifiers", [(0.0, c) for c in rivals])
            )
            continue
        scores: list[tuple[float, _Case]] = []
        # Cases the identifiers fit, at any time.
        fitting = nearby = 0
        for signature, shared in candidates.matches(groups).items():
            members = candidates.cases[signature]
            fitting += len(members & named) if named else len(members)
            for identity in candidates.within(signature, time, window):
                if named and identity not in named:
                    continue
                nearby += 1
                if not _contradicts(details, known[identity]):
                    score = _score(
                        event.session_id, time, shared, known[identity], keys, config
                    )
                    scores.append((score, cases[identity]))
        scores.sort(key=lambda item: (-item[0], item[1].case_id))
        if not scores:
            outside = fitting and not nearby
            flagged.append(
                _flag(
                    event, "no_case_in_time_window" if outside else "no_matching_case"
                )
            )
            continue
        best, case = scores[0]
        runner_up = scores[1][0] if len(scores) > 1 else 0.0
        has_strong = bool(groups.keys() & set(keys.strong_groups))
        if not has_strong and len(scores) > 1:
            flagged.append(_flag(event, "batch_shared_by_several_cases", scores))
        elif best < config.min_score:
            flagged.append(_flag(event, "low_confidence", scores))
        elif best - runner_up < config.min_margin:
            flagged.append(_flag(event, "several_possible_cases", scores))
        else:
            confidence = min(best, config.max_inferred_confidence)
            # The identifiers alone fit several cases, so a person should confirm.
            if fitting > 1:
                confidence *= 1 - config.rival_penalty
            case.links.append(_Link(event, confidence, "shared_ids_and_time"))

    flagged.sort(key=lambda item: (item["timestamp"], item["event_id"]))
    flagged[:0] = map(_malformed, malformed_lines)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at or utc_now(),
        "cases": [
            _emit_case(case, keys, config)
            for case in sorted(cases.values(), key=lambda case: (case.value, case.key))
        ],
        "flagged_ambiguous_events": flagged,
        **({"malformed_line_count": len(malformed_lines)} if malformed_lines else {}),
    }
