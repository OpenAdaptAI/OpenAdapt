"""Execute and reward results about the bundled demo app use the demo key.

``serve-execute --seed-mockmed`` admits synthetic MockMed workflows, and the
reference worker's in-process web replay drives only its own MockMed. A seal
for either, signed with the worker's key, would let a client that pins that
key (from ``/health``) take a result about a synthetic app as proof about a
real system. These seals are signed with a separate demo key instead, and
``serve-reward --seed-mockmed`` signs its synthetic contract the same way.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_types.execute import (  # noqa: E402
    EffectStrengthV1,
    ExecuteTerminalOutcomeV1,
)

from openadapt_flow.execute.dispatch import DispatchResult  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    load_or_create_private_key,
    verify_signature,
)
from openadapt_flow.execute.models import AdmittedBundle, SelfSignedSealV1  # noqa: E402
from openadapt_flow.mockmed.execute_seed import (  # noqa: E402
    MOCKMED_EFFECT_STRENGTH,
    MOCKMED_QUALIFICATION_ID,
    MOCKMED_WORKFLOW_DIGEST,
    MOCKMED_WORKFLOW_VERSION,
    mockmed_admissions,
)

from .test_execute_ref import _client, _request  # noqa: E402

REAL_ENVIRONMENT = "environment_real_app"


def _canonical(receipt: dict[str, Any]) -> bytes:
    return json.dumps(
        receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _seal(client, idempotency_key: str, **updates: object) -> SelfSignedSealV1:
    accepted = client.post(
        "/v1/executions", json=_request(idempotency_key=idempotency_key, **updates)
    ).json()
    status = client.get(f"/v1/executions/{accepted['execution_id']}").json()
    receipt_id = status["evidence_receipt_id"]
    return SelfSignedSealV1.model_validate(
        client.get(f"/seals/{receipt_id}?format=json").json()
    )


def _real_admission() -> AdmittedBundle:
    return AdmittedBundle(
        qualification_id=MOCKMED_QUALIFICATION_ID,
        workflow_version=MOCKMED_WORKFLOW_VERSION,
        workflow_digest=MOCKMED_WORKFLOW_DIGEST,
        environment_id=REAL_ENVIRONMENT,
        minimum_effect_strength=MOCKMED_EFFECT_STRENGTH,
        bundle_dir="/nonexistent/bundle",
    )


def _verified(request: Any, *, demo_app: bool) -> DispatchResult:
    return DispatchResult(
        outcome=ExecuteTerminalOutcomeV1.VERIFIED,
        authorization_passed=True,
        identity_passed=True,
        postcondition_passed=True,
        effect_passed=True,
        minimum_effect_strength=EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD,
        observed_effect_strength=EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD,
        model_used=False,
        external_network_used=False,
        delivery_uncertain=False,
        compensation_effect_verified=False,
        workflow_digest=request.workflow_digest,
        evidence_digest="sha256:" + "0" * 64,
        demo_app=demo_app,
    )


def test_a_seeded_mockmed_seal_is_refused_by_the_pinned_worker_key(tmp_path: Path):
    client, store = _client(tmp_path)
    health = client.get("/health").json()
    pinned = health["issuer_key_fingerprint"]
    assert health["demo_key_fingerprint"] == store.demo_fingerprint != pinned

    seal = _seal(client, "caller_key_seeded001")
    assert seal.receipt["outcome"] == "verified"
    assert seal.issuer_key_fingerprint == store.demo_fingerprint
    assert seal.issuer_key_fingerprint != pinned
    canonical = _canonical(seal.receipt)
    worker = load_or_create_private_key(tmp_path)
    demo = load_or_create_private_key(tmp_path / "demo")
    assert not verify_signature(worker.public_key(), canonical, seal.signature)
    assert verify_signature(demo.public_key(), canonical, seal.signature)

    page = client.get(f"/seals/{seal.receipt['receipt_id']}").text
    assert "Demo key." in page and "proves nothing about a real system" in page


def test_the_banner_lie_seal_is_demo_signed_too(tmp_path: Path):
    client, store = _client(tmp_path)
    _ok, lie = mockmed_admissions()
    seal = _seal(client, "caller_key_bannerlie1", environment_id=lie.environment_id)
    assert seal.receipt["outcome"] == "reconciliation_required"
    assert seal.issuer_key_fingerprint == store.demo_fingerprint


def test_a_real_admission_is_signed_with_the_worker_key(tmp_path: Path):
    def runner(admission, request, run_dir):
        assert admission.synthetic is False
        return _verified(request, demo_app=False)

    client, store = _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )
    seal = _seal(client, "caller_key_realapp01", environment_id=REAL_ENVIRONMENT)
    assert seal.issuer_key_fingerprint == store.fingerprint
    page = client.get(f"/seals/{seal.receipt['receipt_id']}").text
    assert "Demo key." not in page
    headers = client.get(f"/seals/{seal.receipt['receipt_id']}?format=json").headers
    assert "X-OpenAdapt-Demo" not in headers


def test_a_non_synthetic_admission_replayed_on_the_demo_app_is_demo_signed(tmp_path):
    """The in-process replay sets demo_app; the seal follows the result."""

    def runner(admission, request, run_dir):
        return _verified(request, demo_app=True)

    client, store = _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )
    seal = _seal(client, "caller_key_demoreplay", environment_id=REAL_ENVIRONMENT)
    assert seal.issuer_key_fingerprint == store.demo_fingerprint


def test_a_synthetic_admission_is_demo_signed_whatever_the_runner_says(tmp_path):
    """A custom runner that forgets demo_app can't put the worker key on MockMed."""

    def runner(admission, request, run_dir):
        return _verified(request, demo_app=False)

    client, store = _client(tmp_path, runner=runner)
    seal = _seal(client, "caller_key_forgetful1")
    assert seal.issuer_key_fingerprint == store.demo_fingerprint


def test_a_fault_on_a_synthetic_admission_is_demo_signed(tmp_path: Path):
    def runner(admission, request, run_dir):
        raise RuntimeError("boom after dispatch")

    client, store = _client(tmp_path, runner=runner)
    seal = _seal(client, "caller_key_faulted001")
    assert seal.receipt["outcome"] == "reconciliation_required"
    assert seal.issuer_key_fingerprint == store.demo_fingerprint


def test_serve_reward_seed_mockmed_signs_with_the_demo_key(tmp_path, monkeypatch):
    pytest.importorskip("openadapt_flow.reward.serve")
    import openadapt_flow.reward.serve as serve_mod
    from openadapt_flow.__main__ import main as flow_main
    from openadapt_flow.execute.keys import fingerprint_of

    captured: dict[str, Any] = {}

    def fake_serve(worker, **kwargs):
        captured["worker"] = worker

    monkeypatch.setattr(serve_mod, "serve", fake_serve)
    data = tmp_path / "reward"
    flow_main(
        ["serve-reward", "--seed-mockmed", "--data-dir", str(data), "--port", "0"]
    )
    worker = captured["worker"]
    demo = fingerprint_of(load_or_create_private_key(data / "demo").public_key())
    own = fingerprint_of(load_or_create_private_key(data).public_key())
    assert worker.fingerprint == demo != own
    assert worker.certificate is not None
    assert worker.certificate.issuer_key_id == "self_signed:" + demo


def test_a_fault_mid_replay_on_the_bundled_demo_app_is_demo_signed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The default runner picked the demo app, then the replay raised."""
    from openadapt_flow.ir import Workflow

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    admission = _real_admission().model_copy(update={"bundle_dir": str(bundle)})

    def crash(**_kwargs):
        raise RuntimeError("browser died after the save click")

    monkeypatch.setattr("openadapt_flow.jit.lifecycle.ensure_runnable", lambda _b: None)
    monkeypatch.setattr(
        "openadapt_flow.ir.Workflow.load", lambda _b: Workflow(name="w", steps=[])
    )
    monkeypatch.setattr("openadapt_flow.tutorial.run_demo_workflow_replay", crash)
    client, store = _client(
        tmp_path / "data", seed_admissions=(*mockmed_admissions(), admission)
    )
    seal = _seal(client, "caller_key_democrash1", environment_id=REAL_ENVIRONMENT)
    assert seal.receipt["outcome"] == "reconciliation_required"
    assert seal.issuer_key_fingerprint == store.demo_fingerprint != store.fingerprint


def test_a_fault_before_the_demo_app_was_chosen_keeps_the_worker_key(tmp_path: Path):
    """A non-synthetic admission refused before dispatch is not about the demo app."""
    client, store = _client(
        tmp_path, seed_admissions=(*mockmed_admissions(), _real_admission())
    )
    seal = _seal(client, "caller_key_nobundle01", environment_id=REAL_ENVIRONMENT)
    assert seal.receipt["outcome"] == "failed_platform"
    assert seal.issuer_key_fingerprint == store.fingerprint


def test_serve_reward_restart_without_seed_keeps_the_demo_key(tmp_path, monkeypatch):
    """Restarting on a seeded contract without --seed-mockmed still uses the demo key."""
    pytest.importorskip("openadapt_flow.reward.serve")
    import openadapt_flow.reward.serve as serve_mod
    from openadapt_flow.__main__ import main as flow_main
    from openadapt_flow.execute.keys import fingerprint_of

    workers: list[Any] = []
    monkeypatch.setattr(serve_mod, "serve", lambda worker, **_k: workers.append(worker))
    data = tmp_path / "reward"
    base = ["serve-reward", "--data-dir", str(data), "--port", "0"]
    flow_main([*base, "--seed-mockmed"])
    for name in ("mockmed", "mockmed-tier0"):
        flow_main([*base, "--contract", str(data / "contracts" / name)])
    demo = fingerprint_of(load_or_create_private_key(data / "demo").public_key())
    own = fingerprint_of(load_or_create_private_key(data).public_key())
    assert [w.fingerprint for w in workers] == [demo, demo, demo]
    assert all(w.synthetic_app for w in workers) and demo != own


def test_a_real_reward_contract_keeps_the_worker_key(tmp_path: Path):
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    issuer = "self_signed:" + fingerprint_of(key.public_key())
    contract = seed_mockmed(data, key, issuer)["tier2"]
    (contract / SYNTHETIC_APP_FILE).unlink()  # as if the contract were real
    worker = RewardWorker(contract, data)
    assert worker.synthetic_app is False
    assert worker.fingerprint == fingerprint_of(key.public_key())
