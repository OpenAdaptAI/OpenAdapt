"""Compare old and new system outputs, and decide whether cutover may proceed.

Obligations are paired by ``obligation_id``. Amounts are integers in the
currency's smallest unit and are never rounded. A record may have no amount, such
as a patient referral or an account link. Approval needs every check to pass; any
doubt is reported as a blocking reason.

Critical fields say who or what a record is tied to. They are looked up by name
anywhere in the record, including inside ``metadata``, and any difference blocks
cutover even if the amounts agree.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .io import SCHEMA_VERSION, InputError, dump_json, row_sha256
from .linker import CASE_STEMS, HOLDER_STEMS, key_stem

ANY_MARKET = "ALL"

# (record field, reason). The first difference found becomes the row's reason.
COMPARED_FIELDS = (
    ("amount_cents", "amount_mismatch"),
    ("currency", "currency_mismatch"),
    ("status", "status_mismatch"),
    ("producer_id", "producer_mismatch"),
    ("policy_id", "policy_mismatch"),
    ("market", "market_mismatch"),
    ("rule_id", "rule_mismatch"),
)
REQUIRED_FIELDS = ("obligation_id", "rule_id", "status")
OPTIONAL_FIELDS = ("policy_id", "producer_id", "market", "currency")
STANDARD_FIELDS = {
    *REQUIRED_FIELDS,
    *OPTIONAL_FIELDS,
    "amount_cents",
    "metadata",
}
# Compared whenever either record has them, as is any field whose name contains one
# of _RELATIONSHIP_WORDS or _STRUCTURAL_WORDS.
DEFAULT_CRITICAL_FIELDS = (
    "upline_chain",
    "upline_id",
    "override_chain",
    "sponsor_id",
    "parent_id",
    "genealogy_path",
    "entity_links",
    "account_id",
    "routing_code",
)
_RELATIONSHIP_WORDS = {
    "ancestor",
    "chain",
    "child",
    "children",
    "genealogy",
    "hierarchy",
    "parent",
    "parents",
    "relationship",
    "sponsor",
    "upline",
    "downline",
}
_STRUCTURAL_WORDS = {"account", "accounts", "routing"}
# ISO 4217 currencies whose smallest unit is not one hundredth.
_MINOR_DIGITS = {
    **dict.fromkeys(
        ("CLP", "ISK", "JPY", "KRW", "PYG", "UGX", "VND", "XAF", "XOF", "XPF"), 0
    ),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
}

# Reasons link gives for an event that it could not read or trust. What such an event
# shows is unknown, so nobody can say that every rule in the capture was compared.
UNREADABLE_EVENT_REASONS = (
    "malformed_json",
    "invalid_timestamp",
    "conflicting_duplicate_event_id",
)

RuleKey = tuple[str, str]
# Field names and list positions that lead to a value.
_Path = tuple[str | int, ...]
INPUT_HASHES = ("legacy_sha256", "candidate_sha256", "catalog_sha256", "cases_sha256")


@dataclass(frozen=True)
class Obligation:
    """One output record. A field is None if the record does not have it."""

    obligation_id: str
    policy_id: str | None
    producer_id: str | None
    market: str | None
    rule_id: str
    amount_cents: int | None
    currency: str | None
    status: str
    metadata: dict[str, Any] = field(default_factory=dict, compare=False)
    # Every other top-level field.
    extra: dict[str, Any] = field(default_factory=dict, compare=False)
    # Hash of the whole input row; see row_sha256.
    sha256: str | None = field(default=None, compare=False)


@dataclass
class _Evidence:
    legacy: int = 0
    pairs: int = 0
    mismatches: int = 0
    cases: int = 0


def parse_obligations(rows: Iterable[tuple[str, Any]]) -> list[Obligation]:
    """Validate ``(location, record)`` pairs from an outputs file."""
    parsed: list[Obligation] = []
    problems: list[str] = []
    for where, row in rows:
        if not isinstance(row, dict):
            problems.append(f"{where}: expected a JSON object")
            continue
        bad = [
            f"{key} must be a non-empty string"
            for key in (*REQUIRED_FIELDS, *OPTIONAL_FIELDS)
            if (key in row or key in REQUIRED_FIELDS)
            and (not isinstance(row.get(key), str) or not row[key].strip())
        ]
        # Leaving the amount out is allowed. A null or malformed one is not.
        if "amount_cents" in row:
            if type(row["amount_cents"]) is not int:
                bad.append("amount_cents must be an integer")
            if "currency" not in row:
                bad.append("currency is required with amount_cents")
        metadata = row.get("metadata")
        metadata = {} if metadata is None else metadata
        if not isinstance(metadata, dict):
            bad.append("metadata must be an object")
        try:
            digest = row_sha256(row)
        except ValueError:
            # JSON allows 1e999, which has no exact value to compare or hash.
            bad.append("a number is out of range")
        if bad:
            problems.append(f"{where}: {', '.join(bad)}")
            continue
        parsed.append(
            Obligation(
                obligation_id=row["obligation_id"],
                policy_id=row.get("policy_id"),
                producer_id=row.get("producer_id"),
                market=row.get("market"),
                rule_id=row["rule_id"],
                currency=row.get("currency"),
                status=row["status"],
                amount_cents=row.get("amount_cents"),
                metadata=metadata,
                extra={k: v for k, v in row.items() if k not in STANDARD_FIELDS},
                sha256=digest,
            )
        )
    if problems:
        raise InputError(problems)
    return parsed


def parse_catalog(document: Any) -> list[RuleKey]:
    """Return the ``(market, rule_id)`` pairs a catalog requires.

    Accepts a list of rules or ``{"rules": [...]}``. Each rule has ``rule_id``
    and exactly one of ``market``, ``state``, ``markets`` or ``states``. The market
    ``"ALL"`` or ``"*"`` makes one row that evidence from any market satisfies.
    """
    rules = document.get("rules") if isinstance(document, dict) else document
    if not isinstance(rules, list):
        raise InputError(['rule catalog: expected a list or {"rules": [...]}'])
    keys: dict[RuleKey, None] = {}
    problems: list[str] = []
    for number, rule in enumerate(rules):
        where = f"rule catalog, rule {number}"
        if not isinstance(rule, dict):
            problems.append(f"{where}: expected an object")
            continue
        rule_id = rule.get("rule_id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            problems.append(f"{where}: rule_id must be a non-empty string")
            continue
        sources = [k for k in ("market", "state", "markets", "states") if k in rule]
        if len(sources) > 1:
            problems.append(f"{where} ({rule_id}): has both {' and '.join(sources)}")
            continue
        value = rule[sources[0]] if sources else None
        markets = value if isinstance(value, list) else [value]
        if not markets or not all(isinstance(m, str) and m.strip() for m in markets):
            problems.append(f'{where} ({rule_id}): needs a market, or "ALL"')
            continue
        for market in map(str, markets):
            keys[ANY_MARKET if market in ("*", ANY_MARKET) else market, rule_id] = None
    if problems:
        raise InputError(problems)
    return list(keys)


def _pair(
    legacy: Sequence[Obligation], candidate: Sequence[Obligation]
) -> tuple[list[tuple[Obligation, Obligation]], list[Obligation], list[Obligation]]:
    """Pair records that share an ID: equal records first, then in file order."""
    pairs: list[tuple[Obligation, Obligation]] = []
    old_left: list[Obligation] = []
    new_left = list(candidate)
    for old in legacy:
        if old in new_left:
            pairs.append((old, new_left.pop(new_left.index(old))))
        else:
            old_left.append(old)
    shared = min(len(old_left), len(new_left))
    pairs.extend(zip(old_left, new_left))
    return pairs, old_left[shared:], new_left[shared:]


@dataclass(frozen=True)
class _ObservedCase:
    case_id: str
    # The identifier that names the case, and its field name if the file gives it.
    key: str
    key_name: str | None
    # Every rule seen on the case, and the ones that say where they applied.
    rules: tuple[str, ...]
    located: tuple[RuleKey, ...]
    amount: int


def _read_case(case: Any, where: str) -> _ObservedCase:
    if not isinstance(case, dict):
        raise InputError([f"{where}: expected an object"])
    rules = case.get("observed_rules")
    if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
        raise InputError([f"{where}: observed_rules must be a list of strings"])
    case_id = case.get("case_id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise InputError([f"{where}: case_id must be a non-empty string"])
    key = case.get("primary_key", case_id.removeprefix("CASE-"))
    if not isinstance(key, str) or not key.strip():
        raise InputError([f"{where}: primary_key must be a non-empty string"])
    details = case.get("details")
    details = details if isinstance(details, dict) else {}
    key_name = details.get("primary_key_name")
    if key_name is not None and not isinstance(key_name, str):
        raise InputError([f"{where}: invalid details.primary_key_name"])
    amount = details.get("amount_at_risk_cents", 0)
    if type(amount) is not int:
        raise InputError([f"{where}: invalid details.amount_at_risk_cents"])
    try:
        located = {
            (str(item["market"]), str(item["rule_id"]))
            for item in details.get("observed_rule_markets", [])
        }
    except (TypeError, KeyError) as exc:
        raise InputError([f"{where}: invalid details.observed_rule_markets"]) from exc
    return _ObservedCase(
        case_id=case_id,
        key=key.strip(),
        key_name=key_name,
        rules=tuple(dict.fromkeys([*rules, *sorted(rule for _, rule in located)])),
        located=tuple(sorted(located)),
        amount=amount,
    )


def _read_cases(linked_cases: Any) -> tuple[list[_ObservedCase], int, int]:
    """Return the cases, the number of flagged events, and how many are unreadable."""
    if not isinstance(linked_cases, dict) or not isinstance(
        linked_cases.get("cases"), list
    ):
        raise InputError(['linked cases: expected {"cases": [...]}'])
    flagged = linked_cases.get("flagged_ambiguous_events", [])
    if not isinstance(flagged, list) or not all(
        isinstance(item, dict) and isinstance(item.get("reason"), str)
        for item in flagged
    ):
        raise InputError(
            [
                "linked cases: flagged_ambiguous_events must be a list of objects, "
                "each with a reason"
            ]
        )
    lines = linked_cases.get("malformed_line_count", 0)
    if type(lines) is not int or lines < 0:
        raise InputError(["linked cases: malformed_line_count must be a count"])
    reasons = Counter(item["reason"] for item in flagged)
    unreadable = sum(reasons[reason] for reason in UNREADABLE_EVENT_REASONS)
    # The same lines are counted both ways, so an edited list can't hide them.
    unreadable += max(lines - reasons["malformed_json"], 0)
    cases = [
        _read_case(case, f"linked cases, case {number}")
        for number, case in enumerate(linked_cases["cases"])
    ]
    return cases, len(flagged), unreadable


def _case_rules(cases: Iterable[_ObservedCase]) -> Iterator[tuple[str | None, str]]:
    """One ``(market, rule_id)`` per rule per case.

    The market is None when the file names a rule without saying where it applied.
    """
    for case in cases:
        yield from case.located
        with_market = {rule for _, rule in case.located}
        yield from ((None, rule) for rule in case.rules if rule not in with_market)


def _identifiers(value: Any, name: str = "") -> Iterator[tuple[str, str]]:
    """Every ``(field name, value)`` at any depth whose value could be an ID."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _identifiers(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _identifiers(item, name)
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        yield name, str(value).strip()


def _uncompared_cases(
    cases: Sequence[_ObservedCase], legacy: Sequence[Obligation]
) -> tuple[list[dict[str, Any]], int]:
    """Find cases that show a rule or an amount but lack the legacy record for it.

    A record belongs to a case if it holds the case's identifier, under the same
    field name when the file gives one, or as its obligation_id. Also returns how
    many cases show neither a rule nor an amount and have no record.
    """
    by_name: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    by_value: defaultdict[str, set[str]] = defaultdict(set)
    by_id: defaultdict[str, set[str]] = defaultdict(set)
    for item in legacy:
        by_id[item.obligation_id.strip()].add(item.rule_id)
        for name, value in _identifiers(_record(item)):
            stem = key_stem(name)
            by_name[stem, value].add(item.rule_id)
            if stem in CASE_STEMS or stem in HOLDER_STEMS:
                by_value[value].add(item.rule_id)
    key_counts = Counter(key for _, key in {(c.case_id, c.key) for c in cases})
    uncompared: list[dict[str, Any]] = []
    idle = 0
    for case in cases:
        found: set[str] = set()
        if case.key_name is not None:
            found |= by_name.get((key_stem(case.key_name), case.key), set())
        elif key_counts[case.key] == 1:
            found |= by_value.get(case.key, set())
        # Two cases with equal identifiers can't both claim a record by value alone.
        if key_counts[case.key] == 1:
            found |= by_id.get(case.key, set())
        absent = [rule for rule in case.rules if rule not in found]
        if absent or (case.amount and not found):
            uncompared.append(
                {"case_id": case.case_id, "primary_key": case.key, "rule_ids": absent}
            )
        elif not found:
            idle += 1
    return uncompared, idle


def _named_values(value: Any, name: str, at: _Path = ()) -> Iterator[tuple[_Path, Any]]:
    """Where ``name`` occurs, at any depth, and its value. Null counts as absent."""
    if isinstance(value, dict):
        for key in sorted(value):
            if key != name:
                yield from _named_values(value[key], name, (*at, key))
            elif value[key] is not None:
                yield (*at, key), value[key]
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _named_values(item, name, (*at, index))


def _path_values(
    value: Any, path: Sequence[str], at: _Path = ()
) -> Iterator[tuple[_Path, Any]]:
    """Every value at a path of field names. Lists on the way are searched."""
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _path_values(item, path, (*at, index))
    elif isinstance(value, dict) and value.get(path[0]) is not None:
        at = (*at, path[0])
        if len(path) == 1:
            yield at, value[path[0]]
        else:
            yield from _path_values(value[path[0]], path[1:], at)


def _critical_values(item: Obligation, name: str) -> dict[_Path, Any]:
    """Every value of a critical field, given by name or by a dotted path.

    Each is kept under its exact position, so an account that moves from one payee
    to another is a difference. A path starts at the record or at its metadata.
    Standard fields at the top level are left out, because COMPARED_FIELDS covers
    them.
    """
    record = {**item.extra, "metadata": item.metadata}
    found = dict(_named_values(record, name))
    if "." in name:
        path = name.split(".")
        found.update(_path_values(record, path))
        found.update(_path_values(item.metadata, path, ("metadata",)))
    return found


def _path_text(path: _Path) -> str:
    """``metadata.payees[0].account_id``"""
    text = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)
    return text.removeprefix(".")


def _recorded(item: Obligation, name: str) -> bool:
    if name in STANDARD_FIELDS and getattr(item, name) is not None:
        return True
    return bool(_critical_values(item, name))


def _canonical(value: Any) -> str:
    """Text for an exact comparison: unlike ``==``, it tells 1 from True."""
    return dump_json(value, sort_keys=True)


def _words(name: str) -> set[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return set(re.split(r"[^a-z]+", spaced.lower()))


def _mismatch_kind(name: str) -> str:
    # "links" alone is often a list of web addresses, so only this name counts.
    if name == "entity_links" or _words(name) & _RELATIONSHIP_WORDS:
        return "relationship"
    return "structural"


def _names(value: Any) -> Iterator[str]:
    """Every field name in the value, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _names(item)


def _critical_differences(
    old: Obligation, new: Obligation, critical: Sequence[str]
) -> list[tuple[str, str, Any, Any]]:
    """Return ``(field, reason, legacy, candidate)`` for each difference."""
    names = list(critical)
    if old.amount_cents is None and new.amount_cents is None:
        # Nothing but the fields themselves can show that such records agree.
        names += sorted((old.extra.keys() | new.extra.keys()) - set(names))
    found: list[tuple[str, str, Any, Any]] = []
    for name in names:
        before, after = _critical_values(old, name), _critical_values(new, name)
        changed = [
            path
            for path in dict.fromkeys((*before, *after))
            if (path in before) != (path in after)
            or _canonical(before.get(path)) != _canonical(after.get(path))
        ]
        if changed:
            legacy: Any
            candidate: Any
            if len(before.keys() | after.keys()) == 1:
                legacy, candidate = before.get(changed[0]), after.get(changed[0])
            else:
                # Several places have this field, so say which ones differ.
                legacy, candidate = (
                    {_path_text(path): side[path] for path in changed if path in side}
                    for side in (before, after)
                )
            reason = f"{_mismatch_kind(name)}_mismatch"
            # Keep this apart from a difference in the top-level field.
            nested = name in STANDARD_FIELDS and name != "metadata"
            label = f"metadata.{name}" if nested else name
            found.append((label, reason, legacy, candidate))
    return found


def _record(item: Obligation) -> dict[str, Any]:
    """The whole record, so that a change to any of its fields shows in the report."""
    return {
        "obligation_id": item.obligation_id,
        "policy_id": item.policy_id,
        "producer_id": item.producer_id,
        "market": item.market,
        "rule_id": item.rule_id,
        "amount_cents": item.amount_cents,
        "currency": item.currency,
        "status": item.status,
        "metadata": item.metadata,
        **item.extra,
    }


def compare(
    legacy: Sequence[Obligation],
    candidate: Sequence[Obligation],
    catalog: Sequence[RuleKey],
    linked_cases: Any,
    critical_fields: Sequence[str] = (),
    input_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the ``parity_report.json`` document.

    ``critical_fields`` adds to ``DEFAULT_CRITICAL_FIELDS``. Each is a field name or
    a dotted path such as ``metadata.producer_id``. Naming a field that
    no record has blocks cutover, because the check asked for cannot be made.
    ``input_hashes`` holds the SHA-256 of each input file, under ``INPUT_HASHES``.
    """
    named = {
        name
        for item in (*legacy, *candidate)
        for name in _names([item.extra, item.metadata])
    }
    recognized = sorted(
        name
        for name in named
        if _words(name) & (_RELATIONSHIP_WORDS | _STRUCTURAL_WORDS)
    )
    critical = list(
        dict.fromkeys((*DEFAULT_CRITICAL_FIELDS, *recognized, *critical_fields))
    )
    cases, flagged_count, unreadable_count = _read_cases(linked_cases)
    duplicate_cases = sorted(
        case_id
        for case_id, count in Counter(case.case_id for case in cases).items()
        if count > 1
    )
    uncompared_cases, idle_cases = _uncompared_cases(cases, legacy)
    old_by_id: defaultdict[str, list[Obligation]] = defaultdict(list)
    new_by_id: defaultdict[str, list[Obligation]] = defaultdict(list)
    for item in legacy:
        old_by_id[item.obligation_id].append(item)
    for item in candidate:
        new_by_id[item.obligation_id].append(item)

    pairs: list[tuple[Obligation, Obligation]] = []
    missing: list[Obligation] = []
    extra: list[Obligation] = []
    for obligation_id in sorted(old_by_id.keys() | new_by_id.keys()):
        matched, old_left, new_left = _pair(
            old_by_id.get(obligation_id, []), new_by_id.get(obligation_id, [])
        )
        pairs.extend(matched)
        missing.extend(old_left)
        extra.extend(new_left)

    catalog_keys = set(catalog)
    rule_markets: defaultdict[str, set[str]] = defaultdict(set)
    for market, rule_id in catalog_keys:
        rule_markets[rule_id].add(market)

    def row_for(market: str | None, rule_id: str) -> RuleKey:
        """The catalog row evidence counts toward, or its own uncatalogued row."""
        market = market or ANY_MARKET
        if (market, rule_id) not in catalog_keys and (
            ANY_MARKET,
            rule_id,
        ) in catalog_keys:
            return ANY_MARKET, rule_id
        return market, rule_id

    evidence: defaultdict[RuleKey, _Evidence] = defaultdict(_Evidence)
    uncatalogued: set[RuleKey] = set()
    unlocated: set[str] = set()
    for item in legacy:
        evidence[row_for(item.market, item.rule_id)].legacy += 1
    for item in candidate:
        key = row_for(item.market, item.rule_id)
        if key not in catalog_keys:
            uncatalogued.add(key)
    for case_market, rule_id in _case_rules(cases):
        if case_market is not None:
            evidence[row_for(case_market, rule_id)].cases += 1
        elif len(rule_markets[rule_id]) == 1:
            evidence[next(iter(rule_markets[rule_id])), rule_id].cases += 1
        else:
            unlocated.add(rule_id)

    mismatches: list[dict[str, Any]] = []
    differences: list[dict[str, Any]] = []
    reasons_found: set[str] = set()
    metadata_differences = 0
    deltas: Counter[str] = Counter()
    other_differences: Counter[str] = Counter()
    for old, new in pairs:
        row = evidence[row_for(old.market, old.rule_id)]
        row.pairs += 1
        metadata_differences += old.metadata != new.metadata
        changed = [
            (name, reason, getattr(old, name), getattr(new, name))
            for name, reason in COMPARED_FIELDS
            if getattr(old, name) != getattr(new, name)
        ]
        changed += _critical_differences(old, new, critical)
        blocked = {name for name, *_ in changed}
        other_differences.update(
            name
            for name in old.extra.keys() | new.extra.keys()
            if name not in blocked
            and _canonical(old.extra.get(name)) != _canonical(new.extra.get(name))
        )
        if not changed:
            continue
        row.mismatches += 1
        reasons_found.update(reason for _, reason, *_ in changed)
        delta: int | None = None
        if old.amount_cents is not None and new.amount_cents is not None:
            deltas[str(old.currency)] -= old.amount_cents
            deltas[str(new.currency)] += new.amount_cents
            if old.currency == new.currency:
                delta = new.amount_cents - old.amount_cents
        mismatches.append(
            {
                "obligation_id": old.obligation_id,
                "market": old.market or ANY_MARKET,
                "rule_id": old.rule_id,
                "legacy_cents": old.amount_cents,
                "candidate_cents": new.amount_cents,
                # Null if there is no amount to subtract, or the currency changed.
                "delta_cents": delta,
                "reason": changed[0][1],
            }
        )
        differences.append(
            {
                "obligation_id": old.obligation_id,
                "currency": old.currency,
                "fields": {
                    name: {"legacy": before, "candidate": after}
                    for name, _, before, after in changed
                },
            }
        )

    uncatalogued |= evidence.keys() - catalog_keys
    coverage: list[dict[str, Any]] = []
    capture_counts: list[dict[str, Any]] = []
    for market, rule_id in sorted(catalog_keys | uncatalogued):
        found = evidence.get((market, rule_id), _Evidence())
        if found.mismatches:
            status = "mismatched"
        elif found.pairs:
            status = "tested"
        elif found.legacy or found.cases:
            status = "seen"
        else:
            status = "never_observed"
        coverage.append(
            {
                "market": market,
                "rule_id": rule_id,
                "status": status,
                "observed_count": found.legacy or found.cases,
                "mismatch_count": found.mismatches,
            }
        )
        capture_counts.append(
            {
                "market": market,
                "rule_id": rule_id,
                "legacy_obligations": found.legacy,
                "captured_cases": found.cases,
            }
        )

    duplicates = {
        name: sorted(key for key, items in groups.items() if len(items) > 1)
        for name, groups in (("legacy", old_by_id), ("candidate", new_by_id))
    }
    required = [
        row for row in coverage if (row["market"], row["rule_id"]) in catalog_keys
    ]
    statuses = Counter(row["status"] for row in required)
    records = [*legacy, *candidate]
    never_recorded = [
        name
        for name in dict.fromkeys(critical_fields)
        if not any(_recorded(item, name) for item in records)
    ]
    checks = (
        ("no_legacy_obligations", not legacy),
        ("empty_rule_catalog", not catalog_keys),
        ("empty_cases_list", not cases),
        ("duplicate_case_ids", bool(duplicate_cases)),
        ("uncompared_observed_cases", bool(uncompared_cases)),
        ("malformed_input_events_present", unreadable_count > 0),
        ("amount_mismatch_detected", "amount_mismatch" in reasons_found),
        ("currency_mismatch_detected", "currency_mismatch" in reasons_found),
        ("status_mismatch_detected", "status_mismatch" in reasons_found),
        (
            "attribute_mismatch_detected",
            bool(
                reasons_found
                - {
                    "amount_mismatch",
                    "currency_mismatch",
                    "status_mismatch",
                    "relationship_mismatch",
                    "structural_mismatch",
                }
            ),
        ),
        ("relationship_mismatch_detected", "relationship_mismatch" in reasons_found),
        ("structural_mismatch_detected", "structural_mismatch" in reasons_found),
        ("critical_field_never_recorded", bool(never_recorded)),
        ("missing_obligations_in_candidate", bool(missing)),
        ("extra_obligations_in_candidate", bool(extra)),
        ("duplicate_obligation_ids", any(duplicates.values())),
        ("unobserved_rules_present", statuses["never_observed"] > 0),
        ("untested_rules_present", statuses["seen"] > 0),
        (
            "uncatalogued_rules_present",
            bool(uncatalogued)
            or any(not rule_markets[rule_id] for rule_id in unlocated),
        ),
    )
    blocking = [reason for reason, failed in checks if failed]

    net: Counter[str] = Counter()
    for sign, items in ((-1, legacy), (1, candidate)):
        for item in items:
            if item.currency is not None and item.amount_cents is not None:
                net[item.currency] += sign * item.amount_cents
    return {
        "schema_version": SCHEMA_VERSION,
        "cutover_approved": not blocking,
        "blocking_reasons": blocking,
        "summary": {
            "total_obligations": len(pairs) + len(missing) + len(extra),
            "exact_matches": len(pairs) - len(mismatches),
            "mismatches": len(mismatches),
            "missing_in_candidate": len(missing),
            "extra_in_candidate": len(extra),
            # Amounts in different currencies have no sum.
            "total_delta_cents": sum(deltas.values()) if len(deltas) < 2 else None,
            "delta_by_currency": {key: deltas[key] for key in sorted(deltas)},
        },
        "coverage_map": coverage,
        "mismatches": mismatches,
        "details": {
            "input_hashes": {k: (input_hashes or {}).get(k) for k in INPUT_HASHES},
            # The candidate row behind each decision. A repeated ID names no single row.
            "compared_hashes": {
                new.obligation_id: new.sha256
                for _, new in pairs
                if new.sha256 is not None
                and len(old_by_id[new.obligation_id]) == 1
                and len(new_by_id[new.obligation_id]) == 1
            },
            "net_delta_cents_by_currency": {key: net[key] for key in sorted(net)},
            "field_differences": differences,
            "missing_in_candidate": [_record(item) for item in missing],
            "extra_in_candidate": [_record(item) for item in extra],
            "duplicate_obligation_ids": duplicates,
            "uncatalogued_rules": [
                {"market": market, "rule_id": rule_id}
                for market, rule_id in sorted(uncatalogued)
            ],
            "captured_rules_without_market": sorted(unlocated),
            "evidence_counts": capture_counts,
            "metadata_differences": metadata_differences,
            "critical_fields": critical,
            "critical_fields_never_recorded": never_recorded,
            "other_field_differences": dict(sorted(other_differences.items())),
            "legacy_records_without_field": {
                name: count
                for name in ("amount_cents", *OPTIONAL_FIELDS)
                if (count := sum(getattr(item, name) is None for item in legacy))
            },
            "flagged_ambiguous_events": flagged_count,
            "malformed_input_events": unreadable_count,
            "duplicate_case_ids": duplicate_cases,
            "uncompared_observed_cases": uncompared_cases,
            "cases_without_rules_or_records": idle_cases,
            "input_errors": [],
        },
    }


def rejected_input_report(
    problems: list[str], input_hashes: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """A blocked report for unreadable input, so an older approval can't linger."""
    report = compare([], [], [], {"cases": []}, input_hashes=input_hashes)
    report["blocking_reasons"] = ["invalid_input"]
    report["details"]["input_errors"] = problems
    return report


def _money(cents: int, currency: str | None = None, signed: bool = True) -> str:
    digits = _MINOR_DIGITS.get(currency or "", 2)
    whole, part = divmod(abs(cents), 10**digits)
    sign = "-" if cents < 0 else "+" if cents > 0 and signed else ""
    return f"{sign}{whole:,}" + (f".{part:0{digits}d}" if digits else "")


def _amount(record: dict[str, Any]) -> str:
    if record["amount_cents"] is None:
        return "no amount"
    money = _money(record["amount_cents"], record["currency"], signed=False)
    return f"{money} {record['currency']}"


def summarize(report: dict[str, Any], limit: int = 10) -> str:
    """Describe the report in plain text for a terminal."""
    summary = report["summary"]
    details = report["details"]
    lines = [
        "CUTOVER APPROVED" if report["cutover_approved"] else "CUTOVER BLOCKED",
        f"  Obligations compared: {summary['total_obligations']:,}",
        f"  Exact matches:        {summary['exact_matches']:,}",
        f"  Mismatches:           {summary['mismatches']:,}",
        f"  Missing in candidate: {summary['missing_in_candidate']:,}",
        f"  Extra in candidate:   {summary['extra_in_candidate']:,}",
    ]
    currencies = details["net_delta_cents_by_currency"]
    deltas = summary["delta_by_currency"]
    if len(deltas) > 1:
        for currency, cents in deltas.items():
            lines.append(
                f"  Delta on mismatches, {currency}: {_money(cents, currency)}"
            )
    elif len(currencies) == 1:
        total = _money(summary["total_delta_cents"], next(iter(currencies)))
        lines.append(f"  Delta on mismatches:  {total}")
    for currency, cents in currencies.items():
        lines.append(
            f"  Net delta, {currency}:       {_money(cents, currency)} (includes missing and extra)"
        )
    statuses = Counter(row["status"] for row in report["coverage_map"])
    lines.append(
        "  Rules:                "
        + ", ".join(
            f"{statuses[name]} {name.replace('_', ' ')}"
            for name in ("tested", "mismatched", "seen", "never_observed")
        )
    )
    if report["blocking_reasons"]:
        lines.append("Blocked by: " + ", ".join(report["blocking_reasons"]))

    def section(title: str, rows: list[str]) -> None:
        if rows:
            lines.append(f"{title}:")
            lines.extend(f"  {row}" for row in rows[:limit])
            if len(rows) > limit:
                lines.append(f"  and {len(rows) - limit} more in the report")

    def describe(row: dict[str, Any], difference: dict[str, Any]) -> str:
        parts = [row["obligation_id"], f"{row['market']}/{row['rule_id']}"]
        if row["delta_cents"] is not None:
            parts.append(_money(row["delta_cents"], difference["currency"]))
        critical = [n for n in difference["fields"] if n not in STANDARD_FIELDS]
        parts.append(row["reason"] + (f" ({', '.join(critical)})" if critical else ""))
        return "  ".join(parts)

    section(
        "Mismatches",
        [
            describe(row, difference)
            for row, difference in zip(
                report["mismatches"], details["field_differences"]
            )
        ],
    )
    for key, title in (
        ("missing_in_candidate", "Missing in candidate"),
        ("extra_in_candidate", "Extra in candidate"),
    ):
        section(
            title,
            [
                f"{row['obligation_id']}  "
                f"{row['market'] or ANY_MARKET}/{row['rule_id']}  "
                f"{_amount(row)}"
                for row in details[key]
            ],
        )
    section(
        "Rules without a comparison",
        [
            f"{row['market']}/{row['rule_id']}  {row['status']}"
            for row in report["coverage_map"]
            if row["status"] in ("seen", "never_observed")
        ],
    )
    section(
        "Rules missing from the catalog",
        [f"{row['market']}/{row['rule_id']}" for row in details["uncatalogued_rules"]],
    )
    section(
        "Observed cases without a comparison",
        [
            f"{row['case_id']}  {', '.join(row['rule_ids']) or 'an amount'}"
            for row in details["uncompared_observed_cases"]
        ],
    )
    section("Repeated case IDs", details["duplicate_case_ids"])
    if details["malformed_input_events"]:
        lines.append(
            f"{details['malformed_input_events']} captured events could not be read. "
            "Correct the capture file and link it again."
        )
    if details["cases_without_rules_or_records"]:
        lines.append(
            f"Note: {details['cases_without_rules_or_records']} cases show no rule and no "
            "amount, and have no legacy record. They were not compared."
        )
    if details["flagged_ambiguous_events"]:
        lines.append(
            f"Note: {details['flagged_ambiguous_events']} captured events are not linked "
            "to a case and need review. They do not count as rule evidence."
        )
    if details["metadata_differences"]:
        lines.append(
            f"Note: metadata differs on {details['metadata_differences']} obligations. "
            "Metadata is not part of the decision."
        )
    if details["critical_fields_never_recorded"]:
        lines.append(
            "Critical fields that no record has: "
            + ", ".join(details["critical_fields_never_recorded"])
        )
    if details["other_field_differences"]:
        lines.append(
            "Note: these other fields differ and are not part of the decision: "
            + ", ".join(
                f"{name} ({count})"
                for name, count in details["other_field_differences"].items()
            )
            + ". Name one with --critical-field to block on it."
        )
    if details["legacy_records_without_field"]:
        lines.append(
            "Note: legacy records without a field: "
            + ", ".join(
                f"{name} ({count})"
                for name, count in details["legacy_records_without_field"].items()
            )
            + ". A field missing from both records is not a difference."
        )
    section("Input errors", details["input_errors"])
    return "\n".join(lines)
