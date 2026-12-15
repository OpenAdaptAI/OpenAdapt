"""Requests to this computer never go through an HTTP proxy.

``HTTP_PROXY`` and ``HTTPS_PROXY`` name a company's outbound proxy. It can't
reach an app on this computer's own loopback address, so a loopback request
sent through it fails (usually ``400``): the demo app's reset, and every
record read of an app under test on ``127.0.0.1``. A machine that sets those
variables without ``NO_PROXY`` is common, so the bypass is built in here
rather than left to the environment.
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

__all__ = ["http_session", "is_loopback"]

#: httpx mount patterns; ``None`` means "no proxy for this host".
_HTTPX_MOUNTS = ("all://127.0.0.1", "all://localhost", "all://[::1]")


def is_loopback(url: str) -> bool:
    """True when ``url``'s host is ``localhost`` or a loopback address."""

    host = (urlsplit(str(url)).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def http_session() -> Any:
    """A ``requests.Session`` (or ``httpx.Client`` when requests is absent)
    that sends loopback requests directly, whatever the proxy variables say.

    Every other request keeps the caller's proxy settings.
    """

    try:
        import requests
    except ModuleNotFoundError:
        import httpx

        return httpx.Client(mounts=dict.fromkeys(_HTTPX_MOUNTS))

    class Session(requests.Session):
        def merge_environment_settings(
            self, url: Any, proxies: Any, stream: Any, verify: Any, cert: Any
        ) -> Any:
            settings = super().merge_environment_settings(
                url, proxies, stream, verify, cert
            )
            if is_loopback(url):
                settings["proxies"] = {}
            return settings

    return Session()
