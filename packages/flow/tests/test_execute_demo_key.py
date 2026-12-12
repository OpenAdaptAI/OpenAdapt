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
    from openadapt_flow.mockmed.reward_seed import (
        _SEED_BUNDLE_IDS,
        MOCKMED_QUERY,
        seed_mockmed,
    )
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    issuer = "self_signed:" + fingerprint_of(key.public_key())
    seed_mockmed(data, key, issuer)
    # The seed's own effects and store, but a real app's environment.
    contract = tmp_path / "real-contract"
    ids = {**_SEED_BUNDLE_IDS, "environment_id": REAL_ENVIRONMENT}
    database = str(data / "mockmed" / "records.db")
    write_bundle(
        contract,
        contract_id="reward_contract_real_app",
        oracle={"kind": "sqlite", "path": database, "query": MOCKMED_QUERY},
        channel="db",
        key=key,
        issuer_key_id=issuer,
        certify=False,
        **ids,
    )
    worker = RewardWorker(contract, data)
    assert worker.synthetic_app is False
    assert worker.fingerprint == fingerprint_of(key.public_key())


@pytest.mark.parametrize("which", ["tier2", "tier0"])
def test_a_reward_bundle_seeded_before_the_marker_still_uses_the_demo_key(
    tmp_path: Path, which: str
):
    """Bundles seeded before synthetic_app.json existed load as synthetic."""
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    contract = seed_mockmed(
        data, key, "self_signed:" + fingerprint_of(key.public_key())
    )[which]
    (contract / SYNTHETIC_APP_FILE).unlink()  # as the bundle was seeded on main
    assert RewardBundle.load(contract).synthetic_app is True
    worker = RewardWorker(contract, data)
    demo = load_or_create_private_key(data / "demo")
    assert worker.fingerprint == fingerprint_of(demo.public_key())
    assert worker.fingerprint != fingerprint_of(key.public_key())


def test_the_seeded_environment_id_is_recognized_as_synthetic():
    """The engine names no app: the seeded id's suffix says it is synthetic."""
    from openadapt_flow.mockmed.reward_seed import MOCKMED_ENVIRONMENT_ID
    from openadapt_flow.reward import models

    assert models.is_synthetic_environment_id(MOCKMED_ENVIRONMENT_ID)
    assert models.is_synthetic_environment_id(models.SYNTHETIC_ENVIRONMENT_ID)
    assert not models.is_synthetic_environment_id("environment_real_app")
    assert not hasattr(models, "SYNTHETIC_ENVIRONMENT_DIGESTS")


def test_a_synthetic_reward_contract_refuses_a_caller_key_dir(tmp_path: Path):
    """key_dir can't move a synthetic contract's rewards onto a pinned key."""
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    contract = seed_mockmed(
        data, key, "self_signed:" + fingerprint_of(key.public_key())
    )["tier2"]
    for key_dir in (data, tmp_path / "elsewhere"):
        with pytest.raises(ValueError, match="demo key"):
            RewardWorker(contract, data, key_dir=key_dir)
    demo = RewardWorker(contract, data, key_dir=data / "demo")
    assert demo.fingerprint == RewardWorker(contract, data).fingerprint


def test_a_pre_marker_bundle_validated_in_memory_still_uses_the_demo_key(
    tmp_path: Path,
):
    """RewardBundle.model_validate, not only load(), sees the seeded digest."""
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    contract = seed_mockmed(
        data, key, "self_signed:" + fingerprint_of(key.public_key())
    )["tier2"]
    (contract / SYNTHETIC_APP_FILE).unlink()  # as the bundle was seeded on main
    loaded = RewardBundle.load(contract)
    fields = ("contract", "required_effects", "forbidden_effects", "oracle")
    validated = RewardBundle.model_validate(
        {"directory": tmp_path / "elsewhere", **{f: getattr(loaded, f) for f in fields}}
    )
    assert validated.synthetic_app is True
    worker = RewardWorker(validated, data)
    demo = load_or_create_private_key(data / "demo")
    assert worker.fingerprint == fingerprint_of(demo.public_key())


def test_a_default_write_bundle_contract_is_synthetic(tmp_path: Path):
    """write_bundle's default environment is synthetic: marked, demo-signed."""
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.reward.bundle import SYNTHETIC_ENVIRONMENT_ID, write_bundle
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    contract = tmp_path / "contract"
    write_bundle(
        contract,
        contract_id="reward_contract_default_env",
        oracle={"kind": "screen_dump", "path": str(tmp_path / "screen.txt")},
        channel="ocr",
        key=key,
        issuer_key_id="self_signed:" + fingerprint_of(key.public_key()),
        certify=False,
    )
    assert (contract / SYNTHETIC_APP_FILE).is_file()
    worker = RewardWorker(contract, data)
    assert worker.bundle.contract.environment_id == SYNTHETIC_ENVIRONMENT_ID
    assert worker.synthetic_app is True
    demo = load_or_create_private_key(data / "demo")
    assert worker.fingerprint == fingerprint_of(demo.public_key())
    assert worker.fingerprint != fingerprint_of(key.public_key())
    # Without the marker the environment ID alone still says synthetic.
    (contract / SYNTHETIC_APP_FILE).unlink()
    assert RewardBundle.load(contract).synthetic_app is True


def test_concurrent_first_use_of_the_demo_key_yields_one_key(tmp_path: Path):
    """Racing callers on an empty Seal home get the one key on disk."""
    import threading

    from openadapt_flow.offline_seal import DEMO_KEY_DIR, demo_signer_for

    for trial in range(10):
        home = tmp_path / f"home-{trial}"
        barrier = threading.Barrier(8)
        ids: list[str] = []
        errors: list[BaseException] = []

        def take(home: Path = home, barrier: threading.Barrier = barrier) -> None:
            barrier.wait()
            try:
                ids.append(demo_signer_for(home).key_id)
            except BaseException as exc:  # noqa: BLE001 - counted below
                errors.append(exc)

        threads = [threading.Thread(target=take) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert len(set(ids)) == 1 and len(ids) == 8
        assert ids[0] == demo_signer_for(home).key_id
        assert not list((home / DEMO_KEY_DIR / "keys").glob("*.tmp"))


def test_a_receipt_without_its_seal_never_names_the_worker_key(tmp_path: Path):
    """A demo run's receipt whose seal.json is gone is refused, not re-issued."""
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_noseal0001")
    assert seal.issuer_key_fingerprint == store.demo_fingerprint
    execution_id = seal.receipt["execution_id"]
    directory = tmp_path / "executions" / execution_id
    assert client.get(f"/v1/executions/{execution_id}/receipt").status_code == 200
    (directory / "seal.json").rename(directory / "seal.json.aside")
    response = client.get(f"/v1/executions/{execution_id}/receipt")
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    assert store.fingerprint not in response.headers.values()


@pytest.mark.parametrize(
    "stored",
    [[], {"issuer_key_fingerprint": "incomplete"}, "not json"],
)
def test_a_malformed_seal_is_refused_not_advertised(tmp_path: Path, stored: Any):
    """A non-object or unsigned seal.json names no issuer: 409, never 200/500."""
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_badseal001")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "seal.json"
    text = stored if isinstance(stored, str) else json.dumps(stored)
    path.write_text(text, encoding="utf-8")
    response = client.get(f"/v1/executions/{execution_id}/receipt")
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    assert "X-OpenAdapt-Issuer-Fingerprint" not in response.headers
    if stored == []:
        receipt_id = seal.receipt["receipt_id"]
        page = client.get(f"/seals/{receipt_id}?format=json")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"


def _race_for_the_key(home: str, barrier: Any, out: Any) -> None:
    """Child process: no fcntl, and generation waits until every racer has
    passed its "no key yet" checks, so each one publishes its own key."""
    import sys

    sys.modules["fcntl"] = None  # type: ignore[assignment]
    sys.modules["msvcrt"] = None  # type: ignore[assignment]
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from openadapt_flow.execute import keys

    generate = ed25519.Ed25519PrivateKey.generate

    def racing_generate() -> Any:
        key = generate()
        barrier.wait(timeout=30)
        return key

    ed25519.Ed25519PrivateKey.generate = staticmethod(racing_generate)  # type: ignore[method-assign]
    key = keys.load_or_create_private_key(Path(home))
    out.put(keys.fingerprint_of(key.public_key()))


def test_first_use_without_an_os_lock_publishes_one_key_across_processes(
    tmp_path: Path,
):
    """With neither fcntl nor msvcrt, racing processes still agree on one key."""
    import multiprocessing

    from openadapt_flow.execute.keys import fingerprint_of, key_dir

    racers = 4
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(racers)
    out = context.Queue()
    procs = [
        context.Process(target=_race_for_the_key, args=(str(tmp_path), barrier, out))
        for _ in range(racers)
    ]
    for proc in procs:
        proc.start()
    seen = [out.get(timeout=120) for _ in procs]
    for proc in procs:
        proc.join(timeout=60)
        assert proc.exitcode == 0
    on_disk = fingerprint_of(load_or_create_private_key(tmp_path).public_key())
    assert set(seen) == {on_disk}
    public = (key_dir(tmp_path) / "ed25519.pub").read_text(encoding="ascii").strip()
    raw = load_or_create_private_key(tmp_path).public_key().public_bytes_raw()
    assert public == raw.hex()
    assert not list(key_dir(tmp_path).glob("*.tmp"))


def test_a_stored_reward_names_its_own_issuer_after_a_restart(tmp_path: Path):
    """GET /v1/rewards/{id} names the envelope's key, not the current worker's."""
    from fastapi.testclient import TestClient

    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.mockmed.reward_seed import (
        _SEED_BUNDLE_IDS,
        MOCKMED_HONEST_PATIENT,
        MOCKMED_QUERY,
        mockmed_episode,
        seed_mockmed,
        write_mockmed_encounter,
    )
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.serve import create_app
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    issuer = "self_signed:" + fingerprint_of(key.public_key())
    seeded = seed_mockmed(data, key, issuer)
    demo_worker = RewardWorker(seeded["tier2"], data, token="test-token")
    client = TestClient(create_app(demo_worker))
    client.headers["Authorization"] = "Bearer test-token"
    begun = client.post(
        "/v1/episodes",
        json={
            "episode_id": "episode_restart_01",
            "oracle_identity": {"patient_id": MOCKMED_HONEST_PATIENT},
        },
    )
    assert begun.status_code == 200, begun.text
    write_mockmed_encounter(data / "mockmed" / "records.db", MOCKMED_HONEST_PATIENT)
    created = client.post(
        "/v1/rewards",
        json=mockmed_episode(
            MOCKMED_HONEST_PATIENT,
            episode_id="episode_restart_01",
            contract_digest=demo_worker.contract.digest,
        ),
    )
    assert created.status_code == 200, created.text
    demo = created.json()["issuer_key_fingerprint"]
    assert demo == demo_worker.fingerprint
    receipt_id = created.json()["receipt"]["receipt_id"]
    # Restart on an ordinary contract over the same data directory.
    contract = tmp_path / "real-contract"
    write_bundle(
        contract,
        contract_id="reward_contract_real_app",
        oracle={
            "kind": "sqlite",
            "path": str(data / "mockmed" / "records.db"),
            "query": MOCKMED_QUERY,
        },
        channel="db",
        key=key,
        issuer_key_id=issuer,
        certify=False,
        **{**_SEED_BUNDLE_IDS, "environment_id": REAL_ENVIRONMENT},
    )
    ordinary = RewardWorker(contract, data, token="test-token")
    assert ordinary.fingerprint != demo
    restarted = TestClient(create_app(ordinary))
    restarted.headers["Authorization"] = "Bearer test-token"
    fetched = restarted.get(f"/v1/rewards/{receipt_id}")
    assert fetched.status_code == 200
    assert fetched.json()["issuer_key_fingerprint"] == demo
    assert fetched.headers["X-OpenAdapt-Issuer-Fingerprint"] == demo


def test_rewriting_a_bundle_as_non_synthetic_drops_the_stale_marker(tmp_path: Path):
    """A synthetic bundle rewritten in place for a real app is not synthetic."""
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle

    key = load_or_create_private_key(tmp_path / "reward")
    contract = tmp_path / "contract"
    common: dict[str, Any] = {
        "contract_id": "reward_contract_rewrite",
        "oracle": {"kind": "screen_dump", "path": str(tmp_path / "screen.txt")},
        "channel": "ocr",
        "key": key,
        "issuer_key_id": "self_signed:" + fingerprint_of(key.public_key()),
        "certify": False,
    }
    write_bundle(contract, **common)
    assert (contract / SYNTHETIC_APP_FILE).is_file()
    write_bundle(contract, environment_id="environment_independent", **common)
    assert not (contract / SYNTHETIC_APP_FILE).exists()
    assert RewardBundle.load(contract).synthetic_app is False
