"""One capability contract for every model that can drive a computer.

Models differ in what they see, who carries out their actions and where the
data goes. What OpenAdapt can promise about a run depends on those facts, not
on the vendor's name, so each provider is described by one
:class:`ExecutorCapabilities` record and every rule here reads the record:

* ``sees_pixels``: the model is sent screen images (not only text).
* ``controls_input``: the model's output becomes mouse and keyboard input.
* ``supports_action_interception``: each action passes through this process
  before it reaches the application, so a commit gate can hold or refuse it.
* ``allows_masked_feed``: this process builds what the model sees, so a
  pre-egress boundary can mask it first.
* ``local_only``: the model runs on this computer; nothing leaves it.
* ``live_sensitive_allowed``: the provider may be used on live regulated
  data. False means synthetic rehearsal only.

:func:`enforce_data_policy` is the guard. Data is treated as live unless the
caller says it is a synthetic rehearsal, and a provider whose record says
``live_sensitive_allowed=False`` is refused on live data
(:class:`LiveSensitivePolicyError`; :class:`SkydiveLivePolicyError` for the
provider-driven operator, which this process can neither intercept nor mask).

:class:`ClientActionLoop` is the adapter shape for providers whose loop the
client mediates (``openai_cua``, ``gemini_cua``, ``local_vlm``): the model
proposes one action, this process masks, intercepts and executes it. The
provider call itself is a callable the caller supplies; no provider wire
format lives here, and nothing in this module makes a network request.
"""

from __future__ import annotations

import ipaddress
from dataclasses import asdict, dataclass
from typing import Any, Callable, Literal, Mapping, Optional
from urllib.parse import urlsplit

__all__ = [
    "PROVIDER_NAMES",
    "ClientActionLoop",
    "ExecutorCapabilities",
    "LiveSensitivePolicyError",
    "LocalOnlyViolation",
    "ProviderDescriptor",
    "RehearsalOnlyExecutor",
    "SkydiveLivePolicyError",
    "build_executor",
    "enforce_data_policy",
    "executor_capabilities",
    "provider_descriptor",
    "provider_descriptors",
    "register_provider",
]

DataScope = Literal["live_sensitive", "synthetic_rehearsal"]
LoopKind = Literal["framework_tool_loop", "client_action_loop", "provider_driven_loop"]


@dataclass(frozen=True)
class ExecutorCapabilities:
    """What one computer-use provider can see and do, and what can be put
    between it and the application."""

    provider: str
    sees_pixels: bool
    controls_input: bool
    supports_action_interception: bool
    allows_masked_feed: bool
    local_only: bool
    live_sensitive_allowed: bool

    def __post_init__(self) -> None:
        if not self.provider or not self.provider.strip():
            raise ValueError("an executor names its provider")
        if self.live_sensitive_allowed and not self.local_only:
            # Live data may go to a remote model only through a feed this
            # process builds and an action path it controls.
            if not (self.allows_masked_feed and self.supports_action_interception):
                raise ValueError(
                    "a remote provider is allowed on live sensitive data only if "
                    "its feed can be masked and its actions intercepted"
                )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LiveSensitivePolicyError(RuntimeError):
    """A provider was asked to run on live sensitive data it may not see."""

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(
            f"{provider} is refused on live sensitive data: {reason}. "
            "Run it only as an explicit synthetic rehearsal "
            "(synthetic_rehearsal=True with data_scope='synthetic_rehearsal')."
        )
        self.provider = provider
        self.reason = reason


class SkydiveLivePolicyError(LiveSensitivePolicyError):
    """The provider-driven operator was pointed at live or regulated data."""


class LocalOnlyViolation(ValueError):
    """A local-only provider was given an endpoint that is not on this computer."""


@dataclass(frozen=True)
class ProviderDescriptor:
    """One provider: its capability record and how its loop is run."""

    capabilities: ExecutorCapabilities
    loop: LoopKind
    summary: str
    #: ``build_agent`` for the adapters in :mod:`.providers`; ``build_executor``
    #: for a loop run here with a client the caller supplies.
    built_by: Literal["build_agent", "build_executor"]
    #: Raised when the provider is refused on live data.
    live_refusal: type[LiveSensitivePolicyError] = LiveSensitivePolicyError

    @property
    def provider(self) -> str:
        return self.capabilities.provider


def _caps(provider: str, **flags: bool) -> ExecutorCapabilities:
    return ExecutorCapabilities(provider=provider, **flags)


_BUILT_IN: tuple[ProviderDescriptor, ...] = (
    ProviderDescriptor(
        capabilities=_caps(
            "claude",
            sees_pixels=True,
            controls_input=True,
            supports_action_interception=True,
            allows_masked_feed=True,
            local_only=False,
            live_sensitive_allowed=True,
        ),
        loop="client_action_loop",
        summary="Claude computer use through compile-agent's loop: this process "
        "sends each screenshot and carries out each action.",
        built_by="build_agent",
    ),
    ProviderDescriptor(
        capabilities=_caps(
            "openai",
            sees_pixels=False,
            controls_input=True,
            supports_action_interception=True,
            allows_masked_feed=True,
            local_only=False,
            live_sensitive_allowed=True,
        ),
        loop="framework_tool_loop",
        summary="OpenAI Agents SDK calling OpenAdapt's browser tools: the model "
        "reads a text observation and each tool call runs in this process.",
        built_by="build_agent",
    ),
    ProviderDescriptor(
        capabilities=_caps(
            "openai_cua",
            sees_pixels=True,
            controls_input=True,
            supports_action_interception=True,
            allows_masked_feed=True,
            local_only=False,
            live_sensitive_allowed=True,
        ),
        loop="client_action_loop",
        summary="OpenAI Responses computer-use loop: the model proposes one "
        "action per turn and this process executes it and returns the screen.",
        built_by="build_executor",
    ),
    ProviderDescriptor(
        capabilities=_caps(
            "gemini_cua",
            sees_pixels=True,
            controls_input=True,
            supports_action_interception=True,
            allows_masked_feed=True,
            local_only=False,
            live_sensitive_allowed=True,
        ),
        loop="client_action_loop",
        summary="Gemini computer-use loop: the model proposes one action per "
        "turn and this process executes it and returns the screen.",
        built_by="build_executor",
    ),
    ProviderDescriptor(
        capabilities=_caps(
            "local_vlm",
            sees_pixels=True,
            controls_input=True,
            supports_action_interception=True,
            allows_masked_feed=True,
            local_only=True,
            live_sensitive_allowed=True,
        ),
        loop="client_action_loop",
        summary="A vision model behind an OpenAI-compatible endpoint on this "
        "computer: nothing leaves it.",
        built_by="build_executor",
    ),
    ProviderDescriptor(
        capabilities=_caps(
            "openai_skydive",
            sees_pixels=True,
            controls_input=True,
            supports_action_interception=False,
            allows_masked_feed=False,
            local_only=False,
            live_sensitive_allowed=False,
        ),
        loop="provider_driven_loop",
        summary="A provider-driven operator: it watches the screen and sends "
        "input itself, so this process can neither mask what it sees nor hold "
        "what it does. Synthetic rehearsal only.",
        built_by="build_executor",
        live_refusal=SkydiveLivePolicyError,
    ),
)

_REGISTRY: dict[str, ProviderDescriptor] = {d.provider: d for d in _BUILT_IN}
#: The six providers this contract ships with.
PROVIDER_NAMES: tuple[str, ...] = tuple(_REGISTRY)


def register_provider(descriptor: ProviderDescriptor) -> ProviderDescriptor:
    """Add a provider. A built-in provider's record can't be replaced."""
    if descriptor.provider in PROVIDER_NAMES:
        raise ValueError(f"{descriptor.provider!r} is a built-in provider")
    _REGISTRY[descriptor.provider] = descriptor
    return descriptor


def provider_descriptor(provider: str) -> ProviderDescriptor:
    try:
        return _REGISTRY[provider]
    except KeyError:
        raise ValueError(f"unsupported provider: {provider!r}") from None


def provider_descriptors() -> Mapping[str, ProviderDescriptor]:
    """Every known provider, built-in first."""
    return dict(_REGISTRY)


def executor_capabilities(provider: str) -> ExecutorCapabilities:
    """The capability record for *provider*."""
    return provider_descriptor(provider).capabilities


def _descriptor_for(target: Any) -> ProviderDescriptor:
    if isinstance(target, ProviderDescriptor):
        return target
    if isinstance(target, ExecutorCapabilities):
        known = _REGISTRY.get(target.provider)
        if known is not None and known.capabilities == target:
            return known
        return ProviderDescriptor(
            capabilities=target,
            loop="provider_driven_loop",
            summary="",
            built_by="build_executor",
        )
    return provider_descriptor(str(target))


def enforce_data_policy(
    target: Any,
    *,
    data_scope: DataScope = "live_sensitive",
    synthetic_rehearsal: bool = False,
    masked_feed_required: bool = False,
    action_interception_required: bool = False,
) -> ExecutorCapabilities:
    """Refuse a provider the data may not go to. Returns its capabilities.

    *target* is a provider name, a descriptor or a capability record. Data is
    live unless **both** ``data_scope="synthetic_rehearsal"`` and
    ``synthetic_rehearsal=True`` are given: one without the other is a
    contradiction and is treated as live. On live data a provider with
    ``live_sensitive_allowed=False`` raises its ``live_refusal`` error.
    ``masked_feed_required`` and ``action_interception_required`` refuse a
    provider that can't supply what the caller is relying on, on any data.
    """
    descriptor = _descriptor_for(target)
    caps = descriptor.capabilities
    if data_scope not in ("live_sensitive", "synthetic_rehearsal"):
        raise ValueError("data_scope is 'live_sensitive' or 'synthetic_rehearsal'")
    rehearsal = data_scope == "synthetic_rehearsal" and synthetic_rehearsal is True
    if not rehearsal and not caps.live_sensitive_allowed:
        reasons = []
        if not caps.supports_action_interception:
            reasons.append("its actions can't be intercepted")
        if not caps.allows_masked_feed:
            reasons.append("what it sees can't be masked")
        raise descriptor.live_refusal(
            caps.provider, " and ".join(reasons) or "it is not approved for live data"
        )
    if masked_feed_required and not caps.allows_masked_feed:
        raise ValueError(f"{caps.provider} can't be given a masked feed")
    if action_interception_required and not caps.supports_action_interception:
        raise ValueError(f"{caps.provider}'s actions can't be intercepted")
    return caps


def _is_loopback(endpoint: str) -> bool:
    host = urlsplit(endpoint).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ClientActionLoop:
    """A model-proposes, client-executes loop with the guards in the middle.

    ``propose(observation, history)`` is the provider call, supplied by the
    caller: it returns the next action, or None when the model is done.
    ``execute(action)`` carries the action out here and returns the next
    observation. Between them, in order:

    1. the observation goes through ``pre_egress_boundary.outbound`` (masked
       and leak-checked) before ``propose`` sees it, when a boundary is given;
    2. the proposed action goes through ``intercept(action)``, which may
       return it, change it, or raise to refuse it (a commit gate);
    3. the action's tokens are restored for local input, then it is executed.

    The data policy is checked when the loop is built and again on every run.
    """

    def __init__(
        self,
        provider: str,
        *,
        propose: Callable[[Any, list[Any]], Any],
        execute: Callable[[Any], Any],
        intercept: Optional[Callable[[Any], Any]] = None,
        pre_egress_boundary: Any = None,
        max_turns: int,
        data_scope: DataScope = "live_sensitive",
        synthetic_rehearsal: bool = False,
        endpoint: Optional[str] = None,
    ) -> None:
        self.descriptor = provider_descriptor(provider)
        if self.descriptor.loop != "client_action_loop":
            raise ValueError(f"{provider} does not run a client-mediated action loop")
        if (
            isinstance(max_turns, bool)
            or not isinstance(max_turns, int)
            or max_turns < 1
        ):
            raise ValueError("max_turns must be a positive integer")
        caps = self.descriptor.capabilities
        if caps.local_only:
            if not endpoint or not _is_loopback(endpoint):
                raise LocalOnlyViolation(
                    f"{provider} is local-only: its endpoint must be on this computer"
                )
        self.endpoint = endpoint
        self._propose = propose
        self._execute = execute
        self._intercept = intercept
        self._boundary = pre_egress_boundary
        self.max_turns = max_turns
        self.data_scope: DataScope = data_scope
        self.synthetic_rehearsal = synthetic_rehearsal
        self._check_policy()

    def _check_policy(self) -> ExecutorCapabilities:
        return enforce_data_policy(
            self.descriptor,
            data_scope=self.data_scope,
            synthetic_rehearsal=self.synthetic_rehearsal,
            masked_feed_required=self._boundary is not None,
            action_interception_required=self._intercept is not None,
        )

    @property
    def capabilities(self) -> ExecutorCapabilities:
        return self.descriptor.capabilities

    def run(self, observation: Any) -> list[Any]:
        """Run until the model is done or ``max_turns``. Returns the actions
        that were executed, as the model proposed them (tokens, not values)."""
        self._check_policy()
        history: list[Any] = []
        for _turn in range(self.max_turns):
            feed = (
                self._boundary.outbound(observation)
                if self._boundary is not None
                else observation
            )
            action = self._propose(feed, list(history))
            if action is None:
                break
            if self._intercept is not None:
                action = self._intercept(action)
                if action is None:
                    break
            local = (
                self._boundary.local_input(action)
                if self._boundary is not None
                else action
            )
            observation = self._execute(local)
            history.append(action)
        return history


class RehearsalOnlyExecutor:
    """Runs a provider-driven operator, on synthetic rehearsal data only.

    ``start(task)`` is the caller's own call into the provider's operator.
    This process doesn't see or hold what the operator does, so the only
    guard it has is to refuse to start: every ``run`` checks the data policy
    first, and live data raises the provider's refusal error.
    """

    def __init__(
        self,
        provider: str,
        *,
        start: Callable[[Any], Any],
        data_scope: DataScope = "live_sensitive",
        synthetic_rehearsal: bool = False,
    ) -> None:
        self.descriptor = provider_descriptor(provider)
        if self.descriptor.loop != "provider_driven_loop":
            raise ValueError(f"{provider} is not a provider-driven operator")
        self._start = start
        self.data_scope: DataScope = data_scope
        self.synthetic_rehearsal = synthetic_rehearsal
        self._check_policy()

    def _check_policy(self) -> ExecutorCapabilities:
        return enforce_data_policy(
            self.descriptor,
            data_scope=self.data_scope,
            synthetic_rehearsal=self.synthetic_rehearsal,
        )

    @property
    def capabilities(self) -> ExecutorCapabilities:
        return self.descriptor.capabilities

    def run(self, task: Any, *, data_scope: Optional[DataScope] = None) -> Any:
        """Start the operator on *task*.

        ``data_scope`` says what this task's data is, when it differs from
        what the executor was built for. Live data is refused here, before
        the operator is started, whatever the executor was built with.
        """
        enforce_data_policy(
            self.descriptor,
            data_scope=data_scope or self.data_scope,
            synthetic_rehearsal=self.synthetic_rehearsal,
        )
        return self._start(task)


def build_executor(provider: str, **options: Any) -> Any:
    """Build the executor for a provider whose client the caller supplies.

    ``openai_cua``, ``gemini_cua`` and ``local_vlm`` give a
    :class:`ClientActionLoop` (``propose=``, ``execute=``, ``max_turns=``, and
    ``endpoint=`` for ``local_vlm``). ``openai_skydive`` gives a
    :class:`RehearsalOnlyExecutor` (``start=``) and raises
    :class:`SkydiveLivePolicyError` unless it is an explicit synthetic
    rehearsal. ``claude`` and ``openai`` are built by ``build_agent``.
    """
    descriptor = provider_descriptor(provider)
    if descriptor.built_by != "build_executor":
        raise ValueError(f"{provider} is built by build_agent, not build_executor")
    if descriptor.loop == "provider_driven_loop":
        return RehearsalOnlyExecutor(provider, **options)
    return ClientActionLoop(provider, **options)
