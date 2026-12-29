"""Usage stats: on until turned off, and nothing but fixed words and numbers."""

from __future__ import annotations

import ast
import itertools
import json
import re
import stat
import subprocess
import sys
import threading
import tomllib
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from openadapt import telemetry

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "openadapt" / "telemetry.py"
COPIES = (
    "packages/capture/openadapt_capture/_telemetry_core.py",
    "packages/desktop/openadapt_desktop/_telemetry_core.py",
    "packages/tray/src/openadapt_tray/_telemetry_core.py",
)

#: Made-up private text, in the shapes it could reach an event.
PRIVATE = (
    "/Users/jane.roe/Desktop/patients.csv",
    "C:\\Users\\jane.roe\\claims.xlsx",
    "patients.csv",
    "jane.roe@clinic.example",
    "https://app.clinic.example/patients/1234?mrn=99812",
    "app.clinic.example",
    "Update the allergy list for Jane Roe",
    "Jane",
    "555-12-3456",
    "oai_ingest_ABCDEF",
    "",
)


def _files(usage) -> set[str]:
    return {path.name for path in usage.config.parent.iterdir()}


# ------------------------------------------------------------ on or off


def test_usage_stats_are_on_by_default(usage) -> None:
    assert telemetry.telemetry_status() == (True, "default")
    assert _files(usage) == set(), "asking for the status writes nothing"
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is True
    assert usage.names() == ["app_opened"]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ('[privacy]\nusage_stats = "off"\n', (False, "config.toml")),
        ("[privacy]\nusage_stats = false\n", (False, "config.toml")),
        # A file that can't be read may hold a no.
        ("not toml [", (False, "config.toml")),
        ('privacy = "share"\n', (False, "config.toml")),
        ('[privacy]\nusage_stats = "share"\n', (True, "default")),
        ("[privacy]\nupdate_check = false\n", (True, "default")),
        ("", (True, "default")),
    ],
)
def test_the_saved_answer(usage, text, status) -> None:
    usage.config.write_text(text)
    assert telemetry.telemetry_status() == status


@pytest.mark.parametrize("word", ["1", "true", "YES", " on "])
def test_do_not_track_words(usage, monkeypatch, word) -> None:
    monkeypatch.setenv("DO_NOT_TRACK", word)
    assert telemetry.telemetry_status() == (False, "env:DO_NOT_TRACK")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    assert telemetry.telemetry_status() == (True, "default")


@pytest.mark.parametrize(
    ("no", "yes"),
    itertools.product(
        (
            ("DO_NOT_TRACK", "1"),
            ("OPENADAPT_TELEMETRY", "off"),
            ("OPENADAPT_TELEMETRY_ENABLED", "false"),
        ),
        (("OPENADAPT_TELEMETRY", "1"), ("OPENADAPT_TELEMETRY_ENABLED", "true")),
    ),
)
def test_a_no_in_the_environment_beats_a_yes(usage, monkeypatch, no, yes) -> None:
    usage.share()
    monkeypatch.setenv(*yes)
    assert telemetry.telemetry_status() == (True, f"env:{yes[0]}")
    monkeypatch.setenv(*no)
    assert telemetry.telemetry_status() == (False, f"env:{no[0]}")
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is False
    assert usage.sent == []
    assert "telemetry_id" not in _files(usage)


def _policy() -> Path:
    return telemetry.system_policy_path()


def _off_by_policy(_usage, _monkeypatch, _cwd) -> None:
    _policy().write_text('[privacy]\nusage_stats = "off"\nlocked = true\n')


def _off_by_environment(_usage, monkeypatch, _cwd) -> None:
    monkeypatch.setenv("OPENADAPT_TELEMETRY", "0")


def _on_by_environment(_usage, monkeypatch, _cwd) -> None:
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENABLED", "true")


def _off_by_repository(_usage, _monkeypatch, cwd) -> None:
    cwd.joinpath("pyproject.toml").write_text("[tool.openadapt]\ntelemetry = false\n")


def _off_by_answer(usage, _monkeypatch, _cwd) -> None:
    usage.refuse()


def _off_by_legacy_file(_usage, _monkeypatch, _cwd) -> None:
    telemetry.legacy_config_path().write_text('{"enabled": false}')


#: The order the rules are asked in, with what each one answers.
RULES = (
    (_off_by_policy, (False, "mdm_policy")),
    (_off_by_environment, (False, "env:OPENADAPT_TELEMETRY")),
    (_on_by_environment, (True, "env:OPENADAPT_TELEMETRY_ENABLED")),
    (_off_by_repository, (False, "pyproject.toml")),
    (_off_by_answer, (False, "config.toml")),
    (_off_by_legacy_file, (False, "telemetry.json")),
)


def test_the_first_rule_that_decides_wins(usage, monkeypatch, tmp_path) -> None:
    """Add the rules from the last to the first. Each one takes over."""
    monkeypatch.chdir(tmp_path)
    for apply, status in reversed(RULES):
        apply(usage, monkeypatch, tmp_path)
        assert telemetry.telemetry_status() == status


def test_flow_follows_the_same_rules(usage, monkeypatch, tmp_path) -> None:
    """Flow installs without the launcher, so it has its own copy of them."""
    policy = pytest.importorskip("openadapt_flow.telemetry_policy")
    home = tmp_path / "home"
    legacy = home / ".config" / "openadapt" / "telemetry.json"
    legacy.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(telemetry, "legacy_config_path", lambda: legacy)
    cwd = tmp_path / "work"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(policy, "_system_policy_path", telemetry.system_policy_path)
    assert policy.optional_reporting_allowed() is telemetry.enabled() is True
    for apply, _status in reversed(RULES):
        apply(usage, monkeypatch, cwd)
        assert policy.optional_reporting_allowed() is telemetry.enabled(), apply


@pytest.mark.parametrize("text", ["not toml [", 'privacy = "x"', "\x00"])
def test_a_policy_that_cannot_be_read_means_off(usage, monkeypatch, text) -> None:
    monkeypatch.setenv("OPENADAPT_TELEMETRY", "1")
    _policy().write_text(text)
    assert telemetry.telemetry_status() == (False, "mdm_policy")


def test_a_variable_cannot_hide_the_computers_policy(
    usage, monkeypatch, tmp_path
) -> None:
    flow = pytest.importorskip("openadapt_flow.telemetry_policy")
    monkeypatch.setattr(flow, "_system_policy_path", telemetry.system_policy_path)
    share = tmp_path / "share.toml"
    share.write_text('[privacy]\nusage_stats = "share"\n')
    _policy().write_text('[privacy]\nusage_stats = "off"\n')
    monkeypatch.setenv("OPENADAPT_TELEMETRY", "1")
    for path in (share, tmp_path / "missing.toml"):
        monkeypatch.setenv("OPENADAPT_POLICY_TOML", str(path))
        assert telemetry.telemetry_status() == (False, "mdm_policy")
        assert telemetry.policy_opt_out() == _policy()
        assert flow.optional_reporting_allowed() is False


@pytest.mark.parametrize("system", [None, '[privacy]\nusage_stats = "share"\n'])
def test_a_variable_can_add_a_policy(usage, monkeypatch, tmp_path, system) -> None:
    if system:
        _policy().write_text(system)
    extra = tmp_path / "extra.toml"
    extra.write_text('[privacy]\nusage_stats = "off"\n')
    monkeypatch.setenv("OPENADAPT_POLICY_TOML", str(extra))
    assert telemetry.telemetry_status() == (False, "mdm_policy")
    assert telemetry.policy_opt_out() == extra


def test_a_policy_path_that_is_not_a_file_means_off(usage) -> None:
    _policy().mkdir()
    assert telemetry.telemetry_status() == (False, "mdm_policy")


def test_a_policy_with_nothing_to_say_changes_nothing(usage) -> None:
    _policy().write_text("[updates]\nchannel = 'stable'\n")
    assert telemetry.telemetry_status() == (True, "default")


@pytest.mark.parametrize(
    ("platform", "path"),
    [
        ("darwin", "/Library/Application Support/OpenAdapt/policy.toml"),
        ("linux", "/etc/openadapt/policy.toml"),
    ],
)
def test_where_the_policy_file_is(monkeypatch, platform, path) -> None:
    monkeypatch.setenv("OPENADAPT_POLICY_TOML", "/tmp/other.toml")
    monkeypatch.setattr(telemetry.sys, "platform", platform)
    assert telemetry.system_policy_path().as_posix() == path


def test_only_the_nearest_pyproject_counts(usage, monkeypatch, tmp_path) -> None:
    inner = tmp_path / "a" / "b"
    inner.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[tool.openadapt]\ntelemetry = false\n")
    monkeypatch.chdir(inner)
    assert telemetry.telemetry_status() == (False, "pyproject.toml")
    (tmp_path / "a" / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert telemetry.telemetry_status() == (True, "default")


def test_ci_is_on_and_tagged_until_a_rule_says_no(usage, monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.capture("app_opened") is True
    assert usage.props("app_opened")["is_ci"] is True
    for apply, status in reversed(RULES):
        apply(usage, monkeypatch, tmp_path)
        assert telemetry.telemetry_status() == status


def test_a_changed_answer_takes_effect_in_the_same_process(usage) -> None:
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.capture("app_opened") is True
    usage.refuse()
    assert client.capture("app_opened") is False
    usage.share()
    assert client.capture("app_opened") is True


# ------------------------------------------------------------ saving the answer


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# mine\n[hosted]\nhost = 'https://x.example' # keep\n\n[a.b]\nc = [1, 2]\n",
        '[privacy]\nupdate_check = false  # keep\nusage_stats = "share" # why\n[z]\ny = 1',
        "[ privacy ] # keep\nupdate_check = true\n",
        "[privacy]\n[privacy.more]\nusage_stats = 'other'\n",
        "[hosted]\r\nhost = 'x'\r\n",
    ],
)
def test_saving_keeps_every_other_line(usage, text) -> None:
    usage.config.write_bytes(text.encode())
    expected = tomllib.loads(text)
    for enabled, word in ((False, "off"), (True, "share")):
        telemetry.set_telemetry_enabled(enabled)
        saved = usage.config.read_bytes().decode()
        expected.setdefault("privacy", {})["usage_stats"] = word
        assert tomllib.loads(saved) == expected
        assert telemetry.telemetry_status().enabled is enabled
        for line in text.splitlines():
            if not line.startswith("usage_stats"):
                assert line in saved.splitlines()
        assert saved.count("# why") == text.count("# why")
        assert ("\r\n" in saved) == ("\r\n" in text)


@pytest.mark.parametrize("text", ["not toml [", "privacy = {usage_stats = 'share'}\n"])
def test_a_file_that_cannot_be_edited_is_left_alone(usage, text) -> None:
    usage.config.write_text(text)
    with pytest.raises(ValueError):
        telemetry.set_telemetry_enabled(False)
    assert usage.config.read_text() == text


def test_the_other_settings_file_follows_only_if_it_exists(usage) -> None:
    other = telemetry.legacy_config_path()
    telemetry.set_telemetry_enabled(False)
    assert not other.exists()
    other.write_text('{"enabled": false, "anon_salt": "s"}')
    telemetry.set_telemetry_enabled(True)
    assert json.loads(other.read_text()) == {"enabled": True, "anon_salt": "s"}
    assert telemetry.enabled() is True


def test_turning_off_forgets_the_install(usage) -> None:
    folder = usage.config.parent
    (folder / "telemetry_distinct_id").write_text(str(uuid.uuid4()))
    telemetry.Telemetry("cli", "openadapt").capture("app_opened")
    first = telemetry.install_id()
    kept = folder / "telemetry_recent.jsonl"
    assert first in kept.read_text()
    telemetry.set_telemetry_enabled(False)
    assert _files(usage) == {"config.toml"}
    telemetry._remember(usage.sent[0])  # A request that was already on its way.
    assert not kept.exists()
    telemetry.set_telemetry_enabled(True)
    assert telemetry.install_id() != first


# ------------------------------------------------------------ closed schema


def test_every_event_property_has_a_closed_type() -> None:
    kinds = {telemetry.BOOL, telemetry.COUNT, telemetry.FLAGS, telemetry.ERROR}
    for event, keys in telemetry.EVENTS.items():
        assert re.fullmatch(r"[a-z_]+", event)
        assert keys <= set(telemetry.PROPERTIES), event
    for name, kind in telemetry.PROPERTIES.items():
        assert isinstance(kind, frozenset) or kind in kinds, name


@pytest.mark.parametrize("private", PRIVATE)
def test_no_property_of_any_event_carries_private_text(usage, private) -> None:
    """Every event, every property, also as a list, a flag and an error."""
    usage.share()
    client = telemetry.Telemetry("cli", "openadapt")

    class Leaky(ValueError):
        pass

    Leaky.__name__ = private or "x"
    for event in telemetry.EVENTS:
        for value in (
            private,
            [private, f"--{private}", f"--name={private}"],
            {private: private},
            Leaky(private),
            RuntimeError(private),
        ):
            properties: dict[str, Any] = dict.fromkeys(telemetry.PROPERTIES, value)
            properties.update({"title": value, private: private, "path": value})
            payload = client.build_payload(event, properties)
            assert payload is not None
            sent = payload["properties"]
            added = {k: v for k, v in sent.items() if k in telemetry.PROPERTIES}
            for key, got in added.items():
                if isinstance(got, str):
                    kind = telemetry.PROPERTIES[key]
                    known = kind if isinstance(kind, frozenset) else {"ValueError"}
                    assert got in known | {"RuntimeError"}
            assert set(sent) <= set(client.build_payload(event)["properties"]) | set(
                telemetry.EVENTS[event]
            )
            if private:
                assert private not in json.dumps(payload, ensure_ascii=False)


def test_values_of_the_wrong_type_are_dropped() -> None:
    clean = telemetry.sanitize(
        {
            "duration_ms": "12",
            "exit_code": True,
            "step_count": float("nan"),
            "latency_ms": -5,
            "action_count": 10**12,
            "accessibility": "yes",
            "flags": ["--json", "--name=Jane", "--jane-roe", 7],
        }
    )
    assert clean == {"latency_ms": 0, "action_count": 10**9, "flags": ["json"]}


def test_an_event_drops_a_property_another_event_owns() -> None:
    assert telemetry.sanitize({"command": "run"}, event="app_opened") == {}
    assert telemetry.sanitize({"command": "run"}, event="made_up") == {}


def test_an_unknown_event_is_not_sent(usage) -> None:
    usage.share()
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.capture("patient_opened") is False
    assert usage.sent == []


@pytest.mark.parametrize(
    ("surface", "package"),
    [("person@example.org", "openadapt"), ("cli", "/home/person/private")],
)
def test_unknown_sender_metadata_is_not_sent(usage, surface, package) -> None:
    client = telemetry.Telemetry(surface, package)
    assert client.capture("app_opened") is False
    assert usage.sent == []


def test_exception_module_alone_does_not_make_a_name_public(usage) -> None:
    error = type("PrivateCaseName", (ValueError,), {"__module__": "openadapt_plugin"})
    client = telemetry.Telemetry("wrap_sdk", "openadapt")
    client.capture("wrap_run_completed", {"error_class": error()})
    assert usage.props("wrap_run_completed")["error_class"] == "ValueError"


def test_string_enums_cannot_add_text_to_a_known_value() -> None:
    from enum import Enum

    class PrivateCaseName(str, Enum):
        OK = "confirmed"

    assert telemetry.sanitize({"outcome": PrivateCaseName.OK}) == {
        "outcome": "confirmed"
    }


def test_error_class_reports_the_nearest_known_class() -> None:
    class JaneRoeChartError(FileNotFoundError):
        pass

    assert telemetry.error_class(JaneRoeChartError("x")) == "FileNotFoundError"
    assert telemetry.error_class("ValueError") == "ValueError"
    assert telemetry.error_class("JaneRoeError") is None
    assert telemetry.error_class("print") is None


def test_bucket_bounds() -> None:
    assert telemetry.bucket("minutes", 0) == "0-1"
    assert telemetry.bucket("minutes", 5) == "1-5"
    assert telemetry.bucket("size_mb", 5000) == "1000+"


# ------------------------------------------------------------ install facts


def test_base_context(usage, monkeypatch) -> None:
    monkeypatch.setenv("CI", "true")
    client = telemetry.Telemetry("cli", "openadapt")
    client.capture("app_opened")
    client.capture("app_opened")
    first, second = (payload["properties"] for payload in usage.sent)
    assert set(first) == {
        *("surface", "package", "app_version", "python_version", "os"),
        *("os_version", "arch", "install_method", "is_container", "has_gpu"),
        *("is_ci", "is_internal", "session_id", "is_first_run"),
        *("days_since_install", "$lib", "$process_person_profile"),
        "$geoip_disable",
    }
    assert first["session_id"] == second["session_id"]
    assert first["is_ci"] is first["is_internal"] is first["is_first_run"] is True
    assert first["days_since_install"] == 0
    assert first["$process_person_profile"] is False
    assert first["$geoip_disable"] is True
    stored = (usage.config.parent / "telemetry_id").read_text()
    assert re.fullmatch(r"[0-9a-f]{32}", stored)
    assert {payload["distinct_id"] for payload in usage.sent} == {stored}


def test_the_install_id_and_its_age_survive_a_restart(usage, monkeypatch) -> None:
    folder = usage.config.parent
    (folder / "telemetry_id").write_text("a" * 32)
    (folder / "telemetry_created_at").write_text("1000000000")
    monkeypatch.setattr(telemetry.time, "time", lambda: 1000000000 + 3.5 * 86400)
    assert telemetry.install_id() == "a" * 32
    assert telemetry.days_since_install() == 3
    assert telemetry.is_first_run() is False


@pytest.mark.parametrize("stored", [uuid.uuid4().hex, str(uuid.uuid4())])
def test_an_id_from_either_package_is_kept_as_it_is(usage, stored) -> None:
    path = usage.config.parent / "telemetry_id"
    path.write_text(f"{stored}\n")
    before = path.stat()
    assert telemetry.install_id() == stored
    assert telemetry.is_first_run() is False
    assert path.read_text() == f"{stored}\n"
    assert path.stat().st_mtime_ns == before.st_mtime_ns


def test_an_id_under_its_earlier_name_is_adopted(usage) -> None:
    stored = str(uuid.uuid4())
    (usage.config.parent / "telemetry_distinct_id").write_text(stored)
    assert telemetry.install_id() == stored
    assert telemetry.is_first_run() is False
    assert (usage.config.parent / "telemetry_id").read_text() == stored


@pytest.mark.parametrize(
    "stored", [b"jane.roe@clinic.example", b"\xff\xfe", b"", str(uuid.uuid1()).encode()]
)
def test_a_tampered_id_file_is_replaced_not_sent(usage, stored) -> None:
    (usage.config.parent / "telemetry_id").write_bytes(stored)
    made = telemetry.install_id()
    assert re.fullmatch(r"[0-9a-f]{32}", made)
    assert telemetry.stored_install_id() == made


def test_version_text_keeps_no_local_build_name() -> None:
    assert telemetry._version_text("1.2.3+jane.laptop") == "1.2.3"
    assert telemetry._version_text("6.8.0-jane-custom", 2) == "6.8"
    assert telemetry._version_text("janes-build") == "unknown"


# ------------------------------------------------------------ sending


def test_an_endpoint_must_be_https_with_a_public_key(usage, monkeypatch) -> None:
    usage.share()
    client = telemetry.Telemetry("cli", "openadapt")
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", "http://insecure.example")
    assert client.capture("app_opened") is False
    monkeypatch.delenv("OPENADAPT_POSTHOG_HOST")
    monkeypatch.setenv("OPENADAPT_POSTHOG_KEY", "phx_personal_key")
    assert client.capture("app_opened") is False
    assert usage.sent == []


OURS = "https://app.openadapt.ai/api/telemetry/ingest"
POSTHOG = "https://us.i.posthog.com/capture/"


def test_events_go_to_openadapt_without_a_key(usage) -> None:
    assert telemetry.endpoint() == (OURS, None)
    telemetry.Telemetry("cli", "openadapt").capture("app_opened")
    (sent,) = usage.sent
    assert set(sent) == {"event", "distinct_id", "properties", "timestamp"}
    moment = datetime.fromisoformat(sent["timestamp"])
    assert abs((datetime.now(UTC) - moment).total_seconds()) < 60


def test_a_posthog_variable_asks_for_posthog(usage, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_POSTHOG_KEY", "phc_second")
    assert telemetry.endpoint() == (POSTHOG, "phc_second")
    monkeypatch.setenv("OPENADAPT_POSTHOG_PROJECT_API_KEY", "phc_first")
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", "https://ph.example/")
    assert telemetry.endpoint() == ("https://ph.example/capture/", "phc_first")


def test_an_endpoint_variable_wins_and_must_be_https(usage, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_POSTHOG_KEY", "phc_x")
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENDPOINT", "https://stats.example/in")
    assert telemetry.endpoint() == ("https://stats.example/in", None)
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENDPOINT", "http://stats.example/in")
    assert telemetry.endpoint() is None
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is False


@pytest.fixture(params=["workstation-runner", "workstation_runner", "HEADLESS-DAEMON"])
def runner(request, usage, monkeypatch):
    """A managed runner whose environment also names two third parties."""
    monkeypatch.setenv("OPENADAPT_WORKSTATION_MODE", request.param)
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", telemetry.POSTHOG_HOST)
    monkeypatch.setenv("OPENADAPT_POSTHOG_KEY", "phc_x")
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENDPOINT", "https://stats.example/in")
    return usage


def test_an_unpinned_runner_reports_only_to_openadapt(runner, monkeypatch) -> None:
    assert telemetry.telemetry_status() == (True, "default")
    assert telemetry.endpoint() == (OURS, None)
    monkeypatch.setenv("OPENADAPT_CLOUD_URL", "https://eu.openadapt.ai/")
    assert telemetry.endpoint() == (OURS, None)


PINS = ("CONTROL_PLANE_ORIGIN", "CLOUD_URL", "HOSTED_HOST")


@pytest.mark.parametrize("name", [*PINS, "[hosted].host"])
@pytest.mark.parametrize(
    ("pin", "origin"),
    [
        ("https://cp.customer.example", "https://cp.customer.example"),
        ("https://cp.customer.example:8443/x/", "https://cp.customer.example:8443"),
        ("https://openadapt.ai.evil.example", "https://openadapt.ai.evil.example"),
        ("https://notopenadapt.ai", "https://notopenadapt.ai"),
        # Never fall back to an address the operator didn't choose.
        ("http://cp.customer.example", None),
        ("cp.customer.example", None),
        ("https://app.openadapt.ai@cp.customer.example", None),
    ],
)
def test_a_pinned_runner_reports_only_to_its_pin(
    runner, monkeypatch, name, pin, origin
) -> None:
    if name == "[hosted].host":
        runner.config.write_text(f'[hosted]\nhost = "{pin}"\n')
    else:
        monkeypatch.setenv(f"OPENADAPT_{name}", pin)
        runner.config.write_text('[hosted]\nhost = "https://app.openadapt.ai"\n')
    urls = []
    monkeypatch.setattr(telemetry, "_post", lambda url, _body: urls.append(url))
    queued = telemetry.Telemetry("engine", "openadapt").capture("app_opened")
    assert queued is (origin is not None)
    assert urls == ([f"{origin}/api/telemetry/ingest"] if origin else [])


def test_a_customers_pin_beats_an_openadapt_address(runner, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_CLOUD_URL", "https://app.openadapt.ai")
    monkeypatch.setenv("OPENADAPT_HOSTED_HOST", "https://cp.customer.example")
    assert telemetry.endpoint().url.startswith("https://cp.customer.example/")


def test_every_no_also_stops_a_runner(runner, monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    for apply, status in reversed(RULES):
        apply(runner, monkeypatch, tmp_path)
        assert telemetry.telemetry_status() == status


def test_a_redirect_is_not_followed(monkeypatch) -> None:
    """Through the real sender, to a server on this computer."""
    import http.server
    import urllib.error

    paths = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self) -> None:
            paths.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            pass

    monkeypatch.setenv("NO_PROXY", "*")
    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/in"
            with pytest.raises(urllib.error.HTTPError):
                telemetry._post(url, {"event": "app_opened"})
        finally:
            server.shutdown()
    assert paths == ["/in"]


def test_the_last_requests_are_kept_without_the_key(usage, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", telemetry.POSTHOG_HOST)
    client = telemetry.Telemetry("cli", "openadapt")
    for number in range(telemetry.RECENT_LIMIT + 5):
        client.capture("crash_recovered", {"count": number})
    path = usage.config.parent / "telemetry_recent.jsonl"
    assert len(path.read_text().splitlines()) == telemetry.RECENT_LIMIT
    assert telemetry.POSTHOG_PROJECT_KEY not in path.read_text()
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    recent = telemetry.recent_events(3)
    assert recent == [{**sent, "api_key": "[redacted]"} for sent in usage.sent[-3:]]
    assert usage.sent[-1]["api_key"] == telemetry.POSTHOG_PROJECT_KEY
    assert len(telemetry.recent_events()) == 10
    assert telemetry.recent_events(0) == []


def test_the_kept_requests_survive_a_damaged_line(usage) -> None:
    path = usage.config.parent / "telemetry_recent.jsonl"
    path.write_text('{"event": "app_opened", "api_key": "phc_x"}\nnot json\n[1]\n')
    assert telemetry.recent_events() == [
        {"event": "app_opened", "api_key": "[redacted]"}
    ]


def test_a_no_stops_a_request_that_was_already_queued(usage, monkeypatch) -> None:
    waiting = []
    monkeypatch.setattr(telemetry, "_start", waiting.append)
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is True
    telemetry.set_telemetry_enabled(False)
    waiting[0]()
    assert usage.sent == []
    assert telemetry.recent_events() == []


@pytest.mark.parametrize("mode", ["workstation-runner", "headless-daemon"])
def test_queued_posthog_event_cannot_outlive_a_change_of_pin(
    usage, monkeypatch, mode
) -> None:
    waiting = []
    monkeypatch.setattr(telemetry, "_start", waiting.append)
    monkeypatch.setenv("OPENADAPT_POSTHOG_HOST", telemetry.POSTHOG_HOST)
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.capture("app_opened")
    monkeypatch.setenv("OPENADAPT_WORKSTATION_MODE", mode)
    monkeypatch.setenv("OPENADAPT_CONTROL_PLANE_ORIGIN", "https://cp.example")
    waiting.pop()()
    assert usage.sent == []
    assert telemetry.recent_events() == []


def test_a_different_process_can_delete_the_cached_install_id(usage) -> None:
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.capture("app_opened")
    first = usage.sent[0]
    (usage.config.parent / "telemetry_id").unlink()
    assert client.capture("app_closed")
    second = usage.sent[1]
    assert second["distinct_id"] != first["distinct_id"]
    assert second["properties"]["session_id"] != first["properties"]["session_id"]


class _Terminal:
    def __init__(self, tty: bool = True) -> None:
        self.tty, self.text = tty, ""

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> None:
        self.text += text


def test_the_first_run_notice_is_printed_once(usage, monkeypatch) -> None:
    terminal = _Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    telemetry.maybe_print_first_run_notice(quiet=True)
    assert terminal.text == ""
    telemetry.maybe_print_first_run_notice()
    telemetry.maybe_print_first_run_notice()
    assert terminal.text == telemetry.FIRST_RUN_NOTICE + "\n"
    assert len(telemetry.FIRST_RUN_NOTICE.splitlines()) == 4
    marker = usage.config.parent / "telemetry_notice_shown"
    if sys.platform != "win32":
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600


@pytest.mark.parametrize("why", ["no terminal", "off"])
def test_no_notice_without_a_reader_or_when_off(usage, monkeypatch, why) -> None:
    terminal = _Terminal(tty=why != "no terminal")
    monkeypatch.setattr(sys, "stderr", terminal)
    if why == "off":
        usage.refuse()
    telemetry.maybe_print_first_run_notice()
    assert terminal.text == ""
    assert "telemetry_notice_shown" not in _files(usage)


def test_flush_waits_for_a_real_thread_and_a_failure_is_silent(
    usage, monkeypatch, real_start
) -> None:
    usage.share()
    monkeypatch.setattr(telemetry, "_start", real_start)
    release, seen = threading.Event(), []

    def post(url: str, payload: dict[str, Any]) -> None:
        release.wait(5)
        seen.append(threading.current_thread().daemon)
        raise OSError("offline")

    monkeypatch.setattr(telemetry, "_post", post)
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is True
    assert seen == []
    release.set()
    telemetry.flush(5)
    assert seen == [True]


def test_flush_gives_up_at_its_deadline(monkeypatch, real_start) -> None:
    release = threading.Event()
    real_start(lambda: release.wait(10))
    started = telemetry.time.monotonic()
    telemetry.flush(0.05)
    assert telemetry.time.monotonic() - started < 2
    release.set()
    telemetry.flush(5)


def test_one_event_name_is_capped_per_process(usage, monkeypatch) -> None:
    usage.share()
    monkeypatch.setattr(telemetry, "MAX_PER_EVENT", 3)
    client = telemetry.Telemetry("wrap_sdk", "openadapt")
    assert [client.capture("wrap_run_completed") for _ in range(5)] == [
        *(True, True, True),
        *(False, False),
    ]


def test_session_reports_open_use_and_close_once(usage) -> None:
    usage.share()
    client = telemetry.Telemetry("tray", "openadapt-tray")
    session = telemetry.Session(client.capture, surface="tray")
    session.open()
    session.open()
    assert session.beat() is False
    session.touch()
    assert session.beat() is True
    session.close()
    session.close()
    assert usage.names() == ["app_opened", "session_heartbeat", "app_closed"]
    assert usage.sent[-1]["properties"]["active_minutes_bucket"] == "0-1"


# ------------------------------------------------------------ the copies and docs


@pytest.mark.parametrize("copy", COPIES)
def test_vendored_copy_is_byte_identical(copy) -> None:
    path = ROOT / copy
    if not path.exists():  # an sdist outside the monorepo
        pytest.skip("the other packages are not in this checkout")
    assert path.read_bytes() == CANONICAL.read_bytes(), (
        f"copy openadapt/telemetry.py over {copy}"
    )


def test_importing_the_core_reads_and_starts_nothing(tmp_path) -> None:
    code = (
        "import sys, threading\n"
        "import openadapt.telemetry\n"
        "assert threading.active_count() == 1\n"
        "heavy = {'httpx', 'requests', 'posthog', 'urllib.request', 'ssl'}\n"
        "assert not heavy & set(sys.modules), heavy & set(sys.modules)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_the_design_document_lists_every_event_and_property() -> None:
    path = ROOT / "docs" / "design" / "telemetry-design.md"
    if not path.exists():
        pytest.skip("docs are not in this checkout")
    text = path.read_text(encoding="utf-8")
    table = dict(re.findall(r"^\| `([a-z_]+)` \| (.*?) \|", text, re.MULTILINE))
    for event, keys in telemetry.EVENTS.items():
        assert event in table, f"add {event} to the event table"
        listed = set(re.findall(r"`([a-z_]+)`", table[event]))
        assert listed == keys - {"surface"}, event
    for name in telemetry.PROPERTIES:
        assert f"`{name}`" in text, f"describe {name}"


def test_the_commons_gate_never_touches_usage_stats() -> None:
    """The gate runs in contributors' CI. It must not report on them."""
    source = (ROOT / "scripts" / "commons_ci_gate.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {name.name for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{name.name}" for name in node.names}
    assert not [name for name in imported if "telemetry" in name]
    assert "posthog" not in source.lower()
    assert telemetry.POSTHOG_PROJECT_KEY not in source
