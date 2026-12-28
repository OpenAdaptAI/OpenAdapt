"""The enforced local mode is stricter than the optional execution profile."""

import os
from types import SimpleNamespace

import pytest

from openadapt_flow import __main__ as flow
from openadapt_flow import offline_seal
from openadapt_flow.approval_mode.model import ApprovalMode
from openadapt_flow.model_transport import regulated_transport_refusal


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_REGULATED_LOCK_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(tmp_path / "trust"))
    for key in (
        "OPENADAPT_REGULATED_MODE",
        "OPENADAPT_ALLOWED_MODEL_HOSTS",
        "OPENADAPT_SEAL_KEY",
        "OPENADAPT_SEAL_KEY_FILE",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("trigger", ["lock", "env"])
def test_local_and_explicit_appliances_only(monkeypatch, tmp_path, trigger):
    remote = "https://appliance.example:8443/chat"
    assert regulated_transport_refusal(remote) is None
    if trigger == "lock":
        (tmp_path / "policy.json").write_text('{"regulated":true}')
    else:
        monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    assert "OPENADAPT_ALLOWED_MODEL_HOSTS" in regulated_transport_refusal(remote)
    for url in ["https://localhost", "http://127.0.0.1:8080", "https://[::1]/chat"]:
        assert regulated_transport_refusal(url) is None
    monkeypatch.setenv(
        "OPENADAPT_ALLOWED_MODEL_HOSTS", "first.example, APPLIANCE.EXAMPLE "
    )
    assert regulated_transport_refusal(remote) is None
    for url in [
        "https://appliance.example.other",
        "https://other.appliance.example",
        "https://other.example@appliance.example",
        "http://appliance.example",
        "https://appliance.example:bad",
        "https://appliance.example@other.example",
    ]:
        assert regulated_transport_refusal(url)


@pytest.mark.parametrize(
    "command",
    [
        "run bundle --profile standard",
        "run bundle --profile=demo",
        "run bundle --approval-mode not_gated",
        "resume run --approval-mode problems_only",
        "run bundle --no-encrypt",
        "run bundle --report",
        "record --no-encrypt",
        "login",
        "workflow push",
        "setup login",
        "run --replay bundle",
        "replay bundle",
    ],
)
def test_conflicting_flags_and_aliases_stop_before_work(monkeypatch, capsys, command):
    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "yes")
    assert flow.main(command.split()) == 2
    assert "Regulated mode" in capsys.readouterr().err


def test_bad_lock_refuses_before_parser(tmp_path, capsys):
    (tmp_path / "policy.json").write_text("{}")
    assert flow.main(["run", "bundle"]) == 2
    assert "Ask IT" in capsys.readouterr().err


def test_missing_key_stops_without_creating_one(tmp_path, capsys):
    assert flow.main(["--regulated", "run", "bundle"]) == 2
    assert "OPENADAPT_SEAL_KEY" in capsys.readouterr().err
    assert not (tmp_path / "seal").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "bundle", "--require-approval"],
        ["run", "bundle", "--profile=regulated"],
        ["run", "--resume", "paused"],
        ["resume", "paused", "--require-approval"],
    ],
)
def test_real_parser_locks_profile_and_approval(monkeypatch, tmp_path, argv):
    (tmp_path / "policy.json").write_text('{"regulated":true}')
    monkeypatch.setenv("OPENADAPT_FLOW_SCRUB", "off")
    monkeypatch.setenv("OPENADAPT_FLOW_REPORT_RUN", "1")
    opened = []
    monkeypatch.setattr(offline_seal, "signer_for", lambda: opened.append(True))
    seen = []

    # Observe the namespace at the first input guard, before any files are opened.
    def observe(args):
        assert opened == [True]
        assert os.environ["OPENADAPT_FLOW_AT_REST"] == "strict"
        assert os.environ["OPENADAPT_FLOW_SCRUB"] == "on"
        assert os.environ["OPENADAPT_FLOW_REPORT_RUN"] == "0"
        assert args.require_approval
        assert args.approval_mode == "each_item"
        if args.command == "run":
            assert args.profile == "regulated"
            cfg = SimpleNamespace(runtime=SimpleNamespace(approval_mode="not_gated"))
            assert (
                flow._resolve_run_approval_mode(args, cfg, args.profile)
                is ApprovalMode.EACH_ITEM
            )
        else:
            auth = SimpleNamespace(
                execution_profile="regulated", approval_mode="each_item"
            )
            assert flow._resume_approval_mode(args, auth) is ApprovalMode.EACH_ITEM
            auth.approval_mode = "not_gated"
            assert flow._resume_approval_mode(args, auth) == 3
            auth.execution_profile, auth.approval_mode = "standard", "each_item"
            assert flow._resume_approval_mode(args, auth) == 3
        seen.append(args.command)
        return "stopped at input validation"

    monkeypatch.setattr(flow, "_sealed_input_refusal", observe)
    assert flow.main(argv) == 2
    assert seen
    assert os.environ["OPENADAPT_FLOW_SCRUB"] == "off"
    assert os.environ["OPENADAPT_FLOW_REPORT_RUN"] == "1"


def test_egress_checks_the_live_client_before_each_frame(tmp_path, monkeypatch):
    from openadapt_flow.runtime.model_egress import EgressRecorder

    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    monkeypatch.setenv("OPENADAPT_ALLOWED_MODEL_HOSTS", "appliance.example")
    recorder = EgressRecorder()
    recorder.bind_run(tmp_path / "run")
    component = SimpleNamespace(
        _client=SimpleNamespace(_base_url="https://appliance.example")
    )
    assert recorder.admit("grounder", component, b"synthetic")
    component._client._base_url = "https://external.example"
    assert not recorder.admit("grounder", component, b"synthetic")
    assert not recorder.admit("grounder", object(), b"synthetic")
    assert len(recorder.entries) == 1


def test_outbound_opt_out_is_ignored_under_lock(monkeypatch):
    from openadapt_flow import privacy

    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    monkeypatch.setenv("OPENADAPT_FLOW_SEND_UNSCRUBBED", "synthetic test")
    assert privacy.outbound_opt_out("model") is None
    assert privacy.outbound_opt_out("model", reason="synthetic test") is None


def test_standalone_flow_signs_with_initialized_trust_key(monkeypatch, tmp_path):
    from tests.test_clinic_runtime_wiring import _init_trust_dir

    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    key = _init_trust_dir(tmp_path / "trust")
    signer = offline_seal.signer_for()
    assert signer.public_raw() == key.public_key().public_bytes_raw()
    key.public_key().verify(signer.sign(b"synthetic"), b"synthetic")
    with pytest.raises(offline_seal.LocalSealError):
        offline_seal.signer_for(spec="generated")
