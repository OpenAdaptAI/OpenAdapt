"""Shared test setup."""

from __future__ import annotations

import importlib.util

import pytest


@pytest.fixture(autouse=True, scope="session")
def _import_torch_before_find_spec_is_stubbed():
    """Import PyTorch once with the real module finder, if it's installed.

    Several doctor tests replace ``importlib.util.find_spec`` with a stub that
    reports every module as installed. Doctor then treats the research extras
    as present and runs its GPU check, which imports torch. Under that stub,
    torch's import fails partway (it looks for optional modules that the stub
    claims exist), doctor reports "PyTorch not installed", and the interpreter
    later crashes at exit with a segmentation fault (exit 139) after every
    test has passed. CI installs the research extras, so it hit this. With
    torch already imported, doctor's import finds it in ``sys.modules``.
    """
    if importlib.util.find_spec("torch") is not None:
        import torch  # noqa: F401
    yield


@pytest.fixture(autouse=True)
def _no_real_quickstart_runs(request, monkeypatch):
    """Keep unit tests from starting a real browser run by accident.

    The three-act quickstart drives a browser for about 30 seconds. Tests that
    mean to run it are marked ``real_quickstart``; everything else gets a
    clear failure instead of a silent half-minute run.
    """
    if request.node.get_closest_marker("real_quickstart"):
        yield
        return
    try:
        from openadapt.quickstart import engine
    except ImportError:
        yield
        return

    def refuse(self):
        raise AssertionError(
            "this test started a real quickstart run; stub "
            "openadapt.quickstart.run_quickstart or mark it real_quickstart"
        )

    monkeypatch.setattr(engine.FlowEngine, "__enter__", refuse)
    from openadapt.quickstart import openemr

    monkeypatch.setattr(openemr.OpenEMREngine, "__enter__", refuse)
    yield


@pytest.fixture()
def flow_marks_synthetic_runs(monkeypatch):
    """Stand in a Flow that marks a tutorial run synthetic.

    The launcher refuses to delegate ``quickstart``'s engine tutorial to a
    Flow without a demo key (the published 4.2.0). Tests that stub the
    engine and check what the launcher forwards use this, so they pass on
    either Flow; the refusal itself is tested in test_receipt_verify.py.
    """
    from openadapt import cli

    monkeypatch.setattr(cli, "_flow_signs_synthetic_with_demo_key", lambda: True)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_quickstart: runs the real quickstart in a browser"
    )


@pytest.fixture(autouse=True)
def _isolated_flow_at_rest(tmp_path_factory, monkeypatch):
    """Keep Flow's at-rest key and plaintext ledger out of the real home.

    Flow encrypts at rest by default (openadapt_flow.at_rest); these tests
    use its recorded opt-out, as the Flow suite does.
    """
    monkeypatch.setenv(
        "OPENADAPT_FLOW_AT_REST_HOME", str(tmp_path_factory.mktemp("at-rest-home"))
    )
    monkeypatch.setenv("OPENADAPT_FLOW_PLAINTEXT_AT_REST", "test suite: synthetic data")
    monkeypatch.delenv("OPENADAPT_FLOW_AT_REST", raising=False)
    monkeypatch.delenv("OPENADAPT_LEDGER_AUTHORITY_CONFIG", raising=False)
    # Never the OS keychain from tests: no dialog, no login-keychain write.
    monkeypatch.setenv("OPENADAPT_FLOW_KEY_STORE", "file")
    monkeypatch.delenv("OPENADAPT_ENCRYPT_AT_REST", raising=False)
    monkeypatch.delenv("OPENADAPT_POLICY", raising=False)
    monkeypatch.delenv("OPENADAPT_RECOVERY_CODE", raising=False)


@pytest.fixture(autouse=True)
def _isolated_trust_key(tmp_path_factory, monkeypatch):
    """Keep ``openadapt.wrap`` from signing with (or reading) the real trust key.

    ``wrap()`` signs with this computer's ``openadapt trust init`` key by
    default; an empty key directory means no key, so no Keychain read.
    """
    monkeypatch.setenv(
        "OPENADAPT_TRUST_DIR", str(tmp_path_factory.mktemp("trust-home"))
    )


@pytest.fixture(autouse=True)
def _no_usage_stats(monkeypatch):
    """Keep tests from sending usage stats, whatever this computer's settings say."""
    monkeypatch.setenv("DO_NOT_TRACK", "1")


class _Usage:
    """What would have been sent, and the settings file that decides."""

    def __init__(self, config) -> None:
        self.config = config
        self.sent: list[dict] = []

    def share(self) -> None:
        self.config.write_text('[privacy]\nusage_stats = "share"\n')

    def refuse(self) -> None:
        self.config.write_text('[privacy]\nusage_stats = "off"\n')

    def names(self) -> list[str]:
        return [payload["event"] for payload in self.sent]

    def props(self, event: str) -> dict:
        """The one ``event`` that was sent."""
        (found,) = [p["properties"] for p in self.sent if p["event"] == event]
        return found


@pytest.fixture
def real_start():
    """The threaded sender, for tests of the sender itself."""
    from openadapt import telemetry

    return telemetry._start


@pytest.fixture
def usage(monkeypatch, tmp_path_factory, real_start):
    """Usage stats with no answer saved yet, collected instead of sent.

    Nothing on the computer running the tests decides: not its environment
    (CI is tagged), its policy file or its saved answers.
    """
    from openadapt import telemetry

    for name in (
        "DO_NOT_TRACK",
        "OPENADAPT_TELEMETRY",
        "OPENADAPT_TELEMETRY_ENABLED",
        "OPENADAPT_TELEMETRY_ENDPOINT",
        "OPENADAPT_CONTROL_PLANE_ORIGIN",
        "OPENADAPT_CLOUD_URL",
        "OPENADAPT_HOSTED_HOST",
        "OPENADAPT_WORKSTATION_MODE",
        "OPENADAPT_POSTHOG_PROJECT_API_KEY",
        "OPENADAPT_POSTHOG_KEY",
        "OPENADAPT_POSTHOG_HOST",
        *telemetry._CI_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path_factory.mktemp("home")
    monkeypatch.delenv("OPENADAPT_POLICY_TOML", raising=False)
    monkeypatch.setattr(telemetry, "system_policy_path", lambda: home / "policy.toml")
    monkeypatch.setattr(
        telemetry, "legacy_config_path", lambda: home / "telemetry.json"
    )
    found = _Usage(tmp_path_factory.mktemp("usage") / "config.toml")
    monkeypatch.setenv("OPENADAPT_CONFIG_TOML", str(found.config))
    monkeypatch.setattr(telemetry, "_post", lambda _url, body: found.sent.append(body))
    monkeypatch.setattr(telemetry, "_start", lambda target: target())
    monkeypatch.setattr(telemetry, "_sent", {})
    return found
