"""Origin- and document-bound record reads for the Playwright backend."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import Error as PlaywrightError

from openadapt_flow.backend import StructuralResolutionRefused
from openadapt_flow.backends._page_records_js import PAGE_RECORDS_JS

if TYPE_CHECKING:
    from openadapt_flow.ir import (
        ActionDeliveryReceipt,
        StructuralHandle,
        StructuralLocator,
    )
    from openadapt_flow.wire_check import WireCheck


def _route(url: str) -> tuple[str, str, Optional[int], str]:
    parts = urlsplit(url)
    if url in ("about:blank", "about:srcdoc"):
        return ("about", "", None, parts.path)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise StructuralResolutionRefused("record surface has an unsupported origin")
    return (
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
        parts.path or "/",
    )


def _record_query(
    url: str, paging: tuple[str, ...]
) -> tuple[tuple[tuple[str, str], ...], str]:
    """Pin all non-paging query keys (including duplicates) and the fragment."""
    parts = urlsplit(url)
    try:
        pairs = parse_qsl(
            parts.query, keep_blank_values=True, errors="strict", max_num_fields=256
        )
    except (UnicodeError, ValueError):
        raise StructuralResolutionRefused(
            "record route has invalid query parameters"
        ) from None
    return tuple(
        sorted((key, value) for key, value in pairs if key not in paging)
    ), parts.fragment


def disarm_dispatch_witness(scope: Any, witness: str) -> None:
    """Remove a click-landing listener that a refused dispatch left armed."""
    try:
        scope.evaluate("key => { const r = window[key]; if (r) r(); }", witness)
    except PlaywrightError:  # Navigation destroys the listener.
        pass


@dataclass
class _FrameBinding:
    scope: Any
    url: str
    route: tuple[str, str, Optional[int], str]
    document: Any
    origin: str


class PageRecords:
    """:class:`~openadapt_flow.backend.PageRecordsBackend` over Playwright.

    A read is restricted to the selected page and its exact iframe chain.
    No other origin is implicitly admitted by a frame selector. A document
    or URL change is a refusal, except for a declared, fenced pager that
    may replace the target document on the same origin and path.
    """

    page: Any
    _page_records_binding: Optional[
        tuple[Any, tuple[str, ...], list[_FrameBinding]]
    ] = None
    _page_records_query_keys: tuple[str, ...] = ()

    def _resolve_scope(self, frame_path: tuple[str, ...]) -> Optional[Any]:
        raise NotImplementedError

    if TYPE_CHECKING:

        @property
        def form_submit_guard_armed(self) -> bool: ...
        def locate_structural(
            self, locator: StructuralLocator
        ) -> Optional[StructuralHandle]: ...
        def act_structural(
            self,
            locator: StructuralLocator,
            handle: StructuralHandle,
            *,
            double: bool = False,
            before_dispatch: Optional[Callable[[], None]] = None,
            remaining_ms: Optional[Callable[[], int]] = None,
        ) -> ActionDeliveryReceipt: ...
        def cancel_pending_structural_guards(self) -> None: ...

    def _chain(self, path: tuple[str, ...]) -> list[Any]:
        chain = [self.page.main_frame]
        for count in range(1, len(path) + 1):
            scope = self._resolve_scope(path[:count])
            if scope is None:
                raise StructuralResolutionRefused("record frame is unavailable")
            chain.append(scope)
        return chain

    @staticmethod
    def _origin(scope: Any, *, child: bool) -> str:
        """Prove the browser security origin, including inherited blanks.

        Parent access rejects sandboxed/opaque iframes, even when their
        URL says about:blank or is identical to a trusted origin.
        """
        origin = scope.evaluate(
            """child => {
                if (child) {
                    try {
                        if (parent === self || !parent.document) return null;
                    } catch (_) { return null; }
                }
                return self.origin;
            }""",
            child,
        )
        if not isinstance(origin, str):
            raise StructuralResolutionRefused(
                "record frame has no proven parent origin"
            )
        return origin

    @contextmanager
    def page_records_scope(
        self,
        frame_path: tuple[str, ...],
        *,
        paging_query_parameters: tuple[str, ...] = (),
    ) -> Iterator[None]:
        """Bind the page, every ancestor, URL and actual document once per walk."""
        if getattr(self, "_page_records_binding", None) is not None:
            raise StructuralResolutionRefused("another record walk is already bound")
        bindings: list[_FrameBinding] = []
        owner = self.page
        try:
            for scope in self._chain(frame_path):
                url = scope.url
                route = _route(url)
                if (
                    bindings
                    and route[0] != "about"
                    and route[:3] != bindings[0].route[:3]
                ):
                    raise StructuralResolutionRefused("record frame has another origin")
                origin = self._origin(scope, child=bool(bindings))
                if (route[0] != "about" and origin == "null") or (
                    bindings and origin != bindings[0].origin
                ):
                    raise StructuralResolutionRefused(
                        "record frame has another security origin"
                    )
                bindings.append(
                    _FrameBinding(
                        scope, url, route, scope.evaluate_handle("document"), origin
                    )
                )
            self._page_records_binding = (owner, frame_path, bindings)
            self._page_records_query_keys = paging_query_parameters
            self.verify_page_records_scope(frame_path)
            yield
        except PlaywrightError:
            raise StructuralResolutionRefused("record surface changed") from None
        finally:
            self._page_records_binding = None
            self._page_records_query_keys = ()
            for binding in bindings:
                try:
                    binding.document.dispose()
                except PlaywrightError:
                    pass

    def verify_page_records_scope(
        self, frame_path: tuple[str, ...], *, after_paging: bool = False
    ) -> Any:
        """Re-prove ancestor and document identity; rebind only the paged frame."""
        bound = getattr(self, "_page_records_binding", None)
        if bound is None or bound[0] is not self.page or bound[1] != frame_path:
            raise StructuralResolutionRefused("record surface is not bound")
        bindings = bound[2]
        try:
            chain = self._chain(frame_path)
            for i, (scope, binding) in enumerate(zip(chain, bindings)):
                url = scope.url
                if (
                    scope != binding.scope
                    or _route(url) != binding.route
                    or self._origin(scope, child=i > 0) != binding.origin
                ):
                    raise StructuralResolutionRefused(
                        "record frame, origin or route changed"
                    )
                if after_paging and i == len(bindings) - 1:
                    if _record_query(
                        url, self._page_records_query_keys
                    ) != _record_query(binding.url, self._page_records_query_keys):
                        raise StructuralResolutionRefused(
                            "record query or fragment changed"
                        )
                    # The pager is the only operation allowed to create a new
                    # document. It cannot replace the frame or change its route.
                    old = binding.document
                    binding.document = scope.evaluate_handle("document")
                    binding.url = url
                    try:
                        old.dispose()
                    except PlaywrightError:
                        pass
                elif url != binding.url or not scope.evaluate(
                    "old => document === old", binding.document
                ):
                    raise StructuralResolutionRefused("record document changed")
            return chain[-1]
        except PlaywrightError:
            raise StructuralResolutionRefused(
                "record frame or document changed"
            ) from None

    def read_page_records(
        self, plan: dict[str, Any], frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """Read rows and their context from the same bound document."""
        scope = self.verify_page_records_scope(frame_path)
        bound = self._page_records_binding
        assert bound is not None
        binding = bound[2][-1]
        try:
            found = scope.evaluate(
                "(arg) => { if (document !== arg.document || location.href !== arg.url"
                " || self.origin !== arg.origin) return null; return ("
                + PAGE_RECORDS_JS
                + ")(arg.plan); }",
                {
                    "plan": plan,
                    "document": binding.document,
                    "url": binding.url,
                    "origin": binding.origin,
                },
            )
        except PlaywrightError:
            raise StructuralResolutionRefused(
                "record document changed during read"
            ) from None
        self.verify_page_records_scope(frame_path)
        if found is None:
            raise StructuralResolutionRefused("record context changed during read")
        return found if isinstance(found, dict) else None

    def page_control(
        self, role: str, name: str, frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """Inspect the exact named control without trial clicking or scrolling."""
        scope = self.verify_page_records_scope(frame_path)
        try:
            found = scope.get_by_role(role, name=name, exact=True).filter(visible=True)
            count = found.count()
            enabled = count == 1 and found.evaluate(
                "e => !(e.disabled || e.closest('[aria-disabled=\"true\"],.disabled'))"
            )
            self.verify_page_records_scope(frame_path)
            return {"count": count, "enabled": bool(enabled)}
        except PlaywrightError:
            return None

    def page_records_wire_check(self) -> WireCheck:
        from openadapt_flow.wire_check import WireCheck

        return WireCheck(
            read_navigation_guard=self.page_records_navigation_refusal
            if self._page_records_binding is not None
            else None,
        )

    def page_records_navigation_refusal(self, request: Any) -> Optional[str]:
        """Admit only GET/HEAD navigation of the bound target on its pager route.

        The browser cannot prove that an admitted GET has no application side
        effect; the adapter must still certify that route. Subresources do not
        navigate the document and are governed by the ordinary write fence.
        """
        bound = self._page_records_binding
        if bound is None:
            return "a record navigation has no bound surface"
        target = bound[2][-1]
        try:
            allowed = (
                request.frame == target.scope
                and _route(request.url) == target.route
                and _record_query(request.url, self._page_records_query_keys)[0]
                == _record_query(target.url, self._page_records_query_keys)[0]
            )
        except (PlaywrightError, StructuralResolutionRefused, ValueError):
            allowed = False
        return (
            None
            if allowed
            else "a pager tried to navigate outside its admitted record route"
        )

    def click_page_control(
        self,
        role: str,
        name: str,
        frame_path: tuple[str, ...],
        before_click: Callable[[], None],
        before_dispatch: Callable[[], None],
        remaining_ms: Callable[[], int],
    ) -> None:
        """Use the engine's one-shot DOM target lease, not stale coordinates."""
        from openadapt_flow.ir import StructuralLocator

        if not self.form_submit_guard_armed:
            raise StructuralResolutionRefused(
                "next-page control has no armed write fence"
            )
        control = self.page_control(role, name, frame_path)
        if control != {"count": 1, "enabled": True}:
            raise StructuralResolutionRefused("next-page control changed")
        locator = StructuralLocator(
            role=role, name=name, frame_path=list(frame_path) or None
        )
        handle = self.locate_structural(locator)
        if handle is None:
            raise StructuralResolutionRefused("next-page control is unavailable")
        try:
            before_click()
            scope = self.verify_page_records_scope(frame_path)
            bound = self._page_records_binding
            assert bound is not None
            binding = bound[2][-1]

            def check_link_route() -> None:
                # Native links declare their GET destination before dispatch.
                # Pin origin/path and non-paging query/fragment. JS controls
                # still require an admitted application path policy.
                exact = scope.get_by_role(role, name=name, exact=True).filter(
                    visible=True
                )
                if exact.count() != 1:
                    raise StructuralResolutionRefused("next-page control changed")
                href = exact.evaluate(
                    "e => e.tagName === 'A' && e.hasAttribute('href') ? e.href : null"
                )
                if href is not None and (
                    _route(href) != binding.route
                    or _record_query(href, self._page_records_query_keys)
                    != _record_query(binding.url, self._page_records_query_keys)
                ):
                    raise StructuralResolutionRefused(
                        "next-page link exits the admitted record route"
                    )

            check_link_route()

            def fenced_dispatch() -> None:
                if not self.form_submit_guard_armed:
                    raise StructuralResolutionRefused("next-page write fence was lost")
                check_link_route()
                before_dispatch()

            def fenced_timeout() -> int:
                if not self.form_submit_guard_armed:
                    raise StructuralResolutionRefused("next-page write fence was lost")
                return remaining_ms()

            self.act_structural(
                locator,
                handle,
                before_dispatch=fenced_dispatch,
                remaining_ms=fenced_timeout,
            )
        finally:
            self.cancel_pending_structural_guards()
