"""Review prepare cards on this computer, with nothing private leaving it.

``openadapt prepare serve`` runs a small web page on the loopback interface
only. Clinic staff open it in a browser on the same machine, see each pending
card in full (field values before and after, the unredacted screenshot), and
approve or reject it. The card files never leave the computer.

The store is one directory, created with mode 0700::

    <root>/cards/<card_id>.json        a card (mode 0600)
    <root>/cards/<card_id>.png         its screenshot, optional (mode 0600)
    <root>/resolutions/<card_id>.json  the signed decision (mode 0600)
    <root>/outbox/<card_id>.json       the cloud sync payload (mode 0600)

A card or screenshot is read only when it is a regular file owned by this
user and readable by no one else; anything else is skipped.

The only data built for the cloud is :func:`build_sync_payload`: the card id,
the decision, the reviewer's role, the time, a SHA-256 of the evidence, and
``zero_phi: true``. :func:`assert_zero_phi_sync_payload` refuses any other key
or any value outside those shapes, so a field value or screenshot cannot be
added to it by mistake. It is posted only when ``OPENADAPT_CLOUD_URL`` is set.

Protections on the page: the server refuses to bind anything but a loopback
address; requests whose ``Host`` is not this loopback server are refused (a
web page on another site cannot reach it by DNS rebinding); the page and API
need the session token printed in the terminal; every response sets a
Content-Security-Policy with no outside sources.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import threading
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

DEFAULT_PORT = 8765
DEFAULT_ACTOR_ROLE = "clinic_staff"
CLOUD_URL_ENV = "OPENADAPT_CLOUD_URL"
CLOUD_KEY_ENV = "OPENADAPT_CLOUD_KEY"
SYNC_PATH = "/api/prepare/local-resolutions"
RESOLUTION_SCHEMA = "openadapt.local-prepare-resolution/v1"
CSP = (
    "default-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
SYNC_KEYS = frozenset(
    {"card_id", "decision", "actor_role", "decided_at", "evidence_sha256", "zero_phi"}
)
DECISIONS = ("approved", "rejected")

_EVIDENCE_DOMAIN = b"openadapt.local-prepare-evidence/v1\0"
_UUID4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_BODY = 16 * 1024
_MAX_CARDS = 200


class PrepareError(Exception):
    """A card can't be read or resolved. ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class ZeroPhiPayloadError(ValueError):
    """A cloud sync payload holds something other than the allowed fields."""


# --- binding -----------------------------------------------------------------


def validate_loopback_host(host: str) -> str:
    """Return ``host`` if it is a loopback IP address; raise ValueError otherwise.

    Host names (``localhost`` included) are refused: they resolve through
    files and DNS this check can't see. ``0.0.0.0`` and ``::`` listen on every
    interface and are refused.
    """
    try:
        address = ipaddress.ip_address(str(host).strip("[]"))
    except ValueError:
        raise ValueError(
            f"refusing to serve prepare cards on {host!r}: give a loopback IP "
            "address (127.0.0.1 or ::1) so patient data stays on this computer"
        ) from None
    if not address.is_loopback:
        raise ValueError(
            f"refusing to serve prepare cards on {host!r}: it is not a loopback "
            "address, so other computers could reach it. Use 127.0.0.1 or ::1."
        )
    return str(address)


# --- private files -------------------------------------------------------------


def _ensure_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PrepareError(f"{path} is not a directory owned by this user", 500)
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def _write_private(path: Path, data: bytes) -> None:
    """Write ``path`` whole with mode 0600, never over an existing file."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_private(path: Path) -> Optional[bytes]:
    """``path``'s bytes if it is a regular file of ours, mode 0600 or tighter.

    None when it is missing, a link, someone else's, or readable by others.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            return None
        return handle.read()


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the zero-PHI sync payload ---------------------------------------------------


def evidence_sha256(card_bytes: bytes, screenshot: Optional[bytes]) -> str:
    """SHA-256 over the card file and its screenshot, as they were reviewed."""
    digest = hashlib.sha256(_EVIDENCE_DOMAIN)
    digest.update(hashlib.sha256(card_bytes).digest())
    digest.update(hashlib.sha256(screenshot or b"").digest())
    return digest.hexdigest()


def assert_zero_phi_sync_payload(payload: Mapping[str, Any]) -> None:
    """Refuse a sync payload with any key or value outside the allowed shapes."""
    if set(payload) != SYNC_KEYS:
        raise ZeroPhiPayloadError(
            f"sync payload keys must be exactly {sorted(SYNC_KEYS)}, "
            f"got {sorted(map(str, payload))}"
        )
    checks = (
        ("card_id", lambda v: isinstance(v, str) and _UUID4.match(v)),
        ("decision", lambda v: v in DECISIONS),
        ("actor_role", lambda v: isinstance(v, str) and _ROLE.match(v)),
        ("decided_at", lambda v: isinstance(v, str) and _TIME.match(v)),
        ("evidence_sha256", lambda v: isinstance(v, str) and _SHA256.match(v)),
        ("zero_phi", lambda v: v is True),
    )
    for key, ok in checks:
        if not ok(payload[key]):
            raise ZeroPhiPayloadError(f"sync payload {key} has a disallowed value")


def build_sync_payload(
    *,
    card_id: str,
    decision: str,
    actor_role: str,
    decided_at: str,
    evidence_sha256: str,
) -> dict[str, Any]:
    """The only record of a decision that may leave this computer."""
    payload = {
        "card_id": card_id,
        "decision": decision,
        "actor_role": actor_role,
        "decided_at": decided_at,
        "evidence_sha256": evidence_sha256,
        "zero_phi": True,
    }
    assert_zero_phi_sync_payload(payload)
    return payload


def post_sync_payload(
    payload: Mapping[str, Any],
    cloud_url: str,
    *,
    api_key: Optional[str] = None,
    timeout: float = 5.0,
) -> int:
    """POST ``payload`` to ``cloud_url`` + :data:`SYNC_PATH`; return the status.

    Checks the payload again first. The URL must be https, or http to a
    loopback address (a local test server).
    """
    assert_zero_phi_sync_payload(payload)
    base = cloud_url.strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https":
        try:
            local = (
                parts.scheme == "http"
                and ipaddress.ip_address(parts.hostname or "").is_loopback
            )
        except ValueError:
            local = False
        if not local:
            raise ValueError(f"{CLOUD_URL_ENV} must be an https URL")
    request = urllib.request.Request(
        base + SYNC_PATH,
        data=_canonical(dict(payload)),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return int(response.status)


# --- the store -------------------------------------------------------------------


def add_card(
    root: Path,
    *,
    title: str,
    fields: list[Mapping[str, Any]],
    summary: str = "",
    screenshot_png: Optional[bytes] = None,
    card_id: Optional[str] = None,
) -> str:
    """Write a pending card (and its screenshot) into ``root``; return its id.

    ``fields`` are ``{"label", "before", "after"}`` rows. The files are 0600.
    """
    card_id = card_id or str(uuid.uuid4())
    if not _UUID4.match(card_id):
        raise PrepareError("card_id must be a lowercase UUIDv4")
    cards = _ensure_dir(_ensure_dir(Path(root)) / "cards")
    rows = [
        {
            "label": str(row.get("label", "")),
            "before": str(row.get("before", "")),
            "after": str(row.get("after", "")),
        }
        for row in fields
    ]
    card = {
        "card_id": card_id,
        "title": title,
        "summary": summary,
        "fields": rows,
        "created_at": _now(),
    }
    if screenshot_png is not None:
        _write_private(cards / f"{card_id}.png", screenshot_png)
    _write_private(cards / f"{card_id}.json", _canonical(card) + b"\n")
    return card_id


class PrepareStore:
    """Pending cards and their resolutions in one private directory."""

    def __init__(self, root: Path) -> None:
        self.root = _ensure_dir(Path(root).expanduser())
        self.cards = _ensure_dir(self.root / "cards")
        self.resolutions = _ensure_dir(self.root / "resolutions")
        self.outbox = _ensure_dir(self.root / "outbox")
        self._lock = threading.Lock()

    def _load(self, card_id: str) -> tuple[dict[str, Any], bytes, Optional[bytes]]:
        if not _UUID4.match(card_id):
            raise PrepareError("unknown card", 404)
        raw = _read_private(self.cards / f"{card_id}.json")
        if raw is None:
            raise PrepareError("unknown card", 404)
        try:
            card = json.loads(raw)
        except ValueError:
            raise PrepareError("the card file is not JSON", 422) from None
        if not isinstance(card, dict) or card.get("card_id") != card_id:
            raise PrepareError("the card file names another card", 422)
        return card, raw, _read_private(self.cards / f"{card_id}.png")

    def pending(self) -> list[dict[str, Any]]:
        """Pending cards in full, for this computer's page only."""
        out = []
        for path in sorted(self.cards.glob("*.json")):
            card_id = path.stem
            if (self.resolutions / f"{card_id}.json").exists():
                continue
            try:
                card, _, shot = self._load(card_id)
            except PrepareError:
                continue
            view = {
                "card_id": card_id,
                "title": str(card.get("title", "")),
                "summary": str(card.get("summary", "")),
                "fields": [
                    {k: str(row.get(k, "")) for k in ("label", "before", "after")}
                    for row in card.get("fields") or []
                    if isinstance(row, dict)
                ],
                "created_at": str(card.get("created_at", "")),
                "screenshot": (
                    "data:image/png;base64," + base64.b64encode(shot).decode("ascii")
                    if shot
                    else None
                ),
            }
            out.append(view)
            if len(out) >= _MAX_CARDS:
                break
        return out

    def resolve(
        self,
        card_id: str,
        decision: str,
        actor_role: str,
        *,
        signer: Any,
        decided_at: Optional[str] = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Sign and store a decision; return (local resolution, sync payload)."""
        if decision not in DECISIONS:
            raise PrepareError("decision must be 'approved' or 'rejected'")
        if not isinstance(actor_role, str) or not _ROLE.match(actor_role):
            raise PrepareError(
                "actor_role must be a short role name such as clinic_staff"
            )
        with self._lock:
            path = self.resolutions / f"{card_id}.json"
            _, raw, shot = self._load(card_id)
            if path.exists():
                raise PrepareError("this card is already resolved", 409)
            payload = build_sync_payload(
                card_id=card_id,
                decision=decision,
                actor_role=actor_role,
                decided_at=decided_at or _now(),
                evidence_sha256=evidence_sha256(raw, shot),
            )
            body = {"schema": RESOLUTION_SCHEMA, **payload}
            signature = signer.sign(_canonical(body))
            resolution = {
                **body,
                "signer_key_id": signer.key_id,
                "signature": base64.b64encode(signature).decode("ascii"),
            }
            _write_private(path, _canonical(resolution) + b"\n")
            _write_private(self.outbox / f"{card_id}.json", _canonical(payload) + b"\n")
        return resolution, payload


# --- the page ----------------------------------------------------------------------

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="__TOKEN__">
<title>Prepare cards on this computer</title>
<style>
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;
background:#f6f7f9;color:#1b1f24}
header{padding:16px 24px;background:#fff;border-bottom:1px solid #dde1e6}
h1{font-size:18px;margin:0}
header p{margin:4px 0 0;color:#57606a;font-size:13px}
main{max-width:980px;margin:0 auto;padding:20px 24px}
.card{background:#fff;border:1px solid #dde1e6;border-radius:8px;
padding:16px 18px;margin:0 0 16px}
.card h2{font-size:16px;margin:0 0 6px}
table{border-collapse:collapse;width:100%;margin:10px 0}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #eef0f3;
vertical-align:top}
th{font-size:12px;color:#57606a;font-weight:600}
td.after{background:#eefbf1}
img{max-width:100%;border:1px solid #dde1e6;border-radius:4px}
.actions{display:flex;gap:10px;margin-top:10px}
button{font:inherit;padding:7px 16px;border-radius:6px;border:1px solid
#c9ced4;background:#fff;cursor:pointer}
button.approve{background:#1f7a3a;border-color:#1f7a3a;color:#fff}
button.reject{color:#a4262c;border-color:#a4262c}
button:disabled{opacity:.5;cursor:default}
.status{color:#57606a;font-size:13px}
.empty{color:#57606a}
</style></head>
<body>
<header><h1>Prepare cards on this computer</h1>
<p>Card details and screenshots stay on this computer. Only the decision, your
role, the time and an evidence fingerprint are shared.</p></header>
<main id="cards"><p class="empty">Loading&hellip;</p></main>
<script>
(function(){
const token=document.querySelector('meta[name="csrf-token"]').content;
const main=document.getElementById('cards');
function el(tag,cls,text){const n=document.createElement(tag);
if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n;}
function render(cards){main.replaceChildren();
if(!cards.length){main.append(el('p','empty','No cards are waiting.'));return;}
for(const c of cards){const box=el('section','card');
box.append(el('h2','',c.title||'Card'));
if(c.summary)box.append(el('p','',c.summary));
if(c.fields.length){const t=el('table');const h=el('tr');
for(const k of ['Field','Before','After'])h.append(el('th','',k));t.append(h);
for(const f of c.fields){const r=el('tr');r.append(el('td','',f.label));
r.append(el('td','',f.before));r.append(el('td','after',f.after));t.append(r);}
box.append(t);}
if(c.screenshot){const i=el('img');i.alt='Screenshot';i.src=c.screenshot;box.append(i);}
const status=el('p','status');const row=el('div','actions');
for(const [d,label] of [['approved','Approve'],['rejected','Reject']]){
const b=el('button',d==='approved'?'approve':'reject',label);
b.addEventListener('click',()=>resolve(c.card_id,d,row,status));row.append(b);}
box.append(row,status);main.append(box);}}
async function load(){const r=await fetch('/api/cards',{headers:{'X-CSRF-Token':token}});
if(!r.ok){main.replaceChildren(el('p','empty','Could not load cards.'));return;}
render((await r.json()).cards);}
async function resolve(id,decision,row,status){
for(const b of row.querySelectorAll('button'))b.disabled=true;
const r=await fetch('/api/cards/'+encodeURIComponent(id)+'/resolve',{method:'POST',
headers:{'Content-Type':'application/json','X-CSRF-Token':token},
body:JSON.stringify({decision:decision})});
const body=await r.json().catch(()=>({}));
if(r.ok){status.textContent=(decision==='approved'?'Approved':'Rejected')+
' and recorded on this computer.';setTimeout(load,800);}
else{status.textContent=body.error||'Could not record the decision.';
for(const b of row.querySelectorAll('button'))b.disabled=false;}}
load();})();
</script></body></html>
"""

_LOCKED_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>Prepare cards</title>"
    "<p>Open the address printed in the terminal where "
    "<code>openadapt prepare serve</code> is running.</p>"
)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: "LocalPrepareServer") -> None:
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.app = app
        super().__init__(address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    server_version = "OpenAdaptPrepare"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: Any) -> None:
        self._send(status, _canonical(value), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        app = self.server.app
        host = self.headers.get("Host", "")
        if host not in app.allowed_hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in app.allowed_origins

    def _token_ok(self, given: Optional[str]) -> bool:
        return bool(given) and hmac.compare_digest(
            given.encode("utf-8"), self.server.app.csrf_token.encode("utf-8")
        )

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._json(403, {"error": "this page is served to this computer only"})
            return
        parts = urllib.parse.urlsplit(self.path)
        if parts.path in ("/", "/prepare"):
            query = urllib.parse.parse_qs(parts.query)
            if not self._token_ok((query.get("session") or [None])[0]):
                self._send(403, _LOCKED_PAGE.encode(), "text/html; charset=utf-8")
                return
            page = _PAGE.replace("__TOKEN__", self.server.app.csrf_token)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        elif parts.path == "/api/cards":
            if not self._token_ok(self.headers.get("X-CSRF-Token")):
                self._json(403, {"error": "missing or wrong CSRF token"})
                return
            self._json(200, {"cards": self.server.app.store.pending()})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._json(403, {"error": "this page is served to this computer only"})
            return
        if not self._token_ok(self.headers.get("X-CSRF-Token")):
            self._json(403, {"error": "missing or wrong CSRF token"})
            return
        match = re.fullmatch(r"/api/cards/([^/]+)/resolve", self.path)
        if not match:
            self._json(404, {"error": "not found"})
            return
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
        length = int(self.headers.get("Content-Length") or 0)
        if content_type != "application/json" or not 0 < length <= _MAX_BODY:
            self._json(400, {"error": "send a small JSON body"})
            return
        try:
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json(400, {"error": "the body is not a JSON object"})
            return
        app = self.server.app
        try:
            resolution, payload = app.store.resolve(
                match.group(1),
                body.get("decision", ""),
                body.get("actor_role", app.actor_role),
                signer=app.signer,
            )
        except PrepareError as exc:
            self._json(exc.status, {"error": str(exc)})
            return
        self._json(
            200,
            {
                "resolution": resolution,
                "sync_payload": payload,
                "synced": app.sync(payload),
            },
        )


class LocalPrepareServer:
    """The loopback review page over one :class:`PrepareStore`.

    ``signer`` has ``key_id`` and ``sign(bytes) -> bytes`` (default: this
    computer's offline Seal key). ``poster`` sends a sync payload and returns
    an HTTP status; the default posts to ``OPENADAPT_CLOUD_URL`` when it is
    set and does nothing otherwise.
    """

    def __init__(
        self,
        root: Path,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        actor_role: str = DEFAULT_ACTOR_ROLE,
        signer: Any = None,
        cloud_url: Optional[str] = None,
        poster: Optional[Callable[[Mapping[str, Any]], int]] = None,
    ) -> None:
        host = validate_loopback_host(host)
        if not _ROLE.match(actor_role):
            raise ValueError(
                "actor_role must be a short role name such as clinic_staff"
            )
        self.store = PrepareStore(root)
        self.actor_role = actor_role
        self.signer = signer if signer is not None else _default_signer()
        self.cloud_url = (
            cloud_url if cloud_url is not None else os.environ.get(CLOUD_URL_ENV, "")
        ) or None
        self.poster = poster
        self.csrf_token = secrets.token_urlsafe(32)
        self._httpd = _Server((host, port), self)
        bound = self._httpd.server_address[1]
        self.port = int(bound)
        shown = f"[{host}]" if ":" in host else host
        names = {shown, "localhost"}
        self.allowed_hosts = frozenset(f"{n}:{self.port}" for n in names)
        self.allowed_origins = frozenset(f"http://{h}" for h in self.allowed_hosts)
        self.url = f"http://{shown}:{self.port}/prepare"
        self._thread: Optional[threading.Thread] = None

    @property
    def session_url(self) -> str:
        """The page address with this session's token; print it, don't share it."""
        return f"{self.url}?session={self.csrf_token}"

    def sync(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Send a sync payload if a cloud is configured.

        A network failure is reported, not raised: the local record stands.
        """
        if self.poster is None and not self.cloud_url:
            return {"posted": False, "reason": "no cloud configured"}
        try:
            if self.poster is not None:
                status = self.poster(payload)
            else:
                status = post_sync_payload(
                    payload,
                    self.cloud_url or "",
                    api_key=os.environ.get(CLOUD_KEY_ENV) or None,
                )
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # Network trouble: the local record already stands.
            return {"posted": False, "reason": type(exc).__name__}
        return {"posted": 200 <= status < 300, "status": status}

    def start(self) -> "LocalPrepareServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def close(self) -> None:
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=5)
        self._httpd.server_close()


def _default_signer() -> Any:
    try:
        from openadapt_flow.write_receipt import default_signer
    except ImportError as exc:
        raise PrepareError(
            "signing a decision needs openadapt-flow; install openadapt", 500
        ) from exc
    return default_signer()


def default_root() -> Path:
    return Path.home() / ".openadapt" / "prepare"
