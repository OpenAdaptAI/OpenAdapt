"""Desktop policy applies to IPC settings and the embedded Flow process."""

import os

import pytest
from pydantic import ValidationError

from openadapt_desktop import main
from openadapt_desktop._regulated_policy import LOCKS, RegulatedModeError
from openadapt_desktop.config import EngineConfig


@pytest.fixture(autouse=True)
def policy(tmp_path, monkeypatch):
    for name in LOCKS:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    path = tmp_path / "policy.json"
    path.write_text('{"regulated":true}')
    monkeypatch.setenv("OPENADAPT_REGULATED_LOCK_PATH", str(path))
    return path


@pytest.mark.parametrize(
    "settings",
    [
        {"storage_mode": "enterprise"},
        {"storage_mode": "community"},
        {"storage_mode": "full"},
        {"s3_endpoint": "https://storage.example"},
        {"s3_bucket": "shared"},
    ],
)
def test_refuse_cloud_storage(settings):
    with pytest.raises(ValidationError, match="air-gapped"):
        EngineConfig(**settings)


def test_reject_env_and_toml_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENADAPT_STORAGE_MODE", "enterprise")
    with pytest.raises(ValidationError, match="air-gapped"):
        EngineConfig()
    monkeypatch.delenv("OPENADAPT_STORAGE_MODE")
    config = tmp_path / "config.toml"
    config.write_text('storage_mode = "community"')
    monkeypatch.setenv("OPENADAPT_CONFIG_TOML", str(config))
    with pytest.raises(ValidationError, match="air-gapped"):
        EngineConfig()


def test_locked_desktop_and_live_settings(monkeypatch):
    monkeypatch.setenv("OPENADAPT_FLOW_SCRUB", "off")
    cfg = EngineConfig(runner_enabled=True, deployment_lane="cloud")
    assert cfg.storage_mode == "air-gapped"
    assert cfg.deployment_lane == "byoc" and not cfg.runner_enabled
    assert os.environ["OPENADAPT_FLOW_SCRUB"] == "on"
    for field, value in [
        ("storage_mode", "enterprise"),
        ("s3_bucket", "storage"),
        ("deployment_lane", "cloud"),
        ("runner_enabled", True),
    ]:
        with pytest.raises(ValidationError, match="air-gapped"):
            setattr(cfg, field, value)
    assert cfg.storage_mode == "air-gapped" and cfg.deployment_lane == "byoc"
    assert not cfg.runner_enabled and not cfg.s3_bucket


@pytest.mark.parametrize("scrub", ["auto", "off", "on"])
def test_embedded_scrub_never_downgrades(monkeypatch, policy, scrub):
    policy.unlink()
    monkeypatch.setenv("OPENADAPT_REGULATED_MODE", "1")
    monkeypatch.setenv("OPENADAPT_FLOW_SCRUB", scrub)
    monkeypatch.setattr(main, "find_spec", lambda _: None)
    main._normalize_flow_auto_scrub_capability()
    assert os.environ["OPENADAPT_FLOW_SCRUB"] == "on"
    assert os.environ["OPENADAPT_FLOW_SCRUB_IMAGES"] == "1"


def test_malformed_lock(policy):
    policy.write_text("invalid")
    with pytest.raises(RegulatedModeError, match="Ask IT"):
        EngineConfig()


def test_older_embedded_engine_cannot_ignore_regulated_mode(monkeypatch):
    monkeypatch.setattr(main, "find_spec", lambda _: None)
    monkeypatch.setattr(main.sys, "argv", ["engine", main.EMBEDDED_FLOW_MODE, "run", "bundle"])
    with pytest.raises(SystemExit, match="update Desktop"):
        main._run_embedded_flow()


def test_embedded_engine_refusal_propagates(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(main.sys, "argv", ["engine", main.EMBEDDED_FLOW_MODE, "run", "bundle"])
    monkeypatch.setattr(main, "find_spec", lambda _: object())
    monkeypatch.setitem(
        main.sys.modules, "openadapt_flow.__main__", SimpleNamespace(main=lambda: 2)
    )
    with pytest.raises(SystemExit) as exc:
        main._run_embedded_flow()
    assert exc.value.code == 2
