"""Governed native surface drivers bridging Signed WorkflowPacks to Flow backends.

Provides cross-platform testable ``SurfaceDriver`` adapters for native desktop
and remote-display surfaces with strict fail-closed identity verification,
``DialogGuard`` modal enforcement, and evidence-tier readback guarantees:

- ``WindowsUiaSurfaceDriver``: Windows UI Automation surface adapter with
  app/window/PID/session identity checks, ``DialogGuard`` modal checks, and
  ``evidence_tier="windows_uia_tree"``.
- ``MacosAxSurfaceDriver``: macOS Accessibility surface adapter with
  bundle/PID/window identity checks, ``DialogGuard`` modal checks, and
  ``evidence_tier="macos_ax_tree"``.
- ``RemoteDisplaySurfaceDriver``: RDP/Citrix/VDI remote-display adapter
  supporting ``"in_session_structured"`` and ``"outside_session_pixel"`` modes,
  enforcing that pixel-only mode without an independent readback tier is
  strictly advisory / non-mutating.
- ``SurfaceDriverRegistry``: maps ``surface_kind`` (``web``, ``windows_uia``,
  ``macos_ax``, ``remote_display``, ``rdp``, ``citrix``) to governed drivers
  for ``WorkflowPackExecutor``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from openadapt.dialog_guard import DialogGuard
from openadapt.surface_drivers import (
    SurfaceDriver,
    SurfaceDriverError,
    _require_not_truncated,
)
from openadapt.workflow_pack import DEFAULT_MAX_READ_CHARS, FlowOperationContract

RemoteDisplayMode = Literal["in_session_structured", "outside_session_pixel"]


@runtime_checkable
class NativeBackendAdapter(Protocol):
    """Minimal dependency-injected contract over a Flow native UI backend."""

    def read_text(self, selector: str) -> str: ...
    def read_control_label(self, selector: str) -> str: ...
    def fill_text(self, selector: str, value: str) -> None: ...
    def click(self, selector: str) -> None: ...
    def navigate(self, path: str) -> None: ...
    def readback_fresh(self, path: str, selector: str) -> str: ...


@dataclass(frozen=True)
class WindowsWindowIdentity:
    """Live Windows UIA foreground/target window identity snapshot."""

    app_name: str
    window_title: str
    pid: int
    session_id: int
    origin: str = "uia://windows"
    path: str = "/"


@dataclass(frozen=True)
class MacosAxIdentity:
    """Live macOS Accessibility target window identity snapshot."""

    bundle_id: str
    pid: int
    window_title: str
    app_name: str | None = None
    origin: str = "ax://macos"
    path: str = "/"


@dataclass(frozen=True)
class RemoteSessionIdentity:
    """Live remote-display session identity snapshot."""

    host: str
    session_id: str
    window_title: str
    app_name: str | None = None
    origin: str = "remote://session"
    path: str = "/"


def _check_modals(
    dialog_guard: DialogGuard,
    modal_probe: Callable[[], Sequence[Mapping[str, str]]] | None,
    *,
    source_surface: str,
) -> None:
    dialog_guard.assert_clear()
    if modal_probe is not None:
        overlays = modal_probe()
        if overlays:
            dialog_guard.check_interstitials(overlays, source_surface=source_surface)
    dialog_guard.assert_clear()


class WindowsUiaSurfaceDriver:
    """Governed ``SurfaceDriver`` bridging Flow's Windows UIA backend."""

    evidence_tier: str = "windows_uia_tree"

    def __init__(
        self,
        backend: NativeBackendAdapter,
        *,
        expected_app: str,
        expected_pid: int,
        expected_session_id: int,
        expected_window_title_contains: str | None = None,
        identity_probe: Callable[[], WindowsWindowIdentity],
        modal_probe: Callable[[], Sequence[Mapping[str, str]]] | None = None,
        dialog_guard: DialogGuard | None = None,
    ) -> None:
        self._backend = backend
        self._expected_app = expected_app.strip().casefold()
        self._expected_pid = int(expected_pid)
        self._expected_session_id = int(expected_session_id)
        self._expected_title_sub = (
            expected_window_title_contains.strip().casefold()
            if expected_window_title_contains
            else None
        )
        self._identity_probe = identity_probe
        self._modal_probe = modal_probe
        self._dialog_guard = dialog_guard if dialog_guard is not None else DialogGuard()
        self.last_readback_evidence_tier: str | None = None

    @property
    def dialog_guard(self) -> DialogGuard:
        return self._dialog_guard

    def _assert_identity_and_clear(self) -> WindowsWindowIdentity:
        _check_modals(
            self._dialog_guard,
            self._modal_probe,
            source_surface=f"windows_uia:{self._expected_app}",
        )
        ident = self._identity_probe()
        if ident.app_name.strip().casefold() != self._expected_app:
            raise SurfaceDriverError(
                f"Windows UIA app mismatch: expected {self._expected_app!r}, got {ident.app_name!r}",
                reason_code="window_identity_mismatch",
            )
        if int(ident.pid) != self._expected_pid:
            raise SurfaceDriverError(
                f"Windows UIA PID mismatch: expected {self._expected_pid}, got {ident.pid}",
                reason_code="window_identity_mismatch",
            )
        if int(ident.session_id) != self._expected_session_id:
            raise SurfaceDriverError(
                f"Windows UIA session mismatch: expected {self._expected_session_id}, got {ident.session_id}",
                reason_code="window_identity_mismatch",
            )
        if (
            self._expected_title_sub is not None
            and self._expected_title_sub not in ident.window_title.casefold()
        ):
            raise SurfaceDriverError(
                f"Windows UIA window title mismatch: {ident.window_title!r}",
                reason_code="window_identity_mismatch",
            )
        return ident

    def surface_kind(self) -> str:
        return "windows_uia"

    def current_origin(self) -> str:
        return self._identity_probe().origin

    def current_path(self) -> str:
        return self._identity_probe().path

    def current_app(self) -> str | None:
        return self._identity_probe().app_name

    def current_window_title(self) -> str | None:
        return self._identity_probe().window_title

    def navigate(self, path: str) -> None:
        self._assert_identity_and_clear()
        self._backend.navigate(path)
        self._assert_identity_and_clear()

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_identity_and_clear()
        raw = self._backend.read_text(selector)
        return _require_not_truncated(raw, max_chars, f"uia field {selector!r}")

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        self._assert_identity_and_clear()
        raw = self._backend.read_control_label(selector)
        if not raw or not raw.strip():
            raise SurfaceDriverError(
                f"missing Windows UIA control label: {selector!r}",
                reason_code="control_label_missing",
            )
        return _require_not_truncated(raw.strip(), max_chars, f"uia label {selector!r}")

    def fill_text(self, selector: str, value: str) -> None:
        self._assert_identity_and_clear()
        self._backend.fill_text(selector, value)
        self._assert_identity_and_clear()

    def click(self, selector: str) -> None:
        self._assert_identity_and_clear()
        self._backend.click(selector)
        self._assert_identity_and_clear()

    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_identity_and_clear()
        observed = self._backend.readback_fresh(path, selector)
        self.last_readback_evidence_tier = self.evidence_tier
        return _require_not_truncated(observed, max_chars, f"uia readback {selector!r}")


class MacosAxSurfaceDriver:
    """Governed ``SurfaceDriver`` bridging Flow's macOS Accessibility backend."""

    evidence_tier: str = "macos_ax_tree"

    def __init__(
        self,
        backend: NativeBackendAdapter,
        *,
        expected_bundle_id: str,
        expected_pid: int,
        expected_window_title_contains: str | None = None,
        identity_probe: Callable[[], MacosAxIdentity],
        modal_probe: Callable[[], Sequence[Mapping[str, str]]] | None = None,
        dialog_guard: DialogGuard | None = None,
    ) -> None:
        self._backend = backend
        self._expected_bundle_id = expected_bundle_id.strip().casefold()
        self._expected_pid = int(expected_pid)
        self._expected_title_sub = (
            expected_window_title_contains.strip().casefold()
            if expected_window_title_contains
            else None
        )
        self._identity_probe = identity_probe
        self._modal_probe = modal_probe
        self._dialog_guard = dialog_guard if dialog_guard is not None else DialogGuard()
        self.last_readback_evidence_tier: str | None = None

    @property
    def dialog_guard(self) -> DialogGuard:
        return self._dialog_guard

    def _assert_identity_and_clear(self) -> MacosAxIdentity:
        _check_modals(
            self._dialog_guard,
            self._modal_probe,
            source_surface=f"macos_ax:{self._expected_bundle_id}",
        )
        ident = self._identity_probe()
        if ident.bundle_id.strip().casefold() != self._expected_bundle_id:
            raise SurfaceDriverError(
                f"macOS AX bundle mismatch: expected {self._expected_bundle_id!r}, got {ident.bundle_id!r}",
                reason_code="macos_ax_identity_mismatch",
            )
        if int(ident.pid) != self._expected_pid:
            raise SurfaceDriverError(
                f"macOS AX PID mismatch: expected {self._expected_pid}, got {ident.pid}",
                reason_code="macos_ax_identity_mismatch",
            )
        if (
            self._expected_title_sub is not None
            and self._expected_title_sub not in ident.window_title.casefold()
        ):
            raise SurfaceDriverError(
                f"macOS AX window title mismatch: {ident.window_title!r}",
                reason_code="macos_ax_identity_mismatch",
            )
        return ident

    def surface_kind(self) -> str:
        return "macos_ax"

    def current_origin(self) -> str:
        return self._identity_probe().origin

    def current_path(self) -> str:
        return self._identity_probe().path

    def current_app(self) -> str | None:
        ident = self._identity_probe()
        return ident.app_name or ident.bundle_id

    def current_window_title(self) -> str | None:
        return self._identity_probe().window_title

    def navigate(self, path: str) -> None:
        self._assert_identity_and_clear()
        self._backend.navigate(path)
        self._assert_identity_and_clear()

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_identity_and_clear()
        raw = self._backend.read_text(selector)
        return _require_not_truncated(raw, max_chars, f"ax field {selector!r}")

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        self._assert_identity_and_clear()
        raw = self._backend.read_control_label(selector)
        if not raw or not raw.strip():
            raise SurfaceDriverError(
                f"missing macOS AX control label: {selector!r}",
                reason_code="control_label_missing",
            )
        return _require_not_truncated(raw.strip(), max_chars, f"ax label {selector!r}")

    def fill_text(self, selector: str, value: str) -> None:
        self._assert_identity_and_clear()
        self._backend.fill_text(selector, value)
        self._assert_identity_and_clear()

    def click(self, selector: str) -> None:
        self._assert_identity_and_clear()
        self._backend.click(selector)
        self._assert_identity_and_clear()

    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_identity_and_clear()
        observed = self._backend.readback_fresh(path, selector)
        self.last_readback_evidence_tier = self.evidence_tier
        return _require_not_truncated(observed, max_chars, f"ax readback {selector!r}")


class RemoteDisplaySurfaceDriver:
    """Governed ``SurfaceDriver`` for RDP / Citrix / VDI remote displays.

    Supports two modes:
    - ``in_session_structured``: structured accessibility/DOM bridge inside the
      remote session (mutations and structured readback permitted).
    - ``outside_session_pixel``: pixel-only observation from outside the remote
      session. Strictly advisory / non-mutating UNLESS an independent readback
      tier (``independent_readback_fn`` + ``independent_readback_tier``) is
      configured; without it, ``fill_text``, ``click``, and ``readback_fresh_get``
      fail closed.
    """

    def __init__(
        self,
        backend: NativeBackendAdapter,
        *,
        mode: RemoteDisplayMode,
        expected_host: str,
        expected_session_id: str,
        identity_probe: Callable[[], RemoteSessionIdentity],
        modal_probe: Callable[[], Sequence[Mapping[str, str]]] | None = None,
        dialog_guard: DialogGuard | None = None,
        independent_readback_fn: Callable[[str, str], str] | None = None,
        independent_readback_tier: str | None = None,
        surface_alias: str = "remote_display",
    ) -> None:
        if mode not in ("in_session_structured", "outside_session_pixel"):
            raise ValueError(f"unsupported remote display mode: {mode!r}")
        if (independent_readback_fn is None) != (independent_readback_tier is None):
            raise ValueError(
                "independent_readback_fn and independent_readback_tier must be provided together"
            )
        if (
            independent_readback_tier is not None
            and not independent_readback_tier.strip()
        ):
            raise ValueError("independent_readback_tier must be non-empty")
        self._backend = backend
        self._mode = mode
        self._expected_host = expected_host.strip().casefold()
        self._expected_session_id = expected_session_id.strip()
        self._identity_probe = identity_probe
        self._modal_probe = modal_probe
        self._dialog_guard = dialog_guard if dialog_guard is not None else DialogGuard()
        self._independent_readback_fn = independent_readback_fn
        self._independent_readback_tier = (
            independent_readback_tier.strip() if independent_readback_tier else None
        )
        self._surface_alias = surface_alias
        self.last_readback_evidence_tier: str | None = None

    @property
    def mode(self) -> RemoteDisplayMode:
        return self._mode

    @property
    def dialog_guard(self) -> DialogGuard:
        return self._dialog_guard

    @property
    def mutation_allowed(self) -> bool:
        if self._mode == "in_session_structured":
            return True
        return (
            self._independent_readback_fn is not None
            and self._independent_readback_tier is not None
        )

    def _assert_session_and_clear(self) -> RemoteSessionIdentity:
        _check_modals(
            self._dialog_guard,
            self._modal_probe,
            source_surface=f"{self._surface_alias}:{self._expected_host}",
        )
        ident = self._identity_probe()
        if ident.host.strip().casefold() != self._expected_host:
            raise SurfaceDriverError(
                f"remote display host mismatch: expected {self._expected_host!r}, got {ident.host!r}",
                reason_code="remote_session_identity_mismatch",
            )
        if ident.session_id.strip() != self._expected_session_id:
            raise SurfaceDriverError(
                f"remote display session mismatch: expected {self._expected_session_id!r}, got {ident.session_id!r}",
                reason_code="remote_session_identity_mismatch",
            )
        return ident

    def _assert_mutation_permitted(self, action: str) -> None:
        if not self.mutation_allowed:
            raise SurfaceDriverError(
                f"outside_session_pixel mode is advisory/non-mutating without an independent readback tier ({action})",
                reason_code="pixel_only_mutation_forbidden",
            )

    def surface_kind(self) -> str:
        return self._surface_alias

    def current_origin(self) -> str:
        return self._identity_probe().origin

    def current_path(self) -> str:
        return self._identity_probe().path

    def current_app(self) -> str | None:
        return self._identity_probe().app_name

    def current_window_title(self) -> str | None:
        return self._identity_probe().window_title

    def navigate(self, path: str) -> None:
        self._assert_session_and_clear()
        self._backend.navigate(path)
        self._assert_session_and_clear()

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_session_and_clear()
        raw = self._backend.read_text(selector)
        return _require_not_truncated(raw, max_chars, f"remote field {selector!r}")

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        self._assert_session_and_clear()
        raw = self._backend.read_control_label(selector)
        if not raw or not raw.strip():
            raise SurfaceDriverError(
                f"missing remote control label: {selector!r}",
                reason_code="control_label_missing",
            )
        return _require_not_truncated(
            raw.strip(), max_chars, f"remote label {selector!r}"
        )

    def fill_text(self, selector: str, value: str) -> None:
        self._assert_mutation_permitted("fill_text")
        self._assert_session_and_clear()
        self._backend.fill_text(selector, value)
        self._assert_session_and_clear()

    def click(self, selector: str) -> None:
        self._assert_mutation_permitted("click")
        self._assert_session_and_clear()
        self._backend.click(selector)
        self._assert_session_and_clear()

    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._assert_session_and_clear()
        if self._mode == "outside_session_pixel":
            if (
                self._independent_readback_fn is None
                or self._independent_readback_tier is None
            ):
                raise SurfaceDriverError(
                    "outside_session_pixel mode cannot provide trusted readback without an independent readback tier",
                    reason_code="pixel_only_readback_untrusted",
                )
            observed = self._independent_readback_fn(path, selector)
            self.last_readback_evidence_tier = self._independent_readback_tier
            return _require_not_truncated(
                observed, max_chars, f"remote independent readback {selector!r}"
            )
        observed = self._backend.readback_fresh(path, selector)
        self.last_readback_evidence_tier = "remote_in_session_structured"
        return _require_not_truncated(
            observed, max_chars, f"remote structured readback {selector!r}"
        )


class SurfaceDriverRegistry:
    """Registry mapping ``surface_kind`` to governed ``SurfaceDriver`` instances/factories."""

    SUPPORTED_SURFACES: frozenset[str] = frozenset(
        {"web", "windows_uia", "macos_ax", "remote_display", "rdp", "citrix"}
    )

    def __init__(
        self,
        drivers: Mapping[str, SurfaceDriver | Callable[..., SurfaceDriver]]
        | None = None,
    ) -> None:
        self._entries: dict[str, SurfaceDriver | Callable[..., SurfaceDriver]] = {}
        if drivers:
            for kind, entry in drivers.items():
                self.register(kind, entry)

    def register(
        self,
        surface_kind: str,
        driver_or_factory: SurfaceDriver | Callable[..., SurfaceDriver],
    ) -> None:
        normalized = surface_kind.strip().lower()
        if normalized not in self.SUPPORTED_SURFACES:
            raise ValueError(f"unsupported surface_kind: {surface_kind!r}")
        self._entries[normalized] = driver_or_factory

    def supported_surfaces(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    def resolve(self, surface_kind: str, **kwargs: Any) -> SurfaceDriver:
        normalized = surface_kind.strip().lower()
        entry = self._entries.get(normalized)
        if entry is None:
            raise SurfaceDriverError(
                f"no surface driver registered for {surface_kind!r}",
                reason_code="surface_driver_not_registered",
            )
        driver = (
            entry(**kwargs)
            if callable(entry) and not isinstance(entry, SurfaceDriver)
            else entry
        )
        if not isinstance(driver, SurfaceDriver):
            raise SurfaceDriverError(
                f"registered object for {surface_kind!r} does not satisfy SurfaceDriver protocol",
                reason_code="invalid_surface_driver",
            )
        return driver

    def resolve_for_operation(
        self,
        operation: FlowOperationContract,
        *,
        preferred_surface: str | None = None,
        **kwargs: Any,
    ) -> SurfaceDriver:
        """Select a registered driver permitted by ``operation.target_surfaces``."""
        allowed = tuple(s.strip().lower() for s in operation.target_surfaces)
        if preferred_surface is not None:
            pref = preferred_surface.strip().lower()
            if pref not in allowed:
                raise SurfaceDriverError(
                    f"preferred surface {pref!r} is not in operation target_surfaces {allowed!r}",
                    reason_code="operation_surface_not_allowed",
                )
            return self.resolve(pref, **kwargs)
        for candidate in allowed:
            if candidate in self._entries:
                return self.resolve(candidate, **kwargs)
        raise SurfaceDriverError(
            f"no registered surface driver matches operation target_surfaces {allowed!r}",
            reason_code="surface_driver_not_registered",
        )


__all__ = [
    "MacosAxIdentity",
    "MacosAxSurfaceDriver",
    "NativeBackendAdapter",
    "RemoteDisplayMode",
    "RemoteDisplaySurfaceDriver",
    "RemoteSessionIdentity",
    "SurfaceDriverRegistry",
    "WindowsUiaSurfaceDriver",
    "WindowsWindowIdentity",
]
