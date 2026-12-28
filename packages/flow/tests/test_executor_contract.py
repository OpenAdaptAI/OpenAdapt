"""The capability contract for computer-use providers and its live-data guard."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from openadapt_flow.integrations.agents import providers
from openadapt_flow.integrations.agents.executor_contract import (
    PROVIDER_NAMES,
    ClientActionLoop,
    ExecutorCapabilities,
    LiveSensitivePolicyError,
    LocalOnlyViolation,
    ProviderDescriptor,
    RehearsalOnlyExecutor,
    SkydiveLivePolicyError,
    build_executor,
    enforce_data_policy,
    executor_capabilities,
    provider_descriptor,
    provider_descriptors,
    register_provider,
)

FLAGS = (
    "sees_pixels",
    "controls_input",
    "supports_action_interception",
    "allows_masked_feed",
    "local_only",
    "live_sensitive_allowed",
)

#: provider -> (sees_pixels, controls_input, supports_action_interception,
#:              allows_masked_feed, local_only, live_sensitive_allowed)
EXPECTED = {
    "claude": (True, True, True, True, False, True),
    "openai": (False, True, True, True, False, True),
    "openai_cua": (True, True, True, True, False, True),
    "gemini_cua": (True, True, True, True, False, True),
    "local_vlm": (True, True, True, True, True, True),
    "openai_skydive": (True, True, False, False, False, False),
}


def test_exactly_the_six_providers_are_built_in() -> None:
    assert PROVIDER_NAMES == tuple(EXPECTED)
    assert set(provider_descriptors()) >= set(EXPECTED)


@pytest.mark.parametrize("provider", list(EXPECTED))
def test_capability_contract(provider: str) -> None:
    caps = executor_capabilities(provider)
    assert isinstance(caps, ExecutorCapabilities)
    assert dataclasses.is_dataclass(caps)
    assert [f.name for f in dataclasses.fields(caps)] == ["provider", *FLAGS]
    assert caps.provider == provider
    assert tuple(getattr(caps, flag) for flag in FLAGS) == EXPECTED[provider]
    assert caps.to_dict() == {
        "provider": provider,
        **dict(zip(FLAGS, EXPECTED[provider])),
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        caps.live_sensitive_allowed = True  # type: ignore[misc]
    assert provider_descriptor(provider).summary


def test_loops_and_builders_per_provider() -> None:
    loops = {name: provider_descriptor(name).loop for name in EXPECTED}
    assert loops == {
        "claude": "client_action_loop",
        "openai": "framework_tool_loop",
        "openai_cua": "client_action_loop",
        "gemini_cua": "client_action_loop",
        "local_vlm": "client_action_loop",
        "openai_skydive": "provider_driven_loop",
    }
    built_by = {name: provider_descriptor(name).built_by for name in EXPECTED}
    assert built_by == {
        "claude": "build_agent",
        "openai": "build_agent",
        "openai_cua": "build_executor",
        "gemini_cua": "build_executor",
        "local_vlm": "build_executor",
        "openai_skydive": "build_executor",
    }
    # Only the local model keeps data on this computer.
    assert [n for n in EXPECTED if executor_capabilities(n).local_only] == ["local_vlm"]
    # Only the provider-driven operator escapes interception and masking.
    assert [
        n for n in EXPECTED if not executor_capabilities(n).supports_action_interception
    ] == ["openai_skydive"]


def test_a_remote_provider_cannot_be_declared_live_without_both_guards() -> None:
    base = dict(
        provider="x",
        sees_pixels=True,
        controls_input=True,
        supports_action_interception=True,
        allows_masked_feed=True,
        local_only=False,
        live_sensitive_allowed=True,
    )
    ExecutorCapabilities(**base)
    for missing in ("supports_action_interception", "allows_masked_feed"):
        with pytest.raises(ValueError):
            ExecutorCapabilities(**{**base, missing: False})
    # A local model may be live without them: nothing leaves the computer.
    ExecutorCapabilities(**{**base, "local_only": True, "allows_masked_feed": False})
    with pytest.raises(ValueError):
        ExecutorCapabilities(**{**base, "provider": " "})


def test_unknown_provider_is_refused() -> None:
    for call in (executor_capabilities, provider_descriptor, enforce_data_policy):
        with pytest.raises(ValueError, match="unsupported provider"):
            call("made_up")


# -- the live-data guard -------------------------------------------------------


@pytest.mark.parametrize("provider", [p for p in EXPECTED if p != "openai_skydive"])
def test_live_capable_providers_pass_the_guard(provider: str) -> None:
    assert enforce_data_policy(provider) is executor_capabilities(provider)
    assert enforce_data_policy(provider, data_scope="live_sensitive")
    assert enforce_data_policy(
        provider, masked_feed_required=True, action_interception_required=True
    )


def test_skydive_is_refused_on_live_data_by_default() -> None:
    with pytest.raises(SkydiveLivePolicyError) as caught:
        enforce_data_policy("openai_skydive")
    error = caught.value
    assert isinstance(error, LiveSensitivePolicyError)
    assert error.provider == "openai_skydive"
    assert "can't be intercepted" in error.reason
    assert "can't be masked" in error.reason
    assert "synthetic rehearsal" in str(error)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"data_scope": "live_sensitive"},
        {"data_scope": "live_sensitive", "synthetic_rehearsal": True},
        {"data_scope": "synthetic_rehearsal"},
        {"data_scope": "synthetic_rehearsal", "synthetic_rehearsal": False},
        {"data_scope": "synthetic_rehearsal", "synthetic_rehearsal": 1},
        {"data_scope": "synthetic_rehearsal", "synthetic_rehearsal": "yes"},
        {"synthetic_rehearsal": True},
    ],
)
def test_skydive_needs_both_the_scope_and_the_explicit_flag(options) -> None:
    with pytest.raises(SkydiveLivePolicyError):
        enforce_data_policy("openai_skydive", **options)


def test_skydive_runs_only_as_an_explicit_synthetic_rehearsal() -> None:
    caps = enforce_data_policy(
        "openai_skydive", data_scope="synthetic_rehearsal", synthetic_rehearsal=True
    )
    assert caps.live_sensitive_allowed is False
    # Even in rehearsal it can't supply guards it doesn't have.
    for need in ("masked_feed_required", "action_interception_required"):
        with pytest.raises(ValueError):
            enforce_data_policy(
                "openai_skydive",
                data_scope="synthetic_rehearsal",
                synthetic_rehearsal=True,
                **{need: True},
            )
    with pytest.raises(ValueError, match="data_scope"):
        enforce_data_policy("openai_skydive", data_scope="demo")  # type: ignore[arg-type]


def test_the_guard_reads_the_capability_not_the_provider_name() -> None:
    # A plug-in provider with the same limits is refused the same way.
    plugin = register_provider(
        ProviderDescriptor(
            capabilities=ExecutorCapabilities(
                provider="plugin_operator_for_test",
                sees_pixels=True,
                controls_input=True,
                supports_action_interception=False,
                allows_masked_feed=False,
                local_only=False,
                live_sensitive_allowed=False,
            ),
            loop="provider_driven_loop",
            summary="a test operator",
            built_by="build_executor",
        )
    )
    with pytest.raises(LiveSensitivePolicyError) as caught:
        enforce_data_policy("plugin_operator_for_test")
    assert not isinstance(caught.value, SkydiveLivePolicyError)
    with pytest.raises(LiveSensitivePolicyError):
        enforce_data_policy(plugin.capabilities)
    # A bare capability record that copies a built-in name but not its
    # limits is judged on its own flags, and a stricter copy is refused.
    stricter = dataclasses.replace(
        executor_capabilities("local_vlm"), live_sensitive_allowed=False
    )
    with pytest.raises(LiveSensitivePolicyError):
        enforce_data_policy(stricter)
    with pytest.raises(ValueError, match="built-in"):
        register_provider(provider_descriptor("openai_skydive"))


def test_skydive_executor_refuses_live_data_at_build_and_at_every_run() -> None:
    started: list[Any] = []

    with pytest.raises(SkydiveLivePolicyError):
        build_executor("openai_skydive", start=started.append)
    with pytest.raises(SkydiveLivePolicyError):
        build_executor("openai_skydive", start=started.append, synthetic_rehearsal=True)
    with pytest.raises(SkydiveLivePolicyError):
        build_executor(
            "openai_skydive", start=started.append, data_scope="synthetic_rehearsal"
        )
    assert started == []

    rehearsal = build_executor(
        "openai_skydive",
        start=lambda task: started.append(task) or "rehearsed",
        data_scope="synthetic_rehearsal",
        synthetic_rehearsal=True,
    )
    assert isinstance(rehearsal, RehearsalOnlyExecutor)
    assert rehearsal.capabilities == executor_capabilities("openai_skydive")
    assert rehearsal.run("fill the synthetic form") == "rehearsed"

    # The same executor, told this task's data is live, refuses to start.
    with pytest.raises(SkydiveLivePolicyError):
        rehearsal.run("fill the real form", data_scope="live_sensitive")
    # Changing the flag after it was built doesn't help live data through.
    rehearsal.data_scope = "live_sensitive"
    with pytest.raises(SkydiveLivePolicyError):
        rehearsal.run("fill the real form")
    assert started == ["fill the synthetic form"]

    with pytest.raises(ValueError):
        RehearsalOnlyExecutor("openai_cua", start=started.append)


# -- the client-mediated loop --------------------------------------------------


class _Script:
    """A scripted model: proposes the listed actions, then stops."""

    def __init__(self, actions: list[Any]) -> None:
        self.actions = list(actions)
        self.feeds: list[Any] = []

    def __call__(self, feed: Any, history: list[Any]) -> Any:
        self.feeds.append(feed)
        return self.actions[len(history)] if len(history) < len(self.actions) else None


@pytest.mark.parametrize("provider", ["openai_cua", "gemini_cua"])
def test_client_action_loop_runs_each_action_through_this_process(provider) -> None:
    model = _Script([{"type": "click", "x": 1}, {"type": "type", "text": "hello"}])
    executed: list[Any] = []

    loop = build_executor(
        provider,
        propose=model,
        execute=lambda action: executed.append(action) or f"screen {len(executed)}",
        max_turns=5,
    )
    assert isinstance(loop, ClientActionLoop)
    assert loop.capabilities == executor_capabilities(provider)
    history = loop.run("screen 0")

    assert executed == [{"type": "click", "x": 1}, {"type": "type", "text": "hello"}]
    assert history == executed
    assert model.feeds == ["screen 0", "screen 1", "screen 2"]


def test_interceptor_can_hold_change_or_refuse_an_action() -> None:
    model = _Script([{"type": "click"}, {"type": "submit"}, {"type": "click"}])
    executed: list[Any] = []

    class Held(RuntimeError):
        pass

    def gate(action: dict) -> dict:
        if action["type"] == "submit":
            raise Held("submit needs approval")
        return {**action, "checked": True}

    loop = build_executor(
        "openai_cua",
        propose=model,
        execute=lambda action: executed.append(action) or "next",
        intercept=gate,
        max_turns=5,
    )
    with pytest.raises(Held):
        loop.run("start")
    # The click before the submit ran, changed by the gate; the submit never did.
    assert executed == [{"type": "click", "checked": True}]

    stopped: list[Any] = []
    quiet = build_executor(
        "gemini_cua",
        propose=_Script([{"type": "click"}]),
        execute=stopped.append,
        intercept=lambda action: None,
        max_turns=5,
    )
    assert quiet.run("start") == [] and stopped == []


def test_max_turns_bounds_the_loop() -> None:
    endless = lambda feed, history: {"type": "click"}  # noqa: E731
    executed: list[Any] = []
    loop = build_executor(
        "openai_cua",
        propose=endless,
        execute=lambda action: executed.append(action) or "next",
        max_turns=3,
    )
    assert len(loop.run("start")) == 3 and len(executed) == 3
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            build_executor(
                "openai_cua", propose=endless, execute=executed.append, max_turns=bad
            )


def test_masked_feed_and_local_rehydration_through_a_pre_egress_boundary() -> None:
    from openadapt_flow.runtime.pre_egress_boundary import (
        PreEgressBoundary,
        PreEgressTokenizer,
    )

    boundary = PreEgressBoundary(
        PreEgressTokenizer({"patient_name": "Ada Lovelace", "mrn": "MRN-448812"})
    )
    model = _Script([{"type": "type", "text": "[PT_01]"}])
    executed: list[Any] = []

    loop = build_executor(
        "openai_cua",
        propose=model,
        execute=lambda action: executed.append(action) or "Saved for Ada Lovelace",
        pre_egress_boundary=boundary,
        max_turns=3,
    )
    history = loop.run("Chart: Ada Lovelace (MRN-448812)")

    # The model only ever saw tokens.
    assert model.feeds == ["Chart: [PT_01] ([MRN_01])", "Saved for [PT_01]"]
    # The local application received the real value.
    assert executed == [{"type": "type", "text": "Ada Lovelace"}]
    # The returned history is what the model proposed: tokens.
    assert history == [{"type": "type", "text": "[PT_01]"}]


def test_local_vlm_must_be_on_this_computer() -> None:
    def build(endpoint: Any) -> Any:
        return build_executor(
            "local_vlm",
            propose=_Script([]),
            execute=lambda action: None,
            max_turns=1,
            endpoint=endpoint,
        )

    for local in (
        "http://127.0.0.1:8000/v1",
        "http://localhost:11434/v1",
        "http://[::1]:8080/v1",
        "http://127.8.9.10/v1",
    ):
        assert build(local).capabilities.local_only is True
    for remote in (
        None,
        "",
        "https://api.example.test/v1",
        "http://10.0.0.5:8000/v1",
        "http://192.168.1.20:8000/v1",
        "http://localhost.example.test/v1",
        "http://0.0.0.0:8000/v1",
        "not a url",
    ):
        with pytest.raises(LocalOnlyViolation):
            build(remote)


def test_builders_point_each_provider_at_the_right_factory() -> None:
    for provider in ("claude", "openai"):
        with pytest.raises(ValueError, match="build_agent"):
            build_executor(provider)
    for provider in ("openai_cua", "gemini_cua", "local_vlm", "openai_skydive"):
        with pytest.raises(ValueError, match="build_executor"):
            providers.build_agent(provider, max_turns=1, max_cost_usd=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported provider"):
        providers.build_agent("made_up", max_turns=1, max_cost_usd=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ClientActionLoop(
            "openai_skydive", propose=_Script([]), execute=print, max_turns=1
        )


def test_existing_adapters_carry_their_capability_record() -> None:
    assert providers.OpenAIBrowserAgent.executor_capabilities == (
        executor_capabilities("openai")
    )
    agent = providers.build_agent(
        "claude", max_turns=1, max_cost_usd=0.5, client=object()
    )
    assert agent.executor_capabilities == executor_capabilities("claude")
    # The names are importable from the providers module too.
    assert providers.ExecutorCapabilities is ExecutorCapabilities
    assert providers.SkydiveLivePolicyError is SkydiveLivePolicyError
    assert set(providers.__all__) >= {
        "ExecutorCapabilities",
        "SkydiveLivePolicyError",
        "build_executor",
        "enforce_data_policy",
        "executor_capabilities",
    }


def test_launcher_contract_exposes_the_same_records() -> None:
    wrap_contract = pytest.importorskip("openadapt.wrap_contract")
    for provider in EXPECTED:
        assert wrap_contract.executor_capabilities(provider) is (
            executor_capabilities(provider)
        )
    with pytest.raises(SkydiveLivePolicyError):
        wrap_contract.enforce_executor_data_policy("openai_skydive")
    assert wrap_contract.enforce_executor_data_policy(
        "openai_skydive", data_scope="synthetic_rehearsal", synthetic_rehearsal=True
    )
