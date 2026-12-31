"""Commission rules and producer hierarchy for Meridian Specialty MGA.

The company and its rules are fictional. The state names make the data realistic; the
rates and caps do not describe any state's actual insurance law.

Money is integer cents and rates are integer basis points. Each product is
rounded half-up to the cent once, when a payable amount is calculated.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum
from typing import Any

MARKETS = ("TX", "CA", "NY", "FL", "IL")
BPS = 10_000
TERM_DAYS = 365

STANDARD_BPS = {"TX": 1200, "CA": 1100, "NY": 1000, "FL": 1000, "IL": 1100}
TX_SURPLUS_LINES_BPS = 800
FL_SURCHARGE_BPS = 200
NY_SPLIT_CAP_CENTS = 62_500
CA_CLAWBACK_DAYS = 90
RENEWAL_BPS = 600
# (first renewal year of the tier, rate), highest tier first.
IL_RENEWAL_TIERS = ((6, 800), (3, 700), (1, 500))
OVERRIDE_L1_BPS = 200
OVERRIDE_L2_BPS = 100
DEFAULT_OVERRIDE_CAP_CENTS = 150_000


class TransactionType(str, Enum):
    NEW_BUSINESS = "new_business"
    RENEWAL = "renewal"
    CANCELLATION = "cancellation"
    NSF_REVERSAL = "nsf_reversal"


@dataclass(frozen=True)
class Rule:
    rule_id: str
    category: str
    markets: tuple[str, ...]
    description: str


RULES: tuple[Rule, ...] = (
    Rule("R_TX_STD_12", "commission", ("TX",), "TX new business pays 12% of gross premium."),
    Rule("R_TX_SURPLUS_08", "commission", ("TX",), "TX surplus lines new business pays 8%."),
    Rule("R_CA_STD_11", "commission", ("CA",), "CA new business pays 11% of gross premium."),
    Rule("R_NY_STD_10", "commission", ("NY",), "NY new business pays 10% of gross premium."),
    Rule(
        "R_NY_SPLIT_CAP",
        "commission",
        ("NY",),
        "NY commission shared by two producers. The lead share is rounded half-up, the "
        "co-producer gets the remainder, and each share is capped at $625.00.",
    ),
    Rule("R_FL_STD_10", "commission", ("FL",), "FL new business pays 10% of gross premium."),
    Rule(
        "R_FL_STORM_SURCHARGE",
        "commission",
        ("FL",),
        "FL policy with a storm surcharge pays 10% of premium excluding the surcharge, "
        "plus 2% of the surcharge.",
    ),
    Rule("R_IL_STD_11", "commission", ("IL",), "IL new business pays 11% of gross premium."),
    Rule(
        "R_IL_RENEWAL_TIER",
        "commission",
        ("IL",),
        "IL renewals pay 5% in years 1-2, 7% in years 3-5 and 8% from year 6.",
    ),
    Rule("R_RENEWAL_06", "commission", ("TX", "CA", "NY", "FL"), "Renewals outside IL pay 6%."),
    Rule(
        "R_OVERRIDE_L1_02",
        "override",
        MARKETS,
        "New business pays the producer's agency 2% of gross premium.",
    ),
    Rule(
        "R_OVERRIDE_L1_CAP",
        "override",
        MARKETS,
        "Agency override limited to the per-policy cap on the upline link ($1,500.00 unless set).",
    ),
    Rule(
        "R_OVERRIDE_SPLIT",
        "override",
        MARKETS,
        "The 2% agency override divided between several agencies by contract share. "
        "Leftover cents go to the largest remainders.",
    ),
    Rule(
        "R_OVERRIDE_L2_01",
        "override",
        MARKETS,
        "New business pays the lead agency's master agency 1% of gross premium.",
    ),
    Rule(
        "R_CANCEL_PRORATA",
        "chargeback",
        MARKETS,
        "Cancellation recovers the unearned share of the original commission, by days left in "
        "a 365-day term. In CA this applies after day 90.",
    ),
    Rule(
        "R_CA_CLAWBACK_90D",
        "chargeback",
        ("CA",),
        "CA cancellation within 90 days of the effective date recovers the full commission.",
    ),
    Rule(
        "R_REVERSAL_NSF",
        "reversal",
        MARKETS,
        "Returned premium payment reverses the full original commission.",
    ),
)


class SponsorLinkError(ValueError):
    """The upline of a producer cannot be resolved on the policy's effective date."""


@dataclass(frozen=True)
class Party:
    """A payee. ``level`` is ``mga``, ``master_agency``, ``agency`` or ``producer``."""

    producer_id: str
    name: str
    level: str
    terminated_on: date | None = None


@dataclass(frozen=True)
class UplineLink:
    """A sponsor relationship, valid from ``effective_from`` until before ``effective_to``."""

    child_id: str
    parent_id: str
    effective_from: date
    effective_to: date | None = None
    share_bps: int = BPS
    override_cap_cents: int = DEFAULT_OVERRIDE_CAP_CENTS

    def active_on(self, day: date) -> bool:
        return self.effective_from <= day and (self.effective_to is None or day < self.effective_to)


class Hierarchy:
    """Effective-dated producer, agency and MGA relationships."""

    def __init__(self, parties: Iterable[Party], links: Iterable[UplineLink]) -> None:
        self.parties: Mapping[str, Party] = {p.producer_id: p for p in parties}
        self.links: tuple[UplineLink, ...] = tuple(links)

    def links_on(self, child_id: str, day: date) -> tuple[UplineLink, ...]:
        """Active links of one party, largest share first."""
        active = [x for x in self.links if x.child_id == child_id and x.active_on(day)]
        return tuple(sorted(active, key=lambda x: (-x.share_bps, x.parent_id)))

    def validate(self, producer_id: str, day: date) -> None:
        """Raise ``SponsorLinkError`` unless every upline path reaches the MGA."""
        self._walk(producer_id, day, ())

    def _walk(self, party_id: str, day: date, path: tuple[str, ...]) -> None:
        if party_id in path:
            raise SponsorLinkError(f"Sponsor loop: {' > '.join((*path, party_id))}")
        party = self.parties.get(party_id)
        if party is None:
            if not path:
                raise SponsorLinkError(f"Producer {party_id} is not on file")
            raise SponsorLinkError(f"{path[-1]} links to sponsor {party_id}, which is not on file")
        if party.terminated_on is not None and party.terminated_on <= day:
            raise SponsorLinkError(f"{party_id} was terminated on {party.terminated_on}")
        if party.level == "mga":
            return
        links = self.links_on(party_id, day)
        if not links:
            raise SponsorLinkError(f"{party_id} has no active sponsor on {day}")
        if sum(link.share_bps for link in links) != BPS:
            raise SponsorLinkError(f"{party_id} sponsor shares do not total 100% on {day}")
        for link in links:
            self._walk(link.parent_id, day, (*path, party_id))

    def with_replaced_link(self, child_id: str, parent_id: str, day: date) -> Hierarchy:
        """Return a copy in which ``parent_id`` is the child's only sponsor from ``day``."""
        kept: list[UplineLink] = []
        for link in self.links:
            if link.child_id != child_id or (
                link.effective_to is not None and link.effective_to <= day
            ):
                kept.append(link)
            elif link.effective_from < day:
                kept.append(replace(link, effective_to=day))
        return Hierarchy(self.parties.values(), [*kept, UplineLink(child_id, parent_id, day)])


@dataclass(frozen=True)
class PolicyTransaction:
    """One policy event to settle. ``gross_premium_cents`` includes any storm surcharge."""

    policy_id: str
    producer_id: str
    market: str
    transaction_type: TransactionType
    gross_premium_cents: int
    effective_date: date
    transaction_date: date
    line: str = "standard"
    storm_surcharge_cents: int = 0
    renewal_year: int = 0
    co_producer_id: str | None = None
    lead_share_bps: int = BPS
    bound: bool = True

    def __post_init__(self) -> None:
        if self.market not in MARKETS:
            raise ValueError(f"Unknown market {self.market}")
        if self.gross_premium_cents <= 0:
            raise ValueError("Gross premium must be positive")
        if not 0 <= self.storm_surcharge_cents <= self.gross_premium_cents:
            raise ValueError("Storm surcharge must be between zero and the gross premium")
        if self.storm_surcharge_cents and self.market != "FL":
            raise ValueError("Storm surcharge applies only in FL")
        if self.line != "standard" and (self.market, self.line) != ("TX", "surplus_lines"):
            raise ValueError(f"Line {self.line} is not sold in {self.market}")
        if self.co_producer_id is not None:
            if (self.market, self.transaction_type) != ("NY", TransactionType.NEW_BUSINESS):
                raise ValueError("Commission sharing applies only to NY new business")
            if self.co_producer_id == self.producer_id:
                raise ValueError("The co-producer must differ from the lead producer")
            if not 0 < self.lead_share_bps < BPS:
                raise ValueError("Lead share must be between 0% and 100%")
        if self.transaction_type is TransactionType.RENEWAL and self.renewal_year < 1:
            raise ValueError("A renewal needs a renewal year of 1 or more")
        if self.transaction_type is TransactionType.CANCELLATION and not (
            0 <= self.days_in_force <= TERM_DAYS
        ):
            raise ValueError("Cancellation date must fall within the policy term")

    @property
    def days_in_force(self) -> int:
        return (self.transaction_date - self.effective_date).days

    @property
    def period(self) -> str:
        return f"{self.transaction_date:%Y-%m}"


@dataclass(frozen=True)
class Obligation:
    """An amount owed to a payee. Negative amounts are recovered from the payee."""

    policy_id: str
    producer_id: str
    market: str
    rule_id: str
    amount_cents: int
    period: str
    override_chain: tuple[str, ...]
    status: str = "approved"
    currency: str = "USD"

    @property
    def obligation_id(self) -> str:
        return f"OBL-{self.policy_id}-{self.producer_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation_id": self.obligation_id,
            "policy_id": self.policy_id,
            "producer_id": self.producer_id,
            "market": self.market,
            "rule_id": self.rule_id,
            "amount_cents": self.amount_cents,
            "currency": self.currency,
            "status": self.status,
            "metadata": {"period": self.period, "override_chain": list(self.override_chain)},
        }


@dataclass(frozen=True)
class Settlement:
    """Result for one transaction: ``payable``, ``held`` or ``not_bound``."""

    status: str
    obligations: tuple[Obligation, ...] = field(default=())
    exception_code: str | None = None
    exception_detail: str | None = None


def apply_bps(cents: int, bps: int) -> int:
    """Multiply a non-negative amount by a rate and round half-up to the cent."""
    if cents < 0 or bps < 0:
        raise ValueError("apply_bps takes non-negative values")
    return (cents * bps + BPS // 2) // BPS


def allocate(total: int, shares_bps: tuple[int, ...]) -> tuple[int, ...]:
    """Divide cents by share so that the parts always add up to ``total``."""
    if sum(shares_bps) != BPS:
        raise ValueError("Shares must total 10,000 basis points")
    parts = [total * share // BPS for share in shares_bps]
    by_remainder = sorted(range(len(parts)), key=lambda i: (-(total * shares_bps[i] % BPS), i))
    for i in by_remainder[: total - sum(parts)]:
        parts[i] += 1
    return tuple(parts)


def _new_business_commission(txn: PolicyTransaction) -> tuple[str, int]:
    gross = txn.gross_premium_cents
    if txn.line == "surplus_lines":
        return "R_TX_SURPLUS_08", apply_bps(gross, TX_SURPLUS_LINES_BPS)
    rate = STANDARD_BPS[txn.market]
    if txn.storm_surcharge_cents:
        surcharge = txn.storm_surcharge_cents
        amount = apply_bps(gross - surcharge, rate) + apply_bps(surcharge, FL_SURCHARGE_BPS)
        return "R_FL_STORM_SURCHARGE", amount
    return f"R_{txn.market}_STD_{rate // 100}", apply_bps(gross, rate)


def _renewal_commission(txn: PolicyTransaction) -> tuple[str, int]:
    if txn.market != "IL":
        return "R_RENEWAL_06", apply_bps(txn.gross_premium_cents, RENEWAL_BPS)
    rate = next(bps for first_year, bps in IL_RENEWAL_TIERS if txn.renewal_year >= first_year)
    return "R_IL_RENEWAL_TIER", apply_bps(txn.gross_premium_cents, rate)


def _cancellation(txn: PolicyTransaction) -> tuple[str, int]:
    _, original = _new_business_commission(txn)
    if txn.market == "CA" and txn.days_in_force <= CA_CLAWBACK_DAYS:
        return "R_CA_CLAWBACK_90D", -original
    unearned_days = TERM_DAYS - txn.days_in_force
    return "R_CANCEL_PRORATA", -((2 * original * unearned_days + TERM_DAYS) // (2 * TERM_DAYS))


def _overrides(txn: PolicyTransaction, hierarchy: Hierarchy) -> list[tuple[str, str, int]]:
    """Return ``(payee, rule, cents)`` for the agencies above the lead producer."""
    day = txn.effective_date
    links = hierarchy.links_on(txn.producer_id, day)
    pool = apply_bps(txn.gross_premium_cents, OVERRIDE_L1_BPS)
    rule_id = "R_OVERRIDE_SPLIT" if len(links) > 1 else "R_OVERRIDE_L1_02"
    shares = allocate(pool, tuple(x.share_bps for x in links))
    paid = [
        (link.parent_id, "R_OVERRIDE_L1_CAP", link.override_cap_cents)
        if amount > link.override_cap_cents
        else (link.parent_id, rule_id, amount)
        for link, amount in zip(links, shares, strict=True)
        if hierarchy.parties[link.parent_id].level != "mga"
    ]
    lead_agency = links[0].parent_id
    if hierarchy.parties[lead_agency].level == "mga":
        return paid
    master = hierarchy.links_on(lead_agency, day)[0].parent_id
    if hierarchy.parties[master].level != "mga" and master not in {payee for payee, _, _ in paid}:
        amount = apply_bps(txn.gross_premium_cents, OVERRIDE_L2_BPS)
        paid.append((master, "R_OVERRIDE_L2_01", amount))
    return paid


def settle(txn: PolicyTransaction, hierarchy: Hierarchy) -> Settlement:
    """Calculate every amount owed for one transaction.

    Only new business pays overrides. Chargebacks and reversals recover the
    writing producer's commission and leave earlier overrides in place.
    """
    if not txn.bound:
        return Settlement("not_bound")
    try:
        if txn.transaction_type is TransactionType.NEW_BUSINESS:
            hierarchy.validate(txn.producer_id, txn.effective_date)
            if txn.co_producer_id is not None:
                hierarchy.validate(txn.co_producer_id, txn.effective_date)
        elif txn.producer_id not in hierarchy.parties:
            raise SponsorLinkError(f"Producer {txn.producer_id} is not on file")
    except SponsorLinkError as exc:
        return Settlement("held", (), "BAD_SPONSOR_LINK", str(exc))

    overrides: list[tuple[str, str, int]] = []
    if txn.transaction_type is TransactionType.NEW_BUSINESS:
        rule_id, amount = _new_business_commission(txn)
        overrides = _overrides(txn, hierarchy)
        if txn.co_producer_id is None:
            payouts = [(txn.producer_id, rule_id, amount)]
        else:
            lead = apply_bps(amount, txn.lead_share_bps)
            payouts = [
                (payee, "R_NY_SPLIT_CAP", min(share, NY_SPLIT_CAP_CENTS))
                for payee, share in (
                    (txn.producer_id, lead),
                    (txn.co_producer_id, amount - lead),
                )
            ]
    elif txn.transaction_type is TransactionType.RENEWAL:
        payouts = [(txn.producer_id, *_renewal_commission(txn))]
    elif txn.transaction_type is TransactionType.CANCELLATION:
        payouts = [(txn.producer_id, *_cancellation(txn))]
    else:
        payouts = [(txn.producer_id, "R_REVERSAL_NSF", -_new_business_commission(txn)[1])]

    chain = (txn.producer_id, *(payee for payee, _, _ in overrides))
    return Settlement(
        "payable",
        tuple(
            Obligation(txn.policy_id, payee, txn.market, rule_id, cents, txn.period, chain)
            for payee, rule_id, cents in (*payouts, *overrides)
        ),
    )


def rule_catalog() -> dict[str, Any]:
    """The rule catalog, with one entry per market in which a rule applies."""
    return {
        "schema_version": "1.0",
        "rules": [
            {
                "market": market,
                "rule_id": rule.rule_id,
                "category": rule.category,
                "description": rule.description,
            }
            for rule in RULES
            for market in rule.markets
        ],
    }


def format_cents(cents: int) -> str:
    """Format cents as a plain decimal string such as ``-1234.50``."""
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"
