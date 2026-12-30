"""Generate the Meridian Specialty MGA dataset. The same seed always gives the same bytes.

Usage: python -m insurance_mga_legacy.generate [--seed N] [--out DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

if not __package__:  # Allow "python generate.py" as well as "python -m".
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from insurance_mga_legacy.engine import (
    BPS,
    CA_CLAWBACK_DAYS,
    MARKETS,
    Hierarchy,
    Obligation,
    Party,
    PolicyTransaction,
    Settlement,
    TransactionType,
    UplineLink,
    apply_bps,
    format_cents,
    rule_catalog,
    settle,
)

DEFAULT_SEED = 20261227
DEFAULT_OUT = Path(__file__).resolve().parent / "data"
CASE_COUNT = 1000
APP_NAME = "MeridianLegacyCommission"
GENERATED_AT = "2026-12-27T15:00:00Z"
FIRST_DAY = date(2026, 7, 1)
LAST_DAY = date(2026, 12, 10)
LINKS_START = date(2024, 1, 1)
TRANSFER_DAY = date(2026, 10, 1)
MGA_ID = "PRD-001"

INTAKE = "intake_clerk"
HIERARCHY = "hierarchy_admin"
COMMISSION = "commission_specialist"
RECONCILIATION = "reconciliation_analyst"
FINANCE = "finance_reviewer"
ROLES = (INTAKE, HIERARCHY, COMMISSION, RECONCILIATION, FINANCE)
DEVICE_CODES = {
    INTAKE: "int",
    HIERARCHY: "hier",
    COMMISSION: "com",
    RECONCILIATION: "rec",
    FINANCE: "fin",
}

# Cases per market and scenario. Unbound and held cases pay nothing, and cases
# with overrides or shared commission pay several parties. The counts are chosen
# so that 1,000 cases give exactly 1,000 obligations with any seed.
CASE_PLAN: dict[str, dict[str, int]] = {
    "TX": {"direct": 60, "agency": 30, "master": 12, "capped": 3, "split_upline": 6,
           "surplus": 20, "renewal": 45, "cancel": 11, "nsf": 4, "bad_link": 9, "unbound": 60},
    "CA": {"direct": 66, "agency": 24, "master": 10, "capped": 3, "split_upline": 5,
           "renewal": 42, "cancel": 10, "nsf": 3, "bad_link": 8, "unbound": 49},
    "NY": {"direct": 40, "agency": 12, "master": 6, "capped": 2, "split_upline": 3,
           "shared": 24, "renewal": 28, "cancel": 6, "nsf": 3, "bad_link": 7, "unbound": 49},
    "FL": {"direct": 34, "agency": 20, "master": 9, "capped": 3, "split_upline": 5,
           "storm": 36, "renewal": 30, "cancel": 9, "nsf": 3, "bad_link": 7, "unbound": 44},
    "IL": {"direct": 36, "agency": 14, "master": 6, "capped": 2, "split_upline": 4,
           "renewal": 32, "cancel": 7, "nsf": 3, "bad_link": 5, "unbound": 31},
}  # fmt: skip

BAD_LINK_PRODUCERS = ("PRD-191", "PRD-192", "PRD-193")
FIRST_NAMES = (
    "Alma",
    "Boris",
    "Celia",
    "Dmitri",
    "Elena",
    "Farid",
    "Greta",
    "Hugo",
    "Iris",
    "Jonas",
)
LAST_NAMES = ("Archer", "Bellamy", "Castillo", "Dunmore", "Eastman", "Fairley")
AGENCY_NAMES = (
    "Bluebonnet Risk Agency", "Pecos Insurance Services", "Harborline Agency",
    "Three Rivers Agency", "Lakeshore Brokerage", "Sunrise Coverage Group",
    "Hudson Valley Agents", "Prairie State Agency",
)  # fmt: skip


@dataclass
class Case:
    txn: PolicyTransaction
    scenario: str
    settlement: Settlement
    events: list[dict[str, Any]] = field(default_factory=list)  # In the order the work happened.


@dataclass(frozen=True)
class Dataset:
    seed: int
    hierarchy: Hierarchy
    cases: tuple[Case, ...]
    events: list[dict[str, Any]]
    legacy: list[dict[str, Any]]
    candidate_with_bug: list[dict[str, Any]]
    candidate_exact: list[dict[str, Any]]
    ground_truth: dict[str, Any]
    catalog: dict[str, Any]


def producer_pool(market: str, shape: str) -> tuple[str, ...]:
    """Producers of one market whose upline has the given shape."""
    first = 101 + 12 * MARKETS.index(market)
    start, stop = {"direct": (0, 4), "agency": (4, 7), "master": (7, 10), "split": (10, 12)}[shape]
    return tuple(f"PRD-{first + i}" for i in range(start, stop))


def build_hierarchy() -> Hierarchy:
    """The fixed roster, including three producers with broken sponsor links."""
    parties = [
        Party(MGA_ID, "Meridian Specialty MGA", "mga"),
        Party("PRD-010", "Summit Master Agency", "master_agency"),
        Party("PRD-011", "Coastal Master Agency", "master_agency"),
        Party("PRD-020", "Redwood Legacy Agency", "agency", terminated_on=date(2026, 6, 30)),
    ]
    links = [UplineLink(child, MGA_ID, LINKS_START) for child in ("PRD-010", "PRD-011", "PRD-020")]
    for i, name in enumerate(AGENCY_NAMES):
        agency = f"PRD-{12 + i:03d}"
        parties.append(Party(agency, name, "agency"))
        sponsor = ("PRD-010", "PRD-010", "PRD-011", "PRD-011")[i] if i < 4 else MGA_ID
        links.append(UplineLink(agency, sponsor, LINKS_START))

    def add_producer(producer_id: str) -> None:
        i = int(producer_id[-3:]) - 101
        name = f"{FIRST_NAMES[i % 10]} {LAST_NAMES[i // 10 % 6]}"
        parties.append(Party(producer_id, name, "producer"))

    for m, market in enumerate(MARKETS):
        for shape in ("direct", "agency", "master", "split"):
            for i, producer in enumerate(producer_pool(market, shape)):
                add_producer(producer)
                if shape == "direct":
                    links.append(UplineLink(producer, MGA_ID, LINKS_START))
                elif shape == "master":
                    links.append(UplineLink(producer, f"PRD-{12 + (m + i) % 4:03d}", LINKS_START))
                elif shape == "split":
                    links.append(UplineLink(producer, "PRD-016", LINKS_START, share_bps=6000))
                    links.append(UplineLink(producer, "PRD-018", LINKS_START, share_bps=4000))
                elif i == 2:  # This producer changes agency partway through the period.
                    links.append(UplineLink(producer, "PRD-016", LINKS_START, TRANSFER_DAY))
                    links.append(UplineLink(producer, "PRD-017", TRANSFER_DAY))
                else:
                    links.append(UplineLink(producer, f"PRD-{16 + (m + i) % 4:03d}", LINKS_START))

    missing, terminated, lapsed = BAD_LINK_PRODUCERS
    for producer in BAD_LINK_PRODUCERS:
        add_producer(producer)
    links.append(UplineLink(missing, "PRD-099", LINKS_START))
    links.append(UplineLink(terminated, "PRD-020", LINKS_START))
    links.append(UplineLink(lapsed, "PRD-016", LINKS_START, date(2026, 6, 30)))
    return Hierarchy(parties, links)


def _transaction(
    rng: random.Random, policy_id: str, market: str, scenario: str
) -> PolicyTransaction:
    shape = {
        "agency": "agency", "capped": "agency", "master": "master", "split_upline": "split",
    }.get(scenario, "direct")  # fmt: skip
    pool = BAD_LINK_PRODUCERS if scenario == "bad_link" else producer_pool(market, shape)
    day = FIRST_DAY + timedelta(days=rng.randrange((LAST_DAY - FIRST_DAY).days + 1))
    premium = (
        rng.randrange(8_000_000, 18_000_001)
        if scenario == "capped"
        else rng.randrange(60_000, 2_400_001)
    )
    kind = {
        "renewal": TransactionType.RENEWAL,
        "cancel": TransactionType.CANCELLATION,
        "nsf": TransactionType.NSF_REVERSAL,
    }.get(scenario, TransactionType.NEW_BUSINESS)
    effective = day
    if kind is TransactionType.CANCELLATION:
        # No CA cancellation falls inside the clawback window, so the captured
        # work never exercises R_CA_CLAWBACK_90D.
        earliest = CA_CLAWBACK_DAYS + 1 if market == "CA" else 10
        effective = day - timedelta(days=rng.randint(earliest, 300))
    elif kind is TransactionType.NSF_REVERSAL:
        effective = day - timedelta(days=rng.randint(5, 30))
    producer = rng.choice(pool)
    co_producer = None
    if scenario == "shared":
        co_producer = rng.choice([p for p in pool if p != producer])
    return PolicyTransaction(
        policy_id=policy_id,
        producer_id=producer,
        market=market,
        transaction_type=kind,
        gross_premium_cents=premium,
        effective_date=effective,
        transaction_date=day,
        line="surplus_lines" if scenario == "surplus" else "standard",
        storm_surcharge_cents=premium * rng.randint(4, 15) // 100 if scenario == "storm" else 0,
        renewal_year=rng.randint(1, 9) if scenario == "renewal" else 0,
        co_producer_id=co_producer,
        lead_share_bps=rng.choice((5000, 6000, 7000)) if scenario == "shared" else BPS,
        bound=scenario != "unbound",
    )


def _intake_details(txn: PolicyTransaction) -> dict[str, Any]:
    """What the clerk also types at intake. A field that does not apply is left blank (None)."""
    new_business = txn.transaction_type is TransactionType.NEW_BUSINESS
    shared = txn.co_producer_id is not None
    line = "surplus" if txn.line == "surplus_lines" else "standard"
    cancelled = txn.transaction_type is TransactionType.CANCELLATION
    return {
        "line_type": line if txn.market == "TX" else None,
        "storm_surcharge_cents": (
            txn.storm_surcharge_cents if txn.market == "FL" and new_business else None
        ),
        "renewal_year": txn.renewal_year or None,
        "co_producer_id": txn.co_producer_id,
        "lead_share_bps": txn.lead_share_bps if shared else None,
        "cancellation_date": txn.transaction_date.isoformat() if cancelled else None,
    }


def _steps(case: Case) -> list[tuple[str, str, dict[str, Any], str]]:
    """The scripted screen work for a case: (role, action, fields, producer on screen)."""
    txn, result = case.txn, case.settlement
    writer = txn.producer_id
    base: dict[str, Any] = {
        "state": txn.market,
        "gross_premium": format_cents(txn.gross_premium_cents),
        "commission_amount": None,
        "override_producer_id": None,
        "override_amount": None,
        "rule_id": None,
        "transaction_type": txn.transaction_type.value,
        "effective_date": txn.effective_date.isoformat(),
    }
    steps = [(INTAKE, "enter_transaction", {**base, **_intake_details(txn)}, writer)]
    if result.status == "not_bound":
        return [*steps, (INTAKE, "close_not_taken", base, writer)]
    if result.status == "held":
        flagged = {**base, "exception_code": result.exception_code}
        return [
            *steps,
            (HIERARCHY, "flag_sponsor_link", flagged, writer),
            (COMMISSION, "hold_payout", flagged, writer),
        ]
    if txn.transaction_type is TransactionType.NEW_BUSINESS:
        steps.append((HIERARCHY, "verify_upline", base, writer))
    overrides = [o for o in result.obligations if o.rule_id.startswith("R_OVERRIDE_")]
    payouts = [o for o in result.obligations if o not in overrides]
    for payout in payouts:
        fields = {
            **base,
            "commission_amount": format_cents(payout.amount_cents),
            "rule_id": payout.rule_id,
        }
        if overrides and payout.producer_id == writer:
            fields["override_producer_id"] = overrides[0].producer_id
            fields["override_amount"] = format_cents(overrides[0].amount_cents)
        steps.append((COMMISSION, "submit_payout", fields, payout.producer_id))
    for override in overrides:
        fields = {
            **base,
            "override_producer_id": override.producer_id,
            "override_amount": format_cents(override.amount_cents),
            "rule_id": override.rule_id,
        }
        steps.append((COMMISSION, "post_override", fields, writer))
    steps.append((RECONCILIATION, "reconcile_batch_line", base, writer))
    steps.append((FINANCE, "approve_payout", base, writer))
    return steps


def _next_work_time(moment: datetime) -> datetime:
    """Move a time into the working day, 13:00 to 22:00 UTC on weekdays."""
    if moment.hour >= 22:
        moment = datetime.combine(moment.date() + timedelta(days=1), time(13, moment.minute))
    elif moment.hour < 13:
        moment = moment.replace(hour=13)
    while moment.weekday() >= 5:
        moment += timedelta(days=1)
    return moment


def _record_events(rng: random.Random, case: Case, number: int) -> None:
    txn = case.txn
    moment = datetime.combine(txn.transaction_date, time(13)) + timedelta(
        seconds=rng.randrange(8 * 3600)
    )
    operators = {role: rng.randint(1, 2) for role in ROLES}
    for role, action, fields, producer in _steps(case):
        moment = _next_work_time(moment)
        operator = operators[role]
        user = hashlib.sha256(f"meridian-synthetic:{role}:{operator}".encode()).hexdigest()
        money_screen = action in ("submit_payout", "post_override", "approve_payout")
        case.events.append(
            {
                "event_id": "",
                "device_id": f"vdi-{DEVICE_CODES[role]}-{operator:02d}",
                "role": role,
                "user_hash": f"u_{user[:4]}",
                "app_name": APP_NAME,
                "session_id": (f"sess_{moment:%Y%m%d}_{2 * ROLES.index(role) + operator:02d}"),
                "timestamp": f"{moment:%Y-%m-%dT%H:%M:%SZ}",
                "action_type": action,
                "identifiers": {
                    "policy_id": txn.policy_id,
                    "producer_id": producer,
                    "batch_id": f"BAT-{txn.period}",
                    "case_ref": f"WRK-{number:05d}" if number % 3 == 0 else None,
                },
                "fields": dict(fields),
                "screenshot_ref": "",
                "masked_fields": ["bank_account", "tax_id"] if money_screen else [],
            }
        )
        moment += timedelta(seconds=rng.randint(45, 6 * 3600))


def _shift(timestamp: str, delta: timedelta) -> str:
    moment = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ") + delta
    return f"{moment:%Y-%m-%dT%H:%M:%SZ}"


def _add_noise(rng: random.Random, cases: Iterable[Case]) -> list[tuple[str, dict[str, Any]]]:
    """Damage at most one event per case, never the first, and return what was done."""
    noise: list[tuple[str, dict[str, Any]]] = []
    for case in cases:
        if len(case.events) < 3 or rng.random() >= 0.3:
            continue
        i = rng.randrange(1, len(case.events))
        event = case.events[i]
        kind = rng.choices(
            ("missing_policy_id", "missing_all_ids", "timestamp_collision", "clock_skew"),
            weights=(6, 1, 2, 2),
        )[0]
        if kind == "missing_policy_id":
            event["identifiers"]["policy_id"] = None
        elif kind == "missing_all_ids":
            event["identifiers"] = dict.fromkeys(event["identifiers"])
        elif kind == "timestamp_collision":
            event["timestamp"] = case.events[i - 1]["timestamp"]
        else:
            # A slow clock puts this step before the one that led to it.
            slow_by = timedelta(minutes=rng.randint(1, 15))
            event["timestamp"] = _shift(case.events[i - 1]["timestamp"], -slow_by)
        noise.append((kind, event))
    return noise


def _number_events(cases: Iterable[Case]) -> list[dict[str, Any]]:
    """Sort by recorded time and assign IDs. IDs do not reveal the true order of work."""
    events = [event for case in cases for event in case.events]
    events.sort(
        key=lambda e: (e["timestamp"], e["device_id"], e["action_type"], json.dumps(e["fields"]))
    )
    for number, event in enumerate(events, start=1):
        event["event_id"] = f"evt_{number:05d}"
        event["screenshot_ref"] = f"frames/{event['session_id']}/{event['event_id']}.png"
    return events


def _shared_id_keys(event: dict[str, Any]) -> set[tuple[str, ...]]:
    """Keys that tie an event to a case when its policy_id is missing."""
    ids = event["identifiers"]
    keys: set[tuple[str, ...]] = set()
    if ids["case_ref"]:
        keys.add(("case_ref", ids["case_ref"]))
    elif ids["producer_id"]:
        keys.add(("producer_batch", ids["producer_id"], ids["batch_id"]))
    return keys


def _case_truth(case: Case, needs_review: bool) -> dict[str, Any]:
    policy_id = case.txn.policy_id
    roles = [event["role"] for event in case.events]
    exceptions = []
    if case.settlement.exception_code:
        exceptions.append(
            {
                "type": case.settlement.exception_code,
                "event_id": case.events[1]["event_id"],
                "detail": case.settlement.exception_detail,
            }
        )
    rules = (event["fields"]["rule_id"] for event in case.events)
    return {
        "case_id": f"CASE-{policy_id}",
        "primary_key": policy_id,
        "confidence": 1.0,
        "needs_human_review": needs_review,
        "roles_involved": list(dict.fromkeys(roles)),
        "handoffs": [
            {
                "from_role": before,
                "to_role": after,
                "shared_key": "policy_id",
                "key_value": policy_id,
            }
            for before, after in pairwise(roles)
            if before != after
        ],
        "events": [event["event_id"] for event in case.events],
        "observed_rules": list(dict.fromkeys(rule for rule in rules if rule)),
        "exceptions": exceptions,
        "market": case.txn.market,
        "scenario": case.scenario,
        "settlement_status": case.settlement.status,
        "obligation_ids": [o.obligation_id for o in case.settlement.obligations],
    }


def _ground_truth(
    seed: int, cases: tuple[Case, ...], noise: list[tuple[str, dict[str, Any]]]
) -> dict[str, Any]:
    owner = {event["event_id"]: case for case in cases for event in case.events}
    index: defaultdict[tuple[str, ...], set[str]] = defaultdict(set)
    for case in cases:
        for event in case.events:
            ids = event["identifiers"]
            if ids["policy_id"] is None:
                continue
            case_id = f"CASE-{case.txn.policy_id}"
            index["producer_batch", ids["producer_id"], ids["batch_id"]].add(case_id)
            if ids["case_ref"]:
                index["case_ref", ids["case_ref"]].add(case_id)

    noise_events, ambiguous = [], []
    for kind, event in sorted(noise, key=lambda item: str(item[1]["event_id"])):
        event_id = event["event_id"]
        noise_events.append(
            {
                "event_id": event_id,
                "kind": kind,
                "case_id": f"CASE-{owner[event_id].txn.policy_id}",
            }
        )
        if event["identifiers"]["policy_id"] is not None:
            continue
        matches = sorted({c for key in _shared_id_keys(event) for c in index[key]})
        if len(matches) != 1:
            reason = "several_possible_cases" if matches else "no_shared_identifier"
            ambiguous.append(
                {"event_id": event_id, "reason": reason, "candidate_case_ids": matches}
            )
    unclear = {owner[item["event_id"]].txn.policy_id for item in ambiguous}
    return {
        "schema_version": "1.0",
        "generated_at": GENERATED_AT,
        "seed": seed,
        "cases": [_case_truth(case, case.txn.policy_id in unclear) for case in cases],
        "flagged_ambiguous_events": ambiguous,
        "noise_events": noise_events,
    }


def _plant_faults(
    legacy: list[dict[str, Any]], transactions: dict[str, PolicyTransaction]
) -> list[dict[str, Any]]:
    """Copy the legacy rows, truncate one NY lead share, and leave out one TX row."""
    rows: list[dict[str, Any]] = json.loads(json.dumps(legacy))
    for row in rows:
        txn = transactions[row["policy_id"]]
        if row["rule_id"] != "R_NY_SPLIT_CAP" or row["producer_id"] != txn.producer_id:
            continue
        total = apply_bps(txn.gross_premium_cents, 1000)
        truncated = total * txn.lead_share_bps // BPS
        if row["amount_cents"] == truncated + 1:
            row["amount_cents"] = truncated
            break
    else:
        raise ValueError("This seed has no NY shared commission that rounds up; use another seed")
    omitted = next(row for row in rows if row["rule_id"] == "R_TX_STD_12")
    return [row for row in rows if row is not omitted]


def build_dataset(seed: int = DEFAULT_SEED) -> Dataset:
    rng = random.Random(seed)
    hierarchy = build_hierarchy()
    plan = [
        (market, scenario)
        for market, scenarios in CASE_PLAN.items()
        for scenario, count in scenarios.items()
        for _ in range(count)
    ]
    rng.shuffle(plan)
    built: list[Case] = []
    for number, (market, scenario) in enumerate(plan, start=1):
        txn = _transaction(rng, f"POL-2026-{number:05d}", market, scenario)
        case = Case(txn, scenario, settle(txn, hierarchy))
        _record_events(rng, case, number)
        built.append(case)
    cases = tuple(built)
    noise = _add_noise(rng, cases)
    events = _number_events(cases)
    obligations: list[Obligation] = [o for case in cases for o in case.settlement.obligations]
    legacy = [o.to_dict() for o in sorted(obligations, key=lambda o: o.obligation_id)]
    return Dataset(
        seed=seed,
        hierarchy=hierarchy,
        cases=cases,
        events=events,
        legacy=legacy,
        candidate_with_bug=_plant_faults(legacy, {c.txn.policy_id: c.txn for c in cases}),
        candidate_exact=[dict(row) for row in legacy],
        ground_truth=_ground_truth(seed, cases, noise),
        catalog=rule_catalog(),
    )


def write_dataset(dataset: Dataset, out: Path) -> list[Path]:
    """Write the six data files and return their paths."""
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, rows in (
        ("capture_events.jsonl", dataset.events),
        ("legacy_outputs.jsonl", dataset.legacy),
        ("candidate_with_bug.jsonl", dataset.candidate_with_bug),
        ("candidate_exact.jsonl", dataset.candidate_exact),
    ):
        text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        written.append(out / name)
    for name, document in (
        ("ground_truth_cases.json", dataset.ground_truth),
        ("rule_catalog.json", dataset.catalog),
    ):
        text = json.dumps(document, indent=1) + "\n"
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        written.append(out / name)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the Meridian Specialty MGA dataset.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    dataset = build_dataset(args.seed)
    for path in write_dataset(dataset, args.out):
        print(path)
    print(
        f"{len(dataset.cases)} cases, {len(dataset.events)} events, "
        f"{len(dataset.legacy)} obligations (seed {dataset.seed})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
