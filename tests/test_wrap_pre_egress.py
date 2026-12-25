"""``openadapt.wrap(..., pre_egress_boundary=...)``: opt-in, reported, enforced."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import openadapt
from openadapt.wrap_contract import WrapOptionError

pre_egress = pytest.importorskip("openadapt_flow.runtime.pre_egress_boundary")

SENSITIVE = {"patient_name": "Ada Lovelace", "mrn": "MRN-448812"}


def _boundary(**options: Any) -> Any:
    return pre_egress.PreEgressBoundary(
        pre_egress.PreEgressTokenizer(dict(SENSITIVE)), **options
    )


class _ActAgent:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        self.seen.append((observation, task, history))
        return {"type": "type", "text": "[PT_01]"}


class _RunAgent:
    def run(self, task: str) -> str:
        return task


def test_without_the_option_nothing_changes() -> None:
    def save(name: str) -> str:
        return name

    wrapped = openadapt.wrap(save, signing_key=False)
    assert wrapped("Ada Lovelace") == "Ada Lovelace"
    caps = wrapped.capabilities()
    assert caps.pre_egress_boundary == "none"
    assert "pre_egress_boundary" not in caps.to_dict()
    assert "session tokens" not in str(caps)


def test_tool_gets_real_values_and_the_caller_gets_tokens() -> None:
    received: list[str] = []
    checked: list[Any] = []

    def save(name: str, record: str) -> dict[str, str]:
        received.append(f"{name}|{record}")
        return {"saved_name": name, "record": record}

    def check(result: dict[str, str]) -> bool:
        checked.append(result)
        return result["saved_name"] == "Ada Lovelace"

    wrapped = openadapt.wrap(
        save, check=check, signing_key=False, pre_egress_boundary=_boundary()
    )
    result = wrapped("[PT_01]", record="[MRN_01]")

    # The function and the check ran on the real values, here.
    assert received == ["Ada Lovelace|MRN-448812"]
    assert checked == [{"saved_name": "Ada Lovelace", "record": "MRN-448812"}]
    # What goes back toward the model holds tokens only.
    assert result == {"saved_name": "[PT_01]", "record": "[MRN_01]"}
    assert wrapped.last_receipt is not None
    assert wrapped.last_receipt.verified is True
    assert wrapped.__name__ == "save"


def test_capabilities_report_the_boundary() -> None:
    def save(name: str) -> str:
        return name

    plain = openadapt.wrap(save, signing_key=False, pre_egress_boundary=_boundary())
    caps = plain.capabilities()
    assert caps.dispatch_path == "callable"
    assert caps.pre_egress_boundary == "tokenized"
    assert caps.to_dict()["pre_egress_boundary"] == "tokenized"
    assert "replaced with session tokens" in str(caps)

    from openadapt_flow.agent_guard.desktop_commit_gate import (
        WindowAllowlist,
        WindowRule,
        WindowTarget,
    )

    app = WindowTarget("records.exe", "Chart")
    policy = pre_egress.WindowAllowlistPolicy(
        WindowAllowlist.of(WindowRule("records.exe"))
    )
    windowed = openadapt.wrap(
        save,
        signing_key=False,
        pre_egress_boundary=_boundary(
            window_policy=policy, window_probe=lambda: (app, [app])
        ),
    )
    caps = windowed.capabilities()
    assert caps.pre_egress_boundary == "tokenized_window_allowlist"
    assert "unapproved window" in str(caps)
    assert windowed("[PT_01]") == "[PT_01]"


def test_a_raw_value_from_the_tool_never_comes_back_raw() -> None:
    def lookup(record: str) -> dict[str, Any]:
        return {"name": "LOVELACE, ADA", "phone": "416-555-0199", "ssn": "987-65-4321"}

    wrapped = openadapt.wrap(
        lookup, signing_key=False, pre_egress_boundary=_boundary()
    )
    out = wrapped("[MRN_01]")
    text = repr(out)
    for raw in ("LOVELACE", "ADA", "555-0199", "987-65"):
        assert raw not in text
    assert set(out) == {"name", "phone", "ssn"}


def test_unknown_token_stops_before_the_tool_runs() -> None:
    ran: list[str] = []

    def save(name: str) -> str:
        ran.append(name)
        return name

    wrapped = openadapt.wrap(save, signing_key=False, pre_egress_boundary=_boundary())
    with pytest.raises(pre_egress.UnknownTokenError):
        wrapped("[PT_77]")
    assert ran == []


def test_async_tool_is_bounded_too() -> None:
    async def save(name: str) -> str:
        return f"saved {name}"

    wrapped = openadapt.wrap(save, signing_key=False, pre_egress_boundary=_boundary())
    assert asyncio.run(wrapped("[PT_01]")) == "saved [PT_01]"
    assert wrapped.capabilities().pre_egress_boundary == "tokenized"


def test_return_receipt_keeps_the_envelope_and_tokenizes_the_value() -> None:
    def save(name: str) -> str:
        return name

    wrapped = openadapt.wrap(
        save,
        signing_key=False,
        return_receipt=True,
        pre_egress_boundary=_boundary(),
    )
    result = wrapped("[PT_01]")
    assert result.value == "[PT_01]"
    assert result.receipt is not None


def test_act_agent_sees_tokens_and_capabilities_say_so() -> None:
    agent = _ActAgent()
    transducer = openadapt.wrap(agent, pre_egress_boundary=_boundary())
    caps = transducer.capabilities()
    assert caps.dispatch_path == "transducer"
    assert caps.pre_egress_boundary == "tokenized"

    # The object the runtime calls is the bounded agent, not the agent itself.
    assert transducer.__wrapped__ is not agent
    assert type(transducer.__wrapped__).__name__ == "_BoundedActAgent"
    bounded = transducer.pre_egress_boundary.wrap_act_agent(agent)
    action = bounded.act({"screen": "Chart: Ada Lovelace (448812)"}, "Open MRN-448812")
    assert "Ada" not in repr(agent.seen) and "448812" not in repr(agent.seen)
    assert action == {"type": "type", "text": "Ada Lovelace"}

    plain = openadapt.wrap(_ActAgent()).capabilities()
    assert "pre_egress_boundary" not in plain.to_dict()


def test_run_step_agents_and_auto_compile_refuse_the_option() -> None:
    with pytest.raises(WrapOptionError, match="pre_egress_boundary"):
        openadapt.wrap(_RunAgent(), signing_key=False, pre_egress_boundary=_boundary())
    with pytest.raises(WrapOptionError, match="pre_egress_boundary"):
        openadapt.wrap(
            _ActAgent(), auto_compile="workflow", pre_egress_boundary=_boundary()
        )


def test_an_object_that_is_not_a_boundary_is_refused() -> None:
    def save(name: str) -> str:
        return name

    with pytest.raises(WrapOptionError, match="pre_egress_boundary"):
        openadapt.wrap(save, signing_key=False, pre_egress_boundary=object())

    class Mislabeled:
        def describe(self) -> str:
            return "everything is fine"

        def wrap_tool(self, tool: Any) -> Any:
            return tool

        def wrap_act_agent(self, agent: Any) -> Any:
            return agent

    with pytest.raises(WrapOptionError, match="describe"):
        openadapt.wrap(save, signing_key=False, pre_egress_boundary=Mislabeled())
