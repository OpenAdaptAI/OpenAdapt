"""Which model endpoints a regulated run may send frames to.

Under the ``regulated`` execution profile a frame may leave the process only
over TLS (``https``), or over plain ``http`` to this machine's loopback
interface. Every other URL is refused: cleartext to another host, any other
scheme, and anything that doesn't parse.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Optional
from urllib.parse import urlsplit

from openadapt_flow._regulated_policy import is_regulated_mode


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def regulated_transport_refusal(url: str) -> Optional[str]:
    """Why a regulated run must not send frames to ``url``, or None if it may."""

    try:
        parts = urlsplit((url or "").strip())
        host = (parts.hostname or "").lower()
        if parts.username is not None or "\\" in parts.netloc:
            return "the model endpoint has an ambiguous authority"
        _ = parts.port  # reject malformed and out-of-range ports
    except ValueError:
        return "the model endpoint URL does not parse"
    if not host:
        return "the model endpoint URL names no host"
    if parts.scheme == "https":
        if is_regulated_mode(()) and not _loopback(host):
            allowed = os.environ.get("OPENADAPT_ALLOWED_MODEL_HOSTS", "").split(",")
            if host not in {item.strip().lower() for item in allowed}:
                return (
                    "regulated mode requires a loopback model or an HTTPS host "
                    "explicitly listed in OPENADAPT_ALLOWED_MODEL_HOSTS"
                )
        return None
    if parts.scheme == "http" and _loopback(host):
        return None
    if parts.scheme == "http":
        return f"the model endpoint {host} is cleartext http off this machine"
    return f"the model endpoint scheme {parts.scheme!r} is not https"


def built_endpoint(component: object) -> str:
    """The URL a built model client actually sends to, or ``""`` if unknown.

    Reads the constructed object, not the configuration, so a URL the client
    library takes from its own environment (``ANTHROPIC_BASE_URL``) is seen.
    """

    for holder in (component, getattr(component, "_client", None)):
        for name in ("_url", "_base_url", "base_url"):
            url = getattr(holder, name, None)
            if url:
                return str(url)
    return ""
