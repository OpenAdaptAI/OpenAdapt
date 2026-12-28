"""Regulated policy at the launcher, SDK, and offline signing boundary."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt import _regulated_policy, cli, wrap_sdk
from openadapt.regulated import (
    RegulatedModeError,
    apply_regulated_mode,
    is_regulated_mode,
    regulated_lock_path,
)
from openadapt.trust_init import init_trust_key, load_public_key


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in (
        "OPENADAPT_REGULATED_MODE",
        "OPENADAPT_SEAL_KEY",
        "OPENADAPT_SEAL_KEY_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENADAPT_REGULATED_LOCK_PATH", str(tmp_path / "managed.json"))
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))


def test_packaged_policy_parity():
    root = Path(__file__).resolve().parents[1]
    source = (root / "openadapt/_regulated_policy.py").read_bytes()
    for package in ("flow", "desktop"):
        path = root / "packages" / package / f"openadapt_{package}/_regulated_policy.py"
        assert path.read_bytes() == source


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_paths(monkeypatch, tmp_path, platform):
    monkeypatch.setattr(_regulated_policy.sys, "platform", platform)
    path = regulated_lock_path({"ProgramData": str(tmp_path)})
    assert path == (
        tmp_path / "OpenAdapt" / "regulated.json"
        if platform == "win32"
        else Path("/etc/openadapt/regulated.json")
    )


@pytest.mark.parametrize("value", ["1", "True", "YES", " on "])
def test_environment_locks(value):
    env = {
        "OPENADAPT_REGULATED_MODE": value,
        "OPENADAPT_FLOW_SCRUB": "off",
        "OPENADAPT_TELEMETRY": "1",
        "OPENADAPT_RUNNER_ENABLED": "true",
    }
    assert apply_regulated_mode([], env, verify_runtime=False)
    assert (
        env.items()
        >= {
            "OPENADAPT_REGULATED_MODE": "1",
            "OPENADAPT_FLOW_SCRUB": "on",
            "OPENADAPT_FLOW_SCRUB_IMAGES": "1",
            "OPENADAPT_FLOW_AT_REST": "strict",
            "OPENADAPT_TELEMETRY": "0",
            "DO_NOT_TRACK": "1",
            "OPENADAPT_UPDATE_CHECK": "false",
            "OPENADAPT_EMAIL_SIGNUP": "false",
            "OPENADAPT_STORAGE_MODE": "air-gapped",
            "OPENADAPT_DEPLOYMENT_LANE": "byoc",
            "OPENADAPT_RUNNER_ENABLED": "false",
        }.items()
    )


def test_opt_in_and_lock_precedence(monkeypatch, tmp_path):
    env = {"OPENADAPT_REGULATED_MODE": "0"}
    assert not apply_regulated_mode(["login"], env)
    assert len(env) == 1
    assert is_regulated_mode(["wrap", "--regulated"], env)
    assert not is_regulated_mode(["wrap", "--", "tool", "--regulated"], env)
    lock = regulated_lock_path()
    lock.write_text('{"regulated": false}')
    assert not is_regulated_mode([])
    lock.write_text('{"regulated": true}')
    assert is_regulated_mode([])
    monkeypatch.setattr(_regulated_policy, "_system_path", lambda env: lock)
    env["OPENADAPT_REGULATED_LOCK_PATH"] = str(tmp_path / "absent")
    assert is_regulated_mode([], env)


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"{}",
        b"null",
        b"[]",
        b"\xff",
        b'{"regulated":"false"}',
        b'{"regulated":1}',
        b'{"regulated":true,"regulated":false}',
    ],
)
def test_invalid_lock_always_stops(data):
    regulated_lock_path().write_bytes(data)
    with pytest.raises(RegulatedModeError, match="Ask IT"):
        is_regulated_mode(["--regulated"])
    result = CliRunner().invoke(cli.main, ["trust", "init", "--storage", "file"])
    assert result.exit_code != 0 and "Ask IT" in result.output


def test_unreadable_lock_stops():
    regulated_lock_path().mkdir()
    with pytest.raises(RegulatedModeError, match="lock"):
        apply_regulated_mode(["run"])


@pytest.mark.parametrize(
    "command",
    [
        "flight --no-scrub",
        "flight --i-accept-unscrubbed",
        "flight --no-egress-block",
        "run --no-encrypt",
        "wrap --upload",
        "wrap --upload=true",
        "login",
        "push",
        "seal publish",
        "seal claim",
        "seal unpublish",
        "seal verify https://remote.invalid",
        "flow login",
        "workflow push",
        "setup login",
        "verify seal publish",
        "receipt publish",
        "seal -- publish",
        "wrap publish",
    ],
)
def test_refusal_precedes_dispatch_and_key_lookup(command, monkeypatch):
    monkeypatch.setattr(cli, "_run_flow", lambda *_: pytest.fail("delegated"))
    regulated_lock_path().write_text('{"regulated":true}')
    result = CliRunner().invoke(cli.main, command.split())
    assert result.exit_code != 0
    assert "Regulated mode blocks" in result.output
    assert "trust init" not in result.output


def test_flag_positions_and_local_commands(monkeypatch, tmp_path):
    runner = CliRunner()
    monkeypatch.setenv("OPENADAPT_FLOW_SCRUB", "off")
    seen = []

    def flow(argv):
        assert os.environ["OPENADAPT_FLOW_SCRUB"] == "on"
        seen.append(argv)
        return 0

    monkeypatch.setattr(cli, "_invoke_flow", flow)
    (tmp_path / "seal.json").write_text("{}")
    result = runner.invoke(cli.main, ["--regulated", "seal", "verify", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert seen == [["local-seal", "verify", str(tmp_path)]]
    result = runner.invoke(cli.main, ["run", "--regulated", "bundle"])
    assert result.exit_code != 0 and "trust init" in result.output
    result = runner.invoke(
        cli.main, ["trust", "--regulated", "init", "--storage", "file"]
    )
    assert result.exit_code == 0, result.output
    for args in [
        ["run", "bundle", "--regulated"],
        ["--regulated", "flow", "run", "bundle"],
    ]:
        result = runner.invoke(cli.main, args)
        assert result.exit_code == 0, result.output
        assert seen[-1] == ["run", "bundle"]
        assert os.environ["OPENADAPT_FLOW_SCRUB"] == "off"
        assert "OPENADAPT_REGULATED_MODE" not in os.environ


def test_required_seal_key_opens_and_signs_even_without_trust_home(
    tmp_path, monkeypatch
):
    result = init_trust_key(key_dir=tmp_path / "separate", storage="file")
    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    monkeypatch.setenv("OPENADAPT_SEAL_KEY", f"file:{result.private_key_path}")
    from openadapt_flow.offline_seal import signer_for

    public = load_public_key(tmp_path / "separate")
    assert apply_regulated_mode(
        ["run"],
        {
            "OPENADAPT_REGULATED_MODE": "1",
            "OPENADAPT_SEAL_HOME": str(tmp_path / "seal"),
            "OPENADAPT_SEAL_KEY": f"file:{result.private_key_path}",
        },
    )
    assert signer_for().public_raw() == wrap_sdk._raw_public_bytes(public)
    fn = wrap_sdk.wrap(lambda: 42, check=lambda _: True)
    assert fn() == 42
    assert wrap_sdk.verify_wrap_receipt(fn.last_receipt, public_key=public)


@pytest.mark.parametrize("spec", ["file:missing.pem", "generated", "unknown"])
def test_invalid_configured_key_never_falls_back(spec, monkeypatch):
    init_trust_key(storage="file")
    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    monkeypatch.setenv("OPENADAPT_SEAL_KEY", spec)
    with pytest.raises(RegulatedModeError, match="Ed25519"):
        wrap_sdk.wrap(lambda: 42)


def test_sdk_refuses_unsigned_and_explicit_opt_out_before_action(monkeypatch):
    def action():
        pytest.fail("executed")

    unsigned = wrap_sdk.wrap(action, signing_key=False)
    regulated_lock_path().write_text('{"regulated":true}')
    for attempt in [
        unsigned,
        lambda: wrap_sdk.wrap(action),
        lambda: wrap_sdk.wrap(action, signing_key=False),
    ]:
        with pytest.raises(RegulatedModeError, match="OPENADAPT_SEAL_KEY"):
            attempt()
    monkeypatch.setattr(wrap_sdk, "_default_signing_key", lambda: None)
    with pytest.raises(RegulatedModeError, match="trust init"):
        wrap_sdk.wrap(action)
    key = Ed25519PrivateKey.generate()
    fn = wrap_sdk.wrap(lambda: 42, signing_key=key, check=lambda _: True)
    assert fn() == 42
    assert wrap_sdk.verify_wrap_receipt(fn.last_receipt, public_key=key.public_key())


@pytest.mark.parametrize("command", ["trust init", "seal verify", "seal export"])
def test_public_policy_allows_local_operations_without_a_signer(command):
    assert apply_regulated_mode(
        ["--regulated", *command.split()],
        {"OPENADAPT_TRUST_DIR": str(regulated_lock_path().parent / "empty")},
    )


def test_wrap_literal_options_belong_to_the_child(monkeypatch):
    init_trust_key(storage="file")
    seen = []
    monkeypatch.setattr(cli, "_optional_engine_entrypoint", lambda *_: seen.append)
    argv = ["--task", "task.json", "--", "tool", "--regulated", "--upload"]
    result = CliRunner().invoke(cli.main, ["wrap", "--regulated", *argv])
    assert result.exit_code == 0, result.output
    assert seen == [argv]


def test_older_flow_cannot_execute_without_policy_support(monkeypatch):
    import sys

    init_trust_key(storage="file")
    monkeypatch.setitem(sys.modules, "openadapt_flow.cli_regulated", None)
    result = CliRunner().invoke(cli.main, ["--regulated", "run", "bundle"])
    assert result.exit_code != 0 and "update the local engine" in result.output
