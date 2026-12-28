"""Tests for scripts/commons_scale_engine.py."""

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
    DawidSkeneAdjudicator,
    EvidenceStore,
    SUPPORTED_BENCHMARKS,
    TiledMerkleLog,
    compute_super_root,
)


def test_tiled_merkle_log_10k_entries_speed_and_proofs(tmp_path: Path) -> None:
    t0 = time.perf_counter()
    log = TiledMerkleLog(origin="openadapt.ai/commons/osworld/v1", tile_height=8)
    entries = [{"seq": i, "verdict": "right" if i % 10 else "wrong"} for i in range(10_000)]
    log.extend(entries)
    root = log.root_hash()
    cp = log.checkpoint()
    assert log.verify_checkpoint(cp)

    for idx in (0, 1, 255, 256, 4999, 9999):
        proof = log.inclusion_proof(idx)
        assert proof.root_hash == root
        assert TiledMerkleLog.verify_inclusion(proof)

    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"10k tiled Merkle build + prove took {elapsed:.2f}s"

    stats = log.export_static_tiles(tmp_path)
    assert stats["tiles_written"] >= 40  # ceil(10000 / 256) = 40 base tiles + upper tile
    assert (tmp_path / "tiles" / "0" / "0.bin").exists()

    super_root = compute_super_root({"osworld": root, "swebench": "a" * 64})
    assert len(super_root) == 64


def test_dawid_skene_early_stop_shadow_downweight_and_anonymous_zero_weight() -> None:
    adj = DawidSkeneAdjudicator(prior_false_pass=0.10, upper_stop=0.99, lower_stop=0.01)

    # Calibrate 3 strong verified judges on hidden gold controls
    for j in ("alice", "bob", "carol"):
        for _ in range(8):
            adj.record_control_outcome(j, "false_pass", "false_pass", trust_tier="verified_account")
            adj.record_control_outcome(j, "valid", "valid", trust_tier="verified_account")

    # Bad actor fails hidden controls -> silently shadow-downweighted
    for _ in range(6):
        adj.record_control_outcome("spammer", "valid", "false_pass", trust_tier="verified_account")
    assert adj.judges["spammer"].shadow_weight < 0.01

    # Anonymous unverified_public votes carry zero weight even if 50 of them vote
    anon_votes = [
        {"judge_id": f"anon-{i}", "verdict": "false_pass", "trust_tier": "unverified_public"}
        for i in range(50)
    ]
    res_anon = adj.adjudicate("ep-1", anon_votes)
    assert res_anon.weighted_votes == 0
    assert res_anon.ignored_unverified_votes == 50
    assert res_anon.decision == "needs_more_votes"

    # Three calibrated verified judges agreeing triggers SPRT early stopping
    res_verified = adj.adjudicate(
        "ep-1",
        [
            {"judge_id": "alice", "verdict": "false_pass", "trust_tier": "verified_account"},
            {"judge_id": "bob", "verdict": "false_pass", "trust_tier": "verified_account"},
            {"judge_id": "carol", "verdict": "false_pass", "trust_tier": "verified_account"},
            {"judge_id": "spammer", "verdict": "valid", "trust_tier": "verified_account"},
        ],
    )
    assert res_verified.stopped_early is True
    assert res_verified.decision == "false_pass"
    assert res_verified.posterior_false_pass >= 0.99


def test_active_testing_estimator_separates_pass_and_fail_strata() -> None:
    # 100 PASS runs with uniform inclusion probability 0.25, 3 false passes
    pass_obs = [{"is_error": i < 3, "inclusion_probability": 0.25} for i in range(100)]
    est_pass_only = ActiveTestingEstimator.verified_net_score(0.40, pass_obs, [])
    assert est_pass_only["verified_net_score"] is None
    assert abs(est_pass_only["pass_false_pass_rate"]["weighted_error_rate"] - 0.03) < 1e-6

    # Add 100 FAIL runs with 5 false rejections -> net score computable
    fail_obs = [{"is_error": i < 5, "inclusion_probability": 0.25} for i in range(100)]
    est_both = ActiveTestingEstimator.verified_net_score(0.40, pass_obs, fail_obs)
    # 0.40 * (1 - 0.03) + 0.60 * 0.05 = 0.388 + 0.030 = 0.418
    assert abs(est_both["verified_net_score"] - 0.418) < 1e-6


def test_evidence_store_license_gate_and_strict_tenant_isolation() -> None:
    store = EvidenceStore()
    digest = "ab" * 32

    # MIT can materialize to public CAS
    pub = store.register_reference(
        source="xlangai/ubuntu_osworld_verified_trajs",
        revision="main",
        archive_member="os/5812b315/step_7.png",
        sha256=digest,
        license="MIT",
        materialize=True,
    )
    assert pub.materialized_key == f"public/cas/sha256/ab/ab/{digest}.webp"

    # Restricted license (AppWorld/GAIA) refused for public mirror, allowed reference-only
    with pytest.raises(PermissionError):
        store.register_reference(
            source="gaia-benchmark/GAIA",
            revision="v1",
            archive_member="q1.png",
            sha256=digest,
            license="CC-BY-NC-4.0",
            materialize=True,
        )
    ref_only = store.register_reference(
        source="gaia-benchmark/GAIA",
        revision="v1",
        archive_member="q1.png",
        sha256=digest,
        license="CC-BY-NC-4.0",
        materialize=False,
    )
    assert ref_only.materialized_key is None

    # Enterprise tenants NEVER deduplicate blobs across tenants
    t1 = store.register_reference(
        source="clinic-a", revision="1", archive_member="s.png",
        sha256=digest, license="private", tenant_id="tenant_alpha", materialize=True,
    )
    t2 = store.register_reference(
        source="clinic-b", revision="1", archive_member="s.png",
        sha256=digest, license="private", tenant_id="tenant_beta", materialize=True,
    )
    assert t1.materialized_key != t2.materialized_key
    assert t1.materialized_key.startswith("tenants/tenant_alpha/")
    assert t2.materialized_key.startswith("tenants/tenant_beta/")


def test_adapter_registry_covers_all_9_benchmarks_and_atif_v2() -> None:
    assert "harbor_atif_v2" in SUPPORTED_BENCHMARKS
    assert len(SUPPORTED_BENCHMARKS) >= 10

    atif2 = AdapterRegistry.normalize(
        "harbor_atif_v2",
        {
            "task_id": "calc-01",
            "session_id": "sess-99",
            "instruction": "Update budget total",
            "reward": 1.0,
            "final_state_bundle": {"sha256": "1" * 64},
            "steps": [{"observation_image": "step1.png"}],
            "license": "MIT",
        },
    )
    assert atif2.schema_version == "commons.episode/1.0"
    assert atif2.official_verdict == "PASS"
    assert atif2.evidence_flags["has_reopen"] is True
    assert atif2.evidence_flags["atif_version"] == "2.0"

    for bench in SUPPORTED_BENCHMARKS:
        if bench == "harbor_atif_v2":
            continue
        ep = AdapterRegistry.normalize(
            bench,
            {"task_id": f"t-{bench}", "instruction": "Do task", "score": 1.0},
        )
        assert ep.benchmark == bench
        assert len(ep.episode_digest) == 64
