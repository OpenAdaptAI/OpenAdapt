"""A hosted Standard run of an admitted program rests on its signed admission.

Real bundle, real Ed25519 admission signature, real run gate. No network.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openadapt_flow import __main__ as cli
from openadapt_flow.ir import ActionKind, Step, Workflow
from openadapt_flow.jit import hosted_authority as ha
from openadapt_flow.jit import lifecycle
from openadapt_flow.runtime.authorization import GovernedRunAuthorization
from openadapt_flow.runtime.effects.effect import Effect, EffectKind

CHECKS = (
    "schema_version: openadapt.verify/v1\n"
    "verifier:\n  kind: rest\n  base_url: https://app.example.com\n"
    "  records_path: /api/notes\n"
    "effects:\n  - kind: record_written\n    match: {type: note}\n    field: note\n"
)


def _keys(path: Path) -> Path:
    from openadapt_flow.execute.keys import load_or_create_private_key

    load_or_create_private_key(path)  # also writes keys/ed25519.pub
    return path


def _admit(bundle: Path, keys: Path, **overrides: Any) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from openadapt_flow.execute.keys import fingerprint_of

    public = Ed25519PublicKey.from_public_bytes(
        bytes.fromhex((keys / "keys" / "ed25519.pub").read_text().strip())
    )
    workflow = Workflow.load(bundle)
    body: dict[str, Any] = {
        "schema": lifecycle.ADMISSION_SCHEMA,
        "signing_key": fingerprint_of(public),
        "admitted_by_principal_id": "Ada Lovelace",
        "admission_mode": "person",
        "state": lifecycle.BundleState.ADMITTED.value,
        "digest": workflow.manifest.content_digest,
        **overrides,
    }
    body["signature"] = lifecycle._sign_record(body, keys)
    (bundle / lifecycle.ADMISSION_FILE).write_text(json.dumps(body))


def _host(bundle: Path, keys: Path) -> dict[str, Any]:
    """Replace the admission with the copy publish uploads (hosted_admission)."""

    path = bundle / lifecycle.ADMISSION_FILE
    copy = ha.hosted_admission(
        json.loads(path.read_text()),
        key_dir=keys,
        readback_digest=ha.readback_sha256(bundle),
    )
    path.write_text(json.dumps(copy))
    return copy


def _matches(shape: dict[str, Any], authorization: Any) -> bool:
    """Whether a published run shape agrees with a run authorization."""

    requirements = [
        item.model_dump(mode="json")
        for item in authorization.qualified_effect_requirements
    ]
    return bool(
        shape["bundle_content_digest"] == authorization.bundle_content_digest
        and shape["admitted_policy_name"] == authorization.admitted_policy_name
        and shape["admitted_policy_contract_sha256"]
        == authorization.admitted_policy_contract_sha256
        and shape["execution_profile"] == authorization.execution_profile
        and shape["minimum_effect_tier"] == authorization.minimum_effect_tier
        and shape["qualified_effect_requirements"] == requirements
        and shape["required_identity_step_ids"]
        == list(authorization.required_identity_step_ids)
        and authorization.approval_source
        == ha.approval_source(shape["admission_sha256"])
    )


@pytest.fixture
def program(tmp_path: Path) -> dict[str, Any]:
    steps = [
        Step(id="step_000", intent="type", action=ActionKind.TYPE, text="x"),
        Step(
            id="step_001",
            intent="click Save",
            action=ActionKind.CLICK,
            effects=[
                Effect(
                    kind=EffectKind.RECORD_WRITTEN, match={"type": "note"}, field="note"
                )
            ],
        ),
    ]
    return _signed_program(tmp_path, steps)


def _signed_program(
    tmp_path: Path, steps: list[Step], *, policy: str = "clinical-write"
) -> dict[str, Any]:
    bundle = tmp_path / "bundle"
    Workflow(name="t", steps=steps).save(bundle)
    (bundle / ha.READBACK_PATH).parent.mkdir(parents=True)
    (bundle / ha.READBACK_PATH).write_text(CHECKS)
    keys = _keys(tmp_path / "keys")
    _admit(bundle, keys)
    _host(bundle, keys)
    workflow = Workflow.load(bundle)
    shape = ha.run_shape(bundle, workflow, policy_source=policy)
    return {"bundle": bundle, "keys": keys, "workflow": workflow, "shape": shape}


def _authorization(shape: dict[str, Any], **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "bundle_content_digest": shape["bundle_content_digest"],
        "runtime_inputs_digest": "0" * 64,
        "admitted_policy_name": shape["admitted_policy_name"],
        "admitted_policy_contract_sha256": shape["admitted_policy_contract_sha256"],
        "execution_profile": shape["execution_profile"],
        "minimum_effect_tier": shape["minimum_effect_tier"],
        "qualified_effect_requirements": shape["qualified_effect_requirements"],
        "required_identity_step_ids": shape["required_identity_step_ids"],
        "approval_source": ha.approval_source(shape["admission_sha256"]),
    }
    values.update(overrides)
    return GovernedRunAuthorization.model_validate(values)


def test_run_shape_is_standard_value_free_and_names_the_admission(
    program: dict[str, Any],
) -> None:
    shape = program["shape"]
    assert shape["schema_version"] == ha.RUN_SHAPE_SCHEMA
    assert shape["execution_profile"] == "standard"
    assert shape["admitted_policy_name"] == "clinical-write"
    assert len(shape["admitted_policy_contract_sha256"]) == 64
    assert shape["admission_sha256"] == ha.admission_sha256(program["bundle"])
    assert shape["bundle_content_digest"] == (
        program["workflow"].manifest.content_digest
    )
    # Value-free: no step text or task value ever enters the shape.
    assert '"x"' not in json.dumps(shape)


def test_an_authorization_built_from_the_shape_matches_it(
    program: dict[str, Any],
) -> None:
    shape = program["shape"]
    assert shape["minimum_effect_tier"] == 4
    assert _matches(shape, _authorization(shape))
    other = _authorization(shape, approval_source=ha.approval_source("e" * 64))
    assert not _matches(shape, other)
    assert not _matches(shape, _authorization(shape, minimum_effect_tier=3))


def test_a_signed_admission_authorizes_a_standard_managed_run(
    program: dict[str, Any],
) -> None:
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile="standard",
        key_dir=program["keys"],
    )
    assert refusal is None


@pytest.mark.parametrize("profile", ["regulated", "demo", None])
def test_only_the_standard_profile_is_accepted(
    program: dict[str, Any], profile: str | None
) -> None:
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile=profile,
        key_dir=program["keys"],
    )
    assert refusal is not None and "Standard" in refusal


def test_an_admission_signed_by_another_key_is_refused(
    program: dict[str, Any], tmp_path: Path
) -> None:
    other = _keys(tmp_path / "other-keys")
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile="standard",
        key_dir=other,
    )
    assert refusal == "the program's admission or read-back check does not verify"


def test_no_trusted_key_is_refused(program: dict[str, Any], tmp_path: Path) -> None:
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile="standard",
        key_dir=tmp_path / "empty",
    )
    assert refusal is not None


def test_a_re_signed_admission_does_not_match_the_authorization(
    program: dict[str, Any],
) -> None:
    # Same key, a different (valid) admission: the authorization named the
    # first one, so the run is refused.
    authorization = _authorization(program["shape"])
    _admit(program["bundle"], program["keys"], admitted_by_principal_id="Grace Hopper")
    _host(program["bundle"], program["keys"])
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        authorization,
        profile="standard",
        key_dir=program["keys"],
    )
    assert refusal == "the run authorization does not name this program's admission"


def test_a_dispatch_with_a_qualification_admission_is_not_this_path(
    program: dict[str, Any],
) -> None:
    authorization = SimpleNamespace(
        qualification_admission=object(),
        execution_profile="standard",
        approval_source=ha.approval_source(program["shape"]["admission_sha256"]),
    )
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        authorization,
        profile="standard",
        key_dir=program["keys"],
    )
    assert refusal == "the dispatch carries a qualification admission"


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_no_valid_read_back_check_is_refused(
    program: dict[str, Any], damage: str
) -> None:
    readback = program["bundle"] / ha.READBACK_PATH
    if damage == "missing":
        readback.unlink()
    else:
        readback.write_text("verifier: {foo: bar}\n")
    refusal = ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile="standard",
        key_dir=program["keys"],
    )
    assert refusal is not None


def test_managed_run_reads_back_through_the_bundled_check(
    program: dict[str, Any],
) -> None:
    args = argparse.Namespace(managed_dispatch_file="/dispatch.json", config=None)
    assert cli._stage_admitted_program_readback(args, program["bundle"]) is None
    _cfg, effects, _actuation = cli._deployment_sections(args)
    assert effects.kind == "rest"
    # Without a managed dispatch the bundle's file is never wired in.
    local = argparse.Namespace(config=None)
    assert cli._stage_admitted_program_readback(local, program["bundle"]) is None
    assert cli._deployment_sections(local)[1].kind == "none"


def test_an_invalid_bundled_check_refuses_the_managed_run(
    program: dict[str, Any],
) -> None:
    (program["bundle"] / ha.READBACK_PATH).write_text("verifier: {foo: bar}\n")
    args = argparse.Namespace(managed_dispatch_file="/dispatch.json", config=None)
    assert cli._stage_admitted_program_readback(args, program["bundle"]) == 2


def _dispatch(tmp_path: Path, program: dict[str, Any], **overrides: Any) -> Path:
    from openadapt_flow.runner.dispatch_envelope import (
        ManagedDispatchEnvelope,
        dispatch_binding_sha256,
        write_managed_dispatch_envelope_value,
    )
    from openadapt_flow.runtime.authorization import runtime_inputs_digest

    shape = program["shape"]
    inputs = runtime_inputs_digest(program["workflow"], {}, {})
    authorization = _authorization(shape, runtime_inputs_digest=inputs, **overrides)
    run_id = "55555555-5555-4555-8555-555555555555"
    return write_managed_dispatch_envelope_value(
        tmp_path / "managed-dispatch.json",
        ManagedDispatchEnvelope(
            run_id=run_id,
            bundle_content_digest=shape["bundle_content_digest"],
            runtime_inputs_digest=inputs,
            authorization=authorization,
            dispatch_binding_sha256=dispatch_binding_sha256(run_id, authorization),
        ),
    )


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The managed CLI up to the replay, which is recorded instead of run.

    The toy bundle is not certified, so the run gate's refusing gates are
    dropped; its shape fields (policy digest, tier, effect requirements,
    identity steps) are the real ones the dispatch must match.
    """

    from openadapt_flow import run_gate

    real_gate = run_gate.evaluate_run_gate

    def gate(*args: Any, **kwargs: Any) -> Any:
        report = real_gate(*args, **kwargs)
        return report.model_copy(
            update={"gates": [g for g in report.gates if g.passed]}
        )

    monkeypatch.setattr(run_gate, "evaluate_run_gate", gate)
    return _capture_replay_handoff(monkeypatch)


def _capture_replay_handoff(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Capture the verified binding at the CLI replay boundary."""
    seen: dict[str, Any] = {}

    def replay(args: argparse.Namespace) -> int:
        seen["authorization"] = getattr(args, "_governed_run_authorization", None)
        seen["binding"] = getattr(args, "_managed_dispatch_binding", None)
        seen["effects"] = cli._deployment_sections(args)[1]
        return 0

    monkeypatch.setenv(
        "OPENADAPT_DURABLE_DISPATCH_SESSION_ID", "30000000-0000-4000-8000-000000000001"
    )
    monkeypatch.setenv(
        "OPENADAPT_DURABLE_AUTHORITY_URL",
        "https://cloud.test/api/internal/managed-delivery-permit",
    )
    monkeypatch.setattr(cli, "_cmd_replay", replay)
    monkeypatch.setattr(cli, "_attach_cloud_seal", lambda _args: None)
    return seen


def _run(
    tmp_path: Path,
    program: dict[str, Any],
    dispatch: Path,
    profile: str,
    policy_args: tuple[str, ...] = ("--policy", "clinical-write"),
) -> int:
    params = tmp_path / "params.json"
    params.write_text("{}")
    return cli.main(
        [
            "run",
            str(program["bundle"]),
            "--profile",
            profile,
            *policy_args,
            "--params-file",
            str(params),
            "--allow-unencrypted",
            "--managed-dispatch-file",
            str(dispatch),
            "--backend",
            "web",
            "--url",
            "https://app.example.com/",
        ]
    )


@pytest.mark.parametrize("setting", ["default", "cli_override", "deployment_file"])
def test_run_and_resume_recheck_the_locally_admitted_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
) -> None:
    from openadapt_flow.cli_program_dispatch import restore_verified_program_dispatch
    from openadapt_flow.policy import load_policy, policy_contract_sha256

    from openadapt_flow.run_gate import SCREEN_ONLY_POLICY

    replay_handoff = _capture_replay_handoff(monkeypatch)
    # Naming no policy, a deployment with no database or API certifies under
    # screen-write (#2859), so the program is admitted under that policy.
    policy = SCREEN_ONLY_POLICY
    options = ()
    if setting != "default":
        file = tmp_path / "site.yaml"
        file.write_text("name: local-site-policy\nprohibit_unarmed_clicks: true\n")
        config = tmp_path / "deployment.json"
        config.write_text(json.dumps({"policy": {"policy": str(file)}}))
        options = ("--config", str(config))
        policy = str(file)
        if setting == "cli_override":
            policy = "permissive"
            options += ("--policy", policy)
    # This signed program passes the real Standard gate.
    program = _signed_program(
        tmp_path,
        [Step(id="type", intent="type", action=ActionKind.TYPE, text="x")],
        policy=policy,
    )
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    assert (
        _run(tmp_path, program, _dispatch(tmp_path, program), "standard", options) == 0
    )
    binding = replay_handoff["binding"]
    assert binding.authorization.admitted_policy_name == policy
    assert (
        binding.authorization.admitted_policy_contract_sha256
        == policy_contract_sha256(load_policy(policy))
    )
    workflow = program["workflow"]
    manifest = SimpleNamespace(
        governed_authorization=binding.authorization,
        bundle_dir=program["bundle"],
        params={},
        worklists={},
    )
    # Resume receives the current deployment's policy. An explicit run-time
    # override must be selected on the resuming deployment too.
    resumed, _ = restore_verified_program_dispatch(
        binding,
        manifest,
        workflow,
        policy_source=None if setting == "default" else policy,
        effect_verifier=None,
        api_actuator=None,
    )
    for current in (binding, resumed):
        assert (
            ha.program_admission_edge_refusal(
                current.authorization, workflow, managed_dispatch_binding=current
            )
            is None
        )
    if setting == "deployment_file":
        file.write_text("name: local-site-policy\nprohibit_unarmed_clicks: false\n")
        for current in (binding, resumed):
            assert (
                ha.program_admission_edge_refusal(
                    current.authorization, workflow, managed_dispatch_binding=current
                )
                == "the managed program policy changed after verification"
            )


def test_cli_admits_the_published_shape_through_the_managed_gate(
    program: dict[str, Any],
    runner: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The runner stages the organization's registered admission key here.
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    rc = _run(tmp_path, program, _dispatch(tmp_path, program), "standard")
    out = capsys.readouterr().out
    assert rc == 0, out
    authorization = runner["authorization"]
    assert authorization is not None
    assert authorization.approval_source == ha.approval_source(
        program["shape"]["admission_sha256"]
    )
    assert _matches(program["shape"], authorization)
    # The replay reads back through the bundled verify.yaml.
    assert runner["effects"].kind == "rest"
    # The runtime receives a verified capability for this exact dispatch;
    # there is no process-global admission allow-list.
    from openadapt_flow.jit.dispatch_authority import ProgramDispatchAuthority

    assert isinstance(
        runner["binding"].program_admission_authority, ProgramDispatchAuthority
    )


@pytest.mark.parametrize(
    "case", ["regulated", "foreign_key", "other_admission", "shape_mismatch"]
)
def test_cli_refuses_a_managed_admitted_program_that_does_not_bind(
    program: dict[str, Any],
    runner: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    overrides: dict[str, Any] = {}
    profile = "standard"
    if case == "regulated":
        profile = "regulated"
    elif case == "foreign_key":
        monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(_keys(tmp_path / "foreign")))
    elif case == "other_admission":
        overrides["approval_source"] = ha.approval_source("e" * 64)
    else:
        overrides["minimum_effect_tier"] = 3
    rc = _run(tmp_path, program, _dispatch(tmp_path, program, **overrides), profile)
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "Nothing was executed" in out
    assert "authorization" not in runner
    expected = {
        # Refused before the admission check: Regulated needs encryption and
        # a qualification campaign (unit-tested above).
        "regulated": "regulated profile",
        "foreign_key": "admission or read-back check does not verify",
        "other_admission": "does not name this program's admission",
        "shape_mismatch": "managed dispatch does not match this exact run",
    }[case]
    assert expected in out


# -- the bundled read-back applies only on the program-admission path ----------

SQLITE_CHECKS = (
    "schema_version: openadapt.verify/v1\n"
    "verifier:\n  kind: sql\n  sqlite_database: /tmp/anything.db\n"
    "  sql_query: SELECT * FROM notes\n"
    "effects:\n  - kind: record_written\n    match: {type: note}\n    field: note\n"
)


@pytest.fixture
def effects_seen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every effects verifier kind the run resolves, in order."""

    seen: list[str] = []
    real = cli._deployment_sections

    def sections(args: argparse.Namespace) -> Any:
        result = real(args)
        seen.append(result[1].kind)
        return result

    monkeypatch.setattr(cli, "_deployment_sections", sections)
    return seen


def test_an_unsigned_admission_never_swaps_the_verifier(
    program: dict[str, Any],
    runner: dict[str, Any],
    effects_seen: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Grok's repro: an unsigned admission.json and a verify.yaml that points
    # the read-back at an arbitrary SQLite file.
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    bundle = program["bundle"]
    admission = json.loads((bundle / lifecycle.ADMISSION_FILE).read_text())
    admission.pop("signature")
    (bundle / lifecycle.ADMISSION_FILE).write_text(json.dumps(admission))
    (bundle / ha.READBACK_PATH).write_text(SQLITE_CHECKS)
    rc = _run(tmp_path, program, _dispatch(tmp_path, program), "standard")
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "Nothing was executed" in out
    assert effects_seen and set(effects_seen) == {"none"}
    assert "authorization" not in runner


def test_a_swapped_read_back_check_is_refused(
    program: dict[str, Any],
    runner: dict[str, Any],
    effects_seen: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    (program["bundle"] / ha.READBACK_PATH).write_text(SQLITE_CHECKS)
    assert ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(program["shape"]),
        profile="standard",
        key_dir=program["keys"],
    ) == ("the bundled read-back check is not the one the admission binds")
    rc = _run(tmp_path, program, _dispatch(tmp_path, program), "standard")
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "not the one the admission binds" in out
    assert "sql" not in effects_seen


def test_an_admission_without_the_hosted_binding_is_refused(
    program: dict[str, Any],
) -> None:
    _admit(program["bundle"], program["keys"])  # the original, never hosted
    shape = ha.run_shape(
        program["bundle"], program["workflow"], policy_source="clinical-write"
    )
    assert ha.managed_admission_refusal(
        program["bundle"],
        program["workflow"],
        _authorization(shape),
        profile="standard",
        key_dir=program["keys"],
    ) == ("the bundled read-back check is not the one the admission binds")


def test_a_production_authority_file_ignores_the_bundled_check(
    program: dict[str, Any],
    runner: dict[str, Any],
    effects_seen: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    authority = tmp_path / "authority.json"
    authority.write_text("{}")
    params = tmp_path / "params.json"
    params.write_text("{}")
    rc = cli.main(
        [
            "run",
            str(program["bundle"]),
            "--profile",
            "standard",
            "--policy",
            "clinical-write",
            "--params-file",
            str(params),
            "--allow-unencrypted",
            "--managed-dispatch-file",
            str(_dispatch(tmp_path, program)),
            "--qualification-authority-file",
            str(authority),
            "--backend",
            "web",
            "--url",
            "https://app.example.com/",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "rest" not in effects_seen


def test_a_qualification_admission_ignores_the_bundled_check(
    program: dict[str, Any],
    runner: dict[str, Any],
    effects_seen: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from openadapt_flow.runner import dispatch_envelope

    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(program["keys"]))
    dispatch = _dispatch(tmp_path, program)
    real = dispatch_envelope.read_managed_dispatch_envelope

    def with_qualification(path: Path) -> Any:
        envelope = real(path)
        authorization = SimpleNamespace(
            **{
                name: getattr(envelope.authorization, name)
                for name in type(envelope.authorization).model_fields
            },
        )
        authorization.qualification_admission = object()
        return SimpleNamespace(authorization=authorization)

    monkeypatch.setattr(
        dispatch_envelope, "read_managed_dispatch_envelope", with_qualification
    )
    monkeypatch.setattr(
        cli,
        "_refuse_unverified_managed_qualification_admission",
        lambda *_a, **_k: 2,
    )
    rc = _run(tmp_path, program, dispatch, "standard")
    assert rc == 2, capsys.readouterr().out
    assert "rest" not in effects_seen


# -- the copy that goes to the cloud --------------------------------------------


@pytest.mark.parametrize(
    "name", ["jane.doe", "user:jane.doe", "4165550123", "MRN-0012345"]
)
def test_the_hosted_copy_names_a_person_only_by_hmac(
    program: dict[str, Any], name: str
) -> None:
    bundle, keys = program["bundle"], program["keys"]
    _admit(
        bundle,
        keys,
        admitted_by_principal_id=name,
        canary={"principal_id": name},
        recorded_by="agent:generic",
    )
    copy = _host(bundle, keys)
    text = json.dumps(copy)
    assert name not in text
    assert copy["admitted_by_principal_id"].startswith("hmac:")
    assert copy["canary"]["principal_id"] == copy["admitted_by_principal_id"]
    assert copy["recorded_by"] == "agent:generic"
    assert copy["hosted"]["readback_sha256"] == ha.readback_sha256(bundle)
    # Signed again with the same key, so the runner verifies it.
    lifecycle.verify_admission(bundle, key_dir=keys)


def test_a_machine_handle_stays_plaintext_in_the_hosted_copy(
    program: dict[str, Any],
) -> None:
    _admit(program["bundle"], program["keys"], admitted_by_principal_id="ci:rehearsal")
    copy = _host(program["bundle"], program["keys"])
    assert copy["admitted_by_principal_id"] == "ci:rehearsal"


def test_the_hmac_key_is_per_install_and_stable(tmp_path: Path) -> None:
    from openadapt_flow.jit.principal_ids import HMAC_KEY_NAME, pseudonym

    one, two = tmp_path / "one", tmp_path / "two"
    first = pseudonym("Jane.Doe ", one)
    assert first == pseudonym("jane.doe", one)
    assert first != pseudonym("jane.doe", two)
    key = one / "keys" / HMAC_KEY_NAME
    assert key.stat().st_mode & 0o077 == 0


def test_the_hosted_read_back_names_its_confirmer_only_by_hmac(
    tmp_path: Path,
) -> None:
    import yaml

    from openadapt_flow.verify_run import load_verify_config, new_record_probe

    match = {"type": {"literal": "note"}}
    config = {
        "schema_version": "openadapt.verify/v1",
        "verifier": {
            "kind": "rest",
            "base_url": "https://app.example.com",
            "records_path": "/api/notes",
        },
        "effects": [
            {
                "kind": "record_written",
                "match": match,
                "probe": new_record_probe(match, "jane.doe"),
            }
        ],
    }
    text = (
        "# Confirmed by jane.doe at 2026-11-14T07:56:48Z from verify.proposed.yaml.\n"
        + yaml.safe_dump(config, sort_keys=False)
    )
    hosted = ha.hosted_readback(text, tmp_path)
    assert "jane.doe" not in hosted
    assert hosted.startswith("# Confirmed by hmac:")
    path = tmp_path / "verify.yaml"
    path.write_text(hosted)
    load_verify_config(path)
    # A file that names no person is copied byte for byte.
    assert ha.hosted_readback(CHECKS, tmp_path) == CHECKS


# -- a program that signs in: secret parameters come only from the runner env --


def test_cli_admits_a_signed_in_program_with_secrets_only_in_the_environment(
    runner: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The managed invocation the hosted runner builds: value parameters in
    the params file and the authorization, secrets only as
    OPENADAPT_FLOW_SECRET_<NAME> (runner/modal_app.py flow_secret_env)."""

    from openadapt_flow.runner.dispatch_envelope import (
        ManagedDispatchEnvelope,
        dispatch_binding_sha256,
        write_managed_dispatch_envelope_value,
    )
    from openadapt_flow.runtime.authorization import runtime_inputs_digest

    bundle = tmp_path / "bundle"
    steps = [
        Step(
            id="step_000",
            intent="type <username> (secret)",
            action=ActionKind.TYPE,
            param="username",
            secret=True,
        ),
        Step(
            id="step_001",
            intent="type <password> (secret)",
            action=ActionKind.TYPE,
            param="password",
            secret=True,
        ),
        Step(id="step_002", intent="type note", action=ActionKind.TYPE, param="note"),
        Step(
            id="step_003",
            intent="click Save",
            action=ActionKind.CLICK,
            effects=[
                Effect(
                    kind=EffectKind.RECORD_WRITTEN, match={"type": "note"}, field="note"
                )
            ],
        ),
    ]
    Workflow(
        name="t",
        steps=steps,
        params={"note": "demonstrated"},
        secret_params=["password", "username"],
    ).save(bundle)
    (bundle / ha.READBACK_PATH).parent.mkdir(parents=True)
    (bundle / ha.READBACK_PATH).write_text(CHECKS)
    keys = _keys(tmp_path / "keys")
    _admit(bundle, keys)
    _host(bundle, keys)
    workflow = Workflow.load(bundle)
    shape = ha.run_shape(bundle, workflow, policy_source="clinical-write")
    values = {"note": "from the call"}
    inputs = runtime_inputs_digest(workflow, values, {})
    authorization = _authorization(shape, runtime_inputs_digest=inputs)
    run_id = "55555555-5555-4555-8555-555555555556"
    dispatch = write_managed_dispatch_envelope_value(
        tmp_path / "managed-dispatch.json",
        ManagedDispatchEnvelope(
            run_id=run_id,
            bundle_content_digest=shape["bundle_content_digest"],
            runtime_inputs_digest=inputs,
            authorization=authorization,
            dispatch_binding_sha256=dispatch_binding_sha256(run_id, authorization),
        ),
    )
    monkeypatch.setenv(lifecycle.KEY_DIR_ENV, str(keys))
    monkeypatch.setenv("OPENADAPT_FLOW_SECRET_USERNAME", "synthetic-user")
    monkeypatch.setenv("OPENADAPT_FLOW_SECRET_PASSWORD", "synthetic-password")
    params = tmp_path / "params.json"
    params.write_text(json.dumps(values))
    rc = cli.main(
        [
            "run",
            str(bundle),
            "--profile",
            "standard",
            "--policy",
            "clinical-write",
            "--params-file",
            str(params),
            "--allow-unencrypted",
            "--managed-dispatch-file",
            str(dispatch),
            "--backend",
            "web",
            "--url",
            "https://app.example.com/",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert runner["authorization"] is not None
    assert "synthetic-password" not in out and "synthetic-user" not in out

    # Even an otherwise matching dispatch cannot authorize a secret in the
    # params file. Refusal is about provenance, not only a digest mismatch.
    contaminated = {**values, "password": "synthetic-password"}
    contaminated_digest = runtime_inputs_digest(workflow, contaminated, {})
    contaminated_authorization = _authorization(
        shape, runtime_inputs_digest=contaminated_digest
    )
    dispatch = write_managed_dispatch_envelope_value(
        tmp_path / "contaminated-dispatch.json",
        ManagedDispatchEnvelope(
            run_id=run_id,
            bundle_content_digest=shape["bundle_content_digest"],
            runtime_inputs_digest=contaminated_digest,
            authorization=contaminated_authorization,
            dispatch_binding_sha256=dispatch_binding_sha256(
                run_id, contaminated_authorization
            ),
        ),
    )
    params.write_text(json.dumps(contaminated))
    runner["authorization"] = None
    rc = cli.main(
        [
            "run",
            str(bundle),
            "--profile",
            "standard",
            "--policy",
            "clinical-write",
            "--params-file",
            str(params),
            "--allow-unencrypted",
            "--managed-dispatch-file",
            str(dispatch),
            "--backend",
            "web",
            "--url",
            "https://app.example.com/",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "never the params file" in out
    assert runner["authorization"] is None
    assert "synthetic-password" not in out
