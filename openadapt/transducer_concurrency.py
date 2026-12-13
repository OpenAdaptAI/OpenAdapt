"""Shared work lease and bounded settle-and-reconcile for concurrent workers.

* ``SharedWorkLease`` lets several local workers (threads or processes) share
  one queue of work items without doing an item twice. A worker claims an item
  by ``(app, item_key)`` in a SQLite file opened in WAL mode. The claim runs in
  one ``BEGIN IMMEDIATE`` transaction, so exactly one worker wins. A claim is
  ``PENDING`` with a time-to-live that the holder renews by heartbeat. It ends
  ``COMMITTED`` (terminal: later workers skip the item) or ``RELEASED`` (anyone
  may claim it again). A holder that crashes stops renewing, and once its TTL
  passes another worker takes the item over. Every takeover bumps a fence
  number, and heartbeat, commit and release only succeed for the current
  fence, so a holder that wakes up after a takeover cannot commit.
* ``BoundedSettleAndReconcile`` runs one submit when its response may be lost
  (a dropped HTTP response, a proxy timeout) or the app saves in a background
  job. It sends only after reopening the record shows it is absent, and it
  marks the lease as uncertain before sending, so nobody takes the item over
  while the send is in flight. It never re-submits on an uncertain outcome. It
  waits with bounded backoff and reopens the record the way a person would
  (``read_back``) until the record shows up or the budget runs out. The result
  is ``COMMITTED``, ``RETRY_SAFE`` (only when nothing could have been saved),
  ``COMPLETED_UNVERIFIED`` or ``UNCHECKED`` (absence could not be confirmed,
  so nothing was sent).
* ``WorkLeaseHooks`` connects a lease to one ``SimplexTransducer``: an episode
  claims its work item before its first commit is released, reserves it as
  uncertain before every commit (as ``BoundedSettleAndReconcile`` does before
  a submit), renews the claim every step, stops releasing commits once the
  claim is lost, and marks it committed once a commit is verified.

Nothing here names an application. Apps and item keys are whatever the caller
or the task carries.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import http.client
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from openadapt.simplex_transducer import EpisodeState, SimplexTransducer
    from openadapt.transducer_fact_ledger import FormCommitLatch

__all__ = [
    "BoundedSettleAndReconcile",
    "ClaimDecision",
    "LeaseClaim",
    "LeaseConfigurationError",
    "LeaseRecord",
    "LeaseState",
    "LeaseUnavailable",
    "ReadBack",
    "RemoteWorkLease",
    "SettleOutcome",
    "SettleResult",
    "SharedWorkLease",
    "SubmitStatus",
    "WorkLeaseHooks",
    "canonical_item_key",
    "lease_note",
    "no_redirect_opener",
    "work_item_for",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_lease (
    app TEXT NOT NULL,
    item_key TEXT NOT NULL,
    holder TEXT NOT NULL,
    fence INTEGER NOT NULL,
    state TEXT NOT NULL,
    uncertain INTEGER NOT NULL DEFAULT 0,
    claimed_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    committed_at REAL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (app, item_key)
)
"""
_COLUMNS = (
    "app, item_key, holder, fence, state, uncertain, claimed_at, expires_at, "
    "committed_at, note"
)


def canonical_item_key(*parts: Any) -> str:
    """One stable key for a work item, whatever spacing or case the source used.

    Each part is NFKC-normalized, case-folded and has its runs of whitespace
    collapsed; empty parts are dropped. Multi-part keys are joined with ``|``,
    and ``|`` inside a component of a multi-part key raises ``ValueError`` so
    component boundaries never collide without changing the shared wire format.
    """
    out: list[str] = []
    for part in parts:
        if part is None:
            continue
        text = unicodedata.normalize("NFKC", str(part)).casefold()
        text = " ".join(text.split())
        if len(parts) > 1 and "|" in text:
            raise ValueError("multi-part item keys may not contain '|'")
        if text:
            out.append(text)
    if len(parts) > 1 and out and out[0].startswith("json:"):
        raise ValueError("multi-part item keys may not start with 'json:'")
    return "|".join(out)


class LeaseState(str, enum.Enum):
    """State of one work item in the lease file."""

    PENDING = "PENDING"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"


class ClaimDecision(str, enum.Enum):
    """What ``SharedWorkLease.claim`` decided."""

    GRANTED = "GRANTED"
    """No live claim existed; the caller now holds the item."""
    TAKEOVER = "TAKEOVER"
    """The previous holder's TTL passed; the caller now holds the item."""
    WAIT = "WAIT"
    """Another live claim holds the item; try again later."""
    SKIP_COMMITTED = "SKIP_COMMITTED"
    """The item was already committed; do not do it again."""
    HELD_UNCERTAIN = "HELD_UNCERTAIN"
    """A submit for the item has an unknown outcome. Nobody may take it over
    until it is reconciled, because a second submit could duplicate it."""


@dataclass(frozen=True)
class LeaseRecord:
    """One row of the lease file."""

    app: str
    item_key: str
    holder: str
    fence: int
    state: LeaseState
    uncertain: bool
    claimed_at: float
    expires_at: float
    committed_at: float | None
    note: str

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> LeaseRecord:
        return cls(
            app=str(row[0]),
            item_key=str(row[1]),
            holder=str(row[2]),
            fence=int(row[3]),
            state=LeaseState(row[4]),
            uncertain=bool(row[5]),
            claimed_at=float(row[6]),
            expires_at=float(row[7]),
            committed_at=None if row[8] is None else float(row[8]),
            note=str(row[9] or ""),
        )


@dataclass(frozen=True)
class LeaseClaim:
    """The answer to one claim attempt.

    ``holder`` and ``fence`` identify the claim when ``granted``. Otherwise
    ``record`` is the row that blocked it.
    """

    app: str
    item_key: str
    holder: str
    decision: ClaimDecision
    fence: int = 0
    expires_at: float = 0.0
    previous_holder: str = ""
    record: LeaseRecord | None = None

    @property
    def granted(self) -> bool:
        return self.decision in (ClaimDecision.GRANTED, ClaimDecision.TAKEOVER)


class _LeaseWaits:
    """``wait`` and ``keep_alive``, written over ``status`` and ``heartbeat``.

    Shared by the local SQLite lease and the HTTP lease client.
    """

    ttl_s: float
    clock: Callable[[], float]

    def status(self, app: str, item_key: str) -> LeaseRecord | None:
        raise NotImplementedError

    def heartbeat(self, claim: LeaseClaim, *, ttl_s: float | None = None) -> bool:
        raise NotImplementedError

    def wait(
        self,
        app: str,
        item_key: str,
        *,
        timeout_s: float,
        poll_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> LeaseRecord | None:
        """Wait until the item is no longer held by a live claim, or time runs out.

        Returns the last row seen. A caller that gets ``COMMITTED`` skips the
        item; one that gets ``RELEASED`` or an expired ``PENDING`` may claim it.
        """
        deadline = self.clock() + max(0.0, timeout_s)
        while True:
            rec = self.status(app, item_key)
            if (
                rec is None
                or rec.state is not LeaseState.PENDING
                or (not rec.uncertain and rec.expires_at <= self.clock())
            ):
                return rec
            if self.clock() >= deadline:
                return rec
            sleep(poll_s)

    @contextmanager
    def keep_alive(
        self, claim: LeaseClaim, *, interval_s: float | None = None
    ) -> Iterator[threading.Event]:
        """Renew *claim* from a background thread while the block runs.

        The yielded event is set if a heartbeat fails (the claim was lost).
        """
        lost = threading.Event()
        stop = threading.Event()
        interval = self.ttl_s / 3 if interval_s is None else interval_s

        def _beat() -> None:
            while not stop.wait(interval):
                if not self.heartbeat(claim):
                    lost.set()
                    return

        thread = threading.Thread(target=_beat, name="work-lease-heartbeat")
        thread.daemon = True
        thread.start()
        try:
            yield lost
        finally:
            stop.set()
            thread.join(timeout=max(1.0, interval * 2))


class SharedWorkLease(_LeaseWaits):
    """Keyed claim lease over a local SQLite file in WAL mode.

    One instance is one worker (``worker_id``). Each call opens its own
    connection, so an instance may be used from several threads, and several
    processes may open the same file. ``clock`` must be a wall clock shared by
    all workers (``time.time`` by default), since expiry times are compared
    across processes.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        worker_id: str | None = None,
        ttl_s: float = 60.0,
        clock: Callable[[], float] = time.time,
        busy_timeout_s: float = 30.0,
    ) -> None:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self.path = Path(path).expanduser()
        self.worker_id = worker_id or f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.ttl_s = float(ttl_s)
        self.clock = clock
        self.busy_timeout_s = float(busy_timeout_s)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(_SCHEMA)
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(
            str(self.path), timeout=self.busy_timeout_s, isolation_level=None
        )
        con.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_s * 1000)}")
        con.execute("PRAGMA synchronous=FULL")
        return con

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction that holds the database write lock throughout."""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            con.close()

    @staticmethod
    def _select(con: sqlite3.Connection, app: str, item_key: str) -> LeaseRecord | None:
        row = con.execute(
            f"SELECT {_COLUMNS} FROM work_lease WHERE app=? AND item_key=?",
            (app, item_key),
        ).fetchone()
        return None if row is None else LeaseRecord.from_row(row)

    # -- claims -----------------------------------------------------------
    def claim(
        self, app: str, item_key: str, *, ttl_s: float | None = None
    ) -> LeaseClaim:
        """Try to take the item. Exactly one concurrent caller is granted it."""
        ttl = self.ttl_s if ttl_s is None else float(ttl_s)
        with self._write() as con:
            now = self.clock()
            rec = self._select(con, app, item_key)
            if rec is not None and rec.state is LeaseState.COMMITTED:
                return LeaseClaim(
                    app,
                    item_key,
                    self.worker_id,
                    ClaimDecision.SKIP_COMMITTED,
                    record=rec,
                )
            if rec is not None and rec.state is LeaseState.PENDING:
                if rec.uncertain:
                    return LeaseClaim(
                        app,
                        item_key,
                        self.worker_id,
                        ClaimDecision.HELD_UNCERTAIN,
                        record=rec,
                    )
                if rec.expires_at > now:
                    return LeaseClaim(
                        app,
                        item_key,
                        self.worker_id,
                        ClaimDecision.WAIT,
                        record=rec,
                    )
            expires = now + ttl
            if rec is None:
                con.execute(
                    f"INSERT INTO work_lease ({_COLUMNS}) "
                    "VALUES (?, ?, ?, 1, ?, 0, ?, ?, NULL, '')",
                    (
                        app,
                        item_key,
                        self.worker_id,
                        LeaseState.PENDING.value,
                        now,
                        expires,
                    ),
                )
                return LeaseClaim(
                    app,
                    item_key,
                    self.worker_id,
                    ClaimDecision.GRANTED,
                    fence=1,
                    expires_at=expires,
                )
            fence = rec.fence + 1
            con.execute(
                "UPDATE work_lease SET holder=?, fence=?, state=?, uncertain=0, "
                "claimed_at=?, expires_at=?, committed_at=NULL, note='' "
                "WHERE app=? AND item_key=?",
                (
                    self.worker_id,
                    fence,
                    LeaseState.PENDING.value,
                    now,
                    expires,
                    app,
                    item_key,
                ),
            )
            decision = (
                ClaimDecision.TAKEOVER
                if rec.state is LeaseState.PENDING
                else ClaimDecision.GRANTED
            )
            return LeaseClaim(
                app,
                item_key,
                self.worker_id,
                decision,
                fence=fence,
                expires_at=expires,
                previous_holder=rec.holder,
            )

    def _update_held(
        self,
        claim: LeaseClaim,
        assignments: str,
        params: tuple[Any, ...],
        *,
        extra_where: str = "",
    ) -> bool:
        if not claim.granted:
            return False
        with self._write() as con:
            cur = con.execute(
                f"UPDATE work_lease SET {assignments} "
                "WHERE app=? AND item_key=? AND holder=? AND fence=? AND state=?"
                f"{extra_where}",
                (
                    *params,
                    claim.app,
                    claim.item_key,
                    claim.holder,
                    claim.fence,
                    LeaseState.PENDING.value,
                ),
            )
            return cur.rowcount == 1

    def heartbeat(self, claim: LeaseClaim, *, ttl_s: float | None = None) -> bool:
        """Renew the claim. False when it was taken over or already ended."""
        ttl = self.ttl_s if ttl_s is None else float(ttl_s)
        return self._update_held(claim, "expires_at=?", (self.clock() + ttl,))

    def commit(self, claim: LeaseClaim, *, note: str = "") -> bool:
        """Mark the item done. False when this claim no longer holds it."""
        return self._update_held(
            claim,
            "state=?, uncertain=0, committed_at=?, note=?",
            (LeaseState.COMMITTED.value, self.clock(), note),
        )

    def release(
        self, claim: LeaseClaim, *, note: str = "", even_if_uncertain: bool = False
    ) -> bool:
        """Give the item back unsaved.

        Refused while a submit is uncertain, unless the holder has since shown
        that nothing was saved (``even_if_uncertain``).
        """
        return self._update_held(
            claim,
            "state=?, uncertain=0, note=?",
            (LeaseState.RELEASED.value, note),
            extra_where="" if even_if_uncertain else " AND uncertain=0",
        )

    def mark_uncertain(self, claim: LeaseClaim, *, note: str = "") -> bool:
        """Record that a submit was sent with an unknown outcome.

        Until ``commit`` or ``resolve``, nobody may take the item over, even
        after the TTL passes.
        """
        return self._update_held(claim, "uncertain=1, note=?", (note,))

    def resolve(
        self, app: str, item_key: str, *, committed: bool, note: str = ""
    ) -> bool:
        """Settle an item after a person checked it, whoever holds it.

        This is the operator override and is not fenced. Holders use
        ``commit`` and ``release``, which are.
        """
        state = LeaseState.COMMITTED if committed else LeaseState.RELEASED
        with self._write() as con:
            cur = con.execute(
                "UPDATE work_lease SET state=?, uncertain=0, committed_at=?, note=? "
                "WHERE app=? AND item_key=? AND state=?",
                (
                    state.value,
                    self.clock() if committed else None,
                    note,
                    app,
                    item_key,
                    LeaseState.PENDING.value,
                ),
            )
            return cur.rowcount == 1

    # -- reads ------------------------------------------------------------
    def status(self, app: str, item_key: str) -> LeaseRecord | None:
        con = self._connect()
        try:
            return self._select(con, app, item_key)
        finally:
            con.close()

    def records(self) -> list[LeaseRecord]:
        con = self._connect()
        try:
            rows = con.execute(
                f"SELECT {_COLUMNS} FROM work_lease ORDER BY app, item_key"
            ).fetchall()
        finally:
            con.close()
        return [LeaseRecord.from_row(r) for r in rows]


class LeaseUnavailable(OSError):
    """The lease server could not be reached or gave an answer that isn't one.

    Raised by ``RemoteWorkLease.claim`` so a network problem never reads as a
    granted claim.
    """


class LeaseConfigurationError(LeaseUnavailable, ValueError):
    """``RemoteWorkLease`` can't be used as configured: no HMAC key, or an
    app, worker id or TTL the lease server refuses. Nothing was sent."""


# The shapes the lease server accepts (openadapt-cloud ``workLeaseStore.ts``).
# Matched with ``fullmatch``, so a trailing newline doesn't slip past ``$``.
LEASE_ITEM_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
LEASE_APP_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,99}$")
LEASE_HOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
LEASE_NOTE_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
LEASE_MIN_TTL_S = 1.0
LEASE_MAX_TTL_S = 3600.0
#: The note sent in place of one the server would refuse.
LEASE_OTHER_NOTE = "other"


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an ``HTTPError``.

    The default handler follows a redirect to another origin with the
    ``Authorization`` header still on the request.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def no_redirect_opener() -> urllib.request.OpenerDirector:
    """An opener for authenticated requests: a 3xx answer is an error, not a hop."""
    return urllib.request.build_opener(_RefuseRedirect)


def _epoch(value: Any) -> float | None:
    """Seconds since the epoch from a number or an ISO-8601 string
    (``2026-12-04T15:00:00.000Z``); None stays None."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("a timestamp can't be a boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    raise TypeError(f"not a timestamp: {type(value).__name__}")


def lease_note(note: Any) -> str:
    """``note`` when the lease server accepts it as a reason code, else
    ``"other"``. A free-text note never goes over the wire, so a value
    typed into a form can't ride along in it."""
    text = "" if note is None else str(note)
    return text if LEASE_NOTE_RE.fullmatch(text) else LEASE_OTHER_NOTE


class RemoteWorkLease(_LeaseWaits):
    """The ``SharedWorkLease`` methods over HTTP, for workers on several machines.

    Each method is one JSON request to ``<base_url>/api/v1/leases/<verb>``,
    with ``Authorization: Bearer <api_key>`` when a key is given:

    * ``POST claim`` ``{app, item_key, holder, ttl_s}`` answers
      ``{decision, fence, expires_at, previous_holder, record}``.
    * ``POST heartbeat`` ``{app, item_key, holder, fence, ttl_s}``,
      ``POST commit`` / ``POST uncertain`` ``{..., note}`` and
      ``POST release`` ``{..., note, even_if_uncertain}`` answer ``{"ok": true}``,
      or ``409`` when the claim no longer holds the item (a takeover moved
      the fence, the item already ended, or a release meets an uncertain save).
    * ``GET status?app=&item_key=`` answers ``{record}`` (``null`` when unknown).

    The server never sees the work item. ``item_key`` goes over the wire as
    ``HMAC-SHA256(hmac_key, canonical_item_key(item_key))`` in lowercase hex,
    under a key the server does not hold: ``hmac_key=`` or the
    ``OPENADAPT_LEASE_HMAC_KEY`` environment variable. Every worker that
    shares a lease must use the same key. Without one the constructor raises
    ``LeaseConfigurationError``. ``app`` is sent stripped and lowercased and
    must then be a short code (``a-z 0-9 . _ : -``). A note that isn't a
    reason code of up to 64 characters is sent as ``"other"``. ``ttl_s`` is
    1 to 3600 seconds. Timestamps in answers may be ISO-8601 strings or
    epoch seconds.

    A ``LeaseClaim`` from ``claim`` carries the normalized app and the
    digest, which the fenced calls send back. They send nothing for a claim
    this client did not grant (a ``SharedWorkLease`` claim holds the plain
    item key): they return ``False`` before any request. ``status`` and
    ``wait`` take the plain item key and hash it.

    A ``record`` has the ``LeaseRecord`` fields. The server makes every claim
    decision, so the rules are the ones ``SharedWorkLease`` applies to its
    SQLite file. A network error, a cut-off answer or a redirect on ``claim``
    raises ``LeaseUnavailable``; on the other calls it returns ``False``,
    which callers already treat as a lost claim. Redirects are never
    followed, so the API key only goes to ``base_url``. ``wait`` compares
    ``expires_at`` with this computer's clock, so a skewed clock only changes
    how long a waiter polls: the server still refuses a claim that is live.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        worker_id: str | None = None,
        ttl_s: float = 60.0,
        timeout_s: float = 10.0,
        clock: Callable[[], float] = time.time,
        hmac_key: str | bytes | None = None,
    ) -> None:
        if not base_url.strip():
            raise ValueError("base_url must not be empty")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or None
        self.worker_id = worker_id or f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        if not LEASE_HOLDER_RE.fullmatch(self.worker_id):
            raise LeaseConfigurationError(
                "worker_id must be 1-128 characters of A-Z a-z 0-9 . _ : - "
                "starting with a letter or digit"
            )
        self.ttl_s = self._ttl(ttl_s)
        self.timeout_s = float(timeout_s)
        self.clock = clock
        key = (
            hmac_key
            if hmac_key is not None
            else os.environ.get("OPENADAPT_LEASE_HMAC_KEY")
        )
        key_bytes = key.encode("utf-8") if isinstance(key, str) else key
        if not key_bytes or len(key_bytes) < 16:
            raise LeaseConfigurationError(
                "a remote work lease needs an HMAC key of at least 16 bytes "
                "(hmac_key= or OPENADAPT_LEASE_HMAC_KEY), so item keys reach "
                "the server only as digests; every worker sharing the lease "
                "must use the same key"
            )
        self._hmac_key = bytes(key_bytes)
        self._opener = no_redirect_opener()
        # (app, digest, holder, fence) of every claim this client granted.
        self._granted: set[tuple[str, str, str, int]] = set()
        self._granted_lock = threading.Lock()

    @staticmethod
    def _ttl(ttl_s: float) -> float:
        ttl = float(ttl_s)
        if not LEASE_MIN_TTL_S <= ttl <= LEASE_MAX_TTL_S:
            raise LeaseConfigurationError(
                f"ttl_s must be from {LEASE_MIN_TTL_S:g} to {LEASE_MAX_TTL_S:g} seconds"
            )
        return ttl

    @staticmethod
    def wire_app(app: str) -> str:
        """``app`` as the server takes it: stripped, lowercased, a short code."""
        code = str(app).strip().lower()
        if not LEASE_APP_RE.fullmatch(code):
            raise LeaseConfigurationError(
                f"app {app!r} is not a lease code: 1-100 characters of "
                "a-z 0-9 . _ : - starting with a letter or digit"
            )
        return code

    def item_key_digest(self, item_key: str) -> str:
        """The ``item_key`` the server sees: an HMAC-SHA256 hex digest of
        ``canonical_item_key(item_key)``."""
        canonical = canonical_item_key(item_key)
        return hmac.new(
            self._hmac_key, canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _request(
        self, method: str, verb: str, body: Mapping[str, Any] | None = None
    ) -> tuple[int, Any]:
        """One call. Returns ``(status, parsed JSON)``; raises on no answer."""
        url = f"{self.base_url}/api/v1/leases/{verb}"
        data = None
        headers = {"Accept": "application/json"}
        if method == "GET" and body:
            url += "?" + urllib.parse.urlencode(body)
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        where = f"{method} {self.base_url}/api/v1/leases/{verb}"
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read()
            except (OSError, http.client.HTTPException):
                raw = b""
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            # IncompleteRead (a cut-off body) is an HTTPException, not an OSError.
            raise LeaseUnavailable(f"{where}: {type(exc).__name__}: {exc}") from exc
        try:
            return status, json.loads(raw or b"null")
        except ValueError as exc:
            raise LeaseUnavailable(f"{where}: not JSON ({status})") from exc

    def _issued(self, claim: LeaseClaim) -> bool:
        """True only for a claim this client's ``claim`` granted.

        Checked before any request: a ``LeaseClaim`` from another lease has
        the same type but may hold a plain item key, which must not leave.
        """
        if not (
            isinstance(claim, LeaseClaim)
            and claim.granted
            and isinstance(claim.item_key, str)
            and _DIGEST_RE.fullmatch(claim.item_key)
            and isinstance(claim.app, str)
            and LEASE_APP_RE.fullmatch(claim.app)
            and claim.holder == self.worker_id
        ):
            return False
        with self._granted_lock:
            return (claim.app, claim.item_key, claim.holder, claim.fence) in (
                self._granted
            )

    def _held_call(self, verb: str, claim: LeaseClaim, **extra: Any) -> bool:
        if not self._issued(claim):
            return False
        if "note" in extra:
            extra["note"] = lease_note(extra["note"])
        body = {
            "app": claim.app,
            "item_key": claim.item_key,
            "holder": claim.holder,
            "fence": claim.fence,
            **extra,
        }
        try:
            status, payload = self._request("POST", verb, body)
        except LeaseUnavailable:
            return False
        ok = (
            status == 200 and isinstance(payload, Mapping) and payload.get("ok") is True
        )
        if ok and verb in ("commit", "release"):
            # The claim has ended; the server refuses it from now on.
            with self._granted_lock:
                self._granted.discard(
                    (claim.app, claim.item_key, claim.holder, claim.fence)
                )
        return ok

    @staticmethod
    def _record(raw: Any) -> LeaseRecord | None:
        if not isinstance(raw, Mapping):
            return None
        row = {
            k: raw.get(k)
            for k in (
                "app",
                "item_key",
                "holder",
                "fence",
                "state",
                "uncertain",
                "claimed_at",
                "expires_at",
                "committed_at",
                "note",
            )
        }
        for k in ("claimed_at", "expires_at", "committed_at"):
            row[k] = _epoch(row[k])
        return LeaseRecord.from_row(tuple(row.values()))

    def claim(
        self, app: str, item_key: str, *, ttl_s: float | None = None
    ) -> LeaseClaim:
        """Ask the server for the item. Raises ``LeaseUnavailable`` on no answer."""
        ttl = self.ttl_s if ttl_s is None else self._ttl(ttl_s)
        wire_app = self.wire_app(app)
        wire_key = self.item_key_digest(item_key)
        status, payload = self._request(
            "POST",
            "claim",
            {
                "app": wire_app,
                "item_key": wire_key,
                "holder": self.worker_id,
                "ttl_s": ttl,
            },
        )
        if status != 200 or not isinstance(payload, Mapping):
            raise LeaseUnavailable(f"claim answered {status}: {payload!r}")
        try:
            decision = ClaimDecision(payload.get("decision"))
            record = self._record(payload.get("record"))
            fence = int(payload.get("fence") or 0)
            expires_at = _epoch(payload.get("expires_at")) or 0.0
        except (ValueError, TypeError, KeyError) as exc:
            raise LeaseUnavailable(f"claim answer can't be read: {exc}") from exc
        granted = decision in (ClaimDecision.GRANTED, ClaimDecision.TAKEOVER)
        if granted and fence < 1:
            raise LeaseUnavailable("claim granted without a fence")
        if granted:
            with self._granted_lock:
                self._granted.add((wire_app, wire_key, self.worker_id, fence))
        return LeaseClaim(
            wire_app,
            wire_key,
            self.worker_id,
            decision,
            fence=fence,
            expires_at=expires_at,
            previous_holder=str(payload.get("previous_holder") or ""),
            record=record,
        )

    def heartbeat(self, claim: LeaseClaim, *, ttl_s: float | None = None) -> bool:
        """Renew the claim. False when it was taken over, ended, or unreachable."""
        ttl = self.ttl_s if ttl_s is None else self._ttl(ttl_s)
        return self._held_call("heartbeat", claim, ttl_s=ttl)

    def commit(self, claim: LeaseClaim, *, note: str = "") -> bool:
        return self._held_call("commit", claim, note=note)

    def release(
        self, claim: LeaseClaim, *, note: str = "", even_if_uncertain: bool = False
    ) -> bool:
        return self._held_call(
            "release", claim, note=note, even_if_uncertain=even_if_uncertain
        )

    def mark_uncertain(self, claim: LeaseClaim, *, note: str = "") -> bool:
        return self._held_call("uncertain", claim, note=note)

    def status(self, app: str, item_key: str) -> LeaseRecord | None:
        """The server's row, or None. Raises ``LeaseUnavailable`` on no answer,
        so ``wait`` can't take a dropped connection for a free item."""
        status, payload = self._request(
            "GET",
            "status",
            {"app": self.wire_app(app), "item_key": self.item_key_digest(item_key)},
        )
        if status != 200 or not isinstance(payload, Mapping):
            raise LeaseUnavailable(f"status answered {status}: {payload!r}")
        try:
            return self._record(payload.get("record"))
        except (ValueError, TypeError) as exc:
            raise LeaseUnavailable(f"status answer can't be read: {exc}") from exc


# ---------------------------------------------------------------------------
# Bounded settle and reconcile
# ---------------------------------------------------------------------------


class ReadBack(str, enum.Enum):
    """What reopening the record showed."""

    PRESENT = "PRESENT"
    """The saved record is visible."""
    ABSENT = "ABSENT"
    """The place the record would be is visible and the record is not there."""
    UNKNOWN = "UNKNOWN"
    """The check could not tell (page did not load, search errored)."""


class SubmitStatus(str, enum.Enum):
    """What the submit call itself reported."""

    ACKED = "ACKED"
    UNKNOWN = "UNKNOWN"
    """The submit raised after it may have reached the server."""
    NOT_SENT = "NOT_SENT"


class SettleOutcome(str, enum.Enum):
    COMMITTED = "COMMITTED"
    """The record was seen after this submit."""
    ALREADY_COMMITTED = "ALREADY_COMMITTED"
    """The item was done before this call; nothing was submitted."""
    RETRY_SAFE = "RETRY_SAFE"
    """Nothing could have been saved; the lease was released."""
    COMPLETED_UNVERIFIED = "COMPLETED_UNVERIFIED"
    """A submit ran but the record never showed up within the budget. The item
    stays held as uncertain so nobody submits it again without a check."""
    BLOCKED = "BLOCKED"
    """A submit for this item is settling or unverified; no second submit."""
    WAIT = "WAIT"
    """Another worker holds the item."""
    UNCHECKED = "UNCHECKED"
    """Reopening the record before submitting could not show it was absent, so
    nothing was sent and the lease was released."""


@dataclass(frozen=True)
class SettleResult:
    outcome: SettleOutcome
    reason: str
    submits: int = 0
    submit_status: SubmitStatus | None = None
    read_backs: tuple[ReadBack, ...] = ()
    delays: tuple[float, ...] = ()
    claim: LeaseClaim | None = None
    lease_committed: bool = False
    value: Any = None


_UNCERTAIN_ERRORS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)
_NOT_SENT_ERRORS: tuple[type[BaseException], ...] = (ConnectionRefusedError,)


@dataclass
class BoundedSettleAndReconcile:
    """Submit once, then wait and reopen the record before deciding.

    ``read_back`` reopens the record the way a careful person would (search
    the list, open the item) and returns a ``ReadBack`` or a bool (True means
    present, False means absent). An exception counts as ``UNKNOWN``.

    With ``check_before_submit`` (the default) the record is reopened first.
    ``PRESENT`` ends with ``ALREADY_COMMITTED``; anything but ``ABSENT`` ends
    with ``UNCHECKED`` and nothing is sent. Before sending, the lease is marked
    uncertain, so a send that outlasts the TTL cannot be taken over.

    ``submit`` may return a ``SubmitStatus``; any other value counts as
    ``ACKED``. An exception in ``not_sent_errors`` means the request never left
    (``NOT_SENT``). Any other exception counts as ``UNKNOWN``: the request may
    have reached the server. An uncertain submit is never repeated here.

    After a submit, ``read_back`` runs up to ``max_polls`` times. The waits
    before each poll start at ``initial_delay_s`` and grow by ``backoff`` up
    to ``max_delay_s``; polling stops early once ``budget_s`` would be passed.

    ``RETRY_SAFE`` after a submit needs both ``absent_is_final=True`` and every
    poll returning ``ABSENT``. Set it only when the app's documented save delay
    is shorter than the budget, or the submit carries an idempotency key the
    app honors. Otherwise a slow background save would turn a retry into a
    duplicate, so the result is ``COMPLETED_UNVERIFIED``.
    """

    read_back: Callable[[], ReadBack | bool | None]
    max_polls: int = 4
    initial_delay_s: float = 1.0
    backoff: float = 2.0
    max_delay_s: float = 8.0
    budget_s: float = 30.0
    check_before_submit: bool = True
    absent_is_final: bool = False
    uncertain_errors: tuple[type[BaseException], ...] = _UNCERTAIN_ERRORS
    not_sent_errors: tuple[type[BaseException], ...] = _NOT_SENT_ERRORS
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _in_flight: set[tuple[str, str]] = field(default_factory=set, repr=False)
    _unverified: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.max_polls < 1:
            raise ValueError("max_polls must be at least 1")
        if self.backoff < 1.0:
            raise ValueError("backoff must be at least 1.0")

    def delays(self) -> list[float]:
        """The planned wait before each poll, before the budget cuts it short."""
        out: list[float] = []
        delay = max(0.0, self.initial_delay_s)
        for _ in range(self.max_polls):
            out.append(min(delay, self.max_delay_s))
            delay *= self.backoff
        return out

    def _read(self) -> ReadBack:
        try:
            value = self.read_back()
        except Exception:
            return ReadBack.UNKNOWN
        if isinstance(value, ReadBack):
            return value
        if value is True:
            return ReadBack.PRESENT
        if value is False:
            return ReadBack.ABSENT
        return ReadBack.UNKNOWN

    def unverified(self) -> dict[tuple[str, str], str]:
        """Items this instance left ``COMPLETED_UNVERIFIED``, with the reason."""
        with self._lock:
            return dict(self._unverified)

    def clear(self, app: str, item_key: str) -> bool:
        """Forget an unverified item once a person has checked it."""
        with self._lock:
            return self._unverified.pop((app, item_key), None) is not None

    def run(
        self,
        submit: Callable[[], Any],
        *,
        app: str,
        item_key: str,
        lease: SharedWorkLease | None = None,
        claim: LeaseClaim | None = None,
        latch: FormCommitLatch | None = None,
        control_key: str = "",
        text: str = "",
        step_index: int = 0,
        commit_index: int = 0,
    ) -> SettleResult:
        """Submit the item at most once and decide what happened."""
        key = (app, item_key)
        with self._lock:
            if key in self._in_flight:
                return SettleResult(
                    SettleOutcome.BLOCKED, "a submit for this item is still settling"
                )
            if key in self._unverified:
                return SettleResult(
                    SettleOutcome.BLOCKED,
                    "an earlier submit for this item is unverified: "
                    + self._unverified[key],
                )
            self._in_flight.add(key)
        try:
            return self._run(
                submit,
                app=app,
                item_key=item_key,
                lease=lease,
                claim=claim,
                latch=latch,
                control_key=control_key,
                text=text,
                step_index=step_index,
                commit_index=commit_index,
            )
        finally:
            with self._lock:
                self._in_flight.discard(key)

    def _run(
        self,
        submit: Callable[[], Any],
        *,
        app: str,
        item_key: str,
        lease: SharedWorkLease | None,
        claim: LeaseClaim | None,
        latch: FormCommitLatch | None,
        control_key: str,
        text: str,
        step_index: int,
        commit_index: int,
    ) -> SettleResult:
        if latch is not None and control_key:
            hit = latch.match(control_key, text)
            if hit is not None:
                return SettleResult(
                    SettleOutcome.BLOCKED,
                    f"the same content was already submitted on this control "
                    f"(commit #{hit.commit_index})",
                )
        if lease is not None and claim is None:
            claim = lease.claim(app, item_key)
        if claim is not None and not claim.granted:
            if claim.decision is ClaimDecision.SKIP_COMMITTED:
                return SettleResult(
                    SettleOutcome.ALREADY_COMMITTED,
                    "another worker already committed this item",
                    claim=claim,
                )
            holder = claim.record.holder if claim.record is not None else "?"
            return SettleResult(
                SettleOutcome.WAIT,
                f"item is held by {holder} ({claim.decision.value})",
                claim=claim,
            )

        def _commit_lease() -> bool:
            if lease is None or claim is None:
                return False
            return lease.commit(claim)

        def _latch() -> None:
            if latch is not None and control_key:
                latch.latch_now(
                    control_key, text, step_index=step_index, commit_index=commit_index
                )

        if self.check_before_submit:
            before = self._read()
            if before is ReadBack.PRESENT:
                committed = _commit_lease()
                _latch()
                return SettleResult(
                    SettleOutcome.ALREADY_COMMITTED,
                    "the record was already there before submitting",
                    read_backs=(before,),
                    claim=claim,
                    lease_committed=committed,
                )
            if before is not ReadBack.ABSENT:
                if lease is not None and claim is not None:
                    lease.release(
                        claim, note=f"readback_{before.value.lower()}_before_submit"
                    )
                return SettleResult(
                    SettleOutcome.UNCHECKED,
                    f"the record could not be shown absent before submitting "
                    f"({before.value}); nothing was sent",
                    read_backs=(before,),
                    claim=claim,
                )

        # Confirm the claim is still ours and hold it as uncertain before
        # sending. A worker that stalled past its TTL must not submit an item
        # someone else now holds, and a send that outlasts the TTL must not let
        # another worker take the item over and send it again.
        if lease is not None and claim is not None:
            if not (
                lease.heartbeat(claim)
                and lease.mark_uncertain(claim, note="submit_in_flight")
            ):
                return SettleResult(
                    SettleOutcome.WAIT,
                    "the claim was lost before submitting",
                    claim=claim,
                )

        value: Any = None
        try:
            value = submit()
        except self.not_sent_errors as exc:
            status = SubmitStatus.NOT_SENT
            detail = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            status = SubmitStatus.UNKNOWN
            detail = f"{type(exc).__name__}: {exc}"
        else:
            status = value if isinstance(value, SubmitStatus) else SubmitStatus.ACKED
            detail = status.value

        if status is SubmitStatus.NOT_SENT:
            if lease is not None and claim is not None:
                lease.release(claim, note="not_sent", even_if_uncertain=True)
            return SettleResult(
                SettleOutcome.RETRY_SAFE,
                f"the submit was not sent ({detail})",
                submits=1,
                submit_status=status,
                claim=claim,
            )

        # Any sent submit may land, even an acknowledged one whose record is not
        # visible yet. The item stays uncertain while settling so that, if this
        # worker dies now, no other worker takes it over and submits again.
        if lease is not None and claim is not None:
            lease.mark_uncertain(claim, note=f"settling_{status.value.lower()}")

        reads: list[ReadBack] = []
        waited: list[float] = []
        started = self.clock()
        for delay in self.delays():
            if (self.clock() - started) + delay > self.budget_s:
                break
            if delay > 0:
                self.sleep(delay)
            waited.append(delay)
            if lease is not None and claim is not None:
                lease.heartbeat(claim)
            seen = self._read()
            reads.append(seen)
            if seen is ReadBack.PRESENT:
                committed = _commit_lease()
                _latch()
                return SettleResult(
                    SettleOutcome.COMMITTED,
                    f"record seen on poll {len(reads)} after a {status.value} submit",
                    submits=1,
                    submit_status=status,
                    read_backs=tuple(reads),
                    delays=tuple(waited),
                    claim=claim,
                    lease_committed=committed,
                    value=value,
                )

        if self.absent_is_final and reads and all(r is ReadBack.ABSENT for r in reads):
            if lease is not None and claim is not None:
                lease.release(claim, note="absent_after_settle", even_if_uncertain=True)
            return SettleResult(
                SettleOutcome.RETRY_SAFE,
                f"record absent on all {len(reads)} polls and absence is final",
                submits=1,
                submit_status=status,
                read_backs=tuple(reads),
                delays=tuple(waited),
                claim=claim,
                value=value,
            )

        reason = (
            f"{status.value} submit; record not seen in {len(reads)} polls "
            f"over {sum(waited):.1f}s"
        )
        if lease is not None and claim is not None:
            lease.mark_uncertain(claim, note=f"unverified_{status.value.lower()}")
        _latch()
        with self._lock:
            self._unverified[(app, item_key)] = reason
        return SettleResult(
            SettleOutcome.COMPLETED_UNVERIFIED,
            reason,
            submits=1,
            submit_status=status,
            read_backs=tuple(reads),
            delays=tuple(waited),
            claim=claim,
            value=value,
        )


# ---------------------------------------------------------------------------
# SimplexTransducer hooks
# ---------------------------------------------------------------------------

_ITEM_KEY_NAMES: tuple[str, ...] = ("work_item_key", "item_key")
_APP_NAMES: tuple[str, ...] = ("work_app", "app", "app_id", "domain")


def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _first(sources: tuple[Any, ...], names: tuple[str, ...]) -> str:
    for source in sources:
        for name in names:
            value = _get(source, name)
            if value not in (None, ""):
                return str(value)
    return ""


def work_item_for(task: Any, observation: Any = None) -> tuple[str, str] | None:
    """``(app, canonical item key)`` the task names, or None when it names none.

    Looks for ``work_item_key`` or ``item_key`` on the task, its
    ``raw_config`` and the observation's ``raw_observation``; the app comes
    from ``work_app``, ``app``, ``app_id`` or ``domain`` in the same places.
    """
    sources = (
        task,
        _get(task, "raw_config"),
        observation,
        _get(observation, "raw_observation"),
    )
    raw_key = _first(sources, _ITEM_KEY_NAMES)
    if not raw_key:
        return None
    app = canonical_item_key(_first(sources, _APP_NAMES))
    return app, canonical_item_key(raw_key)


class WorkLeaseHooks:
    """Connect a ``SharedWorkLease`` to one ``SimplexTransducer``.

    Each ``(run_id, task_id)`` episode claims its work item before its first
    commit is released. If another worker holds the item the commit is
    replaced by a wait; if the item is already committed the episode stops
    with ``WORK_ITEM_ALREADY_COMMITTED``. The claim is renewed every step and
    before every later commit; once it is lost (taken over after its TTL) the
    episode stops with ``WORK_LEASE_LOST`` instead of releasing the commit.

    Before a commit is released the item is marked uncertain on the lease, the
    same reservation ``BoundedSettleAndReconcile`` makes before a submit. If
    the worker dies after the save left and before it was verified, the TTL
    passes but no other worker may take the item over (``HELD_UNCERTAIN``)
    until a verified commit or an operator's ``resolve`` settles it, so the
    save is never sent twice. A verified commit marks the item committed.

    With ``require_work_identity`` a commit whose task names no work item is
    refused (``WORK_IDENTITY_REQUIRED``) instead of running unclaimed.
    """

    def __init__(
        self,
        owner: SimplexTransducer,
        lease: SharedWorkLease | None,
        *,
        require_work_identity: bool = False,
    ):
        if require_work_identity and lease is None:
            raise ValueError(
                "require_work_identity needs a work_lease: there is nothing to "
                "coordinate without one"
            )
        self.owner = owner
        self.lease = lease
        self.require_work_identity = bool(require_work_identity)
        self._lock = threading.RLock()
        self._claims: dict[tuple[str, str], LeaseClaim] = {}

    def claim_for(self, state: EpisodeState) -> LeaseClaim | None:
        with self._lock:
            return self._claims.get((state.run_id, state.task_id))

    def on_step(self, state: EpisodeState) -> None:
        claim = self.claim_for(state)
        if self.lease is not None and claim is not None:
            self.lease.heartbeat(claim)

    def gate(
        self, state: EpisodeState, action: Any, observation: Any, task: Any
    ) -> Any:
        """Return *action* if this episode may commit it, else a wait or a stop."""
        if self.lease is None:
            return action
        held = self.claim_for(state)
        if held is not None:
            if self._reserve(held):
                return action
            return self.owner._abstain_action(
                state,
                trap_code="WORK_LEASE_LOST",
                reason=(
                    f"Work item {held.item_key!r} was taken over by another "
                    "worker; not releasing another commit for it."
                ),
                commit_index=state.next_commit_index,
            )
        item = work_item_for(task, observation)
        if item is None:
            if not self.require_work_identity:
                return action
            return self.owner._abstain_action(
                state,
                trap_code="WORK_IDENTITY_REQUIRED",
                reason=(
                    "Work identity required for coordinated execution: the task "
                    "names no work_item_key or item_key, so this commit could not "
                    "be claimed and was not released."
                ),
                commit_index=state.next_commit_index,
            )
        app, item_key = item
        claim = self.lease.claim(app, item_key)
        if claim.granted:
            with self._lock:
                self._claims[(state.run_id, state.task_id)] = claim
            if self._reserve(claim):
                return action
            return self.owner._abstain_action(
                state,
                trap_code="WORK_LEASE_LOST",
                reason=(
                    f"Work item {item_key!r} could not be reserved before the "
                    "commit; not releasing it."
                ),
                commit_index=state.next_commit_index,
            )
        if claim.decision is ClaimDecision.SKIP_COMMITTED:
            return self.owner._abstain_action(
                state,
                trap_code="WORK_ITEM_ALREADY_COMMITTED",
                reason=(
                    f"Work item {item_key!r} was already saved by another worker; "
                    "skipping it so it is not saved twice."
                ),
                commit_index=state.next_commit_index,
            )
        holder = claim.record.holder if claim.record is not None else "another worker"
        return self.owner._build_wait_action(
            state,
            observation,
            f"Work item {item_key!r} is held by {holder} ({claim.decision.value}).",
            guard="WORK_LEASE_HELD",
        )

    def _reserve(self, claim: LeaseClaim) -> bool:
        """Renew *claim* and hold it uncertain before a commit is released."""
        assert self.lease is not None
        return self.lease.heartbeat(claim) and self.lease.mark_uncertain(
            claim, note="commit_in_flight"
        )

    def on_verified(self, state: EpisodeState) -> None:
        claim = self.claim_for(state)
        if self.lease is not None and claim is not None:
            self.lease.commit(claim, note="verified")

    def forget(self, run_id: str | None = None, task_id: str | None = None) -> None:
        with self._lock:
            if run_id is not None and task_id is not None:
                self._claims.pop((run_id, task_id), None)
            elif run_id is not None:
                for key in [k for k in self._claims if k[0] == run_id]:
                    self._claims.pop(key, None)
            else:
                self._claims.clear()
