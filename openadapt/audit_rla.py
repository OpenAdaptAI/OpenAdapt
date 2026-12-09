"""Risk-limiting sampled human audit and autonomy governor.

Signed commits are checked by people, not by a background database poller:

  - Reviewers spot-check a random sample (rate q in (0, 1]) of signed
    commits through the application's own screens.
  - Verdicts may arrive late (a pending audit queue), and reviewers make
    mistakes: false-negative rate eta_fn (missed silent errors) and
    false-positive rate eta_fp (false alarms).
  - Anytime-valid confidence sequences (CS) for the deployed silent error
    rate (SER) among signed commits, valid however often they are checked:
      1. Ville's inequality with an exact Beta-Binomial mixture e-process and
         a predictable betting martingale (Waudby-Smith & Ramdas, JRSS-B 2024)
         whose bet fractions don't depend on the tested mean, so its wealth
         is convex in that mean and the confidence set is an interval.
      2. Predictable plug-in empirical Bernstein CS (Howard et al. 2021;
         Waudby-Smith & Ramdas 2024).
      3. Fixed-sample Clopper-Pearson interval, for comparison only (it is
         NOT valid under continuous monitoring).
  - An autonomy governor widens auto-signing once the upper bound shows
    SER <= alpha_max, throttles auto-signing when SER looks elevated, and
    halts the workflow for re-qualification as soon as the e-process or the
    lower bound shows SER > alpha_max.

Assumptions the bounds rest on:

  - Which commits are sampled does not depend on whether they are wrong
    (the sampling coin is drawn before anyone knows the outcome).
  - Verdicts are counted in the order their commits were sampled, not the
    order they come back. A verdict that arrives before an earlier sampled
    commit's verdict is held until the earlier one arrives, so a reviewer
    who returns flagged commits faster than clean ones cannot push the
    count over a threshold. When one late verdict releases a batch, the
    bounds and the halt e-value are updated after each verdict in the
    batch, so a crossing partway through it still halts.
  - Given every earlier sampled verdict, each verdict's chance of being a
    flag is at most the rate under test (for halting) or at least it (for
    certifying). The bounds are about that rate, not a finite cohort.
  - With strict pending handling (the default), no certification is
    granted while any sampled commit still waits for a verdict.

Zero dependencies beyond the standard library and zero per-app logic.
:mod:`openadapt.audit_sample` re-exports the public names.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Mapping, Optional, Sequence, Tuple


class GovernorMode(str, Enum):
    """Operational autonomy state driven by anytime-valid SER bounds."""

    PROBATION = "PROBATION"
    CERTIFIED_AUTO = "CERTIFIED_AUTO"
    THROTTLED = "THROTTLED"
    HALTED_REQUALIFY = "HALTED_REQUALIFY"


class BoundMethod(str, Enum):
    """Anytime-valid confidence sequence family used by the governor."""

    BETTING_MIXTURE = "betting_mixture"
    PREDICTABLE_BETTING = "predictable_betting"
    EMPIRICAL_BERNSTEIN = "empirical_bernstein"


@dataclass(frozen=True)
class ReviewerNoiseModel:
    """Imperfect human reviewer observation channel.

    Given true silent error E in {0, 1} on a signed commit and human screen
    review verdict Y in {0, 1}:
      - eta_fn = P(Y = 0 | E = 1)  (human misses a real silent error)
      - eta_fp = P(Y = 1 | E = 0)  (human flags a correct commit as wrong)

    Because eta_fn + eta_fp < 1 is required for identifiability:
      p_obs = P(Y = 1) = eta_fp + (1 - eta_fn - eta_fp) * mu_true.

    For conservative safety certification (upper bound on mu_true):
      Using eta_fp_min (default 0.0) avoids understating true SER even if the
      reviewer makes fewer false alarms than estimated:
        mu_true <= (U_obs - eta_fp_min) / (1 - eta_fn - eta_fp_min).

    For conservative halt testing (lower bound on mu_true / H0: mu_true <= alpha):
      Under H0: mu_true <= alpha, the highest possible observed flag rate is:
        p_obs_max(alpha) = (1 - eta_fn_min) * alpha + eta_fp * (1 - alpha)
      where eta_fn_min = 0.0 is conservative against premature halting.
    """

    eta_fn: float = 0.0
    eta_fp: float = 0.0
    eta_fp_min: float = 0.0
    eta_fn_min: float = 0.0

    def __post_init__(self) -> None:
        for name, val in (
            ("eta_fn", self.eta_fn),
            ("eta_fp", self.eta_fp),
            ("eta_fp_min", self.eta_fp_min),
            ("eta_fn_min", self.eta_fn_min),
        ):
            if not (0.0 <= val < 0.5):
                raise ValueError(f"{name} must be in [0, 0.5), got {val}")
        if self.eta_fp_min > self.eta_fp + 1e-12:
            raise ValueError("eta_fp_min cannot exceed eta_fp")
        if self.eta_fn_min > self.eta_fn + 1e-12:
            raise ValueError("eta_fn_min cannot exceed eta_fn")
        if self.eta_fn + self.eta_fp >= 1.0:
            raise ValueError("eta_fn + eta_fp must be < 1.0 for identifiability")

    def point_estimate_true_ser(self, p_obs: float) -> float:
        """Debiased point estimate of true SER from observed flag rate."""
        denom = 1.0 - self.eta_fn - self.eta_fp
        return _clip01((p_obs - self.eta_fp) / denom)

    def upper_bound_true_ser(self, u_obs: float) -> float:
        """Conservative upper bound on true SER given upper bound on p_obs."""
        denom = 1.0 - self.eta_fn - self.eta_fp_min
        return _clip01(max(0.0, u_obs - self.eta_fp_min) / denom)

    def lower_bound_true_ser(self, l_obs: float) -> float:
        """Conservative lower bound on true SER given lower bound on p_obs."""
        denom = 1.0 - self.eta_fn_min - self.eta_fp
        return _clip01(max(0.0, l_obs - self.eta_fp) / denom)

    def null_obs_upper(self, alpha_max: float) -> float:
        """Maximum possible observed error rate when true SER <= alpha_max."""
        return _clip01(
            (1.0 - self.eta_fn_min) * alpha_max + self.eta_fp * (1.0 - alpha_max)
        )

    def null_obs_lower(self, alpha_max: float) -> float:
        """Minimum possible observed error rate when true SER >= alpha_max."""
        return _clip01(
            (1.0 - self.eta_fn) * alpha_max + self.eta_fp_min * (1.0 - alpha_max)
        )


@dataclass(frozen=True)
class ConfidenceInterval:
    """Confidence bounds for observed and debiased true SER."""

    method: str
    n_resolved: int
    n_errors: int
    n_pending: int
    alpha_delta: float
    obs_lower: float
    obs_upper: float
    true_lower: float
    true_upper: float
    true_point: float
    pending_worst_true_upper: float
    e_value_halt: float
    anytime_valid: bool


@dataclass
class PendingAudit:
    """An audited signed commit awaiting delayed human screen review."""

    commit_id: str
    submitted_at_commit: int
    sampling_prob: float
    metadata: Dict[str, object] = field(default_factory=dict)


@dataclass
class ResolvedAudit:
    """A completed human screen audit verdict."""

    commit_id: str
    submitted_at_commit: int
    resolved_at_commit: int
    human_flagged_error: bool
    sampling_prob: float
    delay_commits: int
    metadata: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class GovernorDecision:
    """Decision emitted by the AutonomyGovernor after each event."""

    commit_index: int
    mode: GovernorMode
    auto_sign_rate: float
    audit_sample_rate: float
    halted: bool
    certified: bool
    reason: str
    bounds: ConfidenceInterval


def _clip01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


# ---------------------------------------------------------------------------
# 1. Exact Beta-Binomial Mixture E-Process (Ville's Inequality)
# ---------------------------------------------------------------------------


def beta_binomial_log_evalue(
    n: int,
    k: int,
    m: float,
    prior_a: float = 0.5,
    prior_b: float = 0.5,
) -> float:
    """Exact log e-value for H0: E[X_i | F_{i-1}] = m using Beta(a, b) mixture.

    M_n(m) = integral_0^1 [p^k (1-p)^{n-k} / (m^k (1-m)^{n-k})] Beta(p; a, b) dp
           = B(a + k, b + n - k) / (B(a, b) * m^k * (1 - m)^{n - k}).

    Because each p-point likelihood ratio is a nonnegative martingale with
    expectation 1 under Bernoulli(m), their Beta(a, b) mixture is an exact
    nonnegative martingale with E_m[M_n(m)] = 1. By Ville's inequality:
        P_m(exists n >= 1 : M_n(m) >= 1 / delta) <= delta.
    """
    if n <= 0:
        return 0.0
    if not (0 <= k <= n):
        raise ValueError(f"k={k} must be in [0, n={n}]")
    if m <= 0.0:
        return math.inf if k > 0 else 0.0
    if m >= 1.0:
        return math.inf if k < n else 0.0

    log_beta_post = (
        math.lgamma(prior_a + k)
        + math.lgamma(prior_b + n - k)
        - math.lgamma(prior_a + prior_b + n)
    )
    log_beta_prior = (
        math.lgamma(prior_a) + math.lgamma(prior_b) - math.lgamma(prior_a + prior_b)
    )
    log_null = (k * math.log(m) if k > 0 else 0.0) + (
        (n - k) * math.log(1.0 - m) if (n - k) > 0 else 0.0
    )
    return (log_beta_post - log_beta_prior) - log_null


def one_sided_halt_evalue_mixture(
    n: int,
    k: int,
    m0: float,
    grid_points: Sequence[float] = (0.05, 0.10, 0.20, 0.35, 0.50, 0.70, 0.85, 0.95),
) -> float:
    """One-sided anytime-valid e-value testing H0: p_obs <= m0 (for halting).

    Constructs an exact finite mixture over alternatives p_j > m0. For every
    p_j > m0, the likelihood ratio L_n(p_j; m0) = (p_j/m0)^k ((1-p_j)/(1-m0))^{n-k}
    is a supermartingale for ALL p <= m0 (since p_j > m0 implies the ratio
    is strictly increasing in X_i, so E_p[L_1] <= E_{m0}[L_1] = 1).
    Therefore any convex mixture over {p_j > m0} is an exact supermartingale
    for the composite null H0: p <= m0, and satisfies Ville's inequality:
        sup_{p <= m0} P_p(exists n >= 1 : E_n >= 1 / delta) <= delta.
    """
    for p in grid_points:
        if not (0.0 < p < 1.0):
            raise ValueError(f"grid point {p} must be in (0, 1)")
    if n <= 0:
        return 1.0
    if m0 >= 1.0:
        return 1.0
    if m0 <= 0.0:
        return math.inf if k > 0 else 1.0

    # Every alternative must sit strictly between m0 and 1: one at or below
    # m0 bets on clean verdicts and would halt a perfect workflow.
    alts = [p for p in grid_points if m0 + 1e-6 < p < 1.0]
    # Steps just above m0 so small excesses are also caught fast
    for mult in (1.5, 2.0, 3.0):
        cand = min(0.99, m0 * mult + 0.01)
        if m0 + 1e-6 < cand < 1.0:
            alts.append(cand)
    if not alts:
        mid = 0.5 * (m0 + 1.0)
        if not (m0 < mid < 1.0):
            # m0 is the last float below 1: no rate above it is representable,
            # so nothing can be shown to exceed it. A neutral e-value never
            # halts and never raises.
            return 1.0
        alts = [mid]

    log_terms: List[float] = []
    for p in alts:
        lt = (k * math.log(p / m0) if k > 0 else 0.0) + (
            (n - k) * math.log((1.0 - p) / (1.0 - m0)) if (n - k) > 0 else 0.0
        )
        log_terms.append(lt)
    max_lt = max(log_terms)
    log_mix = max_lt + math.log(
        sum(math.exp(lt - max_lt) for lt in log_terms) / len(alts)
    )
    return math.exp(min(log_mix, 700.0))


def one_sided_certify_evalue_mixture(
    n: int,
    k: int,
    m0: float,
) -> float:
    """One-sided anytime-valid e-value testing H0: p_obs >= m0 (for certifying).

    Uses a convex mixture over alternatives p_j < m0. For every p_j < m0,
    L_n(p_j; m0) is strictly decreasing in X_i, hence a supermartingale for ALL
    p >= m0. Crossing 1/delta certifies p_obs < m0 with anytime error <= delta.
    """
    if n <= 0:
        return 1.0
    if m0 <= 0.0:
        return 1.0
    if m0 >= 1.0:
        return math.inf if k < n else 1.0

    # Put mass at p=0 (maximal power when k=0) and points below m0
    alts = [0.0] + [m0 * frac for frac in (0.05, 0.15, 0.30, 0.50, 0.70, 0.85)]
    log_terms: List[float] = []
    for p in alts:
        if p == 0.0:
            if k == 0:
                log_terms.append(-n * math.log(1.0 - m0))
            else:
                log_terms.append(-math.inf)
        else:
            lt = (k * math.log(p / m0) if k > 0 else 0.0) + (
                (n - k) * math.log((1.0 - p) / (1.0 - m0)) if (n - k) > 0 else 0.0
            )
            log_terms.append(lt)
    max_lt = max(log_terms)
    if max_lt == -math.inf:
        return 0.0
    log_mix = max_lt + math.log(
        sum(math.exp(lt - max_lt) for lt in log_terms if lt > -math.inf) / len(alts)
    )
    return math.exp(min(log_mix, 700.0))


def betting_mixture_cs(
    n: int,
    k: int,
    delta: float = 0.05,
    prior_a: float = 0.5,
    prior_b: float = 0.5,
) -> Tuple[float, float]:
    """Anytime-valid confidence sequence [L_n, U_n] via Beta-Binomial mixture.

    Inverts M_n(m) < 1 / delta over m in [0, 1]. Because log M_n(m) is strictly
    convex in m (its minimum is at m = k/n), the acceptance region
    {m : log M_n(m) < log(1/delta)} is a single contiguous interval [L_n, U_n].
    """
    if n <= 0:
        return (0.0, 1.0)
    if not (0.0 < delta < 1.0):
        raise ValueError(f"delta must be in (0, 1), got {delta}")

    thresh = math.log(1.0 / delta)
    phat = k / n

    # Lower bound: bisect in [0, phat]
    if k == 0:
        lower = 0.0
    else:
        lo, hi = 0.0, phat
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if beta_binomial_log_evalue(n, k, mid, prior_a, prior_b) >= thresh:
                lo = mid
            else:
                hi = mid
        lower = lo

    # Upper bound: bisect in [phat, 1]
    if k == n:
        upper = 1.0
    else:
        lo, hi = phat, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if beta_binomial_log_evalue(n, k, mid, prior_a, prior_b) >= thresh:
                hi = mid
            else:
                lo = mid
        upper = hi

    return (_clip01(lower), _clip01(upper))


# ---------------------------------------------------------------------------
# 2. Predictable Betting Martingale CS (Waudby-Smith & Ramdas 2024)
# ---------------------------------------------------------------------------


# Constant bet fractions mixed into each side of the betting wealth.
_BET_FRACTIONS: Tuple[float, ...] = (0.02, 0.05, 0.10, 0.20, 0.35, 0.50, 0.75)


def _log_mean_exp(logs: Sequence[float]) -> float:
    mx = max(logs)
    if mx == -math.inf:
        return -math.inf
    return mx + math.log(sum(math.exp(v - mx) for v in logs) / len(logs))


def predictable_betting_wealth(
    outcomes: Sequence[int],
    m: float,
    direction: str = "two_sided",
    c_cap: float = 0.75,
) -> float:
    """Evaluate predictable betting wealth K_n(m) (Ville's inequality).

    Each side mixes bets whose *fractions* never depend on ``m``: a fixed
    grid of constant fractions plus one predictable plug-in fraction that
    depends only on outcomes[:t-1]. The fraction ``a`` turns into the bet
    ``lambda = a / m`` for X > m and ``gamma = a / (1 - m)`` for X < m, so
    every factor stays positive (``a <= c_cap < 1``) and K_t(m) is a
    nonnegative martingale under E[X_t | F_{t-1}] = m.

    With fractions free of ``m``, each factor of the X > m side is positive,
    convex and nonincreasing in ``m`` (``1 - a + a x / m``), and each factor
    of the X < m side is positive, convex and nondecreasing
    (``1 + a (m - x) / (1 - m)``). A product of such factors keeps those
    properties, so K_n(m) is convex in ``m`` and {m : K_n(m) < 1 / delta}
    is an interval: :func:`predictable_betting_cs` inverts it exactly.

    For direction == "two_sided", K_t(m) = 0.5 * K_t^+(m) + 0.5 * K_t^-(m).
    """
    if not outcomes:
        return 1.0
    if m <= 0.0:
        return math.inf if any(x > 0 for x in outcomes) else 1.0
    if m >= 1.0:
        return math.inf if any(x < 1 for x in outcomes) else 1.0
    if not (0.0 < c_cap < 1.0):
        raise ValueError(f"c_cap must be in (0, 1), got {c_cap}")

    n = len(outcomes)
    k = sum(1 for x in outcomes if x)
    up = 1.0 / m - 1.0  # x / m - 1 at x = 1
    down = m / (1.0 - m)  # (m - x) / (1 - m) at x = 0
    fracs = [min(f, c_cap) for f in _BET_FRACTIONS]
    # Constant fractions have a closed form in (n, k).
    logs_pos = [k * math.log1p(a * up) + (n - k) * math.log1p(-a) for a in fracs]
    logs_neg = [(n - k) * math.log1p(a * down) + k * math.log1p(-a) for a in fracs]

    # Plug-in fractions from the past mean only: bet on flags in proportion
    # to the flag rate seen so far, and on clean verdicts in proportion to
    # the clean rate.
    log_kp = 0.0
    log_km = 0.0
    s_prev = 0.0
    for idx, x in enumerate(outcomes):
        mu_hat = (s_prev + 0.5) / (idx + 1)
        a_pos = min(c_cap, mu_hat)
        a_neg = min(c_cap, 1.0 - mu_hat)
        if x:
            log_kp += math.log1p(a_pos * up)
            log_km += math.log1p(-a_neg)
        else:
            log_kp += math.log1p(-a_pos)
            log_km += math.log1p(a_neg * down)
        s_prev += x
    logs_pos.append(log_kp)
    logs_neg.append(log_km)

    lp = _log_mean_exp(logs_pos)
    lm = _log_mean_exp(logs_neg)
    if direction == "upper_exceeds":  # testing H0: mu <= m (halt)
        return math.exp(min(lp, 700.0))
    if direction == "lower_below":  # testing H0: mu >= m (certify)
        return math.exp(min(lm, 700.0))
    return math.exp(min(_log_mean_exp([lp, lm]), 700.0))


def predictable_betting_cs(
    outcomes: Sequence[int],
    delta: float = 0.05,
    grid_size: int = 200,
) -> Tuple[float, float]:
    """Anytime-valid confidence sequence via the predictable betting wealth.

    Returns {m in [0, 1] : K_n(m) < 1 / delta}. K_n is convex in ``m``
    (:func:`predictable_betting_wealth`), so that set is an interval: a
    golden-section search finds its lowest point and bisection finds each
    endpoint, returning the rejected side of the final bracket so the
    interval is never narrower than the true set. ``grid_size`` sets the
    starting grid for the lowest point.
    """
    n = len(outcomes)
    if n == 0:
        return (0.0, 1.0)
    if not (0.0 < delta < 1.0):
        raise ValueError(f"delta must be in (0, 1), got {delta}")

    thresh = 1.0 / delta

    def wealth(m: float) -> float:
        return predictable_betting_wealth(outcomes, m)

    # Start the search for the lowest point from the best grid point (a
    # convex function is lowest within one grid step of it).
    grid = [i / grid_size for i in range(1, grid_size)]
    phat = sum(outcomes) / n
    if 0.0 < phat < 1.0:
        grid.append(phat)
    best = min(grid, key=wealth)
    step = 1.0 / grid_size
    a, b = max(0.0, best - step), min(1.0, best + step)
    golden = (math.sqrt(5.0) - 1.0) / 2.0
    for _ in range(60):
        c = b - golden * (b - a)
        d = a + golden * (b - a)
        if wealth(c) <= wealth(d):
            b = d
        else:
            a = c
    m_star = min((best, 0.5 * (a + b)), key=wealth)
    if not wealth(m_star) < thresh:
        # Every mean is rejected (probability at most delta under the
        # null). Report the whole range rather than an empty or one-point
        # set that claims no uncertainty.
        return (0.0, 1.0)

    if wealth(0.0) < thresh:
        lower = 0.0
    else:
        a, b = 0.0, m_star  # rejected, accepted
        for _ in range(60):
            mid = 0.5 * (a + b)
            if wealth(mid) < thresh:
                b = mid
            else:
                a = mid
        lower = a

    if wealth(1.0) < thresh:
        upper = 1.0
    else:
        a, b = m_star, 1.0  # accepted, rejected
        for _ in range(60):
            mid = 0.5 * (a + b)
            if wealth(mid) < thresh:
                a = mid
            else:
                b = mid
        upper = b

    return (_clip01(lower), _clip01(upper))


# ---------------------------------------------------------------------------
# 3. Waudby-Smith & Ramdas (2024) Predictable Plug-In Empirical Bernstein CS
# ---------------------------------------------------------------------------


def _psi_e(lam: float) -> float:
    return -math.log(1.0 - lam) - lam


def empirical_bernstein_cs(
    outcomes: Sequence[int],
    delta: float = 0.05,
    c_cap: float = 0.5,
    running_intersection: bool = True,
) -> Tuple[float, float]:
    """Anytime-valid predictable plug-in Empirical Bernstein CS (WSR 2024, Thm 2).

    For X_i in [0, 1] and predictable mu_hat_i in [0, 1], lambda_i in (0, c_cap]:
      E[exp(lambda_i (mu - X_i) - (X_i - mu_hat_i)^2 psi_E(lambda_i)) | F_{i-1}] <= 1
    and symmetrically for (X_i - mu). Taking the running intersection across
    t = 1..n preserves strict anytime validity at level 1 - delta.

    With ``running_intersection=False`` only the bound at time n is returned,
    for a hypothetical stream whose last outcomes must not be hidden behind
    an earlier, tighter bound.
    """
    if not outcomes:
        return (0.0, 1.0)
    if not (0.0 < delta < 1.0):
        raise ValueError(f"delta must be in (0, 1), got {delta}")
    if not (0.0 < c_cap < 1.0):
        raise ValueError(f"c_cap must be in (0, 1), got {c_cap}")

    log_term = math.log(2.0 / delta)
    s_prev = 0.0
    v_sum = 0.0
    sum_lam = 0.0
    sum_lam_x = 0.0
    sum_v_psi = 0.0

    best_lower = 0.0
    best_upper = 1.0

    for idx, x in enumerate(outcomes):
        t = idx + 1
        mu_hat = (0.5 + s_prev) / t
        var_hat = (0.25 + v_sum) / t
        lam = min(
            c_cap, math.sqrt((2.0 * log_term) / (var_hat * t * math.log(t + 1.0)))
        )

        sq_err = (x - mu_hat) ** 2
        sum_lam += lam
        sum_lam_x += lam * x
        sum_v_psi += sq_err * _psi_e(lam)

        center = sum_lam_x / sum_lam
        margin = (log_term + sum_v_psi) / sum_lam

        if running_intersection:
            best_lower = max(best_lower, _clip01(center - margin))
            best_upper = min(best_upper, _clip01(center + margin))
        else:
            best_lower = _clip01(center - margin)
            best_upper = _clip01(center + margin)

        s_prev += x
        v_sum += sq_err

    if best_lower > best_upper:
        mid = 0.5 * (best_lower + best_upper)
        return (mid, mid)
    return (best_lower, best_upper)


# ---------------------------------------------------------------------------
# 4. Fixed-Sample Clopper-Pearson Exact Binomial CI (Comparison Baseline)
# ---------------------------------------------------------------------------


def _binom_cdf(k: int, n: int, p: float) -> float:
    """Exact P(Bin(n, p) <= k) in pure Python using log-space summation."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    log_p = math.log(p)
    log_q = math.log(1.0 - p)
    lg_n1 = math.lgamma(n + 1)
    total = 0.0
    for i in range(k + 1):
        lp = (
            lg_n1
            - math.lgamma(i + 1)
            - math.lgamma(n - i + 1)
            + i * log_p
            + (n - i) * log_q
        )
        if lp > -745.0:
            total += math.exp(lp)
    return _clip01(total)


def clopper_pearson_ci(n: int, k: int, delta: float = 0.05) -> Tuple[float, float]:
    """Fixed-sample exact two-sided Clopper-Pearson (1 - delta) CI.

    WARNING: Valid ONLY at a pre-fixed sample size n, NOT under continuous
    sequential monitoring / peeking. Included strictly for comparison against
    the anytime-valid confidence sequences above.
    """
    if n <= 0:
        return (0.0, 1.0)
    if not (0 <= k <= n):
        raise ValueError(f"k={k} must be in [0, n={n}]")
    if not (0.0 < delta < 1.0):
        raise ValueError(f"delta must be in (0, 1), got {delta}")

    half = delta / 2.0

    # Lower bound: P(Bin(n, p_lo) >= k) = half  <=>  1 - CDF(k-1; n, p_lo) = half
    if k == 0:
        lower = 0.0
    else:
        lo, hi = 0.0, k / n
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            tail_ge_k = 1.0 - _binom_cdf(k - 1, n, mid)
            if tail_ge_k < half:
                lo = mid
            else:
                hi = mid
        lower = lo

    # Upper bound: P(Bin(n, p_hi) <= k) = half
    if k == n:
        upper = 1.0
    else:
        lo, hi = k / n, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if _binom_cdf(k, n, mid) > half:
                lo = mid
            else:
                hi = mid
        upper = hi

    return (_clip01(lower), _clip01(upper))


# ---------------------------------------------------------------------------
# 5. Non-Omniscient Risk-Limiting Audit Tracker & Autonomy Governor
# ---------------------------------------------------------------------------


class RiskLimitingAuditor:
    """Tracks signed commits, sampled human audits, delays, and anytime-valid CS."""

    def __init__(
        self,
        alpha_max: float = 0.05,
        delta: float = 0.05,
        reviewer: Optional[ReviewerNoiseModel] = None,
        method: BoundMethod = BoundMethod.BETTING_MIXTURE,
        seed: Optional[int] = None,
    ) -> None:
        if not (0.0 < alpha_max < 1.0):
            raise ValueError(f"alpha_max must be in (0, 1), got {alpha_max}")
        if not (0.0 < delta < 1.0):
            raise ValueError(f"delta must be in (0, 1), got {delta}")
        self.alpha_max = alpha_max
        self.delta = delta
        self.reviewer = reviewer or ReviewerNoiseModel()
        self.method = method
        self._rng = random.Random(seed)

        self.total_signed_commits: int = 0
        # Sampled commits with no verdict yet.
        self.pending: Dict[str, PendingAudit] = {}
        # Verdicts counted so far, in the order their commits were sampled.
        self.resolved: List[ResolvedAudit] = []
        # Verdicts that arrived before an earlier sampled commit's verdict;
        # they are counted once every earlier one is in.
        self.held: Dict[str, ResolvedAudit] = {}
        self._seen_ids: set = set()
        self._sample_order: List[str] = []
        self._next_in_order: int = 0
        self._outcomes: List[int] = []
        self._running_obs_lower: float = 0.0
        self._running_obs_upper: float = 1.0
        # Largest halt e-value over every counted prefix: by Ville's
        # inequality the e-process may be stopped at its first crossing.
        self._max_e_halt: float = 1.0

    def register_signed_commit(
        self,
        commit_id: str,
        sample_rate: float,
        metadata: Optional[Dict[str, object]] = None,
        force_sample: Optional[bool] = None,
    ) -> bool:
        """Record a new signed commit and decide whether to route it for human audit."""
        if not (0.0 < sample_rate <= 1.0):
            raise ValueError(f"sample_rate must be in (0, 1], got {sample_rate}")
        # A commit counts once: replaying one clean commit must not add
        # clean verdicts.
        if commit_id in self._seen_ids:
            raise ValueError(f"Duplicate commit_id: {commit_id}")
        if force_sample is not None and not isinstance(force_sample, bool):
            raise TypeError(f"force_sample must be a bool, got {force_sample!r}")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError(f"metadata must be a mapping, got {type(metadata)!r}")
        # Everything is checked and built before any state changes, so a
        # rejected call leaves the queue, counters and sample order intact.
        sampled = (
            force_sample
            if force_sample is not None
            else (self._rng.random() < sample_rate)
        )
        audit = PendingAudit(
            commit_id=commit_id,
            submitted_at_commit=self.total_signed_commits + 1,
            sampling_prob=sample_rate,
            metadata=dict(metadata or {}),
        )
        self._seen_ids.add(commit_id)
        self.total_signed_commits += 1
        if sampled:
            self._sample_order.append(commit_id)
            self.pending[commit_id] = audit
        return sampled

    def record_human_verdict(
        self,
        commit_id: str,
        human_flagged_error: bool,
        resolved_at_commit: Optional[int] = None,
    ) -> ResolvedAudit:
        """Ingest a (possibly delayed) human screen-check verdict for a sampled commit.

        The verdict is counted once the verdicts of every commit sampled
        before it are in; until then it is held and still counts as pending.
        """
        if commit_id not in self.pending:
            raise KeyError(f"commit_id {commit_id!r} is not in pending audit queue")
        if isinstance(human_flagged_error, bool):
            flagged = human_flagged_error
        elif isinstance(human_flagged_error, int) and human_flagged_error in (0, 1):
            flagged = bool(human_flagged_error)
        else:
            raise TypeError(
                f"human_flagged_error must be a bool, got {human_flagged_error!r}"
            )
        item = self.pending[commit_id]
        now = (
            resolved_at_commit
            if resolved_at_commit is not None
            else self.total_signed_commits
        )
        if isinstance(now, bool) or not isinstance(now, int):
            raise TypeError(f"resolved_at_commit must be an int, got {now!r}")
        if now < item.submitted_at_commit:
            raise ValueError(
                f"resolved_at_commit {now} precedes submission at "
                f"{item.submitted_at_commit}"
            )
        delay = now - item.submitted_at_commit
        rec = ResolvedAudit(
            commit_id=commit_id,
            submitted_at_commit=item.submitted_at_commit,
            resolved_at_commit=now,
            human_flagged_error=flagged,
            sampling_prob=item.sampling_prob,
            delay_commits=delay,
            metadata=item.metadata,
        )
        del self.pending[commit_id]
        self.held[commit_id] = rec
        while self._next_in_order < len(self._sample_order):
            ready = self.held.pop(self._sample_order[self._next_in_order], None)
            if ready is None:
                break
            self.resolved.append(ready)
            self._outcomes.append(1 if ready.human_flagged_error else 0)
            self._next_in_order += 1
            # A late verdict can release many at once. Each newly counted
            # prefix updates the bounds and the halt e-value in sample order,
            # so a crossing partway through the batch is not skipped.
            self._update_bounds()
        return rec

    def _update_bounds(self) -> None:
        """Fold the bounds of the counted prefix into the running
        intersection and the running maximum of the halt e-value."""
        n = len(self._outcomes)
        if n == 0:
            return
        obs_lo, obs_hi = self._raw_obs_bounds(self._outcomes)
        self._running_obs_lower = max(self._running_obs_lower, obs_lo)
        self._running_obs_upper = min(self._running_obs_upper, obs_hi)
        m0_halt = self.reviewer.null_obs_upper(self.alpha_max)
        e_halt = one_sided_halt_evalue_mixture(n, sum(self._outcomes), m0_halt)
        self._max_e_halt = max(self._max_e_halt, e_halt)

    @property
    def n_awaiting(self) -> int:
        """Sampled commits whose verdict is not counted yet (no verdict, or
        one held behind an earlier sampled commit)."""
        return len(self.pending) + len(self.held)

    def _final_obs_upper(self, outcomes: Sequence[int]) -> float:
        """The upper bound at the end of ``outcomes`` alone, without a running
        intersection that would keep an earlier, tighter bound."""
        if self.method == BoundMethod.EMPIRICAL_BERNSTEIN:
            return empirical_bernstein_cs(
                outcomes, delta=self.delta, running_intersection=False
            )[1]
        return self._raw_obs_bounds(outcomes)[1]

    def _raw_obs_bounds(self, outcomes: Sequence[int]) -> Tuple[float, float]:
        n = len(outcomes)
        k = sum(outcomes)
        if self.method == BoundMethod.BETTING_MIXTURE:
            return betting_mixture_cs(n, k, delta=self.delta)
        if self.method == BoundMethod.PREDICTABLE_BETTING:
            return predictable_betting_cs(outcomes, delta=self.delta)
        if self.method == BoundMethod.EMPIRICAL_BERNSTEIN:
            return empirical_bernstein_cs(outcomes, delta=self.delta)
        raise ValueError(f"Unknown method: {self.method}")

    def current_bounds(self) -> ConfidenceInterval:
        """Compute current anytime-valid observed and debiased true SER bounds."""
        n = len(self._outcomes)
        k = sum(self._outcomes)
        n_pending = self.n_awaiting

        obs_lo, obs_hi = 0.0, 1.0
        # Running intersection over every counted prefix (updated as each
        # verdict is counted) preserves anytime validity for all CS methods
        if n > 0:
            if self._running_obs_lower > self._running_obs_upper:
                mid = 0.5 * (self._running_obs_lower + self._running_obs_upper)
                obs_lo, obs_hi = mid, mid
            else:
                obs_lo, obs_hi = self._running_obs_lower, self._running_obs_upper

        p_obs_hat = (k / n) if n > 0 else 0.0
        true_lo = self.reviewer.lower_bound_true_ser(obs_lo)
        true_hi = self.reviewer.upper_bound_true_ser(obs_hi)
        true_pt = self.reviewer.point_estimate_true_ser(p_obs_hat)

        # Pending-adjusted upper bound: what if every pending audit is an
        # error? Computed at the end of that stream, never kept down by the
        # clean prefix's tighter bound.
        if n_pending > 0:
            worst_outcomes = self._outcomes + [1] * n_pending
            worst_obs_hi = self._final_obs_upper(worst_outcomes)
            pending_worst_true_hi = max(
                true_hi, self.reviewer.upper_bound_true_ser(worst_obs_hi)
            )
        else:
            pending_worst_true_hi = true_hi

        # One-sided exact anytime-valid e-value for H0: mu_true <= alpha_max
        e_halt = self._max_e_halt

        return ConfidenceInterval(
            method=self.method.value,
            n_resolved=n,
            n_errors=k,
            n_pending=n_pending,
            alpha_delta=self.delta,
            obs_lower=obs_lo,
            obs_upper=obs_hi,
            true_lower=true_lo,
            true_upper=true_hi,
            true_point=true_pt,
            pending_worst_true_upper=pending_worst_true_hi,
            e_value_halt=e_halt,
            anytime_valid=True,
        )

    def comparison_bounds(self) -> Dict[str, ConfidenceInterval]:
        """Compute all three methods + fixed-sample Clopper-Pearson side by side."""
        n = len(self._outcomes)
        k = sum(self._outcomes)
        n_pending = self.n_awaiting
        m0_halt = self.reviewer.null_obs_upper(self.alpha_max)
        e_halt = one_sided_halt_evalue_mixture(n, k, m0_halt)
        p_obs_hat = (k / n) if n > 0 else 0.0
        true_pt = self.reviewer.point_estimate_true_ser(p_obs_hat)

        out: Dict[str, ConfidenceInterval] = {}
        specs = [
            ("betting_mixture", betting_mixture_cs(n, k, self.delta), True),
            (
                "predictable_betting",
                predictable_betting_cs(self._outcomes, self.delta),
                True,
            ),
            (
                "empirical_bernstein",
                empirical_bernstein_cs(self._outcomes, self.delta),
                True,
            ),
            ("clopper_pearson_fixed_n", clopper_pearson_ci(n, k, self.delta), False),
        ]
        for name, (olo, ohi), is_anytime in specs:
            out[name] = ConfidenceInterval(
                method=name,
                n_resolved=n,
                n_errors=k,
                n_pending=n_pending,
                alpha_delta=self.delta,
                obs_lower=olo,
                obs_upper=ohi,
                true_lower=self.reviewer.lower_bound_true_ser(olo),
                true_upper=self.reviewer.upper_bound_true_ser(ohi),
                true_point=true_pt,
                pending_worst_true_upper=self.reviewer.upper_bound_true_ser(ohi),
                e_value_halt=e_halt,
                anytime_valid=is_anytime,
            )
        return out


class AutonomyGovernor:
    """Risk-Limiting Autonomy Governor driven by non-omniscient human spot-checks.

    Controls two runtime knobs for a wrapped workflow:
      1. `auto_sign_rate` in [0.0, 1.0]: fraction of agent commits eligible to
         auto-sign (remaining fraction routed to before-commit human PrepareCard).
      2. `audit_sample_rate` in (0.0, 1.0]: fraction of auto-signed commits
         selected for post-commit human screen spot-check.

    Safety guarantees:
      - Halts (`auto_sign_rate = 0.0`, `mode = HALTED_REQUALIFY`) immediately
        when the one-sided anytime-valid e-process crosses `1 / delta` OR the
        anytime-valid lower bound on true SER exceeds `alpha_max`.
      - Certifies (`mode = CERTIFIED_AUTO`, `auto_sign_rate -> 1.0`,
        `audit_sample_rate -> min_sample_rate`) only when the anytime-valid
        upper bound on true SER falls at or below `alpha_max`. With
        `strict_pending_for_cert=True` (the default) no certification is
        granted while any sampled commit still awaits a counted verdict.
      - Throttles (`mode = THROTTLED`) whenever the debiased empirical SER
        exceeds `alpha_max` or the upper bound is far above `alpha_max` with
        observed errors, raising `audit_sample_rate` and scaling down
        `auto_sign_rate` proportionally to `alpha_max / true_upper`.
    """

    def __init__(
        self,
        alpha_max: float = 0.05,
        delta: float = 0.05,
        base_sample_rate: float = 0.20,
        min_sample_rate: float = 0.10,
        throttled_sample_rate: float = 0.50,
        initial_auto_sign_rate: float = 0.25,
        min_auto_sign_rate: float = 0.05,
        reviewer: Optional[ReviewerNoiseModel] = None,
        method: BoundMethod = BoundMethod.BETTING_MIXTURE,
        strict_pending_for_cert: bool = True,
        seed: Optional[int] = None,
    ) -> None:
        self.auditor = RiskLimitingAuditor(
            alpha_max=alpha_max,
            delta=delta,
            reviewer=reviewer,
            method=method,
            seed=seed,
        )
        self.alpha_max = alpha_max
        self.delta = delta
        self.base_sample_rate = base_sample_rate
        self.min_sample_rate = min(min_sample_rate, base_sample_rate)
        self.throttled_sample_rate = max(throttled_sample_rate, base_sample_rate)
        self.initial_auto_sign_rate = initial_auto_sign_rate
        self.min_auto_sign_rate = min_auto_sign_rate
        self.strict_pending_for_cert = strict_pending_for_cert

        self.mode: GovernorMode = GovernorMode.PROBATION
        self.auto_sign_rate: float = initial_auto_sign_rate
        self.audit_sample_rate: float = base_sample_rate
        self.halted: bool = False
        self.halt_commit_index: Optional[int] = None
        self.halt_resolved_audits: Optional[int] = None
        self.certified_commit_index: Optional[int] = None
        self.certified_resolved_audits: Optional[int] = None
        self.history: List[GovernorDecision] = []

    def observe_signed_commit(
        self,
        commit_id: str,
        metadata: Optional[Dict[str, object]] = None,
        force_sample: Optional[bool] = None,
    ) -> Tuple[bool, GovernorDecision]:
        """Register an auto-signed commit and return (sampled_for_audit, decision)."""
        sampled = self.auditor.register_signed_commit(
            commit_id=commit_id,
            sample_rate=self.audit_sample_rate,
            metadata=metadata,
            force_sample=force_sample,
        )
        decision = self.evaluate()
        return sampled, decision

    def ingest_human_audit(
        self,
        commit_id: str,
        human_flagged_error: bool,
        resolved_at_commit: Optional[int] = None,
    ) -> GovernorDecision:
        """Ingest a delayed human audit verdict and update autonomy controls."""
        self.auditor.record_human_verdict(
            commit_id=commit_id,
            human_flagged_error=human_flagged_error,
            resolved_at_commit=resolved_at_commit,
        )
        return self.evaluate()

    def evaluate(self) -> GovernorDecision:
        """Recompute anytime-valid bounds and transition autonomy mode."""
        bounds = self.auditor.current_bounds()
        idx = self.auditor.total_signed_commits
        halt_threshold = 1.0 / self.delta

        # Sticky HALT until explicit operator re-qualification
        if self.halted:
            dec = GovernorDecision(
                commit_index=idx,
                mode=GovernorMode.HALTED_REQUALIFY,
                auto_sign_rate=0.0,
                audit_sample_rate=1.0,
                halted=True,
                certified=False,
                reason="Workflow halted pending re-qualification.",
                bounds=bounds,
            )
            self.history.append(dec)
            return dec

        # 1. Risk-limiting HALT check (anytime-valid proof that true SER > alpha_max)
        if bounds.e_value_halt >= halt_threshold or bounds.true_lower > self.alpha_max:
            self.halted = True
            self.mode = GovernorMode.HALTED_REQUALIFY
            self.auto_sign_rate = 0.0
            self.audit_sample_rate = 1.0
            self.halt_commit_index = idx
            self.halt_resolved_audits = bounds.n_resolved
            reason = (
                f"HALT: anytime-valid SER bound exceeded alpha_max={self.alpha_max:.3f} "
                f"(e_halt={bounds.e_value_halt:.2f} >= {halt_threshold:.1f}, "
                f"true_lower={bounds.true_lower:.3f}, "
                f"errors={bounds.n_errors}/{bounds.n_resolved})."
            )
            dec = GovernorDecision(
                commit_index=idx,
                mode=self.mode,
                auto_sign_rate=self.auto_sign_rate,
                audit_sample_rate=self.audit_sample_rate,
                halted=True,
                certified=False,
                reason=reason,
                bounds=bounds,
            )
            self.history.append(dec)
            return dec

        # 2. Certification check (anytime-valid proof that true SER <= alpha_max)
        cert_upper = (
            bounds.pending_worst_true_upper
            if self.strict_pending_for_cert
            else bounds.true_upper
        )
        # Also allow one-sided certification e-process for tighter zero-error cert
        m0_cert = self.auditor.reviewer.null_obs_lower(self.alpha_max)
        e_cert = one_sided_certify_evalue_mixture(
            bounds.n_resolved, bounds.n_errors, m0_cert
        )
        cert_via_e = e_cert >= halt_threshold
        # An unresolved review could be an error; a strict governor waits for
        # it rather than certify on the verdicts that happened to come back.
        pending_blocks = self.strict_pending_for_cert and bounds.n_pending > 0

        if (
            bounds.n_resolved > 0
            and not pending_blocks
            and (cert_upper <= self.alpha_max or cert_via_e)
        ):
            self.mode = GovernorMode.CERTIFIED_AUTO
            self.auto_sign_rate = 1.0
            self.audit_sample_rate = self.min_sample_rate
            if self.certified_commit_index is None:
                self.certified_commit_index = idx
                self.certified_resolved_audits = bounds.n_resolved
            reason = (
                f"CERTIFIED: anytime-valid SER upper bound <= alpha_max={self.alpha_max:.3f} "
                f"(true_upper={bounds.true_upper:.3f}, e_cert={e_cert:.2f}, "
                f"errors={bounds.n_errors}/{bounds.n_resolved})."
            )
            dec = GovernorDecision(
                commit_index=idx,
                mode=self.mode,
                auto_sign_rate=self.auto_sign_rate,
                audit_sample_rate=self.audit_sample_rate,
                halted=False,
                certified=True,
                reason=reason,
                bounds=bounds,
            )
            self.history.append(dec)
            return dec

        # 3. Throttling check (empirical SER above alpha_max or any error with high upper bound)
        if bounds.n_resolved > 0 and (
            bounds.true_point > self.alpha_max
            or (bounds.n_errors > 0 and bounds.true_upper > 2.0 * self.alpha_max)
        ):
            self.mode = GovernorMode.THROTTLED
            target_auto = self.alpha_max / max(bounds.true_upper, self.alpha_max)
            self.auto_sign_rate = max(
                self.min_auto_sign_rate,
                min(self.initial_auto_sign_rate, target_auto),
            )
            self.audit_sample_rate = self.throttled_sample_rate
            reason = (
                f"THROTTLED: elevated empirical SER={bounds.true_point:.3f} "
                f"(true_upper={bounds.true_upper:.3f}, errors={bounds.n_errors}/{bounds.n_resolved}); "
                f"narrowed auto_sign_rate={self.auto_sign_rate:.2f}, "
                f"raised audit_sample_rate={self.audit_sample_rate:.2f}."
            )
        else:
            # 4. Probation / gradual widening as clean audits accumulate
            self.mode = GovernorMode.PROBATION
            if bounds.n_resolved > 0 and bounds.true_upper < 1.0:
                # Smoothly ramp autonomy as upper bound shrinks toward alpha_max
                progress = _clip01(
                    self.alpha_max / max(bounds.true_upper, self.alpha_max)
                )
                self.auto_sign_rate = max(
                    self.initial_auto_sign_rate,
                    min(
                        0.90,
                        self.initial_auto_sign_rate
                        + (0.90 - self.initial_auto_sign_rate) * progress,
                    ),
                )
            else:
                self.auto_sign_rate = self.initial_auto_sign_rate
            self.audit_sample_rate = self.base_sample_rate
            reason = (
                f"PROBATION: collecting human spot-checks "
                f"(resolved={bounds.n_resolved}, pending={bounds.n_pending}, "
                f"true_upper={bounds.true_upper:.3f})."
            )

        dec = GovernorDecision(
            commit_index=idx,
            mode=self.mode,
            auto_sign_rate=self.auto_sign_rate,
            audit_sample_rate=self.audit_sample_rate,
            halted=False,
            certified=False,
            reason=reason,
            bounds=bounds,
        )
        self.history.append(dec)
        return dec

    def requalify_reset(self) -> None:
        """Reset governor after operator fixes and re-qualifies a halted workflow."""
        self.auditor = RiskLimitingAuditor(
            alpha_max=self.alpha_max,
            delta=self.delta,
            reviewer=self.auditor.reviewer,
            method=self.auditor.method,
        )
        self.mode = GovernorMode.PROBATION
        self.auto_sign_rate = self.initial_auto_sign_rate
        self.audit_sample_rate = self.base_sample_rate
        self.halted = False
        self.halt_commit_index = None
        self.halt_resolved_audits = None
        self.certified_commit_index = None
        self.certified_resolved_audits = None


def simulate_stream_replay(
    signed_commit_errors: Sequence[int],
    sample_rate: float = 0.20,
    alpha_max: float = 0.05,
    delta: float = 0.05,
    delay_commits: int = 0,
    reviewer: Optional[ReviewerNoiseModel] = None,
    method: BoundMethod = BoundMethod.BETTING_MIXTURE,
    fixed_sample_rate: bool = True,
    seed: int = 42,
) -> Dict[str, object]:
    """Replay a real stream of signed commits (0=correct, 1=silent error) through RLA.

    Models:
      - Random Bernoulli sampling at `sample_rate` (either fixed or governor-adapted).
      - Delayed human verdicts arriving `delay_commits` commits after submission.
        A verdict due after the last commit has not arrived when the replay
        ends, so its audit stays pending.
      - Imperfect human reviewer verdicts sampled from `ReviewerNoiseModel`.
    """
    rev = reviewer or ReviewerNoiseModel()
    rng = random.Random(seed)
    gov = AutonomyGovernor(
        alpha_max=alpha_max,
        delta=delta,
        base_sample_rate=sample_rate,
        min_sample_rate=sample_rate if fixed_sample_rate else min(0.10, sample_rate),
        throttled_sample_rate=sample_rate
        if fixed_sample_rate
        else max(0.50, sample_rate),
        reviewer=rev,
        method=method,
        seed=seed + 1000,
    )

    # Queue of (due_commit_idx, commit_id, true_err)
    in_flight: List[Tuple[int, str, int]] = []
    commits_processed_before_halt = 0

    for t, true_err in enumerate(signed_commit_errors, start=1):
        # First ingest any human verdicts whose review delay has elapsed
        still_flying: List[Tuple[int, str, int]] = []
        for due_t, cid, terr in in_flight:
            if due_t <= t:
                if terr == 1:
                    human_flag = rng.random() >= rev.eta_fn
                else:
                    human_flag = rng.random() < rev.eta_fp
                gov.ingest_human_audit(cid, human_flag, resolved_at_commit=t)
            else:
                still_flying.append((due_t, cid, terr))
        in_flight = still_flying

        if gov.halted:
            break

        commits_processed_before_halt = t
        cid = f"commit-{t:04d}"
        effective_q = sample_rate if fixed_sample_rate else gov.audit_sample_rate
        sampled = rng.random() < effective_q
        gov.observe_signed_commit(cid, force_sample=sampled)
        if sampled:
            due_t = t + delay_commits
            if delay_commits == 0:
                if true_err == 1:
                    human_flag = rng.random() >= rev.eta_fn
                else:
                    human_flag = rng.random() < rev.eta_fp
                gov.ingest_human_audit(cid, human_flag, resolved_at_commit=t)
            else:
                in_flight.append((due_t, cid, true_err))

        if gov.halted:
            break

    final_bounds = gov.auditor.current_bounds()
    n_tot = len(signed_commit_errors)
    true_ser = sum(signed_commit_errors) / n_tot if n_tot else 0.0
    return {
        "n_stream_commits": n_tot,
        "true_stream_ser": true_ser,
        "sample_rate": sample_rate,
        "alpha_max": alpha_max,
        "delta": delta,
        "delay_commits": delay_commits,
        "eta_fn": rev.eta_fn,
        "eta_fp": rev.eta_fp,
        "method": method.value,
        "halted": gov.halted,
        "certified": gov.certified_commit_index is not None,
        "final_mode": gov.mode.value,
        "halt_commit_index": gov.halt_commit_index,
        "halt_resolved_audits": gov.halt_resolved_audits,
        "certified_commit_index": gov.certified_commit_index,
        "certified_resolved_audits": gov.certified_resolved_audits,
        "commits_processed_before_halt": commits_processed_before_halt,
        "total_human_audits_resolved": final_bounds.n_resolved,
        "total_human_errors_flagged": final_bounds.n_errors,
        "total_human_audits_pending": final_bounds.n_pending,
        "final_true_lower": round(final_bounds.true_lower, 4),
        "final_true_upper": round(final_bounds.true_upper, 4),
        "final_e_value_halt": round(final_bounds.e_value_halt, 3),
        "final_auto_sign_rate": round(gov.auto_sign_rate, 4),
    }
