"""Tests for scripts/commons_scale_engine.py (including P0/P1 security regressions)."""

from __future__ import annotations

from pathlib import Path
import sys
import time
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from commons_scale_engine import (
    ActiveTestingEstimator,
    AdapterRegistry,
    CalibratedBayesAdjudicator,
    EvidenceStore,
    SUPPORTED_BENCHMARKS,
    SignedCheckpoint,
    TiledMerkleLog,
    compute_super_root,
)


def test_tiled_merkle_log_10k_entries_consistency_partial_tiles_and_no_downgrade(tmp_path: Path) -> None:
    t0 = time.perf_counter()
    secret = b"0123456789abcdef0123456789abcdef"
    log = TiledMerkleLog(origin="openadapt.ai/commons/osworld/v1", tile_height=8, hmac_secret=secret)
    log.extend([{"seq": i} for i in range(10_000)])
    root = log.root_hash()
    cp = log.checkpoint()
    assert cp.algorithm == "hmac-sha256"
    assert log.verify_checkpoint(cp)

    # Wrong origin or forged algorithm rejected
    wrong_origin = SignedCheckpoint("evil.example", cp.tree_size, cp.root_hash, cp.timestamp_utc, cp.key_id, cp.signature_hex, cp.algorithm)
    assert not log.verify_checkpoint(wrong_origin)

    # Unsigned log has no hardcoded default secret
    unsigned_log = TiledMerkleLog(origin="openadapt.ai/commons/unsigned")
    unsigned_log.append({"a": 1})
    ucp = unsigned_log.checkpoint()
    assert ucp.algorithm == "unsigned"
    assert not unsigned_log.verify_checkpoint(ucp)

    # Inclusion proofs verified against trusted root + malformed hex rejected cleanly
    for idx in (0, 255, 256, 9999):
        proof = log.inclusion_proof(idx)
        assert TiledMerkleLog.verify_inclusion(proof, trusted_root=root)
        assert not TiledMerkleLog.verify_inclusion(proof, trusted_root="0" * 64)

    # RFC 6962 consistency proof across sizes
    small = TiledMerkleLog(origin="openadapt.ai/commons/c")
    small.extend([{"i": i} for i in range(13)])
    cproof = small.consistency_proof(5)
    assert TiledMerkleLog.verify_consistency(cproof)

    elapsed = time.perf_counter() - t0
    assert elapsed < 2.5

    # Full tiles go to tiles/0/{idx}.bin; partial right-edge tile goes to .p/{width}.bin
    stats = log.export_static_tiles(tmp_path)
    assert stats["tiles_written"] >= 40
    assert (tmp_path / "tiles" / "0" / "0.bin").exists()
    assert (tmp_path / "tiles" / "0" / "39.p" / "16.bin").exists()

    assert len(compute_super_root({"osworld": root, "swebench": "a" * 64})) == 64


def test_adjudicator_blocks_ballot_stuffing_normalizes_verdicts_and_preserves_abstention() -> None:
    adj = CalibratedBayesAdjudicator(prior_false_pass=0.10, upper_stop=0.99, lower_stop=0.01)
    for j in ("alice", "bob", "carol"):
        for _ in range(8):
            adj.record_control_outcome(j, "wrong", "false_pass", trust_tier="verified_account")
            adj.record_control_outcome(j, "right", "valid", trust_tier="verified_account")

    # Honest cant_tell on a control must NOT slash shadow_weight
    w_before = adj.judges["alice"].shadow_weight
    adj.record_control_outcome("alice", "cant_tell", "false_pass", trust_tier="verified_account")
    assert adj.judges["alice"].shadow_weight == w_before

    # Ballot stuffing: 10 duplicate votes from alice count as only 1 vote
    dup_res = adj.adjudicate("ep-dup", [{"judge_id": "alice", "verdict": "wrong"}] * 10)
    assert dup_res.weighted_votes == 1
    assert dup_res.duplicate_votes_ignored == 9

    # Unregistered judge trying to self-assert verified_account gets zero weight
    self_assert = adj.adjudicate(
        "ep-anon",
        [{"judge_id": "attacker", "verdict": "false_pass", "trust_tier": "verified_account"}],
    )
    assert self_assert.weighted_votes == 0
    assert self_assert.ignored_unverified_votes == 1

    # Three distinct verified judges using SQL vocabulary ('wrong') stop early
    res = adj.adjudicate(
        "ep-ok",
        [
            {"judge_id": "alice", "verdict": "wrong"},
            {"judge_id": "bob", "verdict": "wrong"},
            {"judge_id": "carol", "verdict": "wrong"},
        ],
    )
    assert res.stopped_early is True
    assert res.decision == "false_pass"


def test_active_testing_estimator_guards_both_strata_and_nan() -> None:
    fail_obs = [{"is_error": i < 5, "inclusion_probability": 0.25} for i in range(100)]
    # Missing PASS stratum must return None, never assume 0% false passes
    est_no_pass = ActiveTestingEstimator.verified_net_score(0.70, [], fail_obs)
    assert est_no_pass["verified_net_score"] is None

    with pytest.raises(ValueError):
        ActiveTestingEstimator.estimate_stratum("PASS", [{"is_error": True, "inclusion_probability": float("nan")}])

    pass_obs = [{"is_error": i < 3, "inclusion_probability": 0.25} for i in range(100)]
    est_both = ActiveTestingEstimator.verified_net_score(0.40, pass_obs, fail_obs)
    assert abs(est_both["verified_net_score"] - 0.418) < 1e-6
    assert est_both["verified_net_ci_95"] is not None


def test_evidence_store_blocks_traversal_and_tenant_collisions() -> None:
    store = EvidenceStore()
    digest = "ab" * 32

    with pytest.raises(ValueError):
        store.object_key("../../etc/passwd")
    with pytest.raises(ValueError):
        store.object_key(digest, tenant_id="acme.inc")
    with pytest.raises(ValueError):
        store.object_key(digest, tenant_id="")
    with pytest.raises(PermissionError):
        store.register_reference(
            source="unknown", revision="1", archive_member="x.png", sha256=digest, materialize=True
        )

    t1 = store.object_key(digest, tenant_id="tenant_alpha")
    t2 = store.object_key(digest, tenant_id="tenant_beta")
    assert t1 != t2 and t1.startswith("tenants/tenant_alpha/")


def test_adapter_registry_parses_string_scores_booleans_and_defaults_restricted() -> None:
    ep_pass = AdapterRegistry.normalize(
        "osworld", {"task_id": "t1", "run_id": "r1", "score": "1.0", "instruction": "Do X"}
    )
    assert ep_pass.official_verdict == "PASS"
    assert ep_pass.evidence_flags["license"] == "restricted"

    ep_fail = AdapterRegistry.normalize(
        "osworld", {"task_id": "t1", "run_id": "r1", "score": "0.0", "instruction": "Do X"}
    )
    assert ep_fail.official_verdict == "FAIL"
    assert ep_pass.episode_digest != ep_fail.episode_digest

    with pytest.raises(ValueError):
        AdapterRegistry.normalize("swe_bench", {"task_id": "t1", "run_id": "r1", "resolved": "false"})
