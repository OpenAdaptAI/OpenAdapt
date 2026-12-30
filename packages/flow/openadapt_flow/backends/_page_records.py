"""Reading records off a page, for ``PlaywrightBackend`` (:mod:`openadapt_flow.records.web`)."""

from __future__ import annotations

from typing import Any, Optional

from playwright.sync_api import Error as PlaywrightError

from openadapt_flow.backends._page_records_js import PAGE_RECORDS_JS


class PageRecords:
    """:class:`~openadapt_flow.backend.PageRecordsBackend` over a Playwright page.

    An ambiguous frame path raises ``StructuralResolutionRefused``, as it does
    for every other structural read.
    """

    def _resolve_scope(self, frame_path: tuple[str, ...]) -> Optional[Any]:
        raise NotImplementedError

    def read_page_records(
        self, plan: dict[str, Any], frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """Read ``plan``'s rows, checks and total from one frame, in one instant.

        See :class:`~openadapt_flow.backend.PageRecordsBackend`. Read-only.
        ``None`` when the frame is missing or was navigating.
        """

        try:
            scope = self._resolve_scope(tuple(frame_path))
            if scope is None:
                return None
            found = scope.evaluate(PAGE_RECORDS_JS, plan)
        except PlaywrightError:  # a frame mid-navigation: read again
            return None
        return found if isinstance(found, dict) else None

    def page_control(
        self, role: str, name: str, frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """The control with this role and exact name: how many, enabled, where.

        ``point`` is in page pixels and is set only for one enabled control
        that would receive the click. Clicks nothing.
        """

        try:
            scope = self._resolve_scope(tuple(frame_path))
            if scope is None:
                return None
            found = scope.get_by_role(role, name=name, exact=True).filter(visible=True)
            count = found.count()
            if count != 1:
                return {"count": count, "enabled": False, "point": None}
            enabled = found.evaluate(
                "e => !(e.disabled || e.closest('[aria-disabled=\"true\"],.disabled'))"
            )
            if not enabled:
                return {"count": 1, "enabled": False, "point": None}
            found.click(trial=True, timeout=2000)
            box = found.bounding_box()
        except PlaywrightError:  # covered, moved or gone
            return None
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return None
        return {
            "count": 1,
            "enabled": True,
            "point": (
                round(box["x"] + box["width"] / 2),
                round(box["y"] + box["height"] / 2),
            ),
        }
