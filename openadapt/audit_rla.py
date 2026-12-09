"""Risk-limiting sampled human audit and autonomy governor.

People spot-check a random sample of signed commits through the app's own
screens. This module turns their verdicts into evidence about the silent
error rate (the share of signed commits that are wrong) and decides how much
auto-signing a workflow has earned.

- :class:`RiskLimitingAuditor` keeps sampled commits in sample order.
  Verdicts may come back late and in any order. It runs a halt test (is the
  rate above ``alpha_max``?), a certify test (is it at or below?) and keeps a
  two-sided interval.
- :class:`RegressionMonitor` is a mixture e-CUSUM that raises an alarm once
  enough evidence builds up that the rate has risen above ``alpha_max``.
- :class:`AutonomyGovernor` maps both to ``PROBATION``, ``THROTTLED``,
  ``CERTIFIED_AUTO`` and a sticky ``HALTED_REQUALIFY``.

Each test is a betting wealth: an average, over fixed bet fractions, of
products of one factor per verdict. The fractions never depend on the data,
so each factor is a fixed monotone function of its verdict. A pending
verdict is filled in with the value least favorable to the test (clean for
halting and the lower bound, flagged for certifying and the upper bound),
which can only lower the wealth. The halt and certify tests and the alarm
take the largest value over every prefix of the sample order, so finished
reviews count without waiting for slow ones, and a batch released by one
late verdict is checked prefix by prefix. The interval is narrowed at every
finished leading prefix and at the whole sample after each verdict. Filled-in values only move toward the real ones, so the statistics
never fall back: a halt, certification or alarm, once reached, stays. The
computed wealth never exceeds the wealth of the complete verdict sequence,
so by Ville's inequality a false halt or false certification has chance at
most ``delta`` whatever the order or delay of reviews, and the alarm's mean
run length under the null is at least ``arl``.

Assumptions:

- A commit's sampling coin is drawn before anyone knows whether it is wrong,
  with the stated probability, independently of that commit's verdict. For the auditor that probability may change
  over time but not with the commit's own content; when it does (say, more
  sampling of risky commits) only ``RegressionMonitor(weighting="ht")``
  applies, which weights each verdict by one over its sample rate.
- Given everything earlier (earlier verdicts, sampling coins and rates),
  each sampled verdict's chance of being a flag is at most the rate under
  test (halting, uniform alarms) or at least it (certifying). For the
  ``ht`` alarm, the expected ``flag / q`` of each commit given everything
  earlier is at most the rate under test. A rate that is right only on
  average, but higher right after sampled commits, is not covered.
- Reviewer error rates lie in the box given to :class:`ReviewerNoiseModel`.

Thresholds use a slightly stricter tested rate (``_MARGIN``) so float
rounding never loosens a test; factors are computed in log space, and the
interval search allows for rounding of the log wealth. Sample rates must be
at least ``MIN_SAMPLE_RATE`` (1e-9). Standard library only; no per-app logic. :mod:`openadapt.audit_sample`
re-exports the public names.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "AuditBounds",
    "AutonomyGovernor",
    "GovernorDecision",
    "GovernorMode",
    "RegressionMonitor",
    "ReviewerNoiseModel",
    "RiskLimitingAuditor",
    "interval_endpoints",
    "log_wealth",
]

# Bet fractions mixed into every wealth, below 1 so no factor is zero.
BET_FRACTIONS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 0.95)
# Absolute margin larger than the rounding error of the tested rates.
_MARGIN = 1e-12
# Smallest sample rate accepted anywhere. It keeps ``1 / q`` far from float
# overflow and the governor's coin many steps above the ``random()`` grid.
MIN_SAMPLE_RATE = 1e-9
# ``random()`` returns a multiple of ``2**-53``.
_COIN_GRID = 2.0**53
# Per-verdict bound on the rounding error of a computed log wealth, so the
# interval search never rejects a mean that exact arithmetic accepts.
_LOG_SLACK = 1e-12


def _float_up(value: Fraction) -> float:
    """Convert an exact Fraction to a float rounded toward +inf."""
    x = float(value)
    return math.nextafter(x, math.inf) if Fraction(x) < value else x


def _float_down(value: Fraction) -> float:
    """Convert an exact Fraction to a float rounded toward -inf."""
    x = float(value)
    return math.nextafter(x, -math.inf) if Fraction(x) > value else x


def _unit(name: str, value: object, low_ok: bool, high_ok: bool) -> float:
    """``value`` as a finite float in [0, 1]; each end allowed only if ``*_ok``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, got {value!r}")
    v = float(value)
    if not (math.isfinite(v) and (v >= 0 if low_ok else v > 0)):
        raise ValueError(f"{name} out of range: {value!r}")
    if not (v <= 1 if high_ok else v < 1):
        raise ValueError(f"{name} out of range: {value!r}")
    return v


def _rate(name: str, value: object) -> float:
    """A sample rate in ``[MIN_SAMPLE_RATE, 1]``."""
    q = _unit(name, value, False, True)
    if q < MIN_SAMPLE_RATE:
        raise ValueError(f"{name} {value!r} is below {MIN_SAMPLE_RATE}")
    return q


def _coin_rate(q: float) -> float:
    """``q`` rounded up to the ``random()`` grid: ``random() < result`` then
    holds with probability exactly ``result``."""
    return math.ceil(q * _COIN_GRID) / _COIN_GRID


def _exp(log_value: float) -> float:
    """``exp`` that returns ``inf`` instead of raising on overflow."""
    try:
        return math.exp(log_value)
    except OverflowError:
        return math.inf


def _log1p_ratio(a: float, num: float, den: float) -> float:
    """``log(1 + a * num / den)`` for ``den > 0`` and ``a * num > -den``,
    without forming a ratio that could overflow."""
    if a * num <= den:
        return math.log1p(a * num / den)
    return math.log(den + a * num) - math.log(den)


def _check_id(commit_id: object, seen: set) -> str:
    if not isinstance(commit_id, str) or not commit_id:
        raise TypeError(f"commit_id must be a non-empty str, got {commit_id!r}")
    if commit_id in seen:
        raise ValueError("duplicate commit_id: each commit counts once")
    return commit_id


def _check_flag(flagged: object) -> int:
    if not isinstance(flagged, bool):
        raise TypeError(f"flagged must be a bool, got {flagged!r}")
    return int(flagged)


def _log_mean_exp(logs: Sequence[float]) -> float:
    top = max(logs)
    if math.isinf(top):
        return top
    return top + math.log(sum(math.exp(v - top) for v in logs) / len(logs))


def log_wealth(n: int, k: int, m: float, side: str) -> float:
    """Log betting wealth after ``n`` verdicts with ``k`` flags, tested mean ``m``.

    ``side="up"`` bets flags are more common than ``m`` (tests rate <= m;
    factor ``1 + a (x - m) / m``), nonincreasing in ``m``. ``side="down"``
    bets they are rarer (tests rate >= m; factor ``1 + a (m - x) / (1 - m)``),
    nondecreasing in ``m``. At the tested mean its expectation is 1.
    """
    if (
        isinstance(n, bool)
        or isinstance(k, bool)
        or not isinstance(n, int)
        or not isinstance(k, int)
        or not (0 <= k <= n)
        or n > 10**15
        or side not in ("up", "down")
    ):
        raise ValueError(f"bad arguments: n={n}, k={k}, side={side!r}")
    if n == 0:
        return 0.0
    if side == "up":
        hits, misses = k, n - k
        if m <= 0.0:
            return math.inf if hits else 0.0
        if m >= 1.0:
            return _log_mean_exp(
                [misses * math.log1p(-a) if misses else 0.0 for a in BET_FRACTIONS]
            )
        num, den = 1.0 - m, m
    else:
        hits, misses = n - k, k
        if m >= 1.0:
            return math.inf if hits else 0.0
        if m <= 0.0:
            return _log_mean_exp(
                [misses * math.log1p(-a) if misses else 0.0 for a in BET_FRACTIONS]
            )
        num, den = m, 1.0 - m
    return _log_mean_exp(
        [
            (hits * _log1p_ratio(a, num, den) if hits else 0.0)
            + (misses * math.log1p(-a) if misses else 0.0)
            for a in BET_FRACTIONS
        ]
    )


def _boundary(n: int, k: int, side: str, thresh: float) -> float:
    """Bisect for where the ``side`` wealth crosses ``thresh``; keep the
    rejected end, so no accepted mean falls outside. A mean counts as
    rejected only if its computed log wealth clears ``thresh`` by more than
    its rounding error, so rounding never drops an accepted mean."""
    thresh += _LOG_SLACK * (n + 1 + abs(thresh))
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        rejected = log_wealth(n, k, mid, side) >= thresh
        if rejected == (side == "up"):
            lo = mid
        else:
            hi = mid
    return lo if side == "up" else hi


def interval_endpoints(
    n: int, k_lo: int, k_hi: int, delta: float
) -> Tuple[float, float]:
    """Means accepted at level ``delta`` (``delta / 2`` per side), using
    ``k_lo`` flags for the lower end and ``k_hi`` for the upper end."""
    if (
        isinstance(n, bool)
        or isinstance(k_lo, bool)
        or isinstance(k_hi, bool)
        or not (isinstance(n, int) and isinstance(k_lo, int) and isinstance(k_hi, int))
        or not (0 <= k_lo <= n and 0 <= k_hi <= n)
        or n > 10**15
    ):
        raise ValueError(f"bad counts: n={n}, k_lo={k_lo}, k_hi={k_hi}")
    _unit("delta", delta, False, False)
    thresh = math.log(2.0) - math.log(delta)
    lower = _boundary(n, k_lo, "up", thresh) if k_lo > 0 else 0.0
    upper = _boundary(n, k_hi, "down", thresh) if k_hi < n else 1.0
    return lower, upper


@dataclass(frozen=True)
class ReviewerNoiseModel:
    """Box of reviewer error rates.

    ``fn`` = P(reviewer passes | commit wrong) in ``[fn_min, fn_max]``, ``fp``
    = P(reviewer flags | commit right) in ``[fp_min, fp_max]``. The observed
    flag rate is ``fp + (1 - fn - fp) * rate``.
    """

    fn_min: float = 0.0
    fn_max: float = 0.0
    fp_min: float = 0.0
    fp_max: float = 0.0

    def __post_init__(self) -> None:
        for name in ("fn_min", "fn_max", "fp_min", "fp_max"):
            _unit(name, getattr(self, name), True, False)
        if self.fn_min > self.fn_max or self.fp_min > self.fp_max:
            raise ValueError("each *_min must be <= its *_max")
        if Fraction(self.fn_max) + Fraction(self.fp_max) >= 1:
            raise ValueError("fn_max + fp_max must be < 1")

    def null_obs_upper(self, alpha: float) -> float:
        """Largest observed flag rate when the true rate is at most ``alpha``."""
        a = Fraction(alpha)
        fp = Fraction(self.fp_max)
        fn = Fraction(self.fn_min)
        exact = min(Fraction(1), fp + (Fraction(1) - fn - fp) * a)
        return _float_up(exact)

    def null_obs_lower(self, alpha: float) -> float:
        """Smallest observed flag rate when the true rate is at least ``alpha``."""
        a = Fraction(alpha)
        fp = Fraction(self.fp_min)
        fn = Fraction(self.fn_max)
        exact = min(Fraction(1), fp + (Fraction(1) - fn - fp) * a)
        return _float_down(exact)

    def true_upper(self, obs_upper: float) -> float:
        fp = Fraction(self.fp_min)
        slope = Fraction(1) - Fraction(self.fn_max) - fp
        num = max(Fraction(0), Fraction(obs_upper) - fp)
        return _float_up(min(Fraction(1), num / slope))

    def true_lower(self, obs_lower: float) -> float:
        fp = Fraction(self.fp_max)
        slope = Fraction(1) - Fraction(self.fn_min) - fp
        num = max(Fraction(0), Fraction(obs_lower) - fp)
        return _float_down(min(Fraction(1), num / slope))


@dataclass(frozen=True)
class AuditBounds:
    """The auditor's evidence. ``e_halt`` and ``e_cert`` are latched maxima;
    ``e_halt_now`` is the halt wealth of the whole sample now (pending as
    clean); unlike the latched values it can fall, as more clean verdicts are
    sampled. Decisions compare the ``log_*`` fields with ``-log(delta)``; the
    plain fields are their ``exp``, ``inf`` past float range. When the one-sided
    bounds cross (no single rate fits, as after a drift) ``consistent`` is
    False and the interval is (0, 1)."""

    n_sampled: int
    n_resolved: int
    n_flagged: int
    n_pending: int
    obs_lower: float
    obs_upper: float
    true_lower: float
    true_upper: float
    consistent: bool
    e_halt: float
    e_cert: float
    e_halt_now: float
    log_e_halt: float
    log_e_cert: float
    log_e_halt_now: float


class RiskLimitingAuditor:
    """Sampled verdicts in sample order, with pending-aware halt and certify tests."""

    def __init__(
        self,
        alpha_max: float = 0.05,
        delta: float = 0.05,
        reviewer: Optional[ReviewerNoiseModel] = None,
        seed: Optional[int] = None,
    ) -> None:
        self.alpha_max = _unit("alpha_max", alpha_max, False, False)
        self.delta = _unit("delta", delta, False, False)
        self.reviewer = reviewer or ReviewerNoiseModel()
        self.p_halt = min(1.0, self.reviewer.null_obs_upper(self.alpha_max) + _MARGIN)
        self.p_cert = max(0.0, self.reviewer.null_obs_lower(self.alpha_max) - _MARGIN)
        self._rng = random.Random(seed)
        self.total_commits = 0
        self._seen: set = set()
        self._slot: Dict[str, int] = {}
        self._flags: List[Optional[int]] = []
        self._n_resolved = self._n_flagged = 0
        # The leading run of resolved slots, whose prefixes never change.
        self._done = self._done_k = 0
        self._done_halt = self._done_cert = 0.0
        # Latched over every prefix and every update so far.
        self._log_halt = self._log_cert = 0.0
        self._lower, self._upper = 0.0, 1.0

    def check_new(
        self, commit_id: object, sample_rate: object, sampled: object
    ) -> float:
        """Validate a new commit without changing state; return the rate."""
        _check_id(commit_id, self._seen)
        if sampled is not None and not isinstance(sampled, bool):
            raise TypeError(f"sampled must be a bool or None, got {sampled!r}")
        return _rate("sample_rate", sample_rate)

    def check_verdict(self, commit_id: object, flagged: object) -> int:
        """Validate a verdict without changing state; return it as 0 or 1."""
        flag = _check_flag(flagged)
        if not isinstance(commit_id, str) or commit_id not in self._slot:
            raise KeyError(f"{commit_id!r} was not sampled for review")
        if self._flags[self._slot[commit_id]] is not None:
            raise ValueError(f"{commit_id!r} already has a verdict")
        return flag

    def register_commit(
        self, commit_id: str, sample_rate: float, sampled: Optional[bool] = None
    ) -> bool:
        """Record a signed commit; return whether it is sampled for review.

        With ``sampled=None`` the coin's chance is ``sample_rate`` rounded up
        to the ``random()`` grid (a step of ``2**-53``); an ``ht`` monitor fed
        the same commit should be given that rounded rate."""
        rate = self.check_new(commit_id, sample_rate, sampled)
        if sampled is None:
            sampled = self._rng.random() < _coin_rate(rate)
        self._seen.add(commit_id)
        self.total_commits += 1
        if sampled:
            self._slot[commit_id] = len(self._flags)
            self._flags.append(None)
        return sampled

    def record_verdict(self, commit_id: str, flagged: bool) -> AuditBounds:
        """Record a reviewer's verdict for a sampled commit, in any order."""
        flag = self.check_verdict(commit_id, flagged)
        self._flags[self._slot[commit_id]] = flag
        self._n_resolved += 1
        self._n_flagged += flag
        while self._done < len(self._flags) and self._flags[self._done] is not None:
            self._done_k += self._flags[self._done]
            self._done += 1
            h, c = self._prefix_logs(self._done, self._done_k, self._done_k)
            self._done_halt, self._done_cert = (
                max(self._done_halt, h),
                max(self._done_cert, c),
            )
            self._narrow(self._done, self._done_k, self._done_k)
        halt, cert = self._tail_logs()
        self._log_halt = max(self._log_halt, halt)
        self._log_cert = max(self._log_cert, cert)
        # The whole sample, pending filled in, also narrows the interval.
        n_pending = len(self._flags) - self._n_resolved
        self._narrow(len(self._flags), self._n_flagged, self._n_flagged + n_pending)
        return self.bounds()

    def _prefix_logs(self, n: int, k_halt: int, k_cert: int) -> Tuple[float, float]:
        halt = log_wealth(n, k_halt, self.p_halt, "up")
        return halt, log_wealth(n, k_cert, self.p_cert, "down")

    def _tail_logs(self) -> Tuple[float, float]:
        """Largest halt and certify logs over prefixes that end in the tail."""
        halt, cert = self._done_halt, self._done_cert
        k_lo = k_hi = self._done_k
        for n in range(self._done + 1, len(self._flags) + 1):
            flag = self._flags[n - 1]
            k_lo += flag or 0
            k_hi += 1 if flag is None else flag
            h, c = self._prefix_logs(n, k_lo, k_hi)
            halt, cert = max(halt, h), max(cert, c)
        return halt, cert

    def _narrow(self, n: int, k_lo: int, k_hi: int) -> None:
        lo, hi = interval_endpoints(n, k_lo, k_hi, self.delta)
        self._lower, self._upper = max(self._lower, lo), min(self._upper, hi)

    @property
    def log_halt_now(self) -> float:
        """Log halt wealth of the whole sample now, pending as clean."""
        return log_wealth(len(self._flags), self._n_flagged, self.p_halt, "up")

    @property
    def halted(self) -> bool:
        return self._log_halt >= -math.log(self.delta)

    @property
    def certified(self) -> bool:
        return self._log_cert >= -math.log(self.delta)

    def bounds(self) -> AuditBounds:
        consistent = self._lower <= self._upper
        lower, upper = (self._lower, self._upper) if consistent else (0.0, 1.0)
        log_now = self.log_halt_now
        return AuditBounds(
            n_sampled=len(self._flags),
            n_resolved=self._n_resolved,
            n_flagged=self._n_flagged,
            n_pending=len(self._flags) - self._n_resolved,
            obs_lower=lower,
            obs_upper=upper,
            true_lower=self.reviewer.true_lower(lower),
            true_upper=self.reviewer.true_upper(upper),
            consistent=consistent,
            e_halt=_exp(self._log_halt),
            e_cert=_exp(self._log_cert),
            e_halt_now=_exp(log_now),
            log_e_halt=self._log_halt,
            log_e_cert=self._log_cert,
            log_e_halt_now=log_now,
        )


class RegressionMonitor:
    """Mixture e-CUSUM alarm for a rise of the error rate above ``alpha_max``.

    ``weighting="uniform"``: only sampled commits count, and every commit must
    use one sample rate (a change raises ``ValueError``). ``weighting="ht"``:
    every commit counts, as ``flag / q`` if sampled and 0 if not
    (Horvitz-Thompson), so ``q`` may differ per commit, even with its risk,
    down to ``q_min``; the tested rate is then over all commits.
    """

    def __init__(
        self,
        alpha_max: float = 0.05,
        arl: float = 1000.0,
        reviewer: Optional[ReviewerNoiseModel] = None,
        weighting: str = "ht",
        q_min: float = 0.01,
    ) -> None:
        alpha = _unit("alpha_max", alpha_max, False, False)
        if isinstance(arl, bool) or not isinstance(arl, (int, float)):
            raise TypeError(f"arl must be a number, got {arl!r}")
        if not (1.0 < arl < math.inf) or weighting not in ("uniform", "ht"):
            raise ValueError(f"bad arl={arl!r} or weighting={weighting!r}")
        self.q_min = _rate("q_min", q_min)
        self.arl, self.weighting = float(arl), weighting
        m0 = (reviewer or ReviewerNoiseModel()).null_obs_upper(alpha)
        self.m0 = min(1.0, m0 + _MARGIN)
        self._seen: set = set()
        self._slot: Dict[str, int] = {}
        self._q: Dict[str, float] = {}
        # One value per index, None while its review is pending.
        self._values: List[Optional[float]] = []
        self._uniform_q: Optional[float] = None
        self._done = 0
        self._done_logs = [-math.inf] * len(BET_FRACTIONS)
        self._done_max = self._log_stat = self._log_now = -math.inf

    def check_new(
        self, commit_id: object, sample_rate: object, sampled: object
    ) -> float:
        _check_id(commit_id, self._seen)
        if not isinstance(sampled, bool):
            raise TypeError(f"sampled must be a bool, got {sampled!r}")
        q = _rate("sample_rate", sample_rate)
        if self.weighting == "ht" and q < self.q_min:
            raise ValueError(f"sample_rate {q} is below q_min {self.q_min}")
        if self.weighting == "uniform" and self._uniform_q not in (None, q):
            raise ValueError("uniform weighting needs one sample rate; use 'ht'")
        return q

    def check_verdict(self, commit_id: object, flagged: object) -> int:
        flag = _check_flag(flagged)
        if commit_id not in self._q or self._values[self._slot[commit_id]] is not None:
            raise KeyError(f"{commit_id!r} has no pending review")
        return flag

    def observe_commit(self, commit_id: str, sample_rate: float, sampled: bool) -> None:
        q = self.check_new(commit_id, sample_rate, sampled)
        self._seen.add(commit_id)
        if self.weighting == "uniform":
            self._uniform_q = q
        if sampled:
            self._slot[commit_id] = len(self._values)
            self._q[commit_id] = q if self.weighting == "ht" else 1.0
            self._values.append(None)
        elif self.weighting == "ht":
            self._values.append(0.0)
        self._refresh()

    def record_verdict(self, commit_id: str, flagged: bool) -> None:
        flag = self.check_verdict(commit_id, flagged)
        self._values[self._slot[commit_id]] = flag / self._q[commit_id]
        self._refresh()

    def _step(self, logs: List[float], value: float) -> List[float]:
        # Per bet fraction: C_t = f_t * max(C_{t-1}, 1), in log space.
        return [
            _log1p_ratio(a, value - self.m0, self.m0) + max(c, 0.0)
            for a, c in zip(BET_FRACTIONS, logs)
        ]

    def _refresh(self) -> None:
        if self.m0 >= 1.0:
            return  # no rate above the null exists
        while self._done < len(self._values) and self._values[self._done] is not None:
            self._done_logs = self._step(self._done_logs, self._values[self._done])
            self._done_max = max(self._done_max, _log_mean_exp(self._done_logs))
            self._done += 1
        best, logs = self._done_max, self._done_logs
        for value in self._values[self._done :]:
            logs = self._step(logs, value or 0.0)
            best = max(best, _log_mean_exp(logs))
        self._log_stat = max(self._log_stat, best)
        self._log_now = _log_mean_exp(logs)

    @property
    def log_statistic(self) -> float:
        """Log of the latched alarm statistic; the alarm compares it."""
        return self._log_stat

    @property
    def log_current(self) -> float:
        return self._log_now

    @property
    def statistic(self) -> float:
        return _exp(self._log_stat)

    @property
    def current(self) -> float:
        """The CUSUM at the newest commit (pending as clean); it can fall."""
        return _exp(self._log_now)

    @property
    def alarmed(self) -> bool:
        return self._log_stat >= math.log(self.arl)


class GovernorMode(str, Enum):
    PROBATION = "PROBATION"
    THROTTLED = "THROTTLED"
    CERTIFIED_AUTO = "CERTIFIED_AUTO"
    HALTED_REQUALIFY = "HALTED_REQUALIFY"


@dataclass(frozen=True)
class GovernorDecision:
    commit_index: int
    mode: GovernorMode
    auto_sign_rate: float
    audit_sample_rate: float
    reason: str
    bounds: AuditBounds
    regression_statistic: float


class AutonomyGovernor:
    """Sets how much a workflow may auto-sign from sampled human verdicts.

    Precedence: ``HALTED_REQUALIFY`` (halt test reaches ``1/delta`` or the
    regression alarm fires; sticky until :meth:`requalify`), ``THROTTLED``
    (the current halt wealth or CUSUM, not the latched maximum, is past the
    square root of its threshold),
    ``CERTIFIED_AUTO`` (certify test reached ``1/delta`` with every pending
    review counted as a flag), else ``PROBATION``. Only the tests drive
    transitions, never the interval. The halt test's false-halt chance is at
    most ``delta``; the alarm's mean run length under the null is at least
    ``regression_arl`` commits. A caller passing ``sampled`` must draw it
    with probability :attr:`audit_sample_rate`. Sample rates are rounded up
    to the ``random()`` grid, so the governor's own coin has exactly that
    probability. A commit ID counts once for the governor's whole life,
    across :meth:`requalify`.
    """

    def __init__(
        self,
        alpha_max: float = 0.05,
        delta: float = 0.05,
        reviewer: Optional[ReviewerNoiseModel] = None,
        regression_arl: float = 10_000.0,
        base_sample_rate: float = 0.20,
        certified_sample_rate: float = 0.10,
        throttled_sample_rate: float = 0.50,
        probation_auto_sign_rate: float = 0.25,
        throttled_auto_sign_rate: float = 0.05,
        seed: Optional[int] = None,
    ) -> None:
        auto = {
            "probation": probation_auto_sign_rate,
            "throttled": throttled_auto_sign_rate,
        }
        rate = {"base": base_sample_rate, "certified": certified_sample_rate}
        rate["throttled"] = throttled_sample_rate
        auto = {k: _unit(f"{k}_auto_sign_rate", v, True, True) for k, v in auto.items()}
        rate = {k: _coin_rate(_rate(f"{k}_sample_rate", v)) for k, v in rate.items()}
        self._rates = {
            GovernorMode.PROBATION: (auto["probation"], rate["base"]),
            GovernorMode.THROTTLED: (auto["throttled"], rate["throttled"]),
            GovernorMode.CERTIFIED_AUTO: (1.0, rate["certified"]),
            GovernorMode.HALTED_REQUALIFY: (0.0, 1.0),
        }
        self._settings = (
            alpha_max,
            delta,
            reviewer,
            regression_arl,
            min(rate.values()),
        )
        self._rng = random.Random(seed)
        # IDs from earlier qualification periods; they can never count again.
        self._retired: set = set()
        self.auditor: Optional[RiskLimitingAuditor] = None
        self.requalify()

    def requalify(self) -> None:
        """Start over after the workflow is fixed and re-qualified. Commit IDs
        seen before stay rejected, so replaying them cannot re-certify."""
        if self.auditor is not None:
            self._retired |= self.auditor._seen | self.monitor._seen
        alpha_max, delta, reviewer, arl, q_min = self._settings
        self.auditor = RiskLimitingAuditor(alpha_max, delta, reviewer)
        self.monitor = RegressionMonitor(alpha_max, arl, reviewer, "ht", q_min)
        self.mode = GovernorMode.PROBATION
        self.history: List[GovernorDecision] = []

    @property
    def auto_sign_rate(self) -> float:
        return self._rates[self.mode][0]

    @property
    def audit_sample_rate(self) -> float:
        return self._rates[self.mode][1]

    def observe_signed_commit(
        self, commit_id: str, sampled: Optional[bool] = None
    ) -> Tuple[bool, GovernorDecision]:
        """Register a signed commit; return (sampled for review, decision)."""
        q = self.audit_sample_rate
        _check_id(commit_id, self._retired)
        self.auditor.check_new(commit_id, q, sampled)
        self.monitor.check_new(commit_id, q, bool(sampled))
        if sampled is None:
            sampled = self._rng.random() < q
        self.auditor.register_commit(commit_id, q, sampled)
        self.monitor.observe_commit(commit_id, q, sampled)
        return sampled, self.evaluate()

    def ingest_human_audit(self, commit_id: str, flagged: bool) -> GovernorDecision:
        """Record a reviewer's verdict for a sampled commit."""
        self.auditor.check_verdict(commit_id, flagged)
        self.monitor.check_verdict(commit_id, flagged)
        self.auditor.record_verdict(commit_id, flagged)
        self.monitor.record_verdict(commit_id, flagged)
        return self.evaluate()

    def evaluate(self) -> GovernorDecision:
        a, m, b = self.auditor, self.monitor, self.auditor.bounds()
        # Past the square root of each threshold, compared in log space.
        near_halt = b.log_e_halt_now >= -0.5 * math.log(a.delta)
        near_alarm = m.log_current >= 0.5 * math.log(m.arl)
        if self.mode is GovernorMode.HALTED_REQUALIFY or a.halted or m.alarmed:
            self.mode, reason = (
                GovernorMode.HALTED_REQUALIFY,
                "halted until re-qualified",
            )
        elif near_halt or near_alarm:
            self.mode, reason = GovernorMode.THROTTLED, "rate may be above alpha_max"
        elif a.certified:
            self.mode, reason = GovernorMode.CERTIFIED_AUTO, "rate shown <= alpha_max"
        else:
            self.mode, reason = GovernorMode.PROBATION, "collecting verdicts"
        reason += f" ({b.n_flagged} flagged of {b.n_resolved}, {b.n_pending} pending)"
        decision = GovernorDecision(
            a.total_commits, self.mode, *self._rates[self.mode], reason, b, m.statistic
        )
        self.history.append(decision)
        return decision
