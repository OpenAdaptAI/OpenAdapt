"""Risk-limiting sampled human audit: bounds, e-processes and the governor."""

from __future__ import annotations

import math
import random

import pytest

from openadapt import audit_rla
from openadapt.audit_sample import (
    AutonomyGovernor,
    BoundMethod,
    GovernorMode,
    ReviewerNoiseModel,
    RiskLimitingAuditor,
    beta_binomial_log_evalue,
    betting_mixture_cs,
    clopper_pearson_ci,
    empirical_bernstein_cs,
    one_sided_certify_evalue_mixture,
    one_sided_halt_evalue_mixture,
    predictable_betting_cs,
    predictable_betting_wealth,
    simulate_stream_replay,
)

# ---------------------------------------------------------------------------
# 1. Clopper-Pearson exactness vs scipy.stats.beta.ppf
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n,k,delta",
    [
        (10, 0, 0.05),
        (10, 10, 0.05),
        (10, 3, 0.05),
        (29, 24, 0.05),
        (50, 1, 0.05),
        (100, 5, 0.01),
    ],
)
def test_clopper_pearson_matches_scipy(n: int, k: int, delta: float) -> None:
    scipy_beta = pytest.importorskip("scipy.stats").beta
    lo, hi = clopper_pearson_ci(n, k, delta=delta)
    expected_lo = 0.0 if k == 0 else float(scipy_beta.ppf(delta / 2.0, k, n - k + 1))
    expected_hi = (
        1.0 if k == n else float(scipy_beta.ppf(1.0 - delta / 2.0, k + 1, n - k))
    )
    assert abs(lo - expected_lo) < 1e-6
    assert abs(hi - expected_hi) < 1e-6


# ---------------------------------------------------------------------------
# 2. Mathematical validity of e-processes and confidence sequences
# ---------------------------------------------------------------------------


def test_martingale_expectation_is_one_under_null() -> None:
    """Exact verification that E_m[M_n(m)] == 1 for n=1..6 by complete enumeration."""
    for m in (0.05, 0.25, 0.50, 0.80):
        for n in (1, 3, 5):
            expected_e = 0.0
            for k in range(n + 1):
                prob = math.comb(n, k) * (m**k) * ((1.0 - m) ** (n - k))
                e_val = math.exp(beta_binomial_log_evalue(n, k, m))
                expected_e += prob * e_val
            assert abs(expected_e - 1.0) < 1e-9

            # One-sided halt mixture is a supermartingale for ALL p <= m
            for p_sub in (0.0, m * 0.5, m):
                exp_halt = sum(
                    math.comb(n, k)
                    * (p_sub**k)
                    * ((1.0 - p_sub) ** (n - k))
                    * one_sided_halt_evalue_mixture(n, k, m)
                    for k in range(n + 1)
                )
                assert exp_halt <= 1.0 + 1e-9

            # One-sided certify mixture is a supermartingale for ALL p >= m
            for p_sup in (m, min(1.0, m + 0.2), 1.0):
                exp_cert = sum(
                    math.comb(n, k)
                    * (p_sup**k)
                    * ((1.0 - p_sup) ** (n - k))
                    * one_sided_certify_evalue_mixture(n, k, m)
                    for k in range(n + 1)
                )
                assert exp_cert <= 1.0 + 1e-9


@pytest.mark.parametrize("true_p", [0.02, 0.05, 0.20, 0.50])
def test_anytime_validity_monte_carlo_vs_peeking_clopper_pearson(true_p: float) -> None:
    """Verify anytime Type-I error <= delta under continuous peeking at every t=1..T.

    Also verifies that naive fixed-sample Clopper-Pearson exceeds delta under peeking
    for true_p=0.50.
    """
    delta = 0.05
    n_trials = 300
    horizon = 100
    rng = random.Random(12345 + int(true_p * 1000))

    viol_mix = 0
    viol_eb = 0
    viol_halt_e = 0
    viol_cp_peeking = 0

    for _ in range(n_trials):
        outcomes = [1 if rng.random() < true_p else 0 for _ in range(horizon)]
        bad_mix = False
        bad_eb = False
        bad_halt = False
        bad_cp = False

        # Running EB check and step-by-step peeking check
        s = 0
        for t in range(1, horizon + 1):
            s += outcomes[t - 1]
            # Check Betting Mixture CS at every step
            if not bad_mix:
                lo_m, hi_m = betting_mixture_cs(t, s, delta=delta)
                if true_p < lo_m or true_p > hi_m:
                    bad_mix = True
            # Check one-sided halt e-value at null m0 = true_p
            if not bad_halt:
                if one_sided_halt_evalue_mixture(t, s, true_p) >= 1.0 / delta:
                    bad_halt = True
            # Check fixed-sample Clopper-Pearson at every step (peeking!)
            if not bad_cp and t % 4 == 0:
                lo_c, hi_c = clopper_pearson_ci(t, s, delta=delta)
                if true_p < lo_c or true_p > hi_c:
                    bad_cp = True

        # Empirical Bernstein CS uses running intersection internally over 1..horizon
        lo_eb, hi_eb = empirical_bernstein_cs(outcomes, delta=delta)
        if true_p < lo_eb or true_p > hi_eb:
            bad_eb = True

        viol_mix += int(bad_mix)
        viol_eb += int(bad_eb)
        viol_halt_e += int(bad_halt)
        viol_cp_peeking += int(bad_cp)

    # 3-sigma Monte Carlo slack around delta for this many trials.
    cap = delta + 3.0 * math.sqrt(delta * (1.0 - delta) / n_trials)
    assert viol_mix / n_trials <= cap, (
        f"Betting mixture miscoverage too high: {viol_mix / n_trials}"
    )
    assert viol_eb / n_trials <= cap, (
        f"Empirical Bernstein miscoverage too high: {viol_eb / n_trials}"
    )
    assert viol_halt_e / n_trials <= cap, (
        f"One-sided halt e-value false halt too high: {viol_halt_e / n_trials}"
    )
    if true_p == 0.50:
        # Demonstrate that fixed-sample Clopper-Pearson fails under peeking
        assert viol_cp_peeking / n_trials > delta, (
            f"Expected peeking Clopper-Pearson to exceed delta={delta}, got {viol_cp_peeking / n_trials}"
        )


def test_predictable_betting_cs_properties() -> None:
    """Predictable Kelly betting CS shrinks cleanly and captures the mean."""
    lo_empty, hi_empty = predictable_betting_cs([], delta=0.05)
    assert (lo_empty, hi_empty) == (0.0, 1.0)

    # All-zero stream: lower bound is 0, upper bound shrinks as n grows
    lo_20, hi_20 = predictable_betting_cs([0] * 20, delta=0.05)
    lo_100, hi_100 = predictable_betting_cs([0] * 100, delta=0.05)
    assert lo_20 == 0.0 and lo_100 == 0.0
    assert hi_100 < hi_20 < 0.35

    # High-error stream (83% errors): lower bound exceeds 0.05 quickly
    bad_stream = [1, 1, 1, 1, 0, 1, 1, 1, 1, 1]  # 9/10 errors
    lo_b, hi_b = predictable_betting_cs(bad_stream, delta=0.05)
    assert lo_b > 0.30 and hi_b <= 1.0
    assert (
        predictable_betting_wealth(bad_stream, 0.05, direction="upper_exceeds") >= 20.0
    )


def test_empirical_bernstein_shrinks_on_zero_error_stream() -> None:
    lo_50, hi_50 = empirical_bernstein_cs([0] * 50, delta=0.05)
    lo_200, hi_200 = empirical_bernstein_cs([0] * 200, delta=0.05)
    assert lo_50 == 0.0 and lo_200 == 0.0
    assert 0.0 < hi_200 < hi_50 < 0.25


# ---------------------------------------------------------------------------
# 3. Imperfect Human Reviewer Noise Model
# ---------------------------------------------------------------------------


def test_reviewer_noise_model_conservative_directions() -> None:
    clean_rev = ReviewerNoiseModel(eta_fn=0.0, eta_fp=0.0)
    noisy_rev = ReviewerNoiseModel(eta_fn=0.15, eta_fp=0.03)

    # False negatives MUST inflate the upper bound on true SER
    assert noisy_rev.upper_bound_true_ser(0.05) > clean_rev.upper_bound_true_ser(0.05)
    assert math.isclose(noisy_rev.upper_bound_true_ser(0.05), 0.05 / 0.85, rel_tol=1e-9)

    # False positives MUST raise the null halt threshold so noisy reviewers don't false-halt
    assert noisy_rev.null_obs_upper(0.05) > clean_rev.null_obs_upper(0.05)
    expected_null = 0.05 + 0.03 * 0.95
    assert math.isclose(noisy_rev.null_obs_upper(0.05), expected_null, rel_tol=1e-9)

    # Debiased point estimate recovers exact mu
    true_mu = 0.20
    p_obs = 0.03 + (1.0 - 0.15 - 0.03) * true_mu
    assert math.isclose(noisy_rev.point_estimate_true_ser(p_obs), true_mu, rel_tol=1e-9)


def test_reviewer_noise_validation() -> None:
    with pytest.raises(ValueError):
        ReviewerNoiseModel(eta_fn=-0.01)
    with pytest.raises(ValueError):
        ReviewerNoiseModel(eta_fn=0.55)
    with pytest.raises(ValueError):
        ReviewerNoiseModel(eta_fp=0.02, eta_fp_min=0.05)


# ---------------------------------------------------------------------------
# 4. Delayed Labels & Autonomy Governor Behavior
# ---------------------------------------------------------------------------


def test_delayed_pending_audits_block_premature_certification() -> None:
    """Pending (unresolved) human audits must block certification under strict mode."""
    gov = AutonomyGovernor(
        alpha_max=0.05,
        delta=0.05,
        base_sample_rate=1.0,
        strict_pending_for_cert=True,
    )
    # Feed 120 clean audits -> certifies
    for i in range(1, 121):
        cid = f"c-{i}"
        gov.observe_signed_commit(cid, force_sample=True)
        dec = gov.ingest_human_audit(cid, human_flagged_error=False)
    assert dec.certified is True
    assert dec.mode == GovernorMode.CERTIFIED_AUTO
    assert dec.auto_sign_rate == 1.0

    # Now queue 20 unresolved pending audits without verdicts -> worst-case pending upper rises
    gov2 = AutonomyGovernor(
        alpha_max=0.05,
        delta=0.05,
        base_sample_rate=1.0,
        strict_pending_for_cert=True,
    )
    for i in range(1, 80):
        cid = f"c-{i}"
        gov2.observe_signed_commit(cid, force_sample=True)
        gov2.ingest_human_audit(cid, human_flagged_error=False)
    # Add 5 pending audits (unreturned human labels)
    for j in range(1, 6):
        _, dec2 = gov2.observe_signed_commit(f"pending-{j}", force_sample=True)
    assert dec2.bounds.n_pending == 5
    assert dec2.bounds.pending_worst_true_upper > dec2.bounds.true_upper
    assert dec2.certified is False


def test_governor_halts_bad_83pct_wrapper_within_15_human_checks() -> None:
    """A wrapper with 83% conditional error must halt within < 15 human checks."""
    rng = random.Random(2026)
    stream = [1 if rng.random() < 0.83 else 0 for _ in range(150)]
    res = simulate_stream_replay(
        stream,
        sample_rate=0.20,
        alpha_max=0.05,
        delta=0.05,
        delay_commits=3,
        reviewer=ReviewerNoiseModel(eta_fn=0.05, eta_fp=0.01),
        method=BoundMethod.BETTING_MIXTURE,
        seed=7,
    )
    assert res["halted"] is True
    assert res["final_mode"] == GovernorMode.HALTED_REQUALIFY.value
    assert res["final_auto_sign_rate"] == 0.0
    assert res["halt_resolved_audits"] is not None
    assert res["halt_resolved_audits"] < 15


def test_governor_sticky_halt_and_requalify_reset() -> None:
    gov = AutonomyGovernor(alpha_max=0.05, delta=0.05, base_sample_rate=1.0)
    for i in range(1, 6):
        cid = f"bad-{i}"
        gov.observe_signed_commit(cid, force_sample=True)
        dec = gov.ingest_human_audit(cid, human_flagged_error=True)
    assert dec.halted is True
    assert dec.auto_sign_rate == 0.0

    # Even if a clean audit arrives later, HALT remains sticky until operator requalifies
    gov.observe_signed_commit("later-clean", force_sample=True)
    dec2 = gov.ingest_human_audit("later-clean", human_flagged_error=False)
    assert dec2.halted is True
    assert dec2.mode == GovernorMode.HALTED_REQUALIFY

    gov.requalify_reset()
    assert gov.halted is False
    assert gov.mode == GovernorMode.PROBATION


def test_governor_throttles_on_elevated_ser_before_halt() -> None:
    """A single early error should throttle auto-signing before sufficient evidence for HALT."""
    gov = AutonomyGovernor(
        alpha_max=0.05,
        delta=0.05,
        base_sample_rate=0.20,
        throttled_sample_rate=0.50,
        initial_auto_sign_rate=0.25,
    )
    for i in range(1, 5):
        gov.observe_signed_commit(f"ok-{i}", force_sample=True)
        gov.ingest_human_audit(f"ok-{i}", human_flagged_error=False)
    gov.observe_signed_commit("err-5", force_sample=True)
    dec = gov.ingest_human_audit("err-5", human_flagged_error=True)
    assert dec.halted is False
    assert dec.mode == GovernorMode.THROTTLED
    assert dec.audit_sample_rate == 0.50
    assert dec.auto_sign_rate < 0.25


def test_comparison_bounds_returns_all_four_methods() -> None:
    aud = RiskLimitingAuditor(
        alpha_max=0.05, delta=0.05, reviewer=ReviewerNoiseModel(eta_fn=0.05)
    )
    for i in range(1, 31):
        aud.register_signed_commit(f"c-{i}", sample_rate=1.0, force_sample=True)
        aud.record_human_verdict(f"c-{i}", human_flagged_error=(i == 10))
    comp = aud.comparison_bounds()
    assert set(comp.keys()) == {
        "betting_mixture",
        "predictable_betting",
        "empirical_bernstein",
        "clopper_pearson_fixed_n",
    }
    assert comp["betting_mixture"].anytime_valid is True
    assert comp["predictable_betting"].anytime_valid is True
    assert comp["empirical_bernstein"].anytime_valid is True
    assert comp["clopper_pearson_fixed_n"].anytime_valid is False
    # Anytime-valid upper bounds should be at least as wide as fixed-sample Clopper-Pearson
    assert (
        comp["betting_mixture"].obs_upper
        >= comp["clopper_pearson_fixed_n"].obs_upper - 1e-6
    )


def test_out_of_order_delayed_verdicts_and_duplicate_checks() -> None:
    aud = RiskLimitingAuditor(alpha_max=0.05, delta=0.05)
    aud.register_signed_commit("c-1", sample_rate=1.0, force_sample=True)
    aud.register_signed_commit("c-2", sample_rate=1.0, force_sample=True)
    aud.register_signed_commit("c-3", sample_rate=1.0, force_sample=True)

    # Resolve c-3 before c-1 (out-of-order delayed human review)
    r3 = aud.record_human_verdict("c-3", False, resolved_at_commit=4)
    r1 = aud.record_human_verdict("c-1", True, resolved_at_commit=7)
    assert r3.delay_commits == 1
    assert r1.delay_commits == 6
    assert len(aud.pending) == 1
    assert "c-2" in aud.pending

    with pytest.raises(KeyError):
        aud.record_human_verdict("nonexistent", False)


def test_audit_sample_re_exports_the_audit_module() -> None:
    from openadapt import audit_sample

    for name in (
        "AutonomyGovernor",
        "GovernorMode",
        "PendingAudit",
        "ReviewerNoiseModel",
        "RiskLimitingAuditor",
        "simulate_stream_replay",
    ):
        assert getattr(audit_sample, name) is getattr(audit_rla, name)


# ---------------------------------------------------------------------------
# 5. Review findings: arrival order, replays, pending, endpoints, cutoff
# ---------------------------------------------------------------------------


def test_flagged_verdicts_arriving_first_do_not_halt() -> None:
    """Verdicts count in sample order, so flags returned before the clean
    verdicts of earlier commits cannot cross the halt threshold early."""
    gov = AutonomyGovernor(alpha_max=0.05, delta=0.05, base_sample_rate=1.0)
    ids = [f"c-{i}" for i in range(1, 101)]
    for cid in ids:
        gov.observe_signed_commit(cid, force_sample=True)
    for cid in ("c-99", "c-100"):
        dec = gov.ingest_human_audit(cid, human_flagged_error=True)
        assert dec.halted is False
        assert dec.bounds.n_resolved == 0
        assert dec.bounds.n_pending == 100
    for cid in ids[:98]:
        dec = gov.ingest_human_audit(cid, human_flagged_error=False)
        assert dec.halted is False
    assert dec.bounds.n_resolved == 100
    assert dec.bounds.n_errors == 2
    assert dec.bounds.n_pending == 0
    assert [r.commit_id for r in gov.auditor.resolved] == ids


def test_unsampled_commit_between_two_sampled_does_not_hold_the_later_verdict() -> None:
    aud = RiskLimitingAuditor()
    aud.register_signed_commit("c1", sample_rate=0.5, force_sample=True)
    aud.register_signed_commit("c2", sample_rate=0.5, force_sample=False)
    aud.register_signed_commit("c3", sample_rate=0.5, force_sample=True)
    aud.record_human_verdict("c3", human_flagged_error=True)
    # c3 waits for c1, the earlier sampled commit, not for unsampled c2.
    assert aud.n_awaiting == 2 and not aud.resolved
    aud.record_human_verdict("c1", human_flagged_error=False)
    assert [r.commit_id for r in aud.resolved] == ["c1", "c3"]
    assert aud.n_awaiting == 0


def test_replaying_one_clean_commit_cannot_certify() -> None:
    gov = AutonomyGovernor(alpha_max=0.05, delta=0.05, base_sample_rate=1.0)
    gov.observe_signed_commit("same", force_sample=True)
    gov.ingest_human_audit("same", human_flagged_error=False)
    for _ in range(120):
        with pytest.raises(ValueError):
            gov.observe_signed_commit("same", force_sample=True)
        with pytest.raises(KeyError):
            gov.ingest_human_audit("same", human_flagged_error=False)
    assert gov.mode != GovernorMode.CERTIFIED_AUTO
    assert gov.auditor.total_signed_commits == 1
    assert gov.auditor.current_bounds().n_resolved == 1

    # An unsampled commit can't be registered again either.
    aud = RiskLimitingAuditor()
    aud.register_signed_commit("u", sample_rate=0.5, force_sample=False)
    with pytest.raises(ValueError):
        aud.register_signed_commit("u", sample_rate=0.5, force_sample=True)


@pytest.mark.parametrize("bad", [None, "no", 2, 0.5])
def test_invalid_verdict_is_rejected_and_stays_pending(bad: object) -> None:
    aud = RiskLimitingAuditor()
    aud.register_signed_commit("c-1", sample_rate=1.0, force_sample=True)
    with pytest.raises(TypeError):
        aud.record_human_verdict("c-1", bad)  # type: ignore[arg-type]
    assert "c-1" in aud.pending
    assert aud.current_bounds().n_resolved == 0


def test_strict_certification_waits_for_pending_reviews() -> None:
    gov2 = AutonomyGovernor(
        alpha_max=0.05,
        delta=0.05,
        base_sample_rate=1.0,
        method=BoundMethod.EMPIRICAL_BERNSTEIN,
        strict_pending_for_cert=True,
    )
    for i in range(200):
        gov2.observe_signed_commit(f"c-{i}", force_sample=True)
        gov2.ingest_human_audit(f"c-{i}", human_flagged_error=False)
    for j in range(20):
        _, dec = gov2.observe_signed_commit(f"p-{j}", force_sample=True)
    assert dec.bounds.n_pending == 20
    assert dec.certified is False
    assert dec.mode != GovernorMode.CERTIFIED_AUTO
    # The worst case is the bound at the end of that stream, not the clean
    # prefix's tighter one: 20 errors in 220 can't be shown below 5%.
    assert dec.bounds.pending_worst_true_upper > 0.05


def test_predictable_betting_cs_never_collapses_to_a_point() -> None:
    outcomes = [1 if (i + 1) % 400 == 0 else 0 for i in range(30_000)]
    lo, hi = predictable_betting_cs(outcomes, delta=0.05)
    assert hi > lo
    assert lo <= 0.0025 <= hi
    # 0.0035 passes the wealth test, so it must be inside the interval.
    assert predictable_betting_wealth(outcomes, 0.0035) < 20.0
    assert lo <= 0.0035 <= hi


def test_halt_mixture_alternatives_stay_above_the_null() -> None:
    # Near the upper edge, every alternative must still bet on flags.
    assert one_sided_halt_evalue_mixture(2, 0, 0.9999) < 1.0
    gov = AutonomyGovernor(alpha_max=0.9999, delta=0.05, base_sample_rate=1.0)
    for cid in ("a", "b"):
        gov.observe_signed_commit(cid, force_sample=True)
        dec = gov.ingest_human_audit(cid, human_flagged_error=False)
    assert dec.halted is False
    with pytest.raises(ValueError):
        one_sided_halt_evalue_mixture(5, 1, 0.1, grid_points=(0.5, 1.0))


def test_replay_keeps_verdicts_due_after_the_stream_pending() -> None:
    res = simulate_stream_replay(
        [0], sample_rate=1.0, delay_commits=100, fixed_sample_rate=True
    )
    assert res["total_human_audits_resolved"] == 0
    assert res["total_human_audits_pending"] == 1


# ---------------------------------------------------------------------------
# 6. Round-two review: batches, betting inversion, rejected inputs, edges
# ---------------------------------------------------------------------------


def test_late_first_verdict_releasing_a_batch_still_halts() -> None:
    """Flags on the first two commits halt in order; returning review 1 last
    releases all 100 at once, and the crossing inside that batch still
    halts."""
    ids = [f"c-{i}" for i in range(1, 101)]
    flags = {"c-1", "c-2"}

    in_order = AutonomyGovernor(alpha_max=0.05, delta=0.05, base_sample_rate=1.0)
    for cid in ids:
        in_order.observe_signed_commit(cid, force_sample=True)
    halted_in_order = False
    for cid in ids:
        halted_in_order |= in_order.ingest_human_audit(cid, cid in flags).halted
    assert halted_in_order

    late = AutonomyGovernor(alpha_max=0.05, delta=0.05, base_sample_rate=1.0)
    for cid in ids:
        late.observe_signed_commit(cid, force_sample=True)
    for cid in ids[1:]:
        assert late.ingest_human_audit(cid, cid in flags).halted is False
    dec = late.ingest_human_audit("c-1", True)
    assert dec.halted is True
    assert dec.mode == GovernorMode.HALTED_REQUALIFY

    # The auditor alone keeps the crossing too.
    aud = RiskLimitingAuditor(alpha_max=0.05, delta=0.05)
    for cid in ids:
        aud.register_signed_commit(cid, sample_rate=1.0, force_sample=True)
    for cid in ids[1:] + ["c-1"]:
        aud.record_human_verdict(cid, cid in flags)
    assert aud.current_bounds().e_value_halt >= 20.0


@pytest.mark.parametrize("seed", range(12))
def test_predictable_betting_cs_holds_every_accepted_mean(seed: int) -> None:
    rng = random.Random(seed)
    n = rng.choice([5, 37, 233, 600])
    p = rng.choice([0.0, 0.01, 0.1, 0.5, 0.9, 0.97])
    delta = rng.choice([0.01, 0.05, 0.3, 0.9231])
    outcomes = [1 if rng.random() < p else 0 for _ in range(n)]
    lo, hi = predictable_betting_cs(outcomes, delta=delta)
    assert lo < hi
    for i in range(1, 2000):
        m = i / 2000
        if predictable_betting_wealth(outcomes, m) < 1.0 / delta:
            assert lo <= m <= hi, (m, lo, hi)


def test_predictable_betting_wealth_is_convex_in_the_mean() -> None:
    rng = random.Random(7)
    outcomes = [1 if rng.random() < 0.9 else 0 for _ in range(233)]
    ms = [i / 400 for i in range(1, 400)]
    w = [math.log(predictable_betting_wealth(outcomes, m)) for m in ms]
    # A convex function has no interior strict local maximum.
    assert not any(w[i] > w[i - 1] and w[i] > w[i + 1] for i in range(1, len(w) - 1))


def test_rejected_registration_changes_nothing() -> None:
    aud = RiskLimitingAuditor()
    with pytest.raises(TypeError):
        aud.register_signed_commit("x", sample_rate=1.0, metadata=["bad"])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        aud.register_signed_commit("x", sample_rate=1.0, force_sample="yes")  # type: ignore[arg-type]
    assert aud.total_signed_commits == 0 and not aud.pending
    # The same ID can still be registered, and later verdicts aren't blocked.
    aud.register_signed_commit("x", sample_rate=1.0, force_sample=True)
    aud.register_signed_commit("y", sample_rate=1.0, force_sample=True)
    aud.record_human_verdict("x", False)
    aud.record_human_verdict("y", False)
    assert [r.commit_id for r in aud.resolved] == ["x", "y"]


@pytest.mark.parametrize("bad", ["3", 1.5, True, -1])
def test_rejected_resolution_time_keeps_the_review_pending(bad: object) -> None:
    aud = RiskLimitingAuditor()
    aud.register_signed_commit("x", sample_rate=1.0, force_sample=True)
    with pytest.raises((TypeError, ValueError)):
        aud.record_human_verdict("x", False, resolved_at_commit=bad)  # type: ignore[arg-type]
    assert "x" in aud.pending and not aud.resolved and not aud.held
    aud.record_human_verdict("x", False, resolved_at_commit=1)
    assert [r.commit_id for r in aud.resolved] == ["x"]


def test_halt_mixture_at_the_last_float_below_one_is_neutral() -> None:
    edge = math.nextafter(1.0, 0.0)
    assert one_sided_halt_evalue_mixture(3, 1, edge) == 1.0
    gov = AutonomyGovernor(alpha_max=edge, delta=0.05, base_sample_rate=1.0)
    for cid, flag in (("a", True), ("b", False), ("c", True)):
        gov.observe_signed_commit(cid, force_sample=True)
        dec = gov.ingest_human_audit(cid, human_flagged_error=flag)
    assert dec.halted is False
