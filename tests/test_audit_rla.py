"""Tests for the risk-limiting sampled human audit (openadapt.audit_rla)."""

from __future__ import annotations

import copy
import math
import random

import pytest

from openadapt.audit_rla import (
    BET_FRACTIONS,
    AutonomyGovernor,
    GovernorMode,
    RegressionMonitor,
    ReviewerNoiseModel,
    RiskLimitingAuditor,
    interval_endpoints,
    log_wealth,
)


def _snap(obj):
    return copy.deepcopy({k: v for k, v in vars(obj).items() if k != "_rng"})


def _gov_snap(gov):
    return (_snap(gov.auditor), _snap(gov.monitor), gov.mode, len(gov.history))


def _feed(auditor, flags, start=0):
    for i, flag in enumerate(flags, start):
        auditor.register_commit(f"c{i}", 1.0, sampled=True)
        auditor.record_verdict(f"c{i}", flag)


def _expected_wealth(n, p, m, side):
    pmf = [math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(n + 1)]
    return sum(w * math.exp(log_wealth(n, k, m, side)) for k, w in enumerate(pmf))


@pytest.mark.parametrize("m", [0.03, 0.2, 0.5, 0.9])
@pytest.mark.parametrize("side", ["up", "down"])
def test_wealth_is_a_martingale_under_the_tested_mean(m, side):
    # Exact expectations over every verdict sequence of length 8.
    assert _expected_wealth(8, m, m, side) == pytest.approx(1.0, rel=1e-9)
    # A rate on the null side gives expectation at most 1.
    p = m / 2 if side == "up" else (1 + m) / 2
    assert _expected_wealth(8, p, m, side) <= 1.0 + 1e-12


def test_reviewer_noise_box():
    rev = ReviewerNoiseModel(fn_min=0.05, fn_max=0.1, fp_min=0.01, fp_max=0.02)
    assert rev.null_obs_upper(0.1) == pytest.approx(0.02 + (1 - 0.05 - 0.02) * 0.1)
    assert rev.null_obs_lower(0.1) == pytest.approx(0.01 + (1 - 0.1 - 0.01) * 0.1)
    assert rev.true_upper(rev.null_obs_lower(0.1)) == pytest.approx(0.1)
    assert rev.true_lower(rev.null_obs_upper(0.1)) == pytest.approx(0.1)
    with pytest.raises(ValueError):
        ReviewerNoiseModel(fn_min=0.2, fn_max=0.1)
    with pytest.raises(ValueError):
        ReviewerNoiseModel(fn_max=0.6, fp_max=0.4)
    with pytest.raises(TypeError):
        ReviewerNoiseModel(fp_max=True)


def test_interval_contains_every_accepted_mean():
    rng = random.Random(7)
    thresh = math.log(2 / 0.05)
    for _ in range(40):
        n = rng.randint(1, 120)
        k = rng.randint(0, n)
        lower, upper = interval_endpoints(n, k, k, 0.05)
        assert lower <= k / n <= upper
        for i in range(1, 2000):
            m = i / 2000
            accepted = (
                log_wealth(n, k, m, "up") < thresh
                and log_wealth(n, k, m, "down") < thresh
            )
            if accepted:
                assert lower <= m <= upper


def test_delayed_batch_still_halts_on_a_middle_prefix():
    a = RiskLimitingAuditor(alpha_max=0.05, delta=0.05)
    thresh = math.log(20)
    flags_needed = next(
        k for k in range(1, 50) if log_wealth(k, k, 0.05, "up") >= thresh
    )
    n_clean = 400
    stream = [True] * flags_needed + [False] * n_clean
    for i in range(len(stream)):
        a.register_commit(f"c{i}", 1.0, sampled=True)
    # Every verdict but the first comes back; the first holds the batch.
    for i in range(1, len(stream)):
        a.record_verdict(f"c{i}", stream[i])
    assert not a.halted
    a.record_verdict("c0", True)
    assert a.halted
    # The full stream alone would not halt: only the middle prefix does.
    assert log_wealth(len(stream), flags_needed, 0.05, "up") < thresh


def test_duplicate_commit_ids_are_rejected_without_changing_state():
    a = RiskLimitingAuditor(seed=1)
    a.register_commit("sampled", 1.0, sampled=True)
    a.register_commit("skipped", 1.0, sampled=False)
    a.record_verdict("sampled", False)
    before = _snap(a)
    for cid in ("sampled", "skipped"):
        for sampled in (True, False, None):
            with pytest.raises(ValueError, match="duplicate"):
                a.register_commit(cid, 1.0, sampled=sampled)
    assert _snap(a) == before
    gov = AutonomyGovernor(seed=1)
    gov.observe_signed_commit("x", sampled=True)
    before = _gov_snap(gov)
    with pytest.raises(ValueError, match="duplicate"):
        gov.observe_signed_commit("x", sampled=False)
    assert _gov_snap(gov) == before


@pytest.mark.parametrize(
    "call, error",
    [
        (lambda a: a.register_commit("", 1.0), TypeError),
        (lambda a: a.register_commit(3, 1.0), TypeError),
        (lambda a: a.register_commit("n", 0.0), ValueError),
        (lambda a: a.register_commit("n", 1.5), ValueError),
        (lambda a: a.register_commit("n", float("nan")), ValueError),
        (lambda a: a.register_commit("n", True), TypeError),
        (lambda a: a.register_commit("n", 0.5, sampled=1), TypeError),
        (lambda a: a.record_verdict("p", 1), TypeError),
        (lambda a: a.record_verdict("p", None), TypeError),
        (lambda a: a.record_verdict("skipped", True), KeyError),
        (lambda a: a.record_verdict("unknown", True), KeyError),
        (lambda a: a.record_verdict("done", True), ValueError),
    ],
)
def test_bad_input_leaves_auditor_unchanged(call, error):
    a = RiskLimitingAuditor(seed=3)
    a.register_commit("done", 1.0, sampled=True)
    a.register_commit("p", 1.0, sampled=True)
    a.register_commit("skipped", 1.0, sampled=False)
    a.record_verdict("done", False)
    before = _snap(a)
    with pytest.raises(error):
        call(a)
    assert _snap(a) == before


def test_bad_input_leaves_governor_unchanged():
    gov = AutonomyGovernor(seed=2)
    gov.observe_signed_commit("p", sampled=True)
    before = _gov_snap(gov)
    for call in (
        lambda: gov.observe_signed_commit("q", sampled="yes"),
        lambda: gov.observe_signed_commit(None),
        lambda: gov.ingest_human_audit("p", "flagged"),
        lambda: gov.ingest_human_audit("nope", True),
    ):
        with pytest.raises((TypeError, ValueError, KeyError)):
            call()
        assert _gov_snap(gov) == before


@pytest.mark.parametrize("bad", [0.0, 1.0, -0.1, float("inf"), True, "0.05"])
def test_constructor_rejects_bad_settings(bad):
    with pytest.raises((TypeError, ValueError)):
        RiskLimitingAuditor(alpha_max=bad)
    with pytest.raises((TypeError, ValueError)):
        AutonomyGovernor(delta=bad)


@pytest.mark.parametrize("alpha", [1 - 1e-12, math.nextafter(1.0, 0.0)])
def test_alpha_max_near_one_never_halts_and_stays_finite(alpha):
    rev = ReviewerNoiseModel(fn_max=0.1, fp_max=0.1)
    for reviewer in (None, rev):
        a = RiskLimitingAuditor(alpha_max=alpha, reviewer=reviewer)
        _feed(a, [True] * 200)
        b = a.bounds()
        assert not a.halted
        assert all(
            math.isfinite(v) for v in (b.e_halt, b.e_cert, b.obs_lower, b.true_lower)
        )
        mon = RegressionMonitor(alpha_max=alpha, arl=10, reviewer=reviewer)
        for i in range(200):
            mon.observe_commit(f"c{i}", 1.0, True)
            mon.record_verdict(f"c{i}", True)
        assert not mon.alarmed and math.isfinite(mon.statistic)
        gov = AutonomyGovernor(alpha_max=alpha, reviewer=reviewer, seed=4)
        for i in range(50):
            if gov.observe_signed_commit(f"c{i}")[0]:
                decision = gov.ingest_human_audit(f"c{i}", True)
        assert not gov.auditor.halted
        assert math.isfinite(decision.regression_statistic)


def test_float_edges_never_loosen_a_test():
    # Rounding pushed the certify rate to 1.0, so one clean verdict certified.
    rev = ReviewerNoiseModel(fp_min=0.99999, fp_max=0.99999)
    a = RiskLimitingAuditor(alpha_max=1 - 1e-12, delta=1e-20, reviewer=rev)
    _feed(a, [False])
    assert not a.certified
    # 1/delta overflowed: no halt on one flag at a tiny alpha_max, a halt
    # after 300 flags at the usual one.
    tiny = RiskLimitingAuditor(alpha_max=2e-309, delta=1e-309)
    _feed(tiny, [True])
    assert not tiny.halted
    usual = RiskLimitingAuditor(alpha_max=0.05, delta=1e-309)
    _feed(usual, [True] * 300)
    assert usual.halted
    # The smallest alpha_max must not raise after registering a commit.
    gov = AutonomyGovernor(alpha_max=math.ulp(0.0), seed=1)
    gov.observe_signed_commit("a", sampled=False)
    gov.observe_signed_commit("b", sampled=True)
    assert gov.ingest_human_audit("b", True).regression_statistic > 0


def test_governor_validates_before_drawing_the_sampling_coin():
    gov = AutonomyGovernor(seed=9)
    gov.monitor.observe_commit("x", gov.audit_sample_rate, False)
    state = gov._rng.getstate()
    with pytest.raises(ValueError, match="duplicate"):
        gov.observe_signed_commit("x")
    assert gov._rng.getstate() == state


def _run_length(monitor, horizon, rng, contexts, declared_q=None):
    for t in range(1, horizon + 1):
        p_err, q = contexts[rng.random() < 0.5]
        sampled = rng.random() < q
        monitor.observe_commit(f"c{t}", declared_q or q, sampled)
        if sampled:
            monitor.record_verdict(f"c{t}", rng.random() < p_err)
        if monitor.alarmed:
            return t
    return horizon


def test_ht_monitor_holds_its_run_length_when_sampling_depends_on_context():
    # Two equally common contexts; the risky one is sampled more. The rate
    # over all commits is exactly alpha_max = 0.05, the null boundary.
    contexts = {True: (0.095, 0.95), False: (0.005, 0.05)}
    arl, horizon, trials = 30.0, 300, 150
    rng = random.Random(11)
    ht_monitors = [RegressionMonitor(0.05, arl, q_min=0.05) for _ in range(trials)]
    ht = [_run_length(mon, horizon, rng, contexts) for mon in ht_monitors]
    # Censoring at the horizon only lowers the mean, so this is conservative.
    assert sum(ht) / trials >= arl
    # Counting only sampled verdicts sees a 9% rate and alarms sooner.
    naive_monitors = [RegressionMonitor(0.05, arl, weighting="uniform") for _ in ht]
    naive = [_run_length(mon, horizon, rng, contexts, 0.5) for mon in naive_monitors]
    assert sum(naive) < sum(ht)
    with pytest.raises(ValueError, match="one sample rate"):
        mon = RegressionMonitor(0.05, arl, weighting="uniform")
        _run_length(mon, horizon, rng, contexts)


def test_pending_reviews_count_as_flags_for_certification():
    clean = 150
    a = RiskLimitingAuditor()
    a.register_commit("slow", 1.0, sampled=True)
    _feed(a, [False] * clean)
    # Every prefix holds the pending slot as one flag.
    thresh = math.log(20)
    expected = any(
        log_wealth(n, 1, a.p_cert, "down") >= thresh for n in range(1, clean + 2)
    )
    assert expected and a.certified
    assert a.bounds().n_pending == 1
    # Ten slow reviews block certification that the same clean verdicts earn alone.
    blocked, alone = RiskLimitingAuditor(), RiskLimitingAuditor()
    for i in range(10):
        blocked.register_commit(f"slow{i}", 1.0, sampled=True)
    _feed(blocked, [False] * 100)
    _feed(alone, [False] * 100)
    assert alone.certified and not blocked.certified


def test_steady_review_backlog_does_not_stall_certification():
    # Every commit is reviewed, each verdict arrives 5 commits later, so
    # there are always pending reviews; the finished prefix still certifies.
    a = RiskLimitingAuditor()
    delay = 5
    for t in range(200):
        a.register_commit(f"c{t}", 1.0, sampled=True)
        if t >= delay:
            a.record_verdict(f"c{t - delay}", False)
        if a.certified:
            break
    assert a.certified and a.bounds().n_pending == delay


def test_unsampled_commits_do_not_shift_the_sample_order():
    a = RiskLimitingAuditor()
    for i in range(10):
        a.register_commit(f"c{i}", 1.0, sampled=i % 3 == 0)
    assert a.bounds().n_sampled == 4 and a.total_commits == 10
    with pytest.raises(KeyError):
        a.record_verdict("c1", False)
    for cid, flag in (("c9", True), ("c0", False), ("c6", True), ("c3", False)):
        a.record_verdict(cid, flag)
    b = a.bounds()
    assert (b.n_resolved, b.n_flagged, b.n_pending) == (4, 2, 0)


def test_statistics_are_monotone_in_any_resolution_order():
    rng = random.Random(5)
    for _ in range(15):
        flags = [rng.random() < 0.3 for _ in range(25)]
        a = RiskLimitingAuditor(alpha_max=0.1)
        for i in range(len(flags)):
            a.register_commit(f"c{i}", 1.0, sampled=True)
        order = list(range(len(flags)))
        rng.shuffle(order)
        prev = a.bounds()
        for i in order:
            b = a.record_verdict(f"c{i}", flags[i])
            assert b.e_halt >= prev.e_halt and b.e_cert >= prev.e_cert
            if b.consistent and prev.consistent:
                assert b.obs_lower >= prev.obs_lower and b.obs_upper <= prev.obs_upper
            prev = b


def test_crossed_bounds_report_the_whole_range():
    a = RiskLimitingAuditor(alpha_max=0.5)
    _feed(a, [False] * 60)
    _feed(a, [True] * 400, start=60)
    b = a.bounds()
    assert not b.consistent and (b.obs_lower, b.obs_upper) == (0.0, 1.0)


def test_governor_certifies_throttles_halts_and_requalifies():
    # Review every commit, so forcing sampled=True matches the sample rate.
    rates = dict(base_sample_rate=1, certified_sample_rate=1, throttled_sample_rate=1)
    gov = AutonomyGovernor(seed=0, **rates)
    assert gov.evaluate().mode is GovernorMode.PROBATION
    i = 0
    while gov.mode is not GovernorMode.CERTIFIED_AUTO:
        gov.observe_signed_commit(f"c{i}", sampled=True)
        gov.ingest_human_audit(f"c{i}", False)
        i += 1
    assert gov.auto_sign_rate == 1.0
    modes = []
    for j in range(i, i + 400):
        gov.observe_signed_commit(f"c{j}", sampled=True)
        modes.append(gov.ingest_human_audit(f"c{j}", True).mode)
    assert GovernorMode.THROTTLED in modes
    assert modes[-1] is GovernorMode.HALTED_REQUALIFY
    # Halt is sticky: clean verdicts afterwards do not lift it.
    gov.observe_signed_commit("after", sampled=True)
    decision = gov.ingest_human_audit("after", False)
    assert decision.mode is GovernorMode.HALTED_REQUALIFY
    assert (decision.auto_sign_rate, decision.audit_sample_rate) == (0.0, 1.0)
    gov.requalify()
    assert gov.mode is GovernorMode.PROBATION and gov.auditor.total_commits == 0


def test_audit_sample_reexports_the_public_names():
    import openadapt.audit_rla as rla
    import openadapt.audit_sample as sample

    for name in rla.__all__:
        assert getattr(sample, name) is getattr(rla, name)


def test_requalify_rejects_replayed_commit_ids():
    rates = dict(base_sample_rate=1, certified_sample_rate=1, throttled_sample_rate=1)
    gov = AutonomyGovernor(seed=0, **rates)
    clean = [f"clean-{i}" for i in range(97)]
    for cid in clean:
        gov.observe_signed_commit(cid, sampled=True)
        gov.ingest_human_audit(cid, False)
    assert gov.mode is GovernorMode.CERTIFIED_AUTO
    for i in range(10):
        gov.observe_signed_commit(f"flagged-{i}", sampled=True)
        gov.ingest_human_audit(f"flagged-{i}", True)
    assert gov.mode is GovernorMode.HALTED_REQUALIFY
    gov.requalify()
    before = _gov_snap(gov)
    state = gov._rng.getstate()
    for cid in clean + ["flagged-0"]:
        for sampled in (True, False, None):
            with pytest.raises(ValueError, match="duplicate"):
                gov.observe_signed_commit(cid, sampled=sampled)
    assert _gov_snap(gov) == before and gov._rng.getstate() == state
    assert gov.evaluate().mode is GovernorMode.PROBATION
    # IDs from every earlier period stay retired after a second requalify.
    gov.observe_signed_commit("new", sampled=True)
    gov.requalify()
    for cid in ("new", "clean-0"):
        with pytest.raises(ValueError, match="duplicate"):
            gov.observe_signed_commit(cid, sampled=True)


@pytest.mark.parametrize(
    "rate", [math.nextafter(1e-9, 0.0), 1e-10, 1e-300, 5e-324, 2.0**-60]
)
def test_sample_rates_below_the_floor_are_rejected_before_any_change(rate):
    a = RiskLimitingAuditor(seed=5)
    before, state = _snap(a), a._rng.getstate()
    for sampled in (None, True, False):
        with pytest.raises(ValueError, match="below"):
            a.register_commit("c", rate, sampled=sampled)
    assert _snap(a) == before and a._rng.getstate() == state
    for weighting in ("ht", "uniform"):
        mon = RegressionMonitor(weighting=weighting, q_min=1e-9)
        before = _snap(mon)
        with pytest.raises(ValueError, match="below"):
            mon.observe_commit("c", rate, True)
        assert _snap(mon) == before
    with pytest.raises(ValueError, match="below"):
        RegressionMonitor(q_min=rate)
    for name in ("base", "certified", "throttled"):
        with pytest.raises(ValueError, match="below"):
            AutonomyGovernor(**{f"{name}_sample_rate": rate})


def test_floor_rate_is_accepted_and_the_coin_matches_it_exactly():
    a = RiskLimitingAuditor(seed=5)
    a.register_commit("c", 1e-9)
    mon = RegressionMonitor(q_min=1e-9)
    mon.observe_commit("c", 1e-9, False)
    gov = AutonomyGovernor(
        base_sample_rate=1e-9, certified_sample_rate=0.1, throttled_sample_rate=0.2
    )
    # random() returns j / 2**53, so random() < q has chance exactly q only
    # when q is on that grid; the governor rounds its rates up onto it.
    for q in (gov.audit_sample_rate, *(r for _, r in gov._rates.values())):
        steps = q * 2.0**53
        assert steps == int(steps)
    assert 1e-9 <= gov.audit_sample_rate <= 1e-9 + 2.0**-53
    assert gov.monitor.q_min == gov.audit_sample_rate


def test_ht_factor_is_computed_in_log_space_without_overflow():
    from decimal import Decimal, localcontext

    # A tiny alpha_max and the floor rate: a flag weighs 1e9 against a null
    # of about 1e-12, a factor near 1e21 per bet fraction.
    mon = RegressionMonitor(alpha_max=1e-300, arl=1e300, q_min=1e-9)
    mon.observe_commit("c", 1e-9, True)
    mon.record_verdict("c", True)
    assert math.isfinite(mon.log_statistic) and not mon.alarmed
    with localcontext() as ctx:
        ctx.prec = 60
        m0, z = Decimal(mon.m0), 1 / Decimal(1e-9)
        exact = sum(1 + Decimal(a) * (z - m0) / m0 for a in BET_FRACTIONS) / len(
            BET_FRACTIONS
        )
    assert mon.log_statistic == pytest.approx(float(exact.ln()), rel=1e-12)
    # Log wealth stays finite at a subnormal tested mean.
    assert math.isfinite(log_wealth(3, 3, 5e-324, "up"))
    assert math.isfinite(log_wealth(3, 0, 1 - 2**-53, "down"))


def _exact_mixture(n, hits, edge):
    from decimal import Decimal

    e = Decimal(edge)
    return sum(
        (1 + Decimal(a) * (1 - e) / e) ** hits * (1 - Decimal(a)) ** (n - hits)
        for a in BET_FRACTIONS
    ) / len(BET_FRACTIONS)


@pytest.mark.parametrize("n, k", [(574, 12), (4, 1), (1, 0), (37, 37), (200, 9)])
def test_interval_keeps_means_accepted_in_exact_arithmetic(n, k):
    from decimal import Decimal, localcontext

    delta = 0.05
    lower, upper = interval_endpoints(n, k, k, delta)
    with localcontext() as ctx:
        ctx.prec = 70
        cutoff = 2 / Decimal(delta)
        # The next float outside each end is rejected in exact arithmetic.
        if k > 0:
            m = math.nextafter(lower, 0.0)
            assert _exact_mixture(n, k, m) >= cutoff
        if k < n:
            m = math.nextafter(upper, 1.0)
            assert _exact_mixture(n, n - k, 1 - Decimal(m)) >= cutoff


def test_delta_next_to_one_does_not_throttle_an_empty_governor():
    gov = AutonomyGovernor(delta=math.nextafter(1.0, 0.0), seed=1)
    assert gov.evaluate().mode is GovernorMode.PROBATION


def test_reported_halt_wealth_agrees_with_the_decision():
    a = RiskLimitingAuditor(delta=1e-306)
    _feed(a, [True] * 250)
    b = a.bounds()
    assert a.halted and b.log_e_halt >= -math.log(a.delta)
    assert b.e_halt >= 1 / a.delta
    big = RiskLimitingAuditor(delta=1e-306)
    _feed(big, [True] * 400)
    assert big.bounds().e_halt == math.inf
    assert math.isfinite(big.bounds().log_e_halt)


def test_reviewer_noise_exact_safe_rounding_at_extreme_box():
    # Exact Codex counterexample: 1.0 - fn_max rounds to 1.0 in float,
    # which previously under-estimated true_upper (0.5 instead of >= 0.64).
    nm = ReviewerNoiseModel(
        fn_min=2.0**-54,
        fn_max=2.0**-54,
        fp_min=1.0 - 2.0**-52,
        fp_max=1.0 - 2.0**-52,
    )
    a = RiskLimitingAuditor(delta=7e-16, reviewer=nm)
    _feed(a, [False])
    b = a.bounds()
    assert b.true_upper >= 0.66


def test_exp_and_log_wealth_tiny_m_and_huge_n_edges():
    from openadapt.audit_rla import _exp

    # Still finite in math.exp
    assert math.isfinite(_exp(709.782712893384))
    assert _exp(710.0) == math.inf

    # Tiny m on side="down" must reflect the flag penalty, not 0.0
    lw = log_wealth(2, 1, 2.0**-60, "down")
    assert lw < -0.35

    # Huge n in interval_endpoints raises ValueError instead of OverflowError
    with pytest.raises(ValueError):
        interval_endpoints(10**309, 1, 1, 0.05)


def test_requalify_also_retires_ids_seen_only_by_the_monitor():
    gov = AutonomyGovernor(seed=9)
    gov.monitor.observe_commit("x", gov.audit_sample_rate, False)
    gov.requalify()
    with pytest.raises(ValueError, match="duplicate"):
        gov.observe_signed_commit("x", sampled=False)
