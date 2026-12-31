"""Tests for the rules, the generated dataset and the local web app.

Expected amounts are worked out by hand, not taken from the engine.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from insurance_mga_legacy.engine import (
    MARKETS,
    RULES,
    Hierarchy,
    Party,
    PolicyTransaction,
    SponsorLinkError,
    TransactionType,
    UplineLink,
    allocate,
    apply_bps,
    format_cents,
    settle,
)
from insurance_mga_legacy.generate import (
    DEFAULT_OUT,
    ROLES,
    Dataset,
    build_dataset,
    build_hierarchy,
    main,
    write_dataset,
)
from insurance_mga_legacy.mock_legacy_app import CLAWBACK_DEMO, make_server

CLAWBACK = "R_CA_CLAWBACK_90D"
DAY = date(2026, 9, 1)
START = date(2024, 1, 1)
NEW, RENEWAL, CANCEL, NSF = TransactionType


@pytest.fixture(scope="module")
def dataset() -> Dataset:
    return build_dataset()


@pytest.fixture(scope="module")
def roster() -> Hierarchy:
    """MGA > master M > agency A > producer P; D is direct; S splits between A and B."""
    levels = {"MGA": "mga", "M": "master_agency", "A": "agency", "B": "agency"}
    parties = [
        Party(x, x, levels.get(x, "producer")) for x in ("MGA", "M", "A", "B", "P", "D", "S")
    ]
    links = [
        UplineLink("M", "MGA", START),
        UplineLink("A", "M", START),
        UplineLink("B", "MGA", START),
        UplineLink("P", "A", START),
        UplineLink("D", "MGA", START),
        UplineLink("S", "A", START, share_bps=6000),
        UplineLink("S", "B", START, share_bps=4000),
    ]
    return Hierarchy(parties, links)


def txn(market: str, premium: int, kind: TransactionType = NEW, **kw: Any) -> PolicyTransaction:
    values: dict[str, Any] = {
        "policy_id": "POL-1", "producer_id": "D", "market": market, "transaction_type": kind,
        "gross_premium_cents": premium, "effective_date": DAY, "transaction_date": DAY,
    }  # fmt: skip
    return PolicyTransaction(**{**values, **kw})


def amounts(transaction: PolicyTransaction, hierarchy: Hierarchy) -> list[tuple[str, str, int]]:
    result = settle(transaction, hierarchy)
    assert result.status == "payable"
    return [(o.producer_id, o.rule_id, o.amount_cents) for o in result.obligations]


# Rules ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("transaction", "rule_id", "cents"),
    [
        (txn("TX", 420_000), "R_TX_STD_12", 50_400),
        (txn("TX", 420_000, line="surplus_lines"), "R_TX_SURPLUS_08", 33_600),
        (txn("CA", 100_050), "R_CA_STD_11", 11_006),  # 11,005.5 rounds up.
        (txn("NY", 123_454), "R_NY_STD_10", 12_345),  # 12,345.4 rounds down.
        (txn("FL", 200_000), "R_FL_STD_10", 20_000),
        # 10% of 1,800.00 plus 2% of 200.00.
        (txn("FL", 200_000, storm_surcharge_cents=20_000), "R_FL_STORM_SURCHARGE", 18_400),
        (txn("IL", 300_000), "R_IL_STD_11", 33_000),
        (txn("IL", 100_000, RENEWAL, renewal_year=2), "R_IL_RENEWAL_TIER", 5_000),
        (txn("IL", 100_000, RENEWAL, renewal_year=3), "R_IL_RENEWAL_TIER", 7_000),
        (txn("IL", 100_000, RENEWAL, renewal_year=5), "R_IL_RENEWAL_TIER", 7_000),
        (txn("IL", 100_000, RENEWAL, renewal_year=6), "R_IL_RENEWAL_TIER", 8_000),
        (txn("TX", 100_000, RENEWAL, renewal_year=6), "R_RENEWAL_06", 6_000),
        (txn("TX", 420_000, NSF), "R_REVERSAL_NSF", -50_400),
        # 73 of 365 days used, so 80% of 504.00 is recovered.
        (
            txn("TX", 420_000, CANCEL, transaction_date=date(2026, 11, 13)),
            "R_CANCEL_PRORATA",
            -40_320,
        ),
        # Day 90 recovers all of 550.00; day 91 recovers 274/365 of it (412.88).
        (txn("CA", 500_000, CANCEL, transaction_date=date(2026, 11, 30)), CLAWBACK, -55_000),
        (
            txn("CA", 500_000, CANCEL, transaction_date=date(2026, 12, 1)),
            "R_CANCEL_PRORATA",
            -41_288,
        ),
    ],
)
def test_single_payee_rules(
    transaction: PolicyTransaction, rule_id: str, cents: int, roster: Hierarchy
) -> None:
    assert amounts(transaction, roster) == [("D", rule_id, cents)]


def test_ny_split_rounds_the_lead_share_and_caps_each_share(roster: Hierarchy) -> None:
    shared: dict[str, Any] = {"producer_id": "D", "co_producer_id": "P"}
    # 10% of 1,234.50 is 123.45. Half is 61.725: the lead gets 61.73, the other 61.72.
    assert amounts(txn("NY", 123_450, lead_share_bps=5000, **shared), roster) == [
        ("D", "R_NY_SPLIT_CAP", 6_173),
        ("P", "R_NY_SPLIT_CAP", 6_172),
    ]
    # 60/40 of 1,200.00 is 720.00 and 480.00. Only the lead share passes 625.00.
    assert amounts(txn("NY", 1_200_000, lead_share_bps=6000, **shared), roster) == [
        ("D", "R_NY_SPLIT_CAP", 62_500),
        ("P", "R_NY_SPLIT_CAP", 48_000),
    ]


def test_overrides_follow_the_upline(roster: Hierarchy) -> None:
    assert amounts(txn("TX", 420_000, producer_id="P"), roster) == [
        ("P", "R_TX_STD_12", 50_400),
        ("A", "R_OVERRIDE_L1_02", 8_400),
        ("M", "R_OVERRIDE_L2_01", 4_200),
    ]


def test_override_cap_applies_only_above_the_limit(roster: Hierarchy) -> None:
    at_cap = amounts(txn("TX", 7_500_000, producer_id="P"), roster)
    over_cap = amounts(txn("TX", 7_500_100, producer_id="P"), roster)
    assert at_cap[1] == ("A", "R_OVERRIDE_L1_02", 150_000)
    assert over_cap[1] == ("A", "R_OVERRIDE_L1_CAP", 150_000)


def test_split_override_pays_every_cent(roster: Hierarchy) -> None:
    # 2% of 1,000.50 is 20.01. 60/40 is 12.006 and 8.004, so the parts are 12.01 and 8.00.
    assert amounts(txn("TX", 100_050, producer_id="S"), roster)[1:3] == [
        ("A", "R_OVERRIDE_SPLIT", 1_201),
        ("B", "R_OVERRIDE_SPLIT", 800),
    ]


def test_upline_uses_the_policy_effective_date() -> None:
    hierarchy = build_hierarchy()  # PRD-107 moves from PRD-016 to PRD-017 on 1 October.
    before = txn("TX", 100_000, producer_id="PRD-107", effective_date=date(2026, 9, 30))
    after = txn("TX", 100_000, producer_id="PRD-107", effective_date=date(2026, 10, 1))
    assert amounts(before, hierarchy)[1][0] == "PRD-016"
    assert amounts(after, hierarchy)[1][0] == "PRD-017"


@pytest.mark.parametrize(
    ("producer", "message"),
    [
        ("PRD-191", "not on file"),
        ("PRD-192", "terminated"),
        ("PRD-193", "no active sponsor"),
        ("PRD-999", "not on file"),
    ],
)
def test_bad_sponsor_link_holds_the_payout(producer: str, message: str) -> None:
    result = settle(txn("TX", 100_000, producer_id=producer), build_hierarchy())
    assert (result.status, result.obligations) == ("held", ())
    assert result.exception_code == "BAD_SPONSOR_LINK"
    assert message in str(result.exception_detail)


def test_sponsor_loops_and_incomplete_shares_are_refused() -> None:
    parties = [Party("A", "A", "agency"), Party("B", "B", "agency"), Party("MGA", "MGA", "mga")]
    loop = Hierarchy(parties, [UplineLink("A", "B", START), UplineLink("B", "A", START)])
    with pytest.raises(SponsorLinkError, match="loop"):
        loop.validate("A", DAY)
    partial = Hierarchy(parties, [UplineLink("A", "MGA", START, share_bps=6000)])
    with pytest.raises(SponsorLinkError, match="100%"):
        partial.validate("A", DAY)


def test_money_helpers() -> None:
    assert [apply_bps(1, 4999), apply_bps(1, 5000)] == [0, 1]
    assert allocate(100, (3334, 3333, 3333)) == (34, 33, 33)
    assert allocate(1, (4000, 6000)) == (0, 1)
    assert [format_cents(c) for c in (0, 5, -5, -123_450)] == ["0.00", "0.05", "-0.05", "-1234.50"]


@pytest.mark.parametrize(
    "bad",
    [
        {"market": "WA"},
        {"premium": 0},
        {"storm_surcharge_cents": 5},
        {"co_producer_id": "P", "lead_share_bps": 5000},
        {"kind": RENEWAL},
        {"kind": CANCEL, "transaction_date": date(2026, 8, 1)},
    ],
)
def test_invalid_transactions_are_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        txn(**{"market": "TX", "premium": 100_000, **bad})


# Dataset -------------------------------------------------------------------


def test_generation_is_deterministic(dataset: Dataset, tmp_path: Path) -> None:
    first = write_dataset(dataset, tmp_path / "a")
    assert main(["--out", str(tmp_path / "b")]) == 0
    assert len(first) == 6
    for path in first:
        assert path.read_bytes() == (tmp_path / "b" / path.name).read_bytes()
        if path.name != "ground_truth_cases.json":  # Generated, not committed.
            assert path.read_bytes() == (DEFAULT_OUT / path.name).read_bytes(), "data/ is stale"


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_other_seeds_keep_the_same_guarantees(seed: int, dataset: Dataset) -> None:
    other = build_dataset(seed)
    assert other.legacy != dataset.legacy
    assert (len(other.cases), len(other.legacy)) == (1000, 1000)
    assert {(r["market"], r["rule_id"]) for r in other.legacy} == {
        (r["market"], r["rule_id"]) for r in other.catalog["rules"]
    } - {("CA", CLAWBACK)}


def test_case_and_obligation_counts(dataset: Dataset) -> None:
    assert len(dataset.ground_truth["cases"]) == 1000
    assert len(dataset.legacy) == 1000
    assert len({row["obligation_id"] for row in dataset.legacy}) == 1000
    assert {event["role"] for event in dataset.events} == set(ROLES)


def test_only_the_clawback_rule_is_unobserved(dataset: Dataset) -> None:
    catalog = {(r["market"], r["rule_id"]) for r in dataset.catalog["rules"]}
    assert len(RULES) >= 12
    in_events = {
        (e["fields"]["state"], e["fields"]["rule_id"])
        for e in dataset.events
        if e["fields"]["rule_id"]
    }
    in_outputs = {(r["market"], r["rule_id"]) for r in dataset.legacy}
    assert catalog - in_outputs == catalog - in_events == {("CA", CLAWBACK)}
    assert in_outputs == in_events
    for rows in (dataset.candidate_exact, dataset.candidate_with_bug, dataset.ground_truth):
        assert CLAWBACK not in json.dumps(rows)


def test_candidates(dataset: Dataset) -> None:
    assert dataset.candidate_exact == dataset.legacy
    legacy = {row["obligation_id"]: row for row in dataset.legacy}
    buggy = {row["obligation_id"]: row for row in dataset.candidate_with_bug}
    assert sum(buggy.get(key) == row for key, row in legacy.items()) == 998
    (missing,) = legacy.keys() - buggy.keys()
    assert not buggy.keys() - legacy.keys()
    assert legacy[missing]["rule_id"] == "R_TX_STD_12"
    (changed,) = [key for key in buggy if buggy[key] != legacy[key]]
    assert legacy[changed]["rule_id"] == "R_NY_SPLIT_CAP"
    assert buggy[changed] == {
        **legacy[changed],
        "amount_cents": legacy[changed]["amount_cents"] - 1,
    }


def test_event_amounts_match_obligations(dataset: Dataset) -> None:
    owed = {(r["policy_id"], r["producer_id"]): r for r in dataset.legacy}
    owner = {e: c["primary_key"] for c in dataset.ground_truth["cases"] for e in c["events"]}
    seen = set()
    for event in dataset.events:
        fields = event["fields"]
        if event["action_type"] == "post_override":
            payee, amount = fields["override_producer_id"], fields["override_amount"]
        elif event["action_type"] == "submit_payout":
            payee, amount = event["identifiers"]["producer_id"], fields["commission_amount"]
            payee = payee or payee_of(dataset, owner[event["event_id"]], fields["rule_id"], amount)
        else:
            continue
        key = (owner[event["event_id"]], payee)
        assert (format_cents(owed[key]["amount_cents"]), owed[key]["rule_id"]) == (
            amount,
            fields["rule_id"],
        )
        seen.add(key)
    assert seen == owed.keys()


def payee_of(dataset: Dataset, policy_id: str, rule_id: str, amount: str) -> str:
    """Find the payee of a payout event whose identifiers were all removed."""
    return next(
        str(row["producer_id"])
        for row in dataset.legacy
        if (row["policy_id"], row["rule_id"]) == (policy_id, rule_id)
        and format_cents(row["amount_cents"]) == amount
    )


def test_ground_truth_covers_every_event_and_every_kind_of_noise(dataset: Dataset) -> None:
    truth = dataset.ground_truth
    linked = [event for case in truth["cases"] for event in case["events"]]
    assert sorted(linked) == [event["event_id"] for event in dataset.events]
    assert {n["kind"] for n in truth["noise_events"]} == {
        "missing_policy_id", "missing_all_ids", "timestamp_collision", "clock_skew",
    }  # fmt: skip
    noisy = {n["event_id"]: n for n in truth["noise_events"]}
    no_policy = {e["event_id"] for e in dataset.events if e["identifiers"]["policy_id"] is None}
    assert no_policy == {k for k, n in noisy.items() if n["kind"].startswith("missing_")}
    flagged = {item["event_id"]: item for item in truth["flagged_ambiguous_events"]}
    assert set() < flagged.keys() < no_policy
    for event_id, item in flagged.items():
        assert len(item["candidate_case_ids"]) != 1
        if item["candidate_case_ids"]:
            assert noisy[event_id]["case_id"] in item["candidate_case_ids"]


def test_clock_noise_changes_recorded_order(dataset: Dataset) -> None:
    times = {e["event_id"]: e["timestamp"] for e in dataset.events}
    kinds = {n["event_id"]: n["kind"] for n in dataset.ground_truth["noise_events"]}
    found: Counter[str] = Counter()
    for case in dataset.ground_truth["cases"]:
        for before, after in pairwise(case["events"]):
            kind = kinds.get(after)
            if kind == "timestamp_collision":
                assert times[after] == times[before]
            elif kind == "clock_skew":
                assert times[after] < times[before]
            else:
                assert times[after] > times[before]
            found[kind or "none"] += 1
    assert found["timestamp_collision"] and found["clock_skew"]


# Contract ------------------------------------------------------------------

EVENT_KEYS = {
    "event_id", "device_id", "role", "user_hash", "app_name", "session_id", "timestamp",
    "action_type", "identifiers", "fields", "screenshot_ref", "masked_fields",
}  # fmt: skip
CASE_KEYS = {
    "case_id", "primary_key", "confidence", "needs_human_review", "roles_involved", "handoffs",
    "events", "observed_rules", "exceptions",
}  # fmt: skip
MONEY = re.compile(r"-?\d+\.\d{2}")


def test_events_match_the_contract(dataset: Dataset) -> None:
    for event in dataset.events:
        assert event.keys() == EVENT_KEYS
        assert event["identifiers"].keys() == {"policy_id", "producer_id", "batch_id", "case_ref"}
        assert re.fullmatch(r"evt_\d{5}", event["event_id"])
        assert re.fullmatch(r"u_[0-9a-f]{4}", event["user_hash"])
        when = datetime.strptime(event["timestamp"], "%Y-%m-%dT%H:%M:%SZ")
        assert when < datetime(2026, 12, 27)
        fields = event["fields"]
        assert fields["state"] in MARKETS
        for key in ("gross_premium", "commission_amount", "override_amount"):
            assert fields[key] is None or MONEY.fullmatch(fields[key])
        assert (fields["override_amount"] is None) == (fields["override_producer_id"] is None)
        assert event["screenshot_ref"] == f"frames/{event['session_id']}/{event['event_id']}.png"
    assert len({(e["role"], e["user_hash"]) for e in dataset.events}) == 10
    assert len({e["user_hash"] for e in dataset.events}) == 10
    # One session belongs to one device.
    assert len({(e["session_id"], e["device_id"]) for e in dataset.events}) == len(
        {e["session_id"] for e in dataset.events}
    )


INTAKE_ONLY = {
    "line_type", "storm_surcharge_cents", "renewal_year", "co_producer_id", "lead_share_bps",
    "cancellation_date",
}  # fmt: skip


def test_intake_events_record_every_input_the_rules_need(dataset: Dataset) -> None:
    intake = {
        e["identifiers"]["policy_id"]: e["fields"]
        for e in dataset.events
        if e["action_type"] == "enter_transaction"
    }
    assert len(intake) == 1000
    for case in dataset.cases:
        t, fields = case.txn, intake[case.txn.policy_id]
        assert fields.keys() >= INTAKE_ONLY
        line = {"standard": "standard", "surplus_lines": "surplus"}[t.line]
        assert fields["line_type"] == (line if t.market == "TX" else None)
        assert (fields["storm_surcharge_cents"] or 0) == t.storm_surcharge_cents
        assert (fields["storm_surcharge_cents"] is not None) == (
            t.market == "FL" and t.transaction_type is NEW
        )
        assert (fields["renewal_year"] or 0) == t.renewal_year
        assert fields["co_producer_id"] == t.co_producer_id
        assert fields["lead_share_bps"] == (t.lead_share_bps if t.co_producer_id else None)
        cancelled = t.transaction_date.isoformat() if t.transaction_type is CANCEL else None
        assert fields["cancellation_date"] == cancelled
    for event in dataset.events:
        if event["action_type"] != "enter_transaction":
            assert not event["fields"].keys() & INTAKE_ONLY


def test_obligations_match_the_contract(dataset: Dataset) -> None:
    for row in dataset.legacy:
        assert row.keys() == {
            "obligation_id", "policy_id", "producer_id", "market", "rule_id", "amount_cents",
            "currency", "status", "metadata",
        }  # fmt: skip
        assert row["obligation_id"] == f"OBL-{row['policy_id']}-{row['producer_id']}"
        assert type(row["amount_cents"]) is int and row["amount_cents"] != 0
        assert (row["currency"], row["status"]) == ("USD", "approved")
        assert row["metadata"].keys() == {"period", "override_chain"}


def test_ground_truth_matches_the_linked_case_contract(dataset: Dataset) -> None:
    truth = dataset.ground_truth
    assert {"schema_version", "generated_at", "cases", "flagged_ambiguous_events"} <= truth.keys()
    for case in truth["cases"]:
        assert case.keys() >= CASE_KEYS
        assert case["case_id"] == f"CASE-{case['primary_key']}"
        for handoff in case["handoffs"]:
            assert handoff.keys() == {"from_role", "to_role", "shared_key", "key_value"}
        assert bool(case["exceptions"]) == (case["settlement_status"] == "held")
    assert any(set(case["roles_involved"]) == set(ROLES) for case in truth["cases"])


# Web app -------------------------------------------------------------------


class Browser:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, **form: str) -> tuple[int, str]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            connection.request(method, path, urlencode(form) if form else None, headers)
            response = connection.getresponse()
            body = response.read().decode()
            if response.status == 303:
                return self.request("GET", str(response.getheader("Location")))
            return response.status, body
        finally:
            connection.close()


@pytest.fixture
def browser() -> Iterator[Browser]:
    server = make_server(port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield Browser(server.server_port)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def policy_for(dataset: Dataset, scenario: str) -> str:
    return next(c.txn.policy_id for c in dataset.cases if c.scenario == scenario)


def test_web_lookup_calculate_and_submit(browser: Browser, dataset: Dataset) -> None:
    policy = policy_for(dataset, "master")
    assert browser.request("GET", "/")[0] == 200
    assert "Not submitted" in browser.request("GET", f"/policy?policy_id={policy}")[1]
    _, screen = browser.request("GET", f"/commission?policy_id={policy}")
    rows = [row for row in dataset.legacy if row["policy_id"] == policy]
    assert len(rows) == 3
    for row in rows:
        assert row["rule_id"] in screen and format_cents(row["amount_cents"]) in screen
    status, screen = browser.request("POST", "/commission/submit", policy_id=policy)
    assert status == 200 and "Payout submitted." in screen
    assert ">Submitted<" in browser.request("GET", f"/policy?policy_id={policy}")[1]


def test_web_bad_sponsor_link_blocks_until_repaired(browser: Browser, dataset: Dataset) -> None:
    policy = policy_for(dataset, "bad_link")
    _, screen = browser.request("GET", f"/commission?policy_id={policy}")
    assert "BAD_SPONSOR_LINK" in screen and "Submit payout" not in screen
    assert browser.request("POST", "/commission/submit", policy_id=policy)[0] == 409
    repair = {"policy_id": policy, "sponsor_id": "PRD-020"}  # This agency is terminated.
    assert browser.request("POST", "/hierarchy/repair", **repair)[0] == 400
    repair["sponsor_id"] = "PRD-016"
    status, screen = browser.request("POST", "/hierarchy/repair", **repair)
    assert status == 200 and "R_OVERRIDE_L1_02" in screen and "Submit payout" in screen


def test_web_producer_tree(browser: Browser) -> None:
    _, tree = browser.request("GET", "/producer?producer_id=PRD-108&as_of=2026-12-01")
    assert tree.index("PRD-012") < tree.index("PRD-010") < tree.index("PRD-001")
    assert "PRD-099: NOT ON FILE" in browser.request("GET", "/producer?producer_id=PRD-191")[1]


def test_web_clawback_demo_is_outside_the_dataset(browser: Browser, dataset: Dataset) -> None:
    assert CLAWBACK_DEMO.policy_id not in {c.txn.policy_id for c in dataset.cases}
    _, screen = browser.request("GET", f"/commission?policy_id={CLAWBACK_DEMO.policy_id}")
    assert CLAWBACK in screen and "-550.00" in screen


def test_web_errors_are_escaped(browser: Browser) -> None:
    status, screen = browser.request("GET", "/policy?policy_id=%3Cscript%3E")
    assert status == 404 and "<script>" not in screen.lower()
    assert browser.request("GET", "/producer?producer_id=PRD-101&as_of=x")[0] == 400
    assert browser.request("GET", "/nope")[0] == 404
