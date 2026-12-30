"""What ``openadapt.wrap`` and receipt checks report, and what they never do."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import openadapt
from openadapt import (
    WrapBlockedError,
    WrapVerificationError,
    _wrap_telemetry,
    telemetry,
)
from openadapt.simplex_transducer import SimplexTransducer
from openadapt.wrap_sdk import VALID_CHECKED_HOW, WrapOutcome

PATIENT = "Jane Roe"
MRN = "MRN-99812"


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "openadapt"))


def _assert_uuid4_hex(value: object) -> None:
    assert isinstance(value, str)
    parsed = uuid.UUID(value)
    assert parsed.version == 4 and value == parsed.hex


def _clean(usage) -> None:
    stripped = []
    for payload in usage.sent:
        _assert_uuid4_hex(payload.get("distinct_id"))
        props = dict(payload.get("properties") or {})
        _assert_uuid4_hex(props.pop("session_id", None))
        stripped.append(
            {
                **{k: v for k, v in payload.items() if k != "distinct_id"},
                "properties": props,
            }
        )
    text = json.dumps(stripped)
    for private in ("Jane", "Roe", "99812", "save_allergy", "chart", "penicillin"):
        assert private not in text


def _wrapped(check, fn=None):
    def save_allergy(patient: str, mrn: str, note: str) -> dict[str, Any]:
        return {"patient": patient, "mrn": mrn, "note": note}

    return openadapt.wrap(fn or save_allergy, check=check)


def test_a_confirmed_call(usage) -> None:
    usage.share()
    save = _wrapped(lambda result: result["mrn"] == MRN)
    save(PATIENT, MRN, note="penicillin")
    assert usage.names() == [
        "wrap_initialized",
        "wrap_run_completed",
        "wrap_reopen_check_result",
    ]
    start = usage.props("wrap_initialized")
    assert (start["framework"], start["wrap_path"]) == ("python_callable", "callable")
    run = usage.props("wrap_run_completed")
    assert (run["outcome"], run["step_count"]) == ("confirmed", 1)
    assert run["latency_ms"] >= 0
    # A check of the call's own result did not reopen anything.
    assert run["reopen_checked"] is False
    assert usage.props("wrap_reopen_check_result")["checked_how"] == "caller_check"
    _clean(usage)


def test_a_refuted_call(usage) -> None:
    usage.share()
    save = _wrapped(lambda result: {"ok": False, "reason": f"{PATIENT} was not saved"})
    with pytest.raises(WrapVerificationError):
        save(PATIENT, MRN, note="penicillin")
    assert usage.props("wrap_run_completed")["outcome"] == "refuted"
    assert usage.props("wrap_run_completed")["error_class"] == "WrapVerificationError"
    _clean(usage)


def test_a_repeat_of_an_unsettled_save_is_blocked(usage) -> None:
    usage.share()
    save = _wrapped(lambda result: "uncertain")
    with pytest.raises(WrapVerificationError):
        save(PATIENT, MRN, note="penicillin")
    usage.sent.clear()
    with pytest.raises(WrapBlockedError):
        save(PATIENT, MRN, note="penicillin")
    assert usage.names() == ["wrap_run_completed"]
    assert usage.props("wrap_run_completed")["outcome"] == "blocked"
    _clean(usage)


def test_the_wrapped_code_raising_is_unchanged(usage) -> None:
    usage.share()

    class JaneRoeError(ValueError):
        pass

    def save_allergy(patient: str) -> None:
        raise JaneRoeError(patient)

    with pytest.raises(JaneRoeError, match=PATIENT):
        _wrapped(lambda _result: True, save_allergy)(PATIENT)
    assert usage.props("wrap_run_completed")["error_class"] == "ValueError"
    _clean(usage)


def test_an_async_call_and_a_nested_call_report_separately(usage) -> None:
    usage.share()
    inner = _wrapped(lambda result: True)

    async def outer_tool(patient: str) -> dict[str, Any]:
        await asyncio.sleep(0)
        return inner(patient, MRN, note="penicillin")

    outer = openadapt.wrap(outer_tool, check=lambda result: False)
    with pytest.raises(WrapVerificationError):
        asyncio.run(outer(PATIENT))
    outcomes = [
        p["properties"]["outcome"]
        for p in usage.sent
        if p["event"] == "wrap_run_completed"
    ]
    assert outcomes == ["confirmed", "refuted"]
    _clean(usage)


def test_a_supervised_agent_reports_its_run_once(usage) -> None:
    usage.share()

    class Agent:
        def __init__(self) -> None:
            self.script = ["click", "done", "done"]

        def act(self, observation, task, history=None):
            kind = self.script.pop(0)
            return SimpleNamespace(type=kind, raw_action={"text": PATIENT})

    supervised = openadapt.wrap(Agent())
    assert isinstance(supervised, SimplexTransducer)
    task = {"task_id": "jane-roe-chart", "instruction": f"Read {PATIENT}"}
    for _ in range(3):
        supervised.act({"text": PATIENT}, task, [])
    assert usage.names().count("wrap_run_completed") == 1
    run = usage.props("wrap_run_completed")
    assert run["wrap_path"] == "transducer"
    assert run["framework"] == "other"
    assert run["step_count"] >= 1
    _clean(usage)


def test_every_way_the_sdk_checks_has_a_word() -> None:
    assert set(VALID_CHECKED_HOW) <= telemetry.PROPERTIES["checked_how"]
    assert {outcome.value for outcome in WrapOutcome} <= telemetry.OUTCOMES


@pytest.mark.parametrize(
    ("how", "reopened"),
    [("reopened", True), ("separate_session", True), ("same_screen", False)],
)
def test_only_a_reopened_record_counts_as_reopened(usage, how, reopened) -> None:
    usage.share()

    def save(patient: str) -> dict[str, Any]:
        return {"patient": patient}

    openadapt.wrap(save, check=lambda _result: True, checked_how=how)(PATIENT)
    assert usage.props("wrap_run_completed")["reopen_checked"] is reopened
    assert usage.props("wrap_reopen_check_result")["checked_how"] == how


def test_the_framework_is_a_known_library_or_other() -> None:
    known = type("Agent", (), {"__module__": "browser_use.agent.service"})()
    vertex = type("Client", (), {"__module__": "google.cloud.storage"})()
    private = type("JaneRoeAgent", (), {"__module__": "clinic_internal.agent"})()
    assert _wrap_telemetry.framework(known) == "browser_use"
    assert _wrap_telemetry.framework(vertex) == "other"
    assert _wrap_telemetry.framework(private) == "other"


def test_nothing_is_sent_or_changed_after_an_opt_out(usage, monkeypatch) -> None:
    usage.refuse()
    save = _wrapped(lambda result: True)
    assert save(PATIENT, MRN, note="penicillin")["mrn"] == MRN
    usage.share()
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert save("John Doe", "MRN-1", note="none")["mrn"] == "MRN-1"
    assert usage.sent == []


def test_a_seal_check_reports_the_result_not_the_receipt(usage, tmp_path) -> None:
    usage.share()
    receipt = tmp_path / "jane-roe.json"
    receipt.write_text("{}")
    assert _wrap_telemetry.seal_check(str(receipt), False, lambda: 0) == 0
    seal = usage.props("seal_verified")
    assert (seal["outcome"], seal["receipt_kind"]) == ("verified", "file")
    assert seal["surface"] == "seal"
    usage.sent.clear()
    link = "https://openadapt.example/seal/jane-roe"
    assert _wrap_telemetry.seal_check(link, True, lambda: 1) == 1
    assert usage.props("seal_verified")["outcome"] == "not_verified"
    assert usage.props("seal_verified")["receipt_kind"] == "link"
    usage.sent.clear()
    with pytest.raises(FileNotFoundError):
        _wrap_telemetry.seal_check(str(receipt), False, lambda: open("/no/jane"))
    assert usage.props("seal_verified")["error_class"] == "FileNotFoundError"
    assert "jane" not in json.dumps(usage.sent)
