"""Typed execution-target contract shared by Desktop and Flow deployment config.

``openadapt-flow`` owns backend construction.  Desktop collects the small set
of direct target overrides that Flow exposes, merges them over an optional
operator deployment config, and stages the result in a private mode-0600 file.
Window owners, titles, readiness selectors, and endpoints are PHI-capable and
must never be forwarded on the process command line or written to logs.

The model is deliberately closed and backend-specific: stale fields from a
previous UI selection are refused rather than being silently forwarded to the
wrong substrate.  Secret-bearing Flow fields such as ``agent_token`` and
``rdp_password`` are not part of this IPC schema at all.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

TargetBackend = Literal["web", "windows", "macos", "linux", "rdp", "citrix"]

_TARGET_FIELDS = {
    "url",
    "browser_cdp_endpoint",
    "browser_page_url",
    "agent_url",
    "macos_app",
    "macos_window_title",
    "linux_app",
    "linux_window_title",
    "linux_allow_physical_input",
    "rdp_host",
    "rdp_window",
    "rdp_window_title",
    "rdp_readiness_text",
    "rdp_preset",
    "session_id",
    "human_yield",
    "pause_on_call",
}

_FIELDS_BY_BACKEND: dict[str, set[str]] = {
    "web": {"url", "browser_cdp_endpoint", "browser_page_url"},
    "windows": {"agent_url", "human_yield", "pause_on_call"},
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
        "rdp_window",
        "rdp_window_title",
        "rdp_readiness_text",
        "rdp_preset",
        "session_id",
        "human_yield",
        "pause_on_call",
    },
    "citrix": {
        "rdp_window",
        "rdp_window_title",
        "rdp_readiness_text",
        "rdp_preset",
        "session_id",
        "human_yield",
        "pause_on_call",
    },
}

_WINDOW_REQUIRED = (
    "Choose the remote desktop window to record: enter its owner or its title. "
    "Without one, the recording would show your whole screen. Nothing was recorded."
)


class ExecutionTarget(BaseModel):
    """PHI-capable Flow backend selection received over Desktop's local IPC."""

    model_config = ConfigDict(extra="forbid")

    backend: TargetBackend = "web"
    url: str | None = None
    # The person's running, signed-in Chromium (loopback DevTools endpoint).
    # Runs attach to it and start from the screen it shows, so a task that was
    # recorded after sign-in starts signed in. Only the address is kept; the
    # session stays in that browser and no credential is stored.
    browser_cdp_endpoint: str | None = None
    browser_page_url: str | None = None
    agent_url: str | None = None
    macos_app: str | None = None
    macos_window_title: str | None = None
    linux_app: str | None = None
    linux_window_title: str | None = None
    linux_allow_physical_input: bool = False
    rdp_host: str | None = None
    rdp_window: str | None = None
    rdp_window_title: str | None = None
    rdp_readiness_text: str | None = None
    rdp_preset: str | None = None
    session_id: str | None = None
    human_yield: bool | None = None
    pause_on_call: bool | None = None

    @field_validator(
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
        "rdp_preset",
        "session_id",
        mode="before",
    )
    @classmethod
    def _strip_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("url")
    @classmethod
    def _validate_web_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("web target URL must be an HTTP(S) page URL")
        return value

    @field_validator("browser_page_url")
    @classmethod
    def _validate_browser_page_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("browser page URL must be an HTTP(S) page URL")
        return value

    @field_validator("browser_cdp_endpoint")
    @classmethod
    def _validate_browser_cdp_endpoint(cls, value: str | None) -> str | None:
        """Accept only an explicit loopback DevTools endpoint.

        A DevTools endpoint is a remote-control channel for every page in that
        browser. Flow refuses a non-loopback one too; refusing it here keeps a
        mistyped host from ever reaching the private config.
        """

        if value is None:
            return None
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("signed-in browser address is not a valid URL") from exc
        if parsed.scheme not in {"http", "https", "ws", "wss"}:
            raise ValueError("signed-in browser address must use http, https, ws, or wss")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError(
                "signed-in browser address must not contain credentials, a query, or a fragment"
            )
        host = (parsed.hostname or "").lower()
        loopback = host == "localhost"
        if not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False
        if not loopback:
            raise ValueError("signed-in browser address must be on this computer (loopback)")
        if port is None:
            raise ValueError("signed-in browser address must include a port")
        return value

    @model_validator(mode="after")
    def _reject_cross_backend_fields(self) -> "ExecutionTarget":
        relevant = _FIELDS_BY_BACKEND[self.backend]
        supplied: set[str] = set()
        for name in _TARGET_FIELDS:
            value = getattr(self, name)
            if value is True or (value is not None and value is not False):
                supplied.add(name)
        irrelevant = sorted(supplied - relevant)
        if irrelevant:
            raise ValueError(
                f"target fields do not apply to backend {self.backend!r}: " + ", ".join(irrelevant)
            )
        if self.browser_page_url and not self.browser_cdp_endpoint:
            raise ValueError("browser_page_url requires browser_cdp_endpoint")
        if self.backend == "rdp" and self.rdp_host and (self.rdp_window or self.rdp_window_title):
            raise ValueError(
                "RDP target must select one connection: rdp_host (network) or "
                "rdp_window/rdp_window_title (local client window), not both"
            )
        return self

    def validate_required(self, *, deployment_config: bool) -> None:
        """Fail early when direct target fields cannot construct the backend.

        A supplied deployment config may provide any missing backend field, so
        Flow remains the authoritative validator for that path.  Citrix needs
        no direct owner because Flow defaults it by host OS.
        """

        if deployment_config:
            return
        required: tuple[str, ...]
        if self.backend == "windows":
            required = ("agent_url",)
        elif self.backend == "macos":
            required = ("macos_app",)
        elif self.backend == "linux":
            required = ("linux_app", "linux_window_title")
        else:
            required = ()
        missing = [name for name in required if not getattr(self, name)]
        if self.backend == "rdp" and not (self.rdp_host or self.rdp_window or self.rdp_preset):
            missing.append("rdp_host or rdp_window")
        if missing:
            raise ValueError(
                f"{self.backend} target requires "
                + ", ".join(missing)
                + " (or select a deployment config that provides it)"
            )

    def validate_record_required(self) -> None:
        """Require the direct fields Flow's authoring path needs."""

        required: tuple[str, ...]
        if self.backend == "windows":
            required = ("agent_url",)
        elif self.backend == "macos":
            required = ("macos_app",)
        elif self.backend == "linux":
            required = ("linux_app", "linux_window_title")
        else:
            required = ()
        missing = [name for name in required if not getattr(self, name)]
        if missing:
            raise ValueError(f"{self.backend} recording target requires " + ", ".join(missing))
        if self.rdp_host:
            # Flow refuses this too, after the person has started.
            raise ValueError(
                "Recording can't connect to a network RDP host. Open the session in a "
                "remote desktop app on this computer, then choose its window."
            )
        if self.backend in {"rdp", "citrix"} and not (self._window_named or self.rdp_preset):
            raise ValueError(_WINDOW_REQUIRED)

    @property
    def _window_named(self) -> bool:
        return bool(self.rdp_window or self.rdp_window_title)

    def bound_for_recording(
        self, list_windows: Callable[[str], Sequence[dict[str, Any]]]
    ) -> ExecutionTarget:
        """This target with the one window its preset matches filled in.

        Flow's recorder scopes itself to an owner or a title and records the
        whole screen when it gets neither. A preset alone names neither, so it
        is turned into the one matching open window here, or refused.
        """

        self.validate_record_required()
        if self.backend not in {"rdp", "citrix"} or self._window_named:
            return self
        windows = list(list_windows(str(self.rdp_preset)))
        if not windows:
            raise ValueError(
                "No open window matches this remote desktop preset. Open the session, then "
                "try again. Nothing was recorded."
            )
        owner = str(windows[0].get("owner") or "").strip()
        title = str(windows[0].get("title") or "").strip()
        if len(windows) > 1 or not owner:
            raise ValueError(
                "More than one open window matches this remote desktop preset. Choose the "
                "window to record. Nothing was recorded."
            )
        return self.model_copy(update={"rdp_window": owner, "rdp_window_title": title or None})

    def deployment_overrides(self) -> dict[str, object]:
        """Render Flow's backend config keys without exposing argv values.

        A checkbox the person set is written either way. Leaving an unchecked
        one out would keep an earlier ``true`` from the deployment config.
        """

        overrides: dict[str, object] = {"kind": self.backend}
        values: tuple[tuple[str, str | None], ...]
        if self.backend == "web":
            values = (
                ("url", self.url),
                ("browser_cdp_endpoint", self.browser_cdp_endpoint),
                ("browser_page_url", self.browser_page_url),
            )
        elif self.backend == "windows":
            values = (("agent_url", self.agent_url),)
        elif self.backend == "macos":
            values = (
                ("macos_app", self.macos_app),
                ("macos_window_title", self.macos_window_title),
            )
        elif self.backend == "linux":
            values = (
                ("linux_app", self.linux_app),
                ("linux_window_title", self.linux_window_title),
            )
        else:
            values = (
                ("rdp_host", self.rdp_host),
                ("rdp_window", self.rdp_window),
                ("rdp_window_title", self.rdp_window_title),
                ("rdp_readiness_text", self.rdp_readiness_text),
                ("rdp_preset", self.rdp_preset),
                ("session_id", self.session_id),
            )
        for key, value in values:
            if value:
                overrides[key] = value
        if self.backend == "linux" and "linux_allow_physical_input" in self.model_fields_set:
            overrides["linux_allow_physical_input"] = self.linux_allow_physical_input
        if self.human_yield is not None:
            overrides["human_yield"] = self.human_yield
        if self.pause_on_call is not None:
            overrides["pause_on_call"] = self.pause_on_call
        return overrides

    def record_args(
        self, out_dir: Path, *, task: str = "", preset_flags: bool = False
    ) -> list[str]:
        """Build canonical bundled-Flow ``record`` arguments in private memory.

        The caller must never place this list on Desktop's own process command
        line. The private record helper reconstructs it only after reading and
        deleting a mode-0600 request file. ``preset_flags`` says that the
        installed Flow takes ``--rdp-preset`` and ``--session-id``.
        """

        self.validate_record_required()
        if self.backend in {"rdp", "citrix"} and not self._window_named:
            # Never let the recorder fall back to the whole screen.
            raise ValueError(_WINDOW_REQUIRED)
        if self.backend == "web" and not self.url:
            # Flow's interactive web recorder deliberately requires an exact
            # URL. Its separate demo-record command is the canonical bundled
            # bundled quickstart demo, so keep Desktop's blank-URL path useful
            # without inventing an implicit public URL.
            return [
                "demo-record",
                "--out",
                str(out_dir),
            ]
        args = [
            "record",
            "--out",
            str(out_dir),
            "--backend",
            self.backend,
        ]
        if task:
            args.extend(["--task", task])

        values: tuple[tuple[str, str | None], ...]
        if self.backend == "web":
            # Recording in the signed-in browser is what lets every later run
            # start from that same session (Flow's attach mode).
            values = (
                ("--url", self.url),
                ("--browser-cdp-endpoint", self.browser_cdp_endpoint),
                ("--browser-page-url", self.browser_page_url),
            )
        elif self.backend == "windows":
            values = (("--agent-url", self.agent_url),)
        elif self.backend == "macos":
            values = (
                ("--macos-app", self.macos_app),
                ("--macos-window-title", self.macos_window_title),
                # Flow's authoring path scopes desktop capture with the shared
                # window flags while retaining native replay metadata above.
                ("--window", self.macos_app),
                ("--window-title", self.macos_window_title),
            )
        elif self.backend == "linux":
            values = (
                ("--linux-app", self.linux_app),
                ("--linux-window-title", self.linux_window_title),
            )
        else:
            values = (
                ("--rdp-window", self.rdp_window),
                ("--rdp-window-title", self.rdp_window_title),
                ("--rdp-readiness-text", self.rdp_readiness_text),
                ("--rdp-preset", self.rdp_preset if preset_flags else None),
                ("--session-id", self.session_id if preset_flags else None),
            )
        for flag, value in values:
            if value:
                args.extend([flag, value])
        if self.backend == "linux" and self.linux_allow_physical_input:
            args.append("--linux-allow-physical-input")
        return args
