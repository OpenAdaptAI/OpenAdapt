"""Pluggable UI surface drivers for governed Flow IR WorkflowPack execution.

Provides:
- ``SurfaceDriver`` protocol and ``SurfaceDriverError`` containment wrapper.
- ``InMemorySurfaceDriver`` deterministic test double.
- ``PlaywrightSurfaceDriver`` live browser driver enforcing DialogGuard and
  strictly isolated fresh browser contexts (``service_workers="block"``) for
  independent readback verification (never silently falling back to the acting
  browser context).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, runtime_checkable
from urllib.parse import urlsplit

from openadapt.dialog_guard import DialogGuard, DialogHardHaltError
from openadapt.workflow_pack import DEFAULT_MAX_READ_CHARS
from openadapt.wrap_sdk import WrapBlockedError

if TYPE_CHECKING:
    from playwright.sync_api import Page

_T = TypeVar("_T")


class SurfaceDriverError(RuntimeError):
    """Contained driver failure converting arbitrary surface exceptions to RuntimeError."""

    def __init__(self, message: str, *, reason_code: str = "driver_error") -> None:
        super().__init__(message)
        self.reason_code = reason_code


@runtime_checkable
class SurfaceDriver(Protocol):
    """Pluggable UI surface driver for governed Flow IR workflow execution."""

    def surface_kind(self) -> str: ...
    def current_origin(self) -> str: ...
    def current_path(self) -> str: ...
    def current_app(self) -> str | None: ...
    def current_window_title(self) -> str | None: ...
    def navigate(self, path: str) -> None: ...
    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str: ...
    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str: ...
    def fill_text(self, selector: str, value: str) -> None: ...
    def click(self, selector: str) -> None: ...
    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str: ...


def _call_driver(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Contain any driver exception (e.g. Playwright TimeoutError) as SurfaceDriverError."""
    try:
        return fn(*args, **kwargs)
    except (WrapBlockedError, SurfaceDriverError, DialogHardHaltError):
        raise
    except Exception as exc:
        raise SurfaceDriverError(
            f"{type(exc).__name__}: {exc}",
            reason_code=f"driver_error:{type(exc).__name__}",
        ) from exc


def _require_not_truncated(raw: str, max_chars: int, label: str) -> str:
    if len(raw) > max_chars:
        raise SurfaceDriverError(
            f"{label} length {len(raw)} exceeds max_chars={max_chars}",
            reason_code="field_truncated",
        )
    return raw


class InMemorySurfaceDriver:
    """Deterministic in-memory SurfaceDriver with crash, takeover, and label hooks."""

    def __init__(
        self,
        *,
        origin: str,
        path: str = "/",
        app: str | None = None,
        window_title: str | None = None,
        surface: str = "web",
        fields: Mapping[str, str] | None = None,
        pages: Mapping[str, Mapping[str, str]] | None = None,
        control_labels: Mapping[str, str] | None = None,
        on_step_hook: Callable[[str, str], None] | None = None,
        on_save_hook: Callable[[InMemorySurfaceDriver, str], None] | None = None,
        crash_after_save: bool = False,
        crash_on_readback: bool = False,
        click_exception: BaseException | None = None,
    ) -> None:
        self._origin, self._path, self._app = origin.rstrip("/"), path, app
        self._window_title, self._surface = window_title, surface
        self._pages: dict[str, dict[str, str]] = {
            p: dict(f) for p, f in (pages or {}).items()
        }
        self._saved_pages: dict[str, dict[str, str]] = {
            p: dict(f) for p, f in (pages or {}).items()
        }
        self._control_labels: dict[str, str] = dict(control_labels or {})
        if fields is not None:
            self._pages[self._path] = dict(fields)
            self._saved_pages[self._path] = dict(fields)
        elif self._path not in self._pages:
            self._pages[self._path] = {}
            self._saved_pages[self._path] = {}
        self.on_step_hook, self.on_save_hook = on_step_hook, on_save_hook
        self.crash_after_save = crash_after_save
        self.crash_on_readback = crash_on_readback
        self.click_exception = click_exception
        self.write_count = self.save_count = self.readback_count = 0
        self.action_log: list[dict[str, Any]] = []
        self.last_readback_evidence_tier: str | None = None

    def set_field(
        self, selector: str, value: str, *, path: str | None = None, saved: bool = True
    ) -> None:
        target = self._path if path is None else path
        self._pages.setdefault(target, {})[selector] = value
        if saved:
            self._saved_pages.setdefault(target, {})[selector] = value

    def set_control_label(self, selector: str, label: str) -> None:
        self._control_labels[selector] = label

    def get_saved_field(self, selector: str, *, path: str | None = None) -> str:
        return self._saved_pages.get(self._path if path is None else path, {}).get(
            selector, ""
        )

    def surface_kind(self) -> str:
        return self._surface

    def current_origin(self) -> str:
        return self._origin

    def current_path(self) -> str:
        return self._path

    def current_app(self) -> str | None:
        return self._app

    def current_window_title(self) -> str | None:
        return self._window_title

    def navigate(self, path: str) -> None:
        if self.on_step_hook:
            self.on_step_hook("navigate", path)
        self._path = path
        self._pages.setdefault(path, dict(self._saved_pages.get(path, {})))
        self.action_log.append({"action": "navigate", "path": path})

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        if self.on_step_hook:
            self.on_step_hook("read_text", selector)
        active = self._pages.setdefault(self._path, {})
        if selector not in active:
            raise SurfaceDriverError(
                f"selector not found: {selector}", reason_code="selector_not_found"
            )
        return _require_not_truncated(
            active[selector], max_chars, f"field {selector!r}"
        )

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        if self.on_step_hook:
            self.on_step_hook("read_control_label", selector)
        if selector not in self._control_labels:
            raise SurfaceDriverError(
                f"control label not found: {selector}",
                reason_code="control_label_missing",
            )
        return _require_not_truncated(
            self._control_labels[selector], max_chars, f"label {selector!r}"
        )

    def fill_text(self, selector: str, value: str) -> None:
        if self.on_step_hook:
            self.on_step_hook("fill_text", selector)
        self._pages.setdefault(self._path, {})[selector] = value
        self.write_count += 1
        self.action_log.append(
            {"action": "fill_text", "selector": selector, "length": len(value)}
        )

    def click(self, selector: str) -> None:
        if self.on_step_hook:
            self.on_step_hook("click", selector)
        if self.click_exception is not None:
            raise self.click_exception
        self._saved_pages[self._path] = dict(self._pages.setdefault(self._path, {}))
        self.save_count += 1
        self.action_log.append({"action": "click", "selector": selector})
        if self.on_save_hook:
            self.on_save_hook(self, selector)
        if self.crash_after_save:
            raise SurfaceDriverError(
                "simulated_crash_after_save", reason_code="driver_crash_after_save"
            )

    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self.readback_count += 1
        self.action_log.append(
            {"action": "readback_fresh_get", "path": path, "selector": selector}
        )
        if self.crash_on_readback:
            raise SurfaceDriverError(
                "simulated_crash_readback", reason_code="driver_crash_readback"
            )
        saved_page = self._saved_pages.get(path)
        if saved_page is None or selector not in saved_page:
            raise SurfaceDriverError(
                f"readback missing: {selector}",
                reason_code="readback_selector_not_found",
            )
        self.last_readback_evidence_tier = "in_memory_saved_store"
        return _require_not_truncated(
            saved_page[selector], max_chars, f"readback {selector!r}"
        )


class PlaywrightSurfaceDriver:
    """Governed SurfaceDriver wrapping a live Playwright ``Page``.

    Readback ALWAYS creates an isolated fresh browser context via
    ``browser.new_context(service_workers="block", ...)`` and fails closed with
    ``RuntimeError("isolated_readback_context_unavailable")`` if isolated
    context creation is unavailable.
    """

    def __init__(
        self,
        page: Page,
        *,
        app_name: str = "chromium",
        timeout_ms: int = 10000,
        dialog_guard: DialogGuard | None = None,
    ) -> None:
        self._page = page
        self._app_name = app_name
        self._timeout_ms = timeout_ms
        self._dialog_guard = dialog_guard if dialog_guard is not None else DialogGuard()
        self.last_readback_evidence_tier: str | None = None
        self._attach_dialog_guard(page, source_surface=app_name)

    @property
    def dialog_guard(self) -> DialogGuard:
        return self._dialog_guard

    def _attach_dialog_guard(self, page: Any, *, source_surface: str) -> None:
        if callable(getattr(page, "on", None)):
            self._dialog_guard.attach_playwright_page(
                page, source_surface=source_surface
            )

    def surface_kind(self) -> str:
        return "web"

    def current_origin(self) -> str:
        p = urlsplit(self._page.url)
        return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""

    def current_path(self) -> str:
        return urlsplit(self._page.url).path or "/"

    def current_app(self) -> str | None:
        return self._app_name

    def current_window_title(self) -> str | None:
        return self._page.title()

    def _single_locator(self, page: Page, selector: str) -> Any:
        loc = page.locator(selector)
        n = loc.count()
        if n == 0:
            raise SurfaceDriverError(
                f"selector matched 0: {selector!r}", reason_code="selector_not_found"
            )
        if n != 1:
            raise SurfaceDriverError(
                f"selector matched {n}: {selector!r}", reason_code="ambiguous_selector"
            )
        return loc

    def _read_page_text(self, page: Page, selector: str, *, max_chars: int) -> str:
        loc = self._single_locator(page, selector)
        tag = loc.evaluate("el => el.tagName.toLowerCase()", timeout=self._timeout_ms)
        text = (
            loc.input_value(timeout=self._timeout_ms)
            if tag in ("input", "textarea", "select")
            else loc.inner_text(timeout=self._timeout_ms)
        )
        return _require_not_truncated(text, max_chars, f"field {selector!r}")

    def navigate(self, path: str) -> None:
        self._dialog_guard.assert_clear()
        target = path if "://" in path else f"{self.current_origin()}{path}"
        self._page.goto(target, wait_until="domcontentloaded", timeout=self._timeout_ms)
        self._dialog_guard.assert_clear()

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._dialog_guard.assert_clear()
        return self._read_page_text(self._page, selector, max_chars=max_chars)

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        self._dialog_guard.assert_clear()
        loc = self._single_locator(self._page, selector)
        raw = loc.evaluate(
            "el => (el.getAttribute('aria-label') || el.innerText || el.textContent "
            "|| el.getAttribute('value') || el.getAttribute('title') || '').trim()",
            timeout=self._timeout_ms,
        )
        if not isinstance(raw, str) or not raw:
            raise SurfaceDriverError(
                f"missing control label: {selector!r}",
                reason_code="control_label_missing",
            )
        return _require_not_truncated(raw, max_chars, f"label {selector!r}")

    def fill_text(self, selector: str, value: str) -> None:
        self._dialog_guard.assert_clear()
        self._single_locator(self._page, selector).fill(value, timeout=self._timeout_ms)
        self._dialog_guard.assert_clear()

    def click(self, selector: str) -> None:
        self._dialog_guard.assert_clear()
        self._single_locator(self._page, selector).click(timeout=self._timeout_ms)
        self._dialog_guard.assert_clear()

    def readback_fresh_get(
        self, path: str, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        self._dialog_guard.assert_clear()
        target = path if "://" in path else f"{self.current_origin()}{path}"
        context = getattr(self._page, "context", None)
        browser = getattr(context, "browser", None) if context is not None else None
        new_context_fn = (
            getattr(browser, "new_context", None) if browser is not None else None
        )
        if not callable(new_context_fn):
            raise RuntimeError("isolated_readback_context_unavailable")

        ctx_kwargs: dict[str, Any] = {"service_workers": "block"}
        storage_state_fn = getattr(context, "storage_state", None)
        if callable(storage_state_fn):
            ctx_kwargs["storage_state"] = storage_state_fn()
        try:
            fresh_context = new_context_fn(**ctx_kwargs)
        except Exception as exc:
            raise RuntimeError(f"isolated_readback_context_unavailable: {exc}") from exc

        try:
            fresh_page = fresh_context.new_page()
            try:
                self._attach_dialog_guard(
                    fresh_page, source_surface=f"{self._app_name}:readback"
                )
                fresh_page.goto(
                    target,
                    wait_until="domcontentloaded",
                    timeout=self._timeout_ms,
                )
                self._dialog_guard.assert_clear()
                observed = self._read_page_text(
                    fresh_page, selector, max_chars=max_chars
                )
                self.last_readback_evidence_tier = "isolated_browser_context"
                return observed
            finally:
                fresh_page.close()
        finally:
            fresh_context.close()


__all__ = [
    "InMemorySurfaceDriver",
    "PlaywrightSurfaceDriver",
    "SurfaceDriver",
    "SurfaceDriverError",
    "_call_driver",
    "_require_not_truncated",
]
