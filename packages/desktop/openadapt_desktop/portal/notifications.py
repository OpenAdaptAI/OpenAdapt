"""Generic operating-system notifications for attended decisions.

A lock screen is a public surface.  The design's threat model requires that a
notification disclose nothing about the workflow, the person, the application,
the question, or the observed values -- only that OpenAdapt needs a decision.

The safety property here is *structural*, not editorial.  This module never
forwards upstream text.  It reads a single integer count from Flow's PHI-free
notification endpoint and renders the body from a fixed built-in template.
There is no code path by which a question, a value, a record identifier, a run
label, an application name, or an external locale override file can reach a
notification payload, because no string from the run or external disk ever
enters this function.
"""

from __future__ import annotations

from typing import Any, Mapping

from openadapt_desktop import i18n

#: The complete set of keys a notification payload may carry.  Anything else is
#: a leak by definition, and :func:`assert_generic_notification` refuses it.
NOTIFICATION_FIELDS = frozenset({"title", "body", "open_count", "route"})

#: Fixed, workflow-independent English title (kept for backward compatibility).
NOTIFICATION_TITLE = "OpenAdapt needs a decision"

#: Where the local task shell should open.  Contains no identifiers.
NOTIFICATION_ROUTE = "/"

#: Bounded so a corrupt upstream count cannot render an unbounded string.
MAX_OPEN_COUNT = 9999

#: Strict built-in locale whitelist for OS lock-screen notifications.
#: External locale overrides are structurally forbidden for this namespace.
ALLOWED_NOTIFICATION_LOCALES = frozenset({"en", "zh-CN"})

_FALLBACK_TEMPLATES: dict[str, dict[str, str]] = {
    "en": {
        "notification.title": "OpenAdapt needs a decision",
        "notification.body.zero": "Open OpenAdapt to review.",
        "notification.body.one": (
            "{count} decision waiting on this computer. Open OpenAdapt to review."
        ),
        "notification.body.other": (
            "{count} decisions waiting on this computer. Open OpenAdapt to review."
        ),
    },
    "zh-CN": {
        "notification.title": "OpenAdapt 需要您做出决定",
        "notification.body.zero": "请打开 OpenAdapt 查看。",
        "notification.body.one": "此电脑上有 {count} 项待处理决定。请打开 OpenAdapt 查看。",
        "notification.body.other": "此电脑上有 {count} 项待处理决定。请打开 OpenAdapt 查看。",
    },
}


class NotificationLeak(AssertionError):
    """A notification payload carried content it must never carry."""


def _safe_count(value: Any) -> int:
    """Coerce any upstream value to a bounded, non-negative integer.

    ``bool`` is rejected explicitly: it is an ``int`` subclass and would render
    a nonsense count.  Every other non-integer becomes ``0`` rather than
    propagating upstream data into the payload.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(MAX_OPEN_COUNT, value))


def _safe_locale(locale: Any) -> str:
    """Restrict locale strictly to :data:`ALLOWED_NOTIFICATION_LOCALES`."""
    if isinstance(locale, str) and locale in ALLOWED_NOTIFICATION_LOCALES:
        return locale
    return "en"


def _render_builtin_title(safe_locale: str) -> str:
    rendered = i18n.t(
        "notification.title",
        locale=safe_locale,
        ns="notifications",
        allow_external=False,
    )
    if rendered == "notification.title":
        return _FALLBACK_TEMPLATES[safe_locale]["notification.title"]
    return rendered


def _render_builtin_body(count: int, safe_locale: str) -> str:
    rendered = i18n.tp(
        "notification.body",
        count,
        locale=safe_locale,
        ns="notifications",
        allow_external=False,
    )
    if rendered == "notification.body":
        templates = _FALLBACK_TEMPLATES[safe_locale]
        if count == 0:
            return templates["notification.body.zero"]
        if count == 1:
            return templates["notification.body.one"].replace("{count}", str(count))
        return templates["notification.body.other"].replace("{count}", str(count))
    return rendered


def build_notification(open_count: Any, locale: str = "en") -> dict[str, Any]:
    """Build the only payload an operating-system notification may render.

    Args:
        open_count: The number of open attended decisions.  Any other type is
            coerced to ``0``; upstream strings are never consulted.
        locale: Built-in locale from :data:`ALLOWED_NOTIFICATION_LOCALES`
            (``"en"`` or ``"zh-CN"``).  Any other value falls back to ``"en"``.

    Returns:
        ``{title, body, open_count, route}`` with the title and body derived
        solely from the bounded count and the built-in template.
    """
    count = _safe_count(open_count)
    safe_locale = _safe_locale(locale)
    return {
        "title": _render_builtin_title(safe_locale),
        "body": _render_builtin_body(count, safe_locale),
        "open_count": count,
        "route": NOTIFICATION_ROUTE,
    }


def notification_from_upstream(payload: Any, locale: str = "en") -> dict[str, Any]:
    """Project Flow's notification response, keeping only its integer count.

    Flow's ``/api/attention/notification`` is already PHI-free, but Desktop
    must not depend on that.  Only ``open_count`` is read; every upstream
    string -- including ``title``, ``body``, and any upstream locale -- is
    discarded.
    """
    count: Any = 0
    if isinstance(payload, Mapping):
        count = payload.get("open_count", 0)
    return build_notification(count, locale=locale)


def assert_generic_notification(payload: Any, locale: str = "en") -> dict[str, Any]:
    """Refuse any payload that is not the exact generic notification.

    This is the enforcement point: the dispatcher and the tests both call it,
    so a future edit that widens the payload fails loudly instead of quietly
    putting protected content on a lock screen.

    Raises:
        NotificationLeak: If ``locale`` is not in the built-in whitelist, or if
            the payload has unexpected keys, a non-fixed title or route, or a
            body that is not the derived built-in template.
    """
    if not isinstance(locale, str) or locale not in ALLOWED_NOTIFICATION_LOCALES:
        raise NotificationLeak(
            f"Unsupported notification locale {locale!r}; must be one of "
            f"{sorted(ALLOWED_NOTIFICATION_LOCALES)}."
        )
    if not isinstance(payload, dict):
        raise NotificationLeak("A notification payload must be a dict")
    extra = set(payload) - NOTIFICATION_FIELDS
    if extra:
        raise NotificationLeak(
            f"A notification payload must not carry {sorted(extra)}; it may only "
            f"carry {sorted(NOTIFICATION_FIELDS)}."
        )
    missing = NOTIFICATION_FIELDS - set(payload)
    if missing:
        raise NotificationLeak(f"A notification payload is missing {sorted(missing)}")
    expected = build_notification(payload["open_count"], locale=locale)
    if payload["title"] != expected["title"]:
        raise NotificationLeak("A notification title must be the fixed generic title")
    if payload["route"] != NOTIFICATION_ROUTE:
        raise NotificationLeak("A notification route must not carry an identifier")
    if payload["body"] != expected["body"]:
        raise NotificationLeak(
            "A notification body must be derived from the open count alone"
        )
    return payload
