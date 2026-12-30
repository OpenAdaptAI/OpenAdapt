"""How often is "confirmed" wrong? Only a person's own look can say.

:func:`select_spot_check_sample` draws confirmed items at random.
:func:`evaluate_spot_checks` turns the person's answers into a measured miss
rate and a one-sided 95% upper bound. The sample is drawn without replacement
from a known number of items, so the bound is the exact hypergeometric one
(:func:`finite_population_upper`), combined by :func:`stratified_upper` for
more than one group. With nothing checked there is no rate, and with any
sampled item unanswered there is no bound. The bound is about this batch's
confirmed items, not about later batches or other work.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Literal, Optional, Union

from openadapt_flow.expected_work.models import (
    CONFIRMED_DISPOSITIONS,
    Accounting,
    Disposition,
    SpotCheck,
    SpotCheckStratum,
    WorkAccountingReport,
)

#: ``correct``: the record is there and right. ``wrong``: it isn't.
#: ``could_not_check``: the person couldn't tell; it counts as unresolved.
HumanVerdict = Literal["correct", "wrong", "could_not_check"]
_ANSWERS = frozenset({"correct", "wrong", "could_not_check"})

ReportLike = Union[WorkAccountingReport, Accounting]


def clopper_pearson_upper(checked: int, misses: int, alpha: float = 0.05) -> float:
    """The exact one-sided upper bound at confidence ``1 - alpha``: the miss
    rate at which seeing this few misses has probability ``alpha``."""

    if checked < 1 or not 0 <= misses <= checked or not 0 < alpha < 1:
        raise ValueError("need 0 <= misses <= checked, checked >= 1, 0 < alpha < 1")
    if misses == checked:
        return 1.0
    if misses == 0:
        return -math.expm1(math.log(alpha) / checked)
    ways = [
        math.lgamma(checked + 1) - math.lgamma(i + 1) - math.lgamma(checked - i + 1)
        for i in range(misses + 1)
    ]
    low, high = 0.0, 1.0
    for _ in range(200):
        middle = (low + high) / 2
        if middle in (low, high):
            break
        seen, unseen = math.log(middle), math.log1p(-middle)
        at_most = math.fsum(
            math.exp(w + i * seen + (checked - i) * unseen) for i, w in enumerate(ways)
        )
        if at_most > alpha:
            low = middle
        else:
            high = middle
    return high


def _most_wrong(population: int, checked: int, misses: int, alpha: float) -> int:
    """The largest number of wrong items in the population under which seeing
    this few misses still has probability above ``alpha``. In whole numbers,
    so no rounding can lower it."""

    if not 0 <= misses <= checked <= population or checked < 1 or not 0 < alpha < 1:
        raise ValueError(
            "need 0 <= misses <= checked <= population, checked >= 1, 0 < alpha < 1"
        )
    enough = Fraction(alpha) * math.comb(population, checked)

    def plausible(wrong: int) -> bool:
        ways = sum(
            math.comb(wrong, i) * math.comb(population - wrong, checked - i)
            for i in range(misses + 1)
        )
        return ways > enough

    # More wrong items make few misses less likely, so halving finds the edge.
    low, high = misses, population
    while low < high:
        middle = (low + high + 1) // 2
        if plausible(middle):
            low = middle
        else:
            high = middle - 1
    return low


def finite_population_upper(
    population: int, checked: int, misses: int, alpha: float = 0.05
) -> float:
    """The exact one-sided upper bound at confidence ``1 - alpha`` on the share
    of ``population`` items that is wrong, when ``checked`` of them were drawn
    at random without replacement and ``misses`` of those were wrong."""

    return _most_wrong(population, checked, misses, alpha) / population


def stratified_upper(
    groups: Sequence[tuple[int, int, int]], alpha: float = 0.05
) -> Optional[float]:
    """An upper bound on the miss rate over every group together, from each
    group's ``(population, checked, misses)``. None when a group with items
    has none checked.

    Groups are sampled at different rates, so their counts can't be pooled.
    Each of the ``H`` groups gets its own limit at ``alpha / H``, weighted by
    its size. All ``H`` limits hold at once with probability ``1 - alpha`` or
    more (the union bound), so the result does too, however the sample was
    split. With one group it is that group's own limit.
    """

    present = [g for g in groups if g[0]]
    if not present or [g for g in present if not g[1]]:
        return None
    total = sum(population for population, _, _ in present)
    share = alpha / len(present)
    # Each limit is a number of items, so the weighted sum is their total.
    return sum(_most_wrong(*group, share) for group in present) / total


def _allocate(sizes: Mapping[Disposition, int], wanted: int) -> dict[Disposition, int]:
    """Split the sample in proportion to the groups, with at least one from
    each group that has any when the sample is large enough."""

    total = sum(sizes.values())
    wanted = min(wanted, total)
    share = {d: size * wanted / total if total else 0.0 for d, size in sizes.items()}
    present = [d for d, size in sizes.items() if size]
    floor = 1 if wanted >= len(present) else 0
    out = {
        d: max(floor, math.floor(share[d])) if size else 0 for d, size in sizes.items()
    }
    while sum(out.values()) > wanted:
        spare = [d for d in present if out[d] > floor]
        out[max(spare, key=lambda d: out[d] - share[d])] -= 1
    while sum(out.values()) < wanted:
        room = [d for d in present if out[d] < sizes[d]]
        out[max(room, key=lambda d: share[d] - out[d])] += 1
    return out


def select_spot_check_sample(
    report: ReportLike, sample_size: int, seed: int
) -> SpotCheck:
    """The confirmed items a person should look up. The same report, size and
    seed always give the same items."""

    if sample_size < 0:
        raise ValueError("the sample size can't be negative")
    accounting = (
        report.accounting if isinstance(report, WorkAccountingReport) else report
    )
    groups = {
        d: sorted(i.obligation_id for i in accounting.items if i.disposition is d)
        for d in CONFIRMED_DISPOSITIONS
    }
    amounts = _allocate({d: len(ids) for d, ids in groups.items()}, sample_size)
    rng = random.Random(seed)
    chosen = {d: sorted(rng.sample(groups[d], amounts[d])) for d in groups}
    sample = tuple(i for d in CONFIRMED_DISPOSITIONS for i in chosen[d])
    return SpotCheck(
        seed=seed,
        population=sum(len(ids) for ids in groups.values()),
        sample_ids=sample,
        unresolved_ids=sample,
        strata=tuple(
            SpotCheckStratum(
                disposition=d, population=len(groups[d]), sampled=len(chosen[d])
            )
            for d in CONFIRMED_DISPOSITIONS
        ),
    )


def _recorded(sample: SpotCheck) -> dict[str, HumanVerdict]:
    """The answers a report already holds."""

    if sample.spot_check_status == "unmeasured":
        return {}
    missed, unresolved = set(sample.missed_ids), set(sample.unresolved_ids)
    return {
        i: "wrong" if i in missed else "correct"
        for i in sample.sample_ids
        if i not in unresolved
    }


def evaluate_spot_checks(
    report: WorkAccountingReport,
    human_verdicts: Mapping[str, HumanVerdict],
    *,
    replace: bool = False,
) -> SpotCheck:
    """The sample with a person's answers counted. An answer for an item that
    wasn't sampled is refused: hand-picked items would bias the rate.

    Answers the report already holds are kept, and one that contradicts them
    is refused, so a known miss can't vanish by accident. ``replace=True``
    drops the earlier answers and counts only these.
    """

    sample = report.spot_check
    extra = sorted(set(human_verdicts) - set(sample.sample_ids))
    if extra:
        raise ValueError(f"not in the sample: {', '.join(extra)}")
    odd = sorted(k for k, v in human_verdicts.items() if v not in _ANSWERS)
    if odd:
        raise ValueError(f"answer correct, wrong or could_not_check: {', '.join(odd)}")
    if not replace:
        earlier = _recorded(sample)
        changed = sorted(i for i, v in human_verdicts.items() if earlier.get(i, v) != v)
        if changed:
            raise ValueError(
                f"already answered differently: {', '.join(changed)}. Pass "
                "replace=True with every answer to start over"
            )
        human_verdicts = {**earlier, **human_verdicts}
    place = {i.obligation_id: i.disposition for i in report.accounting.items}
    answered = [
        i
        for i in sample.sample_ids
        if human_verdicts.get(i, "could_not_check") != "could_not_check"
    ]
    missed = [i for i in answered if human_verdicts[i] == "wrong"]
    unresolved = tuple(i for i in sample.sample_ids if i not in set(answered))
    strata = []
    for stratum in sample.strata:
        looked = [i for i in answered if place[i] is stratum.disposition]
        wrong = [i for i in missed if place[i] is stratum.disposition]
        strata.append(
            stratum.model_copy(
                update={
                    "checked": len(looked),
                    "misses": len(wrong),
                    "upper_error_bound_95": (
                        finite_population_upper(
                            stratum.population, len(looked), len(wrong)
                        )
                        if looked and len(looked) == stratum.sampled
                        else None
                    ),
                }
            )
        )
    status = "unmeasured"
    if answered:
        status = "incomplete" if unresolved else "measured"
    return sample.model_copy(
        update={
            "spot_check_status": status,
            "strata": tuple(strata),
            "checked": len(answered),
            "misses": len(missed),
            "missed_ids": tuple(missed),
            "unresolved_ids": unresolved,
            "measured_miss_rate": len(missed) / len(answered) if answered else None,
            "upper_error_bound_95": (
                stratified_upper([(s.population, s.checked, s.misses) for s in strata])
                if status == "measured"
                else None
            ),
        }
    )


def with_spot_checks(
    report: WorkAccountingReport,
    human_verdicts: Mapping[str, HumanVerdict],
    *,
    replace: bool = False,
) -> WorkAccountingReport:
    """The report with the answers in it, and a new digest. Earlier answers
    are kept unless ``replace`` is set; see :func:`evaluate_spot_checks`."""

    checked = evaluate_spot_checks(report, human_verdicts, replace=replace)
    return report.model_copy(update={"spot_check": checked}).with_digest()
