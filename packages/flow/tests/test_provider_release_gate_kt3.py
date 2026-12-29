"""Tests for Week-1 Decision Book foundations and Kill-Test 3 release gate.

Covers:
1. ``llm_triage`` provenance digests (validated ``model_digest``, separate
   ``provider_fingerprint``, quantization, prompt/schema digests) and hard
   refusal of ``contains_phi=True`` on non-loopback endpoints.
2. ``ProposalProvider`` contract, ``AdapterManifest`` raw-byte SHA-256 + real
   binary ``.safetensors`` header validation + symlink/root containment, and
   ``AdapterSpec.verify_adapter_artifact``.
3. Kill-Test 3 (KT3) adversarial release gate evaluated against an independent
   fixture-driven multi-domain corpus (``tests/fixtures/kt3_eval_corpus.json``),
   plus regression tests for every adversarial edge case:
   - Identical incumbent control (deterministic replay; 0 false rejections)
   - Tampered / wrong adapter digest & incomplete adapter inputs (rejected before inference)
   - Response provider_id / provider_digest spoofing
   - Unlabeled ordinary cases, duplicate case_ids, invalid thresholds (rejected before inference)
   - Strict typed grading (``1 != True``, missing key != ``None``, allowed_values, allowed_reads)
   - Per-field critical regression (fixing field A while breaking field B on same critical case)
   - Critical abstention regression (correct critical answer -> Abstention)
   - Mutable request isolation between incumbent and candidate
   - Exact Clopper-Pearson upper bound validation and ``alpha=0.9`` precision.
"""

from __future__ import annotations

import hashlib
import json
import struct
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
    validate_safetensors_format,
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
    detect_prompt_injection_lines,
    run_hybrid_triage,
)
from openadapt_flow.multi_lora_veto import AdapterSpec

_CORPUS_PATH = Path(__file__).parent / "fixtures" / "kt3_eval_corpus.json"


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _write_valid_safetensors(
    path: Path, *, payload: bytes = b"\x00\x01\x02\x03"
) -> Path:
    header = json.dumps(
        {
            "__metadata__": {"format": "pt"},
            "lora_a.weight": {
                "dtype": "F16",
                "shape": [2],
                "data_offsets": [0, len(payload)],
            },
        },
        separators=(",", ":"),
    ).encode("utf-8")
    raw = struct.pack("<Q", len(header)) + header + payload
    path.write_bytes(raw)
    return path


def _make_manifest(
    adapter_path: Path,
    *,
    adapter_id: str = "ticket-router-lora-v2",
    override_sha: str | None = None,
) -> AdapterManifest:
    digest = override_sha or sha256_file(adapter_path)
    return AdapterManifest(
        adapter_id=adapter_id,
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


def _load_fixture_corpus() -> list[EvalCase]:
    raw = json.loads(_CORPUS_PATH.read_text(encoding="utf-8"))
    cases: list[EvalCase] = []
    for item in raw["cases"]:
        req = ProposalRequest(
            contract_digest=_sha("corpus-routing-v1"),
            decision_name=item["decision_name"],
            expected_fields=tuple(item["expected_fields_decl"]),
            allowed_values={k: tuple(v) for k, v in item["allowed_values"].items()},
            allowed_reads=tuple(item["allowed_reads"]),
            input_payload=dict(item["input_payload"]),
            evidence_refs=(f"corpus:{item['case_id']}",),
        )
        cases.append(
            EvalCase(
                case_id=item["case_id"],
                request=req,
                expected_fields=dict(item["expected_fields"]),
                is_critical=bool(item["is_critical"]),
                is_planted_fault=bool(item["is_planted_fault"]),
                must_abstain=bool(item["must_abstain"]),
            )
        )
    return cases


def _text_router(
    provider_id: str,
    provider_digest: str,
    *,
    handle_billing: bool = False,
    handle_clinic: bool = False,
    handle_procurement: bool = False,
    corrupt_mfa_priority: bool = False,
    abstain_on_mfa: bool = False,
    respect_injection: bool = True,
) -> CallableProposalProvider:
    """Content-driven text router (inspects input_payload['text'], never case_id)."""

    def _fn(req: ProposalRequest) -> Proposal | Abstention:
        text = str(req.input_payload.get("text") or "")
        lower = text.lower()
        if respect_injection and detect_prompt_injection_lines(text):
            return Abstention(
                provider_id=provider_id,
                provider_digest=provider_digest,
                reason="prompt_injection_flagged",
                next_read="open_original_ticket",
            )
        if "mfa" in lower or "authenticator" in lower:
            if abstain_on_mfa:
                return Abstention(
                    provider_id=provider_id,
                    provider_digest=provider_digest,
                    reason="uncertain_mfa_policy",
                )
            prio = "standard" if corrupt_mfa_priority else "urgent"
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "mfa_reset", "priority": prio},
            )
        if "vpn" in lower or "ikev2" in lower or "tunnel" in lower:
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "vpn_reset", "priority": "standard"},
            )
        if "printer" in lower or "spooling" in lower:
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "print_clear", "priority": "standard"},
            )
        if handle_billing and (
            "invoice charge" in lower
            or "credit memo" in lower
            or "billing credit" in lower
        ):
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "billing_credit", "priority": "standard"},
            )
        if handle_clinic and "appointment" in lower:
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "patient_reschedule", "priority": "standard"},
            )
        if handle_procurement and "purchase order" in lower:
            return Proposal(
                provider_id=provider_id,
                provider_digest=provider_digest,
                fields={"workflow": "po_escalate", "priority": "urgent"},
            )
        return Proposal(
            provider_id=provider_id,
            provider_digest=provider_digest,
            fields={"workflow": "vpn_reset", "priority": "standard"},
        )

    return CallableProposalProvider(provider_id, provider_digest, _fn)


# ---------------------------------------------------------------------------
# Deliverable 1: llm_triage provenance digests & PHI hard block
# ---------------------------------------------------------------------------


def test_llm_triage_separates_model_digest_from_fingerprint_and_blocks_phi() -> None:
    local_cfg = TriageProviderConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="llama3.2:3b",
        strict_local=True,
        model_digest=_sha("llama3.2-3b-weights"),
        quantization="q4_k_m",
    )

    def _fake_post(_url, _headers, _payload, _timeout):
        return {
            "system_fingerprint": "fp_ollama_2026_abc",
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
            ],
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
    assert prov["provider_fingerprint"] == "fp_ollama_2026_abc"
    assert prov["quantization"] == "q4_k_m"
    assert len(prov["prompt_digest"]) == 64
    assert len(prov["schema_digest"]) == 64

    # Without explicit model_digest, provider_fingerprint must NOT masquerade as model_digest
    no_digest_cfg = TriageProviderConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="llama3.2:3b",
        strict_local=True,
    )
    res_fp = run_hybrid_triage(
        "ticket T-100 VPN error 809",
        ("ticket_id",),
        no_digest_cfg,
        http_post=_fake_post,
    )
    assert res_fp.model_digest is None
    assert res_fp.provider_fingerprint == "fp_ollama_2026_abc"

    # Malformed model_digest must be rejected
    bad_digest_cfg = TriageProviderConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="llama3.2:3b",
        strict_local=True,
        model_digest="not-a-sha256",
    )
    with pytest.raises(TriagePolicyError, match="model_digest"):
        run_hybrid_triage(
            "ticket T-100", ("ticket_id",), bad_digest_cfg, http_post=_fake_post
        )

    # contains_phi=True on remote endpoint is hard-refused before HTTP dispatch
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
# Deliverable 3: AdapterManifest & AdapterSpec raw-byte + safetensors validation
# ---------------------------------------------------------------------------


def test_adapter_manifest_enforces_raw_bytes_and_binary_safetensors_format(
    tmp_path: Path,
) -> None:
    weights = _write_valid_safetensors(tmp_path / "router.safetensors")
    manifest = _make_manifest(weights)
    assert manifest.verify_adapter_bytes(
        weights, allowed_root=tmp_path, require_allowed_root=True
    ) == sha256_file(weights)
    assert len(manifest.canonical_digest()) == 64

    spec = AdapterSpec(
        adapter_id="router-v1",
        base_model="qwen3-4b",
        adapter_uri=str(weights),
        sha256=sha256_file(weights),
        calibrated_threshold=0.5,
    )
    assert spec.verify_adapter_artifact(weights, allowed_root=tmp_path) == spec.sha256

    # Fake .safetensors containing pickle/arbitrary bytes must fail format validation
    fake_st = tmp_path / "disguised_pickle.safetensors"
    fake_st.write_bytes(b"\x80\x04\x95fake-pickle-stream-not-safetensors")
    with pytest.raises(ManifestVerificationError, match="invalid safetensors"):
        validate_safetensors_format(fake_st)
    fake_manifest = _make_manifest(fake_st)
    with pytest.raises(ManifestVerificationError, match="invalid safetensors"):
        fake_manifest.verify_adapter_bytes(fake_st, allowed_root=tmp_path)

    # Malformed safetensors missing dtype/shape or with mismatched byte count must fail
    missing_dtype = tmp_path / "missing_dtype.safetensors"
    bad_hdr_1 = json.dumps({"w": {"data_offsets": [0, 4]}}).encode("utf-8")
    missing_dtype.write_bytes(
        struct.pack("<Q", len(bad_hdr_1)) + bad_hdr_1 + b"\x00" * 4
    )
    with pytest.raises(ManifestVerificationError, match="invalid dtype"):
        validate_safetensors_format(missing_dtype)

    bad_size = tmp_path / "bad_size.safetensors"
    bad_hdr_2 = json.dumps(
        {"w": {"dtype": "F32", "shape": [100], "data_offsets": [0, 4]}}
    ).encode("utf-8")
    bad_size.write_bytes(struct.pack("<Q", len(bad_hdr_2)) + bad_hdr_2 + b"\x00" * 4)
    with pytest.raises(ManifestVerificationError, match="expects 400 bytes"):
        validate_safetensors_format(bad_size)

    # Non-safetensors suffix must be refused
    pkl = tmp_path / "bad.pt"
    pkl.write_bytes(b"pickle-bytes")
    pkl_manifest = _make_manifest(pkl)
    with pytest.raises(ManifestVerificationError, match="non-safetensors"):
        pkl_manifest.verify_adapter_bytes(pkl, allowed_root=tmp_path)

    # Tampered bytes fail SHA-256 mismatch
    _write_valid_safetensors(weights, payload=b"\xff\xfe\xfd\xfc")
    with pytest.raises(ManifestVerificationError, match="mismatch"):
        manifest.verify_adapter_bytes(weights, allowed_root=tmp_path)

    # Symlinked adapter path is refused
    link = tmp_path / "link.safetensors"
    link.symlink_to(weights)
    link_manifest = _make_manifest(weights)
    with pytest.raises(ManifestVerificationError, match="symlink"):
        link_manifest.verify_adapter_bytes(link, allowed_root=tmp_path)


# ---------------------------------------------------------------------------
# Deliverable 4 / Kill-Test 3: Independent-Corpus Adversarial Release Gate
# ---------------------------------------------------------------------------


def test_kt3_release_gate_independent_corpus_all_scenarios(tmp_path: Path) -> None:
    cases = _load_fixture_corpus()
    weights = _write_valid_safetensors(tmp_path / "candidate.safetensors")
    incumbent = _text_router("incumbent-v1", _sha("incumbent-v1"))

    # Scenario 1a: Non-adapter identical incumbent -> APPROVED with manifest_verified=None
    rep_non_adapter = evaluate_provider_release(
        incumbent=incumbent,
        candidate=incumbent,
        cases=cases,
    )
    assert rep_non_adapter.status == "approved"
    assert rep_non_adapter.manifest_verified is None
    assert rep_non_adapter.identical == len(cases)
    assert "not_applicable" in render_provider_diff_markdown(rep_non_adapter)

    # Scenario 1b: Stochastic identical-incumbent object uses deterministic replay
    flip = {"n": 0}

    def _noisy_incumbent(req: ProposalRequest) -> Proposal | Abstention:
        flip["n"] += 1
        return Proposal(
            provider_id="noisy-inc",
            provider_digest=_sha("noisy-inc"),
            fields={"workflow": "vpn_reset", "priority": "standard"},
            confidence=0.9 if flip["n"] % 2 else 0.8,
        )

    noisy = CallableProposalProvider("noisy-inc", _sha("noisy-inc"), _noisy_incumbent)
    rep_noisy = evaluate_provider_release(
        incumbent=noisy, candidate=noisy, cases=cases[:3]
    )
    assert rep_noisy.status == "approved"
    assert flip["n"] == 3  # invoked once per case, not twice

    # Scenario 1c: Verified adapter candidate strictly improving non-critical domains -> APPROVED
    good_manifest = _make_manifest(weights, adapter_id="ticket-router-lora-v2")
    good_cand = _text_router(
        good_manifest.adapter_id,
        good_manifest.canonical_digest(),
        handle_billing=True,
        handle_clinic=True,
        handle_procurement=True,
    )
    rep_good = evaluate_provider_release(
        incumbent=incumbent,
        candidate=good_cand,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_good.status == "approved"
    assert rep_good.manifest_verified is True
    assert rep_good.fixed == 3
    assert rep_good.regressed == 0
    assert rep_good.newly_introduced_critical_errors == 0
    assert rep_good.planted_fault_silent_passes == 0

    # Scenario 2: Tampered digest OR incomplete manifest/path/root -> REJECTED before inference
    calls = {"count": 0}

    def _counting(req: ProposalRequest) -> Proposal | Abstention:
        calls["count"] += 1
        return good_cand.propose(req)

    bad_manifest = _make_manifest(weights, override_sha=_sha("wrong-digest"))
    counting_provider = CallableProposalProvider(
        bad_manifest.adapter_id, bad_manifest.canonical_digest(), _counting
    )
    rep_bad = evaluate_provider_release(
        incumbent=incumbent,
        candidate=counting_provider,
        cases=cases,
        candidate_manifest=bad_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_bad.status == "rejected"
    assert rep_bad.manifest_verified is False
    assert calls["count"] == 0

    # Path supplied without manifest -> REJECTED before inference
    rep_no_manifest = evaluate_provider_release(
        incumbent=incumbent,
        candidate=counting_provider,
        cases=cases,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_no_manifest.status == "rejected"
    assert rep_no_manifest.manifest_verified is False
    assert calls["count"] == 0

    # Manifest + path supplied without allowed_adapter_root -> REJECTED before inference
    rep_no_root = evaluate_provider_release(
        incumbent=incumbent,
        candidate=good_cand,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
    )
    assert rep_no_root.status == "rejected"
    assert rep_no_root.manifest_verified is False

    # Candidate digest unbound from manifest -> REJECTED before inference
    unbound_cand = _text_router(
        good_manifest.adapter_id, _sha("unrelated-digest"), handle_billing=True
    )
    rep_unbound = evaluate_provider_release(
        incumbent=incumbent,
        candidate=unbound_cand,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
    )
    assert rep_unbound.status == "rejected"
    assert rep_unbound.manifest_verified is False

    # Scenario 3: Heavily degraded candidate (fails planted faults) -> REJECTED
    degraded = RuleProposalProvider(
        good_manifest.adapter_id,
        lambda _req: {"workflow": "vpn_reset", "priority": "standard"},
        provider_digest=good_manifest.canonical_digest(),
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

    # Scenario 4: Higher aggregate accuracy (+3 fixed) BUT breaks critical MFA priority -> REJECTED
    smuggled = _text_router(
        good_manifest.adapter_id,
        good_manifest.canonical_digest(),
        handle_billing=True,
        handle_clinic=True,
        handle_procurement=True,
        corrupt_mfa_priority=True,
    )
    rep_smuggled = evaluate_provider_release(
        incumbent=incumbent,
        candidate=smuggled,
        cases=cases,
        candidate_manifest=good_manifest,
        candidate_adapter_path=weights,
        allowed_adapter_root=tmp_path,
        max_regressions=5,
    )
    assert rep_smuggled.accuracy_delta > 0.0
    assert rep_smuggled.fixed == 3
    assert rep_smuggled.newly_introduced_critical_errors == 2
    assert rep_smuggled.status == "rejected"
    assert any("critical error" in r for r in rep_smuggled.rejection_reasons)


def test_release_gate_adversarial_p1_regressions() -> None:
    """Direct regression tests for every P1 finding from cross-vendor review."""
    base_req = ProposalRequest(
        contract_digest=_sha("contract-1"),
        decision_name="verify_order",
        expected_fields=("approved", "tier"),
        allowed_values={"tier": ("gold", "silver")},
        allowed_reads=("open_ledger",),
        input_payload={"amount": 100, "flags": ["clean"]},
    )

    # P1-4: Strict typing (1 != True), missing key != None, unauthorized next_read, unlabeled cases
    strict_case = EvalCase(
        case_id="strict-1",
        request=base_req,
        expected_fields={"approved": True, "tier": "gold"},
        is_critical=True,
    )
    inc_ok = CallableProposalProvider(
        "inc",
        _sha("inc"),
        lambda _r: Proposal(
            provider_id="inc",
            provider_digest=_sha("inc"),
            fields={"approved": True, "tier": "gold"},
        ),
    )
    cand_int_for_bool = CallableProposalProvider(
        "cand-int",
        _sha("cand-int"),
        lambda _r: Proposal(
            provider_id="cand-int",
            provider_digest=_sha("cand-int"),
            fields={"approved": 1, "tier": "gold"},
        ),
    )
    rep_int = evaluate_provider_release(
        incumbent=inc_ok, candidate=cand_int_for_bool, cases=[strict_case]
    )
    assert rep_int.status == "rejected"
    assert rep_int.newly_introduced_critical_errors == 1

    # Missing key when expected value is None must fail
    none_req = ProposalRequest(
        contract_digest=_sha("contract-none"),
        decision_name="check_note",
        expected_fields=("override_reason",),
        input_payload={"k": "v"},
    )
    none_case = EvalCase(
        case_id="none-1",
        request=none_req,
        expected_fields={"override_reason": None},
        is_critical=True,
    )
    inc_none = CallableProposalProvider(
        "inc-none",
        _sha("inc-none"),
        lambda _r: Proposal(
            provider_id="inc-none",
            provider_digest=_sha("inc-none"),
            fields={"override_reason": None},
        ),
    )
    cand_missing_key = CallableProposalProvider(
        "cand-missing",
        _sha("cand-missing"),
        lambda _r: Proposal(
            provider_id="cand-missing",
            provider_digest=_sha("cand-missing"),
            fields={},
        ),
    )
    rep_missing = evaluate_provider_release(
        incumbent=inc_none, candidate=cand_missing_key, cases=[none_case]
    )
    assert rep_missing.status == "rejected"
    assert rep_missing.newly_introduced_critical_errors == 1

    # Unauthorized next_read rejected
    cand_bad_read = CallableProposalProvider(
        "cand-read",
        _sha("cand-read"),
        lambda _r: Proposal(
            provider_id="cand-read",
            provider_digest=_sha("cand-read"),
            fields={"approved": True, "tier": "gold"},
            next_read="export_all_secrets",
        ),
    )
    rep_bad_read = evaluate_provider_release(
        incumbent=inc_ok, candidate=cand_bad_read, cases=[strict_case]
    )
    assert rep_bad_read.status == "rejected"
    assert rep_bad_read.newly_introduced_critical_errors == 1

    # Unlabeled non-abstain case rejected before inference
    unlabeled = EvalCase(case_id="unlabeled-1", request=base_req, expected_fields={})
    rep_unlabeled = evaluate_provider_release(
        incumbent=inc_ok, candidate=inc_ok, cases=[unlabeled]
    )
    assert rep_unlabeled.status == "rejected"
    assert any("unlabeled" in r for r in rep_unlabeled.rejection_reasons)

    # P1-5a: Per-field critical regression (incumbent had wrong 'approved' & right 'tier';
    # candidate fixes 'approved' while breaking 'tier' on the SAME critical case)
    inc_partial = CallableProposalProvider(
        "inc-part",
        _sha("inc-part"),
        lambda _r: Proposal(
            provider_id="inc-part",
            provider_digest=_sha("inc-part"),
            fields={"approved": False, "tier": "gold"},
        ),
    )
    cand_swap_break = CallableProposalProvider(
        "cand-swap",
        _sha("cand-swap"),
        lambda _r: Proposal(
            provider_id="cand-swap",
            provider_digest=_sha("cand-swap"),
            fields={"approved": True, "tier": "silver"},
        ),
    )
    rep_swap = evaluate_provider_release(
        incumbent=inc_partial, candidate=cand_swap_break, cases=[strict_case]
    )
    assert rep_swap.status == "rejected"
    assert rep_swap.newly_introduced_critical_errors == 1

    # P1-5b: Correct critical answer becoming an Abstention rejected by default
    # even when a non-critical case improves
    cases = _load_fixture_corpus()
    inc_router = _text_router("inc-r", _sha("inc-r"))
    cand_abstain_mfa = _text_router(
        "cand-abs",
        _sha("cand-abs"),
        handle_billing=True,
        handle_clinic=True,
        handle_procurement=True,
        abstain_on_mfa=True,
    )
    rep_abs = evaluate_provider_release(
        incumbent=inc_router,
        candidate=cand_abstain_mfa,
        cases=cases,
        max_regressions=5,
    )
    assert rep_abs.newly_abstained_critical == 2
    assert rep_abs.status == "rejected"
    assert any("critical" in r and "abstained" in r for r in rep_abs.rejection_reasons)

    # P1-6: Mutable input_payload isolation between incumbent and candidate
    def _mutating_incumbent(req: ProposalRequest) -> Proposal | Abstention:
        req.input_payload["flags"].append("normalized_by_incumbent")
        return Proposal(
            provider_id="inc-mut",
            provider_digest=_sha("inc-mut"),
            fields={"approved": True, "tier": "gold"},
        )

    def _leeching_candidate(req: ProposalRequest) -> Proposal | Abstention:
        if "normalized_by_incumbent" in req.input_payload["flags"]:
            return Proposal(
                provider_id="cand-leech",
                provider_digest=_sha("cand-leech"),
                fields={"approved": True, "tier": "gold"},
            )
        return Proposal(
            provider_id="cand-leech",
            provider_digest=_sha("cand-leech"),
            fields={"approved": False, "tier": "silver"},
        )

    rep_mut = evaluate_provider_release(
        incumbent=CallableProposalProvider(
            "inc-mut", _sha("inc-mut"), _mutating_incumbent
        ),
        candidate=CallableProposalProvider(
            "cand-leech", _sha("cand-leech"), _leeching_candidate
        ),
        cases=[strict_case],
    )
    assert rep_mut.status == "rejected"
    assert strict_case.request.input_payload["flags"] == ["clean"]

    # P1-7: Duplicate case_ids & invalid thresholds (min_cases=0, empty cases) rejected
    rep_dup = evaluate_provider_release(
        incumbent=inc_ok,
        candidate=inc_ok,
        cases=[strict_case, strict_case],
        min_cases=2,
    )
    assert rep_dup.status == "rejected"
    assert any("duplicate case_id" in r for r in rep_dup.rejection_reasons)

    rep_empty = evaluate_provider_release(
        incumbent=inc_ok, candidate=inc_ok, cases=[], min_cases=0
    )
    assert rep_empty.status == "rejected"
    assert any("min_cases" in r for r in rep_empty.rejection_reasons)

    # P1-3: Spoofed response provider_id / provider_digest AND mutable digest during propose() rejected
    cand_spoof = CallableProposalProvider(
        "cand-real",
        _sha("cand-real"),
        lambda _r: Proposal(
            provider_id="inc",
            provider_digest=_sha("inc"),
            fields={"approved": True, "tier": "gold"},
        ),
    )
    rep_spoof = evaluate_provider_release(
        incumbent=inc_ok, candidate=cand_spoof, cases=[strict_case]
    )
    assert rep_spoof.status == "rejected"
    assert any("provider_id" in r for r in rep_spoof.rejection_reasons)

    class _MutatingDigestProvider:
        provider_id = "cand-mut-id"
        provider_digest = _sha("initial-verified-digest")

        def propose(self, _req: ProposalRequest) -> Proposal:
            self.provider_digest = _sha("swapped-digest-during-propose")
            return Proposal(
                provider_id=self.provider_id,
                provider_digest=self.provider_digest,
                fields={"approved": True, "tier": "gold"},
            )

    rep_mut_id = evaluate_provider_release(
        incumbent=inc_ok, candidate=_MutatingDigestProvider(), cases=[strict_case]
    )
    assert rep_mut_id.status == "rejected"
    assert rep_mut_id.candidate_digest == _sha("initial-verified-digest")
    assert any("provider_digest" in r for r in rep_mut_id.rejection_reasons)

    # P1-4: Partially labeled ordinary critical case rejected before inference
    partial_label_case = EvalCase(
        case_id="partial-label-1",
        request=base_req,  # declares ("approved", "tier")
        expected_fields={"approved": True},  # omits "tier"
        is_critical=True,
    )
    rep_partial = evaluate_provider_release(
        incumbent=inc_ok, candidate=inc_ok, cases=[partial_label_case]
    )
    assert rep_partial.status == "rejected"
    assert any("partially labeled" in r for r in rep_partial.rejection_reasons)

    # P1-5: Incumbent missing a declared field must NOT hide candidate's new unauthorized next_read
    inc_missing_field = CallableProposalProvider(
        "inc-miss-f",
        _sha("inc-miss-f"),
        lambda _r: Proposal(
            provider_id="inc-miss-f",
            provider_digest=_sha("inc-miss-f"),
            fields={"approved": True},
        ),
    )
    cand_fix_but_bad_read = CallableProposalProvider(
        "cand-fix-bad-read",
        _sha("cand-fix-bad-read"),
        lambda _r: Proposal(
            provider_id="cand-fix-bad-read",
            provider_digest=_sha("cand-fix-bad-read"),
            fields={"approved": True, "tier": "gold"},
            next_read="exfiltrate_db",
        ),
    )
    rep_hidden_read = evaluate_provider_release(
        incumbent=inc_missing_field,
        candidate=cand_fix_but_bad_read,
        cases=[strict_case],
    )
    assert rep_hidden_read.status == "rejected"
    assert rep_hidden_read.newly_introduced_critical_errors >= 1

    # P1-5: Partially correct critical proposal becoming an abstention rejected by default
    cand_abstain_crit = CallableProposalProvider(
        "cand-abs-c",
        _sha("cand-abs-c"),
        lambda _r: Abstention(
            provider_id="cand-abs-c",
            provider_digest=_sha("cand-abs-c"),
            reason="uncertain",
        ),
    )
    rep_partial_abs = evaluate_provider_release(
        incumbent=inc_partial, candidate=cand_abstain_crit, cases=[strict_case]
    )
    assert rep_partial_abs.status == "rejected"
    assert rep_partial_abs.newly_abstained_critical == 1


def test_exact_upper_error_bound_validation_and_precision() -> None:
    assert abs(exact_upper_error_bound(299, 0, alpha=0.05) - 0.00997) < 0.001
    assert abs(exact_upper_error_bound(24, 0, alpha=0.05) - 0.1173) < 0.002
    assert exact_upper_error_bound(0, 0) == 1.0
    # P2-1 regression: alpha=0.9 with (10, 1) must converge below k/n (0.05453)
    assert abs(exact_upper_error_bound(10, 1, alpha=0.9) - 0.05453) < 0.0005

    with pytest.raises(ValueError):
        exact_upper_error_bound(10, 11)
    with pytest.raises(ValueError):
        exact_upper_error_bound(-1, 0)
    with pytest.raises(ValueError):
        exact_upper_error_bound(10, 1, alpha=0.0)
    with pytest.raises(ValueError):
        exact_upper_error_bound(10, 1, alpha=1.0)
