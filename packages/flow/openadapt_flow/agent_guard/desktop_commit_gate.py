"""A commit gate for OS and desktop actions.

Browser saves are held by :mod:`openadapt_flow.agent_guard.commit_guard`, which
pauses a network request. A desktop action has no request to pause: an agent
clicks a button in some window. This gate sits between the agent and the input
dispatcher and decides three things. It names no application; the window
allowlist and the approver keys are data the caller supplies.

1. **Where input may go.** Every action names its target window. The gate
   refuses it unless the foreground window is known, is the target, and is on
   the allowlist. An empty allowlist allows nothing.
2. **Whether a submit may happen.** A submit is held (:meth:`hold`) with the
   exact packet it would send: the fields, the attachments by content digest,
   the action and the target window. The hold is released only by an approval
   token: an Ed25519 signature, from a key the caller trusts, over the hold id
   and the packet digest.
3. **Whether the approval still applies.** Immediately before dispatch the
   gate reads the packet again. If any field or attachment differs from what
   was approved, the approval is cancelled and nothing is dispatched; changing
   the value back doesn't revive it. A token is used once: a second use is
   refused and cancels the hold it names.

The event log and every refusal hold codes and digests only, never a field
value, a window title or an attachment name.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar

from openadapt_flow.approval_mode.switch import canonical_json
from openadapt_flow.single_use import SingleUseLedger

__all__ = [
    "ApprovalToken",
    "CommitGateRefused",
    "CommitHold",
    "CommitPacket",
    "DesktopCommitGate",
    "WindowAllowlist",
    "WindowRule",
    "WindowTarget",
    "allowlist_from_config",
    "approver_key_id",
    "attachment_digest",
    "sign_approval_token",
]

PACKET_SCHEMA = "openadapt.desktop-commit-packet/v1"
TOKEN_SCHEMA = "openadapt.desktop-commit-approval/v1"
#: Domain prefix of the signed token message. Ends in a NUL byte.
TOKEN_DOMAIN = b"openadapt.desktop-commit-approval/v1\x00"
DEFAULT_HOLD_TTL_S = 15 * 60
MAX_TOKEN_TTL_S = 60 * 60

T = TypeVar("T")

REFUSAL_CODES = frozenset(
    {
        "window_unknown",
        "window_not_foreground",
        "window_not_allowed",
        "hold_unknown",
        "hold_expired",
        "hold_invalidated",
        "hold_already_dispatched",
        "token_missing",
        "token_malformed",
        "token_wrong_hold",
        "token_wrong_packet",
        "token_untrusted_key",
        "token_bad_signature",
        "token_expired",
        "token_not_yet_valid",
        "token_replayed",
        "packet_unreadable",
        "packet_changed",
    }
)


class CommitGateRefused(RuntimeError):
    """The gate refused an action. ``code`` is one of :data:`REFUSAL_CODES`."""

    def __init__(self, code: str) -> None:
        super().__init__(f"desktop commit gate refused: {code}")
        self.code = code


# -- windows -----------------------------------------------------------------


@dataclass(frozen=True)
class WindowTarget:
    """One top-level window, as the operating system reports it."""

    process: str
    title: str = ""
    pid: Optional[int] = None

    def same_window(self, other: "WindowTarget") -> bool:
        if self.process.casefold() != other.process.casefold():
            return False
        if self.title != other.title:
            return False
        return self.pid is None or other.pid is None or self.pid == other.pid


@dataclass(frozen=True)
class WindowRule:
    """Allow one process, optionally only windows whose whole title matches."""

    process: str
    title_pattern: Optional[str] = None

    def permits(self, target: WindowTarget) -> bool:
        if not self.process or self.process.casefold() != target.process.casefold():
            return False
        if self.title_pattern is None:
            return True
        return re.fullmatch(self.title_pattern, target.title) is not None


@dataclass(frozen=True)
class WindowAllowlist:
    """The windows an agent may act in. Empty means none."""

    rules: tuple[WindowRule, ...] = ()

    @classmethod
    def of(cls, *rules: WindowRule) -> "WindowAllowlist":
        return cls(tuple(rules))

    def permits(self, target: Optional[WindowTarget]) -> bool:
        if target is None or not target.process.strip():
            return False
        return any(rule.permits(target) for rule in self.rules)


# -- packets -----------------------------------------------------------------


def attachment_digest(content: bytes) -> str:
    """``sha256:`` digest of an attachment's bytes."""
    return "sha256:" + hashlib.sha256(content).hexdigest()


_PREFIXED_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class CommitPacket:
    """Exactly what one submit would send.

    ``fields`` maps each field to the value on screen. ``attachments`` maps
    each attachment to the ``sha256:`` digest of its bytes
    (:func:`attachment_digest`), so a file swapped for another of the same
    name is a different packet.
    """

    action: str
    target: WindowTarget
    fields: Mapping[str, str] = field(default_factory=dict)
    attachments: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, value in self.fields.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise TypeError("packet fields map text names to text values")
        for name, digest in self.attachments.items():
            if not isinstance(name, str) or not (
                isinstance(digest, str) and _PREFIXED_SHA256.match(digest)
            ):
                raise ValueError("packet attachments map names to sha256: digests")

    def digest(self) -> str:
        """``sha256:`` digest of the canonical packet."""
        payload = canonical_json(
            {
                "schema": PACKET_SCHEMA,
                "action": self.action,
                "target": {"process": self.target.process, "title": self.target.title},
                "fields": dict(self.fields),
                "attachments": dict(self.attachments),
            }
        )
        return "sha256:" + hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class CommitHold:
    """A submit waiting for approval. Holds no field value."""

    hold_id: str
    packet_digest: str
    field_count: int
    attachment_count: int
    created_at: float
    expires_at: float


# -- approval tokens ---------------------------------------------------------


def approver_key_id(raw_public_key: bytes) -> str:
    """``approver-ed25519-`` plus the first 16 hex digits of the key's SHA-256."""
    if len(raw_public_key) != 32:
        raise ValueError("An Ed25519 public key is exactly 32 bytes.")
    return f"approver-ed25519-{hashlib.sha256(raw_public_key).hexdigest()[:16]}"


@dataclass(frozen=True)
class ApprovalToken:
    """One approver's signed yes to one held packet."""

    hold_id: str
    packet_digest: str
    key_id: str
    issued_at: int
    expires_at: int
    signature: str
    schema: str = TOKEN_SCHEMA

    def message(self) -> bytes:
        return _token_message(
            self.hold_id,
            self.packet_digest,
            self.key_id,
            self.issued_at,
            self.expires_at,
        )


def _token_message(
    hold_id: str, packet_digest: str, key_id: str, issued_at: int, expires_at: int
) -> bytes:
    return TOKEN_DOMAIN + canonical_json(
        {
            "schema": TOKEN_SCHEMA,
            "hold_id": hold_id,
            "packet_digest": packet_digest,
            "key_id": key_id,
            "issued_at": issued_at,
            "expires_at": expires_at,
        }
    )


def sign_approval_token(
    private_key: Any,
    hold: CommitHold,
    *,
    ttl_s: int = 300,
    now: Optional[float] = None,
) -> ApprovalToken:
    """Sign an approval of *hold* with an Ed25519 private key.

    This runs where the approver is (a person's device or an approval
    service), not inside the agent. The token names the hold and the packet
    digest, so it approves that packet and nothing else.
    """
    raw_public = private_key.public_key().public_bytes_raw()
    key_id = approver_key_id(raw_public)
    issued = int(now if now is not None else time.time())
    expires = issued + int(ttl_s)
    signature = private_key.sign(
        _token_message(hold.hold_id, hold.packet_digest, key_id, issued, expires)
    )
    return ApprovalToken(
        hold_id=hold.hold_id,
        packet_digest=hold.packet_digest,
        key_id=key_id,
        issued_at=issued,
        expires_at=expires,
        signature=base64.b64encode(signature).decode("ascii"),
    )


def _trusted_approvers(keys: Any) -> dict[str, bytes]:
    table: dict[str, bytes] = {}
    if keys is None:
        return table
    named = isinstance(keys, Mapping)
    entries = keys.items() if named else ((None, key) for key in keys)
    for name, key in entries:
        if isinstance(key, str):
            try:
                key = base64.b64decode(key, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("approver key is not base64") from None
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise ValueError("an approver key is 32 raw bytes or their base64")
        derived = approver_key_id(bytes(key))
        if named and name != derived:
            raise ValueError("approver key is listed under an id not derived from it")
        table[derived] = bytes(key)
    return table


# -- the gate ----------------------------------------------------------------


@dataclass
class _HoldState:
    hold: CommitHold
    target: WindowTarget
    state: str = "held"  # held | dispatched | invalidated
    reason: str = ""


class DesktopCommitGate:
    """Decides which desktop actions and submits go through.

    ``foreground`` returns the window that currently has input focus, or None
    when it can't tell; unknown is refused. ``trusted_approver_keys`` are the
    Ed25519 public keys whose tokens release a hold (a mapping of key id to
    key, or a list of keys). ``token_ledger`` remembers used tokens; give it a
    directory to share that across processes and restarts.
    """

    def __init__(
        self,
        *,
        allowlist: WindowAllowlist,
        foreground: Callable[[], Optional[WindowTarget]],
        trusted_approver_keys: Any = None,
        token_ledger: Optional[SingleUseLedger] = None,
        hold_ttl_s: float = DEFAULT_HOLD_TTL_S,
        clock: Callable[[], float] = time.time,
        clock_skew_s: float = 60.0,
    ) -> None:
        self.allowlist = allowlist
        self._foreground = foreground
        self._approvers = _trusted_approvers(trusted_approver_keys)
        self._ledger = token_ledger or SingleUseLedger()
        self._hold_ttl_s = float(hold_ttl_s)
        self._clock = clock
        self._skew = float(clock_skew_s)
        self._holds: dict[str, _HoldState] = {}
        self._lock = threading.RLock()
        self.events: list[dict[str, Any]] = []

    # -- logging -------------------------------------------------------------

    def _log(self, event: str, **facts: Any) -> None:
        self.events.append({"event": event, "at": round(self._clock(), 3), **facts})

    def _refuse(self, code: str, **facts: Any) -> CommitGateRefused:
        self._log("refused", code=code, **facts)
        return CommitGateRefused(code)

    # -- 1. where input may go ----------------------------------------------

    def check_action(self, target: Optional[WindowTarget]) -> WindowTarget:
        """Refuse an action unless it targets the allowed foreground window."""
        if target is None or not target.process.strip():
            raise self._refuse("window_unknown")
        if not self.allowlist.permits(target):
            raise self._refuse("window_not_allowed")
        try:
            current = self._foreground()
        except Exception:
            current = None
        if current is None or not current.process.strip():
            raise self._refuse("window_unknown")
        if not self.allowlist.permits(current):
            # Something outside the allowlist has focus: input would land there.
            raise self._refuse("window_not_allowed")
        if not target.same_window(current):
            raise self._refuse("window_not_foreground")
        return current

    def guard_action(
        self, target: Optional[WindowTarget], dispatch: Callable[[], T]
    ) -> T:
        """Run a non-submit action (a click, a keystroke) if its window is allowed."""
        self.check_action(target)
        self._log("action_allowed")
        return dispatch()

    # -- 2. hold a submit ----------------------------------------------------

    def hold(self, packet: CommitPacket) -> CommitHold:
        """Hold a submit until an approval token for exactly *packet* arrives."""
        self.check_action(packet.target)
        now = self._clock()
        hold = CommitHold(
            hold_id=secrets.token_hex(16),
            packet_digest=packet.digest(),
            field_count=len(packet.fields),
            attachment_count=len(packet.attachments),
            created_at=now,
            expires_at=now + self._hold_ttl_s,
        )
        with self._lock:
            self._holds[hold.hold_id] = _HoldState(hold=hold, target=packet.target)
        self._log("held", hold_id=hold.hold_id, packet_digest=hold.packet_digest)
        return hold

    def status(self, hold_id: str) -> str:
        """``held``, ``dispatched``, ``invalidated`` or ``unknown``."""
        with self._lock:
            state = self._holds.get(hold_id)
            return state.state if state is not None else "unknown"

    def invalidate(self, hold_id: str, reason: str = "cancelled") -> None:
        """Cancel a hold and any approval of it."""
        with self._lock:
            state = self._holds.get(hold_id)
            if state is not None and state.state == "held":
                state.state, state.reason = "invalidated", reason
                self._log("invalidated", hold_id=hold_id, reason=reason)

    def recheck(self, hold_id: str, read_packet: Callable[[], CommitPacket]) -> bool:
        """Read the packet now; cancel the hold if it no longer matches.

        Call this whenever the screen may have changed while a hold waits. A
        hold that is cancelled here stays cancelled.
        """
        with self._lock:
            state = self._holds.get(hold_id)
            if state is None or state.state != "held":
                return False
            try:
                same = hmac.compare_digest(
                    read_packet().digest(), state.hold.packet_digest
                )
            except Exception:
                same = False
            if not same:
                self.invalidate(hold_id, "packet_changed")
            return same

    # -- 3. release a submit -------------------------------------------------

    def _check_token(self, state: _HoldState, token: Optional[ApprovalToken]) -> str:
        """Verify *token* for *state*. Returns the token's single-use id."""
        hold = state.hold
        if token is None:
            raise self._refuse("token_missing", hold_id=hold.hold_id)
        if not isinstance(token, ApprovalToken) or token.schema != TOKEN_SCHEMA:
            raise self._refuse("token_malformed", hold_id=hold.hold_id)
        try:
            signature = base64.b64decode(token.signature, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise self._refuse("token_malformed", hold_id=hold.hold_id) from None
        if len(signature) != 64:
            raise self._refuse("token_malformed", hold_id=hold.hold_id)
        public = self._approvers.get(token.key_id)
        if public is None:
            raise self._refuse("token_untrusted_key", hold_id=hold.hold_id)

        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            Ed25519PublicKey.from_public_bytes(public).verify(
                signature, token.message()
            )
        except (InvalidSignature, TypeError, ValueError):
            raise self._refuse("token_bad_signature", hold_id=hold.hold_id) from None
        token_id = hashlib.sha256(signature).hexdigest()
        # The signature is genuine. From here a mismatch is a real token aimed
        # at the wrong thing, or one used before.
        if token.hold_id != hold.hold_id:
            raise self._refuse("token_wrong_hold", hold_id=hold.hold_id)
        if not hmac.compare_digest(token.packet_digest, hold.packet_digest):
            raise self._refuse("token_wrong_packet", hold_id=hold.hold_id)
        now = self._clock()
        if token.expires_at - token.issued_at > MAX_TOKEN_TTL_S or (
            token.expires_at <= token.issued_at
        ):
            raise self._refuse("token_malformed", hold_id=hold.hold_id)
        if token.issued_at > now + self._skew:
            raise self._refuse("token_not_yet_valid", hold_id=hold.hold_id)
        if now >= token.expires_at:
            raise self._refuse("token_expired", hold_id=hold.hold_id)
        return token_id

    def dispatch(
        self,
        hold_id: str,
        token: Optional[ApprovalToken],
        *,
        read_packet: Callable[[], CommitPacket],
        dispatch: Callable[[CommitPacket], T],
    ) -> T:
        """Release a held submit: verify the token, re-read the packet, dispatch once.

        ``read_packet`` reads what the submit would send *now* (the fields on
        screen, the attachments' current bytes). ``dispatch`` performs the
        submit and is called at most once per hold, only after every check
        passes. Raises :class:`CommitGateRefused` otherwise.
        """
        with self._lock:
            state = self._holds.get(hold_id)
            if state is None:
                raise self._refuse("hold_unknown")
            if state.state == "dispatched":
                # A second release of the same hold: at most a replayed token.
                raise self._refuse("hold_already_dispatched", hold_id=hold_id)
            if state.state == "invalidated":
                raise self._refuse("hold_invalidated", hold_id=hold_id)
            if self._clock() >= state.hold.expires_at:
                self.invalidate(hold_id, "hold_expired")
                raise self._refuse("hold_expired", hold_id=hold_id)

            token_id = self._check_token(state, token)
            self.check_action(state.target)

            try:
                current = read_packet()
                current_digest = current.digest()
            except CommitGateRefused:
                raise
            except Exception:
                self.invalidate(hold_id, "packet_unreadable")
                raise self._refuse("packet_unreadable", hold_id=hold_id) from None
            if not hmac.compare_digest(current_digest, state.hold.packet_digest):
                self.invalidate(hold_id, "packet_changed")
                raise self._refuse("packet_changed", hold_id=hold_id)

            if not self._ledger.consume(token_id):
                self.invalidate(hold_id, "token_replayed")
                raise self._refuse("token_replayed", hold_id=hold_id)
            # Marked before the submit runs: a crash mid-submit can't submit twice.
            state.state = "dispatched"
            self._log(
                "dispatched",
                hold_id=hold_id,
                packet_digest=current_digest,
                approver_key_id=token.key_id if token else None,
            )
        return dispatch(current)

    def evidence(self, hold_id: str) -> dict[str, Any]:
        """A value-free record of one hold, for a run report."""
        with self._lock:
            state = self._holds.get(hold_id)
            if state is None:
                return {"hold_id": hold_id, "state": "unknown"}
            return {
                "schema": "openadapt.desktop-commit-gate/v1",
                "hold_id": hold_id,
                "state": state.state,
                "reason": state.reason or None,
                "packet_digest": state.hold.packet_digest,
                "field_count": state.hold.field_count,
                "attachment_count": state.hold.attachment_count,
                "events": [e for e in self.events if e.get("hold_id") == hold_id],
            }


def allowlist_from_config(rules: Sequence[Mapping[str, Any]]) -> WindowAllowlist:
    """Build an allowlist from data: ``[{"process": ..., "title_pattern": ...}]``."""
    built = []
    for rule in rules:
        process = rule.get("process")
        pattern = rule.get("title_pattern")
        if not isinstance(process, str) or not process.strip():
            raise ValueError("each window rule names a process")
        if pattern is not None:
            if not isinstance(pattern, str):
                raise ValueError("title_pattern is a regular expression string")
            re.compile(pattern)
        built.append(WindowRule(process=process, title_pattern=pattern))
    return WindowAllowlist(tuple(built))
