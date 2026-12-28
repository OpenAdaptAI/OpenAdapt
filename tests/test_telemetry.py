"""Usage stats: consent first, and nothing but fixed words and numbers."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import threading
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


def _share(config: Path) -> None:
    config.write_text('[privacy]\nusage_stats = "share"\n')


# ------------------------------------------------------------ consent


def test_nothing_is_sent_or_written_before_consent(usage) -> None:
    client = telemetry.Telemetry("cli", "openadapt")
    assert client.enabled() is False
    assert client.capture("app_opened") is False
    assert usage.sent == []
    assert list(usage.config.parent.iterdir()) == []


@pytest.mark.parametrize(
    "text",
    [
        '[privacy]\nusage_stats = "off"\n',
        "[privacy]\nusage_stats = true\n",
        '[privacy]\nusage_stats = "SHARE!"\n',
        'privacy = "share"\n',
        "not toml [",
        "",
    ],
)
def test_only_the_saved_word_share_counts_as_yes(usage, text) -> None:
    usage.config.write_text(text)
    assert telemetry.enabled() is False


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DO_NOT_TRACK", "1"),
        ("DO_NOT_TRACK", "true"),
        ("OPENADAPT_TELEMETRY", "0"),
        ("OPENADAPT_TELEMETRY_ENABLED", "false"),
    ],
)
def test_each_opt_out_beats_consent(usage, monkeypatch, name, value) -> None:
    _share(usage.config)
    if name != "OPENADAPT_TELEMETRY_ENABLED":
        monkeypatch.setenv("OPENADAPT_TELEMETRY_ENABLED", "true")
    assert telemetry.enabled() is True
    monkeypatch.setenv(name, value)
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is False
    assert usage.sent == []
    assert not (usage.config.parent / "telemetry_id").exists()


def test_a_changed_answer_takes_effect_in_the_same_process(usage) -> None:
    client = telemetry.Telemetry("cli", "openadapt")
    _share(usage.config)
    assert client.capture("app_opened") is True
    usage.config.write_text('[privacy]\nusage_stats = "off"\n')
    assert client.capture("app_opened") is False
    assert len(usage.sent) == 1


def test_a_managed_install_can_turn_it_on(usage, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_TELEMETRY_ENABLED", "true")
    assert telemetry.Telemetry("cli", "openadapt").capture("app_opened") is True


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


def test_error_class_reports_the_nearest_known_class() -> None:
    class JaneRoeChartError(FileNotFoundError):
        pass

    assert telemetry.error_class(JaneRoeChartError("x")) == "FileNotFoundError"
    assert telemetry.error_class("ValueError") == "ValueError"
    assert telemetry.error_class("JaneRoeError") is None
    assert telemetry.error_class("print") is None


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("Microsoft Excel", "spreadsheet"),
        ("EXCEL.EXE", "spreadsheet"),
        ("Google Chrome", "browser"),
        ("Visual Studio Code", "ide"),
        ("Microsoft Word", "document"),
        ("Figma", "design"),
        ("saplogon.exe", "erp_crm"),
        ("iTerm2", "terminal"),
        ("Microsoft Outlook", "communication"),
        ("pgAdmin 4", "database"),
        ("Finder", "file_manager"),
        ("Jane Roe's Charting Tool", "other"),
        ("Passwords", "other"),
        (None, "other"),
    ],
)
def test_app_category(name, category) -> None:
    assert telemetry.app_category(name) == category
    assert category in telemetry.APP_CATEGORIES


def test_bucket_bounds() -> None:
    assert telemetry.bucket("minutes", 0) == "0-1"
    assert telemetry.bucket("minutes", 5) == "1-5"
    assert telemetry.bucket("size_mb", 5000) == "1000+"


# ------------------------------------------------------------ install facts


def test_base_context(usage, monkeypatch) -> None:
    monkeypatch.setenv("CI", "true")
    usage.share()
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


def test_a_tampered_id_file_is_replaced_not_sent(usage) -> None:
    (usage.config.parent / "telemetry_id").write_text("jane.roe@clinic.example")
    assert re.fullmatch(r"[0-9a-f]{32}", telemetry.install_id())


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
