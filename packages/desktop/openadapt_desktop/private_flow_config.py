"""Private staging for PHI-capable Flow deployment configuration.

Desktop target selectors (window owner/title/readiness text and endpoints) can
contain PHI or customer-identifying data.  Flow accepts the same values through
its deployment config, so Desktop merges direct target overrides over the
operator's YAML/JSON config and gives Flow only a private file path. POSIX uses
mode 0600; Windows uses its current-user profile/run-directory ACL boundary.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from openadapt_desktop.runtime_capabilities import requested_settings
from openadapt_desktop.targets import ExecutionTarget

_PHI_CAPABLE_BACKEND_KEYS = {
    "url",
    "browser_cdp_endpoint",
    "browser_page_url",
    "agent_url",
    "macos_app",
    "macos_window_title",
    "linux_app",
    "linux_window_title",
    "rdp_host",
    "rdp_window",
    "rdp_window_title",
    "rdp_readiness_text",
    "session_id",
}

_BACKEND_FIELDS_BY_KIND: dict[str, set[str]] = {
    "web": {"url", "headed", "browser_cdp_endpoint", "browser_page_url"},
    "windows": {"agent_url", "agent_token", "agent_tls_pin", "human_yield", "pause_on_call"},
    "macos": {"macos_app", "macos_window_title", "human_yield", "pause_on_call"},
    "linux": {
        "linux_app",
        "linux_window_title",
        "linux_allow_physical_input",
        "human_yield",
        "pause_on_call",
    },
    "rdp": {
        "rdp_host",
        "rdp_username",
        "rdp_password",
        "rdp_domain",
        "rdp_port",
        "rdp_max_frame_age_s",
        "rdp_readiness_text",
        "rdp_readiness_min_ratio",
        "rdp_window",
        "rdp_window_title",
        "rdp_preset",
        "session_id",
        "human_yield",
        "pause_on_call",
    },
    "citrix": {
        "rdp_max_frame_age_s",
        "rdp_readiness_text",
        "rdp_readiness_min_ratio",
        "rdp_window",
        "rdp_window_title",
        "rdp_preset",
        "session_id",
        "human_yield",
        "pause_on_call",
    },
}
_ALL_BACKEND_FIELDS = set().union(*_BACKEND_FIELDS_BY_KIND.values())
_RDP_NETWORK_FIELDS = {
    "rdp_host",
    "rdp_username",
    "rdp_password",
    "rdp_domain",
    "rdp_port",
}
_RDP_WINDOW_FIELDS = {"rdp_window", "rdp_window_title"}


class PrivateFlowConfigError(ValueError):
    """Raised before execution when a deployment config cannot be staged."""


@dataclass(frozen=True)
class PreparedPrivateYaml:
    """One immutable serialization and its same-snapshot log redactions.

    ``remote_decisions`` is read from the SAME snapshot as ``payload``, not by
    re-opening the operator's file. Deciding "does this deployment answer halts
    on a phone?" from a second read would reintroduce exactly the TOCTOU gap
    this class exists to close: Flow could be launched with the outbound lane on
    while executing a config that never enabled it.
    """

    payload: str
    redactions: tuple[str, ...]
    remote_decisions: bool = False
    remote_decision_runner_id: str | None = None
    #: The staged config asks Flow to run in the person's signed-in browser,
    #: whether the address came from the Desktop target or from the
    #: operator's own config file. Read from the same snapshot as ``payload``.
    attached_browser: bool = False
    #: Settings the merged config turns on that an older Flow would ignore
    #: (``runtime_capabilities.GUARDED_SETTINGS``), from the same snapshot.
    guarded_settings: tuple[str, ...] = ()


def _attached_browser(deployment: Mapping[str, Any]) -> bool:
    """Whether a merged config names a signed-in browser for a web run.

    Flow releases without attached runs ignore these keys and launch a new,
    signed-out browser, so Desktop must know about them no matter which file
    supplied them.
    """

    backend = deployment.get("backend")
    if not isinstance(backend, Mapping):
        return False
    kind = backend.get("kind")
    if kind is not None and str(kind).strip().lower() != "web":
        return False
    return any(
        backend.get(key) is not None and str(backend.get(key)).strip() != ""
        for key in ("browser_cdp_endpoint", "browser_page_url")
    )


def _guarded_settings(deployment: Mapping[str, Any]) -> tuple[str, ...]:
    backend = deployment.get("backend")
    return requested_settings(backend) if isinstance(backend, Mapping) else ()


def _load_mapping(source: Path | None) -> dict[str, Any]:
    if source is None:
        return {}
    try:
        loaded = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise PrivateFlowConfigError(
            "Selected deployment config could not be read as YAML or JSON"
        ) from exc
    if not isinstance(loaded, Mapping):
        raise PrivateFlowConfigError("Selected deployment config must contain an object")
    return dict(loaded)


def _merged_config(
    source: Path | None,
    target: ExecutionTarget | None,
) -> dict[str, Any]:
    deployment = _load_mapping(source)
    if target is None:
        return deployment

    existing_backend = deployment.get("backend") or {}
    if not isinstance(existing_backend, Mapping):
        raise PrivateFlowConfigError("Selected deployment config backend must contain an object")

    # A direct Desktop selection is authoritative. Retain advanced settings
    # only for that selected substrate and discard stale fields from every
    # other backend before applying the direct target. This prevents a prior
    # RDP/network value (or native selector) from silently selecting the wrong
    # transport after the operator switches targets.
    allowed = _BACKEND_FIELDS_BY_KIND[target.backend]
    backend = {
        key: value
        for key, value in dict(existing_backend).items()
        if key not in _ALL_BACKEND_FIELDS or key in allowed
    }
    backend.update(target.deployment_overrides())

    if target.backend == "rdp":
        explicit = target.model_fields_set
        selected_network = "rdp_host" in explicit
        selected_window = "rdp_window" in explicit or "rdp_preset" in explicit
        if selected_network and selected_window:
            raise PrivateFlowConfigError(
                "Selected RDP target declares both network-host and local-window "
                "transports; choose exactly one"
            )
        if selected_network:
            for key in _RDP_WINDOW_FIELDS:
                backend.pop(key, None)
            backend.pop("rdp_preset", None)
        elif selected_window:
            for key in _RDP_NETWORK_FIELDS:
                backend.pop(key, None)
        elif backend.get("rdp_host") and (
            backend.get("rdp_window")
            or backend.get("rdp_window_title")
            or backend.get("rdp_preset")
        ):
            raise PrivateFlowConfigError(
                "Selected RDP deployment contains both network-host and local-window "
                "transports; choose exactly one"
            )
        if (
            not backend.get("rdp_host")
            and not backend.get("rdp_window")
            and not backend.get("rdp_preset")
        ):
            raise PrivateFlowConfigError(
                "Selected RDP deployment requires a network host or local client window"
            )
    elif target.backend == "citrix":
        for key in _RDP_NETWORK_FIELDS:
            backend.pop(key, None)

    deployment["backend"] = backend
    return deployment


def _redactions_for_mapping(
    deployment: Mapping[str, Any],
    *,
    extra_sensitive_keys: set[str] | None = None,
) -> tuple[str, ...]:
    """Collect exact sensitive strings from one already-parsed mapping."""

    values: set[str] = set()
    extra = extra_sensitive_keys or set()

    def collect(value: object, key: str = "") -> None:
        normalized = key.lower()
        sensitive = (
            normalized in _PHI_CAPABLE_BACKEND_KEYS
            or normalized in extra
            or "password" in normalized
            or "token" in normalized
            or "secret" in normalized
        )
        if sensitive and isinstance(value, str) and value:
            values.add(value)
        if isinstance(value, Mapping):
            for child_key, child_value in value.items():
                collect(child_value, str(child_key))
        elif isinstance(value, list):
            for child in value:
                collect(child, key)

    collect(deployment)
    return tuple(sorted(values, key=len, reverse=True))


def prepare_flow_config(
    source: Path | None,
    target: ExecutionTarget | None,
    *,
    approver_root: str | None = None,
    approver_head: tuple[int, str] | None = None,
) -> PreparedPrivateYaml | None:
    """Parse, merge, serialize, and derive redactions from one snapshot.

    Reading the operator file twice creates a TOCTOU gap where Flow could
    receive values different from those selected for redaction. The prepared
    object contains only an immutable serialization and redaction tuple, so
    staging never reopens the source file.
    """

    if source is None and target is None:
        return None
    deployment = _merged_config(source, target)
    approvers = deployment.get("approvers")
    if approvers is not None and not isinstance(approvers, Mapping):
        raise PrivateFlowConfigError("The deployment config's approvers section is invalid.")
    if not approver_root:
        # Without this Mac's Keychain pin there is no trusted root. The base
        # config is a file the agent's user can write, so none of its
        # approvers section reaches Flow (a section without a root is also
        # unreadable to Flow, which would refuse the whole run). Flow runs
        # normally and refuses only a person's answer (approver_root_unpinned).
        deployment.pop("approvers", None)
    if approver_root:
        # A governed run takes its approver pin only from its deployment
        # config: write this Mac's pin into the snapshot Flow receives.
        existing = (approvers or {}).get("root_public_key")
        if existing and str(existing).strip().lower() != approver_root:
            raise PrivateFlowConfigError(
                "The deployment config pins another approver root than this Mac. Nothing was run."
            )
        section = {**dict(approvers or {}), "root_public_key": approver_root}
        if approver_head is not None:
            # The roster head this Mac's Keychain recorded: Flow refuses a
            # roster that doesn't extend it.
            section["head"] = [int(approver_head[0]), str(approver_head[1])]
        deployment["approvers"] = section
    remote_decisions, remote_decision_runner_id = _remote_decision_settings(deployment)
    return PreparedPrivateYaml(
        payload=yaml.safe_dump(deployment, sort_keys=False),
        redactions=_redactions_for_mapping(deployment),
        remote_decisions=remote_decisions,
        remote_decision_runner_id=remote_decision_runner_id,
        attached_browser=_attached_browser(deployment),
        guarded_settings=_guarded_settings(deployment),
    )


def _remote_decisions_enabled(deployment: Mapping[str, Any]) -> bool:
    """Whether this deployment answers halts through the hosted lane.

    Strictly ``True``: a truthy string, a 1, or a missing section all mean "no".
    Turning on an outbound lane that carries decision context is not a default
    and is not inferred.
    """

    return _remote_decision_settings(deployment)[0]


def _remote_decision_settings(
    deployment: Mapping[str, Any],
) -> tuple[bool, str | None]:
    """Return the remote-decision switch and runner from one config snapshot."""

    human_decisions = deployment.get("human_decisions")
    if not isinstance(human_decisions, Mapping):
        return False, None
    remote = human_decisions.get("remote")
    if not isinstance(remote, Mapping):
        return False, None
    runner_id = remote.get("runner_id")
    normalized_runner_id = (
        runner_id.strip() if isinstance(runner_id, str) and runner_id.strip() else None
    )
    return remote.get("enabled") is True, normalized_runner_id


def prepare_flow_record_request(
    *,
    target: ExecutionTarget,
    out_dir: Path,
    task: str,
    stop_path: Path,
    ready_path: Path,
) -> PreparedPrivateYaml:
    """Prepare the private input consumed by the canonical Flow record helper."""

    request = {
        "target": target.model_dump(
            mode="json",
            exclude_none=True,
            exclude_unset=True,
        ),
        "out_dir": str(out_dir),
        "task": task,
        "stop_path": str(stop_path),
        "ready_path": str(ready_path),
    }
    return PreparedPrivateYaml(
        payload=yaml.safe_dump(request, sort_keys=False),
        redactions=_redactions_for_mapping(
            request,
            extra_sensitive_keys={"task"},
        ),
    )


def flow_log_redactions(
    source: Path | None,
    target: ExecutionTarget | None,
) -> tuple[str, ...]:
    """Compatibility helper derived from a single prepared snapshot."""

    prepared = prepare_flow_config(source, target)
    return prepared.redactions if prepared is not None else ()


def redact_flow_log(text: str, redactions: tuple[str, ...]) -> str:
    """Replace exact sensitive values while preserving structural diagnostics."""

    for value in redactions:
        text = text.replace(value, "[REDACTED]")
    return text


@contextmanager
def stage_private_yaml(
    directory: Path,
    *,
    prepared: PreparedPrivateYaml,
    prefix: str = ".deployment-",
) -> Iterator[Path]:
    """Stage one prepared serialization privately without rereading a source."""

    with stage_private_text(
        directory,
        payload=prepared.payload,
        prefix=prefix,
        suffix=".yaml",
    ) as path:
        yield path


@contextmanager
def stage_private_text(
    directory: Path,
    *,
    payload: str,
    prefix: str,
    suffix: str,
) -> Iterator[Path]:
    """Write one owner-only file for the length of a Flow call, then remove it.

    Values in the file (selectors, run inputs) never enter a process argument
    list; Flow receives only the file path.
    """

    directory.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=suffix,
        dir=directory,
        text=True,
    )
    path = Path(raw_path)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):  # pragma: no cover - Windows fallback
            os.chmod(path, 0o600)
        # No newline translation: the bytes on disk are exactly
        # payload.encode("utf-8"), so the digest Desktop passes matches.
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        yield path
    finally:
        if fd >= 0:
            os.close(fd)
        path.unlink(missing_ok=True)


@contextmanager
def private_flow_config(
    directory: Path,
    *,
    source: Path | None = None,
    target: ExecutionTarget | None = None,
) -> Iterator[Path | None]:
    """Yield one short-lived staged snapshot, then remove it."""

    prepared = prepare_flow_config(source, target)
    if prepared is None:
        yield None
        return
    with stage_private_yaml(directory, prepared=prepared) as path:
        yield path
