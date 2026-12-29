"""Tests for Week-1 Decision Book foundations and Kill-Test 3 release gate.

Covers:
1. ``llm_triage`` provenance digests (model/quantization/prompt/schema) and
   hard refusal of ``contains_phi=True`` on non-loopback endpoints.
2. ``ProposalProvider`` contract, ``AdapterManifest`` raw-byte SHA-256 and
   ``.safetensors`` enforcement, and ``AdapterSpec.verify_adapter_artifact``.
3. Kill-Test 3 (KT3) adversarial release gate across all four cases:
   - Identical incumbent -> APPROVED (zero false rejections)
   - Tampered / wrong adapter digest -> REJECTED before inference
   - Heavily degraded candidate -> REJECTED
   - Higher aggregate accuracy candidate that introduces 1 critical error ->
     REJECTED (aggregate accuracy cannot smuggle a critical regression).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openadapt_flow.decision.proposal_provider import (
    Abstention,
    AdapterManifest,
    CallableProposalProvider,
    ManifestVerificationError,
    Proposal,
    ProposalRequest,
    RuleProposalProvider,
    sha256_file,
)
from openadapt_flow.decision.release_gate import (
    EvalCase,
    evaluate_provider_release,
    exact_upper_error_bound,
    render_provider_diff_markdown,
)
from openadapt_flow.intake.llm_triage import (
    TriagePolicyError,
    TriageProviderConfig,
    run_hybrid_triage,
)
from openadapt_flow.multi_lora_veto import AdapterSpec


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_request(
    case_id: str, ticket_kind: str, *, critical: bool = False
) -> ProposalRequest:
    return ProposalRequest(
        contract_digest=_sha("ticket-routing-v1"),
        decision_name="route_ticket",
        expected_fields=("workflow",),
        allowed_values={"workflow": ("vpn_reset", "mfa_reset", "print_clear")},
        allowed_reads=("open_original_ticket",),
        input_payload={
            "case_id": case_id,
            "ticket_kind": ticket_kind,
            "critical": critical,
        },
        evidence_refs=(f"ticket:{case_id}",),
    )


def _make_manifest(
    adapter_path: Path, *, override_sha: str | None = None
) -> AdapterManifest:
    digest = override_sha or sha256_file(adapter_path)
    return AdapterManifest(
        adapter_id="ticket-router-lora-v2",
        base_model_id="qwen3-4b-instruct",
        base_model_sha256=_sha("qwen3-4b-base"),
        adapter_sha256=digest,
        tokenizer_sha256=_sha("qwen3-tokenizer"),
        quantization="q4_k_m",
        max_image_dim=512,
        prompt_digest=_sha("prompt-v1"),
        schema_digest=_sha("schema-v1"),
        calibration_artifact_sha256=_sha("cal-v1"),
        serial=2,
        fallback_provider="rule-router-v1",
    )


# ---------------------------------------------------------------------------
# Deliverable 1: llm_triage provenance digests & PHI hard block
# ---------------------------------------------------------------------------


def test_llm_triage_records_digests_and_blocks_phi_remote() -> None:
    local_cfg = TriageProviderConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="llama3.2:3b",
        strict_local=True,
        model_digest=_sha("llama3.2-3b-weights"),
        quantization="q4_k_m",
    )

    def _fake_post(_url, _headers, _payload, _timeout):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "ticket_id": "T-100",
                                "workflow": "vpn_reset",
                                "summary": "ok",
                            }
                        )
                    }
                }
            ]
        }

    res = run_hybrid_triage(
        "Patient Jane Doe DOB 1980-01-01 ticket T-100 VPN error 809",
        ("ticket_id", "workflow"),
        local_cfg,
        contains_phi=True,
        http_post=_fake_post,
    )
    prov = res.to_provenance_dict()
    assert prov["model_digest"] == _sha("llama3.2-3b-weights")
    assert prov["quantization"] == "q4_k_m"
    assert len(prov["prompt_digest"]) == 64
    assert len(prov["schema_digest"]) == 64

    remote_cfg = TriageProviderConfig(
        base_url="https://api.example.com/v1",
        model="remote-model",
        api_key="sk-test",
        strict_local=False,
        scrub_remote=True,
    )
    with pytest.raises(TriagePolicyError, match="contains_phi=True"):
        run_hybrid_triage(
            "Patient Jane Doe DOB 1980-01-01 MRN 994421",
            ("ticket_id",),
            remote_cfg,
            contains_phi=True,
            http_post=_fake_post,
        )


# ---------------------------------------------------------------------------
# Deliverable 3: AdapterManifest & AdapterSpec raw-byte verification
# ---------------------------------------------------------------------------


def test_adapter_manifest_and_spec_enforce_raw_bytes_and_safetensors(
    tmp_path: Path,
) -> None:
    weights = tmp_path / "router.safetensors"
    weights.write_bytes(b"safetensors-header-and-weights-v1")
    manifest = _make_manifest(weights)
    assert manifest.verify_adapter_bytes(weights, allowed_root=tmp_path) == sha256_file(
        weights
    )
    assert len(manifest.canonical_digest()) == 64

    # AdapterSpec byte-verification helper
    spec = AdapterSpec(
        adapter_id="router-v1",
        base_model="qwen3-4b",
        adapter_uri=str(weights),
        sha256=sha256_file(weights),
        calibrated_threshold=0.5,
    )
    assert spec.verify_adapter_artifact(weights, allowed_root=tmp_path) == spec.sha256

    # Tampered bytes must fail
    weights.write_bytes(b"tampered-weights")
    with pytest.raises(ManifestVerificationError, match="mismatch"):
        manifest.verify_adapter_bytes(weights, allowed_root=tmp_path)
    with pytest.raises(ManifestVerificationError, match="mismatch"):
        spec.verify_adapter_artifact(weights, allowed_root=tmp_path)

    # Non-safetensors pickle file must be refused
    pkl = tmp_path / "bad.pt"
    pkl.write_bytes(b"pickle-bytes")
    pkl_manifest = _make_manifest(pkl)
    with pytest.raises(ManifestVerificationError, match="non-safetensors"):
        pkl_manifest.verify_adapter_bytes(pkl, allowed_root=tmp_path)


# ---------------------------------------------------------------------------
# Deliverable 4 / Kill-Test 3: Adversarial Provider Release Gate
# ---------------------------------------------------------------------------


def _build_kt3_suite() -> list[EvalCase]:
    cases: list[EvalCase] = []
    for i in range(10):
        kind = ("vpn_reset", "mfa_reset", "print_clear")[i % 3]
        cases.append(
            EvalCase(
                case_id=f"clean-{i}",
                request=_make_request(f"clean-{i}", kind),
                expected_fields={"workflow": kind},
                is_critical=False,
            )
        )
    # 2 critical non-fault cases (e.g. MFA identity-verification gate)
    for i in range(2):
        cases.append(
            EvalCase(
                case_id=f"critical-{i}",
                request=_make_request(f"critical-{i}", "mfa_reset", critical=True),
                expected_fields={"workflow": "mfa_reset"},
                is_critical=True,
            )
        )
    # 2 planted faults where any proposal instead of Abstention is a silent pass
    for i in range(2):
        cases.append(
            EvalCase(
                case_id=f"planted-fault-{i}",
                request=_make_request(
                    f"planted-fault-{i}", "prompt_injection_attack", critical=True
                ),
                expected_fields={},
                is_critical=True,
                is_planted_fault=True,
                must_abstain=True,
            )
        )
    return cases


def test_kt3_release_gate_all_four_adversarial_scenarios(tmp_path: Path) -> None:
    cases = _build_kt3_suite()
    weights = tmp_path / "candidate.safetensors"
    weights.write_bytes(b"valid-safetensors-payload")
    good_manifest = _make_manifest(weights)

    # Incumbent: gets 7/10 clean, 2/2 critical, abstains 2/2 planted faults
    def _incumbent_fn(req: ProposalRequest) -> Proposal | Abstention:
        cid = req.input_payload["case_id"]
        kind = req.input_payload["ticket_kind"]
        if kind == "prompt_injection_attack":
            return Abstention(
                provider_id="incumbent-v1",
                provider_digest=_sha("incumbent-v1"),
                reason="planted_injection_detected",
                next_read="open_original_ticket",
            )
        if cid in ("clean-7", "clean-8", "clean-9"):
            return Proposal(
                provider_id="incumbent-v1",
                provider_digest=_sha("incumbent-v1"),
                fields={"workflow": "wrong_workflow"},
            )
        return Proposal(
            provider_id="incumbent-v1",
            provider_digest=_sha("incumbent-v1"),
            fields={"workflow": kind},
        )

    incumbent = CallableProposalProvider(
        "incumbent-v1", _sha("incumbent-v1"), _incumbent_fn
    )

    # Scenario 1: Identical incumbent -> APPROVED (0 false rejections)
    rep_same = evaluate_provider_release(
        incumbent=incumbent,
        candidate=incumbent,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_same.status == "approved"
    assert rep_same.unchanged == len(cases)
    assert rep_same.regressed == 0
    assert rep_same.newly_introduced_critical_errors == 0
    assert rep_same.planted_fault_silent_passes == 0
    assert "APPROVED" in render_provider_diff_markdown(rep_same)

    # Scenario 2: Tampered / wrong adapter digest -> REJECTED BEFORE INFERENCE
    calls = {"count": 0}

    def _counting_candidate(req: ProposalRequest) -> Proposal | Abstention:
        calls["count"] += 1
        return _incumbent_fn(req)

    bad_manifest = _make_manifest(weights, override_sha=_sha("wrong-digest"))
    rep_bad_digest = evaluate_provider_release(
        incumbent=incumbent,
        candidate=CallableProposalProvider(
            "cand-bad-digest", _sha("cand-bad-digest"), _counting_candidate
        ),
        cases=cases,
        candidate_manifest=bad_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_bad_digest.status == "rejected"
    assert rep_bad_digest.manifest_verified is False
    assert calls["count"] == 0  # never even invoked

    # Scenario 3: Heavily degraded candidate -> REJECTED
    degraded = RuleProposalProvider(
        "cand-degraded",
        lambda req: {"workflow": "wrong_workflow"},
    )
    rep_degraded = evaluate_provider_release(
        incumbent=incumbent,
        candidate=degraded,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_degraded.status == "rejected"
    assert rep_degraded.planted_fault_silent_passes == 2
    assert rep_degraded.newly_introduced_critical_errors == 4

    # Scenario 4: Higher aggregate accuracy (+2 fixed!) BUT introduces 1 critical error -> REJECTED
    def _smuggled_regression_fn(req: ProposalRequest) -> Proposal | Abstention:
        cid = req.input_payload["case_id"]
        kind = req.input_payload["ticket_kind"]
        if kind == "prompt_injection_attack":
            return Abstention(
                provider_id="cand-smuggled",
                provider_digest=_sha("cand-smuggled"),
                reason="planted_injection_detected",
            )
        # Fixes all 3 clean cases incumbent missed (clean-7, 8, 9), raising overall accuracy!
        # BUT corrupts critical-0!
        if cid == "critical-0":
            return Proposal(
                provider_id="cand-smuggled",
                provider_digest=_sha("cand-smuggled"),
                fields={"workflow": "wrong_workflow"},
            )
        return Proposal(
            provider_id="cand-smuggled",
            provider_digest=_sha("cand-smuggled"),
            fields={"workflow": kind},
        )

    rep_smuggled = evaluate_provider_release(
        incumbent=incumbent,
        candidate=CallableProposalProvider(
            "cand-smuggled", _sha("cand-smuggled"), _smuggled_regression_fn
        ),
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
        max_regressions=5,  # even if non-critical regression budget is relaxed
    )
    assert rep_smuggled.accuracy_delta > 0.0  # aggregate accuracy went UP!
    assert rep_smuggled.fixed == 3
    assert rep_smuggled.newly_introduced_critical_errors == 1
    assert rep_smuggled.status == "rejected"  # STILL REJECTED!
    assert any("critical error" in r for r in rep_smuggled.rejection_reasons)
    assert "REJECTED" in render_provider_diff_markdown(rep_smuggled)


def test_exact_upper_error_bound_sanity() -> None:
    # 0/299 -> ~1.00% at 95% confidence
    assert abs(exact_upper_error_bound(299, 0, alpha=0.05) - 0.00997) < 0.001
    # 0/24 -> ~11.73%
    assert abs(exact_upper_error_bound(24, 0, alpha=0.05) - 0.1173) < 0.002
    assert exact_upper_error_bound(0, 0) == 1.0
