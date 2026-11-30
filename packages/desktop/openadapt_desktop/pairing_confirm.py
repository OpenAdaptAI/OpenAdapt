"""Ask before an ``openadapt://connect`` link pairs this computer.

Anyone can create a pairing code in their own Cloud workspace and put it in a
link, and the host is app.openadapt.ai either way. So a link changes nothing
on its own:

1. :meth:`PairingConfirmation.connect_uri` stages the link in memory and the
   window asks Allow or Not now. Nothing reaches Cloud.
2. :meth:`PairingConfirmation.allow` claims the code and checks the new
   credential without making it active, then the window names the workspace
   and account Cloud reported: Switch or Keep.
3. Only :meth:`PairingConfirmation.switch` makes it this computer's
   connection. Keep, a timeout, a new link or a restart discards it.

Every answer carries the request id the window showed. If a second, different
link arrives while one is waiting, Desktop drops both rather than swap the
question the person is reading. A link that arrives after that asks a fresh
question, marked as coming right after two links; nothing can tell it from the
person's own link, which is why Switch names the workspace by id and account.
These commands are served on the window wire only: the loopback socket refuses
them.
"""

from __future__ import annotations

import time
import unicodedata
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

from openadapt_desktop.config import EngineConfig

#: How long a staged ``openadapt://connect`` request waits for Allow. Cloud's
#: pairing codes last five minutes.
PAIRING_CONFIRM_TTL_S = 300.0

#: What the window says when two different links arrive while one waits.
TWO_LINKS_MESSAGE = (
    "Two different connect links arrived. Nothing changed. Open the link you created again."
)
#: The same, once the first link's code was already spent by Allow.
TWO_LINKS_AFTER_ALLOW_MESSAGE = (
    "Two different connect links arrived. Nothing changed. Create a new connection "
    "in Cloud settings and open that link."
)


def _canonical_hosted_origin(value: Any) -> str:
    from openadapt_desktop.dispatch import _canonical_hosted_origin as canonical

    return canonical(value)


def _comparable_name(name: str) -> str:
    """Fold a workspace name the way a person would read it."""
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def forget_paired_workspace(dispatcher: Any) -> None:
    """Forget the workspace a connect link recorded.

    Called on sign-in and sign-out, which can change the workspace without a
    connect link, so a later Switch question can't name a stale workspace.
    """
    for key in ("paired_workspace_id", "paired_workspace_name"):
        setattr(dispatcher.config, key, "")
        dispatcher._persist_config_key(key, "")


def record_sign_in(dispatcher: Any, host: str) -> None:
    """Record the Cloud host a sign-in chose, and forget the old workspace."""
    dispatcher.config.hosted_host = host
    dispatcher._persist_config_key("hosted_host", host)
    forget_paired_workspace(dispatcher)


class PairingConfirmation:
    """The one link waiting for Allow and the one claim waiting for Switch.

    Both live in memory only: the pairing code and the new bearer never reach
    disk, the window or a log, and a restart drops them.
    """

    def __init__(
        self,
        config: EngineConfig,
        *,
        emit: Callable[[str, dict], None],
        persist: Callable[[str, Any], None],
        after_connect: Callable[[], None],
    ) -> None:
        self.config = config
        self._emit = emit
        self._persist = persist
        self._after_connect = after_connect
        self._pending_connect: dict[str, Any] | None = None
        self._pending_switch: dict[str, Any] | None = None
        # Until when a new question is marked as following two links.
        self._conflict_until = 0.0

    def connect_uri(self, **params: Any) -> dict:
        """Stage a validated ``openadapt://connect`` link for an in-app Allow.

        Nothing is redeemed here: no request goes to Cloud, the keychain and
        ``hosted_host`` are untouched. Anyone can make a pairing code and put
        it in a link, so the person must see the target and click Allow
        (:meth:`allow`) before the code is spent. This mirrors the
        Allow that runner links already require.
        """
        from openadapt_desktop.auth.pairing import PairingError, parse_connect_uri

        uri = params.get("uri")
        if not isinstance(uri, str):
            raise ValueError("uri is required")
        try:
            request = parse_connect_uri(uri)
            host = _canonical_hosted_origin(request["host"])
            if not self._pairing_host_allowed(host):
                raise PairingError(
                    "This connect link names a Cloud server on this computer. "
                    "Desktop only accepts links for app.openadapt.ai unless the "
                    "developer setting allow_local_pairing is on. Nothing changed."
                )
        except (PairingError, ValueError) as exc:
            self._emit("pairing_state", {"status": "error", "error": str(exc)})
            raise
        pending = self._pending_connect
        if pending is not None and self._pending_connect_expired(pending):
            pending = self._pending_connect = None
        switch = self._pending_switch
        if switch is not None and time.monotonic() >= float(switch["review"]["deadline"]):
            self._discard_pending_switch()
            switch = None
        same_link = {"pairing": request["pairing"], "host": host}
        if pending is not None and same_link == {k: pending[k] for k in same_link}:
            # The same link delivered twice (launch and single-instance can
            # both deliver it): keep the request the window is showing.
            prompt = self._pairing_prompt(pending)
        elif switch is not None and same_link == {k: switch[k] for k in same_link}:
            prompt = self._switch_prompt(switch)
        elif pending is not None or switch is not None:
            # A different link while one waits: swapping the question in
            # place would let a second link ride on the person's click, so
            # drop both and ask them to start again.
            self._pending_connect = None
            self._discard_pending_switch()
            self._conflict_until = time.monotonic() + PAIRING_CONFIRM_TTL_S
            message = TWO_LINKS_MESSAGE if switch is None else TWO_LINKS_AFTER_ALLOW_MESSAGE
            self._emit("pairing_state", {"status": "error", "error": message})
            raise PairingError(message)
        else:
            self._pending_connect = {
                "request_id": uuid.uuid4().hex,
                "pairing": request["pairing"],
                "host": host,
                "destination_kind": request.get("destination_kind"),
                "expires_at": time.monotonic() + PAIRING_CONFIRM_TTL_S,
                "after_conflict": time.monotonic() < self._conflict_until,
            }
            prompt = self._pairing_prompt(self._pending_connect)
        self._emit("pairing_state", prompt)
        return prompt

    def _pairing_host_allowed(self, host: str) -> bool:
        """Production Cloud always; this computer only with the developer setting."""
        from openadapt_desktop.auth.store import DEFAULT_HOST, canonical_host_origin

        if host == canonical_host_origin(DEFAULT_HOST):
            return True
        hostname = urlsplit(host).hostname
        return hostname in {"localhost", "127.0.0.1", "::1"} and (
            self.config.allow_local_pairing is True
        )

    @staticmethod
    def _pending_connect_expired(pending: dict[str, Any]) -> bool:
        return time.monotonic() >= float(pending["expires_at"])

    def _pairing_prompt(self, pending: dict[str, Any]) -> dict[str, Any]:
        """The Allow question. Never carries the pairing code."""
        return {
            "status": "pending_confirm",
            "request_id": pending["request_id"],
            "host": pending["host"],
            # Cloud names the workspace only once the code is claimed, which
            # needs Allow. The Switch question after it shows the name.
            "workspace": None,
            "account": None,
            "after_conflict": pending.get("after_conflict") is True,
            **self._current_pairing(),
        }

    def status(self, **params: Any) -> dict:
        """Return the connect question waiting in the window, or ``idle``."""
        switch = self._pending_switch
        if switch is not None:
            if time.monotonic() < float(switch["review"]["deadline"]):
                return self._switch_prompt(switch)
            self._discard_pending_switch()
        pending = self._pending_connect
        if pending is None:
            return {"status": "idle"}
        if self._pending_connect_expired(pending):
            self._pending_connect = None
            return {"status": "idle"}
        return self._pairing_prompt(pending)

    def allow(self, **params: Any) -> dict:
        """Claim the connect request the person allowed, for review only.

        ``request_id`` must name the request the window showed, so a click
        on an earlier question can't allow a later one. The claim
        is checked but not made active: the window then shows the workspace
        Cloud named, and only :meth:`switch` changes the connection.
        """
        from openadapt_desktop.auth.pairing import (
            PairingError,
            claim_for_review,
            discard_reviewed,
        )

        pending = self._pending_connect
        if pending is None or self._pending_connect_expired(pending):
            self._pending_connect = None
            message = (
                "That connect request isn't waiting any more. Nothing changed. "
                "Create a new connection from Cloud settings."
            )
            self._emit("pairing_state", {"status": "error", "error": message})
            raise PairingError(message)
        if params.get("request_id") != pending["request_id"]:
            message = "Review the connect request on screen before you allow it. Nothing changed."
            self._emit("pairing_state", self._pairing_prompt(pending))
            raise PairingError(message)
        # One use: the code is spent or refused below, never offered again.
        self._pending_connect = None
        self._discard_pending_switch()
        self._emit("pairing_state", {"status": "connecting", "host": pending["host"]})
        try:
            review = claim_for_review(
                pending["host"],
                pending["pairing"],
                destination_kind=pending.get("destination_kind"),
                now=time.monotonic(),
            )
        except PairingError as exc:
            self._emit("pairing_state", {"status": "error", "error": str(exc)})
            raise
        except Exception:
            self._emit(
                "pairing_state",
                {"status": "error", "error": "The secure connection could not be completed."},
            )
            raise
        if review["workspace"] is None:
            # Without a workspace Cloud vouches for, Switch would be a guess.
            discard_reviewed(review)
            message = (
                "OpenAdapt Cloud didn't say which workspace this link belongs to, "
                "so Desktop cancelled it and kept its current connection. "
                "Nothing changed."
            )
            self._emit("pairing_state", {"status": "error", "error": message})
            raise PairingError(message)
        self._pending_switch = {
            "request_id": uuid.uuid4().hex,
            "review": review,
            # Kept to recognize a repeat delivery of this link, never shown.
            "pairing": pending["pairing"],
            "host": pending["host"],
            "after_conflict": pending.get("after_conflict") is True,
        }
        prompt = self._switch_prompt(self._pending_switch)
        self._emit("pairing_state", prompt)
        return prompt

    def _current_pairing(self) -> dict[str, Any]:
        """What this computer is connected to now, as far as Desktop knows."""
        from openadapt_desktop.auth.store import active_credential, canonical_host_origin

        try:
            current = active_credential()
            host = canonical_host_origin(str(current.get("host") or "")) if current else None
            paired = current is not None
        except Exception:  # noqa: BLE001 - an unreadable keychain must not hide the warning
            host, paired = None, True
        workspace = None
        if paired and self.config.paired_workspace_id and self.config.paired_workspace_name:
            workspace = {
                "id": self.config.paired_workspace_id,
                "name": self.config.paired_workspace_name,
            }
        return {
            "already_paired": paired,
            "current_host": host or None,
            "current_workspace": workspace,
        }

    def _switch_prompt(self, pending: dict[str, Any]) -> dict[str, Any]:
        """The Switch or Keep question. Never carries the bearer."""
        review = pending["review"]
        current = self._current_pairing()
        known = current["current_workspace"]
        same = known is not None and known["id"] == review["workspace"]["id"]
        # Whoever creates a code picks its workspace name, so a different
        # workspace can carry the current one's name. Say so outright.
        same_name = (
            known is not None
            and not same
            and _comparable_name(known["name"]) == _comparable_name(review["workspace"]["name"])
        )
        return {
            "status": "pending_switch",
            "request_id": pending["request_id"],
            "host": review["host"],
            "workspace": review["workspace"],
            "account": review["account"],
            "same_workspace": same,
            "same_name": same_name,
            "after_conflict": pending.get("after_conflict") is True,
            **current,
        }

    def _discard_pending_switch(self) -> bool | None:
        """Revoke a reviewed claim nobody switched to. None if there was none."""
        from openadapt_desktop.auth.pairing import discard_reviewed

        pending = self._pending_switch
        self._pending_switch = None
        if pending is None:
            return None
        try:
            return discard_reviewed(pending["review"])
        except Exception:  # noqa: BLE001 - Cloud also revokes an unconfirmed claim
            return False

    def switch(self, **params: Any) -> dict:
        """Make the reviewed claim the window showed this computer's connection."""
        from openadapt_desktop.auth.pairing import PairingError, switch_reviewed

        pending = self._pending_switch
        if pending is None or time.monotonic() >= float(pending["review"]["deadline"]):
            self._discard_pending_switch()
            message = (
                "That connection isn't waiting any more, so Desktop kept its current "
                "connection. Nothing changed."
            )
            self._emit("pairing_state", {"status": "error", "error": message})
            raise PairingError(message)
        if params.get("request_id") != pending["request_id"]:
            self._emit("pairing_state", self._switch_prompt(pending))
            raise PairingError(
                "Review the connection on screen before you switch. Nothing changed."
            )
        self._pending_switch = None
        review = pending["review"]
        self._emit("pairing_state", {"status": "connecting", "host": review["host"]})
        try:
            result = switch_reviewed(review, now=time.monotonic())
        except PairingError as exc:
            self._emit("pairing_state", {"status": "error", "error": str(exc)})
            raise
        except Exception:
            self._emit(
                "pairing_state",
                {"status": "error", "error": "The secure connection could not be completed."},
            )
            raise
        host = _canonical_hosted_origin(result["host"])
        workspace = review["workspace"]
        result = {**result, "host": host, "workspace": workspace}
        self.config.hosted_host = host
        self.config.paired_workspace_id = workspace["id"]
        self.config.paired_workspace_name = workspace["name"]
        self._persist("hosted_host", host)
        self._persist("paired_workspace_id", workspace["id"])
        self._persist("paired_workspace_name", workspace["name"])
        self._emit(
            "pairing_state",
            {"status": "connected", "host": host, "workspace": workspace},
        )
        self._after_connect()
        return result

    def keep(self, **params: Any) -> dict:
        """Keep the current connection and revoke the reviewed claim."""
        revoked = self._discard_pending_switch()
        state = {"status": "kept", "revoked": revoked is True}
        self._emit("pairing_state", state)
        return state

    def deny(self, **params: Any) -> dict:
        """Drop the staged connect request. Nothing was redeemed."""
        self._pending_connect = None
        state = {"status": "declined"}
        self._emit("pairing_state", state)
        return state


def dispatch_handlers(dispatcher: Any) -> dict[str, Callable[..., dict]]:
    """The connect-link commands, bound to one dispatcher's config and events."""
    confirmation = PairingConfirmation(
        dispatcher.config,
        emit=lambda event, data: dispatcher.emit(event, data),
        persist=dispatcher._persist_config_key,
        after_connect=lambda: dispatcher._emit_sync(dispatcher._sync_state_now()),
    )
    return {
        "connect_uri": confirmation.connect_uri,
        "pairing_status": confirmation.status,
        "pairing_allow": confirmation.allow,
        "pairing_switch": confirmation.switch,
        "pairing_keep": confirmation.keep,
        "pairing_deny": confirmation.deny,
    }
